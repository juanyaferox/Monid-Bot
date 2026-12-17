"""The Monid tools, with spending guards.

The specs are plain JSON Schema ({name, description, parameters}); the MCP server
serves them to Claude Code and Antigravity. Every finished run is appended to a
ledger file, so spending is tracked across processes (each question the bot asks
starts a fresh MCP server) and you get a cost log.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .config import Settings
from .monid import MAX_DISCOVER, TERMINAL_STATUSES, MonidClient, MonidError, describe_price, run_cost_usd

INPUT_PARTS = ("body", "queryParams", "pathParams")

_INPUT_DESCRIPTION = (
    "Endpoint input, split by where each parameter goes, following the schema from "
    "monid_inspect: {\"body\": {...}, \"queryParams\": {...}, \"pathParams\": {...}}. "
    "Include only the parts the endpoint uses."
)

READ_ONLY = {"monid_discover", "monid_inspect", "monid_get_run", "monid_balance"}


def _names_linkedin(text: str) -> bool:
    return "linkedin" in text.lower()


def is_linkedin(provider: str, endpoint: str) -> bool:
    """The bot works with LinkedIn only: an endpoint counts when its provider or its path names LinkedIn."""
    return _names_linkedin(provider) or _names_linkedin(endpoint)


def _linkedin_query(query: str) -> str:
    """Monid searches its whole catalog, so a search that doesn't name LinkedIn gets it added."""
    return query if _names_linkedin(query) else f"linkedin {query}"


class OffLimits(Exception):
    """A tool call that names an endpoint outside LinkedIn."""


def _linkedin_endpoint(args: dict) -> tuple[str, str]:
    provider, endpoint = str(args["provider"]), str(args["endpoint"])
    if not is_linkedin(provider, endpoint):
        raise OffLimits(f"This bot only works with LinkedIn, and {provider} {endpoint} is not a LinkedIn endpoint. "
                        "Use a LinkedIn endpoint from monid_discover, or tell the user this bot only covers LinkedIn.")
    return provider, endpoint


def tool_specs(simple_schemas: bool = False) -> list[dict]:
    """simple_schemas=True passes `input` as a JSON string, for clients that reject free-form objects."""
    if simple_schemas:
        input_schema: dict = {"type": "string", "description": _INPUT_DESCRIPTION + " Pass it as a JSON-encoded string."}
    else:
        free_form = {"type": "object", "additionalProperties": True}
        input_schema = {
            "type": "object",
            "description": _INPUT_DESCRIPTION,
            "properties": {
                "body": {**free_form, "description": "Request body fields (input.body schema)."},
                "queryParams": {**free_form, "description": "URL query parameters (input.queryParams schema)."},
                "pathParams": {**free_form, "description": "URL path parameters (input.pathParams schema)."},
            },
        }
    return [
        {
            "name": "monid_discover",
            "description": (
                "Search Monid's catalog of paid data and AI endpoints in natural language "
                "(e.g. 'amazon product prices', 'linkedin company profile', 'google maps reviews'). "
                "Returns matching endpoints with provider, endpoint path, description, price and tags. Free."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "A few words describing the data or action needed."},
                    "limit": {"type": "integer", "description": "Max results, 1-40 (default 8)."},
                },
                "required": ["query"],
            },
        },
        {
            "name": "monid_inspect",
            "description": (
                "Get one endpoint's input schema (body / queryParams / pathParams), exact price and "
                "operator notes. Call before monid_run so the input matches. Free."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "provider": {"type": "string", "description": "Provider slug from monid_discover, e.g. 'apify'."},
                    "endpoint": {"type": "string", "description": "Endpoint path from monid_discover, e.g. '/apidojo/tweet-scraper'."},
                },
                "required": ["provider", "endpoint"],
            },
        },
        {
            "name": "monid_run",
            "description": (
                "Run an endpoint and return its structured result. COSTS MONEY from the user's Monid wallet: "
                "keep result counts small unless asked otherwise, and don't rerun a call you already have results for. "
                "Waits for async runs to finish."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "provider": {"type": "string", "description": "Provider slug."},
                    "endpoint": {"type": "string", "description": "Endpoint path."},
                    "input": input_schema,
                    "max_cost_usd": {
                        "type": "number",
                        "description": "Optional lower spending cap for this run in USD (the bot's own cap still applies).",
                    },
                },
                "required": ["provider", "endpoint"],
            },
        },
        {
            "name": "monid_get_run",
            "description": "Get the status and result of an earlier run by its runId (for runs that were still running).",
            "parameters": {
                "type": "object",
                "properties": {"run_id": {"type": "string", "description": "The runId returned by monid_run."}},
                "required": ["run_id"],
            },
        },
        {
            "name": "monid_balance",
            "description": "Get the Monid wallet balance, funds held for in-flight runs, and this session's spending. Free.",
            "parameters": {"type": "object", "properties": {}},
        },
    ]


