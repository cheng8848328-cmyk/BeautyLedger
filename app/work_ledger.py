"""Store-scoped service record commands and read-only review queries."""

from datetime import date, datetime, timezone
from hashlib import sha256
import json
import re
from uuid import uuid4
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictInt, StringConstraints, field_validator

from .work_auth import (
    CURRENT_PRIMARY_ASSIGNMENT, HAS_ASSIGNMENT_HISTORY, memberships, require_origin,
    require_store, resolve, revoke_all_sessions, staff_at,
)
from .work_db import MODE, work_transaction
from .work_mfa import reset_manager_mfa
from .work_mfa_policy import issue_enrollment


Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,31}$")]
WorkID = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
Cents = Annotated[StrictInt, Field(ge=0, le=999999999)]


def assignment_reference(value):
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}", value):
        return int(value)
    raise ValueError("Expected an assignment identifier")


AssignmentID = Annotated[int, BeforeValidator(assignment_reference), Field(gt=0, le=18446744073709551615)]
RECORD_COLUMNS = """SELECT r.id,r.business_date,r.service_id,r.service_name,r.original_price_cents,r.amount_cents,
    r.discount_cents,r.gift_reason,r.booking_reference,r.note,r.status,r.revision,r.employee_id,
    r.second_employee_id,r.created_at,r.updated_at,r.submitted_at,e.name AS employee_name,
    second.name AS second_employee_name,u.username AS created_by, r.membership_id
    FROM service_records r JOIN employees e ON e.id=r.employee_id
    JOIN users u ON u.id=r.created_by
    LEFT JOIN employees second ON second.id=r.second_employee_id"""


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    request_key: WorkID


class RecordCommand(Command):
    expected_assignment_id: AssignmentID | None = None


