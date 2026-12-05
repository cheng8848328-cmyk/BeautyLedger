"""Individual MySQL-backed accounts, sessions, and live authorization."""

from dataclasses import dataclass
from hashlib import scrypt, sha256
import re
import secrets
from threading import BoundedSemaphore
from time import time
from typing import Annotated

from fastapi import Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, StringConstraints

from .work_db import MODE, work_transaction


COOKIE = "__Host-bl1-work"
WINDOW = 300
HASH_SLOTS = BoundedSemaphore(4)
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
WORK_ROLES = ("owner", "manager", "employee")
# A legacy confirmation takes effect now for access while its original start stays unknown.
CURRENT_PRIMARY_ASSIGNMENT = """a.effective_to IS NULL AND a.confirmed_at<=UTC_TIMESTAMP(6)
    AND (a.start_basis='LEGACY_UNKNOWN' OR a.effective_from<=UTC_TIMESTAMP(6))"""
HAS_ASSIGNMENT_HISTORY = """EXISTS (SELECT 1 FROM employment_assignments history
    WHERE history.employee_id=u.employee_id)"""
EMPLOYEE_PRIMARY_SCOPE = f"""(EXISTS (SELECT 1 FROM employment_assignments a
        WHERE a.employee_id=u.employee_id AND a.membership_id=m.id AND {CURRENT_PRIMARY_ASSIGNMENT})
    OR (NOT {HAS_ASSIGNMENT_HISTORY}
        AND (SELECT COUNT(*) FROM store_memberships legacy WHERE legacy.user_id=u.id)=1))"""


class WorkLogin(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9._-]{2,47}$")]
    password: Annotated[str, StringConstraints(min_length=1, max_length=128)]


@dataclass(frozen=True)
class Actor:
    id: int
    username: str
    role: str
    employee_id: str | None


def digest_password(password, salt):
    with HASH_SLOTS:
        return scrypt(password.encode("utf-8"), salt=salt, n=2**15, r=8, p=3, maxmem=64 * 1024 * 1024, dklen=32)


def token_hash(token):
    return sha256(token.encode("ascii")).digest() if token and TOKEN.fullmatch(token) else None


def resolve(cursor, request):
    token = token_hash(request.cookies.get(COOKIE))
    if token is None:
        raise HTTPException(401)
    # The first lookup is only an identity hint. Acquire the account lock before
    # validating the session, in the same order as issuance and revocation.
    cursor.execute("SELECT user_id FROM staff_sessions WHERE token_hash=%s", (token,))
    candidate = cursor.fetchone()
    if candidate is None:
        raise HTTPException(401)
    cursor.execute("""SELECT id,username,role,employee_id FROM users
        WHERE id=%s AND enabled=1 FOR SHARE""", (candidate["user_id"],))
    row = cursor.fetchone()
    if row is None or row["role"] not in WORK_ROLES:
        raise HTTPException(401)
    cursor.execute("""SELECT 1 FROM staff_sessions
        WHERE token_hash=%s AND user_id=%s AND expires_at>%s FOR SHARE""",
        (token, row["id"], int(time())))
    if cursor.fetchone() is None:
        raise HTTPException(401)
    return Actor(**row)


def revoke_all_sessions(cursor, user_id):
    """Remove sessions while the caller holds the target account's write lock."""
    cursor.execute("DELETE FROM staff_sessions WHERE user_id=%s", (user_id,))
    return cursor.rowcount


def memberships(cursor, actor, *, lock=False):
    employee_scope = " AND " + EMPLOYEE_PRIMARY_SCOPE if actor.role == "employee" else ""
    cursor.execute("""SELECT m.id AS membership_id,s.id,s.name FROM store_memberships m
        JOIN stores s ON s.id=m.store_id JOIN users u ON u.id=m.user_id
        WHERE m.user_id=%s AND m.active=1""" + employee_scope + " ORDER BY s.id,m.id"
        + (" FOR SHARE" if lock else ""), (actor.id,))
    return cursor.fetchall()


def require_store(cursor, actor, store, *, lock=False):
    for row in memberships(cursor, actor, lock=lock):
        if row["id"] == store:
            return row
    raise HTTPException(404)


def staff_at(cursor, store, *, lock=False):
    cursor.execute("""SELECT e.id,e.name FROM employees e JOIN users u ON u.employee_id=e.id AND u.enabled=1
        JOIN store_memberships m ON m.user_id=u.id AND m.active=1 WHERE m.store_id=%s AND """
        + EMPLOYEE_PRIMARY_SCOPE + " ORDER BY e.name,e.id" + (" FOR SHARE" if lock else ""), (store,))
    return cursor.fetchall()


