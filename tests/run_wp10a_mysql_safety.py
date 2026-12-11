"""Explicit WP10a integration runner and owned, disposable MySQL 8.4 fixture."""

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
import configparser
from contextlib import contextmanager
from dataclasses import replace
import io
import json
import os
from pathlib import Path
from secrets import token_hex
import shutil
import socket
import subprocess
import sys
import tempfile
from threading import Event
import time
import unittest
from unittest.mock import patch

import httpx
import pymysql
from pymysql.cursors import DictCursor

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

from app import work_db, work_seed
from app.work_mfa_policy import issue_owner_bootstrap
from app.work_migrations import MIGRATIONS, STATE_ERROR, MigrationError, load_migrations

HOST = "127.0.0.1"
DATABASE = "beautyledger_test"
RUNTIME = "bl1_wp_test_runtime"
OPERATOR = "bl1_wp_test_operator"
PREFIX = "beautyledger-wp10a-"
WINDOW_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
FIXTURE_DDL_TIMEOUT = 30
RECORD_INSERT_COLUMNS = (
    "id", "store_id", "membership_id", "employee_id", "business_date", "service_id", "service_name",
    "original_price_cents", "amount_cents", "second_employee_id", "discount_cents", "gift_reason",
    "booking_reference", "note", "status", "created_by", "updated_by",
)
RECORD_UPDATE_COLUMNS = (
    "business_date", "service_id", "service_name", "original_price_cents", "amount_cents",
    "second_employee_id", "discount_cents", "gift_reason", "booking_reference", "note",
    "revision", "updated_by", "updated_at", "status", "submitted_at",
)


def reserve_port():
    with socket.socket() as reserve:
        reserve.bind((HOST, 0))
        port = reserve.getsockname()[1]
    if port == 3306:
        raise RuntimeError("Refusing the standard MySQL port.")
    return port


def checked_temp(path, parent):
    if path.resolve(strict=True) != path or path.parent != parent or not path.name.startswith(PREFIX):
        raise RuntimeError("Refusing an unowned scratch path.")


