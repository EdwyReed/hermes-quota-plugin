"""Offline OpenRouter contracts. All keys, accounts and amounts are synthetic."""
from __future__ import annotations

import dataclasses
from email.message import Message
import importlib
import json
from io import BytesIO
from pathlib import Path
import shutil
import sys
import threading
import time
import types
from typing import Optional
import unittest
from unittest import mock
from urllib.error import HTTPError

from widget_harness import render, text

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class OpenRouterTests(unittest.TestCase):
    def module(self):
        import quota_providers
        self.assertEqual(
            quota_providers.PROVIDER_FETCHERS["openrouter"].__module__,
            "quota_providers.openrouter",
        )
        return importlib.import_module("quota_providers.openrouter")

    def native_modules(self, primary: Optional[str] = "FAKE_A", pool=()):
        package = types.ModuleType("hermes_cli")
        package.__path__ = []
        auth = types.ModuleType("hermes_cli.auth")
        setattr(auth, "read_credential_pool", mock.Mock(return_value=list(pool)))
        runtime = types.ModuleType("hermes_cli.runtime_provider")
        setattr(runtime, "resolve_runtime_provider", mock.Mock(return_value={"api_key": primary}))
        config = types.ModuleType("hermes_cli.config")
        setattr(config, "get_env_value_prefer_dotenv", mock.Mock(return_value=None))
        setattr(package, "auth", auth)
        return {"hermes_cli": package, "hermes_cli.auth": auth,
                "hermes_cli.runtime_provider": runtime, "hermes_cli.config": config}

    def fetch(self, get, credentials=None):
        mod = self.module()
        credentials = credentials or [("Key 1 (native)", "FAKE_A"), ("Key 2 (saved)", "FAKE_B")]
        with mock.patch.object(mod, "_resolve_credentials", return_value=credentials), \
             mock.patch.object(mod, "_get_json", side_effect=get) as calls:
            result = mod.fetch_openrouter_quota()
        return result, calls

    def test_native_resolution_and_private_deduplication(self):
        mod = self.module()
        modules = self.native_modules(pool=[
            {"access_token": "FAKE_A", "label": "PRIVATE_LABEL", "id": "PRIVATE_ID"},
            {"access_token": "FAKE_B", "label": "PRIVATE_LABEL"},
            {"access_token": " FAKE_B "}, {"access_token": ""}, None,
        ])
        with mock.patch.dict(sys.modules, modules):
            rows = mod._resolve_credentials()
        self.assertEqual(rows, [("Key 1 (native)", "FAKE_A"), ("Key 2 (saved)", "FAKE_B")])
        modules["hermes_cli.auth"].read_credential_pool.assert_called_once_with("openrouter")
        # Explicit canonical endpoint bypasses runtime pool load/select (which writes).
        modules["hermes_cli.runtime_provider"].resolve_runtime_provider.assert_called_once_with(
            requested="openrouter", explicit_base_url="https://openrouter.ai/api/v1",
            explicit_api_key=None,
        )

    def test_native_dotenv_key_and_saved_environment_references(self):
        mod = self.module()
        modules = self.native_modules(pool=[
            {"source": "env:OPENROUTER_API_KEY", "access_token": "STALE_SECRET"},
            {"source": "env:OPENROUTER_API_KEY_2", "label": "PRIVATE_LABEL"},
            {"source": "env:MISSING", "access_token": "STALE_SECRET"},
        ])
        config = modules["hermes_cli.config"]
        config.get_env_value_prefer_dotenv.side_effect = lambda name: {
            "OPENROUTER_API_KEY": "FAKE_A", "OPENROUTER_API_KEY_2": "FAKE_B",
        }.get(name)
        with mock.patch.dict(sys.modules, modules):
            rows = mod._resolve_credentials()
        self.assertEqual(rows, [("Key 1 (native)", "FAKE_A"), ("Key 2 (environment)", "FAKE_B")])
        self.assertEqual(modules["hermes_cli.runtime_provider"].resolve_runtime_provider.call_args.kwargs["explicit_api_key"], "FAKE_A")

    def test_native_failure_does_not_hide_saved_keys(self):
        mod = self.module()
        modules = self.native_modules(pool=[{"access_token": "FAKE_B"}])
        modules["hermes_cli.runtime_provider"].resolve_runtime_provider.side_effect = RuntimeError("PRIVATE_SECRET")
        with mock.patch.dict(sys.modules, modules):
            self.assertEqual(mod._resolve_credentials(), [("Key 1 (saved)", "FAKE_B")])

    def test_pool_failure_does_not_hide_native_key(self):
        mod = self.module()
        modules = self.native_modules()
        modules["hermes_cli.auth"].read_credential_pool.side_effect = RuntimeError("PRIVATE_SECRET")
        with mock.patch.dict(sys.modules, modules):
            self.assertEqual(mod._resolve_credentials(), [("Key 1 (native)", "FAKE_A")])

    def test_no_credentials_and_resolution_failure(self):
        mod = self.module()
        with mock.patch.dict(sys.modules, self.native_modules(primary=None)):
            self.assertEqual(mod._resolve_credentials(), [])
        with mock.patch.object(mod, "_resolve_credentials", return_value=[]):
            self.assertEqual(mod.fetch_openrouter_quota().unavailable_reason, "no-credentials")
        with mock.patch.object(mod, "_resolve_credentials", side_effect=RuntimeError("PRIVATE_SECRET")):
            result = mod.fetch_openrouter_quota()
        self.assertEqual(result.unavailable_reason, "fetch-error")
        self.assertNotIn("PRIVATE_SECRET", repr(result))

    def test_distinct_keys_only_request_free_counters(self):
        def get(url, key):
            self.assertEqual(url, "https://openrouter.ai/api/v1/key")
            return {"data": {"free_model_daily_requests": {"used": 12, "limit": 50, "remaining": 38},
                             "usage": 10, "limit": 100, "hash": "PRIVATE_HASH"}}, None
        result, calls = self.fetch(get)
        self.assertTrue(result.has_data())
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(len(result.windows), 2)
        self.assertTrue(all(w.used_percent == 24 for w in result.windows))
        self.assertEqual(result.details, [])
        self.assertTrue(result.windows[0].label.startswith("FREE 1"))
        self.assertTrue(result.windows[1].label.startswith("FREE 2"))
        for forbidden in ("USD", "wallet", "PRIVATE_HASH", "FAKE_A", "FAKE_B", "native", "saved"):
            self.assertNotIn(forbidden, repr(result))

    def test_duplicates_are_not_queried_twice(self):
        mod = self.module()
        modules = self.native_modules(pool=[{"access_token": "FAKE_A"}, {"access_token": "FAKE_B"}, {"access_token": "FAKE_B"}])
        with mock.patch.dict(sys.modules, modules), mock.patch.object(mod, "_get_json", return_value=({"data": {}}, None)) as get:
            mod.fetch_openrouter_quota()
        self.assertEqual(get.call_count, 2)

    def test_partial_failure_keeps_good_counter(self):
        def get(url, key):
            if key == "FAKE_A":
                return None, "auth-failed"
            return {"data": {"free_model_daily_requests": {"used": 12, "limit": 50, "remaining": 38}}}, None
        result, _ = self.fetch(get)
        self.assertTrue(result.has_data())
        self.assertEqual(len(result.windows), 1)
        self.assertEqual(result.details, ["FREE 1: unavailable (auth-failed)"])

    def test_all_failures_are_not_reported_as_success(self):
        result, _ = self.fetch(lambda *_: (None, "http-429"))
        self.assertEqual(result.unavailable_reason, "no-data")
        self.assertFalse(result.has_data())
        self.assertIn("FREE 2: unavailable (http-429)", result.details)

    def test_hung_requests_have_one_shared_deadline(self):
        mod = self.module()
        release = threading.Event()
        def get(url, key):
            if key == "FAKE_A":
                release.wait(2)
            return {"data": {"free_model_daily_requests": {"used": 0, "limit": 50, "remaining": 50}}}, None
        try:
            with mock.patch.object(mod, "_FETCH_BUDGET_S", 0.05):
                start = time.monotonic()
                result, _ = self.fetch(get)
            self.assertLess(time.monotonic() - start, 0.5)
            before = dataclasses.asdict(result)
            self.assertIn("FREE 1: unavailable (timeout)", result.details)
            self.assertEqual(len(result.windows), 1)
        finally:
            release.set()
        self.assertEqual(dataclasses.asdict(result), before)

    def test_malformed_payloads_are_safe(self):
        mod = self.module()
        for payload in (None, [], {}, {"data": []}, {"data": {"limit": True, "usage": "NaN"}}, {"data": {"label": "PRIVATE_SECRET"}}):
            with self.subTest(payload=payload), mock.patch.object(mod, "_get_json", return_value=(payload, None)):
                windows, details = mod._key_result("FREE", "FAKE_A")
            self.assertEqual(windows, [])
            expected = "FREE: counter not reported" if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else "FREE: invalid response"
            self.assertEqual(details, [expected])

    def test_http_errors_are_safe_and_redirects_are_blocked(self):
        mod = self.module()
        for exc, reason in [(HTTPError("https://test", 401, "PRIVATE_SECRET", Message(), None), "auth-failed"),
                            (HTTPError("https://test", 429, "PRIVATE_SECRET", Message(), None), "http-429"),
                            (TimeoutError("PRIVATE_SECRET"), "timeout"), (RuntimeError("PRIVATE_SECRET"), "fetch-error")]:
            with self.subTest(reason=reason), mock.patch.object(mod, "_urlopen", side_effect=exc):
                self.assertEqual(mod._get_json("https://openrouter.ai/api/v1/key", "FAKE_A"), (None, reason))
        from quota_providers.base import NoRedirectHandler
        self.assertIsNone(NoRedirectHandler().redirect_request(None, None, 302, "", {}, "https://elsewhere.invalid"))

    def test_http_request_and_body_limits(self):
        mod = self.module()
        for body, expected in [(b'{"data": {}}', ({"data": {}}, None)), (b'PRIVATE_SECRET', (None, "bad-json")), (b'x' * (1024 * 1024 + 1), (None, "response-too-large"))]:
            with mock.patch.object(mod, "_urlopen", return_value=BytesIO(body)) as get:
                self.assertEqual(mod._get_json("https://openrouter.ai/api/v1/key", "FAKE_A"), expected)
            request = get.call_args.args[0]
            self.assertEqual(request.get_method(), "GET")
            self.assertEqual(request.get_header("Authorization"), "Bearer FAKE_A")
            self.assertLessEqual(get.call_args.kwargs["timeout"], 15)



if __name__ == "__main__":
    unittest.main()
