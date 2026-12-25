"""Collector orchestration and renderer-ready local projections."""
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import urlsplit
from datetime import timedelta
from .metrics import (HOUR, DAY, COUNTERS, GAUGES, PROVIDER_METRICS, iso, parse_time,
                      floor_hour, hours, aggregate, derived, ratio, number)
from .providers import PROVIDERS, Fixture, SYNTHETIC_SCENARIOS, collect_hook
from .intelligence import (DEFAULT_POLICY, DEFAULT_THRESHOLDS, capacity, finance, trends,
                           daily_rows, day_start, overage, billing_bounds, account_conditions,
                           application_conditions, attribute_costs, reconcile_alerts, summarize, DEFAULT_RECOVERY, RECOVERY_RULES, signal)
from .baselines import reference, verify_reference, EXPECTED_LIMITS, window, weekday_kind, compare_windows
from .operations import incidents, verdict, decompose, effective_capacity, demand

RETENTION = 90 * DAY
PROVIDER_LOOKBACK = 2 * DAY
HOOK_LOOKBACK = 40 * DAY


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,80}', value)


def validate_config(config):
    if config.get('schema_version') != 1 or not isinstance(config.get('accounts'), list):
        raise ValueError('Invalid configuration schema')
    ids, external = set(), set()
    for account in config['accounts']:
        if not valid_id(account.get('id')) or account['id'] in ids:
            raise ValueError('Duplicate or invalid account id')
        ids.add(account['id'])
        identifier = (account['provider'], str(account.get('account_id') or '').lower())
        if identifier[1] and identifier in external:
            raise ValueError('Duplicate provider account')
        external.add(identifier)
        if account['provider'] not in PROVIDERS:
            raise ValueError('Unknown provider')
        interval = account.get('collection_interval_minutes', 30)
        if type(interval) is not int or not 1 <= interval <= 1440:
            raise ValueError('Invalid collection interval')
        policy = {**DEFAULT_POLICY, **account.get('pricing', {})}
        if policy['plan'] not in ('paid', 'free') or policy['reset_hour_utc'] not in range(24) or policy['billing_day'] not in range(1, 32):
            raise ValueError('Invalid pricing policy')
        for key in ('daily_neurons', 'base_usd', 'overage_usd_per_1000', 'budget_usd'):
            number(policy[key])
        if policy['daily_neurons'] == 0 or policy['budget_usd'] == 0 or (policy['plan'] == 'free' and policy['base_usd'] != 0):
            raise ValueError('Invalid allocation or budget')
        for scope in [account, *account['applications']]:
            expected = scope.get('expected_baseline', {})
            if not isinstance(expected, dict) or set(expected)-set(EXPECTED_LIMITS):
                raise ValueError('Invalid expected baseline')
            for limit in expected.values():
                number(limit)
            if expected.get('min_database_hit_pct', 0) > 100:
                raise ValueError('Invalid expected database hit ratio')
            if scope.get('neuron_basis', 'estimated') not in ('estimated', 'metered'):
                raise ValueError('Invalid neuron basis')
            for field in ('token_ref', 'telemetry_token_ref'):
                ref = scope.get(field)
                if ref and not re.fullmatch(r'[A-Z][A-Z0-9_]{0,127}', ref):
                    raise ValueError('Invalid credential reference')
            for field in ('url', 'telemetry_url'):
                if scope.get(field):
                    url = urlsplit(scope[field])
                    if url.scheme != 'https' or not url.hostname or url.username or url.password or url.query or url.fragment:
                        raise ValueError('Invalid HTTPS URL')
        app_ids, workers = set(), set()
        for app in account['applications']:
            if not valid_id(app.get('id')) or app['id'] in app_ids:
                raise ValueError('Duplicate or invalid application id')
            app_ids.add(app['id'])
            worker = app.get('worker_name')
            if worker and worker in workers:
                raise ValueError('Duplicate Worker in account')
            workers.add(worker)
        recovery = {**DEFAULT_RECOVERY, **account.get('recovery', {})}
        if set(recovery) != set(DEFAULT_RECOVERY) or any(type(recovery[k]) is not int or not 1 <= recovery[k] <= 48 for k in ('detection_observations', 'recovery_observations')) or not 0 < recovery['recovery_ratio'] < 1:
            raise ValueError('Invalid recovery policy')
        ratios = recovery['threshold_ratios']
        if not isinstance(ratios,dict) or set(ratios)-RECOVERY_RULES or any(not 0<v<1 for v in ratios.values()):
            raise ValueError('Invalid rule-specific recovery ratio')
        for key, value in account.get('thresholds', {}).items():
            if key not in DEFAULT_THRESHOLDS:
                raise ValueError('Unknown threshold')
            number(value)
    return config


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix='.cloud-', delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(value, handle, allow_nan=False, separators=(',', ':'))
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def public_identity(config, keys):
    return {key: config.get(key, '') for key in keys}


