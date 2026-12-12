"""Real MySQL integration tests. An explicitly marked synthetic test schema is mandatory."""

import asyncio
from base64 import b32decode
from dataclasses import replace
import json
import os
from threading import Barrier
from time import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
import pymysql

from app import work_ledger
from app.main import TEST_RUN_HEADER, create_app
from app.work_auth import COOKIE
from app.work_mfa_crypto import PERIOD, totp
from app.work_mfa_policy import issue_owner_bootstrap
from app.work_db import (
    HOST, DatabaseUnavailable, TestDatabaseConfigurationError, WorkSettings, close_work_connections, migrate,
    synthetic_test_transaction, verify_test_database,
)
from app.work_migrations import load_migrations


STORE = "joo-chiat"
OTHER = "jalan-sultan"
DAY = "2026-11-30"
BASE = f"/api/work/stores/{STORE}/records"


def seed_confirmed_assignments(db):
    db.execute("""INSERT INTO employment_assignments
        (membership_id,employee_id,user_id,store_id,confirmed_at,effective_from,start_basis,approved_by)
        SELECT m.id,u.employee_id,u.id,m.store_id,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6),'SYSTEM_CONFIRMED',o.id
        FROM users u JOIN store_memberships m ON m.user_id=u.id AND m.active=1
        JOIN users o ON o.username='demo-owner'
        WHERE u.role='employee' AND u.enabled=1
        AND (SELECT COUNT(*) FROM store_memberships other WHERE other.user_id=u.id)=1
        AND NOT EXISTS (SELECT 1 FROM employment_assignments a WHERE a.employee_id=u.employee_id)""")


