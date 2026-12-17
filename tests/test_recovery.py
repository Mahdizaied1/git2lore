"""Check that one migration process owns a destination at a time."""

import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from git2lore.recovery import output_lock


class OutputLockTest(unittest.TestCase):
    def test_excludes_another_process_then_releases(self):
        with TemporaryDirectory(prefix="git2lore-lock-test-") as directory:
            script = """
import sys
from pathlib import Path
from git2lore.preflight import PreflightError
from git2lore.recovery import output_lock
try:
    with output_lock(Path(sys.argv[1])):
        pass
except PreflightError:
    raise SystemExit(3)
"""
            command = [sys.executable, "-B", "-c", script, directory]
            repository = Path(__file__).resolve().parents[1]
            with output_lock(Path(directory)):
                blocked = subprocess.run(command, cwd=repository, timeout=10)
                self.assertEqual(blocked.returncode, 3)
            released = subprocess.run(command, cwd=repository, timeout=10)
            self.assertEqual(released.returncode, 0)
