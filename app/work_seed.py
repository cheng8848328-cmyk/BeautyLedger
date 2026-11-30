"""Load only synthetic identities and service options into an empty isolated work schema."""

import json
import os
from pathlib import Path
import secrets

from .work_auth import digest_password
from .work_db import DatabaseUnavailable, WorkSettings, work_transaction


def seed(settings, passwords):
    fixture = json.loads(Path(__file__).with_name("fixtures").joinpath("v2-ledgers.json").read_text(encoding="utf-8"))
    accounts = [("demo-owner", "owner", None, [s["id"] for s in fixture]),
                ("demo-manager", "manager", None, ["joo-chiat"])]
    for store in fixture:
        for employee in store["employees"]:
            accounts.append(("demo-" + employee["id"], "employee", employee["id"], [store["id"]]))
    required = {name for name, _, _, _ in accounts}
    if (not isinstance(passwords, dict) or set(passwords) != required
            or any(not isinstance(value, str) or not 15 <= len(value) <= 128 for value in passwords.values())
            or len(set(passwords.values())) != len(required)):
        raise ValueError("每个合成账号必须显式提供不同的随机口令。")
    encoded = []
    for name, role, employee_id, stores in accounts:
        salt = secrets.token_bytes(16)
        encoded.append((name, role, employee_id, salt, digest_password(passwords[name], salt), stores))
    with work_transaction(settings) as cursor:
        cursor.execute("SELECT id FROM users LIMIT 1 FOR UPDATE")
        if cursor.fetchone():
            raise ValueError("合成数据已存在，拒绝覆盖。")
        cursor.executemany("INSERT INTO roles(role) VALUES (%s)", [(role,) for role in ("owner", "manager", "employee")])
        for store in fixture:
            cursor.execute("INSERT INTO stores VALUES (%s,%s)", (store["id"], store["name"]))
            cursor.executemany("INSERT INTO employees VALUES (%s,%s)", [(e["id"], e["name"]) for e in store["employees"]])
            cursor.executemany("INSERT INTO work_services(store_id,id,name,list_price_cents) VALUES (%s,%s,%s,%s)", [
                (store["id"], "care-60", "演示全身护理", 6800), (store["id"], "scalp-60", "演示头部护理", 8500),
            ])
        for name, role, employee_id, salt, digest, stores in encoded:
            cursor.execute("""INSERT INTO users(username,role,employee_id,password_salt,password_hash)
                VALUES (%s,%s,%s,%s,%s)""", (name, role, employee_id, salt, digest))
            user_id = cursor.lastrowid
            cursor.executemany("INSERT INTO store_memberships(user_id,store_id) VALUES (%s,%s)",
                               [(user_id, store) for store in stores])


if __name__ == "__main__":
    try:
        seed(WorkSettings.from_environ(migration=True), json.loads(os.environ.get("BL1_SEED_PASSWORDS", "{}")))
    except (DatabaseUnavailable, ValueError) as error:
        raise SystemExit(str(error)) from None
    print("Synthetic accounts, stores and services ready.")
