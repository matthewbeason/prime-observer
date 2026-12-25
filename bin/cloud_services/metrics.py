"""Normalized hourly interval metrics. Missing values are never zero-filled."""
from datetime import datetime, timedelta, timezone
import math
import re

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
UTC = timezone.utc
COUNTERS = {
    'requests', 'errors', 'successes', 'cpu_time_ms', 'rate_limited_requests',
    'neurons', 'inference_requests', 'inference_errors', 'input_tokens', 'output_tokens',
    'scans', 'successful_scans', 'failed_scans', 'guest_scans', 'authenticated_scans',
    'database_lookups', 'database_hits', 'database_misses', 'external_api_lookups',
    'ai_fallbacks', 'duplicates', 'cards_processed_by_ai', 'application_rate_limits',
    'guest_neurons', 'authenticated_neurons', 'other_usage_usd', 'reported_usage_usd',
}
GAUGES = {'latency_p50_ms', 'latency_p95_ms', 'latency_p99_ms', 'availability_pct',
          'cpu_p50_ms', 'cpu_p99_ms'}
PROVIDER_METRICS = {'requests', 'errors', 'cpu_time_ms', 'cpu_p50_ms', 'cpu_p99_ms'}
HOOK_METRICS = (COUNTERS | GAUGES | {'neurons_by_model'}) - PROVIDER_METRICS - {'successes'}


def iso(t):
    return t.astimezone(UTC).isoformat(timespec='seconds').replace('+00:00', 'Z')


def parse_time(value):
    if not isinstance(value, str) or not value.endswith('Z'):
        raise ValueError('UTC timestamp required')
    return datetime.fromisoformat(value[:-1] + '+00:00')


def floor_hour(t):
    return t.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def midnight(t):
    return floor_hour(t).replace(hour=0)


def hours(start, end):
    while start < end:
        yield start
        start += HOUR


def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0 or value > 10**15:
        raise ValueError('Invalid metric value')
    return value


def normalize(values, allowed):
    if not isinstance(values, dict) or set(values) - allowed:
        raise ValueError('Unknown metric')
    result = {}
    for key, value in values.items():
        if value is None:
            continue
        if key == 'neurons_by_model':
            if not isinstance(value, dict) or len(value) > 100:
                raise ValueError('Invalid model breakdown')
            if any(not re.fullmatch(r'[@a-zA-Z0-9_./:-]{1,120}', name) for name in value):
                raise ValueError('Invalid model identifier')
            result[key] = {name: number(count) for name, count in value.items()}
        else:
            result[key] = number(value)
            if allowed == HOOK_METRICS and key in COUNTERS - {'neurons', 'guest_neurons', 'authenticated_neurons', 'other_usage_usd', 'reported_usage_usd'} and value % 1:
                raise ValueError('Application count must be integral')
    for total, parts in [('requests', ('errors', 'successes')), ('scans', ('successful_scans', 'failed_scans')),
                         ('scans', ('guest_scans', 'authenticated_scans')),
                         ('database_lookups', ('database_hits', 'database_misses')),
                         ('neurons', ('guest_neurons', 'authenticated_neurons')),
                         ('inference_requests', ('inference_errors',))]:
        if total in result and sum(result.get(part, 0) for part in parts) > result[total]:
            raise ValueError('Metric subset exceeds total')
    if 'neurons_by_model' in result and 'neurons' in result and sum(result['neurons_by_model'].values()) > result['neurons'] + 1e-9:
        raise ValueError('Model breakdown exceeds total')
    if result.get('availability_pct', 0) > 100:
        raise ValueError('Invalid availability')
    return result


def ratio(a, b, scale=1):
    return a / b * scale if a is not None and b is not None and b > 0 else None


def change(current, previous):
    value = ratio(current, previous, 100)
    return value - 100 if value is not None else None


def total(rows, key):
    values = [row.get(key) for row in rows]
    return sum(values) if values and all(v is not None for v in values) else None


def derived(metrics):
    m = metrics.get
    return {
        'error_rate_pct': ratio(m('errors'), m('requests'), 100),
        'database_hit_pct': ratio(m('database_hits'), m('database_lookups'), 100),
        'ai_invocation_pct': ratio(m('ai_fallbacks'), m('scans'), 100),
        'inference_per_scan': ratio(m('inference_requests'), m('successful_scans')),
        'scan_failure_pct': ratio(m('failed_scans'), m('scans'), 100),
        'inference_failure_pct': ratio(m('inference_errors'), m('inference_requests'), 100),
        'duplicate_scan_pct': ratio(m('duplicates'), m('scans'), 100),
        'application_rate_limit_pct': ratio(m('application_rate_limits'), m('scans'), 100),
        'neurons_per_inference': ratio(m('neurons'), m('inference_requests')),
        'guest_neurons_per_attempt': ratio(m('guest_neurons'), m('guest_scans')),
        'authenticated_neurons_per_attempt': ratio(m('authenticated_neurons'), m('authenticated_scans')),
        'authenticated_demand_pct': ratio(m('authenticated_scans'), m('scans'), 100),
        'authenticated_neuron_pct': ratio(m('authenticated_neurons'), m('neurons'), 100),
        'neurons_per_scan': ratio(m('neurons'), m('successful_scans')),
        'cards_per_inference': ratio(m('cards_processed_by_ai'), m('inference_requests')),
        'guest_demand_pct': ratio(m('guest_scans'), m('scans'), 100),
        'guest_neuron_pct': ratio(m('guest_neurons'), m('neurons'), 100),
    }


def aggregate(rows):
    values = {k: total(rows, k) for k in COUNTERS}
    # Percentiles cannot be averaged into longer-window percentiles.
    if len(rows) == 1:
        values.update({k: rows[0].get(k) for k in GAUGES})
    if rows and all('neurons_by_model' in row for row in rows):
        models = {name for row in rows for name in row['neurons_by_model']}
        values['neurons_by_model'] = {name: sum(row['neurons_by_model'].get(name, 0) for row in rows) for name in sorted(models)}
    values.update(derived(values))
    return {k: v for k, v in values.items() if v is not None}
