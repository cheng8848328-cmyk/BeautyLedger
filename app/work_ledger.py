"""Store-scoped service record commands and read-only review queries."""

from datetime import date, datetime, timezone
from hashlib import sha256
import json
from uuid import uuid4
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StringConstraints, field_validator

from .work_auth import require_origin, require_store, resolve, staff_at
from .work_db import MODE, work_transaction


Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,31}$")]
WorkID = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
Cents = Annotated[StrictInt, Field(ge=0, le=999999999)]
RECORD_COLUMNS = """SELECT r.id,r.business_date,r.service_id,r.service_name,r.original_price_cents,r.amount_cents,
    r.discount_cents,r.gift_reason,r.booking_reference,r.note,r.status,r.revision,r.employee_id,
    r.second_employee_id,r.created_at,r.updated_at,r.submitted_at,e.name AS employee_name,
    second.name AS second_employee_name,u.username AS created_by, r.membership_id
    FROM service_records r JOIN employees e ON e.id=r.employee_id
    JOIN users u ON u.id=r.created_by JOIN store_memberships m ON m.id=r.membership_id
    LEFT JOIN employees second ON second.id=r.second_employee_id"""


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    request_key: WorkID


class Draft(Command):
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


class SubmitDraft(Command):
    revision: Annotated[StrictInt, Field(ge=1, le=4294967294)]


