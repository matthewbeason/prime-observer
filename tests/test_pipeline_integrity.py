import datetime as dt
import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import pipeline_integrity as pipeline
import storage


NOW = dt.datetime(2026, 11, 8, 2, tzinfo=dt.timezone.utc)


class FixedClock(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz)


class PipelineIntegrityTests(unittest.TestCase):
    def patch(self, target, name, **kwargs):
        patcher = mock.patch.object(target, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.viz = self.base / "viz"
        self.viz.mkdir()
        self.database = self.base / "data" / storage.DEFAULT_DATABASE.name
        storage.initialize_database(self.database)
        self.served = {}
        self.patch(pipeline.dt, "datetime", new=FixedClock)
        self.sleep = self.patch(pipeline.time, "sleep")
        connection = self.patch(pipeline.http.client, "HTTPConnection")
        connection.return_value.request.side_effect = self.request
        connection.return_value.getresponse.side_effect = self.response

    def request(self, method, path):
        self.requested = path.removeprefix("/")

    def response(self):
        response = io.BytesIO(self.served.get(self.requested, b""))
        response.status = 200 if self.requested in self.served else 404
        return response

    def commit(self, age):
        observed = NOW - dt.timedelta(seconds=age)
        with closing(storage.connect(self.database)) as connection:
            storage.ingest_rows(
                connection, [{"ts": observed.isoformat(), "host": "1.1.1.1", "phase_label": "fiber"}],
                source_file="data/bakeoff_20261107.csv", source_kind="collector_shadow",
            )
        return observed

    def publish(self, observed_age=60, completed_age=15):
        observed = NOW - dt.timedelta(seconds=observed_age)
        completed = NOW - dt.timedelta(seconds=completed_age)
        generated = completed - dt.timedelta(seconds=5)
        artifacts = {
            "latest.csv": f"ts,host\n{observed.isoformat()},1.1.1.1\n".encode(),
            "dashboard_health.json": json.dumps({"generated_at": generated.isoformat()}).encode(),
        }
        for name, data in artifacts.items():
            (self.viz / name).write_bytes(data)
        receipt = {
            "schema_version": 1,
            "generated_at": generated.isoformat(),
            "completed_at": completed.isoformat(),
            "observation_through": observed.isoformat(),
            "sha256": {name: hashlib.sha256(data).hexdigest() for name, data in artifacts.items()},
        }
        (self.viz / pipeline.COMPLETION_RECEIPT).write_text(json.dumps(receipt))
        self.served = artifacts

    def check(self, expected):
        output = io.StringIO()
        with redirect_stdout(output):
            code = pipeline.check_pipeline(self.base)
        self.assertEqual(code, 0 if expected == "healthy" else 1, output.getvalue())
        self.assertIn(f"Pipeline: {expected}", output.getvalue())
        return output.getvalue()

    def test_healthy_pipeline(self):
        observed = self.commit(60)
        self.publish()
        output = self.check("healthy")
        self.assertIn(f"SQLite {observed.isoformat()}", output)
        self.assertIn(f"served through {observed.isoformat()}", output)
        self.sleep.assert_not_called()

    def test_collection_stopped_while_artifacts_are_available(self):
        self.commit(301)
        self.publish(observed_age=301)
        self.check("collection failed")
        self.sleep.assert_not_called()

    def test_advancing_sqlite_with_stalled_transform(self):
        self.commit(15)
        self.publish(observed_age=390, completed_age=301)
        self.assertIn("completion outside freshness budget", self.check("publication failed"))
        self.sleep.assert_called_once_with(1)

    def test_recent_completion_cannot_make_old_published_rows_current(self):
        self.commit(15)
        self.publish(observed_age=301)
        self.assertIn("published watermark", self.check("publication failed"))

    def test_interrupted_transform_with_partially_replaced_artifacts(self):
        self.commit(15)
        self.publish()
        new_csv = f"ts,host\n{(NOW - dt.timedelta(seconds=15)).isoformat()},1.1.1.1\n".encode()
        (self.viz / "latest.csv").write_bytes(new_csv)
        self.served["latest.csv"] = new_csv
        self.assertIn("local latest.csv differs", self.check("publication failed"))
        self.assertEqual(self.sleep.call_count, pipeline.PUBLICATION_RETRY_SECONDS)

    def test_http_200_with_stale_csv_or_malformed_json_is_serving_failure(self):
        self.commit(60)
        for name, payload in (("latest.csv", b"ts,host\n2026-11-07T01:00:00+00:00,1.1.1.1\n"),
                              ("dashboard_health.json", b"{malformed")):
            with self.subTest(artifact=name):
                self.publish()
                self.served[name] = payload
                self.assertIn(f"HTTP {name} differs", self.check("serving failed"))

    def test_missing_and_unreadable_sqlite_fail_without_creating_or_rewriting_it(self):
        self.database.unlink()
        self.check("collection failed")
        self.assertFalse(self.database.exists())
        self.database.write_bytes(b"not a database")
        self.check("collection failed")
        self.assertEqual(self.database.read_bytes(), b"not a database")

    def test_normal_collection_ahead_of_publication(self):
        self.commit(20)
        self.publish(observed_age=140)
        self.check("healthy")
        self.sleep.assert_not_called()

    def test_successful_recovery_after_failure(self):
        self.commit(60)
        self.assertIn("receipt unavailable", self.check("publication failed"))
        self.publish()
        self.check("healthy")

    def test_concurrent_publication_recovers_on_one_retry(self):
        self.commit(20)
        self.publish()
        original_digest = pipeline.served_digest

        def advance_after_read(name):
            digest = original_digest(name)
            if name == "latest.csv":
                self.publish(observed_age=20, completed_age=2)
            return digest

        with mock.patch.object(pipeline, "served_digest", side_effect=advance_after_read):
            self.check("healthy")
        self.sleep.assert_called_once_with(1)

    def test_partial_publication_that_completes_during_retry_is_healthy(self):
        self.commit(20)
        self.publish()
        path = self.viz / "latest.csv"
        path.write_bytes(path.read_bytes() + b"new generation\n")
        self.served["latest.csv"] = path.read_bytes()
        self.sleep.side_effect = lambda _: self.publish(observed_age=20, completed_age=2)
        self.check("healthy")
        self.sleep.assert_called_once_with(1)
