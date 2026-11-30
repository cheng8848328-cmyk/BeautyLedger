import argparse
import os
from urllib.parse import urlsplit

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(description="BeautyLedger local server")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    tls = {}
    if os.environ.get("BL1_ENV") in {"work-development", "work-test"}:
        from .work_db import WorkSettings

        settings = WorkSettings.from_environ()
        if urlsplit(settings.origin).port != args.port:
            parser.error("--port 必须与记工访问地址一致。")
        for flag, name in (("ssl_certfile", "BL1_WEB_CERT"), ("ssl_keyfile", "BL1_WEB_KEY")):
            value = os.environ.get(name)
            if not value or not os.path.isfile(value):
                parser.error("本机记工需要独立的 HTTPS 证书和私钥。")
            tls[flag] = value
    uvicorn.run(
        "app.main:create_app", factory=True, host="127.0.0.1",
        port=args.port, access_log=False, proxy_headers=False, timeout_graceful_shutdown=5, **tls,
    )


if __name__ == "__main__":
    main()
