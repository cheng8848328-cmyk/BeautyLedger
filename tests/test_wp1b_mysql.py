"""Account lifecycle tests against the guarded synthetic MySQL instance."""

import asyncio
import json
from secrets import token_bytes, token_urlsafe
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from app import work_auth, work_ledger
from app.work_db import DatabaseUnavailable, synthetic_test_transaction
from test_work_ledger import BASE, DAY, OTHER, STORE, WorkLedgerFixture


SESSION = "/api/auth/session"
STORES = "/api/stores"
REASON = "Synthetic account lifecycle review"


def account_change(enabled):
    return {"enabled": enabled, "reason": REASON, "request_key": uuid4().hex}


def permission_change(active):
    return {"active": active, "reason": REASON, "request_key": uuid4().hex}


class AccountFixture(WorkLedgerFixture):
    confirmed_assignments = True

    def member(self, username="demo-jc-01", store=STORE):
        return self.read("""SELECT m.id,m.user_id FROM store_memberships m
            JOIN users u ON u.id=m.user_id WHERE u.username=%s AND m.store_id=%s""", (username, store))[0]

    def path(self, username="demo-jc-01", store=STORE, *, account=True):
        url = f"/api/work/stores/{store}/memberships/{self.member(username, store)['id']}"
        return url + "/account" if account else url

    def enabled(self, username="demo-jc-01"):
        return bool(self.read("SELECT enabled FROM users WHERE username=%s", (username,))[0]["enabled"])

    def add_membership(self, user, store, *, active=True):
        with synthetic_test_transaction(self.operator) as db:
            db.execute("INSERT INTO store_memberships(user_id,store_id,active) VALUES (%s,%s,%s)", (user, store, active))
            identifier = db.lastrowid
        self.addCleanup(self.remove_membership, identifier)

    def remove_membership(self, identifier):
        with synthetic_test_transaction(self.operator) as db:
            db.execute("DELETE FROM store_memberships WHERE id=%s", (identifier,))

    async def expect_status(self, client, path, body, status=200):
        response = await self.post(client, path, body)
        self.assertEqual(response.status_code, status, response.text)
        return response

    async def assert_closed(self, client, *paths):
        for path in (SESSION, *paths):
            self.assertEqual((await client.get(path)).status_code, 401, path)

    async def assert_stores(self, client, expected):
        response = await client.get(STORES)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([row["id"] for row in response.json()["stores"]], expected)


