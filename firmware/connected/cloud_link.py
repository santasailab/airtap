"""Outbound HTTPS device link. The Pi exposes no public control listener."""

import errno
import hashlib
import hmac
import http.client
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
import random
import re
import queue
import socket
import sqlite3
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Optional

from .grants import ClockNotReady, PhoneUseHold, GrantDenied, session_identity, valid_unlock_payload
from .cloud_transport import (CloudLinkError, CloudLinkHTTPError, DeviceHTTPS, _atomic_config,
                              _kind, report_clock_needs_sync as report_clock_needs_sync, validate_token)
from .runtime import InvalidRequest
from .saved_secrets import valid_changes
from .sequences import run_sequence, valid_sequence_payload
from .contract import CONTRACT_VERSION
from .controls_client import ControlsRejected
from .diagnostics import MAX_MINUTES as DIAGNOSTICS_MAX_MINUTES
from .phone_apps import AppsUnavailable
from .automations import AutomationError, AutomationJournal, AutomationUnsupported, StandaloneAutomationClient, timestamp
from device.hardware.ios_agent.identity import HardwareUnavailable, StaleCapture, attached_serial, phone_id
from device.hardware.ios_agent.capture_readiness import NativeCaptureReadiness


CAPABILITIES = ["observe", "execute"]
LOG = logging.getLogger(__name__)
# One line for each thing the server asks of the phone, kept at INFO by the long-running link (__main__).
# Earlier, a charger that was never asked and one that answered every request looked the same.
OPERATIONS = logging.getLogger(__name__ + '.operations')
# Test logs showed about 10 s from plug-in to the first screen frame, and the phone re-attaches once on the
# way (each attachment change starts this again). A slower mirror still shows a screen not read; raise this
# if it does.
PLUG_IN_SCREEN_GRACE = 20.0
USB_STATUS_RECHECK_SECONDS = 35.0  # the backend needs two unknown USB samples at least 30 seconds apart
# The server offers a phone to forget on every answer until the charger says it has. One that cannot be
# forgotten yet (an operation is running on it, setup or an update holds the charger, the keyboard program
# is not answering) is tried again this often, not on every report.
FORGET_RETRY_SECONDS = 60.0


def _firmware_version(module_file):
    # launch.py starts verified code from its immutable release directory.
    # Never consult the movable current symlink or a backend desired version.
    release = Path(module_file).parent.parent.parent
    try:
        revision = json.loads((release / 'manifest.json').read_text())['sourceRevision']
        return revision if isinstance(revision, str) and re.fullmatch(r'[0-9a-f]{40}', revision) else 'development'
    except PermissionError:
        # Older extractors wrote this public file as root-only under umask 077.
        # This compatibility case is restricted to an already loaded immutable tree.
        match = re.fullmatch(r'pi-([0-9a-f]{40})', release.name)
        return match.group(1) if match and not release.is_symlink() else 'development'
    except (OSError, ValueError, KeyError, TypeError):
        return 'development'


# While the charger has no network at all (no name lookup, no route) an attempt costs nothing and reaches
# nobody, so it is repeated this often and not at the long wait kept for a server that is having trouble.
# A new charger sits without Wi-Fi until its owner sets it up; by then the wait had grown to its longest, and
# the charger first reached the server up to 37 s after it joined Wi-Fi. The app gives that thirty seconds:
# "Wi-Fi connected, but your charger is not online" on a join that had worked.
NO_NETWORK_RETRY_SECONDS = 2.0


def _no_network(error) -> bool:
    seen = set()
    while isinstance(error, BaseException) and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, socket.gaierror):
            return True
        if isinstance(error, OSError) and error.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN):
            return True
        reason = getattr(error, 'reason', None)  # urllib wraps the socket error
        error = reason if isinstance(reason, BaseException) else (error.__cause__ or error.__context__)
    return False


def _clock_settling(error) -> bool:
    """A clockless Pi joining Wi-Fi fails TLS validation until NTP sets the wall clock."""
    seen = set()
    while isinstance(error, BaseException) and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, ssl.SSLCertVerificationError):
            return True
        reason = getattr(error, 'reason', None)
        error = reason if isinstance(reason, BaseException) else (error.__cause__ or error.__context__)
    return False


class StreamUnsupported(CloudLinkError):
    """Only an explicit old-server response permits falling back to polling."""


class DeviceEventStream:
    # 1 MiB since `large-events`: a saved unlock recipe carries its passcode-screen picture (279 to 372 KB when
    # measured), and the old 128 KB made the server withhold it, so every unlock waited on the model.
    MAX_EVENT_BYTES = 1024 * 1024

    def __init__(self, connection, response, connected_socket=None):
        self.connection, self.response = connection, response
        self.socket = connected_socket or connection.sock

    def events(self):
        event, data, size = None, [], 0
        while True:
            raw = self.response.readline(self.MAX_EVENT_BYTES + 1)
            if not raw:
                raise CloudLinkError('Cloud event stream closed')
            size += len(raw)
            if size > self.MAX_EVENT_BYTES:
                raise CloudLinkError('Cloud event exceeds its size limit')
            try:
                line = raw.decode('utf-8').rstrip('\r\n')
            except UnicodeError:
                raise CloudLinkError('Cloud event is invalid') from None
            if not line:
                if event is not None:
                    try:
                        value = json.loads('\n'.join(data))
                    except ValueError:
                        raise CloudLinkError('Cloud event is invalid') from None
                    yield event, value
                event, data, size = None, [], 0
            elif line.startswith('event:'):
                event = line[6:].strip()
            elif line.startswith('data:'):
                data.append(line[5:].lstrip(' '))

    def close(self):
        # Wake a reader blocked on the stream before closing its buffered file.
        if self.socket is not None:
            try:
                self.socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self.connection.close()
        self.response.close()


class HTTPSLinkTransport(DeviceHTTPS):
    def open_stream(self):
        target = urllib.parse.urlsplit(self.backend_url)
        connection_type = http.client.HTTPSConnection if target.scheme == 'https' else http.client.HTTPConnection
        connection = connection_type(target.hostname, target.port, timeout=15)
        try:
            query = urllib.parse.urlencode({'deviceId': self.device_id})
            connection.request('GET', '/v1/device-link/stream?' + query,
                headers={'Authorization': 'Bearer ' + self.token, 'Accept': 'text/event-stream'})
            connected_socket = connection.sock
            response = connection.getresponse()
            if response.status in {404, 405, 426, 501}:
                raise StreamUnsupported('Cloud event stream is not supported')
            if response.status != 200:
                raise CloudLinkHTTPError(response.status)
            if response.getheader('Content-Type', '').split(';')[0].strip() != 'text/event-stream':
                raise CloudLinkError('Cloud event stream has an invalid content type')
            return DeviceEventStream(connection, response, connected_socket)
        except BaseException:
            connection.close()
            raise

    def automation_request(self, method, path, body):
        if method != 'POST' or path not in {'/v1/device-triggers', '/v1/device-events'}:
            raise ValueError('Unsupported automation delivery route')
        request = urllib.request.Request(self.backend_url + path, data=json.dumps(body).encode(), method=method,
            headers={'Authorization': 'Bearer ' + self.token, 'Content-Type': 'application/json'})
        try:
            with self._opener.open(request, timeout=5) as response:
                raw = response.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024:
                raise ValueError()
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError()
            return result
        except urllib.error.HTTPError as error:
            if error.code in {404, 405, 501}:
                raise AutomationUnsupported('This server does not support automation delivery') from None
            raise OSError('Automation delivery is unavailable') from None
        except (OSError, ValueError):
            raise OSError('Automation delivery is unavailable') from None


# A charger has no one to restart it. If one phone operation never returns, every later one is refused
# as "Another device operation is still active", the charger still looks online, and it cannot update
# itself because it is never idle. Ending the process is the way out: systemd starts it again within
# seconds, and the journal marks what was interrupted as uncertain. The limits are far above anything
# that is merely slow: the longest wait any one operation allows itself is ten minutes.
OPERATION_STALL_SECONDS = 900
LINK_STALL_SECONDS = 300  # the link loop comes round at least every few seconds, connected or not
STALLED_EXIT_STATUS = 70


def _without_paused_screen(body):
    """The report for a server older than the paused screen: one the charger cannot read now, as before."""
    phone = body.get('phoneStatus')
    if not phone or phone.get('screen') != 'paused':
        return body
    return {**body, 'phoneStatus': {**phone, 'screen': 'unavailable'}}


def _without_unanswered_screen(body):
    """The report for a server older than the unanswered screen: one the charger cannot read, as before."""
    phone = body.get('phoneStatus')
    if not phone or phone.get('screen') != 'unanswered':
        return body
    return {**body, 'phoneStatus': {**phone, 'screen': 'unavailable'}}


def keep_capture_on():
    try:
        from device.hardware.ios_agent.screen import request_capture
    except ImportError:  # no hardware packages (simulation)
        return
    request_capture(wait=0)


def release_capture():
    try:
        from device.hardware.ios_agent.screen import release_capture as release
    except ImportError:  # no hardware packages (simulation)
        return
    release()


