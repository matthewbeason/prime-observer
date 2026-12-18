#!/usr/bin/env python3
from pathlib import Path
import csv
import datetime as dt
import hashlib
import json
import os
from collections import defaultdict
from contextlib import closing
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from target_metadata import (
    GATEWAY_HOST,
    is_gateway_probe,
    is_wan_probe,
    target_metadata,
)
from health_model import (
    ATTRIBUTION_CUT_MINUTES,
    HEAT_BIN_MINUTES,
    WAN_BAD,
    WAN_BAD_PERSISTENCE,
    bucket_start,
    is_turbulence_bucket,
    is_wan_bad,
    lan_elevation,
)
from health_dimensions import evaluate_health_dimensions, load_application_experience, load_diagnostic_evidence, load_operator_impact_feedback
from semantic_health import (
    SEMANTIC_MODEL_VERSION,
    application_checks_healthy,
    durable_baseline_for_sample,
    evaluate_wan_sample,
    mark_wan_semantics,
)
from observation_domain import (
    OBSERVATION_PROJECTION_MODEL_VERSION,
    build_attribution_observations,
    build_episode_observations,
    build_projection,
)
from investigation_model import (
    build_automatic_investigation,
    event_id,
    prepare_incident_lifecycle,
    select_event,
    write_completed_investigation_history,
    write_if_changed as write_investigation_if_changed,
)
from interval_summary import build_interval_summary, latest_bucket_interval
from incident_similarity import build_incident_similarity
from operational_learnings import build_operational_learnings
from time_context import build_time_context
from mesh_context import refresh_mesh_context
from pipeline_integrity import COMPLETION_RECEIPT
from raw_observation_source import (
    CSV_ONLY,
    SQLITE_ONLY,
    log_read_diagnostics,
    read_raw_observations,
)
import storage

BASE = Path(__file__).resolve().parents[1]
DATA_DIR = BASE / "data"
VIZ_DIR  = BASE / "viz"
OUT      = VIZ_DIR / "latest.csv"
ATTRIBUTION_OUT = VIZ_DIR / "network_attribution.json"
OBSERVATIONS_OUT = VIZ_DIR / "observations.json"
DASHBOARD_HEALTH_OUT = VIZ_DIR / "dashboard_health.json"
BASELINE_HISTORY_OUT = VIZ_DIR / "baseline_history.json"
INTERVAL_SUMMARY_OUT = VIZ_DIR / "interval_summary.json"
INCIDENT_SIMILARITY_OUT = VIZ_DIR / "incident_similarity.json"
OPERATIONAL_LEARNINGS_OUT = VIZ_DIR / "operational_learnings.json"
TIME_CONTEXT_OUT = VIZ_DIR / "time_context.json"
INVESTIGATION_OUT = VIZ_DIR / "investigation.json"
DIAGNOSTIC_EVIDENCE_IN = VIZ_DIR / "diagnostic_evidence.json"
APPLICATION_EXPERIENCE_IN = VIZ_DIR / "application_experience.json"
OPERATOR_IMPACT_FEEDBACK_IN = VIZ_DIR / "operator_impact_feedback.json"
INTERNET_CONDITIONS_IN = VIZ_DIR / "internet_conditions.json"
APS_POWER_CONTEXT_IN = VIZ_DIR / "aps_power_context.json"

WINDOW_HOURS = 24  # align with dashboard
WINDOW = dt.timedelta(hours=WINDOW_HOURS)
RAW_OBSERVATION_DATABASE = storage.DEFAULT_DATABASE
RAW_READ_POLICY_ENVIRONMENT = "PRIME_OBSERVER_RAW_READ_POLICY"
INCIDENT_SIMILARITY_ENABLED_ENVIRONMENT = "PRIME_OBSERVER_ENABLE_INCIDENT_SIMILARITY"
OPERATIONAL_LEARNINGS_ENABLED_ENVIRONMENT = "PRIME_OBSERVER_ENABLE_OPERATIONAL_LEARNINGS"

# Keep the historical bakeoff_*.csv naming for compatibility, but treat these
# files as Prime Observer telemetry history now that the provider bakeoff phase
# is over.
TELEMETRY_PATTERN = "bakeoff_*.csv"
BASELINE_FILE_COUNT = 10
BASELINE_ACTIVE_SOURCE_FILES = 2
BASELINE_HISTORY_SCHEMA_VERSION = 1
BASELINE_HISTORY_MODEL_VERSION = "prime_observer.baseline_history.v1"
BASELINE_HISTORY_MIN_SAMPLES = 24
BASELINE_HISTORY_MIN_SOURCE_FILES = 2
BASELINE_HISTORY_MAX_VERSIONS = 5
BASELINE_HISTORY_STALE_DAYS = 21
BASELINE_CHANGE_DELTA_PCT = 10.0
BASELINE_HISTORY_RECENT_SAMPLES = 3
BASELINE_RECOVERY_IMPROVEMENT_DELTA_PCT = 35.0
_BASELINE_RAW_CACHE = None

TARGET_COLUMNS = ("target_label", "target_class")
BASELINE_COLUMNS = ("baseline_p95", "baseline_delta_pct", "baseline_sample_count")


def sanitize_field(s: str) -> str:
    if s is None:
        return ""
    return " | ".join(str(s).splitlines()).replace("\t", " ").strip()


def telemetry_files():
    if _raw_source_policy() == CSV_ONLY:
        return sorted(DATA_DIR.glob(TELEMETRY_PATTERN))
    with closing(storage.connect_read_only(RAW_OBSERVATION_DATABASE)) as connection:
        names = storage.raw_observation_source_files(connection, pattern=TELEMETRY_PATTERN)
    return [BASE / name if not Path(name).is_absolute() else Path(name) for name in names]


def _raw_source_policy():
    configured = os.environ.get(RAW_READ_POLICY_ENVIRONMENT)
    if configured:
        return configured
    # Isolated unit fixtures that replace DATA_DIR without replacing the DB are
    # explicit CSV fixtures, not a production fallback path.
    if RAW_OBSERVATION_DATABASE.parent.resolve() != DATA_DIR.resolve():
        return CSV_ONLY
    return SQLITE_ONLY


def optional_claim_output_enabled(environment_name):
    return os.environ.get(environment_name, "").strip().lower() in {"1", "true", "yes", "on"}


def disabled_incident_similarity(generated_at):
    return {
        "schema_version": 1,
        "model_version": "prime_observer.incident_similarity.v1",
        "generated_at": generated_at.isoformat(),
        "status": "disabled",
        "reason": "pre_soak_stabilization",
        "current_incident": None,
        "matches": [],
    }


def disabled_operational_learnings(generated_at):
    return {
        "schema_version": 1,
        "model_version": "prime_observer.operational_learnings.v1",
        "generated_at": generated_at.isoformat(),
        "status": "disabled",
        "reason": "pre_soak_stabilization",
        "learning_version": "operational_learning.phase_1",
        "insights": [],
    }


def _read_source_rows(path, *, start="1970-01-01T00:00:00+00:00", end="2100-01-01T00:00:00+00:00"):
    return read_raw_observations(
        start,
        end,
        data_directory=DATA_DIR,
        database=RAW_OBSERVATION_DATABASE,
        source_files=(path,),
        source_policy=_raw_source_policy(),
    )


def newest_by_mtime():
    files = telemetry_files()
    if not files:
        return None
    return max(files, key=lambda p: p.stat().st_mtime)


def recent_baseline_files():
    files = telemetry_files()
    if not files:
        return []
    return files[-min(len(files), BASELINE_FILE_COUNT):]


def parse_ts(ts: str):
    try:
        return dt.datetime.fromisoformat(ts)
    except Exception:
        return None


def parse_float(value, fallback=None):
    try:
        return float(str(value).strip())
    except Exception:
        return fallback


def js_round(value):
    return int(value + 0.5)


def median(values):
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    n = len(vals)
    mid = n // 2
    if n % 2 == 1:
        return vals[mid]
    return (vals[mid - 1] + vals[mid]) / 2.0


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


def rounded(value, digits=1):
    if value is None:
        return None
    return round(value, digits)


def iso(value):
    return value.isoformat() if isinstance(value, dt.datetime) else None


