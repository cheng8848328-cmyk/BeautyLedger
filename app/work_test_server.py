"""Bind a private listener before starting the browser-owned work-test application."""

import os
from pathlib import Path
import re
import socket
from urllib.parse import urlsplit

import uvicorn

from .main import create_app
from .work_db import DatabaseUnavailable, HOST, WorkSettings, verify_test_database
from .work_migrations import MigrationError


class BrowserTestServer(uvicorn.Server):
    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        if self.started:
            print("WP10A_TEST_LISTENER_READY", flush=True)


def main():
    settings = WorkSettings.from_test_environ()
    launch = os.environ.get("BL1_TEST_BROWSER_LAUNCH_ID", "")
    if not re.fullmatch(r"[0-9a-f]{64}", launch):
        raise ValueError("An explicit browser launch identity is required.")
    tls = {}
    for option, name in (("ssl_certfile", "BL1_TEST_WEB_CERT"), ("ssl_keyfile", "BL1_TEST_WEB_KEY")):
        value = os.environ.get(name, "")
        if not Path(value).is_file():
            raise ValueError(f"Set {name} for the owned browser instance.")
        tls[option] = value
    port = urlsplit(settings.origin).port
    with socket.socket() as listener:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind((HOST, port))
        listener.listen()
        state = verify_test_database(settings)
        if state.pending or state.mode != "open":
            raise ValueError("The verified synthetic schema must be current and open.")
        app = create_app(settings, browser_launch=launch)
        server = BrowserTestServer(uvicorn.Config(app, host=HOST, port=port, access_log=False,
                                                  proxy_headers=False, **tls))
        server.run(sockets=[listener])


if __name__ == "__main__":
    try:
        main()
    except (DatabaseUnavailable, MigrationError, ValueError) as error:
        raise SystemExit(str(error)) from None
    except OSError as error:
        raise SystemExit(f"Could not start the owned browser listener (OS error {error.errno}).") from None
