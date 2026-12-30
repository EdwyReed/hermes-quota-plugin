"""Offline tests for the Google AI Ultra quota fetcher."""

from __future__ import annotations

import dataclasses
import io
import json
import threading
import unittest
import urllib.error
from email.message import Message
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from typing import Optional
from unittest import mock


def _fake_resp(payload: bytes):
    class _Resp:
        def __init__(self, body: bytes):
            self._buf = io.BytesIO(body)

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    return _Resp(payload)


def _make_auth(sub: str = "sub-12345", token: str = "tok-secret-value", *,
               ensure_fn=None, after_sub: Optional[str] = None):
    active = SimpleNamespace(sub=sub, email="user@example.com")
    calls = {"get_account": 0, "ensure": []}

    class _Store:
        def resolve_effective_store(self):
            return self, False

        def get_account(self):
            calls["get_account"] += 1
            if calls["get_account"] > 1 and after_sub is not None:
                return SimpleNamespace(sub=after_sub) if after_sub else None
            return active

    def _ensure(*, store, sub, force=False):
        calls["ensure"].append((sub, force))
        if ensure_fn is not None:
            return ensure_fn(store=store, sub=sub, force=force)
        return {"sub": sub, "access_token": token}

    auth = SimpleNamespace(
        GoogleAccountStore=_Store,
        ensure_fresh_access_token=_ensure,
    )
    return auth, calls


