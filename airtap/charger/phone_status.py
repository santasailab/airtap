"""One timestamped, diagnostic view of the phone; never an input permission."""
from pathlib import Path
import hashlib
import re
import threading
import time
import uuid

FIELDS = {'v', 'bootId', 'instanceId', 'sequence', 'ageMs', 'attachmentId', 'setupComplete', 'usb',
          'bluetooth', 'screen', 'connectionReady', 'controlsReady', 'controlsState', 'reason'}
ENUMS = {
    'usb': {'connected', 'disconnected', 'changed', 'untrusted', 'unknown'},
    'bluetooth': {'connected', 'disconnected', 'unknown'},
    # paused: the capture is off on purpose until work needs the screen (mirror_daemon.CAPTURE_REQUEST).
    # unanswered: capture recovery was exhausted on this plug-in (screen.capture_unanswered).
    'screen': {'fresh', 'stale', 'unavailable', 'unknown', 'paused', 'unanswered'},
    'controlsState': {'pending', 'preparing', 'calibrating', 'ready', 'failed', 'unavailable'},
    'reason': {'ready', 'setup_required', 'phone_disconnected', 'phone_changed', 'phone_untrusted',
               'bluetooth_disconnected', 'screen_unavailable', 'status_unavailable', 'controls_paused'},
}


def bluetooth_ready(status, address):
    """The HID daemon's status: this phone has the keyboard, or is on standby (the next input offers it one).
    A phone that left the last one untaken is not on standby (`keys_refused`)."""
    peer = status.get('peer') if status.get('connected') else status.get('expected_peer') if status.get('standby') else None
    return (peer or '').upper() == address.upper() and not status.get('paused')


def bluetooth_reason(status, address):
    """Why this phone's Bluetooth input is not ready (`bluetooth_ready`), as one fixed word; None when it is.

    The phone status the server gets says only connected or disconnected. This is for the charger's own
    log: each word is a different thing to fix. `paused` is the emergency stop. `keys_refused`: paired and
    connected, and the phone did not take the keyboard the last input offered (pair again). `other_peer`:
    the keyboard is held by, or kept for, an address that is not this phone's. `pairing_open`: a pairing
    window is waiting for the phone. `not_paired` and `not_connected` are what the charger's Bluetooth
    lists for the phone. `not_ready` is none of these.
    """
    if bluetooth_ready(status, address):
        return None
    if status.get('paused'):
        return 'paused'
    if status.get('keys_refused'):
        return 'keys_refused'
    if status.get('connected') or status.get('standby'):
        return 'other_peer'
    if status.get('pairing_open'):
        return 'pairing_open'
    bonded = status.get('bonded')
    if not isinstance(bonded, list):
        return 'not_ready'
    mine = [device for device in bonded if isinstance(device, dict) and isinstance(device.get('address'), str)
            and device['address'].upper() == address.upper()]
    if not mine:
        return 'not_paired'
    return 'not_ready' if mine[0].get('connected') else 'not_connected'


def attachment_fingerprint(attachment):
    return None if attachment is None else hashlib.sha256(attachment.encode('utf-8')).hexdigest()


def validate_snapshot(value):
    if not isinstance(value, dict) or set(value) != FIELDS or type(value['v']) is not int or value['v'] != 1:
        raise ValueError('Invalid phone status')
    for name in ('bootId', 'instanceId'):
        if not isinstance(value[name], str) or str(uuid.UUID(value[name])) != value[name]:
            raise ValueError('Invalid phone status generation')
    for name in ('sequence', 'ageMs'):
        if type(value[name]) is not int or not (1 if name == 'sequence' else 0) <= value[name] <= 2**53 - 1:
            raise ValueError('Invalid phone status age or sequence')
    if value['setupComplete'] is not None and type(value['setupComplete']) is not bool:
        raise ValueError('Invalid saved phone setup')
    attachment = value['attachmentId']
    if attachment is not None and (not isinstance(attachment, str) or not re.fullmatch('[0-9a-f]{64}', attachment)):
        raise ValueError('Invalid phone attachment')
    if (value['usb'] == 'connected') != (attachment is not None):
        raise ValueError('Inconsistent phone attachment')
    if any(type(value[name]) is not bool for name in ('connectionReady', 'controlsReady')):
        raise ValueError('Invalid phone readiness')
    for name, allowed in ENUMS.items():
        if not isinstance(value[name], str) or value[name] not in allowed:
            raise ValueError('Invalid phone status state')
    physical = value['usb'] == 'connected' and value['bluetooth'] == 'connected' and value['screen'] == 'fresh'
    if value['connectionReady'] and (value['setupComplete'] is not True or not physical):
        raise ValueError('Inconsistent phone connection readiness')
    if value['controlsReady'] and (not value['connectionReady'] or value['controlsState'] != 'ready'):
        raise ValueError('Inconsistent phone control readiness')
    if (value['reason'] == 'ready') != value['connectionReady']:
        raise ValueError('Inconsistent phone readiness reason')
    return dict(value)


def aged_snapshot(value, elapsed_seconds):
    result = validate_snapshot(value)
    result['ageMs'] += max(0, int(elapsed_seconds * 1000))
    return result


class PhoneStatusProducer:
    def __init__(self, boot_file=Path('/proc/sys/kernel/random/boot_id'), *, clock=time.monotonic):
        self.boot_file, self.clock = Path(boot_file), clock
        self.instance = str(uuid.uuid4())
        self.sequence = 0
        self.lock = threading.Lock()

    def produce(self, facts, started):
        boot = str(uuid.UUID(self.boot_file.read_text().strip()))
        with self.lock:
            self.sequence += 1
            return validate_snapshot({'v': 1, 'bootId': boot, 'instanceId': self.instance,
                'sequence': self.sequence, 'ageMs': max(0, int((self.clock() - started) * 1000)), **facts})
