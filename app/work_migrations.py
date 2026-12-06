"""MySQL migrations with structural contracts, protected history and a write gate."""

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re

from pymysql import MySQLError


MIGRATIONS = Path(__file__).with_name("migrations")
V1_SQL = "6991f67698ec4be46754a58b183916d137eb7ff7b23a89f6c23e061602f99df3"
V1_SCHEMA = "787835f60d363edbd0c9e7faaa399efc35214de5250997d3db330239dce54159"
STATE_ERROR = "migration history / state inconsistent — manual verification required"
FILENAME = re.compile(r"([0-9]{3})_([a-z][a-z0-9_]*)\.sql")
STEP = re.compile(r"(?m)^[ \t]*-- statement[ \t]*$")
IDENTIFIER = r"(?:\x60([a-z_][a-z0-9_]*)\x60|([a-z_][a-z0-9_]*))"
DML = tuple(re.compile(pattern, re.I) for pattern in (
    rf"INSERT\s+INTO\s+{IDENTIFIER}\s*(?=\(|VALUES\b|SELECT\b|SET\b)",
    rf"UPDATE\s+{IDENTIFIER}\s+SET\b",
    rf"DELETE\s+FROM\s+{IDENTIFIER}(?:\s+WHERE\b|$)",
))
CREATE = re.compile(rf"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?{IDENTIFIER}\s*\(", re.I)
ALTER = re.compile(rf"ALTER\s+TABLE\s+{IDENTIFIER}\s+ADD\b", re.I)
INNODB = re.compile(r"\)\s*ENGINE\s*=\s*InnoDB\s*$", re.I)


