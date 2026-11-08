#!/usr/bin/env python3
"""Check the local collection, transform publication, and HTTP serving chain."""

import datetime as dt
import hashlib
import http.client
import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import storage


COMPLETION_RECEIPT = "pipeline_completion.json"
ARTIFACTS = ("latest.csv", "dashboard_health.json")
FRESHNESS_BUDGET = dt.timedelta(minutes=5)
PUBLICATION_RETRY_SECONDS = 45
HTTP_TIMEOUT_SECONDS = 2
ARTIFACT_BYTE_LIMIT = 16 * 1024 * 1024


class CheckFailure(Exception):
    def __init__(self, stage, detail, *, retry_seconds=0, pending_receipt=None):
        super().__init__(detail)
        self.stage = stage
        self.retry_seconds = retry_seconds
        self.pending_receipt = pending_receipt


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError("missing timestamp")
    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("timestamp has no UTC offset")
    return parsed.astimezone(dt.timezone.utc)


def newest_observation(database):
    try:
        with closing(storage.connect_read_only(database)) as connection:
            row = connection.execute(
                "SELECT observed_at FROM raw_probe_observations "
                "ORDER BY observed_at_epoch_us DESC LIMIT 1"
            ).fetchone()
        if row is None:
            raise ValueError("no committed observations")
        return timestamp(row[0])
    except (OSError, sqlite3.Error, storage.StorageError, ValueError, OverflowError) as exc:
        raise CheckFailure("collection", f"SQLite watermark unavailable ({exc})") from exc


def read_receipt(path):
    try:
        with path.open("rb") as stream:
            data = stream.read(4097)
        if len(data) > 4096:
            raise ValueError("receipt exceeds 4 KiB")
        return data
    except (OSError, ValueError) as exc:
        raise CheckFailure("publication", f"completion receipt unavailable ({exc})", retry_seconds=1) from exc


def parse_receipt(data):
    try:
        receipt = json.loads(data)
        if not isinstance(receipt, dict) or receipt.get("schema_version") != 1:
            raise ValueError("unsupported receipt schema")
        generated = timestamp(receipt.get("generated_at"))
        completed = timestamp(receipt.get("completed_at"))
        observed = timestamp(receipt.get("observation_through"))
        if not observed <= generated <= completed:
            raise ValueError("receipt timestamps are out of order")
        hashes = receipt.get("sha256")
        if not isinstance(hashes, dict) or any(
            not isinstance(hashes.get(name), str) or not re.fullmatch(r"[0-9a-f]{64}", hashes[name])
            for name in ARTIFACTS
        ):
            raise ValueError("missing or invalid artifact fingerprint")
        return completed, observed, hashes
    except (ValueError, OverflowError, RecursionError) as exc:
        raise CheckFailure("publication", f"invalid completion receipt ({exc})", retry_seconds=1) from exc


def artifact_digest(read):
    digest = hashlib.sha256()
    remaining = ARTIFACT_BYTE_LIMIT
    while chunk := read(min(64 * 1024, remaining + 1)):
        remaining -= len(chunk)
        if remaining < 0:
            raise ValueError("artifact exceeds 16 MiB")
        digest.update(chunk)
    return digest.hexdigest()


def served_digest(name):
    deadline = time.monotonic() + HTTP_TIMEOUT_SECONDS
    with closing(http.client.HTTPConnection("127.0.0.1", 8000, timeout=HTTP_TIMEOUT_SECONDS)) as connection:
        connection.request("GET", f"/{name}")
        with connection.getresponse() as response:
            if response.status != 200:
                raise ValueError(f"HTTP {response.status}")

            def read(size):
                if time.monotonic() >= deadline:
                    raise TimeoutError("HTTP read exceeded time budget")
                return response.read1(size)

            return artifact_digest(read)


def check_artifacts(viz, hashes, receipt):
    serving_error = None
    for name in ARTIFACTS:
        try:
            if served_digest(name) != hashes[name]:
                serving_error = serving_error or f"HTTP {name} differs from the completed artifact"
        except (OSError, http.client.HTTPException, ValueError) as exc:
            serving_error = serving_error or f"HTTP {name} unavailable ({exc})"

        # Check disk after HTTP to attribute bytes from an overlapping transform
        # to publication. A stable disk match makes an HTTP mismatch a serving error.
        try:
            with (viz / name).open("rb") as stream:
                if artifact_digest(stream.read) != hashes[name]:
                    raise CheckFailure(
                        "publication", f"local {name} differs from the completion receipt",
                        retry_seconds=PUBLICATION_RETRY_SECONDS, pending_receipt=receipt,
                    )
        except (OSError, ValueError) as exc:
            raise CheckFailure("publication", f"local {name} unavailable ({exc})", retry_seconds=1) from exc

    if serving_error:
        raise CheckFailure("serving", serving_error, retry_seconds=1)


def check_once(base):
    newest = newest_observation(base / "data" / storage.DEFAULT_DATABASE.name)
    now = dt.datetime.now(dt.timezone.utc)
    if newest > now or now - newest > FRESHNESS_BUDGET:
        raise CheckFailure("collection", f"SQLite watermark outside freshness budget ({newest.isoformat()})")

    viz = base / "viz"
    receipt_path = viz / COMPLETION_RECEIPT
    data = read_receipt(receipt_path)
    completed, observed, hashes = parse_receipt(data)
    now = dt.datetime.now(dt.timezone.utc)
    if completed > now or now - completed > FRESHNESS_BUDGET:
        raise CheckFailure("publication", f"completion outside freshness budget ({completed.isoformat()})", retry_seconds=1)
    if observed > newest:
        raise CheckFailure(
            "publication", f"published watermark {observed.isoformat()} is ahead of SQLite {newest.isoformat()}",
            retry_seconds=1,
        )
    if now - observed > FRESHNESS_BUDGET:
        raise CheckFailure(
            "publication", f"published watermark outside freshness budget ({observed.isoformat()})",
            retry_seconds=1,
        )
    try:
        check_artifacts(viz, hashes, data)
    finally:
        if read_receipt(receipt_path) != data:
            raise CheckFailure("publication", "completion advanced during check", retry_seconds=1)
    return newest, completed, observed


def wait_to_retry(base, failure):
    if failure.pending_receipt is None:
        time.sleep(failure.retry_seconds)
        return

    # Retry as soon as this publication completes, before the next cycle starts.
    receipt = base / "viz" / COMPLETION_RECEIPT
    for _ in range(failure.retry_seconds):
        time.sleep(1)
        try:
            if read_receipt(receipt) != failure.pending_receipt:
                break
        except CheckFailure:
            break


def check_pipeline(base):
    try:
        try:
            newest, completed, observed = check_once(base)
        except CheckFailure as exc:
            if not exc.retry_seconds:
                raise
            wait_to_retry(base, exc)
            newest, completed, observed = check_once(base)
    except CheckFailure as exc:
        print(f"Pipeline: {exc.stage} failed: {exc}")
        return 1
    print(
        f"Pipeline: healthy | SQLite {newest.isoformat()} | completed {completed.isoformat()} "
        f"| served through {observed.isoformat()}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(check_pipeline(storage.BASE))
