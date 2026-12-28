"""Truthful two-track Nous Portal adapter. No inferred opening balances."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional

from .base import AccountBalance, QuotaResult, QuotaWindow, WindowEvidence

ACCOUNT_SOURCE = "GET /api/oauth/account"


def amount(value) -> Optional[Decimal]:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    try:
        n = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return n if n.is_finite() else None


def text(n):
    return str(n) if n is not None else None


@dataclass(frozen=True)
class FreeQuotaObservation:
    """Integration seam ONLY: must come from a verified free/rate usage endpoint.

    Published RPM/TPM limits, paid usage_window gauges and tool_access flags
    are not observations. The current Portal account endpoint has none.
    """
    used: object
    limit: object
    window_seconds: object
    source: str
    reset_at: Optional[str] = None


def free_window(observation: Optional[FreeQuotaObservation] = None) -> QuotaWindow:
    evidence = WindowEvidence(source=ACCOUNT_SOURCE,
                              unknown_reason="Free used/limit/window not reported")
    result = QuotaWindow(label="Free quota", evidence=evidence)
    if observation is None:
        return result
    used, limit, seconds = map(amount, (observation.used, observation.limit, observation.window_seconds))
    if (used is None or used < 0 or limit is None or limit <= 0
            or seconds is None or seconds <= 0 or not observation.source):
        evidence.unknown_reason = "Invalid free used/limit/window"
        return result
    result.used_percent = float(min(Decimal(100), used / limit * 100))
    result.reset_at = observation.reset_at
    result.window_seconds = int(seconds)
    result.evidence = WindowEvidence(source=observation.source, numerator=text(used),
                                    denominator=text(limit), denominator_kind="provider-free-limit",
                                    window_seconds=text(seconds))
    return result


# Server gauge ids -> display titles, matching agent/usage_gauges.py wording so
# /usage and the quota card agree. Unknown ids keep the server's label.
_GAUGE_TITLES = {
    "day": "Today",
    "week": "This week",
    "month": "This month",
    "top_tier": "Large models (monthly)",
}
_GAUGE_WINDOW_SECONDS = {
    "day": 86_400,
    "week": 7 * 86_400,
    "month": 30 * 86_400,
    "top_tier": 30 * 86_400,
}


def _gauge_reset_iso(value) -> Optional[str]:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _gauge_window(gauge) -> Optional[QuotaWindow]:
    """One provider allowance: used_bp is 0..10000, so percent == bp / 100.

    Accepts both ``agent.usage_gauges.WindowGauge`` objects and raw portal dicts;
    a gauge without an integer used_bp is dropped rather than guessed.
    """
    if isinstance(gauge, dict):
        gid, label = gauge.get("id"), gauge.get("label")
        bp, reset = gauge.get("used_bp"), gauge.get("resets_at_ms")
    else:
        gid, label = getattr(gauge, "id", None), getattr(gauge, "label", None)
        bp, reset = getattr(gauge, "used_bp", None), getattr(gauge, "resets_at_ms", None)
    if not isinstance(gid, str) or not gid:
        return None
    if isinstance(bp, bool) or not isinstance(bp, int) or not 0 <= bp <= 10_000:
        return None
    title = _GAUGE_TITLES.get(gid) or (label.strip() if isinstance(label, str) and label.strip() else gid)
    evidence = WindowEvidence(
        source=ACCOUNT_SOURCE,
        numerator=str(bp),
        denominator="10000",
        denominator_kind="provider-usage-bp",
    )
    return QuotaWindow(label=title, used_percent=float(Decimal(bp) / Decimal(100)),
                       reset_at=_gauge_reset_iso(reset), evidence=evidence,
                       window_seconds=_GAUGE_WINDOW_SECONDS.get(gid))


def usage_window_rows(account) -> list[QuotaWindow]:
    """Plan allowances from ``usage_window.gauges``; empty for non-window plans."""
    window = getattr(account, "usage_window", None) if account is not None else None
    gauges = getattr(window, "gauges", None) if window is not None else None
    if not gauges:
        return []
    rows = [_gauge_window(g) for g in gauges]
    return [row for row in rows if row is not None]


def account_to_result(account, *, free_observation=None) -> QuotaResult:
    evidence = WindowEvidence(source=ACCOUNT_SOURCE, unknown_reason="Balance denominator not reported")
    money = QuotaWindow(label="Money", evidence=evidence)
    result = QuotaResult(label="nous", windows=[money, free_window(free_observation)])
    if account is None or not getattr(account, 'logged_in', False):
        evidence.unknown_reason = "Not logged in"
        result.windows[1].evidence.unknown_reason = "Not logged in"
        return result
    if getattr(account, 'source', None) != 'account_api' or not getattr(account, 'fresh', False):
        evidence.unknown_reason = "Fresh account API unavailable"
        result.windows[1].evidence.unknown_reason = "Fresh account API unavailable"
        return result
    access = getattr(account, 'paid_service_access_info', None)
    sub = getattr(account, 'subscription', None)
    result.plan = getattr(sub, 'plan', None)
    balance = amount(getattr(access, 'total_usable_credits', None))
    subscription = amount(getattr(access, 'subscription_credits_remaining', None))
    purchased = amount(getattr(access, 'purchased_credits_remaining', None))
    monthly = amount(getattr(sub, 'monthly_credits', None))
    sub_remaining = amount(getattr(sub, 'credits_remaining', None))
    rollover = amount(getattr(sub, 'rollover_credits', None))
    evidence.numerator = text(balance)
    if balance is not None:
        result.account_balances = [AccountBalance(currency="USD", total_balance=text(balance),
            granted_balance=text(subscription), topped_up_balance=text(purchased))]
    # A monthly grant is a denominator for the entire wallet ONLY when every
    # other component is explicitly zero and the provider's remaining fields
    # agree. A remaining top-up is NOT its original principal. Neither spend
    # caps, monthly prices nor purchasing-power ceilings define wallet total.
    if (balance is not None and monthly is not None and monthly > 0
            and purchased == 0 and rollover == 0
            and subscription == sub_remaining == balance and balance <= monthly):
        money.used_percent = float(max(Decimal(0), min(Decimal(100), (monthly - balance) / monthly * 100)))
        evidence.denominator = text(monthly)
        evidence.denominator_kind = "provider-monthly-grant-only-wallet"
        evidence.unknown_reason = None
        money.reset_at = getattr(sub, 'current_period_end', None)
        money.window_seconds = 30 * 86_400
    elif balance is None:
        evidence.unknown_reason = "Balance not reported"
    elif purchased is not None and purchased != 0:
        evidence.unknown_reason = "Top-up opening principal not reported; choose wallet baseline"
    elif rollover is not None and rollover != 0:
        evidence.unknown_reason = "Rollover opening grant not reported; choose wallet baseline"
    elif monthly is not None and monthly > 0 and balance > monthly:
        evidence.unknown_reason = "Balance exceeds monthly grant; choose wallet baseline"
    # Keep diagnostics out of the primary view, including any native error.
    # A usage-window plan reports its real allowances; the free-tier quota row
    # means nothing there, so the provider's own gauges replace it.
    rows = usage_window_rows(account)
    if rows:
        result.windows = [result.windows[0], *rows]
        window = getattr(account, "usage_window", None)
        paused = getattr(window, "paused_reason", None) if window is not None else None
        if isinstance(paused, str) and paused:
            result.details.append(f"Included usage paused: {paused}")
        else:
            notes = [f"{label} {'on' if value else 'off'}" for label, value in (
                ("Auto top-up", getattr(window, "auto_top_up_enabled", None)),
                ("Keep going on credits", getattr(window, "keep_going_on_credits", None)),
            ) if isinstance(value, bool)]
            if notes:
                result.details.append("\u00a0\u00a0\u00a0•\u00a0\u00a0\u00a0".join(notes))
    return result


def fetch_nous_quota() -> QuotaResult:
    try:
        from hermes_cli.nous_account import get_nous_portal_account_info
        return account_to_result(get_nous_portal_account_info(force_fresh=True))
    except Exception:
        result = account_to_result(None)
        for window in result.windows:
            window.evidence.unknown_reason = "Account API unavailable"
        return result
