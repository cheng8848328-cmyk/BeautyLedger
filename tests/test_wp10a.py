"""Offline tests for the synthetic guard and migration runner."""

from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
from secrets import token_hex
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from pymysql import OperationalError

from app import work_db
from app.work_db import DatabaseUnavailable, TestDatabaseConfigurationError, WorkSettings
from app.work_migrations import (
    ADOPTED_HISTORY, CONTROL_SHAPES, LEGACY_HISTORY, MIGRATIONS, MigrationError,
    apply_migrations, enter_maintenance, load_migrations, read_status,
)


UUID = "00000000-0000-0000-0000-000000000001"


class DatabaseGuardTests(unittest.TestCase):
    def setUp(self):
        self.environment = {
            "BL1_ENV": "work-test", "BL1_TEST_MYSQL_DATABASE": "beautyledger_test",
            "BL1_TEST_MYSQL_PORT": "43131", "BL1_TEST_MYSQL_USER": "bl1_test_runtime",
            "BL1_TEST_MYSQL_PASSWORD": token_hex(16), "BL1_TEST_MYSQL_CA": __file__,
            "BL1_TEST_DB_MARKER": token_hex(16), "BL1_TEST_WORK_ORIGIN": "https://127.0.0.1:43132",
            "BL1_TEST_MYSQL_SERVER_UUID": UUID, "BL1_TEST_MIGRATION_USER": "bl1_test_operator",
            "BL1_TEST_MIGRATION_PASSWORD": token_hex(16),
        }
        with patch.dict(os.environ, self.environment, clear=True):
            self.settings = WorkSettings.from_test_environ(migration=True)

    def test_explicit_test_settings_are_accepted_for_both_accounts(self):
        with patch.dict(os.environ, self.environment, clear=True):
            self.assertEqual(WorkSettings.from_environ().username, "bl1_test_runtime")
            self.assertEqual(WorkSettings.from_test_environ(migration=True), self.settings)
        self.assertNotIn(self.settings.password, repr(self.settings))
        self.assertNotIn(self.settings.marker, repr(self.settings))

    def test_missing_config_never_falls_back_to_development(self):
        environment = {"BL1_ENV": "work-test", "BL1_MYSQL_DATABASE": "beautyledger_dev"}
        with patch.dict(os.environ, environment, clear=True), patch.object(work_db, "connect") as connect:
            with self.assertRaisesRegex(TestDatabaseConfigurationError, "BL1_TEST_MYSQL_DATABASE"):
                WorkSettings.from_test_environ(migration=True)
        connect.assert_not_called()

    def test_unsafe_database_names_are_rejected_before_connect(self):
        for name in ("beautyledger", "beautyledger_prod", "beautyledger_test_production"):
            with self.subTest(name=name), patch.dict(os.environ, {**self.environment,
                                                              "BL1_TEST_MYSQL_DATABASE": name}, clear=True):
                with self.assertRaisesRegex(TestDatabaseConfigurationError, name):
                    WorkSettings.from_test_environ()

    def test_a_development_settings_object_cannot_enter_destructive_fixture(self):
        development = replace(self.settings, environment="work-development", database="beautyledger_dev",
                              test_server_uuid=None)
        with patch.object(work_db, "connect") as connect:
            with self.assertRaisesRegex(TestDatabaseConfigurationError, "beautyledger_dev"):
                with work_db.synthetic_test_transaction(development):
                    self.fail("Fixture ran against development.")
        connect.assert_not_called()

    def test_env_test_claim_does_not_allow_development_database(self):
        with patch.dict(os.environ, {**self.environment, "BL1_TEST_MYSQL_DATABASE": "beautyledger_dev"}, clear=True):
            with self.assertRaisesRegex(TestDatabaseConfigurationError, "beautyledger_dev"):
                WorkSettings.from_test_environ()
        with patch.dict(os.environ, {**self.environment, "BL1_ENV": "test"}, clear=True):
            with self.assertRaisesRegex(TestDatabaseConfigurationError, "BL1_ENV=work-test"):
                WorkSettings.from_test_environ()

    def test_missing_server_uuid_or_operator_credentials_are_rejected(self):
        for key in ("BL1_TEST_MYSQL_SERVER_UUID", "BL1_TEST_MIGRATION_PASSWORD"):
            with self.subTest(key=key), patch.dict(os.environ, self.environment, clear=True):
                del os.environ[key]
                with self.assertRaisesRegex(TestDatabaseConfigurationError, key):
                    WorkSettings.from_test_environ(migration=True)

    def session(self, *, server=None, marker=None):
        connection = Mock()
        connection.__enter__ = Mock(return_value=connection)
        connection.__exit__ = Mock(return_value=False)
        cursor = Mock()
        cursor.__enter__ = Mock(return_value=cursor)
        cursor.__exit__ = Mock(return_value=False)
        connection.cursor.return_value = cursor
        server_info = {"server_version": "8.4.13", "database_name": self.settings.database,
                       "server_uuid": UUID, "port": self.settings.port,
                       "account": self.settings.username + "@localhost"}
        migrations = load_migrations()
        controls = ("phase1_scope", "phase1_migration_state", "phase1_schema_versions", "phase1_migration_attempt")
        shapes = {name: CONTROL_SHAPES[name] for name in controls}
        for migration in migrations:
            if migration.ddl:
                shapes.update(migration.after)
        innodb = {"table_type": "BASE TABLE", "engine": "InnoDB"}
        schema_rows = [row for ddl in shapes.values() for row in (innodb, {"Create Table": ddl})]
        cursor.fetchone.side_effect = [{**server_info, **(server or {})},
                                       {"marker": marker if marker is not None else self.settings.marker},
                                       innodb, *schema_rows]
        cursor.fetchall.side_effect = [[dict(migrations[-1].identity, id=1, mode="open", updated_at=datetime(2026, 12, 3))],
                                       [applied(item) for item in migrations], []]
        return connection, cursor

    def test_actual_identity_mismatch_prevents_fixture_sql(self):
        for identity in ({"database_name": "beautyledger_dev"}, {"server_uuid": "unapproved"},
                         {"port": 43133}, {"account": "different@localhost"}):
            with self.subTest(fields=tuple(identity)):
                connection, cursor = self.session(server=identity)
                with patch.object(work_db, "connect", return_value=connection):
                    with self.assertRaises(DatabaseUnavailable):
                        with work_db.synthetic_test_transaction(self.settings):
                            self.fail("Fixture ran without server identity proof.")
                self.assertEqual(cursor.execute.call_count, 1)
                connection.commit.assert_not_called()

    def test_marker_is_checked_on_fixture_connection(self):
        connection, cursor = self.session(marker="other")
        with patch.object(work_db, "connect", return_value=connection):
            with self.assertRaisesRegex(DatabaseUnavailable, "marker mismatch"):
                with work_db.synthetic_test_transaction(self.settings):
                    self.fail("Fixture ran without a matching database marker.")
        self.assertEqual(cursor.execute.call_count, 2)
        connection.commit.assert_not_called()

    def test_destructive_fixture_can_run_after_live_identity_history_and_schema_checks(self):
        connection, cursor = self.session()
        with patch.object(work_db, "connect", return_value=connection) as connect:
            with work_db.synthetic_test_transaction(self.settings) as verified:
                verified.execute("DELETE FROM synthetic_fixture")
        connect.assert_called_once_with(self.settings)
        self.assertIn(("SHOW CREATE TABLE `service_records`",), [args.args for args in cursor.execute.call_args_list])
        self.assertEqual(cursor.execute.call_args_list[-1].args, ("DELETE FROM synthetic_fixture",))
        connection.commit.assert_called_once()


