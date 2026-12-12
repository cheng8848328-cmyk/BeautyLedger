"""WP1c acceptance against the owned synthetic MySQL instance."""

import asyncio
from base64 import b32decode
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from hashlib import sha256
import json
from queue import SimpleQueue
import sys
from threading import Barrier, Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
import pymysql

from app import work_db, work_ledger, work_migrations, work_seed
from app.main import TEST_RUN_HEADER, create_app
from app.work_auth import Actor
from app.work_db import DatabaseUnavailable, synthetic_test_transaction
from app.work_migrations import MIGRATIONS, MigrationError, load_migrations
from test_work_ledger import BASE, DAY, OTHER, STORE, seed_confirmed_assignments
from test_wp1a_mysql import AssignmentFixture, REASON, access_path, membership_change
from test_wp1b_mfa_p1_mysql import reject_mysql_write


DRAFT_INSERT_COLUMNS = (
    "id", "store_id", "membership_id", "employee_id", "business_date", "service_id", "service_name",
    "original_price_cents", "amount_cents", "second_employee_id", "discount_cents", "gift_reason",
    "booking_reference", "note", "status", "created_by", "updated_by", "assignment_id",
)
DRAFT_UPDATE_COLUMNS = (
    "business_date", "service_id", "service_name", "original_price_cents", "amount_cents",
    "second_employee_id", "discount_cents", "gift_reason", "booking_reference", "note",
    "revision", "updated_by", "updated_at", "status", "submitted_at",
)


def records(store):
    return f"/api/work/stores/{store}/records"


