"""Administrator authentication through the application against synthetic MySQL."""

import asyncio
from base64 import b32decode
import os
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from app import work_ledger, work_mfa
from app.work_auth import COOKIE
from app.work_db import synthetic_test_transaction
from app.work_mfa import PREAUTH_COOKIE
from test_work_ledger import STORE
from test_wp1b_mysql import AccountFixture, SESSION, account_change


OWNER, MANAGER, EMPLOYEE = "demo-owner", "demo-manager", "demo-jc-01"
VERIFY, CONFIRM, REPLACE = ("/api/auth/mfa/" + action for action in ("verify", "confirm", "replace"))


class MfaFixture(AccountFixture):
    async def expect(self, tab, url, body, status=200):
        response = await self.post(tab, url, body)
        self.assertEqual(response.status_code, status)
        return response

    async def challenge(self, user, step="code", **options):
        tab = self.client()
        if step == "setup" and "enrollment_code" not in options:
            options["enrollment_code"] = await self.enrollment_grant(user)
        start = await self.password_login(tab, user, **options)
        self.assertEqual(start.status_code, 200)
        self.assertEqual(start.json()["auth_step"], step)
        self.assertIn(PREAUTH_COOKIE, tab.cookies)
        self.assertNotIn(COOKIE, tab.cookies)
        return tab, start

    async def enroll(self, user=OWNER):
        tab, start = await self.challenge(user, "setup")
        key = b32decode(start.json()["setup_key"])
        result = await self.expect(tab, VERIFY, {"code": self.next_code(key)})
        codes = result.json()["recovery_codes"]
        await self.expect(tab, CONFIRM, {"saved": True})
        self.mfa_secrets[user] = key
        return tab, key, codes

    def reset_path(self, user=MANAGER, store=STORE):
        return self.path(user, store, account=False) + "/mfa-reset"

    def audit_events(self):
        return [row["operation"] for row in self.read("SELECT operation FROM mfa_audit_logs ORDER BY id")]


