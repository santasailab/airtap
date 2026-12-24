"""Root-only phone binding and measured setup; never exposed as an AI phone tool."""
from contextlib import contextmanager
from dataclasses import dataclass, replace
import fcntl
import json
import logging
import math
import os
from pathlib import Path
import pwd
import re
import secrets
import signal
import socket
import stat
import subprocess
import tempfile
import threading
import time

from airtap.hardware.ios_agent.identity import (SAME_PLUG_IN_SECONDS, HardwareUnavailable, PhoneAbsent, StaleCapture,
                                                USBPhoneGuard, attached_serial, phone_id, same_plug_in)
from airtap.hardware.ios_agent.keymap import WAKE_COMBO
from airtap.hardware.ios_agent.paths import SaidOnChange, bluetooth_name, device_id
from .phone_status import PhoneStatusProducer, attachment_fingerprint, bluetooth_ready, bluetooth_reason

UDID = re.compile(r'(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{8}-[0-9a-fA-F]{16})')
MAC = re.compile(r'(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}')
BOOTSTRAP = '/usr/local/lib/airtap/bootstrap.py'
_NOT_SEEN = object()
STATE, PREPARED = ('udid', 'address', 'complete'), ('udid', 'address')  # Saved per phone, keyed by USB serial.
HARDWARE_UNITS = ('airtap-hid.service', 'airtap-mirror.service')
LOG = logging.getLogger(__name__)
# Root setup does not configure general INFO logging. Keep these few fixed
# causal markers visible without enabling verbose logging in other modules.
WAKE_LOG = logging.getLogger(__name__ + '.wake')
WAKE_LOG.setLevel(logging.INFO)
WAKE_LOG.propagate = False
if not WAKE_LOG.handlers:
    wake_handler = logging.StreamHandler()
    wake_handler.setFormatter(logging.Formatter('%(message)s'))
    WAKE_LOG.addHandler(wake_handler)


def _capture_paused():
    from airtap.hardware.ios_agent import screen
    return screen.mirror_state().get('capture') == 'paused'


# The pointer counts, in its saved measurement, the verified moves that found the pointer where the measurement
# put it (`hits`) and those that did not find it (`misses`). The same rule as pointer.Calibration.trusted, written
# out here because root setup does not load the pointer's image code; a test holds the two together.
PROVEN_HITS, PROVEN_RATIO = 5, 3


def _count(value):
    return value if type(value) is int and value >= 0 else 0


def calibration_proven(value) -> bool:
    """Whether a saved measurement has placed the pointer often enough to be kept when the screen turns."""
    hits, misses = _count(value.get('hits')), _count(value.get('misses'))
    return hits >= PROVEN_HITS and hits >= PROVEN_RATIO * misses


def _capture_unanswered():
    """The capture service's verdict that this phone has stopped answering capture sessions."""
    from airtap.hardware.ios_agent import screen
    return screen.capture_unanswered()


# What a step that needed the screen says when it got no picture, and what it says instead when the capture
# service has given its unanswered verdict. The app checks for that verdict; keeping
# "phone_screen" in the instruction preserves the screen-issue sentence on older apps.
NO_PICTURE = {'capture_unavailable', 'screen_not_ready', 'screen_stale'}
CAPTURE_UNANSWERED = ('capture_unanswered', 'unplug_replug_or_restart_phone_screen_unanswered')


def _capture_phone():
    """Whose capture the running capture program is, as a phone id; None when it does not say."""
    from airtap.hardware.ios_agent import screen
    return screen.mirror_state().get('phone')


# How long a step that says how much time it has may wait for the capture: a preparation, whose permit runs two
# minutes (a wake's forty seconds leave it thirty, as before). A parked session the phone no longer answers is
# replaced before video starts, and that took about 31 s on one charger: twice, a start waited its 30 s,
# gave up, and got its first picture two seconds into the wake key's own ten.
CAPTURE_REPLACEMENT_WAIT = 45.0


def _request_capture(wait=None, check=None):
    from airtap.hardware.ios_agent import screen
    screen.request_capture(screen.CAPTURE_START_WAIT if wait is None else min(wait, CAPTURE_REPLACEMENT_WAIT), check)


def _release_capture():
    from airtap.hardware.ios_agent import screen
    screen.release_capture()


# A phone that has just paired links a moment after the charger closes its pairing window.
WINDOW_CLOSED_GRACE_SECONDS = 5
# How long the pointer step waits for the phone and its screen before it says what is in the way. After
# the capture service starts it reselects the phone's video configuration, which takes the phone off USB
# for about a second, and the picture came 19 s after a pairing step restarted it (a test charger). A
# Finish tapped in that time was answered at once with "not trusted" (asked in the second off USB) and
# then "screen not ready", for a phone with nothing wrong.
PREPARE_SETTLE_SECONDS = 25
# What a phone that is only settling answers with; anything else is said at once.
USB_SETTLING = {'usb_trust_required', 'exactly_one_usb_phone_required', 'phone_identity_unavailable', 'phone_changed'}
# How long the pairing step waits for the phone to be on the cable and trusted before it says which is missing.
# The app sends the step a second after setup opens, while the person is still plugging the phone in, tapping
# Trust and typing the passcode: in one setup the charger answered "not trusted" after 0.4 s, and Trust was
# tapped 2 s later. Nothing is wrong in that minute, so nothing is said in it.
PLUG_IN_WAIT_SECONDS = 60
PLUG_IN_WAITING = USB_SETTLING | {'bluetooth_identity_unavailable'}
SETTLING = USB_SETTLING | {'screen_not_ready', 'screen_stale', 'bluetooth_not_ready'}
# Whether the Bluetooth pairing window is open: the setup page shows it, and the AirTap app reads it over Bluetooth.
PAIRING_CLOSED, PAIRING_OPEN = 0, 1  # 2 is reserved: an older charger's half pairing, which an app still reads


class PhoneSetupError(RuntimeError):
    def __init__(self, code, instruction):
        self.code, self.instruction = code, instruction
        super().__init__(instruction)


class USBPhoneCountError(PhoneSetupError):
    """Keep the app's retry code while letting the browser explain which cable to check."""
    def __init__(self, count):
        self.count = count
        super().__init__('exactly_one_usb_phone_required', 'connect_only_your_iphone_over_usb')


def command(argv, timeout=15):
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
        if result.returncode or len(result.stdout) > 4096:
            raise RuntimeError()
        return result.stdout.strip()
    except (OSError, subprocess.SubprocessError, UnicodeError, RuntimeError):
        raise PhoneSetupError('setup_command_failed', 'retry_charger_setup') from None


def authorized(ensure_authorized=None, remaining_seconds=None):
    try:
        if ensure_authorized is not None:
            ensure_authorized()
        remaining = 180.0 if remaining_seconds is None else float(remaining_seconds())
        if not math.isfinite(remaining) or remaining <= 0:
            raise ValueError()
        return min(180.0, remaining)
    except Exception:
        raise PhoneSetupError('authorization_expired', 'reconnect_and_authorize_setup') from None