class PrivateMySQL:
    def __init__(self, temp, mysqld, openssl, node):
        self.temp, self.mysqld, self.openssl, self.node = temp, mysqld, openssl, node
        self.data = temp / "data"
        self.restore_directory = temp / "restore-state"
        self.restore_directory.mkdir()
        self.cert, self.key, self.init = (temp / name for name in ("server.pem", "key.pem", "init.sql"))
        self.pid_file = temp / "mysql.pid"
        self.port = reserve_port()
        self.web_port = reserve_port()
        if self.port == self.web_port:
            raise RuntimeError("The MySQL and browser ports must be distinct.")
        self.origin = f"https://{HOST}:{self.web_port}"
        self.db_passwords = {name: token_hex(24) for name in ("root", RUNTIME, OPERATOR)}
        self.marker = token_hex(16)
        self.mfa_key = token_hex(32)
        fixture = json.loads((PROJECT / "app/fixtures/v2-ledgers.json").read_text(encoding="utf-8"))
        accounts = ["demo-owner", "demo-manager"]
        accounts.extend(f"demo-{employee['id']}" for store in fixture for employee in store["employees"])
        self.account_passwords = {name: token_hex(20) for name in accounts}
        self.process = self.admin = None
        self.verified = False

    def redact(self, message):
        for value in (*self.db_passwords.values(), self.marker, self.mfa_key, *self.account_passwords.values()):
            message = message.replace(value, "[redacted]")
        return message

    def command(self, args, *, timeout=30, env=None):
        return subprocess.run(args, cwd=PROJECT, text=True, encoding="utf-8", errors="replace",
                              capture_output=True, timeout=timeout, creationflags=WINDOW_FLAGS, env=env)

    def _initialize(self):
        self.data.mkdir()
        if self.data.resolve(strict=True) != self.data or any(self.data.iterdir()):
            raise RuntimeError("Refusing a pre-existing MySQL data directory.")
        args = [str(self.mysqld), "--no-defaults", f"--basedir={self.mysqld.parent.parent}",
                f"--datadir={self.data}", f"--log-error={self.temp / 'mysql.log'}",
                "--mysqlx=0", "--skip-log-bin"]
        cert = self.command([str(self.openssl), "req", "-x509", "-newkey", "rsa:2048", "-sha256",
                             "-days", "1", "-nodes", "-keyout", str(self.key), "-out", str(self.cert),
                             "-subj", f"/CN={HOST}", "-addext", f"subjectAltName=IP:{HOST}"])
        if cert.returncode or self.command([*args, "--initialize-insecure"], timeout=90).returncode:
            raise RuntimeError("Failed to provision the disposable certificate or MySQL data directory.")
        root = self.db_passwords["root"]
        self.init.write_text("\n".join([
            f"ALTER USER 'root'@'localhost' IDENTIFIED BY '{root}';",
            *(f"CREATE USER '{user}'@'localhost' IDENTIFIED BY '{self.db_passwords[user]}' REQUIRE SSL;"
              for user in (RUNTIME, OPERATOR)),
        ]) + "\n", encoding="ascii")
        auto = configparser.ConfigParser()
        auto.read(self.data / "auto.cnf", encoding="utf-8")
        self.uuid = auto["auto"]["server-uuid"]
        return args

    def start(self):
        args = self._initialize()
        if os.name == "nt":
            # Own the serving process directly so forced teardown cannot leave a child behind.
            args.append("--no-monitor")
        self.process = subprocess.Popen(
            [*args, f"--bind-address={HOST}", f"--port={self.port}", f"--pid-file={self.pid_file}",
             "--require-secure-transport=ON", f"--ssl-ca={self.cert}", f"--ssl-cert={self.cert}",
             f"--ssl-key={self.key}", f"--init-file={self.init}"],
            cwd=self.temp, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=WINDOW_FLAGS,
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and self.process.poll() is None:
            try:
                self.admin = pymysql.connect(
                    host=HOST, port=self.port, user="root", password=self.db_passwords["root"],
                    ssl_ca=str(self.cert), ssl_verify_cert=True, ssl_verify_identity=True,
                    # This test-only connection also performs scratch database DDL on hosted Windows.
                    connect_timeout=1, read_timeout=FIXTURE_DDL_TIMEOUT, cursorclass=DictCursor, autocommit=True,
                )
                break
            except pymysql.OperationalError:
                time.sleep(0.2)
        if self.admin is None:
            raise RuntimeError("Disposable MySQL did not accept the pinned TLS identity.")
        if self.pid_file.read_text(encoding="ascii").strip() != str(self.process.pid):
            raise RuntimeError("The scratch PID file does not match the owned MySQL process.")
        with self.admin.cursor() as cursor:
            self._verify_owner(cursor)
        self.verified = True
        self.init.unlink()
        print(f"DISPOSABLE_MYSQL_IDENTITY=PASS host={HOST} port={self.port} database={DATABASE}", flush=True)

    def _verify_owner(self, cursor):
        if self.process.poll() is not None:
            raise RuntimeError("The owned MySQL process has exited.")
        cursor.execute("SELECT @@server_uuid AS uuid, @@port AS port, @@datadir AS data_dir")
        connection = cursor.fetchone()
        if (connection["uuid"] != self.uuid or connection["port"] != self.port
                or Path(connection["data_dir"]).resolve(strict=True) != self.data):
            raise RuntimeError("Disposable MySQL process or data directory identity differs.")

    def close(self):
        try:
            if self.admin is not None:
                try:
                    if self.admin.open and self.verified and self.process.poll() is None:
                        with self.admin.cursor() as cursor:
                            self._verify_owner(cursor)
                            cursor.execute("SHUTDOWN")
                finally:
                    if self.admin.open:
                        self.admin.close()
        finally:
            if self.process is not None and self.process.poll() is None:
                try:
                    self.process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    self.process.terminate()
                    self.process.wait(timeout=5)

    def environment(self):
        return dict(
            BL1_ENV="work-test", BL1_TEST_MYSQL_DATABASE=DATABASE, BL1_TEST_MYSQL_PORT=str(self.port),
            BL1_TEST_MYSQL_USER=RUNTIME, BL1_TEST_MYSQL_PASSWORD=self.db_passwords[RUNTIME],
            BL1_TEST_MYSQL_CA=str(self.cert), BL1_TEST_DB_MARKER=self.marker, BL1_TEST_WORK_ORIGIN=self.origin,
            BL1_TEST_MYSQL_SERVER_UUID=self.uuid, BL1_TEST_MIGRATION_USER=OPERATOR,
            BL1_TEST_MIGRATION_PASSWORD=self.db_passwords[OPERATOR],
            BL1_TEST_ACCOUNT_PASSWORDS=json.dumps(self.account_passwords), BL1_TEST_PYTHON=sys.executable,
            BL1_TEST_WEB_CERT=str(self.cert), BL1_TEST_WEB_KEY=str(self.key),
            BL1_RESTORE_DIRECTORY=str(self.restore_directory),
            BL1_MFA_KEY=self.mfa_key, BL1_MFA_KEY_ID="synthetic",
        )

    @contextmanager
    def sql(self):
        if not self.verified:
            raise RuntimeError("The scratch instance has no verified owner.")
        with self.admin.cursor() as cursor:
            self._verify_owner(cursor)
            cursor.execute(f"USE {DATABASE}")
            yield cursor

    def version_one_catalog(self, name):
        return self.catalog_through(name, 1)

    def catalog_through(self, name, version):
        catalog = self.temp / name
        catalog.mkdir()
        for number in range(1, version + 1):
            for path in MIGRATIONS.glob(f"{number:03d}_*"):
                shutil.copyfile(path, catalog / path.name)
        return catalog

    def reset(self, *, migrate=True, seed=False, directory=MIGRATIONS):
        with self.admin.cursor() as cursor:
            self._verify_owner(cursor)
            # Dropping the schema leaves grants on the account, including obsolete columns.
            cursor.execute(f"REVOKE ALL PRIVILEGES, GRANT OPTION FROM '{RUNTIME}'@'localhost'")
            cursor.execute(f"SHOW GRANTS FOR '{RUNTIME}'@'localhost'")
            remaining = [next(iter(row.values())) for row in cursor.fetchall()]
            cursor.execute("SELECT @@GLOBAL.mandatory_roles AS mandatory_roles")
            if remaining != [f"GRANT USAGE ON *.* TO `{RUNTIME}`@`localhost`"] or cursor.fetchone()["mandatory_roles"]:
                raise RuntimeError("The disposable runtime account still has a grant or inherited role.")
            cursor.execute(f"DROP DATABASE IF EXISTS {DATABASE}")
            cursor.execute(f"CREATE DATABASE {DATABASE} CHARACTER SET utf8mb4")
            cursor.execute(f"GRANT SELECT ON {DATABASE}.* TO '{RUNTIME}'@'localhost'")
            cursor.execute(f"""GRANT SELECT,INSERT,UPDATE,DELETE,CREATE,ALTER,REFERENCES
                ON {DATABASE}.* TO '{OPERATOR}'@'localhost'""")
        with self.sql() as cursor:
            cursor.execute("CREATE TABLE phase1_scope (id INT PRIMARY KEY, marker CHAR(32) NOT NULL) ENGINE=InnoDB")
            cursor.execute("INSERT INTO phase1_scope VALUES (1,%s)", (self.marker,))
        operator = work_db.WorkSettings.from_test_environ(migration=True)
        operator.require_synthetic_test()
        work_db.migration_restore_begin(operator)
        fresh = work_db.migration_status(operator, directory=directory)
        if fresh.version != 0 or fresh.history_exists or fresh.mode != "uninitialized":
            raise RuntimeError("The reset did not leave a new verified synthetic schema.")
        if not migrate:
            return
        connect = pymysql.connect

        def connect_for_fixture(**options):
            if (options["host"], options["port"], options["user"], options["database"], options["ssl_ca"]) != (
                    HOST, self.port, OPERATOR, DATABASE, str(self.cert)):
                raise RuntimeError("Refusing to provision a different MySQL instance.")
            # Slow runner storage may delay the DDL that creates this disposable fixture.
            return connect(**{**options, "read_timeout": FIXTURE_DDL_TIMEOUT})

        with patch.object(pymysql, "connect", new=connect_for_fixture):
            work_db.migrate(operator, directory=directory)
        migrations = load_migrations(directory)
        tables = {table for migration in migrations for table in migration.tables}
        transfer_schema = any(migration.name == "004_employment_transfer" for migration in migrations)
        insert_columns = RECORD_INSERT_COLUMNS + (("assignment_id",) if transfer_schema else ())
        grants_by_table = {
            "staff_sessions": "INSERT, DELETE", "login_limits": "INSERT, UPDATE, DELETE",
            "record_audit_logs": "INSERT", "record_requests": "INSERT, UPDATE",
            "service_records": f"INSERT ({', '.join(insert_columns)}), UPDATE ({', '.join(RECORD_UPDATE_COLUMNS)})",
            "store_memberships": "UPDATE (active)",
        }
        if "employment_assignments" in tables:
            grants_by_table["employment_assignments"] = "INSERT"
        if transfer_schema:
            grants_by_table["employment_assignments"] = "INSERT, UPDATE (effective_to)"
            grants_by_table["store_memberships"] = "UPDATE (active), INSERT (user_id, store_id, active)"
        if "mfa_credentials" in tables:
            grants_by_table.update(
                mfa_credentials="INSERT, UPDATE (generation, secret_box, key_id, enrolled_at, last_step, revoked_at)",
                mfa_challenges="INSERT, DELETE, UPDATE (attempts, verified_step, recovery_hashes)",
                mfa_recovery_codes="INSERT, DELETE, UPDATE (consumed_at)",
                mfa_audit_logs="INSERT",
                mfa_attempt_state="INSERT, DELETE, UPDATE (consecutive_failures, cooldown_until, last_failure_at, authenticator_locked)",
                mfa_bootstrap="UPDATE (closed_at)",
                mfa_enrollment_authorizations="INSERT, UPDATE (consumed_at, revoked_at)",
                mfa_recovery_reservations="INSERT",
            )
        with self.sql() as cursor:
            for table, grants in grants_by_table.items():
                cursor.execute(f"GRANT {grants} ON {DATABASE}.{table} TO '{RUNTIME}'@'localhost'")
            cursor.execute(f"GRANT UPDATE (enabled) ON {DATABASE}.users TO '{RUNTIME}'@'localhost'")
        work_db.migration_verify(operator, directory=directory)
        if seed:
            work_seed.seed(operator, self.account_passwords)

    def browser_precheck(self):
        return self.command([self.node, "tests/browser_smoke.cjs", self.origin + "/", "--work", "--precheck"])

    def browser_full(self):
        operator = work_db.WorkSettings.from_test_environ(migration=True)
        with work_db.synthetic_test_transaction(operator) as cursor:
            owner_grant = issue_owner_bootstrap(cursor, "demo-owner", token_hex(16))
        result = self.command([self.node, "tests/browser_smoke.cjs", self.origin + "/", "--work"],
                              timeout=240, env={**os.environ, "BL1_TEST_OWNER_ENROLLMENT": owner_grant})
        print(self.redact(result.stdout.replace(owner_grant, "[redacted]")), end="", flush=True)
        if result.returncode:
            print(self.redact(result.stderr.replace(owner_grant, "[redacted]")), end="", flush=True)
            print("FULL_BROWSER_SMOKE=FAIL", flush=True)
            return False
        print("FULL_BROWSER_SMOKE=PASS", flush=True)
        return True


class MySQLSafetyTests(unittest.TestCase):
    def setUp(self):
        self.catalog = self.db.version_one_catalog(self._testMethodName)
        self.db.reset(directory=self.catalog)
        self.runtime = work_db.WorkSettings.from_test_environ()
        self.operator = work_db.WorkSettings.from_test_environ(migration=True)
        self.runtime_migrations = load_migrations(self.catalog)
        # Model an already-running v1 process while fixture versions arrive. The
        # explicit migration calls still use their real test catalogs.
        self.enterContext(patch("app.work_db.load_migrations", side_effect=self.runtime_catalog))

    def runtime_catalog(self, directory=None):
        return self.runtime_migrations if directory is None else load_migrations(directory)

    def status(self):
        return work_db.migration_status(self.operator, directory=self.catalog)

    def maintenance(self):
        return work_db.migration_maintenance(self.operator, directory=self.catalog)

    def apply(self):
        return work_db.migrate(self.operator, directory=self.catalog)

    def migration(self, name, sql):
        path = self.catalog / f"{name}.sql"
        path.write_text(sql, encoding="utf-8")
        return path

    def rows(self, sql):
        with self.db.sql() as cursor:
            cursor.execute(sql)
            return cursor.fetchall()

    def test_real_identity_rechecked_before_fixture_and_browser_write(self):
        from app.main import TEST_RUN_HEADER, create_app

        self.runtime_migrations = load_migrations()
        self.db.reset(seed=True)
        for options in ({"marker": token_hex(16)}, {"test_server_uuid": "00000000-0000-0000-0000-000000000000"}):
            with self.subTest(field=next(iter(options))):
                bad = replace(self.operator, **options)
                with self.assertRaises(work_db.DatabaseUnavailable):
                    with work_db.synthetic_test_transaction(bad):
                        self.fail("Unapproved database allowed fixture setup.")
        verified = work_db.verify_test_database(self.runtime)
        self.assertEqual((verified.version, verified.mode), (self.runtime_migrations[-1].version, "open"))

        async def login(app, run):
            headers = {"Origin": self.runtime.origin}
            if run:
                headers[TEST_RUN_HEADER] = run
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=self.runtime.origin) as client:
                response = await client.post("/api/auth/login", headers=headers, json={
                    "username": "demo-jc-01", "password": self.db.account_passwords["demo-jc-01"],
                })
            return response.status_code

        app = create_app(self.runtime)
        run = app.state.work_test_run
        self.assertEqual(asyncio.run(login(app, run)), 200)
        self.assertEqual(asyncio.run(login(create_app(self.runtime), run)), 403)
        self.assertEqual(asyncio.run(login(app, None)), 403)
        with self.db.sql() as cursor:
            cursor.execute("UPDATE phase1_scope SET marker=%s WHERE id=1", (token_hex(16),))
        self.assertEqual(asyncio.run(login(app, run)), 503)

    def test_occupied_browser_port_refuses_without_contacting_replacement(self):
        with socket.socket() as replacement:
            replacement.bind((HOST, self.db.web_port))
            replacement.listen()
            result = self.db.browser_precheck()
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("INSTANCE_SAFETY_PRECHECK=PASS", result.stdout)
            replacement.settimeout(0.2)
            with self.assertRaises(TimeoutError):
                connection, _ = replacement.accept()
                connection.close()

    def test_history_anchor_blocks_tail_loss_and_applied_checksum_change(self):
        with self.db.sql() as cursor:
            cursor.execute("CREATE TABLE wp10a_counter (n INT NOT NULL) ENGINE=InnoDB")
            cursor.execute("INSERT INTO wp10a_counter VALUES (0)")
        self.migration("002_fixture_next", "UPDATE wp10a_counter SET n=n+1")
        third = self.migration("003_fixture_once", "UPDATE wp10a_counter SET n=n+10")
        self.maintenance()
        applied = self.apply()
        self.assertEqual((applied.version, applied.mode), (3, "open"))
        second, last = applied.applied[-2:]
        with self.db.sql() as cursor:
            cursor.execute("DELETE FROM phase1_schema_versions WHERE version=3")
        for action in (self.status, self.apply):
            with self.assertRaisesRegex(MigrationError, STATE_ERROR):
                action()
        self.assertEqual(self.rows("SELECT n FROM wp10a_counter"), [{"n": 11}])
        with self.db.sql() as cursor:
            cursor.execute("""INSERT INTO phase1_schema_versions(version,name,checksum,applied_at)
                VALUES (%(version)s,%(name)s,%(checksum)s,%(applied_at)s)""", last)
            cursor.execute("""UPDATE phase1_migration_state SET version=%(version)s,name=%(name)s,checksum=%(checksum)s
                WHERE id=1""", second)
        with self.assertRaisesRegex(MigrationError, STATE_ERROR):
            self.apply()
        with self.db.sql() as cursor:
            cursor.execute("""UPDATE phase1_migration_state SET version=%(version)s,name=%(name)s,checksum=%(checksum)s
                WHERE id=1""", last)
        for field, value in (("name", "altered_identity"), ("checksum", "0" * 64)):
            with self.subTest(field=field), self.db.sql() as cursor:
                cursor.execute(f"UPDATE phase1_schema_versions SET {field}=%s WHERE version=3", (value,))
                with self.assertRaisesRegex(MigrationError, "identity or checksum mismatch"):
                    self.status()
                cursor.execute(f"UPDATE phase1_schema_versions SET {field}=%s WHERE version=3", (last[field],))
        self.assertEqual(self.apply().version, 3)
        third.write_text("UPDATE wp10a_counter SET n=n+100", encoding="utf-8")
        with self.assertRaisesRegex(MigrationError, "identity or checksum mismatch"):
            self.apply()
        self.assertEqual(self.rows("SELECT n FROM wp10a_counter"), [{"n": 11}])

    def test_dml_failure_rolls_back_and_a_verified_retry_reopens_the_gate(self):
        with self.db.sql() as cursor:
            cursor.execute("CREATE TABLE wp10a_dml (id INT PRIMARY KEY) ENGINE=InnoDB")
            cursor.execute("INSERT INTO wp10a_dml VALUES (2)")
        self.migration("002_fixture_dml", "INSERT INTO wp10a_dml VALUES (1)\n-- statement\n"
                       "INSERT INTO wp10a_dml VALUES (2)")
        self.maintenance()
        with self.assertRaisesRegex(MigrationError, "002_fixture_dml failed"):
            self.apply()
        self.assertEqual((self.status().version, self.status().mode), (1, "maintenance"))
        self.assertEqual(self.rows("SELECT id FROM wp10a_dml ORDER BY id"), [{"id": 2}])
        with self.assertRaises(work_db.DatabaseUnavailable):
            with work_db.synthetic_test_transaction(self.operator):
                self.fail("Failure reopened the writer gate.")
        with self.db.sql() as cursor:
            cursor.execute("DELETE FROM wp10a_dml WHERE id=2")
        self.assertEqual((self.apply().version, self.status().mode), (2, "open"))
        self.assertEqual(self.rows("SELECT id FROM wp10a_dml ORDER BY id"), [{"id": 1}, {"id": 2}])
        with patch("app.work_db.load_migrations", return_value=load_migrations(self.catalog)):
            with work_db.synthetic_test_transaction(self.operator) as cursor:
                cursor.execute("INSERT INTO wp10a_dml VALUES (3)")

    def test_ddl_recovery_requires_complete_structure_on_real_mysql(self):
        create = """CREATE TABLE wp10a_shape (
            id INT NOT NULL, source VARCHAR(16) NOT NULL, points INT NOT NULL DEFAULT 0,
            PRIMARY KEY (id), UNIQUE KEY uq_points (points), KEY ix_source (source),
            KEY ix_id_points (id, points),
            CONSTRAINT fk_role FOREIGN KEY (source) REFERENCES roles(role),
            CONSTRAINT ck_points CHECK (points >= 0)
        ) ENGINE=InnoDB"""
        with self.db.sql() as cursor:
            cursor.execute(create)
            cursor.execute("SHOW CREATE TABLE wp10a_shape")
            expected = cursor.fetchone()["Create Table"]
            cursor.execute("DROP TABLE wp10a_shape")
        path = self.migration("002_fixture_shape", create)
        contract = path.with_suffix(".schema.json")
        shape = {"before": {"wp10a_shape": None}, "after": {"wp10a_shape": expected}}
        contract.write_text(json.dumps(shape), encoding="utf-8")
        self.maintenance()
        execute = DictCursor.execute

        def disconnect(cursor, statement, params=None):
            if statement.startswith("INSERT INTO phase1_schema_versions") and params and params[0] == 2:
                with self.db.sql() as fixture:
                    fixture.execute("KILL CONNECTION %s", (cursor.connection.thread_id(),))
            return execute(cursor, statement, params)

        with patch.object(DictCursor, "execute", disconnect), self.assertRaisesRegex(MigrationError, f"{path.stem} failed"):
            self.apply()
        state = self.status()
        self.assertEqual((state.version, state.mode, state.interrupted.name), (1, "maintenance", path.stem))
        variants = {
            "data type": ("id INT", "id BIGINT"), "primary key": ("PRIMARY KEY (id), ", ""),
            "unique constraint": ("UNIQUE KEY uq_points (points), ", ""),
            "index": ("KEY ix_id_points (id, points),", ""),
            "foreign key": ("CONSTRAINT fk_role FOREIGN KEY (source) REFERENCES roles(role),", ""),
            "check": (",\n            CONSTRAINT ck_points CHECK (points >= 0)", ""),
        }
        for name, (old, new) in variants.items():
            with self.subTest(attribute=name), self.db.sql() as cursor:
                cursor.execute("DROP TABLE wp10a_shape")
                cursor.execute(create.replace(old, new))
                with self.assertRaisesRegex(MigrationError, "schema contract mismatch"):
                    self.apply()
                self.assertEqual((self.status().version, self.status().mode), (1, "maintenance"))
        with self.db.sql() as cursor:
            cursor.execute("DROP TABLE wp10a_shape")
            cursor.execute(create)
        self.assertEqual((self.apply().version, self.status().mode), (2, "open"))
        contract.write_text(json.dumps(shape, indent=2), encoding="utf-8")
        with self.assertRaisesRegex(MigrationError, "identity or checksum mismatch"):
            self.status()

    def test_001_resumes_only_after_a_verified_prefix(self):
        self.db.reset(migrate=False)
        first = load_migrations(self.catalog)[0]
        execute = DictCursor.execute

        def stop_at_third(cursor, statement, params=None):
            if statement == first.statements[2]:
                raise MigrationError("Fixture stopped after the second real 001 DDL.")
            return execute(cursor, statement, params)

        with patch.object(DictCursor, "execute", stop_at_third), self.assertRaisesRegex(MigrationError, "second real"):
            self.apply()
        state = self.status()
        self.assertEqual((state.version, state.mode, state.interrupted.name), (0, "maintenance", first.name))
        matches = self.rows("""SELECT table_name AS name FROM information_schema.tables
            WHERE table_schema=DATABASE() ORDER BY table_name""")
        existing = {row["name"] for row in matches}
        self.assertTrue(set(first.tables[:2]) <= existing)
        self.assertTrue(set(first.tables[2:]).isdisjoint(existing))
        self.assertEqual((self.apply().version, self.status().mode), (1, "open"))

    def test_legacy_adoption_preserves_original_applied_time(self):
        original = self.status().applied[0]["applied_at"]
        with self.db.sql() as cursor:
            cursor.execute("DROP TABLE phase1_migration_state")
            cursor.execute("ALTER TABLE phase1_schema_versions DROP COLUMN name")
        self.assertEqual(self.status().mode, "legacy")
        with self.assertRaisesRegex(MigrationError, "explicit offline"):
            self.apply()
        result = work_db.migration_maintenance(self.operator, directory=self.catalog, adopt_legacy=True)
        self.assertEqual(result.mode, "maintenance")
        self.assertEqual(self.apply().applied[0]["applied_at"], original)
        with self.db.sql() as cursor:
            cursor.execute("ALTER TABLE phase1_schema_versions MODIFY COLUMN name VARCHAR(120) NULL")
            cursor.execute("UPDATE phase1_schema_versions SET name=NULL WHERE version=1")
        with self.assertRaisesRegex(MigrationError, "identity or checksum mismatch"):
            self.status()

    def test_writer_drain_maintenance_and_concurrent_migrators_on_real_connections(self):
        with self.db.sql() as cursor:
            cursor.execute("CREATE TABLE wp10a_gate (n INT NOT NULL) ENGINE=InnoDB")
            cursor.execute("INSERT INTO wp10a_gate VALUES (0)")
        migration_sql = "UPDATE wp10a_gate SET n=n+10"
        self.migration("002_fixture_gate", migration_sql)
        with self.assertRaisesRegex(MigrationError, "Enter maintenance"):
            self.apply()
        writer_ready, writer_finish, drain_started = Event(), Event(), Event()
        first_in_dml, finish_dml, second_lock = Event(), Event(), Event()
        execute = DictCursor.execute

        def actual_writer():
            with work_db.synthetic_test_transaction(self.operator) as cursor:
                cursor.execute("UPDATE wp10a_gate SET n=n+1")
                writer_ready.set()
                if not writer_finish.wait(5):
                    raise AssertionError("Test did not release the active writer.")

        def trace(cursor, statement, params=None):
            if statement.startswith("SELECT id, version, name, checksum, mode") and statement.endswith("FOR UPDATE"):
                drain_started.set()
            if statement == migration_sql:
                first_in_dml.set()
                if not finish_dml.wait(5):
                    raise AssertionError("Test did not release the first migration.")
            if first_in_dml.is_set() and statement.startswith("SELECT GET_LOCK"):
                second_lock.set()
            return execute(cursor, statement, params)

        with patch.object(DictCursor, "execute", trace), ThreadPoolExecutor(max_workers=2) as pool:
            writer = pool.submit(actual_writer)
            try:
                self.assertTrue(writer_ready.wait(4))
                drain = pool.submit(self.maintenance)
                self.assertTrue(drain_started.wait(4))
                with self.assertRaises(FutureTimeout):
                    drain.result(timeout=0.2)
            finally:
                writer_finish.set()
            writer.result(timeout=4)
            self.assertEqual(drain.result(timeout=4).mode, "maintenance")
            with self.assertRaises(work_db.DatabaseUnavailable):
                with work_db.synthetic_test_transaction(self.operator):
                    self.fail("Maintenance allowed a new business writer.")
            first = pool.submit(self.apply)
            try:
                self.assertTrue(first_in_dml.wait(4))
                second = pool.submit(self.apply)
                self.assertTrue(second_lock.wait(4))
                with self.assertRaises(FutureTimeout):
                    second.result(timeout=0.2)
            finally:
                finish_dml.set()
            self.assertEqual(first.result(timeout=4).version, 2)
            self.assertEqual(second.result(timeout=4).version, 2)
        self.assertEqual(self.rows("SELECT n FROM wp10a_gate"), [{"n": 11}])
        self.assertEqual(self.status().mode, "open")


