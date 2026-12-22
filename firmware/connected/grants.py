"""Short-lived cloud task permissions above the canonical device runtime."""

import base64
import hashlib
import hmac
import json
import math
import os
import re
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Callable, Optional

from .adapters import UnlockEntryChanged
from .phone_use import PhoneUseMonitor
from .runtime import InvalidRequest, validate_command
from .screen_comparison import screen_check_applies
from .unlock_profiles import valid_entry_evidence
from .saved_secrets import COPY_ID
from .server import validate_token
from .setup_protocol import CLOCK_SKEW_SECONDS


class PhoneUseHold(RuntimeError):
    """A resumable hold, separate from a refused permission."""


class GrantDenied(InvalidRequest):
    """The cloud request has no current permission to use this phone."""


class ClockNotReady(GrantDenied):
    """A freshly issued permission is ahead of the charger's clock."""

    def __init__(self):
        super().__init__('Task permission is expired or outside its allowed lifetime')


def is_look_action(action: Any) -> bool:
    """Looking around may move through the phone but never enters text or confirms with a key.

    Mirrors isLookAction in the hosted service's device contract.
    """
    kind = action.get("kind") if isinstance(action, dict) else None
    return kind in {"tap", "scroll", "wait"} or (kind == "key" and action.get("key") in {"HOME", "ESC"})


def valid_unlock_payload(payload):
    """The link and grant boundary accept the same unlock messages."""
    if not isinstance(payload, dict):
        return False
    keys = set(payload)
    if keys == {'sealed'}:
        return True  # the grant handler refuses legacy blind entry
    phase = payload.get('phase')
    if phase == 'prepare':
        # `recipe`: how this owner's phone opened last time, kept by the backend; checked when used (UnlockProfiles.parse).
        return (keys - {'recipe'} in ({'phase', 'method'}, {'phase', 'method', 'entryEvidence'})
                and isinstance(payload.get('recipe', {}), dict)
                and payload.get('entryEvidence', True) is True
                and payload.get('method') in ('already_ready', 'swipe_up', 'home'))
    if not isinstance(payload.get('referenceId'), str) or not 1 <= len(payload['referenceId']) <= 200:
        return False
    if phase == 'confirm':
        return keys == {'phase', 'referenceId'}
    # `sealed`: a passcode the person entered for this one unlock. `saved`: the id of the copy this charger keeps.
    source = keys & {'sealed', 'saved'}
    return (phase == 'commit' and len(source) == 1 and keys - {'evidence'} == {'phase', 'referenceId', 'submission'} | source
            and ('saved' not in payload or (isinstance(payload['saved'], str) and COPY_ID.fullmatch(payload['saved']) is not None))
            and payload['submission'] in ('auto', 'return', 'tap')
            and ('evidence' not in payload or valid_entry_evidence(payload['evidence'], payload['submission'])))


def session_identity(value: Any) -> dict:
    if not isinstance(value, dict) or set(value) != {"id", "userId", "mode"}:
        raise GrantDenied("A session must contain id, userId, and mode")
    if any(not isinstance(value[key], str) or not 1 <= len(value[key]) <= 256 for key in ("id", "userId")):
        raise GrantDenied("Session identifiers are invalid")
    if not isinstance(value["mode"], str) or value["mode"] not in {"learn", "assist", "explore"}:
        raise GrantDenied("Session mode is invalid")
    return dict(value)


def _json(raw: bytes) -> Any:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise GrantDenied("Duplicate permission field")
            result[key] = value
        return result
    try:
        return json.loads(raw, object_pairs_hook=unique,
                          parse_constant=lambda _: (_ for _ in ()).throw(GrantDenied("Invalid permission number")))
    except (ValueError, UnicodeError):
        raise GrantDenied("Malformed task permission") from None


def _decode(value: str) -> bytes:
    try:
        if not value or "=" in value:
            raise ValueError()
        raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
        if base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != value:
            raise ValueError()
        return raw
    except (ValueError, UnicodeError):
        raise GrantDenied("Malformed task permission") from None