def stream_key(*parts):
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def collect_stream(state, key, now, end, interval_minutes, configured, fetch, lookback):
    stream = state.setdefault(key, {'rows': {}})
    stream['rows'] = {stamp: row for stamp, row in stream['rows'].items()
                      if parse_time(stamp) >= end - RETENTION and parse_time(stamp) < end}
    if not configured:
        stream.update(status='not_configured', reason='Missing configuration or credential')
        return stream
    last_attempt = stream.get('last_attempt')
    if stream.get('status') == 'not_configured' or not last_attempt or now - parse_time(last_attempt) >= timedelta(minutes=interval_minutes):
        stream['last_attempt'] = iso(now)
        try:
            start = end - lookback
            incoming = fetch(start, end)
            # Repeated intervals replace their own prior revision. Missing responses never erase stored evidence.
            stream['rows'].update(incoming)
            stream['latest_response_bucket'] = max(incoming, default=None)
            stream.update(status='ok' if incoming else 'unavailable', reason=None if incoming else 'No telemetry returned')
            if incoming:
                stream['last_success'] = iso(now)
        except Exception:
            # Provider exception bodies and credentials never reach artifacts or log output.
            stream.update(status='unavailable', reason='Collection failed or response was invalid')
    return stream


def freshness(stream, now, end, interval_minutes):
    status = stream['status']
    newest = stream.get('latest_response_bucket')
    last_success = stream.get('last_success')
    # A successful pull can be older than the current closed hour between scheduled collections.
    attempted_at = parse_time(stream['last_attempt']) if stream.get('last_attempt') else now
    expected_end = floor_hour(attempted_at - timedelta(minutes=10))
    if status == 'ok' and (not newest or parse_time(newest) + HOUR < expected_end or not last_success
                           or now - parse_time(last_success) > timedelta(minutes=2 * interval_minutes + 30)):
        status = 'stale'
    return {'status': status, 'reason': stream.get('reason'), 'last_success': last_success,
            'last_bucket_end': iso(parse_time(newest) + HOUR) if newest else None}


def combine_application(native, hook):
    rows = {}
    for stamp in sorted(native.keys() | hook.keys()):
        # Provider invocation counts and app HTTP metrics have distinct semantics.
        provider = native.get(stamp, {})
        app = hook.get(stamp, {})
        merged = {k: v for k, v in app.items() if k not in PROVIDER_METRICS and k != 'successes'}
        merged.update(provider)
        if 'requests' in provider and 'errors' in provider:
            merged['successes'] = provider['requests'] - provider['errors']
        rows[stamp] = merged
    return rows


def combine_account(applications):
    if not applications:
        return {}
    stamps = set().union(*(rows.keys() for rows in applications))
    return {stamp: aggregate([rows.get(stamp, {}) for rows in applications]) for stamp in stamps}