class AccountLifecycleTests(AccountFixture):
    async def test_employee_disable_rejects_all_sessions_and_preserves_existing_facts(self):
        owner = await self.signed("demo-owner")
        employee = await self.signed()
        second_session = await self.signed()
        record = await self.draft(employee)
        detail = f"{BASE}/{record['id']}"
        facts = self.read("SELECT * FROM service_records")
        assignments = self.read("SELECT * FROM employment_assignments")
        memberships = self.read("SELECT * FROM store_memberships")
        target = self.member()["user_id"]
        response = await self.expect_status(owner, self.path(), account_change(False))
        self.assertFalse(self.enabled())
        self.assertFalse(self.read("SELECT user_id FROM staff_sessions WHERE user_id=%s", (target,)))
        await self.assert_closed(employee, STORES, detail)
        await self.assert_closed(second_session, detail)
        await self.expect_status(employee, BASE, self.row(), 401)
        disabled = await self.login(self.client())
        unknown = await self.login(self.client(), "demo-absent", "invalid")
        self.assertEqual(disabled.status_code, 401)
        self.assertEqual(disabled.json()["error"]["code"], unknown.json()["error"]["code"])
        self.assertEqual(self.read("SELECT * FROM store_memberships"), memberships)
        self.assertEqual(self.read("SELECT * FROM employment_assignments"), assignments)
        self.assertEqual(self.read("SELECT * FROM service_records"), facts)

        events = self.read("""SELECT actor_id,operation,reason,occurred_at,old_values,new_values
            FROM record_audit_logs WHERE operation IN ('account_disable','session_revoke_all') ORDER BY id""")
        self.assertEqual([e["operation"] for e in events], ["session_revoke_all", "account_disable"])
        self.assertEqual({e["actor_id"] for e in events}, {self.member("demo-owner")["user_id"]})
        self.assertTrue(all(e["occurred_at"] and e["reason"] == REASON for e in events))
        for event in events:
            self.assertEqual(json.loads(event["old_values"])["user_id"], target)
            after = json.loads(event["new_values"])
            self.assertEqual(after["user_id"], target)
            self.assertEqual(after["request_id"], response.headers["x-request-id"])
        self.assertEqual(json.loads(events[0]["old_values"])["sessions"], 2)
        self.assertFalse(json.loads(events[1]["new_values"])["enabled"])

    async def test_account_restore_keeps_revoked_store_and_old_cookie_inactive(self):
        owner = await self.signed("demo-owner")
        employee = await self.signed()
        permission = self.path(account=False)
        await self.expect_status(owner, permission, permission_change(False))
        suspended = await self.signed()
        await self.assert_stores(suspended, [])
        await self.expect_status(owner, self.path(), account_change(False))
        await self.expect_status(owner, self.path(), account_change(True))
        await self.assert_closed(employee, STORES)
        await self.assert_closed(suspended, STORES)
        enabled = await self.signed()
        await self.assert_stores(enabled, [])
        self.assertEqual((await enabled.get(BASE, params={"day": DAY})).status_code, 404)
        await self.expect_status(owner, permission, permission_change(True))
        await self.assert_closed(enabled, STORES)
        await self.assert_stores(await self.signed(), [STORE])

    async def test_account_mutation_rejects_roles_origin_wrong_ids_and_partial_owner_scope(self):
        owner = await self.signed("demo-owner")
        manager = await self.signed("demo-manager")
        employee = await self.signed()
        path = self.path()
        command = account_change(False)
        for client, status in ((self.client(), 401), (employee, 403), (manager, 403)):
            await self.expect_status(client, path, command, status)
        self.assertEqual((await owner.post(path, json=command, headers={"Origin": "https://example.invalid"})).status_code, 403)
        for field, value in (("user_id", self.member("demo-manager")["user_id"]), ("store_id", OTHER), ("role", "owner")):
            await self.expect_status(owner, path, {**command, field: value}, 422)
        await self.expect_status(owner, path.replace(STORE, OTHER), command, 404)
        await self.expect_status(owner, path.replace(str(self.member()["id"]), "987654321"), command, 404)
        await self.expect_status(owner, self.path("demo-owner"), command, 404)
        self.add_membership(self.member()["user_id"], OTHER, active=False)
        with synthetic_test_transaction(self.operator) as db:
            db.execute("UPDATE store_memberships SET active=0 WHERE id=%s", (self.member("demo-owner", OTHER)["id"],))
        await self.expect_status(owner, path, command, 404)
        directory = await owner.get(f"/api/work/stores/{STORE}/memberships")
        matching = next(row for row in directory.json()["memberships"] if row["id"] == self.member()["id"])
        self.assertFalse(matching["can_manage_account"])
        self.assertTrue(self.enabled())
        self.assertFalse(self.read("SELECT id FROM record_audit_logs"))

    async def test_replayed_account_command_cannot_disable_a_restored_account(self):
        owner = await self.signed("demo-owner")
        command = account_change(False)
        await self.expect_status(owner, self.path(), command)
        await self.expect_status(owner, self.path(), account_change(True))
        await self.expect_status(owner, self.path(), command, 409)
        await self.expect_status(owner, self.path("demo-manager"), command, 409)
        self.assertTrue(self.enabled())
        self.assertTrue(self.enabled("demo-manager"))
        self.assertEqual(self.read("SELECT COUNT(*) AS n FROM record_audit_logs"), [{"n": 4}])
        await self.assert_stores(await self.signed(), [STORE])

    async def test_failed_account_audit_rolls_back_state_revocation_audit_and_request_key(self):
        owner = await self.signed("demo-owner")
        employee = await self.signed()
        command = account_change(False)

        def fail_late(*args):
            if args[3] == "account_disable":
                raise RuntimeError("synthetic account audit failure")
            return original_audit(*args)

        original_audit = work_ledger.audit
        with patch("app.work_ledger.audit", side_effect=fail_late):
            await self.expect_status(owner, self.path(), command, 500)
        self.assertTrue(self.enabled())
        self.assertFalse(self.read("SELECT id FROM record_audit_logs"))
        self.assertFalse(self.read("SELECT request_key FROM record_requests"))
        await self.assert_stores(employee, [STORE])
        await self.expect_status(owner, self.path(), command)
        await self.assert_closed(employee)

    def test_runtime_can_update_only_enabled_and_cannot_modify_audit_history(self):
        for statement in ("UPDATE users SET role=role", "UPDATE users SET password_hash=password_hash",
                          "UPDATE users SET employee_id=employee_id", "DELETE FROM users",
                          "UPDATE record_audit_logs SET reason=reason", "DELETE FROM record_audit_logs"):
            with self.subTest(statement=statement), self.assertRaises(DatabaseUnavailable) as denied:
                with synthetic_test_transaction(self.settings) as db:
                    db.execute(statement)
            self.assertIn(denied.exception.__cause__.args[0], (1142, 1143))


