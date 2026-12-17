import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from monid_bot import cli
from monid_bot.config import load_dotenv, write_dotenv

from .fake_apps import mcp_command_json, prompts, read_records, write_fake_apps
from .fakes import GOOD_KEY, FakeMonid


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.apps = write_fake_apps(self.root / "bin")

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *argv, env=None):
        base = {"HOME": str(self.root), "XDG_CONFIG_HOME": str(self.root / "config"),
                "XDG_DATA_HOME": str(self.root / "data"), "PATH": os.environ.get("PATH", "")}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {**base, **(env or {})}, clear=True), \
                mock.patch("monid_bot.backends.DATA_DIR", self.root / "data" / "monid-bot"), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--env-file", str(self.root / "none.env"), *argv])
        return code, out.getvalue(), err.getvalue()

    def app_env(self, monid, **extra):
        return {"MONID_API_KEY": GOOD_KEY, "MONID_API_BASE": monid.url, "MONID_OUTPUT_DIR": str(self.root / "runs"),
                "CLAUDE_BIN": self.apps["claude"], "AGY_BIN": self.apps["agy"],
                "FAKE_RECORD": str(self.root / "record.jsonl"), "FAKE_MCP_COMMAND": mcp_command_json(), **extra}

    def test_usd_formatting(self):
        self.assertEqual(cli._usd(0), "$0.00")
        self.assertEqual(cli._usd(0.1), "$0.10")
        self.assertEqual(cli._usd(0.003), "$0.003")
        self.assertEqual(cli._usd(2.5), "$2.50")

    def test_missing_monid_key_is_explained(self):
        code, _, err = self.run_cli("ask", "hi")
        self.assertEqual(code, 2)
        self.assertIn("monid-bot setup", err)

    def test_dotenv_roundtrip(self):
        env = self.root / "x.env"
        env.write_text("# comment\nLLM=claude\nKEEP=1\n")
        write_dotenv(env, {"LLM": "gemini:gemini-4-neon-high", "MONID_API_KEY": "abc def"})
        text = env.read_text()
        self.assertIn("# comment", text)
        self.assertIn("LLM=gemini:gemini-4-neon-high", text)
        self.assertIn('MONID_API_KEY="abc def"', text)
        self.assertEqual(oct(env.stat().st_mode & 0o777), "0o600")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(load_dotenv(env)["MONID_API_KEY"], "abc def")
            self.assertEqual(os.environ["KEEP"], "1")

    def test_ask_with_claude_end_to_end(self):
        args = {"provider": "pdl", "endpoint": "/linkedin/company/enrich", "input": {"queryParams": {"website": "stripe.com"}}}
        with FakeMonid() as monid:
            env = self.app_env(monid, FAKE_TOOL="monid_run", FAKE_ARGS=json.dumps(args),
                               FAKE_ANSWER="Stripe has about 8000 employees.")
            code, out, err = self.run_cli("--llm", "claude:haiku", "ask", "How", "big", "is", "Stripe?", env=env)
            self.assertEqual(code, 0, err)
            self.assertEqual(out.strip(), "Stripe has about 8000 employees.")
            self.assertIn("run pdl /linkedin/company/enrich", err)
            self.assertIn("COMPLETED", err)
            self.assertIn("Monid spent: $0.003", err)
            self.assertEqual(read_records(self.root / "record.jsonl")[0]["argv"][-1], "haiku")
            code, out, _ = self.run_cli("spent", env=env)
            self.assertEqual(code, 0)
            self.assertIn("pdl /linkedin/company/enrich", out)
            self.assertIn("all time (1 runs): $0.003", out)

    def test_ask_with_gemini_and_cli_budget_flag(self):
        with FakeMonid() as monid:
            env = self.app_env(monid, LLM="gemini", FAKE_ANSWER="Your balance is $4.20.")
            code, out, err = self.run_cli("--max-cost", "0.02", "ask", "balance?", env=env)
            self.assertEqual(code, 0, err)
            self.assertEqual(out.strip(), "Your balance is $4.20.")
            self.assertNotIn("Monid spent", err)  # nothing paid, nothing to report
            record = prompts(read_records(self.root / "record.jsonl"))[0]
            self.assertEqual(record["app"], "agy")
            self.assertEqual(record["env"]["MONID_MAX_COST_PER_RUN"], "0.02")

    def test_app_error_exit_code(self):
        with FakeMonid() as monid:
            code, _, err = self.run_cli("ask", "hi", env=self.app_env(monid, FAKE_FAIL="1"))
        self.assertEqual(code, 1)
        self.assertIn("something went wrong", err)

    def test_doctor_without_live(self):
        with FakeMonid() as monid:
            code, out, _ = self.run_cli("doctor", env=self.app_env(monid))
        self.assertEqual(code, 0)
        self.assertIn("API key accepted", out)
        self.assertIn("Monid registered", out)


if __name__ == "__main__":
    unittest.main()
