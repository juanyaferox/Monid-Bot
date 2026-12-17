"""Isolate the whole test run from the real user before monid_bot is imported.

monid_bot reads its config and data paths at import time. Pointing HOME, the
XDG folders and PATH at a throwaway directory here means no test, and no mutant
that mutator runs against broken code, can write the real
~/.config/monid-bot/config.env, the real ledger, or start the real claude/agy.
Subprocesses inherit the same environment.
"""

import atexit
import os
import shutil
import tempfile

_home = tempfile.mkdtemp(prefix="monid-bot-tests-")
atexit.register(shutil.rmtree, _home, ignore_errors=True)
os.environ.update({
    "HOME": _home,
    "XDG_CONFIG_HOME": os.path.join(_home, ".config"),
    "XDG_DATA_HOME": os.path.join(_home, ".local", "share"),
    "PATH": "/usr/bin:/bin",  # the real claude and agy live elsewhere (e.g. ~/.local/bin)
})
for _var in ("MONID_API_KEY", "MONID_API_BASE", "MONID_ENV_FILE", "MONID_OUTPUT_DIR", "MONID_BOT_SESSION",
             "LLM", "CLAUDE_BIN", "AGY_BIN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "GEMINI_API_KEY",
             "GOOGLE_API_KEY"):
    os.environ.pop(_var, None)
