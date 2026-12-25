"""Coverage-aware UTC windows and robust operational reference distributions."""
from datetime import timedelta
from statistics import median, mean
from .metrics import HOUR, DAY, iso, parse_time, midnight, hours, aggregate, ratio, change

REFERENCE_DAYS = 30
MIN_SAMPLES = 7
EXPECTED_LIMITS = {'max_neurons_per_scan': ('neurons_per_scan', 1),
                   'min_database_hit_pct': ('database_hit_pct', -1),
                   'max_inference_per_scan': ('inference_per_scan', 1)}
HOURLY_KEYS = ('database_hit_pct', 'neurons_per_scan', 'inference_per_scan')
KEYS = ('neurons', 'requests', 'scans', 'successful_scans', 'inference_requests',
        'database_hit_pct', 'neurons_per_scan', 'inference_per_scan',
        'neurons_per_inference', 'error_rate_pct', 'guest_demand_pct', 'guest_neuron_pct',
        'ai_invocation_pct', 'scan_failure_pct', 'inference_failure_pct', 'duplicate_scan_pct', 'application_rate_limit_pct')


def day_start(t, policy):
    shift = timedelta(hours=policy['reset_hour_utc'])
    return midnight(t - shift) + shift


def interval(rows, start, end):
    return [rows.get(iso(t), {}) for t in hours(start, end)]


def summarize(rows, start, end):
    buckets = interval(rows, start, end)
    result = aggregate(buckets)
    result['coverage'] = ratio(sum(bool(b) for b in buckets), len(buckets))
    result['neuron_coverage'] = ratio(sum('neurons' in b for b in buckets), len(buckets))
    return result


def window(rows, start, end, label):
    return {'name': label, 'start': iso(start), 'end': iso(end),
            'hours': max(0, int((end - start) / HOUR)), **summarize(rows, start, end)}


def daily_rows(rows, start, end, policy):
    day = day_start(start, policy)
    result = []
    while day < end:
        stop = min(day + DAY, end)
        metrics = summarize(rows, day, stop)
        count = int((stop - day) / HOUR)
        result.append({'start': iso(day), 'end': iso(stop), 'hours': count,
                       'partial': count < 24, 'complete': count == 24 and metrics['neuron_coverage'] == 1,
                       **metrics})
        day += DAY
    return result


def distribution(values, minimum=MIN_SAMPLES):
    """MAD is zero for constant samples; retain a nonzero decision tolerance downstream."""
    if len(values) < minimum:
        return {'median': None, 'mad': None, 'samples': len(values), 'minimum': minimum}
    center = median(values)
    return {'median': center, 'mad': median(abs(value - center) for value in values),
            'samples': len(values), 'minimum': minimum}


def weekday_kind(t):
    return 'weekend' if t.weekday() >= 5 else 'weekday'


def healthy_samples(samples, prior=None):
    """Reject high unit-use and low DB-hit outliers, never filter demand by volume alone.

    A held reference bounds admission while an incident is unresolved. A bootstrap
    reference is robust to a minority of degraded samples, not a proof of health.
    """
    anchors = {}
    for key, direction, floor in [('neurons_per_scan', 1, 1), ('database_hit_pct', -1, 5),
                                   ('inference_per_scan', 1, .05), ('error_rate_pct', 1, 1)]:
        values = [sample[key] for sample in samples if sample.get(key) is not None]
        stat = (prior or {}).get('metrics', {}).get(key) or distribution(values)
        if stat.get('median') is not None:
            spread = max(3 * 1.4826 * stat['mad'], abs(stat['median']) * .2, floor)
            anchors[key] = (stat['median'], direction, spread)
    return [s for s in samples if all(s.get(key) is None or direction * (s[key] - center) <= spread
                                      for key, (center, direction, spread) in anchors.items())]