def calibrate_bounded(ensure_authorized=None, remaining_seconds=None, *, popen=subprocess.Popen,
                      clock=time.monotonic, sleep=time.sleep, kill_group=os.killpg,
                      cancel_directory=Path('/var/lib/airtap/permissions/retired'), stop_hid=None):
    """Terminate the complete runuser/Python process group when permission ends."""
    # The existing HID scope is deliberately limited to 120 seconds. Normal
    # measured calibration takes about 20; do not relax the cloud input guard.
    budget = min(120.0, authorized(ensure_authorized, remaining_seconds))
    cancel_directory = Path(cancel_directory)
    directory = cancel_directory.lstat()
    if (not stat.S_ISDIR(directory.st_mode) or cancel_directory.is_symlink() or directory.st_mode & 0o022
            or not cancel_directory.is_absolute() or cancel_directory.resolve() != cancel_directory):
        raise PhoneSetupError('setup_configuration_invalid', 'contact_charger_support')
    cancel_file = cancel_directory / (secrets.token_hex(32) + '.stop')
    deadline = clock() + budget
    process = None
    try:
        process = popen(['/usr/bin/python3', '-B', '-E', BOOTSTRAP, 'calibrate',
            '--input-expires-at', str(time.time() + budget), '--input-cancel-file', str(cancel_file)],
            # stderr goes to this service's journal: the child's traceback is the only record of why
            # calibration failed, and diagnostics reads it from there.
            stdout=subprocess.DEVNULL, start_new_session=True)
        while process.poll() is None:
            authorized(ensure_authorized, remaining_seconds)
            if clock() >= deadline:
                raise PhoneSetupError('calibration_timeout', 'keep_phone_unlocked_still_and_retry')
            sleep(min(0.05, max(0, deadline - clock())))
        authorized(ensure_authorized, remaining_seconds)
        if process.returncode != 0:
            raise PhoneSetupError('calibration_failed', 'enable_assistive_touch_keep_screen_still_and_retry')
    finally:
        # A stream may already be queued in the separate HID daemon. Retiring
        # its scope blocks its next nonzero report, even after this child dies.
        retirement_error = None
        try:
            descriptor = os.open(cancel_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, 'wb') as file:
                file.write(b'setup-ended\n')
                file.flush()
                os.fsync(file.fileno())
        except FileExistsError:
            if cancel_file.is_symlink() or not cancel_file.is_file():
                retirement_error = PhoneSetupError('setup_configuration_invalid', 'contact_charger_support')
        except OSError:
            retirement_error = PhoneSetupError('setup_configuration_invalid', 'contact_charger_support')
        # Even after the parent exits, a leftover child must never keep moving
        # the pointer. A new session gives this operation its own process group.
        if process is not None:
            try:
                kill_group(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=5)
        if retirement_error is not None:
            try:
                if stop_hid is None:
                    command(['systemctl', 'stop', 'airtap-hid.service'], timeout=15)
                else:
                    stop_hid()
            except Exception:
                pass
            raise retirement_error


def trusted(path, *, private=False):
    path = Path(path)
    details = path.lstat()
    if (not stat.S_ISREG(details.st_mode) or details.st_uid != os.geteuid()
            or details.st_mode & (0o077 if private else 0o022) or details.st_nlink != 1):
        raise PhoneSetupError('setup_configuration_invalid', 'contact_charger_support')
    return path


def settings(path):
    values = {}
    for line in trusted(path).read_text().splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        key, separator, value = line.partition('=')
        key = key.strip()
        if not separator or not re.fullmatch(r'[A-Z][A-Z0-9_]*', key) or key in values:
            raise PhoneSetupError('setup_configuration_invalid', 'contact_charger_support')
        values[key] = value.strip().strip('"').strip("'")
    return values