class MigrationError(RuntimeError):
    """Safe diagnostic without database exception details or SQL text."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    checksum: str
    statements: tuple[str, ...]
    tables: tuple[str, ...]
    before: dict | None = None
    after: dict | None = None

    @property
    def ddl(self):
        return self.after is not None

    @property
    def identity(self):
        return {"version": self.version, "name": self.name, "checksum": self.checksum}


@dataclass(frozen=True)
class MigrationStatus:
    applied: tuple[dict, ...]
    pending: tuple[Migration, ...]
    interrupted: Migration | None
    history_exists: bool
    has_name: bool
    mode: str

    @property
    def version(self):
        return self.applied[-1]["version"] if self.applied else 0


def _target(match, name):
    if not match:
        raise MigrationError(f"{name} contains an unsupported migration statement.")
    table = match[1] or match[2]
    if table != table.lower() or table.startswith("phase1_"):
        raise MigrationError(f"{name} requires a lower-case local business table.")
    return table


def _dml_target(statement, name):
    for pattern in DML:
        match = pattern.match(statement)
        if match:
            return _target(match, name)
    raise MigrationError(f"{name} requires transactional INSERT, UPDATE or DELETE statements on local tables.")


def _load_contract(path, tables, name):
    raw = path.read_bytes()
    try:
        contract = json.loads(raw)
    except ValueError:
        raise MigrationError(f"{name} has an invalid schema contract.") from None
    if not isinstance(contract, dict) or set(contract) != {"before", "after"}:
        raise MigrationError(f"{name} requires before and after schema maps.")
    before, after = contract["before"], contract["after"]
    for shapes in (before, after):
        if not isinstance(shapes, dict) or set(shapes) != set(tables):
            raise MigrationError(f"{name} must cover exactly its declared DDL targets.")
        for table, ddl in shapes.items():
            if ddl is None and shapes is before:
                continue
            match = CREATE.match(ddl) if isinstance(ddl, str) else None
            if not match or _target(match, name) != table or "\n)" not in ddl:
                raise MigrationError(f"{name} requires full SHOW CREATE TABLE definitions.")
    if any(before[table] == after[table] for table in tables):
        raise MigrationError(f"{name} must describe a structural change for each target.")
    return raw, before, after


def load_migrations(directory=MIGRATIONS):
    migrations = []
    contracts = set()
    for path in sorted(directory.glob("*.sql")):
        match = FILENAME.fullmatch(path.name)
        if not match or int(match[1]) != len(migrations) + 1:
            raise MigrationError("Migration files must be numbered consecutively starting at 001.")
        version, name = int(match[1]), path.stem
        raw = path.read_bytes()
        sql = raw.decode("utf-8").replace("\r\n", "\n")
        contract = path.with_suffix(".schema.json")
        checksum = sha256(raw).hexdigest()
        if version == 1:
            if name != "001_work" or checksum != V1_SQL:
                raise MigrationError("The original 001_work.sql migration fingerprint is required.")
            statements = tuple(part.strip() for part in sql.split(";") if part.strip())
            tables = tuple(_target(CREATE.match(stmt), name) for stmt in statements)
            raw_contract, before, after = _load_contract(contract, tables, name)
            if sha256(raw_contract).hexdigest() != V1_SCHEMA:
                raise MigrationError("The original 001 schema contract fingerprint is required.")
            contracts.add(contract)
            migrations.append(Migration(version, name, checksum, statements, tables, before, after))
            continue

        statements = tuple(part.strip().removesuffix(";").rstrip() for part in STEP.split(sql))
        if not all(statements):
            raise MigrationError(f"{name} contains an empty migration statement.")
        if contract.is_file():
            alters = tuple(ALTER.match(statement) for statement in statements)
            tables = tuple(_target(alter or (CREATE.match(statement) if INNODB.search(statement) else None), name)
                           for statement, alter in zip(statements, alters))
            if len(set(tables)) != len(tables):
                raise MigrationError(f"{name} requires one DDL statement per distinct target table.")
            raw_contract, before, after = _load_contract(contract, tables, name)
            if any(bool(alter) != (before[table] is not None) for table, alter in zip(tables, alters)):
                raise MigrationError(f"{name} contract has the wrong initial table state.")
            contracts.add(contract)
            checksum = sha256(raw + b"\0" + raw_contract).hexdigest()
            migrations.append(Migration(version, name, checksum, statements, tables, before, after))
        else:
            targets = tuple(_dml_target(stmt, name) for stmt in statements)
            migrations.append(Migration(version, name, checksum, statements, targets))
    if not migrations or set(directory.glob("*.schema.json")) != contracts:
        raise MigrationError("The migration catalog is empty or has an unmatched schema contract.")
    return tuple(migrations)


def _history(cursor):
    try:
        cursor.execute("SELECT version, name, checksum, applied_at FROM phase1_schema_versions ORDER BY version")
    except MySQLError as error:
        if error.args[0] == 1146:
            return (), False, False
        if error.args[0] != 1054:
            raise
        cursor.execute("""SELECT version, NULL AS name, checksum, applied_at
            FROM phase1_schema_versions ORDER BY version""")
        return tuple(cursor.fetchall()), True, False
    return tuple(cursor.fetchall()), True, True


def _attempt(cursor):
    try:
        cursor.execute("SELECT slot, version, name, checksum FROM phase1_migration_attempt ORDER BY slot")
    except MySQLError as error:
        if error.args[0] != 1146:
            raise
        return None
    rows = cursor.fetchall()
    if not rows:
        return None
    if len(rows) != 1 or rows[0]["slot"] != 1:
        raise MigrationError("Invalid migration attempt metadata.")
    return {key: rows[0][key] for key in ("version", "name", "checksum")}


def _state(cursor, lock=""):
    try:
        cursor.execute("SELECT id, version, name, checksum, mode FROM phase1_migration_state ORDER BY id" + lock)
    except MySQLError as error:
        if error.args[0] != 1146:
            raise
        return None
    rows = cursor.fetchall()
    if len(rows) != 1 or rows[0]["id"] != 1 or rows[0]["mode"] not in {"open", "maintenance"}:
        raise MigrationError(STATE_ERROR)
    return rows[0]


def acquire_writer(cursor):
    state = _state(cursor, " FOR SHARE")
    if not state or state["mode"] != "open":
        raise MigrationError("Database writes are blocked until verified migration maintenance ends.")
    _require_innodb(cursor, "phase1_migration_state", "Migration state")
    return state


def read_status(cursor, migrations, *, state=None):
    state = state if state is not None else _state(cursor)
    history, exists, has_name = _history(cursor)
    applied = []
    for index, row in enumerate(history):
        version = row["version"]
        if not isinstance(version, int):
            raise MigrationError("Schema history contains an invalid version.")
        if not 1 <= version <= len(migrations):
            raise MigrationError(f"Unknown schema version {version}.")
        expected = migrations[index]
        if version != expected.version:
            raise MigrationError(f"Migration history has a gap: expected {expected.name}, found version {version}.")
        name = expected.name if version == 1 and not has_name else row["name"]
        if name != expected.name or row["checksum"] != expected.checksum or row["applied_at"] is None:
            raise MigrationError(f"Applied migration identity or checksum mismatch: {expected.name}.")
        applied.append({**row, "name": name})
    pending = migrations[len(applied):]
    attempt = _attempt(cursor)
    if attempt and (not pending or not pending[0].ddl or attempt != pending[0].identity):
        raise MigrationError("Interrupted migration identity does not match the next pending DDL.")
    if state:
        expected = migrations[len(applied) - 1].identity if applied else {"version": 0, "name": None, "checksum": None}
        if (any(state[key] != value for key, value in expected.items())
                or (state["mode"] != "maintenance" and (attempt or not has_name))):
            raise MigrationError(STATE_ERROR)
        mode = state["mode"]
    elif not applied and not attempt:
        mode = "uninitialized"
    elif len(applied) == 1 and not has_name and not attempt:
        mode = "legacy"
    else:
        raise MigrationError(STATE_ERROR)
    return MigrationStatus(tuple(applied), pending, pending[0] if attempt else None, exists, has_name, mode)


def lock_migrations(cursor, database):
    # Keep the original per-schema lock for all migration controller operations.
    cursor.execute("SELECT GET_LOCK(%s, 5) AS acquired", (database + "_phase11",))
    if cursor.fetchone()["acquired"] != 1:
        raise MigrationError("Another migration session holds the database lock.")


def _prepare_history(cursor, status):
    if not status.history_exists:
        cursor.execute("""CREATE TABLE phase1_schema_versions (
            version INT PRIMARY KEY, name VARCHAR(120) NOT NULL, checksum CHAR(64) NOT NULL,
            applied_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
        ) ENGINE=InnoDB""")
    else:
        _require_innodb(cursor, "phase1_schema_versions", "Migration history")
        if not status.has_name:
            cursor.execute("""ALTER TABLE phase1_schema_versions ADD COLUMN name VARCHAR(120)
                NOT NULL DEFAULT '001_work'""")


def _table(cursor, table):
    cursor.execute("""SELECT TABLE_TYPE AS table_type, ENGINE AS engine FROM information_schema.tables
        WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s""", (table,))
    return cursor.fetchone()


def _require_innodb(cursor, table, name):
    if _table(cursor, table) != {"table_type": "BASE TABLE", "engine": "InnoDB"}:
        raise MigrationError(f"{name} requires a local InnoDB table: {table}.")


def _canonical(ddl, *, v1):
    if ddl is None:
        return None
    # Compare the entire server definition, ignoring only explicitly allowed table options.
    body, closing, options = ddl.strip().rpartition("\n)")
    options = re.sub(r"\s+AUTO_INCREMENT=\d+(?=\s|$)", "", options)
    if v1:
        options = re.sub(r"\s+DEFAULT CHARSET=\w+(?:\s+COLLATE=\w+)?$", "", options)
    return body + closing + options


def _shape(cursor, table, *, v1):
    if not _table(cursor, table):
        return None
    _require_innodb(cursor, table, "DDL verification")
    cursor.execute(f"SHOW CREATE TABLE \x60{table}\x60")
    definition = cursor.fetchone().get("Create Table")
    if not definition:
        raise MigrationError(f"Missing table definition for {table}.")
    return _canonical(definition, v1=v1)


def _require_shape(cursor, table, expected, migration):
    v1 = migration.version == 1
    if _shape(cursor, table, v1=v1) != _canonical(expected, v1=v1):
        raise MigrationError(f"{migration.name} schema contract mismatch for {table}. Manual verification required.")


def _verify_applied_schema(cursor, migrations):
    expected = {}
    for migration in migrations:
        if migration.ddl:
            expected.update({table: (shape, migration) for table, shape in migration.after.items()})
    for table, (shape, migration) in expected.items():
        _require_shape(cursor, table, shape, migration)


def _install_state(connection, cursor, migrations, status, *, adopt_legacy):
    if status.mode == "legacy":
        if not adopt_legacy:
            raise MigrationError("Legacy migration history requires explicit offline maintenance adoption.")
        _verify_applied_schema(cursor, migrations[:status.version])
        version, name, checksum = (status.applied[-1][key] for key in ("version", "name", "checksum"))
    else:
        for table in migrations[0].tables:
            _require_shape(cursor, table, None, migrations[0])
        version, name, checksum = 0, None, None
    cursor.execute("""CREATE TABLE phase1_migration_state (
        id TINYINT PRIMARY KEY CHECK (id=1), version INT NOT NULL, name VARCHAR(120), checksum CHAR(64),
        mode ENUM('maintenance','open') NOT NULL,
        updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)
    ) ENGINE=InnoDB""")
    cursor.execute("""INSERT INTO phase1_migration_state(id, version, name, checksum, mode)
        VALUES (1, %s, %s, %s, 'maintenance')""", (version, name, checksum))
    connection.commit()


def enter_maintenance(connection, cursor, migrations, *, adopt_legacy=False):
    state = _state(cursor, " FOR UPDATE")
    status = read_status(cursor, migrations, state=state)
    if not state:
        _install_state(connection, cursor, migrations, status, adopt_legacy=adopt_legacy)
    else:
        _require_innodb(cursor, "phase1_migration_state", "Migration state")
        cursor.execute("UPDATE phase1_migration_state SET mode='maintenance' WHERE id=1")
        connection.commit()
    return read_status(cursor, migrations)


def _apply_ddl(connection, cursor, migration, interrupted):
    v1 = migration.version == 1
    remaining = []
    for index, table in enumerate(migration.tables):
        actual = _shape(cursor, table, v1=v1)
        if actual == _canonical(migration.before[table], v1=v1):
            remaining.append(index)
        elif not interrupted or remaining or actual != _canonical(migration.after[table], v1=v1):
            raise MigrationError(f"{migration.name} schema contract mismatch for {table}. Manual verification required.")
    if not interrupted:
        cursor.execute("""CREATE TABLE IF NOT EXISTS phase1_migration_attempt (
            slot TINYINT PRIMARY KEY CHECK (slot=1), version INT NOT NULL,
            name VARCHAR(120) NOT NULL, checksum CHAR(64) NOT NULL
        ) ENGINE=InnoDB""")
        _require_innodb(cursor, "phase1_migration_attempt", migration.name)
        cursor.execute("""INSERT INTO phase1_migration_attempt(slot, version, name, checksum)
            VALUES (1, %s, %s, %s)""", (migration.version, migration.name, migration.checksum))
        connection.commit()
    else:
        _require_innodb(cursor, "phase1_migration_attempt", migration.name)
    for index in remaining:
        cursor.execute(migration.statements[index])
    for table, expected in migration.after.items():
        _require_shape(cursor, table, expected, migration)


def apply_migrations(connection, cursor, migrations):
    status = read_status(cursor, migrations)
    if status.mode in {"uninitialized", "legacy"}:
        _install_state(connection, cursor, migrations, status, adopt_legacy=False)
        status = read_status(cursor, migrations)
    if status.mode == "open":
        if status.pending:
            raise MigrationError("Enter maintenance and drain writers before applying pending migrations.")
        return status
    _require_innodb(cursor, "phase1_migration_state", "Migration state")
    _prepare_history(cursor, status)
    connection.commit()
    for migration in status.pending:
        try:
            if migration.ddl:
                _apply_ddl(connection, cursor, migration, migration == status.interrupted)
            else:
                for table in dict.fromkeys(migration.tables):
                    _require_innodb(cursor, table, migration.name)
                for statement in migration.statements:
                    cursor.execute(statement)
            identity = (migration.version, migration.name, migration.checksum)
            cursor.execute("""INSERT INTO phase1_schema_versions(version, name, checksum)
                VALUES (%s, %s, %s)""", identity)
            cursor.execute("""UPDATE phase1_migration_state SET version=%s, name=%s, checksum=%s
                WHERE id=1 AND mode='maintenance'""", identity)
            if cursor.rowcount != 1:
                raise MigrationError(STATE_ERROR)
            if migration.ddl:
                cursor.execute("DELETE FROM phase1_migration_attempt WHERE slot=1")
            connection.commit()
        except MySQLError as error:
            if connection.open:
                connection.rollback()
            raise MigrationError(f"{migration.name} failed (MySQL {error.args[0]}). Maintenance remains active.") from error
        except MigrationError:
            connection.rollback()
            raise
    status = read_status(cursor, migrations)
    if status.pending or status.interrupted or status.mode != "maintenance":
        raise MigrationError(STATE_ERROR)
    _verify_applied_schema(cursor, migrations)
    cursor.execute("UPDATE phase1_migration_state SET mode='open' WHERE id=1 AND mode='maintenance'")
    if cursor.rowcount != 1:
        raise MigrationError(STATE_ERROR)
    connection.commit()
    return read_status(cursor, migrations)
