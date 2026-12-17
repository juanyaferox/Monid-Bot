"""Behavior of the interactive commands: chat, setup, install, doctor, and the status lines."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from monid_bot import cli
from monid_bot.config import load_dotenv

from .fake_apps import mcp_command_json, read_records, write_fake_apps
from .fakes import GOOD_KEY, FakeMonid


class Session(unittest.TestCase):
    """Fake Monid, fake apps, isolated HOME. PATH holds only the fakes, so real apps are never run."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bin = self.root / "bin"
        self.apps = write_fake_apps(self.bin)
        self.monid = FakeMonid().__enter__()
        self.config = self.root / "config.env"
        self.record = self.root / "record.jsonl"

    def tearDown(self):
        self.monid.__exit__(None, None, None)
        self.tmp.cleanup()

    def env(self, **extra):
        base = {"HOME": str(self.root), "XDG_CONFIG_HOME": str(self.root / "config"),
                "XDG_DATA_HOME": str(self.root / "data"), "PATH": f"{self.bin}:/usr/bin:/bin",
                "MONID_API_KEY": GOOD_KEY, "MONID_API_BASE": self.monid.url,
                "MONID_OUTPUT_DIR": str(self.root / "runs"),
                "CLAUDE_BIN": self.apps["claude"], "AGY_BIN": self.apps["agy"],
                "FAKE_RECORD": str(self.record), "FAKE_MCP_COMMAND": mcp_command_json()}
        base.update(extra)
        return {k: v for k, v in base.items() if v is not None}

    def run_cli(self, *argv, inputs=(), secrets=(), env=None):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env or self.env(), clear=True), \
                mock.patch("monid_bot.backends.DATA_DIR", self.root / "data" / "monid-bot"), \
                mock.patch("builtins.input", side_effect=_script(inputs)), \
                mock.patch("getpass.getpass", side_effect=_script(secrets)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--env-file", str(self.config), *argv])
        return code, out.getvalue(), err.getvalue()


def _script(lines):
    """input() stand-in: returns each line in turn (exceptions are raised), then EOF."""
    items = list(lines)

    def fake(*_args):
        if not items:
            raise EOFError
        item = items.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item
    return fake


class ChatTest(Session):
    def test_conversation_and_commands(self):
        code, out, err = self.run_cli(
            "chat",
            inputs=["", "/help", "what's my balance?", "and now?", KeyboardInterrupt(), "/spent", "/balance",
                    "/model", "/model claude:opus", "/model nope:x", "/new", "/model gemini", "/bogus", "/exit"],
            env=self.env(FAKE_ANSWER="You have $4.20."),
        )
        self.assertEqual(code, 0, err)
        self.assertIn("Monid Bot", out)
        self.assertIn("Ask anything about LinkedIn", out)
        self.assertIn("/model [spec]", out)                                  # /help
        self.assertEqual(out.count("bot › You have $4.20."), 2)               # two questions answered
        self.assertIn("total this session: $0.00", out)                       # /spent
        self.assertIn("Monid balance $4.20", out)                             # /balance
        self.assertIn("claude (app default model)", out)                      # /model
        self.assertIn("Now using claude:opus", out)
        self.assertIn("Unknown LLM 'nope:x'", out)
        self.assertIn("New conversation.", out)
        self.assertIn("Switched apps", out)
        self.assertIn("Now using gemini", out)
        self.assertIn("Unknown command /bogus", out)
        self.assertIn("→ balance", err)
        first, second = read_records(self.record)
        self.assertNotIn("--resume", first["argv"])
        self.assertEqual(second["argv"][second["argv"].index("--resume") + 1], "claude-session-1")

    def test_model_switch_within_an_app_keeps_the_conversation(self):
        self.run_cli("chat", inputs=["hi", "/model claude:sonnet", "again"])
        second = read_records(self.record)[1]["argv"]
        self.assertEqual(second[second.index("--resume") + 1], "claude-session-1")
        self.assertEqual(second[second.index("--model") + 1], "sonnet")

    def test_app_errors_keep_the_chat_alive(self):
        code, out, _ = self.run_cli("chat", inputs=["/model gemini", "hello", "/exit"],
                                    env=self.env(FAKE_AGY_NO_MONID="1"))
        self.assertEqual(code, 0)
        self.assertIn("monid-bot install gemini", out)

    def test_paid_runs_show_session_spend(self):
        args = json.dumps({"provider": "pdl", "endpoint": "/linkedin/company/enrich"})
        _, out, err = self.run_cli("chat", inputs=["stripe?", "/spent"],
                                   env=self.env(FAKE_TOOL="monid_run", FAKE_ARGS=args))
        self.assertIn("Monid spent this session: $0.003 of $1.00", out)
        self.assertIn("pdl /linkedin/company/enrich", out)
        self.assertIn("run pdl /linkedin/company/enrich", err)


class SetupTest(Session):
    def test_setup_writes_config_and_registers_gemini(self):
        code, out, err = self.run_cli(
            "setup", secrets=["monid_live_wrong", GOOD_KEY],
            inputs=["gemini:gemini-4-neon-high", "0.05", "", "y"],
            env=self.env(MONID_API_KEY=None, FAKE_AGY_NO_MONID="1"),
        )
        self.assertEqual(code, 0, err)
        self.assertIn("Invalid API key", out)
        self.assertIn("Key works.", out)
        with mock.patch.dict(os.environ, {}, clear=True):
            saved = load_dotenv(self.config)
        self.assertEqual(saved, {"MONID_API_KEY": GOOD_KEY, "LLM": "gemini:gemini-4-neon-high",
                                 "MONID_MAX_COST_PER_RUN": "0.05", "MONID_SESSION_BUDGET": "1.0"})
        self.assertEqual(oct(self.config.stat().st_mode & 0o777), "0o600")
        added = [r["argv"] for r in read_records(self.record) if r["argv"][:2] == ["mcp", "add"]]
        self.assertEqual(added, [["mcp", "add", "monid", "--", *json.loads(mcp_command_json())]])

    def test_setup_keeps_a_working_key_and_defaults(self):
        code, out, err = self.run_cli("setup", inputs=["", "", ""])
        self.assertEqual(code, 0, err)
        self.assertIn("Installed: claude, gemini", out)
        self.assertNotIn("Register Monid in Antigravity", out)  # already registered
        with mock.patch.dict(os.environ, {}, clear=True):
            saved = load_dotenv(self.config)
        self.assertEqual(saved, {"LLM": "claude", "MONID_MAX_COST_PER_RUN": "0.1", "MONID_SESSION_BUDGET": "1.0"})

    def test_setup_default_app_follows_what_is_installed(self):
        self.run_cli("setup", inputs=["", "", ""], env=self.env(LLM="gemini:gemini-4-neon-high"))
        self.assertIn("LLM=gemini:gemini-4-neon-high", self.config.read_text())   # kept: agy is installed
        _, out, _ = self.run_cli("setup", inputs=["", "", ""],
                                 env=self.env(LLM="gemini", AGY_BIN="/nope/agy", PATH="/usr/bin:/bin"))
        self.assertIn("LLM=claude", self.config.read_text())                       # agy missing: claude
        self.assertNotIn("Register Monid in Antigravity", out)
        _, out, _ = self.run_cli("setup", inputs=["", "", ""],
                                 env=self.env(AGY_BIN="/nope/agy", CLAUDE_BIN="/nope/claude", PATH="/usr/bin:/bin"))
        self.assertIn("Installed: none", out)

    def test_setup_registration_answer(self):
        for answer, expected in (("", 1), ("n", 0), ("yes", 1)):
            self.record.unlink(missing_ok=True)
            self.run_cli("setup", inputs=["", "", "", answer], env=self.env(FAKE_AGY_NO_MONID="1"))
            added = [r for r in read_records(self.record) if r["argv"][:2] == ["mcp", "add"]]
            self.assertEqual(len(added), expected, f"answer {answer!r}")

    def test_setup_rejects_an_unknown_app(self):
        code, _, err = self.run_cli("setup", inputs=["openai"])
        self.assertEqual(code, 1)
        self.assertIn("Unknown LLM", err)


class InstallAndDoctorTest(Session):
    def test_install_uses_the_configured_app_binaries(self):
        # The fakes are reachable only through CLAUDE_BIN / AGY_BIN, as with a custom install path.
        code, _, err = self.run_cli("install", "gemini", "claude", env=self.env(PATH="/usr/bin:/bin"))
        self.assertEqual(code, 0, err)
        server = json.loads(mcp_command_json())
        self.assertEqual([(r["app"], r["argv"]) for r in read_records(self.record)], [
            ("agy", ["mcp", "add", "monid", "--", *server]),
            ("claude", ["mcp", "add", "--scope", "user", "monid", "--", *server]),
        ])

    def test_install_gemini_pre_approves_monid_in_agy(self):
        settings = self.root / ".gemini" / "antigravity-cli" / "settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"colorScheme": "tokyo night", "permissions": {"allow": ["command(git)"]}}))
        for _ in range(2):  # running it again changes nothing
            code, out, err = self.run_cli("install", "gemini")
            self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(settings.read_text()),
                         {"colorScheme": "tokyo night", "permissions": {"allow": ["command(git)", "mcp(monid/*)"]}})
        self.assertIn("mcp(monid/*)", out)
        _, out, _ = self.run_cli("doctor")
        self.assertIn("Monid registered and pre-approved", out)

    def test_doctor_explains_missing_pre_approval(self):
        settings = self.root / ".gemini" / "antigravity-cli" / "settings.json"
        _, out, _ = self.run_cli("doctor")                       # registered, no settings file
        self.assertIn("✓ agy installed; Monid registered\n", out)
        self.assertIn("! Monid isn't pre-approved in Antigravity: run `monid-bot install gemini`", out)
        settings.parent.mkdir(parents=True)
        settings.write_text("{ not json")
        _, out, _ = self.run_cli("doctor")                       # unreadable settings
        self.assertIn("isn't pre-approved", out)
        settings.write_text(json.dumps({"permissions": {"allow": ["mcp(monid/*)"]}}))
        _, out, _ = self.run_cli("doctor", env=self.env(FAKE_AGY_NO_MONID="1"))  # rule, but no server
        self.assertIn("✓ agy installed\n", out)
        self.assertIn("! Monid isn't registered in Antigravity", out)

    def test_install_gemini_creates_agy_settings(self):
        self.run_cli("install", "gemini")
        settings = self.root / ".gemini" / "antigravity-cli" / "settings.json"
        self.assertEqual(json.loads(settings.read_text()), {"permissions": {"allow": ["mcp(monid/*)"]}})

    def test_mcp_subcommand_serves_monid_over_stdio(self):
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "monid_balance", "arguments": {}}}
        with mock.patch("sys.stdin", io.StringIO(json.dumps(call) + "\n")):
            code, out, err = self.run_cli("mcp")
        self.assertEqual(code, 0, err)
        reply = json.loads(out.splitlines()[0])
        self.assertEqual(json.loads(reply["result"]["content"][0]["text"])["balance"]["value"], 4.2)

    def test_doctor_live_asks_each_app(self):
        code, out, err = self.run_cli("doctor", "--live", env=self.env(FAKE_ANSWER="$4.20"))
        self.assertEqual(code, 0, err)
        self.assertIn("  ✓ 9.9.9 (Claude Code)\n", out)
        self.assertIn("Live check: claude", out)
        self.assertIn("Live check: gemini", out)
        self.assertEqual(out.count("✓ $4.20"), 2)

    def test_doctor_live_fails_when_an_app_fails(self):
        code, out, _ = self.run_cli("doctor", "--live", env=self.env(FAKE_FAIL="1"))
        self.assertEqual(code, 1)
        self.assertIn("✗ claude exited with code 3", out)

    def test_install_failure(self):
        code, out, _ = self.run_cli("install", env=self.env(FAKE_FAIL="1"))
        self.assertEqual(code, 1)
        self.assertIn("Registering Monid in gemini failed", out)

    def test_ask_exit_code_follows_the_answer(self):
        lines = json.dumps([{"type": "result", "subtype": "error_during_execution", "is_error": True, "errors": ["x"]}])
        code, out, _ = self.run_cli("ask", "hi", env=self.env(FAKE_LINES=lines))
        self.assertEqual(code, 1)
        self.assertIn("Claude Code stopped", out)

    def test_spent_ignores_entries_without_a_cost(self):
        runs = self.root / "runs"
        runs.mkdir()
        (runs / "ledger.jsonl").write_text(json.dumps({"session": "a", "costUsd": 0.25}) + "\n"
                                           + json.dumps({"session": "a", "status": "STOPPED"}) + "\n")
        _, out, _ = self.run_cli("spent")
        self.assertIn("total all time (2 runs): $0.25", out)

    def test_doctor_reports_problems(self):
        code, out, _ = self.run_cli("doctor", env=self.env(MONID_API_KEY=None, CLAUDE_BIN="/nope/claude",
                                                          FAKE_AGY_NO_MONID="1"))
        self.assertEqual(code, 1)
        self.assertIn("MONID_API_KEY is not set", out)
        self.assertIn("not installed", out)
        self.assertIn("run `monid-bot install gemini`", out)

    def test_doctor_bad_key(self):
        code, out, _ = self.run_cli("doctor", env=self.env(MONID_API_KEY="monid_live_wrong"))
        self.assertEqual(code, 1)
        self.assertIn("Invalid API key", out)

    def test_balance_and_budget_flag(self):
        code, out, _ = self.run_cli("balance")
        self.assertEqual((code, out.strip()), (0, "Monid balance $4.20  ·  held for running jobs $0.00"))
        self.run_cli("--budget", "0.5", "ask", "hi")
        self.assertEqual(read_records(self.record)[-1]["env"]["MONID_SESSION_BUDGET"], "0.5")


