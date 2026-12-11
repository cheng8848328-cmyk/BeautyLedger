"""Operator-owned recovery records stored outside the MySQL backup."""

from datetime import datetime, timezone
from contextlib import contextmanager
from hashlib import sha256
import json
import os
import re
from tempfile import NamedTemporaryFile
from uuid import uuid4

from .work_migrations import CONTROL_SHAPES, MigrationError


def fingerprint(value):
    return sha256(json.dumps(value, default=str, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def target(identity):
    server, port, database, _, marker = identity
    return fingerprint([server, port, database, marker])


def catalog_fingerprint(migrations):
    return fingerprint([item.identity for item in migrations])


def _filesystem_path(path):
    if os.name != "nt" or len(str(path)) < 240:
        return path
    prefix = os.sep * 2 + "?" + os.sep
    name = os.path.normpath(path)
    if name.startswith(prefix):
        return path.__class__(name)
    if name.startswith(os.sep * 2):
        return path.__class__(prefix + "UNC" + os.sep + name[2:])
    return path.__class__(prefix + name)


def _read(path):
    with _filesystem_path(path).open("rb") as stream:
        return json.loads(stream.read(8193))


def _publish(path, value):
    path = _filesystem_path(path)
    temp_path = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temp_path = path.parent / os.path.basename(stream.name)
            if os.name == "posix":
                os.fchmod(stream.fileno(), 0o640)
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "nt":
            from ctypes import WinDLL, WinError, get_last_error
            from ctypes.wintypes import DWORD, LPCWSTR
            move = WinDLL("kernel32", use_last_error=True).MoveFileExW
            move.argtypes = [LPCWSTR, LPCWSTR, DWORD]
            if not move(str(temp_path), str(path), 0x1 | 0x8):
                raise WinError(get_last_error())
        else:
            temp_path.replace(path)
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def directory(path):
    if path is None or not path.is_absolute():
        raise MigrationError("An absolute Operator-owned restore directory is required.")
    return path


def current_record(path, identity):
    try:
        record = _read(directory(path) / "current.json")
        generation = record["generation"]
        if not re.fullmatch(r"[a-f0-9]{32}", generation) or record["target"] != target(identity):
            raise ValueError
        return record
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise MigrationError("Restore generation is missing, invalid or for a different database.") from error


def current(path, identity):
    return current_record(path, identity)["generation"]


@contextmanager
def writer(path):
    with (directory(path) / "operator.lock").open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                from msvcrt import LK_NBLCK, LK_UNLCK, locking
                locking(handle.fileno(), LK_NBLCK, 1)
                unlock = lambda: locking(handle.fileno(), LK_UNLCK, 1)
            else:
                from fcntl import LOCK_EX, LOCK_NB, LOCK_UN, flock
                flock(handle.fileno(), LOCK_EX | LOCK_NB)
                unlock = lambda: flock(handle.fileno(), LOCK_UN)
        except OSError as error:
            raise MigrationError("A restore has exclusive access to this target.") from error
        try:
            yield
        finally:
            unlock()


def begin(path, identity):
    with writer(path):
        if (path / "current.json").exists():
            old = _read(path / "current.json")
            if "restore" in old:
                raise MigrationError("Use the restore executor to replace the current restore operation.")
        generation = uuid4().hex
        _publish(path / "current.json", {"generation": generation, "target": target(identity)})
        return generation


def record_import(path, identity, archive):
    generation = uuid4().hex
    _publish(path / "current.json", {
        "generation": generation, "target": target(identity),
        "restore": {"stage": "held", "archive": archive, "operator": identity[3],
                    "started_utc": datetime.now(timezone.utc).isoformat()},
    })
    record = current_record(path, identity)
    if record["generation"] != generation or record["restore"]["stage"] != "held":
        raise MigrationError("The restore hold could not be confirmed.")
    return record


def imported(path, identity, record):
    if current_record(path, identity) != record:
        raise MigrationError("Restore hold changed during import.")
    result = {**record, "restore": {**record["restore"], "stage": "imported",
                                    "imported_utc": datetime.now(timezone.utc).isoformat()}}
    _publish(path / "current.json", result)


def require_approval_operation(path, identity, operation):
    record = current_record(path, identity)
    restore = record.get("restore")
    if (restore and (restore["stage"] != "imported" or operation != record["generation"])) or (operation and not restore):
        raise MigrationError("Restore approval requires a completed import and its current operation ID.")
    return record["generation"]


def approve(path, identity, generation, migrations, state, grants):
    if current(path, identity) != generation:
        raise MigrationError("Restore generation changed during verification.")
    record = {"target": target(identity), "generation": generation, "history": fingerprint(state.applied),
              "catalog": catalog_fingerprint(migrations), "grants": grants, "operator": identity[3],
              "approved_utc": datetime.now(timezone.utc).isoformat()}
    _publish(path / f"approved-{generation}.json", record)


def approval(path, identity, migrations, state):
    try:
        current_state = current_record(path, identity)
        if current_state.get("restore", {}).get("stage", "imported") != "imported":
            raise MigrationError("The restore import has not completed.")
        generation = current_state["generation"]
        record = _read(path / f"approved-{generation}.json")
        grants = record["grants"][identity[3]]
        if (record["target"] != target(identity) or record["generation"] != generation
                or record["history"] != fingerprint(state.applied)
                or record["catalog"] != catalog_fingerprint(migrations)
                or not re.fullmatch(r"[a-f0-9]{64}", grants)
                or current(path, identity) != generation):
            raise ValueError
        return generation, grants
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise MigrationError("Fresh Operator recovery approval is required.") from error


def runtime_grants(cursor):
    cursor.execute("SELECT CURRENT_ROLE() AS active_roles")
    if cursor.fetchone()["active_roles"] != "NONE":
        raise MigrationError("Restore approval requires directly auditable Runtime grants.")
    cursor.execute("SHOW GRANTS")
    return fingerprint(sorted(next(iter(row.values())) for row in cursor.fetchall()))


def restore_role_grants(cursor, database, role, tables):
    """Check the actual direct grants used by the executor and its approver."""
    cursor.execute("SELECT CURRENT_ROLE() AS active_roles")
    if cursor.fetchone()["active_roles"] != "NONE":
        raise MigrationError("Restore roles require directly auditable grants.")
    cursor.execute("SHOW GRANTS")
    grants = [next(iter(row.values())) for row in cursor.fetchall()]
    schema = f"`{database}`"
    allowed = {"*.*": {"USAGE"}, f"{schema}.*": {"SELECT"}}
    if role == "importer":
        allowed.update({f"{schema}.`{table}`": {"INSERT", "DELETE"} for table in tables})
    elif role == "runtime":
        allowed.update({f"{schema}.`{table}`": {"SELECT", "INSERT", "UPDATE", "DELETE"}
                        for table in tables if table not in CONTROL_SHAPES})
    else:
        allowed[f"{schema}.`phase1_migration_state`"] = {"UPDATE (mode,updated_at)"}
    for grant in grants:
        prefix, on, target_and_user = grant.partition(" ON ")
        scope, to, user = target_and_user.partition(" TO ")
        privileges = prefix.removeprefix("GRANT ").strip()
        if not on or not to or not prefix.startswith("GRANT ") or " WITH " in user or scope not in allowed:
            raise MigrationError("Restore identity has grants outside its approved scope.")
        if role == "approver" and privileges.startswith("UPDATE (") and privileges.endswith(")"):
            names = privileges[8:-1]
            if {name.strip("` ") for name in names.split(",")} == {"mode", "updated_at"}:
                privileges = "UPDATE (mode,updated_at)"
        if role == "runtime":
            privileges = re.sub(r" \([^()]+\)", "", privileges)
        if (privileges not in allowed[scope] and
                not {name.strip() for name in privileges.split(",")} <= allowed[scope]):
            raise MigrationError("Restore identity has grants outside its approved scope.")
