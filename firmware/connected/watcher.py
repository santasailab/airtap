"""Observe connection/screen changes and deliver durable, idempotent events.

This is a polling adapter for the same event interface a physical dock/Bluetooth
adapter can implement later. Successful capture is not proof of a USB connection.
"""

import base64
import binascii
import hashlib
import json
import math
import os
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .server import validate_token
from .automations import AutomationUnsupported


class WatcherConfigurationError(RuntimeError):
    pass


class RetryableEventError(RuntimeError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _url(value: str, allow_insecure_http: bool) -> str:
    parsed = urllib.parse.urlsplit(value)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise ValueError("Watcher URLs must be HTTP(S) addresses without embedded credentials")
    if parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"} and not allow_insecure_http:
        raise ValueError("Use HTTPS or explicitly allow HTTP on a protected private network")
    return value.rstrip("/")


def _positive(name: str, value: float, allow_zero: bool = False) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value < 0 or (value == 0 and not allow_zero):
        raise ValueError("{} must be {}finite".format(name, "nonnegative and " if allow_zero else "positive and "))
    return float(value)


@dataclass(frozen=True)
class WatcherConfig:
    device_id: str
    goal: str
    poll_seconds: float = 2.0
    settle_seconds: float = 2.0
    screen_cooldown_seconds: float = 30.0
    disconnect_failures: int = 3
    retry_base_seconds: float = 1.0
    retry_max_seconds: float = 30.0
    capture_backoff_max_seconds: float = 30.0

    def __post_init__(self) -> None:
        if not isinstance(self.device_id, str) or not 1 <= len(self.device_id) <= 256:
            raise ValueError("A device ID of 1..256 characters is required")
        if not isinstance(self.goal, str) or not 1 <= len(self.goal) <= 10000:
            raise ValueError("A goal of 1..10000 characters is required")
        _positive("poll_seconds", self.poll_seconds)
        _positive("settle_seconds", self.settle_seconds, True)
        _positive("screen_cooldown_seconds", self.screen_cooldown_seconds, True)
        _positive("retry_base_seconds", self.retry_base_seconds)
        _positive("retry_max_seconds", self.retry_max_seconds)
        _positive("capture_backoff_max_seconds", self.capture_backoff_max_seconds)
        if self.capture_backoff_max_seconds < self.poll_seconds:
            raise ValueError("capture_backoff_max_seconds must be at least poll_seconds")
        if self.retry_max_seconds < self.retry_base_seconds:
            raise ValueError("retry_max_seconds must be at least retry_base_seconds")
        if not isinstance(self.disconnect_failures, int) or isinstance(self.disconnect_failures, bool) or self.disconnect_failures < 1:
            raise ValueError("disconnect_failures must be a positive integer")


class WatcherHTTP:
    def __init__(self, local_url: str, local_token: str, backend_url: str,
                 backend_token: str, allow_insecure_http: bool = False) -> None:
        self.local_url = _url(local_url, allow_insecure_http)
        self.backend_url = _url(backend_url, allow_insecure_http)
        self.local_token = validate_token(local_token)
        self.backend_token = validate_token(backend_token)
        self.opener = urllib.request.build_opener(_NoRedirect())

    def observe(self) -> Dict[str, Any]:
        request = urllib.request.Request(self.local_url + "/v1/watch-observation", headers={
            "Authorization": "Bearer " + self.local_token,
        })
        try:
            with self.opener.open(request, timeout=20) as response:
                body = response.read(48 * 1024 * 1024 + 1)
            if len(body) > 48 * 1024 * 1024:
                raise ValueError("Watcher observation exceeds the capture size limit")
            value = json.loads(body.decode("utf-8"))
            if not isinstance(value, dict):
                raise ValueError("Watcher observation must be an object")
            return value
        except urllib.error.HTTPError as error:
            if error.code in {400, 401, 403, 404, 405, 422} or 300 <= error.code < 400:
                raise WatcherConfigurationError("Local capture endpoint is unauthorized, missing, or redirected") from None
            raise OSError("Local capture is unavailable") from None

    def send(self, event: Dict[str, Any]) -> None:
        request = urllib.request.Request(self.backend_url + "/v1/device-events",
            data=json.dumps(event, separators=(",", ":")).encode("utf-8"), method="POST", headers={
                "Authorization": "Bearer " + self.backend_token, "Content-Type": "application/json",
            })
        try:
            with self.opener.open(request, timeout=30) as response:
                if response.status not in {200, 202}:
                    raise RetryableEventError("Backend did not acknowledge the watcher event")
                response.read(1024 * 1024)
        except urllib.error.HTTPError as error:
            if error.code in {400, 401, 403, 404, 405, 422} or 300 <= error.code < 400:
                raise WatcherConfigurationError("Backend watcher endpoint is unauthorized, missing, or redirected") from None
            # Includes 409: keep this exact event ID until the backend can accept it.
            raise RetryableEventError("Backend has not accepted the watcher event") from None
        except urllib.error.URLError:
            raise RetryableEventError("Backend is unreachable") from None

    def automation_request(self, method, path, body):
        if not (method == 'GET' and path.startswith('/v1/device-automations?') or method == 'POST' and path == '/v1/device-triggers'):
            raise ValueError('Unsupported automation route')
        request = urllib.request.Request(self.backend_url + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={'Authorization': 'Bearer ' + self.backend_token, 'Content-Type': 'application/json'})
        try:
            with self.opener.open(request, timeout=5) as response:
                raw = response.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024:
                raise ValueError('Automation response is too large')
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError('Automation response is invalid')
            return value
        except urllib.error.HTTPError as error:
            if error.code in {404, 405, 501}:
                raise AutomationUnsupported('This backend does not support device automations') from None
            if error.code in {400, 401, 403, 422} or 300 <= error.code < 400:
                raise WatcherConfigurationError('Automation endpoint rejected its device configuration') from None
            raise OSError('Automation endpoint is unavailable') from None
        except urllib.error.URLError:
            raise OSError('Automation endpoint is unavailable') from None


class CommandConnectionProbe:
    """An operator-supplied probe: exit 0 connected, 1 disconnected, else error."""
    def __init__(self, argv: List[str], timeout: float = 5.0) -> None:
        if not isinstance(argv, list) or not argv or any(not isinstance(part, str) or not part for part in argv):
            raise ValueError("Connection probe must be a nonempty fixed argument array")
        self.argv = list(argv)
        self.timeout = _positive("probe timeout", timeout)

    def __call__(self) -> bool:
        try:
            result = subprocess.run(self.argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=self.timeout, shell=False)
        except (subprocess.TimeoutExpired, OSError):
            raise OSError("Connection probe is unavailable") from None
        if result.returncode not in {0, 1}:
            raise OSError("Connection probe did not report a known state")
        return result.returncode == 0


def observation_fingerprint(value: Dict[str, Any], now: float) -> str:
    if not isinstance(value.get("id"), str) or not value["id"]:
        raise ValueError("Observation ID is required")
    for key in ["width", "height"]:
        if not isinstance(value.get(key), int) or isinstance(value[key], bool) or not 0 < value[key] <= 16384:
            raise ValueError("Observation dimensions are invalid")
    try:
        captured_at = datetime.fromisoformat(value["capturedAt"].replace("Z", "+00:00"))
        if captured_at.tzinfo is None:
            raise ValueError("Observation timestamp must include a timezone")
        captured = captured_at.timestamp()
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError("Observation timestamp is invalid") from None
    if captured > now + 5 or now - captured > 120:
        raise ValueError("Observation is not fresh")
    payload: Dict[str, Any] = {"width": value["width"], "height": value["height"]}
    image = value.get("image")
    if image is not None:
        if not isinstance(image, dict) or image.get("mimeType") not in {"image/png", "image/jpeg"}:
            raise ValueError("Observation image format is invalid")
        try:
            decoded = base64.b64decode(image["dataBase64"], validate=True)
        except (KeyError, TypeError, ValueError, binascii.Error):
            raise ValueError("Observation image is invalid") from None
        if not decoded or len(decoded) > 38 * 1024 * 1024:
            raise ValueError("Observation image size is invalid")
        payload["image"] = hashlib.sha256(decoded).hexdigest()
        payload["mimeType"] = image["mimeType"]
    text = value.get("text")
    if text is not None:
        if not isinstance(text, str) or not text:
            raise ValueError("Observation text is invalid")
        payload["text"] = text
    if image is None and text is None:
        raise ValueError("Observation has no screen content")
    # Fresh IDs and timestamps intentionally do not make an unchanged screen new.
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


class WatcherJournal:
    def __init__(self, directory: Path, device_id: str) -> None:
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock = open(directory / "watcher.lock", "a+b")
        os.chmod(directory / "watcher.lock", 0o600)
        try:
            import fcntl
            fcntl.flock(self._lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (ImportError, OSError):
            self._lock.close()
            raise WatcherConfigurationError("Another watcher owns this state directory") from None
        path = directory / "watcher.sqlite"
        descriptor = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
        os.close(descriptor)
        os.chmod(path, 0o600)
        self.db = sqlite3.connect(str(path))
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL)")
        self.db.execute("""CREATE TABLE IF NOT EXISTS events (
            sequence INTEGER PRIMARY KEY, event_id TEXT NOT NULL UNIQUE, payload TEXT NOT NULL,
            status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0
        )""")
        row = self.db.execute("SELECT payload FROM state WHERE id=1").fetchone()
        self.state = json.loads(row[0]) if row else {
            "deviceId": device_id, "watcherId": str(uuid.uuid4()), "sequence": 0,
            "connected": None, "failures": 0, "stable": None,
            "candidate": None, "candidateSince": None, "lastEmittedAt": None,
        }
        if self.state["deviceId"] != device_id:
            self.close()
            raise WatcherConfigurationError("Watcher state belongs to another device")
        self.save([])

    def save(self, events: List[Dict[str, Any]]) -> None:
        with self.db:
            for event in events:
                if event["type"] == "disconnected":
                    self.db.execute("UPDATE events SET status='superseded' WHERE status='pending' AND json_extract(payload,'$.type') IN ('connected','screen_changed')")
                elif event["type"] == "screen_changed":
                    self.db.execute("UPDATE events SET status='superseded' WHERE status='pending' AND json_extract(payload,'$.type')='screen_changed'")
                self.db.execute("INSERT INTO events(event_id,payload,status) VALUES(?,?,'pending')",
                                (event["eventId"], json.dumps(event, sort_keys=True)))
            self.db.execute("INSERT OR REPLACE INTO state(id,payload) VALUES(1,?)", (json.dumps(self.state, sort_keys=True),))

    def due(self, now: float) -> Optional[Dict[str, Any]]:
        row = self.db.execute("SELECT event_id,payload,attempts,next_at FROM events WHERE status='pending' ORDER BY sequence LIMIT 1").fetchone()
        if row is None or row[3] > now:
            return None
        return {"id": row[0], "event": json.loads(row[1]), "attempts": row[2]}

    def acknowledged(self, event_id: str) -> None:
        with self.db:
            self.db.execute("UPDATE events SET status='delivered' WHERE event_id=?", (event_id,))
            # Delivered and superseded events are never read again; keep the newest 1,000.
            self.db.execute("DELETE FROM events WHERE status<>'pending' AND sequence <= (SELECT max(sequence) FROM events) - 1000")

    def retry(self, event_id: str, next_at: float) -> None:
        with self.db:
            self.db.execute("UPDATE events SET attempts=attempts+1,next_at=? WHERE event_id=?", (next_at, event_id))

    def close(self) -> None:
        self.db.close()
        self._lock.close()


class DeviceWatcher:
    def __init__(self, config: WatcherConfig, journal: WatcherJournal,
                 observe: Callable[[], Dict[str, Any]], send: Callable[[Dict[str, Any]], None],
                 probe: Optional[Callable[[], bool]] = None, clock: Callable[[], float] = time.time,
                 automations=None) -> None:
        self.config = config
        self.journal = journal
        self.observe = observe
        self.send = send
        self.probe = probe
        self.clock = clock
        self.automations = automations

    def _event(self, kind: str, now: float, observation_id: Optional[str] = None) -> Dict[str, Any]:
        state = self.journal.state
        state["sequence"] += 1
        value = {
            "eventId": str(uuid.uuid5(uuid.UUID(state["watcherId"]), str(state["sequence"]))),
            "deviceId": self.config.device_id, "watcherId": state["watcherId"], "type": kind,
            "occurredAt": datetime.fromtimestamp(now, timezone.utc).isoformat().replace("+00:00", "Z"),
            "goal": self.config.goal,
        }
        if observation_id is not None:
            value["observationId"] = observation_id
        return value

    def tick(self) -> None:
        state = self.journal.state
        now = self.clock()
        if self.automations and not self.automations.background:
            self.automations.poll(now)
        events: List[Dict[str, Any]] = []
        try:
            if self.probe is not None and self.probe() is not True:
                raise OSError("Connection probe reports disconnected")
            observation = self.observe()
            fingerprint = observation_fingerprint(observation, now)
        except WatcherConfigurationError:
            raise
        except (OSError, ValueError, urllib.error.URLError):
            state["failures"] += 1
            state["candidate"] = None
            state["candidateSince"] = None
            if state["failures"] >= self.config.disconnect_failures and state["connected"] is not False:
                state["connected"] = False
                state["stable"] = None
                events.append(self._event("disconnected", now))
        else:
            state["failures"] = 0
            if state["connected"] is not True:
                state["connected"] = True
                state["stable"] = fingerprint
                state["candidate"] = None
                state["candidateSince"] = None
                state["lastEmittedAt"] = now
                events.append(self._event("connected", now, observation["id"]))
            elif fingerprint == state["stable"]:
                state["candidate"] = None
                state["candidateSince"] = None
            else:
                if state["candidate"] != fingerprint or state["candidateSince"] is None or state["candidateSince"] > now:
                    state["candidate"] = fingerprint
                    state["candidateSince"] = now
                last = state["lastEmittedAt"]
                cooldown_elapsed = last is None or now < last or now - last >= self.config.screen_cooldown_seconds
                if now - state["candidateSince"] >= self.config.settle_seconds and cooldown_elapsed:
                    state["stable"] = fingerprint
                    state["candidate"] = None
                    state["candidateSince"] = None
                    state["lastEmittedAt"] = now
                    events.append(self._event("screen_changed", now, observation["id"]))
        self.journal.save(events)
        if self.automations:
            for event in events:
                if event['type'] in {'connected', 'screen_changed'}:
                    self.automations.journal.watch(event['type'], event['eventId'], now)
            if self.automations.background:
                self.automations.wake.set()
            else:
                self.automations.flush(now)
        self.deliver(now)

    def deliver(self, now: Optional[float] = None) -> None:
        now = self.clock() if now is None else now
        for _ in range(10):
            pending = self.journal.due(now)
            if pending is None:
                return
            try:
                self.send(pending["event"])
            except WatcherConfigurationError:
                raise
            except (OSError, RetryableEventError, urllib.error.URLError):
                exponent = min(pending["attempts"], 16)
                delay = min(self.config.retry_max_seconds, self.config.retry_base_seconds * (2 ** exponent))
                self.journal.retry(pending["id"], now + delay)
                return
            self.journal.acknowledged(pending["id"])

    def run(self, stop: threading.Event) -> None:
        worker = None
        if self.automations:
            self.automations.background = True
            worker = threading.Thread(target=self.automations.run, args=(stop,), name='device-automations', daemon=True)
            worker.start()
        try:
            while not stop.is_set():
                self.tick()
                delay = min(self.config.capture_backoff_max_seconds,
                            self.config.poll_seconds * (2 ** min(self.journal.state["failures"], 16)))
                stop.wait(delay)
        finally:
            if worker:
                stop.set()
                self.automations.wake.set()
                worker.join()


def load_watcher_config(path: Optional[Path], overrides: Dict[str, Any]) -> WatcherConfig:
    value: Dict[str, Any] = {}
    if path is not None:
        loaded = json.loads(Path(path).read_text())
        if not isinstance(loaded, dict):
            raise ValueError("Watcher config must be a JSON object")
        unknown = set(loaded) - set(WatcherConfig.__dataclass_fields__)
        if unknown:
            raise ValueError("Unknown watcher config keys: " + ", ".join(sorted(unknown)))
        value.update(loaded)
    value.update({key: item for key, item in overrides.items() if item is not None})
    try:
        return WatcherConfig(**value)
    except TypeError:
        raise ValueError("Watcher config requires device_id and goal") from None
