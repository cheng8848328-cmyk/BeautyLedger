"""Synthetic accounts and temporary grants used only to exercise the API."""

from dataclasses import dataclass
import hashlib
import secrets
from threading import Lock
from time import monotonic

COOKIE_NAME = "beautyledger_test_session"


@dataclass(frozen=True)
class TestAccount:
    username: str
    role: str
    grants: dict[str, frozenset[str] | None]
    management: bool = False

    def allows(self, store_id: str, employee_id: str | None = None) -> bool:
        if store_id not in self.grants:
            return False
        employees = self.grants[store_id]
        return employee_id is None or employees is None or employee_id in employees


# TEST_ONLY. These scopes demonstrate allowed and denied requests.
TEST_ACCOUNTS = {
    "employee": TestAccount("employee", "employee", {"joo-chiat": frozenset({"jc-01"})}),
    "manager": TestAccount("manager", "manager", {"joo-chiat": None}),
    "owner": TestAccount(
        "owner", "owner", {"joo-chiat": None, "jalan-sultan": None, "crawford-lane": None},
        management=True,
    ),
}


class TestSessions:
    def __init__(self, password: str, duration: int) -> None:
        self.duration = duration
        self._salt = secrets.token_bytes(16)
        self._password_digest = self._digest(password)
        self._sessions: dict[str, tuple[TestAccount, float]] = {}
        self._lock = Lock()

    def _digest(self, password: str) -> bytes:
        return hashlib.scrypt(password.encode("utf-8"), salt=self._salt, n=2**14, r=8, p=1)

    def authenticate(self, username: str, password: str) -> TestAccount | None:
        matches = secrets.compare_digest(self._digest(password), self._password_digest)
        return TEST_ACCOUNTS.get(username) if matches else None

    def create(self, account: TestAccount, previous: str | None) -> str:
        token = secrets.token_urlsafe(32)
        now = monotonic()
        with self._lock:
            self._sessions = {
                key: session for key, session in self._sessions.items()
                if session[1] > now and key != previous
            }
            self._sessions[token] = (account, now + self.duration)
        return token

    def resolve(self, token: str | None) -> TestAccount | None:
        if token is None:
            return None
        with self._lock:
            session = self._sessions.get(token)
            if session is None:
                return None
            account, expires_at = session
            if monotonic() >= expires_at:
                del self._sessions[token]
                return None
            return account

    def revoke(self, token: str | None) -> None:
        if token is not None:
            with self._lock:
                self._sessions.pop(token, None)
