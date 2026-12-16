"""Root-authorized control preparation; the runtime only forwards sealed permits."""
import asyncio
import errno
import grp
import hashlib
import hmac
import logging
import os
from pathlib import Path
import pwd
import re
import socket
import sqlite3
import stat
import struct
import threading
import time
import uuid

from .diagnostics import minutes_value, root_diagnostics
from .phone_setup import PhoneSetupError
from . import is_private
from .phone_status import validate_snapshot, attachment_fingerprint
from .setup_activity import setup_activity
from .setup_protocol import (CLOCK_SKEW_SECONDS, SetupError, b64url, decode64, decrypt_jwe, derive_setup_key,
                             encrypt_jwe, json_bytes, strict_json)

PERMIT_TYPE = 'supercharger-controls+jwe'
RESULT_TYPE = 'supercharger-controls-result+jwe'
BINDING = ('v', 'deviceId', 'userId', 'sessionId', 'mode', 'attachmentId', 'requestId', 'challenge')
REASONS = {'not_authorized', 'authorization_expired', 'cancelled', 'phone_changed', 'phone_not_ready',
           'capture_unavailable', 'calibration_failed', 'calibration_timeout', 'setup_unavailable'}
SOCKET_PATH = Path('/run/airtap-controls/controls.sock')
LOG = logging.getLogger(__name__)
CLOCK_SYNC_RETRY_SECONDS = 60


