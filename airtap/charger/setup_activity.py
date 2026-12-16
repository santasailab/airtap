"""Serialize privileged setup with the root OTA maintenance gate."""

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat

from .maintenance import maintenance_state
from .setup_protocol import SetupError


ACTIVITY_LOCK = Path("/run/airtap-update/activity.lock")


@contextmanager
def setup_activity(path=ACTIVITY_LOCK, *, owner_uid=0, maintenance=maintenance_state):
    def idle():
        try:
            if maintenance() is not None:
                raise ValueError()
        except (OSError, ValueError):
            raise SetupError("updating", "Wait for the charger update to finish.") from None

    idle()
    path = Path(path)
    descriptor = None
    try:
        if not path.parent.exists():
            path.parent.mkdir(mode=0o755, parents=True)
            path.parent.chmod(0o755)
        directory = path.parent.lstat()
        if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != owner_uid
                or directory.st_mode & 0o777 != 0o755):
            raise ValueError()
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        details = os.fstat(descriptor)
        if (not stat.S_ISREG(details.st_mode) or details.st_uid != owner_uid
                or details.st_mode & 0o777 != 0o600 or details.st_nlink != 1):
            raise ValueError()
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SetupError("busy", "Wait for the current charger operation to finish.") from None
        idle()
        yield
    except (OSError, ValueError):
        raise SetupError("setup_unavailable", "Restart the charger and try setup again.") from None
    finally:
        if descriptor is not None:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)
