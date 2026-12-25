import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
from cloud_services.collector import (atomic_json, collect_stream, combine_account, combine_application,
                                      freshness, run, validate_config, held_reference)
from cloud_services.intelligence import (DEFAULT_POLICY, DEFAULT_THRESHOLDS, account_conditions,
                                         application_conditions, application_cost, capacity, finance,
                                         overage, reconcile_alerts, trends, attribute_costs, signal, DEFAULT_RECOVERY)
from cloud_services.baselines import reference, window, distribution
from cloud_services.operations import decompose
from cloud_services.metrics import DAY, HOUR, aggregate, hours, iso, ratio, normalize, HOOK_METRICS
from cloud_services.providers import normalize_hook, normalize_workers, Cloudflare
import fetch_cloud_services

NOW = datetime(2026, 12, 20, 12, 20, tzinfo=timezone.utc)
END = NOW.replace(minute=0)
START = END.replace(hour=0)
POLICY = DEFAULT_POLICY.copy()
EXAMPLE = json.loads((ROOT / 'cloud-services.example.json').read_text())


def feed(start, end, neurons=500, **metrics):
    return {iso(t): {'neurons': neurons, **metrics} for t in hours(start, end)}


def hook_payload(rows, scope='card-vault-pro'):
    return {'schema_version': 1, 'scope': scope, 'interval_seconds': 3600,
            'buckets': [{'start': stamp, 'metrics': values} for stamp, values in rows.items()]}


class NormalizationTest(unittest.TestCase):
    def test_provider_units_and_provenance(self):
        response = {'data': {'viewer': {'accounts': [{'workersInvocationsAdaptive': [
            {'dimensions': {'datetimeHour': iso(START)},
             'sum': {'requests': 20, 'errors': 2, 'cpuTimeUs': 4300},
             'quantiles': {'cpuTimeP50': 1200, 'cpuTimeP99': 5000}}]}]}}}
        with patch('cloud_services.providers.request_json', return_value=response) as request:
            rows = Cloudflare().collect({'account_id': 'account'}, {'worker_name': 'worker'}, 'secret', START, END)
        body = request.call_args.args[2]
        self.assertEqual(body['variables']['worker'], 'worker')
        self.assertNotIn('secret', json.dumps(body))
        self.assertEqual(rows[iso(START)], {'requests': 20, 'errors': 2, 'cpu_time_ms': 4.3,
                                            'cpu_p50_ms': 1.2, 'cpu_p99_ms': 5.0})
        merged = combine_application(rows, {iso(START): {'scans': 10, 'neurons': 50}})
        self.assertEqual(merged[iso(START)]['successes'], 18)
        self.assertEqual(merged[iso(START)]['scans'], 10)
        with self.assertRaises(ValueError):
            normalize_workers({'errors': [{'message': 'failure'}]}, START, END)

    def test_hook_validation_utc_scope_revisions_and_counter_reset(self):
        schema = json.loads((ROOT / "docs/cloud-services-telemetry-v1.schema.json").read_text())
        described = schema["properties"]["buckets"]["items"]["properties"]["metrics"]["properties"]
        self.assertEqual(set(described), HOOK_METRICS)
        # Interval deltas can decrease between hours; cumulative counters are not accepted.
        rows = {iso(START): {'scans': 100}, iso(START + HOUR): {'scans': 4}}
        self.assertEqual(normalize_hook(hook_payload(rows), 'card-vault-pro', START, END), rows)
        invalid = [hook_payload({iso(START): {'scans': -1}}), hook_payload({iso(START): {'cumulative_scans': 100}}), hook_payload({iso(START): {'scans': True}}),
                   hook_payload({iso(START): {'scans': 1, 'successful_scans': 2}}),
                   hook_payload({iso(START): {'card_image': 'private'}}), hook_payload(rows, 'another-app'),
                   hook_payload({iso(END): {'scans': 2}}), hook_payload({'2026-12-20T00:01:00Z': {'scans': 1}})]
        duplicate = hook_payload(rows)
        duplicate['buckets'].append(duplicate['buckets'][0])
        invalid.append(duplicate)
        for payload in invalid:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                normalize_hook(payload, 'card-vault-pro', START, END)
        self.assertEqual(aggregate(list(rows.values()))['scans'], 104)

    def test_missing_gaps_and_zero_denominators(self):
        self.assertIsNone(ratio(100, 0))
        self.assertNotIn('neurons', aggregate([{'neurons': 1}, {}]))
        self.assertNotIn('database_hit_pct', aggregate([{'database_hits': 0, 'database_lookups': 0}]))
        self.assertNotIn('latency_p95_ms', aggregate([{'latency_p95_ms': 10}, {'latency_p95_ms': 20}]))
        self.assertEqual(aggregate([{'neurons_by_model': {'model-a': 2}}, {'neurons_by_model': {'model-b': 3}}])['neurons_by_model'], {'model-a': 2, 'model-b': 3})