class WorkLedgerFixture(unittest.IsolatedAsyncioTestCase):
    confirmed_assignments = False

    @classmethod
    def setUpClass(cls):
        cls.settings = WorkSettings.from_test_environ()
        cls.operator = WorkSettings.from_test_environ(migration=True)
        if cls.settings.username == cls.operator.username:
            raise TestDatabaseConfigurationError("Use separate synthetic runtime and migration accounts.")
        try:
            cls.passwords = json.loads(os.environ.get("BL1_TEST_ACCOUNT_PASSWORDS", ""))
        except ValueError:
            raise TestDatabaseConfigurationError("Set BL1_TEST_ACCOUNT_PASSWORDS for the seeded synthetic accounts.") from None
        if not isinstance(cls.passwords, dict) or any(
                not isinstance(cls.passwords.get(account), str) or not cls.passwords[account].strip()
                for account in ("demo-jc-01", "demo-jc-02", "demo-manager", "demo-owner")):
            raise TestDatabaseConfigurationError("Set BL1_TEST_ACCOUNT_PASSWORDS for the seeded synthetic accounts.")
        verify_test_database(cls.settings)
        state = verify_test_database(cls.operator)
        print(json.dumps({"environment": cls.operator.environment, "host": HOST, "port": cls.operator.port,
                          "database": cls.operator.database, "schema_version": state.version,
                          "pending": [item.name for item in state.pending]}), flush=True)
        if state.pending:
            raise TestDatabaseConfigurationError("Apply the pending migrations on the verified synthetic schema first.")

    async def asyncSetUp(self):
        with synthetic_test_transaction(self.operator) as db:
            for table in ("record_audit_logs", "record_requests", "service_records", "staff_sessions", "login_limits",
                          "employment_assignments", "mfa_audit_logs", "mfa_challenges",
                          "mfa_recovery_codes", "mfa_credentials", "mfa_attempt_state",
                          "mfa_enrollment_authorizations", "mfa_bootstrap"):
                db.execute(f"DELETE FROM {table}")
            db.execute("UPDATE users SET enabled=1")
            db.execute("UPDATE store_memberships SET active=1")
            if self.confirmed_assignments:
                seed_confirmed_assignments(db)
        self.app = create_app(self.settings)
        self.mfa_clock = int(time())
        self.mfa_secrets = {}
        self.enrollment_issuer = None
        self.enterContext(patch("app.work_mfa_crypto.now_seconds", side_effect=lambda: self.mfa_clock))

    def client(self, app=None, cookies=None, *, source="127.0.0.1"):
        target = app or self.app
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=target, client=(source, 123)),
                                   base_url=self.settings.origin, cookies=cookies,
                                   headers={TEST_RUN_HEADER: target.state.work_test_run})
        self.addAsyncCleanup(client.aclose)
        return client

    async def password_login(self, client, username="demo-jc-01", password=None, **options):
        return await self.post(client, "/api/auth/login", {"username":username,
            "password": self.passwords[username] if password is None else password, **options})

    async def enrollment_grant(self, username):
        if username == "demo-owner":
            with synthetic_test_transaction(self.operator) as db:
                return issue_owner_bootstrap(db, username, uuid4().hex)
        if self.enrollment_issuer is None:
            self.enrollment_issuer = await self.signed("demo-owner")
        if username == "demo-manager":
            row = self.read("""SELECT m.id FROM store_memberships m JOIN users u ON u.id=m.user_id
                WHERE m.store_id=%s AND u.username=%s""", (STORE, username))[0]
            response = await self.post(self.enrollment_issuer,
                f"/api/work/stores/{STORE}/memberships/{row['id']}/mfa-enrollment", {})
        else:
            response = await self.post(self.enrollment_issuer, "/api/auth/mfa/owner-enrollment", {"username":username})
        self.assertEqual(response.status_code, 200)
        return response.json()["enrollment_code"]

    def next_code(self, secret):
        self.mfa_clock += PERIOD
        return totp(secret, self.mfa_clock // PERIOD)

    async def login(self, client, username="demo-jc-01", password=None):
        result = await self.password_login(client, username, password)
        if result.status_code != 200 or not (step := result.json().get("auth_step")):
            return result
        if step == "enrollment_authorization_required":
            code = await self.enrollment_grant(username)
            result = await self.password_login(client, username, password, enrollment_code=code)
            self.assertEqual(result.status_code, 200)
            step = result.json().get("auth_step")
        if step == "setup":
            self.mfa_secrets[username] = b32decode(result.json()["setup_key"])
        secret = self.mfa_secrets[username]
        result = await self.post(client, "/api/auth/mfa/verify", {"code": self.next_code(secret)})
        if result.status_code == 200 and result.json().get("auth_step") == "save_codes":
            result = await self.post(client, "/api/auth/mfa/confirm", {"saved": True})
        return result

    async def signed(self, username="demo-jc-01"):
        client = self.client()
        self.assertEqual((await self.login(client,username)).status_code, 200)
        return client

    def post(self, client, url, payload):
        return client.post(url,json=payload,headers={"Origin":self.settings.origin})

    def record_command(self, **overrides):
        rows = self.read("""SELECT a.assignment_id FROM employment_assignments a
            JOIN users u ON u.id=a.user_id WHERE u.username='demo-jc-01' AND a.effective_to IS NULL""")
        # Use a well-formed reference even in tests where the employee has no current assignment.
        assignment_id = str(rows[0]["assignment_id"]) if rows else "1"
        return {"request_key": uuid4().hex, "expected_assignment_id": assignment_id, **overrides}

    def row(self, **overrides):
        return self.record_command(business_date=DAY, service_id="care-60", amount_cents=5999) | overrides

    async def draft(self, client, **overrides):
        response = await self.post(client, BASE, self.row(**overrides))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["record"]

    async def submit(self, client, record, **overrides):
        return await self.post(client,f"{BASE}/{record['id']}/submit",
                               self.record_command(revision=record["revision"]) | overrides)

    def read(self, sql, parameters=()):
        with synthetic_test_transaction(self.operator) as db:
            db.execute(sql,parameters)
            return db.fetchall()


class WorkLedgerTests(WorkLedgerFixture):
    confirmed_assignments = True

    def test_migration_is_repeatable_and_all_tables_are_innodb(self):
        self.operator.require_synthetic_test()
        migrate(self.operator)
        self.assertEqual(self.read("SELECT version FROM phase1_schema_versions ORDER BY version"),
                         [{"version": migration.version} for migration in load_migrations()])
        self.assertEqual(self.read("SELECT COUNT(*) AS n FROM information_schema.tables WHERE table_schema=DATABASE() AND engine<>'InnoDB'"),[{"n":0}])

    async def test_individual_password_and_cookie_flags(self):
        client = self.client()
        result = await self.login(client)
        self.assertEqual(result.status_code,200)
        self.assertEqual(result.json()["role"],"employee")
        for value in ("HttpOnly","Secure","SameSite=strict","Path=/"):
            self.assertIn(value,result.headers["set-cookie"])
        self.assertEqual((await self.login(client,"demo-jc-02",self.passwords["demo-jc-01"])).status_code,401)
        data = self.read("SELECT password_salt,password_hash FROM users")
        self.assertEqual(len(data),len({row["password_salt"] for row in data}))
        self.assertTrue(all(len(row["password_hash"])==32 for row in data))

    async def test_bad_password_unknown_login_and_rate_limiting(self):
        client = self.client()
        for _ in range(5):
            wrong = await self.login(client,password="fictional-incorrect")
            self.assertEqual(wrong.status_code,401)
        unknown = await self.login(client,"fake-no-account", "fictional-incorrect")
        self.assertEqual(wrong.json()["error"]["code"],unknown.json()["error"]["code"])
        result = await self.login(client)
        self.assertEqual(result.status_code,429)
        self.assertEqual(result.headers["retry-after"],"300")

    async def test_disabled_account_denies_existing_session_and_login(self):
        client = await self.signed()
        with synthetic_test_transaction(self.operator) as db:
            db.execute("UPDATE users SET enabled=0 WHERE username='demo-jc-01'")
        self.assertEqual((await client.get(BASE,params={"day":DAY})).status_code,401)
        self.assertEqual((await self.login(client)).status_code,401)

    async def test_anonymous_expiry_and_logout(self):
        client = self.client(create_app(replace(self.settings,session_seconds=2)))
        self.assertEqual((await client.get(BASE,params={"day":DAY})).status_code,401)
        self.assertEqual((await self.login(client)).status_code,200)
        stored = dict(client.cookies)
        self.assertIn(COOKIE,stored)
        with patch("app.work_auth.time",return_value=9999999999):
            self.assertEqual((await client.get("/api/auth/session")).status_code,401)
        self.assertEqual((await self.post(client,"/api/auth/logout",{})).status_code,204)
        self.assertEqual((await self.client(cookies=stored).get("/api/auth/session")).status_code,401)

    async def test_required_same_origin_blocks_writes(self):
        client = await self.signed()
        for headers in ({},{"Origin":"https://example.invalid"}):
            self.assertEqual((await client.post(BASE,json=self.row(),headers=headers)).status_code,403)
        self.assertEqual(self.read("SELECT count(*) AS n FROM service_records"),[{"n":0}])

    async def test_store_scope_employee_manager_and_owner(self):
        worker = await self.signed()
        manager = await self.signed("demo-manager")
        owner = await self.signed("demo-owner")
        only = (await worker.get(f"/api/stores/{STORE}/employees")).json()["employees"]
        self.assertEqual([item["id"] for item in only],["jc-01"])
        for client in (worker,manager):
            self.assertEqual((await client.get(f"/api/work/stores/{OTHER}/records",params={"day":DAY})).status_code,404)
        directory = (await owner.get("/api/stores")).json()["stores"]
        self.assertEqual(len(directory),3)
        for item in directory:
            self.assertEqual((await owner.get(f"/api/work/stores/{item['id']}/records",params={"day":DAY})).status_code,200)
        self.assertEqual((await manager.get("/api/work/stores/unknown/records",params={"day":DAY})).status_code,404)

    async def test_employee_cannot_forge_identity_or_second_worker(self):
        client = await self.signed()
        for payload in (self.row(employee_id="jc-02"),self.row(second_employee_id="jc-01"),self.row(second_employee_id="js-01")):
            self.assertEqual((await self.post(client,BASE,payload)).status_code,422)
        self.assertEqual((await self.post(client,f"/api/work/stores/{OTHER}/records",self.row())).status_code,404)
        valid = await self.draft(client,second_employee_id="jc-02",discount_cents=801,booking_reference="SYNTHETIC-1")
        self.assertEqual(valid["employee_id"],"jc-01")
        self.assertEqual(valid["second_employee_id"],"jc-02")

    async def test_draft_edit_submit_and_manager_read_from_new_application(self):
        worker = await self.signed()
        manager = await self.signed("demo-manager")
        original = await self.draft(worker)
        target = f"{BASE}/{original['id']}"
        self.assertEqual((await manager.get(target)).status_code,404)
        edited = await self.post(worker,target+"/edit",self.row(revision=1,amount_cents=6000,note="虚构备注"))
        self.assertEqual(edited.status_code,200,edited.text)
        self.assertEqual(edited.json()["record"]["revision"],2)
        self.assertEqual((await self.post(worker,target+"/edit",self.row(revision=1))).status_code,409)
        self.assertEqual((await self.submit(worker,edited.json()["record"])).status_code,200)
        self.assertEqual((await self.post(worker,target+"/edit",self.row(revision=3))).status_code,409)
        self.assertEqual((await self.submit(manager,edited.json()["record"])).status_code,403)
        restored = self.client(create_app(self.settings),dict(manager.cookies))
        result = (await restored.get(target)).json()["record"]
        self.assertEqual(result["amount_cents"],6000)
        self.assertEqual(result["status"],"pending_review")
        self.assertEqual(result["created_by"],"demo-jc-01")
        self.assertTrue(result["submitted_at"])
        other = await self.signed("demo-jc-02")
        self.assertEqual((await other.get(target)).status_code,404)
        self.assertEqual((await other.get(BASE,params={"day":DAY})).json()["records"],[])
        history = self.read("SELECT operation,role,old_values,new_values,reason FROM record_audit_logs ORDER BY id")
        self.assertEqual([record["operation"] for record in history],["create_draft","edit_draft","submit"])
        self.assertEqual(json.loads(history[1]["old_values"])["amount_cents"],5999)
        self.assertEqual(json.loads(history[1]["new_values"])["amount_cents"],6000)
        self.assertTrue(all(row["role"]=="employee" and row["reason"] for row in history))

    async def test_replay_concurrency_and_conflicting_content(self):
        worker = await self.signed()
        token = self.client(cookies=dict(worker.cookies))
        payload = self.row()
        before_reservation = Barrier(2, timeout=15)
        reserve = work_ledger.reserve_command

        def concurrent_reservation(*args):
            before_reservation.wait()
            return reserve(*args)

        with patch.object(work_ledger, "reserve_command", side_effect=concurrent_reservation):
            left, right = await asyncio.gather(self.post(worker, BASE, payload), self.post(token, BASE, payload))
        self.assertEqual([left.status_code,right.status_code],[200,200])
        self.assertEqual(left.json(),right.json())
        response = await self.post(worker,BASE,{**payload,"amount_cents":6100})
        self.assertEqual(response.status_code,409)
        first = left.json()["record"]
        key = uuid4().hex
        a,b = await asyncio.gather(self.submit(worker,first,request_key=key),self.submit(token,first,request_key=key))
        self.assertEqual([a.status_code,b.status_code],[200,200])
        self.assertEqual(a.json(),b.json())
        self.assertEqual((await self.submit(worker,first)).status_code,409)
        self.assertEqual(self.read("SELECT count(*) AS n FROM service_records"),[{"n":1}])
        self.assertEqual(self.read("SELECT count(*) AS n FROM record_audit_logs"),[{"n":2}])

    async def test_invalid_amount_and_date_are_rejected(self):
        worker = await self.signed()
        for change in ({"amount_cents":-1},{"amount_cents":5.5},{"amount_cents":True},
                       {"business_date":"2026-02-30"},{"business_date":"0030-01-01"}):
            self.assertEqual((await self.post(worker,BASE,self.row(**change))).status_code,422)
        self.assertEqual(self.read("SELECT count(*) AS n FROM service_records"),[{"n":0}])

    async def test_mysql_rollback_leaves_no_record_audit_or_receipt(self):
        worker = await self.signed()
        payload = self.row()
        with patch("app.work_ledger.audit",side_effect=RuntimeError("Synthetic injected failure")):
            self.assertEqual((await self.post(worker,BASE,payload)).status_code,500)
        for table in ("service_records","record_audit_logs","record_requests"):
            self.assertEqual(self.read(f"SELECT count(*) AS n FROM {table}"),[{"n":0}])
        self.assertEqual((await self.post(worker,BASE,payload)).status_code,200)

    def test_foreign_key_and_append_only_audit_runtime_permissions(self):
        with self.assertRaises(DatabaseUnavailable) as invalid:
            with synthetic_test_transaction(self.settings) as db:
                db.execute("INSERT INTO staff_sessions(token_hash,user_id,expires_at) VALUES (%s,%s,%s)",
                           (bytes(32),999999999,9999999999))
        self.assertEqual(invalid.exception.__cause__.args[0],1452)
        for statement in ("UPDATE record_audit_logs SET reason='fake'", "DELETE FROM record_audit_logs"):
            with self.assertRaises(DatabaseUnavailable) as denied:
                with synthetic_test_transaction(self.settings) as db:
                    db.execute(statement)
            self.assertEqual(denied.exception.__cause__.args[0],1142)

    async def test_live_membership_revocation_is_scoped_and_audited(self):
        manager = await self.signed("demo-manager")
        owner = await self.signed("demo-owner")
        path = f"/api/work/stores/{STORE}/memberships"
        memberships = (await owner.get(path)).json()["memberships"]
        target = next(row for row in memberships if row["role"]=="manager")
        change = f"{path}/{target['id']}"
        payload = {"active":False,"reason":"合成门店验收","request_key":uuid4().hex}
        self.assertEqual((await self.post(manager,change,payload)).status_code,403)
        changed = await self.post(owner,change,payload)
        self.assertEqual(changed.status_code,200,changed.text)
        self.assertEqual((await manager.get(BASE,params={"day":DAY})).status_code,401)
        entry = self.read("SELECT role,operation,reason FROM record_audit_logs WHERE operation='permission_change'")
        self.assertEqual(entry,[{"role":"owner","operation":"permission_change","reason":"合成门店验收"}])
        restored = {**payload,"active":True,"request_key":uuid4().hex}
        self.assertEqual((await self.post(owner,change,restored)).status_code,200)
        self.assertEqual((await manager.get(BASE,params={"day":DAY})).status_code,401)
        fresh = await self.signed("demo-manager")
        self.assertEqual((await fresh.get(BASE,params={"day":DAY})).status_code,200)

    async def test_connection_failure_is_sanitized(self):
        close_work_connections(self.settings)
        with patch("app.work_db.connect", side_effect=pymysql.OperationalError(2003, "PRIVATE_SENTINEL")) as connect:
            response = await self.client().get("/api/health")
        connect.assert_called_once_with(self.settings)
        self.assertEqual(response.status_code,503)
        self.assertEqual(response.json()["error"]["code"],"DATABASE_UNAVAILABLE")
        self.assertNotIn("PRIVATE_SENTINEL",response.text)

    def test_production_mode_has_no_test_only_path(self):
        with patch.dict(os.environ,{"BL1_ENV":"production","BL1_TEST_PASSWORD":"fictional-credential"},clear=True):
            with self.assertRaises(ValueError):
                create_app()