# What the server asks for that never reads the screen: a session of only these asked for no video.
def _outcome(result):
    """What the operations line says of an answer that is not an error: `ok`, or the answer's own status when
    that is not success.

    An input the charger refused (`rejected`), one whose effect is uncertain (`unknown`) and a keep-awake that
    was not sent (`not_sent`) are answers, not errors, and the line used to say `ok` for each: a
    task that could not tap once read as thirty good operations. A run of taps that stopped before its last
    one says `stopped_early`.
    The status is one of the runtime's own words; the answer's message is never written.
    """
    status = result.get('status') if isinstance(result, dict) else None
    if not isinstance(status, str) or not re.fullmatch(r'[a-z_]{1,40}', status):
        return 'ok'
    if status in ('executed', 'sent'):
        return 'stopped_early' if result.get('stopped') else 'ok'
    return status


SCREENLESS_OPERATIONS = frozenset({'apps', 'shared-documents', 'close'})
CAPTURE_FIRST_FRAME_WAIT = 5.0  # an awake phone sends its first picture a second or two after the capture starts


def start_capture():
    """Turn the paused capture on for work that is starting, and give an awake phone time for its first picture,
    so the status check after this reads the phone as it is, not as a capture still starting. A sleeping phone
    sends none: that is waited for here only CAPTURE_FIRST_FRAME_WAIT seconds, and the server then wakes it."""
    try:
        from device.hardware.ios_agent import screen
    except ImportError:  # no hardware packages (simulation)
        return
    screen.request_capture()
    deadline = time.monotonic() + CAPTURE_FIRST_FRAME_WAIT
    while screen.mirror_state().get('state') != 'mirroring' and time.monotonic() < deadline:
        time.sleep(0.2)


def _capture_recovery_exhausted():
    # This only reads mirror.json. A failed or unavailable local hint must never close the cloud link.
    try:
        from device.hardware.ios_agent.screen import capture_unanswered
        return capture_unanswered()
    except (ImportError, OSError, ValueError, TypeError, AttributeError):
        return False


def stalled(now, operation_started, loop_at):
    """Why this process can no longer do its work, or None."""
    if operation_started is not None and now - operation_started > OPERATION_STALL_SECONDS:
        return 'a phone operation has not returned for {:.0f} s'.format(now - operation_started)
    if loop_at is not None and now - loop_at > LINK_STALL_SECONDS:
        return 'the cloud link has not come round for {:.0f} s'.format(now - loop_at)
    return None


def load_config(path: Path) -> dict:
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise ValueError("Device enrollment configuration must be a private regular file (0600)")
    try:
        value = json.loads(path.read_text())
        if not isinstance(value, dict) or set(value) != {"backendUrl", "deviceId", "token"}:
            raise ValueError()
        validate_token(value["token"])
        if not isinstance(value["backendUrl"], str):
            raise ValueError()
        if not isinstance(value["deviceId"], str) or not 1 <= len(value["deviceId"]) <= 256:
            raise ValueError()
        return value
    except (ValueError, TypeError):
        raise ValueError("Device enrollment configuration is invalid") from None


