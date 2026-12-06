"""Persisted attempt limits and one-time authorizations for administrator binding."""

from hashlib import sha256
from secrets import token_urlsafe

from fastapi import HTTPException

from . import work_mfa_crypto as crypto
from .work_auth import take_attempt, token_hash


MAX_ATTEMPTS = 5
COOLDOWNS = {5: 60, 10: 300, 15: 900}
LOCK_AT = 20
AUTHORIZATION_SECONDS = 600


def audit_mfa(cursor, request_id, actor, target, event, reason):
    cursor.execute("""INSERT INTO mfa_audit_logs(actor_id,target_id,operation,reason,request_id)
        VALUES (%s,%s,%s,%s,%s)""", (actor, target, event, reason, request_id))


def credential(cursor, user):
    cursor.execute("""SELECT generation,secret_box,key_id,last_step,revoked_at
        FROM mfa_credentials WHERE user_id=%s FOR SHARE""", (user,))
    return cursor.fetchone()


def otp_state(cursor, user):
    cursor.execute("""INSERT INTO mfa_attempt_state(user_id) VALUES (%s)
        ON DUPLICATE KEY UPDATE consecutive_failures=consecutive_failures""", (user,))
    cursor.execute("""SELECT consecutive_failures,cooldown_until,authenticator_locked
        FROM mfa_attempt_state WHERE user_id=%s FOR UPDATE""", (user,))
    return cursor.fetchone()


def otp_blocked(state, now):
    return state["authenticator_locked"] or state["cooldown_until"] > now


def charge_otp_attempt(cursor, user, state, now):
    failures = state["consecutive_failures"] + 1
    delay = COOLDOWNS.get(failures, 0)
    locked = failures >= LOCK_AT
    cursor.execute("""UPDATE mfa_attempt_state
        SET consecutive_failures=%s,cooldown_until=%s,last_failure_at=%s,authenticator_locked=%s WHERE user_id=%s""",
        (failures, now + delay, now, locked, user))
    if locked:
        return "mfa_authenticator_locked", "too_many_attempts"
    if delay:
        return "mfa_account_cooldown", f"failed_attempt_{failures}"
    return None


def separate_limit(cursor, user, action):
    key = sha256(f"mfa:{action}:{user}".encode("ascii")).digest()
    return take_attempt(cursor, key, crypto.now_seconds(), MAX_ATTEMPTS)


def clear_attempts(cursor, user):
    cursor.execute("DELETE FROM mfa_attempt_state WHERE user_id=%s", (user,))
    keys = [sha256(f"mfa:{action}:{user}".encode("ascii")).digest() for action in ("recovery", "setup")]
    cursor.execute("DELETE FROM login_limits WHERE attempt_key IN (%s,%s)", keys)


def binding_purpose(previous):
    if previous is None:
        return "initial_bind"
    if previous["revoked_at"] is not None:
        return "reset_bind"
    return None


def enrollment_digest(role, code):
    digest = token_hash(code)
    return sha256(b"beautyledger/mfa-enrollment/" + role.encode("ascii") + b"/" + digest).digest() if digest else None


def authorize_enrollment(cursor, user, role, purpose, *, submitted_code=None, authorization_id=None):
    selector, value = ("id", authorization_id) if authorization_id is not None else (
        "token_digest", enrollment_digest(role, submitted_code))
    if purpose is None or value is None:
        return None
    cursor.execute(f"""SELECT id,expires_at FROM mfa_enrollment_authorizations
        WHERE {selector}=%s AND target_user_id=%s AND purpose=%s AND expires_at>%s
          AND consumed_at IS NULL AND revoked_at IS NULL FOR UPDATE""",
        (value, user, purpose, crypto.now_seconds()))
    return cursor.fetchone()


def revoke_authorizations(cursor, user):
    cursor.execute("""UPDATE mfa_enrollment_authorizations SET revoked_at=UTC_TIMESTAMP(6)
        WHERE target_user_id=%s AND consumed_at IS NULL AND revoked_at IS NULL""", (user,))


def issue_enrollment(cursor, user, role, request_id, *, issuer=None):
    # The caller owns the target account write lock.
    purpose = binding_purpose(credential(cursor, user))
    if purpose is None:
        raise HTTPException(409)
    if purpose == "initial_bind":
        cursor.execute("""SELECT id FROM mfa_enrollment_authorizations
            WHERE target_user_id=%s AND consumed_at IS NOT NULL LIMIT 1 FOR SHARE""", (user,))
        if cursor.fetchone():
            # A missing formerly enrolled credential requires a deliberate reset.
            raise HTTPException(409)
    revoke_authorizations(cursor, user)
    cursor.execute("DELETE FROM mfa_challenges WHERE user_id=%s AND purpose='enroll'", (user,))
    source = "bootstrap" if issuer is None else "owner"
    now = crypto.now_seconds()
    token = token_urlsafe(32)
    cursor.execute("""INSERT INTO mfa_enrollment_authorizations(target_user_id,purpose,token_digest,
        issuance_source,issued_by,issued_at,expires_at,request_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (user, purpose, enrollment_digest(role, token), source, issuer, now, now + AUTHORIZATION_SECONDS, request_id))
    actor = user if issuer is None else issuer
    audit_mfa(cursor, request_id, actor, user, "mfa_enrollment_authorized", f"{source}_{purpose}")
    return token


def lock_bootstrap(cursor):
    cursor.execute("SELECT closed_at FROM mfa_bootstrap WHERE id=1 FOR UPDATE")
    return cursor.fetchone()


def issue_owner_bootstrap(cursor, username, request_id):
    cursor.execute("SELECT id FROM users WHERE username=%s AND role='owner' AND enabled=1 FOR UPDATE", (username,))
    target = cursor.fetchone()
    if not target:
        raise HTTPException(404)
    cursor.execute("INSERT INTO mfa_bootstrap(id) VALUES (1) ON DUPLICATE KEY UPDATE id=id")
    if lock_bootstrap(cursor)["closed_at"] is not None:
        raise HTTPException(409)
    cursor.execute("""SELECT c.user_id FROM mfa_credentials c JOIN users u ON u.id=c.user_id
        WHERE u.role='owner' LIMIT 1""")
    if cursor.fetchone():
        raise HTTPException(409)
    cursor.execute("""SELECT id FROM mfa_enrollment_authorizations
        WHERE issuance_source='bootstrap' AND expires_at>%s AND consumed_at IS NULL AND revoked_at IS NULL
        LIMIT 1 FOR UPDATE""", (crypto.now_seconds(),))
    if cursor.fetchone():
        raise HTTPException(409)
    return issue_enrollment(cursor, target["id"], "owner", request_id)
