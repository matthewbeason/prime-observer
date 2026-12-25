"""Deterministic capacity, cost, coverage, and local anomaly lifecycle."""
from calendar import monthrange
from datetime import timedelta
from statistics import mean, median, pstdev
from .metrics import HOUR, DAY, iso, parse_time, hours, ratio, change, total, floor_hour
from .baselines import (day_start, interval, summarize, daily_rows, trends, reference,
                        window, weekday_kind, healthy_samples, distribution)

DEFAULT_POLICY = {'plan': 'paid', 'daily_neurons': 10000, 'base_usd': 5,
                  'overage_usd_per_1000': .011, 'budget_usd': 15, 'reset_hour_utc': 0,
                  'billing_day': 1}
DEFAULT_THRESHOLDS = {'allocation_pct': 80, 'budget_pct': 100, 'inference_increase_pct': 40,
                      'db_hit_drop_points': 15, 'neurons_per_scan_increase_pct': 30,
                      'guest_neuron_gap_points': 20, 'error_rate_pct': 5, 'latency_p95_ms': 1000}


def overage(neurons, policy):
    if neurons is None:
        return None
    if policy['plan'] == 'free':
        return 0
    return max(0, neurons - policy['daily_neurons']) * policy['overage_usd_per_1000'] / 1000


def billing_bounds(now, policy):
    month = day_start(now, policy).replace(day=1)
    billing_day = policy['billing_day']
    start = month.replace(day=min(billing_day, monthrange(month.year, month.month)[1]))
    if start > now:
        month = (month - DAY).replace(day=1)
        start = month.replace(day=min(billing_day, monthrange(month.year, month.month)[1]))
    next_month = (month.replace(day=28) + 4 * DAY).replace(day=1)
    end = next_month.replace(day=min(billing_day, monthrange(next_month.year, next_month.month)[1]))
    return start, end


def capacity(rows, end, now, policy):
    start = day_start(now, policy)
    observed = summarize(rows, start, max(start, end))
    neurons = observed.get('neurons')
    elapsed = max(0, (end - start) / HOUR)
    allocation = policy['daily_neurons']
    known = [b['neurons'] for b in interval(rows, start, max(start, end)) if 'neurons' in b]
    lower_bound = sum(known) if known else None
    remaining = max(0, allocation - neurons) if neurons is not None else (0 if lower_bound is not None and lower_bound >= allocation else None)
    velocity = ratio(neurons, elapsed) if elapsed >= 3 else None
    reset = start + DAY
    until_reset = max(0, (reset - now).total_seconds() / 3600)
    projection = velocity * 24 if velocity is not None else None
    exhaust = None
    confidence = 'insufficient' if velocity is None else 'limited'
    profile_days = []
    if velocity is not None:
        current_kind = weekday_kind(start)
        histories = daily_rows(rows, start-14*DAY, start, policy)
        complete = [d for d in histories if d['complete']]
        matched = [d for d in complete if weekday_kind(parse_time(d['start'])) == current_kind]
        profile_days = matched if len(matched)>=3 else complete
        if len(profile_days)<3:
            profile_days = []
        if len(profile_days)>=3:
            elapsed_hours = int(elapsed)
            vectors = [interval(rows, parse_time(d['start']), parse_time(d['end'])) for d in profile_days]
            weights = [median(bucket[hour]['neurons'] for bucket in vectors) for hour in range(24)]
            reference_elapsed = sum(weights[:elapsed_hours])
            scale = ratio(neurons, reference_elapsed)
            if scale is not None:
                projected_hours = [value*scale for value in weights[elapsed_hours:]]
                projection = neurons + sum(projected_hours)
                confidence = 'moderate' if .5 <= scale <= 2 and len(profile_days)>=5 else 'limited'
                if remaining is not None and remaining > 0:
                    balance = remaining
                    for i,value in enumerate(projected_hours):
                        if value > 0 and balance <= value:
                            exhaust = max(0,(end-now).total_seconds()/3600 + i + balance/value)
                            break
                        balance -= value
            else:
                profile_days = []
        if remaining is not None and remaining > 0 and not profile_days and velocity:
            exhaust = max(0,(end-now).total_seconds()/3600 + remaining/velocity)
    if remaining == 0:
        exhaust = 0
    if exhaust is not None and exhaust > until_reset:
        exhaust = None
    if remaining == 0:
        exhaustion_state = 'reached'
    elif exhaust is not None:
        exhaustion_state = 'projected'
    elif projection is not None:
        exhaustion_state = 'after_reset'
    else:
        exhaustion_state = 'insufficient'
    return {'neurons': neurons, 'allocation': allocation, 'remaining': remaining, 'day_start': iso(start),
            'exhaustion_state': exhaustion_state,
            'consumption_lower_bound': lower_bound, 'consumed_pct': ratio(neurons if neurons is not None else lower_bound if remaining == 0 else None, allocation, 100), 'velocity_per_hour': ratio(neurons, elapsed),
            'projected_daily_neurons': projection, 'exhaustion_hours': exhaust,
            'reset_at': iso(reset), 'reset_hours': until_reset,
            'confidence': confidence, 'forecast_method': 'Matched historical hourly demand shape scaled to observed elapsed hours' if len(profile_days)>=3 else 'Elapsed-hour linear fallback',
            'profile_days': len(profile_days),
            'coverage': observed['neuron_coverage'], 'observed_through': iso(end),
            'allocation_effect': 'service_limit' if policy['plan'] == 'free' else 'paid_overage'}