def profile(actor):
    return {"mode": MODE, "username": actor.username, "role": actor.role, "management": actor.role == "owner"}


def require_origin(request: Request):
    if request.headers.getlist("origin") != [request.app.state.work_origin]:
        raise HTTPException(403, "ORIGIN_MISMATCH")


def reserve_login(settings, username, source):
    now = int(time())
    account_key = sha256(f"account:{username}".encode()).digest()
    limits = sorted([(account_key, 5), (sha256(f"source:{source}".encode()).digest(), 50)])
    allowed = True
    with work_transaction(settings) as cursor:
        for key, limit in limits:
            cursor.execute("""INSERT INTO login_limits VALUES (%s,%s,1) ON DUPLICATE KEY UPDATE
                attempts=IF(started_at<=%s,1,LEAST(attempts+1,%s)),started_at=IF(started_at<=%s,%s,started_at)""",
                (key, now, now - WINDOW, limit + 1, now - WINDOW, now))
            cursor.execute("SELECT attempts FROM login_limits WHERE attempt_key=%s", (key,))
            if cursor.fetchone()["attempts"] > limit:
                allowed = False
    if not allowed:
        raise HTTPException(429, headers={"Retry-After": str(WINDOW)})
    return account_key


def register_work_auth(app, settings):
    app.state.work_origin = settings.origin

    @app.post("/api/auth/login", dependencies=[Depends(require_origin)])
    def login(body: WorkLogin, request: Request, response: Response):
        limit_key = reserve_login(settings, body.username, request.client.host if request.client else "loopback")
        with work_transaction(settings) as cursor:
            cursor.execute("SELECT id,password_salt,password_hash,enabled FROM users WHERE username=%s", (body.username,))
            candidate = cursor.fetchone()
        try:
            supplied = digest_password(body.password, candidate["password_salt"] if candidate else bytes(16))
        except UnicodeEncodeError:
            raise HTTPException(401, "INVALID_CREDENTIALS") from None
        matches = secrets.compare_digest(supplied, candidate["password_hash"] if candidate else bytes(32))
        if not matches or not candidate or not candidate["enabled"]:
            raise HTTPException(401, "INVALID_CREDENTIALS")
        token = secrets.token_urlsafe(32)
        with work_transaction(settings) as cursor:
            cursor.execute("""SELECT id,username,role,employee_id FROM users WHERE id=%s AND enabled=1
                AND password_hash=%s FOR SHARE""", (candidate["id"], supplied))
            row = cursor.fetchone()
            if not row or row["role"] not in WORK_ROLES:
                raise HTTPException(401, "INVALID_CREDENTIALS")
            old = token_hash(request.cookies.get(COOKIE))
            if old:
                cursor.execute("DELETE FROM staff_sessions WHERE token_hash=%s", (old,))
            cursor.execute("INSERT INTO staff_sessions VALUES (%s,%s,%s)",
                           (token_hash(token), row["id"], int(time()) + settings.session_seconds))
            cursor.execute("DELETE FROM login_limits WHERE attempt_key=%s", (limit_key,))
        response.set_cookie(COOKIE, token, max_age=settings.session_seconds, secure=True,
                            httponly=True, samesite="strict", path="/")
        return profile(Actor(**row))

    @app.get("/api/auth/session")
    def session(request: Request):
        with work_transaction(settings) as cursor:
            return profile(resolve(cursor, request))

    @app.post("/api/auth/logout", dependencies=[Depends(require_origin)], status_code=204)
    def logout(request: Request):
        token = token_hash(request.cookies.get(COOKIE))
        if token:
            with work_transaction(settings) as cursor:
                cursor.execute("DELETE FROM staff_sessions WHERE token_hash=%s", (token,))
        response = Response(status_code=204)
        response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="strict", path="/")
        return response

    @app.get("/api/stores")
    def stores(request: Request):
        with work_transaction(settings) as cursor:
            actor = resolve(cursor, request)
            stores = [{"id": row["id"], "name": row["name"]} for row in memberships(cursor, actor)]
            return {"mode": MODE, "management": actor.role == "owner", "stores": stores}

    @app.get("/api/stores/{store}/employees")
    def employees(store: str, request: Request):
        with work_transaction(settings) as cursor:
            actor = resolve(cursor, request)
            require_store(cursor, actor, store)
            people = staff_at(cursor, store)
            if actor.role == "employee":
                people = [person for person in people if person["id"] == actor.employee_id]
            return {"mode": MODE, "employees": people}