def compute_hourly_wan_baseline():
    """Return hourly WAN p95 medians and sample counts using recent telemetry history."""
    by_hour = defaultdict(list)
    used_files = []

    for src, source_rows in _baseline_rows_by_file():
        try:
            row_count = 0
            for r in source_rows:
                host = str(r.get("host") or "").strip()
                if target_metadata(host)["target_class"] != "internet_probe":
                    continue
                t = parse_ts(str(r.get("ts") or ""))
                p95 = parse_float(r.get("p95_ms"), None)
                if t is None or p95 is None:
                    continue
                by_hour[t.hour].append(p95)
                row_count += 1
            if row_count:
                used_files.append(src.name)

        except Exception as exc:
            print(f"Warning: skipped baseline source {src.name}: {exc}")
            continue

    baseline = {}
    for hour, vals in by_hour.items():
        m = median(vals)
        if m is not None:
            baseline[hour] = m

    sample_counts = {hour: len(vals) for hour, vals in by_hour.items()}

    return baseline, sample_counts, used_files


def baseline_target_key(sample):
    member = sample.get("member_id") or sample.get("host") or "unknown"
    return "|".join([
        str(sample.get("phase") or "FIBER"),
        str(sample.get("target_class") or "unknown_probe"),
        str(member),
    ])


def baseline_identity(sample):
    return {
        "phase": sample.get("phase"),
        "target_class": sample.get("target_class"),
        "host": sample.get("host"),
        "member_id": sample.get("member_id"),
        "role": sample.get("role"),
        "endpoint": sample.get("endpoint") or sample.get("host"),
        "provider": sample.get("provider"),
    }


def telemetry_sample_from_row(row, source_name):
    row = dict(row)
    row = apply_target_fields(row)
    t = parse_ts(row.get("ts", ""))
    if t is None:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    host = (row.get("host") or "").strip()
    p95 = parse_float(row.get("p95_ms"), None)
    if not host or p95 is None:
        return None
    meta = target_metadata(host)
    sent = parse_float(row.get("sent"), None)
    received = parse_float(row.get("received"), None)
    timeout = bool(sent and received is not None and received <= 0)
    return {
        "t": t,
        "source_file": source_name,
        "phase": str(row.get("phase_label") or "FIBER").strip().upper(),
        "host": host,
        "target_class": meta.get("target_class") or row.get("target_class") or "unknown_probe",
        "member_id": meta.get("member_id") or host,
        "role": meta.get("role"),
        "endpoint": meta.get("endpoint") or host,
        "provider": meta.get("provider"),
        "p95": p95,
        "jitter": parse_float(row.get("jitter_ms"), 0.0) or 0.0,
        "loss": parse_float(row.get("loss_pct"), 0.0) or 0.0,
        "timeout": timeout,
    }


def baseline_samples_from_files():
    samples = []
    used_files = []
    for src, source_rows in _baseline_rows_by_file():
        file_count = 0
        try:
            for row in source_rows:
                sample = telemetry_sample_from_row(row, src.name)
                if sample is None:
                    continue
                samples.append(sample)
                file_count += 1
        except Exception as exc:
            print(f"Warning: skipped durable baseline source {src.name}: {exc}")
            continue
        if file_count:
            used_files.append(src.name)
    return samples, used_files


def _baseline_rows_by_file():
    global _BASELINE_RAW_CACHE
    if _BASELINE_RAW_CACHE is not None:
        return _BASELINE_RAW_CACHE
    files = recent_baseline_files()
    if not files:
        _BASELINE_RAW_CACHE = []
        return _BASELINE_RAW_CACHE
    selection = read_raw_observations(
        "1970-01-01T00:00:00+00:00",
        "2100-01-01T00:00:00+00:00",
        data_directory=DATA_DIR,
        database=RAW_OBSERVATION_DATABASE,
        source_files=files,
        source_policy=_raw_source_policy(),
        include_provenance=True,
    )
    grouped = {src.name: [] for src in files}
    for row in selection.rows:
        grouped.setdefault(Path(str(row.get("_source_file") or "")).name, []).append(row)
    _BASELINE_RAW_CACHE = [(src, grouped.get(src.name, [])) for src in files]
    return _BASELINE_RAW_CACHE


def load_baseline_history(path):
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("schema_version") != BASELINE_HISTORY_SCHEMA_VERSION:
        return None
    if not isinstance(payload.get("targets"), dict):
        return None
    return payload


def app_checks_healthy(application_experience):
    return application_checks_healthy(application_experience)


def observed_impact_safe(operator_impact_feedback):
    if not isinstance(operator_impact_feedback, dict):
        return True
    return operator_impact_feedback.get("impact_state") in {None, "unknown", "none_observed", "minor_slowness"}


def target_stats(samples):
    if not samples:
        return {
            "window": {"start": None, "end": None},
            "sample_count": 0,
            "median": None,
            "p75": None,
            "p90": None,
            "p95": None,
            "jitter_range": {"min": None, "max": None},
            "loss_rate": None,
            "timeout_rate": None,
        }
    p95 = [sample["p95"] for sample in samples]
    jitter = [sample["jitter"] for sample in samples]
    loss = [sample["loss"] for sample in samples]
    timeouts = [sample for sample in samples if sample.get("timeout")]
    start = min(sample["t"] for sample in samples)
    end = max(sample["t"] for sample in samples)
    return {
        "window": {"start": iso(start), "end": iso(end)},
        "sample_count": len(samples),
        "median": rounded(percentile(p95, 50), 1),
        "p75": rounded(percentile(p95, 75), 1),
        "p90": rounded(percentile(p95, 90), 1),
        "p95": rounded(percentile(p95, 95), 1),
        "jitter_range": {"min": rounded(min(jitter), 1), "max": rounded(max(jitter), 1)},
        "loss_rate": rounded(sum(loss) / len(loss), 3) if loss else None,
        "timeout_rate": rounded(len(timeouts) / len(samples), 4) if samples else None,
    }


def baseline_guardrail_status(samples, *, application_experience, operator_impact_feedback):
    breaches = []
    loss_breach_rate = len([sample for sample in samples if sample["loss"] > WAN_BAD["loss"]]) / len(samples) if samples else 0.0
    if loss_breach_rate >= 0.1:
        breaches.append("packet_loss_above_threshold")
    if any(sample.get("timeout") for sample in samples):
        breaches.append("timeout")
    target_class = samples[0].get("target_class") if samples else None
    if target_class == "resolver_probe" and not app_checks_healthy(application_experience):
        breaches.append("application_checks_unhealthy")
    if not observed_impact_safe(operator_impact_feedback):
        breaches.append("reported_major_or_confirmed_impact")
    p95_values = [sample["p95"] for sample in samples]
    if len(p95_values) >= BASELINE_HISTORY_MIN_SAMPLES:
        older = percentile(p95_values[:-BASELINE_HISTORY_RECENT_SAMPLES] or p95_values, 50)
        recent = percentile(p95_values[-BASELINE_HISTORY_RECENT_SAMPLES:], 50)
        if older and recent and ((recent - older) / older) * 100.0 >= 35.0:
            breaches.append("rapid_worsening")
        if older and recent and ((older - recent) / older) * 100.0 >= BASELINE_RECOVERY_IMPROVEMENT_DELTA_PCT:
            breaches.append("post_recovery_stabilizing")
    return {"status": "breached" if breaches else "clear", "breaches": breaches}


def baseline_change(previous, stats):
    if not previous:
        return "accepted", "Initial durable baseline learned from historical telemetry."
    previous_median = previous.get("median")
    current_median = stats.get("median")
    if previous_median and current_median:
        delta = ((current_median - previous_median) / previous_median) * 100.0
        if abs(delta) >= BASELINE_CHANGE_DELTA_PCT:
            direction = "higher" if delta > 0 else "lower"
            return "changed", f"Median p95 moved {abs(delta):.1f}% {direction} than previous accepted baseline."
    return "retained", "Historical telemetry remains within previous accepted baseline range."