class GrantVerifier:
    def __init__(self, token: str, device_id: str, clock: Callable[[], float] = time.time):
        validate_token(token)
        if not isinstance(device_id, str) or not 1 <= len(device_id) <= 256:
            raise ValueError("Device ID is required")
        self.device_id, self.clock = device_id, clock
        self.key = hmac.new(token.encode("utf-8"), b"supercharger-device-grants-v1", hashlib.sha256).digest()

    def verify(self, token: str, session: dict, attachment_id: Optional[str], operation: str) -> dict:
        session = session_identity(session)
        if operation not in {"observe", "apps", "shared-documents", "dialog-screenshot", "execute", "close", "unlock", "prepare-controls", "wake", "keepalive"}:
            raise GrantDenied("Unsupported permission operation")
        if not isinstance(token, str) or len(token) > 8192:
            raise GrantDenied("Malformed task permission")
        parts = token.split(".")
        if len(parts) != 3:
            raise GrantDenied("Malformed task permission")
        header, claims = _json(_decode(parts[0])), _json(_decode(parts[1]))
        signature = _decode(parts[2])
        expected = hmac.new(self.key, (parts[0] + "." + parts[1]).encode("ascii"), hashlib.sha256).digest()
        if not hmac.compare_digest(signature, expected) or header != {"alg": "HS256", "typ": "JWT"}:
            raise GrantDenied("Invalid task permission signature or algorithm")
        fields = {"iss", "aud", "userId", "sessionId", "attachmentId", "mode", "iat", "exp"}
        if operation == "dialog-screenshot":
            fields.add("dialogScreenshot")
            if session["mode"] != "assist":
                raise GrantDenied("Only a requested task can take a screenshot")
        if operation == "shared-documents":
            fields.add("documentRead")
            if session["mode"] != "learn":
                raise GrantDenied("Document reading requires a read-only session")
        if not isinstance(claims, dict) or set(claims) != fields:
            raise GrantDenied("Invalid task permission fields")
        if claims["iss"] != "supercharger" or claims["aud"] != self.device_id:
            raise GrantDenied("Task permission belongs to another device")
        if any(claims[key] != session[session_key] for key, session_key in
               (("userId", "userId"), ("sessionId", "id"), ("mode", "mode"))):
            raise GrantDenied("Task permission belongs to another session")
        if not isinstance(claims["attachmentId"], str) or not 1 <= len(claims["attachmentId"]) <= 512:
            raise GrantDenied("Task permission has no phone attachment")
        issued, expiry, now = claims["iat"], claims["exp"], self.clock()
        lifetime = {"wake": 40, "dialog-screenshot": 30}.get(operation, 120)
        if (type(issued) is not int or type(expiry) is not int or not math.isfinite(now)
                or not 0 < expiry - issued <= lifetime
                or now >= expiry):
            raise GrantDenied("Task permission is expired or outside its allowed lifetime")
        if operation != "close" and (attachment_id is None or claims["attachmentId"] != attachment_id):
            raise GrantDenied("Task permission belongs to an ended phone attachment")
        if issued > now + CLOCK_SKEW_SECONDS:
            raise ClockNotReady()
        if operation in {"execute", "prepare-controls"} and session["mode"] == "learn":
            raise GrantDenied("Learn-only sessions cannot send phone input")
        if operation == "keepalive" and session["mode"] != "assist":
            raise GrantDenied("Only an active task session can send keepalive")
        return claims


