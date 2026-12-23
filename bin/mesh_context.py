#!/usr/bin/env python3
"""Build Prime Observer's current, read-only Mesh Signal evidence projection."""

from __future__ import annotations

import datetime as dt
import ipaddress
import json
import os
import re
import shlex
import sqlite3
import subprocess
import tempfile
from copy import deepcopy
from pathlib import Path
from typing import Any


SCHEMA_VERSION = 1
MODEL_VERSION = "prime_observer.mesh_context.v1"
SOURCE_ENV = "MESH_SIGNAL_ARTIFACT_PATH"
HISTORY_ENV = "MESH_SIGNAL_HISTORY_PATH"
PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / ".env.mesh"
DEFAULT_HISTORY_PATH = Path.home() / "Library" / "Application Support" / "MeshSignal" / "mesh_signal_history.sqlite3"
INTENDED_POLL_SECONDS = 5 * 60
FRESH_THROUGH_SECONDS = 12 * 60
CURRENT_USE_THROUGH_SECONDS = 30 * 60
MAX_CLIENT_DETAILS = 256
FAMILY_NAMES = ("router", "satellites", "clients", "capabilities")
PRESERVED_FAMILIES = ("router", "satellites", "clients")
SOURCE_STATUSES = {"complete", "partial", "failed"}
IDENTITY_EXPOSURE_MODES = {"minimal", "local", "full"}
ID_PATTERN = re.compile(r"^(?:node|client)_[0-9a-f]{24}$")
IDENTITY_PATTERN = re.compile(r"^identity_[0-9a-f]{24}$")
ERROR_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*$")
WARNING_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]+$")
MAC_PATTERN = re.compile(r"(?i)(?<![0-9a-f])(?:[0-9a-f]{2}:){5}[0-9a-f]{2}(?![0-9a-f])")
IPV4_PATTERN = re.compile(
    r"(?<![0-9])(?:25[0-5]|2[0-4][0-9]|1?[0-9]{1,2})"
    r"(?:\.(?:25[0-5]|2[0-4][0-9]|1?[0-9]{1,2})){3}(?![0-9])"
)
IPV6_PATTERN = re.compile(
    r"(?i)(?<![0-9a-f:])(?:[0-9a-f]{1,4}:){3,7}[0-9a-f]{0,4}(?![0-9a-f:])"
    r"|(?<![0-9a-f:])[0-9a-f]{1,4}::[0-9a-f:]*[0-9a-f](?![0-9a-f:])"
)
FORBIDDEN_KEYS = {
    "authorization", "cookie", "ip", "mac", "password", "ssid", "token", "wan_ip",
}
HISTORY_SCHEMA_VERSION = "0.1"
HISTORY_EVENT_LABELS = {
    "lineage_started": ("lineage", "Identity lineage started"),
    "exposure_mode_changed": ("lineage", "Exposure mode changed"),
    "identity_epoch_changed": ("lineage", "Identity continuity reset"),
    "collection_became_unavailable": ("collection", "Collection became unavailable"),
    "collection_became_available": ("collection", "Collection became available"),
    "router_state_changed": ("router", "Router state changed"),
    "router_reboot_observed": ("router", "Router reboot observed"),
    "router_configuration_changed": ("configuration", "Router configuration changed"),
    "satellite_appeared": ("satellite", "Satellite appeared"),
    "satellite_disappeared": ("satellite", "Satellite disappeared"),
    "satellite_state_changed": ("satellite", "Satellite state changed"),
    "client_appeared": ("client", "Client appeared"),
    "client_disappeared": ("client", "Client disappeared"),
    "client_changed_node_association": ("client", "Client attachment changed"),
    "client_changed_band": ("client", "Client band changed"),
}
LINEAGE_BOUNDARY_EVENTS = {
    "lineage_started", "exposure_mode_changed", "identity_epoch_changed",
}