class SessionRevocationTests(AccountFixture):
    async def test_manager_account_disable_and_restore_require_a_fresh_login(self):
        owner = await self.signed("demo-owner")
        manager = await self.signed("demo-manager")
        target = self.path("demo-manager")
        await self.expect_status(owner, target, account_change(False))
        await self.assert_closed(manager, STORES, f"{BASE}?day={DAY}")
        self.assertEqual((await self.login(self.client(), "demo-manager")).status_code, 401)
        await self.expect_status(owner, target, account_change(True))
        await self.assert_closed(manager, f"{BASE}?day={DAY}")
        fresh = await self.signed("demo-manager")
        self.assertEqual((await fresh.get(SESSION)).json()["role"], "manager")
        await self.assert_stores(fresh, [STORE])

    async def test_manager_store_revoke_and_restore_reject_old_sessions_and_exact_replay(self):
        owner = await self.signed("demo-owner")
        self.add_membership(self.member("demo-manager")["user_id"], OTHER)
        manager = await self.signed("demo-manager")
        target = self.path("demo-manager", account=False)
        revoke = permission_change(False)
        await self.expect_status(owner, target, revoke)
        await self.assert_closed(manager, STORES, f"{BASE}?day={DAY}")
        fresh = await self.signed("demo-manager")
        await self.assert_stores(fresh, [OTHER])
        self.assertEqual((await fresh.get(BASE, params={"day": DAY})).status_code, 404)
        await self.expect_status(owner, target, permission_change(True))
        await self.assert_closed(fresh, STORES)
        await self.expect_status(owner, target, revoke, 409)
        await self.assert_stores(await self.signed("demo-manager"), sorted([STORE, OTHER]))

    async def test_owner_session_expiry_revocation_and_disabled_guards_apply(self):
        expired = await self.signed("demo-owner")
        owner = await self.signed("demo-owner")
        target = self.member("demo-owner")["user_id"]
        with synthetic_test_transaction(self.operator) as db:
            db.execute("UPDATE staff_sessions SET expires_at=0 WHERE token_hash=%s",
                       (work_auth.token_hash(expired.cookies[work_auth.COOKIE]),))
        await self.assert_closed(expired, STORES)
        with synthetic_test_transaction(self.operator) as db:
            db.execute("SELECT id FROM users WHERE id=%s FOR UPDATE", (target,))
            self.assertEqual(work_auth.revoke_all_sessions(db, target), 2)
        await self.assert_closed(owner, STORES)
        enabled = await self.signed("demo-owner")
        with synthetic_test_transaction(self.operator) as db:
            db.execute("UPDATE users SET enabled=0 WHERE id=%s", (target,))
        await self.assert_closed(enabled, STORES)
        self.assertEqual((await self.login(self.client(), "demo-owner")).status_code, 401)
        with synthetic_test_transaction(self.operator) as db:
            db.execute("UPDATE users SET enabled=1 WHERE id=%s", (target,))
            work_auth.revoke_all_sessions(db, target)
        await self.assert_closed(enabled, STORES)
        await self.assert_closed(owner, STORES)

    async def test_owner_credential_invalidation_rejects_previous_secret_and_sessions(self):
        owner = await self.signed("demo-owner")
        target = self.member("demo-owner")["user_id"]
        original = self.read("SELECT password_salt,password_hash FROM users WHERE id=%s", (target,))[0]
        replacement = token_urlsafe(24)
        salt = token_bytes(16)
        digest = work_auth.digest_password(replacement, salt)

        def update_credentials(password_salt, password_hash):
            with synthetic_test_transaction(self.operator) as db:
                db.execute("UPDATE users SET password_salt=%s,password_hash=%s WHERE id=%s",
                           (password_salt, password_hash, target))
                work_auth.revoke_all_sessions(db, target)

        self.addCleanup(update_credentials, original["password_salt"], original["password_hash"])
        update_credentials(salt, digest)
        await self.assert_closed(owner, STORES)
        await self.expect_status(owner, self.path(), account_change(False), 401)
        self.assertEqual((await self.login(self.client(), "demo-owner")).status_code, 401)
        fresh = self.client()
        self.assertEqual((await self.login(fresh, "demo-owner", replacement)).status_code, 200)
        self.assertEqual((await fresh.get(SESSION)).json()["role"], "owner")
        await self.assert_closed(owner)


