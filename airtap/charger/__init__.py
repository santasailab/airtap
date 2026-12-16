"""Authenticated screen capture and input service."""

from pathlib import Path

PROTOCOL_VERSION = "1"

BOOT_CHOICE = Path('/boot/firmware/airtap/private.json')
CONFIG = Path('/etc/airtap')


def is_private(config=CONFIG, boot=BOOT_CHOICE):
    """A card flashed private, before or after `adopt` took the choice off the boot partition. Checking both
    leaves no moment on the first boot when the MCP service could start without it."""
    if (config / 'private').exists():
        return True
    try:
        return boot.exists()
    except PermissionError:
        return False  # The unprivileged runtime can always read the adopted /etc marker.


def mode():
    """Source installs are local. Signed images supply their own mode reader in firmware/connected."""
    return "local"
