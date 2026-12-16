"""Monid as a local MCP server (stdio, stdlib only).

Claude Code, Antigravity (`agy`) and any other MCP client can start it:

    python -m monid_bot.mcp_server

It reads MONID_API_KEY from the environment, from MONID_ENV_FILE, or from the
monid-bot config file, so the key never has to appear in a client's config.
Optional env: MONID_BOT_SESSION (which budget bucket to charge; default: a new
one per server process), MONID_MAX_COST_PER_RUN, MONID_SESSION_BUDGET,
MONID_SIMPLE_SCHEMAS.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import uuid

from . import __version__
from .config import Settings, load_config, load_dotenv
from .monid import MonidClient
from .tools import READ_ONLY, MonidToolbox, tool_specs

SUPPORTED_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

INSTRUCTIONS = """Monid gives you thousands of paid data and AI endpoints behind one wallet: web search and \
scraping, social media (including Douyin, Xiaohongshu, Weibo, Bilibili and other Chinese platforms), people and \
company enrichment, email and phone verification, maps and local reviews, e-commerce prices, real estate, jobs, SEO, \
financial and on-chain data, news, weather, and image, video, speech and music generation.

How to use it:
1. Discover: call monid_discover with a few words describing the data you need, such as "amazon product prices" or \
"linkedin company profile". Results show each endpoint's price and tags.
2. Inspect: call monid_inspect on the best candidate to read its input schema, price and notes before running it.
3. Run: call monid_run with input split by location, {"body": {...}, "queryParams": {...}, "pathParams": {...}}, \
following the schema from inspect. Each run is charged to the user's Monid wallet, so request small result counts \
(for example 5-20 items) unless the user asks for more, and never repeat a run whose results you already have.
4. Check the result: an empty result or a provider 404 from one endpoint doesn't mean the data doesn't exist. Try \
another endpoint that fits before reporting a value as missing.

When several endpoints fit equally well, prefer ones tagged verified or no-markup, then the cheaper one. If a run is \
blocked or over the cost limit, tell the user what happened. Base answers on the data you retrieved, say which \
endpoint (provider and path) it came from, and mention what the paid runs cost in total. If the user already has their \
own tool or API key for a service, use that; Monid fills the gaps."""


class Server:
    def __init__(self, toolbox: MonidToolbox, specs: list[dict], out=None):
        self.toolbox = toolbox
        self.specs = specs
        self.out = out or sys.stdout
        self._lock = threading.Lock()

    # -- transport -----------------------------------------------------------------

    def send(self, message: dict) -> None:
        line = json.dumps(message, ensure_ascii=False)
        with self._lock:
            self.out.write(line + "\n")
            self.out.flush()

    def serve(self, stream=None) -> None:
        stream = stream or sys.stdin
        workers: list[threading.Thread] = []
        for line in stream:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                continue
            for msg in message if isinstance(message, list) else [message]:
                if msg.get("method") == "tools/call":
                    # Runs can take minutes; keep answering pings meanwhile.
                    t = threading.Thread(target=self.handle, args=(msg,), daemon=True)
                    t.start()
                    workers.append(t)
                else:
                    self.handle(msg)
        for t in workers:
            t.join()

    # -- protocol ------------------------------------------------------------------

    def handle(self, msg: dict) -> None:
        method, msg_id = msg.get("method"), msg.get("id")
        if msg_id is None:
            return  # notification (initialized, cancelled, ...): nothing to answer
        try:
            result = self.dispatch(method, msg.get("params") or {}, msg_id)
        except _RpcError as e:
            self.send({"jsonrpc": "2.0", "id": msg_id, "error": {"code": e.code, "message": e.message}})
            return
        except Exception as e:  # never let one bad request kill the server
            self.send({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32603, "message": f"Internal error: {e}"}})
            return
        self.send({"jsonrpc": "2.0", "id": msg_id, "result": result})

    def dispatch(self, method: str, params: dict, msg_id) -> dict:
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
            return {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "monid", "title": "Monid", "version": __version__},
                "instructions": INSTRUCTIONS,
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [self._tool(spec) for spec in self.specs]}
        if method == "tools/call":
            name = params.get("name", "")
            if name not in {s["name"] for s in self.specs}:
                raise _RpcError(-32602, f"Unknown tool: {name}")
            text, is_error = self.toolbox.execute(name, params.get("arguments") or {}, str(msg_id))
            return {"content": [{"type": "text", "text": text}], "isError": is_error}
        if method in ("resources/list", "prompts/list"):
            return {method.split("/")[0]: []}
        raise _RpcError(-32601, f"Method not found: {method}")

    @staticmethod
    def _tool(spec: dict) -> dict:
        read_only = spec["name"] in READ_ONLY
        return {
            "name": spec["name"],
            "description": spec["description"],
            "inputSchema": spec["parameters"],
            "annotations": {"readOnlyHint": read_only, "openWorldHint": True,
                            "destructiveHint": False, "idempotentHint": read_only},
        }


class _RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def build_server() -> Server:
    if os.environ.get("MONID_ENV_FILE"):
        load_dotenv(os.environ["MONID_ENV_FILE"])
    load_config()
    settings = Settings.from_env()
    if not settings.monid_api_key:
        raise SystemExit("monid MCP server: MONID_API_KEY is not set (run `monid-bot setup`).")
    client = MonidClient(settings.monid_api_key, settings.monid_api_base, run_timeout=max(180.0, settings.run_timeout))
    session = os.environ.get("MONID_BOT_SESSION") or f"mcp-{uuid.uuid4().hex[:12]}"
    toolbox = MonidToolbox(client, settings, session_id=session, call_prefix=uuid.uuid4().hex[:8] + "-")
    return Server(toolbox, tool_specs(simple_schemas=settings.simple_schemas))


def main() -> None:
    build_server().serve()


if __name__ == "__main__":
    main()
