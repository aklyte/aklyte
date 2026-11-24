
import json

from django.core.management.base import BaseCommand, CommandError
from django.db import connections, transaction
from psycopg.types.json import Jsonb


USER_MAP = {
    1: 8,
    2: 1,
    3: 3,
    4: 4,
    5: 5,
    6: 6,
    7: 7,
}

CORE_TABLES = [
    "core_category",
    "core_product",
    "core_product_additional_categories",
    "core_customerprofile",
    "core_cart",
    "core_cartitem",
    "core_coupon",
    "core_order",
    "core_orderitem",
    "core_couponredemption",
    "core_payment",
    "core_githubaccess",
    "core_productdocument",
    "core_productscreenshot",
    "core_productreview",
    "core_supportticket",
    "core_auditlog",
    "core_adminprofile",
]


class DryRunComplete(Exception):
    pass


class Command(BaseCommand):
    help = "Safely migrate legacy SQLite data into Neon PostgreSQL."

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument("--dry-run", action="store_true")
        mode.add_argument("--execute", action="store_true")

    def handle(self, *args, **options):
        legacy = connections["legacy"]
        target = connections["default"]

        legacy.ensure_connection()
        target.ensure_connection()

        dry_run = options["dry_run"]

        self.stdout.write("Checking migration prerequisites...")

        self.check_admin(target)
        self.check_empty_tables(target)

        with legacy.cursor() as cursor:
            cursor.execute(
                "SELECT id, username FROM auth_user ORDER BY id"
            )
            legacy_users = cursor.fetchall()

        if len(legacy_users) != 7:
            raise CommandError(
                f"Expected 7 legacy users, found {len(legacy_users)}."
            )

        if {row[0] for row in legacy_users} != set(USER_MAP):
            raise CommandError("Legacy user IDs do not match the expected mapping.")

        self.stdout.write(
            self.style.SUCCESS("Pre-migration checks passed.")
        )

        try:
            with transaction.atomic(using="default"):
                self.migrate_users(legacy, target)

                for table in CORE_TABLES:
                    self.copy_table(legacy, target, table)

                self.update_sequences(target)

                self.verify_counts(legacy, target)

                if dry_run:
                    raise DryRunComplete()

        except DryRunComplete:
            self.stdout.write(
                self.style.SUCCESS(
                    "DRY RUN PASSED. All inserted records were rolled back. "
                    "Neon has not been changed."
                )
            )
            return

        self.stdout.write(
            self.style.SUCCESS(
                "Migration completed successfully."
            )
        )

    def check_admin(self, target):
        with target.cursor() as cursor:
            cursor.execute(
                "SELECT id, username, is_superuser, is_staff "
                "FROM auth_user WHERE id = 1"
            )
            admin = cursor.fetchone()

        if not admin or admin[1] != "ansarkp":
            raise CommandError("Expected Neon admin account was not found.")

        if not admin[2] or not admin[3]:
            raise CommandError("Neon admin permissions are incorrect.")

        self.stdout.write("Existing Neon admin verified.")

    def check_empty_tables(self, target):
        with target.cursor() as cursor:
            for table in CORE_TABLES:
                cursor.execute(
                    f'SELECT COUNT(*) FROM "{table}"'
                )
                count = cursor.fetchone()[0]

                if count:
                    raise CommandError(
                        f"{table} is not empty ({count} records). "
                        "Migration stopped to prevent duplicates."
                    )

            cursor.execute(
                "SELECT COUNT(*) FROM auth_user WHERE id <> 1"
            )
            extra_users = cursor.fetchone()[0]

        if extra_users:
            raise CommandError(
                "Unexpected additional Neon users found."
            )

    def migrate_users(self, legacy, target):
        columns = [
            "id",
            "password",
            "last_login",
            "is_superuser",
            "username",
            "last_name",
            "email",
            "is_staff",
            "is_active",
            "date_joined",
            "first_name",
        ]

        quoted = ", ".join(f'"{c}"' for c in columns)
        placeholders = ", ".join(["%s"] * len(columns))

        with legacy.cursor() as source, target.cursor() as destination:
            source.execute(
                "SELECT " + quoted + " FROM auth_user ORDER BY id"
            )

            for row in source.fetchall():
                old_id = row[0]

                if old_id == 2:
                    self.stdout.write(
                        "Preserving existing Neon admin for legacy user 2."
                    )
                    continue

                values = list(row)
                values[0] = USER_MAP[old_id]

                destination.execute(
                    f'INSERT INTO auth_user ({quoted}) '
                    f'VALUES ({placeholders})',
                    values,
                )

                self.stdout.write(
                    f"Transferred user {row[4]}: {old_id} -> {values[0]}"
                )

    def copy_table(self, legacy, target, table):
        quote = target.ops.quote_name

        with legacy.cursor() as source:
            source.execute(f"SELECT * FROM {quote(table)}")
            columns = [item[0] for item in source.description]
            rows = source.fetchall()

        if not rows:
            self.stdout.write(f"{table}: 0 records")
            return

        placeholders = ", ".join(["%s"] * len(columns))
        column_sql = ", ".join(quote(c) for c in columns)

        sql = (
            f"INSERT INTO {quote(table)} "
            f"({column_sql}) VALUES ({placeholders})"
        )

        with target.cursor() as destination:
            for row in rows:
                values = list(row)
                record = dict(zip(columns, values))

                # Remap all foreign keys pointing to auth_user.
                for column in [
                    "user_id",
                    "actor_id",
                    "customer_id",
                ]:
                    if column in record and record[column] is not None:
                        record[column] = USER_MAP[record[column]]

                # Convert SQLite TEXT JSON into PostgreSQL JSONB.
                if table == "core_payment":
                    raw_event = record.get("raw_event")
                    if isinstance(raw_event, str) and raw_event:
                        record["raw_event"] = Jsonb(
                            json.loads(raw_event)
                        )

                values = [record[column] for column in columns]

                destination.execute(sql, values)

        self.stdout.write(
            self.style.SUCCESS(f"{table}: {len(rows)} records copied")
        )

    def update_sequences(self, target):
        tables = ["auth_user"] + CORE_TABLES

        with target.cursor() as cursor:
            for table in tables:
                cursor.execute(
                    "SELECT setval("
                    "pg_get_serial_sequence(%s, 'id'), "
                    "COALESCE((SELECT MAX(id) FROM "
                    + target.ops.quote_name(table)
                    + "), 1), "
                    "EXISTS(SELECT 1 FROM "
                    + target.ops.quote_name(table)
                    + ")"
                    ")",
                    [table],
                )

    def verify_counts(self, legacy, target):
        with legacy.cursor() as source, target.cursor() as destination:
            for table in CORE_TABLES:
                source.execute(
                    f'SELECT COUNT(*) FROM "{table}"'
                )
                expected = source.fetchone()[0]

                destination.execute(
                    f'SELECT COUNT(*) FROM "{table}"'
                )
                actual = destination.fetchone()[0]

                if expected != actual:
                    raise CommandError(
                        f"Count mismatch in {table}: "
                        f"legacy={expected}, Neon={actual}"
                    )

        self.stdout.write(
            self.style.SUCCESS("All core table counts verified.")
        )
