import plistlib
import ipaddress
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
SYSTEM = ROOT / "launchd" / "system"
sys.path.insert(0, str(ROOT / "bin"))
from serve_dashboard import DashboardServer, lan_address


class MacOSRuntimeArchitectureTests(unittest.TestCase):
    def load(self, leaf):
        with (SYSTEM / leaf).open("rb") as handle:
            return plistlib.load(handle)

    def test_core_daemons_drop_privileges_and_use_unique_labels(self):
        payloads = [self.load(path.name) for path in sorted(SYSTEM.glob("*.plist"))]
        self.assertEqual(len(payloads), 4)
        self.assertEqual(len({item["Label"] for item in payloads}), 4)
        for payload in payloads:
            self.assertEqual(payload["UserName"], "mbeason")
            self.assertEqual(payload["GroupName"], "staff")
            self.assertNotIn("EnvironmentVariables", payload)

    def test_collector_and_transform_preserve_intervals(self):
        collector = self.load("com.mbeason.prime-observer.collector.plist")
        transform = self.load("com.mbeason.prime-observer.transform.plist")
        self.assertEqual(collector["StartInterval"], 30)
        self.assertEqual(transform["StartInterval"], 60)
        self.assertTrue(collector["RunAtLoad"])
        self.assertTrue(transform["RunAtLoad"])

    def test_http_is_single_private_keepalive_service(self):
        payload = self.load("com.mbeason.prime-observer.http.plist")
        arguments = payload["ProgramArguments"]
        self.assertTrue(payload["KeepAlive"])
        self.assertTrue(arguments[1].endswith("/bin/serve_dashboard.py"))
        self.assertEqual(arguments[arguments.index("--port") + 1], "8000")
        self.assertEqual(arguments[arguments.index("--directory") + 1],
                         "/Users/mbeason/Projects/prime-observer/viz")
        self.assertEqual(arguments[arguments.index("--lan-interface") + 1], "en1")
        self.assertEqual(arguments[arguments.index("--lan-network") + 1], "192.168.1.0/24")

    def test_dashboard_http_scope_and_document_root(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "viz"
            root.mkdir()
            (root / "index.html").write_text("dashboard")
            (root / "cloud_services.json").write_text('{}')
            (root / ".env").write_text("hidden")
            secret = base / "secret.txt"
            secret.write_text("private")
            (root / "escape.txt").symlink_to(secret)
            (root / "empty").mkdir()
            with DashboardServer(("127.0.0.1", 0), root,
                                 ipaddress.IPv4Network("127.0.0.0/8")) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    base_url = f"http://127.0.0.1:{server.server_port}"
                    for path, expected in [("/", b"dashboard"), ("/cloud_services.json", b"{}")]:
                        with urlopen(base_url + path, timeout=2) as response:
                            self.assertEqual(response.read(), expected)
                    for path in ("/.env", "/../secret.txt", "/escape.txt", "/empty/"):
                        with self.assertRaises(HTTPError) as error:
                            urlopen(base_url + path, timeout=2)
                        self.assertEqual(error.exception.code, 404)
                    server.allowed_network = ipaddress.IPv4Network("192.168.1.0/24")
                    self.assertTrue(server.verify_request(None, ("192.168.1.10", 1234)))
                    self.assertFalse(server.verify_request(None, ("192.168.2.10", 1234)))
                    self.assertFalse(server.verify_request(None, ("8.8.8.8", 1234)))
                finally:
                    server.shutdown()
                    thread.join(timeout=2)

    def test_lan_address_tracks_only_configured_private_subnet(self):
        network = ipaddress.IPv4Network("192.168.1.0/24")
        for output, expected in (("192.168.1.22\n", "192.168.1.22"),
                                 ("192.168.1.24\n", "192.168.1.24"),
                                 ("192.168.2.22\n", None), ("", None)):
            with patch("serve_dashboard.subprocess.run", return_value=subprocess.CompletedProcess(
                    [], 0, stdout=output)):
                self.assertEqual(lan_address("en1", network), expected)

    def test_core_backup_is_local_and_keeps_calendar_schedule(self):
        payload = self.load("com.mbeason.prime-observer.storage-backup.plist")
        self.assertEqual(payload["StartCalendarInterval"], {"Hour": 3, "Minute": 15})
        self.assertIn("--no-replicate", payload["ProgramArguments"])

    def test_live_pipeline_avoids_background_resource_limits(self):
        for component in ("collector", "transform", "http"):
            payload = self.load(f"com.mbeason.prime-observer.{component}.plist")
            self.assertEqual(payload["ProcessType"], "Standard")
        backup = self.load("com.mbeason.prime-observer.storage-backup.plist")
        self.assertEqual(backup["ProcessType"], "Background")

    def test_runtime_tool_uses_explicit_domains_and_preserves_rollback(self):
        body = (ROOT / "bin" / "prime_runtime.sh").read_text()
        self.assertIn('launchctl bootstrap system', body)
        self.assertIn('launchctl bootout "gui/$OWNER_UID/$label"', body)
        self.assertIn("LaunchAgent Rollback", body)
        self.assertIn("Prime core: running (system ownership", body)
        self.assertIn("Optional iCloud replication", body)
        self.assertNotIn("sudo launchctl", body)


if __name__ == "__main__":
    unittest.main()
