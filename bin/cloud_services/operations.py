"""Deterministic operational verdict, reconciled demand and application capacity."""
from .metrics import ratio


GROUPS = {
    'efficiency': ('Application efficiency degradation', ('neurons_per_scan_rise', 'database_hit_drop', 'inference_increase', 'guest_consumption'),
                   'Review database retrieval, AI fallback and guest scanning before increasing spending.',
                   'Higher resource consumption per served scan can increase cost and reduce included capacity.'),
    'reliability': ('Reliability degradation', ('error_rate', 'latency'),
                    'Inspect Worker errors, latency, rate limits and failed operations.', 'Requests and scans may fail or take longer.'),
    'capacity': ('Capacity pressure', ('allocation_near', 'exhaustion_before_reset'),
                 'Check current demand and inference efficiency against the next allocation reset.', 'Included capacity is limited; paid usage can create overage charges.'),
    'finance': ('Financial exposure', ('budget_risk',),
                'Review the operating budget and the efficiency and demand evidence before increasing spend.', 'The estimated bill may exceed the advisory operating budget.'),
    'data_quality': ('Data quality degradation', ('provider_telemetry', 'application_telemetry', 'account_telemetry'),
                     'Check the collector, telemetry credentials, coverage and reporting delay.', 'Incomplete evidence limits operational and financial conclusions.'),
}


def decompose(current, baseline):
    """Reference totals are constructed from matched median volume and unit usage.

    No independent median total is mixed into the product. An optional actual
    observed total residual accounts for any rounding or incomplete partition.
    """
    def get(key):
        return baseline.get('metrics', {}).get(key, {}).get('median')
    drivers = {key: {'observed': current.get(key), 'reference': get(key),
                     'difference': current[key] - get(key) if current.get(key) is not None and get(key) is not None else None}
               for key in ('database_hit_pct', 'ai_invocation_pct', 'inference_per_scan', 'neurons_per_inference', 'guest_neuron_pct', 'guest_demand_pct', 'scan_failure_pct', 'inference_failure_pct', 'duplicate_scan_pct', 'application_rate_limit_pct')}
    volume, unit = current.get('successful_scans'), current.get('neurons_per_scan')
    ref_volume, ref_unit = get('successful_scans'), get('neurons_per_scan')
    actual = current.get('neurons')
    if any(x is None for x in (volume, unit, ref_volume, ref_unit, actual)):
        return {'status': 'insufficient', 'window': current.get('name'), 'reason': 'Complete paired scan and neuron observations required', 'explanation': 'Insufficient evidence to determine the primary driver.', 'drivers': drivers}
    expected = ref_volume * ref_unit
    volume_effect = (volume - ref_volume) * ref_unit
    efficiency_effect = volume * (unit - ref_unit)
    delta = actual - expected
    volume_grew = volume > ref_volume * 1.2
    efficiency_worse = unit > ref_unit * 1.3
    explanation = ('Both demand and processing costs have increased.' if volume_grew and efficiency_worse else
                   'Efficiency degradation with broadly stable demand.' if efficiency_worse and abs(volume-ref_volume) <= ref_volume*.2 else
                   'Increased demand with stable processing efficiency.' if volume_grew and abs(unit-ref_unit)<=ref_unit*.3 else
                   'Measured volume and unit-use contributions are shown in the decomposition.')
    return {'status': 'available', 'window': current.get('name'), 'start': current.get('start'), 'end': current.get('end'),
            'baseline_neurons': expected, 'observed_neurons': actual, 'change_neurons': delta,
            'baseline_scans': ref_volume, 'observed_scans': volume,
            'baseline_neurons_per_scan': ref_unit, 'observed_neurons_per_scan': unit,
            'volume_effect': volume_effect, 'efficiency_effect': efficiency_effect,
            'unattributed_effect': delta - volume_effect - efficiency_effect, 'drivers': drivers, 'explanation': explanation,
            'method': 'Change = (served scans − reference scans) × reference unit use + served scans × (unit use − reference unit use) + residual',
            'interpretation': 'Accounting decomposition of measured consumption, not evidence of causal mechanisms'}


