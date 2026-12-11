"""Explicit MySQL configuration, test identity and checked transactions."""

import argparse
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
from threading import Event, Lock, Timer
from time import monotonic, sleep
from urllib.parse import urlsplit

import pymysql
from pymysql.cursors import DictCursor

from . import work_restore
from .work_migrations import (
    MIGRATIONS, MigrationError, _verify_applied_schema, acquire_writer, apply_migrations,
    enter_maintenance, load_migrations, lock_migrations, read_status, verify_control_schema, verify_migrations,
)

MODE = "WORK_LEDGER"
HOST = "127.0.0.1"
TEST_ENV = "work-test"
TEST_DATABASE = "beautyledger_test"
SERVER_UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
RECOVERY_DEADLINE = 25
RECOVERY_LOCK_WAIT = 3
CANCELLATION_CONFIRMATION = 4


class TestDatabaseConfigurationError(ValueError):
    """The destructive test entry point was given an unapproved target."""


class _RuntimeConnections:
    """Retain a small set of exclusive connections and their own verification evidence."""

    def __init__(self):
        self.lock = Lock()
        self.idle = deque()
        self.generation = 0

    def take(self):
        with self.lock:
            entry = self.idle.pop() if self.idle else (None, None)
            return self.generation, entry

    def put(self, generation, connection, verified):
        with self.lock:
            if generation == self.generation and len(self.idle) < 8:
                self.idle.append((connection, verified))
                return
        if connection.open:
            connection.close()

    def discard(self):
        with self.lock:
            self.generation += 1
            idle, self.idle = self.idle, deque()
        for connection, _ in idle:
            if connection.open:
                connection.close()


def _safe_database_name(name):
    return name if re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,63}", name) else "<missing or invalid>"


