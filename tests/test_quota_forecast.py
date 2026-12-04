"""Burn-rate forecasts: conservative math over the plugin's own readings.

No network, no provider calls. History rows are handed straight to the pure
functions; ``record_readings`` is exercised against a temporary history file.
"""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))
import quota_history as qh  # noqa: E402

NOW = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)


def win(label, percent, reset):
    return {"label": label, "used_percent": percent, "reset_at": reset}


def reset_iso(hours):
    return (NOW + timedelta(hours=hours)).isoformat()


def sample(ts, provider, label, percent, reset_at):
    return {"ts": ts.isoformat(), "provider": provider, "label": label,
            "used_percent": percent, "reset_at": reset_at}


class ForecastMath(unittest.TestCase):
    def setUp(self):
        self.reset = reset_iso(4)
        self.history = [
            sample(NOW - timedelta(hours=1), "nous", "Today", 10.0, self.reset),
            sample(NOW, "nous", "Today", 20.0, self.reset),
        ]

    def test_linear_projection_and_rate(self):
        f = qh.forecast_window(win("Today", 20.0, self.reset), self.history, "nous", NOW)
        self.assertIsNotNone(f)
        self.assertAlmostEqual(f["projected_percent"], 60.0)
        self.assertAlmostEqual(f["rate_percent_per_hour"], 10.0)
        self.assertAlmostEqual(f["remaining_percent"], 80.0)
        self.assertEqual(f["verdict"], "fits")
        self.assertEqual(f["confidence"], "low")  # only 2 samples / 1h

    def test_tight_and_exceeding_verdicts(self):
        near = reset_iso(1)
        steep = [sample(NOW - timedelta(hours=1), "nous", "W", 80.0, near),
                 sample(NOW, "nous", "W", 95.0, near)]
        f = qh.forecast_window(win("W", 95.0, near), steep, "nous", NOW)
        self.assertEqual(f["verdict"], "tight")
        far = reset_iso(4)
        harder = [sample(NOW - timedelta(hours=1), "nous", "W", 90.0, far),
                  sample(NOW, "nous", "W", 100.0, far)]
        f2 = qh.forecast_window(win("W", 100.0, far), harder, "nous", NOW)
        self.assertEqual(f2["verdict"], "exceeds")

    def test_confidence_grows_with_span_and_samples(self):
        rows = [sample(NOW - timedelta(hours=6) + timedelta(hours=i),
                       "nous", "D", 5.0 + i, self.reset) for i in range(7)]
        f = qh.forecast_window(win("D", 11.0, self.reset), rows, "nous", NOW)
        self.assertEqual(f["confidence"], "high")
        self.assertEqual(f["sample_count"], 7)

    def test_weekly_rate_tracks_recent_burn_not_epoch_average(self):
        # Four flat days (+0.5%/day), then a steep last day (+0.5%/hour): the
        # weekly projection must follow today's tempo, not the epoch average.
        reset = (NOW + timedelta(days=6)).isoformat()
        rows = []
        value = 5.0
        for day in range(4, 0, -1):
            value += 0.5
            rows.append(sample(NOW - timedelta(days=day), "nous", "This week",
                               round(value, 3), reset))
        for hour in range(23, -1, -1):
            value += 0.5
            rows.append(sample(NOW - timedelta(hours=hour), "nous", "This week",
                               round(value, 3), reset))
        f = qh.forecast_window(win("This week", value, reset), rows, "nous", NOW)
        self.assertIsNotNone(f)
        assert f is not None
        epoch_average = (value - 5.0) / (4 * 24.0)
        self.assertGreater(f["rate_percent_per_hour"], epoch_average * 3)
        self.assertLess(f["rate_percent_per_hour"], 1.0)  # ~0.5%/h, not a spike

    def test_drifting_reset_timestamp_still_joins_the_epoch(self):
        # Providers compute the reset as "now + remaining", so it moves between
        # refreshes; exact matching would leave one sample and no marker.
        reset = (NOW + timedelta(days=6)).isoformat()
        rows = [
            sample(NOW - timedelta(hours=1), "nous", "This week", 10.0,
                   (datetime.fromisoformat(reset) - timedelta(minutes=20)).isoformat()),
            sample(NOW, "nous", "This week", 20.0,
                   (datetime.fromisoformat(reset) - timedelta(minutes=5)).isoformat()),
        ]
        f = qh.forecast_window(win("This week", 20.0, reset), rows, "nous", NOW)
        self.assertIsNotNone(f)
        self.assertEqual(f["sample_count"], 2)

    def test_last_weeks_epoch_is_still_excluded(self):
        reset = (NOW + timedelta(days=6)).isoformat()
        last_week = (datetime.fromisoformat(reset) - timedelta(days=7)).isoformat()
        rows = [sample(NOW - timedelta(hours=1), "nous", "This week", 10.0, last_week),
                sample(NOW, "nous", "This week", 20.0, last_week)]
        self.assertIsNone(qh.forecast_window(win("This week", 20.0, reset), rows, "nous", NOW))

    def test_dense_short_span_is_enough(self):
        # An epoch that just started can have many readings in 12 minutes;
        # density earns the marker even though the clock span is short.
        reset = (NOW + timedelta(days=6)).isoformat()
        rows = [sample(NOW - timedelta(minutes=12) + timedelta(minutes=i),
                       "nous", "This week", 10.0 + i * 0.1, reset)
                for i in range(13)]
        f = qh.forecast_window(win("This week", 11.2, reset), rows, "nous", NOW)
        self.assertIsNotNone(f)
        assert f is not None
        self.assertEqual(f["sample_count"], 13)

    def test_sparse_short_span_is_still_refused(self):
        reset = (NOW + timedelta(days=6)).isoformat()
        rows = [sample(NOW - timedelta(minutes=12), "nous", "This week", 10.0, reset),
                sample(NOW, "nous", "This week", 10.5, reset)]
        self.assertIsNone(qh.forecast_window(win("This week", 10.5, reset), rows, "nous", NOW))

    def test_tiny_span_is_not_stretched_over_the_whole_horizon(self):
        # 13 readings inside 12 minutes say "2.6 %/h right now"; projecting that
        # across six days would be precise-looking nonsense, so the tempo is
        # extended at most to the damping horizon (24 h floor).
        reset = (NOW + timedelta(days=6)).isoformat()
        rows = [sample(NOW - timedelta(minutes=12) + timedelta(minutes=i),
                       "nous", "This week", 10.0 + i * 0.04, reset)
                for i in range(13)]
        f = qh.forecast_window(win("This week", 10.48, reset), rows, "nous", NOW)
        self.assertIsNotNone(f)
        assert f is not None
        self.assertLess(f["projected_percent"], 100)
        self.assertEqual(f["verdict"], "fits")

    def test_local_pace_is_the_last_minute_step(self):
        reset = reset_iso(4)
        rows = []
        for i in range(25):  # every 30 s for 12 minutes
            ts = NOW - timedelta(seconds=30 * (24 - i))
            value = 10.0 if i < 23 else (10.1 if i == 23 else 10.2)
            rows.append(sample(ts, "nous", "Today", value, reset))
        f = qh.forecast_window(win("Today", 10.2, reset), rows, "nous", NOW)
        self.assertIsNotNone(f)
        assert f is not None
        # The local step is 0.1% in 30 s -> 12 %/h; the averaged window pace is
        # far calmer, and the marker shows the local one.
        self.assertEqual(f["local_rate_percent_per_hour"], 12.0)
        self.assertLess(f["rate_percent_per_hour"], 12.0)

    def test_local_pace_absent_when_last_step_is_not_a_minute(self):
        reset = reset_iso(4)
        rows = [sample(NOW - timedelta(hours=1), "nous", "Today", 10.0, reset),
                sample(NOW, "nous", "Today", 20.0, reset)]
        f = qh.forecast_window(win("Today", 20.0, reset), rows, "nous", NOW)
        self.assertIsNone(f["local_rate_percent_per_hour"])

    def test_two_readings_keep_the_plain_delta(self):
        reset = reset_iso(4)
        rows = [sample(NOW - timedelta(hours=1), "nous", "Today", 10.0, reset),
                sample(NOW, "nous", "Today", 20.0, reset)]
        f = qh.forecast_window(win("Today", 20.0, reset), rows, "nous", NOW)
        self.assertAlmostEqual(f["rate_percent_per_hour"], 10.0)

    def test_insufficient_data_returns_none(self):
        one = [sample(NOW, "nous", "Today", 20.0, self.reset)]
        self.assertIsNone(qh.forecast_window(win("Today", 20.0, self.reset), one, "nous", NOW))
        close = [sample(NOW - timedelta(minutes=1), "nous", "Today", 19.0, self.reset),
                 sample(NOW, "nous", "Today", 20.0, self.reset)]
        self.assertIsNone(qh.forecast_window(win("Today", 20.0, self.reset), close, "nous", NOW))

    def test_no_reset_or_past_reset_returns_none(self):
        self.assertIsNone(qh.forecast_window(win("Today", 20.0, None), self.history, "nous", NOW))
        past = (NOW - timedelta(minutes=1)).isoformat()
        rows = [sample(NOW - timedelta(hours=2), "nous", "Today", 10.0, past),
                sample(NOW - timedelta(hours=1), "nous", "Today", 20.0, past)]
        self.assertIsNone(qh.forecast_window(win("Today", 20.0, past), rows, "nous", NOW))

    def test_long_horizon_is_still_estimated_with_verdict(self):
        # A week/month marker is shown, not withheld: the pace over two hours
        # projects far past the limit and must read as "exceeds", not vanish.
        far = reset_iso(48)
        rows = [sample(NOW - timedelta(hours=2), "nous", "M", 80.0, far),
                sample(NOW, "nous", "M", 90.0, far)]
        f = qh.forecast_window(win("M", 90.0, far), rows, "nous", NOW)
        self.assertIsNotNone(f)
        assert f is not None
        self.assertEqual(f["verdict"], "exceeds")
        self.assertGreater(f["projected_percent"], 100)

    def test_other_window_epoch_is_ignored(self):
        other = reset_iso(30)
        rows = [sample(NOW - timedelta(hours=1), "nous", "Today", 10.0, other),
                sample(NOW, "nous", "Today", 20.0, other)]
        self.assertIsNone(qh.forecast_window(win("Today", 20.0, self.reset), rows, "nous", NOW))

    def test_non_numeric_percent_is_skipped(self):
        bad = win("Today", True, self.reset)
        self.assertIsNone(qh.forecast_window(bad, self.history, "nous", NOW))