class CapacityAndCostTest(unittest.TestCase):
    def test_daily_reset_and_free_vs_paid(self):
        rows = feed(START - DAY, START, 2000)
        rows.update(feed(START, END, 500))
        c = capacity(rows, END, NOW, POLICY)
        self.assertEqual(c['neurons'], 6000)
        self.assertEqual(c['remaining'], 4000)
        self.assertEqual(c['velocity_per_hour'], 500)
        self.assertEqual(c['projected_daily_neurons'], 12000)
        self.assertAlmostEqual(c['exhaustion_hours'], 7 + 2 / 3)
        self.assertEqual(c['allocation_effect'], 'paid_overage')
        free = {**POLICY, 'plan': 'free', 'base_usd': 0}
        self.assertEqual(capacity(rows, END, NOW, free)['allocation_effect'], 'service_limit')
        self.assertEqual(overage(48000, free), 0)
        self.assertAlmostEqual(overage(48000, POLICY), .418)
        after_reset = START + DAY
        self.assertIsNone(capacity(rows, after_reset, after_reset, POLICY)['neurons'])

    def test_daily_overage_not_monthly_pool(self):
        start = START.replace(day=1)
        rows = feed(start, END, 0, successful_scans=2)
        # One 24,000-neuron day, all other days zero. A pooled allowance would undercount.
        rows.update(feed(start, start + DAY, 1000, successful_scans=2))
        f = finance(rows, END, NOW, POLICY)
        self.assertAlmostEqual(f['estimated_ai_overage_usd'], .154)
        self.assertAlmostEqual(f['estimated_current_usd'], 5.154)
        self.assertAlmostEqual(f['cost_per_scan_usd'], 5.154 / (len(rows) * 2))
        self.assertAlmostEqual(f['projected_usd'], 5.154)
        self.assertEqual(f['coverage'], 1)

    def test_forecast_and_coverage(self):
        rows = feed(START.replace(day=1), END, 1000)
        f = finance(rows, END, NOW, POLICY)
        self.assertAlmostEqual(f['projected_usd'], 5 + 31 * .154)
        del rows[iso(START - DAY)]
        partial = finance(rows, END, NOW, POLICY)
        self.assertIsNone(partial['estimated_current_usd'])
        self.assertIsNone(partial['projected_usd'])
        self.assertGreater(partial['observed_ai_overage_lower_bound_usd'], 0)
        small = feed(START, START + 2 * HOUR, 1000)
        c = capacity(small, START + 2 * HOUR, START + 2 * HOUR, POLICY)
        self.assertEqual(c['confidence'], 'insufficient')
        self.assertIsNone(c['exhaustion_hours'])
        self.assertIsNone(finance({}, END, NOW, POLICY)['estimated_ai_overage_usd'])

    def test_reset_and_billing_policy_configuration(self):
        policy = {**POLICY, 'reset_hour_utc': 4, 'billing_day': 15}
        rows = feed(START.replace(day=15, hour=4), END, 500)
        c = capacity(rows, END, NOW, policy)
        self.assertEqual(c['neurons'], 4000)
        f = finance(rows, END, NOW, policy)
        self.assertEqual(f['period_start'], '2026-12-15T04:00:00Z')
        self.assertEqual(f['period_end'], '2027-01-15T04:00:00Z')
        short_month = datetime(2027, 2, 28, 12, tzinfo=timezone.utc)
        f = finance({}, short_month, short_month, {**POLICY, 'billing_day': 31})
        self.assertEqual(f['period_start'], '2027-02-28T00:00:00Z')
        self.assertEqual(f['period_end'], '2027-03-31T00:00:00Z')

    def test_multiple_apps_share_one_allowance_and_subscription(self):
        start = START.replace(day=1)
        a = feed(start, END, 500, successful_scans=2)
        b = feed(start, END, 500, successful_scans=3)
        combined = combine_account([a, b])
        f = finance(combined, END, NOW, POLICY)
        self.assertEqual(f['base_usd'], 5)
        self.assertEqual(capacity(combined, END, NOW, POLICY)['remaining'], 0)
        a_cost = application_cost(a, combined, END, NOW, POLICY)['attributed_ai_overage_usd']
        b_cost = application_cost(b, combined, END, NOW, POLICY)['attributed_ai_overage_usd']
        self.assertAlmostEqual(a_cost + b_cost, f['estimated_ai_overage_usd'])
        b.pop(iso(START))
        self.assertIsNone(capacity(combine_account([a, b]), END, NOW, POLICY)['neurons'])

    def test_baselines_comparable_days(self):
        rows = feed(START - 31 * DAY, END, 1000, scans=5)
        result = trends(rows, END, POLICY)
        self.assertEqual(result['baselines']['30']['neurons']['mean'], 24000)
        self.assertEqual(result['day_over_day_pct']['neurons'], 0)
        self.assertEqual(result['week_over_week_pct']['neurons'], 0)
        self.assertIsNone(trends({}, END, POLICY)['baselines']['7']['neurons']['mean'])