class PrimaryAssignmentMigrationTests(unittest.TestCase):
    def test_002_upgrades_001_without_inferring_assignment_history_or_rewriting_records(self):
        legacy = self.db.version_one_catalog("wp1a_upgrade_001")
        v2 = self.db.catalog_through("wp1a_upgrade_002", 2)
        self.db.reset(directory=legacy)
        operator = work_db.WorkSettings.from_test_environ(migration=True)
        with patch("app.work_db.load_migrations", return_value=load_migrations(legacy)):
            work_seed.seed(operator, self.db.account_passwords)
            with work_db.synthetic_test_transaction(operator) as cursor:
                cursor.execute("""INSERT INTO service_records
                    (id,store_id,membership_id,employee_id,business_date,service_id,service_name,
                    original_price_cents,amount_cents,status,created_by,updated_by)
                    SELECT %s,m.store_id,m.id,u.employee_id,'2026-11-30','care-60','Synthetic service',
                           6800,5999,'draft',u.id,u.id
                    FROM store_memberships m JOIN users u ON u.id=m.user_id WHERE u.username='demo-jc-01'""",
                    ("4" * 32,))
        with self.db.sql() as cursor:
            cursor.execute("SELECT * FROM service_records")
            original = cursor.fetchall()
            self.assertEqual(len(original), 1)
        status = work_db.migration_status(operator, directory=v2)
        self.assertEqual([item.name for item in status.pending], ["002_employment_assignments"])
        self.assertEqual(status.version, 1)
        with self.assertRaisesRegex(MigrationError, "Enter maintenance"):
            work_db.migrate(operator, directory=v2)
        work_db.migration_maintenance(operator, directory=v2)
        applied = work_db.migrate(operator, directory=v2)
        self.assertEqual((applied.version, applied.mode, applied.pending), (2, "open", ()))
        self.assertEqual(applied.applied[0], status.applied[0])
        self.assertEqual(work_db.migrate(operator, directory=v2).applied, applied.applied)
        with patch("app.work_db.load_migrations", return_value=load_migrations(v2)), \
                work_db.synthetic_test_transaction(operator) as cursor:
            cursor.execute("SELECT * FROM service_records")
            self.assertEqual(cursor.fetchall(), original)
            cursor.execute("SELECT COUNT(*) AS n FROM employment_assignments")
            self.assertEqual(cursor.fetchone(), {"n": 0})


