"""Offline FREE contracts. All payloads are synthetic, never live evidence."""
from dataclasses import asdict
from datetime import datetime, timezone
import importlib
import json
from pathlib import Path
import shutil
import sys
import types
import unittest
from unittest.mock import patch

from widget_harness import render, text, tooltip_text, nodes

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from quota_providers import openrouter as mod


class FreeRequestsTests(unittest.TestCase):
    def key(self, data):
        with patch.object(mod, '_get_json', return_value=({'data': data}, None)):
            return mod._key_result('FREE', 'SYNTHETIC_SECRET')

    def record(self, data):
        windows, details = self.key(data)
        return {'label': 'openrouter', 'windows': [asdict(w) for w in windows],
                'details': details, 'unavailable_reason': None if windows else 'no-data'}

    def commands(self):
        package = types.ModuleType('openrouter_free_commands_test')
        package.__path__ = [str(ROOT)]
        constants = types.ModuleType('hermes_constants')
        constants.get_hermes_home = lambda: ROOT / 'UNUSED'
        with patch.dict(sys.modules, {'openrouter_free_commands_test': package, 'hermes_constants': constants}):
            return importlib.import_module('openrouter_free_commands_test.commands')

    def test_only_authoritative_free_counter_no_money_or_prose(self):
        record = self.record({'free_model_daily_requests': {'used': 12, 'limit': 50, 'remaining': 38},
                              'usage_daily': 1, 'limit': 100, 'limit_remaining': 90,
                              'is_free_tier': False, 'hash': 'PRIVATE_HASH', 'label': 'PRIVATE_LABEL'})
        self.assertEqual(len(record['windows']), 1)
        self.assertEqual(record['windows'][0]['used_percent'], 24)
        self.assertEqual(record['windows'][0]['label'], 'FREE · 38 / 50 left')
        self.assertEqual(record['details'], [])
        for forbidden in ('USD', 'wallet', 'BYOK', 'policy', 'PRIVATE_HASH', 'PRIVATE_LABEL', 'SYNTHETIC_SECRET'):
            self.assertNotIn(forbidden, json.dumps(record))

    def test_fixed_utc_reset_across_year_boundary(self):
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
        with patch.object(mod, 'datetime', Clock):
            windows, _ = self.key({'free_model_daily_requests': {'used': 0, 'limit': 1000, 'remaining': 1000}})
        self.assertEqual(windows[0].reset_at, '2027-01-01T00:00:00+00:00')
        self.assertEqual(windows[0].used_percent, 0)

    def test_exhausted_over_limit_and_zero_ceiling(self):
        for used, limit, remaining, percent in ((50, 50, 0, 100), (51, 50, 0, 100), (0, 0, 0, None)):
            with self.subTest(used=used, limit=limit):
                windows, details = self.key({'free_model_daily_requests': dict(used=used, limit=limit, remaining=remaining)})
                self.assertEqual(len(windows), 1)
                self.assertEqual(windows[0].used_percent, percent)
                self.assertIn(f'{remaining} / {limit} left', windows[0].label)
                self.assertTrue(windows[0].reset_at)
                self.assertEqual(details, [])

    def test_missing_counter_never_uses_dollars_tier_or_policy(self):
        for tier in (True, False):
            record = self.record({'limit': None, 'usage_daily': 12, 'usage': 50, 'is_free_tier': tier,
                                  'rate_limit': {'requests': 1000, 'interval': '1h'}})
            self.assertEqual(record['windows'], [])
            self.assertEqual(record['details'], ['FREE: counter not reported'])
            self.assertEqual(record['unavailable_reason'], 'no-data')

    def invalid_counters(self):
        return ([], {}, {'used': True, 'limit': 50, 'remaining': 49},
                {'used': 1.5, 'limit': 50, 'remaining': 48.5},
                {'used': -1, 'limit': 50, 'remaining': 51},
                {'used': '1', 'limit': 50, 'remaining': 49},
                {'used': 12, 'limit': 50, 'remaining': 40},
                {'used': 0, 'limit': 10**15, 'remaining': 10**15},
                {'used': 1, 'limit': 50}, {'remaining': 49},
                {'used': float('nan'), 'limit': 50, 'remaining': 0})

    def test_invalid_counters_no_fabricated_counts_or_percentage(self):
        for counter in self.invalid_counters():
            with self.subTest(counter=counter):
                record = self.record({'free_model_daily_requests': counter, 'usage': 0})
                self.assertEqual(record['windows'], [])
                self.assertEqual(record['details'], ['FREE: invalid counter'])
                self.assertEqual(record['unavailable_reason'], 'no-data')

    def test_cache_serialization_preserves_counts_progress_and_reset(self):
        commands = self.commands()
        serialize = commands.read_quota_cache.__globals__['_result_to_record']
        windows, details = self.key({'free_model_daily_requests': {'used': 12, 'limit': 50, 'remaining': 38}})
        record = json.loads(json.dumps(serialize(mod.QuotaResult(label='openrouter', windows=windows, details=details))))
        self.assertEqual(record['windows'][0]['used_percent'], 24)
        self.assertIn('T00:00:00+00:00', record['windows'][0]['reset_at'])
        self.assertIn('38 / 50 left', record['windows'][0]['label'])
        self.assertEqual(record['details'], [])
        self.assertIsNone(record['unavailable_reason'])

    def test_cli_real_formatter_success_missing_and_corrupt(self):
        commands = self.commands()
        for data, expected in (({'free_model_daily_requests': {'used': 12, 'limit': 50, 'remaining': 38}}, '38 / 50 left'),
                               ({}, 'counter not reported'), ({'free_model_daily_requests': {}}, 'invalid counter')):
            with patch.object(commands, 'read_quota_cache', return_value={'providers': {'openrouter': self.record(data)}}), patch.object(commands, '_age_label', return_value='fetched 0m ago'):
                output = commands._render_quota('openrouter')
            self.assertIn(expected, output)
            if 'left' in expected:
                self.assertIn('76%', output)
                self.assertIn('reset', output)
            else:
                self.assertNotIn('%', output)
            for forbidden in ('USD', 'wallet', 'BYOK', 'policy'):
                self.assertNotIn(forbidden, output)

    @unittest.skipUnless(shutil.which('node'), 'Node.js required')
    def test_real_clean_dense_and_chip(self):
        provider = self.record({'free_model_daily_requests': {'used': 12, 'limit': 50, 'remaining': 38}})
        for mode in ('clean', 'dense'):
            tree = render(component='row', mode=mode, id='openrouter', provider=provider)
            shown = text(tree)
            self.assertIn('76% left', shown)
            self.assertIn('38 / 50 left', shown)
            self.assertIn('reset', shown)
            self.assertTrue(any(n['props'].get('style', {}).get('width') == '76%' for n in nodes(tree)))
        chip = render(component='chip', id='openrouter', provider=provider)
        self.assertIn('76%', text(chip))
        tip = tooltip_text(chip)
        self.assertIn('38 / 50 left', tip)
        self.assertIn('resets', tip)
        for forbidden in ('USD', 'wallet', 'BYOK', 'policy', 'Key 1'):
            self.assertNotIn(forbidden, text(tree) + tip)

    @unittest.skipUnless(shutil.which('node'), 'Node.js required')
    def test_missing_corrupt_and_zero_in_actual_renderer(self):
        for data, expected in (({}, 'counter not reported'), ({'free_model_daily_requests': {}}, 'invalid counter')):
            provider = self.record(data)
            for mode in ('clean', 'dense'):
                shown = text(render(component='row', mode=mode, id='openrouter', provider=provider))
                self.assertIn(expected, shown)
                self.assertNotIn('%', shown)
            chip = render(component='chip', id='openrouter', provider=provider)
            self.assertIn('unavailable', text(chip))
            self.assertIn(expected, tooltip_text(chip))
        provider = self.record({'free_model_daily_requests': {'used': 0, 'limit': 0, 'remaining': 0}})
        shown = text(render(component='row', mode='clean', id='openrouter', provider=provider))
        self.assertIn('0 / 0 left', shown)
        self.assertIn('reset', shown)
        self.assertNotIn('%', shown)


if __name__ == '__main__':
    unittest.main()