def permit_value(packet, key, purpose=None):
    value = decrypt_jwe(packet, key, PERMIT_TYPE)
    if set(value) != {*BINDING, 'purpose', 'iat', 'exp', 'responseKey'}:
        raise SetupError('not_authorized')
    if (value['v'] != 1 or type(value['v']) is not int or value['purpose'] not in {'prepare-controls', 'wake'}
            or (purpose is not None and value['purpose'] != purpose)):
        raise SetupError('not_authorized')
    if not isinstance(value['deviceId'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', value['deviceId']):
        raise SetupError('not_authorized')
    for name, maximum in (('userId', 256), ('sessionId', 256), ('attachmentId', 512)):
        if not isinstance(value[name], str) or not 1 <= len(value[name]) <= maximum or not value[name].isprintable():
            raise SetupError('not_authorized')
    modes = {'assist', 'explore', 'learn'} if value['purpose'] == 'wake' else {'assist', 'explore'}
    if not isinstance(value['mode'], str) or value['mode'] not in modes:
        raise SetupError('not_authorized')
    try:
        if str(uuid.UUID(value['requestId'])) != value['requestId']:
            raise ValueError()
    except (TypeError, ValueError, AttributeError):
        raise SetupError('not_authorized') from None
    decode64(value['challenge'], 32)
    decode64(value['responseKey'], 32)
    if (type(value['iat']) is not int or type(value['exp']) is not int
            or not 0 < value['exp'] - value['iat'] <= (40 if value['purpose'] == 'wake' else 120)):
        raise SetupError('not_authorized')
    return value


class ControlsService:
    def __init__(self, device_id, setup_key, phone, state_dir, *,
                 cancellation_dir=Path('/var/lib/airtap/permissions/retired'),
                 clock=time.time, monotonic=time.monotonic, activity=setup_activity):
        self.device_id, self.key, self.phone = device_id, derive_setup_key(setup_key), phone
        self.clock, self.monotonic, self.activity = clock, monotonic, activity
        self.cancellation_dir = Path(cancellation_dir)
        self.lock, self.active, self.stopping = asyncio.Lock(), None, threading.Event()
        self.challenge, self.challenge_until, self.challenge_attachment = None, 0, None
        state_dir = Path(state_dir)
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        details = state_dir.lstat()
        if (not state_dir.is_dir() or state_dir.is_symlink() or details.st_uid != os.geteuid()
                or details.st_mode & 0o077):
            raise ValueError('Control preparation state must be private')
        path = state_dir / 'controls.sqlite'
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        details = os.fstat(fd)
        os.close(fd)
        if (not stat.S_ISREG(details.st_mode) or details.st_nlink != 1
                or details.st_uid != os.geteuid() or details.st_mode & 0o077):
            raise ValueError('Control preparation journal must be private')
        self.db = sqlite3.connect(path)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY,digest TEXT NOT NULL,reply TEXT NOT NULL,state TEXT NOT NULL,outcome TEXT NOT NULL)')
        # The pre-dispatch failure receipt prevents replaying interrupted work.
        self.db.execute("UPDATE requests SET state='complete',outcome='blocked' WHERE state='pending'")
        self.db.commit()

    def _challenge(self, attachment):
        if self.challenge is None or attachment != self.challenge_attachment or self.monotonic() >= self.challenge_until:
            self.challenge = b64url(os.urandom(32))
            self.challenge_until = self.monotonic() + 120
            self.challenge_attachment = attachment
        return {'v': 1, 'challenge': self.challenge}

    async def status(self):
        async with self.lock:
            snapshot = validate_snapshot(await asyncio.to_thread(self.phone.snapshot))
            attachment = self.phone.current_attachment()
            if attachment_fingerprint(attachment) != snapshot['attachmentId']:
                attachment = None
            return {key: snapshot[key] for key in ('connectionReady', 'controlsReady', 'controlsState')} | {
                'phoneStatus': snapshot, 'preparationChallenge': self._challenge(attachment)}

    def _fresh(self, value):
        if (self.stopping.is_set() or value['deviceId'] != self.device_id
                or self.challenge is None or not hmac.compare_digest(value['challenge'], self.challenge)
                or self.challenge_attachment != value['attachmentId']):
            raise SetupError('not_authorized')
        now = self.clock()
        if now >= value['exp'] or self.monotonic() >= self.challenge_until:
            raise SetupError('authorization_expired')
        if self.phone.current_attachment() != value['attachmentId']:
            raise SetupError('phone_changed')
        if now + CLOCK_SKEW_SECONDS < value['iat']:
            raise SetupError('clock_not_ready')

    def _reply(self, value, result):
        return encrypt_jwe({**{name: value[name] for name in BINDING}, 'result': result},
                           decode64(value['responseKey'], 32), RESULT_TYPE).decode()

    def _existing(self, value, digest):
        row = self.db.execute('SELECT digest,reply,state FROM requests WHERE id=?', (value['requestId'],)).fetchone()
        if row and not hmac.compare_digest(row[0], digest):
            raise SetupError('not_authorized')
        return row

    async def prepare(self, packet):
        return await self._start(packet, 'prepare-controls')

    async def wake(self, packet):
        return await self._start(packet, 'wake')

    async def _start(self, packet, purpose):
        value = permit_value(packet, self.key, purpose)
        digest = hashlib.sha256(packet.encode()).hexdigest()
        async with self.lock:
            row = self._existing(value, digest)
            if row:
                return {'pending': True} if row[2] == 'pending' else {'reply': row[1]}
            self._fresh(value)
            if self.active is not None:
                raise SetupError('setup_unavailable')
            pending = self._reply(value, {'status': 'blocked', 'reason': 'setup_unavailable'})
            self.db.execute('INSERT INTO requests VALUES(?,?,?,?,?)', (value['requestId'], digest, pending, 'pending', 'blocked'))
            self.db.commit()
            cancelled = threading.Event()
            # The challenge admits this one request. After it is consumed, the
            # signed permit (plus cancellation and attachment) bounds the work;
            # an older, still-valid challenge must not shorten calibration.
            deadline = self.monotonic() + min(120, value['exp'] - self.clock())
            self.challenge = None  # One permit consumes this challenge; exact replays use the journal.
            task = asyncio.create_task(self._run(value, cancelled, deadline))
            self.active = (value['requestId'], digest, cancelled, task)
            if purpose == 'prepare-controls':
                self.phone.controls_state = 'preparing'
            return {'pending': True}

    async def _run(self, value, cancelled, deadline):
        cancel_path = self.cancellation_dir / (hashlib.sha256(value['sessionId'].encode()).hexdigest() + '.stop')

        def ensure():
            if cancelled.is_set() or self.stopping.is_set() or cancel_path.exists() or cancel_path.is_symlink():
                raise SetupError('cancelled')
            if self.monotonic() >= deadline:
                raise SetupError('authorization_expired')
            if self.phone.current_attachment() != value['attachmentId']:
                raise SetupError('phone_changed')

        def work():
            with self.activity():
                try:
                    ensure()
                    operation = self.phone.wake if value['purpose'] == 'wake' else self.phone.prepare_controls
                    result = operation(expected_attachment=value['attachmentId'],
                        ensure_authorized=ensure, remaining_seconds=lambda: max(0, deadline - self.monotonic()))
                    ensure()
                    wake = value['purpose'] == 'wake'
                    if (set(result) != ({'status', 'requiresFreshObservation'} if wake else {'status', 'calibration', 'requiresFreshObservation'})
                            or result['status'] != ('awake' if wake else 'ready')
                            or (not wake and result['calibration'] not in {'reused', 'measured'})
                            or result['requiresFreshObservation'] is not True):
                        raise SetupError('setup_unavailable')
                    return result
                except BaseException:
                    if value['purpose'] == 'prepare-controls':
                        try:
                            self.phone.disable_controls()
                        except Exception:
                            pass
                    raise

        worker = asyncio.create_task(asyncio.to_thread(work))
        try:
            result = await asyncio.shield(worker)
        except asyncio.CancelledError:
            cancelled.set()
            try:
                await worker
            except BaseException:
                pass
            result = {'status': 'blocked', 'reason': 'cancelled'}
        except (SetupError, PhoneSetupError) as error:
            try:
                ensure()
            except SetupError as cause:
                error = cause
            reason = error.code
            # capture_unanswered is setup's own code (phone_setup.CAPTURE_UNANSWERED). The server's list of
            # preparation reasons is closed, and it learns of an unanswered phone from phoneStatus.screen.
            reason = {'screen_not_ready': 'capture_unavailable', 'capture_unanswered': 'capture_unavailable',
                      'bluetooth_not_ready': 'phone_not_ready',
                      'phone_not_bound': 'phone_not_ready', 'setup_configuration_invalid': 'setup_unavailable'}.get(reason, reason)
            result = {'status': 'blocked', 'reason': reason if reason in REASONS else 'setup_unavailable'}
        except Exception:
            result = {'status': 'blocked', 'reason': 'setup_unavailable'}
        if result['status'] == 'blocked':
            LOG.warning('Phone-control operation blocked (%s)', result['reason'])
        reply = self._reply(value, result)
        async with self.lock:
            self.db.execute("UPDATE requests SET reply=?,state='complete',outcome=? WHERE id=?",
                            (reply, result['status'], value['requestId']))
            # A permit lives at most 120 seconds, so only recent replies can be replayed.
            self.db.execute("DELETE FROM requests WHERE state='complete' AND rowid <= (SELECT max(rowid) FROM requests) - 1000")
            self.db.commit()
            self.active = None
            if value['purpose'] == 'prepare-controls':
                self.phone.controls_state = 'failed' if result['status'] == 'blocked' else None

    async def private_prepare(self, private=is_private, *, cancel_id=None):
        """A charger with no AirTap service to sign a preparation permit (this firmware's local mode). Its MCP server
        asks here instead, and root prepares the controls as for a permit: the same phone checks and pointer
        calibration. Only a card flashed private accepts this, and only from the device service's user."""
        if not private() or (cancel_id is not None and not re.fullmatch(r"[0-9a-f]{64}", cancel_id)):
            raise SetupError('not_authorized')
        async with self.lock:
            if self.active is not None:
                raise SetupError('setup_unavailable')
            task = asyncio.create_task(self._run_private_prepare(cancel_id))
            self.active = ('private', None, threading.Event(), task)
            self.phone.controls_state = 'preparing'
        return await asyncio.shield(task)

    async def _run_private_prepare(self, cancel_id):
        deadline = self.monotonic() + 120
        attachment = None

        def ensure():
            if self.stopping.is_set() or (cancel_id and (self.phone.cancel_directory / (cancel_id + '.stop')).exists()):
                raise SetupError('cancelled')
            if self.monotonic() >= deadline:
                raise SetupError('authorization_expired')
            if attachment is None or self.phone.current_attachment() != attachment:
                raise SetupError('phone_changed')

        def work():
            nonlocal attachment
            with self.activity():
                try:
                    attachment = self.phone.current_attachment()
                    ensure()
                    result = self.phone.prepare_controls(expected_attachment=attachment, ensure_authorized=ensure,
                                                         remaining_seconds=lambda: max(0, deadline - self.monotonic()))
                    ensure()
                    if result.get('status') != 'ready' or result.get('calibration') not in {'reused', 'measured'}:
                        raise SetupError('setup_unavailable')
                    return {'status': 'ready', 'calibration': result['calibration']}
                except Exception:
                    try:
                        self.phone.disable_controls()
                    except Exception:
                        pass
                    raise

        result = {'status': 'blocked', 'reason': 'setup_unavailable'}
        try:
            result = await asyncio.to_thread(work)
        except (SetupError, PhoneSetupError) as error:
            reason = {'screen_not_ready': 'capture_unavailable', 'capture_unanswered': 'capture_unavailable',
                      'bluetooth_not_ready': 'phone_not_ready', 'phone_not_bound': 'phone_not_ready'}.get(error.code, error.code)
            result = {'status': 'blocked', 'reason': reason if reason in REASONS else 'setup_unavailable'}
        except Exception:
            LOG.exception('Private phone-control preparation failed')
        finally:
            async with self.lock:
                self.active = None
                self.phone.controls_state = 'failed' if result['status'] == 'blocked' else None
        return result

    async def cancel(self, packet):
        value = permit_value(packet, self.key)
        digest = hashlib.sha256(packet.encode()).hexdigest()
        task = None
        async with self.lock:
            row = self._existing(value, digest)
            if row is None:
                self._fresh(value)
                reply = self._reply(value, {'status': 'blocked', 'reason': 'cancelled'})
                self.db.execute('INSERT INTO requests VALUES(?,?,?,?,?)', (value['requestId'], digest, reply, 'complete', 'blocked'))
                self.db.commit()
                self.challenge = None
            elif row[2] == 'pending' and self.active and self.active[0] == value['requestId']:
                self.active[2].set()
                task = self.active[3]
        if task:
            await asyncio.shield(task)
        return {'cancelled': True}

    async def forget(self, phone_id):
        """Drop what this charger holds about one phone its owner removed.

        No permit, unlike preparation: this can only take away what the charger holds, never read the phone
        or send it input. The worst a runtime that asks wrongly can do is make someone pair and trust again.
        Setup, an update or a control preparation under way holds the charger, and the request is refused;
        the runtime asks again later.
        """
        if not isinstance(phone_id, str) or not re.fullmatch(r'[0-9a-f]{64}', phone_id):
            raise SetupError('not_authorized')

        def work():
            with self.activity():
                self.phone.forget(phone_id)

        await asyncio.to_thread(work)
        return {'forgotten': True}

    async def close(self):
        self.stopping.set()
        if self.active:
            await asyncio.shield(self.active[3])
        self.db.close()


def socket_peer_uid(writer):
    connection = writer.get_extra_info('socket')
    if connection is None or not hasattr(socket, 'SO_PEERCRED'):
        raise SetupError('not_authorized')
    _, uid, _ = struct.unpack('3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    return uid


class RootControlsServer:
    def __init__(self, service, path=SOCKET_PATH, *, owner_uid=0, runtime_uid=None, runtime_gid=None,
                 peer_uid=socket_peer_uid, diagnostics=root_diagnostics):
        self.service, self.path, self.owner_uid = service, Path(path), owner_uid
        self.diagnostics, self.diagnosing = diagnostics, False
        self.runtime_uid = pwd.getpwnam('airtap').pw_uid if runtime_uid is None else runtime_uid
        self.runtime_gid = grp.getgrnam('airtap').gr_gid if runtime_gid is None else runtime_gid
        self.peer_uid, self.server, self.socket_identity = peer_uid, None, None
        self.next_clock_sync = 0.0
        self.next_update_check = 0.0

    async def start(self):
        parent = self.path.parent
        if not parent.exists() and not parent.is_symlink():
            parent.mkdir(mode=0o750, parents=True)
            parent.chmod(0o750)
        details = parent.lstat()
        if (not stat.S_ISDIR(details.st_mode) or details.st_uid != self.owner_uid
                or details.st_mode & 0o777 != 0o750 or details.st_gid not in {0, self.runtime_gid}
                or any(child.name != self.path.name for child in parent.iterdir())):
            raise ValueError('Control preparation socket directory is not trusted')
        os.chown(parent, self.owner_uid, self.runtime_gid)
        if self.path.exists() or self.path.is_symlink():
            details = self.path.lstat()
            if (not stat.S_ISSOCK(details.st_mode) or details.st_uid != self.owner_uid
                    or details.st_gid != self.runtime_gid or details.st_mode & 0o777 != 0o660):
                raise ValueError('Control preparation socket is not trusted')
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(.2)
                if probe.connect_ex(str(self.path)) != errno.ECONNREFUSED:
                    raise ValueError('Control preparation socket is already in use')
            self.path.unlink()
        self.server = await asyncio.start_unix_server(self._handle, self.path, limit=16385)
        os.chown(self.path, self.owner_uid, self.runtime_gid)
        self.path.chmod(0o660)
        details = self.path.lstat()
        self.socket_identity = details.st_dev, details.st_ino

    async def _handle(self, reader, writer):
        try:
            if self.peer_uid(writer) not in {self.owner_uid, self.runtime_uid}:
                raise SetupError('not_authorized')
            raw = await asyncio.wait_for(reader.readline(), 5)
            if not raw.endswith(b'\n') or len(raw) > 16384:
                raise SetupError('not_authorized')
            request = strict_json(raw)
            if request == {'operation': 'status'}:
                response = await self.service.status()
            elif request == {'operation': 'sync-clock'}:
                response = await self._sync_clock()
            elif request == {'operation': 'check-firmware'}:
                response = await self._check_firmware()
            elif set(request) == {'operation', 'permit'} and request['operation'] == 'prepare-controls':
                response = await self.service.prepare(request['permit'])
            elif set(request) == {'operation', 'permit'} and request['operation'] == 'wake':
                response = await self.service.wake(request['permit'])
            elif set(request) == {'operation', 'permit'} and request['operation'] == 'cancel-controls':
                response = await self.service.cancel(request['permit'])
            elif (set(request) == {'operation', 'cancelId'} and request['operation'] == 'private-prepare-controls'
                  and isinstance(request['cancelId'], str)):
                response = await self.service.private_prepare(cancel_id=request['cancelId'])
            elif request == {'operation': 'private-prepare-controls'}:
                response = await self.service.private_prepare()
            elif set(request) == {'operation', 'phoneId'} and request['operation'] == 'forget-phone':
                response = await self.service.forget(request['phoneId'])
            elif set(request) == {'operation', 'minutes'} and request['operation'] == 'diagnostics':
                response = await self._diagnostics(request['minutes'])
            else:
                raise SetupError('not_authorized')
        except SetupError as error:
            response = {'error': error.code if error.code in REASONS | {'clock_not_ready'} else 'not_authorized'}
            LOG.warning('Phone-control request refused (%s)', response['error'])
        except Exception:
            response = {'error': 'setup_unavailable'}
            LOG.warning('Phone-control request refused (setup_unavailable)')
        try:
            writer.write(json_bytes(response) + b'\n')
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def _sync_clock(self):
        # The runtime may nudge the configured time service. It cannot supply a time or a command.
        now = time.monotonic()
        if now < self.next_clock_sync:
            return {'clockSyncRequested': False}
        self.next_clock_sync = now + CLOCK_SYNC_RETRY_SECONDS
        try:
            process = await asyncio.create_subprocess_exec(
                'systemctl', '--no-block', 'try-restart', 'systemd-timesyncd.service',
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            return {'clockSyncRequested': await asyncio.wait_for(process.wait(), timeout=3) == 0}
        except (OSError, asyncio.TimeoutError):
            return {'clockSyncRequested': False}

    async def _check_firmware(self):
        # The caller can only wake the installed updater. The updater still checks the signed
        # release, the backend's maintenance lease and the local setup/activity locks.
        now = time.monotonic()
        if now < self.next_update_check:
            return {'firmwareCheckRequested': False}
        self.next_update_check = now + 15
        try:
            process = await asyncio.create_subprocess_exec(
                'systemctl', '--no-block', 'start', 'airtap-update.service',
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            return {'firmwareCheckRequested': await asyncio.wait_for(process.wait(), timeout=3) == 0}
        except (OSError, asyncio.TimeoutError):
            return {'firmwareCheckRequested': False}

    async def _diagnostics(self, minutes):
        """The journal of the charger's own services, the paired-phone count and the updater's releases, for a
        snapshot a developer asked for. Reading only: the caller chooses the
        number of minutes and nothing else, every line is redacted here before it leaves this process, and
        one request runs at a time, off the event loop that serves setup."""
        try:
            minutes = minutes_value(minutes)
        except ValueError:
            raise SetupError('not_authorized') from None
        if self.diagnosing:
            raise SetupError('setup_unavailable')
        self.diagnosing = True
        try:
            return {'diagnostics': await asyncio.to_thread(self.diagnostics, minutes)}
        finally:
            self.diagnosing = False

    async def close(self):
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
        try:
            details = self.path.lstat()
            if self.socket_identity == (details.st_dev, details.st_ino):
                self.path.unlink()
        except FileNotFoundError:
            pass
