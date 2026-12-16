"""One persistent choice per new installation, shared by setup and the runtime.

A missing directory is the old installation contract. New images create the
directory before enabling services. An empty directory permits Bluetooth setup
only. A network failure, power loss or update never enables a second controller.
"""
import os
from pathlib import Path
import stat
import tempfile

PROTOCOL_VERSION = "1"

BOOT_CHOICE = Path('/boot/firmware/supercharger/private.json')
CONFIG = Path('/etc/supercharger')
DIRECTORY = CONFIG / 'connection'


def mode(directory=DIRECTORY):
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return 'legacy'
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o022 or info.st_uid != 0:
        raise ValueError('Unsafe connection directory')
    path = directory / 'choice'
    try:
        details = path.lstat()
    except FileNotFoundError:
        return 'pending'
    if not stat.S_ISREG(details.st_mode) or details.st_mode & 0o022 or details.st_uid != 0 or details.st_size > 16:
        raise ValueError('Unsafe connection choice')
    value = path.read_text().strip()
    if value not in ('local', 'connected'):
        raise ValueError('Unknown connection choice')
    return value


def choose(requested, directory=DIRECTORY, *, exclusive=False):
    if requested not in ('local', 'connected'):
        raise ValueError('Unknown connection choice')
    current = mode(directory)
    if current == requested and not exclusive:
        return
    if current != 'pending':
        raise ValueError('This charger is already configured')
    # A local administrator and the first authenticated app grant may race.
    # A hard link publishes a complete file exactly once, without replacement.
    with tempfile.NamedTemporaryFile(dir=directory) as temp:
        temp.write((requested + '\n').encode())
        temp.flush()
        os.fchmod(temp.fileno(), 0o644)
        os.fsync(temp.fileno())
        try:
            os.link(temp.name, directory / 'choice')
        except FileExistsError:
            if exclusive or mode(directory) != requested:
                raise ValueError('Another setup already chose the connection') from None
        fd = os.open(directory, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def is_private(config=CONFIG, boot=BOOT_CHOICE):
    """A card flashed private, before or after `adopt` took the choice off the boot partition. Checking both
    leaves no moment on the first boot when the device service could start the cloud link."""
    choice = mode(config / 'connection')
    if choice != 'legacy':
        return choice == 'local'
    if (config / 'private').exists():
        return True
    try:
        return boot.exists()
    except PermissionError:
        return False  # The unprivileged runtime can always read the adopted /etc marker.
