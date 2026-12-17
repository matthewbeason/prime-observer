#!/usr/bin/env python3
"""Automatic current-event investigation model for Prime Observer."""

from pathlib import Path
import datetime as dt
import hashlib
import json
import os
import tempfile

from completed_history import (
    build_completed_history_projection,
    canonical_completed_event_id,
    load_snapshot as load_completed_snapshot,
    parse_timestamp as parse_completed_timestamp,
)
from health_model import (
    HEAT_BIN_MINUTES,
    RECOVERY_HEALTHY_PERSISTENCE,
    RECOVERY_STABLE_WINDOW_MINUTES,
    TURBULENCE_MIN_RAW_BAD,
    WAN_BAD,
    WAN_BAD_PERSISTENCE,
    bucket_start,
    is_turbulence_bucket,
)
from health_dimensions import semantic_health_dimensions
from semantic_health import SEMANTIC_MODEL_VERSION
from target_metadata import target_metadata


BASE = Path(__file__).resolve().parents[1]
VIZ_DIR = BASE / "viz"
INVESTIGATION_OUT = VIZ_DIR / "investigation.json"
INTERNET_CONDITIONS = VIZ_DIR / "internet_conditions.json"
INVESTIGATIONS_DIR = VIZ_DIR / "investigations"
INVESTIGATION_CATALOG_OUT = VIZ_DIR / "investigation_catalog.json"
INVESTIGATION_GENERATOR = {
    "name": "bin/investigation_model.py",
    "format_version": "investigation-history.v1",
}


