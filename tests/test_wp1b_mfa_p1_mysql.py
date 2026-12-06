"""Regression coverage of the three independent MFA security review findings."""

import asyncio
from base64 import b32decode
from contextlib import contextmanager
from queue import SimpleQueue
from secrets import token_bytes, token_urlsafe
import subprocess
import sys
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException

from app import work_mfa, work_mfa_crypto
from app.main import create_app
from app.work_auth import COOKIE, digest_password
from app.work_db import synthetic_test_transaction
from app.work_mfa_policy import issue_owner_bootstrap
from test_work_ledger import OTHER, STORE
from test_wp1b_mfa_mysql import CONFIRM, EMPLOYEE, MANAGER, OWNER, REPLACE, VERIFY, MfaFixture


@contextmanager
def reject_mysql_write(db, operation, table, condition="TRUE"):
    # db.sql() checks the disposable runner's process, UUID, port and data directory.
    with db.sql() as sql:
        sql.execute(f"""CREATE TRIGGER synthetic_write_fault BEFORE {operation} ON {table}
            FOR EACH ROW BEGIN IF {condition} THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='Synthetic database write failure';
            END IF; END""")
    try:
        yield
    finally:
        with db.sql() as sql:
            sql.execute("DROP TRIGGER synthetic_write_fault")


@contextmanager
def synchronize_challenge_requests(parties):
    original = work_mfa.lock_challenge
    connections = SimpleQueue()
    barrier = Barrier(parties, timeout=15)

    def enter(cursor, request):
        cursor.execute("SELECT CONNECTION_ID() AS id")
        connections.put(cursor.fetchone()["id"])
        barrier.wait()
        return original(cursor, request)

    with patch.object(work_mfa, "lock_challenge", side_effect=enter):
        yield connections