@dataclass(frozen=True)
class WorkSettings:
    environment: str
    database: str
    port: int
    username: str
    password: str = field(repr=False)
    ca: Path
    marker: str = field(repr=False)
    origin: str
    session_seconds: int = 3600
    test_server_uuid: str | None = None
    restore_directory: Path | None = None
    _connections: _RuntimeConnections = field(default_factory=_RuntimeConnections, init=False, compare=False, repr=False)

    def __post_init__(self):
        expected = {"work-development": "beautyledger_dev", TEST_ENV: TEST_DATABASE}
        if self.environment == TEST_ENV:
            self.require_synthetic_test()
        address = urlsplit(self.origin)
        if (expected.get(self.environment) != self.database or self.database not in expected.values()
                or not 1024 <= self.port <= 65535 or self.port == 3306
                or not re.fullmatch(r"bl1_[a-z_]+", self.username) or not self.password.strip()
                or not self.ca.is_file() or not re.fullmatch(r"[a-f0-9]{32}", self.marker)
                or address.hostname != HOST or address.port is None
                or self.origin != f"https://{HOST}:{address.port}" or self.session_seconds < 1):
            if self.environment == TEST_ENV:
                raise TestDatabaseConfigurationError(
                    "Invalid synthetic database connection settings. Check BL1_TEST_MYSQL_* and BL1_TEST_WORK_ORIGIN.")
            raise ValueError("请提供完整的本机隔离记工配置及证书。")

    def require_synthetic_test(self):
        if self.environment != TEST_ENV or self.database != TEST_DATABASE:
            raise TestDatabaseConfigurationError(
                f"Refusing destructive tests for database={_safe_database_name(self.database)}. "
                f"Set BL1_ENV={TEST_ENV} and BL1_TEST_MYSQL_DATABASE={TEST_DATABASE}.")
        if not self.test_server_uuid or not SERVER_UUID.fullmatch(self.test_server_uuid):
            raise TestDatabaseConfigurationError("Set BL1_TEST_MYSQL_SERVER_UUID to the approved test instance UUID.")

    @classmethod
    def from_test_environ(cls, *, migration=False):
        environment = os.environ.get("BL1_ENV", "")
        database = os.environ.get("BL1_TEST_MYSQL_DATABASE", "")
        if environment != TEST_ENV or (database and database != TEST_DATABASE):
            raise TestDatabaseConfigurationError(
                f"Refusing destructive tests for database={_safe_database_name(database)}. "
                f"Set BL1_ENV={TEST_ENV} and BL1_TEST_MYSQL_DATABASE={TEST_DATABASE}.")
        account = "BL1_TEST_MIGRATION_" if migration else "BL1_TEST_MYSQL_"
        keys = ("BL1_TEST_MYSQL_DATABASE", "BL1_TEST_MYSQL_PORT", account + "USER", account + "PASSWORD",
                "BL1_TEST_MYSQL_CA", "BL1_TEST_DB_MARKER", "BL1_TEST_WORK_ORIGIN", "BL1_TEST_MYSQL_SERVER_UUID")
        values = [os.environ.get(key, "") for key in keys]
        missing = [key for key, value in zip(keys, values) if not value.strip()]
        if missing:
            raise TestDatabaseConfigurationError("Missing explicit synthetic database settings: " + ", ".join(missing))
        database, port, user, password, ca, marker, origin, server_uuid = values
        if not re.fullmatch(r"[0-9]{1,5}", port):
            raise TestDatabaseConfigurationError("BL1_TEST_MYSQL_PORT must be the explicit test instance port.")
        try:
            return cls(environment, database, int(port), user, password, Path(ca), marker, origin,
                       test_server_uuid=server_uuid.lower(), restore_directory=_restore_directory())
        except TestDatabaseConfigurationError:
            raise
        except ValueError:
            raise TestDatabaseConfigurationError("Invalid BL1_TEST_WORK_ORIGIN for the isolated test instance.") from None

    @classmethod
    def from_environ(cls, *, migration=False):
        if os.environ.get("BL1_ENV") == TEST_ENV:
            return cls.from_test_environ(migration=migration)
        account = "BL1_MIGRATION_" if migration else "BL1_MYSQL_"
        return cls(os.environ.get("BL1_ENV", ""), os.environ.get("BL1_MYSQL_DATABASE", ""),
                   int(os.environ.get("BL1_MYSQL_PORT", "0")), os.environ.get(account + "USER", ""),
                   os.environ.get(account + "PASSWORD", ""), Path(os.environ.get("BL1_MYSQL_CA", "")),
                   os.environ.get("BL1_DB_MARKER", ""), os.environ.get("BL1_WORK_ORIGIN", ""),
                   restore_directory=_restore_directory())


def _restore_directory():
    value = os.environ.get("BL1_RESTORE_DIRECTORY")
    return Path(value) if value else None


class DatabaseUnavailable(RuntimeError):
    """Fixed application error without credentials or SQL text."""


def connect(settings, *, recovery=False):
    return pymysql.connect(host=HOST, port=settings.port, user=settings.username,
                           password=settings.password, database=settings.database, charset="utf8mb4",
                           ssl_ca=str(settings.ca), ssl_verify_cert=True, ssl_verify_identity=True,
                           connect_timeout=3, read_timeout=8 if recovery else 5, write_timeout=5,
                           cursorclass=DictCursor, autocommit=False,
                           init_command="SET time_zone = '+00:00'")


def check_scope(cursor, settings):
    cursor.execute("""SELECT VERSION() AS server_version, DATABASE() AS database_name,
        @@server_uuid AS server_uuid, @@port AS port, CURRENT_USER() AS account""")
    current = cursor.fetchone()
    if (not re.match(r"^8\.4\.\d+(?:$|-)", current["server_version"])
            or current["database_name"] != settings.database
            or current["account"].partition("@")[0] != settings.username):
        if settings.environment == TEST_ENV:
            raise DatabaseUnavailable("Unapproved synthetic database identity.")
        raise DatabaseUnavailable("需要专用 MySQL 8.4 隔离库。")
    if settings.environment == TEST_ENV:
        if current["server_uuid"] != settings.test_server_uuid or current["port"] != settings.port:
            raise DatabaseUnavailable(
                f"Unapproved synthetic database identity: database={settings.database}. "
                "Check BL1_TEST_MYSQL_SERVER_UUID, port and account.")
    cursor.execute("SELECT marker FROM phase1_scope WHERE id=1")
    if cursor.fetchone() != {"marker": settings.marker}:
        raise DatabaseUnavailable(f"Database isolation marker mismatch: database={settings.database}.")
    return (current["server_uuid"], current["port"], current["database_name"], current["account"], settings.marker)


