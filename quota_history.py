"""Local rolling history of quota readings + conservative burn-rate forecasts.

Providers report a snapshot, not a trend: a gauge says "283 bp used, resets at
X" and nothing about how it got there. This module keeps what the plugin itself
observed (one reading per cache refresh, appended by ``quota_cache``) and, once
at least two readings of the same window epoch exist, projects the value at the
provider-reported reset time from the observed rate.

Everything here is deliberately conservative:

* no reading, no forecast — a single sample never becomes a trend;
* the rate is a least-squares fit over the whole epoch, not the last delta, so
  one idle or busy hour cannot fake a slope;
* every projection carries its sample count and span, and stays hidden below the
  minimum span, because the point of the feature is not a precise number;
* a missing reset time means no forecast: without a horizon there is nothing to
  project onto.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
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


def _prune(rows: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    kept = [r for r in rows if (ts := _parse_ts(r.get("ts"))) and now - ts <= MAX_AGE]
    if len(kept) > MAX_ENTRIES:
        kept = sorted(kept, key=lambda r: _parse_ts(r.get("ts")) or now)[-MAX_ENTRIES:]
    return kept


def record_readings(providers: dict[str, Any], fetched_at: Optional[str] = None) -> int:
    """Append one reading per numeric window of every provider row.

    Called by ``refresh_quota_cache`` after a sweep, so the cadence follows the
    real refresh schedule instead of a second timer. Returns rows written.
    """
    now = _parse_ts(fetched_at) or datetime.now(timezone.utc)
    # Copy: the memo hands back its own list, and appending to it would corrupt
    # every later reader even after a successful write.
    rows = list(load_history())
    added = 0
    for provider_id, record in (providers or {}).items():
        if not isinstance(record, dict) or record.get("unavailable_reason"):
            continue
        windows = record.get("windows")
        if not isinstance(windows, list):
            continue
        for window in windows:
            if not isinstance(window, dict):
                continue
            percent = window.get("used_percent")
            if isinstance(percent, bool) or not isinstance(percent, (int, float)):
                continue
            rows.append({
                "ts": _iso(now),
                "provider": str(provider_id),
                "label": str(window.get("label") or ""),
                "used_percent": float(percent),
                "reset_at": window.get("reset_at") if isinstance(window.get("reset_at"), str) else None,
            })
            added += 1
    if not added:
        return 0
    rows = _prune(rows, now)
    tmp = f"{_history_path()}.tmp"
    try:
        with _LOCK:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"readings": rows}, fh)
            os.replace(tmp, _history_path())
            _MEMO.pop(_history_path(), None)
    except OSError:
        logger.debug("quota_history ▸ write failed", exc_info=True)
        return 0
    return added


def _samples_for(history: list[dict[str, Any]], provider_id: str, label: str,
                 reset_at: Optional[str],
                 tolerance: timedelta = timedelta(minutes=5)) -> list[tuple[datetime, float]]:
    """Readings of one window epoch.

    A provider may report the reset moment as "now + remaining seconds", so it
    drifts by seconds/minutes between refreshes; matching the timestamp exactly
    would fragment one real epoch into unrelated singletons. Readings whose
    reset is within ``tolerance`` of the current one count as the same epoch.
    """
    if not reset_at:
        return []
    target = _parse_ts(reset_at)
    if target is None:
        return []
    out = []
    for row in history:
        if row.get("provider") != provider_id or row.get("label") != label:
            continue
        row_reset = _parse_ts(row.get("reset_at"))
        if row_reset is None or abs(row_reset - target) > tolerance:
            continue
        ts = _parse_ts(row.get("ts"))
        percent = row.get("used_percent")
        if ts is None or isinstance(percent, bool) or not isinstance(percent, (int, float)):
            continue
        out.append((ts, float(percent)))
    out.sort(key=lambda item: item[0])
    return out


def _rate_per_hour(samples: list[tuple[datetime, float]], now: datetime,
                   hours_left: float) -> Optional[float]:
    """Current burn rate: linear fit over the most recent window of the epoch.

    An average over the whole epoch answers "how fast did we burn since the
    reset", which for a week or a month is stale the moment today's usage stops
    resembling the earlier days. So the slope is fitted over the last W hours,
    where W follows the horizon (about an eighth of it, clamped to 3–24 h: a day
    tracks the last few hours, a month the last day). Too few readings inside
    that window widens it to everything observed; with two readings the result
    is always their plain delta, so no steepness is invented.
    """
    if len(samples) < 2:
        return None
    span = samples[-1][0] - samples[0][0]
    # Dense history earns a lower floor: a window whose epoch just started (or
    # just rolled over) can have a dozen readings inside a quarter of an hour,
    # which says more than two readings half an hour apart. Sparse data keeps
    # the 30-minute floor, so a short burst of sweeps cannot fake a trend.
    floor = MIN_SPAN
    if len(samples) >= 6:
        floor = min(floor, timedelta(minutes=10))
    if span < floor:
        return None
    window = max(3.0, min(24.0, max(0.0, hours_left) / 8.0))
    newest = samples[-1][0]
    cutoff = newest - timedelta(hours=window)
    recent = [item for item in samples if item[0] >= cutoff]
    if len(recent) < 2:
        recent = samples
    hours = [(ts - recent[0][0]).total_seconds() / 3600.0 for ts, _ in recent]
    values = [value for _, value in recent]
    mean_x = sum(hours) / len(hours)
    mean_y = sum(values) / len(values)
    denominator = sum((x - mean_x) ** 2 for x in hours)
    if denominator <= 0:
        return None
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(hours, values)) / denominator
    # A negative slope is real (the provider corrected a counter) and is used
    # as-is; only a non-finite result is dropped.
    return slope if slope == slope and abs(slope) != float("inf") else None


def _local_rate(samples: list[tuple[datetime, float]]) -> Optional[float]:
    """Pace of the very last minute, %/h.

    The projection averages a recent window; the displayed pace is deliberately
    local: the slope across readings inside the last 60 seconds. If only one
    reading falls there, the final step is used when it is at most ~2 min old
    (10 s floor). Otherwise there is no local number and the caller falls back
    to the window rate rather than inventing one.
    """
    def slope(pair: list[tuple[datetime, float]]) -> Optional[float]:
        (t0, y0), (t1, y1) = pair[0], pair[-1]
        seconds = (t1 - t0).total_seconds()
        if seconds < 10:
            return None
        rate = (y1 - y0) / seconds * 3600.0
        return rate if rate == rate and abs(rate) != float("inf") else None

    if len(samples) < 2:
        return None
    newest = samples[-1][0]
    minute = [item for item in samples if item[0] >= newest - timedelta(seconds=60)]
    if len(minute) >= 2:
        return slope(minute)
    return slope(samples[-2:]) if (newest - samples[-2][0]).total_seconds() <= 120 else None


def _confidence(samples: list[tuple[datetime, float]]) -> str:
    span = samples[-1][0] - samples[0][0]
    if len(samples) >= 6 and span >= timedelta(hours=6):
        return "high"
    if len(samples) >= 3 and span >= timedelta(hours=1):
        return "medium"
    return "low"


def forecast_window(window: dict[str, Any], history: list[dict[str, Any]],
                     provider_id: str, now: datetime) -> Optional[dict[str, Any]]:
    """Project one window to its reset. None whenever the data cannot support it."""
    percent = window.get("used_percent")
    reset_at = window.get("reset_at")
    if isinstance(percent, bool) or not isinstance(percent, (int, float)) or not reset_at:
        return None
    reset = _parse_ts(reset_at)
    if reset is None or reset <= now:
        return None
    hours_left = (reset - now).total_seconds() / 3600.0
    # Reset timestamps drift with the clock between refreshes; allow a window
    # proportional to the horizon (5 min floor, 12 h cap) so one epoch is not
    # shattered into singletons, while last week's epoch stays excluded.
    tolerance = timedelta(seconds=max(300.0, min(43200.0, hours_left * 3600.0 * 0.02)))
    samples = _samples_for(history, provider_id, str(window.get("label") or ""), reset_at,
                           tolerance=tolerance)
    if not samples:
        samples = [(now, float(percent))]
    span_hours = (samples[-1][0] - samples[0][0]).total_seconds() / 3600.0
    rate = _rate_per_hour(samples, now, hours_left)
    if rate is None:
        return None
    local = _local_rate(samples)
    # The last sample may be older than this refresh; extrapolate from the most
    # recent observation, then anchor the projection to the current value when
    # the two disagree (a correction mid-epoch is not a rate change).
    # Long horizons are extrapolations by nature (a week/month marker is asked
    # for, not withheld), but a few minutes of readings must not be stretched
    # over weeks: extend the tempo at most 8x beyond the observed span, with a
    # 24 h floor. As real history accumulates the projection reaches the true
    # reset; the verdict carries the risk either way.
    horizon = min(hours_left, max(span_hours * 8.0, 24.0))
    projected = float(percent) + rate * horizon
    projected = max(0.0, projected)
    return {
        "projected_percent": round(projected, 1),
        "remaining_percent": round(max(0.0, 100.0 - float(percent)), 1),
        "rate_percent_per_hour": round(rate, 2),
        "local_rate_percent_per_hour": (round(local, 2) if local is not None else None),
        "verdict": "fits" if projected < 95 else ("tight" if projected <= 110 else "exceeds"),
        "confidence": _confidence(samples),
        "sample_count": len(samples),
        "span_hours": round((samples[-1][0] - samples[0][0]).total_seconds() / 3600.0, 2),
    }


_VERDICT_TEXT = {"fits": "впишется", "tight": "на грани", "exceeds": "превысит"}
_CONFIDENCE_TEXT = {"low": "низкая", "medium": "средняя", "high": "высокая"}


def _forecast_line(label: str, forecast: dict[str, Any]) -> str:
    verdict = _VERDICT_TEXT.get(str(forecast.get("verdict")), "оценка")
    confidence = _CONFIDENCE_TEXT.get(str(forecast.get("confidence")), "низкая")
    local = forecast.get("local_rate_percent_per_hour")
    local_text = f" · локально {local} %/ч" if local is not None else ""
    return (f"{label}: прогноз ≈{forecast['projected_percent']}% ({verdict}), "
            f"сейчас осталось ≈{forecast['remaining_percent']}%, "
            f"темп ≈{forecast['rate_percent_per_hour']} %/ч{local_text} · {confidence} уверенность "
            f"(n={forecast['sample_count']}, {forecast['span_hours']} ч)")


def attach_forecasts(cache: dict[str, Any], now: Optional[datetime] = None) -> dict[str, Any]:
    """Annotate every provider window with a forecast and a human-readable line.

    Read-only apart from the caller's dict; missing history simply leaves the
    cache untouched, so the first hours after enabling show the plain gauges.
    """
    moment = now or datetime.now(timezone.utc)
    history = load_history()
    if not history:
        return cache
    for provider_id, record in (cache.get("providers") or {}).items():
        if not isinstance(record, dict) or record.get("unavailable_reason"):
            continue
        windows = record.get("windows")
        if not isinstance(windows, list):
            continue
        details = record.setdefault("details", [])
        for window in windows:
            if not isinstance(window, dict):
                continue
            forecast = forecast_window(window, history, str(provider_id), moment)
            if forecast is None:
                continue
            window["forecast"] = forecast
            line = _forecast_line(str(window.get("label") or ""), forecast)
            if line not in details:
                details.append(line)
    return cache
