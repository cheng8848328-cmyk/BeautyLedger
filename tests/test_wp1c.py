import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from app.work_auth import Actor
from app.work_ledger import (
    ApprovedHistorySummary, Draft, EditDraft, EmployeeHistorySummary, SubmitDraft, TransferEmployment,
    transfer_employment, write_record,
)


class TransferContractTests(unittest.TestCase):
    def test_record_write_contract_requires_an_unambiguous_assignment(self):
        draft = {"business_date": "2026-12-01", "service_id": "care-60", "amount_cents": 6000}
        for model, fields in ((Draft, draft), (EditDraft, {**draft, "revision": 1}),
                              (SubmitDraft, {"revision": 1})):
            body = {"request_key": "a" * 32, **fields}
            legacy = model.model_validate(body)
            with self.subTest(model=model), patch("app.work_ledger.work_transaction") as transaction:
                with self.assertRaises(HTTPException) as denied:
                    write_record(None, Mock(), "joo-chiat", legacy, "create_draft")
                self.assertEqual((denied.exception.status_code, denied.exception.detail),
                                 (428, "RECORD_ASSIGNMENT_REQUIRED"))
                transaction.assert_not_called()
            for invalid in (0, True, 1.5, "01", "18446744073709551616"):
                with self.subTest(model=model, invalid=invalid), self.assertRaises(ValidationError):
                    model.model_validate({**body, "expected_assignment_id": invalid})
            left = model.model_validate({**body, "expected_assignment_id": "9007199254740993"})
            right = model.model_validate({**body, "expected_assignment_id": 9007199254740993})
            self.assertEqual(left.model_dump(), right.model_dump())

    def test_transfer_request_only_accepts_the_approved_fields(self):
        body = {"request_key": "a" * 32, "expected_assignment_id": "18446744073709551615",
                "target_store_id": "jalan-sultan", "reason": "Synthetic review"}
        self.assertEqual(TransferEmployment.model_validate(body).expected_assignment_id, 2**64 - 1)
        for added, value in (("effective_at", "2026-10-01T00:00:00Z"),
                             ("employee_id", "jc-02"), ("approved_by", 2), ("membership_active", True)):
            with self.subTest(added=added), self.assertRaises(ValidationError):
                TransferEmployment.model_validate({**body, added: value})
        for reference in (True, 0, "1.0", "18446744073709551616"):
            with self.subTest(reference=reference), self.assertRaises(ValidationError):
                TransferEmployment.model_validate({**body, "expected_assignment_id": reference})

    def test_approved_history_summary_allows_only_aggregate_fields(self):
        approved = {"store_id": "joo-chiat", "period_start": "2026-11-01", "period_end": "2026-11-30",
                    "approved_performance_cents": 6000, "approved_commission_cents": 1800}
        self.assertEqual(set(ApprovedHistorySummary.model_validate(approved).model_dump()), set(approved))
        for field in ("employee_id", "customer", "record_id", "pending_cents", "payment_channel", "note"):
            with self.subTest(field=field), self.assertRaises(ValidationError):
                ApprovedHistorySummary.model_validate({**approved, field: "Synthetic value"})
        self.assertEqual(EmployeeHistorySummary().model_dump(mode="json"),
                         {"availability": "pending_approved_sources", "summaries": []})

    def test_preexisting_receipt_returns_its_original_fields_without_employee_checks(self):
        actor = Actor(1, "demo-owner", "owner", None)
        cursor = Mock()
        command = TransferEmployment(request_key="a" * 32, expected_assignment_id=10,
                                     target_store_id="jalan-sultan", reason="Synthetic review")
        older_receipt = '{"mode":"WORK_LEDGER","source_store_id":"joo-chiat","target_store_id":"jalan-sultan",' \
                        '"effective_at":"2026-12-01T01:00:00+00:00"}'
        with patch("app.work_ledger.memberships", return_value=[{"id": "joo-chiat"}, {"id": "jalan-sultan"}]), \
             patch("app.work_ledger.reserve_command", return_value=older_receipt) as reserve, \
             patch("app.work_ledger.lock_managed_membership") as employee_lookup:
            result = transfer_employment(cursor, actor, "joo-chiat", 2, command, "b" * 32)
        self.assertEqual(result, {"mode": "WORK_LEDGER", "source_store_id": "joo-chiat",
                                  "target_store_id": "jalan-sultan", "effective_at": "2026-12-01T01:00:00+00:00"})
        reserve.assert_called_once_with(cursor, actor, command.request_key, [
            "employment_transfer", "joo-chiat", 2, command.model_dump(exclude={"request_key"})])
        employee_lookup.assert_not_called()

    def test_store_authorization_precedes_any_receipt_access(self):
        actor = Actor(1, "demo-owner", "owner", None)
        command = TransferEmployment(request_key="a" * 32, expected_assignment_id=10,
                                     target_store_id="jalan-sultan", reason="Synthetic review")
        for store in ("joo-chiat", "jalan-sultan"):
            with self.subTest(owned_store=store), patch("app.work_ledger.memberships", return_value=[{"id": store}]), \
                 patch("app.work_ledger.reserve_command") as reserve:
                with self.assertRaises(HTTPException) as denied:
                    transfer_employment(Mock(), actor, "joo-chiat", 2, command, "b" * 32)
                self.assertEqual(denied.exception.status_code, 404)
                reserve.assert_not_called()
