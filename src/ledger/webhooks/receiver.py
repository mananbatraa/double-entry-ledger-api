"""Reference webhook receiver, for local demos and the compose smoke test.

It shows what a consumer must do: verify the signature over the *raw* body, reject stale
timestamps, and dedupe on ``Ledger-Event-Id`` because delivery is at-least-once. It keeps
what it received in memory and serves it at ``GET /received``.

``POST /secret`` (body: the secret) sets the signing secret at runtime, which is only
acceptable because this is a demo; a real receiver reads its secret from configuration.

Run: ``python -m ledger.webhooks.receiver --port 9000``.
"""

from __future__ import annotations

import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from ledger.webhooks.signing import SIGNATURE_HEADER, SignatureError, verify


class State:
    def __init__(self, secret: str | None = None, fail_first: int = 0) -> None:
        self.secret = secret
        self.fail_first = fail_first  # answer 503 to the first N requests (retry demo)
        self.lock = threading.Lock()
        self.seen: dict[str, dict[str, Any]] = {}
        self.requests = 0
        self.rejected = 0
        self.duplicates = 0


class Server(ThreadingHTTPServer):
    # The stdlib default listen backlog is 5; a worker sending a batch of 50 at once
    # would overflow it and stall on TCP SYN retransmits (~1 s each).
    request_queue_size = 128
    daemon_threads = True


def make_handler(state: State) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _body(self) -> bytes:
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        def do_GET(self) -> None:
            if self.path != "/received":
                return self._reply(404, {"error": "not found"})
            with state.lock:
                return self._reply(
                    200,
                    {
                        "requests": state.requests,
                        "rejected": state.rejected,
                        "duplicates": state.duplicates,
                        "events": list(state.seen.values()),
                    },
                )

        def do_POST(self) -> None:
            body = self._body()
            if self.path == "/secret":
                state.secret = body.decode().strip()
                return self._reply(204, {})
            with state.lock:
                state.requests += 1
                if state.fail_first > 0:
                    state.fail_first -= 1
                    return self._reply(503, {"error": "warming up"})
                if state.secret is None:
                    state.rejected += 1
                    return self._reply(500, {"error": "no secret configured"})
                try:
                    verify(state.secret, self.headers.get(SIGNATURE_HEADER), body)
                except SignatureError as exc:
                    state.rejected += 1
                    return self._reply(401, {"error": str(exc)})
                event = json.loads(body)
                if event["id"] in state.seen:
                    state.duplicates += 1  # already processed: acknowledge, do nothing
                else:
                    state.seen[event["id"]] = {
                        "id": event["id"],
                        "type": event["type"],
                        "seq": event["seq"],
                        "data_id": event["data"].get("id"),
                        "attempt": int(self.headers.get("Ledger-Delivery-Attempt", "0")),
                    }
                return self._reply(200, {"ok": True})

        def log_message(self, format: str, *args: Any) -> None:
            pass

    return Handler


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--host", default="0.0.0.0")  # noqa: S104 - container default
    p.add_argument("--port", type=int, default=9000)
    p.add_argument("--secret", default=None)
    p.add_argument("--fail-first", type=int, default=0)
    a = p.parse_args(argv)
    server = Server((a.host, a.port), make_handler(State(a.secret, a.fail_first)))
    print(f"webhook receiver listening on {a.host}:{a.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
