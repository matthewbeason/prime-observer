"""Read-only provider adapters; transport and hook validation share bounded IO."""
import json
import random
from functools import lru_cache
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
from .metrics import (DAY, HOOK_METRICS, PROVIDER_METRICS, normalize,
                      parse_time, iso, floor_hour, hours, number, aggregate, midnight)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request_json(url, token, body=None):
    address = urlsplit(url)
    if address.scheme != 'https' or not address.hostname or address.username or address.password or address.fragment:
        raise ValueError('HTTPS endpoint required')
    request = Request(url, data=json.dumps(body).encode() if body is not None else None,
                      headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/json',
                               'Content-Type': 'application/json', 'User-Agent': 'PrimeObserver/0.10.0'})
    with build_opener(NoRedirect()).open(request, timeout=15) as response:
        payload = response.read(4_000_001)
    if len(payload) > 4_000_000:
        raise ValueError('Response exceeds limit')
    return json.loads(payload)


# Cloudflare's documented Workers invocation dataset. No inference execution,
# log content, billing writes, or inferred HTTP status from invocation results.
WORKERS_QUERY = '''query Workers($account: string!, $worker: string!, $start: Time!, $end: Time!) {
  viewer { accounts(filter: {accountTag: $account}) {
    workersInvocationsAdaptive(limit: 1000, filter: {
      scriptName: $worker, datetime_geq: $start, datetime_lt: $end, isPreview: 0
    }) {
      dimensions { datetimeHour }
      sum { requests errors cpuTimeUs }
      quantiles { cpuTimeP50 cpuTimeP99 }
    }
  } }
}'''


class Cloudflare:
    def collect(self, account, app, token, start, end):
        body = {'query': WORKERS_QUERY, 'variables': {
            'account': account['account_id'], 'worker': app['worker_name'],
            'start': iso(start), 'end': iso(end)}}
        payload = request_json('https://api.cloudflare.com/client/v4/graphql', token, body)
        return normalize_workers(payload, start, end)


def normalize_workers(payload, start, end):
    if payload.get('errors'):
        raise ValueError('Provider rejected query')
    accounts = payload['data']['viewer']['accounts']
    if len(accounts) != 1:
        raise ValueError('Account unavailable')
    items = accounts[0]['workersInvocationsAdaptive']
    if len(items) >= 1000:
        raise ValueError('Provider result truncated')
    rows = {}
    for item in items:
        stamp = parse_time(item['dimensions']['datetimeHour'])
        if stamp != floor_hour(stamp) or not start <= stamp < end or iso(stamp) in rows:
            raise ValueError('Invalid provider bucket')
        sums, quantiles = item['sum'], item.get('quantiles') or {}
        values = {'requests': number(sums['requests']), 'errors': number(sums['errors'])}
        for source, target, data in [('cpuTimeUs', 'cpu_time_ms', sums),
                                     ('cpuTimeP50', 'cpu_p50_ms', quantiles),
                                     ('cpuTimeP99', 'cpu_p99_ms', quantiles)]:
            if data.get(source) is not None:
                values[target] = number(data[source]) / 1000
        rows[iso(stamp)] = normalize(values, PROVIDER_METRICS)
    return rows


def normalize_hook(payload, scope, start, end):
    if (not isinstance(payload, dict) or set(payload) != {'schema_version', 'scope', 'interval_seconds', 'buckets'}
            or type(payload['schema_version']) is not int or payload['schema_version'] != 1 or payload['scope'] != scope or payload['interval_seconds'] != 3600):
        raise ValueError('Invalid telemetry envelope')
    rows = {}
    if not isinstance(payload['buckets'], list) or len(payload['buckets']) > 2160:
        raise ValueError('Invalid bucket count')
    for item in payload['buckets']:
        if set(item) != {'start', 'metrics'}:
            raise ValueError('Invalid telemetry bucket')
        stamp = parse_time(item['start'])
        key = iso(stamp)
        if stamp != floor_hour(stamp) or not start <= stamp < end or key in rows:
            raise ValueError('Invalid or duplicate telemetry timestamp')
        rows[key] = normalize(item['metrics'], HOOK_METRICS)
    return rows


def collect_hook(config, scope, token, start, end):
    url = config['telemetry_url']
    if urlsplit(url).query:
        raise ValueError('Telemetry URL must not contain a query')
    query = urlencode({'start': iso(start), 'end': iso(end)})
    return normalize_hook(request_json(url + '?' + query, token), scope, start, end)


SYNTHETIC_SCENARIOS = ('degraded', 'healthy', 'growth', 'spike', 'free', 'shared', 'missing', 'insufficient', 'recovered', 'oscillation')


