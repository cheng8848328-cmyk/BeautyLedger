"""Interactive, local issuance of the first Owner's binding authorization."""

import argparse
import re
import sys
from uuid import uuid4

from fastapi import HTTPException

from .work_db import DatabaseUnavailable, WorkSettings, work_transaction
from .work_mfa_policy import issue_owner_bootstrap


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("username")
    parser.add_argument("--identity-verified", action="store_true",
                        help="Confirm that the named business Owner was independently verified in person.")
    args = parser.parse_args()
    if (not args.identity_verified or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{2,47}", args.username)
            or not sys.stdin.isatty() or not sys.stdout.isatty()):
        parser.error("Use a private interactive terminal after independently verifying the named business Owner.")
    try:
        with work_transaction(WorkSettings.from_environ(migration=True)) as cursor:
            code = issue_owner_bootstrap(cursor, args.username, uuid4().hex)
    except (ValueError, DatabaseUnavailable, HTTPException):
        raise SystemExit("First-Owner enrollment authorization was refused.") from None
    print("Hand this one-time ten-minute authorization directly to the verified Owner.")
    print(code)


if __name__ == "__main__":
    main()
