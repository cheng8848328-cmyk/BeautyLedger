"""Real synthetic MySQL regressions for WP1a's placement and start evidence."""

from app.work_db import DatabaseUnavailable, synthetic_test_transaction
from test_work_ledger import BASE, DAY, OTHER, STORE
from test_wp1a_mysql import AssignmentFixture, REASON, access_path, membership_change


async def store_ids(client):
    response = await client.get("/api/stores")
    response.raise_for_status()
    return [item["id"] for item in response.json()["stores"]]


class PrimaryResolutionTests(AssignmentFixture):
    async def confirm_current_with_alternative(self, *, alternative_active):
        alternative = self.alternative(active=alternative_active)
        owner = await self.signed("demo-owner")
        path = access_path(STORE, self.subject()["id"])
        response = await self.post(owner, path + "/primary", REASON)
        self.assertEqual(response.status_code, 200, response.text)
        return owner, path, alternative

    async def assert_confirmation_required(self, owner, path, active):
        response = await self.post(owner, path, membership_change(active))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "PRIMARY_STORE_CONFIRMATION_REQUIRED")

    async def test_two_active_legacy_rows_stay_denied_after_a_suspension_attempt(self):
        other = self.alternative(active=True)
        owner = await self.signed("demo-owner")
        employee = await self.signed()
        membership = self.subject()
        self.assertEqual(await store_ids(employee), [])
        await self.assert_confirmation_required(owner, access_path(STORE, membership["id"]), False)
        self.assertEqual(self.read("SELECT active FROM store_memberships WHERE user_id=%s ORDER BY id",
                                  (membership["user_id"],)), [{"active": 1}, {"active": 1}])
        self.assertEqual(await store_ids(employee), [])
        self.assertFalse(self.read("SELECT id FROM record_audit_logs"))

        # Also verify the read guard after an out-of-band state change in the disposable fixture.
        with synthetic_test_transaction(self.operator) as db:
            db.execute("UPDATE store_memberships SET active=0 WHERE id=%s", (membership["id"],))
        self.assertEqual(await store_ids(employee), [])
        self.assertEqual((await employee.get(f"/api/work/stores/{OTHER}/records", params={"day": DAY})).status_code, 404)
        self.assertEqual(self.read("SELECT active FROM store_memberships WHERE id=%s", (other,)), [{"active": 1}])

    async def test_one_active_plus_one_disabled_legacy_row_needs_explicit_confirmation(self):
        other = self.alternative()
        owner = await self.signed("demo-owner")
        employee = await self.signed()
        original = self.subject()["id"]
        self.assertEqual(await store_ids(employee), [])
        self.assertEqual((await self.post(employee, BASE, self.row())).status_code, 404)
        await self.assert_confirmation_required(owner, access_path(STORE, original), False)
        await self.assert_confirmation_required(owner, access_path(OTHER, other), True)
        await self.assert_confirmation_required(owner, access_path(STORE, original), True)
        self.assertEqual(await store_ids(employee), [])
        self.assertFalse(self.read("SELECT membership_id FROM employment_assignments"))
        self.assertFalse(self.read("SELECT id FROM record_audit_logs"))

    async def test_confirmed_suspension_does_not_use_an_active_alternative(self):
        owner, primary, alternate = await self.confirm_current_with_alternative(alternative_active=True)
        employee = await self.signed()
        self.assertEqual(await store_ids(employee), [STORE])
        self.assertEqual((await self.post(owner, primary, membership_change(False))).status_code, 200)
        self.assertEqual((await employee.get("/api/auth/session")).status_code, 401)
        signed_after = await self.signed()
        self.assertEqual(await store_ids(signed_after), [])
        self.assertEqual((await signed_after.get(f"/api/work/stores/{OTHER}/options")).status_code, 404)
        self.assertEqual(self.read("SELECT active FROM store_memberships WHERE id=%s", (alternate,)), [{"active": 1}])
        self.assertEqual(self.read("SELECT store_id FROM employment_assignments"), [{"store_id": STORE}])

    async def test_restore_current_assignment_with_another_active_membership(self):
        owner, primary, alternate = await self.confirm_current_with_alternative(alternative_active=True)
        self.assertEqual((await self.post(owner, primary, membership_change(False))).status_code, 200)
        suspended_session = await self.signed()
        self.assertEqual(await store_ids(suspended_session), [])
        self.assertEqual((await self.post(owner, primary, membership_change(True))).status_code, 200)
        self.assertEqual((await suspended_session.get("/api/auth/session")).status_code, 401)
        restored = await self.signed()
        self.assertEqual(await store_ids(restored), [STORE])
        self.assertEqual((await restored.get(f"/api/work/stores/{OTHER}/options")).status_code, 404)
        self.assertEqual(self.read("SELECT active FROM store_memberships WHERE id=%s", (alternate,)), [{"active": 1}])

    async def test_restore_nonassignment_membership_is_rejected(self):
        owner, primary, alternate = await self.confirm_current_with_alternative(alternative_active=False)
        nonprimary = access_path(OTHER, alternate)
        self.assertEqual((await self.post(owner, nonprimary, membership_change(True))).status_code, 409)
        self.assertEqual((await self.post(owner, primary, membership_change(False))).status_code, 200)
        self.assertEqual((await self.post(owner, nonprimary, membership_change(True))).status_code, 409)
        self.assertEqual((await self.post(owner, nonprimary + "/primary", REASON)).status_code, 409)
        self.assertEqual(self.read("SELECT active FROM store_memberships WHERE id=%s", (alternate,)), [{"active": 0}])
        self.assertEqual(await store_ids(await self.signed()), [])
        self.assertEqual(self.read("SELECT store_id FROM employment_assignments"), [{"store_id": STORE}])

    async def test_owner_confirmation_selects_the_named_membership_as_primary(self):
        alternate = self.alternative(active=True)
        owner = await self.signed("demo-owner")
        employee = await self.signed()
        self.assertEqual(await store_ids(employee), [])
        selected = access_path(OTHER, alternate)
        original = self.subject()["id"]
        self.assertEqual((await self.post(owner, selected + "/primary", REASON)).status_code, 200)
        self.assertEqual((await employee.get("/api/auth/session")).status_code, 401)
        fresh = await self.signed()
        self.assertEqual(await store_ids(fresh), [OTHER])
        self.assertEqual((await fresh.get(BASE, params={"day": DAY})).status_code, 404)
        self.assertEqual((await fresh.get(f"/api/work/stores/{OTHER}/options")).status_code, 200)
        self.assertEqual((await self.post(owner, access_path(STORE, original), membership_change(True))).status_code, 409)
        self.assertEqual(self.read("SELECT membership_id,store_id FROM employment_assignments"),
                         [{"membership_id": alternate, "store_id": OTHER}])
        self.assertEqual(self.read("SELECT active FROM store_memberships WHERE id IN (%s,%s) ORDER BY id",
                                  (original, alternate)), [{"active": 1}, {"active": 1}])

    async def test_confirming_an_inactive_membership_preserves_the_suspension(self):
        alternate = self.alternative()
        owner = await self.signed("demo-owner")
        employee = await self.signed()
        path = access_path(OTHER, alternate)
        self.assertEqual((await self.post(owner, path + "/primary", REASON)).status_code, 200)
        self.assertEqual(self.read("SELECT active FROM store_memberships WHERE id=%s", (alternate,)), [{"active": 0}])
        self.assertEqual(await store_ids(employee), [])
        self.assertEqual((await self.post(owner, path, membership_change(True))).status_code, 200)
        self.assertEqual((await employee.get("/api/auth/session")).status_code, 401)
        self.assertEqual(await store_ids(await self.signed()), [OTHER])

    async def test_legacy_single_membership_stays_compatible_without_an_assignment(self):
        owner = await self.signed("demo-owner")
        employee = await self.signed()
        path = access_path(STORE, self.subject()["id"])
        self.assertEqual(await store_ids(employee), [STORE])
        self.assertEqual((await self.post(owner, path, membership_change(False))).status_code, 200)
        self.assertEqual((await employee.get("/api/auth/session")).status_code, 401)
        self.assertEqual((await self.post(owner, path, membership_change(True))).status_code, 200)
        self.assertEqual(await store_ids(await self.signed()), [STORE])
        self.assertFalse(self.read("SELECT membership_id FROM employment_assignments"))


