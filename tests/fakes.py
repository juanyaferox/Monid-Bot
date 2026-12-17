"""Local fake servers for Monid, an OpenAI-compatible API and the Anthropic API."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

GOOD_KEY = "monid_test_key"


class _Server:
    def __init__(self, handler_fn: Callable[["_Handler"], None]):
        outer = self

        class Handler(_Handler):
            def handle_any(self):
                handler_fn(self)

        self.requests: list[dict] = []
        Handler.server_ref = outer
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)

    @property
    def url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


class _Handler(BaseHTTPRequestHandler):
    server_ref: Any = None

    def log_message(self, *args):  # keep test output clean
        pass

    def _read(self) -> Any:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        body = json.loads(raw) if raw else None
        self.server_ref.requests.append({"method": self.command, "path": self.path,
                                         "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
        self.body = body
        return body

    def send_json(self, status: int, payload: Any, headers: dict | None = None):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._read()
        self.handle_any()

    def do_POST(self):
        self._read()
        self.handle_any()

    def handle_any(self):  # overridden
        raise NotImplementedError


# -- Monid ------------------------------------------------------------------------------

PRICE = {"type": "PER_CALL", "amount": {"value": 0.003, "currency": "USD"}}


class FakeMonid(_Server):
    def __init__(self):
        self.async_polls: dict[str, int] = {}
        self.run_counter = 0
        self.failures: dict[str, list[tuple[int, dict]]] = {}  # path -> (status, headers) to answer first
        self.stuck: set[str] = set()  # async runs that never finish
        self.delays: dict[str, float] = {}  # path -> seconds to wait before answering
        super().__init__(self._handle)

    def runs(self) -> list[dict]:
        return [r for r in self.requests if r["path"] == "/v1/run"]

    def _handle(self, h: _Handler):
        if h.headers.get("Authorization") != f"Bearer {GOOD_KEY}":
            return h.send_json(401, {"code": 401, "message": "Invalid API key"})
        path, body = h.path, h.body or {}
        time.sleep(self.delays.get(path, 0))
        if self.failures.get(path):
            status, headers = self.failures[path].pop(0)
            return h.send_json(status, {"code": status, "message": "try again"}, headers)
        if path == "/v1/auth/whoami":
            return h.send_json(200, {"type": "API_KEY", "workspaceId": "org_test"})
        if path == "/v1/wallet/balance":
            return h.send_json(200, {"balance": {"value": 4.2, "currency": "USD"}, "held": {"value": 0, "currency": "USD"}})
        if path == "/v1/discover" and "long descriptions" in body.get("query", ""):
            return h.send_json(200, {"query": body.get("query"), "count": 2, "results": [
                {"provider": "a", "endpoint": "/linkedin/300", "description": "d" * 300, "price": PRICE, "tags": []},
                {"provider": "b", "endpoint": "/linkedin/301", "description": "e" * 301, "price": PRICE, "tags": []}]})
        if path == "/v1/discover":  # the best match is not a LinkedIn endpoint; honors limit like Monid
            results = [
                {"provider": "google", "endpoint": "/maps/reviews", "description": "Google Maps reviews",
                 "score": 0.95, "tags": ["verified"], "price": PRICE},
                {"provider": "pdl", "endpoint": "/linkedin/company/enrich", "description": "Company firmographics",
                 "score": 0.91, "tags": ["verified", "no-markup"], "price": PRICE},
                {"provider": "apify", "endpoint": "/linkedin/async", "description": "Scraper (async)",
                 "score": 0.7, "tags": [], "price": {"type": "PER_RESULT", "amount": {"value": 0.001, "currency": "USD"},
                                                     "flatFee": {"value": 0.002, "currency": "USD"}}},
            ][:body.get("limit", 8)]
            return h.send_json(200, {"query": body.get("query"), "count": len(results), "results": results})
        if path == "/v1/inspect":
            ep = body.get("endpoint")
            schemas = {
                "/linkedin/company/enrich": {"queryParams": {"type": "object", "properties": {"website": {"type": "string"}}}},
                "/linkedin/huge-schema": {"body": {"x": "a" * 20000}},
                "/linkedin/exact-schema": {"x": "a" * 9991},  # exactly 10000 characters of JSON
            }
            schema = schemas.get(ep, {"body": {"type": "object", "properties": {"maxItems": {"type": "number"}}},
                                      "bodyType": "json"})
            price = {**PRICE, "notes": ["min 10 results"]} if ep == "/linkedin/noted" else PRICE
            return h.send_json(200, {"id": "insp1", "provider": body.get("provider"), "endpoint": ep, "method": "GET",
                                     "description": "desc", "input": schema, "price": price, "notes": ["be nice"],
                                     "tags": ["verified"], "hints": {"x": "curl ..."}})
        if path == "/v1/run":
            self.run_counter += 1
            run_id = f"RUN{self.run_counter}"
            ep = body.get("endpoint")
            base = {"runId": run_id, "provider": body.get("provider"), "endpoint": ep, "price": PRICE,
                    "createdAt": "2026-12-17T00:00:00Z"}
            if ep == "/linkedin/company/enrich":
                return h.send_json(200, {**base, "status": "COMPLETED",
                                         "output": {"name": "Stripe", "employees": 8000, "echo": body.get("input")},
                                         "providerResponse": {"httpStatus": 200},
                                         "billing": {"actualCost": {"value": 3000, "unit": "MICRO_DOLLAR", "currency": "USD"},
                                                     "reportedCost": {"value": 3000, "unit": "MICRO_DOLLAR", "currency": "USD"}},
                                         "billedUnits": 1})
            if ep == "/linkedin/missing":
                return h.send_json(404, {**base, "status": "COMPLETED", "output": None,
                                         "providerResponse": {"httpStatus": 404, "error": {"message": "No match"}},
                                         "billing": {"actualCost": {"value": 0, "unit": "MICRO_DOLLAR", "currency": "USD"}},
                                         "billedUnits": 0})
            if ep == "/linkedin/expensive":
                return h.send_json(400, {"code": 400, "errorCode": "MAX_COST_EXCEEDED",
                                         "message": "Estimated cost 0.5 exceeds maxCost 0.1"})
            if ep == "/linkedin/big":
                items = [{"i": i, "text": "x" * 200} for i in range(200)]
                return h.send_json(200, {**base, "status": "COMPLETED", "output": items,
                                         "providerResponse": {"httpStatus": 200},
                                         "cost": {"value": 0.05, "currency": "USD"}, "billedUnits": 200})
            if ep == "/linkedin/blocked":
                return h.send_json(200, {**base, "status": "BLOCKED", "reason": "Workspace budget reached",
                                         "controls": [{"type": "budget"}]})
            if ep == "/linkedin/wrapped":
                items = [{"i": i, "text": "y" * 200} for i in range(100)]
                return h.send_json(200, {**base, "status": "COMPLETED", "output": {"total": 100, "items": items},
                                         "providerResponse": {"httpStatus": 200}, "cost": {"value": 0.01}})
            if ep == "/linkedin/conflict":
                return h.send_json(409, {"code": 409, "message": "Run conflict", "status": "CONFLICT"})
            simple = {"/linkedin/unicode": {"name": "Café 東京"}, "/linkedin/exact-3000": "x" * 2998,
                      "/linkedin/exact-fit": ["a" * 26 for _ in range(101)],  # 100 items are exactly 3000 characters
                      "/linkedin/wrapped-small": {"total": 1000, "items": [{"i": i} for i in range(1000)]},
                      "/linkedin/cjk": [{"t": "中" * 100} for _ in range(20)]}
            if ep in simple:
                return h.send_json(200, {**base, "status": "COMPLETED", "output": simple[ep],
                                         "providerResponse": {"httpStatus": 200}, "cost": {"value": 0.001}})
            if ep == "/linkedin/provider-400":
                return h.send_json(400, {**base, "status": "COMPLETED", "output": None,
                                         "providerResponse": {"httpStatus": 400, "error": {"message": "bad input"}}})
            if ep == "/linkedin/many-small":
                return h.send_json(200, {**base, "status": "COMPLETED", "output": [{"i": i} for i in range(1000)],
                                         "providerResponse": {"httpStatus": 200}, "cost": {"value": 0.01}})
            if ep == "/linkedin/one-huge":
                return h.send_json(200, {**base, "status": "COMPLETED", "output": [{"blob": "z" * 50000}],
                                         "providerResponse": {"httpStatus": 200}, "cost": {"value": 0.01}})
            if ep == "/linkedin/provider-error":
                return h.send_json(500, {**base, "status": "COMPLETED", "output": None,
                                         "providerResponse": {"httpStatus": 500, "error": {"message": "upstream down"}}})
            if ep == "/linkedin/stuck":
                self.stuck.add(run_id)
            if ep in ("/linkedin/async", "/linkedin/stuck"):
                self.async_polls[run_id] = 0
                return h.send_json(202, {**base, "status": "READY"})
            return h.send_json(404, {"code": 404, "message": f"Unknown endpoint {ep}"})
        if path.startswith("/v1/runs/"):
            run_id = path.rsplit("/", 1)[-1]
            if run_id not in self.async_polls:
                return h.send_json(404, {"code": 404, "message": "Run not found"})
            self.async_polls[run_id] += 1
            base = {"runId": run_id, "provider": "apify", "endpoint": "/linkedin/async", "price": PRICE}
            if self.async_polls[run_id] < 2 or run_id in self.stuck:
                return h.send_json(200, {**base, "status": "RUNNING", "stoppable": True})
            return h.send_json(200, {**base, "status": "COMPLETED", "output": [{"title": "post 1"}, {"title": "post 2"}],
                                     "providerResponse": {"httpStatus": 200},
                                     "cost": {"value": 0.004, "currency": "USD"}, "billedUnits": 2})
        return h.send_json(404, {"code": 404, "message": "Not found"})
