"""Open the owner's phone passcode, which the app sealed to this charger's own key.

The app seals the passcode before it leaves the phone. The backend keeps only
that sealed copy, which it cannot open, and hands it over for one unlock. The
Pi opens it in memory, types it and drops it. Nothing here writes the passcode.
The private key never leaves this file.
"""

import base64
import os
import re
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

INFO = b"supercharger-phone-passcode-v1:"
# Printable ASCII without spaces: what the US keyboard driver can type into the passcode field.
PASSCODE = re.compile(r"[\x21-\x7e]{4,32}")
# An app's username or password from the Vault: sealed the same way, under its own label, so neither
# kind of copy opens as the other , so neither opens as the other.
SECRET_INFO = b"supercharger-app-secret-v1:"
SECRET_MOST = 128
# Printable ASCII, spaces included: what the US keyboard driver can type into an app's field.
SECRET = re.compile(r"[\x20-\x7e]{1,%d}" % SECRET_MOST)


class UnlockUnavailable(ValueError):
    """The sealed passcode cannot be opened here; the owner must enter it again."""


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _raw(value, low: int, high: int) -> bytes:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", value):
        raise UnlockUnavailable("Sealed passcode is malformed")
    try:
        raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except ValueError:
        raise UnlockUnavailable("Sealed passcode is malformed") from None
    if b64url(raw) != value or not low <= len(raw) <= high:
        raise UnlockUnavailable("Sealed passcode is malformed")
    return raw


class UnlockKey:
    def __init__(self, path: Path):
        path = Path(path)
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            raw = X25519PrivateKey.generate().private_bytes_raw()
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            try:
                os.write(descriptor, raw)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        else:
            try:
                if os.fstat(descriptor).st_mode & 0o077:
                    raise ValueError("The unlock key must be private to the charger service")
                raw = os.read(descriptor, 33)
            finally:
                os.close(descriptor)
        if len(raw) != 32:
            raise ValueError("The unlock key file is damaged")
        self._key = X25519PrivateKey.from_private_bytes(raw)
        self._public = self._key.public_key().public_bytes_raw()
        self.public = b64url(self._public)

    def open(self, sealed, device_id: str) -> str:
        passcode = self._open(sealed, device_id, INFO, 4, 32)
        if not PASSCODE.fullmatch(passcode):
            raise UnlockUnavailable("The passcode has characters the charger cannot type")
        return passcode

    def open_secret(self, sealed, device_id: str) -> str:
        """An app's saved username or password, opened in memory for one input and dropped after it."""
        secret = self._open(sealed, device_id, SECRET_INFO, 1, SECRET_MOST)
        if not SECRET.fullmatch(secret):
            raise UnlockUnavailable("The saved password has characters the charger cannot type")
        return secret

    def _open(self, sealed, device_id: str, info: bytes, low: int, high: int) -> str:
        if (not isinstance(sealed, dict) or set(sealed) != {"v", "key", "epk", "nonce", "ct"}
                or type(sealed["v"]) is not int or sealed["v"] != 1):
            raise UnlockUnavailable("Sealed passcode is malformed")
        if sealed["key"] != self.public:
            raise UnlockUnavailable("The passcode was sealed for another charger key")
        epk, nonce = _raw(sealed["epk"], 32, 32), _raw(sealed["nonce"], 12, 12)
        ciphertext = _raw(sealed["ct"], low + 16, high + 16)
        try:
            shared = self._key.exchange(X25519PublicKey.from_public_bytes(epk))
        except ValueError:
            raise UnlockUnavailable("Sealed passcode is malformed") from None
        key = HKDF(hashes.SHA256(), 32, salt=epk + self._public, info=info + device_id.encode("utf-8")).derive(shared)
        try:
            return ChaCha20Poly1305(key).decrypt(nonce, ciphertext, None).decode("ascii")
        except (InvalidTag, UnicodeDecodeError):
            raise UnlockUnavailable("The passcode could not be opened") from None


def load_unlock_key(path: Path):
    """A damaged key turns unlocking off rather than stopping the whole charger link."""
    try:
        return UnlockKey(path)
    except (OSError, ValueError):
        return None
