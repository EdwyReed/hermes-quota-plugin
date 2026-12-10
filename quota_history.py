"""Profile-local quota observations and the shared pace-to-reset forecast."""

from __future__ import annotations

import json
import logging
import math
import re
import os
import threading
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

logger = logging.getLogger(__name__)

HISTORY_FILENAME = "quota_history.json"
MAX_AGE = timedelta(days=30)
MAX_ENTRIES = 20_000
# Two readings five minutes apart prove only that the clock works; the rate
# they imply is dominated by scheduling noise (a burst of sweeps can look like a
# 10%/hour burn). Half an hour is the shortest span worth calling a trend.
MIN_SPAN = timedelta(minutes=30)
MAX_SAMPLE_AGE = timedelta(minutes=30)
SHORT_LOOKBACK = timedelta(hours=3)
LONG_WINDOW_HOURS = 36

_LOCK = threading.Lock()


def _history_path() -> str:
    from hermes_constants import get_hermes_home

    return os.path.join(str(get_hermes_home()), HISTORY_FILENAME)


def _parse_ts(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


_MEMO: dict[str, tuple[tuple[Any, ...], list[dict[str, Any]]]] = {}


def load_history() -> list[dict[str, Any]]:
    """Read the stored readings; unreadable history is empty, never an error.

    Memoized on (mtime_ns, size) so the footer's frequent reads never re-parse
    the file, while a fresh sweep's append is picked up immediately.
    """
    path = _history_path()
    try:
        stat = os.stat(path)
        key: tuple[Any, ...] = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return []
    cached = _MEMO.get(path)
    if cached is not None and cached[0] == key:
        return cached[1]
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, ValueError, UnicodeError, OSError):
        return []
    rows = data.get("readings") if isinstance(data, dict) else None
    result = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    _MEMO[path] = (key, result)
    return result


def _account_id(record):
    value = record.get("account_id") or record.get("id")
    return value.strip() if isinstance(value, str) and value.strip() else None


def quota_records(providers):
    """Yield (display/monitor key, record, stable identity, inherited cache stamp).

    Never use a nested account's order or display name to key a forecast.
    Ambiguous accounts can still be displayed, but cannot supply history.
    """
    for key, record in (providers or {}).items():
        if not isinstance(record, dict):
            continue
        key = str(key)
        account_id = _account_id(record)
        if account_id is None and key != "openai-codex":
            account_id = ""  # Existing provider/sibling key is the identity.
        stamp = record.get("fetched_at")
        yield key, record, account_id, None
        nested = [r for r in record.get("accounts") or [] if isinstance(r, dict)]
        counts = Counter(map(_account_id, nested))
        for i, account in enumerate(nested):
            aid = _account_id(account)
            if not aid or counts[aid] != 1 or f"{key}:{aid}" in providers:
                aid = None
            yield f"{key}:{aid or f'account{i + 1}'}", account, aid, stamp


def observed_at(record, fallback):
    """Use the observation's own time, not the timestamp of a later sweep."""
    if record.get("unavailable_reason") or record.get("stale"):
        return None
    # Claude's shared-payload provenance is already carried in this local
    # diagnostic line by the collector, including for previously cached rows.
    for detail in record.get("details") or []:
        if isinstance(detail, str) and detail.startswith("Observed ") and " · " in detail:
            if " · stale;" in detail:
                return None
            return _parse_ts(detail.removeprefix("Observed ").split(" · ", 1)[0])
    stamp = record.get("fetched_at")
    return _parse_ts(stamp) if stamp is not None else fallback


def _used(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 100:
        return float(value)
    return None


def _windows(record):
    windows = record.get("windows")
    return [w for w in windows if isinstance(w, dict)] if isinstance(windows, list) else []


def _label(window):
    return str(window.get("label") or "window")


def _series_key(row):
    key = (row.get("provider"), row.get("account_id", ""), row.get("label"))
    return key if all(isinstance(part, str) for part in key) else None


def record_readings(providers: dict[str, Any], fetched_at: Optional[str] = None) -> int:
    """Append fresh observations once, even when several sweeps reuse them."""
    now = datetime.now(timezone.utc)
    stamp = _parse_ts(fetched_at) if fetched_at is not None else now
    pending = []
    for key, record, aid, inherited in quota_records(providers):
        seen_at = observed_at(record, _parse_ts(inherited) if inherited is not None else stamp)
        if aid is None or seen_at is None or not timedelta(0) <= now - seen_at <= MAX_SAMPLE_AGE:
            continue
        windows = _windows(record)
        counts = Counter(map(_label, windows))
        for window in windows:
            label = _label(window)
            used = _used(window.get("used_percent"))
            reset = _parse_ts(window.get("reset_at"))
            if counts[label] != 1 or used is None or (reset is not None and seen_at >= reset):
                continue
            pending.append({"ts": _iso(seen_at), "provider": key, "account_id": aid,
                            "label": label, "used_percent": used,
                            "reset_at": _iso(reset) if reset is not None else None})
    if not pending:
        return 0

    def reading_key(row):
        return (_series_key(row), _parse_ts(row.get("ts")), _parse_ts(row.get("reset_at")),
                _used(row.get("used_percent")))

    path = _history_path()
    tmp = f"{path}.tmp"
    try:
        with _LOCK:
            rows = [r for r in load_history() if (ts := _parse_ts(r.get("ts")))
                    and timedelta(0) <= now - ts <= MAX_AGE]
            existing = {reading_key(row) for row in rows}
            added = [row for row in pending if reading_key(row) not in existing]
            if not added:
                return 0
            rows = sorted(rows + added, key=lambda row: _parse_ts(row["ts"]) or now)[-MAX_ENTRIES:]
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"readings": rows}, fh)
            os.replace(tmp, path)
            _MEMO.pop(path, None)
    except OSError:
        logger.debug("quota_history ▸ write failed", exc_info=True)
        return 0
    return len(added)