def effective_capacity(current, baseline, cap, finance, policy, attribution, sole=False):
    unit = current.get('neurons_per_scan')
    healthy = baseline.get('metrics', {}).get('neurons_per_scan', {}).get('median')
    allowance = policy['daily_neurons']
    included = ratio(allowance, unit)
    healthy_scans = ratio(allowance, healthy)
    remaining_budget = finance['remaining_budget_usd']
    price = policy['overage_usd_per_1000'] / 1000
    days = max(0, finance.get('forecast_evidence', {}).get('horizon_days', 0) - 1)
    marginal = unit * price if unit is not None and policy['plan'] == 'paid' else None
    sustainable = None
    if finance['budget_exceeded']:
        sustainable = 0
    elif remaining_budget is not None and remaining_budget >= 0 and unit and days:
        affordable_neurons = allowance if policy['plan'] == 'free' else allowance + remaining_budget / days / price if price > 0 else None
        sustainable = ratio(affordable_neurons, unit)
    return {'window': current.get('name'), 'current_neurons_per_scan': unit, 'baseline_neurons_per_scan': healthy,
            'included_scans': included, 'remaining_included_scans': ratio(cap['remaining'], unit),
            'healthy_included_scans': healthy_scans, 'capacity_lost_scans': max(0, healthy_scans-included) if healthy_scans is not None and included is not None else None,
            'sustainable_scans_per_day': sustainable, 'marginal_ai_cost_per_scan_usd': marginal,
            'blended_cost_per_scan_usd': finance['cost_per_scan_usd'] if sole else None,
            'attributed_ai_cost_per_scan_usd': attribution.get('ai_cost_per_scan_usd'),
            'assumptions': 'Assumes observed neurons per successful scan persist and the application uses the full remaining shared account allowance; budget estimate covers full future days, excludes unreported charges. Paid allowance is a price threshold; free allowance can constrain service.'}


def demand(current, cap, policy):
    censored = policy['plan'] == 'free' and cap['exhaustion_state'] == 'reached'
    return {'window': current.get('name'), 'attempted': current.get('scans'), 'served': current.get('successful_scans'),
            'failed': current.get('failed_scans'), 'rate_limited': current.get('application_rate_limits'),
            'unobserved': None, 'censored': censored,
            'limitation': ('Free allowance reached; measured consumption is a lower bound on potential demand. ' if censored else '') +
                          'Attempted scans cover application-observed events only; edge blocks and unobserved demand are unknown. Rate limits may overlap failed attempts.'}