def demand_forecast(rows, end, now, policy, current, period_stop, healthy_reference=None, recovered=False, conditional=False):
    """Scenario estimates use observed demand, separate from the healthy reference."""
    boundary = day_start(now, policy)
    history = daily_rows(rows, boundary - 30 * DAY, boundary, policy)
    covered = [d for d in history if d['complete']]
    recent = [d for d in history[-7:] if d['complete']]
    healthy_pool = covered
    if healthy_reference and healthy_reference.get('frozen_at'):
        held_start = day_start(parse_time(healthy_reference['start']), policy)
        held_end = min(boundary, day_start(parse_time(healthy_reference['end']), policy))
        healthy_pool = [d for d in daily_rows(rows, held_start, held_end, policy) if d['complete']]
    healthy = healthy_samples(healthy_pool, healthy_reference)
    if not any(d.get('neurons_per_scan') is not None for d in healthy):
        stat = distribution([d['neurons'] for d in healthy])
        if stat['median'] is not None:
            healthy = [d for d in healthy if d['neurons'] <= stat['median'] + max(3*1.4826*stat['mad'], stat['median']*.2, 1)]
        else:
            healthy = []
    recent_values = [d['neurons'] for d in recent]
    center = median(recent_values) if recent_values else None
    variability = ratio(pstdev(recent_values), mean(recent_values)) if len(recent_values) > 1 else None
    prior = [d['neurons'] for d in history[-14:-7] if d['complete']]
    shift = change(center, median(prior)) if prior and center is not None else None
    horizon = max(0, (period_stop - boundary).days)
    seasonal = all(sum(weekday_kind(parse_time(d['start'])) == kind for d in recent) >= 2
                   for kind in ('weekday', 'weekend'))
    latest_demand = summarize(rows, end-DAY, end).get('neurons')
    current_shift = change(latest_demand, center)
    today_use = summarize(rows, boundary, max(boundary,end)).get('neurons')
    censored = policy['plan'] == 'free' and (any(d['neurons'] >= policy['daily_neurons'] for d in recent) or (today_use is not None and today_use >= policy['daily_neurons']))
    # Walk-forward one-day backtest using only days before the target; model conforms to trajectory forecast.
    errors = []
    for index, day in enumerate(history):
        training = [d for d in history[max(0, index-7):index] if d['complete']]
        if day['complete'] and len(training) >= 5:
            predicted = mean(overage(d['neurons'], policy) for d in seasonal_days(training, parse_time(day['start'])))
            errors.append(abs(predicted - overage(day['neurons'], policy)))
    evidence = {'recent_complete_days': len(recent), 'historical_complete_days': len(covered),
                'healthy_days': len(healthy), 'recent_coverage': len(recent)/7,
                'relative_variability': variability, 'recent_shift_pct': shift, 'current_shift_pct': current_shift, 'seasonal_support': seasonal,
                'horizon_days': horizon, 'backtest_days': len(errors),
                'backtest_daily_overage_mae_usd': mean(errors) if errors else None,
                'censored_demand': censored}
    trajectory_days = recent
    recovery_scale = None
    if recovered and healthy_reference and healthy_reference.get('verification_state') == 'verified' and len(healthy) >= 7:
        # Require two complete consecutive post-degradation days and complete current comparable evidence.
        suffix = []
        for day in reversed(history[-7:]):
            if not day['complete'] or day not in healthy_samples([day], healthy_reference) or day.get('neurons_per_scan') is None:
                break
            suffix.insert(0, day)
        current_window = summarize(rows, end-DAY, end)
        core = ('neurons_per_scan','database_hit_pct','inference_per_scan')
        if len(suffix) >= 2 and all(d.get(k) is not None for d in [*suffix,current_window] for k in core) and healthy_samples([current_window], healthy_reference):
            scales = [ratio(d['neurons'], expected_day(healthy, parse_time(d['start']), median)) for d in suffix]
            if all(v is not None for v in scales):
                trajectory_days = suffix
                recovery_scale = median(scales)
    evidence['trajectory_basis'] = 'verified_recovery' if recovery_scale is not None else 'recent_observed_demand'
    evidence['trajectory_days'] = len(trajectory_days)
    evidence['recovery_seasonal_scale'] = recovery_scale
    if current is None or end < boundary or len(recent) < 5:
        return [], 'insufficient', evidence
    confidence = 'high' if (len(covered) >= 24 and len(recent) == 7 and seasonal and
                            variability is not None and variability <= .25 and shift is not None and abs(shift) <= 20
                            and current_shift is not None and abs(current_shift)<=20 and horizon <= 7 and not censored) else 'moderate'
    if (variability is None or variability > .75 or shift is None or abs(shift) > 50 or current_shift is None or abs(current_shift)>50 or horizon > 14 or censored):
        confidence = 'limited'
    if recovery_scale is not None or conditional:
        confidence = 'limited'
    today = summarize(rows, boundary, end)
    observed = today.get('neurons') if end > boundary else 0
    if observed is None:
        return [], 'insufficient', evidence
    # Expected remaining demand for the partial current day is drawn from the same hours of prior days.
    elapsed = max(0, int((end - boundary) / HOUR))
    remaining_hours = 24 - elapsed
    last_three = [d['neurons'] for d in history[-3:] if d['complete']]
    recent_rate = latest_demand
    high = max([center, median(last_three) if len(last_three) >= 2 else center,
                recent_rate if recent_rate is not None else center,
                median(sorted(d['neurons'] for d in covered)[-3:]) if len(covered)>=3 else center])
    recent_other = [d['other_usage_usd'] for d in recent if 'other_usage_usd' in d]
    known_other = total(interval(rows, billing_bounds(now, policy)[0], end), 'other_usage_usd')
    other_rate = mean(recent_other) if known_other is not None and len(recent_other) == len(recent) else None
    scenarios = []
    for key, label, dataset, statistic in [
        ('healthy', 'Return to healthy baseline' if (healthy_reference or {}).get('verification_state')=='verified' else 'Return to reference (unverified)', healthy, median),
        ('trajectory', 'Current consumption trajectory', trajectory_days, mean),
        ('elevated', 'Sustained elevated consumption', recent, mean),
    ]:
        if key == 'healthy' and len(healthy) < 7:
            scenarios.append({'id': key, 'label': label, 'projected_usd': None, 'breach_date': None,
                              'points': [], 'reason': 'Insufficient covered healthy days'})
            continue
        cumulative = current
        points = [{'start': iso(end), 'value': cumulative}]
        breach = None
        for index in range(horizon):
            day = boundary + index * DAY
            seasonal_dataset = seasonal_days(dataset, day)
            scale = 1
            if key == 'trajectory' and recovery_scale is not None and sum(weekday_kind(parse_time(d['start'])) == weekday_kind(day) for d in dataset) < 2:
                seasonal_dataset = seasonal_days(healthy, day)
                scale = recovery_scale
            expected = statistic(d['neurons'] * scale for d in seasonal_dataset)
            if key == 'elevated':
                expected = max(expected, high)
            if index == 0:
                parts = []
                for sample in seasonal_dataset:
                    sample_start = parse_time(sample['start'])
                    part = total(interval(rows, sample_start + elapsed * HOUR, sample_start + DAY), 'neurons')
                    if part is not None:
                        parts.append((sample_start, part * scale))
                matches = [v for t, v in parts if weekday_kind(t) == weekday_kind(day)]
                candidates = matches if len(matches) >= 2 else [v for _, v in parts]
                if remaining_hours == 0:
                    candidates = [0]
                if key == 'elevated':
                    candidates = [max(v, expected * remaining_hours / 24) for v in candidates]
                # Apply the cost threshold for each expected daily sample first.
                charge = statistic(overage(observed + v, policy) - overage(observed, policy) for v in candidates) if candidates else overage(observed + expected * remaining_hours / 24, policy) - overage(observed, policy)
                fraction = remaining_hours / 24
            else:
                charge = statistic(overage(max(d['neurons'], high) if key == 'elevated' else d['neurons'] * scale, policy) for d in seasonal_dataset)
                fraction = 1
            cumulative += charge + (other_rate * fraction if other_rate is not None else 0)
            points.append({'start': iso(day + DAY), 'value': cumulative})
            if breach is None and cumulative >= policy['budget_usd'] and current < policy['budget_usd']:
                breach = iso(day)
        scenarios.append({'id': key, 'label': label, 'projected_usd': None if conditional else cumulative,
                          'breach_date': None if conditional else breach, 'points': [] if conditional else points, 'conditional_projected_usd': cumulative if conditional else None, 'daily_neurons': expected_day(dataset, boundary, statistic) if key != 'elevated' else high,
                          'reason': ('Observed floor plus modeled future charges; missing historical spend excluded' if conditional else 'Verified recovery cohort with seasonal adjustment' if key == 'trajectory' and recovery_scale is not None else 'Seasonal historical hours; conditional estimate'),
                          'includes_other_usage': other_rate is not None})
    return scenarios, confidence, evidence


