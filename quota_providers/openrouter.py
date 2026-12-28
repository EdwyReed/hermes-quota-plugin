"""OpenRouter FREE daily requests from read-only /api/v1/key.

Only validated upstream counters are displayed. Credential counters stay
separate: /key does not establish account identity. No billing endpoints.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import queue
import threading
import time
import urllib.error
import urllib.request

from .base import QuotaResult, QuotaWindow, build_unavailable, urlopen_no_redirect
from .registry import register

_BASE_URL = "https://openrouter.ai/api/v1"
_FETCH_BUDGET_S = 10.0
_HTTP_TIMEOUT_S = 7.0


def _env_value(name):
    # Core handles the active profile and deliberate .env edits over stale
    # inherited values. Do not scan unrelated environment variables ourselves.
    from hermes_cli.config import get_env_value_prefer_dotenv

    return get_env_value_prefer_dotenv(name)


def _resolve_credentials() -> list[tuple[str, str]]:
    """Read native credentials + saved pool without selecting/rotating it."""
    candidates = []
    resolution_failed = False
    try:
        from hermes_cli.runtime_provider import resolve_runtime_provider

        # Pin the quota endpoint, bypassing runtime pool load/select, which can
        # seed/persist credentials and alter rotation/cooldown state. Never use
        # the currently selected model's custom endpoint for billing requests.
        primary = resolve_runtime_provider(
            requested="openrouter", explicit_base_url=_BASE_URL,
            explicit_api_key=_env_value("OPENROUTER_API_KEY") or None,
        ).get("api_key")
        candidates.append(("native", primary))
    except Exception:
        resolution_failed = True
    try:
        from hermes_cli.auth import read_credential_pool

        for entry in read_credential_pool("openrouter"):
            if not isinstance(entry, dict):
                continue
            source = entry.get("source")
            if isinstance(source, str) and source.startswith("env:"):
                # Env-backed rows can be secret-free on disk; do not resurrect
                # a stale stored token if that environment reference is absent.
                try:
                    secret = _env_value(source.split(":", 1)[1].strip())
                except Exception:
                    resolution_failed = True
                    continue
                candidates.append(("environment", secret))
            else:
                candidates.append(("saved", entry.get("access_token") or entry.get("runtime_api_key")))
    except Exception:
        resolution_failed = True
    result, seen = [], set()
    for source, secret in candidates:
        if not isinstance(secret, str) or not secret.strip():
            continue
        secret = secret.strip()
        if secret in seen:
            continue
        seen.add(secret)  # Equality only, private: no IDs, hashes or key suffixes.
        result.append((f"Key {len(result) + 1} ({source})", secret))
    if not result and resolution_failed:
        raise RuntimeError("credential-resolution-failed") from None
    return result


# Never forward a bearer credential to another endpoint (see base.NoRedirectHandler).
_urlopen = urlopen_no_redirect


def _get_json(url, secret):
    """Return (payload, safe reason), never response bodies or exception text."""
    try:
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {secret}", "Accept": "application/json",
        })
        with _urlopen(req, timeout=_HTTP_TIMEOUT_S) as response:
            body = response.read(1024 * 1024 + 1)
        if len(body) > 1024 * 1024:
            return None, "response-too-large"
        try:
            return json.loads(body), None
        except (ValueError, UnicodeError):
            return None, "bad-json"
    except urllib.error.HTTPError as exc:
        code = exc.code
        if exc.fp is not None:
            exc.close()
        return None, "auth-failed" if code == 401 else f"http-{code}"
    except TimeoutError:
        return None, "timeout"
    except Exception:
        return None, "fetch-error"


def _free_requests(label, data):
    """Use complete, consistent JSON integer counters only; never infer counts."""
    counter = data.get("free_model_daily_requests")
    if counter is None:
        return [], f"{label}: counter not reported"
    if not isinstance(counter, dict):
        return [], f"{label}: invalid counter"
    used, limit, remaining = (counter.get(k) for k in ("used", "limit", "remaining"))
    if (any(type(v) is not int or not 0 <= v <= 10**12 for v in (used, limit, remaining))
            or remaining != max(0, limit - used)):
        return [], f"{label}: invalid counter"
    # Next UTC midnight is documented policy, not a rolling 24-hour estimate.
    reset = (datetime.now(timezone.utc) + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return [QuotaWindow(
        label=f"{label} · {remaining} / {limit} left",
        used_percent=min(100.0, used / limit * 100) if limit > 0 else None,
        reset_at=reset.isoformat(),
        window_seconds=86_400,
    )], None


def _key_result(label, secret):
    try:
        payload, error = _get_json(f"{_BASE_URL}/key", secret)
        if error:
            return [], [f"{label}: unavailable ({error})"]
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            return [], [f"{label}: invalid response"]
        windows, error = _free_requests(label, data)
        return windows, [error] if error else []
    except Exception:
        return [], [f"{label}: unavailable (fetch-error)"]


@register("openrouter")
def fetch_openrouter_quota() -> QuotaResult:
    try:
        credentials = _resolve_credentials()
        if not credentials:
            return build_unavailable("openrouter", "no-credentials")
        completed = queue.Queue()
        deadline = time.monotonic() + _FETCH_BUDGET_S

        def worker(index, label, secret):
            completed.put((index, _key_result(label, secret)))

        # Independent reads under one deadline. No wallet requests, pool writes
        # or account-level aggregation. Generated ordinals reveal no identity.
        labels = ["FREE" if len(credentials) == 1 else f"FREE {i + 1}" for i in range(len(credentials))]
        for index, (_, secret) in enumerate(credentials):
            threading.Thread(target=worker, args=(index, labels[index], secret), daemon=True).start()
        results = {}
        while len(results) < len(credentials):
            try:
                index, result = completed.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                break
            results[index] = result
        windows, details = [], []
        for index, label in enumerate(labels):
            ws, ds = results.get(index, ([], [f"{label}: unavailable (timeout)"]))
            windows.extend(ws)
            details.extend(ds)
        return QuotaResult(label="openrouter", windows=windows, details=details,
                           unavailable_reason=None if windows else "no-data")
    except Exception:
        return build_unavailable("openrouter", "fetch-error")