@contextmanager
def _verified_work_transaction(settings, *, reuse=False, force_schema=False, require_approval=True):
    pool = settings._connections if reuse else None
    generation, (connection, previous) = pool.take() if pool else (None, (None, None))
    verified = None
    reusable = False
    try:
        if connection is None or not connection.open:
            connection, previous = connect(settings), None
        with connection.cursor() as cursor:
            identity = check_scope(cursor, settings)
            # The shared lock stays on this connection through the business commit.
            gate = acquire_writer(cursor)
            migrations = load_migrations()
            state = read_status(cursor, migrations, state=gate)
            if state.pending:
                raise DatabaseUnavailable("记工数据库存在未完成的迁移。")
            # Verification belongs to this live socket and this committed gate/history snapshot.
            approval = work_restore.approval(settings.restore_directory, identity, migrations, state) if require_approval else None
            proof = (identity, gate["updated_at"], tuple(tuple(row.items()) for row in state.applied), approval)
            if force_schema or proof != previous:
                try:
                    verify_control_schema(cursor, state)
                    _verify_applied_schema(cursor, migrations)
                    if approval and work_restore.runtime_grants(cursor) != approval[1]:
                        raise MigrationError("Runtime grants changed after Operator recovery approval.")
                except MigrationError as error:
                    raise DatabaseUnavailable(str(error)) from error
            if approval and work_restore.current(settings.restore_directory, identity) != approval[0]:
                raise MigrationError("Restore generation changed during Runtime verification.")
            verified = proof
            try:
                yield cursor, state
            except BaseException:
                connection.rollback()
                reusable = True
                raise
            else:
                connection.commit()
                reusable = True
    except (MigrationError, OSError, UnicodeError) as error:
        raise DatabaseUnavailable("记工数据库迁移历史或文件校验失败。") from error
    except pymysql.MySQLError as error:
        reusable = False
        raise DatabaseUnavailable("暂时无法读取或保存记工数据。") from error
    finally:
        if pool and verified is None:
            pool.discard()
        if connection is not None and connection.open:
            if pool and reusable:
                pool.put(generation, connection, verified)
            else:
                connection.close()


@contextmanager
def work_transaction(settings):
    with _verified_work_transaction(settings, reuse=True) as (cursor, _):
        yield cursor


def verify_work_database(settings):
    with _verified_work_transaction(settings, reuse=True) as (_, state):
        return state


def close_work_connections(settings):
    settings._connections.discard()


def verify_test_database(settings):
    settings.require_synthetic_test()
    with _verified_work_transaction(settings, reuse=True, force_schema=True) as (_, state):
        return state


@contextmanager
def synthetic_test_transaction(settings):
    settings.require_synthetic_test()
    # Verify the actual server, schema and marker on this same connection before the fixture.
    with _verified_work_transaction(settings, require_approval=False) as (cursor, _):
        yield cursor


def _recovery_accounts(settings):
    runtime = WorkSettings.from_environ()
    if (settings.username == runtime.username or
            (settings.database, settings.port, settings.ca, settings.marker, settings.restore_directory)
            != (runtime.database, runtime.port, runtime.ca, runtime.marker, runtime.restore_directory)):
        raise MigrationError("Recovery requires separate Operator and Runtime accounts for the same target.")
    work_restore.directory(settings.restore_directory)
    return runtime


def migration_restore_begin(settings):
    _recovery_accounts(settings)
    try:
        with connect(settings) as connection, connection.cursor() as cursor:
            identity = check_scope(cursor, settings)
            if identity[3].partition("@")[0] != settings.username:
                raise MigrationError("Recovery Operator account identity mismatch.")
            return work_restore.begin(settings.restore_directory, identity)
    except (OSError, pymysql.MySQLError) as error:
        raise DatabaseUnavailable("Could not record the restore hold.") from error