class AttachForecasts(unittest.TestCase):
    def test_annotates_windows_and_details(self):
        reset = reset_iso(4)
        history = [sample(NOW - timedelta(hours=1), "nous", "Today", 10.0, reset),
                   sample(NOW, "nous", "Today", 20.0, reset)]
        cache = {"fetched_at": NOW.isoformat(),
                 "providers": {"nous": {"label": "nous", "plan": None, "details": [],
                                        "windows": [win("Today", 20.0, reset)]}}}
        out = None
        # attach_forecasts reads the file, so point the module at a temp store.
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / qh.HISTORY_FILENAME
            target.write_text(json.dumps({"readings": history}), encoding="utf-8")
            original = qh._history_path
            qh._history_path = lambda: str(target)
            qh._MEMO.clear()
            try:
                out = qh.attach_forecasts(cache, now=NOW)
            finally:
                qh._history_path = original
                qh._MEMO.clear()
        window = out["providers"]["nous"]["windows"][0]
        self.assertIn("forecast", window)
        self.assertAlmostEqual(window["forecast"]["projected_percent"], 60.0)
        self.assertTrue(any(line.startswith("Today:") for line in out["providers"]["nous"]["details"]))

    def test_without_history_cache_is_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / qh.HISTORY_FILENAME
            original = qh._history_path
            qh._history_path = lambda: str(target)
            qh._MEMO.clear()
            try:
                cache = {"providers": {"nous": {"details": [], "windows": [win("T", 1.0, reset_iso(2))]}}}
                out = qh.attach_forecasts(cache, now=NOW)
            finally:
                qh._history_path = original
                qh._MEMO.clear()
        self.assertNotIn("forecast", out["providers"]["nous"]["windows"][0])
        self.assertEqual(out["providers"]["nous"]["details"], [])


class RecordReadings(unittest.TestCase):
    def test_appends_only_numeric_windows_and_prunes_old(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / qh.HISTORY_FILENAME
            target.write_text(json.dumps({"readings": [
                {"ts": (NOW - timedelta(days=40)).isoformat(), "provider": "nous",
                 "label": "Today", "used_percent": 1.0, "reset_at": reset_iso(1)},
            ]}), encoding="utf-8")
            original = qh._history_path
            qh._history_path = lambda: str(target)
            qh._MEMO.clear()
            try:
                added = qh.record_readings({"nous": {"windows": [
                    win("Today", 2.5, reset_iso(1)),
                    {"label": "Money", "used_percent": None, "reset_at": None},
                ]}}, NOW.isoformat())
                rows = json.loads(target.read_text(encoding="utf-8"))["readings"]
            finally:
                qh._history_path = original
                qh._MEMO.clear()
        self.assertEqual(added, 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["provider"], "nous")
        self.assertEqual(rows[0]["used_percent"], 2.5)


if __name__ == "__main__":
    unittest.main()
