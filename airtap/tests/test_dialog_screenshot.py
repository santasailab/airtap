"""Run the simulated USB and permission cases in the package layout installed chargers use."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from firmware.export import export


class TestDialogScreenshot(unittest.TestCase):
    def test_exported_charger(self):
        with tempfile.TemporaryDirectory() as directory:
            export(Path(directory))
            cases = Path(__file__).resolve().parent
            child = subprocess.run(
                [sys.executable, '-B', '-m', 'unittest', 'native_screenshot_cases', 'dialog_screenshot_cases'],
                cwd=directory, env={**os.environ, 'PYTHONPATH': str(cases)}, capture_output=True, text=True,
            )
            self.assertEqual(child.returncode, 0, child.stderr[-4000:])
