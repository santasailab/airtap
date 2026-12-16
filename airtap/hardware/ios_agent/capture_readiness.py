"""Check installed capture components against this runtime's signed release data."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat


REQUIREMENTS_PATH = 'airtap/hardware/ios_agent/native_capture_requirements.py'
REQUIREMENTS_PREFIX = b'NATIVE_CAPTURE_REQUIREMENTS = '
TARGETS = {'qvhSha256': Path('/usr/local/bin/qvh'),
           'usbResetSha256': Path('/usr/local/sbin/ios-agent-usb-reset')}


def _identity(details):
    return (details.st_dev, details.st_ino, details.st_size, details.st_mtime_ns,
            details.st_ctime_ns, details.st_uid, details.st_mode)


class NativeCaptureReadiness:
    """None for releases without this requirement; otherwise fail closed until complete.

    Native hashes are cached only while both protected files keep the same identity.
    Atomic replacement, changed permissions, or a rollback invalidates that result.
    """

    def __init__(self, release=None, *, targets=None, owner_uid=0):
        self.release = Path(release) if release is not None else Path(__file__).resolve().parents[3]
        self.targets = TARGETS if targets is None else targets
        self.owner_uid = owner_uid
        self._cache = None

    def _stat(self, path, executable=False):
        parent, details = path.parent.lstat(), path.lstat()
        if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != self.owner_uid or parent.st_mode & 0o022
                or not stat.S_ISREG(details.st_mode) or details.st_uid != self.owner_uid or details.st_mode & 0o022
                or executable and stat.S_IMODE(details.st_mode) != 0o755):
            raise ValueError('Capture component is not protected')
        return details

    def _read(self, path, maximum):
        details = self._stat(path)
        if details.st_size > maximum:
            raise ValueError('Capture metadata is too large')
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as file:
            if _identity(os.fstat(file.fileno())) != _identity(details):
                raise ValueError('Capture metadata changed')
            data = file.read(maximum + 1)
            if _identity(os.fstat(file.fileno())) != _identity(details) or len(data) > maximum:
                raise ValueError('Capture metadata changed')
        return data

    def _expected(self):
        manifest_path = self.release / 'manifest.json'
        if not manifest_path.exists() and not re.fullmatch(r'pi-[0-9a-f]{40}', self.release.name):
            return None  # An unpackaged developer runtime has no signed native payload.
        manifest = json.loads(self._read(manifest_path, 64 * 1024))
        if not isinstance(manifest, dict) or not isinstance(manifest.get('files'), dict):
            raise ValueError('Capture release manifest is invalid')
        record = manifest['files'].get(REQUIREMENTS_PATH)
        if record is None:
            return None  # Older signed releases do not claim this readiness contract.
        raw = self._read(self.release / REQUIREMENTS_PATH, 2048)
        if (not isinstance(record, dict) or record.get('size') != len(raw)
                or record.get('sha256') != hashlib.sha256(raw).hexdigest()
                or not raw.startswith(REQUIREMENTS_PREFIX) or not raw.endswith(b'\n')):
            raise ValueError('Capture requirements differ from the signed release')
        expected = json.loads(raw[len(REQUIREMENTS_PREFIX):-1])
        if (not isinstance(expected, dict) or set(expected) != {'schemaVersion', *TARGETS}
                or type(expected['schemaVersion']) is not int or expected['schemaVersion'] != 1
                or any(not isinstance(expected[key], str) or not re.fullmatch('[0-9a-f]{64}', expected[key]) for key in TARGETS)):
            raise ValueError('Capture requirements are invalid')
        return expected

    def __call__(self):
        try:
            expected = self._expected()
            if expected is None:
                return None
            snapshots = {key: _identity(self._stat(path, executable=True)) for key, path in self.targets.items()}
            cache_key = tuple((key, expected[key], snapshots[key]) for key in self.targets)
            cached = self._cache
            if cached is not None and cached[0] == cache_key:
                return cached[1]
            matches = True
            for key, path in self.targets.items():
                digest = hashlib.sha256()
                with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as file:
                    if _identity(os.fstat(file.fileno())) != snapshots[key]:
                        return False
                    for block in iter(lambda: file.read(1024 * 1024), b''):
                        digest.update(block)
                    if _identity(os.fstat(file.fileno())) != snapshots[key]:
                        return False
                matches = matches and digest.hexdigest() == expected[key]
            if any(_identity(self._stat(path, executable=True)) != snapshots[key] for key, path in self.targets.items()):
                return False
            self._cache = cache_key, matches
            return matches
        except (OSError, ValueError, TypeError, KeyError):
            return False
