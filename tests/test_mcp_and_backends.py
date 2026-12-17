import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from monid_bot.backends import (
    BackendError, ClaudeBackend, GeminiBackend, app_binary, gemini_has_monid, make_backend, parse_llm,
)
from monid_bot.config import Settings
from monid_bot.mcp_server import INSTRUCTIONS, Server
from monid_bot.monid import MonidClient
from monid_bot.tools import Ledger, MonidToolbox, tool_specs

from .fake_apps import mcp_command_json, prompts, read_records, write_fake_apps
from .fakes import GOOD_KEY, FakeMonid


class Env(unittest.TestCase):
    """Fake Monid + fake apps + an isolated HOME/XDG, so nothing touches the real config."""

    def setUp(self):
        self.monid = FakeMonid().__enter__()
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.apps = write_fake_apps(root / "bin")
        self.record = root / "record.jsonl"
        self.runs = root / "runs"
        self.env = mock.patch.dict(os.environ, {
            "HOME": str(root), "XDG_CONFIG_HOME": str(root / "config"), "XDG_DATA_HOME": str(root / "data"),
            "MONID_API_KEY": GOOD_KEY, "MONID_API_BASE": self.monid.url, "MONID_OUTPUT_DIR": str(self.runs),
            "CLAUDE_BIN": self.apps["claude"], "AGY_BIN": self.apps["agy"], "FAKE_RECORD": str(self.record),
            "FAKE_MCP_COMMAND": mcp_command_json(),
            "ANTHROPIC_API_KEY": "sk-should-not-leak", "CLAUDECODE": "1", "GEMINI_API_KEY": "should-not-leak",
        })
        self.env.start()
        self.settings = Settings.from_env()

    def tearDown(self):
        self.env.stop()
        self.monid.__exit__(None, None, None)
        self.tmp.cleanup()

    def backend(self, spec):
        b = make_backend(self.settings, "bot-test", spec)
        b.workdir = Path(self.tmp.name) / "work"
        return b


