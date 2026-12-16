"""Unlock the iPhone with a passcode kept on this Pi: the `airtap_unlock` and `airtap_save_passcode` tools.

For example, Claude looks at the phone and sees the Lock Screen. It calls airtap_unlock with opening "swipe_up". The
Pi wakes the phone, swipes up and photographs the passcode screen. The first time, it hands that picture back
("needs_entry"); Claude marks where the empty passcode field is and calls again with that entry. The Pi types the
saved passcode, never showing it to Claude, and remembers how this passcode screen looks, so later unlocks need no
entry. This is the hosted AirTap service's unlock, with the Pi doing the server's part.

Where the passcode comes from:
- saved on the Pi (`sudo airtap passcode`, the setup page, or airtap_save_passcode). It is sealed to the Pi's own
  unlock key (unlock.UnlockKey) in passcode.json; both files are private to the `airtap` account;
- or given for one unlock in `passcode` by the person through their AI, typed once and not kept.

At most two passcodes are typed in one use (MAX_PASSCODES). Further uses can still trigger an iOS lockout.

The caller says where the passcode field is, so the charger cannot know that it is one. Three rules keep a saved
passcode from being typed where the caller could read it:
- it is typed only while the phone itself says it is locked (phone_locked), so never into an app on an open phone;
- once it was typed, no picture of the screen leaves until the phone says it opened (LocalUnlock.holding);
- a passcode screen is remembered only from an unlock the phone confirmed.
A locked phone still has other text boxes (a message reply, search). THREAT_MODEL.md says what that leaves.
"""
import base64
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import time
import uuid

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from airtap.hardware.ios_agent.identity import phone_id
from .adapters import UnlockEntryChanged
from .runtime import InvalidRequest
from .unlock import INFO, PASSCODE, UnlockKey, UnlockUnavailable, b64url
from .unlock_profiles import valid_entry_evidence

LOCAL = "airtap-local"  # the sealing's device label: the key itself is this Pi's own
OWNER = "owner"  # one person per local charger
MAX_PASSCODES = 2
MAX_TRIES = 3  # preparing again after the screen changed under the charger before it typed
OPEN_POLLS, OPEN_POLL_SECONDS = 8, 0.5  # how long a typed passcode is given to open the phone
OPENINGS = ("swipe_up", "home", "already_ready")
SUBMISSIONS = ("auto", "return", "tap")
INVALID = "An iPhone passcode is 4 to 32 letters, numbers or symbols, with no spaces."


def phone_locked(serial, run=subprocess.run):
    """What the bound iPhone says over USB: True while it is locked, False while it is open, None when it gave no
    clear answer (off the cable, not trusted, no tool). Only True lets a saved passcode be typed."""
    serial = (serial or "").replace("-", "")
    if not serial.isalnum():
        return None
    # usbmuxd names a phone by its USB serial, with a dash after the first eight characters of the 24-character form.
    udid = serial[:8].upper() + "-" + serial[8:].upper() if len(serial) == 24 else serial.lower()
    try:
        done = run([os.environ.get("IDEVICEINFO_BIN", "ideviceinfo"), "-u", udid, "-k", "PasswordProtected"],
                   stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return {"true": True, "false": False}.get(done.stdout.strip()) if done.returncode == 0 else None


def seal(passcode: str, public: str, device: str = LOCAL) -> dict:
    """The passcode sealed to an unlock key's public half, in the form UnlockKey.open reads."""
    if not PASSCODE.fullmatch(passcode):
        raise ValueError(INVALID)
    raw = base64.urlsafe_b64decode(public + "=" * (-len(public) % 4))
    ephemeral = X25519PrivateKey.generate()
    epk = ephemeral.public_key().public_bytes_raw()
    shared = ephemeral.exchange(X25519PublicKey.from_public_bytes(raw))
    key = HKDF(hashes.SHA256(), 32, salt=epk + raw, info=INFO + device.encode("utf-8")).derive(shared)
    nonce = secrets.token_bytes(12)
    return {"v": 1, "key": public, "epk": b64url(epk), "nonce": b64url(nonce),
            "ct": b64url(ChaCha20Poly1305(key).encrypt(nonce, passcode.encode("ascii"), None))}


def _private_write(path: Path, value, owner=None) -> None:
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".")
    try:
        with os.fdopen(descriptor, "w") as file:
            json.dump(value, file)
            file.flush()
            if owner is not None:
                os.fchown(file.fileno(), *owner)
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