class EmploymentTransferTests(AssignmentFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.employee = self.subject()
        self.owner = await self.signed("demo-owner")
        self.enrollment_issuer = self.owner
        self.source_id = self.employee["id"]
        self.membership_ids = {row["id"] for row in self.members()}
        self.addCleanup(self.remove_generated_memberships)

    def members(self):
        return self.read("SELECT * FROM store_memberships WHERE user_id=%s ORDER BY id", (self.employee["user_id"],))

    def segments(self):
        return self.read("""SELECT * FROM employment_assignments WHERE employee_id=%s ORDER BY assignment_id""",
                         (self.employee["employee_id"],))

    def open_segment(self):
        return next(row for row in self.segments() if row["effective_to"] is None)

    def remove_generated_memberships(self):
        with synthetic_test_transaction(self.operator) as db:
            db.execute("DELETE FROM record_audit_logs")
            db.execute("DELETE FROM service_records")
            db.execute("DELETE FROM employment_assignments WHERE employee_id=%s", (self.employee["employee_id"],))
            for row in self.members():
                if row["id"] not in self.membership_ids:
                    db.execute("DELETE FROM store_memberships WHERE id=%s", (row["id"],))

    async def confirm(self):
        response = await self.post(self.owner, access_path(STORE, self.source_id) + "/primary", REASON)
        self.assertEqual(response.status_code, 200, response.text)
        return self.open_segment()

    def request(self, target=OTHER, **overrides):
        return {"request_key": uuid4().hex, "target_store_id": target,
                "expected_assignment_id": str(self.open_segment()["assignment_id"]), **REASON, **overrides}

    def add_target(self, *, active=False):
        with synthetic_test_transaction(self.operator) as db:
            db.execute("INSERT INTO store_memberships(user_id,store_id,active) VALUES (%s,%s,%s)",
                       (self.employee["user_id"], OTHER, active))
            return db.lastrowid

    async def transfer(self, source=STORE, source_id=None, *, client=None, payload=None, status=200):
        path = access_path(source, self.source_id if source_id is None else source_id) + "/transfer"
        response = await self.post(client or self.owner, path, self.request() if payload is None else payload)
        self.assertEqual(response.status_code, status, response.text)
        return response

    def state(self):
        return (self.members(), self.segments(), self.read("SELECT * FROM staff_sessions ORDER BY token_hash"),
                self.read("SELECT * FROM mfa_challenges ORDER BY token_hash"),
                self.read("SELECT * FROM mfa_enrollment_authorizations ORDER BY id"),
                self.read("SELECT * FROM record_audit_logs ORDER BY id"),
                self.read("SELECT * FROM record_requests ORDER BY actor_id,request_key"),
                self.read("SELECT * FROM service_records ORDER BY id"))

    def assert_saved_transfer(self, payload, result):
        left, right = self.segments()
        expected = {"mode": "WORK_LEDGER", "success": True, "employee_id": self.employee["employee_id"],
                    "source_store_id": STORE, "target_store_id": OTHER,
                    "old_assignment_id": str(left["assignment_id"]), "new_assignment_id": str(right["assignment_id"]),
                    "effective_at": right["effective_from"].isoformat() + "+00:00",
                    "request_key": payload["request_key"], "request_id": result["request_id"]}
        self.assertRegex(result["request_id"], r"^[a-f0-9]{32}$")
        self.assertEqual(result, expected)
        self.assertEqual(left["effective_to"], right["effective_from"])
        self.assertIsNone(right["effective_to"])
        self.assertEqual([(row["store_id"], row["active"]) for row in self.members()], [(STORE, 0), (OTHER, 1)])
        receipts = self.read("SELECT request_hash,receipt FROM record_requests WHERE request_key=%s",
                             (payload["request_key"],))
        # This is the canonical payload used before receipt replay was supported.
        previous_content = ["employment_transfer", STORE, self.source_id, {
            "expected_assignment_id": int(payload["expected_assignment_id"]),
            "target_store_id": OTHER, "reason": payload["reason"]}]
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["request_hash"], sha256(json.dumps(previous_content, sort_keys=True).encode()).digest())
        self.assertEqual(json.loads(receipts[0]["receipt"]), expected)
        events = self.read("""SELECT operation,new_values FROM record_audit_logs
            WHERE operation IN ('employment_transfer','session_revoke_all') ORDER BY id""")
        self.assertEqual([row["operation"] for row in events], ["employment_transfer", "session_revoke_all"])
        self.assertEqual([json.loads(row["new_values"])["request_id"] for row in events], [result["request_id"]] * 2)

    async def login_manager_at_other_store(self):
        username = "synthetic-manager-b"
        with synthetic_test_transaction(self.operator) as db:
            db.execute("""INSERT INTO users(username,role,password_salt,password_hash)
                SELECT %s,'manager',password_salt,password_hash FROM users WHERE username='demo-manager'""", (username,))
            user = db.lastrowid
            db.execute("INSERT INTO store_memberships(user_id,store_id) VALUES (%s,%s)", (user, OTHER))
            member = db.lastrowid
        self.addCleanup(self.remove_manager, user)
        grant = await self.post(self.owner, access_path(OTHER, member) + "/mfa-enrollment", {})
        self.assertEqual(grant.status_code, 200, grant.text)
        client = self.client()
        login = await self.password_login(client, username, self.passwords["demo-manager"],
                                          enrollment_code=grant.json()["enrollment_code"])
        self.assertEqual(login.status_code, 200, login.text)
        code = self.next_code(b32decode(login.json()["setup_key"]))
        self.assertEqual((await self.post(client, "/api/auth/mfa/verify", {"code": code})).status_code, 200)
        self.assertEqual((await self.post(client, "/api/auth/mfa/confirm", {"saved": True})).status_code, 200)
        return client

    def remove_manager(self, user):
        with synthetic_test_transaction(self.operator) as db:
            db.execute("DELETE FROM mfa_audit_logs WHERE actor_id=%s OR target_id=%s", (user, user))
            for table, key in (("staff_sessions", "user_id"), ("mfa_challenges", "user_id"),
                               ("mfa_enrollment_authorizations", "target_user_id"),
                               ("mfa_recovery_codes", "user_id"), ("mfa_credentials", "user_id"),
                               ("mfa_attempt_state", "user_id"), ("store_memberships", "user_id"),
                               ("users", "id")):
                db.execute(f"DELETE FROM {table} WHERE {key}=%s", (user,))

    async def test_round_trip_preserves_facts_and_separates_history_from_current_assignment(self):
        legacy = self.legacy_record(status="pending_review")["id"]
        first = await self.confirm()
        manager_a = await self.signed("demo-manager")
        manager_b = await self.login_manager_at_other_store()
        employee = await self.signed()
        self.assertEqual((await employee.get(f"{BASE}/{legacy}")).status_code, 200)
        create_first = self.row()
        draft = (await self.post(employee, BASE, create_first)).json()["record"]
        self.assertEqual((await self.submit(employee, draft)).status_code, 200)
        originals = self.read("SELECT * FROM service_records ORDER BY id")
        self.assertEqual({row["assignment_id"] for row in originals}, {None, first["assignment_id"]})
        audits_before = self.read("SELECT * FROM record_audit_logs ORDER BY id")
        result = await self.transfer()
        second = self.open_segment()
        for url in ("/api/auth/session", f"{BASE}/{legacy}", "/api/stores"):
            self.assertEqual((await employee.get(url)).status_code, 401)
        self.assertEqual((await self.post(employee, BASE, self.row())).status_code, 401)
        moved = await self.signed()
        self.assertEqual([row["id"] for row in (await moved.get("/api/stores")).json()["stores"]], [OTHER])
        self.assertEqual((await moved.get(f"{BASE}/{legacy}")).status_code, 404)
        self.assertEqual((await manager_a.get(f"{BASE}/{legacy}")).status_code, 200)
        self.assertEqual((await manager_b.get(f"{BASE}/{legacy}")).status_code, 404)
        created = await self.post(moved, records(OTHER), self.row())
        self.assertEqual(created.status_code, 200, created.text)
        b_record = created.json()["record"]
        self.assertEqual((await self.post(moved, records(OTHER) + f"/{b_record['id']}/submit",
                                        self.record_command(revision=b_record["revision"]))).status_code, 200)
        self.assertEqual((await manager_b.get(records(OTHER) + "/" + b_record["id"])).status_code, 200)
        self.assertEqual((await manager_a.get(records(OTHER) + "/" + b_record["id"])).status_code, 404)
        await self.transfer(OTHER, second["membership_id"], payload=self.request(STORE))
        self.assertEqual((await moved.get("/api/auth/session")).status_code, 401)
        returned = await self.signed()
        contents = await returned.get(BASE, params={"day": DAY})
        self.assertEqual(contents.json()["records"], [])
        for identifier in (legacy, draft["id"]):
            self.assertEqual((await returned.get(f"{BASE}/{identifier}")).status_code, 404)
            self.assertEqual((await manager_a.get(f"{BASE}/{identifier}")).status_code, 200)
        replay = await self.post(returned, BASE, create_first)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json()["record"], draft)
        a, b, a_return = self.segments()
        self.assertEqual((a["membership_id"], a_return["membership_id"]), (self.source_id, self.source_id))
        self.assertEqual(len({a["assignment_id"], b["assignment_id"], a_return["assignment_id"]}), 3)
        self.assertEqual(a["effective_to"], b["effective_from"])
        self.assertEqual(b["effective_to"], a_return["effective_from"])
        self.assertEqual(b["confirmed_at"], b["effective_from"])
        self.assertEqual(b["start_basis"], "SYSTEM_CONFIRMED")
        self.assertIsNone(a_return["effective_to"])
        self.assertIsNone(a["effective_from"])
        self.assertEqual(a["start_basis"], "LEGACY_UNKNOWN")
        self.assertEqual([row["active"] for row in self.members()], [1, 0])
        self.assertFalse((await returned.get("/api/work/my-history-summary")).json()["summaries"])
        self.assertEqual((await manager_a.get("/api/work/my-history-summary")).status_code, 403)
        by_id = {row["id"]: row for row in self.read("SELECT * FROM service_records")}
        self.assertEqual([by_id[row["id"]] for row in originals], originals)
        self.assertEqual(by_id[b_record["id"]]["assignment_id"], b["assignment_id"])
        self.assertEqual(self.read("SELECT * FROM record_audit_logs ORDER BY id")[:len(audits_before)], audits_before)
        directory = (await self.owner.get(f"/api/work/stores/{STORE}/memberships")).json()["memberships"]
        entry = [row for row in directory if row["id"] == self.source_id]
        self.assertEqual(len(entry), 1)
        self.assertEqual(entry[0]["current_assignment_id"], str(a_return["assignment_id"]))
        history = (await self.owner.get(access_path(STORE, self.source_id) + "/employment-history")).json()
        self.assertEqual([row["store_id"] for row in history["assignments"]], [STORE, OTHER, STORE])
        self.assertEqual([event["operation"] for event in history["events"]],
                         ["employment_transfer", "session_revoke_all", "employment_transfer", "session_revoke_all"])
        self.assertEqual(history["events"][0]["new_values"]["request_id"], result.headers["x-request-id"])
        for store, identifier in ((STORE, legacy), (OTHER, b_record["id"])):
            self.assertEqual((await self.owner.get(records(store) + "/" + identifier, params={"history": True})).status_code, 200)

    async def test_unsent_draft_and_existing_key_remain_bound_after_returning_to_same_store(self):
        original = await self.confirm()
        worker = await self.signed()
        options = (await worker.get(f"/api/work/stores/{STORE}/options")).json()
        self.assertEqual(options["assignment_id"], str(original["assignment_id"]))
        unsent = self.row(expected_assignment_id=options["assignment_id"])
        sent = self.row(expected_assignment_id=options["assignment_id"])

        transport = httpx.ASGITransport.handle_async_request
        committed = None

        async def lose_response(adapter, request):
            nonlocal committed
            response = await transport(adapter, request)
            self.assertEqual(response.status_code, 200)
            committed = json.loads(await response.aread())
            await response.aclose()
            raise httpx.ReadError("Synthetic response loss after commit", request=request)

        with patch.object(httpx.ASGITransport, "handle_async_request", lose_response):
            with self.assertRaises(httpx.ReadError):
                await self.post(worker, BASE, sent)
        before_retry = self.state()
        replay = await self.post(worker, BASE, sent)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json(), committed)
        conflict = await self.post(worker, BASE, {**sent, "amount_cents": sent["amount_cents"] + 1})
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(self.state(), before_retry)

        await self.transfer()
        away = self.open_segment()
        self.assertEqual((await self.post(worker, BASE, sent)).status_code, 401)
        moved = await self.signed()
        another = await self.signed("demo-jc-02")
        at_b = self.state()
        replay = await self.post(moved, BASE, sent)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json(), committed)
        self.assertEqual((await moved.get(BASE + "/" + committed["record"]["id"])).status_code, 404)
        self.assertEqual((await self.post(moved, records(OTHER), sent)).status_code, 409)
        self.assertEqual((await self.post(another, BASE, sent)).status_code, 409)
        self.assertEqual(self.state(), at_b)
        await self.transfer(OTHER, away["membership_id"], payload=self.request(STORE))
        returned = await self.signed()
        current = self.open_segment()
        self.assertEqual(current["membership_id"], original["membership_id"])
        self.assertNotEqual(current["assignment_id"], original["assignment_id"])
        options = (await returned.get(f"/api/work/stores/{STORE}/options")).json()
        self.assertEqual(options["assignment_id"], str(current["assignment_id"]))

        before_stale = self.state()
        rejected = await self.post(returned, BASE, unsent)
        self.assertEqual(rejected.status_code, 409)
        self.assertEqual(rejected.json()["error"]["code"], "CURRENT_ASSIGNMENT_CHANGED")
        replay = await self.post(returned, BASE, sent)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json(), committed)
        self.assertEqual((await self.post(returned, BASE, {**sent, "amount_cents": 999})).status_code, 409)
        changed = await self.post(returned, BASE, {**sent, "expected_assignment_id": options["assignment_id"]})
        self.assertEqual(changed.status_code, 409)
        wrong_store = await self.post(returned, BASE, self.row(expected_assignment_id=away["assignment_id"]))
        self.assertEqual(wrong_store.status_code, 409)
        self.assertEqual(wrong_store.json()["error"]["code"], "CURRENT_ASSIGNMENT_CHANGED")
        self.assertEqual(self.state(), before_stale)
        self.assertFalse(self.read("SELECT receipt FROM record_requests WHERE request_key=%s", (unsent["request_key"],)))
        self.assertEqual(self.read("SELECT assignment_id FROM service_records"), [{"assignment_id": original["assignment_id"]}])

        new = await self.draft(returned, expected_assignment_id=options["assignment_id"])
        self.assertEqual(self.read("SELECT assignment_id FROM service_records WHERE id=%s", (new["id"],)),
                         [{"assignment_id": current["assignment_id"]}])

    async def test_closed_assignment_recovers_edit_and_submit_receipts_without_writes(self):
        await self.confirm()
        worker = await self.signed()
        draft = await self.draft(worker)
        target = BASE + "/" + draft["id"]

        edit = self.row(revision=draft["revision"], amount_cents=3100)
        edited = await self.post(worker, target + "/edit", edit)
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertEqual(edited.json()["record"]["status"], "draft")
        submit = self.record_command(revision=edited.json()["record"]["revision"])
        submitted = await self.post(worker, target + "/submit", submit)
        self.assertEqual(submitted.status_code, 200, submitted.text)
        self.assertEqual(submitted.json()["record"]["status"], "pending_review")

        await self.transfer()
        moved = await self.signed()
        before_replays = self.state()
        self.assertEqual((await moved.get(target)).status_code, 404)
        for operation, payload, original in (("edit", edit, edited), ("submit", submit, submitted)):
            with self.subTest(operation=operation):
                url = target + "/" + operation
                self.assertEqual((await self.post(worker, url, payload)).status_code, 401)
                replay = await self.post(moved, url, payload)
                self.assertEqual(replay.status_code, 200, replay.text)
                self.assertEqual(replay.json(), original.json())
                conflict = await self.post(moved, url, {**payload, "revision": payload["revision"] + 1})
                self.assertEqual(conflict.status_code, 409)
                stale = await self.post(moved, url, {**payload, "request_key": uuid4().hex})
                self.assertEqual(stale.status_code, 409)
                self.assertEqual(stale.json()["error"]["code"], "CURRENT_ASSIGNMENT_CHANGED")
        self.assertEqual(self.state(), before_replays)

    async def test_record_writes_require_the_right_employee_assignment(self):
        await self.confirm()
        other = self.subject("demo-jc-02")
        confirmed = await self.post(self.owner, access_path(STORE, other["id"]) + "/primary", REASON)
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        other_assignment = self.read("SELECT assignment_id FROM employment_assignments WHERE user_id=%s",
                                     (other["user_id"],))[0]["assignment_id"]
        worker = await self.signed()
        original = await self.draft(worker)
        target = BASE + "/" + original["id"]
        baseline = self.state()
        for url, payload in ((BASE, self.row()), (target + "/edit", self.row(revision=original["revision"])),
                             (target + "/submit", self.record_command(revision=original["revision"]))):
            with self.subTest(url=url):
                legacy = {key: value for key, value in payload.items() if key != "expected_assignment_id"}
                absent = await self.post(worker, url, legacy)
                self.assertEqual(absent.status_code, 428)
                self.assertEqual(absent.json()["error"]["code"], "RECORD_ASSIGNMENT_REQUIRED")
                for reference in (other_assignment, "18446744073709551615"):
                    rejected = await self.post(worker, url, {**payload, "expected_assignment_id": reference})
                    self.assertEqual(rejected.status_code, 409)
                    self.assertEqual(rejected.json()["error"]["code"], "CURRENT_ASSIGNMENT_CHANGED")
        self.assertEqual(self.state(), baseline)

    def wait_for_account_lock(self, connections):
        holder, waiter = connections.get(timeout=8), connections.get(timeout=8)
        self.assertNotEqual(holder, waiter)
        deadline = monotonic() + 5
        with self.db.sql() as admin:
            while monotonic() < deadline:
                admin.execute("""SELECT 1 FROM performance_schema.data_lock_waits w
                    JOIN performance_schema.data_locks l ON l.ENGINE_LOCK_ID=w.REQUESTING_ENGINE_LOCK_ID
                    JOIN performance_schema.threads requesting ON requesting.THREAD_ID=w.REQUESTING_THREAD_ID
                    JOIN performance_schema.threads blocking ON blocking.THREAD_ID=w.BLOCKING_THREAD_ID
                    WHERE l.OBJECT_SCHEMA=DATABASE() AND l.OBJECT_NAME='users'
                    AND requesting.PROCESSLIST_ID=%s AND blocking.PROCESSLIST_ID=%s LIMIT 1""", (waiter, holder))
                if admin.fetchone():
                    return
                sleep(0.02)
        self.fail("The second MySQL connection did not wait on the employee account lock")

    @staticmethod
    def observe_connection(cursor, connections):
        cursor.execute("SELECT CONNECTION_ID() AS id")
        connections.put(cursor.fetchone()["id"])

    async def record_write_before_transfer(self, *, edit):
        original = await self.confirm()
        worker = await self.signed()
        draft = await self.draft(worker) if edit else None
        url = f"{BASE}/{draft['id']}/edit" if edit else BASE
        body = self.row(revision=draft["revision"], amount_cents=3100) if edit else self.row()
        transfer_body = self.request()
        entered, release = Event(), Event()
        connections = SimpleQueue()
        draft_values = work_ledger.draft_values
        lock_member = work_ledger.lock_managed_membership

        def pause_write(cursor, *args):
            self.observe_connection(cursor, connections)
            entered.set()
            if not release.wait(15):
                raise TimeoutError("Synthetic record write did not resume")
            return draft_values(cursor, *args)

        def track_transfer(cursor, *args):
            self.observe_connection(cursor, connections)
            return lock_member(cursor, *args)

        with patch.object(work_ledger, "draft_values", side_effect=pause_write), \
             patch.object(work_ledger, "lock_managed_membership", side_effect=track_transfer):
            tasks = [asyncio.create_task(self.post(worker, url, body))]
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 8))
                tasks.append(asyncio.create_task(self.transfer(payload=transfer_body)))
                await asyncio.to_thread(self.wait_for_account_lock, connections)
                self.assertFalse(tasks[1].done())
            finally:
                release.set()
                results = await asyncio.gather(*tasks)
        written, moved = results
        self.assertEqual((written.status_code, moved.status_code), (200, 200))
        record = written.json()["record"]
        self.assertEqual(self.read("SELECT id,assignment_id,store_id,revision FROM service_records"),
                         [{"id": record["id"], "assignment_id": original["assignment_id"],
                           "store_id": STORE, "revision": 2 if edit else 1}])
        operation = "edit_draft" if edit else "create_draft"
        self.assertEqual(self.read("SELECT operation FROM record_audit_logs WHERE operation=%s", (operation,)),
                         [{"operation": operation}])
        self.assertEqual(len(self.read("SELECT receipt FROM record_requests WHERE request_key=%s", (body["request_key"],))), 1)
        self.assertEqual((await worker.get("/api/auth/session")).status_code, 401)
        print(f"REC01_CONCURRENCY {operation}_first MYSQL_USERS_LOCK_WAIT=PASS original_assignment=preserved", flush=True)

    async def test_insert_precedes_transfer_with_real_mysql_lock_wait(self):
        await self.record_write_before_transfer(edit=False)

    async def test_edit_precedes_transfer_with_real_mysql_lock_wait(self):
        await self.record_write_before_transfer(edit=True)

    async def test_transfer_precedes_insert_with_real_mysql_lock_wait(self):
        await self.confirm()
        worker = await self.signed()
        body, transfer_body = self.row(), self.request()
        entered, release = Event(), Event()
        connections = SimpleQueue()
        revoke = work_ledger.revoke_all_sessions
        resolve = work_ledger.resolve

        def pause_transfer(cursor, *args):
            self.observe_connection(cursor, connections)
            entered.set()
            if not release.wait(15):
                raise TimeoutError("Synthetic transfer did not resume")
            return revoke(cursor, *args)

        def track_employee(cursor, request, **kwargs):
            if not kwargs.get("exclusive"):
                self.observe_connection(cursor, connections)
            return resolve(cursor, request, **kwargs)

        with patch.object(work_ledger, "revoke_all_sessions", side_effect=pause_transfer), \
             patch.object(work_ledger, "resolve", side_effect=track_employee):
            tasks = [asyncio.create_task(self.transfer(payload=transfer_body))]
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 8))
                tasks.append(asyncio.create_task(self.post(worker, BASE, body)))
                await asyncio.to_thread(self.wait_for_account_lock, connections)
                self.assertFalse(tasks[1].done())
            finally:
                release.set()
                results = await asyncio.gather(*tasks)
        self.assertEqual([item.status_code for item in results], [200, 401])
        moved = await self.signed()
        before = self.state()
        retried = await self.post(moved, BASE, body)
        self.assertEqual(retried.status_code, 409)
        self.assertEqual(retried.json()["error"]["code"], "CURRENT_ASSIGNMENT_CHANGED")
        self.assertFalse(self.read("SELECT id FROM service_records"))
        self.assertFalse(self.read("SELECT receipt FROM record_requests WHERE request_key=%s", (body["request_key"],)))
        self.assertEqual(self.state(), before)
        print("REC01_CONCURRENCY transfer_first MYSQL_USERS_LOCK_WAIT=PASS old_cookie=401 fresh_retry=409", flush=True)

    async def test_employee_insert_rollback_leaves_no_receipt_and_retries(self):
        await self.confirm()
        worker = await self.signed()
        body = self.row()
        before = self.state()
        with reject_mysql_write(self.db, "INSERT", "record_audit_logs", "NEW.operation='create_draft'"):
            self.assertEqual((await self.post(worker, BASE, body)).status_code, 503)
        self.assertEqual(self.state(), before)
        written = await self.post(worker, BASE, body)
        self.assertEqual(written.status_code, 200)
        self.assertEqual((await self.post(worker, BASE, body)).json(), written.json())
        self.assertEqual(len(self.read("SELECT id FROM service_records")), 1)
        print("REC01_CONCURRENCY draft_audit_fault=503 rollback_and_retry=PASS", flush=True)

    async def test_target_existing_active_membership_is_reused(self):
        await self.confirm()
        target = self.add_target(active=True)
        await self.transfer()
        self.assertEqual(self.open_segment()["membership_id"], target)
        self.assertEqual(len(self.members()), 2)

    async def test_each_role_and_store_scope_is_checked_before_mutation(self):
        await self.confirm()
        employee = await self.signed()
        manager = await self.signed("demo-manager")
        payload = self.request()
        baseline = self.state()
        for client, status in ((employee, 403), (manager, 403), (self.client(), 401)):
            await self.transfer(client=client, payload=payload, status=status)
        await self.transfer(source_id=987654321, payload=payload, status=404)
        await self.transfer(payload={**payload, "employee_id": "jc-02"}, status=422)
        await self.transfer(payload={**payload, "effective_at": "2026-01-01T00:00:00Z"}, status=422)
        path = access_path(STORE, self.source_id) + "/transfer"
        rejected_origin = await self.owner.post(path, json=payload, headers={"Origin": "https://example.invalid"})
        self.assertEqual(rejected_origin.status_code, 403)
        self.assertEqual((await employee.get(access_path(STORE, self.source_id) + "/employment-history")).status_code, 403)
        self.assertEqual(self.state(), baseline)
        for store in (STORE, OTHER):
            with synthetic_test_transaction(self.operator) as db:
                db.execute("""UPDATE store_memberships m JOIN users u ON u.id=m.user_id
                    SET m.active=0 WHERE u.username='demo-owner' AND m.store_id=%s""", (store,))
            stopped = self.state()
            await self.transfer(payload=payload, status=404)
            self.assertEqual(self.state(), stopped)
            with synthetic_test_transaction(self.operator) as db:
                db.execute("""UPDATE store_memberships m JOIN users u ON u.id=m.user_id
                    SET m.active=1 WHERE u.username='demo-owner' AND m.store_id=%s""", (store,))
        with synthetic_test_transaction(self.operator) as db:
            db.execute("UPDATE users SET enabled=0 WHERE id=%s", (self.employee["user_id"],))
        stopped = self.state()
        await self.transfer(payload=payload, status=409)
        self.assertEqual(self.state(), stopped)

    async def test_ambiguous_memberships_fail_closed(self):
        await self.confirm()
        self.add_target()
        self.add_target(active=True)
        baseline = self.state()
        response = await self.transfer(status=409)
        self.assertEqual(response.json()["error"]["code"], "TARGET_MEMBERSHIP_AMBIGUOUS")
        self.assertEqual(self.state(), baseline)

    async def test_non_boolean_legacy_access_values_fail_closed(self):
        await self.confirm()
        target = self.add_target()
        with synthetic_test_transaction(self.operator) as db:
            db.execute("UPDATE store_memberships SET active=2 WHERE id=%s", (target,))
        baseline = self.state()
        await self.transfer(status=409)
        self.assertEqual(self.state(), baseline)
        with synthetic_test_transaction(self.operator) as db:
            db.execute("UPDATE store_memberships SET active=0 WHERE id=%s", (target,))
            db.execute("UPDATE users SET enabled=2 WHERE id=%s", (self.employee["user_id"],))
        baseline = self.state()
        await self.transfer(status=409)
        self.assertEqual(self.state(), baseline)

    async def test_same_key_replays_saved_receipt(self):
        await self.confirm()
        payload = self.request()
        first = await self.transfer(payload=payload)
        receipt = first.json()
        self.assertEqual(receipt["request_id"], first.headers["x-request-id"])
        self.assert_saved_transfer(payload, receipt)
        accepted = self.state()
        with patch.object(work_ledger, "lock_managed_membership", side_effect=AssertionError("Replay must skip employee checks")):
            retry = await self.transfer(payload=payload)
        self.assertEqual(retry.json(), receipt)
        self.assertEqual(self.state(), accepted)

    async def test_same_key_and_stale_assignment_leave_one_receipt(self):
        await self.confirm()
        employee = await self.signed()
        payload = self.request()
        transport = httpx.ASGITransport.handle_async_request
        original = None

        async def discard_response(adapter, request):
            nonlocal original
            response = await transport(adapter, request)
            self.assertEqual(response.status_code, 200)
            original = json.loads(await response.aread())
            self.assertEqual(original["request_id"], response.headers["x-request-id"])
            await response.aclose()
            raise httpx.ReadError("Synthetic response loss", request=request)

        with patch.object(httpx.ASGITransport, "handle_async_request", discard_response):
            with self.assertRaises(httpx.ReadError):
                await self.transfer(payload=payload)
        self.assert_saved_transfer(payload, original)
        self.assertEqual((await employee.get("/api/auth/session")).status_code, 401)
        accepted = self.state()
        self.assertEqual((await self.transfer(payload=payload)).json(), original)
        await self.transfer(payload={**payload, "reason": "Synthetic different request"}, status=409)
        stale = await self.transfer(payload={**payload, "request_key": uuid4().hex}, status=409)
        self.assertEqual(stale.json()["error"]["code"], "CURRENT_ASSIGNMENT_CHANGED")
        second = self.open_segment()
        await self.transfer(OTHER, second["membership_id"],
                            payload=self.request(STORE, request_key=payload["request_key"]), status=409)
        self.assertEqual(self.state(), accepted)

    async def test_replay_checks_current_authorization_for_both_stores(self):
        await self.confirm()
        payload = self.request()
        original = (await self.transfer(payload=payload)).json()
        self.assert_saved_transfer(payload, original)
        for store in (STORE, OTHER):
            with self.subTest(store=store):
                def set_owner_access(active):
                    with synthetic_test_transaction(self.operator) as db:
                        db.execute("""UPDATE store_memberships m JOIN users u ON u.id=m.user_id
                            SET m.active=%s WHERE u.username='demo-owner' AND m.store_id=%s""", (active, store))

                set_owner_access(False)
                try:
                    before = self.state()
                    rejected = await self.transfer(payload=payload, status=404)
                    self.assertNotIn("effective_at", rejected.json())
                    self.assertNotIn("new_assignment_id", rejected.json())
                    self.assertEqual(self.state(), before)
                finally:
                    set_owner_access(True)
        self.assertEqual((await self.transfer(payload=payload)).json(), original)

    async def concurrent_owner_requests(self, first, second):
        copy = self.client(cookies=dict(self.owner.cookies))
        resolve = work_ledger.resolve
        owner_id = self.read("SELECT id FROM users WHERE username='demo-owner'")[0]["id"]
        connections = SimpleQueue()
        barrier = Barrier(2, timeout=15)

        def both_ready(cursor, request, **options):
            cursor.execute("SELECT CONNECTION_ID() AS id, @@transaction_isolation AS isolation")
            connection = cursor.fetchone()
            self.assertEqual(connection["isolation"], "REPEATABLE-READ")
            connections.put(connection["id"])
            # Start both consistent snapshots before any receipt exists. The locking read
            # must still see the winner's committed receipt after waiting at the Owner lock.
            cursor.execute("SELECT receipt FROM record_requests WHERE actor_id=%s AND request_key=%s",
                           (owner_id, first[1]["request_key"]))
            self.assertIsNone(cursor.fetchone())
            barrier.wait()
            return resolve(cursor, request, **options)

        with patch.object(work_ledger, "resolve", side_effect=both_ready):
            responses = await asyncio.gather(self.post(self.owner, *first), self.post(copy, *second))
        self.assertNotEqual(connections.get_nowait(), connections.get_nowait())
        return responses

    async def test_concurrent_same_key_returns_one_identical_success_receipt(self):
        await self.confirm()
        employee = await self.signed()
        payload = self.request()
        self.assertEqual([row["store_id"] for row in self.members()], [STORE])
        path = access_path(STORE, self.source_id) + "/transfer"
        first, retry = await self.concurrent_owner_requests((path, payload), (path, dict(payload)))
        self.assertEqual((first.status_code, retry.status_code), (200, 200))
        self.assertEqual(first.json(), retry.json())
        self.assert_saved_transfer(payload, first.json())
        self.assertEqual((await employee.get("/api/auth/session")).status_code, 401)

    async def test_concurrent_transfers_have_one_winner_and_no_duplicate_membership(self):
        await self.confirm()
        employee = await self.signed()
        third = self.read("SELECT id FROM stores WHERE id NOT IN (%s,%s)", (STORE, OTHER))[0]["id"]
        path = access_path(STORE, self.source_id) + "/transfer"
        responses = await self.concurrent_owner_requests((path, self.request()), (path, self.request(third)))
        self.assertEqual(sorted(response.status_code for response in responses), [200, 409])
        loser = next(response for response in responses if response.status_code == 409)
        self.assertEqual(loser.json()["error"]["code"], "CURRENT_ASSIGNMENT_CHANGED")
        self.assertEqual(len(self.members()), 2)
        self.assertEqual(len(self.segments()), 2)
        self.assertEqual(sum(row["effective_to"] is None for row in self.segments()), 1)
        self.assertEqual((await employee.get("/api/auth/session")).status_code, 401)
        self.assertEqual(len(self.read("SELECT id FROM record_audit_logs WHERE operation='employment_transfer'")), 1)

    async def test_same_key_transfer_and_permission_change_do_not_deadlock(self):
        await self.confirm()
        body = self.request()
        path = access_path(STORE, self.source_id)
        results = await self.concurrent_owner_requests(
            (path + "/transfer", body), (path, {**REASON, "active": False, "request_key": body["request_key"]}))
        self.assertEqual(sorted(response.status_code for response in results), [200, 409])
        self.assertEqual(len(self.read("SELECT receipt FROM record_requests WHERE request_key=%s",
                                       (body["request_key"],))), 1)

    async def test_request_key_wait_reads_committed_receipt_from_an_older_snapshot(self):
        owner_id = self.read("SELECT id FROM users WHERE username='demo-owner'")[0]["id"]
        actor = Actor(owner_id, "demo-owner", "owner", None)
        key = uuid4().hex
        content = ["synthetic_receipt_lock_test"]
        original = {"success": True, "request_key": key}
        reserved = Event()
        reading = Event()
        connections = SimpleQueue()

        def observe_connection(cursor):
            cursor.execute("SELECT CONNECTION_ID() AS id, @@transaction_isolation AS isolation")
            return cursor.fetchone()

        def save_from_first_connection():
            with work_db.work_transaction(self.settings) as cursor:
                writer = observe_connection(cursor)
                self.assertIsNone(work_ledger.reserve_command(cursor, actor, key, content))
                reserved.set()
                self.assertTrue(reading.wait(4))
                reader = connections.get_nowait()
                self.assertNotEqual(writer["id"], reader["id"])
                self.assertEqual({writer["isolation"], reader["isolation"]}, {"REPEATABLE-READ"})
                deadline = monotonic() + 3
                with self.db.sql() as admin:
                    while True:
                        admin.execute("""SELECT 1 FROM performance_schema.data_lock_waits w
                            JOIN performance_schema.data_locks l ON l.ENGINE_LOCK_ID=w.REQUESTING_ENGINE_LOCK_ID
                            JOIN performance_schema.threads t ON t.THREAD_ID=l.THREAD_ID
                            WHERE t.PROCESSLIST_ID=%s AND l.OBJECT_SCHEMA=DATABASE()
                              AND l.OBJECT_NAME='record_requests' LIMIT 1""", (reader["id"],))
                        if admin.fetchone():
                            break
                        self.assertLess(monotonic(), deadline, "Second connection did not wait on the reserved key")
                        sleep(0.02)
                work_ledger.save_receipt(cursor, actor, key, original)

        def read_from_second_connection():
            self.assertTrue(reserved.wait(4))
            with work_db.work_transaction(self.settings) as cursor:
                connections.put(observe_connection(cursor))
                cursor.execute("SELECT receipt FROM record_requests WHERE actor_id=%s AND request_key=%s",
                               (actor.id, key))
                self.assertIsNone(cursor.fetchone())
                reading.set()
                return json.loads(work_ledger.reserve_command(cursor, actor, key, content))

        _, replay = await asyncio.gather(asyncio.to_thread(save_from_first_connection),
                                         asyncio.to_thread(read_from_second_connection))
        self.assertEqual(replay, original)
        self.assertEqual(len(self.read("SELECT receipt FROM record_requests WHERE request_key=%s", (key,))), 1)

    async def test_evidenced_segment_is_preserved_and_boundary_has_no_gap(self):
        self.insert_fixture_segment(self.source_id, -1800, basis="EVIDENCED", evidence="synthetic-approved-source")
        old = self.open_segment()
        result = await self.transfer()
        left, right = self.segments()
        instant = datetime.fromisoformat(result.json()["effective_at"]).replace(tzinfo=None)
        self.assertEqual((left["effective_from"], left["start_evidence_ref"]),
                         (old["effective_from"], old["start_evidence_ref"]))
        self.assertEqual((left["effective_to"], right["effective_from"], right["confirmed_at"]),
                         (instant, instant, instant))
        for offset, expected in ((-1, STORE), (0, OTHER), (1, OTHER)):
            stamp = instant + timedelta(microseconds=offset)
            rows = self.read("""SELECT store_id FROM employment_assignments WHERE employee_id=%s
                AND effective_from<=%s AND (effective_to IS NULL OR effective_to>%s)""",
                (self.employee["employee_id"], stamp, stamp))
            self.assertEqual(rows, [{"store_id": expected}])

    async def test_overlap_and_nonpositive_intervals_are_rejected(self):
        candidate = self.add_target()
        for end in (-3600, -7200):
            with self.assertRaises(DatabaseUnavailable) as denied:
                self.insert_fixture_segment(candidate, -3600, end)
            self.assertEqual(denied.exception.__cause__.args[0], 3819)
        self.insert_fixture_segment(self.source_id, -3600)
        self.insert_fixture_segment(candidate, -1800, -100)
        baseline = self.state()
        response = await self.transfer(status=409)
        self.assertEqual(response.json()["error"]["code"], "ASSIGNMENT_TIME_CONFLICT")
        self.assertEqual(self.state(), baseline)

    async def test_new_employee_record_requires_current_assignment(self):
        employee = await self.signed()
        response = await self.post(employee, BASE, self.row())
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "PRIMARY_STORE_CONFIRMATION_REQUIRED")
        self.assertFalse(self.read("SELECT * FROM service_records"))

    async def assert_fault_rolls_back(self, operation, table, *, condition="TRUE", membership=False):
        await self.confirm()
        if membership:
            self.add_target()
        employee = await self.signed()
        payload = self.request()
        before = self.state()
        with reject_mysql_write(self.db, operation, table, condition):
            await self.transfer(payload=payload, status=503)
        self.assertEqual(self.state(), before)
        self.assertEqual((await employee.get("/api/auth/session")).status_code, 200)
        await self.transfer(payload=payload)
        self.assertEqual((await employee.get("/api/auth/session")).status_code, 401)

    async def test_close_assignment_failure_rolls_back(self):
        await self.assert_fault_rolls_back("UPDATE", "employment_assignments")

    async def test_insert_assignment_failure_rolls_back(self):
        await self.assert_fault_rolls_back("INSERT", "employment_assignments")

    async def test_insert_membership_failure_rolls_back(self):
        await self.assert_fault_rolls_back("INSERT", "store_memberships")

    async def test_update_membership_failure_rolls_back(self):
        await self.assert_fault_rolls_back("UPDATE", "store_memberships", condition="NEW.active=1", membership=True)

    async def test_session_revocation_failure_rolls_back(self):
        await self.assert_fault_rolls_back("DELETE", "staff_sessions")

    async def test_transfer_audit_failure_rolls_back(self):
        await self.assert_fault_rolls_back("INSERT", "record_audit_logs", condition="NEW.operation='employment_transfer'")

    async def test_revocation_audit_failure_rolls_back(self):
        await self.assert_fault_rolls_back("INSERT", "record_audit_logs", condition="NEW.operation='session_revoke_all'")

    async def test_receipt_write_failure_rolls_back(self):
        await self.assert_fault_rolls_back("UPDATE", "record_requests", condition="NEW.receipt IS NOT NULL")

    def assert_runtime_writes_denied(self, table, attempts):
        def fingerprint():
            rows = self.read(f"SELECT * FROM {table} ORDER BY id")
            return sha256(json.dumps(rows, sort_keys=True, default=str).encode()).hexdigest()

        before = fingerprint()
        for label, statement, params in attempts:
            with self.subTest(write=label):
                with self.assertRaises(DatabaseUnavailable) as denied:
                    with synthetic_test_transaction(self.settings) as cursor:
                        cursor.execute(statement, params)
                cause = denied.exception.__cause__
                self.assertIsInstance(cause, pymysql.MySQLError)
                code = cause.args[0]
                self.assertIn(code, (1142, 1143))
                after = fingerprint()
                self.assertEqual(after, before)
                print(f"RUNTIME_WRITE_DENIED table={table} case={label} mysql_error={code} "
                      f"before_sha256={before} after_sha256={after}", flush=True)

    async def test_membership_runtime_allows_transfer_and_denies_immutable_writes(self):
        original = await self.confirm()
        path = access_path(STORE, self.source_id)
        for active in (False, True):
            result = await self.post(self.owner, path, membership_change(active))
            self.assertEqual(result.status_code, 200)
            self.assertEqual(self.members()[0]["active"], int(active))
        self.assertEqual(len(self.members()), 1)
        await self.transfer()
        outbound = self.open_segment()
        self.assertEqual([(row["store_id"], row["active"]) for row in self.members()],
                         [(STORE, 0), (OTHER, 1)])
        await self.transfer(OTHER, outbound["membership_id"], payload=self.request(STORE))
        returned = self.open_segment()
        self.assertEqual(returned["membership_id"], original["membership_id"])
        self.assertEqual([(row["store_id"], row["active"]) for row in self.members()],
                         [(STORE, 1), (OTHER, 0)])
        self.assertEqual(len({row["assignment_id"] for row in self.segments()}), 3)
        attempts = [
            (f"update_{column}", f"UPDATE store_memberships SET {column}={column} WHERE id=%s", (self.source_id,))
            for column in ("id", "user_id", "store_id", "granted_at")
        ]
        attempts.extend((
            ("delete", "DELETE FROM store_memberships WHERE id=%s", (self.source_id,)),
            ("insert_granted_at", """INSERT INTO store_memberships (user_id,store_id,active,granted_at)
                VALUES (%s,%s,0,UTC_TIMESTAMP(6))""", (self.employee["user_id"], STORE)),
        ))
        self.assert_runtime_writes_denied("store_memberships", attempts)
        print("P2_01_OWNER_ENABLE_DISABLE_AND_ROUND_TRIP=PASS", flush=True)

    async def test_service_record_runtime_preserves_assignment_and_denies_unapproved_writes(self):
        initial = await self.confirm()
        worker = await self.signed()
        draft = await self.draft(worker)
        identifier = draft["id"]
        target = f"{BASE}/{identifier}"
        edit = await self.post(worker, target + "/edit", self.row(revision=draft["revision"], note="Synthetic edit"))
        self.assertEqual(edit.status_code, 200)
        self.assertEqual((await self.submit(worker, edit.json()["record"])).status_code, 200)
        await self.transfer()
        alternative = self.open_segment()["assignment_id"]
        self.assertNotEqual(alternative, initial["assignment_id"])
        self.assertEqual(self.read("SELECT assignment_id,status,revision FROM service_records WHERE id=%s",
                                   (identifier,)),
                         [{"assignment_id": initial["assignment_id"], "status": "pending_review", "revision": 3}])

        attempts = [
            ("assignment_id_to_null", "UPDATE service_records SET assignment_id=NULL WHERE id=%s", (identifier,)),
            ("assignment_id_to_other_valid_segment", "UPDATE service_records SET assignment_id=%s WHERE id=%s",
             (alternative, identifier)),
            ("delete", "DELETE FROM service_records WHERE id=%s", (identifier,)),
        ]
        attempts.extend(
            (f"update_{column}", f"UPDATE service_records SET {column}={column} WHERE id=%s", (identifier,))
            for column in ("id", "store_id", "membership_id", "employee_id", "created_by", "created_at")
        )
        columns = ", ".join(DRAFT_INSERT_COLUMNS)
        values = ", ".join(
            "%s" if column == "id" else "'draft'" if column == "status" else column
            for column in DRAFT_INSERT_COLUMNS
        )
        for column in ("revision", "created_at", "updated_at", "submitted_at"):
            value = "NULL" if column == "submitted_at" else column
            attempts.append((f"insert_{column}", f"""INSERT INTO service_records ({columns}, {column})
                SELECT {values}, {value} FROM service_records WHERE id=%s""", (uuid4().hex, identifier)))
        self.assert_runtime_writes_denied("service_records", attempts)
        print("P2_02_DRAFT_CREATE_EDIT_SUBMIT_AND_BINDING=PASS", flush=True)

    async def test_runtime_grants_allow_only_the_approved_assignment_writes(self):
        segment = await self.confirm()
        with synthetic_test_transaction(self.settings) as db:
            db.execute("SHOW GRANTS")
            grants = " ".join(next(iter(row.values())) for row in db.fetchall())
            self.assertIn("UPDATE (`effective_to`)", grants)
            db.execute("UPDATE employment_assignments SET effective_to=UTC_TIMESTAMP(6) WHERE assignment_id=%s",
                       (segment["assignment_id"],))
            self.assertEqual(db.rowcount, 1)
        for column in ("employee_id", "store_id", "membership_id", "effective_from",
                       "confirmed_at", "approved_by", "start_basis", "start_evidence_ref"):
            with self.subTest(column=column), self.assertRaises(DatabaseUnavailable) as denied:
                with synthetic_test_transaction(self.settings) as db:
                    db.execute(f"UPDATE employment_assignments SET {column}={column} WHERE 1=0")
            self.assertIn(denied.exception.__cause__.args[0], (1142, 1143))
        for statement in ("DELETE FROM employment_assignments WHERE 1=0",
                          "ALTER TABLE employment_assignments ADD COLUMN synthetic_forbidden INT"):
            with self.subTest(statement=statement), self.assertRaises(DatabaseUnavailable) as denied:
                with synthetic_test_transaction(self.settings) as db:
                    db.execute(statement)
            self.assertEqual(denied.exception.__cause__.args[0], 1142)


