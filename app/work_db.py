"""Explicit MySQL configuration, test identity and checked transactions."""

import argparse
from contextlib import contextmanager
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

import pymysql
from pymysql.cursors import DictCursor

from .work_migrations import (
    MIGRATIONS, MigrationError, acquire_writer, apply_migrations, enter_maintenance,
    load_migrations, lock_migrations, read_status,
)

MODE = "WORK_LEDGER"
HOST = "127.0.0.1"
TEST_ENV = "work-test"
TEST_DATABASE = "beautyledger_test"
SERVER_UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")


class TestDatabaseConfigurationError(ValueError):
    """The destructive test entry point was given an unapproved target."""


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
                       test_server_uuid=server_uuid.lower())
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
                   os.environ.get("BL1_DB_MARKER", ""), os.environ.get("BL1_WORK_ORIGIN", ""))


class DatabaseUnavailable(RuntimeError):
    """Fixed application error without credentials or SQL text."""


def connect(settings):
    return pymysql.connect(host=HOST, port=settings.port, user=settings.username,
                           password=settings.password, database=settings.database, charset="utf8mb4",
                           ssl_ca=str(settings.ca), ssl_verify_cert=True, ssl_verify_identity=True,
                           connect_timeout=3, read_timeout=5, write_timeout=5, cursorclass=DictCursor, autocommit=False,
                           init_command="SET time_zone = '+00:00'")


def check_scope(cursor, settings):
    cursor.execute("""SELECT VERSION() AS server_version, DATABASE() AS database_name,
        @@server_uuid AS server_uuid, @@port AS port, CURRENT_USER() AS account""")
    current = cursor.fetchone()
    if not re.match(r"^8\.4\.\d+(?:$|-)", current["server_version"]) or current["database_name"] != settings.database:
        raise DatabaseUnavailable("需要专用 MySQL 8.4 隔离库。")
    if settings.environment == TEST_ENV:
        if (current["server_uuid"] != settings.test_server_uuid or current["port"] != settings.port
                or current["account"].partition("@")[0] != settings.username):
            raise DatabaseUnavailable(
                f"Unapproved synthetic database identity: database={settings.database}. "
                "Check BL1_TEST_MYSQL_SERVER_UUID, port and account.")
    cursor.execute("SELECT marker FROM phase1_scope WHERE id=1")
    if cursor.fetchone() != {"marker": settings.marker}:
        raise DatabaseUnavailable(f"Database isolation marker mismatch: database={settings.database}.")


@contextmanager
def work_transaction(settings):
    try:
        with connect(settings) as connection, connection.cursor() as cursor:
            check_scope(cursor, settings)
            # The shared lock stays on this connection through the business commit.
            gate = acquire_writer(cursor)
            state = read_status(cursor, load_migrations(), state=gate)
            if state.pending:
                raise DatabaseUnavailable("记工数据库存在未完成的迁移。")
            yield cursor
            connection.commit()
    except (MigrationError, OSError, UnicodeError) as error:
        raise DatabaseUnavailable("记工数据库迁移历史或文件校验失败。") from error
    except pymysql.MySQLError as error:
        # Closing the uncommitted connection rolls back every business write.
        raise DatabaseUnavailable("暂时无法读取或保存记工数据。") from error


def verify_test_database(settings):
    settings.require_synthetic_test()
    return migration_status(settings)


@contextmanager
def synthetic_test_transaction(settings):
    settings.require_synthetic_test()
    # Verify the actual server, schema and marker on this same connection before the fixture.
    with work_transaction(settings) as cursor:
        yield cursor


def _migration_run(settings, directory, *, command, adopt_legacy=False):
    try:
        migrations = load_migrations(directory)
        with connect(settings) as connection, connection.cursor() as cursor:
            check_scope(cursor, settings)
            if command != "status":
                lock_migrations(cursor, settings.database)
                # Read a fresh history snapshot after acquiring the session lock.
                connection.rollback()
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


def migration_maintenance(settings, *, directory=MIGRATIONS, adopt_legacy=False):
    if adopt_legacy:
        settings.require_synthetic_test()
    return _migration_run(settings, directory, command="maintenance", adopt_legacy=adopt_legacy)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Check or apply migrations on the explicitly configured MySQL database.")
    parser.add_argument("command", nargs="?", default="status", choices=("apply", "status", "dry-run", "maintenance"))
    parser.add_argument("--adopt-legacy", action="store_true", help="Adopt a stopped legacy synthetic 001 instance.")
    arguments = parser.parse_args()
    if arguments.adopt_legacy and arguments.command != "maintenance":
        parser.error("--adopt-legacy requires maintenance")
    try:
        settings = WorkSettings.from_environ(migration=True)
        print(json.dumps({"environment": settings.environment, "host": HOST, "port": settings.port,
                          "database": settings.database}), flush=True)
        if arguments.command == "maintenance":
            state = migration_maintenance(settings, adopt_legacy=arguments.adopt_legacy)
        else:
            action = migrate if arguments.command == "apply" else migration_status
            state = action(settings)
    except (DatabaseUnavailable, MigrationError, TestDatabaseConfigurationError) as error:
        raise SystemExit(str(error)) from None
    except ValueError:
        raise SystemExit("Invalid explicit MySQL configuration.") from None
    print(json.dumps({"schema_version": state.version, "write_gate": state.mode, "applied": state.applied,
                      "pending": [item.identity for item in state.pending],
                      "interrupted": state.interrupted.name if state.interrupted else None},
                     default=str, ensure_ascii=False))
