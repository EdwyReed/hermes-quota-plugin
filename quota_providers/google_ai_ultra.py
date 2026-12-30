# -*- coding: utf-8 -*-
"""Google AI Ultra plan quota fetcher — plugin standalone copy.

Reads the user's pooled monthly allowance from
``GET https://generativelanguage.googleapis.com/v1alpha:getUsagePerUserQuota``
using the active Google account managed by Hermes' ``google`` provider plugin.
Never attaches DPoP headers (those belong only on ``oauth2.googleapis.com/token``)
and never follows HTTP redirects.

Expected response shape::

    {
      "remainingPercentage": 98.5,
      "resetTime": "2027-01-31T08:00:00Z",
      "modelUsages": [
        {"modelId": "gemini-4-neon", "usedPercentage": 72.5},
        {"modelId": "gemini-4-hydrogen", "usedPercentage": 27.5}
      ]
    }
"""

from __future__ import annotations

import hashlib
import importlib
import json
import math
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Optional

from .base import (
    Deadline,
    QuotaResult,
    QuotaWindow,
    WindowEvidence,
    build_unavailable,
    urlopen_no_redirect,
)

_PROVIDER_ID = "google-ai-ultra"
# Deliberately pinned: never send OAuth bearer to a configured inference URL.
_QUOTA_URL = "https://generativelanguage.googleapis.com/v1alpha:getUsagePerUserQuota"
_BUDGET_S = 15.0
_REQUEST_TIMEOUT_S = 10.0
_MAX_HTTP_BYTES = 65536
_MAX_ERROR_BYTES = 4096
_MAX_MODEL_SHARES = 5
_MONTHLY_WINDOW_SECONDS = 30 * 86_400
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._/-]{1,160}$")


def _load_google_auth() -> Any:
    """Resolve the active ``google`` provider plugin's ``account_auth`` module."""
    try:
        import providers

        profile = providers.get_provider_profile(_PROVIDER_ID)
    except Exception:
        return None
    if profile is None:
        return None
    mod_name = getattr(type(profile), "__module__", "")
    if not isinstance(mod_name, str) or "." not in mod_name:
        return None
    pkg = mod_name.rsplit(".", 1)[0]
    try:
        return importlib.import_module(f"{pkg}.account_auth")
    except Exception:
        return None


def _account_id(sub: str) -> str:
    """Opaque, stable account identity for quota history; never exposes raw sub."""
    return "quota-" + hashlib.sha256(f"{_PROVIDER_ID}:{sub}".encode("utf-8")).hexdigest()


def _percent(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or not 0.0 <= value <= 100.0:
        return None
    return round(float(value), 1)


def _timestamp(value: object) -> Optional[str]:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).isoformat() if dt.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _format_pct(value: float) -> str:
    return f"{int(value)}%" if value == int(value) else f"{value:.1f}%"


def _model_shares_detail(items: object) -> Optional[str]:
    if not isinstance(items, list):
        return None
    shares: list[tuple[str, float]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        model = item.get("modelId")
        share = _percent(item.get("usedPercentage"))
        if isinstance(model, str) and _MODEL_ID_RE.fullmatch(model) and share:
            shares.append((model, share))
    if not shares:
        return None
    shares.sort(key=lambda pair: (-pair[1], pair[0]))
    parts = [f"{model} {_format_pct(share)}" for model, share in shares[:_MAX_MODEL_SHARES]]
    return "Model share: " + ", ".join(parts)


def _get_json(token: str, *, timeout: float) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
    req = urllib.request.Request(
        _QUOTA_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "User-Agent": "Hermes-Agent",
        },
        method="GET",
    )
    try:
        with urlopen_no_redirect(req, timeout=timeout) as resp:
            raw = resp.read(_MAX_HTTP_BYTES + 1)
    except urllib.error.HTTPError as e:
        try:
            txt = e.read(_MAX_ERROR_BYTES).decode("utf-8", "replace")
        except Exception:
            txt = ""
        if e.fp is not None:
            e.close()
        return None, {"code": e.code, "body": txt}
    except TimeoutError:
        return None, {"timeout": True}
    except urllib.error.URLError as e:
        if isinstance(getattr(e, "reason", None), TimeoutError):
            return None, {"timeout": True}
        return None, {"transport": True}
    except OSError:
        return None, {"transport": True}

    if len(raw) > _MAX_HTTP_BYTES:
        return None, {"error": "bad-json"}
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except (ValueError, UnicodeError):
        return None, {"error": "bad-json"}
    if not isinstance(data, dict):
        return None, {"error": "bad-json"}
    return data, None


