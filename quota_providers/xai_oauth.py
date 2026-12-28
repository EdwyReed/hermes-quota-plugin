"""Grok subscription billing via Hermes xai-oauth (no browser or token rotation)."""
from __future__ import annotations

import json
import math
import re
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional

from .base import QuotaResult, QuotaWindow, WindowEvidence, build_unavailable, urlopen_no_redirect

# Deliberately pinned: never send OAuth to a configured inference URL or follow redirects.
_BILLING_URL = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"


def _timestamp(value: object) -> Optional[str]:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).isoformat() if dt.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _parse_billing(data: object) -> QuotaResult:
    invalid = build_unavailable("grok", "invalid-billing-response")
    cfg = data.get("config") if isinstance(data, dict) else None
    if not isinstance(cfg, dict):
        return invalid
    period = cfg.get("currentPeriod")
    label = None
    reset = None
    window_seconds = None
    if isinstance(period, dict):
        period_type = period.get("type")
        if isinstance(period_type, str):
            label = {"USAGE_PERIOD_TYPE_WEEKLY": "Weekly Limit", "USAGE_PERIOD_TYPE_MONTHLY": "Monthly Limit"}.get(period_type)
            window_seconds = {"USAGE_PERIOD_TYPE_WEEKLY": 7 * 86_400, "USAGE_PERIOD_TYPE_MONTHLY": 30 * 86_400}.get(period_type)
        reset = _timestamp(period.get("end"))
    elif "monthlyLimit" in cfg and "used" in cfg:
        label = "Monthly Limit"
        window_seconds = 30 * 86_400
        reset = _timestamp(cfg.get("billingPeriodEnd"))
    if label is None:
        return invalid
    used = cfg.get("creditUsagePercent")
    if "creditUsagePercent" in cfg:
        if isinstance(used, bool) or not isinstance(used, (int, float)) or not math.isfinite(used) or not 0 <= used <= 100:
            return invalid
        used = float(used)
    elif "monthlyLimit" in cfg and "used" in cfg:
        try:
            numerator = cfg["used"]["val"]
            denominator = cfg["monthlyLimit"]["val"]
            if isinstance(numerator, bool) or isinstance(denominator, bool):
                return invalid
            numerator, denominator = Decimal(str(numerator)), Decimal(str(denominator))
            if not numerator.is_finite() or not denominator.is_finite() or numerator < 0 or denominator <= 0 or numerator > denominator:
                return invalid
            used = float(100 * numerator / denominator)
        except (KeyError, TypeError, InvalidOperation, ValueError):
            return invalid
    # Absence is not an explicit percentage. Keep the real reset window visible,
    # but never infer 0% from a missing field or from a prepaid balance.
    if used is None and reset is None:
        return invalid
    evidence = WindowEvidence(source="xai-oauth-billing", unknown_reason="usage-percent-not-reported" if used is None else None)
    return QuotaResult(
        label="grok", windows=[QuotaWindow(label, used, reset, evidence, window_seconds=window_seconds)],
        details=[],  # Provenance and unknown reason remain in window evidence.
    )


def _saved_rows():
    """Snapshot canonical local/root stores, never load/select a runtime pool.

    Unlike inference selection, quota inventory includes BOTH pool entries and
    the singleton. Core's singleton resolver hides independent pool accounts;
    core's nominal store readers may create corruption backups. Read JSON only.
    Other profiles and third-party credential stores are deliberately excluded.
    """
    from hermes_constants import get_hermes_home, get_default_hermes_root
    from .codex import _read_store
    rows = []
    for home in dict.fromkeys((get_hermes_home(), get_default_hermes_root())):
        store = _read_store(home / "auth.json")
        pool = store.get("credential_pool", {})
        entries = pool.get("xai-oauth", []) if isinstance(pool, dict) else []
        def priority(row):
            value = row.get("priority") if isinstance(row, dict) else None
            return value if not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value) else math.inf
        if isinstance(entries, list):
            rows.extend(row for row in sorted(entries, key=priority) if isinstance(row, dict))
        providers = store.get("providers", {})
        state = providers.get("xai-oauth", {}) if isinstance(providers, dict) else {}
        tokens = state.get("tokens") if isinstance(state, dict) else None
        if isinstance(tokens, dict):
            rows.append(tokens)
    return rows


def _email(value):
    """Accept explicit email fields only, never derive an address from an ID/label."""

    if not isinstance(value, str) or len(value) > 254:
        return ""
    value = value.strip()
    return value if re.fullmatch(r"[^\s@\x00-\x1f\x7f]+@[^\s@\x00-\x1f\x7f]+\.[^\s@\x00-\x1f\x7f]+", value) and not any(unicodedata.category(c).startswith('C') for c in value) else ""