class MfaAccountLimitTests(MfaFixture):
    def attempt_state(self):
        return self.read("SELECT * FROM mfa_attempt_state WHERE user_id=%s", (self.member(OWNER)["user_id"],))[0]

    async def restarted_process_status(self):
        script = """
import asyncio, json, os
import httpx
from app.main import create_app, TEST_RUN_HEADER
from app.work_db import WorkSettings

async def check():
    settings = WorkSettings.from_test_environ()
    app = create_app(settings)
    headers = {"Origin": settings.origin, TEST_RUN_HEADER: app.state.work_test_run}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=settings.origin,
                                 headers=headers) as client:
        password = json.loads(os.environ["BL1_TEST_ACCOUNT_PASSWORDS"])["demo-owner"]
        login = await client.post("/api/auth/login", json={"username":"demo-owner", "password":password})
        assert login.status_code == 200 and login.json().get("auth_step") == "code"
        print((await client.post("/api/auth/mfa/verify", json={"code":"invalid"})).status_code)

asyncio.run(check())
"""
        result = await asyncio.to_thread(subprocess.run, [sys.executable, "-B", "-c", script],
                                         capture_output=True, text=True, timeout=20,
                                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(result.returncode, 0, "Replacement process did not complete the synthetic verification.")
        return result.stdout.strip()

    async def test_browser_source_challenge_and_app_changes_share_the_same_budget(self):
        await self.enroll()
        first = self.client(source="192.0.2.10")
        self.assertEqual((await self.password_login(first, OWNER)).status_code, 200)
        for _ in range(4):
            await self.expect(first, VERIFY, {"code": "invalid"}, 401)
        second = self.client(source="198.51.100.20")
        self.assertEqual((await self.password_login(second, OWNER)).status_code, 200)
        await self.expect(first, VERIFY, {"code": "invalid"}, 401)
        await self.expect(second, VERIFY, {"code": "invalid"}, 429)
        state = self.attempt_state()
        self.assertEqual((state["consecutive_failures"], state["cooldown_until"]), (5, self.mfa_clock + 60))
        self.assertEqual(await self.restarted_process_status(), "429")
        self.assertEqual(self.attempt_state(), state)

        restarted = self.client(app=create_app(self.settings), source="203.0.113.30")
        self.assertEqual((await self.password_login(restarted, OWNER)).status_code, 200)
        code = self.next_code(self.mfa_secrets[OWNER])
        await self.expect(restarted, VERIFY, {"code": code}, 429)
        self.assertEqual(self.attempt_state(), state)
        self.mfa_clock = state["cooldown_until"]
        stale = self.client(cookies=dict(restarted.cookies))
        await self.expect(restarted, VERIFY, {"code": self.next_code(self.mfa_secrets[OWNER])})
        self.assertFalse(self.read("SELECT user_id FROM mfa_attempt_state"))
        self.assertFalse(self.read("SELECT user_id FROM mfa_challenges WHERE purpose='login'"))
        await self.expect(stale, VERIFY, {"code": "invalid"}, 401)
        await self.assert_closed(stale)

    async def test_concurrent_failures_on_one_account_are_counted_once_each(self):
        await self.enroll()
        tab, _ = await self.challenge(OWNER)
        copy = self.client(cookies=dict(tab.cookies), source="192.0.2.40")
        results = await asyncio.gather(self.post(tab, VERIFY, {"code":"invalid"}),
                                       self.post(copy, VERIFY, {"code":"invalid"}))
        self.assertEqual([r.status_code for r in results], [401, 401])
        self.assertEqual(self.attempt_state()["consecutive_failures"], 2)
        self.assertEqual(self.read("SELECT attempts FROM mfa_challenges WHERE purpose='login'"), [{"attempts":2}])

    async def test_parallel_password_requests_leave_one_login_challenge(self):
        await self.enroll()
        clients = [self.client(source=f"192.0.2.{host}") for host in range(1, 9)]
        responses = await asyncio.gather(*(self.password_login(tab, OWNER) for tab in clients))
        self.assertEqual(sorted(response.status_code for response in responses), [200] * 5 + [429] * 3)
        self.assertEqual(len(self.read("SELECT user_id FROM mfa_challenges WHERE purpose='login'")), 1)
        accepted = [tab for tab, result in zip(clients, responses) if result.status_code == 200]
        attempts = await asyncio.gather(*(self.post(tab, VERIFY, {"code":"invalid"}) for tab in accepted))
        self.assertEqual([result.status_code for result in attempts], [401] * 5)
        self.assertEqual(self.attempt_state()["consecutive_failures"], 1)

    async def test_progressive_cooldown_and_locked_authenticator_allow_recovery(self):
        _, secret, codes = await self.enroll()
        for number, duration in ((5,60), (10,300), (15,900), (20,0)):
            tab, _ = await self.challenge(OWNER)
            for _ in range(4):
                await self.expect(tab, VERIFY, {"code":"invalid"}, 401)
            await self.expect(tab, VERIFY, {"code":"invalid"}, 429)
            state = self.attempt_state()
            self.assertEqual(state["consecutive_failures"], number)
            self.assertEqual(state["cooldown_until"], self.mfa_clock + duration)
            self.assertEqual(bool(state["authenticator_locked"]), number == 20)
            self.mfa_clock += duration
        employee = self.client()
        result = await self.password_login(employee, EMPLOYEE)
        self.assertEqual(result.status_code, 200)
        self.assertNotIn("auth_step", result.json())
        await self.assert_stores(employee, [STORE])

        locked, _ = await self.challenge(OWNER)
        await self.expect(locked, VERIFY, {"code":self.next_code(secret)}, 429)
        await self.expect(locked, VERIFY, {"code":codes[0]})
        self.assertFalse(self.read("SELECT user_id FROM mfa_attempt_state"))

    async def test_approved_manager_reset_can_rebind_a_locked_authenticator(self):
        owner, _, _ = await self.enroll()
        await self.enroll(MANAGER)
        target = self.member(MANAGER)["user_id"]
        with synthetic_test_transaction(self.operator) as db:
            db.execute("""INSERT INTO mfa_attempt_state(user_id,consecutive_failures,authenticator_locked)
                VALUES (%s,20,1)""", (target,))
        await self.expect(owner, self.reset_path(), {"request_key":uuid4().hex})
        self.assertTrue(self.read("SELECT user_id FROM mfa_attempt_state WHERE user_id=%s", (target,)))
        await self.enroll(MANAGER)
        self.assertFalse(self.read("SELECT user_id FROM mfa_attempt_state WHERE user_id=%s", (target,)))

    async def check_thresholds_with_audit_failure(self, thresholds, recheck):
        _, secret, _ = await self.enroll()
        self.mfa_clock += work_mfa_crypto.PERIOD
        sessions = self.read("SELECT token_hash FROM staff_sessions")
        with reject_mysql_write(self.db, "INSERT", "mfa_audit_logs"):
            for count, delay in thresholds:
                tab, _ = await self.challenge(OWNER)
                for _ in range(4):
                    await self.expect(tab, VERIFY, {"code": "invalid"}, 401)
                await self.expect(tab, VERIFY, {"code": "invalid"}, 429)
                state = self.attempt_state()
                self.assertEqual(state["consecutive_failures"], count)
                self.assertEqual(state["cooldown_until"], self.mfa_clock + delay)
                self.assertEqual(bool(state["authenticator_locked"]), count == 20)
                self.assertFalse(self.read("SELECT token_hash FROM mfa_challenges WHERE purpose='login'"))
                if count in recheck:
                    correct = work_mfa_crypto.totp(secret, self.mfa_clock // work_mfa_crypto.PERIOD)
                    await self.expect(tab, VERIFY, {"code": correct}, 401)
                    fresh, _ = await self.challenge(OWNER)
                    await self.expect(fresh, VERIFY, {"code": correct}, 429)
                    self.assertEqual(self.attempt_state(), state)
                    self.assertNotIn(COOKIE, fresh.cookies)
                self.mfa_clock += delay
        self.assertEqual(self.read("SELECT token_hash FROM staff_sessions"), sessions)
        self.assertNotIn("mfa_account_cooldown", self.audit_events())
        self.assertNotIn("mfa_authenticator_locked", self.audit_events())

    async def test_fifth_failure_and_challenge_retirement_survive_audit_write_error(self):
        await self.check_thresholds_with_audit_failure(((5, 60),), {5})

    async def test_tenth_and_fifteenth_failures_survive_audit_write_errors(self):
        await self.check_thresholds_with_audit_failure(((5, 60), (10, 300), (15, 900)), {10, 15})

    async def test_twentieth_failure_locks_authenticator_despite_audit_write_error(self):
        await self.check_thresholds_with_audit_failure(((5, 60), (10, 300), (15, 900), (20, 0)), {20})

    async def test_failed_attempt_state_write_refuses_invalid_and_valid_totp(self):
        owner, secret, _ = await self.enroll()
        tab, _ = await self.challenge(OWNER)
        sessions = self.read("SELECT token_hash FROM staff_sessions")
        before = self.read("SELECT last_step FROM mfa_credentials")
        correct = self.next_code(secret)
        with reject_mysql_write(self.db, "UPDATE", "mfa_attempt_state",
                                "NEW.consecutive_failures > OLD.consecutive_failures"):
            for code in ("invalid", correct):
                response = await self.expect(tab, VERIFY, {"code": code}, 503)
                self.assertNotIn("set-cookie", response.headers)
                await self.assert_closed(tab)
            response = await self.expect(owner, REPLACE, {"code": correct}, 503)
            self.assertNotIn("set-cookie", response.headers)
            self.assertEqual(self.read("SELECT token_hash FROM staff_sessions"), sessions)
            self.assertEqual(self.read("SELECT last_step FROM mfa_credentials"), before)
            self.assertFalse(self.read("SELECT * FROM mfa_attempt_state"))
        await self.expect(tab, VERIFY, {"code": correct})

    async def test_challenge_attempt_write_failure_keeps_account_limit_committed(self):
        _, secret, _ = await self.enroll()
        correct = self.next_code(secret)
        wrong = next(f"{value:06d}" for value in range(4)
                     if work_mfa_crypto.matching_step(secret, f"{value:06d}", self.mfa_clock) is None)
        tab, _ = await self.challenge(OWNER)
        sessions = self.read("SELECT token_hash FROM staff_sessions")
        challenge_sql = "SELECT attempts FROM mfa_challenges WHERE purpose='login'"
        self.assertFalse(self.read("SELECT user_id FROM mfa_attempt_state"))
        self.assertEqual(self.read(challenge_sql), [{"attempts": 0}])

        with reject_mysql_write(self.db, "UPDATE", "mfa_challenges"):
            for count in range(1, 6):
                result = await self.expect(tab, VERIFY, {"code": wrong}, 503)
                self.assertNotIn("set-cookie", result.headers)
                self.assertNotIn(COOKIE, tab.cookies)
                state = self.attempt_state()
                attempts = self.read(challenge_sql)[0]["attempts"]
                cooldown = state["cooldown_until"] - self.mfa_clock
                self.assertEqual(state["consecutive_failures"], count)
                self.assertEqual(attempts, 0)
                self.assertEqual(cooldown, 60 if count == 5 else 0)
                self.assertEqual(self.read("SELECT token_hash FROM staff_sessions"), sessions)
                print(f"CHALLENGE_UPDATE_FAULT http={result.status_code} failures={count - 1}->{count} "
                      f"challenge_attempts=0->{attempts} cooldown_seconds={cooldown} "
                      "new_sessions=0 set_cookie_headers=0", flush=True)

            fresh, _ = await self.challenge(OWNER)
            denied = await self.expect(fresh, VERIFY, {"code": correct}, 429)
            self.assertNotIn("set-cookie", denied.headers)
            await self.assert_closed(fresh)
            self.assertEqual(self.attempt_state(), state)
            self.assertEqual(self.read("SELECT token_hash FROM staff_sessions"), sessions)
            print(f"CORRECT_TOTP_WITH_COOLDOWN http={denied.status_code} "
                  "failures=5 cooldown_seconds=60 new_sessions=0 set_cookie_headers=0", flush=True)

        denied = await self.expect(fresh, VERIFY, {"code": correct}, 429)
        self.assertNotIn("set-cookie", denied.headers)
        self.assertEqual(self.attempt_state(), state)
        self.assertEqual(self.read(challenge_sql), [{"attempts": 0}])
        self.assertEqual(self.read("SELECT token_hash FROM staff_sessions"), sessions)
        print(f"CHALLENGE_FAULT_REMOVED http={denied.status_code} "
              "failures=5 cooldown_seconds=60 new_sessions=0 set_cookie_headers=0", flush=True)
        self.mfa_clock = state["cooldown_until"]
        next_correct = work_mfa_crypto.totp(secret, self.mfa_clock // work_mfa_crypto.PERIOD)
        await self.expect(fresh, VERIFY, {"code": next_correct})
        self.assertIn(COOKIE, fresh.cookies)
        self.assertFalse(self.read("SELECT user_id FROM mfa_attempt_state"))

    async def test_parallel_failures_commit_exact_thresholds_and_audit_once(self):
        await self.enroll()
        for count, delay in ((5, 60), (10, 300), (15, 900), (20, 0)):
            tab, _ = await self.challenge(OWNER)
            clients = [self.client(cookies=dict(tab.cookies)) for _ in range(5)]
            with synchronize_challenge_requests(len(clients)) as connections:
                responses = await asyncio.gather(*(self.post(client, VERIFY, {"code": "invalid"})
                                                   for client in clients))
            self.assertEqual(len({connections.get_nowait() for _ in clients}), len(clients))
            self.assertEqual(sorted(response.status_code for response in responses), [401] * 4 + [429])
            state = self.attempt_state()
            self.assertEqual((state["consecutive_failures"], state["cooldown_until"], bool(state["authenticator_locked"])),
                             (count, self.mfa_clock + delay, count == 20))
            self.mfa_clock += delay
        events = self.read("""SELECT actor_id,target_id,operation,reason,request_id,occurred_at FROM mfa_audit_logs
            WHERE operation IN ('mfa_account_cooldown','mfa_authenticator_locked') ORDER BY id""")
        self.assertEqual([(row["operation"], row["reason"]) for row in events],
                         [("mfa_account_cooldown", f"failed_attempt_{count}") for count in (5, 10, 15)]
                         + [("mfa_authenticator_locked", "too_many_attempts")])
        target = self.member(OWNER)["user_id"]
        for row in events:
            self.assertEqual((row["actor_id"], row["target_id"]), (target, target))
            self.assertEqual(len(row["request_id"]), 32)
            self.assertIsNotNone(row["occurred_at"])


class MfaBindingAuthorizationTests(MfaFixture):
    def bootstrap(self):
        with synthetic_test_transaction(self.operator) as db:
            return issue_owner_bootstrap(db, OWNER, uuid4().hex)

    @contextmanager
    def additional_owner(self):
        name = f"demo-owner-{uuid4().hex[:12]}"
        salt, password = token_bytes(16), token_urlsafe(24)
        with synthetic_test_transaction(self.operator) as db:
            db.execute("""INSERT INTO users(username,role,password_salt,password_hash)
                VALUES (%s,'owner',%s,%s)""", (name, salt, digest_password(password, salt)))
            target = db.lastrowid
        try:
            yield name, password
        finally:
            with synthetic_test_transaction(self.operator) as db:
                db.execute("DELETE FROM mfa_challenges WHERE user_id=%s", (target,))
                db.execute("DELETE FROM mfa_audit_logs WHERE actor_id=%s OR target_id=%s", (target, target))
                db.execute("DELETE FROM mfa_enrollment_authorizations WHERE target_user_id=%s", (target,))
                db.execute("DELETE FROM users WHERE id=%s", (target,))

    async def needs_authorization(self, user, **options):
        tab = self.client()
        result = await self.password_login(tab, user, **options)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(set(result.json()), {"mode", "auth_step"})
        self.assertEqual(result.json()["auth_step"], "enrollment_authorization_required")
        self.assertNotIn(COOKIE, tab.cookies)
        self.assertNotIn(work_mfa.PREAUTH_COOKIE, tab.cookies)
        await self.assert_closed(tab)
        return tab

    async def test_password_only_cannot_bootstrap_or_authorize_another_admin(self):
        partial = await self.needs_authorization(OWNER)
        await self.needs_authorization(MANAGER)
        await self.expect(partial, self.reset_path().replace("mfa-reset","mfa-enrollment"), {}, 401)
        await self.expect(partial, VERIFY, {"code":"invalid"}, 401)
        self.assertFalse(self.read("SELECT user_id FROM mfa_credentials"))
        self.assertFalse(self.read("SELECT user_id FROM mfa_challenges"))

    async def test_bootstrap_once_and_persistently_closes_when_first_owner_enrolls(self):
        grant = self.bootstrap()
        self.assertFalse(self.read("SELECT token_hash FROM staff_sessions"))
        issued = self.read("SELECT issuance_source,issued_by,consumed_at,token_digest FROM mfa_enrollment_authorizations")[0]
        self.assertEqual((issued["issuance_source"],issued["issued_by"],issued["consumed_at"]), ("bootstrap",None,None))
        self.assertFalse(issued["token_digest"] == grant.encode("ascii"))
        with self.assertRaises(HTTPException) as duplicate:
            self.bootstrap()
        self.assertEqual(duplicate.exception.status_code, 409)
        owner, setup = await self.challenge(OWNER, "setup", enrollment_code=grant)
        await self.expect(owner, VERIFY, {"code": self.next_code(b32decode(setup.json()["setup_key"]))})
        await self.expect(owner, CONFIRM, {"saved":True})
        self.assertIsNotNone(self.read("SELECT closed_at FROM mfa_bootstrap")[0]["closed_at"])
        after = await self.password_login(self.client(), OWNER, enrollment_code=grant)
        self.assertEqual(after.json()["auth_step"], "code")
        self.assertNotIn("setup_key", after.json())
        with synthetic_test_transaction(self.operator) as db:
            db.execute("DELETE FROM mfa_credentials WHERE user_id=%s", (self.member(OWNER)["user_id"],))
        with self.assertRaises(HTTPException) as closed:
            self.bootstrap()
        self.assertEqual(closed.exception.status_code, 409)
        await self.needs_authorization(OWNER, enrollment_code=grant)

    async def test_grant_subject_expiry_and_pending_resumption(self):
        original = self.bootstrap()
        await self.needs_authorization(MANAGER, enrollment_code=original)
        self.mfa_clock += 600
        await self.needs_authorization(OWNER, enrollment_code=original)
        fresh = self.bootstrap()
        first, setup = await self.challenge(OWNER, "setup", enrollment_code=fresh)
        await self.expect(first, VERIFY, {"code":self.next_code(b32decode(setup.json()["setup_key"]))})
        self.assertFalse(self.read("SELECT user_id FROM mfa_credentials"))
        self.mfa_clock += 300
        await self.expect(first, CONFIRM, {"saved":True}, 401)
        second, new_setup = await self.challenge(OWNER, "setup", enrollment_code=fresh)
        self.assertFalse(setup.json()["setup_key"] == new_setup.json()["setup_key"])
        await self.expect(second, VERIFY, {"code":self.next_code(b32decode(new_setup.json()["setup_key"]))})
        await self.expect(second, CONFIRM, {"saved":True})
        self.assertEqual(len(self.read("SELECT id FROM mfa_enrollment_authorizations WHERE consumed_at IS NOT NULL")), 1)

    async def test_manager_issuance_is_scoped_and_reset_requires_new_bound_purpose(self):
        owner, _, _ = await self.enroll()
        employee = await self.signed()
        url = self.reset_path().replace("mfa-reset","mfa-enrollment")
        await self.expect(employee, url, {}, 403)
        await self.expect(owner, self.reset_path(EMPLOYEE).replace("mfa-reset","mfa-enrollment"), {}, 404)
        initial = (await self.expect(owner, url, {})).json()["enrollment_code"]
        await self.expect(owner, self.reset_path(), {"request_key":uuid4().hex})
        await self.needs_authorization(MANAGER)
        await self.needs_authorization(MANAGER, enrollment_code=initial)
        self.add_membership(self.member(MANAGER)["user_id"], OTHER, active=False)
        owner_other = self.member(OWNER, OTHER)["id"]
        with synthetic_test_transaction(self.operator) as db:
            db.execute("UPDATE store_memberships SET active=0 WHERE id=%s", (owner_other,))
        await self.expect(owner, url, {}, 404)
        with synthetic_test_transaction(self.operator) as db:
            db.execute("UPDATE store_memberships SET active=1 WHERE id=%s", (owner_other,))
        reset = await self.expect(owner, url, {})
        pending, setup = await self.challenge(MANAGER, "setup", enrollment_code=reset.json()["enrollment_code"])
        await self.expect(pending, VERIFY, {"code":self.next_code(b32decode(setup.json()["setup_key"]))})
        await self.expect(pending, CONFIRM, {"saved":True})
        lifecycle = self.read("""SELECT purpose,issued_by,revoked_at,consumed_at,request_id
            FROM mfa_enrollment_authorizations WHERE target_user_id=%s ORDER BY id""", (self.member(MANAGER)["user_id"],))
        self.assertEqual([row["purpose"] for row in lifecycle], ["initial_bind","reset_bind"])
        self.assertIsNotNone(lifecycle[0]["revoked_at"])
        self.assertIsNotNone(lifecycle[1]["consumed_at"])
        self.assertEqual(lifecycle[1]["issued_by"], self.member(OWNER)["user_id"])
        self.assertEqual(lifecycle[1]["request_id"], reset.headers["x-request-id"])

    async def test_new_owner_needs_authorization_from_existing_mfa_owner(self):
        owner, _, _ = await self.enroll()
        name, password, salt = "demo-other-owner", token_urlsafe(24), token_bytes(16)
        with synthetic_test_transaction(self.operator) as db:
            db.execute("""INSERT INTO users(username,role,password_salt,password_hash)
                VALUES (%s,'owner',%s,%s)""", (name,salt,digest_password(password,salt)))
            target = db.lastrowid
        try:
            pending = await self.needs_authorization(name, password=password)
            grant = await self.expect(owner, "/api/auth/mfa/owner-enrollment", {"username":name})
            setup = await self.password_login(pending, name, password, enrollment_code=grant.json()["enrollment_code"])
            self.assertEqual(setup.status_code, 200)
            await self.expect(pending, VERIFY, {"code":self.next_code(b32decode(setup.json()["setup_key"]))})
            await self.expect(pending, CONFIRM, {"saved":True})
            await self.expect(owner, "/api/auth/mfa/owner-enrollment", {"username":name}, 409)
        finally:
            with synthetic_test_transaction(self.operator) as db:
                for table in ("staff_sessions","mfa_challenges","mfa_recovery_codes","mfa_credentials","mfa_attempt_state"):
                    db.execute(f"DELETE FROM {table} WHERE user_id=%s", (target,))
                db.execute("DELETE FROM mfa_audit_logs WHERE actor_id=%s OR target_id=%s", (target,target))
                db.execute("DELETE FROM mfa_enrollment_authorizations WHERE target_user_id=%s", (target,))
                db.execute("DELETE FROM users WHERE id=%s", (target,))

    async def test_same_role_accounts_cannot_exchange_enrollment_authorizations(self):
        owner, _, _ = await self.enroll()
        path = "/api/auth/mfa/owner-enrollment"
        with self.additional_owner() as (first, first_password), self.additional_owner() as (second, second_password):
            first_grant = (await self.expect(owner, path, {"username": first})).json()["enrollment_code"]
            second_grant = (await self.expect(owner, path, {"username": second})).json()["enrollment_code"]
            await self.needs_authorization(first, password=first_password, enrollment_code=second_grant)
            await self.needs_authorization(second, password=second_password, enrollment_code=first_grant)
            self.assertFalse(self.read("SELECT user_id FROM mfa_challenges"))
            self.assertEqual(len(self.read("SELECT user_id FROM staff_sessions")), 1)
            self.assertEqual(len(self.read("SELECT user_id FROM mfa_credentials")), 1)
            for name, password, grant in ((first, first_password, first_grant), (second, second_password, second_grant)):
                await self.challenge(name, "setup", password=password, enrollment_code=grant)

    async def test_parallel_bootstrap_issuance_has_one_winner_across_accounts(self):
        barrier = Barrier(2, timeout=15)

        def issue(name):
            try:
                with synthetic_test_transaction(self.operator) as db:
                    db.execute("SELECT CONNECTION_ID() AS id")
                    connection = db.fetchone()["id"]
                    barrier.wait()
                    issue_owner_bootstrap(db, name, uuid4().hex)
                return connection, 200
            except HTTPException as error:
                return connection, error.status_code

        with self.additional_owner() as (other, _):
            results = await asyncio.gather(asyncio.to_thread(issue, OWNER), asyncio.to_thread(issue, other))
            self.assertEqual(len({connection for connection, _ in results}), 2)
            self.assertEqual(sorted(status for _, status in results), [200, 409])
            self.assertEqual(len(self.read("""SELECT id FROM mfa_enrollment_authorizations
                WHERE issuance_source='bootstrap' AND expires_at>%s AND consumed_at IS NULL AND revoked_at IS NULL""",
                                          (self.mfa_clock,))), 1)
            self.assertEqual(self.audit_events(), ["mfa_enrollment_authorized"])
            self.assertFalse(self.read("SELECT user_id FROM staff_sessions"))

    async def test_parallel_confirmation_consumes_grant_and_issues_session_once(self):
        pending, setup = await self.challenge(OWNER, "setup")
        code = self.next_code(b32decode(setup.json()["setup_key"]))
        await self.expect(pending, VERIFY, {"code": code})
        copy = self.client(cookies=dict(pending.cookies))
        clients = (pending, copy)
        with synchronize_challenge_requests(2) as connections:
            responses = await asyncio.gather(*(self.post(tab, CONFIRM, {"saved": True}) for tab in clients))
        self.assertNotEqual(connections.get_nowait(), connections.get_nowait())
        self.assertEqual(sorted(response.status_code for response in responses), [200, 401])
        for tab, response in zip(clients, responses):
            self.assertEqual(COOKIE in tab.cookies, response.status_code == 200)
        grants = self.read("SELECT consumed_at,revoked_at FROM mfa_enrollment_authorizations")
        self.assertEqual(len(grants), 1)
        self.assertIsNotNone(grants[0]["consumed_at"])
        self.assertIsNone(grants[0]["revoked_at"])
        self.assertEqual(len(self.read("SELECT generation FROM mfa_credentials")), 1)
        self.assertEqual(self.read("SELECT mfa_generation AS generation FROM staff_sessions"),
                         self.read("SELECT generation FROM mfa_credentials"))
        self.assertEqual(len(self.read("SELECT code_hash FROM mfa_recovery_codes")), 8)
        self.assertEqual(self.audit_events().count("mfa_enrolled"), 1)
        self.assertFalse(self.read("SELECT token_hash FROM mfa_challenges"))

    async def test_mysql_error_after_grant_consumption_leaves_manager_reset_intact(self):
        owner, _, _ = await self.enroll()
        original, _, _ = await self.enroll(MANAGER)
        await self.expect(owner, self.reset_path(), {"request_key": uuid4().hex})
        await self.assert_closed(original)
        target = self.member(MANAGER)["user_id"]
        credential_sql = "SELECT generation,secret_box,revoked_at FROM mfa_credentials WHERE user_id=%s"
        grant_sql = """SELECT consumed_at,revoked_at FROM mfa_enrollment_authorizations
            WHERE target_user_id=%s AND purpose='reset_bind'"""
        retired = self.read(credential_sql, (target,))
        self.assertIsNone(retired[0]["secret_box"])
        self.assertIsNotNone(retired[0]["revoked_at"])
        pending, setup = await self.challenge(MANAGER, "setup")
        await self.expect(pending, VERIFY, {"code": self.next_code(b32decode(setup.json()["setup_key"]))})
        sessions = self.read("SELECT token_hash FROM staff_sessions")
        with reject_mysql_write(self.db, "INSERT", "mfa_credentials",
                                "EXISTS (SELECT 1 FROM mfa_enrollment_authorizations "
                                "WHERE target_user_id=NEW.user_id AND purpose='reset_bind' AND consumed_at IS NOT NULL)"):
            response = await self.expect(pending, CONFIRM, {"saved": True}, 503)
            self.assertNotIn("set-cookie", response.headers)
        self.assertEqual(self.read(grant_sql, (target,)), [{"consumed_at": None, "revoked_at": None}])
        self.assertEqual(self.read(credential_sql, (target,)), retired)
        self.assertFalse(self.read("SELECT code_hash FROM mfa_recovery_codes WHERE user_id=%s", (target,)))
        self.assertEqual(self.read("SELECT token_hash FROM staff_sessions"), sessions)
        await self.assert_closed(pending)
        await self.expect(pending, CONFIRM, {"saved": True})
        self.assertNotEqual(self.read(credential_sql, (target,))[0]["generation"], retired[0]["generation"])
        self.assertIsNotNone(self.read(grant_sql, (target,))[0]["consumed_at"])
        await self.assert_stores(pending, [STORE])


class MfaRecoveryReservationTests(MfaFixture):
    async def last_code(self):
        owner, secret, codes = await self.enroll()
        target = self.member(OWNER)["user_id"]
        with synthetic_test_transaction(self.operator) as db:
            db.execute("""UPDATE mfa_recovery_codes SET consumed_at=UTC_TIMESTAMP(6)
                WHERE user_id=%s AND code_hash<>%s""", (target,work_mfa_crypto.recovery_hash(codes[-1])))
        return owner, secret, codes[-1]

    async def replacement(self, code):
        tab, _ = await self.challenge(OWNER, "recover_replace", recover_authenticator=True)
        result = await self.expect(tab, VERIFY, {"code":code})
        self.assertEqual(result.json()["auth_step"], "setup")
        self.assertNotIn(COOKIE, tab.cookies)
        await self.assert_closed(tab)
        return tab, b32decode(result.json()["setup_key"])

    def last_code_state(self, code):
        return self.read("SELECT consumed_at FROM mfa_recovery_codes WHERE code_hash=%s",
                         (work_mfa_crypto.recovery_hash(code),))[0]["consumed_at"]

    async def test_last_code_is_consumed_only_when_new_generation_is_confirmed(self):
        owner, prior, code = await self.last_code()
        old_generation = self.read("SELECT generation FROM mfa_credentials")[0]["generation"]
        pending, secret = await self.replacement(code)
        self.assertFalse(prior == secret)
        self.assertIsNone(self.last_code_state(code))
        row = self.read("SELECT user_id,generation,reserved_at,expires_at FROM mfa_recovery_reservations")[0]
        self.assertEqual(row["generation"], old_generation)
        self.assertEqual(row["expires_at"] - row["reserved_at"], 300)
        await self.expect(pending, VERIFY, {"code":"invalid"}, 401)
        await self.expect(pending, CONFIRM, {"saved":True}, 401)
        self.assertIsNone(self.last_code_state(code))
        self.assertEqual((await owner.get("/api/auth/session")).status_code, 200)
        await self.expect(pending, VERIFY, {"code":self.next_code(secret)})
        await self.expect(pending, CONFIRM, {"saved":True})
        await self.assert_closed(owner)
        await self.assert_stores(pending, sorted(["crawford-lane","jalan-sultan",STORE]))
        self.assertFalse(self.read("SELECT challenge_hash FROM mfa_recovery_reservations"))
        self.assertFalse(self.read("SELECT code_hash FROM mfa_recovery_codes WHERE generation=%s", (old_generation,)))
        self.assertEqual(self.read("""SELECT reason FROM mfa_audit_logs
            WHERE operation='mfa_recovery_code_used'"""), [{"reason":"replace_confirmed"}])
        new, _ = await self.challenge(OWNER)
        await self.expect(new, VERIFY, {"code":code}, 401)
        await self.expect(new, VERIFY, {"code":self.next_code(secret)})

    async def test_expiry_and_cancel_release_the_last_code_without_consuming_it(self):
        _, _, code = await self.last_code()
        abandoned, secret = await self.replacement(code)
        self.mfa_clock += 300
        await self.expect(abandoned, VERIFY, {"code":self.next_code(secret)}, 401)
        self.assertIsNone(self.last_code_state(code))
        self.assertFalse(self.read("SELECT challenge_hash FROM mfa_recovery_reservations"))
        cancelled, _ = await self.replacement(code)
        await self.expect(cancelled, "/api/auth/logout", {}, 204)
        self.assertIsNone(self.last_code_state(code))
        self.assertFalse(self.read("SELECT challenge_hash FROM mfa_recovery_reservations"))
        self.assertEqual(self.read("SELECT reason FROM mfa_audit_logs WHERE operation='mfa_recovery_released' ORDER BY id"),
                         [{"reason":"expired"},{"reason":"cancelled"}])

    async def test_live_reservation_blocks_regular_login_and_other_replacement(self):
        _, _, code = await self.last_code()
        await self.replacement(code)
        login, _ = await self.challenge(OWNER)
        other, _ = await self.challenge(OWNER, "recover_replace", recover_authenticator=True)
        attempts = await asyncio.gather(self.post(login, VERIFY, {"code":code}), self.post(other, VERIFY, {"code":code}))
        self.assertEqual([result.status_code for result in attempts], [401,401])
        self.assertIsNone(self.last_code_state(code))
        self.assertEqual(len(self.read("SELECT challenge_hash FROM mfa_recovery_reservations")), 1)

    async def test_parallel_requests_cannot_make_two_reservations(self):
        _, _, code = await self.last_code()
        tab, _ = await self.challenge(OWNER, "recover_replace", recover_authenticator=True)
        copy = self.client(cookies=dict(tab.cookies))
        results = await asyncio.gather(self.post(tab, VERIFY, {"code":code}), self.post(copy, VERIFY, {"code":code}))
        self.assertEqual(sorted(result.status_code for result in results), [200,401])
        self.assertEqual(len(self.read("SELECT challenge_hash FROM mfa_recovery_reservations")), 1)
        self.assertIsNone(self.last_code_state(code))

    async def test_one_active_code_cannot_win_both_login_and_replacement(self):
        _, _, code = await self.last_code()
        login, _ = await self.challenge(OWNER)
        replacement, _ = await self.challenge(OWNER, "recover_replace", recover_authenticator=True)
        normal, restricted = await asyncio.gather(self.post(login, VERIFY, {"code":code}),
                                                  self.post(replacement, VERIFY, {"code":code}))
        self.assertEqual(sorted([normal.status_code, restricted.status_code]), [200,401])
        rows = self.read("SELECT challenge_hash FROM mfa_recovery_reservations")
        if normal.status_code == 200:
            self.assertIsNotNone(self.last_code_state(code))
            self.assertFalse(rows)
        else:
            self.assertIsNone(self.last_code_state(code))
            self.assertEqual(len(rows), 1)
            self.assertNotIn(COOKIE, replacement.cookies)

    async def test_failed_transaction_restores_reservation_credential_and_original_session(self):
        owner, _, code = await self.last_code()
        old = self.read("SELECT generation FROM mfa_credentials")
        pending, secret = await self.replacement(code)
        await self.expect(pending, VERIFY, {"code":self.next_code(secret)})
        original = work_mfa.audit

        def fail_switch(*args, **kwargs):
            if args[3] == "mfa_credential_replaced":
                raise RuntimeError("synthetic switch failure")
            return original(*args, **kwargs)

        with patch("app.work_mfa.audit", side_effect=fail_switch):
            await self.expect(pending, CONFIRM, {"saved":True}, 500)
        self.assertEqual(self.read("SELECT generation FROM mfa_credentials"), old)
        self.assertIsNone(self.last_code_state(code))
        self.assertEqual(len(self.read("SELECT challenge_hash FROM mfa_recovery_reservations")), 1)
        self.assertEqual((await owner.get("/api/auth/session")).status_code, 200)
        await self.expect(pending, CONFIRM, {"saved":True})
        await self.assert_closed(owner)

    async def test_recovery_code_used_for_business_login_cannot_be_reserved(self):
        _, _, code = await self.last_code()
        login, _ = await self.challenge(OWNER)
        await self.expect(login, VERIFY, {"code":code})
        self.assertIsNotNone(self.last_code_state(code))
        replacement, _ = await self.challenge(OWNER, "recover_replace", recover_authenticator=True)
        await self.expect(replacement, VERIFY, {"code":code}, 401)
        self.assertFalse(self.read("SELECT challenge_hash FROM mfa_recovery_reservations"))