class AlertsAndStorageTest(unittest.TestCase):
    def test_lifecycle_and_missing_suppression(self):
        def evaluate(previous, value, offset):
            at = NOW + offset*HOUR
            return reconcile_alerts(previous, {'a': signal(value, 10, 6, 'condition', at)}, at)
        pending = evaluate({}, 12, 0)
        self.assertEqual(pending['a']['status'], 'pending')
        duplicate = evaluate(pending, 12, 0)
        self.assertEqual(duplicate['a']['breach_count'], 1)
        active = evaluate(duplicate, 12, 1)
        self.assertEqual(active['a']['status'], 'active')
        first = active['a']['first_seen']
        deadband = evaluate(active, 8, 2)
        self.assertEqual(deadband['a']['status'], 'active')
        self.assertEqual(deadband['a']['clear_count'], 0)
        clear = evaluate(deadband, 5, 3)
        suppressed = evaluate(clear, None, 4)
        self.assertEqual(suppressed['a']['status'], 'suppressed')
        self.assertEqual(suppressed['a']['last_observed'], clear['a']['last_observed'])
        self.assertEqual(suppressed['a']['clear_count'], 0)
        self.assertIsNotNone(suppressed['a']['suppression_reason'])
        for hour in (5,6):
            suppressed = evaluate(suppressed, 4, hour)
            self.assertEqual(suppressed['a']['status'], 'active')
        recovered = evaluate(suppressed, 4, 7)
        self.assertEqual(recovered['a']['status'], 'recovered')
        self.assertEqual(recovered['a']['first_seen'], first)
        self.assertEqual(recovered['a']['recovered_at'], iso(NOW+7*HOUR))
        self.assertEqual(recovered['a']['duration_hours'], 6)
        again = evaluate(evaluate(recovered, 12, 8), 12, 9)
        self.assertNotEqual(again['a']['first_seen'], first)

    def test_conditions_and_correlation(self):
        rows = feed(END-30*DAY, END-DAY, 100, scans=10, successful_scans=10, database_hits=8,
                    database_lookups=10, ai_fallbacks=2, inference_requests=2, guest_scans=2, guest_neurons=20)
        rows.update(feed(END-DAY, END, 200, scans=10, successful_scans=10, database_hits=4,
                         database_lookups=10, ai_fallbacks=6, inference_requests=6, guest_scans=2, guest_neurons=150,
                         latency_p95_ms=1200, requests=10, errors=2))
        checks, hypotheses = application_conditions(rows, END, DEFAULT_THRESHOLDS, True)
        self.assertTrue(all(value['trigger'] for value in checks.values()))
        self.assertIn('possible explanation', hypotheses[0])
        self.assertTrue(all(value['trigger'] is None for value in application_conditions(rows, END, DEFAULT_THRESHOLDS, False)[0].values()))
        cap = capacity(feed(START, END, 1000), END, NOW, POLICY)
        cost = finance(feed(START.replace(day=1), END, 5000), END, NOW, POLICY)
        conditions = account_conditions(cap, cost, DEFAULT_THRESHOLDS, True)
        self.assertTrue(conditions['allocation_near']['trigger'])
        self.assertTrue(conditions['budget_risk']['trigger'])
        self.assertFalse(conditions['exhaustion_before_reset']['trigger']) # reached already; do not present redundant forecast

    def test_stale_retry_idempotency_and_retention(self):
        store = {'key': {'rows': {iso(END - 91 * DAY): {'neurons': 5}}}}
        def fetch(s, e):
            return feed(e - HOUR, e, 5)
        stream = collect_stream(store, 'key', NOW, END, 30, True, fetch, DAY)
        self.assertEqual(len(stream['rows']), 1)
        self.assertEqual(freshness(stream, NOW, END, 30)['status'], 'ok')
        self.assertEqual(freshness(stream, NOW + 2 * HOUR, END + HOUR, 30)['status'], 'stale')
        updated = collect_stream(store, 'key', NOW + HOUR, END, 30, True, lambda s, e: feed(e - HOUR, e, 2), DAY)
        self.assertEqual(updated['rows'][iso(END - HOUR)]['neurons'], 2)
        def fail(s,e):
            raise RuntimeError('private token')
        failed = collect_stream(store, 'key', NOW + 2 * HOUR, END, 30, True, fail, DAY)
        self.assertEqual(failed['status'], 'unavailable')
        self.assertEqual(len(failed['rows']), 1)
        self.assertNotIn('private token', json.dumps(failed))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'output.json'
            atomic_json(path, failed)
            self.assertEqual(json.loads(path.read_text()), failed)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_credentials_absent_and_failure_isolation(self):
        config = copy.deepcopy(EXAMPLE)
        config['enabled'] = True
        config['accounts'][0].update(enabled=True, account_id='one')
        config['accounts'][0]['applications'][0].update(enabled=True, worker_name='one')
        second = copy.deepcopy(config['accounts'][0])
        second.update(id='another', account_id='two', token_ref='SECOND')
        config['accounts'].append(second)
        validate_config(config)
        with patch('cloud_services.providers.request_json') as request:
            unavailable = run(config, {}, lambda _: None, NOW)
        request.assert_not_called()
        self.assertEqual(unavailable['status'], 'not_configured')
        def collect(account, app, token, start, end):
            if account['account_id'] == 'one':
                raise RuntimeError('provider offline')
            return {iso(end - HOUR): {'requests': 10, 'errors': 1}}
        with patch.object(Cloudflare, 'collect', side_effect=collect):
            result = run(config, {}, lambda _: 'secret', NOW)
        self.assertEqual(result['accounts'][0]['provider_health'], 'unavailable')
        self.assertEqual(result['accounts'][1]['provider_health'], 'ok')
        self.assertNotIn('secret', json.dumps(result))
        duplicate = copy.deepcopy(config)
        duplicate['accounts'][1]['account_id'] = 'one'
        with self.assertRaises(ValueError):
            validate_config(duplicate)

    def test_collection_interval_is_respected_between_closed_hours(self):
        store = {}
        calls = []
        def fetch(start, end):
            calls.append(end)
            return feed(end - HOUR, end, 5)
        stream = collect_stream(store, 'key', NOW, END, 120, True, fetch, DAY)
        self.assertEqual(freshness(stream, NOW, END, 120)['status'], 'ok')
        collect_stream(store, 'key', NOW + HOUR, END + HOUR, 120, True, fetch, DAY)
        self.assertEqual(len(calls), 1)
        self.assertEqual(freshness(stream, NOW + HOUR, END + HOUR, 120)['status'], 'ok')
        collect_stream(store, 'key', NOW + 2 * HOUR, END + 2 * HOUR, 120, True, fetch, DAY)
        self.assertEqual(len(calls), 2)

    def test_cli_fixture_never_reads_live_config_or_changes_live_files(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / 'viz').mkdir()
            (base / 'cloud-services.example.json').write_text(json.dumps(EXAMPLE))
            # A real configured account with a token would require a live HTTP request; fixture must never read it.
            live_config = copy.deepcopy(EXAMPLE)
            live_config['enabled'] = True
            live_config['accounts'][0].update(enabled=True, account_id='account')
            live_config['accounts'][0]['applications'][0].update(enabled=True, worker_name='worker')
            (base / 'cloud-services.json').write_text(json.dumps(live_config))
            (base / '.env.cloud_services').write_text('CLOUD_SERVICES_SHELDON_ANALYTICS_TOKEN=private\n')
            with patch.object(fetch_cloud_services, 'BASE', base), patch('sys.argv', ['fetch', '--synthetic']), patch('cloud_services.providers.request_json') as request:
                self.assertEqual(fetch_cloud_services.main(), 0)
                request.assert_not_called()
            self.assertFalse((base / 'viz/cloud_services.json').exists())
            self.assertFalse((base / 'data/cloud_services_live.json').exists())
            self.assertTrue(json.loads((base / 'viz/cloud_services_synthetic.json').read_text())['synthetic'])
            self.assertEqual(json.loads((base / 'data/cloud_services_synthetic.json').read_text())['mode'], 'synthetic')
            (base / 'cloud-services.json').write_text(json.dumps(EXAMPLE))
            before = (base / 'viz/cloud_services_synthetic.json').read_bytes()
            with patch.object(fetch_cloud_services, 'BASE', base), patch('sys.argv', ['fetch']), patch('cloud_services.providers.request_json') as request:
                self.assertEqual(fetch_cloud_services.main(), 0)
                request.assert_not_called()
            self.assertFalse(json.loads((base / 'viz/cloud_services.json').read_text())['synthetic'])
            self.assertEqual((base / 'viz/cloud_services_synthetic.json').read_bytes(), before)

    def test_fixture_is_opt_in_and_separate(self):
        config = validate_config(copy.deepcopy(EXAMPLE))
        with patch('cloud_services.providers.request_json') as request:
            live = run(config, {}, lambda _: 'token', NOW)
            synthetic = run(config, {}, lambda _: 'token', NOW, synthetic=True)
        request.assert_not_called()
        self.assertFalse(live['synthetic'])
        self.assertEqual(live['accounts'][0]['health'], 'not_configured')
        self.assertTrue(synthetic['synthetic'])
        account = synthetic['accounts'][0]
        self.assertGreaterEqual(len(account['history']['daily']), 30)
        self.assertGreater(account['financial']['projected_usd'], account['financial']['budget_usd'])
        self.assertTrue(any('requests' not in day for day in account['applications'][0]['history']['daily']))
        self.assertTrue(any('scans' not in day for day in account['applications'][0]['history']['daily']))
        self.assertGreater(account['anomaly_count'], 0)