def _saved_email(row, claims):
    from .codex import _claims
    # The ID token must belong to this access-token subject, not another grant.
    identity = _claims(row.get("id_token", ""))
    if not (claims.get("sub") and claims.get("iss") and all(identity.get(k) == claims.get(k) for k in ("sub", "iss"))):
        identity = {}
    metadata = row.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    return next((email for source in (claims, identity, row, metadata)
                 for key in ("email", "account_email") if (email := _email(source.get(key)))), "")


def _credentials(with_labels=False):
    """Private JWT identity hints dedupe aliases; never expose claims or tokens.

    Claims are grouping hints, not authentication proof. Keep distinct billing
    principals/teams separate; opaque tokens collapse only exact duplicates.
    First saved priority owns ordering; freshest access token owns billing GET.
    """
    import hashlib
    from .codex import _claims
    unique = {}
    emails = {}
    for row in _saved_rows():
        token = row.get("access_token")
        if not isinstance(token, str) or not token.strip():
            continue
        token = token.strip()
        claims = _claims(token)
        subject, issuer = claims.get("sub"), claims.get("iss")
        identity = ("jwt", issuer, subject, claims.get("principal_type"), claims.get("principal_id"), claims.get("team_id")) if isinstance(subject, str) and subject and isinstance(issuer, str) and issuer else ("opaque", token)
        # JSON normalization also avoids unhashable malformed local claims.
        key = json.dumps(identity, sort_keys=True)
        email = _saved_email(row, claims)
        if email and key not in emails:
            emails[key] = email
        expiry = claims.get("exp")
        expiry = expiry if not isinstance(expiry, bool) and isinstance(expiry, (int, float)) and math.isfinite(expiry) else 0
        if key not in unique or expiry > unique[key][2]:
            unique[key] = ("oauth-" + hashlib.sha256(key.encode()).hexdigest()[:16], token, expiry)
    return [(*credential, emails.get(key, "")) if with_labels else credential
            for key, credential in unique.items()]


def _fetch_token(token, deadline):
    if deadline.expired():
        return build_unavailable("grok", "timeout")
    req = urllib.request.Request(_BILLING_URL, headers={"Authorization": "Bearer " + token, "Accept": "application/json"}, method="GET")
    try:
        with urlopen_no_redirect(req, timeout=deadline.slice(15)) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return build_unavailable("grok", {401: "auth-failed", 403: "access-denied", 429: "rate-limited"}.get(exc.code, f"http-{exc.code}"))
    except (ValueError, UnicodeError):
        return build_unavailable("grok", "invalid-billing-response")
    except Exception as exc:
        return build_unavailable("grok", f"fetch-error:{type(exc).__name__}")
    return _parse_billing(data)


def fetch_xai_oauth_quota() -> Optional[QuotaResult]:
    """Independent account rows, one shared 15s budget, zero credential mutation.

    The first saved pool account occupies the existing `grok` row, NOT the
    resolver-selected singleton. Other accounts use the established sibling-row
    contract. Percentages are never combined and failed/unknown accounts remain
    visible. None alone retains the legacy browser opt-in path.
    """
    import queue
    import threading
    from contextvars import copy_context
    from .base import Deadline, QuotaAccount
    deadline = Deadline(15)
    try:
        credentials = _credentials(with_labels=True)
    except ImportError:
        return None  # standalone/older runtime without canonical home helpers
    except Exception:
        return build_unavailable("grok", "auth-read-error")
    if not credentials:
        return None
    completed = queue.Queue()
    def worker(index, token):
        try:
            result = _fetch_token(token, deadline)
        except Exception:
            result = build_unavailable("grok", "fetch-error")
        completed.put((index, result))
    for index, (_, token, _, _) in enumerate(credentials):
        threading.Thread(target=copy_context().run, args=(worker, index, token), daemon=True).start()
    results = {}
    while len(results) < len(credentials):
        try:
            index, result = completed.get(timeout=deadline.remaining())
        except queue.Empty:
            break
        results[index] = result
    primary = results.setdefault(0, build_unavailable("grok", "timeout"))
    for index, (account_id, _, _, email) in enumerate(credentials):
        result = results.get(index, build_unavailable("grok", "timeout"))
        label = email or f"Аккаунт {index + 1}"
        if index == 0:
            primary.account_label = label
            primary.account_id = account_id
        else:
            primary.accounts.append(QuotaAccount(id=account_id, label=label, windows=result.windows, plan=result.plan, unavailable_reason=result.unavailable_reason, details=result.details))
    return primary