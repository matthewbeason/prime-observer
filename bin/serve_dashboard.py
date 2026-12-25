#!/usr/bin/env python3
"""Serve the dashboard on loopback and the configured private LAN only."""

import argparse
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
from pathlib import Path
import subprocess
import sys
import threading
import time


class DashboardHandler(SimpleHTTPRequestHandler):
    def send_head(self):
        root = Path(self.directory).resolve()
        path = Path(self.translate_path(self.path))
        if path.is_dir():
            path = path / "index.html"
        try:
            relative = path.resolve().relative_to(root)
        except (ValueError, OSError, RuntimeError):
            self.send_error(404)
            return None
        if any(part.startswith(".") for part in relative.parts) or not path.is_file():
            self.send_error(404)
            return None
        return super().send_head()


class DashboardServer(ThreadingHTTPServer):
    def __init__(self, address, directory, allowed_network):
        self.allowed_network = allowed_network
        super().__init__(address, partial(DashboardHandler, directory=str(directory)))

    def verify_request(self, request, client_address):
        return ipaddress.IPv4Address(client_address[0]) in self.allowed_network


def lan_address(interface, network):
    try:
        result = subprocess.run(
            ["/usr/sbin/ipconfig", "getifaddr", interface],
            capture_output=True, text=True, timeout=2, check=True,
        )
        address = ipaddress.IPv4Address(result.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return str(address) if address in network else None


def start_server(address, port, directory, allowed_network):
    server = DashboardServer((address, port), directory, allowed_network)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Dashboard listening on {address}:{port}", flush=True)
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--lan-interface", required=True)
    parser.add_argument("--lan-network", type=ipaddress.IPv4Network, required=True)
    args = parser.parse_args()
    private_networks = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    if not any(args.lan_network.subnet_of(ipaddress.IPv4Network(net)) for net in private_networks):
        parser.error("LAN network must be an RFC 1918 private IPv4 subnet")

    # Keep loopback alive even while Wi-Fi is disconnected or changes address.
    loopback = start_server("127.0.0.1", args.port, args.directory,
                            ipaddress.IPv4Network("127.0.0.0/8"))
    lan = None
    try:
        while True:
            address = lan_address(args.lan_interface, args.lan_network)
            if lan is not None and lan.server_address[0] != address:
                lan.shutdown()
                lan.server_close()
                lan = None
            if lan is None and address is not None:
                try:
                    lan = start_server(address, args.port, args.directory, args.lan_network)
                except OSError as exc:
                    print(f"LAN listener unavailable: {exc}", file=sys.stderr, flush=True)
            time.sleep(5)
    finally:
        for server in (lan, loopback):
            if server is not None:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    main()