class MeshContextError(ValueError):
    """A bounded source rejection safe to expose in a generated artifact."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso_utc(value: dt.datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def parse_ts(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _history_state(state: str, summary: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "source_schema_version": None,
        "state": state,
        "summary": summary,
        "window": {"start": None, "end": None},
        "coverage": {
            "snapshot_count": 0,
            "first_completed_at": None,
            "last_completed_at": None,
            "exposure_modes": [],
        },
        "configuration_changes": [],
        "change_points": [],
        "timeline_points": [],
        "interval_contexts": [],
        "limitations": [
            "Mesh history is temporal correlation evidence only and does not establish causation.",
        ],
        "provenance": {
            "access_mode": "sqlite_read_only",
            "write_operations_performed": False,
            "source_reference": "mesh_signal_history_store",
        },
    }


def _history_window(interval_windows: list[dict[str, Any]] | None, generated_at: dt.datetime):
    parsed = []
    for item in interval_windows or []:
        if not isinstance(item, dict):
            continue
        start = parse_ts(item.get("t") or item.get("start"))
        end = parse_ts(item.get("t2") or item.get("end"))
        if start is not None and end is not None and end > start:
            parsed.append((start, end))
    if not parsed:
        return generated_at - dt.timedelta(hours=24), generated_at, []
    earliest = min(start for start, _ in parsed)
    latest = max(end for _, end in parsed)
    maximum_span = max((end - start for start, end in parsed), default=dt.timedelta(minutes=15))
    return earliest - maximum_span, latest + maximum_span, parsed


# Only explicitly known non-identifying setting values may leave the history
# store. Do not pass through raw evidence, arbitrary strings or identifiers.
_CONFIG_FLAGS = {
    "wan_configuration.enabled": "WAN enabled",
    "wan_configuration.dns_enabled_reported": "WAN DNS flag",
    "lan_configuration.dhcp_enabled": "LAN DHCP",
    "qos_enabled.enabled": "QoS",
    "traffic_meter_enabled.enabled": "Traffic meter",
    "guest_2g_enabled.enabled": "2.4 GHz guest",
    "guest_5g_enabled.enabled": "5 GHz guest",
}
_CONFIG_ENUMS = {
    "wan_configuration.connection_type": ("WAN connection", {"DHCP", "PPPoE", "Static", "PPTP", "L2TP"}),
    "wan_configuration.addressing_type": ("WAN addressing", {"DHCP", "Static", "PPPoE"}),
}
_CONFIG_SECURITY = {"WPA2/WPA3-Personal", "WPA2-Personal", "WPA3-Personal", "WPA-Personal",
                    "WPA/WPA2-Personal", "None", "WEP", "WPA2-PSK", "WPA3-SAE"}
for _group, _band in (("wifi_2g", "2.4 GHz"), ("wifi_5g", "5 GHz")):
    _CONFIG_FLAGS[f"{_group}.enabled"] = f"{_band} radio"
    _CONFIG_FLAGS[f"{_group}.broadcast_enabled"] = f"{_band} broadcast"
    _CONFIG_ENUMS[f"{_group}.security_mode"] = (f"{_band} encryption", _CONFIG_SECURITY)


def _configuration_value(key: str, value: Any) -> tuple[str, str] | None:
    if key in _CONFIG_FLAGS and type(value) is bool:
        return _CONFIG_FLAGS[key], "On" if value else "Off"
    if key in _CONFIG_ENUMS:
        label, accepted = _CONFIG_ENUMS[key]
        if isinstance(value, str) and value in accepted:
            return label, value
    if key == "wan_configuration.mtu" and type(value) is int and 576 <= value <= 9000:
        return "WAN MTU", str(value)
    for group, band, maximum in (("wifi_2g", "2.4 GHz", 14), ("wifi_5g", "5 GHz", 196)):
        if key == f"{group}.configured_channel":
            if isinstance(value, str) and value == "auto":
                return f"{band} configured channel", "Auto"
            if type(value) is int and 1 <= value <= maximum:
                return f"{band} configured channel", str(value)
    return None


def _configuration_details(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, str) or len(raw) > 16384:
        return []
    try:
        evidence = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(evidence, dict):
        return []
    before, after = evidence.get("before"), evidence.get("after")
    if not isinstance(before, dict) or not isinstance(after, dict) or set(before) != set(after):
        return []
    changes = []
    for key in sorted(before):
        old, new = _configuration_value(key, before[key]), _configuration_value(key, after[key])
        if old is not None and new is not None and old[1] != new[1]:
            changes.append({"label": old[0], "before": old[1], "after": new[1]})
    return changes


def _summarize_history_window(
    events: list[dict[str, Any]],
    snapshots: list[dict[str, Any]],
    start: dt.datetime,
    end: dt.datetime,
) -> dict[str, Any]:
    selected_events = [item for item in events if start <= item["observed"] < end]
    selected_snapshots = [item for item in snapshots if start <= item["completed"] < end]
    type_counts: dict[str, int] = {}
    category_counts: dict[str, int] = {}
    for item in selected_events:
        event_type = item["event_type"]
        category = item["category"]
        type_counts[event_type] = type_counts.get(event_type, 0) + 1
        category_counts[category] = category_counts.get(category, 0) + 1
    labels = []
    for event_type, count in sorted(type_counts.items()):
        label = HISTORY_EVENT_LABELS[event_type][1]
        labels.append(f"{label} ({count})" if count != 1 else label)
    statuses: dict[str, int] = {}
    for item in selected_snapshots:
        status = item["collection_status"]
        statuses[status] = statuses.get(status, 0) + 1
    return {
        "start": iso_utc(start),
        "end": iso_utc(end),
        "coverage_state": "observed" if selected_snapshots else "unobserved",
        "snapshot_count": len(selected_snapshots),
        "collection_status_counts": dict(sorted(statuses.items())),
        "event_count": len(selected_events),
        "change_point_count": len({item["observed_at"] for item in selected_events}),
        "category_counts": dict(sorted(category_counts.items())),
        "event_type_counts": dict(sorted(type_counts.items())),
        "changes": labels,
        "lineage_boundary": any(item["lineage_boundary"] for item in selected_events),
    }


def _probe_history(connection, source, addresses, start, end, now, windows):
    """Join a fresh unique local probe to same-lineage history; emit no IDs."""
    if not source or not addresses or source.get("schema_version") != "0.3":
        return None
    mode = source["privacy"]["exposure_mode"]
    completed = parse_ts(source["collection"]["completed_at"])
    if (mode not in {"local", "full"} or completed is None
            or not dt.timedelta(0) <= now - completed <= dt.timedelta(seconds=FRESH_THROUGH_SECONDS)
            or source["collection"]["families"]["clients"]["status"] == "failed"):
        return None
    matches = [item for item in source["clients"] if addresses.intersection(
        _canonical_local_address(value) for value in item.get("local_ip_addresses", []))]
    if len(matches) != 1:
        return None
    client_id = matches[0]["client_id"]
    anchor = connection.execute(
        """SELECT lineage_id, artifact_json FROM snapshots
           WHERE completed_at = ? AND identity_epoch = ? AND exposure_mode = ?
           LIMIT 2""", (source["collection"]["completed_at"], source["identity_epoch"], mode)
    ).fetchall()
    if len(anchor) != 1 or json.loads(anchor[0]["artifact_json"]) != source:
        return None
    rows = connection.execute(
        """SELECT collected_at, completed_at,
                  CASE WHEN lineage_id = ? THEN artifact_json END AS artifact_json
           FROM snapshots WHERE completed_at >= ? AND completed_at < ?
           ORDER BY completed_at DESC, sequence DESC LIMIT 500""",
        (anchor[0]["lineage_id"], iso_utc(start), iso_utc(min(end, now))),
    ).fetchall()
    samples, changes = [], []
    previous = None
    for row in reversed(rows):
        if row["artifact_json"] is None:
            previous = None
            continue
        observed = parse_ts(row["completed_at"])
        started = parse_ts(row["collected_at"])
        if observed is None or started is None or started > observed:
            previous = None
            continue
        item = json.loads(row["artifact_json"])
        try:
            _validate_source(item)
        except MeshContextError:
            previous = None
            continue
        if (item["schema_version"] != "0.3" or item["identity_epoch"] != source["identity_epoch"]
                or item["privacy"]["exposure_mode"] != mode
                or parse_ts(item["collection"]["completed_at"]) != observed
                or parse_ts(item["collected_at"]) != started):
            previous = None
            continue
        clients = [c for c in item["clients"] if c["client_id"] == client_id]
        client = clients[0] if len(clients) == 1 else {}
        role, label, node_id, backhaul, node_state = "unknown", "Unknown", None, None, None
        if (item["collection"]["status"] != "failed"
                and item["collection"]["families"]["clients"]["status"] != "failed"
                and client.get("association_resolution") == "resolved"
                and client.get("medium") == "wireless"):
            node_id = client.get("associated_node_id")
            if node_id and node_id == item["router"].get("node_id"):
                role, label = "router", "Main router"
            elif item["collection"]["families"]["satellites"]["status"] != "failed":
                for node in item["satellites"]:
                    if node["node_id"] == node_id:
                        role = "satellite"
                        label = node.get("friendly_name") or client.get("associated_node_name") or "Satellite"
                        label = (" ".join(label.split())[:48] or "Satellite"
                                 if isinstance(label, str) else "Satellite")
                        backhaul = node.get("backhaul_type")
                        node_state = node.get("state")
                        break
        point = {"at": iso_utc(observed), "role": role, "label": label}
        samples.append(point)
        if previous is not None and role != "unknown":
            prior, prior_id, prior_backhaul, prior_state = previous
            prior_time = parse_ts(prior["at"])
            if prior_time <= started and dt.timedelta(0) < observed - prior_time <= dt.timedelta(seconds=390):
                if node_id != prior_id:
                    changes.append({"from": prior["at"], "at": point["at"], "label":
                                    f"Terminus moved from {prior['label']} to {label}"})
                elif role == "satellite":
                    known = {"wired": "wired", "2_4_ghz": "2.4 GHz", "5_ghz": "5 GHz"}
                    if prior_backhaul in known and backhaul in known and prior_backhaul != backhaul:
                        changes.append({"from": prior["at"], "at": point["at"], "label":
                                        f"{label} backhaul changed from {known[prior_backhaul]} to {known[backhaul]}"})
                    if prior_state in {"online", "offline", "missing"} and node_state in {"online", "offline", "missing"} and prior_state != node_state:
                        changes.append({"from": prior["at"], "at": point["at"], "label":
                                        f"{label} state changed from {prior_state} to {node_state}"})
        previous = (point, node_id, backhaul, node_state) if role != "unknown" else None

    contexts = []
    for window in windows or []:
        if not isinstance(window, dict):
            continue
        lo = parse_ts(window.get("t") or window.get("start"))
        hi = parse_ts(window.get("t2") or window.get("end"))
        if lo is None or hi is None or hi <= lo:
            continue
        observations = [x for x in samples if lo <= parse_ts(x["at"]) < hi]
        known_labels = sorted({x["label"] for x in observations if x["role"] != "unknown"})
        in_window = [x for x in changes if lo <= parse_ts(x["from"]) < parse_ts(x["at"]) < hi]
        evidence = window.get("selectedEvidence")
        if not isinstance(evidence, dict):
            evidence = {}
        if not known_labels:
            line = "Terminus attachment is unknown for this interval."
        elif len(known_labels) > 1:
            line = "Terminus was observed on multiple nodes in this interval; exact transition time is unknown."
        else:
            line = f"Terminus was observed on {known_labels[0]} in this interval."
        if in_window:
            line += " " + in_window[0]["label"] + " between mesh samples."
            if evidence.get("lanBad") is True:
                line += " Gateway latency was elevated in the same interval; check the local Wi-Fi path first. Timing alone does not establish cause."
        contexts.append({"start": iso_utc(lo), "end": iso_utc(hi), "text": line})
    if not any(x["role"] != "unknown" for x in samples):
        return None
    return {"samples": samples, "changes": changes, "intervals": contexts}


def read_mesh_history(
    path: Path | None,
    *,
    generated_at: dt.datetime,
    interval_windows: list[dict[str, Any]] | None = None,
    probe_source: dict[str, Any] | None = None,
    probe_addresses: set[str] | None = None,
) -> dict[str, Any]:
    """Read and minimize Mesh Signal history without opening a write-capable connection."""
    if path is None:
        return _history_state("not_configured", "Mesh history is not configured.")
    window_start, window_end, parsed_intervals = _history_window(interval_windows, generated_at)
    connection = None
    try:
        path = path.expanduser()
        path.stat()
        uri = f"{path.resolve().as_uri()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=2)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        schema_row = connection.execute(
            "SELECT value FROM metadata WHERE key = 'history_schema_version'"
        ).fetchone()
        if schema_row is None or schema_row["value"] != HISTORY_SCHEMA_VERSION:
            raise MeshContextError("unsupported_history_schema")
        expected_columns = {
            "snapshots": {
                "sequence", "snapshot_id", "collected_at", "completed_at",
                "collection_status", "exposure_mode", "identity_epoch", "lineage_id",
                "artifact_schema_version", "artifact_json",
            },
            "events": {
                "sequence", "event_id", "event_type", "observed_at", "snapshot_id",
                "previous_snapshot_id", "exposure_mode", "identity_epoch", "lineage_id",
                "family", "entity_type", "entity_id", "evidence_json",
            },
        }
        for table, expected in expected_columns.items():
            columns = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
            if columns != expected:
                raise MeshContextError("history_schema_rejected")

        start_text = iso_utc(window_start)
        end_text = iso_utc(window_end)
        snapshot_rows = connection.execute(
            """
            SELECT completed_at, collection_status, exposure_mode
            FROM snapshots
            WHERE completed_at >= ? AND completed_at < ?
            ORDER BY completed_at, sequence
            """,
            (start_text, end_text),
        ).fetchall()
        event_rows = connection.execute(
            """
            SELECT event_type, observed_at, exposure_mode, family, entity_type,
                   CASE WHEN event_type = 'router_configuration_changed' THEN evidence_json END AS configuration_evidence
            FROM events
            WHERE observed_at >= ? AND observed_at < ?
            ORDER BY observed_at, sequence
            """,
            (start_text, end_text),
        ).fetchall()
        try:
            probe_attachment = _probe_history(
                connection, probe_source, probe_addresses or set(),
                window_start, window_end, generated_at, interval_windows,
            )
        except (sqlite3.Error, ValueError, TypeError, KeyError):
            probe_attachment = None
    except FileNotFoundError:
        return _history_state("missing", "Mesh history is not yet available.")
    except MeshContextError as error:
        return _history_state(error.code, "Mesh history contract is unsupported or invalid.")
    except (OSError, sqlite3.Error):
        return _history_state("unreadable", "Mesh history could not be read safely.")
    finally:
        if connection is not None:
            connection.close()

    snapshots = []
    for row in snapshot_rows:
        completed = parse_ts(row["completed_at"])
        if (
            completed is None
            or row["collection_status"] not in SOURCE_STATUSES
            or row["exposure_mode"] not in IDENTITY_EXPOSURE_MODES
        ):
            return _history_state("history_schema_rejected", "Mesh history contract is unsupported or invalid.")
        snapshots.append({
            "completed": completed,
            "completed_at": iso_utc(completed),
            "collection_status": row["collection_status"],
            "exposure_mode": row["exposure_mode"],
        })

    events = []
    configuration_points: dict[str, list[dict[str, str]]] = {}
    for row in event_rows:
        observed = parse_ts(row["observed_at"])
        event_type = row["event_type"]
        if (
            observed is None
            or event_type not in HISTORY_EVENT_LABELS
            or row["exposure_mode"] not in IDENTITY_EXPOSURE_MODES
        ):
            return _history_state("history_schema_rejected", "Mesh history contract is unsupported or invalid.")
        category, label = HISTORY_EVENT_LABELS[event_type]
        if event_type == "router_configuration_changed":
            if row["family"] != "router" or row["entity_type"] != "router":
                continue
            details = _configuration_details(row["configuration_evidence"])
            if not details:
                continue
            point = configuration_points.setdefault(iso_utc(observed), [])
            for detail in details:
                if detail not in point:
                    point.append(detail)
        events.append({
            "observed": observed,
            "observed_at": iso_utc(observed),
            "event_type": event_type,
            "category": category,
            "label": label,
            "exposure_mode": row["exposure_mode"],
            "lineage_boundary": event_type in LINEAGE_BOUNDARY_EVENTS,
        })

    grouped: dict[str, dict[str, Any]] = {}
    for item in events:
        if item["event_type"] == "router_configuration_changed":
            continue  # drawn separately at its actual observation time
        point = grouped.setdefault(item["observed_at"], {
            "observed_at": item["observed_at"],
            "event_count": 0,
            "category_counts": {},
            "changes": [],
            "exposure_mode": item["exposure_mode"],
            "lineage_boundary": False,
        })
        point["event_count"] += 1
        point["category_counts"][item["category"]] = point["category_counts"].get(item["category"], 0) + 1
        if item["label"] not in point["changes"]:
            point["changes"].append(item["label"])
        point["lineage_boundary"] = point["lineage_boundary"] or item["lineage_boundary"]
    change_points = []
    for point in grouped.values():
        point["category_counts"] = dict(sorted(point["category_counts"].items()))
        point["changes"].sort()
        change_points.append(point)

    interval_contexts = []
    timeline_points = []
    for start, end in parsed_intervals:
        span = end - start
        context = {
            "start": iso_utc(start),
            "end": iso_utc(end),
            "before": _summarize_history_window(events, snapshots, start - span, start),
            "during": _summarize_history_window(events, snapshots, start, end),
            "after": _summarize_history_window(events, snapshots, end, end + span),
        }
        interval_contexts.append(context)
        during_events = [item for item in events if start <= item["observed"] < end
                         and item["event_type"] != "router_configuration_changed"]
        if during_events:
            generic_summary = _summarize_history_window(during_events, [], start, end)
            timeline_points.append({
                "observed_at": during_events[0]["observed_at"],
                "interval_start": context["start"],
                "interval_end": context["end"],
                "event_count": len(during_events),
                "category_counts": generic_summary["category_counts"],
                "changes": generic_summary["changes"],
                "exposure_mode": during_events[-1]["exposure_mode"],
                "lineage_boundary": context["during"]["lineage_boundary"],
            })

    first = snapshots[0]["completed_at"] if snapshots else None
    last = snapshots[-1]["completed_at"] if snapshots else None
    return {
        "schema_version": 1,
        "source_schema_version": HISTORY_SCHEMA_VERSION,
        "state": "available",
        "summary": (
            f"Mesh history covers {len(snapshots)} snapshot(s) and {len(events)} derived change(s) in the dashboard window."
            if snapshots else "Mesh history is readable but has no snapshots in the dashboard window."
        ),
        "window": {"start": iso_utc(window_start), "end": iso_utc(window_end)},
        "coverage": {
            "snapshot_count": len(snapshots),
            "first_completed_at": first,
            "last_completed_at": last,
            "exposure_modes": sorted({item["exposure_mode"] for item in snapshots}),
        },
        "configuration_changes": [
            {"observed_at": timestamp, "changes": details}
            for timestamp, details in configuration_points.items()
        ],
        "change_points": change_points,
        "timeline_points": timeline_points,
        "interval_contexts": interval_contexts,
        **({"probe_attachment": probe_attachment} if probe_attachment is not None else {}),
        "limitations": [
            "Mesh history is temporal correlation evidence only and does not establish causation.",
            "Adjacent exposure or identity lineages are displayed as boundaries, not continuous entity history.",
            "No source identifiers, snapshot bodies, or raw event evidence are copied; only allowlisted configuration transitions are displayed.",
        ],
        "provenance": {
            "access_mode": "sqlite_read_only",
            "write_operations_performed": False,
            "source_reference": "mesh_signal_history_store",
        },
    }


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _walk(value: Any, path: str = "$"):
    yield path, value
    if isinstance(value, dict):
        for key, nested in value.items():
            yield from _walk(nested, f"{path}.{key}")
    elif isinstance(value, list):
        for index, nested in enumerate(value):
            yield from _walk(nested, f"{path}[{index}]")


def _allowed_local_ip_path(path: str, exposure_mode: str | None) -> bool:
    return (
        exposure_mode in {"local", "full"}
        and re.fullmatch(r"\$\.clients\[\d+\]\.local_ip_addresses\[\d+\]", path) is not None
    )


def _allowed_mac_path(path: str, exposure_mode: str | None) -> bool:
    return (
        exposure_mode == "full"
        and re.fullmatch(
            r"\$\.(?:router\.mac_address|satellites\[\d+\]\.mac_address|clients\[\d+\]\.mac_address)",
            path,
        ) is not None
    )


def _validate_privacy(
    payload: dict[str, Any], *, exposure_mode: str | None = None
) -> None:
    for path, value in _walk(payload):
        key = path.rsplit(".", 1)[-1].lower()
        if key in FORBIDDEN_KEYS:
            raise MeshContextError("privacy_rejected")
        if not isinstance(value, str) or key == "firmware_version":
            continue
        has_mac = MAC_PATTERN.search(value) is not None
        has_ip = IPV4_PATTERN.search(value) is not None or IPV6_PATTERN.search(value) is not None
        if has_mac:
            if not _allowed_mac_path(path, exposure_mode):
                raise MeshContextError("privacy_rejected")
            continue
        if has_ip and not _allowed_local_ip_path(path, exposure_mode):
            raise MeshContextError("privacy_rejected")


def _canonical_local_address(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        address = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return None
    if address.is_loopback or not (address.is_private or address.is_link_local):
        return None
    return address.compressed


def discover_probe_local_addresses() -> set[str]:
    """Read local interface addresses without performing a network request."""
    try:
        result = subprocess.run(
            ["/sbin/ifconfig"], check=True, capture_output=True, text=True, timeout=5
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    addresses = set()
    for candidate in re.findall(r"\binet6?\s+([^\s%]+)", result.stdout):
        if canonical := _canonical_local_address(candidate):
            addresses.add(canonical)
    return addresses


def _require_id(value: Any, *, nullable: bool = False) -> str | None:
    if nullable and value is None:
        return None
    if not isinstance(value, str) or not ID_PATTERN.fullmatch(value):
        raise MeshContextError("schema_rejected")
    return value


def _validate_family(name: str, family: Any, schema_version: str) -> None:
    if not isinstance(family, dict) or family.get("status") not in SOURCE_STATUSES:
        raise MeshContextError("schema_rejected")
    attempted = family.get("attempted_sources")
    successful = family.get("successful_sources")
    errors = family.get("errors")
    if not _is_int(attempted) or attempted < 0 or not _is_int(successful) or not 0 <= successful <= attempted:
        raise MeshContextError("schema_rejected")
    if not isinstance(errors, list) or any(
        not isinstance(item, str) or not ERROR_PATTERN.fullmatch(item) for item in errors
    ):
        raise MeshContextError("schema_rejected")
    if schema_version in {"0.2", "0.3"}:
        for field in ("normalized_item_count", "omitted_item_count"):
            if not _is_int(family.get(field)) or family[field] < 0:
                raise MeshContextError("schema_rejected")
        observed = family.get("source_observed_counts")
        if not isinstance(observed, dict) or any(
            not isinstance(key, str) or not _is_int(value) or value < 0
            for key, value in observed.items()
        ):
            raise MeshContextError("schema_rejected")


def _validate_source(payload: Any) -> str:
    if not isinstance(payload, dict):
        raise MeshContextError("schema_rejected")
    schema_version = payload.get("schema_version")
    if schema_version not in {"0.1", "0.2", "0.3"}:
        raise MeshContextError("unsupported_schema")
    exposure_mode = None
    if schema_version == "0.3":
        privacy = payload.get("privacy")
        if not isinstance(privacy, dict) or set(privacy) != {"exposure_mode"}:
            raise MeshContextError("schema_rejected")
        exposure_mode = privacy.get("exposure_mode")
        if exposure_mode not in IDENTITY_EXPOSURE_MODES:
            raise MeshContextError("schema_rejected")
    _validate_privacy(payload, exposure_mode=exposure_mode)
    required = {"collected_at", "collection", "source", "router", "satellites", "clients", "warnings"}
    if not required.issubset(payload):
        raise MeshContextError("schema_rejected")
    started = parse_ts(payload.get("collected_at"))
    if started is None:
        raise MeshContextError("schema_rejected")
    collection = payload.get("collection")
    if not isinstance(collection, dict) or collection.get("status") not in SOURCE_STATUSES:
        raise MeshContextError("schema_rejected")
    if not _is_int(collection.get("duration_ms")) or collection["duration_ms"] < 0:
        raise MeshContextError("schema_rejected")
    completed_value = collection.get("completed_at") if schema_version in {"0.2", "0.3"} else payload.get("collected_at")
    completed = parse_ts(completed_value)
    if completed is None:
        raise MeshContextError("schema_rejected")
    if schema_version in {"0.2", "0.3"}:
        elapsed_ms = round((completed - started).total_seconds() * 1000)
        if elapsed_ms < 0 or abs(elapsed_ms - collection["duration_ms"]) > 1000:
            raise MeshContextError("schema_rejected")
    families = collection.get("families")
    if not isinstance(families, dict) or set(families) != set(FAMILY_NAMES):
        raise MeshContextError("schema_rejected")
    for name in FAMILY_NAMES:
        _validate_family(name, families[name], schema_version)
    if collection["status"] == "complete" and any(
        family["status"] != "complete" for family in families.values()
    ):
        raise MeshContextError("schema_rejected")
    source = payload.get("source")
    if not isinstance(source, dict) or source.get("type") != "netgear_orbi" or not isinstance(source.get("collector_version"), str):
        raise MeshContextError("schema_rejected")
    router = payload.get("router")
    satellites = payload.get("satellites")
    clients = payload.get("clients")
    if not isinstance(router, dict) or not isinstance(satellites, list) or not isinstance(clients, list):
        raise MeshContextError("schema_rejected")
    router_id = _require_id(router.get("node_id"), nullable=True)
    if schema_version in {"0.2", "0.3"} and router.get("collection_reachability") not in {"confirmed", "unknown"}:
        raise MeshContextError("schema_rejected")
    if schema_version == "0.3":
        if "friendly_name" in router and exposure_mode == "minimal":
            raise MeshContextError("schema_rejected")
        if "mac_address" in router and exposure_mode != "full":
            raise MeshContextError("schema_rejected")
        if "friendly_name" in router and not isinstance(router["friendly_name"], str):
            raise MeshContextError("schema_rejected")
        if "mac_address" in router and (
            not isinstance(router["mac_address"], str)
            or not MAC_PATTERN.fullmatch(router["mac_address"])
        ):
            raise MeshContextError("schema_rejected")
    satellite_ids = []
    for item in satellites:
        if not isinstance(item, dict):
            raise MeshContextError("schema_rejected")
        satellite_ids.append(_require_id(item.get("node_id")))
        if schema_version == "0.3" and "mac_address" in item and exposure_mode != "full":
            raise MeshContextError("schema_rejected")
        if schema_version == "0.3" and "mac_address" in item and (
            not isinstance(item["mac_address"], str)
            or not MAC_PATTERN.fullmatch(item["mac_address"])
        ):
            raise MeshContextError("schema_rejected")
    if satellite_ids != sorted(set(satellite_ids)):
        raise MeshContextError("schema_rejected")
    known_nodes = set(satellite_ids)
    if router_id:
        known_nodes.add(router_id)
    client_ids = []
    for item in clients:
        if not isinstance(item, dict):
            raise MeshContextError("schema_rejected")
        client_ids.append(_require_id(item.get("client_id")))
        association = item.get("associated_node_id")
        if schema_version in {"0.2", "0.3"}:
            resolution = item.get("association_resolution")
            if resolution not in {"resolved", "unresolved", "missing"}:
                raise MeshContextError("schema_rejected")
            if resolution == "resolved" and association not in known_nodes:
                raise MeshContextError("schema_rejected")
            if resolution != "resolved" and association is not None:
                raise MeshContextError("schema_rejected")
        elif association is not None:
            _require_id(association)
        if schema_version == "0.3":
            local_fields = {"local_ip_addresses", "associated_node_name"} & set(item)
            if local_fields and exposure_mode == "minimal":
                raise MeshContextError("schema_rejected")
            if "mac_address" in item and exposure_mode != "full":
                raise MeshContextError("schema_rejected")
            if "associated_node_name" in item and not isinstance(
                item["associated_node_name"], str
            ):
                raise MeshContextError("schema_rejected")
            if "mac_address" in item and (
                not isinstance(item["mac_address"], str)
                or not MAC_PATTERN.fullmatch(item["mac_address"])
            ):
                raise MeshContextError("schema_rejected")
            addresses = item.get("local_ip_addresses")
            if addresses is not None:
                if not isinstance(addresses, list) or not addresses:
                    raise MeshContextError("schema_rejected")
                canonical = [_canonical_local_address(value) for value in addresses]
                if any(value is None for value in canonical):
                    raise MeshContextError("schema_rejected")
                expected = sorted(
                    set(canonical),
                    key=lambda value: (ipaddress.ip_address(value).version, value),
                )
                if addresses != expected:
                    raise MeshContextError("schema_rejected")
    if client_ids != sorted(set(client_ids)):
        raise MeshContextError("schema_rejected")
    if schema_version in {"0.2", "0.3"}:
        if families["satellites"].get("normalized_item_count") != len(satellites):
            raise MeshContextError("schema_rejected")
        if families["clients"].get("normalized_item_count") != len(clients):
            raise MeshContextError("schema_rejected")
        expected_router_count = 1 if router.get("collection_reachability") == "confirmed" else 0
        if families["router"].get("normalized_item_count") != expected_router_count:
            raise MeshContextError("schema_rejected")
        capabilities = payload.get("capabilities")
        if not isinstance(capabilities, dict):
            raise MeshContextError("schema_rejected")
        if families["capabilities"].get("normalized_item_count") != len(capabilities):
            raise MeshContextError("schema_rejected")
    epoch = payload.get("identity_epoch")
    if schema_version in {"0.2", "0.3"} and (
        not isinstance(epoch, str) or not IDENTITY_PATTERN.fullmatch(epoch)
    ):
        raise MeshContextError("schema_rejected")
    warnings = payload.get("warnings")
    if not isinstance(warnings, list) or any(
        not isinstance(item, dict) or not isinstance(item.get("code"), str)
        or not WARNING_PATTERN.fullmatch(item["code"]) for item in warnings
    ):
        raise MeshContextError("schema_rejected")
    if schema_version in {"0.2", "0.3"}:
        for warning in warnings:
            scope = warning.get("scope")
            affected = scope.get("affected_count") if isinstance(scope, dict) else None
            if (
                not isinstance(scope, dict)
                or scope.get("family") not in set(FAMILY_NAMES) | {"collection"}
                or scope.get("entity_type") not in {
                    "router", "satellite", "client", "capability", "transport", "artifact"
                }
                or (affected is not None and (not _is_int(affected) or affected < 1))
            ):
                raise MeshContextError("schema_rejected")
    return schema_version


def freshness(observed_at: dt.datetime | None, generated_at: dt.datetime) -> dict[str, Any]:
    if observed_at is None:
        return {
            "state": "unknown",
            "age_seconds": None,
            "is_fresh": False,
            "usable_for_current_semantics": False,
        }
    age = max(0, round((generated_at - observed_at).total_seconds()))
    if age <= FRESH_THROUGH_SECONDS:
        state = "fresh"
    elif age <= CURRENT_USE_THROUGH_SECONDS:
        state = "stale"
    else:
        state = "expired"
    return {
        "state": state,
        "age_seconds": age,
        "is_fresh": state == "fresh",
        "usable_for_current_semantics": age <= CURRENT_USE_THROUGH_SECONDS,
    }


def _family_projection(family: dict[str, Any], schema_version: str) -> dict[str, Any]:
    status = family["status"]
    return {
        "valid": True,
        "status": status,
        "usable_as_current": status == "complete",
        "successful_sources": family["successful_sources"],
        "attempted_sources": family["attempted_sources"],
        "errors": sorted(set(family.get("errors") or [])),
        "normalized_item_count": family.get("normalized_item_count") if schema_version in {"0.2", "0.3"} and status != "failed" else None,
        "source_observed_counts": dict(sorted((family.get("source_observed_counts") or {}).items())) if schema_version in {"0.2", "0.3"} else {},
        "omitted_item_count": family.get("omitted_item_count") if schema_version in {"0.2", "0.3"} else None,
    }


def _router_projection(router: dict[str, Any], schema_version: str) -> dict[str, Any]:
    reachability = router.get("collection_reachability")
    if schema_version == "0.1":
        reachability = "confirmed" if router.get("online") is True else "unknown"
    return {
        "node_id": router.get("node_id"),
        "collection_reachability": reachability if reachability in {"confirmed", "unknown"} else "unknown",
        "internet_state": router.get("internet_state") if router.get("internet_state") in {"up", "down", "unknown"} else "unknown",
        "wan_link_state": router.get("wan_link_state") if router.get("wan_link_state") in {"up", "down", "unknown"} else "unknown",
        "uptime_seconds": router.get("uptime_seconds") if _is_int(router.get("uptime_seconds")) else None,
        "memory_utilization_percent": router.get("memory_utilization_percent") if _is_int(router.get("memory_utilization_percent")) else None,
        "model": router.get("model") if isinstance(router.get("model"), str) else None,
        "firmware_version": router.get("firmware_version") if isinstance(router.get("firmware_version"), str) else None,
        "friendly_name": router.get("friendly_name") if schema_version == "0.3" and isinstance(router.get("friendly_name"), str) else None,
    }


def _satellite_projection(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "node_id": item.get("node_id"),
        "friendly_name": item.get("friendly_name") if isinstance(item.get("friendly_name"), str) else None,
        "state": item.get("state") if item.get("state") in {"online", "offline", "unknown"} else "unknown",
        "model": item.get("model") if isinstance(item.get("model"), str) else None,
        "firmware_version": item.get("firmware_version") if isinstance(item.get("firmware_version"), str) else None,
        "backhaul_type": item.get("backhaul_type") if item.get("backhaul_type") in {"wired", "2_4_ghz", "5_ghz", "unknown"} else "unknown",
        "quality_raw_relative": item.get("quality_raw") if _is_int(item.get("quality_raw")) else None,
    }


def _client_projection(item: dict[str, Any], known_nodes: set[str], schema_version: str) -> dict[str, Any]:
    association = item.get("associated_node_id")
    if schema_version in {"0.2", "0.3"}:
        resolution = item.get("association_resolution")
    elif association in known_nodes:
        resolution = "resolved"
    elif association is None:
        resolution = "missing"
    else:
        association = None
        resolution = "unresolved"
    return {
        "client_id": item.get("client_id"),
        "friendly_name": item.get("friendly_name") if isinstance(item.get("friendly_name"), str) else None,
        "medium": item.get("medium") if item.get("medium") in {"wired", "wireless", "unknown"} else "unknown",
        "band": item.get("band") if item.get("band") in {"2_4_ghz", "5_ghz"} else None,
        "network_role": item.get("network_role") if item.get("network_role") in {"main", "iot"} else None,
        "associated_node_id": association,
        "association_resolution": resolution,
        "signal_quality_raw_relative": item.get("signal_quality_raw") if _is_int(item.get("signal_quality_raw")) else None,
        "link_rate_mbps_apparent": item.get("link_rate_mbps_apparent") if _is_int(item.get("link_rate_mbps_apparent")) else None,
    }


def _probe_host_projection(
    source_clients: list[dict[str, Any]],
    projected_clients: list[dict[str, Any]],
    nodes: list[dict[str, Any]],
    *,
    exposure_mode: str | None,
    probe_local_addresses: set[str],
    collection_status: str,
    observed_at: str | None,
    current_freshness: dict[str, Any],
) -> dict[str, Any]:
    base = {
        "mapping_state": "identity_unavailable",
        "match_method": None,
        "lineage": "latest_attempt",
        "collection_status": collection_status,
        "observed_at": observed_at,
        "freshness": deepcopy(current_freshness),
        "attachment": None,
    }
    if collection_status == "failed":
        base["mapping_state"] = "client_family_unavailable"
        return base
    if exposure_mode not in {"local", "full"}:
        base["mapping_state"] = "identity_withheld"
        return base
    if not probe_local_addresses:
        return base

    matches: list[int] = []
    for index, item in enumerate(source_clients):
        addresses = {
            address
            for value in item.get("local_ip_addresses") or []
            if (address := _canonical_local_address(value))
        }
        if addresses & probe_local_addresses:
            matches.append(index)
    if not matches:
        base["mapping_state"] = "not_found"
        base["match_method"] = "local_address_intersection"
        return base
    if len(matches) != 1:
        base["mapping_state"] = "ambiguous"
        base["match_method"] = "local_address_intersection"
        return base

    source_client = source_clients[matches[0]]
    client = projected_clients[matches[0]]
    node = next(
        (item for item in nodes if item.get("node_id") == client.get("associated_node_id")),
        None,
    )
    node_name = source_client.get("associated_node_name")
    if not isinstance(node_name, str):
        node_name = node.get("friendly_name") if isinstance(node, dict) else None
    attachment = {
        "node_role": node.get("role") if isinstance(node, dict) else None,
        "node_name_local": node_name if isinstance(node_name, str) else None,
        "medium": client.get("medium"),
        "band": client.get("band"),
        "network_role": client.get("network_role"),
        "association_resolution": client.get("association_resolution"),
        "signal_quality_raw_relative": client.get("signal_quality_raw_relative"),
        "link_rate_mbps_apparent": client.get("link_rate_mbps_apparent"),
    }
    base.update({
        "mapping_state": "matched",
        "match_method": "local_address_intersection",
        "attachment": attachment,
    })
    return base


def _increment(group: dict[str, int], key: Any) -> None:
    label = "unknown" if key is None else str(key)
    group[label] = group.get(label, 0) + 1


def _client_summary(clients: list[dict[str, Any]], available: bool) -> dict[str, Any]:
    if not available:
        return {
            "available": False, "total": None, "by_medium": {}, "by_band": {},
            "by_network_role": {}, "by_associated_node": {},
            "resolved_associations": None, "unresolved_associations": None,
            "missing_associations": None, "not_resolved_associations": None,
        }
    by_medium: dict[str, int] = {}
    by_band: dict[str, int] = {}
    by_role: dict[str, int] = {}
    by_node: dict[str, int] = {}
    for item in clients:
        _increment(by_medium, item.get("medium"))
        _increment(by_band, item.get("band"))
        _increment(by_role, item.get("network_role"))
        _increment(by_node, item.get("associated_node_id"))
    resolved = sum(item.get("association_resolution") == "resolved" for item in clients)
    unresolved = sum(item.get("association_resolution") == "unresolved" for item in clients)
    missing = sum(item.get("association_resolution") == "missing" for item in clients)
    return {
        "available": True,
        "total": len(clients),
        "by_medium": dict(sorted(by_medium.items())),
        "by_band": dict(sorted(by_band.items())),
        "by_network_role": dict(sorted(by_role.items())),
        "by_associated_node": dict(sorted(by_node.items())),
        "resolved_associations": resolved,
        "unresolved_associations": unresolved,
        "missing_associations": missing,
        "not_resolved_associations": len(clients) - resolved,
    }


def _warnings(payload: dict[str, Any], schema_version: str) -> list[dict[str, Any]]:
    result = []
    for item in payload.get("warnings", [])[:100]:
        scope = item.get("scope") if schema_version in {"0.2", "0.3"} and isinstance(item.get("scope"), dict) else {
            "family": "collection", "entity_type": "artifact", "affected_count": None,
        }
        result.append({
            "code": item["code"],
            "severity": item.get("severity") if item.get("severity") in {"info", "warning", "error"} else "warning",
            "message": str(item.get("message") or "Source warning.")[:300],
            "scope": {
                "family": scope.get("family"),
                "entity_type": scope.get("entity_type"),
                "affected_count": scope.get("affected_count") if _is_int(scope.get("affected_count")) else None,
            },
        })
    return result


def _last_good_entry(data: dict[str, Any], observed_at: dt.datetime, generated_at: dt.datetime) -> dict[str, Any]:
    return {
        "observed_at": iso_utc(observed_at),
        "freshness": freshness(observed_at, generated_at),
        "is_current": False,
        "data": deepcopy(data),
    }


def _refresh_last_good_ages(last_good: dict[str, Any], generated_at: dt.datetime) -> dict[str, Any]:
    result = deepcopy(last_good)
    families = result.get("families") if isinstance(result.get("families"), dict) else {}
    result["families"] = families
    for name in PRESERVED_FAMILIES:
        entry = families.get(name)
        if not isinstance(entry, dict):
            families[name] = None
            continue
        observed = parse_ts(entry.get("observed_at"))
        if observed is None or not isinstance(entry.get("data"), dict):
            families[name] = None
            continue
        entry["freshness"] = freshness(observed, generated_at)
        entry["is_current"] = False
    return result


def _empty_last_good(identity_epoch: str | None = None) -> dict[str, Any]:
    return {"identity_epoch": identity_epoch, "families": {name: None for name in PRESERVED_FAMILIES}}


def _existing_last_good(existing: Any, generated_at: dt.datetime) -> dict[str, Any]:
    if not isinstance(existing, dict) or existing.get("schema_version") != SCHEMA_VERSION or existing.get("model_version") != MODEL_VERSION:
        return _empty_last_good()
    last_good = existing.get("last_good")
    if not isinstance(last_good, dict):
        return _empty_last_good()
    try:
        _validate_privacy(existing)
    except MeshContextError:
        return _empty_last_good()
    return _refresh_last_good_ages(last_good, generated_at)


def _status_for(source_status: str, freshness_state: str) -> str:
    if freshness_state == "expired":
        return "unavailable"
    if freshness_state == "stale":
        return "stale"
    return {"complete": "ok", "partial": "partial", "failed": "failed"}[source_status]


def _summary(status: str, node_count: int | None, client_count: int | None) -> str:
    if status == "ok":
        return f"Mesh Signal collection is complete: {node_count or 0} nodes and {client_count or 0} attached clients."
    if status == "partial":
        return "Mesh Signal collection is partial; only complete families are current."
    if status == "failed":
        return "Latest Mesh Signal collection failed; last complete family data may be available."
    if status == "stale":
        return "Mesh Signal data is stale; current facts are age-labeled."
    return "Mesh Signal data is unavailable for current semantic use."


def _family_evidence(
    name: str,
    latest_attempt: dict[str, Any],
    last_good: dict[str, Any],
) -> dict[str, Any]:
    family = latest_attempt.get("families", {}).get(name)
    if isinstance(family, dict) and family.get("status") != "failed":
        if name == "router":
            data = {"router": latest_attempt.get("router")}
        elif name == "satellites":
            data = {
                "nodes": [
                    item for item in latest_attempt.get("nodes", [])
                    if item.get("role") == "satellite"
                ]
            }
        else:
            data = {
                "summary": latest_attempt.get("client_summary"),
                "probe_host": latest_attempt.get("probe_host"),
            }
        return {
            "lineage": "latest_attempt",
            "collection_status": family.get("status"),
            "observed_at": latest_attempt.get("collection_completed_at"),
            "freshness": deepcopy(latest_attempt.get("freshness")),
            "data": data,
        }
    retained = last_good.get("families", {}).get(name)
    if isinstance(retained, dict):
        data = deepcopy(retained.get("data"))
        if name == "clients" and isinstance(data, dict):
            data = {"summary": data.get("summary"), "probe_host": data.get("probe_host")}
        return {
            "lineage": "last_good",
            "collection_status": "complete",
            "observed_at": retained.get("observed_at"),
            "freshness": deepcopy(retained.get("freshness")),
            "data": data,
        }
    return {
        "lineage": "unavailable",
        "collection_status": family.get("status") if isinstance(family, dict) else None,
        "observed_at": None,
        "freshness": {
            "state": "unknown",
            "age_seconds": None,
            "is_fresh": False,
            "usable_for_current_semantics": False,
        },
        "data": None,
    }


def _lan_evidence(
    latest_attempt: dict[str, Any],
    last_good: dict[str, Any],
    status: str,
) -> dict[str, Any]:
    latest_freshness = latest_attempt.get("freshness") or {}
    freshness_state = latest_freshness.get("state")
    source_status = latest_attempt.get("source_status")
    if freshness_state == "expired":
        state, label = "expired", "Mesh evidence expired"
    elif freshness_state == "stale":
        state, label = "stale", "Mesh evidence stale"
    elif source_status == "failed":
        state, label = "latest_failed", "Latest Mesh collection failed"
    elif source_status == "partial":
        state, label = "partial", "Mesh evidence partial"
    elif status == "ok":
        state, label = "current", "Mesh evidence current"
    else:
        state, label = "unavailable", "Mesh evidence unavailable"

    router_evidence = _family_evidence("router", latest_attempt, last_good)
    satellite_evidence = _family_evidence("satellites", latest_attempt, last_good)
    client_evidence = _family_evidence("clients", latest_attempt, last_good)
    router_data = router_evidence.get("data") or {}
    router = router_data.get("router") if isinstance(router_data, dict) else None
    satellite_data = satellite_evidence.get("data") or {}
    satellites = satellite_data.get("nodes") if isinstance(satellite_data, dict) else None
    satellites = satellites if isinstance(satellites, list) else None
    client_data = client_evidence.get("data") or {}
    client_summary = client_data.get("summary") if isinstance(client_data, dict) else None
    client_summary = client_summary if isinstance(client_summary, dict) else None
    probe_host = client_data.get("probe_host") if isinstance(client_data, dict) else None
    probe_host = deepcopy(probe_host) if isinstance(probe_host, dict) else {
        "mapping_state": "client_family_unavailable",
        "match_method": None,
        "lineage": client_evidence["lineage"],
        "collection_status": client_evidence["collection_status"],
        "observed_at": client_evidence["observed_at"],
        "freshness": deepcopy(client_evidence["freshness"]),
        "attachment": None,
    }
    probe_host["lineage"] = client_evidence["lineage"]
    probe_host["collection_status"] = client_evidence["collection_status"]
    probe_host["observed_at"] = client_evidence["observed_at"]
    probe_host["freshness"] = deepcopy(client_evidence["freshness"])

    satellite_states = {"online": 0, "offline": 0, "unknown": 0}
    if satellites is not None:
        for item in satellites:
            item_state = item.get("state")
            satellite_states[item_state if item_state in satellite_states else "unknown"] += 1
    router_reported = (
        router.get("collection_reachability") == "confirmed"
        if isinstance(router, dict) else None
    )
    node_total = (
        (1 if router_reported else 0) + len(satellites)
        if router_reported is not None and satellites is not None else None
    )

    if state == "unavailable":
        summary = "Mesh evidence is unavailable; LAN telemetry remains available."
    elif state == "latest_failed":
        summary = "The latest collection failed; any displayed inventory is explicitly last known good."
    elif state in {"stale", "expired"}:
        summary = "Mesh inventory is age-labeled and must not be treated as current."
    elif state == "partial":
        summary = "Only successfully collected Mesh families are current; failed families use labeled prior evidence when available."
    else:
        summary = "Current Mesh inventory can qualify LAN evidence without changing LAN health or attribution."

    return {
        "state": state,
        "temporal_scope": "current_snapshot_only",
        "label": label,
        "summary": summary,
        "source_age_seconds": latest_freshness.get("age_seconds"),
        "router": {
            "lineage": router_evidence["lineage"],
            "observed_at": router_evidence["observed_at"],
            "freshness": router_evidence["freshness"],
            "reported": router_reported,
            "internet_state": router.get("internet_state") if isinstance(router, dict) else None,
            "wan_link_state": router.get("wan_link_state") if isinstance(router, dict) else None,
        },
        "satellites": {
            "lineage": satellite_evidence["lineage"],
            "collection_status": satellite_evidence["collection_status"],
            "observed_at": satellite_evidence["observed_at"],
            "freshness": satellite_evidence["freshness"],
            "total": len(satellites) if satellites is not None else None,
            "by_state": satellite_states if satellites is not None else {},
        },
        "nodes": {"total_reported": node_total},
        "clients": {
            "lineage": client_evidence["lineage"],
            "collection_status": client_evidence["collection_status"],
            "observed_at": client_evidence["observed_at"],
            "freshness": client_evidence["freshness"],
            "total": client_summary.get("total") if client_summary else None,
            "by_medium": deepcopy(client_summary.get("by_medium", {})) if client_summary else {},
            "by_band": deepcopy(client_summary.get("by_band", {})) if client_summary else {},
            "resolved_associations": client_summary.get("resolved_associations") if client_summary else None,
            "not_resolved_associations": client_summary.get("not_resolved_associations") if client_summary else None,
        },
        "probe_host": probe_host,
        "limitations": [
            "Current Mesh evidence is not point-in-time history for older LAN samples.",
            "Probe-host attachment is a current snapshot and is not point-in-time evidence for older LAN samples.",
            "Signal values are raw relative vendor metrics and link rates are apparent, not measured throughput.",
        ],
    }


def build_projection(
    source_payload: dict[str, Any] | None,
    *,
    source_state: str,
    generated_at: dt.datetime,
    existing_projection: dict[str, Any] | None = None,
    source_reference: str = "configured_mesh_signal_artifact",
    probe_local_addresses: set[str] | None = None,
    history_evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    last_good = _existing_last_good(existing_projection, generated_at)
    limitations: list[str] = []
    latest_attempt: dict[str, Any] = {
        "state": source_state,
        "source_status": None,
        "source_schema_version": None,
        "identity_epoch": None,
        "collection_started_at": None,
        "collection_completed_at": None,
        "collection_duration_ms": None,
        "freshness": freshness(None, generated_at),
        "families": {},
        "router": None,
        "nodes": [],
        "client_summary": _client_summary([], False),
        "clients": [],
        "probe_host": None,
        "warnings": [],
    }
    status = "unavailable"
    identity_continuity = "unknown"
    source_metadata = {"type": None, "collector_version": None, "router_model": None, "firmware_version": None}

    if source_payload is not None and source_state == "valid":
        schema_version = _validate_source(source_payload)
        collection = source_payload["collection"]
        families = collection["families"]
        source_status = collection["status"]
        started = parse_ts(source_payload["collected_at"])
        completed = parse_ts(collection.get("completed_at")) if schema_version in {"0.2", "0.3"} else None
        if completed is None and started is not None:
            completed = started + dt.timedelta(milliseconds=collection["duration_ms"])
        current_freshness = freshness(completed, generated_at)
        current_epoch = source_payload.get("identity_epoch") if schema_version in {"0.2", "0.3"} else None
        previous_epoch = last_good.get("identity_epoch")
        has_preserved_data = any(
            isinstance(last_good.get("families", {}).get(name), dict)
            for name in PRESERVED_FAMILIES
        )
        if schema_version == "0.1":
            identity_continuity = "legacy_unverifiable"
            limitations.append("Source schema 0.1 cannot signal identity-key replacement.")
            if has_preserved_data:
                limitations.append("Legacy identity cannot safely reuse prior last-good family data.")
            last_good = _empty_last_good()
        elif previous_epoch and previous_epoch != current_epoch:
            last_good = _empty_last_good(current_epoch)
            identity_continuity = "reset"
            limitations.append("Mesh identity continuity reset; earlier last-good family data was discarded.")
        elif previous_epoch is None and has_preserved_data:
            last_good = _empty_last_good(current_epoch)
            identity_continuity = "reset"
            limitations.append("Identity-aware source data replaced unverifiable last-good identity data.")
        else:
            identity_continuity = "continuous"
            last_good["identity_epoch"] = current_epoch

        family_projection = {
            name: _family_projection(families[name], schema_version) for name in FAMILY_NAMES
        }
        router = _router_projection(source_payload["router"], schema_version)
        satellites = [_satellite_projection(item) for item in source_payload["satellites"]]
        known_nodes = {item["node_id"] for item in satellites}
        if router.get("node_id"):
            known_nodes.add(router["node_id"])
        all_clients = [
            _client_projection(item, known_nodes, schema_version) for item in source_payload["clients"]
        ]
        all_clients = sorted(all_clients, key=lambda item: item["client_id"])
        clients_available = family_projection["clients"]["status"] != "failed"
        client_summary = _client_summary(all_clients, clients_available)
        clients = all_clients
        if len(all_clients) > MAX_CLIENT_DETAILS:
            clients = all_clients[:MAX_CLIENT_DETAILS]
            limitations.append("Client detail was bounded to the projection limit.")
        router_current = family_projection["router"]["status"] != "failed"
        satellites_current = family_projection["satellites"]["status"] != "failed"
        nodes = []
        if router_current:
            nodes.append({"role": "router", **router})
        if satellites_current:
            nodes.extend({"role": "satellite", **item} for item in satellites)
        exposure_mode = (
            source_payload.get("privacy", {}).get("exposure_mode")
            if schema_version == "0.3" else None
        )
        probe_host = _probe_host_projection(
            source_payload["clients"],
            all_clients,
            nodes,
            exposure_mode=exposure_mode,
            probe_local_addresses=probe_local_addresses or set(),
            collection_status=family_projection["clients"]["status"],
            observed_at=iso_utc(completed) if completed else None,
            current_freshness=current_freshness,
        )
        node_count = len(nodes) if router_current or satellites_current else None
        latest_attempt = {
            "state": source_status,
            "source_status": source_status,
            "source_schema_version": schema_version,
            "identity_epoch": current_epoch,
            "collection_started_at": iso_utc(started) if started else None,
            "collection_completed_at": iso_utc(completed) if completed else None,
            "collection_duration_ms": collection["duration_ms"],
            "freshness": current_freshness,
            "families": family_projection,
            "router": router if router_current else None,
            "nodes": nodes,
            "client_summary": client_summary,
            "clients": clients if clients_available else [],
            "probe_host": probe_host,
            "warnings": _warnings(source_payload, schema_version),
        }
        observed = completed or generated_at
        if families["router"]["status"] == "complete":
            last_good["families"]["router"] = _last_good_entry({"router": router}, observed, generated_at)
        if families["satellites"]["status"] == "complete":
            last_good["families"]["satellites"] = _last_good_entry({"nodes": satellites}, observed, generated_at)
        if families["clients"]["status"] == "complete":
            last_good["families"]["clients"] = _last_good_entry(
                {"summary": client_summary, "clients": clients, "probe_host": probe_host},
                observed,
                generated_at,
            )
        last_good = _refresh_last_good_ages(last_good, generated_at)
        status = _status_for(source_status, current_freshness["state"])
        source = source_payload["source"]
        source_metadata = {
            "type": source.get("type"),
            "collector_version": source.get("collector_version"),
            "router_model": source.get("router_model"),
            "firmware_version": source.get("firmware_version"),
        }
        summary = _summary(status, node_count, client_summary.get("total"))
    else:
        reason_messages = {
            "not_configured": "Mesh Signal source is not configured.",
            "missing": "Configured Mesh Signal artifact is missing.",
            "malformed": "Configured Mesh Signal artifact is unreadable or malformed.",
            "unsupported_schema": "Mesh Signal artifact schema is unsupported.",
            "privacy_rejected": "Mesh Signal artifact failed privacy validation.",
            "schema_rejected": "Mesh Signal artifact failed schema validation.",
        }
        summary = reason_messages.get(source_state, "Mesh Signal data is unavailable.")
        limitations.append(summary)

    lan_evidence = _lan_evidence(latest_attempt, last_good, status)
    return {
        "schema_version": SCHEMA_VERSION,
        "model_version": MODEL_VERSION,
        "artifact_type": "mesh_context",
        "generated_at": iso_utc(generated_at),
        "status": status,
        "summary": summary,
        "freshness": latest_attempt["freshness"],
        "identity_continuity": identity_continuity,
        "source": source_metadata,
        "latest_attempt": latest_attempt,
        "last_good": last_good,
        "lan_evidence": lan_evidence,
        "history_evidence": history_evidence or _history_state(
            "not_configured", "Mesh history is not configured."
        ),
        "warnings": latest_attempt["warnings"],
        "freshness_policy": {
            "intended_poll_seconds": INTENDED_POLL_SECONDS,
            "fresh_through_seconds": FRESH_THROUGH_SECONDS,
            "current_use_through_seconds": CURRENT_USE_THROUGH_SECONDS,
        },
        "privacy": {
            "classification": "local_only",
            "friendly_names_local_only": True,
            "source_exposure_mode": (
                source_payload.get("privacy", {}).get("exposure_mode")
                if isinstance(source_payload, dict) and source_payload.get("schema_version") == "0.3"
                else None
            ),
            "probe_identity_values_persisted": False,
            "safe_for_external_assistant": False,
        },
        "limitations": limitations,
        "provenance": {
            "producer": "bin/mesh_context.py",
            "source_reference": source_reference,
            "network_requests_performed": False,
        },
    }


def load_existing(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def read_local_config(path: Path) -> dict[str, str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    values: dict[str, str] = {}
    for raw_line in lines:
        line = raw_line.strip().lstrip("\ufeff")
        if not line or line.startswith("#") or "=" not in line:
            continue
        try:
            tokens = shlex.split(line, comments=True, posix=True)
        except ValueError:
            continue
        if tokens and tokens[0] == "export":
            tokens = tokens[1:]
        if not tokens:
            continue
        if len(tokens) >= 3 and tokens[1] == "=":
            key, value = tokens[0], " ".join(tokens[2:])
        elif "=" in tokens[0]:
            key, value = tokens[0].split("=", 1)
        else:
            continue
        key = key.strip()
        if key in {SOURCE_ENV, HISTORY_ENV}:
            values[key] = value.strip()
    return values


def configured_source_path(
    *,
    environ: dict[str, str],
    config_path: Path,
    project_root: Path,
) -> tuple[Path | None, str]:
    raw_path = str(environ.get(SOURCE_ENV, "")).strip()
    reference = "process_environment"
    if not raw_path:
        raw_path = read_local_config(config_path).get(SOURCE_ENV, "").strip()
        reference = "repository_local_config"
    if not raw_path:
        return None, "not_configured"
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = project_root / candidate
    return candidate, reference


def configured_history_path(
    *,
    environ: dict[str, str],
    config_path: Path,
    project_root: Path,
    use_default: bool,
) -> Path | None:
    raw_path = str(environ.get(HISTORY_ENV, "")).strip()
    if not raw_path:
        raw_path = read_local_config(config_path).get(HISTORY_ENV, "").strip()
    if not raw_path:
        return DEFAULT_HISTORY_PATH if use_default else None
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = project_root / candidate
    return candidate


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            os.chmod(temporary, 0o600)
            json.dump(payload, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def refresh_mesh_context(
    output_path: Path,
    *,
    source_path: Path | None = None,
    generated_at: dt.datetime | None = None,
    environ: dict[str, str] | None = None,
    config_path: Path = DEFAULT_CONFIG_PATH,
    project_root: Path = PROJECT_ROOT,
    probe_local_addresses: set[str] | None = None,
    history_path: Path | None = None,
    interval_windows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    generated = generated_at or utc_now()
    existing = load_existing(output_path)
    env = os.environ if environ is None else environ
    configured = source_path
    source_reference = "explicit_argument" if source_path is not None else "not_configured"
    if configured is None:
        configured, source_reference = configured_source_path(
            environ=env,
            config_path=config_path,
            project_root=project_root,
        )
    configured_history = history_path
    if configured_history is None:
        configured_history = configured_history_path(
            environ=env,
            config_path=config_path,
            project_root=project_root,
            use_default=source_path is None and project_root == PROJECT_ROOT,
        )
    source_payload = None
    state = "not_configured"
    if configured is not None:
        try:
            source_payload = json.loads(configured.read_text(encoding="utf-8"))
            state = "valid"
            _validate_source(source_payload)
        except FileNotFoundError:
            state = "missing"
            source_payload = None
        except (OSError, json.JSONDecodeError):
            state = "malformed"
            source_payload = None
        except MeshContextError as error:
            state = error.code
            source_payload = None
    addresses = (discover_probe_local_addresses() if probe_local_addresses is None and state == "valid"
                 else (probe_local_addresses or set()))
    projection = build_projection(
        source_payload,
        source_state=state,
        generated_at=generated,
        existing_projection=existing,
        source_reference=source_reference,
        probe_local_addresses=addresses,
        history_evidence=read_mesh_history(
            configured_history,
            generated_at=generated,
            interval_windows=interval_windows,
            probe_source=source_payload,
            probe_addresses=addresses,
        ),
    )
    write_json_atomic(output_path, projection)
    return projection


if __name__ == "__main__":
    base = Path(__file__).resolve().parents[1]
    refresh_mesh_context(base / "viz" / "mesh_context.json")
