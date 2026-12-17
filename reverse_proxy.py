#!/usr/bin/env python3
"""Run a strictly local, fixed-upstream reverse-proxy exercise."""
import argparse
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import math

HOST = "127.0.0.1"
ROUTES = frozenset({"/health", "/status"})
MAX_BODY = 4096
RETRY_STATUSES = frozenset({503, 504})
MAX_ATTEMPTS = 2


def encoded(payload):
    return json.dumps(payload, separators=(",", ":")).encode("ascii")


class LabHandler(BaseHTTPRequestHandler):
    """A one-request-per-connection HTTP/1.0 handler for local exercises."""

    def setup(self):
        self.request.settimeout(2)
        super().setup()

    def log_message(self, *args):
        # Do not log request paths, headers or query strings.
        pass

    def reply(self, status, body, attempts=None):
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        if status == 405:
            self.send_header("Allow", "GET")
        if attempts is not None:
            self.send_header("X-Upstream-Attempts", str(attempts))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def check_request(self):
        expected_host = f"{HOST}:{self.server.server_port}"
        if self.headers.get_all("Host") != [expected_host]:
            self.reply(400, encoded({"error": "local lab Host header required"}))
        elif (self.headers.get("Transfer-Encoding") is not None
              or self.headers.get_all("Content-Length") not in (None, ["0"])):
            self.reply(400, encoded({"error": "request bodies are not accepted"}))
        elif self.path not in ROUTES:
            self.reply(404, encoded({"error": "unknown lab route"}))
        else:
            return True
        return False

    def method_not_allowed(self):
        self.reply(405, encoded({"error": "only GET is supported"}))

    do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = method_not_allowed


class FixtureHandler(LabHandler):
    def do_GET(self):
        if not self.check_request():
            return
        if self.path == "/health":
            self.reply(200, encoded({"health": "ok"}))
            return
        self.server.status_reads += 1
        busy = self.server.mode == "unavailable" or (
            self.server.mode == "transient" and self.server.status_reads == 1)
        self.reply(503 if busy else 200, encoded({"state": "busy" if busy else "ready"}))


def request_upstream(port, path, timeout):
    """Return (status, body, retryable) without following redirects."""
    conn = http.client.HTTPConnection(HOST, port, timeout=timeout)
    try:
        conn.request("GET", path, headers={
            "Accept": "application/json", "Connection": "close", "Host": f"{HOST}:{port}"
        })
        response = conn.getresponse()
        if response.status not in (200,) and not 400 <= response.status <= 599:
            return 502, encoded({"error": "unexpected upstream status"}), False
        if response.headers.get_content_type() != "application/json":
            return 502, encoded({"error": "expected upstream JSON"}), False
        if response.length is not None and response.length > MAX_BODY:
            return 502, encoded({"error": "upstream body too large"}), False
        body = response.read(MAX_BODY + 1)
        if len(body) > MAX_BODY:
            return 502, encoded({"error": "upstream body too large"}), False
        if response.length not in (0, None):
            return 502, encoded({"error": "truncated upstream body"}), True
        try:
            data = json.loads(body.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON object expected")
        except (ValueError, RecursionError):
            return 502, encoded({"error": "invalid upstream JSON object"}), False
        return response.status, body, response.status in RETRY_STATUSES
    except TimeoutError:
        return 504, encoded({"error": "upstream timed out"}), True
    except (OSError, http.client.HTTPException):
        return 502, encoded({"error": "upstream connection failed"}), True
    finally:
        conn.close()


class ProxyHandler(LabHandler):
    def do_GET(self):
        if not self.check_request():
            return
        # Only an idempotent GET is sent; client headers are never forwarded.
        for attempt in range(1, MAX_ATTEMPTS + 1):
            status, body, retryable = request_upstream(
                self.server.upstream_port, self.path, self.server.upstream_timeout)
            if not retryable:
                break
        self.reply(status, body, attempts=attempt)


def port_number(raw):
    try:
        port = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("port must be an integer") from None
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be in the range 0–65535")
    return port


def timeout_seconds(raw):
    try:
        value = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("timeout must be a number") from None
    if not math.isfinite(value) or not 0.05 <= value <= 2:
        raise argparse.ArgumentTypeError("timeout must be between 0.05 and 2 seconds")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="role", required=True)
    fixture = modes.add_parser("fixture", help="run the synthetic upstream service")
    fixture.add_argument("--port", type=port_number, default=8081)
    fixture.add_argument("--mode", choices=("healthy", "transient", "unavailable"),
                         default="healthy")
    proxy = modes.add_parser("proxy", help="run the loopback reverse proxy")
    proxy.add_argument("--port", type=port_number, default=8080)
    proxy.add_argument("--upstream-port", type=port_number, default=8081)
    proxy.add_argument("--timeout", type=timeout_seconds, default=0.35)
    args = parser.parse_args()
    if args.role == "proxy" and args.upstream_port == 0:
        parser.error("--upstream-port cannot be zero")
    handler = FixtureHandler if args.role == "fixture" else ProxyHandler
    try:
        with HTTPServer((HOST, args.port), handler) as server:
            if args.role == "fixture":
                server.mode, server.status_reads = args.mode, 0
            else:
                if server.server_port == args.upstream_port:
                    parser.error("proxy and upstream ports must be different")
                server.upstream_port = args.upstream_port
                server.upstream_timeout = args.timeout
            print(f"{args.role} listening at http://{HOST}:{server.server_port}", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except OSError as exc:
        parser.exit(1, f"cannot run local lab: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