class MfaMigrationTests(unittest.TestCase):
    def test_003_resumes_verified_prefix_and_preserves_existing_employee_session(self):
        from app import work_migrations
        from app.main import create_app
        from app.work_auth import COOKIE, token_hash
        from secrets import token_urlsafe

        v2 = self.db.catalog_through("mfa_upgrade_002", 2)
        v3 = self.db.catalog_through("mfa_upgrade_003", 3)
        self.db.reset(directory=v2)
        operator = work_db.WorkSettings.from_test_environ(migration=True)
        identities = {name: token_urlsafe(32) for name in ("demo-owner", "demo-jc-01")}
        with patch("app.work_db.load_migrations", return_value=load_migrations(v2)):
            work_seed.seed(operator, self.db.account_passwords)
            with work_db.synthetic_test_transaction(operator) as cursor:
                for user, cookie in identities.items():
                    cursor.execute("""INSERT INTO staff_sessions(token_hash,user_id,expires_at)
                        SELECT %s,id,%s FROM users WHERE username=%s""", (token_hash(cookie), int(time.time())+600, user))

        previous = work_db.migration_status(operator, directory=v3)
        self.assertEqual((previous.version, [item.name for item in previous.pending]), (2, ["003_admin_mfa"]))
        with self.assertRaisesRegex(MigrationError, "Enter maintenance"):
            work_db.migrate(operator, directory=v3)
        work_db.migration_maintenance(operator, directory=v3)
        apply = work_migrations._apply_ddl

        class InterruptBeforeThirdTable:
            def __init__(self, cursor):
                self.cursor = cursor

            def __getattr__(self, name):
                return getattr(self.cursor, name)

            def execute(self, statement, *args):
                if statement.startswith("CREATE TABLE mfa_challenges"):
                    raise pymysql.OperationalError(2013, "Synthetic structural interruption")
                return self.cursor.execute(statement, *args)

        def interrupt(connection, cursor, migration, interrupted):
            apply(connection, InterruptBeforeThirdTable(cursor), migration, interrupted)

        with patch("app.work_migrations._apply_ddl", side_effect=interrupt):
            with self.assertRaisesRegex(MigrationError, "003_admin_mfa"):
                work_db.migrate(operator, directory=v3)
        interrupted = work_db.migration_status(operator, directory=v3)
        self.assertEqual((interrupted.version, interrupted.mode, interrupted.interrupted.name),
                         (2, "maintenance", "003_admin_mfa"))
        with self.assertRaises(work_db.DatabaseUnavailable):
            with work_db.work_transaction(operator):
                self.fail("A partial MFA migration allowed business access.")
        final = work_db.migrate(operator, directory=v3)
        self.assertEqual((final.version, final.mode, final.pending), (3, "open", ()))
        self.assertEqual(final.applied[:2], previous.applied)
        self.assertEqual(work_db.migrate(operator, directory=v3).applied, final.applied)
        with patch("app.work_db.load_migrations", return_value=load_migrations(v3)):
            unavailable = work_db.WorkSettings.from_test_environ()
            with self.assertRaises(work_db.DatabaseUnavailable):
                work_db.verify_work_database(unavailable)
        self.assertEqual(work_db.migration_verify(operator, directory=v3).mode, "open")
        with self.db.sql() as cursor:
            cursor.execute("SELECT mfa_generation FROM staff_sessions")
            self.assertEqual(cursor.fetchall(), [{"mfa_generation": None}, {"mfa_generation": None}])

        async def check_sessions():
            settings = work_db.WorkSettings.from_test_environ()
            app = create_app(settings)
            for user, expected in (("demo-owner", 401), ("demo-jc-01", 200)):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.origin,
                                             cookies={COOKIE: identities[user]}) as client:
                    self.assertEqual((await client.get("/api/auth/session")).status_code, expected)

        with patch("app.work_db.load_migrations", return_value=load_migrations(v3)):
            asyncio.run(check_sessions())


