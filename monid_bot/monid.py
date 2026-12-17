"""Minimal Monid REST client (stdlib only).

API reference: https://monid.ai/docs/api/overview
Flow: POST /v1/discover -> POST /v1/inspect -> POST /v1/run (-> GET /v1/runs/:id for async runs).
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from . import __version__

TERMINAL_STATUSES = {"COMPLETED", "FAILED", "BLOCKED", "STOPPED", "TIMED_OUT"}
MAX_DISCOVER = 40  # the most endpoints one discover call returns


class MonidError(Exception):
    def __init__(self, status: int, message: str, body: Any = None, request_id: str | None = None):
        self.status = status
        self.message = message
        self.body = body
        self.request_id = request_id
        error_code = body.get("errorCode") if isinstance(body, dict) else None
        self.error_code = error_code
        label = f"{status} {error_code}" if error_code else str(status)
        super().__init__(f"Monid API error {label}: {message}")

    def to_dict(self) -> dict:
        out = {"error": self.message, "httpStatus": self.status}
        if self.error_code:
            out["errorCode"] = self.error_code
        if self.request_id:
            out["requestId"] = self.request_id
        return out


class MonidClient:
    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.monid.ai",
        timeout: float = 60.0,
        run_timeout: float = 180.0,
        max_retries: int = 2,
    ):
        if not api_key:
            raise ValueError("MONID_API_KEY is not set. Create one at https://app.monid.ai/access/api-keys")
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.run_timeout = run_timeout
        self.max_retries = max_retries
        self.poll_interval = 2.0  # first wait between polls of an async run; grows to 10s
        self.sleep = time.sleep   # how retries and run polling wait (tests replace it)

    # -- transport -----------------------------------------------------------------

    def _request(self, method: str, path: str, body: dict | None = None, retry: bool = True,
                 headers: dict | None = None, timeout: float | None = None) -> tuple[int, Any, dict]:
        """One API call, retried on rate limits, server errors and network errors when `retry`."""
        url = self.base_url + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, method=method, headers=self._headers(data, headers))
        attempts = self.max_retries + 1 if retry else 1
        last_error: Exception | None = None
        for attempt in range(attempts):
            final = attempt == attempts - 1
            try:
                status, payload, resp_headers = _send(request, timeout or self.timeout)
            except _NETWORK_ERRORS as e:
                last_error, delay = e, _backoff(attempt)
            else:
                if final or not _retryable(status, payload):
                    return status, payload, resp_headers
                delay = _retry_after(resp_headers, attempt)
            if not final:
                self.sleep(delay)
        raise MonidError(0, f"Could not reach {url}: {last_error}")

    def _headers(self, data: bytes | None, extra: dict | None) -> dict:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": f"monid-bot/{__version__}",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        return {**headers, **(extra or {})}

    def _call(self, method: str, path: str, body: dict | None = None, **kw) -> Any:
        status, payload, headers = self._request(method, path, body, **kw)
        if status >= 400:
            raise _error(status, payload, headers)
        return payload

    # -- API -----------------------------------------------------------------------

    def whoami(self) -> dict:
        return self._call("GET", "/v1/auth/whoami")

    def balance(self) -> dict:
        return self._call("GET", "/v1/wallet/balance")

    def discover(self, query: str, limit: int = 8, min_score: float | None = None) -> dict:
        body: dict[str, Any] = {"query": query, "limit": max(1, min(int(limit), MAX_DISCOVER))}
        if min_score is not None:
            body["minScore"] = min_score
        return self._call("POST", "/v1/discover", body)

    def inspect(self, provider: str, endpoint: str) -> dict:
        return self._call("POST", "/v1/inspect", {"provider": provider, "endpoint": endpoint})

    def run(
        self,
        provider: str,
        endpoint: str,
        input: dict | None = None,
        max_cost: float | None = None,
        idempotency_key: str | None = None,
        tag: str | None = None,
    ) -> dict:
        """Start a run. Returns the run object.

        Sync providers return the finished run, with an HTTP status that mirrors the
        provider's (a 404 run is a normal "no data" result, not an error). Async
        providers return 202 with status READY; use wait_for_run() to follow it.
        """
        body: dict[str, Any] = {"provider": provider, "endpoint": endpoint, "input": input or {}}
        if max_cost is not None:
            body["maxCost"] = round(max(0.0, max_cost), 6)
        if tag:
            body["tag"] = tag
        headers = {"idempotency-key": idempotency_key} if idempotency_key else None
        # Retrying a run is only safe with an idempotency key (same key -> same run, no new charge).
        status, payload, resp_headers = self._request(
            "POST", "/v1/run", body, headers=headers, timeout=self.run_timeout,
            retry=idempotency_key is not None,
        )
        if _is_run(payload):
            payload.setdefault("_httpStatus", status)
            return payload
        raise _error(status, payload, resp_headers)

    def get_run(self, run_id: str) -> dict:
        return self._call("GET", f"/v1/runs/{run_id}")

    def stop_run(self, run_id: str) -> dict:
        return self._call("POST", f"/v1/runs/{run_id}/stop")

    def wait_for_run(
        self,
        run_id: str,
        timeout: float = 300.0,
        on_poll: Callable[[dict, float], None] | None = None,
        initial_interval: float | None = None,
        max_interval: float = 10.0,
    ) -> dict:
        """Poll GET /v1/runs/:id until the run finishes, or until `timeout` seconds have been spent waiting.

        Waits grow 1.5x from `initial_interval` (default self.poll_interval) up to `max_interval`.
        on_poll(run, seconds_waited) is called for every unfinished poll.
        """
        interval = initial_interval if initial_interval is not None else self.poll_interval
        waited = 0.0
        while True:
            run = self.get_run(run_id)
            if run.get("status") in TERMINAL_STATUSES:
                return run
            if on_poll:
                on_poll(run, waited)
            if waited >= timeout:
                return run
            delay = min(interval, timeout - waited)
            self.sleep(delay)
            waited += delay
            interval = min(interval * 1.5, max_interval)


# -- helpers -----------------------------------------------------------------------


def _parse(raw: bytes) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return {"message": raw.decode("utf-8", "replace")[:2000]}


_NETWORK_ERRORS = (urllib.error.URLError, TimeoutError, ConnectionError)


def _send(request: urllib.request.Request, timeout: float) -> tuple[int, Any, dict]:
    """One HTTP exchange. Error statuses come back as values; only network failures raise."""
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return resp.status, _parse(resp.read()), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, _parse(e.read()), dict(e.headers or {})


def _retryable(status: int, payload: Any) -> bool:
    # A 500 carrying a run object is the provider's error mirrored back, not Monid failing.
    return status == 429 or (status in (500, 503) and not _is_run(payload))


def _backoff(attempt: int) -> float:
    return min(2 ** attempt, 8)


def _is_run(payload: Any) -> bool:
    return isinstance(payload, dict) and "runId" in payload and "status" in payload


def _error(status: int, payload: Any, headers: dict) -> MonidError:
    message = payload.get("message") if isinstance(payload, dict) else None
    request_id = next((v for k, v in headers.items() if k.lower() == "x-request-id"), None)
    return MonidError(status, message or f"HTTP {status}", payload, request_id)


def _retry_after(headers: dict, attempt: int) -> float:
    for k, v in headers.items():
        if k.lower() == "retry-after":
            try:
                return min(float(v), 30.0)
            except ValueError:
                break
    return _backoff(attempt)


def money(amount: Any) -> float | None:
    """Turn a Monid money object into USD. Handles {"value", "currency"} and micro-dollar units."""
    if isinstance(amount, (int, float)):
        return float(amount)
    if not isinstance(amount, dict) or not isinstance(amount.get("value"), (int, float)):
        return None
    value = float(amount["value"])
    unit = str(amount.get("unit", "")).upper()
    if unit == "MICRO_DOLLAR":
        return value / 1_000_000
    if unit in ("CENT", "CENTS"):
        return value / 100
    return value


def run_cost_usd(run: dict) -> float:
    """Best estimate of what a run cost, erring on the high side for budget tracking."""
    cost = money(run.get("cost"))
    if cost is not None:
        return cost
    billing = run.get("billing")
    if isinstance(billing, dict):
        values = [money(billing.get(k)) for k in ("actualCost", "reportedCost")]
        values = [v for v in values if v is not None]
        if values:
            return max(values)
    # Not settled yet: estimate from the price so the session budget stays conservative.
    status = run.get("status")
    http_status = (run.get("providerResponse") or {}).get("httpStatus", 200)
    if status in ("STOPPED", "BLOCKED", "FAILED") or http_status >= 400:
        return 0.0  # Monid does not charge for these.
    return estimate_price(run.get("price"), run.get("billedUnits"))


def estimate_price(price: Any, units: Any = None) -> float:
    if not isinstance(price, dict):
        return 0.0
    amount = money(price.get("amount")) or 0.0
    flat = money(price.get("flatFee")) or 0.0
    n = units if isinstance(units, (int, float)) and units > 0 else 1
    if price.get("type") == "PER_RESULT":
        return flat + amount * n
    return amount


def describe_price(price: Any) -> str:
    if not isinstance(price, dict):
        return "unknown price"
    raw_amount = price.get("amount")
    amount = money(raw_amount)
    currency = raw_amount.get("currency", "USD") if isinstance(raw_amount, dict) else "USD"
    kind = str(price.get("type", "")).replace("_", " ").lower()
    flat = money(price.get("flatFee"))
    text = f"{amount:g} {currency} {kind}".strip() if amount is not None else kind or "unknown price"
    if flat:
        text = f"{flat:g} {currency} + " + text
    return text
