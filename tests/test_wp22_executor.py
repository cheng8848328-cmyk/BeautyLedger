"""Acceptance of the data-only restore executor on an owned MySQL instance."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from tempfile import mkdtemp
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from secrets import token_hex
import sys
import unittest
from unittest.mock import patch

import httpx
import pymysql

from app import work_db, work_migrations, work_restore, work_restore_executor as executor
from app.main import create_app
from run_wp10a_mysql_safety import DATABASE


class RestoreExecutorTests(unittest.TestCase):
    def setUp(self):
        directory = Path(mkdtemp(prefix="restore-", dir=self.db.temp))
        settings = patch.dict(os.environ, BL1_RESTORE_DIRECTORY=str(directory))
        settings.start()
        self.addCleanup(settings.stop)
        self.db.reset(seed=True)
        self.runtime = work_db.WorkSettings.from_test_environ()
        self.addCleanup(work_db.close_work_connections, self.runtime)
        self.importer = "bl1_restore_fixture"
        self.approver = "bl1_approver_fixture"
        self.observer = "bl1_dba_fixture"
        with self.db.sql() as cursor:
            self.db._verify_owner(cursor)
            for account in (self.importer, self.approver, self.observer):
                self.db.db_passwords[account] = token_hex(24)
                cursor.execute(f"DROP USER IF EXISTS '{account}'@'localhost'")
                cursor.execute(f"CREATE USER '{account}'@'localhost' IDENTIFIED BY %s REQUIRE SSL",
                               (self.db.db_passwords[account],))
                cursor.execute(f"GRANT SELECT ON {DATABASE}.* TO '{account}'@'localhost'")
            cursor.execute(f"GRANT UPDATE (mode,updated_at) ON {DATABASE}.phase1_migration_state TO '{self.approver}'@'localhost'")
            for table in executor._tables(work_migrations.load_migrations()):
                cursor.execute(f"GRANT INSERT,DELETE ON {DATABASE}.`{table}` TO '{self.importer}'@'localhost'")
        auth = patch.dict(os.environ, BL1_RESTORE_MYSQL_USER=self.importer,
                          BL1_RESTORE_MYSQL_PASSWORD=self.db.db_passwords[self.importer],
                          BL1_TEST_MIGRATION_USER=self.approver, BL1_TEST_MIGRATION_PASSWORD=self.db.db_passwords[self.approver])
        auth.start()
        self.addCleanup(auth.stop)
        self.operator = work_db.WorkSettings.from_test_environ(migration=True)
        self.directory = directory
        self.archive = directory / "backup.json"
        work_db.migration_verify(self.operator)
        executor.export_archive(self.runtime, self.archive)
        self.assertEqual(json.loads(self.archive.read_bytes())["tables"][executor.GATE][0]["mode"], "open")

    def state(self):
        return json.loads((self.directory / "current.json").read_bytes())

    def gate(self):
        with self.db.sql() as cursor:
            cursor.execute("SELECT mode FROM phase1_migration_state WHERE id=1")
            return cursor.fetchone()["mode"]

    def health(self):
        async def probe():
            runtime = work_db.WorkSettings.from_test_environ()
            app = create_app(runtime)
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=runtime.origin) as client:
                    response = await client.get("/api/ready")
                    return {"status": response.status_code, "cookie_issued": "set-cookie" in response.headers}
        return asyncio.run(probe())

    def assert_held(self):
        self.assertEqual(self.health(), {"status": 503, "cookie_issued": False})
        self.assertEqual(self.gate(), "maintenance")
        self.assertFalse((self.directory / f"approved-{self.state()['generation']}.json").exists())

    def test_normal_restore_requires_current_explicit_approval(self):
        previous = self.state()["generation"]
        approval = (self.directory / f"approved-{previous}.json").read_bytes()
        before = {}
        original = executor._replace_rows
        with self.db.sql() as cursor:
            cursor.execute("SELECT SUM(list_price_cents) AS total FROM work_services")
            expected = cursor.fetchone()["total"]
            cursor.execute("UPDATE work_services SET list_price_cents=list_price_cents+1")

        def inspect(cursor, rows):
            before.update(state=self.state(), gate=self.gate(), ready=self.health(), session=cursor.connection.thread_id())
            return original(cursor, rows)

        with patch.object(executor, "_replace_rows", side_effect=inspect):
            generation = executor.execute_restore(self.operator, self.archive)
        self.assertEqual(before["state"]["generation"], generation)
        self.assertEqual(before["state"]["restore"]["stage"], "held")
        self.assertEqual(before["gate"], "maintenance")
        self.assertEqual(before["ready"]["status"], 503)
        self.assert_held()
        with self.db.sql() as cursor:
            cursor.execute("SELECT SUM(list_price_cents) AS total FROM work_services")
            self.assertEqual(cursor.fetchone()["total"], expected)
        old = self.directory / f"approved-{generation}.json"
        old.write_bytes(approval)
        self.assertEqual(self.health()["status"], 503)
        old.unlink()
        with self.assertRaises(work_migrations.MigrationError):
            work_db.migration_verify(self.operator, restore_operation=previous)
        denied = self.db.command([sys.executable, "-B", "-m", "app.work_db", "verify", "--restore-operation", generation],
                                 env={**os.environ, "BL1_TEST_MIGRATION_USER": self.runtime.username,
                                      "BL1_TEST_MIGRATION_PASSWORD": self.runtime.password})
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("separate Operator and Runtime accounts", denied.stderr)
        self.assert_held()
        self.assertEqual(work_db.migration_verify(self.operator, restore_operation=generation).mode, "open")
        self.assertEqual(self.health()["status"], 200)
        print("WP22_RESTORE=" + json.dumps({"before_import": before, "imported": self.state(),
                                            "unauthorized_release": denied.returncode, "ready": self.health(),
                                            "restored_business_row_values": True}), flush=True)

    def test_existing_runtime_transaction_drains_before_import(self):
        reached = Event()
        original = executor._replace_rows

        def mark(cursor, rows):
            reached.set()
            return original(cursor, rows)

        with patch.object(executor, "_replace_rows", side_effect=mark), ThreadPoolExecutor(max_workers=1) as pool:
            with work_db.work_transaction(self.runtime):
                waiting = pool.submit(executor.execute_restore, self.operator, self.archive)
                until = monotonic() + 4
                observed = None
                while monotonic() < until and not waiting.done():
                    with self.db.sql() as cursor:
                        cursor.execute("""SELECT COUNT(*) AS pending FROM performance_schema.data_lock_waits w
                            JOIN performance_schema.data_locks l ON w.REQUESTING_ENGINE_LOCK_ID=l.ENGINE_LOCK_ID
                            WHERE l.OBJECT_SCHEMA=DATABASE() AND l.OBJECT_NAME='phase1_migration_state'""")
                        if cursor.fetchone()["pending"]:
                            observed = self.state()
                            break
                    sleep(.03)
                self.assertIsNotNone(observed)
                self.assertEqual(observed["restore"]["stage"], "held")
                self.assertFalse(reached.is_set())
            self.assertEqual(waiting.result(timeout=10), observed["generation"])
        self.assertTrue(reached.is_set())
        self.assert_held()
        print("WP22_DRAIN=" + json.dumps({"hold_before_wait": observed, "mysql_gate_wait_observed": True,
                                          "import_started_only_after_runtime_release": True}), flush=True)

    def test_ordinary_identities_cannot_import(self):
        refused = []
        for settings in (self.runtime, self.operator, replace(self.operator, username=self.observer,
                                                               password=self.db.db_passwords[self.observer])):
            with work_db.connect(settings) as conn, conn.cursor() as cursor:
                for statement in ("DELETE FROM phase1_schema_versions", "CREATE TABLE wp22_denied (id INT)"):
                    with self.assertRaises(pymysql.MySQLError) as error:
                        cursor.execute(statement)
                    self.assertEqual(error.exception.args[0], 1142)
                    refused.append({"account": settings.username, "mysql_code": error.exception.args[0]})
        self.assertEqual(self.health()["status"], 200)
        print("WP22_PRIVILEGES=" + json.dumps(refused), flush=True)

    def test_hold_failure_prevents_import_and_before_import_failure_stays_held(self):
        current = self.state()
        with patch.object(work_restore, "record_import", side_effect=OSError), patch.object(executor, "_replace_rows") as import_rows:
            with self.assertRaises(OSError):
                executor.execute_restore(self.operator, self.archive)
            import_rows.assert_not_called()
        self.assertEqual(self.state(), current)
        with patch.object(executor, "_replace_rows", side_effect=RuntimeError("Before import")):
            with self.assertRaisesRegex(RuntimeError, "Before import"):
                executor.execute_restore(self.operator, self.archive)
        self.assert_held()
        with self.assertRaises(work_migrations.MigrationError):
            work_db.migration_verify(self.operator, restore_operation=self.state()["generation"])
        with self.assertRaisesRegex(work_migrations.MigrationError, "Use the restore executor"):
            work_db.migration_restore_begin(self.operator)
        self.assert_held()

    def test_crashes_after_hold_and_during_import(self):
        child = """
