from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from uuid import uuid4

from fastapi import HTTPException
from pydantic import ValidationError

from app.work_auth import COOKIE, Actor, resolve
from app.work_ledger import ChangeAccount, ChangeMembership


class LifecycleRequestTests(unittest.TestCase):
    def test_account_command_accepts_only_a_boolean_reason_and_request_key(self):
        valid = {"enabled": False, "reason": " synthetic review ", "request_key": uuid4().hex}
        self.assertEqual(ChangeAccount(**valid).reason, "synthetic review")
        for field, value in (("enabled", 0), ("reason", " "), ("request_key", "invalid"),
                             ("role", "owner"), ("user_id", 42), ("store_id", "another-store")):
            with self.subTest(field=field), self.assertRaises(ValidationError):
                ChangeAccount(**{**valid, field: value})

    def test_membership_commands_require_a_replay_key(self):
        with self.assertRaises(ValidationError):
            ChangeMembership(active=False, reason="synthetic review")


class LiveSessionTests(unittest.TestCase):
    def setUp(self):
        self.request = SimpleNamespace(cookies={COOKIE: "a" * 43},
            app=SimpleNamespace(state=SimpleNamespace(work_mfa=SimpleNamespace(identifier="synthetic"))))
        self.account = {"id": 42, "username": "demo-review", "role": "manager", "employee_id": None}
        self.cursor = Mock()

    def test_session_identity_hint_does_not_authorize_a_deleted_session(self):
        self.cursor.fetchone.side_effect = [{"user_id": 42}, self.account, None]
        with self.assertRaises(HTTPException) as denied:
            resolve(self.cursor, self.request)
        self.assertEqual(denied.exception.status_code, 401)
        self.assertIn("FOR SHARE", self.cursor.execute.call_args_list[1].args[0])
        self.assertIn("FOR SHARE", self.cursor.execute.call_args_list[2].args[0])

    def test_session_with_no_enabled_account_or_a_role_outside_the_policy_is_rejected(self):
        for account in (None, {**self.account, "role": "unknown"}):
            with self.subTest(account=account), self.assertRaises(HTTPException) as denied:
                self.cursor.fetchone.side_effect = [{"user_id": 42}, account]
                resolve(self.cursor, self.request)
            self.assertEqual(denied.exception.status_code, 401)

    def test_resolved_actor_uses_the_current_account_role(self):
        self.cursor.fetchone.side_effect = [{"user_id": 42}, self.account, {"1": 1}]
        self.assertEqual(resolve(self.cursor, self.request), Actor(**self.account))