def seasonal_days(samples, day):
    matching = [d for d in samples if weekday_kind(parse_time(d['start'])) == weekday_kind(day)]
    return matching if len(matching) >= 2 else samples


def expected_day(samples, day, statistic):
    return statistic(d['neurons'] for d in seasonal_days(samples, day))


def finance(rows, end, now, policy, healthy_reference=None, recovered=False):
    start, stop = billing_bounds(now, policy)
    end = min(end, stop, floor_hour(now))
    days = daily_rows(rows, start, end, policy) if end > start else []
    known = 0
    complete_through = True
    history = []
    breach = iso(start) if policy['base_usd'] >= policy['budget_usd'] else None
    cumulative = policy['base_usd']
    other = total(interval(rows, start, end), 'other_usage_usd')
    for day in days:
        day_begin = parse_time(day['start'])
        covered = interval(rows, day_begin, parse_time(day['end']))
        charge = overage(sum(row['neurons'] for row in covered if 'neurons' in row), policy)
        known += charge
        cost = overage(day.get('neurons'), policy)
        day_neurons = 0
        for stamp, row in zip(hours(day_begin, parse_time(day['end'])), covered):
            previous_charge = overage(day_neurons, policy)
            day_neurons += row.get('neurons', 0)
            cumulative += overage(day_neurons, policy) - previous_charge + row.get('other_usage_usd', 0)
            complete_through = complete_through and 'neurons' in row
            if breach is None and complete_through and cumulative >= policy['budget_usd']:
                breach = iso(stamp+HOUR)
        history.append({'start': day['start'], 'end': day['end'], 'partial': day['partial'],
                        'coverage': day['neuron_coverage'], 'daily_ai_cost_usd': cost,
                        'cumulative_cost_usd': cumulative if complete_through else None,
                        'lower_bound_usd': cumulative})
    buckets = interval(rows, start, end)
    has_period_usage = any('neurons' in row for row in buckets)
    coverage = 1.0 if end == start and rows else ratio(sum('neurons' in row for row in buckets), len(buckets))
    observed_other = sum(row.get('other_usage_usd', 0) for row in buckets)
    current = policy['base_usd'] + known + observed_other if coverage == 1 else None
    lower_bound = policy['base_usd'] + known + observed_other
    missing_hours = sum('neurons' not in row for row in buckets)
    scenarios, confidence, evidence = demand_forecast(rows, end, now, policy, current if current is not None else lower_bound if has_period_usage else None, stop, healthy_reference, recovered, current is None)
    if current is None:
        confidence = 'insufficient'
    trajectory = next((s for s in scenarios if s['id'] == 'trajectory'), {})
    forecast = trajectory.get('projected_usd')
    budget = policy['budget_usd']
    lower_bound = policy['base_usd'] + known + sum(row.get('other_usage_usd', 0) for row in buckets)
    return {'period_start': iso(start), 'period_end': iso(stop), 'observed_through': iso(end),
            'base_usd': policy['base_usd'], 'reported_usage_usd': total(buckets, 'reported_usage_usd'),
            'estimated_ai_overage_usd': known if coverage == 1 else None,
            'observed_ai_overage_lower_bound_usd': known if has_period_usage else None,
            'expenditure_lower_bound_usd': lower_bound, 'estimated_current_usd': current,
            'projected_usd': forecast, 'budget_usd': budget,
            'budget_exceeded': lower_bound > budget,
            'remaining_budget_usd': budget - current if current is not None else None,
            'budget_variance_usd': forecast - budget if forecast is not None else None,
            'coverage': coverage, 'missing_hours': missing_hours, 'observed_hours': len(buckets)-missing_hours,
            'estimation_method': 'Complete observed neuron coverage' if current is not None else 'Observed expenditure floor; missing hours are unbounded and not imputed. Conditional scenarios exclude unknown past charges.',
            'headline_scenario': 'trajectory' if forecast is not None else None, 'headline_basis': evidence['trajectory_basis'], 'complete_days': sum(d['complete'] for d in days),
            'forecast_days': evidence['recent_complete_days'], 'confidence': confidence,
            'includes_other_usage': other is not None, 'observed_other_usage_usd': observed_other if any('other_usage_usd' in row for row in buckets) else None, 'forecast_includes_other_usage': trajectory.get('includes_other_usage', False),
            'cost_per_scan_usd': ratio(current, total(buckets, 'successful_scans')),
            'scenarios': scenarios, 'forecast_evidence': evidence, 'historical_breach_date': breach,
            'history': history, 'forecast_limitations': 'Estimates use observed neurons and configured prices; unreported charges, censored demand and future changes may affect totals.'}


