import secrets
import unittest
from unittest.mock import patch

import httpx

from app.auth import COOKIE_NAME
from app.config import Settings
from app.main import create_app

JC = "/api/stores/joo-chiat/employees"
JS = "/api/stores/jalan-sultan/employees"
OTHER = "/api/stores/unknown/employees"
PERIOD = {"year": 2026, "month": 11}
TEST_PASSWORD = secrets.token_urlsafe(24)


class SettingsTests(unittest.TestCase):
    def test_production_configuration_is_rejected(self):
        for password_supplied in (False, True):
            with self.subTest(password_supplied=password_supplied):
                environment = {"BL1_ENV": "production"}
                if password_supplied:
                    environment["BL1_TEST_PASSWORD"] = TEST_PASSWORD
                with patch.dict("os.environ", environment, clear=True):
                    with self.assertRaisesRegex(ValueError, "TEST_ONLY accepts only development or test"):
                        create_app()

    def test_development_requires_an_explicit_credential(self):
        for value in (None, "", "   "):
            with self.subTest(missing=value is None, empty=value == ""):
                environment = {"BL1_ENV": "development"}
                if value is not None:
                    environment["BL1_TEST_PASSWORD"] = value
                with patch.dict("os.environ", environment, clear=True):
                    with self.assertRaisesRegex(ValueError, "Set BL1_TEST_PASSWORD"):
                        create_app()

    def test_test_environment_requires_an_explicit_credential(self):
        with patch.dict("os.environ", {"BL1_ENV": "test"}, clear=True):
            with self.assertRaisesRegex(ValueError, "Set BL1_TEST_PASSWORD"):
                create_app()
        with patch.dict("os.environ", {"BL1_ENV": "test", "BL1_TEST_PASSWORD": TEST_PASSWORD}, clear=True):
            self.assertTrue(Settings.from_environ().test_password == TEST_PASSWORD)
            self.assertIsNotNone(create_app())

    def test_environment_mode_must_be_explicit(self):
        with patch.dict("os.environ", {"BL1_TEST_PASSWORD": TEST_PASSWORD}, clear=True):
            with self.assertRaisesRegex(ValueError, "Set BL1_ENV"):
                create_app()

    def test_settings_constructor_requires_explicit_credentials(self):
        with self.assertRaisesRegex(TypeError, "test_password"):
            Settings(environment="test")

    def test_test_password_is_hidden_from_settings_repr(self):
        self.assertTrue(
            TEST_PASSWORD not in repr(Settings(test_password=TEST_PASSWORD)),
            "Settings repr must hide the TEST_ONLY credential",
        )


class ApiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app(Settings(environment="test", session_seconds=60, test_password=TEST_PASSWORD))
        self.transport = httpx.ASGITransport(app=self.app)
        self.client = httpx.AsyncClient(transport=self.transport, base_url="http://testserver")
        self.addAsyncCleanup(self.client.aclose)

    async def login(self, username="owner", password=TEST_PASSWORD):
        return await self.client.post(
            "/api/auth/login", json={"username": username, "password": password},
        )

    def assert_problem(self, response, status, code):
        self.assertEqual(response.status_code, status, response.text)
        problem = response.json()
        self.assertEqual(problem["mode"], "TEST_ONLY")
        self.assertEqual(problem["error"]["code"], code)
        request_id = response.headers["x-request-id"]
        self.assertRegex(request_id, r"^[0-9a-f]{32}$")
        self.assertEqual(problem["error"]["request_id"], request_id)
        self.assertEqual(response.headers["cache-control"], "no-store")

    async def test_health_and_v2_assets_are_public(self):
        health = await self.client.get("/api/health")
        self.assertEqual(health.json(), {"mode": "TEST_ONLY", "status": "ok", "environment": "test"})
        html = await self.client.get("/")
        self.assertEqual(html.status_code, 200)
        self.assertIn("TEST_ONLY", html.text)
        self.assertIn('class="workspace"', html.text)
        self.assertNotIn("trial-data", html.text)
        self.assertNotIn("JC-02", html.text)
        self.assertIn("frame-ancestors 'none'", html.headers["content-security-policy"])
        self.assertNotIn('http-equiv="Content-Security-Policy"', html.text)
        for asset in ("/assets/app.js", "/assets/styles.css"):
            self.assertEqual((await self.client.get(asset)).status_code, 200)

    async def test_fixture_files_are_not_served_as_static_assets(self):
        for path in ("/assets/v2-ledgers.json", "/fixtures/v2-ledgers.json"):
            self.assert_problem(await self.client.get(path), 404, "NOT_FOUND")

    async def test_unauthenticated_reads_are_rejected(self):
        paths = ("/api/auth/session", "/api/stores", JC, f"{JC}/jc-01/periods",
                 f"{JC}/jc-01/ledger")
        for path in paths:
            with self.subTest(path=path):
                self.assert_problem(await self.client.get(path, params=PERIOD), 401, "AUTH_REQUIRED")

    async def test_login_cookie_and_session(self):
        login = await self.login("owner")
        self.assertEqual(login.status_code, 200)
        self.assertEqual(login.json(), {
            "mode": "TEST_ONLY", "username": "owner", "role": "owner", "management": True,
        })
        self.assertIn(COOKIE_NAME, self.client.cookies)
        self.assertIn("HttpOnly", login.headers["set-cookie"])
        self.assertIn("SameSite=strict", login.headers["set-cookie"])
        self.assertIn("Max-Age=60", login.headers["set-cookie"])
        session = await self.client.get("/api/auth/session")
        self.assertEqual(session.json(), login.json())

    async def test_wrong_and_unknown_login_return_same_code(self):
        for username, password in (("owner", "incorrect"), ("missing", TEST_PASSWORD)):
            self.assert_problem(await self.login(username, password), 401, "INVALID_CREDENTIALS")
        self.assertNotIn(COOKIE_NAME, self.client.cookies)

    async def test_login_body_cannot_supply_its_own_role_or_grants(self):
        result = await self.client.post("/api/auth/login", json={
            "username": "employee", "password": TEST_PASSWORD, "role": "owner",
        })
        self.assert_problem(result, 422, "INVALID_REQUEST")
        self.assertTrue(TEST_PASSWORD not in result.text, "API errors must hide the TEST_ONLY credential")
        self.assertNotIn(COOKIE_NAME, self.client.cookies)

    async def test_cross_origin_session_changes_are_refused(self):
        result = await self.client.post(
            "/api/auth/login", headers={"Origin": "http://example.invalid"},
            json={"username": "owner", "password": TEST_PASSWORD},
        )
        self.assert_problem(result, 403, "ORIGIN_MISMATCH")
        await self.login()
        result = await self.client.post("/api/auth/logout", headers={"Origin": "null"})
        self.assert_problem(result, 403, "ORIGIN_MISMATCH")
        self.assertEqual((await self.client.get("/api/auth/session")).status_code, 200)

    async def test_logout_revokes_previous_token(self):
        await self.login()
        token = self.client.cookies[COOKIE_NAME]
        result = await self.client.post("/api/auth/logout", headers={"Origin": "http://testserver"})
        self.assertEqual(result.status_code, 204)
        self.assertNotIn(COOKIE_NAME, self.client.cookies)
        self.assert_problem(
            await self.client.get("/api/auth/session", headers={"Cookie": f"{COOKIE_NAME}={token}"}),
            401, "AUTH_REQUIRED",
        )

    async def test_relogin_rotates_token_and_changes_effective_role(self):
        await self.login("owner")
        old_token = self.client.cookies[COOKIE_NAME]
        await self.login("employee")
        self.assertNotEqual(old_token, self.client.cookies[COOKIE_NAME])
        self.assert_problem(
            await self.client.get("/api/auth/session", headers={"Cookie": f"{COOKIE_NAME}={old_token}"}),
            401, "AUTH_REQUIRED",
        )
        self.assertEqual((await self.client.get("/api/auth/session")).json()["role"], "employee")

    async def test_session_expiry_is_enforced_on_server(self):
        with patch("app.auth.monotonic", return_value=1000):
            await self.login()
            self.assertEqual((await self.client.get("/api/auth/session")).status_code, 200)
        with patch("app.auth.monotonic", return_value=1060):
            self.assert_problem(await self.client.get("/api/auth/session"), 401, "AUTH_REQUIRED")

    async def test_employee_fixture_scope_in_lists_and_direct_urls(self):
        await self.login("employee")
        listing = (await self.client.get("/api/stores")).json()
        self.assertEqual([store["id"] for store in listing["stores"]], ["joo-chiat"])
        self.assertEqual(listing["stores"][0]["employee_count"], 1)
        self.assertFalse(listing["management"])
        staff = (await self.client.get(JC)).json()["employees"]
        self.assertEqual([employee["id"] for employee in staff], ["jc-01"])
        for request in (f"{JC}/jc-02/ledger", f"{JC}/jc-02/periods", JS, OTHER):
            self.assert_problem(await self.client.get(request, params=PERIOD), 404, "NOT_FOUND")
        self.assertEqual((await self.client.get(f"{JC}/jc-01/ledger", params=PERIOD)).status_code, 200)

    async def test_manager_fixture_scope_and_mismatched_employee_are_checked(self):
        await self.login("manager")
        listing = (await self.client.get("/api/stores")).json()
        self.assertEqual([store["id"] for store in listing["stores"]], ["joo-chiat"])
        self.assertEqual(listing["stores"][0]["employee_count"], 2)
        self.assertFalse(listing["management"])
        self.assertEqual((await self.client.get(f"{JC}/jc-02/ledger", params=PERIOD)).status_code, 200)
        self.assert_problem(await self.client.get(JS), 404, "NOT_FOUND")
        self.assert_problem(
            await self.client.get(f"{JC}/js-01/ledger", params=PERIOD), 404, "NOT_FOUND",
        )

    async def test_owner_fixture_scope_has_three_stores_and_six_employees(self):
        await self.login()
        listing = (await self.client.get("/api/stores")).json()
        self.assertTrue(listing["management"])
        self.assertEqual([store["id"] for store in listing["stores"]],
                         ["joo-chiat", "jalan-sultan", "crawford-lane"])
        for store in listing["stores"]:
            url = "/api/stores/" + store["id"] + "/employees"
            records = (await self.client.get(url)).json()["employees"]
            self.assertEqual(len(records), 2)
            for person in records:
                self.assertEqual(set(person), {"id", "name"})
                data = await self.client.get(url + "/" + person["id"] + "/ledger", params=PERIOD)
                self.assertEqual(data.json()["employee"]["id"], person["id"])
                self.assertEqual(data.json()["store"]["id"], store["id"])

    async def test_month_metadata_boundaries_and_empty_month(self):
        await self.login()
        response = await self.client.get(f"{JC}/jc-01/periods")
        self.assertEqual(response.json(), {
            "mode": "TEST_ONLY", "first_year": 2024, "last_year": 2032,
            "default_year": 2026, "default_month": 11,
            "recorded_periods": ["2026-02", "2026-11", "2026-12", "2028-02"],
        })
        for year, month, days in [(2026, 2, 28), (2028, 2, 29), (2026, 11, 30), (2028, 12, 31)]:
            response = await self.client.get(f"{JC}/jc-01/ledger", params={"year": year, "month": month})
            self.assertEqual(response.json()["day_count"], days)
            self.assertEqual(response.json()["period"], f"{year}-{month:02d}")
        self.assertEqual((response.json()["days"], response.json()["topups"], response.json()["issues"]),
                         ({}, [], []))

    async def test_invalid_period_is_reported_with_request_id(self):
        await self.login()
        for params in ({}, {"year": 2033, "month": 2}, {"year": 2026, "month": 13},
                       {"year": "2026.5", "month": 1}):
            response = await self.client.get(f"{JC}/jc-01/ledger", params=params)
            self.assert_problem(response, 422, "INVALID_REQUEST")

    async def test_ledger_keeps_fixture_semantics_and_employee_separation(self):
        await self.login()
        j1 = (await self.client.get(f"{JC}/jc-01/ledger", params=PERIOD)).json()
        j2 = (await self.client.get(f"{JC}/jc-02/ledger", params=PERIOD)).json()
        self.assertEqual(j1["currency"], "SGD")
        self.assertEqual(sum(day.get("cents", 0) for day in j1["days"].values()), 24075)
        self.assertEqual(j1["days"]["7"], {"off": True})
        self.assertEqual(j1["days"]["15"]["cents"], 0)
        self.assertNotIn("2", j1["days"])
        self.assertEqual(j1["topups"][0]["cents"], 25000)
        self.assertEqual(len(j1["issues"]), 1)
        self.assertEqual(j2["days"]["3"]["cents"], 6750)
        self.assertEqual((j2["topups"], j2["issues"]), ([], []))

    async def test_business_endpoints_are_read_only(self):
        await self.login()
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            result = await self.client.request(method, f"{JC}/jc-01/ledger", params=PERIOD, json={})
            self.assert_problem(result, 405, "METHOD_NOT_ALLOWED")
            self.assertIn("GET", result.headers["allow"])

    async def test_authorization_error_paths_do_not_return_query_value_or_headers(self):
        sent = {"year": "sensitive-looking-value", "month": 2}
        await self.login()
        response = await self.client.get(f"{JC}/jc-01/ledger", params=sent,
                                         headers={"X-Request-ID": "untrusted"})
        self.assert_problem(response, 422, "INVALID_REQUEST")
        self.assertNotIn(sent["year"], response.text)
        self.assertNotEqual(response.headers["x-request-id"], "untrusted")

    async def test_unexpected_exception_is_sanitized(self):
        @self.app.get("/api/fixture-error")
        async def fixture_error():
            raise RuntimeError("private-fixture-detail")

        with self.assertLogs("uvicorn.error.beautyledger.phase1", level="INFO") as captured:
            result = await self.client.get("/api/fixture-error")
        self.assert_problem(result, 500, "INTERNAL_ERROR")
        self.assertNotIn("private-fixture-detail", result.text)
        self.assertNotIn("private-fixture-detail", "\n".join(captured.output))
        self.assertIn(result.headers["x-request-id"], "\n".join(captured.output))

    async def test_loopback_host_guard_is_enforced(self):
        result = await self.client.get("/api/health", headers={"Host": "example.invalid"})
        self.assertEqual(result.status_code, 400)


if __name__ == "__main__":
    unittest.main()