def atomic(path, raw, mode):
    path = Path(path)
    if path.exists() or path.is_symlink():
        trusted(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.phone-setup-', delete=False) as file:
            temporary = Path(file.name)
            file.write(raw)
            file.flush()
            os.fsync(file.fileno())
        temporary.chmod(mode)
        if path.exists():
            previous = path.stat()
            os.chown(temporary, previous.st_uid, previous.st_gid)
        os.replace(temporary, path)
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def update_settings(path, changes):
    settings(path)  # Reject duplicates and untrusted input before the first write.
    remaining = dict(changes)
    lines = []
    for line in Path(path).read_text().splitlines():
        key = line.partition('=')[0].strip() if not line.lstrip().startswith('#') else None
        if key in remaining:
            lines.append(key + '=' + remaining.pop(key))
        else:
            lines.append(line)
    lines.extend(key + '=' + value for key, value in remaining.items())
    atomic(path, ('\n'.join(lines) + '\n').encode(), 0o640)


@dataclass(frozen=True)
class Attachment:
    serial: str
    udid: str
    identity: str


class PhoneSetup:
    def __init__(self, config=Path('/etc/airtap'), usb_root=Path('/sys/bus/usb/devices'),
                 boot_id=Path('/proc/sys/kernel/random/boot_id'), runner=command,
                 hid=None, capture=None, calibrator=calibrate_bounded, clock=time.time,
                 monotonic=time.monotonic, sleep=time.sleep, require_root=True,
                 pid_reader=None, runtime_health=None, current=Path('/opt/airtap/current'),
                 proc=Path('/proc'), health=Path('/var/lib/airtap/link/health.json'),
                 connection_health=None, measurement=None,
                 cancel_directory=Path('/var/lib/airtap/permissions/retired'), request_capture=None,
                 release_capture=None,
                 capture_paused=None, capture_phone=None, capture_unanswered=None, lockdown=Path('/var/lib/lockdown'),
                 on_pairing_change=None):
        self.config, self.usb_root, self.boot_id = Path(config), Path(usb_root), Path(boot_id)
        self.runner, self.hid, self.capture = runner, hid or self._hid, capture or self._capture
        # Setup, calibration and a wake need the screen; the status check (snapshot) never asks for it.
        self.request_capture = request_capture or _request_capture
        self.release_capture = release_capture or _release_capture
        self.capture_paused = capture_paused or _capture_paused
        self.capture_phone = capture_phone or _capture_phone
        self.capture_unanswered = capture_unanswered or _capture_unanswered
        self.calibrator, self.clock, self.require_root = calibrator, clock, require_root
        self.monotonic, self.sleep = monotonic, sleep
        self.pid_reader, self.runtime_health = pid_reader or self._pid, runtime_health or self._runtime_health
        self.connection_health = connection_health or (lambda *args: self._runtime_health(*args, field='connectionReady'))
        self.measurement = measurement or self._measurement
        self.current, self.proc, self.health = Path(current), Path(proc), Path(health)
        self.hardware_env, self.device_env = self.config / 'hardware.env', self.config / 'device.env'
        self.state_path = self.config / 'phone-setup.json'
        self.prepared_path = self.config / 'phone-prepared.json'
        self.status_producer = PhoneStatusProducer(self.boot_id, clock=self.monotonic)
        self.controls_state = None
        self._controls_failed_on = _NOT_SEEN  # where the phone was on the cable when a failure was first reported
        self.status_lock = threading.Lock()
        self._bluetooth_said = SaidOnChange(LOG, clock=self.monotonic)  # why Bluetooth input is not ready (_say_bluetooth)
        self._measurement_said = SaidOnChange(LOG, clock=self.monotonic)  # why a saved measurement is not reused
        self.cancel_directory = Path(cancel_directory)
        self.lockdown = Path(lockdown)  # what `forget` clears
        self._pairing = PAIRING_CLOSED  # read from the Bluetooth thread while `_pair_window` runs in another
        self.on_pairing_change = on_pairing_change
        self.last_verified_serial = None  # USB serial verified by the most recent linkable setup step

    def _set_pairing(self, state):
        if self._pairing == state:
            return
        self._pairing = state
        if self.on_pairing_change is not None:
            try:
                self.on_pairing_change(state)
            except Exception:
                pass

    def pairing_state(self):
        """Whether a pairing window this setup opened for the phone on the cable is open now.

        PAIRING_OPEN while `phone.bind` holds the window; else PAIRING_CLOSED.
        The setup service lets the app pair over Bluetooth LE only while this is not closed.
        """
        return self._pairing

    @contextmanager
    def _locked(self):
        if self.require_root and os.geteuid() != 0:
            raise PhoneSetupError('setup_requires_root', 'contact_charger_support')
        details = self.config.lstat()
        if not stat.S_ISDIR(details.st_mode) or details.st_uid != os.geteuid() or details.st_mode & 0o022:
            raise PhoneSetupError('setup_configuration_invalid', 'contact_charger_support')
        descriptor = os.open(self.config / 'phone-setup.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        with os.fdopen(descriptor, 'a+b') as lock:
            trusted(self.config / 'phone-setup.lock', private=True)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            yield

    def _guard(self, serial):
        return USBPhoneGuard(serial, self._hardware().get('AIRTAP_STOP_FILE', '/var/lib/airtap-hardware/STOP'),
                             usb_root=str(self.usb_root), boot_id_file=str(self.boot_id))

    def _hardware(self):
        values = settings(self.hardware_env)
        if values.get('MIRROR_BACKEND') != 'usb':
            raise PhoneSetupError('setup_configuration_invalid', 'contact_charger_support')
        return values

    def _discover(self, check, remaining):
        check()
        phones = []
        try:
            for device in self.usb_root.iterdir():
                try:
                    if (device / 'idVendor').read_text().strip().lower() != '05ac' or not (device / 'idProduct').read_text().strip().startswith('12'):
                        continue
                    serial = (device / 'serial').read_text().strip().replace('-', '').upper()
                    if not re.fullmatch(r'[0-9A-F]{24}|[0-9A-F]{40}', serial):
                        raise PhoneSetupError('phone_identity_unavailable', 'connect_unlock_and_trust_usb')
                    phones.append(serial)
                except FileNotFoundError:
                    continue
            if len(phones) != 1:
                raise USBPhoneCountError(len(phones))
            guard = self._guard(phones[0])
            before = guard.attachment_id()
            # Upstream idevice_id -l explicitly excludes network devices:
            # https://github.com/libimobiledevice/libimobiledevice/blob/master/tools/idevice_id.c
            udids = self.runner(['idevice_id', '-l'], timeout=min(15, remaining())).splitlines()
            if len(udids) != 1 or not UDID.fullmatch(udids[0]) or udids[0].replace('-', '').upper() != phones[0]:
                raise PhoneSetupError('usb_trust_required', 'unlock_phone_and_accept_usb_trust')
            check()
            return self._still_attached(Attachment(phones[0], udids[0], before))
        except HardwareUnavailable:
            raise PhoneSetupError('phone_changed', 'reconnect_same_phone_and_retry') from None
        except PhoneSetupError as error:
            if error.code == 'setup_command_failed':
                raise PhoneSetupError('usb_trust_required', 'unlock_phone_and_accept_usb_trust') from None
            raise
        except OSError:
            raise PhoneSetupError('phone_identity_unavailable', 'connect_unlock_and_trust_usb') from None

    def _trust_saved(self, serial):
        """Whether usbmuxd holds a Trust record for this phone: it saves one when the person taps Trust."""
        try:
            return any(record.stem.replace('-', '').upper() == serial for record in self.lockdown.glob('*.plist'))
        except OSError:
            return False

    def has_bound_phone(self):
        return bool(self._hardware().get('AIRTAP_PHONE_SERIAL'))

    def verify_setup_phone(self, suffix):
        """Compare the About screen with one trusted USB phone. Keep its serial out of responses and logs."""
        import hmac
        if not re.fullmatch('[A-Z0-9]{6}', suffix):
            return None
        with self._locked():
            if self.has_bound_phone():
                return None
            phone = self._discover(lambda: None, lambda: 5)
            if not self._trust_saved(phone.serial):
                return None
            value = self.runner(['ideviceinfo', '-u', phone.udid, '-k', 'SerialNumber'], timeout=5).strip().upper()
            self._still_attached(phone)
            if re.fullmatch('[A-Z0-9]{10,12}', value) and hmac.compare_digest(value[-6:], suffix):
                return phone.serial
            return None

    def _phone_to_pair(self, check, remaining):
        """The phone on the cable, trusted, and its Bluetooth address: waited for up to PLUG_IN_WAIT_SECONDS.

        A phone that is not there yet, or has not been trusted yet, is looked for again every half second and
        said to be missing only when the wait is over; any other fault is said at once. This also covers the
        second the phone is off USB while the capture starts. Until the Trust record is saved the phone is
        asked nothing: usbmuxd is the one program that asks a phone to trust (at plug-in), and `ideviceinfo`
        for a phone with no record sends a request of its own beside it.
        """
        deadline = self.monotonic() + min(PLUG_IN_WAIT_SECONDS, remaining() / 2)
        while True:
            try:
                attachment = self._discover(check, remaining)
                if not self._trust_saved(attachment.serial):
                    raise PhoneSetupError('usb_trust_required', 'unlock_phone_and_accept_usb_trust')
                try:
                    address = self.runner(['ideviceinfo', '-u', attachment.udid, '-k', 'BluetoothAddress'], timeout=min(15, remaining())).strip().upper()
                except PhoneSetupError:
                    raise PhoneSetupError('bluetooth_identity_unavailable', 'unlock_accept_usb_trust_or_phone_unsupported') from None
                if not MAC.fullmatch(address) or address in {'00:00:00:00:00:00', 'FF:FF:FF:FF:FF:FF'}:
                    raise PhoneSetupError('bluetooth_identity_unavailable', 'unlock_accept_usb_trust_or_phone_unsupported')
                again = self._discover(check, remaining)
            except PhoneSetupError as error:
                if error.code not in PLUG_IN_WAITING or self.monotonic() >= deadline:
                    raise
                self.sleep(0.5)
                continue
            # Another phone on the cable than the one whose address was read is never waited out.
            if ((again.serial, again.udid) != (attachment.serial, attachment.udid)
                    or not same_plug_in(again.identity, attachment.identity)):
                raise PhoneSetupError('phone_changed', 'reconnect_same_phone_and_retry')
            return again, address  # the same phone; its USB device number may be new (`_still_attached`)

    def _still_attached(self, attachment):
        """The attachment as it is now, if it is still the same phone on the cable; else `phone_changed`.

        The identity holds the USB device number, which changes whenever the phone re-enumerates, and the
        charger makes it do that: the capture service selects the video configuration two or three
        seconds after plug-in, and the phone is off USB for about a second meanwhile. Once, a
        `phone.bind` answered `phone_changed` 63 s into its pairing window for a phone nobody had touched.
        The same serial back on the same bus within SAME_PLUG_IN_SECONDS is that phone, with its new
        identity. Another phone, a second phone, or the phone gone for longer is still a change: the
        serial is what guards against a swap, and it is checked on every look.
        """
        changed = PhoneSetupError('phone_changed', 'reconnect_same_phone_and_retry')
        gone_since = None
        while True:
            try:
                identity = self._guard(attachment.serial).attachment_id()
            except PhoneAbsent:
                now = self.monotonic()
                gone_since = now if gone_since is None else gone_since
                if now - gone_since >= SAME_PLUG_IN_SECONDS:
                    raise changed from None
                self.sleep(0.1)
                continue
            except HardwareUnavailable:
                raise changed from None
            if identity == attachment.identity:
                return attachment
            if not same_plug_in(identity, attachment.identity):
                raise changed
            return replace(attachment, identity=identity)

    def _hid(self, cmd, *, timeout=5, **kwargs):
        directory = Path(self._hardware().get('IOS_AGENT_RUN_DIR', '/run/airtap-hardware'))
        if not directory.is_absolute():
            raise PhoneSetupError('setup_configuration_invalid', 'contact_charger_support')
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(timeout)
                connection.connect(str(directory / 'hid.sock'))
                connection.sendall((json.dumps({'cmd': cmd, **kwargs}) + '\n').encode())
                raw = bytearray()
                while b'\n' not in raw and len(raw) <= 65536:
                    chunk = connection.recv(4096)
                    if not chunk:
                        break
                    raw.extend(chunk)
            response = json.loads(raw)
            if len(raw) > 65536 or not isinstance(response, dict) or response.get('ok') is not True:
                raise ValueError()
            return response
        except (OSError, ValueError):
            # The charger's keyboard program did not answer, as while it starts. That says nothing about the
            # pairing: the app showed "Your iPhone isn't paired with the charger yet" for a paired phone.
            raise PhoneSetupError('bluetooth_not_ready', 'wait_for_charger_controls') from None

    def _capture(self, guard, address):
        from .ios_hardware import IOSHardware
        hardware = IOSHardware(guard, address, input_enabled=False, request_capture=False)
        try:
            frame = hardware.capture()
            if frame.source_timestamp is None or not 0 <= self.clock() - frame.source_timestamp <= 2:
                raise ValueError()
            return frame
        except StaleCapture:
            raise PhoneSetupError('screen_stale', 'wait_for_live_phone_screen') from None
        except Exception:
            raise PhoneSetupError('screen_not_ready', 'check_phone_screen_connection') from None
        finally:
            hardware.close()

    def _pid(self, timeout):
        raw = self.runner(['systemctl', 'show', 'airtap.service', '--property=MainPID', '--value'], timeout=timeout)
        if not raw.isdigit():
            raise PhoneSetupError('runtime_not_ready', 'retry_charger_setup')
        return int(raw)

    def _runtime_health(self, since, previous_pid, remaining, field='setupReady'):
        try:
            pid = self.pid_reader(min(5, remaining()))
            if pid <= 0 or (previous_pid is not None and pid == previous_pid) or (self.proc / str(pid) / 'cwd').resolve(strict=True) != self.current.resolve(strict=True):
                return False
            details = self.health.lstat()
            if not stat.S_ISREG(details.st_mode) or details.st_size > 4096 or details.st_mode & 0o022:
                return False
            health = json.loads(self.health.read_text())
            valid = (health.get('pid') == pid and health.get('protocolVersion') == '1'
                    and health.get(field) is True
                    and type(health.get('authenticatedAt')) in {int, float}
                    and since <= health['authenticatedAt'] <= self.clock()
                    and type(health.get('updatedAt')) in {int, float}
                    and since <= health['updatedAt'] and 0 <= self.clock() - health['updatedAt'] < 10)
            return valid and self.pid_reader(min(5, remaining())) == pid
        except (OSError, ValueError, TypeError, PhoneSetupError):
            return False

    def _phones(self, path, fields):
        """{serial: record}. A schema 1 file holds the one phone of older firmware; the next save rewrites it."""
        if not path.exists() and not path.is_symlink():
            return {}
        value = json.loads(trusted(path, private=True).read_text())
        if isinstance(value, dict) and value.get('schemaVersion') == 1 and set(value) == {'schemaVersion', 'serial', *fields}:
            value = {'schemaVersion': 2, 'phones': {value['serial']: {key: value[key] for key in fields}}}
        if (not isinstance(value, dict) or set(value) != {'schemaVersion', 'phones'} or value['schemaVersion'] != 2
                or not isinstance(value['phones'], dict) or any(
                    not isinstance(record, dict) or set(record) != set(fields) or not UDID.fullmatch(record['udid'])
                    or record['udid'].replace('-', '').upper() != serial or not MAC.fullmatch(record['address'])
                    or type(record.get('complete', False)) is not bool for serial, record in value['phones'].items())):
            raise PhoneSetupError('setup_configuration_invalid', 'contact_charger_support')
        return value['phones']

    def _save_phone(self, path, fields, state):
        phones = self._phones(path, fields)
        phones[state['serial']] = {key: state[key] for key in fields}
        atomic(path, (json.dumps({'schemaVersion': 2, 'phones': phones}, sort_keys=True) + '\n').encode(), 0o600)

    def _drop_phone(self, path, fields, serial):
        phones = self._phones(path, fields)
        if phones.pop(serial, None) is not None:
            atomic(path, (json.dumps({'schemaVersion': 2, 'phones': phones}, sort_keys=True) + '\n').encode(), 0o600)
            return True
        return False

    def _state(self):
        """The attached phone's saved setup; with none or several attached, that of the phone in hardware.env."""
        serial = attached_serial(self.usb_root) or self._hardware().get('AIRTAP_PHONE_SERIAL', '').replace('-', '').upper()
        record = self._phones(self.state_path, STATE).get(serial)
        return None if record is None else {'serial': serial, **record}

    def _save(self, state):
        self._save_phone(self.state_path, STATE, state)

    def _result(self, stage, instruction, complete=False, **extra):
        name = bluetooth_name(self._hardware().get('IOS_AGENT_BLUETOOTH_NAME'), device_id(self.config / 'setup.json'))
        if not 1 <= len(name) <= 64 or any(ord(char) < 32 or ord(char) == 127 for char in name):
            raise PhoneSetupError('setup_configuration_invalid', 'contact_charger_support')
        return {'stage': stage, 'instruction': instruction, 'complete': complete, 'inputEnabled': complete,
                'bluetoothName': name, **extra}

    def _paired(self, state):
        return bluetooth_ready(self.hid('status'), state['address'])

    def _complete(self):
        hardware, device = self._hardware(), settings(self.device_env)
        if device.get('AIRTAP_INPUT_ENABLED') == 'true':
            serial = hardware.get('AIRTAP_PHONE_SERIAL', '').replace('-', '').upper()
            if not serial or not MAC.fullmatch(hardware.get('IOS_AGENT_PHONE_ADDRESS', '')):
                raise PhoneSetupError('setup_configuration_invalid', 'contact_charger_support')
            phones = self._phones(self.state_path, STATE)
            state = phones.get(serial)
            if phones and (not state or not state['complete'] or state['address'] != hardware['IOS_AGENT_PHONE_ADDRESS'].upper()):
                raise PhoneSetupError('setup_configuration_invalid', 'contact_charger_support')
            # Input is on for the phone in hardware.env only; another attached phone is not complete.
            return attached_serial(self.usb_root) == serial
        return False

    def _connected(self, state, attachment, check):
        hardware = self._hardware()
        if (state['serial'] != attachment.serial or state['udid'] != attachment.udid
                or hardware.get('AIRTAP_PHONE_SERIAL', '').replace('-', '').upper() != state['serial']
                or hardware.get('IOS_AGENT_PHONE_ADDRESS', '').upper() != state['address']):
            raise PhoneSetupError('different_phone', 'reconnect_original_phone')
        check()
        if not self._paired(state):
            raise PhoneSetupError('bluetooth_not_ready', 'pair_phone_in_bluetooth_settings')
        guard = self._guard(state['serial'])
        self._same_attachment(guard, attachment)
        return guard

    def _same_attachment(self, guard, attachment):
        """`phone_changed` unless the phone is on the cable now exactly as `attachment` found it.

        A phone that is off USB at this instant (the capture starting takes it off for about a second) is
        that too, and not an error of the charger's: it escaped as `setup_unavailable`, and the app said to
        unplug the charger. `prepare` waits out `phone_changed` and looks again."""
        try:
            same = guard.attachment_id() == attachment.identity
        except HardwareUnavailable:
            same = False
        if not same:
            raise PhoneSetupError('phone_changed', 'reconnect_same_phone_and_retry')

    def _stopped_answering(self):
        try:
            return self.capture_unanswered() is True
        except Exception:
            return False

    def _no_picture(self, error):
        """The error for a step that got no picture of the screen: the verdict's own code where it stands."""
        if error.code in NO_PICTURE and self._stopped_answering():
            return PhoneSetupError(*CAPTURE_UNANSWERED)
        return error

    def _ready(self, state, attachment, check):
        guard = self._connected(state, attachment, check)
        self.request_capture(check=check)
        try:
            frame = self.capture(guard, state['address'])
        except PhoneSetupError as error:
            raise self._no_picture(error) from None
        check()
        self._same_attachment(guard, attachment)
        return frame

    def _wake(self, state, attachment, check, remaining):
        """Bounded nonprinting wake, with one retry if the first key yields no frame."""
        started = self.monotonic()
        def evidence(stage, **fields):
            elapsed = max(0, round((self.monotonic() - started) * 1000))
            suffix = ''.join(' ' + key + '=' + value for key, value in fields.items())
            WAKE_LOG.info('Phone wake stage=%s elapsed_ms=%d%s', stage, elapsed, suffix)
        evidence('start')
        guard = self._connected(state, attachment, check)
        # The capture is off until now. Start it before the key, which then has its full budget to show a picture.
        self.request_capture(wait=max(0.0, remaining() - 10.0), check=check)
        evidence('capture_requested')
        budget = min(10.0, remaining())
        deadline = self.monotonic() + budget
        directory = self.cancel_directory
        details = directory.lstat()
        if (not directory.is_absolute() or directory.resolve() != directory or not stat.S_ISDIR(details.st_mode)
                or details.st_mode & 0o022):
            raise PhoneSetupError('setup_configuration_invalid', 'contact_charger_support')
        flag = directory / (secrets.token_hex(32) + '.stop')
        last_capture = 'not_sampled'
        terminal_logged = False
        try:
            check()
            # A keyboard modifier is safe even when an awake text field has focus.
            # A frame from before this request cannot prove that this key woke it.
            scope = {'expiresAt': self.clock() + budget, 'cancelFile': str(flag)}
            self.hid('key', combo=WAKE_COMBO, expected_attachment=attachment.identity,
                     input_scope=scope, timeout=budget)  # may first offer an idle phone the keyboard and wait for it to take it
            evidence('hid_acknowledged')
            sent_at = self.clock()
            retry_at = self.monotonic() + 2.0
            retried = False
            while True:
                check()
                if self.monotonic() >= deadline:
                    evidence('timeout', last_capture=last_capture)
                    terminal_logged = True
                    raise self._no_picture(PhoneSetupError('capture_unavailable', 'phone_did_not_wake'))
                self._same_attachment(guard, attachment)
                if not retried and self.monotonic() >= retry_at:
                    # A freshly reconnected Bluetooth keyboard can accept the
                    # first report before iOS acts on it. Recheck permission
                    # and attachment, then retry this nonprinting key once.
                    check()
                    self.hid('key', combo=WAKE_COMBO, expected_attachment=attachment.identity,
                             input_scope=scope, timeout=max(.1, deadline - self.monotonic()))
                    retried = True
                    sent_at = self.clock()
                    evidence('retry')
                    continue
                try:
                    frame = self.capture(guard, state['address'])
                except PhoneSetupError as error:
                    if error.code not in {'screen_not_ready', 'screen_stale'}:
                        evidence('capture_failed', last_capture='other')
                        terminal_logged = True
                        raise
                    last_capture = error.code
                else:
                    check()
                    self._same_attachment(guard, attachment)
                    if (frame is not None and type(frame.source_timestamp) in (int, float)
                            and sent_at < frame.source_timestamp <= self.clock()
                            and self.clock() - frame.source_timestamp <= 2):
                        evidence('fresh_frame')
                        return frame
                    last_capture = 'no_post_key_frame'
                self.sleep(min(.05, max(0, deadline - self.monotonic())))
        except Exception:
            # Authorization may expire at the same deadline before the loop's
            # timeout branch. Preserve that exception while recording the wait.
            if not terminal_logged:
                if self.monotonic() >= deadline:
                    evidence('timeout', last_capture=last_capture)
                else:
                    evidence('failed', last_capture=last_capture)
            raise
        finally:
            # Stop delayed reports from this request without retiring the task's
            # continuing session or touching its calibration/input configuration.
            descriptor = os.open(flag, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, 'wb') as file:
                file.write(b'wake-ended\n'); file.flush(); os.fsync(file.fileno())

    def wake(self, *, expected_attachment, ensure_authorized, remaining_seconds):
        with self._locked():
            check, remaining = self._callbacks(ensure_authorized, remaining_seconds)
            check()
            state = self._state()
            if state is None or not (self._prepared(state) or self._complete()):
                raise PhoneSetupError('phone_not_bound', 'finish_phone_connection_setup')
            attachment = self._discover(check, remaining)
            if attachment.identity != expected_attachment:
                raise PhoneSetupError('phone_changed', 'reconnect_same_phone_and_retry')
            try:
                self._wake(state, attachment, check, remaining)
            finally:
                # A task's step: root's ask for the screen goes when the step ends. The task holds its own ask,
                # which its close takes back. Root's is one that close cannot reach, and left
                # alone it kept video on, and 9:41 on the phone, for CAPTURE_LINGER seconds after the step.
                self.release_capture()
            return {'status': 'awake', 'requiresFreshObservation': True}

    def current_attachment(self):
        try:
            state = self._state()
            return self._guard(state['serial']).attachment_id() if state else None
        except (OSError, ValueError, PhoneSetupError, HardwareUnavailable):
            return None

    def _prepared(self, state):
        return self._phones(self.prepared_path, PREPARED).get(state['serial']) == {key: state[key] for key in PREPARED}

    def _measurement(self, state, frame):
        if frame is None:
            return False
        try:
            directory = Path(self._hardware().get('IOS_AGENT_STATE_DIR', '/var/lib/airtap-hardware'))
            path = directory / ('pointer-' + state['serial'] + '.json')
            owner = {os.geteuid()}
            try:
                owner.add(pwd.getpwnam('airtap').pw_uid)
            except KeyError:
                pass
            for candidate in (directory, path):
                details = candidate.lstat()
                if candidate.is_symlink() or details.st_uid not in owner or details.st_mode & 0o022:
                    return False
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, 'rb') as file:
                details = os.fstat(file.fileno())
                if (not stat.S_ISREG(details.st_mode) or details.st_nlink != 1 or details.st_size > 16_384
                        or details.st_uid not in owner or details.st_mode & 0o022):
                    return False
                value = json.loads(file.read(16_385))
            # One with no "le" tag was measured over classic Bluetooth, where iOS saw the reports at
            # another rate (pointer.TRANSPORT): not reused, so the phone is measured again.
            if (not isinstance(value, dict) or value.get('measured') is not True or value.get('device') != state['serial']
                    or value.get('transport') != 'le'):
                return False
            # The pointer scales a measurement to the screen it finds (its short side), so one measurement serves
            # the screen upright and on its side. Until 2026-12-24 a job that began with the screen turned the
            # other way measured again: on one iPad that failed eleven times running, and the measurement it then
            # took never placed the pointer. A measurement that has placed it (calibration_proven) is kept.
            size, saved = (frame.width, frame.height), (value.get('width'), value.get('height'))
            if saved != size and not (saved == size[::-1] and calibration_proven(value)):
                if all(type(side) in {int, float} and math.isfinite(side) for side in saved):
                    self._measurement_said.say(
                        'turned' if saved == size[::-1] else 'resized', logging.WARNING,
                        'The saved pointer measurement is for a %dx%d screen and the screen is %dx%d: '
                        'measuring again (verified moves %s, pointer not found %s)',
                        *saved, *size, _count(value.get('hits')), _count(value.get('misses')))
                return False
            gains = value.get('gains')
            if not isinstance(gains, dict) or set(gains) != {'1', '4', '16'}:
                return False
            numbers = [*gains.values(), value.get('interval'), value.get('created'),
                       value.get('x_factor'), value.get('y_factor')]
            if any(type(item) not in {int, float} or not math.isfinite(item) or item <= 0 for item in numbers):
                return False
            # Against the screen it was measured on: the reachable area is in that picture's pixels.
            return (0 <= value['origin_x'] < value['max_x'] < saved[0]
                    and 0 <= value['min_y'] < value['origin_y'] < saved[1])
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def _say_bluetooth(self, reason, status=None, error=None):
        """Write why the phone's Bluetooth input is not ready, when the reason changes, and when it is ready again.

        The status sent to the server says `bluetooth: disconnected` for a phone that is out of range, one that
        is not paired, one that left the keyboard untaken and one in a pairing window, and `unknown` when the
        keyboard service did not answer. Earlier, nothing on the charger said which. Fixed words and
        counts only: no address and no name. Warnings, because root setup prints nothing below one.
        """
        if error is not None:
            # The class only: the text of an error can hold a path or an address.
            self._bluetooth_said.say('unread_' + type(error).__name__, logging.WARNING,
                                     'Phone Bluetooth input state could not be read (%s)', type(error).__name__)
        elif reason is None:
            self._bluetooth_said.over(logging.WARNING, 'Phone Bluetooth input is ready again; it was not, for: %s')
        else:
            bonded = status.get('bonded')
            self._bluetooth_said.say(reason, logging.WARNING, 'Phone Bluetooth input is not ready: %s (paired devices %s)',
                                     reason, len(bonded) if isinstance(bonded, list) else 'unknown')

    def snapshot(self):
        """Probe each physical link independently without configuring the phone."""
        with self.status_lock:
            return self._snapshot()

    def _snapshot(self):
        started = self.monotonic()
        facts = {'setupComplete': None, 'attachmentId': None, 'usb': 'unknown', 'bluetooth': 'unknown', 'screen': 'unknown',
                 'connectionReady': False, 'controlsReady': False, 'controlsState': 'unavailable',
                 'reason': 'status_unavailable'}
        state = None
        try:
            state = self._state()
            facts['setupComplete'] = bool(state and (state['complete'] or self._prepared(state)))
        except Exception:
            pass
        phones = None
        try:
            phones = []
            for device in self.usb_root.iterdir():
                try:
                    if (device / 'idVendor').read_text().strip().lower() == '05ac' and (device / 'idProduct').read_text().strip().startswith('12'):
                        phones.append((device / 'serial').read_text().strip().replace('-', '').upper())
                except FileNotFoundError:
                    continue
        except OSError:
            phones = None
        if state is None:
            if facts['setupComplete'] is False:
                facts['usb'] = 'disconnected' if phones == [] else 'untrusted' if phones else 'unknown'
                facts.update(controlsState='pending', reason='setup_required')
            return self.status_producer.produce(facts, started)
        # A controls connection is independent of the cable and its trust state.
        controls_blocked = True
        controls_paused = False
        try:
            status = self.hid('status', timeout=1)
            if type(status.get('connected')) is not bool or type(status.get('paused')) is not bool:
                raise ValueError('Invalid controls connection status')
            controls_blocked = status.get('paused') is not False
            controls_paused = status.get('paused') is True
            facts['bluetooth'] = 'connected' if bluetooth_ready({**status, 'paused': False}, state['address']) else 'disconnected'
            self._say_bluetooth(bluetooth_reason(status, state['address']), status)
        except Exception as error:
            self._say_bluetooth('unread', error=error)
        attachment = None
        try:
            if phones is None:
                raise OSError('USB status is unavailable')
            if not phones:
                facts['usb'] = 'disconnected'
            elif phones != [state['serial']]:
                facts['usb'] = 'changed'
            else:
                guard = self._guard(state['serial'])
                controls_paused = controls_paused or guard.stop_file.exists()
                controls_blocked = controls_blocked or controls_paused
                attachment = guard.physical_attachment_id()
                try:
                    udids = self.runner(['idevice_id', '-l'], timeout=2).splitlines()
                    facts['usb'] = 'connected' if udids == [state['udid']] else 'untrusted'
                except Exception:
                    facts['usb'] = 'unknown'
                if guard.physical_attachment_id() != attachment:
                    facts['usb'] = 'changed'
        except Exception:
            facts['usb'] = 'unknown'
        frame = None
        if facts['usb'] == 'connected' and not controls_paused and self.capture_paused():
            facts['screen'] = 'paused'  # never turned on for a status check: the phone would show 9:41
        elif facts['usb'] == 'connected' and not controls_paused:
            try:
                frame = self.capture(self._guard(state['serial']), state['address'])
                if frame is None:
                    raise ValueError('Capture did not produce a frame')
                facts['screen'] = 'fresh'
                if self._guard(state['serial']).physical_attachment_id() != attachment:
                    facts.update(usb='changed', screen='unknown')
            except Exception as error:
                facts['screen'] = ('unanswered' if self._stopped_answering() else
                                   'stale' if getattr(error, 'code', None) == 'screen_stale' else 'unavailable')
        facts['attachmentId'] = attachment_fingerprint(attachment) if facts['usb'] == 'connected' else None
        reason = ('status_unavailable' if facts['setupComplete'] is None else
                  {'unknown': 'status_unavailable', 'disconnected': 'phone_disconnected',
                   'changed': 'phone_changed', 'untrusted': 'phone_untrusted'}.get(facts['usb']) or
                  {'unknown': 'status_unavailable', 'disconnected': 'bluetooth_disconnected'}.get(facts['bluetooth']) or
                  ('controls_paused' if controls_paused else
                   'screen_unavailable' if facts['screen'] != 'fresh' else
                   'setup_required' if not facts['setupComplete'] else 'ready'))
        facts['connectionReady'] = reason == 'ready'
        enabled = False
        try:
            enabled = facts['connectionReady'] and not controls_blocked and self._complete() and self.measurement(state, frame)
        except Exception:
            pass
        # A failed preparation belongs to the time on the cable it happened in. Unplugging is what most
        # often fails one, and the phone plugged in again has not failed anything.
        if self.controls_state != 'failed':
            self._controls_failed_on = _NOT_SEEN
        elif self._controls_failed_on is _NOT_SEEN:
            self._controls_failed_on = attachment
        elif attachment is not None and attachment != self._controls_failed_on:
            self.controls_state, self._controls_failed_on = None, _NOT_SEEN
        facts['controlsState'] = 'unavailable' if controls_paused else self.controls_state or ('ready' if enabled else 'pending')
        facts['controlsReady'] = bool(enabled and facts['controlsState'] == 'ready')
        facts['reason'] = reason
        return self.status_producer.produce(facts, started)

    def control_readiness(self):
        value = self.snapshot()
        return {key: value[key] for key in ('connectionReady', 'controlsReady')} | {'attachmentId': self.current_attachment()}

    def disable_controls(self):
        with self._locked():
            update_settings(self.device_env, {'AIRTAP_INPUT_ENABLED': 'false'})
            state = self._state()
            if state:
                try:
                    if state['complete'] and not self._prepared(state):
                        self._save_phone(self.prepared_path, PREPARED, state)
                finally:
                    self._save({**state, 'complete': False})

    def prepare_controls(self, *, expected_attachment, ensure_authorized, remaining_seconds):
        with self._locked():
            check, remaining = self._callbacks(ensure_authorized, remaining_seconds)
            state = self._state()
            try:
                check()
                if state is None or not (self._prepared(state) or self._complete()):
                    raise PhoneSetupError('phone_not_bound', 'finish_phone_connection_setup')
                if not self._prepared(state):
                    self._save_phone(self.prepared_path, PREPARED, state)
                attachment = self._discover(check, remaining)
                if attachment.identity != expected_attachment:
                    raise PhoneSetupError('phone_changed', 'reconnect_same_phone_and_retry')
                frame = self._wake(state, attachment, check, remaining)
                reused = self.measurement(state, frame)
                if not reused:
                    update_settings(self.device_env, {'AIRTAP_INPUT_ENABLED': 'false'})
                    self._save({**state, 'complete': False})
                    phase = self.controls_state
                    self.controls_state = 'calibrating'
                    try:
                        self.request_capture(check=check)
                        self.calibrator(ensure_authorized=check, remaining_seconds=remaining)
                    finally:
                        self.controls_state = phase
                    frame = self._ready(state, attachment, check)
                    if not self.measurement(state, frame):
                        raise PhoneSetupError('calibration_failed', 'keep_phone_unlocked_still_and_retry')
                check()
                self._save({**state, 'complete': True})
                check()
                update_settings(self.device_env, {'AIRTAP_INPUT_ENABLED': 'true'})
                check()
                return {'status': 'ready', 'calibration': 'reused' if reused else 'measured',
                        'requiresFreshObservation': True}
            except BaseException:
                update_settings(self.device_env, {'AIRTAP_INPUT_ENABLED': 'false'})
                if state:
                    try:
                        if state['complete'] and not self._prepared(state):
                            self._save_phone(self.prepared_path, PREPARED, state)
                    finally:
                        self._save({**state, 'complete': False})
                raise
            finally:
                self.release_capture()  # a task's step, as the wake is: root's ask goes when it ends

    def _callbacks(self, ensure_authorized, remaining_seconds):
        check = lambda: authorized(ensure_authorized, remaining_seconds)
        return check, check

    def _complete_serial(self):
        state = self._state()
        if state is not None:
            return state['serial']
        return self._hardware().get('AIRTAP_PHONE_SERIAL', '').replace('-', '').upper() or None

    def status(self, *, ensure_authorized=None, remaining_seconds=None):
        try:
            with self._locked():
                self.last_verified_serial = None
                check, remaining = self._callbacks(ensure_authorized, remaining_seconds)
                check()
                snapshot = self.snapshot()
                def result(*args):
                    # Legacy setup clients validate this exact result schema.
                    # The same snapshot travels through root IPC/cloud instead.
                    return self._result(*args)
                if self._complete() and snapshot['connectionReady']:
                    self.last_verified_serial = self._complete_serial()
                    return result('complete', 'phone_setup_complete', True)
                state = self._state()
                if state is None:
                    return result('usb_trust', 'connect_unlock_and_trust_usb')
                check()
                if (snapshot['usb'] != 'connected' or snapshot['bluetooth'] != 'connected'
                        or snapshot['screen'] != 'fresh'):
                    instructions = {'phone_disconnected': 'connect_unlock_and_trust_usb',
                        'phone_changed': 'reconnect_original_phone', 'phone_untrusted': 'unlock_phone_and_accept_usb_trust',
                        'bluetooth_disconnected': 'pair_phone_in_bluetooth_settings',
                        'screen_unavailable': 'check_phone_screen_connection'}
                    # Bluetooth is unknown only when the keyboard program did not answer: it is still starting,
                    # or was just restarted. That is a wait, not a failed step, which is what the app made of
                    # `retry_charger_setup` on one charger. One that answers "not paired" is above.
                    waiting = snapshot['reason'] == 'status_unavailable' and snapshot['bluetooth'] == 'unknown'
                    return result('phone_connection', 'wait_for_charger_controls' if waiting
                                  else instructions.get(snapshot['reason'], 'retry_charger_setup'))
                self.last_verified_serial = state['serial']
                if self._prepared(state):
                    return result('phone_prepared', 'phone_connection_ready')
                return result('ready_to_calibrate', 'enable_assistive_touch_keep_screen_still_and_complete')
        except PhoneSetupError:
            raise
        except Exception:
            raise PhoneSetupError('setup_unavailable', 'retry_charger_setup') from None

    def bind(self, *, ensure_authorized=None, remaining_seconds=None):
        try:
            with self._locked():
                self.last_verified_serial = None
                check, remaining = self._callbacks(ensure_authorized, remaining_seconds)
                check()
                if self._complete():
                    return self._pair_again(check, remaining)
                marker = trusted(self.config / 'hardware-prepared.json')
                if json.loads(marker.read_text()) != {'schemaVersion': 1}:
                    raise PhoneSetupError('hardware_not_prepared', 'contact_charger_support')
                attachment, address = self._phone_to_pair(check, remaining)
                check()
                update_settings(self.device_env, {'AIRTAP_INPUT_ENABLED': 'false'})
                check()
                update_settings(self.hardware_env, {'AIRTAP_PHONE_SERIAL': attachment.serial, 'IOS_AGENT_PHONE_ADDRESS': address})
                state = {'serial': attachment.serial, 'udid': attachment.udid, 'address': address, 'complete': False}
                check()
                self._save(state)
                check()
                attachment = self._still_attached(attachment)
                self.runner(['/usr/bin/python3', '-B', '-E', BOOTSTRAP, 'start-hardware'], timeout=min(30, remaining()))
                check()
                # Installed helpers only start services. An active process may
                # still hold the phone binding it read before this one was written, so both are
                # started again, but only when one of them holds another: a second pairing step for
                # the phone already bound restarted the capture too, and Finish then met 19 s with no picture.
                if not self._running_for(attachment.serial, address):
                    self.runner(['systemctl', 'restart', 'airtap-hid.service', 'airtap-mirror.service'],
                                timeout=min(30, remaining()))
                check()
                attachment = self._still_attached(attachment)  # restarting the capture re-enumerates the phone
                ready_deadline = self.monotonic() + min(10, remaining())
                while True:
                    check()
                    try:
                        linked = self._linked(state)
                        break
                    except PhoneSetupError as error:
                        if error.code != 'bluetooth_not_ready':
                            raise
                        left = min(ready_deadline - self.monotonic(), remaining())
                        if left <= 0:
                            raise
                        self.sleep(min(0.1, left))
                # Only the keyboard taken proves the pairing (`_linked`), here as in `_pair_again`. Standby
                # says the phone is paired on the charger's side and connected, which the app's own link
                # makes it after Forget This Device; and it turns true again as an unanswered window closes.
                # A phone whose pairing works takes the keyboard the window offers in under a second
                # (0.6-0.7 s in testing), so asking costs it no more than that.
                if linked:
                    self.hid('cancel_pair')
                else:
                    self._pair_window(attachment, check, remaining, lambda: self._linked(state))
                self.last_verified_serial = attachment.serial
                return self._result('ready_to_calibrate', 'enable_assistive_touch_keep_screen_still_and_complete')
        except PhoneSetupError:
            raise
        except Exception:
            raise PhoneSetupError('setup_unavailable', 'retry_charger_setup') from None

    def _pair_again(self, check, remaining):
        """Pair the finished setup's phone, on the cable now, with the charger again.

        Forget This Device in the iPhone's Settings › Bluetooth deletes the phone's half of the
        pairing and nothing else, so setup stays finished and only the pairing window is reopened:
        the binding, calibration and input stay as they are. Only the keyboard taken by the phone
        now ends it. Standby says only that the phone is connected, which the app's own link to the
        setup service makes it, keys or no keys; in the window the daemon offers the keyboard and
        finds out.
        """
        state = self._state()
        attachment = self._discover(check, remaining)
        linked = lambda: self._linked(state)
        if not linked():
            self._pair_window(attachment, check, remaining, linked)
        self.last_verified_serial = attachment.serial
        return self._result('complete', 'phone_setup_complete', True)

    def _linked(self, state):
        status = self.hid('status')
        return status.get('connected') is True and (status.get('peer') or '').upper() == state['address']

    def _running_for(self, serial, address):
        """Whether the running keyboard and capture programs both hold this phone's binding.

        Asked of the programs, not read from hardware.env: a bind that wrote the file and failed before
        the restart left the file saying one phone and the programs holding another, and every later
        bind then found nothing changed. One that does not answer, or does not say, is started again.
        """
        try:
            keyboard = self.hid('status').get('expected_peer')
            return isinstance(keyboard, str) and keyboard.upper() == address and self.capture_phone() == phone_id(serial)
        except Exception:
            return False

    def _pair_window(self, attachment, check, remaining, paired):
        """Open the charger's pairing window and hold it until `paired()`, a replug or the time runs out.

        While it is held the setup service says so to the app (`pairing_state`), which may then pair this
        phone over Bluetooth LE with one tap. The window is for the phone on the cable and no other: it
        closes the moment that phone leaves, and the daemon removes a pairing made under any other address.
        """
        seconds = min(180, remaining())
        # The phone pairs itself in this window, from the app's prompt or from Settings › Bluetooth; the
        # charger calls no phone. A pairing the daemon already holds is first given PAIRING_CHECK_SECONDS,
        # with the phone connected, to take the keyboard, and is removed if it has not (hid_daemon.py).
        self.hid('pair', seconds=seconds, timeout=10)
        self._set_pairing(PAIRING_OPEN)
        try:
            deadline = self.monotonic() + seconds
            closed_since, reopened = None, False
            while True:
                check()
                attachment = self._still_attached(attachment)
                if paired():
                    return
                window = self._window()
                left = min(deadline - self.monotonic(), remaining())
                if left <= 0:
                    raise self._unpaired(window)
                # The charger closes its window itself once the phone is linked, or when its time is up.
                # Waiting on after that, with no link, is waiting on nothing while every other setup
                # request is turned away.
                if window.get('pairing_open') is not False:
                    closed_since = None
                elif closed_since is None:
                    closed_since = self.monotonic()
                elif self.monotonic() - closed_since >= WINDOW_CLOSED_GRACE_SECONDS:
                    if reopened:
                        raise self._unpaired(window)
                    # Once: the daemon may have been started again under the window.
                    reopened, closed_since = True, None
                    self.hid('pair', seconds=left, timeout=10)
                self.sleep(min(0.25, left))
        finally:
            self._set_pairing(PAIRING_CLOSED)
            try:
                self.hid('cancel_pair')
            except Exception:
                pass

    def _window(self):
        """The daemon's word on its pairing window; nothing when it does not answer."""
        try:
            return self.hid('status')
        except Exception:
            return {}

    def _unpaired(self, window):
        """Why the window ended without a link: nobody answered, or the phone refuses the charger's keys."""
        if window.get('keys_refused') is True:  # the charger removed its own half as often as it may; the phone's half is what is left
            return PhoneSetupError('bluetooth_keys_refused', 'forget_charger_in_iphone_bluetooth_settings_and_retry')
        return PhoneSetupError('bluetooth_pairing_timeout', 'select_charger_in_bluetooth_settings_and_retry')

    def finished_here(self, serial):
        """Whether the iPhone with this USB serial finished setup on this charger (the plug-in beacon says so)."""
        return bool(serial) and self._phones(self.state_path, STATE).get(serial, {}).get('complete') is True

    def activate(self, activity):
        """Point hardware.env and the services at an attached phone that was set up here earlier."""
        # ponytail: switching phones restarts the hardware services (a few seconds); per-serial lookups in the daemons would avoid it
        def waiting():
            serial = attached_serial(self.usb_root)
            current = settings(self.hardware_env).get('AIRTAP_PHONE_SERIAL', '').replace('-', '').upper()
            return serial if serial and serial != current and serial in self._phones(self.state_path, STATE) else None
        if waiting() is None:
            return False
        with activity(), self._locked():
            serial = waiting()
            if serial is None:
                return False
            self._point_at(serial, self._phones(self.state_path, STATE)[serial])
            return True

    def _point_at(self, serial, state):
        update_settings(self.device_env, {'AIRTAP_INPUT_ENABLED': 'false'})
        update_settings(self.hardware_env, {'AIRTAP_PHONE_SERIAL': serial, 'IOS_AGENT_PHONE_ADDRESS': state['address']})
        if state['complete']:
            update_settings(self.device_env, {'AIRTAP_INPUT_ENABLED': 'true'})
        self.runner(['systemctl', 'restart', *HARDWARE_UNITS, 'airtap.service'], timeout=30)

    def forget(self, forgotten):
        """Drop everything this charger holds about one phone, named by its phone id.

        Its owner removed the charger from their account, or deleted the account the Pi keeps
        nothing about a person who has left). Other people's phones
        set up here are not touched. A phone this charger does not know is nothing to do.

        The iPhone keeps its own half of both, which the charger cannot reach. Set up here again, it
        shows Trust This Computer once more, and its owner has to tap Forget This Device in Settings ›
        Bluetooth before it can pair: iOS still holds keys the charger no longer has.
        """
        with self._locked():
            phones = self._phones(self.state_path, STATE)
            serial = next((item for item in phones if phone_id(item) == forgotten), None)
            if serial is None:
                return
            state, removed = phones.pop(serial), []
            # The Trust record is this file; usbmuxd keeps no other copy and reads it when a phone appears (its
            # conf.c). That the phone then asks again has not been tried on a charger.
            for record in self.lockdown.glob('*.plist'):
                if record.stem.replace('-', '').upper() == serial:
                    record.unlink()
                    removed.append('trust')
            calibration = Path(self._hardware().get('IOS_AGENT_STATE_DIR', '/var/lib/airtap-hardware')) / ('pointer-' + serial + '.json')
            if calibration.exists() or calibration.is_symlink():
                calibration.unlink()
                removed.append('calibration')
            # The pairing goes through the keyboard program, which holds BlueZ. If it does not answer, this
            # raises with the phone's record still saved, because that record names the address to remove:
            # the caller asks again later, and what is above is already gone.
            bonded = self.hid('status').get('bonded')
            if not isinstance(bonded, list):
                raise PhoneSetupError('bluetooth_not_ready', 'retry_charger_setup')
            if any(isinstance(item, dict) and str(item.get('address', '')).upper() == state['address'] for item in bonded):
                self.hid('forget', address=state['address'])
                removed.append('pairing')
            self._drop_phone(self.prepared_path, PREPARED, serial)
            self._drop_phone(self.state_path, STATE, serial)
            removed.append('setup')
            if self._hardware().get('AIRTAP_PHONE_SERIAL', '').replace('-', '').upper() == serial:
                attached = attached_serial(self.usb_root)
                if phones:
                    # The keyboard program cannot run with no phone to wait for, and other people's phones
                    # are still set up here. Wait for one of theirs instead, as after any change of phone:
                    # the one on the cable now if it is one of them.
                    # ponytail: otherwise the first by serial; `activate` switches to whichever is plugged in next.
                    other = attached if attached in phones else sorted(phones)[0]
                    self._point_at(other, phones[other])
                else:
                    # No phone is set up here any more: as a charger is before its first phone.
                    update_settings(self.device_env, {'AIRTAP_INPUT_ENABLED': 'false'})
                    update_settings(self.hardware_env, {'AIRTAP_PHONE_SERIAL': '', 'IOS_AGENT_PHONE_ADDRESS': ''})
                    self.runner(['systemctl', 'disable', '--now', *HARDWARE_UNITS], timeout=30)
                    self.runner(['systemctl', 'restart', 'airtap.service'], timeout=30)
                removed.append('binding')
            # A warning so that it is printed: root setup configures no INFO logging.
            LOG.warning('Forgot phone %s: %s', forgotten[:8], ', '.join(removed))

    def prepare(self, *, ensure_authorized=None, remaining_seconds=None):
        """Finish connection setup without calibrating or enabling phone input."""
        try:
            with self._locked():
                self.last_verified_serial = None
                check, remaining = self._callbacks(ensure_authorized, remaining_seconds)
                check()
                if self._complete():
                    state = self._state()
                    if state is not None and not self._prepared(state):
                        self._save_phone(self.prepared_path, PREPARED, state)
                    self.last_verified_serial = state['serial'] if state is not None else self._complete_serial()
                    return self._result('complete', 'phone_setup_complete', True)
                state = self._state()
                if state is None:
                    raise PhoneSetupError('phone_not_bound', 'connect_unlock_and_trust_usb')
                try:
                    # Half of what is left at most: the steps after the wait have their own waits.
                    settle = self.monotonic() + min(PREPARE_SETTLE_SECONDS, remaining() / 2)
                    while True:
                        try:
                            attachment = self._discover(check, remaining)
                            self._ready(state, attachment, check)
                            break
                        except PhoneSetupError as error:
                            if error.code not in SETTLING or self.monotonic() >= settle:
                                raise
                            self.sleep(0.5)
                    check()
                    update_settings(self.device_env, {'AIRTAP_INPUT_ENABLED': 'false'})
                    check()
                    self._save({**state, 'complete': False})
                    check()
                    self._save_phone(self.prepared_path, PREPARED, state)
                    previous_pid = self.pid_reader(min(5, remaining()))
                    since = self.clock()
                    # Ask the running service to re-sample preparation status via SIGHUP instead of
                    # restarting airtap.service (which tore down SSE and caused a 5-15 s
                    # restart + 30 s phone_activity_unavailable). Fall back to restart if it is not
                    # running or does not publish a fresh connectionReady health snapshot within 5 s.
                    refreshed = False
                    if previous_pid > 0:
                        try:
                            self.runner(['systemctl', 'kill', '--signal=HUP', '--kill-who=main', 'airtap.service'],
                                        timeout=min(5, remaining()))
                            reload_deadline = self.monotonic() + min(5, remaining())
                            while True:
                                if self.connection_health(since, None, remaining):
                                    refreshed = True
                                    break
                                check()
                                left = reload_deadline - self.monotonic()
                                if left <= 0:
                                    break
                                self.sleep(min(.25, left))
                        except PhoneSetupError as error:
                            if error.code == 'authorization_expired':
                                raise
                    if not refreshed:
                        since = self.clock()
                        self.runner(['systemctl', 'restart', 'airtap.service'], timeout=min(30, remaining()))
                        deadline = self.monotonic() + min(30, remaining())
                        while not self.connection_health(since, previous_pid, remaining):
                            check()
                            if self.monotonic() >= deadline:
                                raise PhoneSetupError('runtime_not_ready', 'retry_charger_setup')
                            self.sleep(min(.25, deadline - self.monotonic()))
                    check()
                    self.last_verified_serial = attachment.serial
                    return self._result('phone_prepared', 'phone_connection_ready')
                finally:
                    # This step needed one picture. Nothing after it in setup needs the screen, and while video
                    # flows the phone shows 9:41: let go now, not CAPTURE_LINGER seconds on. A task asks again.
                    self.release_capture()
        except PhoneSetupError:
            raise
        except Exception:
            raise PhoneSetupError('setup_unavailable', 'retry_charger_setup') from None

    def complete(self, *, ensure_authorized=None, remaining_seconds=None):
        try:
            with self._locked():
                self.last_verified_serial = None
                check, remaining = self._callbacks(ensure_authorized, remaining_seconds)
                check()
                if self._complete():
                    state = self._state()
                    if state is not None and not self._prepared(state):
                        self._save_phone(self.prepared_path, PREPARED, state)
                    self.last_verified_serial = state['serial'] if state is not None else self._complete_serial()
                    return self._result('complete', 'phone_setup_complete', True)
                state = self._state()
                if state is None:
                    raise PhoneSetupError('phone_not_bound', 'connect_unlock_and_trust_usb')
                attachment = self._discover(check, remaining)
                self._ready(state, attachment, check)
                check()
                self.request_capture(check=check)
                self.calibrator(ensure_authorized=check, remaining_seconds=remaining)
                self._ready(state, attachment, check)
                check()
                try:
                    previous_pid = self.pid_reader(min(5, remaining()))
                    self._save({**state, 'complete': True})
                    check()
                    update_settings(self.device_env, {'AIRTAP_INPUT_ENABLED': 'true'})
                    check()
                    since = self.clock()
                    self.runner(['systemctl', 'restart', 'airtap.service'], timeout=min(30, remaining()))
                    deadline = self.monotonic() + min(30, remaining())
                    while True:
                        check()
                        if self.runtime_health(since, previous_pid, remaining):
                            check()
                            break
                        left = min(deadline - self.monotonic(), remaining())
                        if left <= 0:
                            raise PhoneSetupError('runtime_not_ready', 'retry_charger_setup')
                        self.sleep(min(0.25, left))
                    self._save_phone(self.prepared_path, PREPARED, state)
                except Exception:
                    update_settings(self.device_env, {'AIRTAP_INPUT_ENABLED': 'false'})
                    self._save({**state, 'complete': False})
                    try:
                        self.runner(['systemctl', 'stop', 'airtap.service'], timeout=15)
                    except Exception:
                        pass
                    raise PhoneSetupError('setup_completion_failed', 'retry_charger_setup') from None
                self.last_verified_serial = attachment.serial
                return self._result('complete', 'phone_setup_complete', True)
        except PhoneSetupError:
            raise
        except Exception:
            raise PhoneSetupError('setup_unavailable', 'retry_charger_setup') from None
