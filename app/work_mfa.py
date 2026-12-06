"""Work-mode administrator enrollment, authentication and recovery."""

from dataclasses import dataclass
from hashlib import sha256
import json
import logging
from secrets import compare_digest, token_bytes, token_urlsafe
from typing import Annotated

from fastapi import Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from . import work_mfa_crypto as crypto
from .work_auth import (
    COOKIE, MFA_ROLES, Actor, account_limit, clear_cookie, issue_session, profile, require_origin,
    resolve, revoke_all_sessions, set_cookie, token_hash,
)
from .work_db import MODE, DatabaseUnavailable, work_transaction
from .work_mfa_policy import (
    MAX_ATTEMPTS, audit_mfa, authorize_enrollment, binding_purpose, charge_otp_attempt, clear_attempts,
    credential, issue_enrollment, lock_bootstrap, otp_blocked, otp_state, separate_limit,
)


PREAUTH_COOKIE = "__Host-bl1-mfa"
CHALLENGE_SECONDS = 300
THROTTLED = object()
TOTP_ALREADY_THROTTLED = object()
LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class TotpChallengeFailure:
    user_id: int
    challenge_hash: bytes
    throttled: bool


class Factor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]


class SavedCodes(BaseModel):
    model_config = ConfigDict(extra="forbid")

    saved: bool = Field(strict=True)


class OwnerBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9._-]{2,47}$")]


def audit(cursor, request, user, event, reason, *, actor=None):
    audit_mfa(cursor, request.state.request_id, user if actor is None else actor, user, event, reason)


def audit_committed_otp_failures(settings, request, events):
    if not events:
        return
    # The account and challenge locks have been released by the security commit.
    try:
        with work_transaction(settings) as cursor:
            for user, event, reason in events:
                audit(cursor, request, user, event, reason)
    except DatabaseUnavailable:
        LOGGER.warning("MFA failure audit unavailable request_id=%s", request.state.request_id)


def account_binding(user):
    return sha256(user["role"].encode("ascii") + user["password_salt"] + user["password_hash"]).digest()


def drop_challenge(cursor, request, token, reason):
    cursor.execute("SELECT user_id FROM mfa_challenges WHERE token_hash=%s FOR UPDATE", (token,))
    challenge = cursor.fetchone()
    if not challenge:
        return
    cursor.execute("SELECT challenge_hash FROM mfa_recovery_reservations WHERE challenge_hash=%s FOR SHARE", (token,))
    if cursor.fetchone():
        audit(cursor, request, challenge["user_id"], "mfa_recovery_released", reason)
    # The same transaction releases any reservation through its challenge FK.
    cursor.execute("DELETE FROM mfa_challenges WHERE token_hash=%s", (token,))


def discard_preauth(cursor, request):
    token = token_hash(request.cookies.get(PREAUTH_COOKIE))
    if token:
        drop_challenge(cursor, request, token, "cancelled")


def drop_expired(cursor, request, user):
    cursor.execute("SELECT token_hash FROM mfa_challenges WHERE user_id=%s AND expires_at<=%s FOR UPDATE",
                   (user, crypto.now_seconds()))
    for row in cursor.fetchall():
        drop_challenge(cursor, request, row["token_hash"], "expired")