def health(states):
    if not states or all(s == 'not_configured' for s in states):
        return 'not_configured'
    if all(s == 'ok' for s in states):
        return 'ok'
    if all(s in ('unavailable', 'stale') for s in states):
        return 'unavailable'
    return 'partial'


def history(rows, end, policy, native=None, hook=None, baseline=None):
    hourly = []
    for stamp in hours(end - DAY, end):
        m = rows.get(iso(stamp), {})
        hourly.append({'start': iso(stamp), 'end': iso(stamp + HOUR), 'partial': False, 'reset_boundary': stamp == day_start(stamp, policy), **m, **{k: v for k, v in derived(m).items() if v is not None},
                       'velocity_per_hour': m.get('neurons'),
                       'daily_neurons_to_date': summarize(rows, day_start(stamp, policy), stamp + HOUR).get('neurons')})
    daily = daily_rows(rows, end - 30 * DAY, end, policy)
    if baseline:
        for row in hourly:
            stamp = parse_time(row['start'])
            values = baseline.get('hourly_reference', {}).get(f'{weekday_kind(day_start(stamp, policy))}:{stamp.hour}', {})
            row.update({f'baseline_{k}': v for k, v in values.items()})
        for row in daily:
            values = baseline.get('daily_reference', {}).get(weekday_kind(parse_time(row['start'])), {})
            row.update({f'baseline_{k}': v for k, v in values.items()})
    for row in daily:
        row['velocity_per_hour'] = ratio(row.get('neurons'), row['hours'])
    if native is not None and hook is not None:
        for bucket, length in [(hourly, 1), (daily, None)]:
            for row in bucket:
                start = parse_time(row['start'])
                stop = start + (length or row['hours']) * HOUR
                for source, name in [(native, 'provider_coverage_pct'), (hook, 'application_coverage_pct')]:
                    row[name] = ratio(sum(bool(source.get(iso(t))) for t in hours(start, stop)), (stop - start) / HOUR, 100)
    return {'hourly': hourly, 'daily': daily}


def account_history(rows, end, policy):
    result = history(rows, end, policy)
    for row in result['daily'] + result['hourly']:
        row['allocation'] = policy['daily_neurons']
    return result


def source_end(source, default):
    return parse_time(source['last_bucket_end']) if source['status'] == 'ok' and source['last_bucket_end'] else default


def collection_signal(source, coverage, end, enabled, message, start=None):
    state = source['status']
    value = int(state != 'ok' or coverage != 1) if enabled else None
    return signal(value, 1, 0, message, end, immediate=True, window_start=start or iso(end-DAY),
                  reason=None if enabled else 'Collection disabled')


def held_reference(rows, end, policy, saved, previous_alerts, expected=None):
    unresolved = any(a.get('status') in ('active', 'suppressed', 'pending') for key, a in previous_alerts.items()
                     if key in ('neurons_per_scan_rise', 'database_hit_drop', 'inference_increase', 'error_rate', 'latency'))
    frozen = saved.get('frozen_at') if saved else None
    if unresolved and saved:
        frozen = frozen or saved['end']
    else:
        frozen = None
    candidate = reference(rows, end, policy, saved, parse_time(frozen) if frozen else None, expected)
    if saved and saved.get('confidence') != 'insufficient' and candidate['confidence'] == 'insufficient':
        candidate = copy.deepcopy(saved)
        candidate['season'] = candidate['season'].split(' · retained')[0] + ' · retained historical reference'
        candidate['statistical_confidence'] = 'limited'
        candidate['confidence'] = 'limited'
        candidate = verify_reference(candidate, end, expected, saved)
    candidate['frozen_at'] = frozen
    return candidate