class EmploymentTransferMigrationTests(unittest.TestCase):
    def setUp(self):
        self.operator = work_db.WorkSettings.from_test_environ(migration=True)
        self.v3 = self.db.catalog_through(self._testMethodName, 3)

    def rows(self, sql, params=()):
        with self.db.sql() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchall()

    def assert_runtime_least_privilege(self, version):
        runtime = work_db.WorkSettings.from_test_environ()
        runtime.require_synthetic_test()
        self.assertNotEqual(runtime.username, self.operator.username)
        account = f"{runtime.username}@localhost"
        for activate_all in (False, True):
            with work_db.connect(runtime) as connection, connection.cursor() as cursor:
                work_db.check_scope(cursor, runtime)
                if activate_all:
                    cursor.execute("SET ROLE ALL")
                cursor.execute("SELECT CURRENT_USER() AS account, CURRENT_ROLE() AS active_roles")
                self.assertEqual(cursor.fetchone(), {"account": account, "active_roles": "NONE"})
                for catalog in ("APPLICABLE_ROLES", "ENABLED_ROLES"):
                    cursor.execute(f"SELECT ROLE_NAME, ROLE_HOST FROM INFORMATION_SCHEMA.{catalog}")
                    self.assertFalse(cursor.fetchall())
                cursor.execute("SHOW GRANTS")
                grants = [next(iter(row.values())) for row in cursor.fetchall()]
                cursor.execute("SHOW GRANTS FOR CURRENT_USER")
                self.assertCountEqual(grants, [next(iter(row.values())) for row in cursor.fetchall()])
        self.assertEqual(self.rows("SELECT @@GLOBAL.mandatory_roles AS roles"), [{"roles": ""}])
        self.assertFalse(self.rows("SELECT 1 FROM mysql.role_edges"))
        self.assertFalse(self.rows("SELECT 1 FROM mysql.default_roles"))

        grantee = (f"'{runtime.username}'@'localhost'",)
        self.assertEqual(self.rows("""SELECT PRIVILEGE_TYPE,IS_GRANTABLE FROM INFORMATION_SCHEMA.USER_PRIVILEGES
            WHERE GRANTEE=%s""", grantee), [{"PRIVILEGE_TYPE": "USAGE", "IS_GRANTABLE": "NO"}])
        self.assertEqual(self.rows("""SELECT TABLE_SCHEMA,PRIVILEGE_TYPE,IS_GRANTABLE
            FROM INFORMATION_SCHEMA.SCHEMA_PRIVILEGES WHERE GRANTEE=%s""", grantee),
                         [{"TABLE_SCHEMA": runtime.database, "PRIVILEGE_TYPE": "SELECT", "IS_GRANTABLE": "NO"}])
        self.assertFalse(self.rows("""SELECT TABLE_NAME,PRIVILEGE_TYPE FROM INFORMATION_SCHEMA.TABLE_PRIVILEGES
            WHERE GRANTEE=%s AND TABLE_SCHEMA=DATABASE()
              AND TABLE_NAME IN ('store_memberships','service_records')""", grantee))
        columns = self.rows("""SELECT TABLE_NAME,COLUMN_NAME,PRIVILEGE_TYPE,IS_GRANTABLE
            FROM INFORMATION_SCHEMA.COLUMN_PRIVILEGES WHERE GRANTEE=%s AND TABLE_SCHEMA=DATABASE()
              AND TABLE_NAME IN ('store_memberships','service_records')""", grantee)
        insert_columns = DRAFT_INSERT_COLUMNS if version == 4 else DRAFT_INSERT_COLUMNS[:-1]
        expected = {
            ("store_memberships", "active", "UPDATE", "NO"),
            *(("service_records", col, "INSERT", "NO") for col in insert_columns),
            *(("service_records", col, "UPDATE", "NO") for col in DRAFT_UPDATE_COLUMNS),
        }
        if version == 4:
            expected.update(("store_memberships", col, "INSERT", "NO") for col in ("user_id", "store_id", "active"))
        self.assertEqual({tuple(row.values()) for row in columns}, expected)
        real_columns = self.rows("""SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='service_records'""")
        self.assertEqual(any(row["COLUMN_NAME"] == "assignment_id" for row in real_columns), version == 4)
        print(f"RUNTIME_GRANT_CATALOG={version} account={account} global=USAGE schema=SELECT "
              f"target_table_grants=0 record_insert_columns={len(insert_columns)} record_update_columns=15 "
              f"default_roles=NONE all_roles=NONE mandatory_roles=NONE", flush=True)

    def test_runtime_grants_are_rebuilt_for_legacy_and_current_catalogs(self):
        # Returning to an old catalog must remove the v4-only column grant from the
        # reused account even though dropping the database does not remove privileges.
        v1 = self.db.catalog_through(self._testMethodName + "_001", 1)
        v2 = self.db.catalog_through(self._testMethodName + "_002", 2)
        for version, directory in ((4, MIGRATIONS), (1, v1), (2, v2), (3, self.v3), (4, MIGRATIONS)):
            with self.subTest(version=version):
                self.db.reset(directory=directory)
                self.assert_runtime_least_privilege(version)

    def test_empty_database_and_repeat_apply_use_the_frozen_checksums(self):
        self.db.reset(migrate=False)
        applied = work_db.migrate(self.operator)
        self.assertEqual((applied.version, applied.mode, applied.pending), (4, "open", ()))
        self.assertEqual([row["checksum"] for row in applied.applied[:3]], [
            "6991f67698ec4be46754a58b183916d137eb7ff7b23a89f6c23e061602f99df3",
            "5101c6beccd22b7a84add101a8649cae2a252bc263e5369df5366e1c35c1338b",
            "ba4d4fa66c312f67c7989f05596770162b4843639a734c9474d591597bb33c6e",
        ])
        self.assertEqual(work_db.migrate(self.operator).applied, applied.applied)

    def test_upgrade_preserves_existing_assignments_legacy_records_and_audits(self):
        self.db.reset(directory=self.v3)
        with patch("app.work_db.load_migrations", return_value=load_migrations(self.v3)):
            work_seed.seed(self.operator, self.db.account_passwords)
        with self.db.sql() as cursor:
            cursor.execute("""INSERT INTO employment_assignments
                (membership_id,employee_id,user_id,store_id,confirmed_at,effective_from,start_basis,approved_by)
                SELECT m.id,u.employee_id,u.id,m.store_id,UTC_TIMESTAMP(6),NULL,'LEGACY_UNKNOWN',o.id
                FROM store_memberships m JOIN users u ON u.id=m.user_id
                JOIN users o ON o.username='demo-owner' WHERE u.username='demo-jc-01'""")
            cursor.execute("""INSERT INTO service_records
                (id,store_id,membership_id,employee_id,business_date,service_id,service_name,
                 original_price_cents,amount_cents,status,created_by,updated_by,submitted_at)
                SELECT %s,store_id,membership_id,employee_id,%s,'care-60','Synthetic service',
                       6000,5900,'pending_review',user_id,user_id,UTC_TIMESTAMP(6) FROM employment_assignments""",
                (uuid4().hex, DAY))
            cursor.execute("""INSERT INTO record_audit_logs
                (record_id,actor_id,role,store_id,operation,new_values,reason)
                SELECT id,created_by,'employee',store_id,'submit',JSON_OBJECT('status',status),'Synthetic audit'
                FROM service_records""")
        original_assignment = self.rows("SELECT * FROM employment_assignments")[0]
        original_record = self.rows("SELECT * FROM service_records")[0]
        original_audit = self.rows("SELECT * FROM record_audit_logs")
        previous = work_db.migration_status(self.operator)
        self.assertEqual((previous.version, [item.name for item in previous.pending]), (3, ["004_employment_transfer"]))
        with self.assertRaisesRegex(MigrationError, "Enter maintenance"):
            work_db.migrate(self.operator)
        work_db.migration_maintenance(self.operator)
        final = work_db.migrate(self.operator)
        self.assertEqual((final.version, final.mode, final.applied[:3]), (4, "open", previous.applied))
        migrated_assignment = self.rows("SELECT * FROM employment_assignments")[0]
        self.assertGreater(migrated_assignment.pop("assignment_id"), 0)
        self.assertEqual(migrated_assignment, original_assignment)
        migrated_record = self.rows("SELECT * FROM service_records")[0]
        self.assertIsNone(migrated_record.pop("assignment_id"))
        self.assertEqual(migrated_record, original_record)
        self.assertEqual(self.rows("SELECT * FROM record_audit_logs"), original_audit)
        self.assertEqual(work_db.migrate(self.operator).applied, final.applied)

    def test_database_disconnect_between_ddl_steps_keeps_maintenance_until_verified_resume(self):
        self.db.reset(directory=self.v3)
        work_db.migration_maintenance(self.operator)
        original = pymysql.cursors.DictCursor.execute

        def disconnect(cursor, statement, values=None):
            if statement.startswith("ALTER TABLE service_records"):
                with self.db.sql() as admin:
                    admin.execute("KILL CONNECTION %s", (cursor.connection.thread_id(),))
            return original(cursor, statement, values)

        with patch.object(pymysql.cursors.DictCursor, "execute", disconnect):
            with self.assertRaisesRegex(MigrationError, "004_employment_transfer"):
                work_db.migrate(self.operator)
        state = work_db.migration_status(self.operator)
        self.assertEqual((state.version, state.mode, state.interrupted.name), (3, "maintenance", "004_employment_transfer"))
        self.assertTrue(self.rows("SHOW COLUMNS FROM employment_assignments LIKE 'assignment_id'"))
        self.assertFalse(self.rows("SHOW COLUMNS FROM service_records LIKE 'assignment_id'"))
        with self.assertRaises(DatabaseUnavailable):
            with synthetic_test_transaction(self.operator):
                self.fail("A partial transfer migration allowed business access")
        resumed = work_db.migrate(self.operator)
        self.assertEqual((resumed.version, resumed.mode, resumed.pending), (4, "open", ()))

    def test_unexpected_schema_blocks_upgrade_without_opening_the_gate(self):
        self.db.reset(directory=self.v3)
        work_db.migration_maintenance(self.operator)
        with self.db.sql() as cursor:
            cursor.execute("ALTER TABLE service_records ADD COLUMN synthetic_drift INT")
        with self.assertRaisesRegex(MigrationError, "schema contract mismatch"):
            work_db.migrate(self.operator)
        state = work_db.migration_status(self.operator)
        self.assertEqual((state.version, state.mode), (3, "maintenance"))
        self.assertFalse(self.rows("SHOW COLUMNS FROM employment_assignments LIKE 'assignment_id'"))

    def test_applied_checksum_mismatch_is_rejected(self):
        self.db.reset()
        altered = self.db.catalog_through(self._testMethodName + "_checksum", 4)
        sql = altered / "004_employment_transfer.sql"
        with sql.open("ab") as raw:
            raw.write(b"\n")
        with self.assertRaisesRegex(MigrationError, "identity or checksum mismatch"):
            work_db.migration_status(self.operator, directory=altered)
        self.assertEqual(work_db.migration_status(self.operator).version, 4)

    def open_recovery_baseline(self):
        status = work_db.migration_status(self.operator)
        self.assertEqual((status.version, status.mode, status.pending, status.interrupted),
                         (4, "open", (), None))
        return status

    def table_definition(self, table):
        exists = self.rows("""SELECT 1 FROM information_schema.tables
            WHERE table_schema=DATABASE() AND table_name=%s""", (table,))
        if not exists:
            return None
        return self.rows(f"SHOW CREATE TABLE `{table}`")[0]["Create Table"]

    def assert_runtime_blocked_by_maintenance(self):
        before = self.rows("SELECT COUNT(*) AS count FROM login_limits")
        runtime = work_db.WorkSettings.from_test_environ()
        with self.assertRaises(DatabaseUnavailable) as denied:
            with work_db.work_transaction(runtime):
                self.fail("Runtime entered the business write transaction during recovery")
        self.assertIsInstance(denied.exception.__cause__, MigrationError)
        self.assertIn("Database writes are blocked", str(denied.exception.__cause__))
        self.assertEqual(self.rows("SELECT COUNT(*) AS count FROM login_limits"), before)

    def assert_recovery_refusal(self, case, table, before, physical, error):
        status = work_db.migration_status(self.operator)
        self.assertEqual(status.mode, "maintenance")
        self.assertEqual(status.applied, before.applied)
        self.assertEqual((status.pending, status.interrupted), ((), None))
        self.assertEqual(self.table_definition(table), physical)
        self.assert_runtime_blocked_by_maintenance()
        expected = next(item.after[table] for item in reversed(load_migrations())
                        if item.ddl and table in item.after)
        print("MIG01_REFUSAL=" + json.dumps({
            "case": case, "table": table, "expected_schema": expected, "actual_schema": physical,
            "reason": str(error), "gate": status.mode, "business_write_possible": False,
            "migration_history_preserved": True,
        }, ensure_ascii=True), flush=True)

    def assert_open_schema_drift_is_rejected(self, case, table, statement):
        self.db.reset()
        before = self.open_recovery_baseline()
        with self.db.sql() as cursor:
            cursor.execute(statement)
        physical = self.table_definition(table)
        with self.assertRaisesRegex(MigrationError, f"schema contract mismatch for {table}") as denied:
            work_db.migrate(self.operator)
        self.assert_recovery_refusal(case, table, before, physical, denied.exception)

    def test_mig01_valid_fast_path_closes_gate_until_schema_is_verified(self):
        self.db.reset()
        before = self.open_recovery_baseline()
        verify = work_migrations._verify_applied_schema

        def check_closed_gate(cursor, migrations):
            self.assertEqual(work_db.migration_status(self.operator).mode, "maintenance")
            self.assert_runtime_blocked_by_maintenance()
            return verify(cursor, migrations)

        with patch.object(work_migrations, "_verify_applied_schema", side_effect=check_closed_gate) as check:
            result = work_db.migrate(self.operator)
        check.assert_called_once()
        self.assertEqual((result.mode, result.applied), ("open", before.applied))
        runtime = work_db.WorkSettings.from_test_environ()
        with work_db.work_transaction(runtime) as cursor:
            cursor.execute("SELECT 1 AS allowed")
            self.assertEqual(cursor.fetchone(), {"allowed": 1})
        print("MIG01_VALID_FAST_PATH=PASS maintenance_during_verification=true gate_after=open", flush=True)

    def test_mig01_missing_table_keeps_gate_closed(self):
        self.assert_open_schema_drift_is_rejected(
            "missing_table", "record_requests", "DROP TABLE record_requests")

    def test_mig01_missing_column_keeps_gate_closed(self):
        self.assert_open_schema_drift_is_rejected(
            "missing_column", "record_audit_logs", "ALTER TABLE record_audit_logs DROP COLUMN reason")

    def test_mig01_column_definition_drift_keeps_gate_closed(self):
        self.assert_open_schema_drift_is_rejected(
            "column_definition", "record_audit_logs",
            "ALTER TABLE record_audit_logs MODIFY COLUMN reason VARCHAR(241) NULL DEFAULT 'synthetic-default'")

    def test_mig01_missing_index_or_constraint_keeps_gate_closed(self):
        changes = (
            ("missing_index", "ALTER TABLE service_records DROP INDEX review_queue"),
            ("missing_constraint", "ALTER TABLE service_records DROP CHECK service_records_chk_3"),
        )
        for case, statement in changes:
            with self.subTest(case=case):
                self.assert_open_schema_drift_is_rejected(case, "service_records", statement)

    def test_mig01_restore_with_an_earlier_table_and_current_history_stays_closed(self):
        self.db.reset(seed=True)
        before = self.open_recovery_baseline()
        with self.db.sql() as cursor:
            cursor.execute("""INSERT INTO service_records
                (id,store_id,membership_id,employee_id,business_date,service_id,service_name,
                original_price_cents,amount_cents,status,created_by,updated_by)
                SELECT %s,m.store_id,m.id,u.employee_id,%s,'care-60','Synthetic recovery fixture',
                    6000,5900,'draft',u.id,u.id
                FROM users u JOIN store_memberships m ON m.user_id=u.id
                WHERE u.username='demo-jc-01' AND m.store_id=%s""", (uuid4().hex, DAY, STORE))
            self.assertEqual(cursor.rowcount, 1)
        record = self.rows("SELECT * FROM service_records")[0]
        self.assertIsNone(record.pop("assignment_id"))
        # Simulate a table restored from the preceding version with the current
        # migration and gate records intact.
        with self.db.sql() as cursor:
            cursor.execute("""ALTER TABLE service_records DROP FOREIGN KEY record_employment_assignment,
                DROP INDEX record_employment_assignment, DROP COLUMN assignment_id""")
        physical = self.table_definition("service_records")
        earlier = load_migrations()[-1].before["service_records"]
        self.assertEqual(physical, earlier)

        runtime = work_db.WorkSettings.from_test_environ()
        with self.assertRaisesRegex(DatabaseUnavailable, "schema contract mismatch for service_records") as startup:
            work_db.verify_test_database(runtime)
        app = create_app(runtime)
        headers = {"Origin": runtime.origin, TEST_RUN_HEADER: app.state.work_test_run}

        async def check_runtime_endpoints():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=runtime.origin,
                                         headers=headers) as client:
                health = await client.get("/api/health")
                login = await client.post("/api/auth/login", json={
                    "username": "demo-jc-01", "password": self.db.account_passwords["demo-jc-01"],
                })
            return health, login

        health, login = asyncio.run(check_runtime_endpoints())
        for response in (health, login):
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["error"]["code"], "DATABASE_UNAVAILABLE")
        self.assertFalse(self.rows("SELECT 1 FROM staff_sessions"))
        self.assertFalse(self.rows("SELECT 1 FROM login_limits"))
        self.assertEqual(self.open_recovery_baseline().applied, before.applied)
        print("MIG01_RUNTIME_REFUSAL=" + json.dumps({
            "case": "restored_table_runtime", "table": "service_records",
            "expected_schema": load_migrations()[-1].after["service_records"], "actual_schema": physical,
            "reason": str(startup.exception), "stored_gate": "open", "health_status": health.status_code,
            "write_status": login.status_code, "business_write_possible": False,
        }, ensure_ascii=True), flush=True)

        with self.assertRaisesRegex(MigrationError, "schema contract mismatch for service_records") as denied:
            work_db.migrate(self.operator)
        self.assert_recovery_refusal("restored_table", "service_records", before, physical, denied.exception)
        self.assertEqual(self.rows("SELECT * FROM service_records"), [record])

    def test_mig01_repeated_fast_path_only_updates_the_write_gate(self):
        self.db.reset(seed=True)
        before = self.open_recovery_baseline()
        mutations = []
        execute = pymysql.cursors.DictCursor.execute

        def trace(cursor, statement, params=None):
            keyword = statement.lstrip().split(maxsplit=1)[0].upper()
            if keyword in {"CREATE", "ALTER", "DROP", "TRUNCATE", "RENAME", "INSERT", "UPDATE", "DELETE", "REPLACE"}:
                mutations.append(statement.split(", updated_at=", 1)[0].split(" WHERE ", 1)[0])
            return execute(cursor, statement, params)

        with patch.object(pymysql.cursors.DictCursor, "execute", trace):
            for _ in range(2):
                result = work_db.migrate(self.operator)
                self.assertEqual((result.mode, result.applied), ("open", before.applied))
        self.assertEqual(mutations, [
            "UPDATE phase1_migration_state SET mode='maintenance'",
            "UPDATE phase1_migration_state SET mode='open'",
        ] * 2)
        print("MIG01_IDEMPOTENCY=PASS runs=2 ddl=0 business_writes=0 history_writes=0", flush=True)

    def test_mig01_concurrent_recovery_waits_and_rejects_the_same_drift(self):
        self.db.reset()
        before = self.open_recovery_baseline()
        table = "record_audit_logs"
        with self.db.sql() as cursor:
            cursor.execute("ALTER TABLE record_audit_logs DROP COLUMN reason")
        physical = self.table_definition(table)
        started, release = Event(), Event()
        verifiers = []
        verify = work_migrations._verify_applied_schema

        def pause_first_verification(cursor, migrations):
            verifiers.append(cursor.connection.thread_id())
            if len(verifiers) == 1:
                started.set()
                if not release.wait(8):
                    raise AssertionError("Test did not release the first schema verifier")
            return verify(cursor, migrations)

        with patch.object(work_migrations, "_verify_applied_schema", side_effect=pause_first_verification), \
                ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(work_db.migrate, self.operator)
            try:
                self.assertTrue(started.wait(4))
                second = pool.submit(work_db.migrate, self.operator)
                deadline = monotonic() + 3
                while not self.rows("""SELECT 1 FROM performance_schema.metadata_locks
                    WHERE OBJECT_TYPE='USER LEVEL LOCK' AND OBJECT_NAME=%s AND LOCK_STATUS='PENDING'""",
                                    (self.operator.database + "_phase11",)):
                    self.assertLess(monotonic(), deadline, "Second connection did not wait on the MySQL migration lock")
                    sleep(0.02)
                self.assertEqual(work_db.migration_status(self.operator).mode, "maintenance")
                self.assert_runtime_blocked_by_maintenance()
            finally:
                release.set()
            for case, verifier in (("concurrent_first", first), ("concurrent_second", second)):
                with self.assertRaisesRegex(MigrationError, f"schema contract mismatch for {table}") as denied:
                    verifier.result(timeout=6)
                self.assert_recovery_refusal(case, table, before, physical, denied.exception)
        self.assertEqual(len(set(verifiers)), 2)
        print("MIG01_CONCURRENCY=PASS connections=2 named_lock_wait=true gate_after=maintenance", flush=True)

    def test_mig01_verifier_disconnect_leaves_durable_maintenance(self):
        self.db.reset()
        before = self.open_recovery_baseline()
        physical = self.table_definition("roles")
        verify = work_migrations._verify_applied_schema

        def disconnect(cursor, migrations):
            with self.db.sql() as admin:
                admin.execute("KILL CONNECTION %s", (cursor.connection.thread_id(),))
            return verify(cursor, migrations)

        with patch.object(work_migrations, "_verify_applied_schema", side_effect=disconnect):
            with self.assertRaisesRegex(DatabaseUnavailable, "Migration database access failed") as denied:
                work_db.migrate(self.operator)
        self.assert_recovery_refusal("verifier_disconnect", "roles", before, physical, denied.exception)
        result = work_db.migrate(self.operator)
        self.assertEqual((result.mode, result.applied), ("open", before.applied))
        print("MIG01_DISCONNECT=PASS gate_during_failure=maintenance verified_retry=open", flush=True)


    def recovery_http(self, runtime, payload, *, cookies=None):
        app = create_app(runtime)
        credentials = {"username": "demo-jc-01", "password": self.db.account_passwords["demo-jc-01"]}

        async def exercise():
            headers = {"Origin": runtime.origin, TEST_RUN_HEADER: app.state.work_test_run}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=runtime.origin,
                                         headers=headers, cookies=cookies) as client:
                health = await client.get("/api/health")
                if cookies is not None:
                    record = await client.post(BASE, json=payload)
                    client.cookies.clear()
                    login = await client.post("/api/auth/login", json=credentials)
                else:
                    login = await client.post("/api/auth/login", json=credentials)
                    record = await client.post(BASE, json=payload) if login.status_code == 200 else None
                evidence = {}
                for name, response in (("health", health), ("login", login), ("record", record)):
                    if response is not None:
                        evidence[name] = {"status": response.status_code, "path": response.request.url.path,
                                          "request_id": response.headers["X-Request-ID"],
                                          "code": response.json().get("error", {}).get("code"),
                                          "set_cookie": "set-cookie" in response.headers}
                return evidence, dict(client.cookies)

        return asyncio.run(exercise())

    def open_recovery_fixture(self):
        self.db.reset(seed=True)
        with self.db.sql() as cursor:
            seed_confirmed_assignments(cursor)
        runtime = work_db.WorkSettings.from_test_environ()
        self.addCleanup(work_db.close_work_connections, runtime)
        assignment, = self.rows("""SELECT a.assignment_id FROM employment_assignments a
            JOIN users u ON u.id=a.user_id WHERE u.username='demo-jc-01' AND a.effective_to IS NULL""")
        payload = {"request_key": uuid4().hex, "expected_assignment_id": str(assignment["assignment_id"]),
                   "business_date": DAY, "service_id": "care-60", "amount_cents": 5999}
        http, cookies = self.recovery_http(runtime, payload)
        self.assertEqual([item["status"] for item in http.values()], [200, 200, 200])
        self.assertTrue(http["login"]["set_cookie"])
        self.assertTrue(cookies)
        return runtime, {**payload, "request_key": uuid4().hex}, cookies

    def recovery_state(self):
        business = ("service_records", "record_requests", "record_audit_logs", "staff_sessions", "login_limits",
                    "employment_assignments", "store_memberships", "mfa_challenges")
        fingerprints = {}
        for table in (*work_migrations.CONTROL_SHAPES, *business):
            shape = self.table_definition(table)
            if shape is None:
                fingerprints[table] = None
                continue
            rows = self.rows(f"SELECT * FROM \x60{table}\x60")
            if table == "phase1_migration_state":
                # Mode and epoch are the only intentional writes when verification refuses a schema.
                rows = [{key: value for key, value in row.items() if key not in {"mode", "updated_at"}} for row in rows]
            payload = sorted(json.dumps(row, default=str, sort_keys=True) for row in rows)
            fingerprints[table] = {"rows": len(rows), "rows_sha256": sha256("\n".join(payload).encode()).hexdigest(),
                                   "definition_sha256": sha256(shape.encode()).hexdigest()}
        gate, = self.rows("SELECT mode,updated_at FROM phase1_migration_state WHERE id=1")
        return gate, fingerprints

    def assert_recovery_http_blocked(self, runtime, payload, cookies):
        http, _ = self.recovery_http(runtime, payload, cookies=cookies)
        self.assertEqual(set(http), {"health", "login", "record"})
        for observation in http.values():
            self.assertEqual((observation["status"], observation["code"], observation["set_cookie"]),
                             (503, "DATABASE_UNAVAILABLE", False))
        return http

    def assert_control_fixture_refused(self, case, table, statements):
        runtime, payload, cookies = self.open_recovery_fixture()
        work_db.close_work_connections(runtime)
        history = self.rows("SELECT * FROM phase1_schema_versions ORDER BY version")
        expected = self.table_definition(table)
        with self.db.sql() as cursor:
            for statement in statements:
                cursor.execute(statement)
        actual = self.table_definition(table)
        self.assertNotEqual(actual, expected)
        before_gate, before = self.recovery_state()
        self.assertEqual(before_gate["mode"], "open")

        # Model a process started after an isolated restore. Its existing session cookie
        # does not attest the replacement database or bypass the startup gate.
        restored = work_db.WorkSettings.from_test_environ()
        self.addCleanup(work_db.close_work_connections, restored)
        with self.assertRaises(DatabaseUnavailable):
            work_db.verify_work_database(restored)
        http_open = self.assert_recovery_http_blocked(restored, payload, cookies)
        with self.assertRaises((DatabaseUnavailable, MigrationError)) as refused:
            work_db.migration_verify(self.operator)
        after_gate, after = self.recovery_state()
        self.assertEqual(after_gate["mode"], "maintenance")
        self.assertGreater(after_gate["updated_at"], before_gate["updated_at"])
        http_closed = self.assert_recovery_http_blocked(restored, payload, cookies)
        self.assertEqual(self.table_definition(table), actual)
        self.assertEqual(self.rows("SELECT * FROM phase1_schema_versions ORDER BY version"), history)
        self.assertEqual(self.recovery_state()[1], after)
        self.assertEqual(after, before)
        print("MIG01_CT_REFUSAL=" + json.dumps({
            "case": case, "table": table, "expected": expected, "actual": actual, "operator": str(refused.exception),
            "gate_before": before_gate, "gate_after": after_gate, "http_open_snapshot": http_open,
            "http_maintenance": http_closed, "fingerprints_before": before, "fingerprints_after": after,
        }, default=str), flush=True)

    def test_mig01_ct01_missing_attempt_never_means_ready(self):
        self.assert_control_fixture_refused("CT-01", "phase1_migration_attempt", ("DROP TABLE phase1_migration_attempt",))

    def test_mig01_ct02_attempt_recreated_without_required_column(self):
        self.assert_control_fixture_refused("CT-02", "phase1_migration_attempt", (
            "DROP TABLE phase1_migration_attempt",
            """CREATE TABLE phase1_migration_attempt (
                slot TINYINT PRIMARY KEY CHECK(slot=1), version INT NOT NULL, name VARCHAR(120) NOT NULL
            ) ENGINE=InnoDB""",
        ))

    def test_mig01_ct03_attempt_definition_drift(self):
        table = "phase1_migration_attempt"
        for label, statement in (
            ("type", f"ALTER TABLE {table} MODIFY slot SMALLINT NOT NULL"),
            ("nullability", f"ALTER TABLE {table} MODIFY name VARCHAR(120) NULL"),
            ("primary_unique_index", f"ALTER TABLE {table} DROP PRIMARY KEY"),
            ("unexpected_index", f"ALTER TABLE {table} ADD KEY unexpected_name (name)"),
        ):
            with self.subTest(attribute=label):
                self.assert_control_fixture_refused(f"CT-03/{label}", table, (statement,))

    def test_mig01_ct04_controls_with_unchanged_history_rows(self):
        for table, alteration in (
            ("phase1_scope", "DROP PRIMARY KEY"),
            ("phase1_schema_versions", "DROP PRIMARY KEY"),
            ("phase1_migration_state", "DROP CHECK phase1_migration_state_chk_1"),
        ):
            with self.subTest(table=table):
                self.assert_control_fixture_refused("CT-04/CT-05", table, (f"ALTER TABLE {table} {alteration}",))

    def test_mig01_control_inaccessible_on_runtime_connection(self):
        runtime, payload, cookies = self.open_recovery_fixture()
        work_db.close_work_connections(runtime)
        before_gate, before = self.recovery_state()
        # Test-only removal of the database-level SELECT, preserving access to the other control tables.
        account = f"'{runtime.username}'@'localhost'"
        with self.db.sql() as cursor:
            cursor.execute(f"REVOKE SELECT ON {runtime.database}.* FROM {account}")
            for table in ("phase1_scope", "phase1_migration_state", "phase1_schema_versions"):
                cursor.execute(f"GRANT SELECT ON {runtime.database}.{table} TO {account}")
        with self.assertRaises(DatabaseUnavailable) as denied:
            work_db.verify_work_database(runtime)
        self.assertEqual(denied.exception.__cause__.args[0], 1142)
        http = self.assert_recovery_http_blocked(runtime, payload, cookies)
        after_gate, after = self.recovery_state()
        self.assertEqual((after_gate, after), (before_gate, before))
        print("MIG01_CT_INACCESSIBLE=" + json.dumps({
            "mysql_error": 1142, "gate": after_gate, "http": http, "fingerprints": after,
        }, default=str), flush=True)

    def test_mig01_ct06_business_drift_with_correct_control_plane(self):
        self.assert_control_fixture_refused("CT-06", "service_records",
                                            ("ALTER TABLE service_records DROP INDEX review_queue",))

    def test_mig01_ct07_correct_database_and_committed_epoch(self):
        runtime, _, _ = self.open_recovery_fixture()
        before, fingerprints = self.recovery_state()
        with work_db.work_transaction(runtime) as cursor:
            first_connection = cursor.connection.thread_id()
        result = work_db.migration_verify(self.operator)
        after, after_fingerprints = self.recovery_state()
        self.assertEqual((result.mode, result.version, after_fingerprints), ("open", 4, fingerprints))
        self.assertGreater(after["updated_at"], before["updated_at"])
        execute = pymysql.cursors.DictCursor.execute
        compared = []

        def count(cursor, statement, params=None):
            if statement.startswith("SHOW CREATE TABLE"):
                compared.append(statement)
            return execute(cursor, statement, params)

        with patch.object(pymysql.cursors.DictCursor, "execute", count):
            with work_db.work_transaction(runtime) as cursor:
                self.assertEqual(cursor.connection.thread_id(), first_connection)
            self.assertEqual(len(compared), 24)
            with work_db.work_transaction(runtime) as cursor:
                self.assertEqual(cursor.connection.thread_id(), first_connection)
            self.assertEqual(len(compared), 24)
        print("MIG01_CT07_EPOCH=PASS same_connection=true full_recheck_tables=24 next_transaction_show_create=0",
              flush=True)

    def test_mig01_restarted_connection_cannot_reuse_old_shape_attestation(self):
        runtime, payload, cookies = self.open_recovery_fixture()
        with work_db.work_transaction(runtime) as cursor:
            previous = cursor.connection.thread_id()
        with self.db.sql() as cursor:
            cursor.execute("KILL CONNECTION %s", (previous,))
            cursor.execute("ALTER TABLE service_records DROP INDEX review_queue")
        before_gate, before = self.recovery_state()
        http = self.assert_recovery_http_blocked(runtime, payload, cookies)
        self.assertEqual(self.recovery_state(), (before_gate, before))
        print("MIG01_SOCKET_REPLACEMENT=" + json.dumps({
            "gate": before_gate, "http": http, "fingerprints": before,
        }, default=str), flush=True)


    def wait_recovery_lock(self, kind, name):
        deadline = monotonic() + 3.5
        while monotonic() < deadline:
            rows = self.rows("""SELECT OBJECT_NAME AS object_name, LOCK_TYPE AS lock_type, LOCK_STATUS AS status
                FROM performance_schema.metadata_locks
                WHERE OBJECT_TYPE=%s AND OBJECT_NAME=%s AND LOCK_STATUS='PENDING'""", (kind, name))
            if rows:
                return rows
            sleep(.03)
        self.fail(f"No pending MySQL {kind} statement for {name}")

    @contextmanager
    def hold_recovery_metadata(self):
        db = self.db
        with pymysql.connect(host=work_db.HOST, port=db.port, database=self.operator.database,
                             user="root", password=db.db_passwords["root"], ssl_ca=str(db.cert),
                             ssl_verify_cert=True, ssl_verify_identity=True, autocommit=True,
                             cursorclass=pymysql.cursors.DictCursor) as connection, connection.cursor() as cursor:
            db._verify_owner(cursor)
            cursor.execute("LOCK TABLES record_requests WRITE")
            try:
                yield
            finally:
                cursor.execute("UNLOCK TABLES")

    def recovery_process(self, command, catalog=MIGRATIONS):
        source = """
from pathlib import Path
import json
import os
import sys
from app import work_db
settings = work_db.WorkSettings.from_test_environ(migration=True)
catalog = Path(sys.argv[2])
if sys.argv[1] == "apply":
    work_db.migration_maintenance(settings, directory=catalog)
    state = work_db.migrate(settings, directory=catalog)
else:
    state = work_db.migration_verify(settings, directory=catalog)
print(json.dumps({"pid": os.getpid(), "version": state.version, "gate": state.mode}))
"""
        return self.db.command([sys.executable, "-B", "-W", "error", "-c", source, command, str(catalog)], timeout=20)

    def catalog_with_gate_fixture(self):
        catalog = self.db.catalog_through(self._testMethodName + "-catalog", 4)
        (catalog / "005_gate_fixture.sql").write_text(
            "CREATE TABLE wp18_gate_fixture (id INT NOT NULL PRIMARY KEY) ENGINE=InnoDB;\n", encoding="utf-8")
        (catalog / "005_gate_fixture.schema.json").write_text(json.dumps({
            "before": {"wp18_gate_fixture": None},
            "after": {"wp18_gate_fixture": """CREATE TABLE \x60wp18_gate_fixture\x60 (
  \x60id\x60 int NOT NULL,
  PRIMARY KEY (\x60id\x60)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci"""},
        }), encoding="utf-8")
        return catalog

    def assert_serial_recovery(self, case, command, catalog, version):
        runtime, payload, cookies = self.open_recovery_fixture()
        _, fingerprints = self.recovery_state()
        with ThreadPoolExecutor(max_workers=2) as pool:
            with self.hold_recovery_metadata():
                first = pool.submit(self.recovery_process, "verify")
                table_wait = self.wait_recovery_lock("TABLE", "record_requests")
                second = pool.submit(self.recovery_process, command, catalog)
                lock_name = self.operator.database + "_phase11"
                named_wait = self.wait_recovery_lock("USER LEVEL LOCK", lock_name)
                self.assertFalse(first.done())
                self.assertFalse(second.done())
                self.assertEqual(self.rows("SELECT mode FROM phase1_migration_state"), [{"mode": "maintenance"}])
                http = self.assert_recovery_http_blocked(runtime, payload, cookies)
                self.assertIsNone(self.table_definition("wp18_gate_fixture"))
            children = [first.result(timeout=14), second.result(timeout=14)]
        for child in children:
            self.assertEqual(child.returncode, 0, self.db.redact(child.stderr))
        results = [json.loads(child.stdout) for child in children]
        self.assertNotEqual(results[0]["pid"], results[1]["pid"])
        self.assertEqual([(item["version"], item["gate"]) for item in results], [(4, "open"), (version, "open")])
        gate, after = self.recovery_state()
        compared = set(fingerprints) - ({"phase1_schema_versions", "phase1_migration_state"} if version != 4 else set())
        self.assertEqual({table: after[table] for table in compared}, {table: fingerprints[table] for table in compared})
        print("MIG01_CR_SERIAL=" + json.dumps({
            "case": case, "child_results": results, "child_exit_codes": [child.returncode for child in children],
            "table_wait": table_wait, "named_wait": named_wait, "during_gate": "maintenance",
            "after_gate": gate, "http": http, "fingerprints_before": fingerprints, "fingerprints_after": after,
        }, default=str), flush=True)

    def test_mig01_cr01_two_independent_verification_processes(self):
        self.assert_serial_recovery("CR-01", "verify", MIGRATIONS, 4)

    def test_mig01_cr02_migration_process_waits_for_recovery(self):
        catalog = self.catalog_with_gate_fixture()
        self.assert_serial_recovery("CR-02", "apply", catalog, 5)
        self.assertIsNotNone(self.table_definition("wp18_gate_fixture"))

    def assert_connection_failure_keeps_gate(self, case, interrupt_statement):
        runtime, payload, cookies = self.open_recovery_fixture()
        before_gate, before = self.recovery_state()
        execute = pymysql.cursors.DictCursor.execute
        interrupted = []

        def disconnect(cursor, statement, params=None):
            result = execute(cursor, statement, params)
            if statement.startswith(interrupt_statement):
                interrupted.append(cursor.connection.thread_id())
                with self.db.sql() as fixture:
                    fixture.execute("KILL CONNECTION %s", (interrupted[-1],))
            return result

        with patch.object(pymysql.cursors.DictCursor, "execute", disconnect):
            with self.assertRaisesRegex(DatabaseUnavailable, r"Migration database access failed \(MySQL (2013|2006)\)") as denied:
                work_db.migration_verify(self.operator)
        self.assertEqual(len(interrupted), 1)
        gate, after = self.recovery_state()
        self.assertEqual(gate["mode"], "maintenance")
        self.assertGreater(gate["updated_at"], before_gate["updated_at"])
        http = self.assert_recovery_http_blocked(runtime, payload, cookies)
        self.assertEqual((after, self.recovery_state()), (before, (gate, before)))
        self.assertEqual(work_db.migration_verify(self.operator).mode, "open")
        print("MIG01_CR_CONNECTION=" + json.dumps({
            "case": case, "error": str(denied.exception), "gate_before": before_gate, "gate_persisted": gate,
            "http": http, "fingerprints_before": before, "fingerprints_after": after, "verified_retry": "open",
        }, default=str), flush=True)

    def test_mig01_cr03_connection_lost_during_physical_verification(self):
        self.assert_connection_failure_keeps_gate("CR-03", "SHOW CREATE TABLE \x60roles\x60")

    def test_mig01_cr04_connection_lost_after_update_before_open_commit(self):
        self.assert_connection_failure_keeps_gate("CR-04", "UPDATE phase1_migration_state SET mode='open'")

    def test_mig01_cr05_managed_ddl_refuses_open_gate_and_runtime_has_no_ddl(self):
        runtime, _, _ = self.open_recovery_fixture()
        catalog = self.catalog_with_gate_fixture()
        before = self.recovery_state()
        with self.assertRaisesRegex(MigrationError, "Enter maintenance"):
            work_db.migrate(self.operator, directory=catalog)
        self.assertIsNone(self.table_definition("wp18_gate_fixture"))
        self.assertEqual(self.recovery_state(), before)
        with work_db.connect(runtime) as connection, connection.cursor() as cursor:
            work_db.check_scope(cursor, runtime)
            cursor.execute("SHOW GRANTS")
            runtime_grants = [next(iter(row.values())) for row in cursor.fetchall()]
            with self.assertRaises(pymysql.MySQLError) as denied:
                cursor.execute("CREATE TABLE wp18_ddl_denied (id INT) ENGINE=InnoDB")
            self.assertEqual(denied.exception.args[0], 1142)
        self.assertIsNone(self.table_definition("wp18_ddl_denied"))
        with work_db.connect(self.operator) as connection, connection.cursor() as cursor:
            work_db.check_scope(cursor, self.operator)
            cursor.execute("SHOW GRANTS")
            operator_grants = [next(iter(row.values())) for row in cursor.fetchall()]
            with self.assertRaisesRegex(MigrationError, "does not hold the database lock"):
                work_migrations.apply_migrations(connection, cursor, load_migrations(catalog))
        self.assertEqual(self.recovery_state(), before)
        print("MIG01_CR05_DDL=" + json.dumps({
            "gate": before[0], "managed_ddl_rejected": True, "runtime_mysql_error": 1142,
            "runtime_grants": runtime_grants, "operator_grants": operator_grants,
        }, default=str), flush=True)

    def test_mig01_verified_metadata_is_held_until_publication(self):
        self.open_recovery_fixture()
        verify = work_migrations._verify_applied_schema
        reached, release = Event(), Event()
        ids = []

        def observe(cursor, migrations):
            verify(cursor, migrations)
            ids.append(cursor.connection.thread_id())
            reached.set()
            self.assertTrue(release.wait(8))

        def harmless_ddl():
            with work_db.connect(self.operator) as connection, connection.cursor() as cursor:
                work_db.check_scope(cursor, self.operator)
                cursor.execute("ALTER TABLE roles COMMENT = ''")

        with patch.object(work_migrations, "_verify_applied_schema", side_effect=observe), ThreadPoolExecutor(max_workers=2) as pool:
            verifying = pool.submit(work_db.migration_verify, self.operator)
            try:
                self.assertTrue(reached.wait(5))
                locks = self.rows("""SELECT m.OBJECT_NAME AS name FROM performance_schema.metadata_locks m
                    JOIN performance_schema.threads t ON t.THREAD_ID=m.OWNER_THREAD_ID
                    WHERE t.PROCESSLIST_ID=%s AND m.OBJECT_SCHEMA=DATABASE() AND m.OBJECT_TYPE='TABLE'
                    AND m.LOCK_STATUS='GRANTED' AND m.LOCK_DURATION='TRANSACTION'""", (ids[0],))
                expected = set(work_migrations.CONTROL_SHAPES)
                expected.update(table for migration in load_migrations() if migration.ddl for table in migration.after)
                self.assertTrue(expected <= {row["name"] for row in locks})
                ddl = pool.submit(harmless_ddl)
                wait = self.wait_recovery_lock("TABLE", "roles")
                self.assertFalse(ddl.done())
                self.assertEqual(self.rows("SELECT mode FROM phase1_migration_state"), [{"mode": "maintenance"}])
            finally:
                release.set()
            self.assertEqual(verifying.result(timeout=6).mode, "open")
            ddl.result(timeout=6)
        self.assertEqual(work_db.migration_verify(self.operator).mode, "open")
        print("MIG01_RETAINED_MDL=" + json.dumps({
            "verified_tables": sorted(expected), "pending_table_alter": wait, "verified_retry": "open",
        }), flush=True)