class GrantedRuntime:
    """Bind cloud operations to session permissions without duplicating execution.

    Retired IDs survive reconnects and process restarts. The underlying runtime
    keeps the sole physical-input mutex and durable command receipts.
    """

    def __init__(self, runtime, verifier: GrantVerifier, attachment_id: Callable[[], Optional[str]], state_dir: Path,
                 unlock_key=None, controls_client=None, phone_apps=None, touch_serial=None, release_keyboard=None,
                 saved_secrets=None):
        self.runtime, self.verifier, self._attachment = runtime, verifier, attachment_id
        # Gives the phone its own keyboard back when a task no longer has it (`_task_over`). None where
        # there is no keyboard service (simulation).
        self.release_keyboard = release_keyboard
        # Reads the phone's app list over USB. None where the library is missing: the capability is not offered.
        self.phone_apps = phone_apps
        self.unlock_key = unlock_key
        # The passcode and sign-ins this charger keeps (saved_secrets.py). None without the key that opens them.
        self.saved_secrets = saved_secrets if unlock_key is not None else None
        self.controls_client = controls_client
        self._lock = threading.RLock()
        self._last_attachment = None
        self._attachment_seen = False
        self._observations = {}
        self._stopped = False
        self._release_lock = threading.Lock()
        self._release_pending = False
        self._release_thread = None
        self._phone_use_wake = None
        self.phone_use = PhoneUseMonitor(touch_serial, self._yield_phone) if touch_serial else None
        self._yielded = {}
        state_dir = Path(state_dir)
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.retired_dir = state_dir.resolve() / "retired"
        self.retired_dir.mkdir(exist_ok=True, mode=0o700)
        path = state_dir / "cloud-sessions.sqlite"
        if path.is_symlink():
            raise ValueError("Cloud session state cannot be a symlink")
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        os.chmod(path, 0o600)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, mode TEXT NOT NULL, attachment TEXT NOT NULL, retired INTEGER NOT NULL)")
        # A prior process's authority never silently resumes after a restart.
        for (session_id,) in self._db.execute("SELECT id FROM sessions WHERE retired=0").fetchall():
            self._retire_file(session_id)
        self._db.execute("UPDATE sessions SET retired=1")
        self._prune()
        self._db.commit()
        self._task_over()  # whatever a process before this one left with the phone

    def _prune(self):
        """Keep ended-session records bounded instead of growing with every task.

        The backend signs permissions only for a live session on the current phone, and each
        one expires within 120 seconds. So the newest 1,000 ended sessions stay refused by row,
        and every stop marker (sessions, wakes, setup) stays a day: far past any live permission.
        """
        self._db.execute("DELETE FROM sessions WHERE retired=1 AND rowid <= (SELECT max(rowid) FROM sessions) - 1000")
        cutoff = time.time() - 86400
        for path in self.retired_dir.glob("*.stop"):
            try:
                if not path.is_symlink() and path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                pass

    def _cancel_path(self, session_id: str) -> Path:
        return self.retired_dir / (hashlib.sha256(session_id.encode("utf-8")).hexdigest() + ".stop")

    def _retire_file(self, session_id: str):
        path = self._cancel_path(session_id)
        if path.is_symlink():
            raise GrantDenied("Task cancellation state is invalid")
        descriptor = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        directory = os.open(self.retired_dir, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def _task_over(self):
        """The phone gets its own on-screen keyboard back: the charger's is held for as long as a task has
        it, and no longer. Called when the server closes the session, when the task stands aside for the
        person using the phone, and when the link to the server ends. Never an error: the keyboard service
        also lets go when the phone leaves, and the next input offers the keyboard again."""
        if self.release_keyboard is None:
            return
        try:
            self.release_keyboard()
        except Exception:  # noqa: BLE001 - the keyboard service may be down, and a task's end must not fail on it
            pass

    def set_phone_use_wake(self, callback: Optional[Callable[[], Any]]) -> None:
        """Wake the cloud link loop immediately when local touch monitoring raises a hold."""
        with self._lock:
            self._phone_use_wake = callback

    def _release_keyboard_async(self):
        if self.release_keyboard is None:
            return
        with self._release_lock:
            self._release_pending = True
            if self._release_thread is not None and self._release_thread.is_alive():
                return
            self._release_thread = threading.Thread(target=self._run_release_keyboard, name="release-keyboard", daemon=True)
            self._release_thread.start()

    def _run_release_keyboard(self):
        while True:
            with self._release_lock:
                if not self._release_pending:
                    self._release_thread = None
                    return
                self._release_pending = False
            self._task_over()

    def _yield_phone(self, attachment, reason):
        """Tell the touch monitor whether this hold interrupted a task on the phone."""
        # The HID daemon and the root preparation worker honor these stop files even
        # during a gesture or calibration. A late command cannot use the old grant.
        interrupted = False
        with self._lock:
            if self._stopped:
                return False
            for (session_id,) in self._db.execute("SELECT id FROM sessions WHERE retired=0 AND attachment=?", (attachment,)):
                interrupted = True
                if session_id not in self._yielded:
                    self._yielded[session_id] = reason
                    self._retire_file(session_id)
            wake = self._phone_use_wake
        if interrupted and reason == 'phone_in_use' and self.phone_use:
            self.phone_use.hold(attachment)  # before the wake, or the link could report idle
        if wake is not None:
            try:
                wake()
            except Exception:  # noqa: BLE001 - wakeup is best-effort; never break touch monitoring
                pass
        # Dispatch keyboard release off the idevicesyslog reader thread so a slow/down HID
        # daemon cannot block touch reads or cause dropped Touching=0 lines.
        self._release_keyboard_async()
        return interrupted

    def close(self):
        if self.phone_use:
            self.phone_use.close()
        with self._lock:
            self._stopped = True
            self._db.close()
        self._clear_unlock_reference()

    def _clear_unlock_reference(self):
        clear = getattr(self.runtime, 'clear_unlock_reference', None)
        if clear is not None:
            clear()

    def disconnect(self):
        with self._lock:
            for (session_id,) in self._db.execute("SELECT id FROM sessions WHERE retired=0").fetchall():
                self._retire_file(session_id)
            self._db.execute("UPDATE sessions SET retired=1 WHERE retired=0")
            self._prune()
            self._db.commit()
            self._observations.clear()
            self._yielded.clear()
        self._clear_unlock_reference()
        self._task_over()

    def stop(self):
        with self._lock:
            self._stopped = True
        self.disconnect()

    def current_attachment(self) -> Optional[str]:
        try:
            value = self._attachment()
            if not isinstance(value, str) or not 1 <= len(value) <= 512:
                value = None
        except Exception:
            value = None
        with self._lock:
            changed = self._attachment_seen and value != self._last_attachment
            self._last_attachment, self._attachment_seen = value, True
        if changed:
            self.disconnect()
        return value

    def _await_touch_reader(self, attachment, sleep=time.sleep, clock=time.monotonic) -> None:
        """Wait out a touch reader that dropped while the phone was idle (phone_use.LOSS_GRACE_SECONDS) instead of
        refusing at once, which ended the task. Nothing is admitted while it is away: the check below still runs.
        Six seconds at most, under the shortest answer the server waits for (ten)."""
        if not hasattr(type(self.phone_use), 'riding'):
            return
        riding = self.phone_use.riding
        until = clock() + 6
        while clock() < until and riding(attachment) and self.phone_use.state(attachment) == 'checking':
            sleep(0.1)

    def _admit(self, session: dict, grant: str, operation: str) -> dict:
        from .maintenance import maintenance_state
        try:
            maintaining = maintenance_state()
        except (OSError, ValueError):
            raise GrantDenied('The charger maintenance gate is invalid') from None
        if maintaining and operation != 'close':
            raise GrantDenied('The charger is updating; phone input is paused')
        identity = session_identity(session)
        claims = self.verifier.verify(grant, identity, self.current_attachment(), operation)
        self._await_touch_reader(claims["attachmentId"])
        with self._lock:
            if self._stopped:
                raise GrantDenied("Cloud device link has stopped")
            row = self._db.execute("SELECT user_id,mode,attachment,retired FROM sessions WHERE id=?", (identity["id"],)).fetchone()
            expected = (identity["userId"], identity["mode"], claims["attachmentId"])
            if row and (row[3] or row[:3] != expected):
                raise GrantDenied("This task session has ended or changed ownership")
            if reason := self._yielded.get(identity["id"]):
                raise PhoneUseHold(reason)
            if self._cancel_path(identity["id"]).exists():
                raise GrantDenied("This task session has ended")
            if self.phone_use:
                state = self.phone_use.state(claims["attachmentId"])
                if state != 'idle':
                    raise PhoneUseHold('phone_in_use' if state == 'active' else 'phone_activity_unavailable')
            if not row:
                self._db.execute("INSERT INTO sessions VALUES(?,?,?,?,0)", (identity["id"], *expected))
                self._db.commit()
                if self.phone_use:
                    self.phone_use.task_started()
        return claims

    def observe(self, session: dict, grant: str) -> dict:
        session = session_identity(session)
        claims = self._admit(session, grant, "observe")
        admission = lambda: self._admit(session, grant, "observe")
        # Details typed for another session no longer hold this one's screen back (runtime._private_withheld).
        private_session = getattr(self.runtime, "private_session", None)
        if private_session:
            private_session(session["id"])
        result = self.runtime.observe(for_action=session["mode"] != "learn", admission=admission)
        admission()
        with self._lock:
            self._observations[result["id"]] = (session["id"], claims["attachmentId"])
        return result

    @property
    def dialog_screenshot_available(self):
        return (getattr(self.phone_apps, 'has_screenshot_api', False) is True
                and callable(getattr(getattr(self.runtime, 'inputs', None), 'trigger_screenshot', None)))

    def dialog_screenshot(self, session: dict, grant: str, observation_id: str) -> dict:
        """A native capture sends input. Only its own short grant can start it."""
        from device.hardware.ios_agent.hid_client import input_scope
        session = session_identity(session)
        admission = lambda: self._admit(session, grant, 'dialog-screenshot')
        claims = admission()
        scope = claims['dialogScreenshot']
        if (not self.dialog_screenshot_available or not isinstance(scope, dict)
                or set(scope) != {'observationId', 'phoneId'} or scope['observationId'] != observation_id
                or not isinstance(scope['phoneId'], str) or not re.fullmatch(r'[0-9a-f]{64}', scope['phoneId'])):
            raise GrantDenied("Invalid screenshot permission")
        owner = (session['id'], claims['attachmentId'])
        with self._lock:
            if self._observations.get(observation_id) != owner:
                raise GrantDenied("Screenshot needs a current screen from this task")
            del self._observations[observation_id]
        token = input_scope.set({"expiresAt": claims['exp'], "cancelFile": str(self._cancel_path(session['id']))})
        try:
            result = self.runtime.dialog_screenshot(observation_id, self.phone_apps, scope['phoneId'], admission)
            admission()
            with self._lock:
                self._observations[result['id']] = owner
            return result
        finally:
            input_scope.reset(token)

    def apps(self, session: dict, grant: str, with_icons=False, known_icon_ids=()) -> dict:
        """The attached phone's app list and Home Screen layout. Read-only: no screen and no input."""
        session = session_identity(session)
        if self.phone_apps is None:
            raise GrantDenied("This charger cannot read the phone's app list")
        self._admit(session, grant, "apps")
        result = self.phone_apps.read(with_icons=True, known_icon_ids=known_icon_ids) if with_icons else self.phone_apps.read()
        # The cable may have changed while the phone answered. Nothing from another phone is returned.
        self._admit(session, grant, "apps")
        return result

    def shared_documents(self, session: dict, grant: str, source) -> dict:
        claims = self._admit(session, grant, "shared-documents")
        scope = claims["documentRead"]
        if (not isinstance(scope, dict) or set(scope) != {"source", "phoneId"} or scope["source"] != source
                or not isinstance(scope["phoneId"], str) or not re.fullmatch(r"[a-f0-9]{64}", scope["phoneId"])):
            raise GrantDenied("Document source differs from its signed permission")
        if self.phone_apps is None:
            raise GrantDenied("Document sharing is unavailable")
        check = lambda: self._admit(session, grant, "shared-documents")
        result = self.phone_apps.shared_documents(scope["phoneId"], source, check)
        check()
        return result

    def execute(self, command: Any, session: dict, grant: str) -> dict:
        session = session_identity(session)
        command = validate_command(command)
        claims = self._admit(session, grant, "execute")
        if session["mode"] == "explore" and not is_look_action(command["action"]):
            raise GrantDenied("Look-around sessions cannot type or confirm")
        # Every look-around tap passes the backend's look check on its own; a run would skip that for all but the first.
        if command.get("then") and session["mode"] != "assist":
            raise GrantDenied("Only a task can send a run of taps")
        if command["sessionId"] != session["id"]:
            raise GrantDenied("Command belongs to another session")
        with self._lock:
            if self._observations.get(command["expectedObservationId"]) != (session["id"], claims["attachmentId"]):
                raise GrantDenied("Command has no observation from this task session")
        secret = None
        if command["action"]["kind"] in ("type_secret", "type_private"):
            # A saved app password, or private details the person entered on the watch, go only into a task the person
            # asked for, on a charger that holds the key. Both are sealed with the app-secret label.
            if session["mode"] != "assist" or self.unlock_key is None:
                raise GrantDenied("This charger cannot type a saved password here")
            sealed_text, device_id, key = command["action"]["text"], self.verifier.device_id, self.unlock_key
            kept, user_id, kind = self.saved_secrets, session["userId"], command["action"]["kind"]

            def secret():
                from .unlock import UnlockUnavailable
                try:
                    sent = json.loads(sealed_text)
                    if not isinstance(sent, dict) or set(sent) != {"saved"}:
                        return key.open_secret(sent, device_id)  # entered for this task, sealed on the watch
                    # A saved sign-in is named, not sent: the copy this charger keeps is the one typed.
                    named = sent["saved"]
                    if (kind != "type_secret" or kept is None or not isinstance(named, dict) or set(named) != {"app", "part", "id"}
                            or not all(isinstance(value, str) for value in named.values())):
                        raise UnlockUnavailable("The saved sign-in is not on this charger")
                    return kept.sign_in_to_type(user_id, named["app"], named["part"], named["id"])
                except ValueError:  # malformed JSON, and every UnlockUnavailable
                    raise UnlockUnavailable("The saved password could not be opened") from None
        from device.hardware.ios_agent.hid_client import input_scope
        scope = input_scope.set({"expiresAt": claims["exp"], "cancelFile": str(self._cancel_path(session["id"]))})
        try:
            return self.runtime.execute(command, admission=lambda: self._admit(session, grant, "execute"),
                                        screen_check=screen_check_applies(session["mode"]), **({"secret": secret} if secret else {}))
        finally:
            input_scope.reset(scope)
            # A local cancellation can interrupt a gesture or its receipt. Recovery
            # must inspect the next screen in either case.
            with self._lock:
                if reason := self._yielded.get(session["id"]):
                    raise PhoneUseHold(reason) from None

    def preparation_status(self):
        value = self.sample_preparation_status()
        self.apply_preparation_status(value)
        return value

    def sample_preparation_status(self):
        """Read root evidence without changing the runtime's cached input flag."""
        if self.controls_client is None:
            return None
        from .controls_client import ControlsUnavailable
        try:
            value = self.controls_client.status()
        except ControlsUnavailable:
            # New runtimes remain explicitly unready when their privileged
            # preparation process is unavailable; never fall back to legacy.
            value = {'connectionReady': False, 'controlsReady': False, 'controlsState': 'unavailable', 'phoneStatus': None}
        return value

    def apply_preparation_status(self, value):
        if value is None:
            return
        refresh = getattr(self.runtime.inputs, 'refresh_prepared_input', None)
        if refresh is not None:
            refresh(value['controlsReady'])

    def prepare_controls(self, payload: Any, session: dict, grant: str) -> dict:
        session = session_identity(session)
        admission = lambda: self._admit(session, grant, 'prepare-controls')
        admission()
        if self.controls_client is None:
            raise GrantDenied('This charger does not support deferred phone-control preparation')
        if (not isinstance(payload, dict) or set(payload) != {'permit'}
                or not isinstance(payload['permit'], str) or len(payload['permit']) > 8192):
            raise InvalidRequest('Control preparation needs only its sealed permit')
        with self._lock:
            self._observations = {key: value for key, value in self._observations.items() if value[0] != session['id']}

        def prepare():
            result = self.controls_client.prepare(payload['permit'], admission)
            admission()
            self.preparation_status()
            return result

        return self.runtime.prepare_controls(prepare, admission)

    def wake(self, payload: Any, session: dict, grant: str) -> dict:
        session = session_identity(session)
        admission = lambda: self._admit(session, grant, 'wake')
        admission()
        if self.controls_client is None:
            raise GrantDenied('This charger does not support guarded wake')
        if (not isinstance(payload, dict) or set(payload) != {'permit'}
                or not isinstance(payload['permit'], str) or not 1 <= len(payload['permit']) <= 8192):
            raise InvalidRequest('Wake needs only its sealed permit')
        with self._lock:
            self._observations = {key: value for key, value in self._observations.items() if value[0] != session['id']}
        def wake():
            result = self.controls_client.wake(payload['permit'], admission)
            admission()
            self.preparation_status()
            return result
        return self.runtime.prepare_controls(wake, admission)

    def unlock(self, payload: Any, session: dict, grant: str) -> dict:
        """Prepare a candidate entry screen, or consume its independently verified reference."""
        session = session_identity(session)
        claims = self._admit(session, grant, "unlock")
        if self.unlock_key is None:
            raise GrantDenied("This charger cannot unlock the phone")
        if not valid_unlock_payload(payload):
            raise InvalidRequest('Unlock payload is invalid')
        if set(payload) == {'sealed'}:
            return {'status': 'not_attempted'}
        phase = payload['phase']
        binding = (session['id'], session['userId'], session['mode'], claims['attachmentId'])
        from device.hardware.ios_agent.hid_client import input_scope
        scope = input_scope.set({"expiresAt": claims["exp"], "cancelFile": str(self._cancel_path(session["id"]))})
        try:
            admission = lambda: self._admit(session, grant, 'unlock')
            if phase == 'prepare':
                options = {'entry_evidence': True} if payload.get('entryEvidence') else {}
                if 'recipe' in payload:
                    options['recipe'] = payload['recipe']
                return self.runtime.prepare_unlock(payload['method'], binding, admission=admission, **options)
            if phase == 'confirm':
                recipe = self.runtime.confirm_unlock(payload['referenceId'], binding, admission=admission)
                return {'status': 'confirmed', 'recipe': recipe} if recipe else {'status': 'not_confirmed'}
            from .unlock import UnlockUnavailable
            try:
                if 'saved' in payload:
                    # The passcode this charger keeps is typed only in a task the person asked for, as a kept
                    # sign-in is (`execute`): never in any other kind of session.
                    if session['mode'] != 'assist':
                        raise GrantDenied('A kept passcode is typed only in a task')
                    if self.saved_secrets is None:
                        raise UnlockUnavailable('This charger keeps no passcode')
                    passcode = self.saved_secrets.passcode_to_type(session['userId'], payload['saved'])
                else:
                    passcode = self.unlock_key.open(payload['sealed'], self.verifier.device_id)
            except UnlockUnavailable:
                return {'status': 'unreadable'}
            options = {'evidence': payload['evidence']} if 'evidence' in payload else {}
            try:
                attempted = self.runtime.commit_unlock(passcode, payload['referenceId'], binding, payload['submission'],
                                                       admission=admission, **options)
            except UnlockEntryChanged:
                return {'status': 'entry_changed'}
            return {'status': 'attempted' if attempted else 'not_attempted'}
        finally:
            input_scope.reset(scope)

    @property
    def prepared_unlock_available(self):
        inputs = getattr(self.runtime, 'inputs', None)
        return callable(getattr(inputs, 'prepare_unlock', None)) and callable(getattr(inputs, 'commit_unlock', None))

    @property
    def notification_center_available(self):
        return bool(getattr(self.runtime.inputs, 'notification_center_available', False))

    @property
    def scroll_from_available(self):
        return bool(getattr(self.runtime.inputs, 'scroll_from_available', False))

    @property
    def drag_path_available(self):
        return bool(getattr(self.runtime.inputs, 'drag_path_available', False))

    @property
    def flick_available(self):
        return bool(getattr(self.runtime.inputs, 'flick_available', False))

    @property
    def sequence_available(self):
        return bool(getattr(self.runtime.inputs, 'sequence_available', False))

    @property
    def message_clipboard_available(self):
        return bool(getattr(self.runtime.inputs, 'message_clipboard_available', False))

    @property
    def private_input_available(self):
        # Typing private details needs the key that opens them and an iPhone whose screen is held back after (runtime._private_withheld).
        return self.unlock_key is not None and bool(getattr(self.runtime.inputs, 'private_input_available', False))

    @property
    def keepalive_available(self):
        inputs = getattr(self.runtime, 'inputs', None)
        return callable(getattr(inputs, 'keepalive', None))

    def keepalive(self, session: dict, grant: str) -> dict:
        session = session_identity(session)
        admission = lambda: self._admit(session, grant, 'keepalive')
        admission()
        return self.runtime.keepalive(admission=admission)

    def close_session(self, session: dict, grant: str) -> dict:
        identity = session_identity(session)
        claims = self.verifier.verify(grant, identity, self.current_attachment(), "close")
        with self._lock:
            row = self._db.execute("SELECT user_id,mode,attachment FROM sessions WHERE id=?", (identity["id"],)).fetchone()
            expected = (identity["userId"], identity["mode"], claims["attachmentId"])
            if row and row != expected:
                raise GrantDenied("Task session belongs to another owner or attachment")
            self._yielded.pop(identity["id"], None)
            self._retire_file(identity["id"])
            self._db.execute("INSERT OR REPLACE INTO sessions VALUES(?,?,?,?,1)", (identity["id"], *expected))
            self._prune()
            self._db.commit()
            self._observations = {key: value for key, value in self._observations.items() if value[0] != identity["id"]}
        self._clear_unlock_reference()
        self._task_over()
        return {"sessionId": identity["id"], "status": "closed"}