class RemediationTest(unittest.TestCase):
    def test_sustained_degradation_held_reference_and_recovery(self):
        start = START-35*DAY
        healthy = dict(scans=10, successful_scans=10, database_hits=8, database_lookups=10, inference_requests=2)
        degraded = dict(scans=10, successful_scans=10, database_hits=3, database_lookups=10, inference_requests=7)
        rows = feed(start, START, 100, **healthy)
        rows.update(feed(START, START+20*DAY, 600, **degraded))
        state={}
        baseline=None
        for i in range(1,19):
            end=START+i*DAY
            baseline=held_reference(rows,end,POLICY,baseline,state)
            checks,_=application_conditions(rows,end,DEFAULT_THRESHOLDS,True,baseline)
            state=reconcile_alerts(state,checks,end+20*timedelta(minutes=1))
            if i>=2:
                self.assertEqual(state['neurons_per_scan_rise']['status'],'active')
                self.assertEqual(baseline['metrics']['neurons_per_scan']['median'],10)
        self.assertGreater(state['neurons_per_scan_rise']['duration_hours'], 14*24)
        self.assertIsNotNone(baseline['frozen_at'])
        self.assertLess(state['neurons_per_scan_rise']['estimated_onset'], state['neurons_per_scan_rise']['first_seen'])
        # Same degraded adjacent window would compare to zero change, but the reference remains healthy.
        self.assertEqual(checks['neurons_per_scan_rise']['value'],60)
        for i in range(20,24):
            end=START+i*DAY
            if i>20:
                rows.update(feed(end-DAY,end,100,**healthy))
            baseline=held_reference(rows,end,POLICY,baseline,state)
            checks,_=application_conditions(rows,end,DEFAULT_THRESHOLDS,True,baseline)
            state=reconcile_alerts(state,checks,end+20*timedelta(minutes=1))
        self.assertEqual(state['neurons_per_scan_rise']['status'],'recovered')

    def test_partial_attribution_reconciles_and_isolates_conflicting_hour(self):
        end=START+DAY
        now=end+timedelta(minutes=20)
        policy={**POLICY,'billing_day':START.day}
        a=feed(START,end,600,successful_scans=3)
        b=feed(START,end,400,successful_scans=2)
        account=feed(START,end,1000,successful_scans=5)
        b.pop(iso(START))
        allocated,summary=attribute_costs([a,b],account,end,now,policy)
        self.assertAlmostEqual(allocated[0]['attributed_ai_overage_usd'],.0924)
        self.assertAlmostEqual(allocated[1]['attributed_ai_overage_usd'],.154*23*400/24000)
        self.assertAlmostEqual(summary['attributed_ai_overage_usd']+summary['unattributed_ai_overage_usd'],.154)
        self.assertAlmostEqual(summary['coverage'],23600/24000)
        self.assertEqual(allocated[0]['coverage'],1)
        self.assertEqual(allocated[1]['coverage'],23/24)
        b[iso(START)]={'neurons':500,'successful_scans':2} # exceeds account alongside A
        allocated,summary=attribute_costs([a,b],account,end,now,policy)
        self.assertEqual(allocated[0]['matched_hours'],23)
        self.assertEqual(allocated[1]['matched_hours'],23)
        account.pop(iso(START+HOUR))
        allocated,summary=attribute_costs([a,b],account,end,now,policy)
        self.assertIsNone(allocated[0]['attributed_ai_overage_usd'])
        self.assertAlmostEqual(finance(account,end,now,policy)['observed_ai_overage_lower_bound_usd'],.143)

    def test_robust_reference_seasonality_and_partial_days(self):
        rows=feed(START-31*DAY,END,100,scans=10,successful_scans=10,database_lookups=10,database_hits=8)
        rows.update(feed(START-5*DAY,START,1000,scans=10,successful_scans=10,database_lookups=10,database_hits=3))
        baseline=reference(rows,END,POLICY)
        self.assertEqual(baseline['metrics']['neurons_per_scan']['median'],10)
        self.assertEqual(baseline['metrics']['neurons_per_scan']['mad'],0)
        self.assertEqual(baseline['hourly_reference']['weekday:10']['neurons_per_scan'],10)
        self.assertEqual(distribution([0]*7)['mad'],0)
        self.assertIsNone(distribution([2]*2)['median'])
        self.assertEqual(reference({},END,POLICY)['confidence'],'insufficient')
        from cloud_services.baselines import daily_rows
        result=daily_rows(rows,START,END,POLICY)[0]
        self.assertTrue(result['partial'])
        self.assertFalse(result['complete'])
        rows.pop(iso(START))
        self.assertNotIn('neurons', daily_rows(rows,START,END,POLICY)[0])

    def test_hourly_seasonal_capacity_forecast(self):
        rows={iso(t):{'neurons':100 if t.hour<12 else 1000} for t in hours(START-14*DAY,END)}
        cap=capacity(rows,END,NOW,POLICY)
        self.assertEqual(cap['projected_daily_neurons'],13200)
        self.assertAlmostEqual(cap['exhaustion_hours'],8.8-1/3)
        self.assertGreaterEqual(cap['profile_days'],3)

    def test_financial_forecast_backtest_no_future_leakage_and_budget_timestamp(self):
        start=START.replace(day=1)
        rows=feed(start-30*DAY,END,1000,successful_scans=1,other_usage_usd=0)
        f=finance(rows,END,NOW,POLICY)
        self.assertAlmostEqual(f['projected_usd'],5+31*.154)
        self.assertEqual(f['forecast_evidence']['backtest_daily_overage_mae_usd'],0)
        self.assertEqual(len(f['scenarios']),3)
        future={**rows,**feed(END,END+DAY,1000000)}
        self.assertEqual(f,finance(future,END,NOW,POLICY))
        policy={**POLICY,'billing_day':START.day,'budget_usd':5.01}
        day=feed(START,END,2000,other_usage_usd=0)
        result=finance(day,END,NOW,policy)
        self.assertEqual(result['historical_breach_date'],iso(START+6*HOUR))
        self.assertTrue(result['budget_exceeded'])
        day.pop(iso(START))
        result=finance(day,END,NOW,policy)
        self.assertIsNone(result['historical_breach_date'])
        self.assertTrue(result['budget_exceeded'])

    def test_comparable_windows_and_reconciled_demand_decomposition(self):
        result=run(EXAMPLE,{},lambda _:None,NOW,True)
        account=result['accounts'][0];app=account['applications'][0]
        for a,b in [(account['today'],app['allocation_day']),(account['current'],app['current']),(account['previous'],app['previous'])]:
            self.assertEqual((a['start'],a['end']),(b['start'],b['end']))
            self.assertEqual(a['neurons'],b['neurons'])
        d=app['decomposition']
        self.assertAlmostEqual(d['volume_effect']+d['efficiency_effect']+d['unattributed_effect'],d['change_neurons'])
        self.assertGreater(d['efficiency_effect'],abs(d['volume_effect'])*10)
        self.assertEqual(app['operational']['verdict'],'action_required')
        self.assertEqual(app['effective_capacity']['sustainable_scans_per_day'],0)
        self.assertTrue(account['history']['daily'][-1]['partial'])
        self.assertTrue(account['financial']['history'][-1]['partial'])
        self.assertEqual(len(app['incidents']),3)
        capacity_incident=next(i for i in app['incidents'] if i['id']=='capacity')
        self.assertTrue(all(s.get('presentation')=='superseded' for s in capacity_incident['signals'] if s['id']=='exhaustion_before_reset'))

    def test_delayed_application_does_not_hide_account_finance(self):
        config=copy.deepcopy(EXAMPLE)
        config['enabled']=True
        a=config['accounts'][0]
        a.update(enabled=True,account_id='fixture-account',telemetry_url='https://example.invalid/account',collection_interval_minutes=120)
        a['applications'][0].update(enabled=True,worker_name='fixture-worker',telemetry_url='https://example.invalid/app')
        def native(account,app,token,start,end):
            return {iso(t):{'requests':20,'errors':0} for t in hours(start,end)}
        def hook(scope_config,scope,token,start,end):
            cutoff=end if scope==a['id'] else end-HOUR
            return feed(start,cutoff,1000,scans=10,successful_scans=10,database_hits=8,database_lookups=10,inference_requests=2,other_usage_usd=0)
        state={}
        with patch.object(Cloudflare,'collect',side_effect=native),patch('cloud_services.collector.collect_hook',side_effect=hook) as poll:
            result=run(config,state,lambda _: 'fixture-token',NOW)['accounts'][0]
            result_later=run(config,state,lambda _: 'fixture-token',NOW+HOUR)['accounts'][0]
            self.assertEqual(poll.call_count,2)
        app=result['applications'][0]
        self.assertEqual(app['sources']['application_reported']['status'],'stale')
        self.assertIsNone(app['allocation_day'].get('neurons'))
        self.assertEqual(result['today']['start'],app['allocation_day']['start'])
        self.assertEqual(result['today']['end'],app['allocation_day']['end'])
        self.assertIsNotNone(result['financial']['estimated_current_usd'])
        self.assertEqual(result_later['financial']['observed_through'],result['financial']['observed_through'])
        self.assertNotEqual(app['operational']['dimensions']['application'],'healthy')

    def test_configured_recovery_threshold_and_independent_reported_charges(self):
        rows=feed(START-30*DAY,END,100,scans=10,successful_scans=10,database_lookups=10,database_hits=8,inference_requests=2)
        checks,_=application_conditions(rows,END,DEFAULT_THRESHOLDS,True,recovery={**DEFAULT_RECOVERY,'threshold_ratios':{'neurons_per_scan_rise':.5}})
        self.assertAlmostEqual(checks['neurons_per_scan_rise']['entry_threshold'],13)
        self.assertAlmostEqual(checks['neurons_per_scan_rise']['recovery_threshold'],11.5)
        policy={**POLICY,'billing_day':START.day}
        billed=feed(START,END,1000,other_usage_usd=.01,reported_usage_usd=.5)
        f=finance(billed,END,NOW,policy)
        self.assertAlmostEqual(f['estimated_current_usd'],5+.022+.12)
        self.assertAlmostEqual(f['reported_usage_usd'],6)
        self.assertAlmostEqual(f['history'][-1]['cumulative_cost_usd'],f['estimated_current_usd'])

    def test_baseline_trust_is_independent_of_statistical_stability(self):
        bounds={'max_neurons_per_scan':12,'min_database_hit_pct':70,'max_inference_per_scan':.35}
        good=dict(scans=10,successful_scans=10,database_hits=8,database_lookups=10,inference_requests=2)
        bad=dict(scans=10,successful_scans=10,database_hits=3,database_lookups=10,inference_requests=7)
        rows=feed(START-35*DAY,END,100,**good)
        self.assertEqual(reference(rows,END,POLICY)['verification_state'],'established_unverified')
        verified=reference(rows,END,POLICY,expected=bounds)
        self.assertEqual(verified['verification_state'],'verified')
        self.assertEqual(verified['metrics']['neurons_per_scan']['mad'],0)
        rows.update(feed(END-21*DAY,END,600,**bad))
        degraded=reference(rows,END,POLICY,expected=bounds)
        self.assertEqual(degraded['verification_state'],'established_unverified')
        self.assertEqual(degraded['confidence'],'limited')
        self.assertEqual(reference({},END,POLICY,expected=bounds)['verification_state'],'insufficient_history')
        self.assertEqual(reference(feed(END-3*DAY,END,100,**good),END,POLICY,expected=bounds)['verification_state'],'learning')

    def test_short_burst_and_financial_gap(self):
        good=dict(scans=10,successful_scans=10,database_hits=8,database_lookups=10,inference_requests=2)
        rows=feed(START-35*DAY,END,100,**good)
        baseline=reference(rows,END,POLICY)
        rows.update(feed(END-2*HOUR,END,3000,**good))
        checks,_=application_conditions(rows,END,DEFAULT_THRESHOLDS,True,baseline)
        self.assertEqual(checks['neurons_per_scan_rise']['activity']['abnormal_hours'],2)
        self.assertFalse(checks['neurons_per_scan_rise']['trigger'])
        rows=feed(START.replace(day=1)-30*DAY,END,1000,other_usage_usd=0)
        full=finance(rows,END,NOW,POLICY)
        rows.pop(iso(START-DAY+12*HOUR))
        partial=finance(rows,END,NOW,POLICY)
        self.assertEqual(partial['missing_hours'],1)
        self.assertIsNone(partial['projected_usd'])
        self.assertLess(partial['expenditure_lower_bound_usd'],full['estimated_current_usd'])
        self.assertTrue(any(s.get('conditional_projected_usd') is not None for s in partial['scenarios']))
        rows.pop(iso(START))
        self.assertEqual(finance(rows,END,NOW,POLICY)['scenarios'],[])
        rows[iso(START-DAY+12*HOUR)]={'neurons':1000,'other_usage_usd':0}
        rows[iso(START)]={'neurons':1000,'other_usage_usd':0}
        self.assertAlmostEqual(finance(rows,END,NOW,POLICY)['projected_usd'],full['projected_usd'])

    def test_recovery_forecast_reverts_on_new_degradation(self):
        storage={}
        account=run(EXAMPLE,storage,lambda _:None,NOW,True,'recovered')['accounts'][0]
        reference_data=account['baseline']
        account_rows=next(stream['rows'] for stream in storage['streams'].values() if stream['rows'] and 'other_usage_usd' in next(iter(stream['rows'].values())))
        original=finance(account_rows,END,NOW,POLICY,reference_data,True)
        self.assertEqual(original['headline_basis'],'verified_recovery')
        for t in hours(END-6*HOUR,END):
            account_rows[iso(t)]={**account_rows[iso(t)],'neurons':100000}
        recurrence=finance(account_rows,END,NOW,POLICY,reference_data,True)
        self.assertEqual(recurrence['headline_basis'],'recent_observed_demand')
        self.assertTrue(recurrence['budget_exceeded'])

    def test_fixture_scenarios_and_evidence_quality(self):
        def fixture(scenario):
            return run(EXAMPLE,{},lambda _:None,NOW,True,scenario)['accounts'][0]
        healthy=fixture('healthy')
        self.assertEqual(healthy['applications'][0]['operational']['verdict'],'healthy')
        growth=fixture('growth');app=growth['applications'][0];d=app['decomposition']
        self.assertGreater(d['volume_effect'],abs(d['efficiency_effect'])*5)
        self.assertEqual(app['operational']['dimensions']['application'],'healthy')
        scenarios={s['id']:s for s in growth['financial']['scenarios']}
        self.assertGreater(scenarios['trajectory']['projected_usd'],scenarios['healthy']['projected_usd'])
        spike=fixture('spike');self.assertEqual(spike['applications'][0]['operational']['dimensions']['application'],'healthy')
        free=fixture('free');app=free['applications'][0]
        self.assertTrue(app['demand']['censored'])
        self.assertGreater(app['demand']['attempted'],app['demand']['served'])
        self.assertEqual(free['financial']['estimated_ai_overage_usd'],0)
        self.assertEqual(free['capacity']['exhaustion_state'],'reached')
        self.assertNotEqual(app['operational']['verdict'],'healthy')
        missing=fixture('missing')['applications'][0]
        self.assertNotEqual(missing['operational']['dimensions']['collection'],'ok')
        self.assertEqual(missing['alerts']['neurons_per_scan_rise']['status'],'suppressed')
        self.assertEqual(next(i for i in missing['incidents'] if i['id']=='efficiency')['severity'],'action')
        self.assertTrue(next(i for i in missing['incidents'] if i['id']=='efficiency')['verification_impaired'])
        insufficient=fixture('insufficient')['applications'][0]
        self.assertEqual(insufficient['operational']['verdict'],'insufficient_data')
        recovered_account=fixture('recovered'); recovered=recovered_account['applications'][0]
        self.assertEqual(recovered['alerts']['neurons_per_scan_rise']['status'],'recovered')
        f=recovered_account['financial']
        self.assertEqual(f['headline_basis'],'verified_recovery')
        self.assertLess(f['projected_usd'],15)
        self.assertGreaterEqual(f['projected_usd'],f['estimated_current_usd'])
        self.assertGreater(next(s['projected_usd'] for s in f['scenarios'] if s['id']=='elevated'), f['projected_usd'])
        shared=fixture('shared');self.assertEqual(len(shared['applications']),2)
        self.assertLess(shared['financial']['attribution']['coverage'],1)
        self.assertAlmostEqual(shared['financial']['attribution']['attributed_ai_overage_usd']+shared['financial']['attribution']['unattributed_ai_overage_usd'],shared['financial']['estimated_ai_overage_usd'])
        self.assertEqual(shared['financial']['base_usd'],5)
        oscillation=fixture('oscillation')['applications'][0]
        self.assertEqual(oscillation['alerts']['neurons_per_scan_rise']['status'],'active')


if __name__ == '__main__':
    unittest.main()