def build_baseline_history(*, generated_at, previous_history=None, application_experience=None, operator_impact_feedback=None):
    samples, used_files = baseline_samples_from_files()
    grouped = defaultdict(list)
    for sample in samples:
        grouped[baseline_target_key(sample)].append(sample)
    previous_targets = (previous_history or {}).get("targets") if isinstance(previous_history, dict) else {}
    previous_targets = previous_targets if isinstance(previous_targets, dict) else {}
    targets = {}
    max_previous_version = 0
    for target in previous_targets.values():
        try:
            max_previous_version = max(max_previous_version, int(target.get("baseline_version", 0)))
        except Exception:
            continue
    next_version = max_previous_version + 1
    blocked = {}
    for key in sorted(set(grouped) | set(previous_targets)):
        all_target_samples = sorted(grouped.get(key, []), key=lambda item: item["t"])
        all_source_files = sorted({sample["source_file"] for sample in all_target_samples})
        # The active durable baseline is the recent normal now: use the newest
        # two telemetry source files while preserving older accepted ranges in
        # version_history. The two-file window matches the existing minimum
        # source-file requirement, so adaptation remains deterministic and
        # explainable without letting very old samples permanently vote.
        selected_source_files = set(all_source_files[-BASELINE_ACTIVE_SOURCE_FILES:])
        target_samples = [sample for sample in all_target_samples if sample["source_file"] in selected_source_files]
        previous = previous_targets.get(key) if isinstance(previous_targets.get(key), dict) else None
        if not target_samples:
            if previous:
                retained = dict(previous)
                retained["baseline_change_status"] = "retained_no_current_evidence"
                targets[key] = retained
            continue
        stats = target_stats(target_samples)
        source_files = sorted({sample["source_file"] for sample in target_samples})
        guardrail = baseline_guardrail_status(target_samples, application_experience=application_experience, operator_impact_feedback=operator_impact_feedback)
        reasons = []
        if stats["sample_count"] < BASELINE_HISTORY_MIN_SAMPLES:
            reasons.append("insufficient_samples")
        if len(source_files) < BASELINE_HISTORY_MIN_SOURCE_FILES:
            reasons.append("insufficient_source_files")
        if guardrail["status"] != "clear":
            reasons.extend(guardrail["breaches"])
        if reasons:
            blocked[key] = {"identity": baseline_identity(target_samples[0]), "reasons": list(dict.fromkeys(reasons)), "sample_count": stats["sample_count"], "source_files": source_files}
            if previous:
                retained = dict(previous)
                retained["baseline_change_status"] = "retained_guardrail_or_insufficient_evidence"
                retained["blocked_update"] = {"guardrail_status": guardrail, "reasons": list(dict.fromkeys(reasons)), "sample_count": stats["sample_count"], "source_files": source_files}
                targets[key] = retained
            continue
        status, explanation = baseline_change(previous, stats)
        version = int(previous.get("baseline_version", 0)) if previous and status == "retained" else next_version
        if not previous or status != "retained":
            next_version += 1
        history = list((previous or {}).get("version_history") or [])[-(BASELINE_HISTORY_MAX_VERSIONS - 1):]
        if previous and status != "retained":
            history.append({
                "baseline_version": previous.get("baseline_version"),
                "median": previous.get("median"),
                "p95": previous.get("p95"),
                "window": previous.get("window"),
                "accepted_state": previous.get("accepted_state"),
            })
        targets[key] = {
            "identity": baseline_identity(target_samples[0]),
            "baseline_version": version,
            "window": stats["window"],
            "sample_count": stats["sample_count"],
            "median": stats["median"],
            "p75": stats["p75"],
            "p90": stats["p90"],
            "p95": stats["p95"],
            "jitter_range": stats["jitter_range"],
            "loss_rate": stats["loss_rate"],
            "timeout_rate": stats["timeout_rate"],
            "confidence": "high" if stats["sample_count"] >= BASELINE_HISTORY_MIN_SAMPLES * 2 else "medium",
            "accepted_state": "elevated_but_stable" if (stats["median"] or 0) > WAN_BAD["p95"] else "within_target",
            "previous_baseline_summary": None if not previous else {"baseline_version": previous.get("baseline_version"), "median": previous.get("median"), "p95": previous.get("p95"), "accepted_state": previous.get("accepted_state")},
            "change_explanation": explanation,
            "baseline_change_status": status,
            "guardrail_status": guardrail,
            "source_files": source_files,
            "source_time_coverage": stats["window"],
            "version_history": history[-BASELINE_HISTORY_MAX_VERSIONS:],
        }
    baseline_version = max((int(target.get("baseline_version", 0)) for target in targets.values()), default=max_previous_version)
    return {
        "schema_version": BASELINE_HISTORY_SCHEMA_VERSION,
        "model_version": BASELINE_HISTORY_MODEL_VERSION,
        "generated_at": iso(generated_at),
        "baseline_version": baseline_version,
        "targets": targets,
        "blocked_targets": blocked,
        "source_files": used_files,
        "source_time_coverage": {
            "start": iso(min((sample["t"] for sample in samples), default=None)),
            "end": iso(max((sample["t"] for sample in samples), default=None)),
        },
        "retention": {"max_version_history_per_target": BASELINE_HISTORY_MAX_VERSIONS, "raw_samples_stored": False},
    }


def ensure_fieldnames(fieldnames):
    out = list(fieldnames or [])
    for col in TARGET_COLUMNS:
        if col not in out:
            out.append(col)
    for col in BASELINE_COLUMNS:
        if col not in out:
            out.append(col)
    return out


def apply_target_fields(row):
    host = (row.get("host") or "").strip()
    meta = target_metadata(host)
    row["target_label"] = (row.get("target_label") or meta["target_label"]).strip()
    row["target_class"] = (row.get("target_class") or meta["target_class"]).strip()
    return row


def apply_baseline_fields(row, timestamp, baseline_by_hour, baseline_sample_counts):
    host = (row.get("host") or "").strip()

    if target_metadata(host)["target_class"] != "internet_probe":
        row["baseline_p95"] = ""
        row["baseline_delta_pct"] = ""
        row["baseline_sample_count"] = ""
        return row

    baseline = baseline_by_hour.get(timestamp.hour)
    sample_count = baseline_sample_counts.get(timestamp.hour, "")

    try:
        current_p95 = float((row.get("p95_ms") or "").strip())
    except Exception:
        current_p95 = None

    if baseline is None:
        row["baseline_p95"] = ""
        row["baseline_delta_pct"] = ""
        row["baseline_sample_count"] = ""
        return row

    row["baseline_p95"] = f"{baseline:.1f}"
    row["baseline_sample_count"] = str(sample_count)

    if current_p95 is not None and baseline > 0:
        delta_pct = ((current_p95 - baseline) / baseline) * 100.0
        row["baseline_delta_pct"] = f"{delta_pct:.1f}"
    else:
        row["baseline_delta_pct"] = ""

    return row


def normalize_dashboard_sample(row):
    t = parse_ts((row.get("ts") or "").strip())
    if t is None:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    else:
        t = t.astimezone(dt.timezone.utc)

    host = (row.get("host") or "").strip()
    p95 = parse_float(row.get("p95_ms"), None)
    if not host or p95 is None:
        return None
    target = target_metadata(host)
    if not is_gateway_probe(host) and not is_wan_probe(host):
        return None

    return {
        "t": t,
        "host": host,
        "target_label": (row.get("target_label") or target["target_label"]).strip(),
        "target_class": (row.get("target_class") or target["target_class"]).strip(),
        "member_id": (row.get("member_id") or target.get("member_id") or "").strip(),
        "role": (row.get("role") or target.get("role") or "").strip(),
        "endpoint": (row.get("endpoint") or target.get("endpoint") or host).strip(),
        "phase": ((row.get("phase_label") or "FIBER").strip().upper()),
        "p95": p95,
        "jitter": parse_float(row.get("jitter_ms"), 0.0),
        "loss": parse_float(row.get("loss_pct"), 0.0),
        "timeout": bool((parse_float(row.get("sent"), 0.0) or 0.0) > 0 and (parse_float(row.get("received"), 0.0) or 0.0) <= 0),
    }


def to_dashboard_series(rows, *, preserve_wan_hosts=False):
    lan = {}
    wan = defaultdict(dict)

    for row in rows:
        sample = normalize_dashboard_sample(row)
        if sample is None:
            continue

        key = (sample["phase"], sample["t"])
        if sample["target_class"] == "gateway_probe":
            series = lan
        else:
            key = (sample["phase"], sample["target_class"], sample["host"], sample["t"]) if preserve_wan_hosts else (sample["phase"], sample["target_class"], sample["t"])
            series = wan[sample["target_class"]]
        prev = series.get(key)
        if prev is None or sample["p95"] > prev["p95"]:
            series[key] = sample

    wan_series = []
    for values in wan.values():
        wan_series.extend(values.values())

    return (
        sorted(lan.values(), key=lambda d: d["t"]),
        sorted(wan_series, key=lambda d: (d["target_class"], d["t"])),
    )


def is_wan_bad_row(sample):
    return is_wan_bad(sample)


def mark_persistent_wan_bad(series, min_streak=WAN_BAD_PERSISTENCE):
    return mark_wan_semantics(series, min_streak=min_streak)


def durable_baseline_for_dashboard_sample(sample, baseline_history):
    return durable_baseline_for_sample(sample, baseline_history)


def resolver_dashboard_raw_bad(sample, *, baseline_history=None, application_experience=None, health_dimensions=None):
    return evaluate_wan_sample(
        sample,
        baseline_history=baseline_history,
        application_experience=application_experience,
        health_dimensions=health_dimensions,
    )["operator_bad"]