DEFAULT_RECOVERY = {'detection_observations': 2, 'recovery_observations': 3, 'recovery_ratio': .6, 'threshold_ratios': {}}
RECOVERY_RULES = {'allocation_near', 'budget_risk', 'inference_increase', 'database_hit_drop', 'neurons_per_scan_rise', 'guest_consumption', 'error_rate', 'latency'}


def recovery_factor(policy, rule):
    return policy.get('threshold_ratios', {}).get(rule, max(.9, policy['recovery_ratio']) if rule=='budget_risk' else policy['recovery_ratio'])


def signal(value, enter, recover, message, observed_end, *, reference_value=None, window_start=None,
           direction=1, reason=None, immediate=False, onset=None):
    valid = value is not None and enter is not None and recover is not None and reason is None
    return {'trigger': direction * value >= direction * enter if valid else None,
            'clear': direction * value <= direction * recover if valid else None,
            'value': value, 'entry_threshold': enter, 'recovery_threshold': recover,
            'baseline': reference_value, 'message': message, 'window_start': window_start,
            'window_end': iso(observed_end), 'suppression_reason': reason or (None if valid else 'Insufficient comparable observations'),
            'immediate': immediate, 'estimated_onset': onset}


def account_conditions(cap, cost, thresholds, fresh, end=None, recovery=None):
    end = end or parse_time(cap['observed_through'])
    recovery = recovery or DEFAULT_RECOVERY
    reason = None if fresh else 'Account usage source unavailable or stale'
    allocation = cap['consumed_pct']
    # An already incurred breach is actionable even when a later bucket is missing.
    spend = cost.get('estimated_current_usd')
    known = cost.get('expenditure_lower_bound_usd')
    threshold = cost['budget_usd'] * thresholds['budget_pct'] / 100
    projected = cost['projected_usd']
    risk = max(v for v in (spend, projected, known) if v is not None) if any(v is not None for v in (spend, projected, known)) else None
    # Incomplete coverage can prove exposure via a lower bound but cannot prove recovery.
    if risk is not None and risk < threshold and (spend is None or projected is None):
        risk = None
    exhausted = cap['exhaustion_state'] == 'reached'
    projected_exhaustion = None if cap['exhaustion_state'] == 'insufficient' else int(cap['exhaustion_state'] == 'projected')
    checks = {
        'allocation_near': signal(allocation, thresholds['allocation_pct'], thresholds['allocation_pct'] * recovery_factor(recovery, 'allocation_near'),
                                  'Included daily AI allowance under pressure', end, window_start=cap.get('day_start'),
                                  reason=reason, immediate=exhausted),
        'exhaustion_before_reset': signal(projected_exhaustion, 1, 0, 'Included allowance projected to run out before reset', end,
                                          window_start=cap.get('day_start'), reason=reason),
        'budget_risk': signal(risk, threshold, threshold * recovery_factor(recovery, 'budget_risk'), 'Estimated spending reaches the advisory operating budget', parse_time(cost['observed_through']),
                              window_start=cost['period_start'], reason=None if known is not None and known >= threshold else reason, immediate=bool(known is not None and known >= threshold)),
    }
    if cost.get('headline_basis') == 'verified_recovery' and projected is not None and projected < threshold and known is not None and known < threshold and fresh:
        checks['budget_risk'].update(clear=True, immediate_clear=True, clear_reason='Verified recovered consumption replaces the prior forecast regime')
    checks['budget_risk']['severity'] = 'action' if cost['budget_exceeded'] else 'watch'
    checks['allocation_near']['severity'] = 'action' if exhausted and cap['allocation_effect'] == 'service_limit' else 'watch'
    return checks


