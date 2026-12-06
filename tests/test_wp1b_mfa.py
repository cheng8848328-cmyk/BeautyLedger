"""Independent vectors and configuration tests for administrator authentication."""

import os
from pathlib import Path
from secrets import token_bytes, token_hex
import unittest
from unittest.mock import patch

from app.main import create_app
from app.work_db import DatabaseUnavailable, WorkSettings
from app.work_mfa_crypto import MfaKey, matching_step, recovery_codes, recovery_hash, totp


class TotpTests(unittest.TestCase):
    # Public RFC 6238 Appendix B synthetic test vector.
    secret = b"12345678901234567890"

    def test_rfc_6238_sha1_vectors_at_six_digits(self):
        for stamp, expected in ((59, "287082"), (1111111109, "081804"),
                                (1111111111, "050471"), (1234567890, "005924"),
                                (2000000000, "279037"), (20000000000, "353130")):
            with self.subTest(stamp=stamp):
                self.assertEqual(totp(self.secret, stamp // 30), expected)

    def test_fixed_window_and_server_boundary(self):
        for step in (29, 30, 31):
            self.assertEqual(matching_step(self.secret, totp(self.secret, step), 900), step)
        for step in (28, 32):
            self.assertIsNone(matching_step(self.secret, totp(self.secret, step), 900))
        code = totp(self.secret, 28)
        self.assertEqual(matching_step(self.secret, code, 899), 28)
        self.assertIsNone(matching_step(self.secret, code, 900))

    def test_same_and_earlier_steps_and_malformed_codes_are_refused(self):
        for step in (29, 30):
            self.assertIsNone(matching_step(self.secret, totp(self.secret, step), 900, last_step=30))
        self.assertEqual(matching_step(self.secret, totp(self.secret, 31), 900, last_step=30), 31)
        for invalid in ("12345", "１２３４５６", "1234567", "abcdef"):
            self.assertIsNone(matching_step(self.secret, invalid, 900))

    def test_recovery_codes_are_distinct_and_normalize_without_losing_entropy(self):
        codes = recovery_codes()
        hashes = {recovery_hash(code) for code in codes}
        self.assertEqual(len(codes), 8)
        self.assertEqual(len(hashes), 8)
        for code in codes:
            self.assertEqual(len(code.replace("-", "")), 26)
            self.assertTrue(recovery_hash(code) == recovery_hash(code.replace("-", "").lower()))


class EncryptionTests(unittest.TestCase):
    def test_ciphertext_uses_fresh_nonce_and_authenticates_key_id_user_and_generation(self):
        key = MfaKey("synthetic", token_bytes(32))
        generation, secret = token_bytes(16), token_bytes(20)
        ciphertext = key.seal(1, generation, secret)
        self.assertFalse(secret in ciphertext)
        self.assertFalse(ciphertext == key.seal(1, generation, secret))
        self.assertTrue(key.open("synthetic", 1, generation, ciphertext) == secret)
        for identifier, user, version, sealed in (
            ("other", 1, generation, ciphertext), ("synthetic", 2, generation, ciphertext),
            ("synthetic", 1, token_bytes(16), ciphertext),
            ("synthetic", 1, generation, ciphertext[:-1] + bytes([ciphertext[-1] ^ 1])),
        ):
            with self.assertRaisesRegex(DatabaseUnavailable, "unavailable"):
                key.open(identifier, user, version, sealed)

    def test_missing_or_invalid_key_fails_application_startup(self):
        settings = WorkSettings("work-development", "beautyledger_dev", 5001, "bl1_dev_runtime",
                                token_hex(16), Path(__file__), token_hex(16), "https://127.0.0.1:5005")
        for env in ({}, {"BL1_MFA_KEY_ID": "test", "BL1_MFA_KEY": "invalid"}):
            with patch.dict(os.environ, env, clear=True), self.assertRaisesRegex(ValueError, "BL1_MFA_KEY"):
                create_app(settings)