def start_challenge(cursor, user, request, key, purpose, previous, *, grant=None, proof=None):
    identifier = user["id"]
    drop_expired(cursor, request, identifier)
    cursor.execute("SELECT token_hash FROM mfa_challenges WHERE user_id=%s AND purpose=%s FOR UPDATE",
                   (identifier, purpose))
    prior = cursor.fetchone()
    if prior:
        drop_challenge(cursor, request, prior["token_hash"], "superseded")
    generation = secret_box = key_id = None
    result = {"mode": MODE, "auth_step": "recover_replace" if purpose == "recover_replace" else "code"}
    if purpose in ("enroll", "replace"):
        secret = token_bytes(20)
        generation = token_bytes(16)
        secret_box = key.seal(identifier, generation, secret)
        key_id = key.identifier
        result.update(auth_step="setup", **crypto.setup_details(secret, user["username"]))
        audit(cursor, request, identifier, "mfa_enrollment_started", purpose)
    expires = crypto.now_seconds() + CHALLENGE_SECONDS
    if grant:
        expires = min(expires, grant["expires_at"])
    token = token_urlsafe(32)
    cursor.execute("""INSERT INTO mfa_challenges(token_hash,user_id,purpose,account_binding,
        expected_generation,expires_at,new_generation,secret_box,key_id,authorization_id,replacement_proof)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (token_hash(token), identifier, purpose, account_binding(user), previous["generation"] if previous else None,
         expires, generation, secret_box, key_id, grant["id"] if grant else None, proof))
    return result, token, expires


def begin_mfa(cursor, user, request, key, *, enrollment_code=None, recover=False):
    previous = credential(cursor, user["id"])
    purpose = binding_purpose(previous)
    if purpose:
        grant = authorize_enrollment(cursor, user["id"], user["role"], purpose, submitted_code=enrollment_code)
        if grant is None:
            return {"mode": MODE, "auth_step": "enrollment_authorization_required"}, None
        result, token, _ = start_challenge(cursor, user, request, key, "enroll", previous, grant=grant)
        return result, token
    flow = "recover_replace" if recover and user["role"] == "owner" else "login"
    result, token, _ = start_challenge(cursor, user, request, key, flow, previous)
    return result, token


def lock_challenge(cursor, request):
    token = token_hash(request.cookies.get(PREAUTH_COOKIE))
    if not token:
        return None
    cursor.execute("SELECT user_id FROM mfa_challenges WHERE token_hash=%s", (token,))
    hint = cursor.fetchone()
    if hint is None:
        return None
    cursor.execute("""SELECT id,username,role,employee_id,password_hash,password_salt
        FROM users WHERE id=%s AND enabled=1 FOR UPDATE""", (hint["user_id"],))
    user = cursor.fetchone()
    if not user or user["role"] not in MFA_ROLES:
        return None
    cursor.execute("SELECT * FROM mfa_challenges WHERE token_hash=%s AND user_id=%s FOR UPDATE", (token, user["id"]))
    challenge = cursor.fetchone()
    if not challenge:
        return None
    if challenge["expires_at"] <= crypto.now_seconds():
        drop_challenge(cursor, request, token, "expired")
        audit(cursor, request, user["id"], "mfa_challenge_locked_or_expired", "expired")
        return None
    active = credential(cursor, user["id"])
    generation = active["generation"] if active else None
    enrolled = binding_purpose(active) is None
    if (not compare_digest(challenge["account_binding"], account_binding(user))
            or challenge["expected_generation"] != generation
            or (challenge["purpose"] != "enroll") != enrolled):
        drop_challenge(cursor, request, token, "binding_changed")
        return None
    if challenge["purpose"] == "enroll" and not authorize_enrollment(
            cursor, user["id"], user["role"], binding_purpose(active), authorization_id=challenge["authorization_id"]):
        drop_challenge(cursor, request, token, "authorization_invalid")
        return None
    return user, challenge, active


def fail_challenge(cursor, request, user, challenge, *, deferred_audit=None):
    attempts = challenge["attempts"] + 1
    if attempts >= MAX_ATTEMPTS:
        drop_challenge(cursor, request, challenge["token_hash"], "too_many_attempts")
        event = (user, "mfa_challenge_locked_or_expired", "too_many_attempts")
        if deferred_audit is None:
            audit(cursor, request, *event)
        else:
            deferred_audit.append(event)
    else:
        cursor.execute("UPDATE mfa_challenges SET attempts=%s WHERE token_hash=%s",
                       (attempts, challenge["token_hash"]))


def apply_committed_totp_challenge_failures(settings, request, failure):
    events = []
    with work_transaction(settings) as cursor:
        # Reacquire locks in account-then-challenge order. A concurrent login,
        # revocation or successful verification can already have removed this challenge.
        cursor.execute("SELECT id FROM users WHERE id=%s AND enabled=1 FOR UPDATE", (failure.user_id,))
        if cursor.fetchone() is not None:
            cursor.execute("""SELECT token_hash,attempts FROM mfa_challenges
                WHERE token_hash=%s AND user_id=%s AND purpose='login' FOR UPDATE""",
                           (failure.challenge_hash, failure.user_id))
            challenge = cursor.fetchone()
            if challenge is not None:
                fail_challenge(cursor, request, failure.user_id, challenge, deferred_audit=events)
    return events


def verify_existing_totp(cursor, user, active, code, key, failure_events):
    state = otp_state(cursor, user)
    now = crypto.now_seconds()
    if otp_blocked(state, now):
        return TOTP_ALREADY_THROTTLED
    # Require a real write before comparing the code. A valid code can undo the
    # prospective charge without releasing the account lock or signing in early.
    cursor.execute("SAVEPOINT otp_attempt")
    event = charge_otp_attempt(cursor, user, state, now)
    secret = key.open(active["key_id"], user, active["generation"], active["secret_box"])
    step = crypto.matching_step(secret, code, now, active["last_step"])
    if step is None:
        if event:
            failure_events.append((user, *event))
            return THROTTLED
        return False
    cursor.execute("ROLLBACK TO SAVEPOINT otp_attempt")
    cursor.execute("RELEASE SAVEPOINT otp_attempt")
    cursor.execute("UPDATE mfa_credentials SET last_step=%s WHERE user_id=%s", (step, user))
    return True


def available_recovery(cursor, request, user, active, digest, key):
    if digest is None or active["key_id"] != key.identifier:
        return False
    drop_expired(cursor, request, user)
    cursor.execute("""SELECT consumed_at FROM mfa_recovery_codes
        WHERE user_id=%s AND generation=%s AND code_hash=%s FOR UPDATE""", (user, active["generation"], digest))
    code = cursor.fetchone()
    if code is None or code["consumed_at"] is not None:
        return False
    cursor.execute("""SELECT challenge_hash FROM mfa_recovery_reservations
        WHERE user_id=%s AND generation=%s AND code_hash=%s FOR SHARE""", (user, active["generation"], digest))
    return cursor.fetchone() is None


def consume_recovery(cursor, request, user, generation, digest, reason):
    cursor.execute("""UPDATE mfa_recovery_codes SET consumed_at=UTC_TIMESTAMP(6)
        WHERE user_id=%s AND generation=%s AND code_hash=%s AND consumed_at IS NULL""", (user, generation, digest))
    if cursor.rowcount != 1:
        raise HTTPException(401, "INVALID_CREDENTIALS")
    audit(cursor, request, user, "mfa_recovery_code_used", reason)


def replace_challenge(cursor, request, key, user, active, recovery=None):
    proof = "recovery" if recovery is not None else "totp"
    result, token, expires = start_challenge(cursor, user, request, key, "replace", active, proof=proof)
    if recovery is not None:
        cursor.execute("""INSERT INTO mfa_recovery_reservations
            (user_id,generation,code_hash,challenge_hash,reserved_at,expires_at) VALUES (%s,%s,%s,%s,%s,%s)""",
            (user["id"], active["generation"], recovery, token_hash(token), expires - CHALLENGE_SECONDS, expires))
        audit(cursor, request, user["id"], "mfa_recovery_reserved", "replace")
    return result, token


def verify_login(cursor, request, key, user, challenge, active, code, lifetime, failure_events):
    identifier = user["id"]
    digest = crypto.recovery_hash(code)
    if digest is not None:
        if not separate_limit(cursor, identifier, "recovery"):
            return THROTTLED, None
        allowed = available_recovery(cursor, request, identifier, active, digest, key)
        if not allowed:
            fail_challenge(cursor, request, identifier, challenge)
            return None, None
        consume_recovery(cursor, request, identifier, active["generation"], digest, "login")
    else:
        allowed = verify_existing_totp(cursor, identifier, active, code, key, failure_events)
        if allowed is TOTP_ALREADY_THROTTLED:
            return THROTTLED, None
        if allowed is not True:
            return TotpChallengeFailure(identifier, challenge["token_hash"], allowed is THROTTLED), None
    return finish_login(cursor, request, user, lifetime, active["generation"])


def verify_recovery_replace(cursor, request, key, user, challenge, active, code):
    identifier = user["id"]
    if not separate_limit(cursor, identifier, "recovery"):
        return THROTTLED, None
    digest = crypto.recovery_hash(code)
    if not available_recovery(cursor, request, identifier, active, digest, key):
        fail_challenge(cursor, request, identifier, challenge)
        return None, None
    result, token = replace_challenge(cursor, request, key, user, active, digest)
    drop_challenge(cursor, request, challenge["token_hash"], "advanced")
    return result, token


def verify_factor(cursor, request, key, code, lifetime, failure_events):
    state = lock_challenge(cursor, request)
    if not state:
        return None, None
    user, challenge, active = state
    identifier = user["id"]
    if challenge["purpose"] == "login":
        return verify_login(cursor, request, key, user, challenge, active, code, lifetime, failure_events)
    if challenge["purpose"] == "recover_replace":
        return verify_recovery_replace(cursor, request, key, user, challenge, active, code)
    if challenge["verified_step"] is not None:
        return None, None
    if not separate_limit(cursor, identifier, "setup"):
        return THROTTLED, None
    secret = key.open(challenge["key_id"], identifier, challenge["new_generation"], challenge["secret_box"])
    step = crypto.matching_step(secret, code, crypto.now_seconds())
    if step is None:
        fail_challenge(cursor, request, identifier, challenge)
        return None, None
    codes = crypto.recovery_codes()
    hashes = json.dumps([crypto.recovery_hash(code).hex() for code in codes])
    cursor.execute("""UPDATE mfa_challenges SET verified_step=%s,recovery_hashes=%s WHERE token_hash=%s""",
                   (step, hashes, challenge["token_hash"]))
    return {"mode": MODE, "auth_step": "save_codes", "recovery_codes": codes}, None


def finish_login(cursor, request, user, lifetime, generation):
    identifier = user["id"]
    cursor.execute("DELETE FROM mfa_challenges WHERE user_id=%s AND purpose='login'", (identifier,))
    clear_attempts(cursor, identifier)
    token = issue_session(cursor, request, identifier, lifetime, generation)
    cursor.execute("DELETE FROM login_limits WHERE attempt_key=%s", (account_limit(user["username"]),))
    return profile(Actor(identifier, user["username"], user["role"], user["employee_id"])), token


def finalize_enrollment(cursor, user, challenge):
    if user["role"] == "owner":
        bootstrap = lock_bootstrap(cursor)
        if bootstrap is None:
            raise HTTPException(401, "INVALID_CREDENTIALS")
        cursor.execute("SELECT issuance_source FROM mfa_enrollment_authorizations WHERE id=%s FOR UPDATE",
                       (challenge["authorization_id"],))
        source = cursor.fetchone()["issuance_source"]
        if (source == "bootstrap") != (bootstrap["closed_at"] is None):
            raise HTTPException(401, "INVALID_CREDENTIALS")
        cursor.execute("UPDATE mfa_bootstrap SET closed_at=UTC_TIMESTAMP(6) WHERE id=1 AND closed_at IS NULL")
    cursor.execute("""UPDATE mfa_enrollment_authorizations SET consumed_at=UTC_TIMESTAMP(6)
        WHERE id=%s AND target_user_id=%s AND expires_at>%s AND consumed_at IS NULL AND revoked_at IS NULL""",
        (challenge["authorization_id"], user["id"], crypto.now_seconds()))
    if cursor.rowcount != 1:
        raise HTTPException(401, "INVALID_CREDENTIALS")


def finalize_reservation(cursor, request, user, challenge):
    cursor.execute("""SELECT code_hash FROM mfa_recovery_reservations
        WHERE challenge_hash=%s AND user_id=%s AND generation=%s AND expires_at>%s FOR SHARE""",
        (challenge["token_hash"], user, challenge["expected_generation"], crypto.now_seconds()))
    reserved = cursor.fetchone()
    if reserved is None:
        raise HTTPException(401, "INVALID_CREDENTIALS")
    consume_recovery(cursor, request, user, challenge["expected_generation"], reserved["code_hash"], "replace_confirmed")


def activate_credential(cursor, request, challenge, user, lifetime):
    identifier, generation = user["id"], challenge["new_generation"]
    if challenge["purpose"] == "enroll":
        finalize_enrollment(cursor, user, challenge)
    elif challenge["replacement_proof"] == "recovery":
        finalize_reservation(cursor, request, identifier, challenge)
    cursor.execute("""INSERT INTO mfa_credentials(user_id,generation,secret_box,key_id,last_step)
        VALUES (%s,%s,%s,%s,%s) AS new
        ON DUPLICATE KEY UPDATE generation=new.generation,secret_box=new.secret_box,key_id=new.key_id,
            last_step=new.last_step,enrolled_at=UTC_TIMESTAMP(6),revoked_at=NULL""",
        (identifier, generation, challenge["secret_box"], challenge["key_id"], challenge["verified_step"]))
    cursor.execute("DELETE FROM mfa_recovery_codes WHERE user_id=%s", (identifier,))
    cursor.executemany("""INSERT INTO mfa_recovery_codes(user_id,generation,code_hash) VALUES (%s,%s,%s)""",
        [(identifier, generation, bytes.fromhex(value)) for value in json.loads(challenge["recovery_hashes"])])
    revoke_all_sessions(cursor, identifier)
    event = "mfa_credential_replaced" if challenge["purpose"] == "replace" else "mfa_enrolled"
    audit(cursor, request, identifier, event, "recovery_codes_saved")
    return finish_login(cursor, request, user, lifetime, generation)


def reset_manager_mfa(cursor, request, actor, target):
    # A retired marker also records an explicit reset if the old row was lost.
    cursor.execute("""INSERT INTO mfa_credentials(user_id,generation,key_id,last_step,revoked_at)
        VALUES (%s,%s,%s,0,UTC_TIMESTAMP(6)) AS new ON DUPLICATE KEY UPDATE
        generation=new.generation,secret_box=NULL,revoked_at=new.revoked_at""",
        (target, token_bytes(16), request.app.state.work_mfa.identifier))
    cursor.execute("DELETE FROM mfa_recovery_codes WHERE user_id=%s", (target,))
    count = revoke_all_sessions(cursor, target)
    audit(cursor, request, target, "mfa_reset", "owner_reset_manager", actor=actor)
    return count


def verify_replacement_proof(cursor, request, key, user, active, code, failure_events):
    digest = crypto.recovery_hash(code)
    if digest is None:
        return verify_existing_totp(cursor, user, active, code, key, failure_events), None
    if not separate_limit(cursor, user, "recovery"):
        return THROTTLED, None
    return available_recovery(cursor, request, user, active, digest, key), digest


def register_work_mfa(app, settings, key):
    def response_for(result, token, response):
        if result is THROTTLED:
            raise HTTPException(429)
        if result is None:
            raise HTTPException(401, "INVALID_CREDENTIALS")
        if token:
            if result.get("auth_step") == "setup":
                set_cookie(response, PREAUTH_COOKIE, token, CHALLENGE_SECONDS)
            else:
                clear_cookie(response, PREAUTH_COOKIE)
                set_cookie(response, COOKIE, token, settings.session_seconds)
        return result

    @app.post("/api/auth/mfa/verify", dependencies=[Depends(require_origin)])
    def verify(body: Factor, request: Request, response: Response):
        failure_events = []
        with work_transaction(settings) as cursor:
            result, token = verify_factor(cursor, request, key, body.code, settings.session_seconds, failure_events)
        # Wrong TOTP charges are durable before optional challenge bookkeeping.
        try:
            if isinstance(result, TotpChallengeFailure):
                failure_events.extend(apply_committed_totp_challenge_failures(settings, request, result))
                result = THROTTLED if result.throttled else None
        finally:
            audit_committed_otp_failures(settings, request, failure_events)
        return response_for(result, token, response)

    @app.post("/api/auth/mfa/confirm", dependencies=[Depends(require_origin)])
    def confirm(body: SavedCodes, request: Request, response: Response):
        if not body.saved:
            raise HTTPException(422)
        result = token = None
        with work_transaction(settings) as cursor:
            state = lock_challenge(cursor, request)
            if state:
                user, challenge, _ = state
                if challenge["purpose"] in ("enroll", "replace") and challenge["verified_step"] is not None:
                    if challenge["key_id"] != key.identifier:
                        raise HTTPException(401, "INVALID_CREDENTIALS")
                    result, token = activate_credential(cursor, request, challenge, user, settings.session_seconds)
        return response_for(result, token, response)

    @app.post("/api/auth/mfa/replace", dependencies=[Depends(require_origin)])
    def replace_authenticator(body: Factor, request: Request, response: Response):
        result = token = None
        failure_events = []
        with work_transaction(settings) as cursor:
            actor = resolve(cursor, request, exclusive=True)
            if actor.role != "owner":
                raise HTTPException(403)
            active = credential(cursor, actor.id)
            allowed, digest = verify_replacement_proof(cursor, request, key, actor.id, active, body.code, failure_events)
            if allowed is True:
                cursor.execute("SELECT id,username,role,password_hash,password_salt FROM users WHERE id=%s FOR SHARE", (actor.id,))
                result, token = replace_challenge(cursor, request, key, cursor.fetchone(), active, digest)
            elif allowed in (THROTTLED, TOTP_ALREADY_THROTTLED):
                result = THROTTLED
        audit_committed_otp_failures(settings, request, failure_events)
        return response_for(result, token, response)

    @app.post("/api/auth/mfa/owner-enrollment", dependencies=[Depends(require_origin)])
    def authorize_owner(body: OwnerBinding, request: Request):
        with work_transaction(settings) as cursor:
            actor = resolve(cursor, request)
            if actor.role != "owner":
                raise HTTPException(403)
            cursor.execute("""SELECT id FROM users WHERE username=%s AND enabled=1
                AND role='owner' AND id<>%s FOR UPDATE""", (body.username, actor.id))
            target = cursor.fetchone()
            if target is None:
                raise HTTPException(404)
            # Existing or previously retired Owner credentials need their own approved governance.
            if credential(cursor, target["id"]) is not None:
                raise HTTPException(409)
            code = issue_enrollment(cursor, target["id"], "owner", request.state.request_id, issuer=actor.id)
        return {"mode": MODE, "enrollment_code": code}