def reference(rows, end, policy, previous=None, cutoff=None, expected=None):
    # Matched 24-hour windows ending at the same UTC hour, strictly before current window.
    samples = []
    latest = end - DAY
    while cutoff is not None and latest > cutoff:
        latest -= DAY
    for offset in range(REFERENCE_DAYS):
        finish = latest - offset * DAY
        sample = window(rows, finish - DAY, finish, 'Historical comparable 24h')
        if sample['coverage'] == 1:
            samples.append(sample)
    eligible = healthy_samples(samples, previous)
    kind = weekday_kind(day_start(end - HOUR, policy))
    matched = [s for s in eligible if weekday_kind(day_start(parse_time(s['end']) - HOUR, policy)) == kind]
    # Require enough matched samples; weekend has fewer opportunities than weekday.
    minimum = 3 if kind == 'weekend' else 5
    use_seasonal = len(matched) >= minimum and len(eligible) >= MIN_SAMPLES
    selected = matched if use_seasonal else eligible
    required = minimum if use_seasonal else MIN_SAMPLES
    metrics = {key: distribution([s[key] for s in selected if s.get(key) is not None], required)
               for key in KEYS}
    daily_reference = {}
    hourly_reference = {}
    healthy_days = healthy_samples(daily_rows(rows, day_start(latest-REFERENCE_DAYS*DAY, policy), day_start(latest, policy), policy), previous or {'metrics': metrics})
    hourly_samples = [(stamp, aggregate([rows.get(iso(stamp), {})])) for sample in eligible
                      for stamp in hours(parse_time(sample['start']), parse_time(sample['end']))]
    for day_kind in ('weekday', 'weekend'):
        matching = [s for s in healthy_days if s['complete'] and weekday_kind(parse_time(s['start'])) == day_kind]
        cohort = matching if len(matching) >= 3 else [s for s in healthy_days if s['complete']]
        daily_reference[day_kind] = {key: distribution([s[key] for s in cohort if s.get(key) is not None], 3)['median']
                                     for key in HOURLY_KEYS}
        for hour in range(24):
            matching = [v for t,v in hourly_samples if t.hour==hour and weekday_kind(day_start(t,policy))==day_kind]
            historical = matching if len(matching)>=3 else [v for t,v in hourly_samples if t.hour==hour]
            hourly_reference[f'{day_kind}:{hour}'] = {key: distribution([s[key] for s in historical if s.get(key) is not None], 3)['median']
                                                     for key in HOURLY_KEYS}
    unit = metrics['neurons_per_scan']
    relative_mad = ratio(unit['mad'], unit['median'])
    confidence = 'insufficient' if unit['median'] is None else 'limited' if relative_mad is None or relative_mad > .25 or len(eligible) < 10 else 'high' if use_seasonal and len(selected)>=8 and len(samples)>=24 else 'moderate'
    result = {'start': iso(latest - REFERENCE_DAYS * DAY), 'end': iso(latest),
            'window': 'Comparable rolling 24h at the same UTC hour', 'reset_hour_utc': policy['reset_hour_utc'], 'season': kind if use_seasonal else 'all days fallback',
            'sample_count': len(selected), 'eligible_count': len(eligible), 'covered_count': len(samples),
            'minimum_samples': required, 'metrics': metrics, 'daily_reference': daily_reference, 'hourly_reference': hourly_reference,
            'confidence': confidence, 'statistical_confidence': confidence, 'relative_mad': relative_mad, 'coverage': len(samples)/REFERENCE_DAYS,
            'method': 'Median and MAD; excludes efficiency, database and reliability outliers; demand volume alone is eligible'}
    return verify_reference(result, end, expected, previous)


def verify_reference(result, end, expected=None, previous=None):
    """Coverage and stability can establish a reference; independent limits establish trust."""
    expected = expected or {}
    previous = previous or {}
    metrics = result['metrics']
    core = [metrics.get(key, {}) for key, _ in EXPECTED_LIMITS.values()]
    established = all(item.get('median') is not None for item in core)
    result['expected_baseline'] = expected
    result['established_at'] = (previous.get('established_at') or iso(end)) if established else None
    result['missing_samples'] = max(0, MIN_SAMPLES-result['eligible_count'], *(item.get('minimum',MIN_SAMPLES)-item.get('samples',0) for item in core))
    result['missing_metrics'] = [key for key, _ in EXPECTED_LIMITS.values() if metrics.get(key, {}).get('median') is None]
    failures = [name for name, (key, direction) in EXPECTED_LIMITS.items()
                if name in expected and metrics.get(key, {}).get('median') is not None
                and direction * metrics[key]['median'] > direction * expected[name]]
    if not established:
        state = 'learning' if result['covered_count'] else 'insufficient_history'
        reason = 'Complete comparable reference metrics and minimum covered samples required'
    elif set(expected) != set(EXPECTED_LIMITS):
        state, reason = 'established_unverified', 'Independent expected efficiency limits have not been configured'
    elif failures:
        state, reason = 'established_unverified', 'Learned medians exceed configured expected limits: ' + ', '.join(failures)
    else:
        state, reason = 'verified', 'Covered reference medians satisfy independently configured expected efficiency limits'
    result['verification_state'] = state
    result['verification_reason'] = reason
    result['verified_at'] = (previous.get('verified_at') if previous.get('expected_baseline') == expected else None) or iso(end) if state == 'verified' else None
    statistical = result.get('statistical_confidence', result['confidence'])
    result['confidence'] = statistical if state == 'verified' else 'limited' if established else 'insufficient'
    return result


def trends(rows, end, policy):
    boundary = day_start(end, policy)
    daily = daily_rows(rows, boundary - 30 * DAY, boundary, policy)
    baselines = {}
    for days in (7, 30):
        data = daily[-days:]
        baselines[str(days)] = {}
        for key in KEYS:
            values = [d[key] for d in data if key in d]
            stat = distribution(values, int(days * .8 + .9999))
            baselines[str(days)][key] = {**stat, 'mean': mean(values) if stat['median'] is not None else None,
                                         'days': len(values), 'expected_days': days}
    last = daily[-1]
    return {'baselines': baselines, 'window': 'Completed allocation days',
            'day_over_day_pct': {key: change(last.get(key), daily[-2].get(key)) for key in KEYS},
            'week_over_week_pct': {key: change(last.get(key), daily[-8].get(key)) for key in KEYS}}


def compare_windows(current, previous):
    return {'current': {'start': current['start'], 'end': current['end']},
            'previous': {'start': previous['start'], 'end': previous['end']},
            'metrics': {key: {'current': current.get(key), 'previous': previous.get(key),
                              'change_pct': change(current.get(key), previous.get(key))}
                        for key in KEYS}}
