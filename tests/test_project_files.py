"""The files that let you open this folder in Claude Code or Antigravity and just ask."""

import json
import unittest
from pathlib import Path

from monid_bot.cli import _parser

ROOT = Path(__file__).resolve().parent.parent


class ProjectFilesTest(unittest.TestCase):
    def test_claude_code_starts_the_monid_server(self):
        server = json.loads((ROOT / ".mcp.json").read_text())["mcpServers"]["monid"]
        self.assertEqual((server["type"], server["command"]), ("stdio", "monid-bot"))
        self.assertEqual(_parser().parse_args(server["args"]).command, "mcp")

    def test_claude_code_pre_approves_monid_and_results(self):
        settings = json.loads((ROOT / ".claude" / "settings.json").read_text())
        self.assertEqual(settings["enabledMcpjsonServers"], ["monid"])
        self.assertIn("mcp__monid", settings["permissions"]["allow"])
        self.assertIn("Write(results/**)", settings["permissions"]["allow"])

    def test_both_apps_get_the_same_instructions(self):
        self.assertEqual((ROOT / "CLAUDE.md").read_text().strip(), "@AGENTS.md")
        agents = (ROOT / "AGENTS.md").read_text()
        for must in ("monid_discover", "monid_inspect", "monid_run", "results/"):
            self.assertIn(must, agents)
        self.assertIn("only works with LinkedIn", agents)
        self.assertIn("results/", (ROOT / ".gitignore").read_text().split())


if __name__ == "__main__":
    unittest.main()