def parse_ts(value):
    if isinstance(value, dt.datetime):
        parsed = value
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    raw = (value or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def iso(value):
    return value.isoformat() if value is not None else None


def rounded(value, digits=1):
    if value is None:
        return None
    return round(value, digits)


def source_path(path):
    try:
        return str(path.relative_to(BASE))
    except ValueError:
        return str(path)


def midpoint(start, end):
    if start is None or end is None:
        return None
    return start + ((end - start) / 2)


def internet_conditions_context(event_midpoint_utc):
    path = VIZ_DIR / "internet_conditions.json"
    if not path.exists():
        return None

    source_file = source_path(path)
    note = "Internet Conditions is a current snapshot copied for reference; it is not historical proof or attribution and is not historically aligned. Provider event times require Python-owned historical alignment."
    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {
            "available": False,
            "source_file": source_file,
            "reason": "Internet Conditions artifact was unreadable",
            "note": note,
        }

    if not isinstance(payload, dict):
        return {
            "available": False,
            "source_file": source_file,
            "reason": "Internet Conditions artifact was invalid",
            "note": note,
        }

    def copy_item(item):
        copied = {
            "signal": item.get("signal"),
            "region": item.get("region"),
            "started": item.get("started"),
            "ended": item.get("ended"),
            "description": item.get("description"),
            "reference": item.get("reference"),
        }
        for key in (
            "provider_event_id",
            "entity_type",
            "event_status",
            "uuid",
            "event_id",
            "finished",
            "leak_asn",
            "countries",
            "peer_count",
            "prefix_count",
            "origin_count",
            "leak_count",
            "detected_at",
        ):
            if key in item:
                copied[key] = item.get(key)
        return copied

    def copy_signal_result(value):
        result_items = value.get("items") if isinstance(value.get("items"), list) else []
        query = value.get("query") if isinstance(value.get("query"), dict) else {}
        return {
            "key": value.get("key"),
            "label": value.get("label"),
            "available": bool(value.get("available")),
            "status": value.get("status"),
            "item_count": value.get("item_count"),
            "summary": value.get("summary"),
            "latest_signal_at": value.get("latest_signal_at"),
            "query": {str(key): query.get(key) for key in query.keys()},
            "items": [copy_item(item) for item in result_items[:3] if isinstance(item, dict)],
        }

    generated_at = parse_ts(payload.get("generated_at"))
    scope = payload.get("scope") if isinstance(payload.get("scope"), dict) else {}
    signals_checked = payload.get("signals_checked") if isinstance(payload.get("signals_checked"), list) else []
    items = payload.get("items") if isinstance(payload.get("items"), list) else []
    signal_results = payload.get("signal_results") if isinstance(payload.get("signal_results"), dict) else {}
    degradation = payload.get("degradation") if isinstance(payload.get("degradation"), dict) else {}
    limitations = payload.get("limitations") if isinstance(payload.get("limitations"), list) else []
    status = payload.get("status")

    return {
        "available": status not in {"unavailable", None},
        "source_file": source_file,
        "provider": payload.get("provider"),
        "generated_at": payload.get("generated_at"),
        "temporal_scope": "current_snapshot_only",
        "historically_aligned": False,
        "status": status,
        "summary": payload.get("summary"),
        "query_mode": payload.get("query_mode"),
        "query_target_label": payload.get("query_target_label"),
        "query_target_id": payload.get("query_target_id"),
        "provider_display_name": payload.get("provider_display_name"),
        "fallback_used": bool(payload.get("fallback_used")),
        "model_version": payload.get("model_version"),
        "checked_window": payload.get("checked_window") if isinstance(payload.get("checked_window"), dict) else {},
        "degradation": {
            "partial": bool(degradation.get("partial")),
            "unavailable_signals": [str(item) for item in degradation.get("unavailable_signals", [])[:8]] if isinstance(degradation.get("unavailable_signals"), list) else [],
        },
        "limitations": [str(item) for item in limitations[:5]],
        "signal_results": {
            str(key): copy_signal_result(value)
            for key, value in signal_results.items()
            if isinstance(value, dict)
        },
        "scope": {
            "country": scope.get("country"),
            "region": scope.get("region"),
            "label": scope.get("label"),
        },
        "signals_checked": [str(item) for item in signals_checked[:5]],
        "items": [copy_item(item) for item in items[:3] if isinstance(item, dict)],
        "minutes_from_event_midpoint": (
            rounded(abs((generated_at - event_midpoint_utc).total_seconds()) / 60.0)
            if generated_at is not None and event_midpoint_utc is not None
            else None
        ),
        "note": note,
    }


def safe_float(value, default=0.0):
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def event_id(target_class, first_anomalous_at):
    stamp = first_anomalous_at.isoformat().replace("+00:00", "Z") if first_anomalous_at else "unknown"
    safe = "".join(ch if ch.isalnum() else "-" for ch in f"{target_class}-{stamp}")
    return f"event-{safe.strip('-').lower()}"


def target_label(target_class):
    return {
        "internet_probe": "Internet probes",
        "resolver_probe": "Resolver probes",
        "gateway_probe": "Gateway",
    }.get(target_class or "", str(target_class or "Unknown").replace("_", " ").title())


def normalize_rows(rows):
    samples = []
    for row in rows:
        t = parse_ts(row.get("ts"))
        if t is None:
            continue
        host = (row.get("host") or "").strip()
        target_class = (row.get("target_class") or row.get("targetClass") or "").strip()
        if target_class not in {"gateway_probe", "internet_probe", "resolver_probe"}:
            continue
        sample = {
            "t": t,
            "host": host,
            "phase": ((row.get("phase_label") or row.get("phase") or "FIBER").strip().upper()),
            "target_class": target_class,
            "target_label": (row.get("target_label") or row.get("targetLabel") or host).strip(),
            "kind": "lan" if target_class == "gateway_probe" else "wan",
            "p95": safe_float(row.get("p95_ms") if "p95_ms" in row else row.get("p95")),
            "jitter": safe_float(row.get("jitter_ms") if "jitter_ms" in row else row.get("jitter")),
            "loss": safe_float(row.get("loss_pct") if "loss_pct" in row else row.get("loss")),
            "max_ms": safe_float(row.get("max_ms"), None),
            "absolute_threshold_excursion": False,
            "operator_bad": bool(row.get("operator_bad") or row.get("operatorBad") or row.get("raw_bad") or row.get("rawBad")),
            "raw_bad": bool(row.get("raw_bad") or row.get("rawBad")),
            "sustained_bad": bool(row.get("is_bad") or row.get("isBad") or row.get("sustained_bad")),
        }
        if sample["kind"] == "wan":
            sample["absolute_threshold_excursion"] = bool(
                row.get("absolute_threshold_excursion")
                or row.get("absoluteThresholdExcursion")
                or (sample["p95"] or 0.0) > WAN_BAD["p95"]
                or (sample["jitter"] or 0.0) > WAN_BAD["jitter"]
                or (sample["loss"] or 0.0) > WAN_BAD["loss"]
            )
        samples.append(sample)
    return sorted(samples, key=lambda item: (item["t"], item["host"]))


def merge_marked_wan(rows, wan_series_marked):
    samples = normalize_rows(rows)
    marked = {
        (item.get("t"), item.get("host"), item.get("target_class")): item
        for item in wan_series_marked or []
    }
    for sample in samples:
        if sample["kind"] != "wan":
            continue
        match = marked.get((sample["t"], sample["host"], sample["target_class"]))
        if match:
            sample["absolute_threshold_excursion"] = bool(match.get("absolute_threshold_excursion"))
            sample["operator_bad"] = bool(match.get("operator_bad", match.get("raw_bad")))
            sample["raw_bad"] = sample["operator_bad"]
            sample["sustained_bad"] = bool(match.get("is_bad"))
            sample["learned_normal_state"] = match.get("learned_normal_state")
            sample["guardrail_breaches"] = list(match.get("semantic_guardrail_breaches") or [])
            if "incident_eligible" in match:
                sample["incident_eligible"] = bool(match.get("incident_eligible"))
    return samples


def adaptive_member_index(health_dimensions):
    if not isinstance(health_dimensions, dict):
        return {}
    members = ((health_dimensions.get("adaptive_baseline") or {}).get("resolver_members") or [])
    indexed = {}
    for member in members:
        if not isinstance(member, dict):
            continue
        keys = {
            str(member.get("member_id") or "").strip(),
            str(member.get("endpoint") or "").strip(),
        }
        for key in keys:
            if key:
                indexed[key] = member
    return indexed


def adaptive_for_sample(sample, adaptive_index):
    if sample.get("target_class") != "resolver_probe":
        return None
    meta = target_metadata(sample.get("host"))
    for key in (meta.get("member_id"), meta.get("endpoint"), sample.get("host")):
        if key and key in adaptive_index:
            adaptive = adaptive_index[key]
            window = adaptive.get("evidence_window") if isinstance(adaptive.get("evidence_window"), dict) else adaptive.get("baseline_window")
            if isinstance(window, dict):
                start = parse_ts(window.get("start"))
                end = parse_ts(window.get("end"))
                if start is not None and sample.get("t") < start:
                    return None
                if end is not None and sample.get("t") > end:
                    return None
            return adaptive
    return None


def is_adaptive_suppressed(adaptive):
    if not isinstance(adaptive, dict):
        return False
    evidence = adaptive.get("evidence_window") if isinstance(adaptive.get("evidence_window"), dict) else {}
    deviation = adaptive.get("deviation_from_baseline") if isinstance(adaptive.get("deviation_from_baseline"), dict) else {}
    return (
        adaptive.get("baseline_state") == "elevated_but_stable"
        and adaptive.get("incident_suppression_reason") == "established_degraded_baseline"
        and not adaptive.get("guardrail_breaches")
        and adaptive.get("incident_eligible") is False
        and evidence.get("direct_dns_success") is True
        and evidence.get("system_dns_success") is True
        and evidence.get("https_success") is True
        and evidence.get("no_reported_user_impact") is True
        and not deviation.get("worsening_trend")
    )


def annotate_adaptive_eligibility(samples, health_dimensions):
    adaptive_index = adaptive_member_index(health_dimensions)
    if not adaptive_index:
        return samples, []
    suppressed = {}
    annotated = []
    for sample in samples:
        item = dict(sample)
        adaptive = adaptive_for_sample(item, adaptive_index)
        if adaptive:
            item["adaptive_incident_eligible"] = bool(adaptive.get("incident_eligible"))
            item["adaptive_baseline_state"] = adaptive.get("baseline_state")
            item["adaptive_suppression_reason"] = adaptive.get("incident_suppression_reason")
            item["adaptive_guardrail_breaches"] = adaptive.get("guardrail_breaches") or []
            item["adaptive_recovery_candidate"] = is_adaptive_suppressed(adaptive)
            if item["adaptive_recovery_candidate"]:
                key = adaptive.get("member_id") or item.get("host")
                suppressed[key] = {
                    "member_id": adaptive.get("member_id"),
                    "endpoint": adaptive.get("endpoint") or item.get("host"),
                    "baseline_state": adaptive.get("baseline_state"),
                    "suppression_reason": adaptive.get("incident_suppression_reason"),
                    "guardrail_breaches": adaptive.get("guardrail_breaches") or [],
                    "evidence_window": adaptive.get("evidence_window") or {},
                    "deviation_from_baseline": adaptive.get("deviation_from_baseline") or {},
                }
        annotated.append(item)
    return annotated, sorted(suppressed.values(), key=lambda item: (item.get("member_id") or item.get("endpoint") or ""))


def event_sample_is_incident_eligible(sample):
    if "incident_eligible" in sample:
        return bool(sample.get("incident_eligible"))
    if sample.get("target_class") != "resolver_probe":
        return bool(sample.get("raw_bad"))
    if sample.get("adaptive_recovery_candidate"):
        return False
    if sample.get("adaptive_incident_eligible") is True:
        return True
    return bool(sample.get("raw_bad"))


def host_counts(samples):
    counts = {}
    for sample in samples:
        host = sample.get("host")
        if host:
            counts[host] = counts.get(host, 0) + 1
    return counts


def target_group_summaries(samples):
    groups = {}
    for sample in samples:
        target_class = sample.get("target_class") or "unknown_probe"
        group = groups.setdefault(target_class, {
            "sample_count": 0,
            "host_counts": {},
            "raw_bad_count": 0,
            "absolute_excursion_count": 0,
            "operator_bad_count": 0,
            "sustained_bad_count": 0,
        })
        group["sample_count"] += 1
        host = sample.get("host")
        if host:
            group["host_counts"][host] = group["host_counts"].get(host, 0) + 1
        if sample.get("raw_bad"):
            group["raw_bad_count"] += 1
        if sample.get("absolute_threshold_excursion"):
            group["absolute_excursion_count"] += 1
        if sample.get("operator_bad"):
            group["operator_bad_count"] += 1
        if sample.get("sustained_bad"):
            group["sustained_bad_count"] += 1
    return groups


def percentile(values, pct):
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    pos = (len(vals) - 1) * (pct / 100.0)
    lower = int(pos)
    upper = min(lower + 1, len(vals) - 1)
    weight = pos - lower
    return vals[lower] + ((vals[upper] - vals[lower]) * weight)


def summarize(samples, kind):
    rows = [sample for sample in samples if sample["kind"] == kind]
    p95 = [sample["p95"] for sample in rows]
    jitter = [sample["jitter"] for sample in rows]
    loss = [sample["loss"] for sample in rows]
    summary = {
        "sample_count": len(rows),
        "host_counts": host_counts(rows),
        "median_p95_ms": rounded(percentile(p95, 50)),
        "max_p95_ms": rounded(max(p95), 1) if p95 else None,
        "p95_95th_ms": rounded(percentile(p95, 95)),
        "jitter_95th_ms": rounded(percentile(jitter, 95)),
        "max_loss_pct": rounded(max(loss), 2) if loss else None,
        "target_groups": target_group_summaries(rows),
    }
    if kind == "wan":
        buckets = classify_buckets(rows)
        summary.update({
            "raw_bad_count": len([row for row in rows if row.get("raw_bad")]),
            "absolute_excursion_count": len([row for row in rows if row.get("absolute_threshold_excursion")]),
            "operator_bad_count": len([row for row in rows if row.get("operator_bad")]),
            "sustained_bad_count": len([row for row in rows if row.get("sustained_bad")]),
            "turbulence_bucket_count": len([bucket for bucket in buckets if bucket["turbulence"]]),
            "bad_bucket_count": len([bucket for bucket in buckets if bucket["sustained_bad_count"] > 0]),
        })
    else:
        summary["elevated_p95_count"] = len([row for row in rows if row["p95"] > 120.0])
    return summary


def representative_summary(samples):
    p95_values = [sample["p95"] for sample in samples]
    jitter_values = [sample["jitter"] for sample in samples]
    loss_values = [sample["loss"] for sample in samples]
    return {
        "sample_count": len(samples),
        "median_p95_ms": rounded(percentile(p95_values, 50)),
        "typical_p95_ms": rounded(percentile(p95_values, 50)),
        "p75_p95_ms": rounded(percentile(p95_values, 75)),
        "p90_p95_ms": rounded(percentile(p95_values, 90)),
        "max_p95_ms": rounded(max(p95_values), 1) if p95_values else None,
        "jitter_95th_ms": rounded(percentile(jitter_values, 95)),
        "max_loss_pct": rounded(max(loss_values), 2) if loss_values else None,
    }


def classify_buckets(wan_samples):
    buckets = {}
    bin_seconds = HEAT_BIN_MINUTES * 60
    for sample in wan_samples:
        if sample["kind"] != "wan":
            continue
        start = bucket_start(sample["t"])
        key = (sample.get("target_class"), start)
        bucket = buckets.setdefault(key, {
            "start_dt": dt.datetime.fromtimestamp(start, tz=dt.timezone.utc),
            "end_dt": dt.datetime.fromtimestamp(start + bin_seconds, tz=dt.timezone.utc),
            "target_class": sample.get("target_class") or "unknown_probe",
            "samples": [],
        })
        bucket["samples"].append(sample)
    out = []
    for bucket in buckets.values():
        rows = sorted(bucket["samples"], key=lambda item: item["t"])
        raw_run = 0
        max_raw_run = 0
        for row in rows:
            raw_run = raw_run + 1 if row.get("raw_bad") else 0
            max_raw_run = max(max_raw_run, raw_run)
        raw_bad = len([row for row in rows if row.get("raw_bad")])
        absolute_excursions = len([row for row in rows if row.get("absolute_threshold_excursion")])
        sustained_bad = len([row for row in rows if row.get("sustained_bad")])
        turbulence = is_turbulence_bucket(raw_bad, sustained_bad, max_raw_run)
        if sustained_bad:
            assessment_code = "sustained_degradation"
            assessment_label = "Sustained degradation"
            tone = "risk"
            summary = f"{target_label(bucket['target_class'])} degradation persisted across multiple samples."
        elif turbulence:
            assessment_code = "intermittent_degradation"
            assessment_label = "Intermittent degradation"
            tone = "watch"
            summary = f"{target_label(bucket['target_class'])} had repeated abnormal samples without sustained persistence."
        elif raw_bad:
            assessment_code = "isolated_excursion"
            assessment_label = "Isolated excursion"
            tone = "watch"
            summary = f"One or more {target_label(bucket['target_class']).lower()} excursions occurred but were not sustained."
        else:
            assessment_code = "stable"
            assessment_label = "Stable evidence"
            tone = "ok"
            summary = f"{target_label(bucket['target_class'])} stayed below sustained degradation thresholds."
        out.append({
            "start": iso(bucket["start_dt"]),
            "end": iso(bucket["end_dt"]),
            "target_class": bucket["target_class"],
            "target_hosts": host_counts(rows),
            "sample_count": len(rows),
            "raw_bad_count": raw_bad,
            "absolute_excursion_count": absolute_excursions,
            "operator_bad_count": len([row for row in rows if row.get("operator_bad")]),
            "sustained_bad_count": sustained_bad,
            "max_raw_bad_run": max_raw_run,
            "turbulence": turbulence,
            "max_p95_ms": rounded(max((row["p95"] for row in rows), default=None)),
            "max_jitter_ms": rounded(max((row["jitter"] for row in rows), default=None)),
            "max_loss_pct": rounded(max((row["loss"] for row in rows), default=None), 2),
            "assessment_code": assessment_code,
            "assessment_label": assessment_label,
            "summary": summary,
            "tone": tone,
            "confidence": "high" if sustained_bad else "medium" if raw_bad or turbulence else "high",
        })
    return sorted(out, key=lambda item: (item["start"], item["target_class"]))


def empty_period(name, state, label, summary):
    return {
        "period": name,
        "start": None,
        "end": None,
        "state": state,
        "assessment_code": state,
        "assessment_label": label,
        "summary": summary,
        "total_samples": 0,
        "wan": summarize([], "wan"),
        "lan": summarize([], "lan"),
        "wan_buckets": [],
    }


def build_period(name, samples, state=None, label=None, summary=None):
    if not samples:
        return empty_period(
            name,
            state or ("insufficient_pre_event_evidence" if name == "before" else "awaiting_recovery_evidence"),
            label or "Insufficient evidence",
            summary or "No samples were available for this window.",
        )
    return {
        "period": name,
        "start": iso(min(sample["t"] for sample in samples)),
        "end": iso(max(sample["t"] for sample in samples)),
        "state": state,
        "assessment_code": state,
        "assessment_label": label,
        "summary": summary,
        "total_samples": len(samples),
        "wan": summarize(samples, "wan"),
        "lan": summarize(samples, "lan"),
        "wan_buckets": classify_buckets(samples),
    }


# The collector normally samples every 30 seconds. Do not credit a gap
# longer than the pipeline's five-minute freshness budget as healthy time.
RECOVERY_MAX_SAMPLE_GAP = dt.timedelta(minutes=5)


def update_recovery_evidence(event, evidence, as_of):
    for host in list(evidence):
        if as_of - evidence[host]["latest"] > RECOVERY_MAX_SAMPLE_GAP:
            del evidence[host]
    affected = event["affected_targets"]
    missing = sorted(affected - evidence.keys())
    event["recovery_pending_targets"] = missing
    event["recovery_probe_evidence"] = {
        host: {
            "first_healthy_at": iso(run["first"]),
            "latest_healthy_at": iso(run["latest"]),
            "healthy_sample_count": run["count"],
        }
        for host, run in sorted(evidence.items())
    }
    if missing:
        event["recovery_candidate_at"] = None
        event["recovery_started_at"] = None
        event["recovery_observed_through"] = None
        return False
    candidate = max(run["first"] for run in evidence.values())
    observed_through = min(run["latest"] for run in evidence.values())
    event["recovery_candidate_at"] = candidate
    event["recovery_observed_through"] = observed_through
    persistent = all(run["count"] >= RECOVERY_HEALTHY_PERSISTENCE for run in evidence.values())
    event["recovery_started_at"] = candidate if persistent and observed_through >= candidate else None
    return bool(event["recovery_started_at"] is not None and
                observed_through - candidate >= dt.timedelta(minutes=RECOVERY_STABLE_WINDOW_MINUTES))


def detect_events(samples, telemetry_latest_at=None):
    events = []
    secondary = []
    wan = [sample for sample in samples if sample["kind"] == "wan"]
    for target_class in sorted({sample["target_class"] for sample in wan}):
        rows = sorted([sample for sample in wan if sample["target_class"] == target_class], key=lambda item: (item["t"], item["host"]))
        current = None
        recovery_evidence = {}
        for sample in rows:
            incident_bad = bool(sample.get("raw_bad") and event_sample_is_incident_eligible(sample))
            if incident_bad:
                if current is None:
                    current = new_event(target_class, sample)
                current["last_anomalous_at"] = sample["t"]
                current["recovery_candidate_at"] = None
                current["recovery_started_at"] = None
                current["recovered_at"] = None
                recovery_evidence.clear()
                current["affected_targets"].add(sample["host"])
                current["raw_bad_count"] += 1
                current["sustained_bad_count"] += 1 if sample.get("sustained_bad") else 0
                if sample.get("sustained_bad") and current.get("confirmed_at") is None:
                    current["confirmed_at"] = sample["t"]
                current["max_p95_ms"] = max(current["max_p95_ms"] or 0, sample["p95"])
                current["max_jitter_ms"] = max(current["max_jitter_ms"] or 0, sample["jitter"])
                current["max_loss_pct"] = max(current["max_loss_pct"] or 0, sample["loss"])
                continue

            if current is None:
                continue
            if current.get("confirmed_at") is None:
                secondary.append(secondary_context(current))
                current = None
                recovery_evidence.clear()
                continue
            host = sample["host"]
            if host in current["affected_targets"]:
                if sample.get("raw_bad") and not sample.get("adaptive_recovery_candidate"):
                    recovery_evidence.pop(host, None)
                else:
                    run = recovery_evidence.get(host)
                    if run is None or sample["t"] - run["latest"] > RECOVERY_MAX_SAMPLE_GAP:
                        recovery_evidence[host] = {"first": sample["t"], "latest": sample["t"], "count": 1}
                    elif sample["t"] > run["latest"]:
                        run["latest"] = sample["t"]
                        run["count"] += 1
                    if sample.get("adaptive_recovery_candidate"):
                        current["adaptive_recovery"] = True
                        current["baseline_transition"] = sample.get("adaptive_suppression_reason") or "established_degraded_baseline"
            if update_recovery_evidence(current, recovery_evidence, sample["t"]):
                current["recovered_at"] = sample["t"]
                current["lifecycle_state"] = "complete"
                events.append(current)
                current = None
                recovery_evidence.clear()
        if current is not None:
            if current.get("confirmed_at") is None:
                secondary.append(secondary_context(current))
            else:
                update_recovery_evidence(current, recovery_evidence, telemetry_latest_at or rows[-1]["t"])
                current["lifecycle_state"] = "recovering" if current.get("recovery_started_at") else "active"
                events.append(current)
    for event in events:
        event["selection_reason"] = {
            "active": "latest_active_sustained_event",
            "recovering": "latest_recovering_event",
            "complete": "most_recent_completed_meaningful_event",
        }[event["lifecycle_state"]]
    events.sort(key=lambda item: (item.get("confirmed_at") or item["first_anomalous_at"], item["target_class"]))
    return events, secondary


def new_event(target_class, sample):
    return {
        "target_class": target_class,
        "first_anomalous_at": sample["t"],
        "confirmed_at": sample["t"] if sample.get("sustained_bad") else None,
        "last_anomalous_at": sample["t"],
        "recovery_candidate_at": None,
        "recovery_started_at": None,
        "recovered_at": None,
        "affected_targets": set(),
        "raw_bad_count": 0,
        "sustained_bad_count": 0,
        "max_p95_ms": None,
        "max_jitter_ms": None,
        "max_loss_pct": None,
    }


def secondary_context(event):
    code = "isolated_excursion" if event["raw_bad_count"] == 1 else "intermittent_degradation"
    return {
        "target_class": event["target_class"],
        "assessment_code": code,
        "assessment_label": "Isolated excursion" if code == "isolated_excursion" else "Intermittent degradation",
        "start": iso(event["first_anomalous_at"]),
        "end": iso(event["last_anomalous_at"]),
        "raw_bad_count": event["raw_bad_count"],
        "sustained_bad_count": 0,
    }


def select_event(events):
    for state in ("active", "recovering", "complete"):
        matches = [event for event in events if event.get("lifecycle_state") == state]
        if matches:
            return sorted(matches, key=lambda item: item.get("confirmed_at") or item["first_anomalous_at"])[-1]
    return None


def severity_for_event(event):
    sustained = event.get("sustained_bad_count", 0)
    raw = event.get("raw_bad_count", 0)
    max_p95 = event.get("max_p95_ms") or 0
    if sustained >= 8 or max_p95 >= WAN_BAD["p95"] * 1.75:
        return "high"
    if sustained >= 2 or raw >= TURBULENCE_MIN_RAW_BAD:
        return "medium"
    return "low"


def public_event(event, telemetry_latest_at):
    affected = sorted(event["affected_targets"])
    payload = {
        "id": event_id(event["target_class"], event["first_anomalous_at"]),
        "target_class": event["target_class"],
        "lifecycle_state": event["lifecycle_state"],
        "first_anomalous_at": iso(event.get("first_anomalous_at")),
        "confirmed_at": iso(event.get("confirmed_at")),
        "last_anomalous_at": iso(event.get("last_anomalous_at")),
        "recovery_candidate_at": iso(event.get("recovery_candidate_at")),
        "recovery_started_at": iso(event.get("recovery_started_at")),
        "recovered_at": iso(event.get("recovered_at")),
        "affected_targets": affected,
        "recovery_pending_targets": event.get("recovery_pending_targets", affected),
        "recovery_probe_evidence": event.get("recovery_probe_evidence", {}),
        "recovery_observed_through": iso(event.get("recovery_observed_through")),
        "severity": severity_for_event(event),
        "confidence": "high" if event.get("sustained_bad_count", 0) >= WAN_BAD_PERSISTENCE else "medium",
        "selection_reason": event.get("selection_reason"),
        "raw_bad_count": event.get("raw_bad_count", 0),
        "sustained_bad_count": event.get("sustained_bad_count", 0),
        "max_p95_ms": rounded(event.get("max_p95_ms")),
        "max_jitter_ms": rounded(event.get("max_jitter_ms")),
        "max_loss_pct": rounded(event.get("max_loss_pct"), 2),
        "evidence_latest_at": iso(event.get("recovered_at") or event.get("last_anomalous_at") or telemetry_latest_at),
    }
    if event.get("adaptive_recovery"):
        payload["adaptive_recovery"] = True
        payload["baseline_transition"] = event.get("baseline_transition") or "established_degraded_baseline"
    return payload


def suppression_summary(suppressed_members):
    if not suppressed_members:
        return {
            "incident_suppressed": False,
            "suppression_reason": None,
            "adaptive_recovery": False,
            "baseline_transition": None,
        }
    reasons = [item.get("suppression_reason") for item in suppressed_members if item.get("suppression_reason")]
    return {
        "incident_suppressed": True,
        "suppression_reason": reasons[0] if reasons else "established_degraded_baseline",
        "adaptive_recovery": True,
        "baseline_transition": "established_degraded_baseline",
        "suppressed_members": suppressed_members,
    }


def samples_between(samples, start, end, *, before_end=False):
    if start is None and end is None:
        return []
    out = []
    for sample in samples:
        if start is not None and sample["t"] < start:
            continue
        if end is not None:
            if before_end and sample["t"] >= end:
                continue
            if not before_end and sample["t"] > end:
                continue
        out.append(sample)
    return out


def supporting_metrics(samples):
    wan = summarize(samples, "wan")
    lan = summarize(samples, "lan")
    return {
        "total_samples": len(samples),
        "wan_samples": wan.get("sample_count", 0),
        "lan_samples": lan.get("sample_count", 0),
        "raw_bad_count": wan.get("raw_bad_count", 0),
        "sustained_bad_count": wan.get("sustained_bad_count", 0),
        "turbulence_bucket_count": wan.get("turbulence_bucket_count", 0),
        "max_p95_ms": wan.get("max_p95_ms"),
        "max_jitter_ms": wan.get("jitter_95th_ms"),
        "max_loss_pct": wan.get("max_loss_pct"),
        "lan_elevated_count": lan.get("elevated_p95_count", 0),
    }


def window_supporting_metrics(samples, target_class=None):
    metrics = supporting_metrics(samples)
    target_samples = [sample for sample in samples if sample.get("target_class") == target_class] if target_class else []
    buckets = classify_buckets([sample for sample in samples if sample.get("kind") == "wan"])
    target_buckets = [bucket for bucket in buckets if not target_class or bucket.get("target_class") == target_class]
    metrics.update({
        "duration_minutes": duration_minutes(
            iso(min((sample["t"] for sample in samples), default=None)),
            iso(max((sample["t"] for sample in samples), default=None)),
        ),
        "affected_bucket_count": len([bucket for bucket in target_buckets if bucket.get("sustained_bad_count", 0) > 0]),
        "stable_bucket_count": len([bucket for bucket in target_buckets if bucket.get("assessment_code") == "stable"]),
        "isolated_excursion_bucket_count": len([bucket for bucket in target_buckets if bucket.get("assessment_code") == "isolated_excursion"]),
        "turbulence_bucket_count": len([bucket for bucket in target_buckets if bucket.get("turbulence")]),
        "selected_target": representative_summary(target_samples),
    })
    return metrics


def window_payload(name, samples, code, label, summary, tone, confidence, target_class=None):
    return {
        "name": name,
        "available": bool(samples),
        "start": iso(min((sample["t"] for sample in samples), default=None)),
        "end": iso(max((sample["t"] for sample in samples), default=None)),
        "assessment_code": code,
        "assessment_label": label,
        "summary": summary,
        "tone": tone,
        "confidence": confidence,
        "supporting_metrics": window_supporting_metrics(samples, target_class=target_class),
    }


def assessment_for_window(name, samples, selected_event):
    if not samples:
        if name == "baseline":
            return "insufficient_pre_event_evidence", "Insufficient evidence", "No pre-event telemetry was available before the selected incident.", "muted", "low"
        if name == "recovery":
            return "awaiting_recovery_evidence", "Insufficient evidence", "Recovery has not yet been confirmed.", "watch", "low"
        return "insufficient_evidence", "Insufficient evidence", "No telemetry was available for this window.", "muted", "low"
    wan = summarize(samples, "wan")
    if name == "baseline":
        if wan.get("sustained_bad_count"):
            return "baseline_unstable", "Baseline already unstable", "Available pre-event WAN evidence was already degraded.", "watch", "medium"
        return "stable_baseline", "Stable baseline", f"{target_label(selected_event['target_class'])} latency was stable before the event.", "ok", "high"
    if name == "degradation":
        return "sustained_degradation", "Sustained degradation", f"{target_label(selected_event['target_class'])} degradation persisted across multiple samples.", "risk", selected_event.get("confidence", "high")
    if selected_event.get("lifecycle_state") == "complete":
        return "recovered", "Recovered", f"{target_label(selected_event['target_class'])} performance returned to baseline and remained stable.", "ok", "high"
    return "recovery_in_progress", "Recovery in progress", "Recovery has not yet been confirmed.", "watch", "medium"


def build_windows(samples, selected_event):
    if not selected_event:
        return {
            "baseline": window_payload("baseline", [], "insufficient_pre_event_evidence", "Insufficient evidence", "No incident baseline is available because no sustained incident was selected.", "muted", "low"),
            "degradation": window_payload("degradation", samples, "no_sustained_incident", "No sustained incident", "No sustained network incident is present in the available evidence.", "ok", "high"),
            "recovery": window_payload("recovery", [], "awaiting_recovery_evidence", "Insufficient evidence", "No recovery window is available because no sustained incident was selected.", "muted", "low"),
        }
    first = parse_ts(selected_event["first_anomalous_at"])
    last = parse_ts(selected_event["last_anomalous_at"])
    recovery_candidate = parse_ts(selected_event.get("recovery_candidate_at"))
    recovered = parse_ts(selected_event.get("recovered_at"))
    baseline_samples = samples_between(samples, None, first, before_end=True)
    if selected_event["lifecycle_state"] == "active" and recovery_candidate is None:
        degradation_end = max((sample["t"] for sample in samples), default=last)
    else:
        degradation_end = last
    degradation_samples = samples_between(samples, first, degradation_end)
    recovery_end = recovered or max((sample["t"] for sample in samples), default=None)
    recovery_samples = samples_between(samples, recovery_candidate, recovery_end) if recovery_candidate else []
    windows = {}
    for name, rows in (("baseline", baseline_samples), ("degradation", degradation_samples), ("recovery", recovery_samples)):
        code, label, summary, tone, confidence = assessment_for_window(name, rows, selected_event)
        windows[name] = window_payload(name, rows, code, label, summary, tone, confidence, selected_event.get("target_class"))
    return windows


def timeline_rows(windows, selected_event):
    rows = []
    for key, phase in (("baseline", "Baseline"), ("degradation", "Degradation"), ("recovery", "Recovery")):
        window = windows[key]
        metrics = window["supporting_metrics"]
        representative = phase_summary_metrics(window)
        rows.append({
            "phase": phase,
            "start": window.get("start"),
            "end": window.get("end"),
            "assessment_code": window["assessment_code"],
            "assessment_label": window["assessment_label"],
            "summary": window["summary"],
            "tone": window["tone"],
            "confidence": window["confidence"],
            "affected_probes": target_label(selected_event["target_class"]) if selected_event else "None",
            "evidence": f"{metrics['wan_samples']} WAN samples, {metrics['raw_bad_count']} raw bad, {metrics['sustained_bad_count']} sustained bad",
            "supporting_metrics": metrics,
            "phase_summary": representative,
        })
    return rows


def legacy_periods(samples, windows):
    periods = {}
    for legacy, canonical in (("before", "baseline"), ("during", "degradation"), ("after", "recovery")):
        window = windows[canonical]
        rows = samples_between(samples, parse_ts(window.get("start")), parse_ts(window.get("end"))) if window.get("available") else []
        periods[legacy] = build_period(legacy, rows, window["assessment_code"], window["assessment_label"], window["summary"])
    return periods


def observation_references(observations_projection):
    if not isinstance(observations_projection, dict):
        return []
    refs = []
    for observation in observations_projection.get("observations") or []:
        if not isinstance(observation, dict):
            continue
        ref = {
            "id": observation.get("id"),
            "type": observation.get("type"),
            "scope": observation.get("scope") if isinstance(observation.get("scope"), dict) else {},
            "interval": observation.get("interval") if isinstance(observation.get("interval"), dict) else {},
        }
        if isinstance(observation.get("state"), dict):
            ref["state"] = observation["state"]
        refs.append(ref)
    return refs


def artifact_state(selected_event, stale_reason=None):
    if stale_reason:
        return {"is_current": False, "is_stale": True, "is_historical": False, "label": "Stale investigation", "stale_reason": stale_reason}
    if not selected_event:
        return {"is_current": True, "is_stale": False, "is_historical": False, "label": "No sustained incident", "stale_reason": None}
    state = selected_event["lifecycle_state"]
    label = {"active": "Active investigation", "recovering": "Recovery in progress", "complete": "Completed investigation"}[state]
    return {"is_current": True, "is_stale": False, "is_historical": False, "label": label, "stale_reason": None}


def freshness(generated_at, telemetry_latest_at, evidence_latest_at):
    return {
        "telemetry_latest_at": iso(telemetry_latest_at),
        "evidence_latest_at": iso(evidence_latest_at),
        "generated_at": iso(generated_at),
        "telemetry_age_seconds": int(max((generated_at - telemetry_latest_at).total_seconds(), 0)) if telemetry_latest_at else None,
        "evidence_lag_seconds": int(max((telemetry_latest_at - evidence_latest_at).total_seconds(), 0)) if telemetry_latest_at and evidence_latest_at else None,
    }


def seconds_between(start, end):
    if start is None or end is None:
        return None
    return int(max((end - start).total_seconds(), 0))


def recovery_progress(selected_event):
    if not selected_event:
        return {
            "available": False,
            "healthy_samples_since_last_anomaly": 0,
            "recovery_candidate_at": None,
            "healthy_observation_seconds": 0,
            "required_stable_seconds": RECOVERY_STABLE_WINDOW_MINUTES * 60,
            "remaining_stable_seconds": None,
            "healthy_persistence_satisfied": False,
        }
    candidate = parse_ts(selected_event.get("recovery_candidate_at"))
    observed_through = parse_ts(selected_event.get("recovery_observed_through"))
    evidence = selected_event.get("recovery_probe_evidence", {})
    observed_seconds = seconds_between(candidate, observed_through) if candidate else 0
    required_seconds = RECOVERY_STABLE_WINDOW_MINUTES * 60
    return {
        "available": candidate is not None,
        "healthy_samples_since_last_anomaly": sum(run["healthy_sample_count"] for run in evidence.values()),
        "pending_targets": selected_event.get("recovery_pending_targets", []),
        "observed_through": iso(observed_through),
        "recovery_candidate_at": iso(candidate),
        "healthy_observation_seconds": observed_seconds,
        "required_stable_seconds": required_seconds,
        "remaining_stable_seconds": max(required_seconds - observed_seconds, 0) if candidate and observed_seconds is not None else None,
        "healthy_persistence_satisfied": selected_event.get("recovery_started_at") is not None,
    }


def phase_summary_metrics(window):
    metrics = window.get("supporting_metrics") if isinstance(window, dict) else {}
    selected = metrics.get("selected_target") if isinstance(metrics.get("selected_target"), dict) else {}
    return {
        "sample_count": selected.get("sample_count") or metrics.get("wan_samples", 0),
        "duration_minutes": metrics.get("duration_minutes"),
        "typical_p95_ms": selected.get("typical_p95_ms"),
        "p75_p95_ms": selected.get("p75_p95_ms"),
        "p90_p95_ms": selected.get("p90_p95_ms"),
        "max_p95_ms": selected.get("max_p95_ms") or metrics.get("max_p95_ms"),
        "max_loss_pct": selected.get("max_loss_pct") if selected.get("max_loss_pct") is not None else metrics.get("max_loss_pct"),
        "raw_bad_count": metrics.get("raw_bad_count", 0),
        "sustained_bad_count": metrics.get("sustained_bad_count", 0),
        "sustained_bad_bucket_count": metrics.get("affected_bucket_count", 0),
        "stable_bucket_count": metrics.get("stable_bucket_count", 0),
        "isolated_excursion_bucket_count": metrics.get("isolated_excursion_bucket_count", 0),
        "turbulence_bucket_count": metrics.get("turbulence_bucket_count", 0),
    }


def operational_state(selected_event, recovery):
    if not selected_event:
        return {
            "state": "no_sustained_incident",
            "label": "No sustained incident is selected.",
            "recommendation": "Continue normal observation unless a new sustained event appears.",
        }
    state = selected_event.get("lifecycle_state")
    if state == "active" and (recovery or {}).get("pending_targets"):
        return {
            "state": "active",
            "label": "Recovery is unverified: one or more affected probes lack recent recovery evidence.",
            "recommendation": "Check the affected probes; comparison probes cannot confirm their recovery.",
        }
    if state == "active":
        return {
            "state": "active",
            "label": "Degradation is continuing.",
            "recommendation": "Confirm affected scope and monitor for recovery before closing the investigation.",
        }
    if state == "recovering":
        remaining = recovery.get("remaining_stable_seconds") if isinstance(recovery, dict) else None
        return {
            "state": "recovering",
            "label": "Signals are healthy again, but recovery is not confirmed yet.",
            "recommendation": f"Continue observation until the stable window completes{f' ({int(remaining // 60)} min remaining)' if isinstance(remaining, int) else ''}.",
        }
    return {
        "state": "complete",
        "label": "Recovery was confirmed after the required stable observation period.",
        "recommendation": "Use the recorded evidence for review or escalation if the pattern recurs.",
    }


def scope_impact(selected_event, windows, periods):
    during = periods.get("during") if isinstance(periods, dict) else {}
    wan = during.get("wan") if isinstance(during, dict) else {}
    lan = during.get("lan") if isinstance(during, dict) else {}
    groups = wan.get("target_groups") if isinstance(wan, dict) else {}
    selected_class = selected_event.get("target_class") if selected_event else None
    affected_group = groups.get(selected_class, {}) if isinstance(groups, dict) and selected_class else {}
    unaffected = []
    for target_class in ("internet_probe", "resolver_probe"):
        if target_class == selected_class:
            continue
        group = groups.get(target_class, {}) if isinstance(groups, dict) else {}
        if group.get("sample_count") is not None:
            unaffected.append({
                "target_class": target_class,
                "sample_count": group.get("sample_count", 0),
                "raw_bad_count": group.get("raw_bad_count", 0),
                "sustained_bad_count": group.get("sustained_bad_count", 0),
            })
    if isinstance(lan, dict) and lan.get("sample_count") is not None:
        unaffected.append({
            "target_class": "gateway_probe",
            "sample_count": lan.get("sample_count", 0),
            "elevated_count": lan.get("elevated_p95_count", 0),
            "max_p95_ms": lan.get("max_p95_ms"),
        })
    if selected_event and unaffected:
        conclusion = f"{target_label(selected_class)} degraded while comparison groups stayed below sustained-degradation thresholds or showed weaker evidence."
    elif selected_event:
        conclusion = f"{target_label(selected_class)} is the selected affected scope; comparison evidence is limited."
    else:
        conclusion = "No confirmed sustained affected scope is selected."
    degradation = phase_summary_metrics((windows or {}).get("degradation", {}))
    return {
        "affected_probe_class": selected_class,
        "affected_probe_label": target_label(selected_class) if selected_class else None,
        "affected_endpoints": selected_event.get("affected_targets", []) if selected_event else [],
        "first_anomaly": selected_event.get("first_anomalous_at") if selected_event else None,
        "last_anomaly": selected_event.get("last_anomalous_at") if selected_event else None,
        "anomalous_samples": selected_event.get("raw_bad_count", 0) if selected_event else 0,
        "sustained_bad_samples": selected_event.get("sustained_bad_count", 0) if selected_event else 0,
        "affected_evidence_buckets": degradation.get("sustained_bad_bucket_count", 0),
        "representative_latency_ms": degradation.get("typical_p95_ms"),
        "maximum_excursion_ms": selected_event.get("max_p95_ms") if selected_event else None,
        "packet_loss_pct": selected_event.get("max_loss_pct") if selected_event else None,
        "current_recovery_state": selected_event.get("lifecycle_state") if selected_event else "none",
        "affected_group": affected_group,
        "unaffected_comparison_groups": unaffected,
        "scope_conclusion": conclusion,
    }


def bucket_rollup(periods):
    buckets = []
    for period_name in ("before", "during", "after"):
        period = periods.get(period_name) if isinstance(periods, dict) else {}
        for bucket in period.get("wan_buckets", []) if isinstance(period, dict) else []:
            item = dict(bucket)
            item["period"] = period_name
            buckets.append(item)
    sustained = [bucket for bucket in buckets if bucket.get("assessment_code") == "sustained_degradation" or bucket.get("sustained_bad_count", 0) > 0]
    recovery = [bucket for bucket in buckets if bucket.get("period") == "after" and bucket.get("assessment_code") == "stable"]
    excursions = [bucket for bucket in buckets if bucket.get("assessment_code") in {"isolated_excursion", "intermittent_degradation"}]
    stable = [bucket for bucket in buckets if bucket.get("assessment_code") == "stable"]
    visible = sustained + recovery[-2:] + excursions
    visible.sort(key=lambda item: (item.get("start") or "", item.get("target_class") or ""))
    worst = max(sustained, key=lambda item: (item.get("sustained_bad_count", 0), item.get("max_p95_ms") or 0), default=None)
    return {
        "total_buckets": len(buckets),
        "stable_buckets": len(stable),
        "isolated_excursion_buckets": len(excursions),
        "sustained_degradation_buckets": len(sustained),
        "recovery_buckets": len(recovery),
        "affected_time_range": {
            "start": min((bucket.get("start") for bucket in sustained if bucket.get("start")), default=None),
            "end": max((bucket.get("end") for bucket in sustained if bucket.get("end")), default=None),
        },
        "worst_sustained_bucket": worst,
        "current_recovery_bucket": recovery[-1] if recovery else None,
        "default_buckets": visible[:40],
        "all_buckets": buckets,
    }


def episode_summary(selected_event, secondary_context, observation_refs):
    episodes = [ref for ref in observation_refs if isinstance(ref, dict) and ref.get("type") == "episode"]
    return {
        "total_observations_consolidated": len(episodes),
        "sustained_episodes": len([ref for ref in episodes if (ref.get("state") or {}).get("status") == "sustained_degradation"]),
        "isolated_excursions": len([item for item in secondary_context if item.get("assessment_code") == "isolated_excursion"]),
        "event_start": selected_event.get("first_anomalous_at") if selected_event else None,
        "last_anomaly": selected_event.get("last_anomalous_at") if selected_event else None,
        "recovery_candidate": selected_event.get("recovery_candidate_at") if selected_event else None,
        "recovery_confirmation": selected_event.get("recovered_at") if selected_event else None,
        "summary": (
            f"{len(episodes)} episode observation reference(s) are consolidated here; raw references remain in forensic detail."
            if episodes else "No episode observation references are available for this artifact."
        ),
    }


def evidence_argument(selected_event, windows, periods, scope, recovery):
    degradation = phase_summary_metrics((windows or {}).get("degradation", {}))
    baseline = phase_summary_metrics((windows or {}).get("baseline", {}))
    supporting = []
    limiting = []
    against_broader = []
    verification = []
    if selected_event:
        supporting.append(f"{target_label(selected_event.get('target_class'))} showed sustained degradation across {degradation.get('sustained_bad_bucket_count')} evidence bucket(s).")
        supporting.append(f"{selected_event.get('sustained_bad_count', 0)} sample(s) met sustained-bad criteria after persistence was established.")
        if selected_event.get("recovery_candidate_at"):
            supporting.append("Healthy samples began after the last anomaly, indicating recovery may be underway.")
        if baseline.get("max_p95_ms") and degradation.get("max_p95_ms") and baseline.get("max_p95_ms") > degradation.get("max_p95_ms"):
            limiting.append("The baseline contained a higher isolated maximum than the degradation window, so representative metrics must be read separately from maximum excursions.")
        if recovery and recovery.get("available") and recovery.get("remaining_stable_seconds"):
            limiting.append("Recovery has not yet completed the required stable observation window.")
        if not scope.get("unaffected_comparison_groups"):
            limiting.append("Comparison group evidence is limited for this selected event.")
        for group in scope.get("unaffected_comparison_groups", []):
            if group.get("target_class") == "gateway_probe" and not group.get("elevated_count"):
                against_broader.append("Gateway evidence did not show sustained local degradation during the selected window.")
            elif group.get("sustained_bad_count") == 0:
                against_broader.append(f"{target_label(group.get('target_class'))} remained below sustained-degradation thresholds.")
        verification.extend([
            "Compare affected probe latency from another local client if the issue recurs.",
            "Check the affected endpoint class against the unaffected comparison group before escalating.",
            "Continue observation until recovery is confirmed or a renewed anomaly appears.",
        ])
    else:
        supporting.append("No sustained event met the deterministic selection criteria.")
        limiting.append("Without a selected sustained event, fault-domain interpretation remains limited.")
        verification.append("Continue collecting telemetry and revisit if sustained bad samples appear.")
    return {
        "supporting_evidence": supporting[:6],
        "limiting_evidence": limiting[:6],
        "evidence_against_broader_impact": list(dict.fromkeys(against_broader))[:6],
        "verification_steps": verification[:6],
    }


def operator_brief(selected_event, windows, periods, recovery, attribution):
    scope = scope_impact(selected_event, windows, periods)
    ops = operational_state(selected_event, recovery)
    attribution_label = (attribution or {}).get("attribution_label") if isinstance(attribution, dict) else None
    likely_domain = attribution_label or "Unknown from available evidence"
    confidence = selected_event.get("confidence") if selected_event else "high"
    if selected_event:
        headline = f"{target_label(selected_event.get('target_class'))} degradation is {ops['state']}."
        summary = f"The selected event affected {target_label(selected_event.get('target_class')).lower()} with sustained bad evidence. {scope['scope_conclusion']}"
    else:
        headline = "No sustained network incident is selected."
        summary = "Prime Observer did not find a confirmed sustained event in the current deterministic evidence package."
    argument = evidence_argument(selected_event, windows, periods, scope, recovery)
    return {
        "headline": headline,
        "summary": summary,
        "affected_scope": scope.get("scope_conclusion"),
        "unaffected_scope": "; ".join(
            f"{target_label(item.get('target_class'))}: {item.get('sample_count', 0)} samples"
            for item in scope.get("unaffected_comparison_groups", [])
        ) or "No unaffected comparison group is available.",
        "likely_fault_domain": likely_domain,
        "confidence": confidence,
        "operational_state": ops,
        "recommended_actions": [
            {
                "action": "Verify the affected scope before changing configuration.",
                "reason": "The deterministic evidence separates affected and comparison probe groups.",
                "expected_observation": "Affected probes remain worse than comparison probes if the scope conclusion holds.",
                "assessment_change": "If comparison probes degrade too, broaden the fault-domain assessment.",
            },
            {
                "action": ops["recommendation"],
                "reason": "Recovery state determines whether the operator should monitor, confirm, or close out.",
                "expected_observation": "Stable healthy samples accumulate until the recovery window completes.",
                "assessment_change": "A renewed anomaly returns the event to active degradation.",
            },
        ],
        "why_these_actions": [
            "They test the leading deterministic scope conclusion without destructive changes.",
            "They preserve the distinction between observed facts and likely interpretation.",
        ],
        "supporting_evidence": argument["supporting_evidence"],
        "limiting_evidence": argument["limiting_evidence"],
        "conditions_that_change_assessment": [
            "Affected endpoints change materially.",
            "Comparison probe groups begin sustained degradation.",
            "New gateway elevation appears during the same interval.",
            "Recovery fails or a new anomaly appears before confirmation.",
        ],
        "monitoring_guidance": "Watch the selected target class and comparison groups through the recovery window.",
        "freshness_guidance": "Use the latest telemetry and evidence timestamps to judge whether this assessment reflects the current event state.",
    }


def operator_label(value):
    labels = {
        "active": "Active",
        "recovering": "Recovering",
        "complete": "Recovered",
        "no_sustained_incident": "No sustained incident",
        "healthy": "Healthy",
        "elevated": "Elevated",
        "degraded": "Degraded",
        "severe": "Unstable",
        "none_expected": "None expected",
        "none_reported": "None reported",
        "not_observed": "Not observed",
        "unlikely": "Unlikely",
        "possible": "Possible",
        "likely": "Likely",
        "confirmed": "Confirmed",
        "reported_minor": "Minor impact reported",
        "reported_major": "Major impact reported",
        "confirmed_service_failure": "Service failure confirmed",
        "broad_isp_path": "ISP or upstream path",
        "upstream_transit_route": "ISP or upstream path",
        "resolver_provider_path": "DNS provider path",
        "resolver_endpoint_or_pop": "DNS resolver endpoint",
        "local_gateway": "Router or local gateway",
        "local_lan_or_wifi": "Local LAN or Wi-Fi",
        "broad_internet_condition": "Broader internet condition",
        "mixed": "Mixed evidence",
        "unknown": "Unknown",
        None: "Unknown",
    }
    if value in labels:
        return labels[value]
    return str(value or "Unknown").replace("_", " ").title()


def incident_title(selected_event, attribution, health_dimensions):
    if not selected_event:
        return "Network incident under investigation"
    target_class = selected_event.get("target_class")
    domain = (attribution or {}).get("domain") if isinstance(attribution, dict) else None
    app = (health_dimensions or {}).get("application_experience") if isinstance(health_dimensions, dict) else {}
    app_failures = ((app or {}).get("failure_counts") or {}).get("total", 0) if isinstance(app, dict) else 0
    if target_class == "gateway_probe" or domain in {"local_gateway", "local_lan_or_wifi"}:
        return "Router connectivity failure"
    if target_class == "resolver_probe" and app_failures:
        return "DNS service degradation"
    if target_class == "resolver_probe":
        return "Resolver path degradation"
    if target_class == "internet_probe" and domain in {"broad_isp_path", "upstream_transit_route", "broad_internet_condition"}:
        return "Broad upstream instability"
    if target_class == "internet_probe":
        return "Internet path instability"
    return "Network incident under investigation"


def supported_likely_issue(attribution):
    if not isinstance(attribution, dict):
        return None
    domain = attribution.get("domain")
    confidence = attribution.get("confidence")
    evidence = attribution.get("evidence_for") or attribution.get("supporting_evidence") or []
    if not domain or domain == "unknown" or confidence == "low" or not evidence:
        return None
    return operator_label(domain)


def incident_impact_text(health_dimensions):
    dimensions = health_dimensions if isinstance(health_dimensions, dict) else {}
    application = dimensions.get("application_experience") if isinstance(dimensions.get("application_experience"), dict) else {}
    failures = (application.get("failure_counts") or {}).get("total", 0) if isinstance(application, dict) else 0
    if application.get("is_current") and failures == 0:
        return "No user-facing failure detected by current checks"
    if application.get("is_current") and failures:
        return "Current DNS or web checks reported failures"
    observed = dimensions.get("observed_user_impact") if isinstance(dimensions.get("observed_user_impact"), dict) else {}
    estimated = dimensions.get("estimated_user_impact") if isinstance(dimensions.get("estimated_user_impact"), dict) else {}
    state = observed.get("state") if observed.get("state") not in {None, "unknown"} else estimated.get("state")
    return operator_label(state)


def application_story(health_dimensions):
    dimensions = health_dimensions if isinstance(health_dimensions, dict) else {}
    application = dimensions.get("application_experience") if isinstance(dimensions.get("application_experience"), dict) else {}
    failures = (application.get("failure_counts") or {}).get("total", 0) if isinstance(application, dict) else 0
    if application.get("is_current") and failures == 0:
        return "The current DNS and HTTPS snapshot is succeeding; it does not establish application state across the historical incident."
    if application.get("is_current") and failures:
        return "Current DNS or HTTPS checks reported failures."
    return "Current DNS and HTTPS check evidence was unavailable."


def lifecycle_story(status):
    if status == "active":
        return "The incident is still active."
    if status == "recovering":
        return "Recovery has started but has not been confirmed."
    if status == "complete":
        return "Recovery has been confirmed."
    return "No sustained incident is currently selected."


def metric_summary(window):
    metrics = phase_summary_metrics(window)
    return {
        "sample_count": metrics.get("sample_count", 0),
        "duration_minutes": metrics.get("duration_minutes"),
        "typical_p95_ms": metrics.get("typical_p95_ms"),
        "p75_p95_ms": metrics.get("p75_p95_ms"),
        "p90_p95_ms": metrics.get("p90_p95_ms"),
        "raw_bad_count": metrics.get("raw_bad_count", 0),
        "sustained_bad_count": metrics.get("sustained_bad_count", 0),
        "sustained_bad_bucket_count": metrics.get("sustained_bad_bucket_count", 0),
        "stable_bucket_count": metrics.get("stable_bucket_count", 0),
    }


def maximum_excursions(window):
    metrics = phase_summary_metrics(window)
    return {
        "max_p95_ms": metrics.get("max_p95_ms"),
        "max_loss_pct": metrics.get("max_loss_pct"),
        "isolated_excursion_bucket_count": metrics.get("isolated_excursion_bucket_count", 0),
        "turbulence_bucket_count": metrics.get("turbulence_bucket_count", 0),
    }


def healthy_comparison_labels(scope):
    return [
        target_label(item.get("target_class"))
        for item in (scope or {}).get("unaffected_comparison_groups", [])
        if isinstance(item, dict) and item.get("target_class")
    ]


def before_incident_phase(selected_event, windows, scope):
    baseline = (windows or {}).get("baseline", {})
    metrics = phase_summary_metrics(baseline)
    available = bool(baseline.get("available"))
    sample_count = metrics.get("sample_count", 0)
    limitations = []
    if not available or sample_count < 2:
        limitations.append("Pre-incident comparison is limited.")
    if not selected_event:
        limitations.append("No sustained incident was selected, so pre-incident comparison is contextual only.")
    if not available:
        status = "limited"
        headline = "Pre-incident comparison is limited."
        summary = "No relevant pre-incident telemetry was available before the selected incident."
    elif baseline.get("assessment_code") == "baseline_unstable" or metrics.get("sustained_bad_count", 0) > 0 or metrics.get("raw_bad_count", 0) > 0:
        status = "elevated"
        headline = "Affected service was already elevated before the incident."
        summary = f"Before the incident, {target_label(selected_event.get('target_class')).lower()} already had elevated or abnormal samples, so this is not treated as a healthy baseline."
    elif sample_count < 2:
        status = "limited"
        headline = "Pre-incident comparison is limited."
        summary = f"Only {sample_count} pre-incident affected-service sample(s) were available, so normal behavior is weakly supported."
    else:
        status = "healthy"
        headline = "Affected service was healthy before the incident."
        summary = f"Before the incident, {target_label(selected_event.get('target_class')).lower()} stayed below sustained degradation thresholds."
    return {
        "available": available,
        "start": baseline.get("start"),
        "end": baseline.get("end"),
        "status": status,
        "headline": headline,
        "summary": summary,
        "affected_services": [target_label(selected_event.get("target_class"))] if selected_event else [],
        "healthy_comparisons": healthy_comparison_labels(scope),
        "representative_metrics": metric_summary(baseline),
        "maximum_excursions": maximum_excursions(baseline),
        "evidence_refs": [{"field": "windows.baseline", "reason": "pre-incident comparison window"}],
        "limitations": limitations,
    }


def during_incident_phase(selected_event, windows, scope, attribution, health_dimensions):
    degradation = (windows or {}).get("degradation", {})
    metrics = phase_summary_metrics(degradation)
    likely = supported_likely_issue(attribution)
    app = application_story(health_dimensions)
    if selected_event:
        headline = f"{target_label(selected_event.get('target_class'))} became degraded."
        summary = " ".join([
            f"Beginning at {selected_event.get('first_anomalous_at')}, abnormal samples appeared and persistence was confirmed at {selected_event.get('confirmed_at')}.",
            f"The phase is degraded because {metrics.get('sustained_bad_count', 0)} sustained bad sample(s) appeared across {metrics.get('sustained_bad_bucket_count', 0)} affected bucket(s).",
            app,
            f"The likely issue is {likely.lower()}." if likely else "The likely issue is not yet localized from available evidence.",
        ])
    else:
        headline = "No sustained incident was selected."
        summary = "No during-incident phase is available because no sustained event met the selection criteria."
    limitations = []
    if not healthy_comparison_labels(scope):
        limitations.append("Healthy comparison evidence was limited.")
    return {
        "available": bool(degradation.get("available")) and bool(selected_event),
        "start": degradation.get("start"),
        "end": degradation.get("end"),
        "status": "degraded" if selected_event else "not_available",
        "headline": headline,
        "summary": summary,
        "affected_services": [target_label(selected_event.get("target_class"))] if selected_event else [],
        "healthy_comparisons": healthy_comparison_labels(scope),
        "representative_metrics": metric_summary(degradation),
        "maximum_excursions": maximum_excursions(degradation),
        "evidence_refs": [
            {"field": "selected_event", "reason": "first anomaly and persistence confirmation"},
            {"field": "windows.degradation", "reason": "during-incident metrics and excursions"},
            {"field": "health_dimensions.application_experience", "reason": "user-facing DNS and HTTPS checks"},
            {"field": "health_dimensions.attribution", "reason": "likely issue when supported"},
        ],
        "limitations": limitations,
    }


def after_incident_phase(selected_event, windows, recovery):
    if not selected_event or not selected_event.get("recovery_candidate_at"):
        return None
    recovery_window = (windows or {}).get("recovery", {})
    metrics = phase_summary_metrics(recovery_window)
    state = selected_event.get("lifecycle_state")
    if state == "complete":
        status = "recovery_confirmed"
        headline = "Recovery was confirmed."
        summary = f"{target_label(selected_event.get('target_class'))} returned to healthy samples and remained stable through the required recovery window."
    elif selected_event.get("recovery_started_at"):
        status = "recovery_started"
        remaining = recovery.get("remaining_stable_seconds") if isinstance(recovery, dict) else None
        remaining_text = f" About {int(remaining // 60)} minute(s) remain before confirmation." if isinstance(remaining, int) and remaining > 0 else " Confirmation still requires the stable recovery window to complete."
        headline = "Recovery started but is not confirmed."
        summary = f"Healthy samples have persisted since {selected_event.get('recovery_started_at')}.{remaining_text}"
    else:
        status = "recovery_candidate"
        headline = "Recovery candidate observed."
        summary = f"A healthy sample appeared at {selected_event.get('recovery_candidate_at')}, but recovery persistence has not been satisfied."
    limitations = []
    if state != "complete":
        limitations.append("Recovery has not been confirmed.")
    return {
        "available": bool(recovery_window.get("available")),
        "start": recovery_window.get("start"),
        "end": recovery_window.get("end"),
        "status": status,
        "headline": headline,
        "summary": summary,
        "affected_services": [target_label(selected_event.get("target_class"))],
        "healthy_comparisons": [],
        "representative_metrics": metric_summary(recovery_window),
        "maximum_excursions": maximum_excursions(recovery_window),
        "evidence_refs": [
            {"field": "selected_event.recovery_candidate_at", "reason": "first healthy sample after anomaly"},
            {"field": "recovery_progress", "reason": "stable recovery duration and remaining confirmation time"},
            {"field": "windows.recovery", "reason": "post-anomaly recovery window"},
        ],
        "limitations": limitations,
        "returned_to_normal": metrics.get("raw_bad_count", 0) == 0 and metrics.get("sustained_bad_count", 0) == 0,
        "remaining_abnormal": metrics.get("raw_bad_count", 0) > 0 or metrics.get("sustained_bad_count", 0) > 0,
        "healthy_duration_seconds": recovery.get("healthy_observation_seconds") if isinstance(recovery, dict) else None,
        "remaining_stable_seconds": recovery.get("remaining_stable_seconds") if isinstance(recovery, dict) else None,
    }


def incident_phases(selected_event, windows, scope, recovery, attribution, health_dimensions):
    phases = {
        "before": before_incident_phase(selected_event, windows, scope),
        "during": during_incident_phase(selected_event, windows, scope, attribution, health_dimensions),
    }
    after = after_incident_phase(selected_event, windows, recovery)
    if after:
        phases["after"] = after
    return phases


def incident_record(selected_event, windows, scope, recovery, attribution, health_dimensions, phases=None):
    degradation = phase_summary_metrics((windows or {}).get("degradation", {}))
    status = selected_event.get("lifecycle_state") if selected_event else "no_sustained_incident"
    affected_services = [target_label(selected_event.get("target_class"))] if selected_event else []
    healthy_comparisons = healthy_comparison_labels(scope)
    likely = supported_likely_issue(attribution)
    started = selected_event.get("first_anomalous_at") if selected_event else None
    latest = (
        selected_event.get("last_anomalous_at")
        or selected_event.get("evidence_latest_at")
        if selected_event else None
    )
    title = incident_title(selected_event, attribution, health_dimensions)
    if selected_event:
        first_sentence = f"Beginning at {started}, Prime Observer detected sustained degradation on {target_label(selected_event.get('target_class')).lower()}."
    else:
        first_sentence = "Prime Observer did not select a sustained network incident from the available deterministic evidence."
    before = (phases or {}).get("before", {})
    during = (phases or {}).get("during", {})
    after = (phases or {}).get("after")
    comparison_sentence = before.get("headline") or (
        f"{', '.join(healthy_comparisons)} remained healthier during the incident."
        if healthy_comparisons else "Healthy comparison evidence was limited."
    )
    during_sentence = during.get("headline") or "During-incident evidence is unavailable."
    after_sentence = (
        after.get("headline") if after else
        operational_state(selected_event, recovery)["label"] if (recovery or {}).get("pending_targets")
        else "Recovery has not started."
    )
    likely_sentence = f"The issue appears most consistent with {likely.lower()}." if likely else "The likely issue is not yet localized from available evidence."
    narrative = " ".join([
        first_sentence,
        comparison_sentence,
        during_sentence,
        application_story(health_dimensions),
        incident_impact_text(health_dimensions) + ".",
        likely_sentence,
        after_sentence,
        lifecycle_story(status) if not (recovery or {}).get("pending_targets") else "The incident remains open.",
    ])
    return {
        "incident_id": selected_event.get("id") if selected_event else "incident-no-sustained-event",
        "title": title,
        "incident_type": title.lower().replace(" ", "_"),
        "started_at": started,
        "confirmed_at": selected_event.get("confirmed_at") if selected_event else None,
        "latest_affected_at": latest,
        "duration_minutes": duration_minutes(started, latest),
        "status": status,
        "affected_services": affected_services,
        "healthy_comparisons": healthy_comparisons,
        "likely_issue": likely or "Unknown",
        "user_facing_impact": incident_impact_text(health_dimensions),
        "confidence": selected_event.get("confidence") if selected_event else "low",
        "narrative": narrative,
        "evidence_refs": [
            {"field": "selected_event", "reason": "incident identity and lifecycle"},
            {"field": "windows.degradation", "reason": f"{degradation.get('sustained_bad_count', 0)} sustained bad sample(s)"},
            {"field": "scope_impact.unaffected_comparison_groups", "reason": "healthy comparison groups"},
            {"field": "health_dimensions.application_experience", "reason": "DNS and HTTPS user-facing checks"},
            {"field": "health_dimensions.attribution", "reason": "likely issue when supported"},
        ],
    }


def replay_evidence_refs(*refs):
    return [{"field": field, "reason": reason} for field, reason in refs]


def replay_metrics_snapshot(phase=None, extra=None):
    phase = phase if isinstance(phase, dict) else {}
    snapshot = {
        "representative_metrics": phase.get("representative_metrics") or {},
        "maximum_excursions": phase.get("maximum_excursions") or {},
        "raw_values": {},
    }
    if isinstance(extra, dict):
        snapshot["raw_values"].update(extra)
    return snapshot


def replay_milestone(milestone_id, timestamp, state, title, summary, affected_services, healthy_services, likely_issue, confidence, evidence_refs, metrics_snapshot):
    return {
        "id": milestone_id,
        "timestamp": timestamp,
        "state": state,
        "title": title,
        "summary": summary,
        "affected_services": affected_services or [],
        "healthy_services": healthy_services or [],
        "likely_issue": likely_issue or "Unknown",
        "confidence": confidence or "low",
        "evidence_refs": evidence_refs,
        "metrics_snapshot": metrics_snapshot or {"representative_metrics": {}, "maximum_excursions": {}, "raw_values": {}},
    }


def application_replay_milestone(selected_event, health_dimensions, phases, likely):
    dimensions = health_dimensions if isinstance(health_dimensions, dict) else {}
    application = dimensions.get("application_experience") if isinstance(dimensions.get("application_experience"), dict) else {}
    if not application or application.get("status") == "missing":
        return None
    failures = (application.get("failure_counts") or {}).get("total", 0)
    title = "Current DNS and web snapshot is available" if failures == 0 else "Current DNS or web snapshot reported failures"
    summary = application_story(health_dimensions)
    timestamp = application.get("generated_at") or (selected_event or {}).get("confirmed_at")
    return replay_milestone(
        "application-status-changed",
        timestamp,
        "application_status_changed",
        title,
        summary,
        (phases.get("during") or {}).get("affected_services", []),
        (phases.get("during") or {}).get("healthy_comparisons", []),
        likely,
        (selected_event or {}).get("confidence", "medium"),
        replay_evidence_refs(("health_dimensions.application_experience", "DNS and HTTPS user-facing checks")),
        replay_metrics_snapshot(phases.get("during"), {"application_failures": failures}),
    )


def external_context_replay_milestone(selected_event, internet_context, phases, likely):
    if not isinstance(internet_context, dict) or not internet_context.get("available"):
        return None
    minutes_from_event = internet_context.get("minutes_from_event_midpoint")
    if isinstance(minutes_from_event, (int, float)) and minutes_from_event > 180:
        return None
    status = internet_context.get("status")
    if status in {None, "normal", "healthy"}:
        return None
    timed_items = [
        item for item in (internet_context.get("items") or [])
        if isinstance(item, dict) and parse_ts(item.get("started") or item.get("start") or item.get("event_start"))
    ]
    if not timed_items:
        return None
    incident_start = parse_ts((selected_event or {}).get("first_anomalous_at") or (selected_event or {}).get("confirmed_at"))
    timed_items.sort(
        key=lambda item: abs((parse_ts(item.get("started") or item.get("start") or item.get("event_start")) - incident_start).total_seconds())
        if incident_start else 0
    )
    provider_event = timed_items[0]
    timestamp = provider_event.get("started") or provider_event.get("start") or provider_event.get("event_start")
    return replay_milestone(
        "external-context-changed",
        timestamp,
        "external_context_changed",
        "External provider event reported",
        (provider_event.get("description") or internet_context.get("summary") or "External context reported a material event near the incident window.") + " This is supporting context, not causal proof.",
        (phases.get("during") or {}).get("affected_services", []),
        (phases.get("during") or {}).get("healthy_comparisons", []),
        likely,
        (selected_event or {}).get("confidence", "medium"),
        replay_evidence_refs(("internet_conditions_context", "external context copied from generated local evidence")),
        replay_metrics_snapshot(phases.get("during"), {"external_context_status": status}),
    )


def operator_feedback_replay_milestone(selected_event, health_dimensions, phases, likely):
    dimensions = health_dimensions if isinstance(health_dimensions, dict) else {}
    feedback = dimensions.get("operator_impact_feedback") if isinstance(dimensions.get("operator_impact_feedback"), dict) else {}
    if not feedback or not feedback.get("is_current"):
        return None
    state = feedback.get("impact_state") or feedback.get("state")
    if not state or state == "unknown":
        return None
    timestamp = feedback.get("observed_at") or feedback.get("recorded_at") or (selected_event or {}).get("confirmed_at")
    detail = f" Operator note: {feedback.get('note')}" if feedback.get("note") else ""
    return replay_milestone(
        "operator-feedback-added",
        timestamp,
        "operator_feedback_added",
        "Operator feedback added",
        f"Operator feedback reported {operator_label(state).lower()}.{detail}".strip(),
        (phases.get("during") or {}).get("affected_services", []),
        (phases.get("during") or {}).get("healthy_comparisons", []),
        likely,
        (selected_event or {}).get("confidence", "medium"),
        replay_evidence_refs(("health_dimensions.operator_impact_feedback", "bounded local operator feedback")),
        replay_metrics_snapshot(phases.get("during"), {"operator_impact_state": state}),
    )


def incident_replay(selected_event, phases, scope, recovery, attribution, health_dimensions, internet_context=None):
    if not selected_event:
        return {"milestones": []}
    phases = phases if isinstance(phases, dict) else {}
    during = phases.get("during") if isinstance(phases.get("during"), dict) else {}
    after = phases.get("after") if isinstance(phases.get("after"), dict) else None
    affected = during.get("affected_services") or [target_label(selected_event.get("target_class"))]
    healthy = during.get("healthy_comparisons") or healthy_comparison_labels(scope)
    likely = supported_likely_issue(attribution) or "Unknown"
    confidence = selected_event.get("confidence") or "medium"
    milestones = [
        replay_milestone(
            "first-anomaly",
            selected_event.get("first_anomalous_at"),
            "first_anomaly",
            f"{target_label(selected_event.get('target_class'))} anomaly detected",
            f"Latency increased on {target_label(selected_event.get('target_class')).lower()} while {', '.join(healthy).lower() if healthy else 'comparison evidence'} remained healthier.",
            affected,
            healthy,
            "Unknown",
            "medium",
            replay_evidence_refs(("selected_event.first_anomalous_at", "first anomalous sample"), ("windows.degradation", "during-incident evidence window")),
            replay_metrics_snapshot(during, {"first_anomalous_at": selected_event.get("first_anomalous_at")}),
        )
    ]
    if selected_event.get("confirmed_at"):
        milestones.append(replay_milestone(
            "persistence-confirmed",
            selected_event.get("confirmed_at"),
            "persistence_confirmed",
            "Resolver degradation persisted" if selected_event.get("target_class") == "resolver_probe" else f"{target_label(selected_event.get('target_class'))} degradation persisted",
            during.get("summary") or "Persistence was confirmed by sustained bad samples in the incident window.",
            affected,
            healthy,
            likely,
            confidence,
            replay_evidence_refs(("selected_event.confirmed_at", "persistence confirmation"), ("incident_phases.during", "during-incident story")),
            replay_metrics_snapshot(during, {"confirmed_at": selected_event.get("confirmed_at"), "sustained_bad_count": selected_event.get("sustained_bad_count", 0)}),
        ))
    if healthy:
        milestones.append(replay_milestone(
            "affected-scope-changed",
            selected_event.get("confirmed_at") or selected_event.get("first_anomalous_at"),
            "affected_scope_changed",
            "Affected scope narrowed",
            f"{', '.join(affected)} were affected while {', '.join(healthy)} stayed healthier.",
            affected,
            healthy,
            likely,
            confidence,
            replay_evidence_refs(("scope_impact.unaffected_comparison_groups", "healthy comparison groups"), ("incident_phases.during.healthy_comparisons", "what stayed healthy")),
            replay_metrics_snapshot(during, {"affected_targets": selected_event.get("affected_targets", [])}),
        ))
    for optional in (
        application_replay_milestone(selected_event, health_dimensions, phases, likely),
        external_context_replay_milestone(selected_event, internet_context, phases, likely),
        operator_feedback_replay_milestone(selected_event, health_dimensions, phases, likely),
    ):
        if optional:
            milestones.append(optional)
    if selected_event.get("recovery_candidate_at"):
        milestones.append(replay_milestone(
            "recovery-candidate",
            selected_event.get("recovery_candidate_at"),
            "recovery_candidate",
            "Recovery candidate observed",
            (after or {}).get("summary") or "A healthy sample appeared after the last anomaly, but recovery was not confirmed yet.",
            affected,
            healthy,
            likely,
            confidence,
            replay_evidence_refs(("selected_event.recovery_candidate_at", "first healthy sample after anomaly"), ("recovery_progress", "recovery tracking")),
            replay_metrics_snapshot(after, {"recovery_candidate_at": selected_event.get("recovery_candidate_at")}),
        ))
    if selected_event.get("recovery_started_at"):
        milestones.append(replay_milestone(
            "recovery-started",
            selected_event.get("recovery_started_at"),
            "recovery_started",
            "Recovery started",
            (after or {}).get("summary") or "Healthy persistence started but the stable recovery window was not complete yet.",
            affected,
            healthy,
            likely,
            confidence,
            replay_evidence_refs(("selected_event.recovery_started_at", "healthy persistence start"), ("recovery_progress.remaining_stable_seconds", "remaining recovery confirmation time")),
            replay_metrics_snapshot(after, {"remaining_stable_seconds": (recovery or {}).get("remaining_stable_seconds")}),
        ))
    if selected_event.get("recovered_at"):
        milestones.append(replay_milestone(
            "recovery-confirmed",
            selected_event.get("recovered_at"),
            "recovery_confirmed",
            "Recovery confirmed",
            (after or {}).get("summary") or "The affected service remained healthy through the required recovery window.",
            affected,
            healthy,
            likely,
            confidence,
            replay_evidence_refs(("selected_event.recovered_at", "stable recovery window completed"), ("incident_phases.after", "recovery story")),
            replay_metrics_snapshot(after, {"recovered_at": selected_event.get("recovered_at")}),
        ))
    order = {
        "first_anomaly": 0,
        "persistence_confirmed": 1,
        "affected_scope_changed": 2,
        "application_status_changed": 3,
        "external_context_changed": 4,
        "operator_feedback_added": 5,
        "recovery_candidate": 6,
        "recovery_started": 7,
        "recovery_confirmed": 8,
    }
    terminal_recovery = any(item.get("state") == "recovery_confirmed" for item in milestones)
    milestones = sorted(milestones, key=lambda item: (
        1 if terminal_recovery and item.get("state") == "recovery_confirmed" else 0,
        item.get("timestamp") or "",
        order.get(item.get("state"), 99),
        item.get("id") or "",
    ))
    return {"milestones": milestones}


def event_list(events):
    out = []
    for event in events:
        selected = public_event(event, event.get("recovered_at") or event.get("last_anomalous_at"))
        out.append({
            "id": selected["id"],
            "type": "sustained_degradation",
            "title": "Sustained degradation",
            "start": selected["first_anomalous_at"],
            "end": selected["recovered_at"] or selected["last_anomalous_at"],
            "period": "degradation",
            "lifecycle_state": selected["lifecycle_state"],
            "details": selected,
        })
    return out


def compact_samples(samples, limit=240):
    selected = samples if len(samples) <= limit else samples[::max(1, len(samples) // limit)][:limit]
    return [{
        "ts": iso(sample["t"]),
        "source_file": "transform_latest.rows_out",
        "phase": sample.get("phase"),
        "host": sample.get("host"),
        "target_label": sample.get("target_label"),
        "target_class": sample.get("target_class"),
        "kind": sample.get("kind"),
        "p95_ms": rounded(sample.get("p95")),
        "jitter_ms": rounded(sample.get("jitter")),
        "loss_pct": rounded(sample.get("loss"), 2),
        "max_ms": rounded(sample.get("max_ms")),
        "absolute_threshold_excursion": bool(sample.get("absolute_threshold_excursion")),
        "operator_bad": bool(sample.get("operator_bad")),
        "sustained_bad": bool(sample.get("sustained_bad")),
        "learned_normal_state": sample.get("learned_normal_state"),
        "guardrail_breaches": list(sample.get("guardrail_breaches") or []),
        "incident_eligible": bool(sample.get("incident_eligible")),
    } for sample in selected]


def duration_minutes(start, end):
    start_ts = parse_ts(start)
    end_ts = parse_ts(end)
    if start_ts is None or end_ts is None:
        return None
    return rounded((end_ts - start_ts).total_seconds() / 60.0, 2)


def build_automatic_investigation(
    *,
    rows_out,
    generated_at,
    wan_series_marked=None,
    attribution=None,
    dashboard_health=None,
    health_dimensions=None,
    observations_projection=None,
    selected_event_id=None,
    historical=False,
    snapshot_written_at=None,
):
    samples = merge_marked_wan(rows_out, wan_series_marked)
    samples, suppressed_members = annotate_adaptive_eligibility(samples, health_dimensions)
    suppression = suppression_summary(suppressed_members)
    telemetry_latest_at = max((sample["t"] for sample in samples), default=generated_at)
    events, secondary_context = detect_events(samples, telemetry_latest_at)
    selected_raw = select_event(events)
    if selected_event_id is not None:
        selected_raw = next(
            (
                event
                for event in events
                if event_id(event["target_class"], event["first_anomalous_at"]) == selected_event_id
            ),
            None,
        )
    selected = public_event(selected_raw, telemetry_latest_at) if selected_raw else None
    windows = build_windows(samples, selected)
    evidence_latest_at = parse_ts(selected["evidence_latest_at"]) if selected else telemetry_latest_at
    periods = legacy_periods(samples, windows)
    timeline = timeline_rows(windows, selected)
    recovery = recovery_progress(selected)
    scope = scope_impact(selected, windows, periods)
    buckets = bucket_rollup(periods)
    observations = observation_references(observations_projection)
    episodes = episode_summary(selected, secondary_context, observations)
    evidence = evidence_argument(selected, windows, periods, scope, recovery)
    brief = operator_brief(selected, windows, periods, recovery, attribution)
    phase_attribution = (health_dimensions or {}).get("attribution") if isinstance(health_dimensions, dict) else attribution
    phases = incident_phases(selected, windows, scope, recovery, phase_attribution, health_dimensions)
    incident = incident_record(selected, windows, scope, recovery, phase_attribution, health_dimensions, phases)
    event_start = periods["during"].get("start")
    event_end = periods["during"].get("end")
    event_midpoint = midpoint(parse_ts(event_start), parse_ts(event_end)) or telemetry_latest_at
    internet_context = internet_conditions_context(event_midpoint)
    replay = incident_replay(selected, phases, scope, recovery, phase_attribution, health_dimensions, internet_context)
    scoped_health_dimensions = health_dimensions if isinstance(health_dimensions, dict) else None
    if scoped_health_dimensions:
        scoped_health_dimensions = dict(scoped_health_dimensions)
        application = scoped_health_dimensions.get("application_experience")
        if isinstance(application, dict):
            application = dict(application)
            application["temporal_scope"] = "current_snapshot_only"
            scoped_health_dimensions["application_experience"] = application
    payload = {
        "artifact_type": "completed_investigation_snapshot" if historical and selected else "current_investigation",
        "schema_version": 2,
        "semantic_model_version": SEMANTIC_MODEL_VERSION,
        "mode": "automatic",
        "generated_at": iso(generated_at),
        "generator": dict(INVESTIGATION_GENERATOR),
        "immutable": bool(historical and selected),
        "id": selected["id"].replace("event-", "investigation-") if selected else "investigation-no-sustained-incident",
        "title": (
            "Completed event investigation"
            if historical and selected
            else "Automatic current-event investigation"
            if selected
            else "No sustained network incident"
        ),
        "status": "available" if samples else "no_samples",
        "artifact_state": (
            {
                "is_current": False,
                "is_stale": False,
                "is_historical": True,
                "label": "Historical investigation",
                "stale_reason": None,
            }
            if historical and selected
            else artifact_state(selected)
        ),
        "freshness": freshness(generated_at, telemetry_latest_at, evidence_latest_at),
        "incident_record": incident,
        "incident_phases": phases,
        "incident_replay": replay,
        "incident_suppressed": suppression["incident_suppressed"],
        "suppression_reason": suppression["suppression_reason"],
        "adaptive_recovery": suppression["adaptive_recovery"],
        "baseline_transition": suppression["baseline_transition"],
        "selected_event": selected,
        "operator_brief": brief,
        "impact_assessment": (health_dimensions or {}).get("user_impact") if isinstance(health_dimensions, dict) else None,
        "dependency_state": (health_dimensions or {}).get("dependency_groups") if isinstance(health_dimensions, dict) else [],
        "health_dimensions": scoped_health_dimensions,
        "deterministic_operator_interpretation": (health_dimensions or {}).get("deterministic_operator_interpretation") if isinstance(health_dimensions, dict) else None,
        "scope_impact": scope,
        "recovery_progress": recovery,
        "episode_summary": episodes,
        "evidence_argument": evidence,
        "evidence_buckets": buckets,
        "secondary_context": secondary_context,
        "windows": windows,
        "timeline": timeline,
        "periods": periods,
        "requested_window": {"start": event_start, "end": event_end, "duration_minutes": duration_minutes(event_start, event_end)},
        "context_window": {
            "start": iso(min((sample["t"] for sample in samples), default=None)),
            "end": iso(max((sample["t"] for sample in samples), default=None)),
            "pad_minutes": None,
        },
        "event_window": {
            "start": event_start,
            "end": event_end,
            "duration_minutes": duration_minutes(event_start, event_end),
            "context_start": iso(min((sample["t"] for sample in samples), default=None)),
            "context_end": iso(max((sample["t"] for sample in samples), default=None)),
        },
        "thresholds": {
            "wan_bad_p95_ms": WAN_BAD["p95"],
            "wan_bad_jitter_ms": WAN_BAD["jitter"],
            "wan_bad_loss_pct": WAN_BAD["loss"],
            "wan_bad_persistence": WAN_BAD_PERSISTENCE,
            "turbulence_min_raw_bad": TURBULENCE_MIN_RAW_BAD,
            "bucket_minutes": HEAT_BIN_MINUTES,
            "recovery_healthy_persistence": RECOVERY_HEALTHY_PERSISTENCE,
            "recovery_stable_window_minutes": RECOVERY_STABLE_WINDOW_MINUTES,
        },
        "target_groups": target_group_summaries(samples),
        "observation_references": observations,
        "events": event_list(events),
        "navigation": {"first_event": None, "last_event": None, "events": {}},
        "event_neighborhoods": [],
        "timeline_samples": compact_samples(samples),
        "dns_context": {"available": False, "status": "unavailable", "reason": "Automatic investigation does not refresh optional DNS context."},
        "sources": {
            "telemetry_files": [],
            "observations": "viz/observations.json",
            "internet_conditions": source_path(VIZ_DIR / "internet_conditions.json"),
        },
        "provenance": {
            "producer": "bin/investigation_model.py",
            "transform_attribution_generated_at": (attribution or {}).get("generated_at") if isinstance(attribution, dict) else None,
            "dashboard_health_generated_at": (dashboard_health or {}).get("generated_at") if isinstance(dashboard_health, dict) else None,
        },
        "notes": [
            "Prime Observer automatic investigation output is deterministic telemetry evidence, not external interpretation.",
            "Automatic mode uses baseline, degradation, and recovery windows derived from event lifecycle boundaries.",
        ],
    }
    if historical and selected:
        payload["snapshot_written_at"] = iso(snapshot_written_at or generated_at)
    if not selected:
        payload["message"] = "No sustained network incident is present in the available evidence."
    if suppression["incident_suppressed"]:
        payload["suppressed_incident_context"] = suppression
        if not selected:
            payload["message"] = "No active incident is present because elevated resolver latency matches an established degraded baseline."
    if internet_context is not None:
        payload["internet_conditions_context"] = internet_context
    payload["provenance"]["event_semantic_hash"] = event_semantic_hash(payload)
    payload["provenance"]["semantic_hash"] = payload["provenance"]["event_semantic_hash"]
    return payload


def invalid_snapshot_entry(path, *, error_type, error_message, detected_at=None):
    return {
        "snapshot_path": f"investigations/{path.name}",
        "event_id": path.stem or None,
        "error_type": error_type,
        "error_message": error_message,
        "detected_at": iso(detected_at) if detected_at is not None else None,
    }


def load_snapshot_for_catalog(path):
    return load_completed_snapshot(path)


def build_investigation_catalog(investigations_dir=INVESTIGATIONS_DIR, generated_at=None):
    return build_completed_history_projection(
        investigations_dir,
        generated_at=generated_at,
        generator=INVESTIGATION_GENERATOR,
    )["catalog"]


def serialize_json(payload):
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def existing_snapshot_state(path):
    if not path.exists():
        return {"state": "missing"}
    snapshot, error_type, error_message = load_snapshot_for_catalog(path)
    if error_type:
        return {"state": "invalid", "error_type": error_type, "error_message": error_message}
    return {"state": "valid", "snapshot": snapshot}


def write_json_once(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = existing_snapshot_state(path)
    if existing["state"] == "valid":
        return {"written": False, "state": "unchanged"}
    if existing["state"] == "invalid":
        return {
            "written": False,
            "state": "invalid_existing",
            "error_type": existing["error_type"],
            "error_message": existing["error_message"],
        }

    body = serialize_json(payload).encode("utf-8")
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            "wb",
            delete=False,
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
        ) as f:
            tmp_path = Path(f.name)
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        os.link(tmp_path, path)
    except FileExistsError:
        return {"written": False, "state": "race_lost"}
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass
    return {"written": True, "state": "written"}


def snapshot_file_versions(investigations_dir):
    versions = {}
    try:
        for path in Path(investigations_dir).glob("*.json"):
            stat = path.stat()
            versions[path] = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    except OSError:
        return None
    return versions


def write_completed_investigation_history(
    *,
    rows_out,
    generated_at,
    wan_series_marked=None,
    attribution=None,
    dashboard_health=None,
    health_dimensions=None,
    observations_projection=None,
    investigations_dir=INVESTIGATIONS_DIR,
    catalog_path=INVESTIGATION_CATALOG_OUT,
    current_investigation=None,
):
    current = current_investigation or build_automatic_investigation(
        rows_out=rows_out,
        generated_at=generated_at,
        wan_series_marked=wan_series_marked,
        attribution=attribution,
        dashboard_health=dashboard_health,
        health_dimensions=health_dimensions,
        observations_projection=observations_projection,
    )
    completed_events = [
        event
        for event in current.get("events") or []
        if event.get("lifecycle_state") == "complete" and event.get("id")
    ]
    initial_versions = snapshot_file_versions(investigations_dir)
    projection = build_completed_history_projection(
        investigations_dir,
        generated_at=generated_at,
        generator=INVESTIGATION_GENERATOR,
    )
    represented_identities = {
        item["canonical_event_id"]
        for item in projection["catalog"].get("canonical_events", [])
    } | {
        item["canonical_event_id"]
        for item in projection["catalog"].get("identity_conflicts", [])
    }
    untrusted_legacy_event_ids = {
        item.get("event_id")
        for item in (
            projection["catalog"].get("invalid_snapshots", [])
            + projection["catalog"].get("identity_incomplete_snapshots", [])
        )
        if item.get("event_id")
    }
    written = []
    invalid = []
    identity_errors = []
    for completed_event in completed_events:
        completed_event_id = completed_event["id"]
        details = completed_event.get("details") if isinstance(completed_event.get("details"), dict) else {}
        recovered_at = parse_completed_timestamp(details.get("recovered_at"))
        canonical_id = canonical_completed_event_id(details.get("target_class"), recovered_at)
        if canonical_id is None:
            identity_errors.append({
                "event_id": completed_event_id,
                "error_type": "identity_incomplete",
                "error_message": "Completed event is missing a valid target_class or recovered_at timestamp.",
            })
            continue
        if completed_event_id in untrusted_legacy_event_ids:
            identity_errors.append({
                "event_id": completed_event_id,
                "canonical_event_id": canonical_id,
                "error_type": "untrusted_existing_evidence",
                "error_message": "An invalid or identity-incomplete historical file already uses this legacy event id.",
            })
            continue
        if canonical_id in represented_identities:
            continue
        snapshot_path = investigations_dir / f"{canonical_id}.json"
        existing = existing_snapshot_state(snapshot_path)
        if existing["state"] == "valid":
            represented_identities.add(canonical_id)
            continue
        if existing["state"] == "invalid":
            invalid.append(invalid_snapshot_entry(
                snapshot_path,
                error_type=existing["error_type"],
                error_message=existing["error_message"],
                detected_at=generated_at,
            ))
            continue
        snapshot_rows = [
            row for row in rows_out
            if recovered_at is None or (parse_ts(row.get("ts")) or recovered_at) <= recovered_at
        ]
        snapshot_marked = [
            item for item in (wan_series_marked or [])
            if recovered_at is None or (parse_ts(item.get("t")) or recovered_at) <= recovered_at
        ]
        snapshot = build_automatic_investigation(
            rows_out=snapshot_rows,
            generated_at=generated_at,
            wan_series_marked=snapshot_marked,
            attribution=attribution,
            dashboard_health=dashboard_health,
            health_dimensions=health_dimensions,
            observations_projection=observations_projection,
            selected_event_id=completed_event_id,
            historical=True,
            snapshot_written_at=generated_at,
        )
        write_result = write_json_once(snapshot_path, snapshot)
        if write_result["written"]:
            written.append(canonical_id)
            represented_identities.add(canonical_id)
        elif write_result.get("state") == "invalid_existing":
            invalid.append(invalid_snapshot_entry(
                snapshot_path,
                error_type=write_result.get("error_type"),
                error_message=write_result.get("error_message"),
                detected_at=generated_at,
            ))

    # Reuse this run's projection when the archive stayed unchanged. Rescan
    # after publishing or when a concurrent change may affect the catalog.
    if written or initial_versions is None or snapshot_file_versions(investigations_dir) != initial_versions:
        del projection
        projection = build_completed_history_projection(
            investigations_dir,
            generated_at=generated_at,
            generator=INVESTIGATION_GENERATOR,
        )
    catalog = projection["catalog"]
    write_json_atomic(catalog_path, catalog)
    return {
        "snapshots_written": written,
        "invalid_snapshots": invalid or catalog.get("invalid_snapshots", []),
        "identity_errors": identity_errors,
        "identity_conflicts": catalog.get("identity_conflicts", []),
        "snapshot_count": catalog.get("physical_snapshot_count", 0),
        "canonical_event_count": catalog.get("canonical_event_count", 0),
        "catalog": catalog,
        "canonical_snapshots": projection["canonical_snapshots"],
    }


def event_semantic_payload(payload):
    def semantic_metrics(metrics):
        if not isinstance(metrics, dict):
            return None
        return {
            "wan_samples": metrics.get("wan_samples"),
            "raw_bad_count": metrics.get("raw_bad_count"),
            "sustained_bad_count": metrics.get("sustained_bad_count"),
            "turbulence_bucket_count": metrics.get("turbulence_bucket_count"),
            "max_p95_ms": metrics.get("max_p95_ms"),
            "max_jitter_ms": metrics.get("max_jitter_ms"),
            "max_loss_pct": metrics.get("max_loss_pct"),
        }
    selected = payload.get("selected_event") if isinstance(payload.get("selected_event"), dict) else {}
    incident = payload.get("incident_record") if isinstance(payload.get("incident_record"), dict) else {}
    selected_keys = (
        "id",
        "target_class",
        "lifecycle_state",
        "first_anomalous_at",
        "confirmed_at",
        "last_anomalous_at",
        "recovery_candidate_at",
        "recovery_started_at",
        "recovered_at",
        "affected_targets",
        "severity",
        "confidence",
        "selection_reason",
        "raw_bad_count",
        "sustained_bad_count",
        "max_p95_ms",
        "max_jitter_ms",
        "max_loss_pct",
    )
    artifact = payload.get("artifact_state") if isinstance(payload.get("artifact_state"), dict) else {}
    windows = payload.get("windows") if isinstance(payload.get("windows"), dict) else {}
    timeline = payload.get("timeline") if isinstance(payload.get("timeline"), list) else []
    return {
        "schema_version": payload.get("schema_version"),
        "mode": payload.get("mode"),
        "id": payload.get("id"),
        "status": payload.get("status"),
        "artifact_state": {
            "is_current": artifact.get("is_current"),
            "is_stale": artifact.get("is_stale"),
            "is_historical": artifact.get("is_historical"),
            "label": artifact.get("label"),
            "stale_reason": artifact.get("stale_reason"),
        },
        "incident_record": {
            "incident_id": incident.get("incident_id"),
            "title": incident.get("title"),
            "incident_type": incident.get("incident_type"),
            "started_at": incident.get("started_at"),
            "confirmed_at": incident.get("confirmed_at"),
            "latest_affected_at": incident.get("latest_affected_at"),
            "duration_minutes": incident.get("duration_minutes"),
            "status": incident.get("status"),
            "affected_services": incident.get("affected_services"),
            "healthy_comparisons": incident.get("healthy_comparisons"),
            "likely_issue": incident.get("likely_issue"),
            "user_facing_impact": incident.get("user_facing_impact"),
            "confidence": incident.get("confidence"),
            "narrative": incident.get("narrative"),
        },
        "selected_event": {key: selected.get(key) for key in selected_keys},
        "secondary_context": payload.get("secondary_context"),
        "health_dimensions": semantic_health_dimensions(payload.get("health_dimensions")),
        "windows": {
            name: {
                "available": window.get("available"),
                "assessment_code": window.get("assessment_code"),
                "assessment_label": window.get("assessment_label"),
                "summary": window.get("summary"),
                "tone": window.get("tone"),
                "confidence": window.get("confidence"),
                "supporting_metrics": semantic_metrics(window.get("supporting_metrics")) if name in {"baseline", "degradation"} else None,
            }
            for name, window in windows.items()
            if isinstance(window, dict)
        },
        "timeline": [
            {
                "phase": row.get("phase"),
                "assessment_code": row.get("assessment_code"),
                "assessment_label": row.get("assessment_label"),
                "summary": row.get("summary"),
                "tone": row.get("tone"),
                "confidence": row.get("confidence"),
                "affected_probes": row.get("affected_probes"),
                "supporting_metrics": semantic_metrics(row.get("supporting_metrics")) if row.get("phase") in {"Baseline", "Degradation"} else None,
            }
            for row in timeline
            if isinstance(row, dict)
        ],
        "message": payload.get("message"),
    }


def event_semantic_hash(payload):
    encoded = json.dumps(event_semantic_payload(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def semantic_hash(payload):
    return event_semantic_hash(payload)


def load_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def existing_event_semantic_hash(existing_payload):
    return ((existing_payload.get("provenance") or {}).get("event_semantic_hash")
        or (existing_payload.get("provenance") or {}).get("semantic_hash"))


def artifact_rewrite_needed(existing_payload, new_payload):
    if not isinstance(existing_payload, dict):
        return True
    if existing_event_semantic_hash(existing_payload) != existing_event_semantic_hash(new_payload):
        return True
    old_freshness = existing_payload.get("freshness") if isinstance(existing_payload.get("freshness"), dict) else {}
    new_freshness = new_payload.get("freshness") if isinstance(new_payload.get("freshness"), dict) else {}
    if old_freshness.get("telemetry_latest_at") != new_freshness.get("telemetry_latest_at"):
        return True
    if existing_payload.get("artifact_state") != new_payload.get("artifact_state"):
        return True
    for key in ("artifact_type", "generator", "immutable"):
        if existing_payload.get(key) != new_payload.get(key):
            return True
    return False


def assistant_semantic_changed(existing_payload, new_payload):
    if not isinstance(existing_payload, dict):
        return True
    return existing_event_semantic_hash(existing_payload) != existing_event_semantic_hash(new_payload)


def mark_stale_against_telemetry(payload, telemetry_latest_at):
    current = parse_ts(((payload.get("freshness") or {}).get("telemetry_latest_at")))
    if current is None or telemetry_latest_at is None or telemetry_latest_at <= current:
        return payload
    updated = json.loads(json.dumps(payload))
    updated["artifact_state"] = {
        "is_current": False,
        "is_stale": True,
        "is_historical": bool((payload.get("artifact_state") or {}).get("is_historical")),
        "label": "Stale investigation",
        "stale_reason": "Available telemetry is newer than the investigation freshness timestamp.",
    }
    return updated


def write_json_atomic(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w") as f:
        f.write(serialize_json(payload))
    tmp.replace(path)


def write_if_changed(path, payload):
    existing = load_json(path)
    if not artifact_rewrite_needed(existing, payload):
        return {"artifact_written": False, "assistant_semantic_changed": False}
    semantic_changed = assistant_semantic_changed(existing, payload)
    write_json_atomic(path, payload)
    return {"artifact_written": True, "assistant_semantic_changed": semantic_changed}