class ChangeMembership(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    active: bool = Field(strict=True)
    reason: Annotated[str, StringConstraints(min_length=1,max_length=240)]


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


def record_for(cursor, store, identifier, actor, member, *, lock=False):
    scope, values = record_scope(actor, member)
    cursor.execute(RECORD_COLUMNS + " WHERE r.store_id=%s AND r.id=%s AND " + scope
                   + (" FOR UPDATE OF r" if lock else ""), (store, identifier, *values))
    row = cursor.fetchone()
    if row is None:
        raise HTTPException(404)
    return public_record(row)


def record_scope(actor, member):
    if actor.role == "employee":
        return "r.membership_id=%s AND r.created_by=%s AND r.employee_id=%s", (member["membership_id"],actor.id,actor.employee_id)
    return ("r.status='pending_review'" + (" AND m.active=1 AND u.enabled=1" if actor.role == "manager" else "")), ()


def audit(cursor, actor, store, operation, before, after, reason, identifier=None):
    cursor.execute("""INSERT INTO record_audit_logs(record_id,actor_id,role,store_id,operation,old_values,new_values,reason)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""", (identifier, actor.id, actor.role, store, operation,
        json.dumps(before, ensure_ascii=False) if before is not None else None,
        json.dumps(after, ensure_ascii=False), reason))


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


def write_record(settings, request, store, body, operation, identifier=None):
    with work_transaction(settings) as cursor:
        actor = resolve(cursor, request, lock=True)
        member = require_store(cursor, actor, store, lock=True)
        if actor.role != "employee":
            raise HTTPException(403)
        content = json.dumps([operation, store, member["membership_id"], identifier,
                              body.model_dump(exclude={"request_key"})], sort_keys=True)
        digest = sha256(content.encode()).digest()
        cursor.execute("""INSERT INTO record_requests(actor_id,request_key,request_hash) VALUES (%s,%s,%s)
            ON DUPLICATE KEY UPDATE receipt=receipt""", (actor.id,body.request_key,digest))
        cursor.execute("SELECT request_hash,receipt FROM record_requests WHERE actor_id=%s AND request_key=%s FOR UPDATE",
                       (actor.id,body.request_key))
        replay = cursor.fetchone()
        if replay["request_hash"] != digest:
            raise HTTPException(409)
        if replay["receipt"] is not None:
            return json.loads(replay["receipt"])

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
                    discount_cents,gift_reason,booking_reference,note,status,created_by,updated_by)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'draft',%s,%s)""",
                    (identifier,store,member["membership_id"],actor.employee_id,*values,actor.id,actor.id))
        after = record_for(cursor,store,identifier,actor,member)
        reasons = {"create_draft":"员工保存草稿", "edit_draft":"员工修改草稿", "submit":"员工提交审核"}
        audit(cursor,actor,store,operation,before,after,reasons[operation],identifier)
        result = {"mode": MODE, "record": after}
        cursor.execute("UPDATE record_requests SET receipt=%s WHERE actor_id=%s AND request_key=%s",
                       (json.dumps(result,ensure_ascii=False),actor.id,body.request_key))
        return result


def register_work_ledger(app, settings):
    @app.get("/api/work/stores/{store}/options")
    def options(store: Slug, request: Request):
        with work_transaction(settings) as cursor:
            actor = resolve(cursor, request)
            require_store(cursor, actor, store)
            if actor.role != "employee":
                raise HTTPException(403)
            cursor.execute("SELECT id,name,list_price_cents FROM work_services WHERE store_id=%s AND active=1 ORDER BY name,id", (store,))
            services = cursor.fetchall()
            people = staff_at(cursor, store)
            return {"mode": MODE, "services": services, "employee": next((p["name"] for p in people if p["id"] == actor.employee_id), ""),
                    "colleagues": [p for p in people if p["id"] != actor.employee_id]}

    @app.get("/api/work/stores/{store}/records")
    def records(store: Slug, request: Request, day: date):
        if day.year < 1000:
            raise HTTPException(422)
        with work_transaction(settings) as cursor:
            actor = resolve(cursor, request)
            member = require_store(cursor, actor, store)
            scope, values = record_scope(actor,member)
            cursor.execute(RECORD_COLUMNS + " WHERE r.store_id=%s AND r.business_date=%s AND " + scope
                           + " ORDER BY r.created_at DESC,r.id", (store,day,*values))
            return {"mode": MODE, "records": [public_record(row) for row in cursor.fetchall()]}

    @app.get("/api/work/stores/{store}/records/{identifier}")
    def detail(store: Slug, identifier: WorkID, request: Request):
        with work_transaction(settings) as cursor:
            actor = resolve(cursor, request)
            member = require_store(cursor, actor, store)
            return {"mode": MODE, "record": record_for(cursor,store,identifier,actor,member)}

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
            cursor.execute("""SELECT m.id,u.username,u.role,m.active FROM store_memberships m JOIN users u ON u.id=m.user_id
                WHERE m.store_id=%s AND u.role IN ('employee','manager') ORDER BY u.username,m.id""", (store,))
            return {"mode": MODE, "memberships": cursor.fetchall()}

    @app.post("/api/work/stores/{store}/memberships/{identifier}", dependencies=[Depends(require_origin)])
    def change_membership(store: Slug, identifier: int, body: ChangeMembership, request: Request):
        with work_transaction(settings) as cursor:
            actor = resolve(cursor,request,lock=True)
            require_store(cursor,actor,store,lock=True)
            if actor.role != "owner":
                raise HTTPException(403)
            cursor.execute("""SELECT m.id,m.user_id,m.active,u.role,u.enabled FROM store_memberships m JOIN users u ON u.id=m.user_id
                WHERE m.id=%s AND m.store_id=%s AND u.role IN ('employee','manager') FOR UPDATE OF m FOR SHARE OF u""", (identifier,store))
            member = cursor.fetchone()
            if not member:
                raise HTTPException(404)
            before = bool(member["active"])
            if body.active != before:
                if body.active:
                    if not member["enabled"]:
                        raise HTTPException(409)
                    cursor.execute("""SELECT id FROM store_memberships WHERE user_id=%s AND active=1
                        AND (%s='employee' OR store_id=%s) FOR UPDATE""", (member["user_id"],member["role"],store))
                    if cursor.fetchone():
                        raise HTTPException(409)
                cursor.execute("UPDATE store_memberships SET active=%s WHERE id=%s", (body.active,identifier))
                audit(cursor,actor,store,"change_access",{"membership":identifier,"active":before},
                      {"membership":identifier,"active":body.active},body.reason)
            return {"mode": MODE, "active": body.active}
