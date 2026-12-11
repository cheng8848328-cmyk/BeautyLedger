from calendar import monthrange
from collections.abc import Callable
from contextlib import asynccontextmanager
import json
import logging
import os
from pathlib import Path
from secrets import token_hex
from typing import Annotated
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, StringConstraints
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .config import MODE, Settings
from .auth import COOKIE_NAME, TestAccount, TestSessions
from .work_db import (
    MODE as WORK_MODE, TEST_ENV, DatabaseUnavailable, WorkSettings,
    close_work_connections, verify_work_database, work_transaction,
)

APP_DIR = Path(__file__).resolve().parent
TEST_RUN_HEADER = "x-beautyledger-test-run"
TEST_LAUNCH_HEADER = "x-beautyledger-test-launch"
FIRST_YEAR, LAST_YEAR, DEFAULT_YEAR, DEFAULT_MONTH = 2024, 2032, 2026, 11
ERROR_CODES = {
    400: "INVALID_REQUEST",
    401: "AUTH_REQUIRED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    415: "UNSUPPORTED_MEDIA_TYPE",
    422: "INVALID_REQUEST",
    429: "TOO_MANY_ATTEMPTS",
    503: "DATABASE_UNAVAILABLE",
}


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: Annotated[str, StringConstraints(min_length=1, max_length=48, pattern=r"^[a-z]+$")]
    password: Annotated[str, StringConstraints(min_length=1, max_length=128)]


