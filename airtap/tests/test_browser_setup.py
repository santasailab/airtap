"""Run the same code that gets signed, under the actual installed import paths."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from firmware.export import export


class TestBrowserSetup(unittest.TestCase):
    def test_exported_setup(self):
        with tempfile.TemporaryDirectory() as directory:
            export(Path(directory))
            cases = Path(__file__).with_name('browser_setup_cases.py').resolve()
            child = subprocess.run([sys.executable, '-B', str(cases)], cwd=directory, capture_output=True, text=True,
                                   env={**os.environ, 'PYTHONPATH': directory})
            self.assertEqual(child.returncode, 0, child.stderr[-4000:])