class GoogleAiUltraFetcherTests(unittest.TestCase):
    def _mod(self):
        import quota_providers
        from quota_providers import google_ai_ultra

        self.assertIn("google-ai-ultra", quota_providers.PROVIDER_FETCHERS)
        return google_ai_ultra

    def test_registered_with_require_account_id_without_replacing_gemini(self):
        self._mod()
        from quota_providers import PROVIDER_FETCHERS, requires_account_id

        self.assertEqual(
            PROVIDER_FETCHERS["google-ai-ultra"].__module__,
            "quota_providers.google_ai_ultra",
        )
        self.assertTrue(requires_account_id("google-ai-ultra"))
        self.assertEqual(PROVIDER_FETCHERS["gemini"].__module__, "quota_providers.gemini")

    def test_missing_plugin_returns_no_credentials(self):
        mod = self._mod()
        with mock.patch.object(mod, "_load_google_auth", return_value=None):
            res = mod.fetch_google_ai_ultra_quota()
        self.assertEqual(res.unavailable_reason, "no-credentials")
        self.assertEqual(res.windows, [])

    def test_missing_account_returns_no_credentials(self):
        mod = self._mod()

        class _EmptyStore:
            def resolve_effective_store(self):
                return self, False

            def get_account(self):
                return None

        auth = SimpleNamespace(GoogleAccountStore=_EmptyStore, ensure_fresh_access_token=lambda **kw: {})
        with mock.patch.object(mod, "_load_google_auth", return_value=auth):
            res = mod.fetch_google_ai_ultra_quota()
        self.assertEqual(res.unavailable_reason, "no-credentials")

    def test_happy_path_headers_and_no_secret_leak(self):
        mod = self._mod()
        auth, calls = _make_auth(sub="google-sub-99999", token="fixture-access-token")
        seen_reqs = []

        def fake_open(req, timeout=None):
            seen_reqs.append((req, timeout))
            return _fake_resp(json.dumps({
                "remainingPercentage": 98.5,
                "resetTime": "2027-01-31T08:00:00Z",
                "modelUsages": [
                    {"modelId": "gemini-4-hydrogen", "usedPercentage": 27.5},
                    {"modelId": "gemini-4-neon", "usedPercentage": 72.5},
                    {"modelId": "bad model;DROP", "usedPercentage": 50},
                    {"modelId": "gemini-zero", "usedPercentage": 0},
                ],
            }).encode("utf-8"))

        with mock.patch.object(mod, "_load_google_auth", return_value=auth), \
             mock.patch.object(mod, "urlopen_no_redirect", side_effect=fake_open):
            res = mod.fetch_google_ai_ultra_quota()

        self.assertIsNone(res.unavailable_reason)
        self.assertIsNone(res.plan)
        self.assertEqual(len(res.windows), 1)
        win = res.windows[0]
        self.assertEqual(win.label, "Monthly")
        self.assertEqual(win.key, "monthly")
        self.assertEqual(win.used_percent, 1.5)
        self.assertEqual(win.reset_at, "2027-01-31T08:00:00+00:00")
        self.assertEqual(win.window_seconds, 30 * 86_400)
        self.assertEqual(res.details, ["Model share: gemini-4-neon 72.5%, gemini-4-hydrogen 27.5%"])
        self.assertTrue(res.account_id and res.account_id.startswith("quota-"))

        # Verify request hygiene: pinned URL, Bearer auth, never DPoP.
        self.assertEqual(len(seen_reqs), 1)
        req, timeout = seen_reqs[0]
        self.assertEqual(req.full_url, mod._QUOTA_URL)
        self.assertEqual(req.get_method(), "GET")
        headers = {k.lower(): v for k, v in req.header_items()}
        self.assertEqual(headers.get("authorization"), "Bearer fixture-access-token")
        self.assertNotIn("dpop", headers)
        self.assertTrue(0 < timeout <= 10.0)
        self.assertEqual(calls["ensure"], [("google-sub-99999", False)])

        # Verify no secrets/PII leak into serialized result.
        serialized = json.dumps(dataclasses.asdict(res))
        for forbidden in ("fixture-access-token", "google-sub-99999", "user@example.com", "bad model"):
            self.assertNotIn(forbidden, serialized)

    def test_unused_100_remaining_omits_model_shares(self):
        mod = self._mod()
        auth, _ = _make_auth()

        def fake_open(req, timeout=None):
            return _fake_resp(json.dumps({
                "remainingPercentage": 100,
                "resetTime": "2027-01-31T08:00:00Z",
                "modelUsages": [{"modelId": "gemini-4-neon", "usedPercentage": 100}],
            }).encode("utf-8"))

        with mock.patch.object(mod, "_load_google_auth", return_value=auth), \
             mock.patch.object(mod, "urlopen_no_redirect", side_effect=fake_open):
            res = mod.fetch_google_ai_ultra_quota()

        self.assertIsNone(res.unavailable_reason)
        self.assertEqual(res.windows[0].used_percent, 0.0)
        self.assertEqual(res.details, [])

    def test_401_retries_once_with_forced_refresh(self):
        mod = self._mod()
        auth, calls = _make_auth()
        attempt = {"n": 0}

        def fake_open(req, timeout=None):
            attempt["n"] += 1
            if attempt["n"] == 1:
                raise urllib.error.HTTPError(
                    mod._QUOTA_URL, 401, "Unauthorized", Message(), io.BytesIO(b"{}")
                )
            return _fake_resp(json.dumps({"remainingPercentage": 80.0}).encode("utf-8"))

        with mock.patch.object(mod, "_load_google_auth", return_value=auth), \
             mock.patch.object(mod, "urlopen_no_redirect", side_effect=fake_open):
            res = mod.fetch_google_ai_ultra_quota()

        self.assertIsNone(res.unavailable_reason)
        self.assertEqual(res.windows[0].used_percent, 20.0)
        self.assertEqual(calls["ensure"], [("sub-12345", False), ("sub-12345", True)])

    def test_double_401_returns_auth_failed(self):
        mod = self._mod()
        auth, calls = _make_auth()

        def fake_open(req, timeout=None):
            raise urllib.error.HTTPError(
                mod._QUOTA_URL, 401, "Unauthorized", Message(), io.BytesIO(b"{}")
            )

        with mock.patch.object(mod, "_load_google_auth", return_value=auth), \
             mock.patch.object(mod, "urlopen_no_redirect", side_effect=fake_open):
            res = mod.fetch_google_ai_ultra_quota()

        self.assertEqual(res.unavailable_reason, "auth-failed")
        self.assertEqual(len(calls["ensure"]), 2)

    def test_http_errors_and_malformed_payloads(self):
        mod = self._mod()
        auth, _ = _make_auth()

        # 429
        with mock.patch.object(mod, "_load_google_auth", return_value=auth), \
             mock.patch.object(
                 mod, "urlopen_no_redirect",
                 side_effect=urllib.error.HTTPError(mod._QUOTA_URL, 429, "Too Many", Message(), io.BytesIO(b"{}")),
             ):
            self.assertEqual(mod.fetch_google_ai_ultra_quota().unavailable_reason, "http-429")

        # 403 non-auth vs auth
        with mock.patch.object(mod, "_load_google_auth", return_value=auth), \
             mock.patch.object(
                 mod, "urlopen_no_redirect",
                 side_effect=urllib.error.HTTPError(mod._QUOTA_URL, 403, "Forbidden", Message(), io.BytesIO(b"forbidden")),
             ):
            self.assertEqual(mod.fetch_google_ai_ultra_quota().unavailable_reason, "http-403")

        with mock.patch.object(mod, "_load_google_auth", return_value=auth), \
             mock.patch.object(
                 mod, "urlopen_no_redirect",
                 side_effect=urllib.error.HTTPError(mod._QUOTA_URL, 403, "Forbidden", Message(), io.BytesIO(b"UNAUTHENTICATED")),
             ):
            self.assertEqual(mod.fetch_google_ai_ultra_quota().unavailable_reason, "auth-failed")

        # Oversized body
        with mock.patch.object(mod, "_load_google_auth", return_value=auth), \
             mock.patch.object(
                 mod, "urlopen_no_redirect",
                 return_value=_fake_resp(b"x" * (mod._MAX_HTTP_BYTES + 10)),
             ):
            self.assertEqual(mod.fetch_google_ai_ultra_quota().unavailable_reason, "bad-json")

        # Invalid remainingPercentage values (schema surprise, never fabricated)
        for bad_payload in (
            {},
            {"remainingPercentage": True},
            {"remainingPercentage": -5},
            {"remainingPercentage": 105},
            {"remainingPercentage": "50"},
        ):
            with mock.patch.object(mod, "_load_google_auth", return_value=auth), \
                 mock.patch.object(
                     mod, "urlopen_no_redirect",
                     return_value=_fake_resp(json.dumps(bad_payload).encode("utf-8")),
                 ):
                self.assertEqual(mod.fetch_google_ai_ultra_quota().unavailable_reason, "no-data")

    def test_account_switch_mid_flight_is_rejected(self):
        mod = self._mod()
        auth, _ = _make_auth(sub="sub-A", after_sub="sub-B")
        with mock.patch.object(mod, "_load_google_auth", return_value=auth), \
             mock.patch.object(
                 mod, "urlopen_no_redirect",
                 return_value=_fake_resp(json.dumps({"remainingPercentage": 50}).encode("utf-8")),
             ):
            res = mod.fetch_google_ai_ultra_quota()
        self.assertEqual(res.unavailable_reason, "no-data")

    def test_redirect_is_refused_without_replaying_bearer(self):
        mod = self._mod()
        auth, _ = _make_auth(token="secret-bearer-token")
        target_hits = []

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/quota":
                    self.send_response(302)
                    self.send_header("Location", "/leak")
                    self.end_headers()
                else:
                    target_hits.append(self.headers.get("Authorization"))
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"{}")

            def log_message(self, format: str, *args) -> None:
                pass

        server = HTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with mock.patch.object(mod, "_load_google_auth", return_value=auth), \
                 mock.patch.object(mod, "_QUOTA_URL", f"http://127.0.0.1:{port}/quota"):
                res = mod.fetch_google_ai_ultra_quota()
        finally:
            server.shutdown()
            server.server_close()

        self.assertEqual(res.unavailable_reason, "http-302")
        self.assertEqual(target_hits, [])


if __name__ == "__main__":
    unittest.main()
