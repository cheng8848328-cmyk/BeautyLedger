"""Authenticator-compatible codes and authenticated protection of their secrets."""

from base64 import b32encode
from hashlib import sha256
import hmac
import os
import re
from secrets import token_bytes
from time import time
from urllib.parse import quote, urlencode

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .work_db import DatabaseUnavailable


PERIOD = 30
RECOVERY_COUNT = 8
OTP = re.compile(r"[0-9]{6}")
RECOVERY = re.compile(r"[A-Z2-7]{26}")


def now_seconds():
    return int(time())


def totp(secret, step):
    digest = hmac.digest(secret, step.to_bytes(8, "big"), "sha1")
    offset = digest[-1] & 15
    value = int.from_bytes(digest[offset:offset + 4], "big") & 0x7fffffff
    return f"{value % 1_000_000:06d}"


def matching_step(secret, code, now, last_step=-1):
    if not OTP.fullmatch(code):
        return None
    center = now // PERIOD
    matches = [step for step in range(max(0, center - 1), center + 2)
               if hmac.compare_digest(totp(secret, step), code)]
    # A colliding code cannot be accepted under a second step in this window.
    if not matches or min(matches) <= last_step:
        return None
    return max(matches)


def setup_details(secret, username):
    key = b32encode(secret).decode("ascii")
    issuer = "BeautyLedger"
    label = quote(f"{issuer}:{username}", safe=":")
    query = urlencode({"secret": key, "issuer": issuer, "algorithm": "SHA1", "digits": 6, "period": PERIOD})
    return {"setup_key": key, "setup_uri": f"otpauth://totp/{label}?{query}"}


def recovery_codes():
    values = [b32encode(token_bytes(16)).decode("ascii").rstrip("=") for _ in range(RECOVERY_COUNT)]
    return ["-".join(value[index:index + 5] for index in range(0, len(value), 5)) for value in values]


def recovery_hash(code):
    plain = code.replace("-", "").upper()
    if RECOVERY.fullmatch(plain):
        return sha256(plain.encode("ascii")).digest()
    return None


class MfaKey:
    def __init__(self, identifier, key):
        self.identifier = identifier
        self._cipher = AESGCM(key)

    @classmethod
    def from_environ(cls):
        identifier = os.environ.get("BL1_MFA_KEY_ID", "")
        material = os.environ.get("BL1_MFA_KEY", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", identifier) or not re.fullmatch(r"[A-Fa-f0-9]{64}", material):
            raise ValueError("Work MFA requires explicit BL1_MFA_KEY_ID and a 256-bit hex BL1_MFA_KEY.")
        return cls(identifier, bytes.fromhex(material))

    def _aad(self, user, generation):
        return f"beautyledger/mfa/{self.identifier}/{user}/".encode("ascii") + generation

    def seal(self, user, generation, secret):
        nonce = token_bytes(12)
        return nonce + self._cipher.encrypt(nonce, secret, self._aad(user, generation))

    def open(self, identifier, user, generation, sealed):
        if identifier != self.identifier or len(sealed) != 48:
            raise DatabaseUnavailable("MFA credential is unavailable.")
        try:
            return self._cipher.decrypt(sealed[:12], sealed[12:], self._aad(user, generation))
        except InvalidTag:
            raise DatabaseUnavailable("MFA credential is unavailable.") from None
