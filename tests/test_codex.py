import copy
import json
import os
import stat
import sys
from pathlib import Path
from unittest.mock import patch

from clanker_usage import cache, cli, http, shapes
from clanker_usage.providers import codex
from test_zcode import Home

# Synthetic values in the formats observed from Codex on 2026-10-19.
APP_SERVER = {"source": "app-server", "plan_type": "plus", "result": {
    "rateLimits": {"limitId": "codex", "planType": "plus", "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
                   "primary": {"usedPercent": 12, "windowDurationMins": 300, "resetsAt": 1792400000},
                   "secondary": {"usedPercent": 30, "windowDurationMins": 10080, "resetsAt": 1792900000}},
    "rateLimitsByLimitId": [
        {"limitId": "codex"},
        {"limitId": "gpt-spark", "limitName": "GPT Spark",
         "primary": {"usedPercent": 50, "windowDurationMins": 300, "resetsAt": 1792400000}}],
}}
RPC_RESULT = {**APP_SERVER["result"], "accountId": "someone", "rateLimitsByLimitId": {
    item["limitId"]: item for item in APP_SERVER["result"]["rateLimitsByLimitId"]}}
API = {"source": "api", "plan_type": "plus", "usage": {
    "plan_type": "pro",
    "rate_limit": {"primary_window": {"used_percent": 12, "limit_window_seconds": 18000, "reset_at": 1792400000},
                   "secondary_window": {"used_percent": 30, "limit_window_seconds": 604800, "reset_at": 1792900000}},
    "additional_rate_limits": None,
    "code_review_rate_limit": {"primary_window": {"used_percent": 5, "limit_window_seconds": 604800, "reset_at": 1792900000}},
    "credits": {"has_credits": True, "unlimited": False, "balance": "10"},
}}
FAKE_CODEX = '''#!{python}
import json, sys
for line in iter(sys.stdin.readline, ""):
    message = json.loads(line)
    if message.get("method") == "initialize":
        print(json.dumps({{"id": 1, "result": {{}}}}), flush=True)
    elif message.get("method") == "account/rateLimits/read":
        print(json.dumps({{"id": 2, "result": json.loads({result!r})}}), flush=True)
'''