def entry_cost(entry: dict) -> float:
    """What a ledger entry cost in USD; an entry without a cost counts as nothing."""
    return float(entry.get("costUsd") or 0)


class Ledger:
    """Append-only JSONL log of finished runs: what each one cost, per bot session."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def entries(self) -> list[dict]:
        if not self.path.is_file():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    def spent(self, session: str) -> float:
        return sum(entry_cost(e) for e in self.entries() if e.get("session") == session)

    def find(self, run_id: str) -> dict | None:
        return next((e for e in self.entries() if e.get("runId") == run_id), None)

    def record(self, entry: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")


EventFn = Callable[[str, dict], None]


@dataclass
class MonidToolbox:
    client: MonidClient
    settings: Settings
    session_id: str = "session"
    call_prefix: str = ""          # makes idempotency keys unique per process
    on_event: EventFn | None = None
    ledger: Ledger | None = None
    _inspected: dict[tuple[str, str], dict] = field(default_factory=dict)

    def __post_init__(self):
        if self.ledger is None:
            self.ledger = Ledger(Path(self.settings.output_dir) / "ledger.jsonl")

    @property
    def spent(self) -> float:
        return self.ledger.spent(self.session_id)

    @property
    def remaining_budget(self) -> float:
        return max(0.0, self.settings.session_budget - self.spent)

    def execute(self, name: str, args: dict, call_id: str = "") -> tuple[str, bool]:
        """Run one tool call. Returns (result_text, is_error)."""
        handler = {
            "monid_discover": self._discover,
            "monid_inspect": self._inspect,
            "monid_run": self._run,
            "monid_get_run": self._get_run,
            "monid_balance": self._balance,
        }.get(name)
        if handler is None:
            return _json({"error": f"Unknown tool '{name}'."}), True
        try:
            result = handler(args or {}, call_id)
            return _json(result), bool(isinstance(result, dict) and result.get("error"))
        except MonidError as e:
            return _json(e.to_dict()), True
        except OffLimits as e:
            return _json({"error": str(e)}), True
        except (KeyError, TypeError, ValueError) as e:
            return _json({"error": f"Bad arguments for {name}: {e}"}), True

    # -- tools ---------------------------------------------------------------------

    def _discover(self, args: dict, _call_id: str) -> dict:
        """LinkedIn endpoints only. Monid ranks others among them, so ask for as many as it gives, then keep `limit`."""
        query = _linkedin_query(str(args["query"]).strip())
        found = self.client.discover(query, limit=MAX_DISCOVER).get("results", [])
        linkedin = [r for r in found if is_linkedin(str(r.get("provider")), str(r.get("endpoint")))]
        results = [_discover_entry(r) for r in linkedin[:int(args.get("limit") or 8)]]
        return {"query": query, "count": len(results), "results": results}

    def _inspect(self, args: dict, _call_id: str) -> dict:
        info = self._inspect_cached(*_linkedin_endpoint(args))
        out = {k: info.get(k) for k in ("provider", "endpoint", "method", "description", "docUrl", "tags") if info.get(k)}
        if info.get("summary"):
            out["summary"] = clip(info["summary"], 1500)
        out["price"] = describe_price(info.get("price"))
        if isinstance(info.get("price"), dict) and info["price"].get("notes"):
            out["priceNotes"] = info["price"]["notes"]
        if info.get("notes"):
            out["notes"] = info["notes"]
        schema = info.get("input") or {}
        schema_text = _json(schema)
        out["input"] = schema if len(schema_text) <= 10000 else schema_text[:10000] + "... [schema truncated]"
        parts = [p for p in INPUT_PARTS if p in schema]
        out["howToCall"] = "Call monid_run with input={" + ", ".join(f'"{p}": {{...}}' for p in parts) + "}"
        return out

    def _run(self, args: dict, call_id: str) -> dict:
        provider, endpoint = _linkedin_endpoint(args)
        run_input = self._normalize_input(provider, endpoint, args.get("input"))

        remaining = self.remaining_budget
        if remaining <= 0:
            return {"error": f"The session budget of ${self.settings.session_budget:.2f} is used up. "
                             "Tell the user; they can raise MONID_SESSION_BUDGET or start a new session."}
        cap = self.settings.max_cost_per_run
        if isinstance(args.get("max_cost_usd"), (int, float)) and args["max_cost_usd"] >= 0:
            cap = min(cap, float(args["max_cost_usd"]))
        max_cost = round(min(cap, remaining), 6)

        self._emit("run_start", {"provider": provider, "endpoint": endpoint, "max_cost": max_cost})
        key = _idempotency_key(self.session_id, f"{self.call_prefix}{call_id}") if call_id else None
        run = self.client.run(provider, endpoint, run_input, max_cost=max_cost, idempotency_key=key)
        if run.get("status") not in TERMINAL_STATUSES:
            run = self.client.wait_for_run(
                run["runId"], timeout=self.settings.run_timeout,
                on_poll=lambda r, t: self._emit("run_poll", {"runId": r.get("runId"), "status": r.get("status"), "elapsed": t}),
            )
        return self._finish(run)

    def _get_run(self, args: dict, _call_id: str) -> dict:
        run = self.client.get_run(str(args["run_id"]))
        known = self.ledger.find(run.get("runId", ""))
        if known:  # already counted; just show the result again
            return self._summarize(run, entry_cost(known), self._save(run))
        return self._finish(run)

    def _balance(self, _args: dict, _call_id: str) -> dict:
        data = self.client.balance()
        data["sessionSpentUsd"] = round(self.spent, 6)
        data["sessionBudgetRemainingUsd"] = round(self.remaining_budget, 6)
        data["maxCostPerRunUsd"] = self.settings.max_cost_per_run
        return data

    # -- internals -----------------------------------------------------------------

    def _inspect_cached(self, provider: str, endpoint: str) -> dict:
        key = (provider, endpoint)
        if key not in self._inspected:
            self._inspected[key] = self.client.inspect(provider, endpoint)
        return self._inspected[key]

    def _normalize_input(self, provider: str, endpoint: str, raw: Any) -> dict:
        """Run input as {body, queryParams, pathParams}; flat parameters go where the schema says."""
        given = _parse_input(raw)
        parts = {k: v for k, v in given.items() if k in INPUT_PARTS and v not in (None, {}, "")}
        flat = {k: v for k, v in given.items() if k not in INPUT_PARTS}
        if flat:
            target = _flat_target((self._inspected.get((provider, endpoint)) or {}).get("input") or {})
            parts[target] = {**(parts.get(target) or {}), **flat}
        return parts

    def _finish(self, run: dict) -> dict:
        status = run.get("status", "UNKNOWN")
        saved_to = self._save(run)
        if status in TERMINAL_STATUSES:
            cost = run_cost_usd(run)
            self.ledger.record({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "session": self.session_id, "runId": run.get("runId"),
                "provider": run.get("provider"), "endpoint": run.get("endpoint"), "status": status,
                "providerHttpStatus": (run.get("providerResponse") or {}).get("httpStatus"),
                "costUsd": round(cost, 6), "savedTo": saved_to,
            })
        else:
            cost = 0.0
        summary = self._summarize(run, cost, saved_to)
        self._emit("run_end", summary)
        return summary

    def _summarize(self, run: dict, cost: float, saved_to: str | None) -> dict:
        out = {**_run_header(run), "costUsd": round(cost, 6), "sessionSpentUsd": round(self.spent, 6)}
        if run.get("status") not in TERMINAL_STATUSES:
            return {**out, "note": "Run is still in progress. Call monid_get_run with this runId later."}
        return {**out, **_run_outcome(run, self.settings.max_result_chars, saved_to)}

    def _save(self, run: dict) -> str | None:
        run_id = run.get("runId")
        if not run_id or run.get("output") is None:
            return None
        try:
            directory = Path(self.settings.output_dir)
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"{re.sub(r'[^A-Za-z0-9_-]', '_', str(run_id))}.json"
            clean = {k: v for k, v in run.items() if not k.startswith("_")}
            path.write_text(json.dumps(clean, indent=2, ensure_ascii=False), encoding="utf-8")
            return str(path)
        except OSError:
            return None

    def _emit(self, kind: str, data: dict) -> None:
        if self.on_event:
            self.on_event(kind, data)


NO_DATA_NOTE = ("The provider returned no usable data (not charged). That doesn't mean the data "
                "doesn't exist: consider another endpoint that fits.")


def _discover_entry(r: dict) -> dict:
    """One discover result, compact: what the model needs to choose an endpoint."""
    return {
        "provider": r.get("provider"),
        "endpoint": r.get("endpoint"),
        "description": clip(r.get("description", ""), 300),
        "price": describe_price(r.get("price")),
        "tags": r.get("tags", []),
        "score": round(r["score"], 3) if isinstance(r.get("score"), (int, float)) else None,
    }


def _parse_input(raw: Any) -> dict:
    """Run input as given by the model: an object, a JSON string of one, or nothing."""
    if raw is None or raw == "":
        return {}
    value = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(value, dict):
        raise ValueError("input must be an object like {\"body\": {...}, \"queryParams\": {...}}")
    return value


def _flat_target(schema: dict) -> str:
    return "queryParams" if ("queryParams" in schema and "body" not in schema) else "body"


def _run_header(run: dict) -> dict:
    """Which run this is and how it ended, without the output."""
    provider_resp = run.get("providerResponse") or {}
    out = {"runId": run.get("runId"), "status": run.get("status", "UNKNOWN"), "provider": run.get("provider"),
           "endpoint": run.get("endpoint"), "providerHttpStatus": provider_resp.get("httpStatus"),
           "reason": run.get("reason"), "billedUnits": run.get("billedUnits")}
    if provider_resp.get("error"):
        out["providerError"] = clip(_json(provider_resp["error"]), 1500)
    return {k: v for k, v in out.items() if v not in (None, "")}


def _run_outcome(run: dict, limit: int, saved_to: str | None) -> dict:
    """A finished run's output, trimmed to `limit` characters, and where the full copy is."""
    out: dict[str, Any] = {}
    if run.get("status") == "COMPLETED" and (run.get("providerResponse") or {}).get("httpStatus", 200) >= 400:
        out["note"] = NO_DATA_NOTE
    out["output"], truncated, total = _render_output(run.get("output"), limit)
    if truncated:
        out["outputTruncated"] = True
    if total is not None:
        out["outputItemsTotal"] = total
    if saved_to:
        out["fullOutputSavedTo"] = saved_to
    return out