class _PhoneRecord:
    """A real installation must have a binding. None denotes a simulated phone."""

    def __init__(self, state_dir, name, serial):
        self.state_dir = Path(state_dir)
        self.path = self.state_dir / name
        self.scope = LOCAL if serial is None else (LOCAL + ":" + phone_id(serial) if serial else "")

    def _load(self):
        if not self.scope:
            return None
        try:
            record = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return None
        # Older records had no phone identity. Never assign one to whoever plugs in next.
        if isinstance(record, dict) and record.get("scope") == self.scope:
            return record.get("value")
        return None

    def _save(self, value, owner=None):
        if not self.scope:
            raise ValueError("Pair an iPhone before saving its passcode.")
        _private_write(self.path, {"scope": self.scope, "value": value}, owner)

    def forget(self):
        self.path.unlink(missing_ok=True)


class PasscodeStore(_PhoneRecord):
    """Bind the ciphertext to the paired iPhone as well as this Pi's key."""

    def __init__(self, state_dir, owner=None, *, serial=None):
        super().__init__(state_dir, "passcode.json", serial)
        self.owner = owner

    def _key(self):
        path = self.state_dir / "unlock-key"
        created = not path.exists()
        key = UnlockKey(path)
        if created and self.owner is not None:
            # `sudo airtap passcode` runs as root in the runtime account's folder: hand over the key file itself,
            # never a link put in its place.
            os.chown(path, *self.owner, follow_symlinks=False)
        return key

    def saved(self) -> bool:
        return self._load() is not None

    def save(self, passcode: str) -> None:
        self._save(seal(passcode, self._key().public, self.scope), self.owner)

    def open(self) -> str:
        """In memory, for one unlock."""
        sealed = self._load()
        if sealed is None:
            raise UnlockUnavailable("No passcode is saved for this phone")
        return self._key().open(sealed, self.scope)


class RecipeStore(_PhoneRecord):
    """The unlock method learned from this iPhone's passcode screen."""

    def __init__(self, state_dir, *, serial=None):
        super().__init__(state_dir, "unlock-recipe.json", serial)

    def load(self):
        return self._load()

    def save(self, recipe):
        self._save(recipe)


def _entry(value):
    """The `entry` argument as the runtime's evidence and submission, or None when it is not one."""
    if not isinstance(value, dict) or value.get("submission") not in SUBMISSIONS:
        return None
    return {"field": value.get("field"), "button": value.get("button")}, value["submission"]