def operational_signal(current, baseline, key, threshold, message, end, factor, direction=1, points=False, reason=None):
    stat = baseline.get('metrics', {}).get(key, {})
    center = stat.get('median')
    value = current.get(key)
    if center is None:
        return signal(value, None, None, message, end, window_start=current['start'], reason=reason or 'Insufficient healthy baseline')
    # A MAD of zero keeps the configured practical threshold meaningful.
    practical = threshold if points else max(abs(center) * threshold / 100, .01)
    spread = max(practical, 3 * 1.4826 * stat['mad'])
    return signal(value, center + direction * spread, center + direction * practical * factor, message, end,
                  reference_value=center, direction=direction, window_start=current['start'], reason=reason)


def application_conditions(rows, end, thresholds, fresh, baseline=None, recovery=None):
    baseline = baseline or reference(rows, end, DEFAULT_POLICY)
    recovery = recovery or DEFAULT_RECOVERY
    current = window(rows, end - DAY, end, 'Rolling 24 hours')
    reason = None if fresh else 'Application telemetry unavailable or stale'
    checks = {
        'inference_increase': operational_signal(current, baseline, 'inference_per_scan', thresholds['inference_increase_pct'],
            'Inference attempts per successful scan above healthy baseline', end, recovery_factor(recovery,'inference_increase'), reason=reason),
        'database_hit_drop': operational_signal(current, baseline, 'database_hit_pct', thresholds['db_hit_drop_points'],
            'Database hit ratio below healthy baseline', end, recovery_factor(recovery,'database_hit_drop'), direction=-1, points=True, reason=reason),
        'neurons_per_scan_rise': operational_signal(current, baseline, 'neurons_per_scan', thresholds['neurons_per_scan_increase_pct'],
            'Neuron consumption per successful scan above healthy baseline', end, recovery_factor(recovery,'neurons_per_scan_rise'), reason=reason),
        'guest_consumption': signal(current.get('guest_neuron_pct') - current['guest_demand_pct'] if 'guest_neuron_pct' in current and 'guest_demand_pct' in current else None,
            thresholds['guest_neuron_gap_points'], thresholds['guest_neuron_gap_points'] * recovery_factor(recovery,'guest_consumption'),
            'Guest share of neurons exceeds guest share of scans', end, window_start=current['start'], reason=reason),
        'error_rate': signal(current.get('error_rate_pct'), thresholds['error_rate_pct'], thresholds['error_rate_pct'] * recovery_factor(recovery,'error_rate'),
            'Worker invocation error rate exceeds threshold', end, window_start=current['start'], reason=reason),
        'latency': signal(rows.get(iso(end-HOUR), {}).get('latency_p95_ms'), thresholds['latency_p95_ms'], thresholds['latency_p95_ms'] * recovery_factor(recovery,'latency'),
            'Hourly application P95 latency exceeds threshold', end, window_start=iso(end-HOUR), reason=reason),
    }
    hypotheses = []
    if checks['neurons_per_scan_rise']['trigger'] and checks['database_hit_drop']['trigger']:
        hypotheses.append('Elevated neurons per successful scan coincide with a lower database hit ratio. Repeated inference is a possible explanation; the association does not establish a cause.')
    # Overlapping rolling windows are not independent hours of abnormal activity.
    units = {'neurons_per_scan_rise': ('neurons_per_scan', thresholds['neurons_per_scan_increase_pct'], 1, False),
             'database_hit_drop': ('database_hit_pct', thresholds['db_hit_drop_points'], -1, True),
             'inference_increase': ('inference_per_scan', thresholds['inference_increase_pct'], 1, False),
             'guest_consumption': ('guest_gap', thresholds['guest_neuron_gap_points'], 1, True),
             'error_rate': ('error_rate_pct', thresholds['error_rate_pct'], 1, True)}
    for rule, (metric, threshold, direction, points) in units.items():
        item = checks[rule]
        item['severity'] = 'action'
        readings = []
        for stamp in hours(end-DAY, end):
            value = summarize(rows, stamp, stamp+HOUR)
            measured = value.get(metric)
            if metric == 'guest_gap':
                measured = value['guest_neuron_pct']-value['guest_demand_pct'] if 'guest_neuron_pct' in value and 'guest_demand_pct' in value else None
            if rule in ('guest_consumption','error_rate'):
                center = 0
            else:
                center = baseline.get('hourly_reference', {}).get(f'{weekday_kind(day_start(stamp, {'reset_hour_utc': baseline.get('reset_hour_utc', 0)}))}:{stamp.hour}', {}).get(metric)
            if center is None or measured is None:
                readings.append((stamp, None, None))
                continue
            margin = threshold if points else max(abs(center)*threshold/100,.01)
            readings.append((stamp, direction*(measured-center)>=margin, direction*(measured-center)<=margin*recovery_factor(recovery,rule)))
        abnormal = [stamp for stamp, hit, _ in readings if hit is True]
        tail = readings[-6:]
        item['activity'] = {'window_start': iso(end-DAY), 'window_end': iso(end),
                            'abnormal_hours': len(abnormal), 'covered_hours': sum(hit is not None for _,hit,_ in readings),
                            'recent_abnormal_hours': sum(hit is True for _,hit,_ in tail),
                            'recent_clear_hours': sum(clear is True for _,_,clear in tail)}
        if item['trigger'] is not None and all(hit is not None for _,hit,_ in tail):
            item['trigger'] = item['trigger'] and len(abnormal) >= 3 and item['activity']['recent_abnormal_hours'] >= 1
            item['clear'] = item['activity']['recent_clear_hours'] == 6
            if item['trigger'] and abnormal:
                item['estimated_onset'] = iso(abnormal[0])
        elif item['trigger'] is not None:
            item.update(trigger=None, clear=None, suppression_reason='Insufficient covered hourly activity evidence')
    checks['latency']['severity'] = 'action'
    return checks, hypotheses


