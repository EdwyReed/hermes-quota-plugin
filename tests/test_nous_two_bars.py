"""Numeric semantics and the real cache serialization, no network or auth."""
import json
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import importlib
from importlib.util import find_spec
import sys
import types
package = types.ModuleType('nous_candidate')
package.__path__ = [str(Path(__file__).parents[1])]
sys.modules['nous_candidate'] = package
nous = importlib.import_module('nous_candidate.quota_providers.nous')
base = importlib.import_module('nous_candidate.quota_providers.base')
# Match the repository's standalone test mode when Hermes core is absent.
if 'hermes_constants' in sys.modules or find_spec('hermes_constants') is not None:
    cache = importlib.import_module('nous_candidate.quota_cache')
else:
    constants = types.ModuleType('hermes_constants')
    constants.get_hermes_home = lambda: Path.cwd()
    with patch.dict(sys.modules, {'hermes_constants': constants}):
        cache = importlib.import_module('nous_candidate.quota_cache')
account_to_result, free_window = nous.account_to_result, nous.free_window
FreeQuotaObservation, fetch_nous_quota = nous.FreeQuotaObservation, nous.fetch_nous_quota
QuotaWindow = base.QuotaWindow
_result_to_record, _window_to_record = cache._result_to_record, cache._window_to_record


def account(balance='5', monthly='22', purchased='0', rollover='0'):
    return NS(logged_in=True, source='account_api', fresh=True,
        paid_service_access_info=NS(total_usable_credits=balance,
            subscription_credits_remaining=balance, purchased_credits_remaining=purchased),
        subscription=NS(plan='Test', monthly_credits=monthly, credits_remaining=balance,
            rollover_credits=rollover, current_period_end=None))


class NousTwoBars(unittest.TestCase):
    def test_numeric_balance_forms(self):
        for b in (5, 5.0, '5', '5.0000000001'):
            with self.subTest(b=b):
                r = account_to_result(account(b))
                self.assertAlmostEqual(r.windows[0].used_percent, (22-float(b))/22*100)
                self.assertEqual(len(r.windows), 2)

    def test_balance_missing_invalid(self):
        for b in (None, '', True, False, 'x', 'NaN', 'Infinity', float('nan'), float('inf')):
            with self.subTest(b=b):
                r = account_to_result(account(b))
                self.assertIsNone(r.windows[0].used_percent)
                self.assertEqual(r.account_balances, [])

    def test_denominator_missing_invalid(self):
        for m in (None, '', 0, '0', -1, True, 'NaN', 'Infinity'):
            with self.subTest(m=m):
                r = account_to_result(account(monthly=m))
                self.assertIsNone(r.windows[0].used_percent)
                self.assertEqual(r.account_balances[0].total_balance, '5')

    def test_topup_remaining_is_not_opening_principal(self):
        for topup in ('1', 3, None, 'NaN', -1):
            with self.subTest(topup=topup):
                self.assertIsNone(account_to_result(account(purchased=topup)).windows[0].used_percent)

    def test_rollover_unknown_and_excess_balance(self):
        for r in (None, '3', -1):
            self.assertIsNone(account_to_result(account(rollover=r)).windows[0].used_percent)
        self.assertIsNone(account_to_result(account(balance=25)).windows[0].used_percent)

    def test_provider_components_must_agree(self):
        a = account()
        a.subscription.credits_remaining = 4
        self.assertIsNone(account_to_result(a).windows[0].used_percent)

    def test_zero_and_debt_preserved(self):
        for b in (0, '0', '-2.123456789'):
            r = account_to_result(account(balance=b))
            self.assertEqual(r.windows[0].used_percent, 100)
            self.assertEqual(r.account_balances[0].total_balance, str(b))

    def test_only_fresh_account_api(self):
        for a in (None, NS(logged_in=False), NS(logged_in=True, source='jwt', fresh=False)):
            r = account_to_result(a)
            self.assertEqual(len(r.windows), 2)
            self.assertTrue(all(w.used_percent is None for w in r.windows))

    def test_free_quota_real_counts(self):
        w = free_window(FreeQuotaObservation(used=25, limit=100, window_seconds=60, source='verified-fixture'))
        self.assertEqual(w.used_percent, 25)
        self.assertEqual(w.evidence.window_seconds, '60')
        self.assertEqual(w.evidence.denominator, '100')

    def test_free_quota_exhausted_overlimit(self):
        for u in (100, 110):
            self.assertEqual(free_window(FreeQuotaObservation(u,100,60,'verified-fixture')).used_percent, 100)

    def test_free_missing_or_invalid_counts_and_window(self):
        self.assertIsNone(free_window().used_percent)
        for triple in ((None,100,60),(-1,100,60),(True,100,60),(1,0,60),(1,None,60),(1,100,None),(1,100,0),(1,100,float('inf'))):
            with self.subTest(triple=triple):
                self.assertIsNone(free_window(FreeQuotaObservation(*triple, source='test')).used_percent)

    def test_published_rate_and_paid_gauges_never_free_usage(self):
        a=account()
        a.raw_claims={'rate_limit_rpm':50,'rate_limit_tpm':500000}
        a.usage_window=NS(gauges=[NS(used_bp=5000, scope='all')])
        self.assertIsNone(account_to_result(a).windows[1].used_percent)

    def test_cache_evidence_and_legacy_contract(self):
        record = _result_to_record(account_to_result(account()))
        self.assertEqual(record['windows'][0]['evidence']['denominator'], '22')
        self.assertIsNone(record['windows'][1]['used_percent'])
        self.assertEqual(json.loads(json.dumps(record)), record)
        self.assertEqual(_window_to_record(QuotaWindow('Session', 50)),
                         {'label':'Session','used_percent':50,'reset_at':None})

    def test_native_fetcher_forces_fresh_without_custom_auth(self):
        fn = unittest.mock.Mock(return_value=account())
        native = types.ModuleType('hermes_cli.nous_account')
        native.get_nous_portal_account_info = fn
        with patch.dict(sys.modules, {'hermes_cli.nous_account': native}):
            r=fetch_nous_quota()
        fn.assert_called_once_with(force_fresh=True)
        self.assertEqual(len(r.windows),2)

    def test_fetch_error_retains_both_tracks(self):
        native = types.ModuleType('hermes_cli.nous_account')
        native.get_nous_portal_account_info = unittest.mock.Mock(side_effect=RuntimeError('sensitive'))
        with patch.dict(sys.modules, {'hermes_cli.nous_account': native}):
            record=_result_to_record(fetch_nous_quota())
        self.assertEqual(len(record['windows']),2)
        self.assertNotIn('sensitive',json.dumps(record))

if __name__ == '__main__':
    unittest.main()