class LinkJournal:
    """Durable completion and latest connection outboxes for one enrollment."""

    def __init__(self, state_dir: Path, token: str):
        path = Path(state_dir)
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        database = path / "cloud-link.sqlite"
        if database.is_symlink():
            raise ValueError("Cloud link journal cannot be a symlink")
        fd = os.open(database, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        os.chmod(database, 0o600)
        self.db = sqlite3.connect(database)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.execute("CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, digest TEXT NOT NULL, state TEXT NOT NULL, completion TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS identity (id INTEGER PRIMARY KEY CHECK(id=1), fingerprint TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS connection_state (id INTEGER PRIMARY KEY CHECK(id=1), attachment TEXT, event TEXT)")
        self.key = hmac.new(token.encode(), b"supercharger-device-link-journal-v1", hashlib.sha256).digest()
        # A native screenshot may include content missing from screen sharing.
        # Journal its request for replay protection, but keep its pixels only in memory.
        self._screenshots = {}
        fingerprint = hashlib.sha256(self.key).hexdigest()
        prior = self.db.execute("SELECT fingerprint FROM identity WHERE id=1").fetchone()
        if prior and prior[0] != fingerprint:
            # Enrollment changed: never send a previous owner's pending screen
            # using the replacement device credential.
            self.db.execute("DELETE FROM requests")
            self.db.execute("DELETE FROM connection_state")
        self.db.execute("INSERT OR REPLACE INTO identity VALUES(1,?)", (fingerprint,))
        for (request_id,) in self.db.execute("SELECT id FROM requests WHERE state='processing'").fetchall():
            self.finish(request_id, {"requestId": request_id, "error": "Device process interrupted; input effect is unknown. Observe before continuing."})
        self.db.commit()
        if prior and prior[0] != fingerprint:
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def close(self):
        self.db.close()

    def record_attachment(self, attachment: Optional[str]):
        row = self.db.execute("SELECT attachment FROM connection_state WHERE id=1").fetchone()
        if row is None or row[0] != attachment:
            event = {"id": str(uuid.uuid4()), "attachmentId": attachment,
                     "occurredAt": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")}
            # A changed physical state supersedes an unsent one. Never replay an
            # obsolete connection after observing that the phone was removed.
            self.db.execute("INSERT OR REPLACE INTO connection_state VALUES(1,?,?)",
                            (attachment, json.dumps(event)))
            self.db.commit()

    def pending_connection(self):
        row = self.db.execute("SELECT event FROM connection_state WHERE id=1").fetchone()
        return json.loads(row[0]) if row and row[0] is not None else None

    def acknowledge_connection(self, event_id: str):
        pending = self.pending_connection()
        if pending is None or pending["id"] != event_id:
            raise CloudLinkError("Cloud acknowledged an unexpected connection event")
        self.db.execute("UPDATE connection_state SET event=NULL WHERE id=1")
        self.db.commit()

    def pending(self):
        row = self.db.execute("SELECT id,completion FROM requests WHERE state='completed' ORDER BY rowid LIMIT 1").fetchone()
        if row is None:
            return None
        return self._screenshots.get(row[0]) or json.loads(row[1])

    def acknowledge(self, request_id: str):
        pending = self.pending()
        if pending is None or pending["requestId"] != request_id:
            raise CloudLinkError("Cloud acknowledged an unexpected request")
        self._screenshots.pop(request_id, None)
        self.db.execute("UPDATE requests SET state='acknowledged',completion=NULL WHERE id=?", (request_id,))
        # An acknowledged row only refuses a replay, and the request's permission is dead
        # within 120 seconds. Keep the newest 1,000 so the journal does not grow with every look.
        self.db.execute("DELETE FROM requests WHERE state='acknowledged' AND rowid <= (SELECT max(rowid) FROM requests) - 1000")
        self.db.commit()
        # secure_delete clears removed content; truncate the old WAL as well.
        # The state directory still needs private storage and retention controls.
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def begin(self, request: dict) -> bool:
        identity = {key: request[key] for key in ("operation", "session", "payload")}
        digest = hmac.new(self.key, json.dumps(identity, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(), hashlib.sha256).hexdigest()
        row = self.db.execute("SELECT digest,state FROM requests WHERE id=?", (request["requestId"],)).fetchone()
        if row:
            if row[0] != digest:
                raise CloudLinkError("Cloud request ID was reused with different content")
            if row[1] == "acknowledged":
                self.finish(request["requestId"], {"requestId": request["requestId"], "error": "Request was already completed; it will not be replayed."})
            return False
        if self.pending() is not None:
            raise CloudLinkError("Cloud must acknowledge the previous completion before sending work")
        self.db.execute("INSERT INTO requests VALUES(?,?,?,NULL)", (request["requestId"], digest, "processing"))
        self.db.commit()
        return True

    def finish(self, request_id: str, completion: dict, *, screenshot=False):
        if screenshot and "result" in completion:
            self._screenshots[request_id] = completion
            completion = {"requestId": request_id, "error": "Screenshot interrupted. Do not repeat the capture."}
        self.db.execute("UPDATE requests SET state='completed',completion=? WHERE id=?",
                        (json.dumps(completion, allow_nan=False), request_id))
        self.db.commit()


def diagnostics_request(value):
    """The server's request for a diagnostic snapshot, or an error. It names how many minutes of journal to
    read and how long the request stands, in seconds from now: the charger's clock may not be set."""
    if (not isinstance(value, dict) or set(value) != {'requestId', 'minutes', 'expiresInSeconds'}
            or not isinstance(value['requestId'], str) or not re.fullmatch(r'[0-9a-f-]{36}', value['requestId'])
            or type(value['minutes']) is not int or not 1 <= value['minutes'] <= DIAGNOSTICS_MAX_MINUTES
            or type(value['expiresInSeconds']) is not int or not 1 <= value['expiresInSeconds'] <= 600):
        raise CloudLinkError('Cloud diagnostics request is invalid')
    return value


def validate_response(value: Any) -> dict:
    if not isinstance(value, dict):
        raise CloudLinkError("Cloud link response is invalid")
    result = dict(value)
    result.pop('automationConfig', None)
    if result.pop('checkFirmware', True) is not True:
        raise CloudLinkError('Cloud firmware check request is invalid')
    if 'onboardingFirmwareCheck' in result and (
            result.pop('onboardingFirmwareCheck') is not True or value.get('checkFirmware') is not True):
        raise CloudLinkError('Cloud onboarding firmware check request is invalid')
    forget = result.pop('forgetPhones', None)
    if forget is not None and (not isinstance(forget, list) or len(forget) > 100 or any(
            not isinstance(item, str) or not re.fullmatch(r'[0-9a-f]{64}', item) for item in forget)):
        raise CloudLinkError('Cloud forget request is invalid')
    if 'secrets' in result and not valid_changes(result.pop('secrets')):
        raise CloudLinkError('Cloud saved-secret changes are invalid')
    if 'diagnosticsRequest' in result:
        try:
            diagnostics_request(result.pop('diagnosticsRequest'))
        except CloudLinkError:
            # Optional log collection cannot invalidate a command or acknowledgment.
            value = {key: item for key, item in value.items() if key != 'diagnosticsRequest'}
    trigger_ack = result.pop('acknowledgedTriggerIds', None)
    if trigger_ack is not None and (not isinstance(trigger_ack, list) or len(trigger_ack) > 100 or any(not isinstance(item, str) for item in trigger_ack)):
        raise CloudLinkError('Cloud trigger acknowledgments are invalid')
    ack = result.pop("acknowledgedRequestId", None)
    if ack is not None and (not isinstance(ack, str) or not 1 <= len(ack) <= 256):
        raise CloudLinkError("Cloud completion acknowledgment is invalid")
    if "acknowledgedConnectionEventId" in result:
        connection_ack = result.pop("acknowledgedConnectionEventId")
        try:
            if not isinstance(connection_ack, str) or str(uuid.UUID(connection_ack)) != connection_ack.lower():
                raise ValueError()
        except ValueError:
            raise CloudLinkError("Cloud connection acknowledgment is invalid") from None
    if set(result) == {"idle"} and result["idle"] is True:
        return value
    if set(result) != {"requestId", "operation", "session", "grant", "payload"}:
        raise CloudLinkError("Cloud command fields are invalid")
    if not isinstance(result["requestId"], str) or not 1 <= len(result["requestId"]) <= 256:
        raise CloudLinkError("Cloud request ID is invalid")
    if (not isinstance(result["operation"], str) or result["operation"] not in {"observe", "apps", "shared-documents", "dialog-screenshot", "execute", "sequence", "close", "unlock", "prepare-controls", "wake", "keepalive"}
            or not isinstance(result["grant"], str)):
        raise CloudLinkError("Cloud command operation or permission is invalid")
    session_identity(result["session"])
    if not isinstance(result["payload"], dict):
        raise CloudLinkError("Cloud command payload is invalid")
    if result["operation"] == "dialog-screenshot":
        payload = result["payload"]
        if (set(payload) != {"observationId"} or not isinstance(payload["observationId"], str)
                or not 1 <= len(payload["observationId"]) <= 256):
            raise CloudLinkError("Invalid screenshot request")
    if result["operation"] == "shared-documents":
        source = result["payload"].get("source")
        if set(result["payload"]) != {"source"} or (source is not None and
                (not isinstance(source, dict) or not {"name", "bundleId"} <= set(source) <= {"name", "bundleId", "page", "checklists"}
                 or ("checklists" in source and source["checklists"] is not True)
                 or ("page" in source and (type(source["page"]) is not int or not 0 <= source["page"] < 50))
                 or not isinstance(source["name"], str) or not 0 < len(source["name"]) <= 120
                 or not isinstance(source["bundleId"], str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,255}", source["bundleId"]))):
            raise CloudLinkError("Invalid shared document request")
    if result["operation"] == "apps" and result["payload"]:
        payload = result["payload"]
        known = payload.get("knownIcons", [])
        if (payload.keys() - {"icons", "knownIcons"} or payload.get("icons") is not True
                or not isinstance(known, list) or len(known) > 600
                or not all(isinstance(key, str) and re.fullmatch(r"[0-9a-f]{64}", key) for key in known)):
            raise CloudLinkError("Invalid app inventory request")
    if result["operation"] in {"observe", "close", "keepalive"} and result["payload"]:
        raise CloudLinkError("Cloud observation/close payload must be empty")
    if result['operation'] == 'unlock' and not valid_unlock_payload(result['payload']):
        raise CloudLinkError('Cloud unlock payload is invalid')
    if result['operation'] == 'sequence' and not valid_sequence_payload(result['payload']):
        raise CloudLinkError('Cloud sequence payload is invalid')
    if result['operation'] in {'prepare-controls', 'wake'} and (set(result['payload']) != {'permit'}
            or not isinstance(result['payload']['permit'], str) or not 1 <= len(result['payload']['permit']) <= 8192):
        raise CloudLinkError('Cloud preparation payload is invalid')
    return value


class CloudLink:
    def __init__(self, transport: HTTPSLinkTransport, granted_runtime, state_dir: Path, *, automation_dir=None,
                 watch_observe=None, clock=time.time, setup_ready: Optional[bool] = None, monotonic=time.monotonic,
                 phone_serial=None, native_capture_ready=None, diagnostics=None):
        self.transport, self.runtime = transport, granted_runtime
        # collect(minutes, link) -> snapshot (diagnostics.py), or None for a link that offers none.
        self.diagnostics = diagnostics
        self._diagnostics_probe_at = 0  # until then the server is not told this charger can send a snapshot
        # Whether the server last took `boot-history`: only then may a snapshot carry the boot record and kept files.
        self._boot_history_probe_at, self.boot_history = 0, False
        self._diagnostics_thread, self._diagnostics_answered = None, []
        self.phone_serial = phone_serial or attached_serial
        self.native_capture_ready = native_capture_ready or NativeCaptureReadiness()
        # Root sampling runs after the stream handshake. Modern chargers must
        # advertise the modern contract from their first report, even before a
        # matching phone has been observed; only legacy connectors omit it.
        self._preparation = ({'phoneStatus': None, 'connectionReady': False, 'controlsReady': False,
                              'controlsState': 'unavailable'}
                             if getattr(granted_runtime, 'controls_client', None) is not None else None)
        self.setup_ready = False if self._preparation is not None else setup_ready
        self.monotonic, self._preparation_at = monotonic, None
        self._preparation_attachment = None
        self.authenticated_at = None
        self._reported_at = None  # monotonic: the wall clock jumps when the Pi first syncs its time
        self._next_clock_sync_at = 0.0
        self.state_dir = Path(state_dir)
        self.journal = LinkJournal(state_dir, transport.token)
        self.clock, self.watch_observe = clock, watch_observe
        self.automations = AutomationJournal(automation_dir or Path(state_dir) / 'automations', transport.device_id, transport.token, clock)
        self._phone_use_probe_at = 0
        self._unlock_replay_probe_at = 0
        self._unlock_recipe_probe_at = 0
        self._app_sign_in_probe_at = 0
        self._tap_runs_probe_at = 0  # until then the server is not told this charger sends runs of taps itself
        self._sequence_probe_at = 0  # nor that it runs a move, its steps and the look after as one command
        self._screenshot_probe_at = 0
        self._firmware_check_probe_at = 0
        self._onboarding_firmware_check_probe_at = 0
        self._last_firmware_check_at = float('-inf')
        self._setup_cable_proof_probe_at = 0  # until then the server is not told this charger attests fresh cable plug-in on setup
        self._notification_center_probe_at = 0
        self._scroll_from_probe_at = 0  # until then the server is not told this charger starts a scroll at a point
        self._drag_path_probe_at = 0  # until then the server is not told this charger drags along a path of points
        self._flick_probe_at = 0  # nor that it can let go of a drag while still moving
        self._private_input_probe_at = 0  # until then the server is not told this charger types private details
        self._large_events_probe_at = 0  # until then the server is not told this charger reads events up to 1 MiB
        self._message_clipboard_probe_at = 0
        self._weekly_schedules_probe_at = 0  # until then the server is not told this charger accepts weekly schedule rules
        self._forget_probe_at = 0  # until then the server is not told this charger forgets phones (_post_report)
        self._saved_secrets_probe_at = 0  # until then the server is not told what this charger keeps (saved_secrets.py)
        self._report_secrets = False  # what is kept changed: say so now, the server is waiting to hear it
        self._forget_at = 0  # monotonic: when a forget that could not be done may be tried again
        self._paused_screen_probe_at = 0  # until then the server is sent no paused screen (_without_paused_screen)
        self._unanswered_screen_probe_at = 0  # the same for the unanswered screen (_without_unanswered_screen)
        self._automation_probe_at = 0
        self._automation_supported = True
        self._watch_capture_at = 0
        self._screen_session = None  # the session whose step last asked for the screen (_session_closed)
        self._closed_session = None  # the session the server closed last
        self._automation_wake = threading.Event()
        self._automation_stop = threading.Event()
        self._automation_worker = None
        self._worker = None
        self._worker_started = None  # monotonic, while an operation is running
        self._loop_at = None  # monotonic: when the link loop last came round
        self._give_up = lambda: os._exit(STALLED_EXIT_STATUS)
        self._completed = queue.Queue()
        # Ends the pause between idle polls early: a finished operation has a result to report, and
        # a result the server has taken is usually followed by the next command.
        self._poll_now = threading.Event()
        set_wake = getattr(granted_runtime, 'set_phone_use_wake', None)
        if set_wake is not None:
            set_wake(self._poll_now.set)
        self._refresh_status = threading.Event()
        self._retry_wake = threading.Event()
        self._signal_wake = False
        # Called when the stream opens or the server asks for a report now: something it holds for this charger may
        # have changed. The notification listener fetches its list again then, instead of asking on a short timer.
        self.on_nudge = None
        self._status_thread = None
        self.firmware_version = _firmware_version(__file__)

    def enable_signal_wake(self):
        """Allow SIGHUP/wake() to interrupt retry backoff sleeps immediately."""
        self._signal_wake = True

    def wake(self):
        """Refresh preparation status immediately and end any retry backoff sleep (called on SIGHUP)."""
        self._refresh_status.set()
        self._poll_now.set()
        self._retry_wake.set()

    def _healthy(self):
        from .maintenance import maintenance_state
        try:
            maintenance = maintenance_state()
        except (OSError, ValueError):
            maintenance = None
        busy = self._worker is not None and self._worker.is_alive()
        _atomic_config(self.state_dir / "health.json", {
            "protocolVersion": "1", "pid": os.getpid(), "updatedAt": time.time(),
            "busy": busy,
            **({"authenticatedAt": self.authenticated_at} if self.authenticated_at is not None else {}),
            **({"setupReady": self.setup_ready} if self.setup_ready is not None else {}),
            **({key: self._preparation[key] for key in ('connectionReady', 'controlsReady', 'controlsState')}
               if self._preparation is not None else {}),
            **({'phoneStatus': self._phone_status()} if self._preparation is not None else {}),
            **({"maintenanceToken": maintenance["maintenanceToken"]} if maintenance and not busy else {}),
        })

    def _phone_status(self):
        from .phone_status import aged_snapshot
        value = self._preparation.get('phoneStatus') if self._preparation is not None else None
        return None if value is None else aged_snapshot(value, self.monotonic() - self._preparation_at)

    def close(self):
        set_wake = getattr(self.runtime, 'set_phone_use_wake', None)
        if set_wake is not None:
            set_wake(None)
        self._automation_stop.set()
        self._automation_wake.set()
        self.runtime.stop()
        if self._automation_worker is not None:
            # Network deliveries have a five-second timeout. Never close their journal underneath them.
            self._automation_worker.join()
        if self._worker is not None:
            self._worker.join(timeout=5)
        if self._status_thread is not None:
            self._status_thread.join(timeout=6)
        self._drain_worker()
        self.automations.close()
        self.journal.close()

    def _drain_worker(self):
        try:
            completion, screenshot = self._completed.get_nowait()
        except queue.Empty:
            return
        self.journal.finish(completion["requestId"], completion, screenshot=screenshot)
        observation = completion.get('result')
        if not screenshot and isinstance(observation, dict) and 'capturedAt' in observation and self._wants_screens():
            self._watch_screen(observation)
        if self._worker is not None:
            self._worker.join()
            self._worker = None
            self._poll_now.set()

    @staticmethod
    def _same_attachment(preparation, sampled_attachment, current):
        from .phone_status import attachment_fingerprint
        phone = preparation.get('phoneStatus') if preparation is not None else None
        if phone is None:
            return True
        if (phone['usb'], phone['reason']) in {('untrusted', 'phone_untrusted'), ('unknown', 'status_unavailable')}:
            # v1 omits the trusted fingerprint when usbmux cannot vouch for the phone.
            # Such a negative belongs only to the cable attachment present throughout the probe.
            return (phone['attachmentId'] is None and sampled_attachment == current
                    and not phone['connectionReady'] and not phone['controlsReady']
                    and not preparation['connectionReady'] and not preparation['controlsReady'])
        if phone['attachmentId'] == attachment_fingerprint(current):
            return True
        return (current is None and phone['reason'] == 'controls_paused'
                and not preparation['connectionReady'] and not preparation['controlsReady'])

    def _remember_preparation(self, preparation, sampled_at, sampled_attachment):
        if preparation is not None:
            self._preparation = preparation
            self._preparation_at = sampled_at
            self._preparation_attachment = sampled_attachment
            self.setup_ready = preparation['controlsReady']

    def _wants_screens(self):
        ready = self._preparation['connectionReady'] if self._preparation is not None else self.setup_ready is not False
        return ready and self.automations.wants_screens()

    def _watch_screen(self, observation, wake=True):
        if not self._wants_screens():
            return
        from .watcher import observation_fingerprint
        try:
            self.automations.screen(observation_fingerprint(observation, self.clock()), self.clock(), observation.get('id'))
            if wake:
                self._automation_wake.set()
        except (ValueError, OSError):
            pass

    def _send_automation(self, method, path, body):
        deliver = getattr(self.transport, 'automation_request', None)
        if deliver is None:
            raise AutomationUnsupported('Automation delivery is unavailable')
        response = deliver(method, path, body)
        # The sequential control poll alone owns config ordering. A delayed POST response
        # must not resurrect a rule deleted by a newer control response.
        return {key: value for key, value in response.items() if key != 'automationConfig'}

    def _automation_loop(self):
        # This owns the local deadline independently of the normal 25-second control long poll.
        client = StandaloneAutomationClient(self.automations, self._send_automation, self.clock)
        legacy_retry_at, legacy_failures = 0, 0
        while not self._automation_stop.is_set():
            self._automation_wake.clear()
            now = self.clock()
            try:
                self.automations.tick(now)
                capture_ready = self.native_capture_ready() is not False
                if capture_ready and self.automations.wants_screens() and self.runtime.current_attachment() is not None:
                    # A screen-watching rule needs the capture on while the phone is plugged in, also before the
                    # first picture makes the phone ready (the capture is otherwise off: mirror_daemon.CAPTURE_REQUEST).
                    keep_capture_on()
                if capture_ready and self._wants_screens() and now >= self._watch_capture_at:
                    self._watch_capture_at = now + 2
                    if self.watch_observe is not None and self._worker is None and self.runtime.current_attachment() is not None:
                        from .maintenance import maintenance_state
                        if maintenance_state() is None:
                            self._watch_screen(self.watch_observe(), wake=False)
                client.flush(now)
                legacy = self.automations.pending_legacy(now)
                if legacy and now >= legacy_retry_at:
                    try:
                        self._send_automation('POST', '/v1/device-events', legacy)
                        self.automations.acknowledge_legacy(legacy['eventId'])
                        legacy_failures, legacy_retry_at = 0, now + 1
                    except OSError:
                        legacy_failures += 1
                        legacy_retry_at = now + min(30, 2 ** min(legacy_failures, 5))
                delay = self.automations.next_delay(now)
                pending = self.automations.pending(now)
                if pending:
                    delay = min(delay if delay is not None else 60, max(1, client.next_send - now))
                if legacy:
                    delay = min(delay if delay is not None else 60, max(1, legacy_retry_at - now))
                if self._wants_screens():
                    delay = min(delay if delay is not None else 2,
                                max(0.1, self._watch_capture_at - now) if capture_ready else 2)
                # A cheap local clock check handles manual clock adjustments; no network read is made here.
                self._automation_wake.wait(min(60, delay) if delay is not None else None)
            except (OSError, ValueError, RuntimeError):
                self._automation_wake.wait(5)

    def _session_closed(self, session_id):
        """The session that was using the screen takes this process's ask back, so video stops now and the phone
        shows its own status bar again, not CAPTURE_LINGER seconds on: once a task ends or moves on to writing
        its report, the screen is no longer needed. The next session's first step asks again.
        A session that never looked (the app-list read, the idle read) takes nothing back: its close can arrive
        while a task is starting."""
        self._closed_session = session_id
        if self._screen_session == session_id:
            self._screen_session = None
            self._let_capture_go()

    def _let_capture_go(self):
        # A screen-watching rule asks under this same user (keep_capture_on), and its video stays. Phone setup
        # asks as root, in a file of its own that this never touches.
        try:
            if not self.automations.wants_screens():
                release_capture()
        except Exception:  # noqa: BLE001 - a close must not fail on this: video left on runs out by itself
            pass

    def _perform(self, response: dict) -> dict:
        started = time.monotonic()
        operation, session_id = response.get('operation'), response['session']['id']
        looks = operation not in SCREENLESS_OPERATIONS
        if looks:
            self._screen_session = session_id
        try:
            completion = self._answer(response)
        finally:
            # A step still running when its session was closed went on asking for the screen until it noticed.
            if looks and self._closed_session == session_id:
                self._let_capture_go()
        if operation == 'close' and 'result' in completion:
            self._session_closed(session_id)
        error = completion.get('error')
        # Only fixed codes are written: any other refusal can carry request text.
        said = (_outcome(completion.get('result')) if error is None else
                error if isinstance(error, str) and re.fullmatch(r'[a-z_.-]{1,60}', error) else 'refused')
        OPERATIONS.info('Server asked for %s: %s in %.1f s', response.get('operation'), said, time.monotonic() - started)
        return completion

    def _answer(self, response: dict) -> dict:
        request_id = response["requestId"]
        try:
            operation, session, grant, payload = (response[key] for key in ("operation", "session", "grant", "payload"))
            if operation != 'close' and self.native_capture_ready() is False:
                return {"requestId": request_id, "error": "device.updating"}
            if operation == "observe":
                result = self.runtime.observe(session, grant)
            elif operation == "dialog-screenshot":
                result = self.runtime.dialog_screenshot(session, grant, payload["observationId"])
            elif operation == "apps":
                if payload.get("icons"):
                    result = self.runtime.apps(session, grant, with_icons=True, known_icon_ids=payload.get("knownIcons", []))
                else:
                    result = self.runtime.apps(session, grant)
            elif operation == "shared-documents":
                result = self.runtime.shared_documents(session, grant, payload["source"])
            elif operation == "execute":
                result = self.runtime.execute(payload, session, grant)
            elif operation == "sequence":
                # A move, its follow-up steps and the look after, as the looks and moves above, back to back (sequences.py).
                result = run_sequence(self.runtime, payload, session, grant)
            elif operation == "unlock":
                result = self.runtime.unlock(payload, session, grant)
            elif operation == 'prepare-controls':
                # Root runs this step and the wake, asks for the screen itself and takes that ask back when the
                # step ends. This user's ask, made first, keeps video on from there to the task's first look.
                keep_capture_on()
                result = self.runtime.prepare_controls(payload, session, grant)
            elif operation == 'wake':
                keep_capture_on()
                result = self.runtime.wake(payload, session, grant)
            elif operation == 'keepalive':
                keep_capture_on()
                result = self.runtime.keepalive(session, grant)
            else:
                result = self.runtime.close_session(session, grant)
            return {"requestId": request_id, "result": result}
        except PhoneUseHold as error:
            return {"requestId": request_id, "error": str(error)}
        except ClockNotReady:
            LOG.warning('Phone operation held while the charger clock synchronizes')
            return {"requestId": request_id, "error": "device.clock_not_ready"}
        except (GrantDenied, InvalidRequest) as error:
            # A GrantDenied message is one of the fixed reasons in grants.py; other refusals can
            # carry request text, so only their kind is logged.
            LOG.warning('Device %s refused (%s)', response.get('operation'),
                        str(error) if isinstance(error, GrantDenied) else type(error).__name__)
            return {"requestId": request_id, "error": str(error)}
        except Exception as error:
            if response.get('operation') == 'dialog-screenshot':
                return {"requestId": request_id, "error": "Native screenshot unavailable. Do not repeat or guess a button."}
            if response.get('operation') == 'observe':
                code = ('observe.capture_stale' if isinstance(error, StaleCapture) else
                        'observe.capture_unavailable' if isinstance(error, HardwareUnavailable) else
                        'observe.capture_permission' if isinstance(error, PermissionError) else None)
                if code:
                    # Only fixed categories cross the boundary; exception text can contain
                    # phone identifiers, paths, or private capture details.
                    LOG.warning('Phone observation failed (%s)', code)
                    return {"requestId": request_id, "error": code}
            if response.get('operation') == 'shared-documents':
                return {"requestId": request_id, "error": "documents.unavailable"}
            if response.get('operation') == 'apps' and isinstance(error, AppsUnavailable):
                # A fixed message: the phone's app list is personal, and never part of an error.
                LOG.warning('Phone app list unavailable (%s)', error)
                return {"requestId": request_id, "error": 'apps.unavailable'}
            if isinstance(error, ControlsRejected) and error.reason == 'clock_not_ready':
                return {"requestId": request_id, "error": "device.clock_not_ready"}
            if response.get('operation') == 'prepare-controls':
                if isinstance(error, ControlsRejected):
                    code = 'controls.preparation_' + error.reason
                    LOG.warning('Phone-control preparation refused (%s)', code)
                    return {"requestId": request_id, "error": code}
                # The class name only: exception text can carry phone identifiers or paths.
                LOG.warning('Phone-control preparation failed (%s)', type(error).__name__)
                return {"requestId": request_id, "error": "Phone controls could not be prepared; no task action was sent."}
            return {"requestId": request_id, "error": "Device operation failed; an input effect may be uncertain. Observe before continuing."}

    def _start_worker(self, response: dict):
        def perform():
            try:
                completion = self._perform(response)
            except BaseException:
                message = ('Phone-control preparation stopped; no task action was sent.' if response.get('operation') == 'prepare-controls'
                           else 'Device operation interrupted; input effect is unknown. Observe before continuing.')
                completion = {"requestId": response["requestId"], "error": message}
            self._completed.put((completion, response['operation'] == 'dialog-screenshot'))
            if response.get('operation') in {'prepare-controls', 'wake'}:
                self._refresh_status.set()
            self._poll_now.set()
        self._worker = threading.Thread(target=perform, name="cloud-device-operation", daemon=True)
        self._worker_started = self.monotonic()
        self._worker.start()

    def _post_report(self, path, body, now):
        # Keep each older server's supported fields, and periodically probe after an upgrade.
        while True:
            try:
                response = self.transport.post(path, body)
                self.boot_history = 'boot-history' in body['capabilities']
                controls = getattr(self.runtime, 'controls_client', None)
                monotonic_now = self.monotonic()
                if (controls is not None and getattr(self.transport, 'clock_needs_sync', False)
                        and monotonic_now >= self._next_clock_sync_at):
                    self._next_clock_sync_at = monotonic_now + 60
                    threading.Thread(target=controls.sync_clock, name='charger-clock-sync', daemon=True).start()
                return response
            except CloudLinkHTTPError as error:
                if error.status not in {400, 422}:
                    raise
                if 'flick' in body['capabilities']:
                    # The newest word goes first, alone: an older server rejects unknown capability names.
                    self._flick_probe_at = now + 60
                    body = {**body, 'capabilities': [cap for cap in body['capabilities'] if cap != 'flick']}
                    continue
                if 'dialog-screenshot' in body['capabilities']:
                    self._screenshot_probe_at = now + 60
                    body = {**body, 'capabilities': [cap for cap in body['capabilities'] if cap != 'dialog-screenshot']}
                    continue
                if 'sequence' in body['capabilities']:
                    # The newest word goes first, alone: an older server rejects unknown capability names.
                    self._sequence_probe_at = now + 60
                    body = {**body, 'capabilities': [cap for cap in body['capabilities'] if cap != 'sequence']}
                    continue
                if 'savedSecrets' in body:
                    # The newest field goes first, alone: a server from before it refuses the field, and still keeps
                    # the copies itself.
                    self._saved_secrets_probe_at = now + 60
                    body = {key: value for key, value in body.items() if key != 'savedSecrets'}
                    continue
                if 'drag-path' in body['capabilities']:
                    # The newest word goes first, alone: an older server rejects unknown capability names.
                    self._drag_path_probe_at = now + 60
                    body = {**body, 'capabilities': [cap for cap in body['capabilities'] if cap != 'drag-path']}
                    continue
                if 'onboarding-firmware-check' in body['capabilities']:
                    self._onboarding_firmware_check_probe_at = now + 60
                    body = {**body, 'capabilities': [cap for cap in body['capabilities'] if cap != 'onboarding-firmware-check']}
                    continue
                if 'firmware-check' in body['capabilities']:
                    self._firmware_check_probe_at = now + 60
                    body = {**body, 'capabilities': [cap for cap in body['capabilities'] if cap != 'firmware-check']}
                    continue
                if 'message-clipboard' in body['capabilities']:
                    self._message_clipboard_probe_at = now + 60
                    body = {**body, 'capabilities': [cap for cap in body['capabilities'] if cap != 'message-clipboard']}
                    continue
                if 'large-events' in body['capabilities']:
                    # The newest word goes first, alone: an older server rejects unknown capability names.
                    self._large_events_probe_at = now + 60
                    body = {**body, 'capabilities': [cap for cap in body['capabilities'] if cap != 'large-events']}
                    continue
                if 'private-input' in body['capabilities']:
                    # The newest word goes first, alone: an older server rejects unknown capability names.
                    self._private_input_probe_at = now + 60
                    body = {**body, 'capabilities': [cap for cap in body['capabilities'] if cap != 'private-input']}
                    continue
                if 'scroll-from' in body['capabilities']:
                    # The newest word goes first, alone: an older server rejects unknown capability names.
                    self._scroll_from_probe_at = now + 60
                    body = {**body, 'capabilities': [cap for cap in body['capabilities'] if cap != 'scroll-from']}
                    continue
                if 'notification-center' in body['capabilities']:
                    self._notification_center_probe_at = now + 60
                    body = {**body, 'capabilities': [cap for cap in body['capabilities'] if cap != 'notification-center']}
                    continue
                if 'weekly-schedules' in body['capabilities']:
                    # The newest word goes first, alone: an older server rejects unknown capability names.
                    self._weekly_schedules_probe_at = now + 60
                    body = {**body, 'capabilities': [cap for cap in body['capabilities'] if cap != 'weekly-schedules']}
                    continue
                if 'boot-history' in body['capabilities']:
                    # The newest word goes first, alone.
                    self._boot_history_probe_at = now + 300
                    body = {**body, 'capabilities': [cap for cap in body['capabilities'] if cap != 'boot-history']}
                    continue
                if 'setup-cable-proof' in body['capabilities']:
                    # The newest word goes first, alone: an older server rejects unknown capability names.
                    self._setup_cable_proof_probe_at = now + 60
                    body = {**body, 'capabilities': [cap for cap in body['capabilities'] if cap != 'setup-cable-proof']}
                    continue
                if 'tap-runs' in body['capabilities']:
                    # The newest thing a server may not know, so the first to go, by itself: the rest is kept
                    # for a server that lacks only this. That server sends each tap of a run on its own, as before.
                    self._tap_runs_probe_at = now + 60
                    body = {**body, 'capabilities': [cap for cap in body['capabilities'] if cap != 'tap-runs']}
                    continue
                if 'diagnostics' in body['capabilities']:
                    # Next newest, also by itself.
                    self._diagnostics_probe_at = now + 300
                    body = {**body, 'capabilities': [cap for cap in body['capabilities'] if cap != 'diagnostics']}
                    continue
                without_paused_screen = _without_paused_screen(body)
                without_unanswered_screen = _without_unanswered_screen(body)
                if 'forget-phones' in body['capabilities']:
                    # The newest word goes first, so that a server from just before it loses nothing else.
                    self._forget_probe_at = now + 60
                    body = {**body, 'capabilities': [cap for cap in body['capabilities'] if cap != 'forget-phones']}
                elif 'phoneUse' in body:
                    self._phone_use_probe_at = now + 60
                    body = {key: value for key, value in body.items() if key != 'phoneUse'}
                elif without_paused_screen is not body:
                    self._paused_screen_probe_at = now + 60
                    body = without_paused_screen
                elif without_unanswered_screen is not body:
                    self._unanswered_screen_probe_at = now + 60
                    body = without_unanswered_screen
                elif 'unlock-recipe' in body['capabilities']:
                    # The newest word goes first: a server from before it refuses the word, and keeps no recipes.
                    self._unlock_recipe_probe_at = now + 60
                    body = {**body, 'capabilities': [cap for cap in body['capabilities'] if cap != 'unlock-recipe']}
                elif 'unlock-entry-replay' in body['capabilities']:
                    self._unlock_replay_probe_at = now + 60
                    body = {**body, 'capabilities': [cap for cap in body['capabilities'] if cap != 'unlock-entry-replay']}
                elif 'app-sign-in' in body['capabilities']:
                    # A server from before app passwords refuses the word: leave it out, and ask again in a minute.
                    self._app_sign_in_probe_at = now + 60
                    body = {**body, 'capabilities': [cap for cap in body['capabilities'] if cap != 'app-sign-in']}
                else:
                    raise

    def poll_once(self, *, background: bool = False, stream_id=None, refresh=True, status_request_id=None) -> dict:
        self._drain_worker()
        from .maintenance import maintenance_active
        maintenance = maintenance_active()
        attachment = None if maintenance else self.runtime.current_attachment()
        if refresh and not maintenance:
            preparation = getattr(self.runtime, 'preparation_status', lambda: None)()
            if preparation is not None:
                self._remember_preparation(preparation, self.monotonic(), attachment)
                attachment = self.runtime.current_attachment()
        if not self._same_attachment(self._preparation, self._preparation_attachment, attachment):
            # The USB cable changed between root sampling and cloud dispatch.
            # Do not combine a previous attachment's readiness with this one.
            self._preparation = {'phoneStatus': None, 'connectionReady': False,
                                 'controlsReady': False, 'controlsState': 'unavailable'}
            self.setup_ready = False
        if not maintenance:
            self.journal.record_attachment(attachment)
        body = {"deviceId": self.transport.device_id, "protocolVersion": "1", "capabilities": CAPABILITIES,
                "attachmentId": attachment, "contractVersion": CONTRACT_VERSION,
                "firmwareVersion": self.firmware_version, "maintenance": maintenance}
        if self.setup_ready is not None:
            body["setupReady"] = self.setup_ready
        connection_event = None if maintenance else self.journal.pending_connection()
        if connection_event is not None:
            body["connectionEvent"] = connection_event
            if connection_event['attachmentId'] is not None:
                self.automations.watch('connected', connection_event['id'], timestamp(connection_event['occurredAt']))
                self._automation_wake.set()
        if self._worker is not None:
            body["busy"] = True
        completion = self.journal.pending()
        if completion is not None:
            body["completed"] = completion
        now = self.clock()
        native_capture_ready = self.native_capture_ready()
        if (stream_id is None and self._automation_worker is None and self.watch_observe is not None and attachment is not None and self._worker is None
                and native_capture_ready is not False and not body['maintenance'] and self._wants_screens() and now >= self._watch_capture_at):
            self._watch_capture_at = now + 2
            try:
                self._watch_screen(self.watch_observe())
            except (OSError, ValueError, RuntimeError):
                pass
        monitor = getattr(self.runtime, 'phone_use', None)
        # Idle through a touch reader's brief drop (phone_use.reported_state); admission still waits for it.
        read_use = monitor.reported_state if hasattr(type(monitor), 'reported_state') else getattr(monitor, 'state', None)
        phone_use = read_use(attachment) if monitor and not maintenance else None
        legacy_body = dict(body)
        if self._automation_supported or now >= self._automation_probe_at:
            if native_capture_ready is not None:
                body['nativeCaptureReady'] = native_capture_ready
            body.update(automationVersion='1', automationTriggers=[] if maintenance or self._automation_worker is not None
                        else self.automations.pending(now))
            if self._preparation is not None and not maintenance:
                body.update({key: self._preparation[key] for key in ('connectionReady', 'controlsReady', 'controlsState')})
                body['phoneStatus'] = self._phone_status()
                body['capabilities'] = [*body['capabilities'], 'prepare-controls', 'wake']
                # Forgetting is root's work, asked for over the same socket as control preparation.
                if now >= self._forget_probe_at:
                    body['capabilities'].append('forget-phones')
                if 'preparationChallenge' in self._preparation:
                    body['preparationChallenge'] = self._preparation['preparationChallenge']
            if getattr(self.runtime, 'phone_apps', None) is not None:
                body['capabilities'] = [*body['capabilities'], 'apps']
            unlock_key = getattr(self.runtime, "unlock_key", None)
            if unlock_key is not None:
                # Newer optional fields ride with the automation probe, so an older server's legacy retry drops them too.
                body["unlockKey"] = unlock_key.public
                if self._preparation is None or self._preparation['controlsReady']:
                    body["capabilities"] = [*body['capabilities'], "unlock"]
                    if getattr(self.runtime, 'prepared_unlock_available', False):
                        body['capabilities'].append('unlock-prepare')
                        if now >= self._unlock_replay_probe_at:
                            body['capabilities'].append('unlock-entry-replay')
                        if now >= self._unlock_recipe_probe_at:
                            # The backend keeps the recipe and sends it with each preparation.
                            body['capabilities'].append('unlock-recipe')
                            if now >= self._large_events_probe_at:
                                # A recipe outgrows the old 128 KB event limit (DeviceEventStream.MAX_EVENT_BYTES).
                                body['capabilities'].append('large-events')
                # The same key opens app passwords from the Vault.
                if now >= self._app_sign_in_probe_at:
                    body['capabilities'] = [*body['capabilities'], 'app-sign-in']
                # Which passcodes and sign-ins this charger keeps, by id and app name. Never a value.
                saved_secrets = getattr(self.runtime, 'saved_secrets', None)
                if saved_secrets is not None and now >= self._saved_secrets_probe_at:
                    body['savedSecrets'] = saved_secrets.report()
            # Any attached iPhone, set up here or not: the backend picks whose work runs from it.
            serial = None if maintenance else self.phone_serial()
            body['phoneId'] = phone_id(serial) if serial else None
            if phone_use and now >= self._phone_use_probe_at:
                body['phoneUse'] = phone_use
            if self.automations.revision:
                body['automationConfigRevision'] = self.automations.revision
            if self.diagnostics is not None and now >= self._diagnostics_probe_at:
                body['capabilities'] = [*body['capabilities'], 'diagnostics']
                if now >= self._boot_history_probe_at:
                    body['capabilities'].append('boot-history')
            if now >= self._tap_runs_probe_at:
                body['capabilities'] = [*body['capabilities'], 'tap-runs']
            if now >= self._sequence_probe_at and getattr(self.runtime, 'sequence_available', False):
                body['capabilities'] = [*body['capabilities'], 'sequence']
            if now >= self._screenshot_probe_at and getattr(self.runtime, 'dialog_screenshot_available', False):
                body['capabilities'] = [*body['capabilities'], 'dialog-screenshot']
            if now >= self._setup_cable_proof_probe_at:
                body['capabilities'] = [*body['capabilities'], 'setup-cable-proof']
            if now >= self._weekly_schedules_probe_at:
                body['capabilities'] = [*body['capabilities'], 'weekly-schedules']
            if now >= self._notification_center_probe_at and getattr(self.runtime, 'notification_center_available', False):
                body['capabilities'] = [*body['capabilities'], 'notification-center']
            if now >= self._scroll_from_probe_at and getattr(self.runtime, 'scroll_from_available', False):
                body['capabilities'] = [*body['capabilities'], 'scroll-from']
            if now >= self._drag_path_probe_at and getattr(self.runtime, 'drag_path_available', False):
                body['capabilities'] = [*body['capabilities'], 'drag-path']
            if now >= self._flick_probe_at and getattr(self.runtime, 'flick_available', False):
                body['capabilities'] = [*body['capabilities'], 'flick']
            if now >= self._firmware_check_probe_at and hasattr(getattr(self.runtime, 'controls_client', None), 'check_firmware'):
                body['capabilities'].append('firmware-check')
                if now >= self._onboarding_firmware_check_probe_at:
                    body['capabilities'].append('onboarding-firmware-check')
            if now >= self._message_clipboard_probe_at and getattr(self.runtime, 'message_clipboard_available', False):
                body['capabilities'] = [*body['capabilities'], 'message-clipboard']
            if now >= self._private_input_probe_at and getattr(self.runtime, 'private_input_available', False):
                body['capabilities'] = [*body['capabilities'], 'private-input']
            if getattr(self.runtime, 'keepalive_available', False):
                body['capabilities'] = [*body['capabilities'], 'keepalive']
        else:
            self.automations.tick(now)
        if stream_id is not None:
            body['streamId'] = stream_id
            if status_request_id is not None:
                body['statusRequestId'] = status_request_id
        path = '/v1/device-link/report' if stream_id is not None else '/v1/device-link/poll'
        if now < self._paused_screen_probe_at:
            body = _without_paused_screen(body)
        if now < self._unanswered_screen_probe_at:
            body = _without_unanswered_screen(body)
        try:
            try:
                received = self._post_report(path, body, now)
            except CloudLinkHTTPError as error:
                if stream_id is not None or error.status not in {400, 422} or 'automationVersion' not in body:
                    raise
                # An older server rejects optional fields. Keep its existing control link usable.
                self._automation_supported = False
                self._automation_probe_at = now + 60
                self.boot_history = False
                received = self.transport.post('/v1/device-link/poll', legacy_body)
            response = validate_response(received)
            if stream_id is not None and response.get('idle') is not True:
                raise CloudLinkError('Cloud stream report cannot dispatch a command')
            try:
                self.automations.receive(response)
                if connection_event is not None and connection_event['attachmentId'] is not None:
                    self.automations.watch('connected', connection_event['id'], timestamp(connection_event['occurredAt']))
                self._automation_wake.set()
            except AutomationError as error:
                raise CloudLinkError(str(error)) from None
            if 'automationConfig' in response or 'acknowledgedTriggerIds' in response:
                self._automation_supported = True
            connection_ack = response.get("acknowledgedConnectionEventId")
            if connection_ack is not None:
                self.journal.acknowledge_connection(connection_ack)
            ack = response.get("acknowledgedRequestId")
            if ack is not None:
                self.journal.acknowledge(ack)
                self._poll_now.set()
            self.authenticated_at = time.time()
            self._reported_at = self.monotonic()
            self._forget_phones(response.get('forgetPhones') or ())
            saved_secrets = getattr(self.runtime, 'saved_secrets', None)
            if 'secrets' in response and saved_secrets is not None and saved_secrets.apply(response['secrets']):
                self._report_secrets = True
                self._poll_now.set()
            check_firmware = getattr(getattr(self.runtime, 'controls_client', None), 'check_firmware', None)
            if response.get('checkFirmware') and check_firmware is not None:
                checked_at = self.monotonic()
                interval = 10 if response.get('onboardingFirmwareCheck') else 15
                if checked_at >= self._last_firmware_check_at + interval:
                    self._last_firmware_check_at = checked_at
                    threading.Thread(target=check_firmware, name='charger-firmware-check', daemon=True).start()
            if 'diagnosticsRequest' in response:
                self._answer_diagnostics(response['diagnosticsRequest'])
            if response.get("idle") is True:
                self._healthy()
                return {"status": "idle"}
            if not self.journal.begin(response):
                self._healthy()
                return {"status": "duplicate", "requestId": response["requestId"]}
            self._healthy()
        except Exception:
            self.runtime.disconnect()
            raise
        return self._dispatch(response, background)

    def _forget_phones(self, phone_ids):
        """Drop what this charger holds about phones their owners removed, and tell the server of each one done.

        Root does the forgetting (`PhoneSetup.forget`). The server takes a phone off its list only when told,
        so anything that fails here is simply offered again: a restart midway, a lost acknowledgment, a phone
        that is in use. A phone the charger no longer knows is acknowledged as done.
        """
        forget = getattr(getattr(self.runtime, 'controls_client', None), 'forget', None)
        if not phone_ids or forget is None or self.monotonic() < self._forget_at:
            return
        serial = self.phone_serial()
        on_cable = phone_id(serial) if serial else None
        for item in phone_ids:
            try:
                # Never under an operation on that phone: forgetting the bound phone restarts the hardware
                # services. The server ended the account's sessions before it asked, so an operation still
                # running is all that can be left of a task.
                if (item == on_cable and self._worker is not None) or not forget(item):
                    raise CloudLinkError('The phone cannot be forgotten yet')
                self.transport.post('/v1/device-link/forgotten', {'deviceId': self.transport.device_id, 'phoneId': item})
            except CloudLinkError:
                self._forget_at = self.monotonic() + FORGET_RETRY_SECONDS

    def _answer_diagnostics(self, request):
        """Collect and upload one snapshot off the link loop. The server repeats its request until it has the
        answer or the request expires, so each is answered once and one at a time. Nothing here touches the
        phone, and a failure costs only the snapshot."""
        if (self.diagnostics is None or request['requestId'] in self._diagnostics_answered
                or (self._diagnostics_thread is not None and self._diagnostics_thread.is_alive())):
            return
        self._diagnostics_answered = [*self._diagnostics_answered[-19:], request['requestId']]
        deadline = self.monotonic() + request['expiresInSeconds']

        def answer():
            try:
                snapshot = self.diagnostics(request['minutes'], self)
                if self.monotonic() >= deadline:
                    raise CloudLinkError('Diagnostics request expired')
                self.transport.post('/v1/device-link/diagnostics', {'deviceId': self.transport.device_id,
                                    'requestId': request['requestId'], 'snapshot': snapshot})
            except Exception as error:
                LOG.warning('Diagnostics were not sent (%s)', _kind(error))
        self._diagnostics_thread = threading.Thread(target=answer, name='charger-diagnostics', daemon=True)
        self._diagnostics_thread.start()

    def seconds_since_report(self):
        return None if self._reported_at is None else max(0, self.monotonic() - self._reported_at)

    def _dispatch(self, response, background):
        request_id = response["requestId"]
        if response["operation"] != "close" and self._worker is not None:
            completion = {"requestId": request_id, "error": "Another device operation is still active"}
        elif background and response["operation"] != "close":
            self._start_worker(response)
            return {"status": "working", "requestId": request_id}
        else:
            completion = self._perform(response)
        try:
            self.journal.finish(request_id, completion, screenshot=response['operation'] == 'dialog-screenshot')
        except Exception:
            self.runtime.disconnect()
            raise
        return {"status": "completed", "requestId": request_id}

    def _stream_connection(self, stop):
        last_phone_use = None
        stream = self.transport.open_stream()
        events = queue.Queue(maxsize=32)
        reader_stopped = threading.Event()
        failed, failure = threading.Event(), []
        samples = queue.Queue(maxsize=1)
        sampler = None

        def receive():
            try:
                for event in stream.events():
                    if event[0] == 'command':
                        command = validate_response(event[1])
                        if command.get('operation') == 'close':
                            # Cancellation must not wait behind a status probe or
                            # an in-flight report. Normal dispatch still journals
                            # and acknowledges this idempotent permission change.
                            try:
                                self.runtime.close_session(command['session'], command['grant'])
                            except ClockNotReady:
                                # Revoke all local session authority when the clock prevents a scoped close.
                                self.runtime.disconnect()
                            self._session_closed(command['session']['id'])
                    try:
                        events.put_nowait(event)
                    except queue.Full:
                        # Stop accepting authority when a blocked report lets
                        # events backlog. Never hide cancellation behind them.
                        raise CloudLinkError('Cloud event backlog exceeded its limit') from None
                    self._poll_now.set()
                    if reader_stopped.is_set():
                        return
            except BaseException as error:
                if not reader_stopped.is_set():
                    # Never pass raw network errors or data to logs or the server.
                    failure.append(error)
                    failed.set()
                    self.runtime.disconnect()
                    self._poll_now.set()

        reader = threading.Thread(target=receive, name='cloud-events', daemon=True)
        reader.start()
        stream_id, last_report, last_attachment = None, 0, object()
        refresh_needed, requested_status_id, sampled_status_id = False, None, None
        requested_capture = False  # the server starts work: turn the paused capture on before this check
        attached_at, recheck_at = None, None
        capture_failed = False
        try:
            while not stop.is_set():
                self._loop_at = self.monotonic()
                self._poll_now.clear()
                if failed.is_set():
                    raise CloudLinkError('Cloud event stream is unavailable', cause=failure[0] if failure else None)
                refresh = self._refresh_status.is_set()
                report = refresh or not self._completed.empty() or self.journal.pending() is not None or self._report_secrets
                self._report_secrets = False
                self._refresh_status.clear()
                try:
                    while True:
                        event, value = events.get_nowait()
                        if event == 'hello':
                            if stream_id is not None or not isinstance(value, dict) or set(value) != {'streamId'}:
                                raise CloudLinkError('Cloud stream identity is invalid')
                            identity = value['streamId']
                            if not isinstance(identity, str) or not 1 <= len(identity) <= 256:
                                raise CloudLinkError('Cloud stream identity is invalid')
                            stream_id, refresh, report = identity, True, True
                            if self.on_nudge is not None:
                                self.on_nudge()
                        elif event == 'report':
                            if value != {}:
                                raise CloudLinkError('Cloud report event is invalid')
                            report = True
                            if self.on_nudge is not None:
                                self.on_nudge()
                        elif stream_id is None:
                            raise CloudLinkError('Cloud stream identity is missing')
                        elif event == 'refresh':
                            if (not isinstance(value, dict) or set(value) - {'capture'} != {'requestId'}
                                    or value.get('capture', True) is not True
                                    or not isinstance(value['requestId'], str) or not 1 <= len(value['requestId']) <= 256):
                                raise CloudLinkError('Cloud refresh event is invalid')
                            requested_status_id, refresh, report = value['requestId'], True, True
                            requested_capture = requested_capture or 'capture' in value
                        elif event == 'ping':
                            if value != {}:
                                raise CloudLinkError('Cloud heartbeat is invalid')
                        elif event == 'command':
                            if stop.is_set() or failed.is_set():
                                raise CloudLinkError('Cloud event stream stopped')
                            response = validate_response(value)
                            if response.get('idle') is True:
                                raise CloudLinkError('Cloud command is missing')
                            # Receive ordering and the journal stay in this thread.
                            # Complete a previous receipt before accepting more work.
                            self._drain_worker()
                            if self.journal.pending() is not None:
                                self.poll_once(stream_id=stream_id, refresh=False)
                            if self.journal.begin(response):
                                self._dispatch(response, background=True)
                            report = True
                        else:
                            raise CloudLinkError('Cloud event stream is unavailable')
                except queue.Empty:
                    pass
                if reader_stopped.is_set() or not reader.is_alive():
                    raise CloudLinkError('Cloud event stream stopped')
                attachment = self.runtime.current_attachment()
                monitor = getattr(self.runtime, 'phone_use', None)
                # Idle through a touch reader's brief drop (phone_use.reported_state); admission still waits for it.
                read_use = monitor.reported_state if hasattr(type(monitor), 'reported_state') else getattr(monitor, 'state', None)
                phone_use = read_use(attachment) if monitor else None
                if phone_use != last_phone_use:
                    last_phone_use, report = phone_use, True
                if attachment != last_attachment:
                    last_attachment, refresh, report = attachment, True, True
                    attached_at, recheck_at = self.monotonic(), None
                    capture_failed = False
                now = self.monotonic()
                if self.diagnostics is not None and attachment is not None and now - last_report >= 5:
                    failed_capture = _capture_recovery_exhausted()
                    refresh = refresh or (failed_capture and not capture_failed)
                    capture_failed = failed_capture
                if recheck_at is not None and now >= recheck_at:
                    recheck_at, refresh = None, True
                if refresh:
                    refresh_needed = True
                try:
                    preparation, sampled_at, sampled_attachment, status_id = samples.get_nowait()
                    sampler.join()
                    sampler = None
                    phone = preparation.get('phoneStatus') if preparation is not None else None
                    if self._same_attachment(preparation, sampled_attachment, attachment):
                        apply = getattr(self.runtime, 'apply_preparation_status', lambda value: None)
                        apply(preparation)
                        # A look already due stays due: a check the server asked for is not the last one.
                        if (attachment is not None and phone is not None and phone['setupComplete'] is True
                                and phone['usb'] == 'unknown'):
                            recheck_at = sampled_at + USB_STATUS_RECHECK_SECONDS
                        if (status_id is None and phone is not None and phone['reason'] == 'screen_unavailable'
                                and phone['screen'] not in ('paused', 'unanswered') and attached_at is not None and sampled_at - attached_at < PLUG_IN_SCREEN_GRACE):
                            # Right after plug-in the screen mirror has no frame yet, and the app would call
                            # this unlocked phone locked. Report the phone as not yet checked and look again
                            # once the mirror has had time. A check the server asks for is always answered.
                            preparation = {**preparation, 'phoneStatus': None}
                            recheck_at = attached_at + PLUG_IN_SCREEN_GRACE
                        self._remember_preparation(preparation, sampled_at, sampled_attachment)
                        sampled_status_id = status_id
                        report = True
                    else:
                        refresh_needed = True
                        requested_status_id = status_id or requested_status_id
                except queue.Empty:
                    pass
                if stream_id is not None and refresh_needed and sampler is None and (self._status_thread is None or not self._status_thread.is_alive()):
                    refresh_needed = False
                    status_id, capture = requested_status_id, requested_capture
                    requested_status_id, requested_capture = None, False
                    def sample(request_id=status_id, sampled_attachment=attachment, capture=capture):
                        try:
                            if capture:
                                start_capture()
                            sampling = getattr(self.runtime, 'sample_preparation_status',
                                getattr(self.runtime, 'preparation_status', lambda: None))
                            preparation = sampling()
                            samples.put((preparation, self.monotonic(), sampled_attachment, request_id))
                        except Exception:
                            failed.set()
                        self._poll_now.set()
                    sampler = threading.Thread(target=sample, name='phone-status', daemon=True)
                    self._status_thread = sampler
                    sampler.start()
                now = self.monotonic()
                if stream_id is not None and (report or now - last_report >= 5):
                    self.poll_once(stream_id=stream_id, refresh=False, status_request_id=sampled_status_id)
                    sampled_status_id = None
                    last_report = self.monotonic()
                    # More than one completed receipt can wait after cancellation, or a worker may
                    # have finished while this report was in flight and needs to report idle right away.
                    if self.journal.pending() is not None or not self._completed.empty():
                        self._poll_now.set()
                if stop.is_set():
                    break
                self._wait_for_report(1)
        finally:
            reader_stopped.set()
            stream.close()
            reader.join(timeout=5)
            self.runtime.disconnect()

    def _wait_for_report(self, interval):
        monitor = getattr(self.runtime, 'phone_use', None)
        self._poll_now.wait(monitor.report_delay(interval) if monitor else interval)

    def _watch_for_a_stall(self, stop: threading.Event, every: float = 5):
        while not stop.wait(every):
            working = self._worker is not None and self._worker.is_alive()
            reason = stalled(self.monotonic(), self._worker_started if working else None, self._loop_at)
            if reason:
                LOG.critical('Restarting: %s', reason)
                self._give_up()
                return

    def run(self, stop: threading.Event, on_error=None):
        self._automation_worker = threading.Thread(target=self._automation_loop, name='device-automations', daemon=True)
        self._automation_worker.start()
        def retire_on_stop():
            stop.wait()
            self._poll_now.set()
            self._retry_wake.set()
            self.runtime.stop()

        watcher = threading.Thread(target=retire_on_stop, name="cloud-link-stop", daemon=True)
        watcher.start()
        self._loop_at = self.monotonic()
        threading.Thread(target=self._watch_for_a_stall, args=(stop,), name="cloud-link-stall", daemon=True).start()
        delay = 0.5
        logged = None
        failed_after = None  # the last report made before the previous failure
        streaming = callable(getattr(self.transport, 'open_stream', None))
        try:
            while not stop.is_set():
                self._loop_at = self.monotonic()
                try:
                    if streaming:
                        try:
                            self._stream_connection(stop)
                        except StreamUnsupported:
                            streaming = False
                        continue
                    result = self.poll_once(background=True)
                    delay = 0.5
                    if result["status"] == "idle":
                        self._wait_for_report(0.5)
                    # Whatever set it, the poll that follows right away picks it up.
                    self._poll_now.clear()
                except Exception as error:
                    self.runtime.disconnect()
                    # One line for each ended link, not one for each retry while offline: the kept log is small.
                    ended = (_kind(error), self._reported_at)
                    if ended != logged:
                        logged = ended
                        LOG.warning('Cloud link ended (%s); %s', ended[0], 'no report yet' if self._reported_at is None
                                    else 'last report {:.0f} s ago'.format(self.monotonic() - self._reported_at))
                    if on_error:
                        on_error("Cloud device link unavailable; active task permissions retired")
                    # A stream that reported since the last failure was working: start the wait over. Without
                    # this, one outage long enough to reach the longest wait made every later drop cost it too.
                    if self._reported_at != failed_after:
                        delay = 0.5
                    failed_after = self._reported_at
                    if _no_network(error) or (self._reported_at is None and _clock_settling(error)):
                        delay = min(delay, NO_NETWORK_RETRY_SECONDS)
                    wait_seconds = delay + random.uniform(0, delay / 4)
                    if self._signal_wake:
                        if self._retry_wake.wait(wait_seconds) and not stop.is_set():
                            self._retry_wake.clear()
                            delay = 0.5
                            continue
                    else:
                        stop.wait(wait_seconds)
                    delay = min(delay * 2, 30)
        finally:
            stop.set()
            self._automation_stop.set()
            self._automation_wake.set()
            self._automation_worker.join()
            watcher.join()
