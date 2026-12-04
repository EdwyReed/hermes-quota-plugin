"""Nous usage-window allowances: real provider gauges, never inferred numbers.

No network or auth: the account object is a stub carrying exactly what
``GET /api/oauth/account`` returns (``usage_window.gauges`` as WindowGauge-like
objects or raw portal dicts).
"""
import importlib
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

package = types.ModuleType('nous_windows_candidate')
package.__path__ = [str(Path(__file__).parents[1])]
sys.modules['nous_windows_candidate'] = package
nous = importlib.import_module('nous_windows_candidate.quota_providers.nous')

DAY_RESET_MS = 1_893_456_000_123


def account(gauges=None, **window_extra):
    window = None
    if gauges is not None:
        fields = {"paused_reason": None, "auto_top_up_enabled": False}
        fields.update(window_extra)
        window = NS(gauges=tuples(gauges), **fields)
    return NS(logged_in=True, source='account_api', fresh=True,
               paid_service_access_info=NS(total_usable_credits='10',
                                           subscription_credits_remaining='10',
                                           purchased_credits_remaining='0'),
               subscription=NS(plan='Hermes Super', monthly_credits=0,
                               credits_remaining=0, rollover_credits=0,
                               current_period_end=None),
               usage_window=window)


def tuples(items):
    return tuple(NS(id=i, scope='all', label=l, used_bp=b, resets_at_ms=r)
                 for i, l, b, r in items)


class NousUsageWindows(unittest.TestCase):
    def test_gauges_become_windows(self):
        a = account([('day', 'Today', 325, DAY_RESET_MS),
                     ('week', 'This week', 1750, None),
                     ('month', 'This month', 625, DAY_RESET_MS)])
        r = nous.account_to_result(a)
        self.assertEqual([w.label for w in r.windows],
                         ['Money', 'Today', 'This week', 'This month'])
        self.assertAlmostEqual(r.windows[1].used_percent, 3.25)
        self.assertAlmostEqual(r.windows[2].used_percent, 17.50)
        self.assertAlmostEqual(r.windows[3].used_percent, 6.25)
        self.assertEqual(r.windows[1].reset_at[:19], '2030-01-01T00:00:00')  # parsed, not absent
        self.assertIsNone(r.windows[2].reset_at)
        self.assertEqual(r.windows[1].evidence.denominator_kind, 'provider-usage-bp')
        self.assertEqual(r.windows[1].evidence.numerator, '325')
        self.assertIn('Auto top-up off', r.details)

    def test_top_tier_and_server_label_fallback(self):
        a = account([('top_tier', 'Large models', 10000, None),
                     ('custom_id', '', 500, None)])
        r = nous.account_to_result(a)
        self.assertEqual([w.label for w in r.windows[1:]],
                         ['Large models (monthly)', 'custom_id'])
        self.assertEqual(r.windows[1].used_percent, 100.0)

    def test_raw_dict_gauges(self):
        a = account()
        a.usage_window = NS(gauges=[{'id': 'day', 'scope': 'all', 'label': 'Today',
                                     'used_bp': 1000, 'resets_at_ms': DAY_RESET_MS}],
                            paused_reason=None, auto_top_up_enabled=False)
        r = nous.account_to_result(a)
        self.assertEqual(len(r.windows), 2)
        self.assertAlmostEqual(r.windows[1].used_percent, 10.0)

    def test_invalid_entries_dropped_not_guessed(self):
        a = account([('day', 'Today', True, None),
                     ('week', 'This week', -1, None),
                     ('month', 'This month', 20000, None),
                     ('', 'x', 100, None),
                     ('ok', 'Ok', 100, None)])
        r = nous.account_to_result(a)
        self.assertEqual([w.label for w in r.windows[1:]], ['Ok'])

    def test_no_usage_window_keeps_two_rows(self):
        a = account(None)
        a.usage_window = None
        r = nous.account_to_result(a)
        self.assertEqual(len(r.windows), 2)
        self.assertEqual(r.windows[1].label, 'Free quota')
        self.assertIsNone(r.windows[1].used_percent)

    def test_paused_plan_detail(self):
        a = account([('day', 'Today', 0, None)], paused_reason='payment_past_due')
        r = nous.account_to_result(a)
        self.assertIn('Included usage paused: payment_past_due', r.details)
        self.assertNotIn('Auto top-up off', r.details)


if __name__ == '__main__':
    unittest.main()