class CodexTests(Home):
    def write_auth(self, access="token-1"):
        cache.write_json(codex.auth_file(), {"tokens": {"access_token": access, "account_id": "account-1",
                                                        "id_token": "x.e30.y"}})

    def test_normalize_app_server(self):
        body = codex.normalize(APP_SERVER)
        self.assertEqual(body["plan"], "plus")
        self.assertEqual([(w["name"], w["seconds"], w["scope"], w["used_pct"]) for w in body["windows"]], [
            ("5-hour", 18000, None, 12), ("weekly", 604800, None, 30), ("5-hour", 18000, "GPT Spark", 50)])
        self.assertEqual(body["windows"][0]["resets_at"], "2026-10-19T08:53:20+00:00")

    def test_normalize_api(self):
        body = codex.normalize(API)
        self.assertEqual(body["plan"], "pro")
        self.assertEqual([(w["name"], w["scope"]) for w in body["windows"]],
                         [("5-hour", None), ("weekly", None), ("code review", "code review")])
        self.assertEqual(body["details"]["credits"]["balance"], "10")
        self.assertEqual(body["balance"], [{"currency": "credits", "amount": 10.0}])

    def test_the_credit_balance(self):
        self.assertIsNone(codex.normalize(APP_SERVER)["balance"])
        payload = copy.deepcopy(APP_SERVER)
        payload["result"]["rateLimits"]["credits"] = {"hasCredits": True, "unlimited": False, "balance": "56900.2141090000"}
        self.assertEqual(codex.normalize(payload)["balance"], [{"currency": "credits", "amount": 56900.214109}])
        payload["result"]["rateLimits"]["credits"]["unlimited"] = True
        self.assertIsNone(codex.normalize(payload)["balance"])
        for invalid in ("lots", True, False, None, "", "nan", "inf", "1e400", [1]):
            payload["result"]["rateLimits"]["credits"].update(unlimited=False, balance=invalid)
            with self.subTest(balance=invalid), self.assertRaises(ValueError):
                codex.normalize(payload)
        for valid, amount in (("0", 0.0), ("-3.5", -3.5), (10.5, 10.5)):
            payload["result"]["rateLimits"]["credits"]["balance"] = valid
            self.assertEqual(codex.normalize(payload)["balance"], [{"currency": "credits", "amount": amount}])

    def test_the_api_credit_balance(self):
        for credits, balance in (({"has_credits": False, "unlimited": False, "balance": "10"}, None),
                                 ({"has_credits": True, "unlimited": True, "balance": None}, None), (None, None)):
            payload = copy.deepcopy(API)
            payload["usage"]["credits"] = credits
            self.assertEqual(codex.normalize(payload)["balance"], balance)
        payload["usage"]["credits"] = {"has_credits": True, "unlimited": False, "balance": "many"}
        with self.assertRaises(ValueError):
            codex.normalize(payload)

    def test_credits_that_are_not_an_object_are_ignored(self):
        for credits in ("10", [1], 5):
            app, api = copy.deepcopy(APP_SERVER), copy.deepcopy(API)
            app["result"]["rateLimits"]["credits"] = api["usage"]["credits"] = credits
            for payload in (app, api):
                body = codex.normalize(payload)
                self.assertIsNone(body["balance"])
                self.assertNotIn("credits", body["details"])

    def test_a_balance_shows_before_the_windows(self):
        payload = copy.deepcopy(APP_SERVER)
        payload["result"]["rateLimits"]["credits"] = {"hasCredits": True, "unlimited": False, "balance": "56900.2141"}
        record = cli.document(codex, "acct", "live", codex.normalize(payload), retrieved_at="2026-12-01T00:00:00+00:00")
        lines = cli.render(codex, record).splitlines()
        self.assertEqual(lines[1:3], ["  balance: 56900.21 credits", "  5-hour: 12% used, resets " + lines[2].split("resets ")[1]])
        self.assertTrue(cli.statusline(codex, record).startswith("Codex plus · 56900.21 credits · 5-hour 12%"))
        rows = cli.table([(codex, record)]).splitlines()[1:]
        self.assertEqual([row.split()[3:5] for row in rows[:2]], [["balance", "56900.21"], ["5-hour", "12%"]])

    def test_invalid_windows(self):
        for change in (lambda p: p["result"].pop("rateLimits"),
                       lambda p: p["result"]["rateLimits"]["primary"].update(usedPercent=float("nan")),
                       lambda p: p["result"]["rateLimits"]["primary"].update(windowDurationMins=0),
                       lambda p: p["result"]["rateLimits"]["primary"].update(resetsAt="soon")):
            payload = copy.deepcopy(APP_SERVER)
            change(payload)
            with self.assertRaises(ValueError):
                codex.normalize(payload)

    def test_the_account_is_codex_account_id(self):
        self.write_auth()
        first = codex.account()
        self.write_auth(access="token-2")
        self.assertEqual(codex.account(), first)
        with patch.dict(os.environ, {"CODEX_HOME": str(Path(self.temp.name) / "other")}):
            with self.assertRaisesRegex(RuntimeError, "not signed in"):
                codex.account()

    def test_the_app_server_answers_over_json_rpc(self):
        folder = Path(self.temp.name) / "bin"
        folder.mkdir()
        fake = folder / "codex"
        fake.write_text(FAKE_CODEX.format(python=sys.executable, result=json.dumps(RPC_RESULT)))
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        with patch.dict(os.environ, {"PATH": f"{folder}{os.pathsep}{os.environ['PATH']}"}):
            self.assertEqual(codex.via_app_server(), RPC_RESULT)
            self.write_auth()
            # fetch lists the limits and keeps only what normalize reads, such as no account id.
            self.assertEqual(codex.fetch()["result"], APP_SERVER["result"])
        with patch.dict(os.environ, {"PATH": str(Path(self.temp.name) / "empty")}):
            self.assertIsNone(codex.via_app_server())

    def test_the_direct_request_rereads_a_token_codex_renewed(self):
        self.write_auth("token-1")

        def renewed_by_codex(url, headers):
            if headers["Authorization"] == "Bearer token-1":
                self.write_auth("token-2")
                raise http.StatusError("Credential rejected (HTTP 401)", 401)
            return API["usage"]

        with patch.object(codex.http, "request_json", side_effect=renewed_by_codex) as request:
            self.assertEqual(codex.direct(), API["usage"])
        self.assertEqual(request.call_count, 2)
        self.assertEqual(json.loads(codex.auth_file().read_text())["tokens"]["access_token"], "token-2")

    def test_a_rejected_token_codex_did_not_renew_is_an_error(self):
        self.write_auth("token-1")
        with patch.object(codex.http, "request_json", side_effect=http.StatusError("Credential rejected (HTTP 401)", 401)):
            with self.assertRaisesRegex(RuntimeError, "401"):
                codex.direct()

    def test_the_direct_response_keeps_only_what_normalize_reads(self):
        self.write_auth()
        raw = {**API["usage"], "email": "someone@example.com", "user_id": "u", "model_usage": {"gpt-x": {"available": True}}}
        with patch.object(codex, "via_app_server", return_value=None), patch.object(codex.http, "request_json", return_value=raw):
            self.assertEqual(codex.fetch()["usage"], API["usage"])

    def test_the_examples_match_the_recorded_shapes(self):
        # A named additional limit, such as GPT Spark, has not been seen live yet.
        seen = copy.deepcopy(APP_SERVER)
        seen["result"]["rateLimitsByLimitId"] = seen["result"]["rateLimitsByLimitId"][:1]
        self.assertLessEqual(shapes.paths(seen), shapes.known_paths("codex"))
        self.assertLessEqual(shapes.paths({**API, "usage": {**API["usage"], "code_review_rate_limit": None}}),
                             shapes.known_paths("codex"))


if __name__ == "__main__":
    import unittest
    unittest.main()
