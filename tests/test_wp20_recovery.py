"""Owned MySQL and HTTP coverage for restore approval and verifier cancellation."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import json
import os
import re
import subprocess
import sys
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
import pymysql

from app import work_db, work_migrations, work_restore
from app.main import TEST_RUN_HEADER, create_app
from run_wp10a_mysql_safety import DATABASE
from test_work_ledger import BASE, DAY, seed_confirmed_assignments


class RecoverySafetyTests(unittest.TestCase):
    def setUp(self):
        self.db.reset(seed=True)
        self.operator = work_db.WorkSettings.from_test_environ(migration=True)
        self.runtime = work_db.WorkSettings.from_test_environ()

    def fingerprint_rows(self):
        with self.db.sql() as cursor:
            tables = {table for migration in work_migrations.load_migrations() for table in migration.after}
            evidence = {}
            for table in sorted(tables | set(work_migrations.CONTROL_SHAPES)):
                cursor.execute(f"SELECT * FROM `{table}`")
                rows = cursor.fetchall()
                if table == "phase1_migration_state":
                    rows = [{k: v for k, v in row.items() if k not in {"mode", "updated_at"}} for row in rows]
                evidence[table] = work_restore.fingerprint(sorted(work_restore.fingerprint(row) for row in rows))
            return evidence

    def report(self, response):
        return {"status": response.status_code, "set_cookie": "set-cookie" in response.headers,
                "request_id": response.headers.get("x-request-id"), "path": response.request.url.path,
                "code": response.json().get("error", {}).get("code")}

    @contextmanager
    def logical_backup(self):
        options = ["--no-defaults", "--host=127.0.0.1", f"--port={self.db.port}", "--user=root",
                   "--ssl-mode=VERIFY_IDENTITY", f"--ssl-ca={self.db.cert}"]
        env = {**os.environ, "MYSQL_PWD": self.db.db_passwords["root"]}
        dump = subprocess.run([str(self.db.mysqld.with_name("mysqldump.exe")), *options, "--single-transaction", "--hex-blob",
                               "--set-gtid-purged=OFF", "--no-tablespaces", DATABASE],
                              env=env, capture_output=True, timeout=45)
        self.assertEqual(dump.returncode, 0, "synthetic backup failed")

        def restore():
            with self.db.sql() as cursor:
                cursor.execute(f"DROP DATABASE {DATABASE}")
                cursor.execute(f"CREATE DATABASE {DATABASE} CHARACTER SET utf8mb4")
            result = subprocess.run([str(self.db.mysqld.with_name("mysql.exe")), *options, "--binary-mode", DATABASE], input=dump.stdout,
                                    env=env, capture_output=True, timeout=45)
            codes = re.findall(rb"ERROR \d+(?: \([0-9A-Z]+\))?(?: at line \d+)?", result.stderr)
            self.assertEqual(result.returncode, 0, f"synthetic restore failed with error markers {codes!r}")

        yield restore

    def test_restore_01_through_07(self):
        with self.db.sql() as cursor:
            seed_confirmed_assignments(cursor)
            cursor.execute("""SELECT a.assignment_id FROM employment_assignments a JOIN users u ON a.user_id=u.id
                              WHERE u.username='demo-jc-01' AND a.effective_to IS NULL""")
            assignment = str(cursor.fetchone()["assignment_id"])
        credentials = {"username": "demo-jc-01", "password": self.db.account_passwords["demo-jc-01"]}
        payload = {"request_key": uuid4().hex, "expected_assignment_id": assignment,
                   "business_date": DAY, "service_id": "care-60", "amount_cents": 5999}

        async def traffic(cookies=None, include_business=False):
            settings = work_db.WorkSettings.from_test_environ()
            app = create_app(settings)
            headers = {"Origin": settings.origin, TEST_RUN_HEADER: app.state.work_test_run}
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.origin,
                                             headers=headers, cookies=cookies) as client:
                    result = {}
                    for path in ("/api/live", "/api/health", "/api/ready"):
                        result[path] = self.report(await client.get(path))
                    if include_business:
                        result["read"] = self.report(await client.get(BASE, params={"day": DAY}))
                        result["write"] = self.report(await client.post(BASE, json=payload))
                        client.cookies.clear()
                    result["login"] = self.report(await client.post("/api/auth/login", json=credentials))
                    return result, dict(client.cookies)

        healthy, old_session = asyncio.run(traffic())
        self.assertEqual(healthy["/api/ready"]["status"], 200)
        self.assertTrue(healthy["login"]["set_cookie"])
        before = self.fingerprint_rows()
        path = self.operator.restore_directory
        previous = json.loads((path / "current.json").read_text())["generation"]
        old_approval = (path / f"approved-{previous}.json").read_bytes()
        with self.logical_backup() as restore:
            generation = work_db.migration_restore_begin(self.operator)
            self.assertNotEqual(generation, previous)
            restore()

        with self.db.sql() as cursor:
            cursor.execute("SELECT mode FROM phase1_migration_state WHERE id=1")
            self.assertEqual(cursor.fetchone()["mode"], "open")
        self.assertEqual(before, self.fingerprint_rows())
        blocked, _ = asyncio.run(traffic(old_session, include_business=True))
        self.assertEqual(blocked["/api/live"]["status"], 200)
        for key in ("/api/ready", "/api/health", "login", "read", "write"):
            self.assertEqual((blocked[key]["status"], blocked[key]["set_cookie"]), (503, False), key)

        with self.assertRaises(work_migrations.MigrationError):
            work_db.migration_restore_begin(self.runtime)
        (path / f"approved-{generation}.json").write_bytes(old_approval)
        replayed, _ = asyncio.run(traffic())
        self.assertEqual(replayed["/api/ready"]["status"], 503)
        self.assertEqual(before, self.fingerprint_rows())
        self.assertEqual(work_db.migration_verify(self.operator).mode, "open")
        restored_approval = json.loads((path / f"approved-{generation}.json").read_text())
        self.assertEqual(restored_approval["generation"], generation)
        self.assertEqual(before, self.fingerprint_rows())
        reopened, _ = asyncio.run(traffic())
        self.assertEqual(reopened["/api/ready"]["status"], 200)
        self.assertTrue(reopened["login"]["set_cookie"])

        with work_db.work_transaction(self.runtime):
            pass
        following = work_db.migration_restore_begin(self.operator)
        with self.assertRaises(work_db.DatabaseUnavailable):
            with work_db.work_transaction(self.runtime):
                self.fail("Warm Runtime used a previous generation")
        invalidated, _ = asyncio.run(traffic())
        self.assertEqual(invalidated["/api/ready"]["status"], 503)
        self.assertEqual(work_db.migration_verify(self.operator).mode, "open")
        restarted, _ = asyncio.run(traffic())
        self.assertEqual(restarted["/api/ready"]["status"], 200)
        print("WP20_RESTORE=" + json.dumps({
            "generations": [previous, generation, following], "operator": restored_approval["operator"],
            "approved_utc": restored_approval["approved_utc"], "history": restored_approval["history"],
            "grant_fingerprints": restored_approval["grants"], "restored_database_mode": "open",
            "initial": healthy, "blocked": blocked, "replayed": replayed, "verified": reopened,
            "invalidated": invalidated, "restart": restarted, "stable_preapproval_row_fingerprints": before,
        }), flush=True)

    @contextmanager
    def blocker(self):
        with closing(pymysql.connect(host="127.0.0.1", port=self.db.port, database=DATABASE,
                                    user="root", password=self.db.db_passwords["root"], autocommit=True,
                                    ssl_ca=str(self.db.cert), ssl_verify_cert=True, ssl_verify_identity=True,
                                    cursorclass=pymysql.cursors.DictCursor)) as connection, connection.cursor() as cursor:
            self.db._verify_owner(cursor)
            cursor.execute("LOCK TABLES record_requests WRITE")
            try:
                yield
            finally:
                cursor.execute("UNLOCK TABLES")

    def mysql_state(self):
        with self.db.sql() as cursor:
            cursor.execute("SELECT IS_USED_LOCK(%s) AS owner", (DATABASE + "_phase11",))
            owner = cursor.fetchone()["owner"]
            cursor.execute("SELECT mode FROM phase1_migration_state WHERE id=1")
            gate = cursor.fetchone()["mode"]
            cursor.execute("""SELECT t.PROCESSLIST_ID AS session_id, m.LOCK_STATUS AS state
                              FROM performance_schema.metadata_locks m
                              JOIN performance_schema.threads t ON t.THREAD_ID=m.OWNER_THREAD_ID
                              WHERE m.OBJECT_SCHEMA=DATABASE() AND m.OBJECT_NAME='record_requests'
                              AND m.LOCK_STATUS='PENDING'""")
            return {"named_lock_owner": owner, "gate": gate, "waiting_metadata": cursor.fetchall()}

    def wait_blocked(self):
        until = monotonic() + 7
        while monotonic() < until:
            state = self.mysql_state()
            if state["named_lock_owner"] and state["waiting_metadata"]:
                self.assertEqual(state["gate"], "maintenance")
                self.assertEqual(state["waiting_metadata"][0]["session_id"], state["named_lock_owner"])
                return state
            sleep(.03)
        self.fail("Did not observe verifier waiting on metadata")

    def assert_lock_released(self, session_id):
        with self.db.sql() as cursor:
            cursor.execute("SELECT COUNT(*) AS live FROM information_schema.processlist WHERE ID=%s", (session_id,))
            self.assertEqual(cursor.fetchone()["live"], 0)
        state = self.mysql_state()
        self.assertIsNone(state["named_lock_owner"])
        self.assertFalse(state["waiting_metadata"])
        self.assertEqual(state["gate"], "maintenance")
        return state

    def competing_process(self):
        source = """