def mark_dashboard_wan_bad(series, *, baseline_history=None, application_experience=None, health_dimensions=None, min_streak=WAN_BAD_PERSISTENCE):
    return mark_wan_semantics(
        series,
        baseline_history=baseline_history,
        application_experience=application_experience,
        health_dimensions=health_dimensions,
        min_streak=min_streak,
    )


def classify_buckets(wan_series):
    bin_seconds = HEAT_BIN_MINUTES * 60
    buckets = {}

    for sample in wan_series:
        start = bucket_start(sample["t"])
        key = (sample.get("phase"), sample.get("target_class"), start)
        obj = buckets.setdefault(key, {
            "phase": sample["phase"] or "FIBER",
            "target_class": sample.get("target_class") or "unknown_probe",
            "rows": [],
        })
        obj["rows"].append(sample)

    out = []
    for (_phase, target_class, start), bucket in buckets.items():
        rows = sorted(bucket["rows"], key=lambda d: d["t"])
        total = len(rows)
        bad = len([d for d in rows if d.get("is_bad")])
        raw_bad = len([d for d in rows if d.get("raw_bad")])
        absolute_excursions = len([d for d in rows if d.get("absolute_threshold_excursion")])
        p95_bad = len([d for d in rows if d.get("absolute_threshold_excursion") and d.get("p95", 0.0) > WAN_BAD["p95"]])
        jitter_bad = len([d for d in rows if d.get("absolute_threshold_excursion") and d.get("jitter", 0.0) > WAN_BAD["jitter"]])
        loss_bad = len([d for d in rows if d.get("absolute_threshold_excursion") and d.get("loss", 0.0) > WAN_BAD["loss"]])
        raw_run = 0
        max_raw_run = 0

        for row in rows:
            raw_run = raw_run + 1 if row.get("raw_bad") else 0
            max_raw_run = max(max_raw_run, raw_run)

        out.append({
            "phase": bucket["phase"],
            "target_class": target_class,
            "t": dt.datetime.fromtimestamp(start, tz=dt.timezone.utc),
            "t2": dt.datetime.fromtimestamp(start + bin_seconds, tz=dt.timezone.utc),
            "total": total,
            "bad": bad,
            "raw_bad": raw_bad,
            "absolute_excursions": absolute_excursions,
            "p95_bad": p95_bad,
            "jitter_bad": jitter_bad,
            "loss_bad": loss_bad,
            "max_raw_run": max_raw_run,
            "is_turbulence": is_turbulence_bucket(raw_bad, bad, max_raw_run),
        })

    return sorted(out, key=lambda d: d["t"])


def target_group_summary(series):
    groups = {}
    for target_class in ("internet_probe", "resolver_probe"):
        rows = [d for d in series if d.get("target_class") == target_class]
        buckets = classify_buckets(rows)
        bad_buckets = [b for b in buckets if b.get("bad")]
        turbulence_buckets = [b for b in buckets if b.get("is_turbulence")]
        groups[target_class] = {
            "sample_count": len(rows),
            "host_counts": host_counts(rows),
            "raw_bad_samples": len([d for d in rows if d.get("raw_bad")]),
            "sustained_bad_samples": len([d for d in rows if d.get("is_bad")]),
            "bad_buckets": len(bad_buckets),
            "turbulence_buckets": len(turbulence_buckets),
        }
    return groups


def attribution_evidence_counts(groups, recent_lan, lan_elevated):
    internet = groups.get("internet_probe", {}) or {}
    resolver = groups.get("resolver_probe", {}) or {}
    internet_bad_buckets = internet.get("bad_buckets", 0) or 0
    resolver_bad_buckets = resolver.get("bad_buckets", 0) or 0
    internet_turbulence_buckets = internet.get("turbulence_buckets", 0) or 0
    resolver_turbulence_buckets = resolver.get("turbulence_buckets", 0) or 0
    internet_sustained = internet.get("sustained_bad_samples", 0) or 0
    resolver_sustained = resolver.get("sustained_bad_samples", 0) or 0

    internet_degraded = bool(internet_sustained or internet_turbulence_buckets)
    resolver_degraded = bool(resolver_sustained or resolver_turbulence_buckets)
    wan_bad_buckets = internet_bad_buckets + resolver_bad_buckets
    wan_turbulence_buckets = internet_turbulence_buckets + resolver_turbulence_buckets
    wan_sustained_bad_samples = internet_sustained + resolver_sustained

    return {
        "internet_probe_degraded": internet_degraded,
        "resolver_probe_degraded": resolver_degraded,
        "lan_elevated": bool(lan_elevated),
        "internet_bad_buckets": internet_bad_buckets,
        "resolver_bad_buckets": resolver_bad_buckets,
        "internet_sustained_bad_samples": internet_sustained,
        "resolver_sustained_bad_samples": resolver_sustained,
        "internet_turbulence_buckets": internet_turbulence_buckets,
        "resolver_turbulence_buckets": resolver_turbulence_buckets,
        "wan_degraded_target_groups": len([v for v in (internet_degraded, resolver_degraded) if v]),
        "wan_bad_buckets": wan_bad_buckets,
        "wan_turbulence_buckets": wan_turbulence_buckets,
        "wan_sustained_bad_samples": wan_sustained_bad_samples,
        "wan_evidence_points": wan_sustained_bad_samples + (wan_bad_buckets * WAN_BAD_PERSISTENCE) + wan_turbulence_buckets,
        "lan_recent_samples": len(recent_lan),
        "lan_elevated_samples": len(lan_elevated),
    }


def host_counts(samples):
    counts = {}
    for sample in samples:
        host = sample.get("host")
        if host:
            counts[host] = counts.get(host, 0) + 1
    return counts


def target_group_fact(groups, recent_lan, lan_elevated, lan_bad):
    internet = groups.get("internet_probe", {})
    resolver = groups.get("resolver_probe", {})
    internet_bad = bool(internet.get("sustained_bad_samples") or internet.get("turbulence_buckets"))
    resolver_bad = bool(resolver.get("sustained_bad_samples") or resolver.get("turbulence_buckets"))
    facts = []

    if internet.get("sample_count") and resolver.get("sample_count"):
        if internet_bad and not resolver_bad:
            facts.append("Internet probes degraded while resolver probes remained healthy.")
        elif resolver_bad and not internet_bad:
            facts.append("Resolver probes degraded while internet probes remained healthy.")
        elif internet_bad and resolver_bad:
            facts.append("Both internet and resolver probes degraded.")
        else:
            facts.append("Internet and resolver probes both remained below degradation thresholds.")
    elif internet.get("sample_count"):
        facts.append("Internet probe evidence is available; resolver probe evidence is not yet available.")
    elif resolver.get("sample_count"):
        facts.append("Resolver probe evidence is available; internet probe evidence is not available.")
    else:
        facts.append("No WAN target-group evidence is available.")

    if lan_bad:
        facts.append("LAN/gateway also degraded.")
    elif recent_lan:
        facts.append(f"LAN/gateway elevated samples: {len(lan_elevated)}/{len(recent_lan)}.")
    else:
        facts.append("LAN/gateway evidence is unavailable.")

    return facts


def attribution_status(label):
    return {
        "No recent data": "no_recent_data",
        "Likely local (LAN / Wi\u2011Fi)": "likely_local",
        "Likely upstream (ISP / path)": "likely_upstream",
        "No network issue detected": "no_network_issue_detected",
        "Mixed evidence": "mixed_evidence",
        "Inconclusive": "inconclusive",
    }.get(label, "inconclusive")


def reporting_status(label):
    return {
        "No recent data": "inconclusive",
        "Likely local (LAN / Wi\u2011Fi)": "likely_local",
        "Likely upstream (ISP / path)": "likely_upstream",
        "No network issue detected": "no_issue_detected",
        "Mixed evidence": "mixed_evidence",
        "Inconclusive": "inconclusive",
    }.get(label, "inconclusive")


def reporting_confidence(confidence):
    return (confidence or "Low").lower()