def _cancel_recovery(connection, session_id):
    with connection.cursor() as cursor:
        try:
            cursor.execute("KILL CONNECTION %s", (session_id,))
        except pymysql.MySQLError as error:
            if error.args[0] != 1094:
                raise
        until = monotonic() + CANCELLATION_CONFIRMATION
        while monotonic() < until:
            cursor.execute("SHOW PROCESSLIST")
            if all(row["Id"] != session_id for row in cursor.fetchall()):
                return
            sleep(.05)
        raise DatabaseUnavailable("Recovery session termination could not be confirmed.")


@contextmanager
def _recovery_connection(settings):
    with connect(settings, recovery=True) as connection, connect(settings, recovery=True) as canceller:
        with connection.cursor() as cursor, canceller.cursor() as observer:
            cursor.execute("SELECT @@server_uuid AS uuid, CURRENT_USER() AS account")
            observer.execute("SELECT @@server_uuid AS uuid, CURRENT_USER() AS account")
            identity = cursor.fetchone()
            if identity != observer.fetchone() or identity["account"].partition("@")[0] != settings.username:
                raise MigrationError("Recovery session and cancellation account identity mismatch.")
            cursor.execute("SET SESSION lock_wait_timeout=%s, SESSION innodb_lock_wait_timeout=%s",
                           (RECOVERY_LOCK_WAIT, RECOVERY_LOCK_WAIT))
        expired = Event()
        cancelled = Event()
        cancellation_lock = Lock()
        session_id = connection.thread_id()
        deadline = monotonic() + RECOVERY_DEADLINE

        def cancel():
            with cancellation_lock:
                if not cancelled.is_set():
                    _cancel_recovery(canceller, session_id)
                    cancelled.set()

        def watchdog():
            expired.set()
            try:
                cancel()
            except (pymysql.MySQLError, DatabaseUnavailable):
                # The owner retries cancellation and reports failure to confirm it.
                pass

        def checkpoint():
            if expired.is_set() or monotonic() >= deadline:
                expired.set()
                raise DatabaseUnavailable("Recovery verification deadline expired.")

        timer = Timer(RECOVERY_DEADLINE, watchdog)
        timer.start()
        try:
            yield connection, checkpoint
            checkpoint()
        except BaseException as error:
            code = error.args[0] if isinstance(error, pymysql.MySQLError) else None
            if expired.is_set() or code in (1205, 1317, 2013):
                try:
                    cancel()
                except (pymysql.MySQLError, DatabaseUnavailable) as cancel_error:
                    raise DatabaseUnavailable("Recovery session termination could not be confirmed.") from cancel_error
                if expired.is_set() or code in (1205, 1317):
                    raise DatabaseUnavailable(f"Recovery verification timed out (MySQL {code or 1317}).") from error
            raise
        finally:
            timer.cancel()
            timer.join()


def _verify_recovery(settings, directory, restore_operation=None):
    runtime = _recovery_accounts(settings)
    migrations = load_migrations(directory)
    with _recovery_connection(settings) as (connection, checkpoint), connection.cursor() as cursor:
        check_scope(cursor, settings)
        lock_migrations(cursor, settings.database)
        connection.rollback()
        identity = check_scope(cursor, settings)
        generation = work_restore.require_approval_operation(settings.restore_directory, identity, restore_operation)
        if restore_operation:
            work_restore.restore_role_grants(cursor, settings.database, "approver", ())
        grants = {}

        def verify_approval_inputs():
            checkpoint()
            if work_restore.current(settings.restore_directory, identity) != generation:
                raise MigrationError("Restore generation changed during verification.")
            if not grants:
                with connect(runtime) as runtime_connection, runtime_connection.cursor() as runtime_cursor:
                    runtime_identity = check_scope(runtime_cursor, runtime)
                    if work_restore.target(identity) != work_restore.target(runtime_identity):
                        raise MigrationError("Runtime and Operator recovery targets differ.")
                    if restore_operation:
                        tables = {table for migration in migrations for table in migration.after}
                        work_restore.restore_role_grants(runtime_cursor, runtime.database, "runtime", tables)
                    grants[runtime_identity[3]] = work_restore.runtime_grants(runtime_cursor)
                grants[identity[3]] = work_restore.runtime_grants(cursor)
                checkpoint()
        status = verify_migrations(connection, cursor, migrations, checkpoint=verify_approval_inputs)
        verify_approval_inputs()
        work_restore.approve(settings.restore_directory, identity, generation, migrations, status, grants)
        return status


