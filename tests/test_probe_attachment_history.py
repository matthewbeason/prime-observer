"""Historical probe attachment uses only verified, same-lineage observations."""
from contextlib import closing
import datetime as dt
import json
import sqlite3
import unittest

import test_mesh_context as fixtures
from mesh_context import read_mesh_history


class ProbeAttachmentTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.MeshContextTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.db = self.fixture.write_history()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DELETE FROM events")
            db.execute("DELETE FROM snapshots")
        self.address = "192.168.1.51"
        self.now = fixtures.NOW

    def sample(self, minute, *, router=False, backhaul="5_ghz", unknown=False,
               lineage="local", other_client_router=False):
        completed = self.now + dt.timedelta(minutes=minute)
        row = fixtures.source_payload(completed_at=completed, schema_version="0.3",
                                      exposure_mode="local")
        probe = row["clients"][0]
        probe["local_ip_addresses"] = [self.address]
        probe["associated_node_id"] = fixtures.ROUTER_ID if router else fixtures.SATELLITE_ID
        if unknown:
            probe.update(associated_node_id=None, association_resolution="unresolved")
        if not other_client_router:
            row["clients"][1]["associated_node_id"] = fixtures.SATELLITE_ID
        row["satellites"][0]["backhaul_type"] = backhaul
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("""INSERT INTO snapshots
                       (snapshot_id,collected_at,completed_at,collection_status,exposure_mode,
                        identity_epoch,lineage_id,artifact_schema_version,artifact_json)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                       (str(minute), row["collected_at"], row["collection"]["completed_at"],
                        "complete", "local", row["identity_epoch"], lineage, "0.3", json.dumps(row)))
        return row

    def read(self, anchor, *, addresses=None, now=None):
        windows = [{"start": (self.now-dt.timedelta(minutes=16)).isoformat(),
                    "end": self.now.isoformat(), "selectedEvidence": {"lanBad": True}}]
        data = read_mesh_history(self.db, generated_at=now or self.now, interval_windows=windows,
                                 probe_source=anchor, probe_addresses=addresses or {self.address})
        return data.get("probe_attachment")

    def test_scoped_changes_and_no_raw_identity_in_payload(self):
        self.sample(-13, router=True)
        self.sample(-8)
        anchor = self.sample(-3, backhaul="wired", other_client_router=True)
        result = self.read(anchor)
        self.assertEqual([x["role"] for x in result["samples"]], ["router","satellite","satellite"])
        self.assertEqual(len(result["changes"]), 2)
        self.assertIn("Terminus moved", result["changes"][0]["label"])
        self.assertIn("backhaul changed", result["changes"][1]["label"])
        self.assertIn("check the local Wi-Fi path", result["intervals"][0]["text"])
        encoded = json.dumps(result)
        for value in (self.address, fixtures.CLIENT_A, fixtures.SATELLITE_ID, "Device B"):
            self.assertNotIn(value, encoded)

    def test_no_change_markers_across_gaps_or_lineage_boundaries(self):
        self.sample(-19, router=True)
        self.sample(-13, lineage="another")
        self.sample(-10)
        self.sample(-7, unknown=True)
        anchor = self.sample(-2, router=True)
        result = self.read(anchor)
        self.assertEqual(result["changes"], [])
        self.assertIn("unknown", [x["role"] for x in result["samples"]])

    def test_stale_unknown_or_nonmatching_anchor_suppresses_projection(self):
        anchor = self.sample(-3)
        self.assertIsNone(self.read(anchor, addresses={"192.168.1.52"}))
        self.assertIsNone(self.read(anchor, now=self.now+dt.timedelta(minutes=15)))
        anchor["router"]["uptime_seconds"] += 1
        self.assertIsNone(self.read(anchor))
