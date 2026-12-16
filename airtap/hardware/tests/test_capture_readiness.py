"""Runtime activation alone must not release work before the native USB stage."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from airtap.hardware.ios_agent.capture_readiness import (
    NativeCaptureReadiness, REQUIREMENTS_PATH, REQUIREMENTS_PREFIX,
)


class CaptureReadinessTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.release = self.root / ('pi-' + 'a' * 40)
        self.release.mkdir()
        binaries = self.root / 'bin'
        binaries.mkdir()
        self.targets = {'qvhSha256': binaries / 'qvh', 'usbResetSha256': binaries / 'reset'}
        self.expected = {}
        for key, path in self.targets.items():
            data = ('new ' + key).encode()
            path.write_bytes(data)
            path.chmod(0o755)
            self.expected[key] = hashlib.sha256(data).hexdigest()
        self.metadata = self.release / REQUIREMENTS_PATH
        self.metadata.parent.mkdir(parents=True)
        self.write_metadata({'schemaVersion': 1, **self.expected})
        self.ready = NativeCaptureReadiness(self.release, targets=self.targets, owner_uid=os.getuid())

    def write_metadata(self, value):
        raw = REQUIREMENTS_PREFIX + json.dumps(value).encode() + b'\n'
        self.metadata.write_bytes(raw)
        self.metadata.chmod(0o644)
        (self.release / 'manifest.json').write_text(json.dumps({'files': {
            REQUIREMENTS_PATH: {'size': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()},
        }}))

    def test_staged_native_install_and_rollback_keep_work_waiting(self):
        qvh, helper = self.targets.values()
        new_qvh, new_helper = qvh.read_bytes(), helper.read_bytes()
        qvh.write_bytes(b'old qvh')
        helper.write_bytes(b'old helper')
        self.assertFalse(self.ready())
        helper.write_bytes(new_helper)
        self.assertFalse(self.ready())
        qvh.write_bytes(new_qvh)
        self.assertTrue(self.ready())
        qvh.write_bytes(b'old qvh')
        self.assertFalse(self.ready())

    def test_unchanged_protected_binaries_are_not_rehashed(self):
        self.assertTrue(self.ready())
        with patch('airtap.hardware.ios_agent.capture_readiness.os.open', wraps=os.open) as opened:
            self.assertTrue(self.ready())
        self.assertFalse(any(Path(call.args[0]) in self.targets.values() for call in opened.call_args_list))

    def test_atomic_replacement_and_permissions_invalidate_readiness(self):
        self.assertTrue(self.ready())
        qvh = self.targets['qvhSha256']
        replacement = qvh.with_suffix('.next')
        replacement.write_bytes(b'wrong qvh')
        replacement.chmod(0o755)
        replacement.replace(qvh)
        self.assertFalse(self.ready())
        qvh.write_bytes(b'new qvhSha256')
        self.assertTrue(self.ready())
        qvh.chmod(0o775)
        self.assertFalse(self.ready())

    def test_missing_or_untrusted_signed_metadata_blocks_work(self):
        self.metadata.write_bytes(b'changed metadata\n')
        self.assertFalse(self.ready())
        self.metadata.unlink()
        self.assertFalse(self.ready())
        self.write_metadata({'schemaVersion': 1, **self.expected, 'extra': True})
        self.assertFalse(self.ready())

    def test_symlinks_and_writable_directories_cannot_pass(self):
        helper = self.targets['usbResetSha256']
        copy = helper.with_suffix('.copy')
        copy.write_bytes(helper.read_bytes())
        copy.chmod(0o755)
        helper.unlink()
        helper.symlink_to(copy)
        self.assertFalse(self.ready())
        helper.unlink()
        copy.rename(helper)
        self.assertTrue(self.ready())
        helper.parent.chmod(0o777)
        self.assertFalse(self.ready())

    def test_older_release_without_requirement_is_not_a_readiness_claim(self):
        (self.release / 'manifest.json').write_text('{"files":{}}')
        self.assertIsNone(self.ready())
        (self.release / 'manifest.json').unlink()
        self.assertFalse(self.ready())