def incidents(alerts, cap, cost, decomposition=None):
    output = []
    for category, (title, keys, recommendation, consequence) in GROUPS.items():
        evidence = [{**alerts[key], 'id': key} for key in keys if key in alerts]
        unresolved = [a for a in evidence if a['status'] in ('active', 'suppressed', 'pending')]
        if not unresolved and not evidence:
            continue
        # When already reached, a forecast no longer represents a distinct problem.
        supporting = [{**a, 'presentation': 'superseded'} if a['id'] == 'exhaustion_before_reset' and cap['exhaustion_state'] == 'reached' else a for a in evidence]
        if not supporting:
            continue
        active = [a for a in unresolved if a['status'] == 'active']
        state = 'active' if active else 'suppressed' if any(a['status'] == 'suppressed' for a in unresolved) else 'pending' if unresolved else 'recovered'
        severity = 'watch'
        if category in ('efficiency', 'reliability') and active:
            severity = 'action'
        if category == 'finance' and cost['budget_exceeded'] or category == 'capacity' and cap['exhaustion_state'] == 'reached' and cap['allocation_effect'] == 'service_limit':
            severity = 'action' if active else severity
        if any(a.get('confirmed_severity') == 'action' for a in unresolved):
            severity = 'action'
        if state == 'recovered':
            severity = 'healthy'
        diagnostic = None
        if category == 'efficiency' and decomposition and decomposition.get('status') == 'available':
            factor = ratio(decomposition['observed_neurons_per_scan'], decomposition['baseline_neurons_per_scan'])
            if factor is not None:
                diagnostic = f'{factor:.1f}× healthy neurons per successful scan over the rolling 24 hours.'
                db = alerts.get('database_hit_drop', {}).get('evidence', {})
                if db.get('value') is not None and db.get('baseline') is not None:
                    diagnostic += f' Database hit ratio is {db["value"]:.0f}% versus {db["baseline"]:.0f}% healthy.'
        if category == 'finance':
            estimated = cost['estimated_current_usd']
            diagnostic = f'${estimated:.2f} estimated against the ${cost["budget_usd"]:.2f} budget.' if estimated is not None else f'At least ${cost["expenditure_lower_bound_usd"]:.2f} observed/base charges; complete estimate unavailable.'
        if category == 'capacity' and cap['exhaustion_state'] == 'reached':
            diagnostic = 'Included daily allowance exhausted. ' + ('Free plan service limit may constrain demand.' if cap['allocation_effect'] == 'service_limit' else 'Paid overage can continue.')
        if state == 'suppressed':
            diagnostic = 'Last confirmed severity retained; current verification is impaired by incomplete evidence.'
        first = min((a['first_seen'] for a in unresolved or evidence if a.get('first_seen')), default=None)
        onset = min((a['estimated_onset'] for a in unresolved or evidence if a.get('estimated_onset')), default=None)
        last = max((a['last_observed'] for a in unresolved or evidence if a.get('last_observed')), default=None)
        output.append({'id': category, 'title': title, 'severity': severity, 'state': state,
                       'summary': diagnostic or (active or unresolved or evidence)[0]['message'],
                       'first_detected': first, 'estimated_onset': onset, 'last_observed': last,
                       'duration_hours': max((a.get('duration_hours', 0) for a in unresolved or evidence), default=0),
                       'verification_impaired': any(a['status']=='suppressed' for a in unresolved),
                       'consequence': consequence, 'recommendation': recommendation, 'signals': supporting})
    order = {'action': 0, 'watch': 1, 'healthy': 2}
    return sorted(output, key=lambda i: (i['state'] == 'recovered', order[i['severity']], i['id'] != 'efficiency'))


def verdict(collection, app, exposure, incident_list, baseline_confidence, forecast_confidence):
    active = [i for i in incident_list if i['state'] in ('active', 'suppressed', 'pending')]
    priority = next((i for i in active if i['severity']=='action' and i['state'] in ('active','suppressed')), None)
    if priority is None and collection != 'ok':
        priority = next((i for i in active if i['id']=='data_quality'), None)
    priority = priority or next((i for i in active if i['state']=='active'), None) or (active[0] if active else None)
    value = 'action_required' if any(i['severity'] == 'action' and i['state'] in ('active','suppressed') for i in active) else \
        'insufficient_data' if collection != 'ok' or app == 'insufficient' or exposure == 'insufficient' else \
        'watch' if active or app == 'watch' or exposure == 'watch' else 'healthy'
    return {'verdict': value, 'dimensions': {'collection': collection, 'application': app, 'capacity_finance': exposure},
            'priority': priority['title'] if priority else ('Evidence incomplete' if value == 'insufficient_data' else 'No active abnormal conditions'),
            'summary': priority['summary'] if priority else ('Collection or baseline evidence is incomplete.' if value == 'insufficient_data' else 'Covered application efficiency, reliability and account exposure are within configured thresholds.'),
            'recommendation': priority['recommendation'] if priority else ('Review telemetry coverage before drawing conclusions.' if value == 'insufficient_data' else 'Continue observing established baselines.'),
            'baseline_confidence': baseline_confidence, 'forecast_confidence': forecast_confidence,
            'priority_group': priority['id'] if priority else None}
