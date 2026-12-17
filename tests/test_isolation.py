"""The test suite must never touch the real user's config, ledger or apps.

mutator runs every test against deliberately broken code; a mutant that ignored
--env-file once overwrote the real ~/.config/monid-bot/config.env this way.
"""

import os
import pwd
import shutil
import unittest
from pathlib import Path

from monid_bot import backends, config

REAL_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)


class IsolationTest(unittest.TestCase):
    def test_tests_run_in_a_throwaway_home(self):
        home = Path(os.environ["HOME"])
        self.assertNotEqual(home, REAL_HOME)
        for path in (config.DEFAULT_ENV_FILE, config.DATA_DIR, backends.DATA_DIR, Path.home()):
            self.assertTrue(path.is_relative_to(home), path)

    def test_tests_cannot_find_the_real_apps(self):
        self.assertIsNone(shutil.which("claude"))
        self.assertIsNone(shutil.which("agy"))
        self.assertNotIn("MONID_API_KEY", os.environ)


if __name__ == "__main__":
    unittest.main()