class Fixture:
    """Deterministic per-hour synthetic histories, isolated from configured sources."""
    def __init__(self, end, scenario='degraded'):
        self.end = end
        self.scenario = scenario

    @lru_cache(maxsize=120_000)
    def raw_metrics(self, stamp, app_id='card-vault-pro'):
        age = (self.end.date() - stamp.date()).days
        rng = random.Random(iso(stamp) + app_id)
        weekend = 1.55 if stamp.weekday() >= 5 else 1
        scenario = self.scenario
        recent = stamp >= self.end - 5 * DAY
        degradation = recent and scenario in ('degraded', 'free', 'shared', 'missing')
        if scenario == 'recovered':
            degradation = self.end - 7 * DAY <= stamp < self.end - 3 * DAY
        if scenario == 'oscillation':
            degradation = recent and stamp.hour % 4 < 2
        spike = 2.2 if scenario in ('degraded', 'shared', 'missing') and age in (4, 5, 12) else 1
        if scenario == 'growth' and recent:
            spike = 2.5
        if scenario == 'spike' and self.end - DAY <= stamp < self.end:
            spike = 3
        scale = (.35 if app_id != 'card-vault-pro' else 1) * (.7 if scenario == 'healthy' else 1)
        scans = max(1, int((60 if 8 <= stamp.hour <= 23 else 18) * weekend * spike * scale * rng.uniform(.85, 1.15)))
        hits = int(scans * (.42 if degradation else .79))
        guest = int(scans * (.65 if degradation else .35))
        inferences = scans - hits
        neurons = inferences * (260 if degradation else 32)
        failed = min(scans, max(1, scans // (8 if degradation and age == 3 else 50)))
        guest_neurons = int(neurons * min(.99, guest / scans * (1.55 if degradation else 1)))
        return {'scans': scans, 'successful_scans': scans - failed, 'failed_scans': failed,
                'guest_scans': guest, 'authenticated_scans': scans - guest,
                'database_lookups': scans, 'database_hits': hits, 'database_misses': inferences,
                'ai_fallbacks': inferences, 'inference_requests': inferences,
                'inference_errors': min(failed, inferences), 'neurons': neurons,
                'neurons_by_model': {'fixture/vision': neurons}, 'guest_neurons': guest_neurons,
                'authenticated_neurons': neurons - guest_neurons,
                'input_tokens': inferences * 400, 'output_tokens': inferences * 100,
                'external_api_lookups': inferences, 'duplicates': scans // 20,
                'cards_processed_by_ai': inferences, 'application_rate_limits': failed if degradation and age == 3 else 0,
                'latency_p50_ms': 150, 'latency_p95_ms': 1400 if degradation and age == 3 else 420,
                'latency_p99_ms': 2000 if degradation and age == 3 else 700, 'availability_pct': 85 if degradation and age == 3 else 100,
                'rate_limited_requests': failed if degradation and age == 3 else 0}

    def metrics(self, stamp, app_id='card-vault-pro'):
        m = self.raw_metrics(stamp, app_id).copy()
        if self.scenario != 'free':
            return m
        # Free-tier fixture has observed attempts even after service capacity is exhausted.
        consumed = sum(self.raw_metrics(t, app_id)['neurons'] for t in hours(midnight(stamp), stamp))
        allowed = min(m['neurons'], max(0, 10000 - consumed))
        if allowed == m['neurons']:
            return m
        served_fraction = allowed / m['neurons'] if m['neurons'] else 0
        served = int(m['successful_scans'] * served_fraction)
        rejected = m['scans'] - served
        for key in ('database_lookups', 'database_hits', 'database_misses', 'inference_requests', 'inference_errors', 'ai_fallbacks',
                    'input_tokens', 'output_tokens', 'external_api_lookups', 'cards_processed_by_ai'):
            m[key] = int(m[key] * served_fraction)
        m.update(neurons=allowed, neurons_by_model={'fixture/vision': allowed}, successful_scans=served,
                 failed_scans=rejected, rate_limited_requests=rejected, application_rate_limits=rejected,
                 guest_neurons=int(allowed * m['guest_scans']/m['scans']), authenticated_neurons=allowed-int(allowed*m['guest_scans']/m['scans']))
        return m

    def collect(self, account, app, token, start, end):
        rows = {}
        for stamp in hours(start, end):
            age = (self.end.date() - stamp.date()).days
            if self.scenario in ('degraded', 'shared', 'missing') and age == 8 and 8 <= stamp.hour < 17:
                continue
            if self.scenario == 'insufficient' and stamp < self.end - 2 * DAY:
                continue
            m = self.metrics(stamp, app['id'])
            count = m['scans'] * 4
            rows[iso(stamp)] = {'requests': count, 'errors': m['failed_scans'],
                                'cpu_time_ms': count * 4, 'cpu_p50_ms': 3, 'cpu_p99_ms': 22}
        return rows

    def account_hook(self, start, end, account=None):
        ids = [app['id'] for app in account['applications']] if account else ['card-vault-pro']
        return {iso(t): {**aggregate([self.metrics(t, app_id) for app_id in ids]), 'other_usage_usd': 0}
                for t in hours(start, end) if self.scenario != 'insufficient' or t >= self.end - 2 * DAY}

    def hook(self, start, end, app=None):
        app_id = app['id'] if app else 'card-vault-pro'
        return {iso(t): self.metrics(t, app_id) for t in hours(start, end)
                if not (self.scenario in ('degraded', 'shared', 'missing') and (self.end.date() - t.date()).days == 7 and 4 <= t.hour < 14)
                and not (self.scenario == 'missing' and t >= self.end - 4 * (DAY/24))
                and not (self.scenario == 'shared' and app_id != 'card-vault-pro' and (self.end.date()-t.date()).days == 3 and t.hour == 12)
                and not (self.scenario == 'insufficient' and t < self.end - 2 * DAY)}


PROVIDERS = {'cloudflare': Cloudflare}