def _parse_quota(data: dict[str, Any], account_id: str) -> Optional[QuotaResult]:
    remaining = _percent(data.get("remainingPercentage"))
    if remaining is None:
        return None
    used = round(100.0 - remaining, 1)
    reset_iso = _timestamp(data.get("resetTime"))
    details: list[str] = []
    if used > 0:
        share_line = _model_shares_detail(data.get("modelUsages"))
        if share_line:
            details.append(share_line)
    return QuotaResult(
        label=_PROVIDER_ID,
        windows=[
            QuotaWindow(
                label="Monthly",
                used_percent=used,
                reset_at=reset_iso,
                key="monthly",
                window_seconds=_MONTHLY_WINDOW_SECONDS,
                evidence=WindowEvidence(source="google-ai-ultra-quota"),
            )
        ],
        plan=None,
        details=details,
        account_id=account_id,
    )


def _map_http_error(err: dict[str, Any]) -> str:
    if err.get("timeout"):
        return "timeout"
    if err.get("transport"):
        return "fetch-error"
    if isinstance(err.get("error"), str) and err["error"]:
        return err["error"]
    code = err.get("code")
    if code == 401:
        return "auth-failed"
    if code == 403:
        txt_lower = str(err.get("body") or "").lower()
        if any(marker in txt_lower for marker in ("invalid_token", "unauthorized", "unauthenticated")):
            return "auth-failed"
        return "http-403"
    if isinstance(code, int):
        return f"http-{code}"
    return "fetch-error"


def fetch_google_ai_ultra_quota() -> QuotaResult:
    auth = _load_google_auth()
    if auth is None:
        return build_unavailable(_PROVIDER_ID, "no-credentials")
    try:
        store = auth.GoogleAccountStore()
        effective, _ = store.resolve_effective_store()
        active = effective.get_account()
    except Exception:
        return build_unavailable(_PROVIDER_ID, "fetch-error")
    sub = getattr(active, "sub", None) if active is not None else None
    if not isinstance(sub, str) or not sub.strip():
        return build_unavailable(_PROVIDER_ID, "no-credentials")
    sub = sub.strip()

    deadline = Deadline(_BUDGET_S)
    data: Optional[dict[str, Any]] = None
    err: Optional[dict[str, Any]] = None
    for force in (False, True):
        if deadline.expired():
            return build_unavailable(_PROVIDER_ID, "timeout")
        try:
            grant = auth.ensure_fresh_access_token(store=effective, sub=sub, force=force)
        except Exception as exc:
            if getattr(exc, "relogin_required", False):
                return build_unavailable(_PROVIDER_ID, "auth-failed")
            if getattr(exc, "code", None) in {"no_credentials", "not_logged_in", "account_not_found"}:
                return build_unavailable(_PROVIDER_ID, "no-credentials")
            return build_unavailable(_PROVIDER_ID, "token-refresh-failed")
        if not isinstance(grant, dict) or grant.get("sub") != sub:
            return build_unavailable(_PROVIDER_ID, "auth-failed")
        token = grant.get("access_token")
        if not isinstance(token, str) or not token.strip():
            return build_unavailable(_PROVIDER_ID, "auth-failed")
        timeout = deadline.slice(_REQUEST_TIMEOUT_S)
        if timeout <= 0.0:
            return build_unavailable(_PROVIDER_ID, "timeout")
        data, err = _get_json(token.strip(), timeout=timeout)
        if err is not None and err.get("code") == 401 and not force:
            continue
        break

    if err is not None:
        return build_unavailable(_PROVIDER_ID, _map_http_error(err))
    if not isinstance(data, dict):
        return build_unavailable(_PROVIDER_ID, "bad-json")

    try:
        after_store, _ = store.resolve_effective_store()
        current = after_store.get_account()
    except Exception:
        current = None
    if current is None or getattr(current, "sub", None) != sub:
        return build_unavailable(_PROVIDER_ID, "no-data")

    result = _parse_quota(data, _account_id(sub))
    if result is None:
        return build_unavailable(_PROVIDER_ID, "no-data")
    return result


from .registry import register as _register  # noqa: E402

_register(_PROVIDER_ID, require_account_id=True)(fetch_google_ai_ultra_quota)