def fixture_config(config, scenario):
    result = copy.deepcopy(config)
    if scenario not in SYNTHETIC_SCENARIOS:
        raise ValueError('Unknown synthetic scenario')
    for account in result['accounts']:
        # The synthetic workload contract defines acceptable efficiency independently of observed scenario.
        expected = {'max_neurons_per_scan': 12, 'min_database_hit_pct': 70, 'max_inference_per_scan': .35}
        account['expected_baseline'] = expected
        for app in account['applications']:
            app['expected_baseline'] = expected
        if scenario == 'free':
            account['pricing'].update(plan='free', base_usd=0)
        if scenario == 'shared' and len(account['applications']) == 1:
            second = copy.deepcopy(account['applications'][0])
            second.update(id='fixture-second-app', name='Secondary synthetic worker', worker_name='fixture-secondary')
            account['applications'].append(second)
    return result


def run(config, store, secrets, now, synthetic=False, scenario='degraded'):
    end = floor_hour(now - timedelta(minutes=10))
    if synthetic:
        config = fixture_config(config, scenario)
    accounts = []
    streams = store.setdefault('streams', {})
    alerts = store.setdefault('alerts', {})
    references = store.setdefault('references', {})
    used_streams, used_alerts = set(), set()
    for account in config['accounts']:
        policy = {**DEFAULT_POLICY, **account.get('pricing', {})}
        thresholds = {**DEFAULT_THRESHOLDS, **account.get('thresholds', {})}
        recovery = {**DEFAULT_RECOVERY, **account.get('recovery', {})}
        interval_minutes = 0 if synthetic else account.get('collection_interval_minutes', 30)
        enabled = synthetic or (config.get('enabled') is True and account.get('enabled') is True)
        provider = Fixture(end, scenario) if synthetic else PROVIDERS[account['provider']]()
        account_key = stream_key(account['provider'], account['id'], account.get('account_id'))
        contexts = []
        for app in account['applications']:
            app_enabled = enabled and (synthetic or app.get('enabled') is True)
            key = stream_key(account_key, app['id'])
            native_key = stream_key(key, app.get('worker_name')) + ':native'
            hook_key = stream_key(key, app.get('telemetry_url')) + ':hook'
            used_streams.update((native_key, hook_key))
            used_alerts.add(key)
            token = secrets(account.get('token_ref')) if app_enabled and not synthetic else None
            hook_token = secrets(app.get('telemetry_token_ref')) if app_enabled and not synthetic else None
            native = collect_stream(streams, native_key, now, end, interval_minutes,
                                    app_enabled and (synthetic or bool(token and account.get('account_id') and app.get('worker_name'))),
                                    lambda s, e: provider.collect(account, app, token, s, e),
                                    40 * DAY if synthetic else PROVIDER_LOOKBACK)
            hook = collect_stream(streams, hook_key, now, end, interval_minutes,
                                  app_enabled and (synthetic or bool(hook_token and app.get('telemetry_url'))),
                                  lambda s, e: provider.hook(s, e, app) if synthetic else collect_hook(app, app['id'], hook_token, s, e), HOOK_LOOKBACK)
            native_status = freshness(native, now, end, interval_minutes)
            hook_status = freshness(hook, now, end, interval_minutes)
            app_rows = combine_application(native['rows'], hook['rows']) if app_enabled else {}
            current_rows = combine_application(native['rows'] if native_status['status'] == 'ok' else {}, hook['rows'] if hook_status['status'] == 'ok' else {})
            contexts.append({'app': app, 'key': key, 'enabled': app_enabled, 'native': native, 'hook': hook,
                             'native_status': native_status, 'hook_status': hook_status, 'rows': app_rows, 'current_rows': current_rows})
        account_hook_key = stream_key(account_key, account.get('telemetry_url')) + ':account'
        used_streams.add(account_hook_key)
        used_alerts.add(account_key)
        exhaustive = synthetic or account.get('all_usage_from_applications') is True
        account_token = secrets(account.get('telemetry_token_ref')) if enabled and not synthetic else None
        explicit = synthetic or bool(account.get('telemetry_url'))
        app_hook_states = [c['hook_status']['status'] for c in contexts]
        native_states = [c['native_status']['status'] for c in contexts]
        if explicit:
            stream = collect_stream(streams, account_hook_key, now, end, interval_minutes,
                                    enabled and (synthetic or bool(account_token)),
                                    lambda s, e: provider.account_hook(s, e, account) if synthetic else collect_hook(account, account['id'], account_token, s, e), HOOK_LOOKBACK)
            account_source = freshness(stream, now, end, interval_minutes)
            rows = stream['rows'] if enabled else {}
        elif exhaustive:
            rows = combine_account([c['rows'] for c in contexts]) if enabled else {}
            account_source = {'status': health(app_hook_states),
                              'last_success': min((c['hook_status']['last_success'] for c in contexts), default=None, key=lambda x: x or ''),
                              'last_bucket_end': min((c['hook_status']['last_bucket_end'] for c in contexts), default=None, key=lambda x: x or ''),
                              'reason': 'Account-wide application coverage configured'}
        else:
            rows = {}
            account_source = {'status': 'not_configured', 'last_success': None, 'last_bucket_end': None, 'reason': 'Account-wide neuron telemetry required'}
        fresh = account_source['status'] == 'ok'
        account_end = source_end(account_source, end)
        # Account and application comparisons share one closed UTC boundary; billing retains its own account-only cutoff.
        common_end = min([account_end, *[source_end(c[k], end) for c in contexts for k in ('native_status', 'hook_status')]])
        current_account_rows = rows if fresh else {}
        cap = capacity(current_account_rows, common_end, now, policy)
        app_views = []
        all_app_alerts = {}
        # Synthetic replay is explicitly historical and uses only observations before each simulated evaluation.
        replay = [common_end - n * DAY for n in range(8, 0, -1)] + [common_end-HOUR] if synthetic else []
        for context in contexts:
            app, key = context['app'], context['key']
            app_enabled = context['enabled']
            native_status, hook_status = context['native_status'], context['hook_status']
            app_rows, current_rows = context['rows'], context['current_rows']
            previous = alerts.get(key, {})
            baseline = references.get(key)
            for observation in replay:
                baseline = held_reference(app_rows, observation, policy, baseline, previous, app.get('expected_baseline'))
                checks, _ = application_conditions(app_rows, observation, thresholds, True, baseline, recovery)
                previous = reconcile_alerts(previous, checks, observation+timedelta(minutes=20), recovery)
            baseline = held_reference(app_rows, common_end, policy, baseline, previous, app.get('expected_baseline'))
            conditions, hypotheses = application_conditions(current_rows, common_end, thresholds, app_enabled, baseline, recovery)
            if policy['plan'] == 'free' and cap['exhaustion_state'] == 'reached':
                for rule in ('neurons_per_scan_rise', 'database_hit_drop', 'inference_increase', 'guest_consumption'):
                    conditions[rule].update(trigger=None, clear=None, suppression_reason='Free-tier exhaustion censors observed demand')
                hypotheses = []
            app_current = window(current_rows, common_end-DAY, common_end, 'Rolling 24 hours')
            app_current['provider_coverage'] = summarize(context['native']['rows'] if native_status['status'] == 'ok' else {}, common_end-DAY, common_end)['coverage']
            app_current['application_coverage'] = summarize(context['hook']['rows'] if hook_status['status'] == 'ok' else {}, common_end-DAY, common_end)['coverage']
            conditions['provider_telemetry'] = collection_signal(native_status, app_current['provider_coverage'] if all(app_current.get(k) is not None for k in ('requests','errors')) else None, common_end, app_enabled, 'Worker analytics missing or delayed')
            conditions['application_telemetry'] = collection_signal(hook_status, app_current['application_coverage'] if all(app_current.get(k) is not None for k in ('neurons','scans','successful_scans','database_lookups','database_hits','inference_requests','guest_scans','guest_neurons')) else None, common_end, app_enabled, 'Application telemetry missing or delayed')
            alerts[key] = reconcile_alerts(previous, conditions, now, recovery)
            references[key] = baseline
            app_collection = health([native_status['status'], hook_status['status']])
            core = ('neurons_per_scan', 'database_hit_pct', 'error_rate_pct', 'inference_per_scan', 'guest_demand_pct', 'guest_neuron_pct')
            if app_collection == 'ok' and (min(app_current['provider_coverage'] or 0, app_current['application_coverage'] or 0) < 1 or any(app_current.get(k) is None for k in core) or current_rows.get(iso(common_end-HOUR), {}).get('latency_p95_ms') is None):
                app_collection = 'partial'
            view = {**public_identity(app, ['id', 'name', 'owner', 'environment', 'url']), 'health': app_collection,
                    'neuron_basis': 'synthetic' if synthetic else app.get('neuron_basis', 'estimated'),
                    'anomaly_count': sum(a['status'] == 'active' for a in alerts[key].values()),
                    'sources': {'provider_native': native_status, 'application_reported': hook_status}, 'current': app_current,
                    'allocation_day': window(current_rows, day_start(now, policy), max(day_start(now, policy), common_end), 'Current allocation day'),
                    'previous': window(current_rows, common_end-2*DAY, common_end-DAY, 'Previous comparable 24 hours'),
                    'observed_through': iso(common_end), 'latest_hour': current_rows.get(iso(common_end-HOUR), {}),
                    'history': history(app_rows, end, policy, context['native']['rows'] if app_enabled else {}, context['hook']['rows'] if app_enabled else {}, baseline),
                    'trends': trends(app_rows, common_end, policy), 'baseline': baseline, 'alerts': alerts[key], 'hypotheses': hypotheses,
                    'decomposition': decompose(app_current, baseline), 'demand': demand(app_current, cap, policy),
                    'account_usage_relationship': 'sole_application' if exhaustive and len(contexts)==1 else 'shared_or_unconfirmed'}
            view['evidence_gaps'] = []
            if native_status['status'] != 'ok' or app_current['provider_coverage'] != 1:
                view['evidence_gaps'].append('Worker analytics incomplete or delayed')
            if hook_status['status'] != 'ok' or app_current['application_coverage'] != 1:
                view['evidence_gaps'].append('Application telemetry incomplete or delayed')
            missing_core = [k for k in core if app_current.get(k) is None]
            if missing_core:
                view['evidence_gaps'].append('Missing current metrics: ' + ', '.join(missing_core))
            if baseline['verification_state'] != 'verified':
                view['evidence_gaps'].append(baseline['verification_reason'] + (f"; {baseline['missing_samples']} additional comparable windows required" if baseline['missing_samples'] else '') + ('; missing reference metrics: '+', '.join(baseline['missing_metrics']) if baseline['missing_metrics'] else ''))
            view['recovery_confirmed'] = (baseline['verification_state']=='verified' and app_collection=='ok' and
                any(a['status']=='recovered' for k,a in alerts[key].items() if k in ('neurons_per_scan_rise','database_hit_drop','inference_increase')) and
                all(conditions[k]['clear'] is True for k in ('neurons_per_scan_rise','database_hit_drop','inference_increase')) and
                not any(a['status'] in ('active','pending','suppressed') for k,a in alerts[key].items() if k in ('neurons_per_scan_rise','database_hit_drop','inference_increase','guest_consumption','error_rate','latency')))
            view['previous_comparison'] = compare_windows(view['current'], view['previous'])
            if view['demand']['censored']:
                view['decomposition']['interpretation'] = 'Observed served-demand accounting only; free-tier limits censor potential demand.'
            app_views.append(view)
            for alert_key, alert in alerts[key].items():
                if alert_key not in ('provider_telemetry', 'application_telemetry'):
                    all_app_alerts[f'{key}:{alert_key}'] = alert
        # A held account reference keeps unresolved efficiency degradation out of healthy forecast training.
        account_ref = held_reference(rows, account_end, policy, references.get(account_key),
                                     {k.rsplit(':', 1)[-1]: v for k, v in all_app_alerts.items() if v['status'] in ('active', 'pending', 'suppressed')}, account.get('expected_baseline'))
        references[account_key] = account_ref
        confirmed_recovery = exhaustive and bool(app_views) and any(v['recovery_confirmed'] for v in app_views) and all(v['health']=='ok' and v['baseline']['verification_state']=='verified' and not any(a['status'] in ('active','pending','suppressed') for a in v['alerts'].values()) for v in app_views)
        cost = finance(rows if enabled else {}, account_end, now, policy, account_ref, confirmed_recovery)
        conditions = account_conditions(cap, cost, thresholds, fresh, common_end, recovery)
        conditions['account_telemetry'] = collection_signal(account_source, cap['coverage'], common_end, enabled, 'Account usage telemetry incomplete or delayed', cap['day_start'])
        previous = alerts.get(account_key, {})
        for observation in replay[-3:]:
            as_of = observation + timedelta(minutes=20)
            old_cap = capacity(rows, observation, as_of, policy)
            old_cost = finance(rows, observation, as_of, policy, reference(rows, observation, policy))
            previous = reconcile_alerts(previous, account_conditions(old_cap, old_cost, thresholds, True, observation, recovery), as_of, recovery)
        alerts[account_key] = reconcile_alerts(previous, conditions, now, recovery)
        attributed, attribution = attribute_costs([c['rows'] for c in contexts], rows, account_end, now, policy)
        # Unattributed expenditure includes base, non-AI charges and incomplete days' known lower-bound costs.
        observed_cost = cost['estimated_current_usd'] if cost['estimated_current_usd'] is not None else cost['expenditure_lower_bound_usd']
        attribution['unattributed_expenditure_usd'] = max(0, observed_cost-(attribution['attributed_ai_overage_usd'] or 0))
        attribution['unattributed_ai_overage_usd'] = max(0, (cost['observed_ai_overage_lower_bound_usd'] or 0)-(attribution['attributed_ai_overage_usd'] or 0))
        attribution['account_hour_coverage'] = cost['coverage']
        attribution['uncertainty'] = 'Observed lower bound; complete period unavailable' if cost['estimated_current_usd'] is None else 'Shared and unresolved expenditure retained at account scope'
        cost['attribution'] = attribution
        account_collection = health([*[view['health'] for view in app_views], account_source['status']])
        if account_collection == 'ok' and cap['coverage'] != 1:
            account_collection = 'partial'
        account_incidents = incidents(alerts[account_key], cap, cost)
        for item in account_incidents:
            item['scope'] = account['name']
        exposure = 'action' if any(i['state'] in ('active','suppressed') and i['severity'] == 'action' for i in account_incidents if i['id'] in ('capacity','finance')) else 'insufficient' if cap['neurons'] is None or cost['estimated_current_usd'] is None or cost['projected_usd'] is None or cap['exhaustion_state']=='insufficient' else 'watch' if any(i['state'] != 'recovered' for i in account_incidents if i['id'] in ('capacity','finance')) else 'healthy'
        for view, assigned in zip(app_views, attributed):
            view['financial'] = assigned
            view['effective_capacity'] = effective_capacity(view['current'], view['baseline'], cap, cost, policy, assigned, exhaustive and len(app_views) == 1)
            app_incidents = incidents(view['alerts'], cap, cost, view['decomposition'])
            for item in app_incidents:
                item['scope'] = view['name']
            # Keep account and application evidence separate, including their independent data-quality failures.
            view['incidents'] = sorted([*app_incidents, *account_incidents], key=lambda i: (i['state']=='recovered', i['severity']!='action', i['id']!='efficiency'))
            app_health = 'action' if any(i['state'] in ('active','suppressed') and i['severity']=='action' for i in app_incidents if i['id'] in ('efficiency','reliability')) else 'insufficient' if view['baseline']['verification_state']!='verified' or view['health']!='ok' or view['current'].get('neurons_per_scan') is None or view['current'].get('database_hit_pct') is None or any(view['baseline']['metrics'].get(k,{}).get('median') is None for k in ('neurons_per_scan','database_hit_pct','inference_per_scan')) or view['demand']['censored'] else 'watch' if any(i['state']!='recovered' for i in app_incidents) else 'healthy'
            view['operational'] = verdict(health([view['health'], account_source['status']]), app_health, exposure, view['incidents'], view['baseline']['confidence'], cost['confidence'])
            view['operational']['demand_explanation'] = view['decomposition']['explanation'] if view['baseline']['verification_state']=='verified' else 'Insufficient verified baseline evidence to determine the primary driver.'
            view['operational']['evidence_gaps'] = view['evidence_gaps'] + ([] if cost['projected_usd'] is not None else [f"Financial projection unavailable; {cost['missing_hours']} missing account hours or insufficient historical demand evidence"])
            if view['operational']['verdict']=='insufficient_data' and view['operational']['evidence_gaps']:
                view['operational']['summary'] += ' ' + '; '.join(view['operational']['evidence_gaps']) + '.'
        ranks = {'action_required': 0, 'insufficient_data': 1, 'watch': 2, 'healthy': 3}
        primary = min(app_views, key=lambda a: ranks[a['operational']['verdict']], default=None)
        neuron_basis = account.get('neuron_basis', 'estimated') if explicit else ('metered' if app_views and all(a['neuron_basis'] == 'metered' for a in app_views) else 'estimated')
        accounts.append({**public_identity(account, ['id', 'name', 'provider']), 'neuron_basis': 'synthetic' if synthetic else neuron_basis,
                         'health': account_collection, 'provider_health': health(native_states), 'usage_source': account_source,
                         'anomaly_count': sum(a['status']=='active' for a in alerts[account_key].values())+sum(a['anomaly_count'] for a in app_views),
                         'capacity': cap, 'financial': cost, 'history': account_history(rows, end, policy),
                         'today': window(current_account_rows, day_start(now, policy), max(day_start(now, policy), common_end), 'Current allocation day'),
                         'current': window(current_account_rows, common_end-DAY, common_end, 'Rolling 24 hours'),
                         'previous': window(current_account_rows, common_end-2*DAY, common_end-DAY, 'Previous comparable 24 hours'),
                         'trends': trends(rows, common_end, policy), 'baseline': account_ref, 'alerts': alerts[account_key],
                         'incidents': account_incidents, 'priority_application_id': primary['id'] if primary else None,
                         'operational': primary['operational'] if primary else verdict(account_collection, 'insufficient', exposure, account_incidents, account_ref['confidence'], cost['confidence']),
                         'applications': app_views})
        accounts[-1]['previous_comparison'] = compare_windows(accounts[-1]['current'], accounts[-1]['previous'])
    store['streams'] = {key: value for key, value in streams.items() if key in used_streams}
    store['alerts'] = {key: value for key, value in alerts.items() if key in used_alerts}
    store['references'] = {key: value for key, value in references.items() if key in used_alerts}
    providers = [{'name': name, 'health': health([a['provider_health'] for a in accounts if a['provider'] == name])}
                 for name in sorted({a['provider'] for a in accounts})]
    return {'schema_version': 1, 'projection_version': 2, 'synthetic': synthetic, 'scenario': scenario if synthetic else None, 'generated_at': iso(now), 'observed_through': iso(end),
            'status': health([a['health'] for a in accounts]) if synthetic or config.get('enabled') is True else 'not_configured',
            'expires_at': iso(now + timedelta(minutes=75)), 'providers': providers, 'accounts': accounts,
            'provenance': {'provider_native': sorted(PROVIDER_METRICS),
                           'application_reported': sorted((COUNTERS | GAUGES | {'neurons_by_model'}) - PROVIDER_METRICS - {'successes'}),
                           'calculated': ['capacity', 'financial', 'baseline', 'incidents', 'operational', 'decomposition']}}