def applied(migration, **overrides):
    return {**migration.identity, "applied_at": datetime(2026, 12, 3), **overrides}


class MigrationDatabase:
    """Small fixture for committed history, transactional DML and implicit DDL commits."""

    def __init__(self):
        self.open = True
        self.history = None
        self.has_name = True
        self.attempt = None
        self.state = None
        self.tables = {"phase1_scope": CONTROL_SHAPES["phase1_scope"]}
        self.inserted = []
        self.writes = []
        self.ddl = {}
        self.fail_on = None
        self.statements = []

    def execute(self, sql, params=()):
        sql = " ".join(sql.split())
        self.statements.append(sql)
        self.rowcount = 1
        self.rows = []
        if sql == self.fail_on:
            raise OperationalError(999, "private driver details")
        if sql.startswith("SELECT IS_USED_LOCK"):
            self.rows = [{"owns_migration_lock": 1}]
        elif sql.startswith(("SELECT version, name,", "SELECT version, NULL AS name")):
            if self.history is None:
                raise OperationalError(1146, "missing history")
            if not self.has_name and "NULL AS name" not in sql:
                raise OperationalError(1054, "legacy columns")
            self.rows = [dict(row, name=row.get("name")) for row in self.history]
        elif sql.startswith("SELECT slot, version, name, checksum"):
            if "phase1_migration_attempt" not in self.tables:
                raise OperationalError(1146, "missing attempt table")
            self.rows = [dict(self.attempt, slot=1)] if self.attempt else []
        elif sql.startswith("SELECT id, version, name, checksum, mode"):
            if "phase1_migration_state" not in self.tables:
                raise OperationalError(1146, "missing state")
            self.rows = [dict(self.state)] if self.state else []
        elif sql.startswith("CREATE TABLE phase1_migration_state"):
            self.tables["phase1_migration_state"] = CONTROL_SHAPES["phase1_migration_state"]
        elif sql.startswith("INSERT INTO phase1_migration_state"):
            self.writes.append(lambda: setattr(self, "state", dict(
                zip(("version", "name", "checksum"), params), id=1, mode="maintenance", updated_at=datetime(2026, 12, 3))))
        elif sql.startswith("UPDATE phase1_migration_state SET version"):
            self.writes.append(lambda: self.state.update(zip(("version", "name", "checksum"), params)))
        elif sql.startswith("UPDATE phase1_migration_state SET mode"):
            mode = "maintenance" if "SET mode='maintenance'" in sql else "open"
            self.writes.append(lambda: self.state.update(mode=mode))
        elif sql.startswith("SELECT TABLE_TYPE"):
            if params[0] in self.tables:
                self.rows = [{"table_type": "BASE TABLE", "engine": "InnoDB"}]
        elif sql.startswith("SELECT 1 FROM"):
            if sql.split()[3].strip(chr(96)) not in self.tables:
                raise OperationalError(1146, "missing table")
        elif sql.startswith("SHOW CREATE TABLE"):
            self.rows = [{"Create Table": self.tables[sql.split()[-1].strip(chr(96))]}]
        elif sql.startswith("CREATE TABLE phase1_schema_versions"):
            self.history = []
            self.tables["phase1_schema_versions"] = CONTROL_SHAPES["phase1_schema_versions"]
        elif sql.startswith("ALTER TABLE phase1_schema_versions"):
            self.has_name = True
            self.tables["phase1_schema_versions"] = ADOPTED_HISTORY
            for row in self.history:
                row["name"] = "001_work"
        elif sql.startswith("CREATE TABLE phase1_migration_attempt"):
            self.tables["phase1_migration_attempt"] = CONTROL_SHAPES["phase1_migration_attempt"]
        elif sql.startswith("INSERT INTO phase1_migration_attempt"):
            self.writes.append(lambda: setattr(self, "attempt", dict(zip(("version", "name", "checksum"), params))))
        elif sql.startswith("DELETE FROM phase1_migration_attempt"):
            self.writes.append(lambda: setattr(self, "attempt", None))
        elif sql.startswith("INSERT INTO phase1_schema_versions"):
            self.writes.append(lambda: self.history.append(dict(zip(("version", "name", "checksum"), params),
                                                              applied_at=datetime(2026, 12, 3))))
        elif sql in self.ddl:
            self.commit()
            table, columns = self.ddl[sql]
            self.tables.setdefault(table, columns)
        elif sql.startswith("INSERT INTO roles"):
            self.writes.append(lambda: self.inserted.append(sql))
        else:
            raise AssertionError("Unexpected fixture query: " + sql)

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def commit(self):
        for write in self.writes:
            write()
        self.writes.clear()

    def rollback(self):
        self.writes.clear()


class MigrationRunnerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.first = self.directory / "001_work.sql"
        self.first.write_bytes((MIGRATIONS / self.first.name).read_bytes())
        contract = self.directory / "001_work.schema.json"
        contract.write_bytes((MIGRATIONS / contract.name).read_bytes())
        self.db = MigrationDatabase()
        self.migrations = load_migrations(self.directory)
        base = self.migrations[0]
        self.first_ddl = [" ".join(statement.split()) for statement in base.statements]
        self.db.ddl.update(zip(self.first_ddl, base.after.items()))

    def add_sql(self, version, sql, contract=None):
        path = self.directory / f"{version:03}_synthetic.sql"
        path.write_text(sql, encoding="utf-8")
        if contract:
            path.with_suffix(".schema.json").write_text(json.dumps(contract), encoding="utf-8")
        return path

    def status(self):
        return read_status(self.db, load_migrations(self.directory))

    def run_migrations(self):
        migrations = load_migrations(self.directory)
        status = read_status(self.db, migrations)
        if status.pending and status.mode == "open":
            enter_maintenance(self.db, self.db, migrations)
        return apply_migrations(self.db, self.db, migrations)

    def test_fresh_database_status_is_read_only_then_001_applies(self):
        before = self.status()
        self.assertEqual(before.version, 0)
        self.assertEqual([m.name for m in before.pending], ["001_work"])
        self.assertIsNone(self.db.history)
        result = self.run_migrations()
        self.assertEqual(result.version, 1)
        self.assertEqual([r["name"] for r in self.db.history], ["001_work"])
        self.assertEqual(self.db.history[0]["checksum"], self.migrations[0].checksum)
        self.assertIsInstance(self.db.history[0]["applied_at"], datetime)

    def test_second_run_uses_history_without_repeating_001(self):
        self.run_migrations()
        self.db.statements.clear()
        self.assertEqual(self.run_migrations().version, 1)
        self.assertFalse(set(self.first_ddl) & set(self.db.statements))
        self.assertEqual(len(self.db.history), 1)

    def test_existing_v1_history_keeps_timestamp_and_gains_name(self):
        self.run_migrations()
        applied_time = self.db.history[0]["applied_at"]
        self.db.has_name = False
        self.db.tables["phase1_schema_versions"] = LEGACY_HISTORY
        self.db.history[0].pop("name")
        del self.db.tables["phase1_migration_state"]
        self.db.state = None
        self.assertEqual(self.status().version, 1)
        self.assertFalse(self.db.has_name)
        self.db.statements.clear()
        enter_maintenance(self.db, self.db, self.migrations, adopt_legacy=True)
        self.assertEqual(self.run_migrations().version, 1)
        self.assertFalse(set(self.first_ddl) & set(self.db.statements))
        self.assertEqual(self.db.history[0]["name"], "001_work")
        self.assertEqual(self.db.history[0]["applied_at"], applied_time)

    def test_002_pending_and_only_002_executes(self):
        self.run_migrations()
        self.add_sql(2, "INSERT INTO roles(role) VALUES ('wp10a;fixture');")
        self.assertEqual([m.name for m in self.status().pending], ["002_synthetic"])
        self.db.statements.clear()
        self.assertEqual(self.run_migrations().version, 2)
        self.assertFalse(set(self.first_ddl) & set(self.db.statements))
        self.assertEqual(len(self.db.inserted), 1)

    def test_unknown_version_and_gap_are_rejected_without_writes(self):
        self.add_sql(2, "INSERT INTO roles(role) VALUES ('two');")
        self.add_sql(3, "INSERT INTO roles(role) VALUES ('three');")
        migrations = load_migrations(self.directory)
        for row, reason in ((applied(migrations[2], version=999), "Unknown schema version 999"),
                            (applied(migrations[2]), "history has a gap")):
            with self.subTest(reason=reason):
                self.db.history = [applied(migrations[0]), row]
                self.db.statements.clear()
                with self.assertRaisesRegex(MigrationError, reason):
                    self.run_migrations()
                self.assertTrue(all(sql.startswith("SELECT") for sql in self.db.statements))

    def test_invalid_numbering_and_implicit_commit_are_rejected(self):
        path = self.add_sql(3, "INSERT INTO roles(role) VALUES ('three');")
        with self.assertRaisesRegex(MigrationError, "consecutively"):
            self.status()
        path.unlink()
        self.add_sql(2, "INSERT INTO roles(role) VALUES ('two');\n-- statement\nCOMMIT;")
        with self.assertRaisesRegex(MigrationError, "transactional"):
            self.status()

    def test_applied_file_edit_or_rename_fails_closed(self):
        self.run_migrations()
        path = self.add_sql(2, "INSERT INTO roles(role) VALUES ('two');")
        self.run_migrations()
        path.write_text("INSERT INTO roles(role) VALUES ('modified');", encoding="utf-8")
        with self.assertRaisesRegex(MigrationError, "identity or checksum mismatch"):
            self.status()
        path.write_text("INSERT INTO roles(role) VALUES ('two');", encoding="utf-8")
        path.rename(path.with_name("002_renamed.sql"))
        with self.assertRaisesRegex(MigrationError, "identity or checksum mismatch"):
            self.status()

    def test_failed_transaction_does_not_publish_and_retry_does_not_repeat_001(self):
        self.run_migrations()
        self.add_sql(2, "INSERT INTO roles(role) VALUES ('one');\n-- statement\n"
                        "INSERT INTO roles(role) VALUES ('two');")
        self.db.fail_on = "INSERT INTO roles(role) VALUES ('two')"
        with self.assertRaisesRegex(MigrationError, "002_synthetic failed") as error:
            self.run_migrations()
        self.assertNotIn("private driver details", str(error.exception))
        self.assertEqual(self.status().version, 1)
        self.assertEqual(self.db.inserted, [])
        self.db.fail_on = None
        self.db.statements.clear()
        self.assertEqual(self.run_migrations().version, 2)
        self.assertEqual(len(self.db.inserted), 2)
        self.assertFalse(set(self.first_ddl) & set(self.db.statements))

    def test_interrupted_001_is_pending_and_can_finish(self):
        self.db.fail_on = self.first_ddl[3]
        with self.assertRaisesRegex(MigrationError, "001_work failed"):
            self.run_migrations()
        self.assertEqual(self.status().version, 0)
        self.assertEqual(self.status().interrupted.name, "001_work")
        self.assertIn("roles", self.db.tables)
        self.db.fail_on = None
        self.assertEqual(self.run_migrations().version, 1)
        self.assertIsNone(self.status().interrupted)

    def test_unrecorded_legacy_tables_cannot_be_adopted(self):
        self.db.tables["roles"] = "unexpected"
        with self.assertRaisesRegex(MigrationError, "schema contract mismatch"):
            self.run_migrations()
        self.assertEqual(self.status().version, 0)

    def test_interrupted_ddl_verified_after_restart_without_reexecuting(self):
        self.run_migrations()
        ddl = "CREATE TABLE synthetic_fixture (id INT PRIMARY KEY) ENGINE=InnoDB"
        definition = "CREATE TABLE synthetic_fixture (\n  id INT PRIMARY KEY\n) ENGINE=InnoDB"
        contract = {"before": {"synthetic_fixture": None}, "after": {"synthetic_fixture": definition}}
        path = self.add_sql(2, ddl + ";", contract)
        self.db.ddl[ddl] = ("synthetic_fixture", definition)
        self.db.fail_on = "INSERT INTO phase1_schema_versions(version, name, checksum) VALUES (%s, %s, %s)"
        with self.assertRaisesRegex(MigrationError, "002_synthetic failed"):
            self.run_migrations()
        self.assertIn("synthetic_fixture", self.db.tables)
        self.assertEqual(self.status().version, 1)
        self.assertEqual(self.status().interrupted.name, "002_synthetic")
        verification = path.with_suffix(".schema.json")
        changed = {"before": contract["before"], "after": {"synthetic_fixture": definition.replace("INT", "BIGINT")}}
        verification.write_text(json.dumps(changed), encoding="utf-8")
        with self.assertRaisesRegex(MigrationError, "Interrupted migration identity"):
            self.status()
        verification.write_text(json.dumps(contract), encoding="utf-8")
        self.db.fail_on = None
        self.db.statements.clear()
        self.assertEqual(self.run_migrations().version, 2)
        self.assertNotIn(ddl, self.db.statements)
        self.assertIsNone(self.status().interrupted)
