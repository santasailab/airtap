"""A root-owned, expiring local update gate. It never grants phone permissions."""

import json
import math
from pathlib import Path
import stat
import time

MAINTENANCE_PATH = Path('/run/airtap-update/maintenance.json')


def maintenance_state(path=MAINTENANCE_PATH, now=None, owner=0):
    path = Path(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    parent = path.parent.lstat()
    if (not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
            or stat.S_ISLNK(parent.st_mode) or info.st_uid != owner or parent.st_uid != owner
            or info.st_mode & 0o022 or parent.st_mode & 0o022 or info.st_size > 2048):
        raise ValueError('Invalid local maintenance gate')
    value = json.loads(path.read_text())
    if (not isinstance(value, dict) or set(value) not in ({'maintenanceToken', 'expiresAt'}, {'maintenanceToken', 'expiresAt', 'recoveryRequired'})
            or ('recoveryRequired' in value and value['recoveryRequired'] is not True)
            or not isinstance(value['maintenanceToken'], str) or not 20 <= len(value['maintenanceToken']) <= 256
            or not isinstance(value['expiresAt'], (int, float)) or isinstance(value['expiresAt'], bool)
            or not math.isfinite(value['expiresAt'])):
        raise ValueError('Invalid local maintenance gate')
    current = time.time() if now is None else now
    if value['expiresAt'] <= current and not value.get('recoveryRequired'):
        return None
    if value['expiresAt'] > current + 600:
        raise ValueError('Local maintenance gate exceeds its lifetime')
    return value


def maintenance_active():
    try:
        return maintenance_state() is not None
    except (OSError, ValueError):
        return True