class McpServerTest(Env):
    def serve(self, *messages, toolbox=None):
        client = MonidClient(GOOD_KEY, self.monid.url)
        toolbox = toolbox or MonidToolbox(client, self.settings, session_id="s", call_prefix="p-")
        out = io.StringIO()
        lines = "".join((m if isinstance(m, str) else json.dumps(m)) + "\n" for m in messages)
        Server(toolbox, tool_specs(), out=out).serve(io.StringIO(lines))
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_handshake_list_and_call(self):
        replies = self.serve(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "monid_discover", "arguments": {"query": "company"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "ping"},
        )
        by_id = {r["id"]: r for r in replies}
        self.assertEqual(len(replies), 4)  # the notification gets no reply
        init = by_id[1]["result"]
        self.assertEqual(init["protocolVersion"], "2025-06-18")
        self.assertEqual(init["capabilities"], {"tools": {"listChanged": False}})
        self.assertEqual(init["instructions"], INSTRUCTIONS)
        self.assertIn("only works with LinkedIn", INSTRUCTIONS)
        tools = {t["name"]: t for t in by_id[2]["result"]["tools"]}
        self.assertEqual(set(tools), {"monid_discover", "monid_inspect", "monid_run", "monid_get_run", "monid_balance"})
        self.assertEqual(tools["monid_discover"]["annotations"], {"readOnlyHint": True, "openWorldHint": True,
                                                                 "destructiveHint": False, "idempotentHint": True})
        self.assertEqual(tools["monid_run"]["annotations"], {"readOnlyHint": False, "openWorldHint": True,
                                                            "destructiveHint": False, "idempotentHint": False})
        self.assertEqual(tools["monid_run"]["inputSchema"]["required"], ["provider", "endpoint"])
        call = by_id[3]["result"]
        self.assertFalse(call["isError"])
        self.assertEqual(json.loads(call["content"][0]["text"])["count"], 2)
        self.assertEqual(by_id[4]["result"], {})

    def test_errors(self):
        replies = self.serve(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "rm_rf", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 3, "method": "no/such"},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "monid_run", "arguments": {"provider": "pdl", "endpoint": "/linkedin/expensive"}}},
        )
        by_id = {r["id"]: r for r in replies}
        self.assertEqual(by_id[1]["result"]["protocolVersion"], "2025-11-25")
        self.assertEqual(by_id[2]["error"]["code"], -32602)
        self.assertEqual(by_id[3]["error"]["code"], -32601)
        self.assertTrue(by_id[4]["result"]["isError"])
        self.assertIn("MAX_COST_EXCEEDED", by_id[4]["result"]["content"][0]["text"])

    def test_bad_lines_and_crashes_get_error_replies(self):
        class Broken(MonidToolbox):
            def execute(self, name, args, call_id=""):
                raise RuntimeError("boom")
        broken = Broken(MonidClient(GOOD_KEY, self.monid.url), self.settings)
        replies = self.serve("this is not json",
                             {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "monid_balance"}},
                             toolbox=broken)
        self.assertEqual(replies[0], {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
        self.assertEqual(replies[1]["error"], {"code": -32603, "message": "Internal error: boom"})

    def test_pings_are_answered_while_a_run_is_in_progress(self):
        self.monid.delays["/v1/run"] = 0.5
        replies = self.serve(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "monid_run", "arguments": {"provider": "pdl", "endpoint": "/linkedin/company/enrich"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        )
        self.assertEqual([r["id"] for r in replies], [2, 1])

    def test_no_resources_or_prompts(self):
        replies = self.serve({"jsonrpc": "2.0", "id": 1, "method": "resources/list"},
                             {"jsonrpc": "2.0", "id": 2, "method": "prompts/list"})
        self.assertEqual([r["result"] for r in replies], [{"resources": []}, {"prompts": []}])

    def test_idempotency_keys_differ_between_server_processes(self):
        client = MonidClient(GOOD_KEY, self.monid.url)
        for prefix in ("a-", "b-"):
            tb = MonidToolbox(client, self.settings, session_id="s", call_prefix=prefix)
            tb.execute("monid_run", {"provider": "pdl", "endpoint": "/linkedin/company/enrich"}, "2")
        keys = [r["headers"]["idempotency-key"] for r in self.monid.runs()]
        self.assertEqual(keys, ["monid-bot:s:a-2", "monid-bot:s:b-2"])


class BackendTest(Env):
    def test_parse_llm(self):
        self.assertEqual(parse_llm("claude"), ("claude", None))
        self.assertEqual(parse_llm("claude:sonnet"), ("claude", "sonnet"))
        self.assertEqual(parse_llm("agy:gemini-4-neon-high"), ("gemini", "gemini-4-neon-high"))
        self.assertEqual(parse_llm("Gemini"), ("gemini", None))
        with self.assertRaises(ValueError):
            parse_llm("openai:gpt-5")

    def test_claude_turns_use_subscription_and_monid_only(self):
        os.environ["FAKE_TOOL"], os.environ["FAKE_ANSWER"] = "monid_balance", "You have $4.20."
        b = self.backend("claude:sonnet")
        events = []
        turn = b.ask("balance?", lambda k, d: events.append((k, d)))
        self.assertEqual(turn.text, "You have $4.20.")
        self.assertTrue(turn.ok)
        self.assertEqual(b.conversation, "claude-session-1")
        b.ask("and again?")
        first, second = read_records(self.record)
        argv = first["argv"]
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertEqual(argv[argv.index("--allowedTools") + 1], "mcp__monid")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(argv[argv.index("--model") + 1], "sonnet")
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("only works with LinkedIn", argv[argv.index("--append-system-prompt") + 1])
        self.assertNotIn("--resume", argv)
        self.assertEqual(second["argv"][second["argv"].index("--resume") + 1], "claude-session-1")
        # API keys and the nested-session marker never reach the app; the budget session does.
        env = first["env"]
        self.assertIsNone(env["ANTHROPIC_API_KEY"])
        self.assertIsNone(env["CLAUDECODE"])
        self.assertEqual(env["GEMINI_API_KEY"], "should-not-leak")  # only Claude's own keys are removed
        self.assertEqual(env["MONID_BOT_SESSION"], "bot-test")
        self.assertEqual(events[0], ("tool_start", {"name": "monid_balance", "arguments": {}}))
        self.assertEqual(events[1][0], "tool_end")
        self.assertEqual(json.loads(events[1][1]["content"])["balance"]["value"], 4.2)

    def test_paid_run_through_claude_is_charged_to_the_bot_session(self):
        os.environ["FAKE_TOOL"] = "monid_run"
        os.environ["FAKE_ARGS"] = json.dumps({"provider": "pdl", "endpoint": "/linkedin/company/enrich",
                                              "input": {"queryParams": {"website": "stripe.com"}}})
        self.backend("claude").ask("how big is stripe?")
        ledger = Ledger(self.runs / "ledger.jsonl")
        self.assertAlmostEqual(ledger.spent("bot-test"), 0.003)
        sent = self.monid.runs()[-1]
        self.assertEqual(sent["body"]["maxCost"], 0.1)
        self.assertTrue(sent["headers"]["idempotency-key"].startswith("monid-bot:bot-test:"))

    def test_gemini_turns_lock_down_the_session(self):
        os.environ["FAKE_ANSWER"] = "Balance is $4.20."
        os.environ["FAKE_TOOL"], os.environ["FAKE_ARGS"] = "monid_discover", json.dumps({"query": "maps"})
        b = self.backend("gemini:gemini-4-neon-high")
        events = []
        turn = b.ask("balance?", lambda k, d: events.append((k, d)))
        self.assertEqual(turn.text.strip(), "Balance is $4.20.")
        b.ask("thanks")
        records = read_records(self.record)
        self.assertEqual(len(records) - len(prompts(records)), 1)  # registration checked once per chat
        first, second = prompts(records)
        argv = first["argv"]
        settings = json.loads(argv[argv.index("--settings") + 1])
        self.assertEqual(settings["permissions"]["allow"], ["mcp(monid/*)"])
        for rule in ("command(*)", "write_file(*)", "execute_url(*)", "read_url(*)"):
            self.assertIn(rule, settings["permissions"]["deny"])
        self.assertTrue(any(r.endswith("/.ssh)") for r in settings["permissions"]["deny"]))
        self.assertIn("monid_discover", argv[argv.index("-p") + 1])        # first turn is briefed
        self.assertIn("only works with LinkedIn", argv[argv.index("-p") + 1])
        self.assertNotIn("monid_discover", second["argv"][second["argv"].index("-p") + 1])
        self.assertEqual(second["argv"][second["argv"].index("--conversation") + 1], "agy-conv-1")
        self.assertIsNone(first["env"]["GEMINI_API_KEY"])
        self.assertEqual(first["env"]["MONID_BOT_SESSION"], "bot-test")
        self.assertEqual(events[0][1], {"name": "monid_discover", "arguments": {"query": "maps"}})

    def test_conversation_ids_follow_the_latest_message(self):
        turn, _ = self.replay("claude", [
            {"type": "system", "subtype": "init", "session_id": "s1", "mcp_servers": [{"name": "monid", "status": "connected"}]},
            {"type": "result", "subtype": "success", "result": "a", "session_id": "s2"}])
        self.assertEqual(turn.conversation, "s2")
        turn, _ = self.replay("claude", [
            {"type": "system", "subtype": "init", "session_id": "s1", "mcp_servers": [{"name": "monid", "status": "connected"}]},
            {"type": "result", "subtype": "success", "result": "a"}])
        self.assertEqual(turn.conversation, "s1")
        step = {"event": "step_update", "step_update": {"conversation_id": "c1", "step_type": "agent_response"}}
        turn, _ = self.replay("gemini", [step, {"event": "result", "result": {"status": "SUCCESS", "response": "a"}}])
        self.assertEqual(turn.conversation, "c1")
        turn, _ = self.replay("gemini", [step, {"event": "result", "result": {"status": "SUCCESS", "response": "a",
                                                                             "conversation_id": "c2"}}])
        self.assertEqual(turn.conversation, "c2")

    def test_a_success_marked_as_error_is_not_ok(self):
        turn, _ = self.replay("claude", [{"type": "result", "subtype": "success", "is_error": True, "result": "half"}])
        self.assertEqual((turn.ok, turn.text), (False, "half"))

    def test_odd_content_blocks_are_skipped(self):
        _, events = self.replay("claude", [
            {"type": "assistant", "message": {"content": ["plain text", {"type": "text", "text": "hi"},
                                                         {"type": "tool_use", "name": "mcp__monid__monid_balance"}]}},
            {"type": "user", "message": {"content": ["x", {"type": "tool_result", "content": "ok"}]}},
            {"type": "result", "subtype": "success", "result": "done"}])
        self.assertEqual(events, [("tool_start", {"name": "monid_balance", "arguments": {}}),
                                  ("tool_end", {"content": "ok", "is_error": False})])

    def test_where_the_apps_are(self):
        os.environ.pop("CLAUDE_BIN")
        os.environ["PATH"] = "/usr/bin:/bin"
        self.assertEqual(app_binary("claude"), "claude")      # not installed: the bare command name
        with self.assertRaisesRegex(BackendError, "^'claude' not found"):
            self.backend("claude").ask("hi")
        os.environ["PATH"] = str(Path(self.apps["claude"]).parent)
        self.assertEqual(app_binary("claude"), self.apps["claude"])   # found on PATH
        os.environ["CLAUDE_BIN"] = "/custom/claude"
        self.assertEqual(app_binary("claude"), "/custom/claude")      # the variable wins

    def test_monid_registration_states(self):
        self.assertTrue(gemini_has_monid())
        os.environ["FAKE_AGY_MONID_STATUS"] = "disabled"
        self.assertFalse(gemini_has_monid())
        broken = Path(self.tmp.name) / "broken-agy"
        broken.write_bytes(b"\x00\x01 not a program")
        broken.chmod(0o755)
        os.environ["AGY_BIN"] = str(broken)
        self.assertFalse(gemini_has_monid())      # can't run: not registered, no crash
        os.environ["AGY_BIN"] = "/nonexistent/agy"
        self.assertIsNone(gemini_has_monid())     # not installed at all

    def test_gemini_needs_monid_registered(self):
        os.environ["FAKE_AGY_NO_MONID"] = "1"
        with self.assertRaisesRegex(BackendError, "monid-bot install gemini"):
            self.backend("gemini").ask("hi")

    def test_app_failure_is_reported(self):
        os.environ["FAKE_FAIL"] = "1"
        with self.assertRaisesRegex(BackendError, "something went wrong"):
            self.backend("claude").ask("hi")

    def test_missing_app(self):
        os.environ["CLAUDE_BIN"] = "/nonexistent/claude"
        with self.assertRaisesRegex(BackendError, "not found"):
            self.backend("claude").ask("hi")

    def replay(self, spec, lines, **env):
        os.environ["FAKE_LINES"] = json.dumps(lines)
        os.environ.update(env)
        events = []
        turn = self.backend(spec).ask("q", lambda k, d: events.append((k, d)))
        return turn, events

    def test_claude_error_results_and_monid_trouble(self):
        turn, events = self.replay("claude", [
            "not json",
            {"type": "system", "subtype": "init", "session_id": "s9", "mcp_servers": [{"name": "monid", "status": "failed"}]},
            {"type": "result", "subtype": "error_max_turns", "is_error": True, "session_id": "s9",
             "errors": ["too many turns"]},
        ])
        self.assertFalse(turn.ok)
        self.assertEqual(turn.text, "(Claude Code stopped: error_max_turns; too many turns)")
        self.assertEqual(turn.conversation, "s9")
        self.assertEqual(events, [("notice", {"message": "Monid MCP server status: failed"})])
        _, events = self.replay("claude", [{"type": "system", "subtype": "init", "session_id": "s", "mcp_servers": []},
                                           {"type": "result", "subtype": "success", "result": "ok"}])
        self.assertEqual(events, [("notice", {"message": "Monid MCP server status: missing"})])

    def test_gemini_failures_and_other_tools(self):
        step = {"conversation_id": "c7", "step_type": "tool", "tool_name": "read_file",
                "tool_info": {"parameters": {"Path": "/x"}, "output": "1 line"}}
        turn, events = self.replay("gemini", [
            {"event": "init", "conversation_id": "c7"},
            {"event": "step_update", "step_update": {**step, "state": "ACTIVE"}},
            {"event": "step_update", "step_update": {**step, "state": "DONE"}},
            {"event": "step_update", "step_update": {"conversation_id": "c7", "step_type": "agent_response",
                                                     "state": "DONE"}},
            {"event": "step_update", "step_update": {
                "conversation_id": "c7", "step_type": "tool", "tool_name": "call_mcp_tool", "state": "ERROR",
                "tool_info": {"parameters": {"ToolName": "monid_run", "Arguments": {}}, "output": "boom"}}},
            {"event": "result", "result": {"conversation_id": "c7", "status": "FAILED", "error": "quota"}},
        ])
        self.assertFalse(turn.ok)
        self.assertEqual(turn.text, "(Antigravity stopped: FAILED quota)")
        self.assertEqual(turn.conversation, "c7")
        self.assertEqual(events, [("tool_start", {"name": "read_file", "arguments": {"Path": "/x"}}),
                                  ("tool_end", {"content": "boom", "is_error": True})])

    def test_no_result_and_timeouts_raise(self):
        with self.assertRaisesRegex(BackendError, "^claude exited with code 4: no output"):
            self.replay("claude", ["noise"], FAKE_EXIT="4")
        self.settings.turn_timeout = 0.5
        with self.assertRaisesRegex(BackendError, "timed out after 0.5s"):
            self.replay("claude", [], FAKE_SLEEP="5")

    def test_backend_classes(self):
        self.assertIsInstance(self.backend("claude"), ClaudeBackend)
        self.assertIsInstance(self.backend("antigravity"), GeminiBackend)


if __name__ == "__main__":
    unittest.main()