class MfaEnrollmentTests(MfaFixture):
    async def test_owner_requires_factor_and_saved_recovery_codes_before_activation(self):
        tab, start = await self.challenge(OWNER, "setup")
        self.assertEqual(start.headers["cache-control"], "no-store")
        self.assertIn("HttpOnly", start.headers["set-cookie"])
        self.assertIn("SameSite=strict", start.headers["set-cookie"])
        details = start.json()
        self.assertTrue(details["setup_uri"].startswith("otpauth://totp/BeautyLedger:"))
        secret = b32decode(details["setup_key"])
        enrollment = self.read("SELECT secret_box,token_hash FROM mfa_challenges")[0]
        self.assertFalse(secret in enrollment["secret_box"])
        self.assertTrue(enrollment["token_hash"] != tab.cookies[PREAUTH_COOKIE].encode())
        self.assertFalse(self.read("SELECT user_id FROM staff_sessions"))
        await self.assert_closed(tab, "/api/stores")
        await self.expect(tab, CONFIRM, {"saved": True}, 401)
        recovery = await self.expect(tab, VERIFY, {"code": self.next_code(secret)})
        codes = recovery.json()["recovery_codes"]
        self.assertEqual(len(codes), 8)
        self.assertEqual(recovery.headers["cache-control"], "no-store")
        self.assertFalse(self.read("SELECT user_id FROM mfa_credentials"))
        self.assertFalse(self.read("SELECT user_id FROM staff_sessions"))
        await self.expect(tab, VERIFY, {"code": self.next_code(secret)}, 401)
        await self.expect(tab, CONFIRM, {"saved": False}, 422)
        await self.assert_closed(tab)
        stale = self.client(cookies=dict(tab.cookies))
        final = await self.expect(tab, CONFIRM, {"saved": True})
        self.assertEqual(final.json()["role"], "owner")
        self.assertNotIn(PREAUTH_COOKIE, tab.cookies)
        self.assertIn(COOKIE, tab.cookies)
        self.assertNotIn("recovery_codes", final.json())
        self.assertNotIn("setup_key", (await tab.get(SESSION)).json())
        await self.expect(stale, CONFIRM, {"saved": True}, 401)
        active = self.read("SELECT generation,key_id,last_step,secret_box FROM mfa_credentials")[0]
        self.assertFalse(secret in active["secret_box"])
        self.assertEqual(active["key_id"], "synthetic")
        self.assertEqual(self.read("SELECT mfa_generation FROM staff_sessions")[0]["mfa_generation"], active["generation"])
        self.assertEqual(len(self.read("SELECT code_hash FROM mfa_recovery_codes")), 8)
        self.assertEqual(self.audit_events(), ["mfa_enrollment_authorized", "mfa_enrollment_started", "mfa_enrolled"])

    async def test_employee_uses_existing_login_and_cannot_enter_mfa_routes(self):
        tab = self.client()
        login = await self.password_login(tab, EMPLOYEE)
        self.assertEqual(login.status_code, 200)
        self.assertNotIn("auth_step", login.json())
        self.assertNotIn(PREAUTH_COOKIE, tab.cookies)
        await self.assert_stores(tab, [STORE])
        await self.expect(tab, VERIFY, {"code": "invalid"}, 401)
        await self.expect(tab, REPLACE, {"code": "invalid"}, 403)
        self.assertEqual(self.read("SELECT mfa_generation FROM staff_sessions"), [{"mfa_generation": None}])
        self.assertFalse(self.audit_events())

    async def test_enrollment_challenge_does_not_accept_client_identity_or_time(self):
        tab, start = await self.challenge(MANAGER, "setup")
        secret = b32decode(start.json()["setup_key"])
        code = self.next_code(secret)
        for field, value in (("user_id", self.member(OWNER)["user_id"]), ("timestamp", self.mfa_clock)):
            await self.expect(tab, VERIFY, {"code": code, field: value}, 422)
        await self.expect(tab, VERIFY, {"code": code})
        result = await self.expect(tab, CONFIRM, {"saved": True})
        self.assertEqual(result.json()["role"], "manager")
        self.assertTrue(self.read("SELECT user_id FROM mfa_credentials WHERE user_id=%s", (self.member(MANAGER)["user_id"],)))

    async def test_mfa_values_are_confined_to_enrollment_and_never_logged_or_stored_in_clear(self):
        with self.assertLogs("uvicorn.error.beautyledger.phase1", level="INFO") as log:
            tab, setup = await self.challenge(OWNER, "setup")
            setup_key = setup.json()["setup_key"]
            code = self.next_code(b32decode(setup_key))
            saved = await self.expect(tab, VERIFY, {"code": code})
            codes = saved.json()["recovery_codes"]
            final = await self.expect(tab, CONFIRM, {"saved": True})
            requests = [await tab.get(route) for route in ("/", SESSION, "/api/stores", "/assets/app.js")]
            attempt, password_only = await self.challenge(OWNER)
            with synthetic_test_transaction(self.operator) as cursor:
                cursor.execute("UPDATE mfa_credentials SET secret_box=%s", (bytes(48),))
            failed = await self.expect(attempt, VERIFY, {"code": self.next_code(b32decode(setup_key))}, 503)

        surfaces = [final.text, password_only.text, failed.text, *log.output, *(response.text for response in requests)]
        for table in ("mfa_credentials", "mfa_challenges", "mfa_recovery_codes", "mfa_audit_logs"):
            surfaces.append(repr(self.read(f"SELECT * FROM {table}")))
        private_values = (setup_key, os.environ["BL1_MFA_KEY"], *codes,
                          *(value.replace("-", "") for value in codes))
        self.assertFalse(any(value in surface for value in private_values for surface in surfaces))
        self.assertFalse(any(f'"{code}"' in surface or f"'{code}'" in surface for surface in surfaces))
        self.assertEqual(failed.json()["error"]["code"], "DATABASE_UNAVAILABLE")


