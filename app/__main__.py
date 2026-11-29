import argparse

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(description="BeautyLedger TEST_ONLY local server")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    uvicorn.run(
        "app.main:create_app", factory=True, host="127.0.0.1",
        port=args.port, access_log=False, proxy_headers=False,
    )


if __name__ == "__main__":
    main()