class PrinterTest(unittest.TestCase):
    def lines(self, *events, verbose=False, quiet=False):
        err = io.StringIO()
        printer = cli.Printer(quiet=quiet, verbose=verbose)
        with contextlib.redirect_stderr(err):
            for kind, data in events:
                printer(kind, data)
        return err.getvalue().splitlines()

    @staticmethod
    def end(result, is_error=False):
        return ("tool_end", {"content": json.dumps(result), "is_error": is_error})

    def test_status_lines(self):
        lines = self.lines(
            ("tool_start", {"name": "monid_discover", "arguments": {"query": "maps"}}),
            self.end({"query": "maps", "count": 3, "results": []}),
            ("tool_start", {"name": "monid_inspect", "arguments": {"provider": "pdl", "endpoint": "/x"}}),
            self.end({"howToCall": "...", "price": "0.003 USD per call"}),
            ("tool_start", {"name": "monid_run", "arguments": {"provider": "pdl", "endpoint": "/x"}}),
            self.end({"runId": "R1", "status": "COMPLETED", "costUsd": 0.003, "fullOutputSavedTo": "/r/R1.json"}),
            self.end({"runId": "R2", "status": "COMPLETED", "providerHttpStatus": 404, "costUsd": 0}),
            ("tool_start", {"name": "monid_get_run", "arguments": {"run_id": "R1"}}),
            ("tool_start", {"name": "monid_balance", "arguments": {}}),
            self.end({"balance": {"value": 1, "currency": "USD"}}),
            self.end({"error": "budget used up"}, is_error=True),
            ("tool_end", {"content": "not json", "is_error": True}),
            ("tool_end", {"content": "not json", "is_error": False}),
            ("tool_start", {"name": "read_file", "arguments": {"Path": "/a"}}),
            ("notice", {"message": "heads up"}),
        )
        self.assertEqual(lines, [
            "  → discover 'maps'",
            "    ← 3 endpoints",
            "  → inspect pdl /x",
            "    ← 0.003 USD per call",
            "  → run pdl /x",
            "    ← COMPLETED · $0.003 · saved /r/R1.json",
            "    ← COMPLETED · provider 404 · $0.00",
            "  → check run R1",
            "  → balance",
            "    ← balance $1.00",
            "    ✗ budget used up",
            "    ✗ not json",
            '  → read_file {"Path": "/a"}',
            "  ! heads up",
        ])

    def test_errors_and_non_ascii_arguments(self):
        lines = self.lines(self.end({"error": "nope"}, is_error=False),
                           ("tool_end", {"content": json.dumps({"message": "odd"}), "is_error": True}),
                           ("tool_start", {"name": "read_file", "arguments": {"Path": "/tmp/café"}}))
        self.assertEqual(lines, ["    ✗ nope", '    ✗ {"message": "odd"}', '  → read_file {"Path": "/tmp/café"}'])

    def test_run_lines_are_green_only_for_real_data(self):
        def color(**result):
            with mock.patch.object(cli, "_COLOR", True):
                return self.lines(self.end({"runId": "R", "costUsd": 0, **result}))[0][4:9]
        green, yellow = "\x1b[32m", "\x1b[33m"
        self.assertEqual(color(status="COMPLETED"), green)
        self.assertEqual(color(status="COMPLETED", providerHttpStatus=399), green)
        self.assertEqual(color(status="COMPLETED", providerHttpStatus=400), yellow)
        self.assertEqual(color(status="BLOCKED"), yellow)

    def test_quiet_and_verbose(self):
        start = ("tool_start", {"name": "monid_balance", "arguments": {}})
        self.assertEqual(self.lines(start, ("notice", {"message": "n"}), quiet=True), ["  ! n"])
        verbose = self.lines(self.end({"balance": {"value": 2}}), verbose=True)
        self.assertEqual(verbose, ["    ← balance $2.00", '    {"balance": {"value": 2}}'])


if __name__ == "__main__":
    unittest.main()