class AssignmentEvidenceTests(AssignmentFixture):
    async def test_open_legacy_unknown_stays_current_alongside_dated_history(self):
        old = self.alternative(active=True)
        active = self.subject()["id"]
        self.insert_fixture_segment(old, -10800, -3600, basis="EVIDENCED",
                                    evidence="synthetic-approval-history", confirmation_offset=-7200)
        self.insert_fixture_segment(active, None, basis="LEGACY_UNKNOWN")
        employee = await self.signed()
        owner = await self.signed("demo-owner")
        self.assertEqual(await store_ids(employee), [STORE])
        listing = (await owner.get(f"/api/work/stores/{STORE}/memberships")).json()["memberships"]
        current = next(row for row in listing if row["id"] == active)
        self.assertTrue(current["primary_confirmed"])
        self.assertFalse(current["can_confirm_primary"])
        path = access_path(STORE, active)
        self.assertEqual((await self.post(owner, path + "/primary", REASON)).status_code, 200)
        self.assertEqual((await self.post(owner, path, membership_change(False))).status_code, 200)
        self.assertEqual((await self.post(owner, path, membership_change(True))).status_code, 200)
        current = self.read("""SELECT confirmed_at,effective_from,start_basis FROM employment_assignments
            WHERE membership_id=%s""", (active,))[0]
        self.assertIsNotNone(current["confirmed_at"])
        self.assertIsNone(current["effective_from"])
        self.assertEqual(current["start_basis"], "LEGACY_UNKNOWN")
        self.assertEqual(await store_ids(await self.signed()), [STORE])

    def test_database_rejects_invalid_start_basis_and_nullability_combinations(self):
        identifier = self.subject()["id"]
        for basis, start, evidence, confirmation, expected in (
            ("LEGACY_UNKNOWN", -60, None, 0, 3819),
            ("EVIDENCED", None, "synthetic-approval", 0, 3819),
            ("SYSTEM_CONFIRMED", None, None, 0, 3819),
            ("unknown", None, None, 0, 3819),
            ("LEGACY_UNKNOWN", None, None, None, 1048),
        ):
            with self.subTest(basis=basis, start=start, confirmation=confirmation):
                with self.assertRaises(DatabaseUnavailable) as denied:
                    self.insert_fixture_segment(identifier, start, basis=basis, evidence=evidence,
                                                confirmation_offset=confirmation)
                self.assertEqual(denied.exception.__cause__.args[0], expected)
        self.assertFalse(self.read("SELECT membership_id FROM employment_assignments"))

    async def test_evidenced_start_requires_a_traceable_reference(self):
        identifier = self.subject()["id"]
        for reference in (None, "   "):
            with self.subTest(reference=reference), self.assertRaises(DatabaseUnavailable) as denied:
                self.insert_fixture_segment(identifier, -3600, basis="EVIDENCED", evidence=reference)
            self.assertEqual(denied.exception.__cause__.args[0], 3819)
        self.insert_fixture_segment(identifier, -3600, basis="EVIDENCED", evidence="synthetic-approval")
        row = self.read("SELECT confirmed_at,effective_from,start_basis,start_evidence_ref FROM employment_assignments")[0]
        self.assertLess(row["effective_from"], row["confirmed_at"])
        self.assertEqual((row["start_basis"], row["start_evidence_ref"]), ("EVIDENCED", "synthetic-approval"))
        self.assertEqual(await store_ids(await self.signed()), [STORE])

    async def test_unknown_start_end_must_follow_the_confirmed_current_placement(self):
        identifier = self.subject()["id"]
        with self.assertRaises(DatabaseUnavailable) as denied:
            self.insert_fixture_segment(identifier, None, -60, basis="LEGACY_UNKNOWN")
        self.assertEqual(denied.exception.__cause__.args[0], 3819)
        self.insert_fixture_segment(identifier, None, -60, basis="LEGACY_UNKNOWN", confirmation_offset=-120)
        row = self.read("SELECT confirmed_at,effective_from,effective_to FROM employment_assignments")[0]
        self.assertIsNone(row["effective_from"])
        self.assertLess(row["confirmed_at"], row["effective_to"])
        self.assertEqual(await store_ids(await self.signed()), [])

    async def test_system_confirmed_segment_keeps_distinct_confirmation_and_start(self):
        identifier = self.subject()["id"]
        self.insert_fixture_segment(identifier, 3600)
        row = self.read("SELECT confirmed_at,effective_from,start_basis FROM employment_assignments")[0]
        self.assertEqual(row["start_basis"], "SYSTEM_CONFIRMED")
        self.assertLess(row["confirmed_at"], row["effective_from"])
        self.assertEqual(await store_ids(await self.signed()), [])