def compute_recent_attribution(lan_series, wan_series_marked, generated_at):
    cut = generated_at - dt.timedelta(minutes=ATTRIBUTION_CUT_MINUTES)

    recent_wan = [d for d in wan_series_marked if d["t"] >= cut]
    recent_lan = [d for d in lan_series if d["t"] >= cut]
    recent_buckets = [b for b in classify_buckets(wan_series_marked) if b["t2"] >= cut]
    groups = target_group_summary(recent_wan)

    wan_bad = any(d.get("is_bad") for d in recent_wan)
    wan_turbulence = any(b.get("is_turbulence") for b in recent_buckets)

    lan = lan_elevation(recent_lan)
    lan_elevated = lan["elevated"]
    lan_elevated_rate = lan["elevated_rate"]
    lan_bad = lan["lan_bad"]
    group_facts = target_group_fact(groups, recent_lan, lan_elevated, lan_bad)
    evidence_counts = attribution_evidence_counts(groups, recent_lan, lan_elevated)

    label = "Inconclusive"
    confidence = "Low"
    why = "Signals are mixed across LAN and WAN."

    if not recent_wan and not recent_lan:
        label = "No recent data"
        confidence = "Low"
        why = "No LAN or WAN samples in the last 15 minutes."
    elif lan_bad and (wan_bad or wan_turbulence):
        wan_points = evidence_counts["wan_evidence_points"]
        lan_points = evidence_counts["lan_elevated_samples"]
        wan_groups = evidence_counts["wan_degraded_target_groups"]
        wan_dominates = wan_points >= max(lan_points * 2, WAN_BAD_PERSISTENCE) or (
            wan_groups >= 2 and evidence_counts["wan_bad_buckets"] >= len(lan_elevated)
        )
        lan_dominates = lan_points >= max(3, wan_points * 1.5) and lan_elevated_rate >= 0.5
        if wan_dominates:
            label = "Likely upstream (ISP / path)"
            confidence = "Medium"
            why = (
                f"WAN evidence spans {wan_groups} target group(s) with {evidence_counts['wan_bad_buckets']} sustained bad bucket(s); "
                f"LAN has {len(lan_elevated)}/{len(recent_lan)} elevated sample(s)."
            )
        elif lan_dominates:
            label = "Likely local (LAN / Wi\u2011Fi)"
            confidence = "Medium"
            why = (
                f"LAN has {len(lan_elevated)}/{len(recent_lan)} elevated sample(s) and materially exceeds WAN evidence counts."
            )
        else:
            label = "Mixed evidence"
            confidence = "Medium"
            why = (
                f"WAN evidence and LAN elevation are both present: {evidence_counts['wan_bad_buckets']} WAN sustained bad bucket(s), "
                f"{len(lan_elevated)}/{len(recent_lan)} LAN elevated sample(s)."
            )
    elif lan_bad and not wan_bad and not wan_turbulence:
        label = "Likely local (LAN / Wi\u2011Fi)"
        confidence = "High"
        why = f"LAN is elevated ({len(lan_elevated)}/{len(recent_lan)} samples, {js_round(lan_elevated_rate * 100)}%) while WAN remains stable."
    elif not lan_bad and (wan_bad or wan_turbulence):
        label = "Likely upstream (ISP / path)"
        confidence = "High" if wan_bad else "Medium"
        why = (
            f"WAN shows sustained degradation while LAN stays below local threshold ({len(lan_elevated)}/{len(recent_lan) or 0} elevated)."
            if wan_bad
            else f"WAN shows turbulence while LAN stays below local threshold ({len(lan_elevated)}/{len(recent_lan) or 0} elevated)."
        )
    elif not lan_bad and not wan_bad and not wan_turbulence:
        label = "No network issue detected"
        confidence = "High"
        why = "LAN and WAN both look stable in the last 15 minutes."

    return {
        "attribution_status": attribution_status(label),
        "attribution_label": label,
        "attribution_confidence": confidence,
        "attribution_evidence": {
            "summary": why,
            "target_group_facts": group_facts,
            "target_groups": groups,
            "classification_counts": evidence_counts,
            **evidence_counts,
            "internet_probe_summary": groups.get("internet_probe"),
            "resolver_probe_summary": groups.get("resolver_probe"),
            "lookback_minutes": ATTRIBUTION_CUT_MINUTES,
            "lan_recent_samples": len(recent_lan),
            "wan_recent_samples": len(recent_wan),
            "lan_elevated_samples": len(lan_elevated),
            "lan_elevated_rate_pct": round(lan_elevated_rate * 100, 1),
            "lan_bad": lan_bad,
            "wan_bad": wan_bad,
            "wan_turbulence": wan_turbulence,
            "wan_recent_bad_samples": len([d for d in recent_wan if d.get("is_bad")]),
            "wan_recent_raw_bad_samples": len([d for d in recent_wan if d.get("raw_bad")]),
            "turbulence_buckets": len([b for b in recent_buckets if b.get("is_turbulence")]),
        },
    }


def find_sustained_wan_incidents(wan_series_marked):
    incidents = []
    grouped = defaultdict(list)
    for sample in wan_series_marked:
        key = (sample.get("phase"), sample.get("target_class"), sample.get("host"))
        grouped[key].append(sample)
    for rows in grouped.values():
        run = []
        for sample in sorted(rows, key=lambda item: item.get("t")):
            if sample.get("raw_bad"):
                run.append(sample)
                continue
            if len(run) >= WAN_BAD_PERSISTENCE:
                incidents.append(run)
            run = []
        if len(run) >= WAN_BAD_PERSISTENCE:
            incidents.append(run)

    return sorted(incidents, key=lambda run: (run[0].get("t"), run[0].get("target_class") or "", run[0].get("host") or ""))


def lan_evidence_for_interval(lan_series, start, end):
    samples = [d for d in lan_series if start <= d["t"] <= end]
    return lan_elevation(samples)


def classify_incident(run, lan_series):
    start = run[0]["t"]
    end = run[-1]["t"]
    target_class = run[0].get("target_class") or "unknown_probe"
    lan = lan_evidence_for_interval(lan_series, start, end)
    evidence = [f"{target_class} degradation"]

    if lan["lan_bad"]:
        status = "likely_local"
        label = "Likely local (LAN / Wi-Fi)"
        confidence = "high"
        evidence.append("local gateway persistently degraded")
    elif lan["lan_stable"]:
        status = "likely_upstream"
        label = "Likely upstream (ISP / path)"
        confidence = "high" if len(lan["samples"]) >= 2 else "medium"
        evidence.append("local gateway stable")
    elif not lan["samples"]:
        status = "inconclusive"
        label = "Inconclusive"
        confidence = "low"
        evidence.append("local gateway evidence unavailable")
    else:
        status = "inconclusive"
        label = "Inconclusive"
        confidence = "low"
        evidence.append("local gateway evidence mixed or insufficient")

    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "status": status,
        "label": label,
        "evidence": evidence,
        "confidence": confidence,
        "metrics": {
            "wan_samples": len(run),
            "wan_raw_bad_samples": len([d for d in run if d.get("raw_bad")]),
            "wan_sustained_bad_samples": len([d for d in run if d.get("is_bad")]),
            "lan_samples": len(lan["samples"]),
            "lan_elevated_samples": len(lan["elevated"]),
            "lan_elevated_rate_pct": round(lan["elevated_rate"] * 100, 1),
            "target_class": target_class,
            "target_hosts": host_counts(run),
        },
    }


def compute_window_attribution(incidents, lan_series, wan_series_marked):
    if not incidents:
        return {
            "status": "no_issue_detected",
            "label": "No network issue detected",
            "confidence": "high",
            "evidence": ["no sustained WAN target-group degradation intervals"],
            "metrics": {
                "incident_count": 0,
                "likely_upstream_incidents": 0,
                "likely_local_incidents": 0,
                "inconclusive_incidents": 0,
                "lan_samples": len(lan_series),
                "wan_samples": len(wan_series_marked),
            },
        }

    upstream = len([d for d in incidents if d["status"] == "likely_upstream"])
    local = len([d for d in incidents if d["status"] == "likely_local"])
    inconclusive = len([d for d in incidents if d["status"] == "inconclusive"])

    evidence = [f"{len(incidents)} sustained WAN target-group incident(s)"]
    if upstream:
        evidence.append(f"{upstream} incident(s) with stable local gateway")
    if local:
        evidence.append(f"{local} incident(s) with persistent local gateway degradation")
    if inconclusive:
        evidence.append(f"{inconclusive} incident(s) with mixed or insufficient local evidence")

    if upstream and not local and not inconclusive:
        status = "likely_upstream"
        label = "Likely upstream (ISP / path)"
        confidence = "high"
    elif upstream and not local:
        status = "likely_upstream"
        label = "Likely upstream (ISP / path)"
        confidence = "medium"
    elif local and not upstream and not inconclusive:
        status = "likely_local"
        label = "Likely local (LAN / Wi-Fi)"
        confidence = "high"
    elif local and not upstream:
        status = "likely_local"
        label = "Likely local (LAN / Wi-Fi)"
        confidence = "medium"
    else:
        status = "inconclusive"
        label = "Inconclusive"
        confidence = "medium" if (upstream or local) else "low"

    return {
        "status": status,
        "label": label,
        "confidence": confidence,
        "evidence": evidence,
        "metrics": {
            "incident_count": len(incidents),
            "likely_upstream_incidents": upstream,
            "likely_local_incidents": local,
            "inconclusive_incidents": inconclusive,
            "lan_samples": len(lan_series),
            "wan_samples": len(wan_series_marked),
        },
    }