class MfaLoginTests(MfaFixture):
    async def test_password_only_and_wrong_code_do_not_grant_session(self):
        await self.enroll(MANAGER)
        tab, start = await self.challenge(MANAGER)
        self.assertEqual(set(start.json()), {"mode", "auth_step"})
        await self.assert_closed(tab, "/api/stores")
        wrong = await self.expect(tab, VERIFY, {"code": "invalid"}, 401)
        self.assertNotIn("set-cookie", wrong.headers)
        self.assertEqual(set(wrong.json()["error"]), {"code", "request_id"})
        self.assertEqual(self.read("SELECT attempts FROM mfa_challenges"), [{"attempts": 1}])
        result = await self.expect(tab, VERIFY, {"code": self.next_code(self.mfa_secrets[MANAGER])})
        self.assertEqual(result.json()["role"], "manager")
        await self.assert_stores(tab, [STORE])

    async def test_expiry_and_failure_limit_consume_challenges_and_are_audited_once(self):
        await self.enroll()
        expired, _ = await self.challenge(OWNER)
        self.mfa_clock += work_mfa.CHALLENGE_SECONDS
        code = self.next_code(self.mfa_secrets[OWNER])
        await self.expect(expired, VERIFY, {"code": code}, 401)
        await self.expect(expired, VERIFY, {"code": code}, 401)
        locked, _ = await self.challenge(OWNER)
        for _ in range(work_mfa.MAX_ATTEMPTS - 1):
            await self.expect(locked, VERIFY, {"code": "invalid"}, 401)
        await self.expect(locked, VERIFY, {"code": "invalid"}, 429)
        await self.expect(locked, VERIFY, {"code": code}, 401)
        self.assertFalse(self.read("SELECT token_hash FROM mfa_challenges"))
        self.assertEqual(self.audit_events().count("mfa_challenge_locked_or_expired"), 2)
        self.mfa_clock += 60
        fresh, _ = await self.challenge(OWNER)
        await self.expect(fresh, VERIFY, {"code": self.next_code(self.mfa_secrets[OWNER])})

    async def test_challenge_checks_live_password_binding(self):
        await self.enroll()
        tab, _ = await self.challenge(OWNER)
        original = self.read("SELECT password_salt FROM users WHERE username=%s", (OWNER,))[0]["password_salt"]
        with synthetic_test_transaction(self.operator) as cursor:
            cursor.execute("UPDATE users SET password_salt=%s WHERE username=%s", (bytes(16), OWNER))
        try:
            await self.expect(tab, VERIFY, {"code": self.next_code(self.mfa_secrets[OWNER])}, 401)
        finally:
            with synthetic_test_transaction(self.operator) as cursor:
                cursor.execute("UPDATE users SET password_salt=%s WHERE username=%s", (original, OWNER))


class MfaRecoveryTests(MfaFixture):
    async def test_recovery_code_is_single_use_and_does_not_disable_mfa(self):
        _, _, codes = await self.enroll()
        first, _ = await self.challenge(OWNER)
        result = await self.expect(first, VERIFY, {"code": codes[0]})
        self.assertEqual(result.json()["role"], "owner")
        second, _ = await self.challenge(OWNER)
        await self.expect(second, VERIFY, {"code": codes[0]}, 401)
        await self.assert_closed(second)
        records = self.read("SELECT code_hash,consumed_at FROM mfa_recovery_codes")
        self.assertTrue(all(len(row["code_hash"]) == 32 for row in records))
        self.assertEqual(sum(row["consumed_at"] is not None for row in records), 1)
        audit = self.read("SELECT actor_id,target_id,operation,reason,request_id,occurred_at FROM mfa_audit_logs")
        self.assertEqual(self.audit_events().count("mfa_recovery_code_used"), 1)
        for value in codes:
            self.assertFalse(value in repr(audit))


class MfaResetTests(MfaFixture):
    async def test_manager_reset_requires_scoped_owner_and_invalidates_factor_sessions_and_challenges(self):
        owner, _, _ = await self.enroll()
        manager, old_key, codes = await self.enroll(MANAGER)
        pending, _ = await self.challenge(MANAGER)
        employee = await self.signed()
        route = self.reset_path()
        body = {"request_key": uuid4().hex}
        await self.expect(manager, route, body, 403)
        await self.expect(employee, route, body, 403)
        await self.expect(owner, self.reset_path(EMPLOYEE), body, 404)
        await self.expect(owner, self.reset_path(OWNER), body, 404)
        await self.expect(owner, route, body)
        await self.assert_closed(manager, "/api/stores")
        await self.expect(pending, VERIFY, {"code": self.next_code(old_key)}, 401)
        target = self.member(MANAGER)["user_id"]
        revoked = self.read("SELECT revoked_at,secret_box FROM mfa_credentials WHERE user_id=%s", (target,))[0]
        self.assertIsNotNone(revoked["revoked_at"])
        self.assertIsNone(revoked["secret_box"])
        self.assertFalse(self.read("SELECT code_hash FROM mfa_recovery_codes WHERE user_id=%s", (target,)))
        following, start = await self.challenge(MANAGER, "setup")
        new_key = b32decode(start.json()["setup_key"])
        self.assertFalse(new_key == old_key)
        await self.expect(following, VERIFY, {"code": codes[0]}, 401)
        await self.expect(following, VERIFY, {"code": self.next_code(new_key)})
        await self.expect(following, CONFIRM, {"saved": True})
        await self.expect(owner, route, body, 409)
        await self.assert_stores(following, [STORE])
        self.assertEqual(self.audit_events().count("mfa_reset"), 1)

    async def test_owner_replacement_requires_existing_factor_and_retires_old_factor_at_confirmation(self):
        owner, old_key, old_codes = await self.enroll()
        other_session = await self.signed(OWNER)
        saved = self.client(cookies=dict(owner.cookies))
        await self.expect(owner, REPLACE, {"code": "invalid"}, 401)
        replacement = await self.expect(owner, REPLACE, {"code": old_codes[0]})
        new_key = b32decode(replacement.json()["setup_key"])
        self.assertFalse(new_key == old_key)
        self.assertEqual((await other_session.get(SESSION)).status_code, 200)
        codes = await self.expect(owner, VERIFY, {"code": self.next_code(new_key)})
        self.assertEqual(len(codes.json()["recovery_codes"]), 8)
        await self.expect(owner, CONFIRM, {"saved": True})
        await self.assert_closed(other_session)
        await self.assert_closed(saved)
        self.assertEqual((await owner.get(SESSION)).status_code, 200)
        next_login, _ = await self.challenge(OWNER)
        await self.expect(next_login, VERIFY, {"code": old_codes[1]}, 401)
        await self.expect(next_login, VERIFY, {"code": self.next_code(new_key)})
        self.assertEqual(self.audit_events().count("mfa_credential_replaced"), 1)


