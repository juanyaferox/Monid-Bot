"""Stand-ins for the `claude` and `agy` executables.

They behave like the real apps in print mode as far as the bot can tell: they
start the Monid MCP server the way the real app would, call one tool through it,
and print stream-json events in each app's format. They also record their argv
and a few environment variables, so tests can check exactly what the bot sent.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

_COMMON = r'''
import json, os, subprocess, sys

def record(extra=None):
    path = os.environ.get("FAKE_RECORD")
    if not path:
        return
    keep = ["ANTHROPIC_API_KEY", "CLAUDECODE", "GEMINI_API_KEY", "MONID_BOT_SESSION", "MONID_MAX_COST_PER_RUN",
            "MONID_SESSION_BUDGET"]
    with open(path, "a") as fh:
        fh.write(json.dumps({"app": APP, "argv": sys.argv[1:], "cwd": os.getcwd(),
                             "env": {k: os.environ.get(k) for k in keep}, **(extra or {})}) + "\n")

def call_monid(command, tool, arguments):
    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    def rpc(msg):
        proc.stdin.write(json.dumps(msg) + "\n"); proc.stdin.flush()
        return json.loads(proc.stdout.readline()) if "id" in msg else None
    rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
    rpc({"jsonrpc": "2.0", "method": "notifications/initialized"})
    resp = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool, "arguments": arguments}})
    proc.stdin.close(); proc.wait()
    return resp["result"]

def out(obj):
    print(json.dumps(obj), flush=True)

if os.environ.get("FAKE_FAIL"):
    print("something went wrong", file=sys.stderr)
    sys.exit(3)
def replay_if_scripted():
    """FAKE_LINES: print these lines verbatim (after FAKE_SLEEP seconds) and exit with FAKE_EXIT."""
    if os.environ.get("FAKE_SLEEP"):
        import time
        time.sleep(float(os.environ["FAKE_SLEEP"]))
    if "FAKE_LINES" in os.environ:
        for line in json.loads(os.environ["FAKE_LINES"]):
            print(line if isinstance(line, str) else json.dumps(line), flush=True)
        sys.exit(int(os.environ.get("FAKE_EXIT", "0")))

TOOL = os.environ.get("FAKE_TOOL", "monid_balance")
ARGS = json.loads(os.environ.get("FAKE_ARGS", "{}"))
ANSWER = os.environ.get("FAKE_ANSWER", "Done.")
'''

_CLAUDE = r'''
APP = "claude"
args = sys.argv[1:]
if args == ["--version"]:
    print("9.9.9 (Claude Code)")
    sys.exit(0)
record()
if args[:2] == ["mcp", "add"]:
    sys.exit(0)
replay_if_scripted()
config = json.load(open(args[args.index("--mcp-config") + 1]))["mcpServers"]["monid"]
session = args[args.index("--resume") + 1] if "--resume" in args else "claude-session-1"
out({"type": "system", "subtype": "init", "session_id": session,
     "mcp_servers": [{"name": "monid", "status": "connected"}]})
out({"type": "assistant", "message": {"content": [
    {"type": "tool_use", "id": "toolu_1", "name": "mcp__monid__" + TOOL, "input": ARGS}]}})
result = call_monid([config["command"], *config["args"]], TOOL, ARGS)
out({"type": "user", "message": {"content": [
    {"type": "tool_result", "tool_use_id": "toolu_1", "content": result["content"], "is_error": result["isError"]}]}})
out({"type": "result", "subtype": "success", "is_error": False, "result": ANSWER, "session_id": session,
     "num_turns": 2, "usage": {"input_tokens": 10, "output_tokens": 5}})
'''

_AGY = r'''
APP = "agy"
args = sys.argv[1:]
record()
if args[:2] == ["mcp", "list"]:
    if os.environ.get("FAKE_AGY_NO_MONID"):
        print("No MCP servers configured.")
    else:
        print("NAME   TYPE   STATUS   COMMAND/URL")
        print(f"monid  stdio  {os.environ.get('FAKE_AGY_MONID_STATUS', 'enabled')}  python -m monid_bot.mcp_server")
    sys.exit(0)
if args[:2] == ["mcp", "add"]:
    print("Added MCP server")
    sys.exit(0)
replay_if_scripted()
conv = args[args.index("--conversation") + 1] if "--conversation" in args else "agy-conv-1"
out({"event": "init", "conversation_id": conv, "init": {"tools": ["call_mcp_tool"]}})
params = {"Arguments": ARGS, "ServerName": "monid", "ToolName": TOOL}
out({"event": "step_update", "step_update": {"conversation_id": conv, "state": "ACTIVE", "step_type": "tool",
     "tool_name": "call_mcp_tool", "tool_info": {"name": "call_mcp_tool", "parameters": params}}})
result = call_monid(json.loads(os.environ["FAKE_MCP_COMMAND"]), TOOL, ARGS)
out({"event": "step_update", "step_update": {"conversation_id": conv, "state": "DONE", "step_type": "tool",
     "tool_name": "call_mcp_tool", "tool_info": {"name": "call_mcp_tool", "parameters": params,
                                                 "output": result["content"][0]["text"]}}})
out({"event": "result", "result": {"conversation_id": conv, "status": "SUCCESS", "response": ANSWER + "\n",
     "num_turns": 1, "usage": {"input_tokens": 7, "output_tokens": 3}}})
'''


def write_fake_apps(directory: Path) -> dict[str, str]:
    """Write executable fake `claude` and `agy` into `directory`; return {name: path}."""
    directory.mkdir(parents=True, exist_ok=True)
    paths = {}
    for name, body in (("claude", _CLAUDE), ("agy", _AGY)):
        path = directory / name
        path.write_text(f"#!{sys.executable}\n" + _COMMON + body, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        paths[name] = str(path)
    return paths


def read_records(path: Path) -> list[dict]:
    if not Path(path).is_file():
        return []
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def prompts(records: list[dict]) -> list[dict]:
    """Only the print-mode runs (questions), not `mcp list` / `mcp add` / `--version`."""
    return [r for r in records if "-p" in r["argv"]]


def mcp_command_json() -> str:
    return json.dumps([sys.executable, "-m", "monid_bot.mcp_server"])


__all__ = ["write_fake_apps", "read_records", "prompts", "mcp_command_json", "os"]
