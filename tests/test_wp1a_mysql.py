"""Primary placement and access tests against the guarded synthetic MySQL fixture."""

import asyncio
import json
from unittest.mock import patch
from uuid import uuid4

from app.work_db import DatabaseUnavailable, synthetic_test_transaction
from test_work_ledger import BASE, DAY, OTHER, STORE, WorkLedgerFixture


EMPLOYEE = "demo-jc-01"
REASON = {"reason": "合成验收，核对现有主店"}


def access_path(store, identifier):
    return f"/api/work/stores/{store}/memberships/{identifier}"


def membership_change(active):
    return {**REASON, "active": active, "request_key": uuid4().hex}


class AssignmentFixture(WorkLedgerFixture):
    def legacy_record(self, *, status="draft"):
        subject = self.subject()
        identifier = uuid4().hex
        with synthetic_test_transaction(self.operator) as db:
            db.execute("""INSERT INTO service_records (id,store_id,membership_id,employee_id,business_date,service_id,
                service_name,original_price_cents,amount_cents,status,created_by,updated_by,submitted_at)
                VALUES (%s,%s,%s,%s,%s,'care-60','Synthetic legacy service',6000,5900,%s,%s,%s,
                    IF(%s='pending_review',UTC_TIMESTAMP(6),NULL))""",
                (identifier, STORE, subject["id"], subject["employee_id"], DAY, status,
                 subject["user_id"], subject["user_id"], status))
        return {"id": identifier}

    def subject(self, username=EMPLOYEE):
        return self.read("""SELECT m.id,u.id AS user_id,u.employee_id FROM store_memberships m
            JOIN users u ON u.id=m.user_id WHERE u.username=%s AND m.store_id=%s""", (username, STORE))[0]

    def alternative(self, *, active=False):
        subject = self.subject()
        with synthetic_test_transaction(self.operator) as db:
            db.execute("INSERT INTO store_memberships(user_id,store_id,active) VALUES (%s,%s,%s)",
                       (subject["user_id"], OTHER, active))
            identifier = db.lastrowid
        self.addCleanup(self.remove_alternative, identifier)
        return identifier

    def remove_alternative(self, identifier):
        with synthetic_test_transaction(self.operator) as db:
            db.execute("DELETE FROM employment_assignments WHERE membership_id=%s", (identifier,))
            db.execute("DELETE FROM store_memberships WHERE id=%s", (identifier,))

    def insert_fixture_segment(self, identifier, start, end=None, store_override=None, *,
                               basis="SYSTEM_CONFIRMED", evidence=None, confirmation_offset=0):
        with synthetic_test_transaction(self.operator) as db:
            db.execute("""INSERT INTO employment_assignments
                (membership_id,employee_id,user_id,store_id,confirmed_at,effective_from,effective_to,
                 start_basis,start_evidence_ref,approved_by)
                SELECT m.id,u.employee_id,u.id,COALESCE(%s,m.store_id),UTC_TIMESTAMP(6)+INTERVAL %s SECOND,
                       UTC_TIMESTAMP(6)+INTERVAL %s SECOND,UTC_TIMESTAMP(6)+INTERVAL %s SECOND,%s,%s,approver.id
                FROM store_memberships m JOIN users u ON u.id=m.user_id
                JOIN users approver ON approver.username='demo-owner' WHERE m.id=%s""",
                (store_override, confirmation_offset, start, end, basis, evidence, identifier))


