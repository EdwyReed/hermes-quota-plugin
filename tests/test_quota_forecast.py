"""Secant, reset projection, and profile-local observation identity (no network)."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import quota_history as qh

NOW = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)


def time_at(hours):
    return NOW + timedelta(hours=hours)


def win(label, used, reset: float | None = 24, **extra):
    return {"label": label, "used_percent": used,
            "reset_at": time_at(reset).isoformat() if reset is not None else None, **extra}


def reading(hours, used, label="Today", reset: float | None = 24, provider="nous", **extra):
    return {**win(label, used, reset), "ts": time_at(hours).isoformat(), "provider": provider, **extra}


def run(rows, used, label="Today", reset: float | None = 24, **extra):
    return qh.forecast_window(win(label, used, reset, **extra), rows, "nous", NOW)


def forecast(*args, **kwargs):
    value = run(*args, **kwargs)
    assert value is not None, "expected a forecast"
    return value


class ForecastMath(unittest.TestCase):
    def test_short_uses_one_secant_with_no_minute_override_or_confidence(self):
        rows = [reading(-24, 0), reading(-3, 10), reading(-1, 10),
                reading(-30/3600, 25), reading(0, 25)]
        f = forecast(rows, 25)
        self.assertEqual(f["rate_percent_per_hour"], 5)
        self.assertEqual(f["span_hours"], 3)
        self.assertEqual(f["sample_count"], 4)
        self.assertEqual(f["projected_remaining"], 0)
        self.assertEqual(f["hours_to_zero"], 15)
        self.assertEqual(f["safe_rate_per_hour"], 75 / 24)
        self.assertEqual(f["pace_unit"], "hour")
        self.assertNotIn("local_rate_percent_per_hour", f)
        self.assertNotIn("confidence", f)
        # Duplicating observations or changing the order must not alter the forecast.
        self.assertEqual(run(list(reversed(rows + rows)), 25), f)

    def test_long_uses_epoch_endpoints_even_on_its_last_day(self):
        for label in ("This week", "This month", "5.3 Codex Spark · Weekly"):
            with self.subTest(label=label):
                rows = [reading(t, u, label) for t, u in [(-48, 10), (-2, 20), (0, 34)]]
                f = forecast(rows, 34, label)
                self.assertEqual(f["span_hours"], 48)
                self.assertEqual(f["rate_percent_per_hour"], 0.5)
                self.assertEqual(f["projected_remaining"], 54)
                self.assertEqual(f["pace_unit"], "day")

    def test_window_duration_and_remaining_boundary(self):
        for reset, duration, unit, expected in (
                (32, "172800", "day", 2),  # provider duration: 48h
                (36, None, "hour", 4),
                (37, None, "day", 2)):
            with self.subTest(reset=reset, duration=duration):
                rows = [reading(t, u, "Other", reset) for t, u in [(-6, 10), (-2, 14), (0, 22)]]
                evidence = {"window_seconds": duration} if duration is not None else {}
                f = forecast(rows, 22, "Other", reset, evidence=evidence)
                self.assertEqual(f["pace_unit"], unit)
                self.assertEqual(f["rate_percent_per_hour"], expected)
        for reset, unit in ((35, "hour"), (36, "hour"), (36.01, "day")):
            rows = [reading(-1, 10, "Other", reset), reading(0, 11, "Other", reset)]
            self.assertEqual(forecast(rows, 11, "Other", reset)["pace_unit"], unit)

    def test_actual_reset_not_capped_to_one_day(self):
        rows = [reading(-1, 10, "This week", 168), reading(0, 11, "This week", 168)]
        f = forecast(rows, 11, "This week", 168)
        self.assertEqual(f["rate_percent_per_hour"], 1)
        self.assertEqual(f["projected_remaining"], 0)
        self.assertEqual(f["verdict"], "exceeds")
        self.assertEqual(f["hours_to_zero"], 89)
        self.assertEqual(f["safe_rate_per_hour"], 89 / 168)

    def test_thresholds_use_unrounded_remaining(self):
        # One hour to reset, 20% left now. Vary only the rate.
        for previous, projected, verdict in (
                (71, 11, "fits"), (70.01, 10.01, "fits"), (70, 10, "tight"),
                (61, 1, "tight"), (60.25, 0.25, "tight"), (60, 0, "exceeds"),
                (59, 0, "exceeds")):
            with self.subTest(previous=previous):
                f = forecast([reading(-1, previous, reset=1), reading(0, 80, reset=1)], 80, reset=1)
                self.assertAlmostEqual(f["projected_remaining"], projected)
                self.assertEqual(f["verdict"], verdict)
                self.assertEqual(f["hours_to_zero"], 20 / (80 - previous) if verdict == "exceeds" else None)
        for used, verdict in ((0, "fits"), (100, "exceeds")):
            f = forecast([reading(-0.5, used), reading(0, used)], used)
            self.assertEqual(f["projected_remaining"], 100 - used)
            self.assertEqual(f["verdict"], verdict)
            self.assertIsNone(f["hours_to_zero"])

    def test_actual_selected_span_and_no_sparse_short_window_fallback(self):
        def expect_none(rows):
            self.assertIsNone(run(rows, rows[-1]["used_percent"]))
        expect_none([reading(-24, 0), reading(-0.001, 30), reading(0, 31)])
        expect_none([reading(-8, 0), reading(0, 20)])
        expect_none([reading(i / 60, 10 + (i == 0)) for i in range(-10, 1, 2)])
        expect_none([reading(0, 20)] * 30)
        self.assertEqual(forecast([reading(-0.5, 10), reading(0, 20)], 20)["span_hours"], 0.5)

    def test_stale_future_and_mismatched_anchor(self):
        clean = [reading(-1.5, 10), reading(-0.5, 20)]
        f = forecast(clean, 20)
        self.assertEqual(f["observed_at"], time_at(-0.5).isoformat())
        self.assertEqual(f["hours_to_zero"], 8)
        self.assertEqual(f["safe_rate_per_hour"], 80 / 24.5)
        self.assertEqual(run(clean + [reading(1/120, 80)], 20), f)
        self.assertIsNone(run([reading(-49, 10), reading(-48, 20)], 20))
        self.assertIsNone(run(clean, 21))
        self.assertIsNone(run([clean[0], reading(1/120, 20)], 20))
        self.assertIsNone(run(clean + [reading(-0.5, 19)], 20))

    def test_counter_drop_starts_new_segment(self):
        for old, corrected in ((80, 20), (20, 19.6)):
            with self.subTest(corrected=corrected):
                self.assertIsNone(run([reading(-1, old), reading(0, corrected)], corrected))
                rows = [reading(-2, old), reading(-1, corrected), reading(0, corrected + 1)]
                f = forecast(rows, corrected + 1)
                self.assertEqual(f["rate_percent_per_hour"], 1)
                self.assertEqual(f["span_hours"], 1)
        alternating = [reading(-i, 0 if i % 2 else 99) for i in range(6, -1, -1)]
        self.assertEqual(forecast(alternating, 99)["span_hours"], 1)

    def test_exact_epoch_and_window_identity_with_or_without_counter_drop(self):
        rows = [reading(-2, 10), reading(0, 20)]
        self.assertEqual(forecast(rows, 20)["rate_percent_per_hour"], 5)
        for different in (reading(-2, 10, reset=24.001), reading(-2, 10, "Weekly"),
                          reading(-2, 10, provider="nous:backup")):
            self.assertIsNone(run([different, rows[1]], 20))
        self.assertIsNone(run([rows[0], reading(-1, 15, reset=23.999), rows[1]], 20))
        # Timestamp spelling changes, not actual epoch identity.
        self.assertEqual(run([{**rows[0], "reset_at": rows[0]["reset_at"].replace("+00:00", "Z")}, rows[1]], 20), run(rows, 20))
        for reset in (None, 0, -1):
            self.assertIsNone(run(rows, 20, reset=reset))
        for bad in (True, float("nan"), float("inf"), -1, 101):
            self.assertIsNone(run(rows, bad))


class HistoryIntegration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / qh.HISTORY_FILENAME
        path = mock.patch.object(qh, "_history_path", return_value=str(self.path))
        path.start()
        self.addCleanup(path.stop)
        clock = mock.patch.object(qh, "datetime", mock.Mock(wraps=datetime, now=lambda *_: NOW))
        clock.start()
        self.addCleanup(clock.stop)
        self.addCleanup(qh._MEMO.clear)

    def record(self, providers, at):
        return qh.record_readings(providers, time_at(at).isoformat())

    def annotate(self, providers, at=0, now=NOW):
        return qh.attach_forecasts({"providers": providers, "fetched_at": time_at(at).isoformat()}, now)["providers"]

    def test_cached_reads_are_not_freshened_and_old_entries_prune(self):
        self.path.write_text(json.dumps({"readings": [reading(-41 * 24, 1)]}), encoding="utf-8")
        stamp = time_at(-0.25).isoformat()
        grok = {"fetched_at": stamp, "windows": [win("Today", 20)]}
        record = {"grok": grok, "bad": {"stale": True, "windows": [win("Today", 70)]},
                  "missing": {"windows": [win("Today", True)]},
                  "future": {"fetched_at": time_at(1).isoformat(), "windows": [win("Today", 30)]}}
        self.assertEqual(self.record(record, 0), 1)
        self.assertEqual(self.record(record, 0), 0)
        self.assertEqual([(r["provider"], r["ts"]) for r in qh.load_history()], [("grok", stamp)])

    def test_actual_claude_observation_stamp_and_stale_flag(self):
        def record(at, used, stale=False):
            stamp = time_at(at).isoformat()
            note = f"Observed {stamp} · 5s old · " + ("stale; 429 cooldown" if stale else "shared cache")
            return {"anthropic": {"details": [note], "windows": [win("Today", used)]}}
        older = record(-0.5, 10)
        current = record(0, 12)
        self.assertEqual(self.record(older, -0.25), 1)
        self.assertEqual(self.record(older, 0), 0)
        self.assertEqual(self.record(current, 0), 1)
        r = self.annotate(current)["anthropic"]
        self.assertEqual(r["windows"][0]["forecast"]["rate_percent_per_hour"], 4)
        self.assertIn("остатка к сбросу", r["details"][1])
        self.assertNotIn("уверенность", r["details"][1])
        r["details"][0] += " · stale; 429 cooldown"
        self.assertEqual(self.record(current, 0), 0)
        self.assertNotIn("forecast", self.annotate(current)["anthropic"]["windows"][0])
        self.assertEqual(len(r["details"]), 1)

    def test_nested_accounts_and_singleton_switch_do_not_share_samples(self):
        def account(id, used):
            return {"id": id, "windows": [win("Session", used)]}
        first = {"openai-codex": {"accounts": [account("a", 10), account("b", 50), account(None, 0)]}}
        latest = {"openai-codex": {"accounts": [account("b", 50), account("a", 20), account(None, 20)]}}
        self.assertEqual(self.record(first, -0.5), 2)
        self.assertEqual(self.record(latest, 0), 2)
        accounts = self.annotate(latest)["openai-codex"]["accounts"]
        self.assertEqual(accounts[0]["windows"][0]["forecast"]["rate_percent_per_hour"], 0)
        self.assertEqual(accounts[1]["windows"][0]["forecast"]["rate_percent_per_hour"], 20)
        self.assertNotIn("forecast", accounts[2]["windows"][0])
        for key in ("openai-codex", "grok"):
            prior = {key: account("c", 20)}
            current = {key: account("d", 30)}
            self.assertEqual(self.record(prior, -0.5), 1)
            self.assertEqual(self.record(current, 0), 1)
            self.assertNotIn("forecast", self.annotate(current)[key]["windows"][0])

    def test_legacy_codex_rows_cannot_seed_any_current_account(self):
        self.path.write_text(json.dumps({"readings": [reading(-0.5, 10, "Session", provider="openai-codex")]}), encoding="utf-8")
        row = {"windows": [win("Session", 20)]}
        self.assertEqual(self.record({"openai-codex": row}, 0), 0)
        row["account_id"] = "current"
        self.assertEqual(self.record({"openai-codex": row}, 0), 1)
        self.assertNotIn("forecast", self.annotate({"openai-codex": row})["openai-codex"]["windows"][0])

    def test_identical_reset_and_label_split_across_flat_accounts(self):
        for at, used in ((-0.5, 10), (0, 20)):
            providers = {"p:a": {"windows": [win("Today", used)]},
                         "p:b": {"windows": [win("Today", 50)]}}
            self.assertEqual(self.record(providers, at), 2)
        out = self.annotate(providers)
        self.assertEqual(out["p:a"]["windows"][0]["forecast"]["rate_percent_per_hour"], 20)
        self.assertEqual(out["p:b"]["windows"][0]["forecast"]["rate_percent_per_hour"], 0)
        # Reusing a formerly annotated payload cannot retain a stale arrow.
        self.assertNotIn("forecast", self.annotate(providers, now=time_at(1))["p:a"]["windows"][0])