def _migration_run(settings, directory, *, command, adopt_legacy=False, restore_operation=None):
    try:
        if command == "verify":
            return _verify_recovery(settings, directory, restore_operation)
        migrations = load_migrations(directory)
        with connect(settings) as connection, connection.cursor() as cursor:
            check_scope(cursor, settings)
            if command != "status":
                lock_migrations(cursor, settings.database)
                # Read a fresh history snapshot after acquiring the session lock.
                connection.rollback()
                check_scope(cursor, settings)
                if command == "maintenance":
                    return enter_maintenance(connection, cursor, migrations, adopt_legacy=adopt_legacy)
                return apply_migrations(connection, cursor, migrations)
            return read_status(cursor, migrations)
    except pymysql.MySQLError as error:
        raise DatabaseUnavailable(f"Migration database access failed (MySQL {error.args[0]}).") from error
    except (OSError, UnicodeError) as error:
        raise MigrationError("The local migration files could not be read.") from error


def migration_status(settings, *, directory=MIGRATIONS):
    return _migration_run(settings, directory, command="status")


def migrate(settings, *, directory=MIGRATIONS):
    return _migration_run(settings, directory, command="apply")


def migration_verify(settings, *, directory=MIGRATIONS, restore_operation=None):
    return _migration_run(settings, directory, command="verify", restore_operation=restore_operation)


def migration_maintenance(settings, *, directory=MIGRATIONS, adopt_legacy=False):
    if adopt_legacy:
        settings.require_synthetic_test()
    return _migration_run(settings, directory, command="maintenance", adopt_legacy=adopt_legacy)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Check or apply migrations on the explicitly configured MySQL database.")
    parser.add_argument("command", nargs="?", default="status",
                        choices=("apply", "verify", "status", "dry-run", "maintenance", "restore-begin"))
    parser.add_argument("--adopt-legacy", action="store_true", help="Adopt a stopped legacy synthetic 001 instance.")
    parser.add_argument("--restore-operation", help="Approve the completed import for this operation ID.")
    arguments = parser.parse_args()
    if arguments.adopt_legacy and arguments.command != "maintenance":
        parser.error("--adopt-legacy requires maintenance")
    if arguments.restore_operation and arguments.command != "verify":
        parser.error("--restore-operation requires verify")
    try:
        settings = WorkSettings.from_environ(migration=True)
        print(json.dumps({"environment": settings.environment, "host": HOST, "port": settings.port,
                          "database": settings.database}), flush=True)
        if arguments.command == "restore-begin":
            print(json.dumps({"restore_generation": migration_restore_begin(settings), "recovery": "held"}))
            raise SystemExit(0)
        if arguments.command == "maintenance":
            state = migration_maintenance(settings, adopt_legacy=arguments.adopt_legacy)
        elif arguments.command == "verify":
            state = migration_verify(settings, restore_operation=arguments.restore_operation)
        else:
            action = {"apply": migrate, "verify": migration_verify}.get(arguments.command, migration_status)
            state = action(settings)
    except (DatabaseUnavailable, MigrationError, TestDatabaseConfigurationError) as error:
        raise SystemExit(str(error)) from None
    except ValueError:
        raise SystemExit("Invalid explicit MySQL configuration.") from None
    print(json.dumps({"schema_version": state.version, "write_gate": state.mode, "applied": state.applied,
                      "pending": [item.identity for item in state.pending],
                      "interrupted": state.interrupted.name if state.interrupted else None},
                     default=str, ensure_ascii=False))
