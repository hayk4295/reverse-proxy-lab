# Reverse Proxy Lab

Run two small local processes and watch a reverse proxy handle a healthy, temporarily busy or persistently busy upstream. No dependencies, deployment, external requests, or sample downloads. Use Python 3.10+.

## Try it

In one terminal, start the synthetic service:

```sh
python reverse_proxy.py fixture --port 8081 --mode transient
```

In another terminal, start the proxy, explicitly pointing it at that fixed loopback port:

```sh
python reverse_proxy.py proxy --port 8080 --upstream-port 8081
```

Check it from a third terminal (`curl.exe` on Windows if `curl` resolves to a PowerShell alias):

```sh
curl -i http://127.0.0.1:8080/health
curl -i http://127.0.0.1:8080/status
curl -i http://127.0.0.1:8080/status
```

| Request | What you should observe |
| --- | --- |
| `GET /health` | HTTP 200, `{"health":"ok"}`, one upstream attempt |
| First `GET /status` | Fixture returns 503 once; proxy retries and returns HTTP 200 with `X-Upstream-Attempts: 2` |
| Second `GET /status` | HTTP 200, one attempt |

Stop both processes with Ctrl+C when done. If a port is occupied, choose different loopback ports and update both commands consistently.

## Exercise: healthy process, unready service

Stop just the fixture and restart it on the same port using `--mode unavailable`. Compare `/health` with `/status`: the process still answers health checks, but status ends at 503 after two attempts. Stop the fixture entirely and repeat. The proxy should return 502 after two connection failures. A slow loopback upstream raises 504 instead. Ask yourself which signals to record: the final status alone hides a first-attempt 503 when the retry succeeds.

## Guardrails

Both listeners bind only to `127.0.0.1`; the upstream host and permitted routes are fixed. Use the literal loopback address, not an arbitrary hostname. The lab accepts only GET for two exact paths, sends no client headers downstream, never follows redirects, and only relays up to 4 KiB of a UTF-8 JSON object. A returned 404 is not retried. Connection faults, timeouts and valid JSON 503/504 responses get one immediate retry; the timeout is a socket timeout per attempt, not a wall-clock deadline. There is no TLS, authentication, concurrent serving, streaming, load balancing or production hardening. Use only with the synthetic service on your machine.

Tests spawn the real CLI on temporary loopback ports and cover retry recovery, persistent failure, unreachable/slow upstreams, bad response sizes and formats, and rejected external targets:

```sh
python -B -m unittest -v
```