def reconcile_alerts(previous, conditions, now, recovery=None):
    policy = recovery or DEFAULT_RECOVERY
    result = {}
    at = iso(now)
    for key, evidence in conditions.items():
        old = previous.get(key, {})
        if isinstance(evidence, tuple):
            met, message = evidence
            evidence = {'trigger': met, 'clear': None if met is None else not met, 'message': message,
                        'window_end': at, 'suppression_reason': 'Unavailable evidence' if met is None else None}
        trigger, clear = evidence['trigger'], evidence['clear']
        observed = evidence['window_end']
        distinct = old.get('last_evaluated_window') != observed
        unresolved = old.get('status') in ('active', 'suppressed')
        record = {**old, 'message': evidence['message'], 'evidence': evidence,
                  'last_evaluated_window': observed, 'suppression_reason': evidence.get('suppression_reason')}
        if trigger is None:
            if unresolved or old.get('status') == 'pending':
                record.update(status='suppressed' if unresolved else 'pending', clear_count=0, breach_count=0, clear_since=None, recovery_verification_hours=0)
            else:
                if old.get('status') == 'recovered':
                    result[key] = old
                continue
        elif trigger:
            count = old.get('breach_count', 0) + int(distinct)
            record.update(breach_count=count, clear_count=0, last_observed=observed, clear_since=None, recovery_verification_hours=0)
            if unresolved or evidence.get('immediate') or count >= policy['detection_observations']:
                record.update(status='active', confirmed_severity=evidence.get('severity') or old.get('confirmed_severity'), last_confirmed_evidence=evidence, first_seen=old.get('first_seen', at) if unresolved else at,
                              last_seen=at, estimated_onset=(old.get('estimated_onset') or evidence.get('estimated_onset')) if unresolved else evidence.get('estimated_onset'),
                              recovered_at=None)
            else:
                record.update(status='pending', first_candidate=old.get('first_candidate', at) if old.get('status') == 'pending' else at)
        elif unresolved:
            count = old.get('clear_count', 0) + int(distinct) if clear else 0
            record.update(status='active', clear_count=count, breach_count=0, last_observed=observed,
                          clear_since=(old.get('clear_since') or observed) if clear else None)
            record['recovery_verification_hours'] = max(0, (parse_time(observed)-parse_time(record['clear_since']))/HOUR) if record['clear_since'] else 0
            if count >= policy['recovery_observations'] or evidence.get('immediate_clear'):
                record.update(status='recovered', recovered_at=at, changed_at=at)
        elif old.get('status') == 'recovered':
            result[key] = old
            continue
        else:
            continue
        if record.get('first_seen'):
            finish = parse_time(record.get('recovered_at') or at)
            record['duration_hours'] = max(0, (finish - parse_time(record['first_seen'])) / HOUR)
        result[key] = record
    return result


