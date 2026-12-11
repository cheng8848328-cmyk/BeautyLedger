"""Data-only Work backups and restores under distinct database identities."""

import argparse
from base64 import b64decode, b64encode
from dataclasses import replace
from datetime import date, timedelta, time
from decimal import Decimal
from graphlib import TopologicalSorter
from hashlib import sha256
import json
import os
from pathlib import Path
import re

import pymysql

from . import work_db, work_migrations as migrations, work_restore


GATE = "phase1_migration_state"
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024


def _tables(catalog):
    business = {table for migration in catalog for table in migration.after}
    return business | (set(migrations.CONTROL_SHAPES) - {"phase1_scope"})


def _encode(value):
    if isinstance(value, bytes):
        return {"binary": b64encode(value).decode("ascii")}
    if isinstance(value, (date, time, timedelta, Decimal)):
        return str(value)
    return value


def _decode(value):
    if isinstance(value, dict) and set(value) == {"binary"} and isinstance(value["binary"], str):
        return b64decode(value["binary"], validate=True)
    if value is None or isinstance(value, (str, int, float)):
        return value
    raise migrations.MigrationError("The restore archive contains an unsupported value.")


def _identifier(name):
    if not re.fullmatch(r"[a-z_][a-z_0-9]*", name):
        raise migrations.MigrationError("The restore archive contains an invalid identifier.")
    return f"`{name}`"


def export_archive(runtime, path):
    catalog = migrations.load_migrations()
    with work_db.work_transaction(runtime) as cursor:
        identity = work_db.check_scope(cursor, runtime)
        tables = {}
        for table in sorted(_tables(catalog)):
            cursor.execute(f"SELECT * FROM {_identifier(table)}")
            tables[table] = [{name: _encode(value) for name, value in row.items()} for row in cursor.fetchall()]
    archive = {"format": 1, "target": work_restore.target(identity),
               "catalog": work_restore.catalog_fingerprint(catalog), "tables": tables}
    with path.open("x", encoding="utf-8") as stream:
        json.dump(archive, stream, ensure_ascii=True, allow_nan=False)


def _read_archive(path, catalog):
    with path.open("rb") as stream:
        data = stream.read(MAX_ARCHIVE_BYTES + 1)
    if len(data) > MAX_ARCHIVE_BYTES:
        raise migrations.MigrationError("The restore archive exceeds the data-only import limit.")
    archive = json.loads(data)
    if (not isinstance(archive, dict) or archive.get("format") != 1
            or archive.get("catalog") != work_restore.catalog_fingerprint(catalog)
            or not isinstance(archive.get("tables"), dict) or set(archive["tables"]) != _tables(catalog)):
        raise migrations.MigrationError("The restore archive does not match the current catalog.")
    return archive, sha256(data).hexdigest()


def _restore_account(operator, runtime):
    user = os.environ.get("BL1_RESTORE_MYSQL_USER", "")
    password = os.environ.get("BL1_RESTORE_MYSQL_PASSWORD", "")
    if user in {"", operator.username, runtime.username} or not password:
        raise migrations.MigrationError("A distinct restore identity is required.")
    return replace(operator, username=user, password=password)


def _replace_rows(cursor, tables):
    dependencies = {table: set() for table in tables}
    cursor.execute("""SELECT TABLE_NAME AS child, REFERENCED_TABLE_NAME AS parent
        FROM information_schema.KEY_COLUMN_USAGE WHERE TABLE_SCHEMA=DATABASE()
        AND REFERENCED_TABLE_SCHEMA=DATABASE()""")
    for row in cursor.fetchall():
        if row["child"] in tables:
            if row["parent"] not in tables:
                raise migrations.MigrationError("The restore archive has an unmanaged table dependency.")
            dependencies[row["child"]].add(row["parent"])
    order = tuple(TopologicalSorter(dependencies).static_order())
    columns = {}
    for table in order:
        cursor.execute(f"SELECT * FROM {_identifier(table)} LIMIT 0")
        columns[table] = [item[0] for item in cursor.description]
        rows = tables[table]
        if (not isinstance(rows, list) or
                any(not isinstance(row, dict) or set(row) != set(columns[table]) for row in rows)):
            raise migrations.MigrationError("The restore archive contains unexpected columns.")
    for table in reversed(order):
        cursor.execute(f"DELETE FROM {_identifier(table)}")
    for table in order:
        keys = columns[table]
        if tables[table]:
            parameters = [tuple(_decode(row[key]) if table != GATE or key != "mode" else "maintenance" for key in keys)
                          for row in tables[table]]
            names = ", ".join(map(_identifier, keys))
            markers = ", ".join(["%s"] * len(keys))
            cursor.executemany(f"INSERT INTO {_identifier(table)} ({names}) VALUES ({markers})", parameters)


def execute_restore(operator, path):
    runtime = work_db._recovery_accounts(operator)
    restore = _restore_account(operator, runtime)
    catalog = migrations.load_migrations()
    archive, digest = _read_archive(path, catalog)
    with work_restore.writer(operator.restore_directory):
        with work_db.connect(operator) as connection, connection.cursor() as cursor:
            identity = work_db.check_scope(cursor, operator)
            work_restore.restore_role_grants(cursor, operator.database, "approver", ())
        if archive.get("target") != work_restore.target(identity):
            raise migrations.MigrationError("The restore archive targets a different database.")
        record = work_restore.record_import(operator.restore_directory, identity, digest)
        work_db.migration_maintenance(operator)
        with work_db.connect(restore) as connection, connection.cursor() as cursor:
            importer = work_db.check_scope(cursor, restore)
            if work_restore.target(importer) != record["target"]:
                raise migrations.MigrationError("Restore connection targets a different database.")
            work_restore.restore_role_grants(cursor, operator.database, "importer", _tables(catalog))
            migrations.lock_migrations(cursor, operator.database)
            connection.rollback()
            if work_restore.current_record(operator.restore_directory, identity) != record:
                raise migrations.MigrationError("The restore hold changed before import.")
            status = migrations.read_status(cursor, catalog)
            if status.mode != "maintenance" or status.pending or status.interrupted:
                raise migrations.MigrationError("Restore requires a drained database on the current catalog.")
            migrations.verify_control_schema(cursor, status)
            migrations._verify_applied_schema(cursor, catalog)
            _replace_rows(cursor, archive["tables"])
            restored = migrations.read_status(cursor, catalog)
            if restored.mode != "maintenance" or restored.pending or restored.interrupted:
                raise migrations.MigrationError("The restored migration history is incomplete.")
            connection.commit()
        work_restore.imported(operator.restore_directory, identity, record)
        return record["generation"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("export", "restore"))
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "export":
            export_archive(work_db.WorkSettings.from_environ(), args.archive)
        else:
            operation = execute_restore(work_db.WorkSettings.from_environ(migration=True), args.archive)
            print(json.dumps({"operation": operation, "state": "imported", "hold": "active"}))
    except pymysql.MySQLError as error:
        raise SystemExit(f"Restore command failed (MySQL {error.args[0]}).") from None
    except (work_db.DatabaseUnavailable, migrations.MigrationError, OSError, ValueError) as error:
        if isinstance(error, (work_db.DatabaseUnavailable, migrations.MigrationError)):
            raise SystemExit(str(error)) from None
        raise SystemExit("Restore command failed validating the archive or durable state.") from None


if __name__ == "__main__":
    main()