def compute_network_attribution(
    rows,
    generated_at,
    health_dimensions=None,
    baseline_history=None,
    application_experience=None,
):
    lan_series, wan_series = to_dashboard_series(rows, preserve_wan_hosts=True)
    wan_series_marked = mark_dashboard_wan_bad(
        wan_series,
        baseline_history=baseline_history,
        application_experience=application_experience,
        health_dimensions=health_dimensions,
    )
    current = compute_recent_attribution(lan_series, wan_series_marked, generated_at)
    incident_runs = find_sustained_wan_incidents(wan_series_marked)
    incidents = [classify_incident(run, lan_series) for run in incident_runs]
    window_attribution = compute_window_attribution(incidents, lan_series, wan_series_marked)
    all_groups = target_group_summary(wan_series_marked)

    current_label = current["attribution_label"]
    current_confidence = current["attribution_confidence"]
    current_summary = current["attribution_evidence"]["summary"]

    window_start = min((d["t"] for d in (lan_series + wan_series_marked)), default=None)
    window_end = max((d["t"] for d in (lan_series + wan_series_marked)), default=None)

    payload = {
        "attribution_status": current["attribution_status"],
        "attribution_label": current_label,
        "attribution_confidence": current_confidence,
        "attribution_evidence": current["attribution_evidence"],
        "current_attribution": {
            "status": reporting_status(current_label),
            "label": current_label,
            "confidence": reporting_confidence(current_confidence),
            "evidence": [current_summary],
            "metrics": {
                k: v
                for k, v in current["attribution_evidence"].items()
                if k != "summary"
            },
        },
        "window_attribution": window_attribution,
        "target_groups": all_groups,
        "internet_probe_summary": all_groups.get("internet_probe"),
        "resolver_probe_summary": all_groups.get("resolver_probe"),
        "incidents": incidents,
        "generated_at": generated_at.isoformat(),
        "observation_window": {
            "hours": WINDOW_HOURS,
            "start": window_start.isoformat() if window_start else None,
            "end": window_end.isoformat() if window_end else None,
            "lan_samples": len(lan_series),
            "wan_samples": len(wan_series_marked),
            "internet_probe_samples": all_groups.get("internet_probe", {}).get("sample_count", 0),
            "resolver_probe_samples": all_groups.get("resolver_probe", {}).get("sample_count", 0),
        },
    }
    refined = (health_dimensions or {}).get("attribution") if isinstance(health_dimensions, dict) else None
    if isinstance(refined, dict):
        payload["refined_attribution"] = {
            "schema_version": (health_dimensions or {}).get("schema_version"),
            "model_version": (health_dimensions or {}).get("model_version"),
            "domain": refined.get("domain"),
            "confidence": refined.get("confidence"),
            "evidence_for": refined.get("evidence_for") or [],
            "evidence_against": refined.get("evidence_against") or [],
            "unresolved_evidence": refined.get("unresolved_evidence") or [],
        }
    return payload


def camelize_classification_counts(counts):
    return {
        "internetProbeDegraded": counts.get("internet_probe_degraded", False),
        "resolverProbeDegraded": counts.get("resolver_probe_degraded", False),
        "lanElevated": counts.get("lan_elevated", False),
        "internetBadBuckets": counts.get("internet_bad_buckets", 0),
        "resolverBadBuckets": counts.get("resolver_bad_buckets", 0),
        "internetSustainedBadSamples": counts.get("internet_sustained_bad_samples", 0),
        "resolverSustainedBadSamples": counts.get("resolver_sustained_bad_samples", 0),
        "internetTurbulenceBuckets": counts.get("internet_turbulence_buckets", 0),
        "resolverTurbulenceBuckets": counts.get("resolver_turbulence_buckets", 0),
        "wanDegradedTargetGroups": counts.get("wan_degraded_target_groups", 0),
        "wanBadBuckets": counts.get("wan_bad_buckets", 0),
        "wanTurbulenceBuckets": counts.get("wan_turbulence_buckets", 0),
        "wanSustainedBadSamples": counts.get("wan_sustained_bad_samples", 0),
        "wanEvidencePoints": counts.get("wan_evidence_points", 0),
        "lanRecentSamples": counts.get("lan_recent_samples", 0),
        "lanElevatedSamples": counts.get("lan_elevated_samples", 0),
    }


def dashboard_bucket(bucket, generated_at):
    recent_cut = generated_at - dt.timedelta(minutes=60)
    return {
        "phase": bucket.get("phase"),
        "targetClass": bucket.get("target_class"),
        "t": bucket["t"].isoformat(),
        "t2": bucket["t2"].isoformat(),
        "total": bucket.get("total", 0),
        "bad": bucket.get("bad", 0),
        "rawBad": bucket.get("raw_bad", 0),
        "absoluteExcursions": bucket.get("absolute_excursions", 0),
        "p95Bad": bucket.get("p95_bad", 0),
        "jitterBad": bucket.get("jitter_bad", 0),
        "lossBad": bucket.get("loss_bad", 0),
        "rate": (bucket.get("bad", 0) / bucket.get("total", 0)) if bucket.get("total") else 0,
        "rawRate": (bucket.get("raw_bad", 0) / bucket.get("total", 0)) if bucket.get("total") else 0,
        "maxRawRun": bucket.get("max_raw_run", 0),
        "isBadBucket": bucket.get("bad", 0) > 0,
        "isTurbulence": bucket.get("is_turbulence", False),
        "recent": bucket["t2"] >= recent_cut,
        "semanticSource": "dashboard_health",
    }


def empty_dashboard_group():
    return {
        "total": 0,
        "bad": 0,
        "rawBad": 0,
        "absoluteExcursions": 0,
        "p95Bad": 0,
        "jitterBad": 0,
        "lossBad": 0,
        "maxRawRun": 0,
        "isBadBucket": False,
        "isTurbulence": False,
        "semanticSource": "dashboard_health",
    }


def lan_bucket_evidence(lan_series, start, end):
    samples = [d for d in lan_series if start <= d["t"] < end]
    lan = lan_elevation(samples)
    return {
        "lanElevatedSamples": len(lan["elevated"]),
        "lanSamples": len(samples),
        "lanElevatedRatePct": round(lan["elevated_rate"] * 100, 1),
        "lanBad": lan["lan_bad"],
        "lanStable": lan["lan_stable"],
    }


def build_composite_dashboard_buckets(wan_buckets, lan_series, generated_at):
    composites = {}
    for bucket in wan_buckets:
        key = (bucket["phase"], bucket["t"])
        obj = composites.setdefault(key, {
            "phase": bucket["phase"],
            "targetClass": "composite_wan",
            "t": bucket["t"],
            "t2": bucket["t2"],
            "groups": {},
            "total": 0,
            "bad": 0,
            "rawBad": 0,
            "absoluteExcursions": 0,
            "p95Bad": 0,
            "jitterBad": 0,
            "lossBad": 0,
            "maxRawRun": 0,
        })
        group = dashboard_bucket(bucket, generated_at)
        obj["groups"][bucket["target_class"]] = group
        obj["total"] += group["total"]
        obj["bad"] += group["bad"]
        obj["rawBad"] += group["rawBad"]
        obj["absoluteExcursions"] += group["absoluteExcursions"]
        obj["p95Bad"] += group["p95Bad"]
        obj["jitterBad"] += group["jitterBad"]
        obj["lossBad"] += group["lossBad"]
        obj["maxRawRun"] = max(obj["maxRawRun"], group["maxRawRun"])

    out = []
    for bucket in composites.values():
        bucket["groups"].setdefault("internet_probe", empty_dashboard_group())
        bucket["groups"].setdefault("resolver_probe", empty_dashboard_group())
        bucket["isBadBucket"] = bool(
            bucket["groups"]["internet_probe"]["isBadBucket"]
            or bucket["groups"]["resolver_probe"]["isBadBucket"]
        )
        bucket["isTurbulence"] = not bucket["isBadBucket"] and bool(
            bucket["groups"]["internet_probe"]["isTurbulence"]
            or bucket["groups"]["resolver_probe"]["isTurbulence"]
        )
        bucket["rate"] = bucket["bad"] / bucket["total"] if bucket["total"] else 0
        bucket["rawRate"] = bucket["rawBad"] / bucket["total"] if bucket["total"] else 0
        bucket["recent"] = bucket["t2"] >= (generated_at - dt.timedelta(minutes=60))
        bucket["selectedEvidence"] = {
            "internetSustainedBadSamples": bucket["groups"]["internet_probe"]["bad"],
            "internetRawBadSamples": bucket["groups"]["internet_probe"]["rawBad"],
            "internetAbsoluteExcursionSamples": bucket["groups"]["internet_probe"]["absoluteExcursions"],
            "internetSamples": bucket["groups"]["internet_probe"]["total"],
            "resolverSustainedBadSamples": bucket["groups"]["resolver_probe"]["bad"],
            "resolverRawBadSamples": bucket["groups"]["resolver_probe"]["rawBad"],
            "resolverAbsoluteExcursionSamples": bucket["groups"]["resolver_probe"]["absoluteExcursions"],
            "resolverSamples": bucket["groups"]["resolver_probe"]["total"],
            **lan_bucket_evidence(lan_series, bucket["t"], bucket["t2"]),
        }
        bucket["semanticSource"] = "dashboard_health"
        bucket["t"] = bucket["t"].isoformat()
        bucket["t2"] = bucket["t2"].isoformat()
        out.append(bucket)
    return sorted(out, key=lambda item: item["t"])