class MfaConcurrencyTests(MfaFixture):
    async def race(self, tabs, code):
        responses = await asyncio.gather(*(self.post(tab, VERIFY, {"code": code}) for tab in tabs))
        self.assertEqual(sorted(response.status_code for response in responses), [200, 401])

    async def test_same_totp_in_parallel_challenges_can_succeed_only_once(self):
        await self.enroll()
        tabs = [(await self.challenge(OWNER))[0] for _ in range(2)]
        await self.race(tabs, self.next_code(self.mfa_secrets[OWNER]))

    async def test_same_recovery_code_in_parallel_challenges_can_succeed_only_once(self):
        _, _, codes = await self.enroll()
        tabs = [(await self.challenge(OWNER))[0] for _ in range(2)]
        await self.race(tabs, codes[0])
        self.assertEqual(self.audit_events().count("mfa_recovery_code_used"), 1)

    async def test_same_preauth_can_mint_only_one_session_even_with_two_valid_codes(self):
        _, _, codes = await self.enroll()
        tab, _ = await self.challenge(OWNER)
        copy = self.client(cookies=dict(tab.cookies))
        results = await asyncio.gather(self.post(tab, VERIFY, {"code": codes[0]}),
                                       self.post(copy, VERIFY, {"code": codes[1]}))
        self.assertEqual(sorted(result.status_code for result in results), [200, 401])
        self.assertEqual(self.audit_events().count("mfa_recovery_code_used"), 1)

    async def overlap(self, patch_name, original, change):
        tab, _ = await self.challenge(MANAGER)
        code = self.next_code(self.mfa_secrets[MANAGER])
        changed, challenge_entered, release = Event(), Event(), Event()
        lock = work_mfa.lock_challenge

        def pause_after_change(*args):
            result = original(*args)
            changed.set()
            if not release.wait(4):
                raise RuntimeError("Synthetic mutation checkpoint timed out")
            return result

        def observe_login(*args):
            challenge_entered.set()
            return lock(*args)

        with patch(patch_name, side_effect=pause_after_change), patch("app.work_mfa.lock_challenge", side_effect=observe_login):
            pending_change = asyncio.create_task(change())
            try:
                self.assertTrue(await asyncio.to_thread(changed.wait, 3))
                pending_login = asyncio.create_task(self.post(tab, VERIFY, {"code": code}))
                self.assertTrue(await asyncio.to_thread(challenge_entered.wait, 3))
            finally:
                release.set()
            mutation, login = await asyncio.gather(pending_change, pending_login)
        self.assertEqual((mutation.status_code, login.status_code), (200, 401))
        self.assertNotIn(COOKIE, tab.cookies)

    async def test_reset_racing_a_login_cannot_mint_session_from_old_factor(self):
        owner, _, _ = await self.enroll()
        manager, _, _ = await self.enroll(MANAGER)
        await self.overlap("app.work_ledger.reset_manager_mfa", work_ledger.reset_manager_mfa,
                           lambda: self.post(owner, self.reset_path(), {"request_key": uuid4().hex}))
        await self.assert_closed(manager)

    async def test_disable_racing_mfa_cannot_mint_a_session_for_disabled_account(self):
        owner, _, _ = await self.enroll()
        manager, _, _ = await self.enroll(MANAGER)
        await self.overlap("app.work_ledger.audit_revocation", work_ledger.audit_revocation,
                           lambda: self.post(owner, self.path(MANAGER), account_change(False)))
        await self.assert_closed(manager)
