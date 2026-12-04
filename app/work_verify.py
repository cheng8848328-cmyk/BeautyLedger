"""Explicit test-only entry points for the Phase1.1 compatibility launcher."""

import json
import os
from pathlib import Path
import subprocess
import sys

from .work_db import DatabaseUnavailable, TestDatabaseConfigurationError, WorkSettings, verify_test_database
from .work_migrations import MigrationError


PROJECT = Path(__file__).resolve().parent.parent


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if not args or args[0] not in {"scope", "integration", "browser"} or len(args) > 2:
        print("Choose scope, integration or browser. Legacy restart/launcher automation is retired.", file=sys.stderr)
        return 2
    command, *options = args
    try:
        runtime = WorkSettings.from_test_environ()
        if command != "browser":
            operator = WorkSettings.from_test_environ(migration=True)
            if runtime.username == operator.username:
                raise TestDatabaseConfigurationError("Use separate synthetic runtime and migration accounts.")
        state = verify_test_database(runtime)
        if command == "scope":
            other = verify_test_database(operator)
            if state != other:
                raise TestDatabaseConfigurationError("Synthetic accounts report inconsistent schema state.")
            print(json.dumps({"database": runtime.database, "schema_version": state.version,
                              "write_gate": state.mode, "pending": [item.name for item in state.pending]}))
            return 0
        if state.pending or state.mode != "open":
            raise TestDatabaseConfigurationError("The verified synthetic schema must be current and open.")
    except (DatabaseUnavailable, MigrationError, TestDatabaseConfigurationError) as error:
        print(str(error), file=sys.stderr)
        return 2

    if command == "integration":
        arguments = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-p", "test_work_ledger.py"]
        if options:
            arguments.extend(["-k", options[0]])
        return subprocess.call(arguments, cwd=PROJECT)
    return subprocess.call(["node", "tests/browser_smoke.cjs", runtime.origin + "/", "--work", *options],
                           cwd=PROJECT, env={**os.environ, "BL1_TEST_PYTHON": sys.executable})


if __name__ == "__main__":
    raise SystemExit(main())