def attribute_costs(applications, account_rows, end, now, policy):
    """Attribute known fractions of complete account-day AI overage; retain residual.

    Unknown app buckets are excluded from that hour's numerator, never filled as
    zero measurements. Conflicting known contributions invalidate only that hour.
    """
    start, stop = billing_bounds(now, policy)
    end = min(end, stop, floor_hour(now))
    totals = [{'attributed_ai_overage_usd': 0.0, 'matched_hours': 0, 'matched_neurons': 0,
               'matched_scans': 0, 'scan_hours': 0} for _ in applications]
    known_cost = 0.0
    observed_neurons = 0
    for day in daily_rows(account_rows, start, end, policy):
        if 'neurons' not in day:
            continue
        charge = overage(day['neurons'], policy)
        known_cost += charge
        observed_neurons += day['neurons']
        for stamp in hours(parse_time(day['start']), parse_time(day['end'])):
            key = iso(stamp)
            account_n = account_rows[key]['neurons']
            app_buckets = [app.get(key, {}) for app in applications]
            if sum(b['neurons'] for b in app_buckets if 'neurons' in b) > account_n + 1e-8:
                continue
            for bucket, result in zip(app_buckets, totals):
                n = bucket.get('neurons')
                if n is None:
                    continue
                result['matched_hours'] += 1
                result['matched_neurons'] += n
                result['attributed_ai_overage_usd'] += charge * n / day['neurons'] if day['neurons'] else 0
                if 'successful_scans' in bucket:
                    result['matched_scans'] += bucket['successful_scans']
                    result['scan_hours'] += 1
    elapsed = max(0, (end-start)/HOUR)
    for result in totals:
        result['coverage'] = ratio(result['matched_hours'], elapsed)
        result['ai_cost_per_scan_usd'] = ratio(result['attributed_ai_overage_usd'], result['matched_scans']) if result['scan_hours'] == result['matched_hours'] else None
        if not result['matched_hours']:
            result['attributed_ai_overage_usd'] = None
        result['uncertainty'] = 'Partial measured allocation; missing or conflicting hours remain unattributed' if result['coverage'] != 1 else 'Covered AI attribution; subscription and other charges remain shared'
    attributed = sum(r['attributed_ai_overage_usd'] or 0 for r in totals)
    return totals, {'attributed_ai_overage_usd': attributed if any(r['matched_hours'] for r in totals) else None,
                    'unattributed_ai_overage_usd': max(0, known_cost-attributed),
                    'coverage': min(1, sum(r['matched_neurons'] for r in totals)/observed_neurons) if observed_neurons else None,
                    'complete_day_ai_overage_usd': known_cost,
                    'method': 'Daily account AI overage × known hourly app neurons / covered account day neurons; shared subscription and other charges stay account scoped'}


def application_cost(app_rows, account_rows, end, now, policy):
    return attribute_costs([app_rows], account_rows, end, now, policy)[0][0]
