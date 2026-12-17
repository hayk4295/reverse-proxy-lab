"""Integration tests use disposable loopback ports and the actual CLI."""
from contextlib import contextmanager
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
from threading import Thread
import time
import unittest

CLI = Path(__file__).with_name("reverse_proxy.py")
HOST = "127.0.0.1"


@contextmanager
def lab(role, *args):
    with subprocess.Popen(
        [sys.executable, "-B", str(CLI), role, "--port", "0", *args],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as p:
        line = Queue()
        reader = Thread(target=lambda: line.put(p.stdout.readline()), daemon=True)
        reader.start()
        try:
            try:
                startup = line.get(timeout=4).strip()
            except Empty:
                raise AssertionError("lab CLI did not announce ready") from None
            prefix = f"{role} listening at http://{HOST}:"
            if not startup.startswith(prefix):
                raise AssertionError(f"unexpected CLI startup: {startup!r}")
            yield int(startup.removeprefix(prefix))
        finally:
            p.terminate()
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=2)
            reader.join(timeout=1)


def get(port, path, method="GET", headers=None, body=None):
    conn = http.client.HTTPConnection(HOST, port, timeout=3)
    try:
        conn.request(method, path, headers=headers or {}, body=body)
        response = conn.getresponse()
        return response.status, response.getheader("X-Upstream-Attempts"), json.loads(response.read())
    finally:
        conn.close()


@contextmanager
def observer(status=200, payload=b'{"sample":true}', extra_headers=(), wait=0):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            seen.append((self.path, dict(self.headers)))
            if wait:
                time.sleep(wait)
            self.send_response(status)
            for key, value in extra_headers:
                self.send_header(key, value)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            try:
                self.end_headers()
                self.wfile.write(payload)
            except OSError:
                # Timed-out proxy intentionally disconnects.
                pass

    with ThreadingHTTPServer((HOST, 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield server.server_port, seen
        finally:
            server.shutdown()
            thread.join(timeout=2)


class LabTests(unittest.TestCase):
    def test_healthy_and_headers(self):
        with observer(extra_headers=(("Set-Cookie", "lab=sample"),)) as (up, seen):
            with lab("proxy", "--upstream-port", str(up)) as proxy:
                self.assertEqual(
                    get(proxy, "/health", headers={"Authorization": "synthetic",
                                                   "X-Forwarded-For": "192.0.2.5"}),
                    (200, "1", {"sample": True}))
                self.assertEqual(seen[0][0], "/health")
                self.assertNotIn("Authorization", seen[0][1])
                self.assertNotIn("X-Forwarded-For", seen[0][1])
                self.assertEqual(seen[0][1]["Host"], f"{HOST}:{up}")
                conn = http.client.HTTPConnection(HOST, proxy, timeout=2)
                try:
                    conn.request("GET", "/status")
                    self.assertIsNone(conn.getresponse().getheader("Set-Cookie"))
                finally:
                    conn.close()

    def test_fixture_health_and_retry(self):
        with lab("fixture", "--mode", "transient") as up:
            with lab("proxy", "--upstream-port", str(up)) as proxy:
                self.assertEqual(get(proxy, "/health"), (200, "1", {"health": "ok"}))
                self.assertEqual(get(proxy, "/status"), (200, "2", {"state": "ready"}))
                self.assertEqual(get(proxy, "/status"), (200, "1", {"state": "ready"}))

    def test_persistent_unavailable(self):
        with lab("fixture", "--mode", "unavailable") as up:
            with lab("proxy", "--upstream-port", str(up)) as proxy:
                self.assertEqual(get(proxy, "/status"), (503, "2", {"state": "busy"}))

    def test_no_route_to_arbitrary_url_or_post(self):
        with observer() as (up, seen):
            with lab("proxy", "--upstream-port", str(up)) as proxy:
                self.assertEqual(get(proxy, "http://example.invalid/health",
                                     headers={"Host": f"{HOST}:{proxy}"})[:2], (404, None))
                self.assertEqual(get(proxy, "/health?target=example.invalid")[:2], (404, None))
                self.assertEqual(get(proxy, "/status", method="POST")[:2], (405, None))
                self.assertEqual(get(proxy, "/health", body=b"not empty")[:2], (400, None))
                self.assertEqual(get(proxy, "/health", headers={"Host": "example.invalid"})[:2],
                                 (400, None))
                self.assertEqual(seen, [])

    def test_upstream_404_not_retried(self):
        with observer(404, b'{"error":"not found"}') as (up, seen):
            with lab("proxy", "--upstream-port", str(up)) as proxy:
                self.assertEqual(get(proxy, "/status"), (404, "1", {"error": "not found"}))
            self.assertEqual(len(seen), 1)

    def test_redirect_does_not_forward_or_retry(self):
        with observer(302, extra_headers=(("Location", "https://example.invalid"),)) as (up, seen):
            with lab("proxy", "--upstream-port", str(up)) as proxy:
                self.assertEqual(get(proxy, "/status"),
                                 (502, "1", {"error": "unexpected upstream status"}))
            self.assertEqual(len(seen), 1)

    def test_oversize_and_malformed_bodies(self):
        for payload, expected in [(b"x" * 4097, "upstream body too large"),
                                  (b'["not an object"]', "invalid upstream JSON object")]:
            with self.subTest(expected=expected), observer(payload=payload) as (up, seen):
                with lab("proxy", "--upstream-port", str(up)) as proxy:
                    self.assertEqual(get(proxy, "/status"), (502, "1", {"error": expected}))
                self.assertEqual(len(seen), 1)

    def test_timeout_is_bounded(self):
        with observer(wait=0.3) as (up, seen):
            with lab("proxy", "--upstream-port", str(up), "--timeout", "0.05") as proxy:
                self.assertEqual(get(proxy, "/status"), (504, "2", {"error": "upstream timed out"}))
            self.assertEqual(len(seen), 2)

    def test_unavailable_upstream_is_gateway_error(self):
        # An ephemeral socket bound but not listening reserves an unused port.
        import socket
        with socket.socket() as idle:
            idle.bind((HOST, 0))
            with lab("proxy", "--upstream-port", str(idle.getsockname()[1])) as proxy:
                self.assertEqual(get(proxy, "/status"),
                                 (502, "2", {"error": "upstream connection failed"}))

    def test_cli_rejects_invalid_scope(self):
        for args in (["--upstream-port", "0"], ["--port", "4040", "--upstream-port", "4040"],
                     ["--timeout", "nan"], ["--upstream-host", "example.invalid"]):
            with self.subTest(args=args):
                result = subprocess.run([sys.executable, str(CLI), "proxy", *args],
                                        capture_output=True, timeout=3)
                self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main()