class LocalUnlock:
    """The hosted service's unlock steps, run here (runtime.prepare_unlock, commit_unlock, confirm_unlock)."""

    def __init__(self, runtime, passcodes: PasscodeStore, recipes: RecipeStore, ready=lambda: None,
                 attachment=lambda: None, admission=None, locked=lambda: None, sleep=time.sleep):
        self.admission = {"admission": admission} if admission else {}
        self.runtime, self.passcodes, self.recipes = runtime, passcodes, recipes
        self.ready, self.attachment = ready, attachment
        self.locked, self.sleep = locked, sleep  # phone_locked for the bound phone; no answer types no saved passcode
        self._held = False
        self.released()

    def released(self):
        """The phone was given back: a new use may type passcodes again. Pictures held back stay held."""
        self.session, self.typed = str(uuid.uuid4()), 0

    def holding(self) -> bool:
        """Whether pictures of the screen stay on the charger: a saved passcode was typed and the phone has not
        said it opened, so the passcode may be showing in whatever box the caller marked."""
        if self._held and self.locked() is False:
            self._held = False
        return self._held

    def _opened(self) -> bool:
        """Whether the phone says it opened, asked for a few seconds after a passcode went in."""
        for _ in range(OPEN_POLLS):
            if self.locked() is False:
                return True
            self.sleep(OPEN_POLL_SECONDS)
        return False

    def save(self, passcode) -> dict:
        if not isinstance(passcode, str) or not PASSCODE.fullmatch(passcode):
            return {"status": "invalid_passcode", "message": INVALID + " Ask the person for it again."}
        try:
            self.passcodes.save(passcode)
        except ValueError as error:
            return {"status": "invalid_passcode", "message": str(error)}
        self.recipes.forget()  # a new passcode may come with a new screen; the next unlock measures it again
        return {"status": "saved", "message": "The passcode is saved on the charger, sealed to its own key. From now "
                "on call airtap_unlock without passcode. Do not keep it, repeat it back or write it down."}

    def unlock(self, opening, entry=None, passcode=None):
        """{status, message} and, for needs_entry, the observation of the passcode screen."""
        if opening not in OPENINGS:
            raise InvalidRequest("opening must be swipe_up, home or already_ready, as the last look shows the phone")
        if self.typed >= MAX_PASSCODES:
            return {"status": "stopped", "message": "Two passcodes were already typed since the phone was taken, so "
                    "AirTap will not type another: iOS locks the phone out after a few wrong ones. Ask the person to "
                    "unlock it on the phone, then look again."}
        given = passcode is not None
        if given and (not isinstance(passcode, str) or not PASSCODE.fullmatch(passcode)):
            return {"status": "invalid_passcode", "message": INVALID + " Ask the person for it again."}
        if not given and not self.passcodes.saved():
            return {"status": "needs_passcode", "message": "No passcode is saved on this charger. Ask the person to "
                    "save it (sudo airtap passcode on the Pi, or the setup page), or to give it to you for this "
                    "unlock: then call airtap_unlock again with it in passcode. Never repeat it back or write it down."}
        if not callable(getattr(self.runtime.inputs, "prepare_unlock", None)):
            return {"status": "unavailable", "message": "This charger cannot type a passcode. Ask the person to "
                    "unlock the iPhone themselves."}
        if not given and self.locked() is not True:  # asked before the phone is touched, and again before typing
            return dict(NOT_LOCKED)
        self.ready()
        try:
            self.runtime.keepalive(**self.admission)  # a Shift press that types nothing wakes a dark screen
        except Exception:  # noqa: BLE001 - an awake phone needs none
            pass
        binding = (self.session, OWNER, "assist", self.attachment())
        recipe = self.recipes.load()
        outcome = "entry_changed"
        for _ in range(MAX_TRIES):
            options = {"entry_evidence": True, **({"recipe": recipe} if recipe is not None else {})}
            prepared = self.runtime.prepare_unlock(opening, binding, **options, **self.admission)
            known = prepared.get("knownEntry")
            observation = prepared["observation"]
            parsed = _entry(entry)
            if known:
                submission, evidence = known["submission"], None
            elif parsed and valid_entry_evidence(parsed[0], parsed[1], observation["width"], observation["height"]):
                (evidence, submission) = parsed
            elif self.holding():
                return {"status": "held", "message": HELD}
            else:
                return {"status": "needs_entry", "observation": observation, "message": NEEDS_ENTRY}
            if not given and self.locked() is not True:
                return dict(NOT_LOCKED)
            try:
                code = passcode if given else self.passcodes.open()
            except UnlockUnavailable:
                return {"status": "needs_passcode", "message": "The saved passcode could not be opened on this "
                        "charger. Ask the person to save it again, or to give it to you for this unlock."}
            try:
                attempted = self.runtime.commit_unlock(code, prepared["referenceId"], binding, submission, **self.admission,
                                                       **({"evidence": evidence} if evidence is not None else {}))
            except UnlockEntryChanged:
                outcome = "entry_changed"
                continue
            finally:
                code = None
            if not attempted:
                outcome = "not_attempted"
                continue
            self.typed += 1
            opened = self._opened()
            if not given and not opened:
                self._held = True
            if not known and opened:
                learned = self.runtime.confirm_unlock(prepared["referenceId"], binding, **self.admission)
                if learned:
                    self.recipes.save(learned)
            left = MAX_PASSCODES - self.typed
            if not given:
                return {"status": "typed", "opened": opened, "triesLeft": left, "message": OPENED if opened else
                        HELD + (" To try once more, call airtap_unlock again with the same opening"
                                + ("" if known else " and entry") + "." if left else "")}
            refused = ("ask the person to check it, then call airtap_unlock with it again." if given else
                       "the saved passcode may be out of date: ask the person for it.") if left else \
                "ask the person to unlock it on the phone."
            return {"status": "typed", "triesLeft": left, "message": "The passcode was typed. Look again with "
                    "airtap_observe. If the iPhone opened, go on" + ("; you may offer to save the passcode with "
                    "airtap_save_passcode" if given else "") + ". If the empty passcode screen is back or it says the "
                    "passcode was wrong, it was refused: " + refused}
        return {"status": "not_typed", "message": "The screen kept changing before the charger could type, so nothing "
                "was typed (" + outcome + "). Look again with airtap_observe. If the phone is still locked, call "
                "airtap_unlock again with the opening the new look shows."}


