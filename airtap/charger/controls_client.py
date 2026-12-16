"""Forward opaque preparation permits to the root-owned local setup process."""

import json
from pathlib import Path
import re
import socket
import stat
import struct
import time
from .phone_status import validate_snapshot


CONTROLS_SOCKET = Path('/run/airtap-controls/controls.sock')
MAX_MESSAGE = 16 * 1024
# The redacted journal of seven services: at most 150 lines of 300 characters each (diagnostics.py).
DIAGNOSTICS_MAX_MESSAGE = 512 * 1024


class ControlsUnavailable(RuntimeError):
    pass


class ControlsRejected(ControlsUnavailable):
    """A fixed root refusal received before any preparation was accepted."""

    def __init__(self, reason):
        if reason not in {'not_authorized', 'authorization_expired', 'clock_not_ready'}:
            raise ValueError('Unknown preparation refusal')
        self.reason = reason
        super().__init__('The preparation permit was not accepted')


def _root_peer(connection, owner):
    if not hasattr(socket, 'SO_PEERCRED'):
        raise ControlsUnavailable('Root preparation peer credentials are unavailable')
    _, uid, _ = struct.unpack('3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != owner:
        raise ControlsUnavailable('The preparation process is not trusted')


def preparation_status(value):
    if (not isinstance(value, dict)
            or set(value) != {'connectionReady', 'controlsReady', 'controlsState', 'preparationChallenge', 'phoneStatus'}
            or type(value['connectionReady']) is not bool or type(value['controlsReady']) is not bool
            or not isinstance(value['controlsState'], str)
            or value['controlsState'] not in {'pending', 'preparing', 'calibrating', 'ready', 'failed', 'unavailable'}):
        raise ControlsUnavailable('The preparation status is invalid')
    challenge = value['preparationChallenge']
    if (not isinstance(challenge, dict) or set(challenge) != {'v', 'challenge'} or type(challenge['v']) is not int or challenge['v'] != 1
            or not isinstance(challenge['challenge'], str)
            or not re.fullmatch(r'[A-Za-z0-9_-]{43}', challenge['challenge'])):
        raise ControlsUnavailable('The preparation challenge is invalid')
    if value['controlsReady'] and (not value['connectionReady'] or value['controlsState'] != 'ready'):
        raise ControlsUnavailable('The preparation readiness is inconsistent')
    try:
        snapshot = validate_snapshot(value['phoneStatus'])
        if snapshot['ageMs'] >= 10_000 or any(value[key] != snapshot[key] for key in ('connectionReady', 'controlsReady', 'controlsState')):
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise ControlsUnavailable('The phone status is invalid or stale') from None
    return value


class ControlsClient:
    def __init__(self, path=CONTROLS_SOCKET, *, owner=0, clock=time.monotonic, sleep=time.sleep,
                 peer_check=_root_peer, timeout=150):
        self.path, self.owner = Path(path), owner
        self.clock, self.sleep, self.peer_check = clock, sleep, peer_check
        self.timeout = timeout

    def _exchange(self, value, timeout=5, *, maximum=MAX_MESSAGE, patience=5):
        try:
            parent, target = self.path.parent.lstat(), self.path.lstat()
            if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != self.owner or parent.st_mode & 0o022
                    or not stat.S_ISSOCK(target.st_mode) or target.st_uid != self.owner
                    or target.st_mode & 0o777 != 0o660):
                raise ControlsUnavailable('The preparation socket is not trusted')
            packet = json.dumps(value, separators=(',', ':')).encode() + b'\n'
            if len(packet) > MAX_MESSAGE:
                raise ControlsUnavailable('The preparation request is too large')
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(max(0.001, min(patience, timeout)))
                connection.connect(str(self.path))
                self.peer_check(connection, self.owner)
                connection.sendall(packet)
                raw = bytearray()
                while b'\n' not in raw and len(raw) <= maximum:
                    chunk = connection.recv(min(65536, maximum + 1 - len(raw)))
                    if not chunk:
                        break
                    raw.extend(chunk)
            if len(raw) > maximum or not raw.endswith(b'\n') or raw.count(b'\n') != 1:
                raise ControlsUnavailable('The preparation response is invalid')
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ControlsUnavailable('The preparation response is invalid')
            return result
        except ControlsUnavailable:
            raise
        except (OSError, ValueError, UnicodeError):
            raise ControlsUnavailable('Phone-control preparation is unavailable') from None

    def status(self):
        started = self.clock()
        result = preparation_status(self._exchange({'operation': 'status'}))
        # Include local socket queuing/transport conservatively without using
        # the producer's wall clock or making a received sample new again.
        result['phoneStatus'] = {**result['phoneStatus'], 'ageMs': max(
            result['phoneStatus']['ageMs'], int(max(0, self.clock() - started) * 1000))}
        return preparation_status(result)

    def diagnostics(self, minutes):
        """What only root can read for a diagnostic snapshot, redacted before it left root (diagnostics.py).
        A setup service from before this operation refuses it, which reads here as unavailable."""
        result = self._exchange({'operation': 'diagnostics', 'minutes': minutes}, 30,
                                maximum=DIAGNOSTICS_MAX_MESSAGE, patience=30)
        if set(result) != {'diagnostics'}:
            raise ControlsUnavailable('Root diagnostics are unavailable')
        return result['diagnostics']

    def sync_clock(self):
        try:
            return self._exchange({'operation': 'sync-clock'}) == {'clockSyncRequested': True}
        except ControlsUnavailable:
            return False

    def check_firmware(self):
        try:
            return self._exchange({'operation': 'check-firmware'}) == {'firmwareCheckRequested': True}
        except ControlsUnavailable:
            return False

    def cancel(self, permit):
        try:
            return self._exchange({'operation': 'cancel-controls', 'permit': permit}) == {'cancelled': True}
        except ControlsUnavailable:
            return False

    def forget(self, phone_id):
        """Have root drop what the charger holds about one phone. True once nothing of it is left here."""
        try:
            return self._exchange({'operation': 'forget-phone', 'phoneId': phone_id}) == {'forgotten': True}
        except ControlsUnavailable:
            return False

    def private_prepare(self, cancel_id=None):
        """A private card's own preparation, with no permit (ControlsService.private_prepare). Calibration can take
        up to two minutes."""
        request = {'operation': 'private-prepare-controls'}
        if cancel_id is not None:
            request['cancelId'] = cancel_id
        return self._exchange(request, self.timeout, patience=self.timeout)

    def prepare(self, permit, ensure_authorized):
        return self._operation('prepare-controls', permit, ensure_authorized, self.timeout)

    def wake(self, permit, ensure_authorized):
        return self._operation('wake', permit, ensure_authorized, min(45, self.timeout))

    def _operation(self, operation, permit, ensure_authorized, timeout):
        if not isinstance(permit, str) or not 1 <= len(permit) <= 8192 or not permit.isascii():
            raise ControlsUnavailable('The preparation permit is invalid')
        deadline = self.clock() + timeout
        accepted = False
        try:
            while True:
                ensure_authorized()
                remaining = deadline - self.clock()
                if remaining <= 0:
                    raise ControlsUnavailable('Phone-control preparation took too long')
                result = self._exchange({'operation': operation, 'permit': permit}, remaining)
                ensure_authorized()
                if set(result) == {'reply'} and isinstance(result['reply'], str) and 1 <= len(result['reply']) <= 8192 and result['reply'].isascii():
                    # Only the backend has the response key; this process must
                    # forward the authenticated result without interpreting it.
                    return result
                if (not accepted and set(result) == {'error'} and isinstance(result['error'], str)
                        and result['error'] in {'not_authorized', 'authorization_expired', 'clock_not_ready'}):
                    raise ControlsRejected(result['error'])
                if result != {'pending': True}:
                    raise ControlsUnavailable('The preparation permit was not accepted')
                accepted = True
                self.sleep(min(0.25, max(0, deadline - self.clock())))
        except BaseException:
            self.cancel(permit)
            raise