import os
from pathlib import Path
import sys
from unittest.mock import patch
from app import work_db, work_restore_executor as executor
def interrupted(cursor, tables):
    cursor.execute("DELETE FROM phase1_migration_attempt")
    os._exit(72)
settings=work_db.WorkSettings.from_test_environ(migration=True)
if sys.argv[1] == "immediate":
    selected=patch.object(work_db,"migration_maintenance",side_effect=lambda settings: os._exit(70))
elif sys.argv[1] == "after-hold":
    action=work_db.migration_maintenance
    def stop_after_drain(settings):
        action(settings)
        os._exit(71)
    selected=patch.object(work_db,"migration_maintenance",side_effect=stop_after_drain)
else:
    selected=patch.object(executor,"_replace_rows",side_effect=interrupted)
with selected:
    executor.execute_restore(settings,Path(sys.argv[2]))
"""
        for label, code in (("immediate", 70), ("after-hold", 71), ("during-import", 72)):
            previous = self.state()["generation"]
            result = self.db.command([sys.executable, "-B", "-c", child, label, str(self.archive)], timeout=30)
            self.assertEqual(result.returncode, code, self.db.redact(result.stderr))
            if label == "immediate":
                self.assertEqual(self.health()["status"], 503)
                self.assertEqual(self.gate(), "open")
            else:
                self.assert_held()
            self.assertNotEqual(self.state()["generation"], previous)
            self.assertEqual(self.state()["restore"]["stage"], "held")
            print("WP22_CRASH=" + json.dumps({"stage": label, "exit": code, "hold": self.state(),
                                              "cold_ready": self.health()["status"]}), flush=True)
        generation = executor.execute_restore(self.operator, self.archive)
        self.assert_held()
        self.assertEqual(work_db.migration_verify(self.operator, restore_operation=generation).mode, "open")

    def test_failures_after_import_and_during_approval_remain_held(self):
        with patch.object(work_restore, "imported", side_effect=OSError):
            with self.assertRaises(OSError):
                executor.execute_restore(self.operator, self.archive)
        self.assert_held()
        generation = executor.execute_restore(self.operator, self.archive)
        for module, method in ((work_migrations, "_verify_applied_schema"), (work_restore, "runtime_grants"),
                               (work_restore, "require_approval_operation"), (work_restore, "_publish")):
            with self.subTest(method=method):
                with patch.object(module, method, side_effect=work_migrations.MigrationError("Injected approval failure")):
                    with self.assertRaisesRegex(work_migrations.MigrationError, "Injected approval failure"):
                        work_db.migration_verify(self.operator, restore_operation=generation)
                self.assertEqual(self.health()["status"], 503)
                self.assertFalse((self.directory / f"approved-{generation}.json").exists())
        with self.db.sql() as cursor:
            cursor.execute(f"GRANT CREATE ON {DATABASE}.* TO '{self.runtime.username}'@'localhost'")
        try:
            with self.assertRaisesRegex(work_migrations.MigrationError, "outside its approved scope"):
                work_db.migration_verify(self.operator, restore_operation=generation)
            self.assertEqual(self.health()["status"], 503)
        finally:
            with self.db.sql() as cursor:
                cursor.execute(f"REVOKE CREATE ON {DATABASE}.* FROM '{self.runtime.username}'@'localhost'")
        self.assertEqual(work_db.migration_verify(self.operator, restore_operation=generation).mode, "open")
        print("WP22_AUTHORIZATION=" + json.dumps({"excess_runtime_grant_denied": True, "fresh_verified_release": True}),
              flush=True)