NOT_LOCKED = {"status": "not_locked", "message": "The iPhone does not say it is locked, so the charger did not type "
              "the saved passcode: it is typed only to open a locked phone. Look again with airtap_observe. If the "
              "phone is locked and this repeats, ask the person to unlock it on the phone."}
OPENED = "The saved passcode was typed and the iPhone opened. Look again with airtap_observe and go on."
HELD = ("The saved passcode was typed and the iPhone has not opened. The charger sends no picture of its screen "
        "until it has. Ask the person to unlock it on the phone; the saved passcode may be out of date.")

NEEDS_ENTRY = ("This picture is the charger's view of the passcode screen. Measure the empty passcode field on it, in "
               "its own pixels, and call airtap_unlock again with the same opening and entry: field {left, top, right, "
               "bottom} around the empty field; submission auto when the phone opens by itself after the last digit "
               "(a number pad), return when the passcode is sent with the keyboard's return key, or tap when an OK or "
               "Done button sends it, with button {x, y} at its centre. Later unlocks of this phone need no entry.")

UNLOCK_TOOL = {
    "name": "airtap_unlock",
    "description": "Unlock the iPhone when a look shows the Lock Screen, a passcode screen or a black screen. Do not "
                   "swipe it open yourself: pass opening as the look shows it: swipe_up when it opens by swiping up "
                   "(Face ID), home when it asks for the Home button, already_ready when the passcode screen already "
                   "shows. AirTap wakes the phone, opens it that way and types the passcode saved on the charger, "
                   "which you never see. If it answers needs_entry, its screen is the charger's picture of the passcode screen: "
                   "measure entry on it as its message says and call again with the same opening and entry. If it "
                   "answers needs_passcode, its message says what to do. A passcode the person gives you, passed in "
                   "passcode, is typed once and not kept. Use the same workId as the look. After it answers, look "
                   "again with airtap_observe.",
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["opening"],
        "properties": {
            "opening": {"type": "string", "enum": list(OPENINGS)},
            "passcode": {"type": "string", "maxLength": 64},
            "entry": {"type": "object", "additionalProperties": False, "required": ["field", "submission"],
                      "properties": {
                          "field": {"type": "object", "additionalProperties": False,
                                    "required": ["left", "top", "right", "bottom"],
                                    "properties": {name: {"type": "integer", "minimum": 0}
                                                   for name in ("left", "top", "right", "bottom")}},
                          "submission": {"type": "string", "enum": list(SUBMISSIONS)},
                          "button": {"type": "object", "additionalProperties": False, "required": ["x", "y"],
                                     "properties": {"x": {"type": "integer", "minimum": 0},
                                                    "y": {"type": "integer", "minimum": 0}}}}}}},
    "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
}

SAVE_PASSCODE_TOOL = {
    "name": "airtap_save_passcode",
    "description": "Save on the charger an iPhone passcode the person gave you, only after it opened the phone and the "
                   "person agreed to keep it. The charger seals it to its own key, and airtap_unlock then types it "
                   "without passcode, so they never need to give it to you again.",
    "inputSchema": {"type": "object", "additionalProperties": False, "required": ["passcode"],
                    "properties": {"passcode": {"type": "string", "maxLength": 64}}},
    "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
}