def run_suite(db, name, suite):
    if name in ("MFA_P1_01_LIMIT_MYSQL", "MFA_P1_02_AUTHORIZATION_MYSQL", "WP1C_MYSQL", "WP1C_MIGRATION"):
        for test in suite:
            test.db = db
    stream = io.StringIO()
    result = unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
    print(db.redact(stream.getvalue()), end="", flush=True)
    print(f"{name}={result.testsRun} FAILURES={len(result.failures)} ERRORS={len(result.errors)} "
          f"SKIPS={len(result.skipped)}", flush=True)
    return result.wasSuccessful() and not result.skipped


def run_recovery_suite(db, name):
    if name == "recovery-safety":
        from test_wp20_recovery import RecoverySafetyTests

        test_case = RecoverySafetyTests
        label = "WP20_RECOVERY_SAFETY"
    else:
        from test_wp22_executor import RestoreExecutorTests

        test_case = RestoreExecutorTests
        label = "WP22_RESTORE_EXECUTOR"

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(test_case)
    if not suite.countTestCases():
        raise RuntimeError(f"No tests discovered for {name}.")
    for test in suite:
        test.db = db
    return run_suite(db, label, suite)


def run(db, *, full_browser=True):
    from test_work_ledger import seed_confirmed_assignments
    from test_wp1a_p1_mysql import AssignmentEvidenceTests, PrimaryResolutionTests
    from test_wp1b_mysql import AccountConcurrencyTests, AccountLifecycleTests, SessionRevocationTests
    from test_wp1b_mfa_mysql import (
        MfaConcurrencyTests, MfaEnrollmentTests, MfaLoginTests, MfaRecoveryTests, MfaResetTests,
    )
    from test_wp1b_mfa_p1_mysql import (
        MfaAccountLimitTests, MfaBindingAuthorizationTests, MfaRecoveryReservationTests,
    )
    from test_wp1c_mysql import EmploymentTransferMigrationTests, EmploymentTransferTests

    db.reset(seed=True)
    with work_db.synthetic_test_transaction(work_db.WorkSettings.from_test_environ(migration=True)) as cursor:
        seed_confirmed_assignments(cursor)
    precheck = db.browser_precheck()
    precheck_ok = precheck.returncode == 0 and "INSTANCE_SAFETY_PRECHECK=PASS" in precheck.stdout
    if precheck_ok:
        print("INSTANCE_SAFETY_PRECHECK=PASS", flush=True)
    else:
        print(db.redact(precheck.stderr or precheck.stdout), end="", flush=True)
        print("INSTANCE_SAFETY_PRECHECK=FAIL", flush=True)
    browser_ok = precheck_ok and (db.browser_full() if full_browser else True)
    if not full_browser:
        print("FULL_BROWSER_SMOKE=NOT_REQUESTED", flush=True)
    loader = unittest.TestLoader()
    transfer_ok = run_suite(db, "WP1C_MYSQL", loader.loadTestsFromTestCase(EmploymentTransferTests))
    existing = unittest.TestLoader().discover(str(PROJECT / "tests"), pattern="test_work_ledger.py")
    regressions_ok = run_suite(db, "EXISTING_MYSQL", existing)
    primary = unittest.TestLoader().discover(str(PROJECT / "tests"), pattern="test_wp1a_mysql.py")
    primary_ok = run_suite(db, "WP1A_MYSQL", primary)
    resolution_ok = run_suite(db, "WP1A_P1_01_MYSQL", loader.loadTestsFromTestCase(PrimaryResolutionTests))
    evidence_ok = run_suite(db, "WP1A_P1_02_MYSQL", loader.loadTestsFromTestCase(AssignmentEvidenceTests))
    lifecycle_ok = run_suite(db, "WP1B_ACCOUNT_MYSQL", loader.loadTestsFromTestCase(AccountLifecycleTests))
    revocation_ok = run_suite(db, "WP1B_SESSION_MYSQL", loader.loadTestsFromTestCase(SessionRevocationTests))
    concurrency_ok = run_suite(db, "WP1B_CONCURRENCY_MYSQL", loader.loadTestsFromTestCase(AccountConcurrencyTests))
    mfa_ok = [
        run_suite(db, f"MFA_{name}_MYSQL", loader.loadTestsFromTestCase(group))
        for name, group in (("ENROLLMENT", MfaEnrollmentTests), ("LOGIN", MfaLoginTests),
                            ("RECOVERY", MfaRecoveryTests), ("RESET", MfaResetTests),
                            ("CONCURRENCY", MfaConcurrencyTests), ("P1_01_LIMIT", MfaAccountLimitTests),
                            ("P1_02_AUTHORIZATION", MfaBindingAuthorizationTests),
                            ("P1_03_RESERVATION", MfaRecoveryReservationTests))
    ]
    suite = unittest.TestLoader().loadTestsFromTestCase(MySQLSafetyTests)
    for test in suite:
        test.db = db
    safety_ok = run_suite(db, "REAL_MYSQL_SAFETY", suite)
    upgrade = unittest.TestLoader().loadTestsFromTestCase(PrimaryAssignmentMigrationTests)
    for test in upgrade:
        test.db = db
    upgrade_ok = run_suite(db, "WP1A_MIGRATION", upgrade)
    mfa_upgrade = loader.loadTestsFromTestCase(MfaMigrationTests)
    for test in mfa_upgrade:
        test.db = db
    mfa_upgrade_ok = run_suite(db, "MFA_MIGRATION", mfa_upgrade)
    transfer_upgrade_ok = run_suite(db, "WP1C_MIGRATION", loader.loadTestsFromTestCase(EmploymentTransferMigrationTests))
    return all((regressions_ok, precheck_ok, browser_ok, primary_ok, resolution_ok, evidence_ok,
                lifecycle_ok, revocation_ok, concurrency_ok, safety_ok, upgrade_ok, *mfa_ok, mfa_upgrade_ok,
                transfer_ok, transfer_upgrade_ok))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mysqld", required=True, type=Path)
    parser.add_argument("--openssl", required=True, type=Path)
    parser.add_argument("--node", default="node")
    parser.add_argument("--browser-precheck-only", action="store_true",
                        help="Run the database suites with the browser safety precheck only.")
    parser.add_argument("--recovery-suite", choices=("recovery-safety", "restore-executor"),
                        help="Run one dedicated recovery suite on its own disposable MySQL instance.")
    args = parser.parse_args()
    load_migrations()  # Check the pinned 001 files before starting an instance.
    parent = Path(tempfile.gettempdir()).resolve(strict=True)
    temp = Path(tempfile.mkdtemp(prefix=PREFIX, dir=parent))
    checked_temp(temp, parent)
    db = None
    try:
        db = PrivateMySQL(temp, args.mysqld.resolve(strict=True), args.openssl.resolve(strict=True), args.node)
        try:
            db.start()
            environment = {name: value for name, value in os.environ.items() if not name.startswith("BL1_")}
            with patch.dict(os.environ, {**environment, **db.environment()}, clear=True):
                if args.recovery_suite:
                    ok = run_recovery_suite(db, args.recovery_suite)
                else:
                    ok = run(db, full_browser=not args.browser_precheck_only)
        finally:
            db.close()
    finally:
        if db is None or db.process is None or db.process.poll() is not None:
            checked_temp(temp, parent)
            shutil.rmtree(temp)
    print("DISPOSABLE_MYSQL_STOPPED_AND_REMOVED=PASS", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
