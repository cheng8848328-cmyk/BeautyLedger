"""Offline regressions for the WP10a acceptance blockers."""

from dataclasses import replace
import io
import json
import os
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

from app import work_db, work_verify
from app.main import TEST_LAUNCH_HEADER, TEST_RUN_HEADER, create_app
from app.work_migrations import MIGRATIONS, MigrationError, load_migrations


class CompatibilityEntryTests(unittest.TestCase):
    def check_refusal(self, environment):
        with (patch.dict(os.environ, environment, clear=True),
              patch("app.work_db.connect") as connect,
              patch("app.work_db.migrate") as migrate,
              patch("app.work_verify.subprocess.call") as child,
              patch("sys.stderr", new_callable=io.StringIO)):
            for command in ("scope", "integration", "browser"):
                with self.subTest(command=command):
                    self.assertEqual(work_verify.main([command]), 2)
            connect.assert_not_called()
            migrate.assert_not_called()
            child.assert_not_called()

    def test_development_verification_does_not_connect_or_migrate(self):
        self.check_refusal({"BL1_ENV": "work-development", "BL1_MYSQL_DATABASE": "beautyledger_dev"})

    def test_missing_test_configuration_is_rejected_before_work(self):
        self.check_refusal({"BL1_ENV": "work-test", "BL1_MYSQL_DATABASE": "beautyledger_dev"})

    def test_unsafe_test_database_name_is_rejected_before_work(self):
        self.check_refusal({"BL1_ENV": "work-test", "BL1_TEST_MYSQL_DATABASE": "beautyledger_dev"})


class BrowserInstanceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"BL1_MFA_KEY": token_hex(32), "BL1_MFA_KEY_ID": "synthetic"}))
        self.settings = work_db.WorkSettings(
            "work-test", "beautyledger_test", 5001, "bl1_test_runtime", token_hex(16),
            Path(__file__), token_hex(16), "https://127.0.0.1:5005",
            test_server_uuid="00000000-0000-0000-0000-000000000001",
        )
        self.writes = []

    def make_app(self, settings=None, launch=None):
        app = create_app(settings or self.settings, browser_launch=launch)

        @app.post("/api/synthetic-write")
        async def record():
            self.writes.append(app.state.work_test_run)
            return {"ok": True}

        return app

    def client(self, app):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=self.settings.origin)

    async def send(self, app, run=None):
        headers = {TEST_RUN_HEADER: run} if run is not None else {}
        async with self.client(app) as client:
            return await client.post("/api/synthetic-write", headers=headers)

    async def test_current_instance_allows_the_bound_test_write(self):
        app = self.make_app()
        self.assertEqual((await self.send(app, app.state.work_test_run)).status_code, 200)
        self.assertEqual(self.writes, [app.state.work_test_run])

    async def test_same_origin_replacement_work_test_rejects_old_run(self):
        first, replacement = self.make_app(), self.make_app()
        self.assertNotEqual(first.state.work_test_run, replacement.state.work_test_run)
        self.assertEqual((await self.send(replacement, first.state.work_test_run)).status_code, 403)
        self.assertEqual(self.writes, [])

    async def test_same_origin_replacement_development_rejects_test_marker(self):
        first = self.make_app()
        dev = replace(self.settings, environment="work-development", database="beautyledger_dev",
                      test_server_uuid=None)
        self.assertEqual((await self.send(self.make_app(dev), first.state.work_test_run)).status_code, 403)
        self.assertEqual(self.writes, [])

    async def test_no_run_identity_means_no_synthetic_write(self):
        self.assertEqual((await self.send(self.make_app())).status_code, 403)
        self.assertEqual(self.writes, [])

    async def test_health_issues_binding_only_to_owned_launch(self):
        launch = token_hex(32)
        app = self.make_app(launch=launch)
        with patch("app.main.work_transaction"):
            async with self.client(app) as client:
                self.assertNotIn("test_run", (await client.get("/api/health")).json())
                response = await client.get("/api/health", headers={TEST_LAUNCH_HEADER: launch})
                self.assertEqual(response.json()["test_run"], app.state.work_test_run)
                self.assertEqual(response.json()["browser_launch"], launch)


class ContractTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        for p in MIGRATIONS.glob("001_work.*"):
            (self.directory / p.name).write_bytes(p.read_bytes())

    def test_trivial_old_verifier_cannot_register_ddl(self):
        (self.directory / "002_fixture.sql").write_text("CREATE TABLE fixture (id INT) ENGINE=InnoDB;",
                                                        encoding="utf-8")
        (self.directory / "002_fixture.verify.sql").write_text("SELECT 1 AS verified;", encoding="utf-8")
        with self.assertRaises(MigrationError):
            load_migrations(self.directory)

    def test_incomplete_contract_cannot_register_ddl(self):
        (self.directory / "002_fixture.sql").write_text("CREATE TABLE fixture (id INT) ENGINE=InnoDB;",
                                                        encoding="utf-8")
        (self.directory / "002_fixture.schema.json").write_text(
            json.dumps({"before": {"fixture": None}, "after": {"fixture": "SELECT 1"}}), encoding="utf-8")
        with self.assertRaisesRegex(MigrationError, "full SHOW CREATE"):
            load_migrations(self.directory)

    def test_legacy_fingerprint_is_pinned_even_before_first_apply(self):
        path = self.directory / "001_work.sql"
        path.write_bytes(path.read_bytes() + b"\n")
        with self.assertRaisesRegex(MigrationError, "original 001"):
            load_migrations(self.directory)