class PrimaryAssignmentTests(AssignmentFixture):
    async def test_confirm_keeps_existing_record_identity_and_audits_the_approval(self):
        owner = await self.signed("demo-owner")
        employee = await self.signed()
        subject = self.subject()
        store_api = "/api/stores"
        directory = f"/api/work/stores/{STORE}/memberships"
        before_stores = (await employee.get(store_api)).json()
        self.assertEqual([row["id"] for row in before_stores["stores"]], [STORE])
        before_members = (await owner.get(directory)).json()["memberships"]
        self.assertFalse(next(row["primary_confirmed"] for row in before_members if row["id"] == subject["id"]))
        draft = self.legacy_record()
        identity = "SELECT * FROM service_records"
        before_record = self.read(identity)[0]
        before_time = self.read("SELECT UTC_TIMESTAMP(6) AS now")[0]["now"]
        result = await self.post(owner, access_path(STORE, subject["id"]) + "/primary", REASON)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertTrue(result.json()["primary_confirmed"])
        after_members = (await owner.get(directory)).json()["memberships"]
        self.assertTrue(next(row["primary_confirmed"] for row in after_members if row["id"] == subject["id"]))
        self.assertEqual((await employee.get(store_api)).json(), before_stores)
        self.assertEqual((await employee.get(BASE + "/" + draft["id"])).status_code, 200)
        self.assertEqual(self.read(identity), [before_record])
        segment = self.read("""SELECT membership_id,employee_id,user_id,store_id,confirmed_at,
            effective_from,effective_to,start_basis,start_evidence_ref,approved_by
            FROM employment_assignments""")[0]
        self.assertEqual((segment["membership_id"], segment["employee_id"], segment["user_id"], segment["store_id"]),
                         (subject["id"], subject["employee_id"], subject["user_id"], STORE))
        self.assertLessEqual(before_time, segment["confirmed_at"])
        self.assertLessEqual(segment["confirmed_at"], self.read("SELECT UTC_TIMESTAMP(6) AS now")[0]["now"])
        self.assertEqual(segment["start_basis"], "LEGACY_UNKNOWN")
        self.assertIsNone(segment["effective_from"])
        self.assertIsNone(segment["start_evidence_ref"])
        self.assertIsNone(segment["effective_to"])
        event = self.read("""SELECT actor_id,role,store_id,reason,new_values FROM record_audit_logs
            WHERE operation='confirm_primary_store'""")[0]
        self.assertEqual((event["actor_id"], event["role"], event["store_id"], event["reason"]),
                         (segment["approved_by"], "owner", STORE, REASON["reason"]))
        recorded = json.loads(event["new_values"])
        self.assertEqual(recorded["request_id"], result.headers["x-request-id"])
        self.assertEqual(recorded["confirmed_at"], segment["confirmed_at"].isoformat() + "+00:00")
        self.assertEqual(recorded["start_basis"], "LEGACY_UNKNOWN")
        self.assertIsNone(recorded["effective_from"])

    async def test_confirmation_rejects_wrong_actor_store_origin_and_client_time(self):
        owner = await self.signed("demo-owner")
        manager = await self.signed("demo-manager")
        employee = await self.signed()
        identifier = self.subject()["id"]
        path = access_path(STORE, identifier) + "/primary"
        for client, expected in ((self.client(), 401), (manager, 403), (employee, 403)):
            with self.subTest(status=expected):
                self.assertEqual((await self.post(client, path, REASON)).status_code, expected)
        self.assertEqual((await self.post(owner, access_path(OTHER, identifier) + "/primary", REASON)).status_code, 404)
        self.assertEqual((await owner.post(path, json=REASON, headers={"Origin": "https://example.invalid"})).status_code, 403)
        for field, value in (("effective_from", "2099-01-01T00:00:00+08:00"),
                             ("confirmed_at", "2099-01-01T00:00:00+08:00"), ("start_basis", "EVIDENCED"),
                             ("start_evidence_ref", "synthetic-reference"), ("employee_id", "jc-02")):
            with self.subTest(field=field):
                self.assertEqual((await self.post(owner, path, {**REASON, field: value})).status_code, 422)
        self.assertEqual((await self.post(owner, path, {"reason": "   "})).status_code, 422)
        manager_primary = access_path(STORE, self.subject("demo-manager")["id"]) + "/primary"
        self.assertEqual((await self.post(owner, manager_primary, REASON)).status_code, 409)
        self.assertFalse(self.read("SELECT membership_id FROM employment_assignments"))
        self.assertFalse(self.read("SELECT id FROM record_audit_logs"))

    async def test_ambiguous_placement_and_disabled_account_fail_closed(self):
        other = self.alternative(active=True)
        employee = await self.signed()
        owner = await self.signed("demo-owner")
        manager = await self.signed("demo-manager")
        subject = self.subject()
        first = access_path(STORE, subject["id"])
        second = access_path(OTHER, other)
        self.assertEqual((await employee.get("/api/stores")).json()["stores"], [])
        self.assertEqual((await employee.get(f"/api/work/stores/{STORE}/options")).status_code, 404)
        roster = (await manager.get(f"/api/stores/{STORE}/employees")).json()["employees"]
        self.assertNotIn(subject["employee_id"], {row["id"] for row in roster})
        with synthetic_test_transaction(self.operator) as db:
            db.execute("UPDATE users SET enabled=0 WHERE id=%s", (subject["user_id"],))
        for path in (first, second):
            self.assertEqual((await self.post(owner, path + "/primary", REASON)).status_code, 409)
        self.assertFalse(self.read("SELECT membership_id FROM employment_assignments"))

    async def test_confirmed_scope_cannot_change_store_and_suspension_revokes_the_old_session(self):
        owner = await self.signed("demo-owner")
        employee = await self.signed()
        draft = self.legacy_record()
        other = self.alternative()
        prior_detail = BASE + "/" + draft["id"]
        primary = access_path(STORE, self.subject()["id"])
        alternate = access_path(OTHER, other)
        self.assertEqual((await self.post(owner, primary + "/primary", REASON)).status_code, 200)
        self.assertEqual((await self.post(owner, alternate, membership_change(True))).status_code, 409)
        self.assertEqual((await self.post(owner, primary, membership_change(False))).status_code, 200)
        self.assertEqual((await employee.get("/api/auth/session")).status_code, 401)
        self.assertEqual((await employee.get(prior_detail)).status_code, 401)
        self.assertEqual((await self.post(employee, BASE, self.row())).status_code, 401)
        suspended_login = await self.signed()
        self.assertEqual((await suspended_login.get("/api/stores")).json()["stores"], [])
        self.assertEqual((await self.post(owner, alternate, membership_change(True))).status_code, 409)
        self.assertEqual((await self.post(owner, primary, membership_change(True))).status_code, 200)
        self.assertEqual((await employee.get(prior_detail)).status_code, 401)
        self.assertEqual((await suspended_login.get("/api/auth/session")).status_code, 401)
        self.assertEqual((await (await self.signed()).get(prior_detail)).status_code, 200)
        self.assertEqual(self.read("SELECT store_id FROM service_records"), [{"store_id": STORE}])
        self.assertEqual(self.read("SELECT store_id,effective_to FROM employment_assignments"),
                         [{"store_id": STORE, "effective_to": None}])

    async def test_unconfirmed_alternate_membership_cannot_bypass_a_transfer(self):
        other = self.alternative()
        owner = await self.signed("demo-owner")
        primary = access_path(STORE, self.subject()["id"])
        stopped = await self.post(owner, primary, membership_change(False))
        self.assertEqual(stopped.status_code, 409)
        self.assertEqual(stopped.json()["error"]["code"], "PRIMARY_STORE_CONFIRMATION_REQUIRED")
        rejected = await self.post(owner, access_path(OTHER, other), membership_change(True))
        self.assertEqual(rejected.status_code, 409)
        self.assertEqual(self.read("SELECT id FROM store_memberships WHERE user_id=%s AND active=1",
                                   (self.subject()["user_id"],)), [{"id": self.subject()["id"]}])

    async def test_future_or_ended_segments_never_restore_legacy_access(self):
        employee = await self.signed()
        owner = await self.signed("demo-owner")
        manager = await self.signed("demo-manager")
        identifier = self.subject()["id"]
        for start, end in ((3600, None), (-3600, -1800)):
            with self.subTest(start=start, end=end):
                self.insert_fixture_segment(identifier, start, end)
                try:
                    self.assertEqual((await employee.get("/api/stores")).json()["stores"], [])
                    self.assertEqual((await employee.get(BASE, params={"day": DAY})).status_code, 404)
                    self.assertEqual((await self.post(employee, BASE, self.row())).status_code, 404)
                    roster = (await manager.get(f"/api/stores/{STORE}/employees")).json()["employees"]
                    self.assertNotIn(self.subject()["employee_id"], {row["id"] for row in roster})
                    rejection = await self.post(owner, access_path(STORE, identifier) + "/primary", REASON)
                    self.assertEqual(rejection.status_code, 409)
                finally:
                    with synthetic_test_transaction(self.operator) as db:
                        db.execute("DELETE FROM employment_assignments WHERE membership_id=%s", (identifier,))
        self.assertFalse(self.read("SELECT id FROM service_records"))

    async def test_concurrent_confirmation_persists_one_assignment_and_audit(self):
        owner = await self.signed("demo-owner")
        another = self.client(cookies=dict(owner.cookies))
        path = access_path(STORE, self.subject()["id"]) + "/primary"
        results = await asyncio.gather(self.post(owner, path, REASON), self.post(another, path, REASON))
        self.assertEqual([result.status_code for result in results], [200, 200])
        self.assertEqual(self.read("SELECT COUNT(*) AS n FROM employment_assignments"), [{"n": 1}])
        self.assertEqual(self.read("SELECT operation FROM record_audit_logs"), [{"operation":"confirm_primary_store"}])

    async def test_confirmation_rolls_back_with_its_audit(self):
        owner = await self.signed("demo-owner")
        path = access_path(STORE, self.subject()["id"]) + "/primary"
        with patch("app.work_ledger.audit", side_effect=RuntimeError("Synthetic audit failure")):
            self.assertEqual((await self.post(owner, path, REASON)).status_code, 500)
        self.assertFalse(self.read("SELECT membership_id FROM employment_assignments"))
        self.assertFalse(self.read("SELECT id FROM record_audit_logs"))
        self.assertEqual((await self.post(owner, path, REASON)).status_code, 200)

    async def test_suspension_audit_failure_keeps_membership_and_session(self):
        owner = await self.signed("demo-owner")
        employee = await self.signed()
        path = access_path(STORE, self.subject()["id"])
        self.assertEqual((await self.post(owner, path + "/primary", REASON)).status_code, 200)
        with patch("app.work_ledger.audit", side_effect=RuntimeError("Synthetic audit failure")):
            self.assertEqual((await self.post(owner, path, membership_change(False))).status_code, 500)
        self.assertEqual((await employee.get("/api/auth/session")).status_code, 200)
        self.assertEqual((await employee.get(f"/api/work/stores/{STORE}/options")).status_code, 200)
        self.assertEqual(self.read("SELECT operation FROM record_audit_logs"), [{"operation":"confirm_primary_store"}])

    async def test_database_rejects_duplicate_open_primary_and_protects_history_fields(self):
        alternate = self.alternative()
        owner = await self.signed("demo-owner")
        path = access_path(STORE, self.subject()["id"]) + "/primary"
        self.assertEqual((await self.post(owner, path, REASON)).status_code, 200)
        for start, end, substitute, code in (
            (600, None, None, 1062),
            (-600, -600, None, 3819),
            (-900, -600, STORE, 1452),
        ):
            with self.subTest(code=code), self.assertRaises(DatabaseUnavailable) as rejected:
                self.insert_fixture_segment(alternate, start, end, substitute)
            self.assertEqual(rejected.exception.__cause__.args[0], code)
        for statement, code in (("UPDATE employment_assignments SET effective_from=effective_from", 1143),
                                ("DELETE FROM employment_assignments", 1142)):
            with self.subTest(statement=statement), self.assertRaises(DatabaseUnavailable) as denied:
                with synthetic_test_transaction(self.settings) as db:
                    db.execute(statement)
            self.assertEqual(denied.exception.__cause__.args[0], code)
        self.assertEqual(self.read("SELECT store_id,effective_to FROM employment_assignments"),
                         [{"store_id": STORE, "effective_to": None}])