def build_dashboard_health(rows, attribution, generated_at, health_dimensions=None, baseline_history=None, application_experience=None):
    lan_series, wan_series = to_dashboard_series(rows, preserve_wan_hosts=isinstance(baseline_history, dict))
    wan_series_marked = mark_dashboard_wan_bad(
        wan_series,
        baseline_history=baseline_history,
        application_experience=application_experience,
        health_dimensions=health_dimensions,
    )
    wan_buckets = classify_buckets(wan_series_marked)
    window_groups = target_group_summary(wan_series_marked)
    window_lan = lan_elevation(lan_series)
    window_counts = attribution_evidence_counts(window_groups, lan_series, window_lan["elevated"])
    window_start = min((d["t"] for d in (lan_series + wan_series_marked)), default=None)
    window_end = max((d["t"] for d in (lan_series + wan_series_marked)), default=None)
    payload = {
        "schema_version": 1,
        "generated_at": generated_at.isoformat(),
        "model_version": "prime_observer.dashboard_health.v1",
        "semantic_model_version": SEMANTIC_MODEL_VERSION,
        "dashboard_window": {
            "hours": WINDOW_HOURS,
            "start": window_start.isoformat() if window_start else None,
            "end": window_end.isoformat() if window_end else None,
            "lan_samples": len(lan_series),
            "wan_samples": len(wan_series_marked),
        },
        "wan_samples": [
            {
                "ts": sample["t"].isoformat(),
                "phase": sample.get("phase"),
                "host": sample.get("host"),
                "targetClass": sample.get("target_class"),
                "absoluteThresholdExcursion": sample.get("absolute_threshold_excursion", False),
                "learnedNormalState": sample.get("learned_normal_state"),
                "guardrailBreaches": sample.get("semantic_guardrail_breaches") or [],
                "operatorBad": sample.get("operator_bad", False),
                "incidentEligible": sample.get("incident_eligible", False),
                "rawBad": sample.get("raw_bad", False),
                "isBad": sample.get("is_bad", False),
            }
            for sample in wan_series_marked
        ],
        "wan_target_group_buckets": [dashboard_bucket(bucket, generated_at) for bucket in wan_buckets],
        "composite_wan_buckets": build_composite_dashboard_buckets(wan_buckets, lan_series, generated_at),
        "lan_evidence": {
            "window": {
                "lanSamples": len(lan_series),
                "lanElevatedSamples": len(lan_elevation(lan_series)["elevated"]),
                "lanBad": lan_elevation(lan_series)["lan_bad"],
            }
        },
        "attribution_evidence_counts": camelize_classification_counts(window_counts),
    }
    if isinstance(health_dimensions, dict):
        payload["health_dimensions"] = {
            key: health_dimensions.get(key)
            for key in (
                "schema_version",
                "model_version",
                "generated_at",
                "technical_condition",
                "current_condition",
                "rolling_condition",
                "user_impact",
                "estimated_user_impact",
                "observed_user_impact",
                "operational_risk",
                "detection_confidence",
                "attribution_confidence",
                "attribution",
                "unresolved_evidence",
                "diagnostic_evidence",
                "application_experience",
                "operator_impact_feedback",
                "adaptive_baseline",
                "deterministic_operator_interpretation",
            )
        }
        payload["dependency_groups"] = health_dimensions.get("dependency_groups") or []
    return payload


def write_json_atomic(path, data, *, fingerprint=False):
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    digest = hashlib.sha256(tmp.read_bytes()).hexdigest() if fingerprint else None
    tmp.replace(path)
    return digest


def load_optional_json(path):
    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def read_semantic_projection_rows(
    cutoff, now, baseline_by_hour, baseline_sample_counts
):
    """Read semantic-critical rows through the centralized source boundary."""
    rows = []
    selection = read_raw_observations(
        cutoff.isoformat(),
        now.isoformat(),
        data_directory=DATA_DIR,
        database=RAW_OBSERVATION_DATABASE,
        source_policy=_raw_source_policy(),
    )
    for row in selection.rows:
        t = parse_ts(str(row.get("ts") or ""))
        if t is None:
            continue
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt.timezone.utc)
        rows.append(prepare_projection_row(row, t, baseline_by_hour, baseline_sample_counts))
    return rows, ensure_fieldnames(storage.CSV_FIELDS), selection.diagnostics


def prepare_projection_row(row, timestamp, baseline_by_hour, baseline_sample_counts):
    """Apply the unchanged chart projection logic to one raw observation."""
    row = {key: "" if value is None else str(value) for key, value in dict(row).items()}
    if "traceroute_snip" in row:
        row["traceroute_snip"] = sanitize_field(row.get("traceroute_snip", ""))
    if "speedtest_raw_json" in row:
        row["speedtest_raw_json"] = sanitize_field(row.get("speedtest_raw_json", ""))
    row = apply_target_fields(row)
    return apply_baseline_fields(row, timestamp, baseline_by_hour, baseline_sample_counts)