def _long_window(window, reset, now):
    evidence = window.get("evidence")
    if isinstance(evidence, dict):
        raw_seconds = evidence.get("window_seconds", 0)
        try:
            seconds = float(raw_seconds or 0)
        except (TypeError, ValueError, OverflowError):
            seconds = 0
        if 0 < seconds < math.inf:
            return seconds > LONG_WINDOW_HOURS * 3600
    label = _label(window).lower().split(" · ")[-1]
    if re.search(r"\b(week(?:ly)?|month(?:ly)?)\b", label):
        return True
    if label in {"today", "daily", "session", "current session", "5h"}:
        return False
    return (reset - now).total_seconds() > LONG_WINDOW_HOURS * 3600


def forecast_window(window: dict[str, Any], history: list[dict[str, Any]],
                    provider_id: str, now: datetime, *, account_id: str = "",
                    observation: Optional[datetime] = None) -> Optional[dict[str, Any]]:
    """One secant and one projection, both anchored to the last actual reading."""
    used = _used(window.get("used_percent"))
    reset = _parse_ts(window.get("reset_at"))
    if used is None or reset is None or reset <= now or (provider_id == "openai-codex" and not account_id):
        return None
    key = (provider_id, account_id, _label(window))
    # Collapse identical observations. A conflicting/missing observation or a
    # different reset starts a new segment; never join two sides of a rollover.
    by_ts = defaultdict(set)
    for row in history:
        if _series_key(row) == key:
            ts = _parse_ts(row.get("ts"))
            if ts is not None and ts <= now:
                by_ts[ts].add((_parse_ts(row.get("reset_at")), _used(row.get("used_percent"))))
    if not by_ts:
        return None
    latest = max(by_ts)
    if (now - latest > MAX_SAMPLE_AGE or (observation is not None and latest != observation)
            or by_ts[latest] != {(reset, used)}):
        return None
    epoch = []
    for ts in sorted(by_ts, reverse=True):
        entries = by_ts[ts]
        if len(entries) != 1:
            break
        row_reset, value = next(iter(entries))
        if row_reset != reset or value is None or ts >= reset:
            break
        epoch.append((ts, value))
    daily = _long_window(window, reset, now)
    # From newest backwards: the first older value above the next value marks
    # a counter correction. Use nothing before that drop, even if it is small.
    oldest, old_used = latest, used
    count = 0
    for ts, value in epoch:
        if value > old_used or (not daily and latest - ts > SHORT_LOOKBACK):
            break
        oldest, old_used = ts, value
        count += 1
    span = latest - oldest
    if span < MIN_SPAN:
        return None
    hours = span.total_seconds() / 3600
    rate = (used - old_used) / hours
    hours_left = (reset - latest).total_seconds() / 3600
    remaining = 100 - used
    projected = remaining - rate * hours_left
    # Avoid classifying a mathematical boundary differently due to float noise.
    for boundary in (0, 10):
        if math.isclose(projected, boundary, abs_tol=1e-10, rel_tol=0):
            projected = boundary
            break
    verdict = "exceeds" if projected <= 0 else "tight" if projected <= 10 else "fits"
    return {
        "projected_remaining": max(0, min(100, projected)),
        "remaining_percent": remaining,
        "rate_percent_per_hour": rate,
        "safe_rate_per_hour": remaining / hours_left,
        "hours_to_zero": remaining / rate if verdict == "exceeds" and rate > 0 else None,
        "verdict": verdict,
        "pace_unit": "day" if daily else "hour",
        "sample_count": count,
        "span_hours": hours,
        "observed_at": _iso(latest),
    }


_VERDICT_TEXT = {"fits": "впишется", "tight": "на грани", "exceeds": "исчерпается"}


def _forecast_line(label: str, f: dict[str, Any]) -> str:
    per_day = f["pace_unit"] == "day"
    rate = f["rate_percent_per_hour"] * (24 if per_day else 1)
    return (f"{label}: прогноз остатка к сбросу ≈{f['projected_remaining']:.1f}% "
            f"({_VERDICT_TEXT[f['verdict']]}), темп {rate:.1f} п.п./{'д' if per_day else 'ч'} "
            f"за {f['span_hours']:.1f} ч")


def attach_forecasts(cache: dict[str, Any], now: Optional[datetime] = None,
                     *, details: bool = True) -> dict[str, Any]:
    """Annotate the current cache snapshot from the same history on every surface."""
    moment = now or datetime.now(timezone.utc)
    stamp = _parse_ts(cache.get("fetched_at"))
    series = defaultdict(list)
    for row in load_history():
        series[_series_key(row)].append(row)
    for key, record, aid, inherited in quota_records(cache.get("providers")):
        seen_at = observed_at(record, _parse_ts(inherited) if inherited is not None else stamp)
        windows = _windows(record)
        counts = Counter(map(_label, windows))
        prefixes = tuple(f"{label}: прогноз " for label in counts)
        lines = record.get("details")
        if details and isinstance(lines, list):
            lines[:] = [line for line in lines if not isinstance(line, str) or not line.startswith(prefixes)]
        for window in windows:
            window.pop("forecast", None)
            label = _label(window)
            if (aid is None or seen_at is None or not timedelta(0) <= moment - seen_at <= MAX_SAMPLE_AGE
                    or counts[label] != 1):
                continue
            forecast = forecast_window(window, series.get((key, aid, label), []), key, moment,
                                       account_id=aid, observation=seen_at)
            if forecast is not None:
                window["forecast"] = forecast
                if details and (lines is None or isinstance(lines, list)):
                    record.setdefault("details", []).append(_forecast_line(label, forecast))
    return cache