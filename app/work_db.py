"""Explicit, isolated local MySQL configuration and versioned schema."""

from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

import pymysql
from pymysql.cursors import DictCursor


MODE = "WORK_LEDGER"
SCHEMA_VERSION = 1
MIGRATION = Path(__file__).with_name("migrations") / "001_work.sql"


@dataclass(frozen=True)
class WorkSettings:
    environment: str
    database: str
    port: int
    username: str
    password: str = field(repr=False)
    ca: Path
    marker: str
    origin: str
    session_seconds: int = 3600

    def __post_init__(self):
        expected = {"work-development": "beautyledger_dev", "work-test": "beautyledger_test"}
        address = urlsplit(self.origin)
        if (expected.get(self.environment) != self.database or self.database not in expected.values()
                or not 1024 <= self.port <= 65535 or self.port == 3306
                or not re.fullmatch(r"bl1_[a-z_]+", self.username) or not self.password.strip()
                or not self.ca.is_file() or not re.fullmatch(r"[a-f0-9]{32}", self.marker)
                or address.hostname != "127.0.0.1" or address.port is None
                or self.origin != f"https://127.0.0.1:{address.port}" or self.session_seconds < 1):
            raise ValueError("请提供完整的本机隔离记工配置及证书。")

    @classmethod
    def from_environ(cls, *, migration=False):
        account = "BL1_MIGRATION_" if migration else "BL1_MYSQL_"
        return cls(os.environ.get("BL1_ENV", ""), os.environ.get("BL1_MYSQL_DATABASE", ""),
                   int(os.environ.get("BL1_MYSQL_PORT", "0")), os.environ.get(account + "USER", ""),
                   os.environ.get(account + "PASSWORD", ""), Path(os.environ.get("BL1_MYSQL_CA", "")),
                   os.environ.get("BL1_DB_MARKER", ""), os.environ.get("BL1_WORK_ORIGIN", ""))


class DatabaseUnavailable(RuntimeError):
    """Fixed application error without credentials or SQL text."""


def connect(settings):
    return pymysql.connect(host="127.0.0.1", port=settings.port, user=settings.username,
                           password=settings.password, database=settings.database, charset="utf8mb4",
                           ssl_ca=str(settings.ca), ssl_verify_cert=True, ssl_verify_identity=True,
                           connect_timeout=3, read_timeout=5, write_timeout=5, cursorclass=DictCursor,
                           init_command="SET time_zone = '+00:00'")


def check_scope(cursor, settings):
    cursor.execute("SELECT VERSION() AS server_version, DATABASE() AS database_name")
    current = cursor.fetchone()
    if not re.match(r"^8\.4\.\d+(?:$|-)", current["server_version"]) or current["database_name"] != settings.database:
        raise DatabaseUnavailable("需要专用 MySQL 8.4 隔离库。")
    cursor.execute("SELECT marker FROM phase1_scope WHERE id=1")
    if cursor.fetchone() != {"marker": settings.marker}:
        raise DatabaseUnavailable("记工数据库隔离标记不匹配。")


@contextmanager
def work_transaction(settings):
    try:
        with connect(settings) as connection, connection.cursor() as cursor:
            check_scope(cursor, settings)
            cursor.execute("SELECT version FROM phase1_schema_versions ORDER BY version DESC LIMIT 1")
            if cursor.fetchone() != {"version": SCHEMA_VERSION}:
                raise DatabaseUnavailable("记工数据库版本不匹配。")
            yield cursor
            connection.commit()
    except pymysql.MySQLError as error:
        # Closing the uncommitted connection rolls back every business write.
        raise DatabaseUnavailable("暂时无法读取或保存记工数据。") from error


def migrate(settings):
    ddl = MIGRATION.read_bytes()
    digest = sha256(ddl).hexdigest()
    try:
        with connect(settings) as connection, connection.cursor() as cursor:
            check_scope(cursor, settings)
            cursor.execute("SELECT GET_LOCK(%s, 5) AS acquired", (settings.database + "_phase11",))
            if cursor.fetchone()["acquired"] != 1:
                raise DatabaseUnavailable("记工数据库正在迁移。")
            cursor.execute("""CREATE TABLE IF NOT EXISTS phase1_schema_versions (
                version INT PRIMARY KEY, checksum CHAR(64) NOT NULL,
                applied_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
            ) ENGINE=InnoDB""")
            cursor.execute("SELECT version, checksum FROM phase1_schema_versions ORDER BY version")
            versions = cursor.fetchall()
            if versions:
                if versions != [{"version": SCHEMA_VERSION, "checksum": digest}]:
                    raise DatabaseUnavailable("已记录的数据库迁移版本或指纹不匹配。")
                return
            # MySQL DDL commits per statement. Retry an incomplete initial schema before publishing a version.
            for statement in ddl.decode("utf-8").split(";"):
                if statement.strip():
                    cursor.execute(statement)
            cursor.execute("INSERT INTO phase1_schema_versions (version,checksum) VALUES (%s,%s)",
                           (SCHEMA_VERSION, digest))
            connection.commit()
    except pymysql.MySQLError as error:
        raise DatabaseUnavailable("记工数据库迁移未完成。") from error


if __name__ == "__main__":
    try:
        migrate(WorkSettings.from_environ(migration=True))
    except (DatabaseUnavailable, ValueError) as error:
        raise SystemExit(str(error)) from None
    print(f"MySQL schema {SCHEMA_VERSION} verified.")
