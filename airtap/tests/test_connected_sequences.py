"""The hosted client's sequence runner, exercised from the exported package installed chargers import."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from firmware.export import export


class ConnectedSequences(unittest.TestCase):
    def test_the_runner_and_its_capability_behave_under_the_exported_import_names(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            hashes = export(output)
            self.assertIn('device/supercharger_device/sequences.py', hashes)
            # Only the iPhone adapter offers a sequence, and the hosted client reads that through its granted runtime.
            subprocess.run([sys.executable, '-B', '-c', """
from device.supercharger_device import cloud_link, grants, ios_hardware, sequences
assert ios_hardware.IOSHardware.sequence_available is True
assert isinstance(grants.GrantedRuntime.sequence_available, property)
assert cloud_link.run_sequence is sequences.run_sequence
"""], cwd=output, check=True)
            cases = Path(__file__).with_name('connected_sequence_cases.py')
            result = subprocess.run([sys.executable, '-B', str(cases)], cwd=output, capture_output=True, text=True,
                                    env={**os.environ, 'PYTHONPATH': str(output)})
            self.assertEqual(result.returncode, 0, result.stderr[-3000:])


if __name__ == '__main__':
    unittest.main()
