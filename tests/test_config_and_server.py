import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from monid_bot.config import DATA_DIR, Settings, load_config, load_dotenv, write_dotenv
from monid_bot.mcp_server import build_server


class DotenvTest(unittest.TestCase):
    def test_parsing(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / "x.env"
            env.write_text("\n".join([
                "# a comment", "", "not a pair", "PLAIN=1", "export EXPORTED=yes", 'DOUBLE="a b # c"',
                "SINGLE='q'", "TRAILING=value # note", "SPACED = 2 ", "EMPTY=", "# COMMENTED=1",
                'QUOTED_EMPTY=""', 'HALF="abc',
            ]))
            with mock.patch.dict(os.environ, {"PLAIN": "from-env"}, clear=True):
                loaded = load_dotenv(env)
                self.assertEqual(os.environ["PLAIN"], "from-env")  # the environment wins
            self.assertEqual(loaded, {"PLAIN": "1", "EXPORTED": "yes", "DOUBLE": "a b # c", "SINGLE": "q",
                                      "TRAILING": "value", "SPACED": "2", "EMPTY": "", "QUOTED_EMPTY": "",
                                      "HALF": '"abc'})
            with mock.patch.dict(os.environ, {"PLAIN": "from-env"}, clear=True):
                load_dotenv(env, override=True)
                self.assertEqual(os.environ["PLAIN"], "1")

    def test_write_dotenv_updates_in_place_and_creates_folders(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / "new" / "dir" / "config.env"
            write_dotenv(env, {"LLM": "claude"})
            env.write_text("# LLM=commented\nLLM=claude\nOTHER=1\n")
            write_dotenv(env, {"LLM": "gemini"})
            self.assertEqual(env.read_text(), "# LLM=commented\nLLM=gemini\nOTHER=1\n")

    def test_settings_defaults(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            s = Settings.from_env()
        self.assertEqual((s.llm, s.max_cost_per_run, s.session_budget, s.simple_schemas, s.run_timeout,
                          s.max_result_chars, s.turn_timeout, s.output_dir, s.monid_api_key),
                         ("claude", 0.10, 1.00, False, 300.0, 12000, 900.0, DATA_DIR / "runs", None))

    def test_load_config_reads_cwd_env_then_user_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env").write_text("A=local\n")
            user = root / "user.env"
            user.write_text("A=user\nB=user\n")
            with mock.patch.dict(os.environ, {}, clear=True), mock.patch("monid_bot.config.DEFAULT_ENV_FILE", user):
                cwd = os.getcwd()
                os.chdir(root)
                try:
                    read = load_config()
                finally:
                    os.chdir(cwd)
                self.assertEqual((os.environ["A"], os.environ["B"]), ("local", "user"))
            self.assertEqual([p.name for p in read], [".env", "user.env"])
            self.assertEqual(load_config(root / "missing.env"), [])


class BuildServerTest(unittest.TestCase):
    def test_settings_come_from_the_environment_and_env_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / "keys.env"
            key_file.write_text("MONID_API_KEY=monid_from_file\nMONID_SESSION_BUDGET=0.25\n")
            env = {"HOME": tmp, "XDG_CONFIG_HOME": tmp, "MONID_ENV_FILE": str(key_file),
                   "MONID_BOT_SESSION": "chat-1", "MONID_SIMPLE_SCHEMAS": "1"}
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch("monid_bot.config.DEFAULT_ENV_FILE", Path(tmp) / "none.env"):
                server = build_server()
        tb = server.toolbox
        self.assertEqual((tb.client.api_key, tb.session_id, tb.settings.session_budget), ("monid_from_file", "chat-1", 0.25))
        run = next(s for s in server.specs if s["name"] == "monid_run")
        self.assertEqual(run["parameters"]["properties"]["input"]["type"], "string")

    def test_each_server_gets_its_own_session_and_needs_a_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"HOME": tmp, "MONID_API_KEY": "k"}, clear=True), \
                    mock.patch("monid_bot.config.DEFAULT_ENV_FILE", Path(tmp) / "none.env"):
                a, b = build_server().toolbox, build_server().toolbox
            self.assertTrue(a.session_id.startswith("mcp-"))
            self.assertNotEqual(a.session_id, b.session_id)
            self.assertNotEqual(a.call_prefix, b.call_prefix)
            with mock.patch.dict(os.environ, {"HOME": tmp}, clear=True), \
                    mock.patch("monid_bot.config.DEFAULT_ENV_FILE", Path(tmp) / "none.env"):
                with self.assertRaises(SystemExit):
                    build_server()


if __name__ == "__main__":
    unittest.main()