def create_app(settings: Settings | WorkSettings | None = None, *, browser_launch=None) -> FastAPI:
    if settings is None:
        settings = (WorkSettings.from_environ() if os.environ.get("BL1_ENV") in {"work-development", "work-test"}
                    else Settings.from_environ())
    work = isinstance(settings, WorkSettings)
    mode = WORK_MODE if work else MODE
    test_run = token_hex(32) if work and settings.environment == TEST_ENV else None
    if browser_launch is not None and test_run is None:
        raise ValueError("Browser test launches require work-test.")

    # Uvicorn's output handler also handles local HTTP diagnostics.
    logger = logging.getLogger("uvicorn.error").getChild("beautyledger.phase1")

    @asynccontextmanager
    async def work_lifespan(_application):
        try:
            await run_in_threadpool(verify_work_database, settings)
        except DatabaseUnavailable:
            logger.warning("Work database readiness is blocked. Check the verified recovery gate.")
        try:
            yield
        finally:
            await run_in_threadpool(close_work_connections, settings)

    app = FastAPI(title=f"BeautyLedger Phase 1 · {mode}", version="0.1.0",
                  docs_url=None, redoc_url=None, openapi_url=None, lifespan=work_lifespan if work else None)
    app.state.work_test_run = test_run
    hosts = ["127.0.0.1", "localhost"]
    if settings.environment == "test":
        hosts.append("testserver")
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)
    app.mount("/assets", StaticFiles(directory=APP_DIR / "static"), name="assets")

    def error_response(request: Request, status: int, code: str,
                       headers: dict | None = None) -> JSONResponse:
        return JSONResponse(
            status_code=status,
            content={"mode": mode, "error": {"code": code, "request_id": request.state.request_id}},
            headers=headers,
        )

    @app.middleware("http")
    async def request_diagnostics(request: Request, call_next: Callable) -> Response:
        request.state.request_id = uuid4().hex
        try:
            run = request.headers.getlist(TEST_RUN_HEADER)
            test_write = test_run is not None and request.method not in {"GET", "HEAD", "OPTIONS"}
            if ((run or test_write) and (test_run is None or run != [test_run])
                    or (test_run is None and TEST_LAUNCH_HEADER in request.headers)):
                response = error_response(request, 403, "TEST_INSTANCE_MISMATCH")
            elif work and str(request.base_url).rstrip("/") != settings.origin:
                response = error_response(request, 400, "INVALID_REQUEST")
            else:
                response = await call_next(request)
        except DatabaseUnavailable:
            response = error_response(request, 503, "DATABASE_UNAVAILABLE")
        except Exception as error:
            logger.error("mode=%s request_id=%s error_type=%s",
                         mode, request.state.request_id, type(error).__name__)
            response = error_response(request, 500, "INTERNAL_ERROR")
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; frame-ancestors 'none'; "
            "form-action 'self'; base-uri 'none'"
        )
        if request.url.path.startswith("/api/"):
            logger.info("mode=%s request_id=%s method=%s status=%s",
                        mode, request.state.request_id, request.method, response.status_code)
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, error: StarletteHTTPException) -> JSONResponse:
        code = ERROR_CODES.get(error.status_code, "HTTP_ERROR")
        if error.detail in ("INVALID_CREDENTIALS", "ORIGIN_MISMATCH", "PRIMARY_STORE_CONFIRMATION_REQUIRED",
                            "TARGET_MEMBERSHIP_AMBIGUOUS", "CURRENT_ASSIGNMENT_CHANGED",
                            "TARGET_STORE_IS_CURRENT", "EMPLOYEE_UNAVAILABLE", "ASSIGNMENT_TIME_CONFLICT",
                            "RECORD_ASSIGNMENT_REQUIRED"):
            code = error.detail
        return error_response(
            request, error.status_code, code, error.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, error: RequestValidationError) -> JSONResponse:
        return error_response(request, 422, "INVALID_REQUEST")

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(APP_DIR / "static" / "index.html", media_type="text/html")

    @app.get("/api/live")
    def liveness() -> dict:
        return {"status": "alive"}

    @app.get("/api/ready")
    @app.get("/api/health")
    def health(request: Request) -> dict:
        if work:
            with work_transaction(settings):
                pass
        result = {"mode": mode, "status": "ok", "environment": settings.environment}
        if browser_launch is not None and request.headers.getlist(TEST_LAUNCH_HEADER) == [browser_launch]:
            result.update(browser_launch=browser_launch, test_run=test_run)
        return result

    if work:
        from .work_auth import register_work_auth
        from .work_ledger import register_work_ledger

        register_work_auth(app, settings)
        register_work_ledger(app, settings)
        return app

    stores = json.loads((APP_DIR / "fixtures" / "v2-ledgers.json").read_text(encoding="utf-8"))
    stores_by_id = {store["id"]: store for store in stores}
    sessions = TestSessions(settings.test_password, settings.session_seconds)

    def account_for(request: Request) -> TestAccount:
        account = sessions.resolve(request.cookies.get(COOKIE_NAME))
        if account is None:
            raise HTTPException(401)
        return account

    def check_origin(request: Request) -> None:
        origin = request.headers.get("origin")
        expected = f"{request.url.scheme}://{request.url.netloc}"
        if origin is not None and origin != expected:
            raise HTTPException(403, "ORIGIN_MISMATCH")

    def profile(account: TestAccount) -> dict:
        return {
            "mode": MODE, "username": account.username, "role": account.role,
            "management": account.management,
        }

    def store_for(account: TestAccount, store_id: str) -> dict:
        if not account.allows(store_id) or store_id not in stores_by_id:
            raise HTTPException(404)
        return stores_by_id[store_id]

    def employee_for(account: TestAccount, store_id: str, employee_id: str) -> dict:
        store = store_for(account, store_id)
        if account.allows(store_id, employee_id):
            for employee in store["employees"]:
                if employee["id"] == employee_id:
                    return employee
        raise HTTPException(404)

    def employee_summary(employee: dict) -> dict:
        return {"id": employee["id"], "name": employee["name"]}

    @app.post("/api/auth/login", dependencies=[Depends(check_origin)])
    def login(body: Login, request: Request, response: Response) -> dict:
        try:
            account = sessions.authenticate(body.username, body.password)
        except UnicodeEncodeError:
            account = None
        if account is None:
            raise HTTPException(401, "INVALID_CREDENTIALS")
        token = sessions.create(account, request.cookies.get(COOKIE_NAME))
        response.set_cookie(COOKIE_NAME, token, max_age=sessions.duration,
                            httponly=True, samesite="strict")
        return profile(account)

    @app.get("/api/auth/session")
    def session(account: TestAccount = Depends(account_for)) -> dict:
        return profile(account)

    @app.post("/api/auth/logout", dependencies=[Depends(check_origin)], status_code=204)
    def logout(request: Request) -> Response:
        sessions.revoke(request.cookies.get(COOKIE_NAME))
        response = Response(status_code=204)
        response.delete_cookie(COOKIE_NAME, httponly=True, samesite="strict")
        return response

    @app.get("/api/stores")
    def list_stores(account: TestAccount = Depends(account_for)) -> dict:
        return {
            "mode": MODE, "management": account.management,
            "stores": [
                {
                    "id": store["id"], "name": store["name"],
                    "employee_count": sum(
                        account.allows(store["id"], employee["id"])
                        for employee in store["employees"]
                    ),
                }
                for store in stores if account.allows(store["id"])
            ],
        }

    @app.get("/api/stores/{store_id}/employees")
    def list_employees(store_id: str, account: TestAccount = Depends(account_for)) -> dict:
        store = store_for(account, store_id)
        return {
            "mode": MODE,
            "employees": [
                employee_summary(employee) for employee in store["employees"]
                if account.allows(store_id, employee["id"])
            ],
        }

    @app.get("/api/stores/{store_id}/employees/{employee_id}/periods")
    def periods(store_id: str, employee_id: str, account: TestAccount = Depends(account_for)) -> dict:
        employee = employee_for(account, store_id, employee_id)
        return {
            "mode": MODE, "first_year": FIRST_YEAR, "last_year": LAST_YEAR,
            "default_year": DEFAULT_YEAR, "default_month": DEFAULT_MONTH,
            "recorded_periods": sorted(employee["months"]),
        }

    @app.get("/api/stores/{store_id}/employees/{employee_id}/ledger")
    def ledger(
        store_id: str, employee_id: str,
        year: Annotated[int, Query(ge=FIRST_YEAR, le=LAST_YEAR)],
        month: Annotated[int, Query(ge=1, le=12)],
        account: TestAccount = Depends(account_for),
    ) -> dict:
        employee = employee_for(account, store_id, employee_id)
        store = stores_by_id[store_id]
        period = f"{year:04d}-{month:02d}"
        data = employee["months"].get(period, {})
        return {
            "mode": MODE, "store": {"id": store_id, "name": store["name"]},
            "employee": employee_summary(employee),
            "period": period, "day_count": monthrange(year, month)[1], "currency": "SGD",
            "days": data.get("days", {}),
            "topups": data.get("topups", []),
            "issues": data.get("issues", []),
        }

    return app