def main():
    global _BASELINE_RAW_CACHE
    _BASELINE_RAW_CACHE = None
    VIZ_DIR.mkdir(parents=True, exist_ok=True)

    configured_now = os.environ.get("PRIME_OBSERVER_GENERATED_AT")
    now = (
        dt.datetime.fromisoformat(configured_now)
        if configured_now
        else dt.datetime.now(dt.timezone.utc)
    )
    if now.tzinfo is None:
        raise ValueError("PRIME_OBSERVER_GENERATED_AT must include a UTC offset")
    now = now.astimezone(dt.timezone.utc)
    src = newest_by_mtime()
    if not src:
        refresh_mesh_context(
            VIZ_DIR / "mesh_context.json",
            generated_at=now,
        )
        print(f"No telemetry CSV files found matching {TELEMETRY_PATTERN}.")
        return

    baseline_by_hour, baseline_sample_counts, baseline_sources = compute_hourly_wan_baseline()

    cutoff = now - WINDOW

    rows_out, fieldnames, semantic_read_diagnostics = read_semantic_projection_rows(
        cutoff, now, baseline_by_hour, baseline_sample_counts
    )
    chart_rows = list(rows_out)
    chart_read_diagnostics = semantic_read_diagnostics
    log_read_diagnostics("main_24_hour_latency_history", chart_read_diagnostics)
    log_read_diagnostics("semantic_24_hour_inputs", semantic_read_diagnostics)

    tmp = OUT.with_suffix(".csv.tmp")
    with tmp.open("w", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=fieldnames,
            extrasaction="ignore",
            quoting=csv.QUOTE_MINIMAL,
        )
        writer.writeheader()
        for row in chart_rows:
            writer.writerow(row)

    csv_digest = hashlib.sha256(tmp.read_bytes()).hexdigest()
    tmp.replace(OUT)

    diagnostic_evidence = load_diagnostic_evidence(DIAGNOSTIC_EVIDENCE_IN, generated_at=now)
    application_experience = load_application_experience(APPLICATION_EXPERIENCE_IN, generated_at=now)
    previous_baseline_history = load_baseline_history(BASELINE_HISTORY_OUT)
    lan_series, wan_series = to_dashboard_series(rows_out, preserve_wan_hosts=True)

    def evaluate(baseline_history, feedback):
        dimensions = evaluate_health_dimensions(
            rows_out,
            generated_at=now,
            diagnostic_evidence=diagnostic_evidence,
            application_experience=application_experience,
            operator_impact_feedback=feedback,
            baseline_history=baseline_history,
        )
        marked = mark_dashboard_wan_bad(
            wan_series,
            baseline_history=baseline_history,
            application_experience=application_experience,
            health_dimensions=dimensions,
        )
        return dimensions, marked

    def selected_incident_id(dimensions, marked):
        _, _, _, events, _ = prepare_incident_lifecycle(rows_out, marked, dimensions, now)
        selected = select_event(events)
        return event_id(selected["target_class"], selected["first_anomalous_at"]) if selected else None

    feedback = load_operator_impact_feedback(OPERATOR_IMPACT_FEEDBACK_IN, current_incident_id=None, generated_at=now)
    baseline_history = build_baseline_history(
        generated_at=now,
        previous_history=previous_baseline_history,
        application_experience=application_experience,
    )
    health_dimensions, wan_series_marked = evaluate(baseline_history, feedback)
    if feedback.get("incident_id"):
        incident_id = selected_incident_id(health_dimensions, wan_series_marked)
        associated = load_operator_impact_feedback(
            OPERATOR_IMPACT_FEEDBACK_IN, current_incident_id=incident_id, generated_at=now,
        )
        if not associated["is_current"]:
            health_dimensions["operator_impact_feedback"] = associated
        else:
            guarded_baseline = baseline_history
            if not observed_impact_safe(associated):
                guarded_baseline = build_baseline_history(
                    generated_at=now,
                    previous_history=previous_baseline_history,
                    application_experience=application_experience,
                    operator_impact_feedback=associated,
                )
            dimensions, marked = evaluate(guarded_baseline, associated)
            # A report can guard an existing incident against normalization, but
            # cannot establish its own association by changing the selected event.
            if selected_incident_id(dimensions, marked) == incident_id:
                baseline_history, health_dimensions, wan_series_marked = guarded_baseline, dimensions, marked

    write_json_atomic(BASELINE_HISTORY_OUT, baseline_history)
    attribution = compute_network_attribution(
        rows_out,
        now,
        health_dimensions=health_dimensions,
        baseline_history=baseline_history,
        application_experience=application_experience,
    )
    write_json_atomic(ATTRIBUTION_OUT, attribution)
    dashboard_health = build_dashboard_health(
        rows_out,
        attribution,
        now,
        health_dimensions=health_dimensions,
        baseline_history=baseline_history,
        application_experience=application_experience,
    )
    health_digest = write_json_atomic(DASHBOARD_HEALTH_OUT, dashboard_health, fingerprint=True)
    mesh_context = refresh_mesh_context(
        VIZ_DIR / "mesh_context.json",
        generated_at=now,
        interval_windows=dashboard_health.get("composite_wan_buckets"),
    )
    incident_runs = find_sustained_wan_incidents(wan_series_marked)
    incidents = [classify_incident(run, lan_series) for run in incident_runs]
    interval_start, interval_end = latest_bucket_interval(rows_out, generated_at=now)
    interval_summary = build_interval_summary(
        rows=rows_out,
        start=interval_start,
        end=interval_end,
        generated_at=now,
        incidents=incidents,
        health_dimensions=health_dimensions,
        application_experience=application_experience,
        baseline_history=baseline_history,
        source_path=f"data/{src.name}",
    )
    write_json_atomic(INTERVAL_SUMMARY_OUT, interval_summary)
    time_context = build_time_context(
        mode="current",
        start=interval_start,
        end=interval_end,
        generated_at=now,
        incidents=incidents,
        external_contexts=[load_optional_json(INTERNET_CONDITIONS_IN), load_optional_json(APS_POWER_CONTEXT_IN)],
    )
    write_json_atomic(TIME_CONTEXT_OUT, time_context)
    turbulence_buckets = [bucket for bucket in classify_buckets(wan_series_marked) if bucket.get("is_turbulence")]
    attribution_observations = build_attribution_observations(
        attribution,
        generated_at=now,
        telemetry_source_path=f"data/{src.name}",
    )
    episode_observations = build_episode_observations(
        incident_runs=incident_runs,
        incidents=incidents,
        turbulence_buckets=turbulence_buckets,
        generated_at=now,
        telemetry_source_path=f"data/{src.name}",
    )
    observations_projection = build_projection(
        attribution_observations + episode_observations,
        model_version=OBSERVATION_PROJECTION_MODEL_VERSION,
        generated_at=now,
    )
    write_json_atomic(OBSERVATIONS_OUT, observations_projection)
    investigation = build_automatic_investigation(
        rows_out=rows_out,
        generated_at=now,
        wan_series_marked=wan_series_marked,
        attribution=attribution,
        dashboard_health=dashboard_health,
        health_dimensions=health_dimensions,
        observations_projection=observations_projection,
    )
    investigation_write = write_investigation_if_changed(INVESTIGATION_OUT, investigation)
    investigation_changed = investigation_write["artifact_written"]
    similarity_enabled = optional_claim_output_enabled(INCIDENT_SIMILARITY_ENABLED_ENVIRONMENT)
    learnings_enabled = optional_claim_output_enabled(OPERATIONAL_LEARNINGS_ENABLED_ENVIRONMENT)
    history_write = write_completed_investigation_history(
        rows_out=rows_out,
        generated_at=now,
        wan_series_marked=wan_series_marked,
        attribution=attribution,
        dashboard_health=dashboard_health,
        health_dimensions=health_dimensions,
        observations_projection=observations_projection,
        investigations_dir=VIZ_DIR / "investigations",
        catalog_path=VIZ_DIR / "investigation_catalog.json",
        current_investigation=investigation,
        include_canonical_snapshots=similarity_enabled or learnings_enabled,
    )
    completed_snapshots = history_write["canonical_snapshots"]
    if similarity_enabled:
        incident_similarity = build_incident_similarity(
            current_investigation=investigation,
            completed_snapshots=completed_snapshots,
            generated_at=now,
        )
    else:
        incident_similarity = disabled_incident_similarity(now)
    write_json_atomic(INCIDENT_SIMILARITY_OUT, incident_similarity)
    if learnings_enabled:
        operational_learnings = build_operational_learnings(
            completed_snapshots=completed_snapshots,
            baseline_history=baseline_history,
            generated_at=now,
        )
    else:
        operational_learnings = disabled_operational_learnings(now)
    write_json_atomic(OPERATIONAL_LEARNINGS_OUT, operational_learnings)
    print(
        f"Wrote {len(chart_rows)} rows to {OUT} from telemetry source {src.name} "
        f"using {chart_read_diagnostics.source_used}"
    )
    print(f"Wrote network attribution export to {ATTRIBUTION_OUT}")
    print(f"Wrote dashboard health projection to {DASHBOARD_HEALTH_OUT}")
    print(f"Wrote baseline history artifact to {BASELINE_HISTORY_OUT}")
    print(f"Wrote interval summary artifact to {INTERVAL_SUMMARY_OUT}")
    print(f"Wrote time context artifact to {TIME_CONTEXT_OUT}")
    print(f"Wrote incident similarity artifact to {INCIDENT_SIMILARITY_OUT} ({incident_similarity.get('status', 'enabled')})")
    print(f"Wrote operational learnings artifact to {OPERATIONAL_LEARNINGS_OUT} ({operational_learnings.get('status', 'enabled')})")
    print(f"Wrote observations projection to {OBSERVATIONS_OUT}")
    print(
        "Wrote Mesh Signal current and historical evidence projection to "
        f"viz/mesh_context.json ({mesh_context['status']})"
    )
    print(f"Investigation artifact {'updated' if investigation_changed else 'unchanged'} at {INVESTIGATION_OUT}")
    print(
        f"Investigation history contains {history_write['snapshot_count']} immutable snapshots; "
        f"wrote {len(history_write['snapshots_written'])} new snapshots"
    )
    print(f"WAN baseline files used: {', '.join(baseline_sources) if baseline_sources else 'none'}")
    print(f"WAN baseline hours available: {sorted(baseline_by_hour.keys())}")

    # The raw observation source orders rows chronologically, and projection
    # preserves that order. Publish this receipt after every output has returned.
    write_json_atomic(VIZ_DIR / COMPLETION_RECEIPT, {
        "schema_version": 1,
        "generated_at": now.isoformat(),
        "completed_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "observation_through": chart_rows[-1]["ts"] if chart_rows else None,
        "sha256": {OUT.name: csv_digest, DASHBOARD_HEALTH_OUT.name: health_digest},
    })


if __name__ == "__main__":
    main()