class Draft(RecordCommand):
    business_date: Annotated[str, StringConstraints(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
    service_id: Slug
    amount_cents: Cents
    second_employee_id: Slug | None = None
    discount_cents: Cents | None = None
    gift_reason: Annotated[str, StringConstraints(min_length=1,max_length=240)] | None = None
    booking_reference: Annotated[str, StringConstraints(min_length=1,max_length=64)] | None = None
    note: Annotated[str, StringConstraints(min_length=1,max_length=500)] | None = None

    @field_validator("business_date")
    @classmethod
    def validate_date(cls, value):
        if date.fromisoformat(value).year < 1000:
            raise ValueError("Date is outside the MySQL range")
        return value


class EditDraft(Draft):
    revision: Annotated[StrictInt, Field(ge=1, le=4294967294)]


class SubmitDraft(RecordCommand):
    revision: Annotated[StrictInt, Field(ge=1, le=4294967294)]


class AccessReason(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    reason: Annotated[str, StringConstraints(min_length=1,max_length=240)]


class AccessCommand(AccessReason):
    request_key: WorkID


class ChangeMembership(AccessCommand):
    active: bool = Field(strict=True)


class ChangeAccount(AccessCommand):
    enabled: bool = Field(strict=True)


class TransferEmployment(AccessCommand):
    expected_assignment_id: AssignmentID
    target_store_id: Slug


class ApprovedHistorySummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    store_id: Slug
    period_start: date
    period_end: date
    approved_performance_cents: int
    approved_commission_cents: int


class EmployeeHistorySummary(BaseModel):
    availability: str = "pending_approved_sources"
    summaries: tuple[ApprovedHistorySummary, ...] = ()


def lock_managed_membership(cursor, store, identifier):
    # Take the target account before its memberships, as in session issuance
    # and resolution. Keep the account locked through revocation and audit.
    cursor.execute("""SELECT u.id AS user_id,u.role,u.enabled,u.employee_id FROM users u
        WHERE u.id=(SELECT m.user_id FROM store_memberships m WHERE m.id=%s AND m.store_id=%s)
        AND u.role IN ('employee','manager') FOR UPDATE""", (identifier,store))
    subject = cursor.fetchone()
    if subject is None:
        raise HTTPException(404)
    cursor.execute("""SELECT id,store_id,active FROM store_memberships FORCE INDEX (user_access)
        WHERE user_id=%s ORDER BY active,store_id,id FOR UPDATE""", (subject["user_id"],))
    locked = cursor.fetchall()
    member = next((item for item in locked if item["id"] == identifier and item["store_id"] == store), None)
    if member is None:
        raise HTTPException(404)
    return {**subject, **member}, locked


def owner_managed_account(cursor, request, store, identifier):
    actor = resolve(cursor, request)
    if actor.role != "owner":
        raise HTTPException(403)
    owned_stores = {row["id"] for row in memberships(cursor, actor, lock=True)}
    if store not in owned_stores:
        raise HTTPException(404)
    member, locked = lock_managed_membership(cursor, store, identifier)
    if any(item["store_id"] not in owned_stores for item in locked):
        raise HTTPException(404)
    return actor, member


def open_primary_assignment(cursor, employee_id):
    cursor.execute(f"""SELECT a.assignment_id, a.membership_id, a.user_id, a.store_id,
        ({CURRENT_PRIMARY_ASSIGNMENT}) AS is_current
        FROM employment_assignments a WHERE a.open_employee_id=%s FOR SHARE""",
        (employee_id,))
    return cursor.fetchone()


def has_assignment_history(cursor, employee_id):
    cursor.execute("SELECT membership_id FROM employment_assignments WHERE employee_id=%s LIMIT 1 FOR SHARE",
                   (employee_id,))
    return cursor.fetchone() is not None


def require_employee_access_change(cursor, member, locked, *, active):
    primary = open_primary_assignment(cursor, member["employee_id"])
    if primary:
        if active and (primary["membership_id"] != member["id"] or not primary["is_current"]):
            raise HTTPException(409)
        return
    if has_assignment_history(cursor, member["employee_id"]):
        if active:
            raise HTTPException(409)
    elif len(locked) != 1:
        raise HTTPException(409, "PRIMARY_STORE_CONFIRMATION_REQUIRED")


def require_membership_restore(member, locked):
    if not member["enabled"]:
        raise HTTPException(409)
    if member["role"] == "manager" and any(
        item["active"] and item["store_id"] == member["store_id"] for item in locked
    ):
        raise HTTPException(409)


def public_record(row):
    item = {key: value for key, value in row.items() if key != "membership_id"}
    for key, value in item.items():
        if isinstance(value, datetime):
            item[key] = value.replace(tzinfo=timezone.utc).isoformat()
        elif isinstance(value, date):
            item[key] = value.isoformat()
    discount = item["discount_cents"]
    amount = item["amount_cents"]
    original = item["original_price_cents"]
    item["needs_check"] = (amount > original or (discount is not None and amount + discount != original)
                           or (amount == 0 and not item["gift_reason"]))
    return item


def record_for(cursor, store, identifier, actor, member, *, lock=False, history=False):
    scope, values = record_scope(actor, member, history=history)
    cursor.execute(RECORD_COLUMNS + " WHERE r.store_id=%s AND r.id=%s AND " + scope
                   + (" FOR UPDATE OF r" if lock else ""), (store, identifier, *values))
    row = cursor.fetchone()
    if row is None:
        raise HTTPException(404)
    return public_record(row)


def record_scope(actor, member, *, history=False):
    if history:
        if actor.role != "owner":
            raise HTTPException(403)
        return "TRUE", ()
    if actor.role == "employee":
        return f"""r.membership_id=%s AND r.created_by=%s AND r.employee_id=%s
            AND EXISTS (SELECT 1 FROM employment_assignments a WHERE a.open_employee_id=r.employee_id
                AND a.membership_id=r.membership_id AND a.user_id=r.created_by AND a.store_id=r.store_id
                AND {CURRENT_PRIMARY_ASSIGNMENT}
                AND (r.assignment_id=a.assignment_id OR (r.assignment_id IS NULL AND NOT EXISTS (
                    SELECT 1 FROM employment_assignments previous
                    WHERE previous.employee_id=a.employee_id AND previous.assignment_id<>a.assignment_id))))""", (
                        member["membership_id"], actor.id, actor.employee_id)
    return "r.status='pending_review'", ()


def audit(cursor, actor, store, operation, before, after, reason, identifier=None):
    cursor.execute("""INSERT INTO record_audit_logs(record_id,actor_id,role,store_id,operation,old_values,new_values,reason)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""", (identifier, actor.id, actor.role, store, operation,
        json.dumps(before, ensure_ascii=False) if before is not None else None,
        json.dumps(after, ensure_ascii=False), reason))


def audit_revocation(cursor, actor, store, target, cause, reason, request_id):
    count = revoke_all_sessions(cursor, target)
    record_revocation(cursor, actor, store, target, count, cause, reason, request_id)
    return count


def record_revocation(cursor, actor, store, target, count, cause, reason, request_id, **reference):
    audit(cursor, actor, store, "session_revoke_all", {"user_id": target, "sessions": count},
          {"user_id": target, "sessions": 0, "cause": cause, "request_id": request_id, **reference}, reason)


def command_digest(content):
    return sha256(json.dumps(content, sort_keys=True).encode()).digest()


def reserve_command(cursor, actor, key, content):
    digest = command_digest(content)
    cursor.execute("""INSERT INTO record_requests(actor_id,request_key,request_hash) VALUES (%s,%s,%s)
        ON DUPLICATE KEY UPDATE receipt=receipt""", (actor.id,key,digest))
    cursor.execute("SELECT request_hash,receipt FROM record_requests WHERE actor_id=%s AND request_key=%s FOR UPDATE",
                   (actor.id,key))
    command = cursor.fetchone()
    if command["request_hash"] != digest:
        raise HTTPException(409)
    return command["receipt"]


def save_receipt(cursor, actor, key, result):
    cursor.execute("UPDATE record_requests SET receipt=%s WHERE actor_id=%s AND request_key=%s",
                   (json.dumps(result,ensure_ascii=False),actor.id,key))


def reserve_access_command(cursor, actor, operation, store, identifier, body, *, allow_replay=False):
    content = [operation, store, identifier, body.model_dump(exclude={"request_key"})]
    receipt = reserve_command(cursor, actor, body.request_key, content)
    if receipt is not None and not allow_replay:
        raise HTTPException(409)
    return receipt


def transfer_employment(cursor, actor, store, identifier, body, request_id):
    owned = {row["id"] for row in memberships(cursor, actor, lock=True)}
    if store not in owned or body.target_store_id not in owned:
        raise HTTPException(404)
    receipt = reserve_access_command(cursor, actor, "employment_transfer", store, identifier, body, allow_replay=True)
    if receipt is not None:
        return json.loads(receipt)

    if store == body.target_store_id:
        raise HTTPException(409, "TARGET_STORE_IS_CURRENT")
    member, locked = lock_managed_membership(cursor, store, identifier)
    if member["role"] != "employee" or member["enabled"] != 1 or member["active"] not in (0, 1):
        raise HTTPException(409, "EMPLOYEE_UNAVAILABLE")
    cursor.execute("""SELECT assignment_id,membership_id,user_id,store_id,confirmed_at,effective_from
        FROM employment_assignments WHERE open_employee_id=%s FOR UPDATE""", (member["employee_id"],))
    old = cursor.fetchone()
    if old is None or (old["assignment_id"], old["membership_id"], old["user_id"], old["store_id"]) != (
            body.expected_assignment_id, identifier, member["user_id"], store):
        raise HTTPException(409, "CURRENT_ASSIGNMENT_CHANGED")
    candidates = [item for item in locked if item["store_id"] == body.target_store_id]
    if len(candidates) > 1:
        raise HTTPException(409, "TARGET_MEMBERSHIP_AMBIGUOUS")
    if candidates and candidates[0]["active"] not in (0, 1):
        raise HTTPException(409, "EMPLOYEE_UNAVAILABLE")
    cursor.execute("SELECT UTC_TIMESTAMP(6) AS effective_at")
    effective_at = cursor.fetchone()["effective_at"]
    known_boundary = old["effective_from"] or old["confirmed_at"]
    if effective_at <= known_boundary or effective_at < old["confirmed_at"]:
        raise HTTPException(409, "ASSIGNMENT_TIME_CONFLICT")
    cursor.execute("""SELECT assignment_id FROM employment_assignments
        WHERE employee_id=%s AND effective_to>%s LIMIT 1 FOR SHARE""", (member["employee_id"], known_boundary))
    if cursor.fetchone():
        raise HTTPException(409, "ASSIGNMENT_TIME_CONFLICT")

    target = candidates[0] if candidates else None
    target_was_active = bool(target["active"]) if target else None
    if target is None:
        cursor.execute("INSERT INTO store_memberships(user_id,store_id,active) VALUES (%s,%s,1)",
                       (member["user_id"], body.target_store_id))
        target_id = cursor.lastrowid
    else:
        target_id = target["id"]
        if not target_was_active:
            cursor.execute("UPDATE store_memberships SET active=1 WHERE id=%s", (target_id,))
    cursor.execute("UPDATE store_memberships SET active=0 WHERE id=%s", (identifier,))
    cursor.execute("""UPDATE employment_assignments SET effective_to=%s
        WHERE assignment_id=%s AND effective_to IS NULL""", (effective_at, old["assignment_id"]))
    if cursor.rowcount != 1:
        raise HTTPException(409, "CURRENT_ASSIGNMENT_CHANGED")
    cursor.execute("""INSERT INTO employment_assignments
        (membership_id,employee_id,user_id,store_id,confirmed_at,effective_from,start_basis,approved_by)
        VALUES (%s,%s,%s,%s,%s,%s,'SYSTEM_CONFIRMED',%s)""",
        (target_id, member["employee_id"], member["user_id"], body.target_store_id, effective_at, effective_at, actor.id))
    assignment_id = cursor.lastrowid
    count = revoke_all_sessions(cursor, member["user_id"])
    timestamp = effective_at.replace(tzinfo=timezone.utc).isoformat()
    reference = {"request_id": request_id, "request_key": body.request_key, "target_store_id": body.target_store_id}
    audit(cursor, actor, store, "employment_transfer", {
        "assignment_id": str(old["assignment_id"]), "membership_id": identifier, "store_id": store,
        "active": bool(member["active"]), "effective_to": None, "target_membership_active": target_was_active,
    }, {
        "assignment_id": str(assignment_id), "membership_id": target_id, "employee_id": member["employee_id"],
        "user_id": member["user_id"], "active": True, "source_membership_active": False,
        "effective_from": timestamp, "previous_effective_to": timestamp, "sessions_revoked": count, **reference,
    }, body.reason)
    record_revocation(cursor, actor, store, member["user_id"], count, "employment_transfer", body.reason,
                      request_id, request_key=body.request_key, target_store_id=body.target_store_id)
    result = {"mode": MODE, "success": True, "employee_id": member["employee_id"],
              "source_store_id": store, "target_store_id": body.target_store_id,
              "old_assignment_id": str(old["assignment_id"]), "new_assignment_id": str(assignment_id),
              "effective_at": timestamp, "request_key": body.request_key, "request_id": request_id}
    save_receipt(cursor, actor, body.request_key, result)
    return result


def draft_values(cursor, actor, store, body, before):
    if before and before["service_id"] == body.service_id:
        service = {"name": before["service_name"], "list_price_cents": before["original_price_cents"]}
    else:
        cursor.execute("""SELECT name,list_price_cents FROM work_services
            WHERE store_id=%s AND id=%s AND active=1 FOR SHARE""", (store,body.service_id))
        service = cursor.fetchone()
        if not service:
            raise HTTPException(422)
    if body.second_employee_id:
        roster = {item["id"] for item in staff_at(cursor, store, lock=True)}
        if body.second_employee_id not in roster or body.second_employee_id == actor.employee_id:
            raise HTTPException(422)
    return (body.business_date, body.service_id, service["name"], service["list_price_cents"],
            body.amount_cents, body.second_employee_id, body.discount_cents, body.gift_reason,
            body.booking_reference, body.note)


def closed_assignment_receipt(cursor, actor, store, body, operation, identifier):
    cursor.execute("""SELECT membership_id FROM employment_assignments WHERE assignment_id=%s
        AND employee_id=%s AND user_id=%s AND store_id=%s AND effective_to<=UTC_TIMESTAMP(6) FOR SHARE""",
        (body.expected_assignment_id, actor.employee_id, actor.id, store))
    original = cursor.fetchone()
    if original is None:
        return None
    content = [operation, store, original["membership_id"], identifier, body.model_dump(exclude={"request_key"})]
    cursor.execute("""SELECT request_hash,receipt FROM record_requests
        WHERE actor_id=%s AND request_key=%s FOR SHARE""", (actor.id, body.request_key))
    saved = cursor.fetchone()
    if not saved or saved["receipt"] is None:
        raise HTTPException(409, "CURRENT_ASSIGNMENT_CHANGED")
    if saved["request_hash"] != command_digest(content):
        raise HTTPException(409)
    # Return the original response only. A closed assignment never regains record access or writes.
    return json.loads(saved["receipt"])


def write_record(settings, request, store, body, operation, identifier=None):
    if body.expected_assignment_id is None:
        # Older pages discard the persisted draft on 422. Require review without clearing it.
        raise HTTPException(428, "RECORD_ASSIGNMENT_REQUIRED")
    with work_transaction(settings) as cursor:
        # The account lock acquired by resolve is held through commit. Transfer must
        # take it exclusively before changing memberships, closing tenure or revoking sessions.
        actor = resolve(cursor, request)
        member = next((row for row in memberships(cursor, actor, lock=True) if row["id"] == store), None)
        if actor.role != "employee":
            raise HTTPException(403 if member else 404)
        assignment = open_primary_assignment(cursor, actor.employee_id) if member else None
        if (not assignment or not assignment["is_current"] or
                (assignment["assignment_id"], assignment["membership_id"], assignment["user_id"], assignment["store_id"]) !=
                (body.expected_assignment_id, member["membership_id"], actor.id, store)):
            receipt = closed_assignment_receipt(cursor, actor, store, body, operation, identifier)
            if receipt is not None:
                return receipt
            if member is None:
                raise HTTPException(404)
            if not assignment or not assignment["is_current"]:
                raise HTTPException(409, "PRIMARY_STORE_CONFIRMATION_REQUIRED")
            raise HTTPException(409, "CURRENT_ASSIGNMENT_CHANGED")
        content = [operation, store, member["membership_id"], identifier, body.model_dump(exclude={"request_key"})]
        receipt = reserve_command(cursor, actor, body.request_key, content)
        if receipt is not None:
            result = json.loads(receipt)
            # A concurrent receipt can be newer than the transaction's first consistent read.
            record_for(cursor, store, result["record"]["id"], actor, member, lock=True)
            return result

        before = record_for(cursor, store, identifier, actor, member, lock=True) if identifier else None
        if before and (before["status"] != "draft" or before["revision"] != body.revision):
            raise HTTPException(409)
        if operation == "submit":
            cursor.execute("""UPDATE service_records SET status='pending_review',revision=revision+1,
                submitted_at=CURRENT_TIMESTAMP(6), updated_by=%s,updated_at=CURRENT_TIMESTAMP(6) WHERE id=%s""",
                (actor.id,identifier))
        else:
            values = draft_values(cursor,actor,store,body,before)
            if before:
                cursor.execute("""UPDATE service_records SET business_date=%s,service_id=%s,service_name=%s,
                    original_price_cents=%s,amount_cents=%s,second_employee_id=%s,discount_cents=%s,gift_reason=%s,
                    booking_reference=%s,note=%s,revision=revision+1,updated_by=%s,updated_at=CURRENT_TIMESTAMP(6)
                    WHERE id=%s""", (*values,actor.id,identifier))
            else:
                identifier = uuid4().hex
                cursor.execute("""INSERT INTO service_records(id,store_id,membership_id,employee_id,
                    business_date,service_id,service_name,original_price_cents,amount_cents,second_employee_id,
                    discount_cents,gift_reason,booking_reference,note,status,created_by,updated_by,assignment_id)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'draft',%s,%s,%s)""",
                    (identifier,store,member["membership_id"],actor.employee_id,*values,actor.id,actor.id,assignment["assignment_id"]))
        after = record_for(cursor,store,identifier,actor,member)
        reasons = {"create_draft":"员工保存草稿", "edit_draft":"员工修改草稿", "submit":"员工提交审核"}
        audit(cursor,actor,store,operation,before,after,reasons[operation],identifier)
        result = {"mode": MODE, "record": after}
        save_receipt(cursor, actor, body.request_key, result)
        return result


def employee_employment_history(cursor, actor, store, identifier):
    owned_stores = tuple(sorted({row["id"] for row in memberships(cursor, actor)}))
    if store not in owned_stores:
        raise HTTPException(404)
    cursor.execute("""SELECT u.id,u.employee_id FROM store_memberships m JOIN users u ON u.id=m.user_id
        WHERE m.id=%s AND m.store_id=%s AND u.role='employee'""", (identifier, store))
    subject = cursor.fetchone()
    if subject is None:
        raise HTTPException(404)
    authorized = ",".join(["%s"] * len(owned_stores))
    cursor.execute(f"""SELECT a.assignment_id,a.store_id,s.name AS store_name,a.membership_id,a.confirmed_at,
        a.effective_from,a.effective_to,a.start_basis,a.start_evidence_ref,a.approved_by
        FROM employment_assignments a JOIN stores s ON s.id=a.store_id
        WHERE a.user_id=%s AND a.employee_id=%s AND a.store_id IN ({authorized})
        ORDER BY a.confirmed_at,a.assignment_id""", (subject["id"], subject["employee_id"], *owned_stores))
    assignments = cursor.fetchall()
    for item in assignments:
        item["assignment_id"] = str(item["assignment_id"])
        for field in ("confirmed_at", "effective_from", "effective_to"):
            if item[field] is not None:
                item[field] = item[field].replace(tzinfo=timezone.utc).isoformat()
    cursor.execute(f"""SELECT actor_id,store_id,operation,old_values,new_values,reason,occurred_at
        FROM record_audit_logs WHERE store_id IN ({authorized})
        AND JSON_UNQUOTE(JSON_EXTRACT(new_values,'$.target_store_id')) IN ({authorized})
        AND JSON_UNQUOTE(JSON_EXTRACT(new_values,'$.user_id'))=%s
        AND (operation='employment_transfer' OR (operation='session_revoke_all'
            AND JSON_UNQUOTE(JSON_EXTRACT(new_values,'$.cause'))='employment_transfer')) ORDER BY id""",
        (*owned_stores, *owned_stores, str(subject["id"])))
    events = cursor.fetchall()
    for event in events:
        event["occurred_at"] = event["occurred_at"].replace(tzinfo=timezone.utc).isoformat()
        for field in ("old_values", "new_values"):
            if event[field] is not None:
                event[field] = json.loads(event[field])
    return {"mode": MODE, "assignments": assignments, "events": events}


def register_work_ledger(app, settings):
    @app.get("/api/work/stores/{store}/options")
    def options(store: Slug, request: Request):
        with work_transaction(settings) as cursor:
            actor = resolve(cursor, request)
            member = require_store(cursor, actor, store)
            if actor.role != "employee":
                raise HTTPException(403)
            cursor.execute("SELECT id,name,list_price_cents FROM work_services WHERE store_id=%s AND active=1 ORDER BY name,id", (store,))
            services = cursor.fetchall()
            people = staff_at(cursor, store)
            assignment = open_primary_assignment(cursor, actor.employee_id)
            can_record = bool(assignment and assignment["is_current"] and
                              (assignment["membership_id"], assignment["user_id"], assignment["store_id"]) ==
                              (member["membership_id"], actor.id, store))
            return {"mode": MODE, "services": services, "employee": next((p["name"] for p in people if p["id"] == actor.employee_id), ""),
                    "can_record": can_record, "assignment_id": str(assignment["assignment_id"]) if can_record else None,
                    "colleagues": [p for p in people if p["id"] != actor.employee_id]}

    @app.get("/api/work/stores/{store}/records")
    def records(store: Slug, request: Request, day: date, history: bool = False):
        if day.year < 1000:
            raise HTTPException(422)
        with work_transaction(settings) as cursor:
            actor = resolve(cursor, request)
            member = require_store(cursor, actor, store)
            scope, values = record_scope(actor, member, history=history)
            cursor.execute(RECORD_COLUMNS + " WHERE r.store_id=%s AND r.business_date=%s AND " + scope
                           + " ORDER BY r.created_at DESC,r.id", (store,day,*values))
            return {"mode": MODE, "records": [public_record(row) for row in cursor.fetchall()]}

    @app.get("/api/work/stores/{store}/records/{identifier}")
    def detail(store: Slug, identifier: WorkID, request: Request, history: bool = False):
        with work_transaction(settings) as cursor:
            actor = resolve(cursor, request)
            member = require_store(cursor, actor, store)
            return {"mode": MODE, "record": record_for(cursor, store, identifier, actor, member, history=history)}

    @app.post("/api/work/stores/{store}/records", dependencies=[Depends(require_origin)])
    def create(store: Slug, body: Draft, request: Request):
        return write_record(settings,request,store,body,"create_draft")

    @app.post("/api/work/stores/{store}/records/{identifier}/edit", dependencies=[Depends(require_origin)])
    def edit(store: Slug, identifier: WorkID, body: EditDraft, request: Request):
        return write_record(settings,request,store,body,"edit_draft",identifier)

    @app.post("/api/work/stores/{store}/records/{identifier}/submit", dependencies=[Depends(require_origin)])
    def submit(store: Slug, identifier: WorkID, body: SubmitDraft, request: Request):
        return write_record(settings,request,store,body,"submit",identifier)

    @app.get("/api/work/stores/{store}/memberships")
    def store_memberships(store: Slug, request: Request):
        with work_transaction(settings) as cursor:
            actor = resolve(cursor, request)
            require_store(cursor, actor, store)
            if actor.role != "owner":
                raise HTTPException(403)
            cursor.execute(f"""SELECT m.id,u.username,u.role,m.active,u.enabled AS account_enabled,
                NOT EXISTS (SELECT 1 FROM store_memberships scope WHERE scope.user_id=u.id
                    AND NOT EXISTS (SELECT 1 FROM store_memberships owned
                        WHERE owned.user_id=%s AND owned.store_id=scope.store_id AND owned.active=1)) AS can_manage_account,
                (a.assignment_id IS NOT NULL) AS primary_confirmed, a.assignment_id AS current_assignment_id,
                (u.role='employee' AND u.enabled=1 AND NOT {HAS_ASSIGNMENT_HISTORY}) AS can_confirm_primary,
                (u.role='manager' AND u.enabled=1 AND (c.user_id IS NULL OR c.revoked_at IS NOT NULL))
                    AS needs_mfa_authorization
                FROM store_memberships m JOIN users u ON u.id=m.user_id
                LEFT JOIN employment_assignments a ON a.open_employee_id=u.employee_id
                    AND a.membership_id=m.id AND a.user_id=u.id AND a.store_id=m.store_id AND {CURRENT_PRIMARY_ASSIGNMENT}
                LEFT JOIN mfa_credentials c ON c.user_id=u.id
                WHERE m.store_id=%s AND u.role IN ('employee','manager') ORDER BY u.username,m.id""", (actor.id,store))
            return {"mode": MODE, "memberships": [
                {**row, "primary_confirmed": bool(row["primary_confirmed"]),
                 "current_assignment_id": str(row["current_assignment_id"]) if row["current_assignment_id"] is not None else None,
                 "can_confirm_primary": bool(row["can_confirm_primary"]),
                 "account_enabled": bool(row["account_enabled"]),
                 "can_manage_account": bool(row["can_manage_account"]),
                 "needs_mfa_authorization": bool(row["needs_mfa_authorization"])} for row in cursor.fetchall()
            ]}

    @app.post("/api/work/stores/{store}/memberships/{identifier}/transfer", dependencies=[Depends(require_origin)])
    def transfer(store: Slug, identifier: int, body: TransferEmployment, request: Request):
        with work_transaction(settings) as cursor:
            # Other Owner commands can lock the employee before taking the same request key.
            # Serialize these paths at the Owner account before reserving a transfer key.
            actor = resolve(cursor, request, exclusive=True)
            if actor.role != "owner":
                raise HTTPException(403)
            return transfer_employment(cursor, actor, store, identifier, body, request.state.request_id)

    @app.get("/api/work/stores/{store}/memberships/{identifier}/employment-history")
    def employment_history(store: Slug, identifier: int, request: Request):
        with work_transaction(settings) as cursor:
            actor = resolve(cursor, request)
            if actor.role != "owner":
                raise HTTPException(403)
            return employee_employment_history(cursor, actor, store, identifier)

    @app.get("/api/work/my-history-summary")
    def my_history_summary(request: Request) -> EmployeeHistorySummary:
        with work_transaction(settings) as cursor:
            actor = resolve(cursor, request)
            if actor.role != "employee":
                raise HTTPException(403)
            return EmployeeHistorySummary()

    @app.post("/api/work/stores/{store}/memberships/{identifier}/account", dependencies=[Depends(require_origin)])
    def change_account(store: Slug, identifier: int, body: ChangeAccount, request: Request):
        with work_transaction(settings) as cursor:
            actor, member = owner_managed_account(cursor, request, store, identifier)
            reserve_access_command(cursor, actor, "account", store, identifier, body)
            was_enabled = bool(member["enabled"])
            if body.enabled != was_enabled:
                target = member["user_id"]
                operation = "account_enable" if body.enabled else "account_disable"
                request_id = request.state.request_id
                cursor.execute("UPDATE users SET enabled=%s WHERE id=%s", (body.enabled,target))
                count = audit_revocation(cursor, actor, store, target, operation, body.reason, request_id)
                audit(cursor, actor, store, operation, {"user_id": target, "enabled": was_enabled},
                      {"user_id": target, "enabled": body.enabled, "sessions_revoked": count,
                       "request_id": request_id, "request_key": body.request_key}, body.reason)
            result = {"mode": MODE, "enabled": body.enabled}
            save_receipt(cursor, actor, body.request_key, result)
            return result

    @app.post("/api/work/stores/{store}/memberships/{identifier}/mfa-reset", dependencies=[Depends(require_origin)])
    def reset_mfa(store: Slug, identifier: int, body: Command, request: Request):
        with work_transaction(settings) as cursor:
            actor, member = owner_managed_account(cursor, request, store, identifier)
            if member["role"] != "manager":
                raise HTTPException(404)
            reserve_access_command(cursor, actor, "mfa_reset", store, identifier, body)
            reset_manager_mfa(cursor, request, actor.id, member["user_id"])
            result = {"mode": MODE, "reset": True}
            save_receipt(cursor, actor, body.request_key, result)
            return result

    @app.post("/api/work/stores/{store}/memberships/{identifier}/mfa-enrollment", dependencies=[Depends(require_origin)])
    def authorize_manager(store: Slug, identifier: int, request: Request):
        with work_transaction(settings) as cursor:
            actor, member = owner_managed_account(cursor, request, store, identifier)
            if member["role"] != "manager" or not member["enabled"]:
                raise HTTPException(404)
            code = issue_enrollment(cursor, member["user_id"], "manager", request.state.request_id, issuer=actor.id)
        return {"mode": MODE, "enrollment_code": code}

    @app.post("/api/work/stores/{store}/memberships/{identifier}/primary", dependencies=[Depends(require_origin)])
    def confirm_primary(store: Slug, identifier: int, body: AccessReason, request: Request):
        with work_transaction(settings) as cursor:
            actor = resolve(cursor,request)
            require_store(cursor,actor,store,lock=True)
            if actor.role != "owner":
                raise HTTPException(403)
            member, locked = lock_managed_membership(cursor,store,identifier)
            if member["role"] != "employee" or not member["enabled"] or member["active"] not in (0, 1):
                raise HTTPException(409)
            previous = open_primary_assignment(cursor,member["employee_id"])
            if previous:
                if previous["membership_id"] != identifier or not previous["is_current"]:
                    raise HTTPException(409)
            else:
                if has_assignment_history(cursor, member["employee_id"]):
                    raise HTTPException(409)
                cursor.execute("SELECT UTC_TIMESTAMP(6) AS confirmed_at")
                confirmed_at = cursor.fetchone()["confirmed_at"]
                cursor.execute("""INSERT INTO employment_assignments
                    (membership_id,employee_id,user_id,store_id,confirmed_at,effective_from,start_basis,approved_by)
                    VALUES (%s,%s,%s,%s,%s,NULL,'LEGACY_UNKNOWN',%s)""",
                    (identifier,member["employee_id"],member["user_id"],store,confirmed_at,actor.id))
                audit(cursor,actor,store,"confirm_primary_store",
                      {"membership":identifier,"primary_confirmed":False},
                      {"membership":identifier,"employee_id":member["employee_id"],"store_id":store,
                       "confirmed_at":confirmed_at.replace(tzinfo=timezone.utc).isoformat(),
                       "effective_from":None,"start_basis":"LEGACY_UNKNOWN",
                       "primary_confirmed":True,"request_id":request.state.request_id},body.reason)
                if member["active"] and len(locked) > 1:
                    audit_revocation(cursor, actor, store, member["user_id"], "confirm_primary_store",
                                     body.reason, request.state.request_id)
            return {"mode": MODE, "primary_confirmed": True}

    @app.post("/api/work/stores/{store}/memberships/{identifier}", dependencies=[Depends(require_origin)])
    def change_membership(store: Slug, identifier: int, body: ChangeMembership, request: Request):
        with work_transaction(settings) as cursor:
            actor = resolve(cursor,request)
            require_store(cursor,actor,store,lock=True)
            if actor.role != "owner":
                raise HTTPException(403)
            member, locked = lock_managed_membership(cursor,store,identifier)
            reserve_access_command(cursor, actor, "permission_change", store, identifier, body)
            if member["role"] == "employee":
                require_employee_access_change(cursor, member, locked, active=body.active)
            before = bool(member["active"])
            if body.active != before:
                if body.active:
                    require_membership_restore(member,locked)
                cursor.execute("UPDATE store_memberships SET active=%s WHERE id=%s", (body.active,identifier))
                target = member["user_id"]
                request_id = request.state.request_id
                count = audit_revocation(cursor, actor, store, target, "permission_change", body.reason, request_id)
                audit(cursor,actor,store,"permission_change",
                      {"user_id": target, "membership": identifier, "active": before},
                      {"user_id": target, "membership": identifier, "active": body.active,
                       "sessions_revoked": count, "request_id": request_id, "request_key": body.request_key}, body.reason)
            result = {"mode": MODE, "active": body.active}
            save_receipt(cursor, actor, body.request_key, result)
            return result