import json
from os import getpid
from time import monotonic
from app import work_db, work_migrations
operator = work_db.WorkSettings.from_test_environ(migration=True)
with work_db.connect(operator) as connection, connection.cursor() as cursor:
    work_db.check_scope(cursor, operator)
    start = monotonic()
    work_migrations.lock_migrations(cursor, operator.database)
    print(json.dumps({"pid": getpid(), "mysql_session": connection.thread_id(), "acquire_seconds": monotonic() - start}))
"""
        child = self.db.command([sys.executable, "-B", "-c", source], timeout=12)
        self.assertEqual(child.returncode, 0, self.db.redact(child.stderr))
        result = json.loads(child.stdout)
        self.assertNotEqual(result["pid"], os.getpid())
        self.assertLess(result["acquire_seconds"], 5)
        return result

    def test_lock_01_through_06_server_timeout_and_watchdog(self):
        results = {}
        for name, deadline, mysql_codes in (
                ("server_wait", work_db.RECOVERY_DEADLINE, "1205"), ("deadline", 1.5, "1317|2013")):
            with self.subTest(name=name):
                prior = self.fingerprint_rows()
                with patch.object(work_db, "RECOVERY_DEADLINE", deadline), ThreadPoolExecutor(max_workers=1) as pool:
                    with self.blocker():
                        start = monotonic()
                        awaiting = pool.submit(work_db.migration_verify, self.operator)
                        waiting = self.wait_blocked()
                        with self.assertRaisesRegex(work_db.DatabaseUnavailable, rf"MySQL (?:{mysql_codes})") as failed:
                            awaiting.result(timeout=9)
                        elapsed = monotonic() - start
                        after = self.assert_lock_released(waiting["named_lock_owner"])
                        competitor = self.competing_process()
                    self.assertEqual(work_db.migration_verify(self.operator).mode, "open")
                self.assertEqual(prior, self.fingerprint_rows())
                mysql_code = int(re.search(r"MySQL (\d+)", str(failed.exception))[1])
                results[name] = {"pending": waiting, "after_timeout": after, "mysql_code": mysql_code,
                                 "elapsed_seconds": elapsed, "competing_process": competitor, "retry": "open",
                                 "unchanged_row_fingerprints": prior}
        print("WP20_LOCK_TIMEOUT=" + json.dumps(results), flush=True)

    def test_lock_07_process_exit_releases_session(self):
        with self.blocker():
            with subprocess.Popen([sys.executable, "-B", "-m", "app.work_db", "verify"],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as verifier:
                try:
                    waiting = self.wait_blocked()
                    verifier.terminate()
                    exit_code = verifier.wait(timeout=5)
                    end = monotonic() + 6
                    while monotonic() < end and self.mysql_state()["named_lock_owner"] is not None:
                        sleep(.05)
                    after = self.assert_lock_released(waiting["named_lock_owner"])
                finally:
                    if verifier.poll() is None:
                        verifier.terminate()
        self.assertEqual(work_db.migration_verify(self.operator).mode, "open")
        print("WP20_LOCK_PROCESS_EXIT=" + json.dumps({"pending": waiting, "after": after, "child_exit": exit_code,
                                                   "retry": "open"}), flush=True)