class AccountConcurrencyTests(AccountFixture):
    async def wait(self, event):
        self.assertTrue(await asyncio.to_thread(event.wait, 3), "expected transaction checkpoint")

    def remove_owner(self, user):
        with synthetic_test_transaction(self.operator) as db:
            db.execute("DELETE FROM record_audit_logs WHERE actor_id=%s", (user,))
            db.execute("DELETE FROM record_requests WHERE actor_id=%s", (user,))
            db.execute("DELETE FROM staff_sessions WHERE user_id=%s", (user,))
            db.execute("DELETE FROM mfa_audit_logs WHERE actor_id=%s OR target_id=%s", (user, user))
            for table in ("mfa_challenges", "mfa_recovery_codes", "mfa_credentials", "mfa_attempt_state"):
                db.execute(f"DELETE FROM {table} WHERE user_id=%s", (user,))
            db.execute("DELETE FROM mfa_enrollment_authorizations WHERE target_user_id=%s OR issued_by=%s", (user, user))
            db.execute("DELETE FROM store_memberships WHERE user_id=%s", (user,))
            db.execute("DELETE FROM users WHERE id=%s", (user,))

    async def second_owner(self):
        username, password = "demo-review-owner", token_urlsafe(24)
        salt = token_bytes(16)
        digest = work_auth.digest_password(password, salt)
        with synthetic_test_transaction(self.operator) as db:
            db.execute("""INSERT INTO users(username,role,password_salt,password_hash)
                VALUES (%s,'owner',%s,%s)""", (username, salt, digest))
            user = db.lastrowid
            db.execute("INSERT INTO store_memberships(user_id,store_id) VALUES (%s,%s)", (user, STORE))
        self.addCleanup(self.remove_owner, user)
        client = self.client()
        self.assertEqual((await self.login(client, username, password)).status_code, 200)
        return client

    async def test_inflight_protected_write_completes_before_disable_and_later_requests_fail(self):
        owner, employee = await self.signed("demo-owner"), await self.signed()
        reading, release, disabling = Event(), Event(), Event()
        original_values = work_ledger.draft_values
        original_lock = work_ledger.lock_managed_membership
        target = self.path()

        def pause_write(*args):
            reading.set()
            if not release.wait(4):
                raise RuntimeError("synthetic work write was not released")
            return original_values(*args)

        def observe_disable(*args):
            disabling.set()
            return original_lock(*args)

        with patch("app.work_ledger.draft_values", side_effect=pause_write), \
             patch("app.work_ledger.lock_managed_membership", side_effect=observe_disable):
            writing = asyncio.create_task(self.post(employee, BASE, self.row()))
            try:
                await self.wait(reading)
                revoking = asyncio.create_task(self.post(owner, target, account_change(False)))
                await self.wait(disabling)
                self.assertFalse(revoking.done())
            finally:
                release.set()
            results = await asyncio.gather(writing, revoking)
        self.assertEqual([r.status_code for r in results], [200, 200])
        await self.assert_closed(employee, f"{BASE}?day={DAY}")
        self.assertEqual(self.read("SELECT operation FROM record_audit_logs ORDER BY id"),
                         [{"operation": name} for name in ("create_draft", "session_revoke_all", "account_disable")])

    async def test_two_owners_disabling_same_account_produce_one_transition(self):
        first, second = await self.signed("demo-owner"), await self.second_owner()
        employee = await self.signed()
        path = self.path()
        results = await asyncio.gather(self.post(first, path, account_change(False)),
                                       self.post(second, path, account_change(False)))
        self.assertEqual([r.status_code for r in results], [200, 200])
        self.assertFalse(self.enabled())
        await self.assert_closed(employee)
        self.assertEqual(self.read("SELECT operation FROM record_audit_logs ORDER BY id"),
                         [{"operation": "session_revoke_all"}, {"operation": "account_disable"}])

    async def test_disable_then_concurrent_restore_serialize_without_reviving_old_session(self):
        owner, employee = await self.signed("demo-owner"), await self.signed()
        second = self.client(cookies=dict(owner.cookies))
        deleting, release, restoring = Event(), Event(), Event()
        original_revoke = work_auth.revoke_all_sessions
        original_lock = work_ledger.lock_managed_membership
        path = self.path()

        def pause_revocation(*args):
            if not deleting.is_set():
                deleting.set()
                if not release.wait(4):
                    raise RuntimeError("synthetic revocation was not released")
            return original_revoke(*args)

        def observe_restore(*args):
            if deleting.is_set():
                restoring.set()
            return original_lock(*args)

        with patch("app.work_ledger.revoke_all_sessions", side_effect=pause_revocation), \
             patch("app.work_ledger.lock_managed_membership", side_effect=observe_restore):
            disabling = asyncio.create_task(self.post(owner, path, account_change(False)))
            try:
                await self.wait(deleting)
                enabling = asyncio.create_task(self.post(second, path, account_change(True)))
                await self.wait(restoring)
                self.assertFalse(enabling.done())
            finally:
                release.set()
            results = await asyncio.gather(disabling, enabling)
        self.assertEqual([r.status_code for r in results], [200, 200])
        self.assertEqual(self.read("""SELECT operation FROM record_audit_logs
                             WHERE operation IN ('account_disable','account_enable') ORDER BY id"""),
                         [{"operation": "account_disable"}, {"operation": "account_enable"}])
        self.assertTrue(self.enabled())
        await self.assert_closed(employee)
        await self.assert_stores(await self.signed(), [STORE])

    async def test_login_started_before_disable_rechecks_state_after_lock_and_old_cookie_stays_dead(self):
        owner, employee = await self.signed("demo-owner"), await self.signed()
        checking, release = Event(), Event()
        original_digest = work_auth.digest_password
        new_client = self.client(cookies=dict(employee.cookies))

        def pause_credentials(*args):
            checking.set()
            if not release.wait(4):
                raise RuntimeError("synthetic login was not released")
            return original_digest(*args)

        with patch("app.work_auth.digest_password", side_effect=pause_credentials):
            login = asyncio.create_task(self.login(new_client))
            try:
                await self.wait(checking)
                await self.expect_status(owner, self.path(), account_change(False))
                await self.assert_closed(employee, STORES)
            finally:
                release.set()
            self.assertEqual((await login).status_code, 401)
        await self.expect_status(owner, self.path(), account_change(True))
        self.assertEqual((await self.login(new_client)).status_code, 200)
        await self.assert_closed(employee, STORES)
        await self.assert_stores(new_client, [STORE])