def _render_output(output: Any, limit: int) -> tuple[Any, bool, int | None]:
    """Fit run output into `limit` characters: (output, truncated, total items when items were dropped)."""
    text = _json(output)
    if len(text) <= limit:
        return output, False, None
    return _trim_items(output, text, limit) or (text[:limit] + " ...[truncated]", True, None)


def _trim_items(output: Any, text: str, limit: int) -> tuple[Any, bool, int] | None:
    """Keep whole items of a list output, or of the one list inside a dict output."""
    if isinstance(output, list):
        kept = _fit(output, limit)
        return (kept, True, len(output)) if kept else None
    key = _sole_list_key(output)
    if key is None:
        return None
    kept = _fit(output[key], limit - (len(text) - len(_json(output[key]))))
    return ({**output, key: kept}, True, len(output[key])) if kept else None


def _sole_list_key(output: Any) -> str | None:
    if not isinstance(output, dict):
        return None
    keys = [k for k, v in output.items() if isinstance(v, list)]
    return keys[0] if len(keys) == 1 else None


def _fit(items: list, budget: int) -> list:
    """The longest prefix of items whose JSON list fits in budget characters."""
    kept, used = [], 2  # the brackets
    for item in items:
        size = len(_json(item)) + (2 if kept else 0)  # ", " between items
        if used + size > budget:
            break
        kept.append(item)
        used += size
    return kept


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _idempotency_key(session_id: str, call_id: str) -> str:
    return re.sub(r"[^\x20-\x7E]", "_", f"monid-bot:{session_id}:{call_id}")[:255]


def clip(text: Any, n: int) -> str:
    """text cut to at most n characters, ending in … when cut."""
    s = str(text or "")
    return s if len(s) <= n else s[: n - 1] + "…"
