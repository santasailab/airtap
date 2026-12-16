"""Pi-owned clocks and screen events; durable deliveries never operate the phone."""
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

VERSION = '1'
MAX_LATENESS = 86400
WEEKDAYS = ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')
WEEKDAY_SET = frozenset(WEEKDAYS)


class AutomationError(ValueError):
    pass


class AutomationUnsupported(OSError):
    pass


def serialized(method):
    def call(self, *args, **kwargs):
        with self.mutex:
            return method(self, *args, **kwargs)
    return call


def timestamp(value):
    try:
        if not isinstance(value, str) or not value.endswith('Z'):
            raise ValueError()
        parsed = datetime.fromisoformat(value[:-1] + '+00:00')
        if parsed.utcoffset() != timedelta(0):
            raise ValueError()
        return parsed.timestamp()
    except (ValueError, TypeError, OverflowError):
        raise AutomationError('Automation time must be an ISO UTC timestamp') from None


def iso(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def authority_hash(device_id, token):
    return hashlib.sha256((device_id + '\0' + token).encode()).hexdigest()


def handoff_legacy_watcher(directory, device_id, token, goal, settle_seconds=2, cooldown_seconds=30):
    """Transfer an already configured watcher, without rebinding a prior owner's goal."""
    directory = Path(directory)
    if directory.is_symlink():
        raise AutomationError('Legacy watcher state must not be a symlink')
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = directory / 'legacy-watcher.json'
    authority = authority_hash(device_id, token)
    if target.is_symlink():
        raise AutomationError('Legacy watcher handoff must not be a symlink')
    if target.exists() and json.loads(target.read_text()).get('authority') != authority:
        return False
    value = dict(authority=authority, deviceId=device_id, goal=goal, settleSeconds=settle_seconds,
                 screenCooldownSeconds=cooldown_seconds)
    temporary = directory / ('legacy-watcher-' + str(uuid.uuid4()) + '.writing')
    descriptor = os.open(str(temporary), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, 'w') as stream:
        json.dump(value, stream, ensure_ascii=False); stream.flush(); os.fsync(stream.fileno())
    os.replace(temporary, target)
    descriptor = os.open(str(directory), os.O_RDONLY)
    try: os.fsync(descriptor)
    finally: os.close(descriptor)
    return True


def _uuid(value):
    try:
        if not isinstance(value, str) or str(uuid.UUID(value)) != value.lower():
            raise ValueError()
    except (ValueError, AttributeError):
        raise AutomationError('Automation identifier is invalid') from None


def _validate_time_and_zone(trigger, label):
    if not isinstance(trigger['time'], str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', trigger['time']):
        raise AutomationError(f'{label} automation time is invalid')
    try:
        if not isinstance(trigger['timeZone'], str) or not 1 <= len(trigger['timeZone']) <= 100:
            raise ValueError()
        if trigger['timeZone'] not in {'UTC', 'GMT'} and '/' not in trigger['timeZone']:
            raise ValueError()
        ZoneInfo(trigger['timeZone'])
    except (ValueError, ZoneInfoNotFoundError):
        raise AutomationError(f'{label} automation time zone is unavailable') from None


def validate_config(value, device_id):
    if not isinstance(value, dict) or set(value) != {'version', 'revision', 'serverTime', 'rules'} or value['version'] != VERSION:
        raise AutomationError('Automation configuration version or fields are invalid')
    if not isinstance(value['revision'], str) or not 1 <= len(value['revision']) <= 100:
        raise AutomationError('Automation configuration revision is invalid')
    timestamp(value['serverTime'])
    if not isinstance(value['rules'], list) or len(value['rules']) > 100:
        raise AutomationError('Automation configuration has too many rules')
    found = set()
    required = {'id', 'deviceId', 'title', 'goal', 'enabled', 'revision', 'trigger', 'createdAt', 'updatedAt'}
    for rule in value['rules']:
        if not isinstance(rule, dict) or not required <= set(rule) or set(rule) - required - {'lastTriggeredAt', 'lastQueueTaskId'}:
            raise AutomationError('Automation rule fields are invalid')
        _uuid(rule['id'])
        if rule['id'] in found or rule['deviceId'] != device_id:
            raise AutomationError('Automation rule is repeated or belongs to another device')
        found.add(rule['id'])
        if type(rule['enabled']) is not bool or type(rule['revision']) is not int or rule['revision'] < 1:
            raise AutomationError('Automation rule state is invalid')
        for name, limit in [('title', 160), ('goal', 10000)]:
            if not isinstance(rule[name], str) or not rule[name].strip() or len(rule[name]) > limit:
                raise AutomationError('Automation rule text is invalid')
        timestamp(rule['createdAt']); timestamp(rule['updatedAt'])
        trigger = rule['trigger']
        if not isinstance(trigger, dict):
            raise AutomationError('Automation trigger is invalid')
        if trigger.get('kind') == 'once' and set(trigger) == {'kind', 'at'}:
            timestamp(trigger['at'])
        elif trigger.get('kind') == 'daily' and set(trigger) == {'kind', 'time', 'timeZone'}:
            _validate_time_and_zone(trigger, 'Daily')
        elif trigger.get('kind') == 'weekly' and set(trigger) == {'kind', 'days', 'time', 'timeZone'}:
            days = trigger['days']
            if (not isinstance(days, list) or not 1 <= len(days) <= 7
                    or any(not isinstance(day, str) or day not in WEEKDAY_SET for day in days)
                    or len(set(days)) != len(days)):
                raise AutomationError('Weekly automation days are invalid')
            _validate_time_and_zone(trigger, 'Weekly')
        elif trigger.get('kind') == 'watch' and set(trigger) == {'kind', 'event', 'cooldownSeconds'}:
            if trigger['event'] not in {'connected', 'screen_changed'} or type(trigger['cooldownSeconds']) is not int or not 30 <= trigger['cooldownSeconds'] <= MAX_LATENESS:
                raise AutomationError('Watcher event or cooldown is invalid')
        else:
            raise AutomationError('Automation trigger fields are invalid')
    return json.loads(json.dumps(value))


def daily_due(trigger, now, effective_at):
    """Latest local-day occurrence, using fold zero and rejecting a nonexistent minute."""
    zone = ZoneInfo(trigger['timeZone'])
    local = datetime.fromtimestamp(now, zone)
    hour, minute = map(int, trigger['time'].split(':'))
    candidates = []
    for days in (0, 1, 2):
        day = local.date() - timedelta(days=days)
        wall = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone, fold=0)
        due = wall.timestamp()
        back = datetime.fromtimestamp(due, zone)
        if back.replace(tzinfo=None) != wall.replace(tzinfo=None) or back.fold != 0:
            continue
        if effective_at <= due <= now and now - due <= MAX_LATENESS:
            candidates.append((due, day.isoformat()))
    return max(candidates, default=None)


def weekly_due(trigger, now, effective_at):
    """Latest matching weekday occurrence, using fold zero and rejecting a nonexistent minute."""
    zone = ZoneInfo(trigger['timeZone'])
    local = datetime.fromtimestamp(now, zone)
    hour, minute = map(int, trigger['time'].split(':'))
    allowed_days = set(trigger['days'])
    candidates = []
    for days in (0, 1, 2):
        day = local.date() - timedelta(days=days)
        if WEEKDAYS[day.weekday()] not in allowed_days:
            continue
        wall = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone, fold=0)
        due = wall.timestamp()
        back = datetime.fromtimestamp(due, zone)
        if back.replace(tzinfo=None) != wall.replace(tzinfo=None) or back.fold != 0:
            continue
        if effective_at <= due <= now and now - due <= MAX_LATENESS:
            candidates.append((due, day.isoformat()))
    return max(candidates, default=None)


class AutomationJournal:
    """One enrollment owns this lock, the synced rules and the trigger outbox."""
    def __init__(self, directory: Path, device_id: str, token: str, clock: Callable[[], float] = time.time):
        self.mutex = threading.RLock()
        directory = Path(directory)
        if directory.is_symlink():
            raise AutomationError('Automation state must not be a symlink')
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory = directory
        self.lock = open(directory / 'automations.lock', 'a+b')
        os.chmod(directory / 'automations.lock', 0o600)
        try:
            import fcntl
            fcntl.flock(self.lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (ImportError, OSError):
            self.lock.close()
            raise AutomationError('Another process owns device automations') from None
        path = directory / 'automations.sqlite'
        if path.is_symlink():
            self.lock.close()
            raise AutomationError('Automation database must not be a symlink')
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600); os.close(fd)
        os.chmod(path, 0o600)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.executescript('''PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA secure_delete=ON;
          CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, payload TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS occurrences (id TEXT PRIMARY KEY, rule_id TEXT NOT NULL, revision INTEGER NOT NULL,
            kind TEXT NOT NULL, due REAL NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS cooldowns (rule_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, fired REAL NOT NULL);
          CREATE TABLE IF NOT EXISTS legacy_events (id TEXT PRIMARY KEY, at REAL NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL);
        ''')
        self.device_id, self.clock = device_id, clock
        authority = authority_hash(device_id, token)
        if self._get('authority') != authority:
            with self.db:
                self.db.execute('DELETE FROM state'); self.db.execute('DELETE FROM occurrences'); self.db.execute('DELETE FROM cooldowns'); self.db.execute('DELETE FROM legacy_events')
                self._set('authority', authority)
            self.db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        self.config = self._get('config')
        if self.config is not None:
            self.config = validate_config(self.config, device_id)

    def _get(self, key):
        row = self.db.execute('SELECT payload FROM state WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def _set(self, key, value):
        self.db.execute('INSERT OR REPLACE INTO state VALUES(?,?)', (key, json.dumps(value, sort_keys=True)))

    @property
    @serialized
    def revision(self):
        return self.config['revision'] if self.config else None

    @serialized
    def apply(self, config):
        config = validate_config(config, self.device_id)
        previous = {rule['id']: rule for rule in (self.config or {}).get('rules', [])}
        for rule in config['rules']:
            if rule['id'] in previous and rule['revision'] < previous[rule['id']]['revision']:
                raise AutomationError('Automation rule revision moved backwards')
        with self.db:
            self._set('config', config)
            enabled = {rule['id']: rule['revision'] for rule in config['rules'] if rule['enabled']}
            for row in self.db.execute("SELECT id,rule_id,revision FROM occurrences WHERE status='pending'").fetchall():
                if enabled.get(row[1]) != row[2]:
                    self.db.execute("UPDATE occurrences SET status='superseded' WHERE id=?", (row[0],))
        self.config = config

    def _enqueue(self, rule, occurrence, due, now):
        identity = str(uuid.uuid5(uuid.NAMESPACE_URL, 'supercharger-automation-v1:' + ':'.join([
            self.device_id, rule['id'], str(rule['revision']), occurrence])))
        if self.db.execute('SELECT 1 FROM occurrences WHERE id=?', (identity,)).fetchone():
            return False
        payload = {'id': identity, 'deviceId': self.device_id, 'ruleId': rule['id'], 'ruleRevision': rule['revision'],
                   'occurredAt': iso(now)}
        if rule['trigger']['kind'] == 'watch':
            event, source_id = occurrence.split(':', 1)
            payload.update(kind='watch', event=event, sourceEventId=source_id)
        else:
            payload.update(kind='schedule', scheduledFor=iso(due))
        self.db.execute('INSERT INTO occurrences VALUES(?,?,?,?,?,?,\'pending\')',
                        (identity, rule['id'], rule['revision'], payload['kind'], due, json.dumps(payload, sort_keys=True)))
        return True

    @serialized
    def tick(self, now=None):
        now = self.clock() if now is None else now
        if not math.isfinite(now):
            raise AutomationError('Device clock is invalid')
        with self.db:
            self.db.execute("UPDATE occurrences SET status='expired' WHERE status='pending' AND due<?", (now - MAX_LATENESS,))
            self.db.execute("DELETE FROM occurrences WHERE status<>'pending' AND due<?", (now - MAX_LATENESS * 2,))
            for rule in (self.config or {}).get('rules', []):
                if not rule['enabled']:
                    continue
                trigger = rule['trigger']
                effective = max(timestamp(rule['createdAt']), timestamp(rule['updatedAt']))
                if trigger['kind'] == 'once':
                    due = timestamp(trigger['at'])
                    if effective <= due <= now and now - due <= MAX_LATENESS:
                        self._enqueue(rule, 'once:' + trigger['at'], due, now)
                elif trigger['kind'] == 'daily':
                    found = daily_due(trigger, now, effective)
                    if found:
                        due, day = found
                        identity = str(uuid.uuid5(uuid.NAMESPACE_URL, 'supercharger-automation-v1:' + ':'.join([self.device_id, rule['id'], str(rule['revision']), 'daily:' + day])))
                        self.db.execute("UPDATE occurrences SET status='superseded' WHERE rule_id=? AND kind='schedule' AND status='pending' AND id<>?", (rule['id'], identity))
                        self._enqueue(rule, 'daily:' + day, due, now)
                elif trigger['kind'] == 'weekly':
                    found = weekly_due(trigger, now, effective)
                    if found:
                        due, day = found
                        identity = str(uuid.uuid5(uuid.NAMESPACE_URL, 'supercharger-automation-v1:' + ':'.join([self.device_id, rule['id'], str(rule['revision']), 'weekly:' + day])))
                        self.db.execute("UPDATE occurrences SET status='superseded' WHERE rule_id=? AND kind='schedule' AND status='pending' AND id<>?", (rule['id'], identity))
                        self._enqueue(rule, 'weekly:' + day, due, now)

    @serialized
    def watch(self, event, source_event_id, now=None):
        now = self.clock() if now is None else now
        if event not in {'connected', 'screen_changed'} or not isinstance(source_event_id, str) or not 1 <= len(source_event_id) <= 256:
            raise AutomationError('Watcher source event is invalid')
        if not math.isfinite(now) or self.clock() - now > MAX_LATENESS or now > self.clock() + 5:
            return
        with self.db:
            for rule in (self.config or {}).get('rules', []):
                trigger = rule['trigger']
                if not rule['enabled'] or trigger['kind'] != 'watch' or trigger['event'] != event:
                    continue
                if now < max(timestamp(rule['createdAt']), timestamp(rule['updatedAt'])):
                    continue
                last = self.db.execute('SELECT revision,fired FROM cooldowns WHERE rule_id=?', (rule['id'],)).fetchone()
                if last and last[0] == rule['revision'] and now - last[1] < trigger['cooldownSeconds']:
                    continue
                if self._enqueue(rule, event + ':' + source_event_id, now, now):
                    self.db.execute('INSERT OR REPLACE INTO cooldowns VALUES(?,?,?)', (rule['id'], rule['revision'], now))

    @serialized
    def legacy_config(self):
        path = self.directory / 'legacy-watcher.json'
        if not path.exists():
            return None
        if path.is_symlink() or path.stat().st_size > 65536:
            raise AutomationError('Legacy watcher configuration is invalid')
        value = json.loads(path.read_text())
        if value.get('authority') != self._get('authority') or value.get('deviceId') != self.device_id:
            return None
        if not isinstance(value.get('goal'), str) or not 1 <= len(value['goal']) <= 10000:
            raise AutomationError('Legacy watcher goal is invalid')
        for key in ('settleSeconds', 'screenCooldownSeconds'):
            if type(value.get(key)) not in (int, float) or not math.isfinite(value[key]) or value[key] < 0:
                raise AutomationError('Legacy watcher timing is invalid')
        return value

    def _screen_event(self, key, fingerprint, now, settle, cooldown=0):
        state = self._get(key) or {'stable': None, 'candidate': None, 'since': now, 'emitted': None}
        event_id = None
        if state['stable'] is None:
            state['stable'] = fingerprint
        elif fingerprint == state['stable']:
            state['candidate'] = None
        elif state['candidate'] != fingerprint or now < state['since']:
            state.update(candidate=fingerprint, since=now)
        elif now - state['since'] >= settle and (state.get('emitted') is None or now - state['emitted'] >= cooldown):
            state.update(stable=fingerprint, candidate=None, emitted=now)
            event_id = str(uuid.uuid4())
        self._set(key, state)
        return event_id

    @serialized
    def screen(self, fingerprint, now=None, observation_id=None):
        now = self.clock() if now is None else now
        with self.db:
            event_id = self._screen_event('screen', fingerprint, now, 2)
            if event_id:
                self.watch('screen_changed', event_id, now)
            legacy = self.legacy_config()
            if legacy:
                source_id = self._screen_event('legacy_screen', fingerprint, now, legacy['settleSeconds'], legacy['screenCooldownSeconds'])
                if source_id:
                    watcher_id = self._get('legacy_watcher_id') or str(uuid.uuid4())
                    self._set('legacy_watcher_id', watcher_id)
                    payload = dict(eventId=source_id, deviceId=self.device_id, watcherId=watcher_id,
                        type='screen_changed', occurredAt=iso(now), goal=legacy['goal'])
                    if observation_id:
                        payload['observationId'] = observation_id
                    self.db.execute("UPDATE legacy_events SET status='superseded' WHERE status='pending'")
                    self.db.execute("INSERT INTO legacy_events VALUES(?,?,?,'pending')", (source_id, now, json.dumps(payload)))

    @serialized
    def pending_legacy(self, now=None):
        now = self.clock() if now is None else now
        with self.db:
            self.db.execute('DELETE FROM legacy_events WHERE at<?', (now - 600,))
            if self.legacy_config() is None:
                self.db.execute("UPDATE legacy_events SET status='superseded' WHERE status='pending'")
        row = self.db.execute("SELECT payload FROM legacy_events WHERE status='pending' ORDER BY at DESC LIMIT 1").fetchone()
        return json.loads(row[0]) if row else None

    @serialized
    def acknowledge_legacy(self, event_id):
        with self.db:
            self.db.execute("UPDATE legacy_events SET status='acknowledged' WHERE id=?", (event_id,))

    @serialized
    def wants_screens(self):
        return self.legacy_config() is not None or any(rule['enabled'] and rule['trigger'].get('kind') == 'watch' and rule['trigger'].get('event') == 'screen_changed'
                   for rule in (self.config or {}).get('rules', []))

    @serialized
    def next_delay(self, now=None):
        """Clock work sleeps until a deadline; configuration changes wake the owner separately."""
        now = self.clock() if now is None else now
        future = []
        for rule in (self.config or {}).get('rules', []):
            if not rule['enabled']:
                continue
            trigger = rule['trigger']
            if trigger['kind'] == 'once':
                due = timestamp(trigger['at'])
                if due > now:
                    future.append(due)
            elif trigger['kind'] == 'daily':
                zone = ZoneInfo(trigger['timeZone'])
                local = datetime.fromtimestamp(now, zone)
                hour, minute = map(int, trigger['time'].split(':'))
                for days in range(4):
                    day = local.date() + timedelta(days=days)
                    wall = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone, fold=0)
                    due = wall.timestamp()
                    back = datetime.fromtimestamp(due, zone)
                    if due > now and back.replace(tzinfo=None) == wall.replace(tzinfo=None) and back.fold == 0:
                        future.append(due)
                        break
            elif trigger['kind'] == 'weekly':
                zone = ZoneInfo(trigger['timeZone'])
                local = datetime.fromtimestamp(now, zone)
                hour, minute = map(int, trigger['time'].split(':'))
                allowed_days = set(trigger['days'])
                for days in range(9):
                    day = local.date() + timedelta(days=days)
                    if WEEKDAYS[day.weekday()] not in allowed_days:
                        continue
                    wall = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone, fold=0)
                    due = wall.timestamp()
                    back = datetime.fromtimestamp(due, zone)
                    if due > now and back.replace(tzinfo=None) == wall.replace(tzinfo=None) and back.fold == 0:
                        future.append(due)
                        break
        return max(0, min(future) - now) if future else None

    @serialized
    def pending(self, now=None):
        self.tick(now)
        return [json.loads(row[0]) for row in self.db.execute("SELECT payload FROM occurrences WHERE status='pending' ORDER BY due,id LIMIT 100")]

    @serialized
    def acknowledge(self, ids):
        if not isinstance(ids, list) or len(ids) > 100 or any(not isinstance(value, str) for value in ids):
            raise AutomationError('Trigger acknowledgments are invalid')
        with self.db:
            for value in ids:
                if not self.db.execute('SELECT 1 FROM occurrences WHERE id=?', (value,)).fetchone():
                    raise AutomationError('Cloud acknowledged an unknown automation trigger')
                self.db.execute("UPDATE occurrences SET status='acknowledged' WHERE id=?", (value,))

    @serialized
    def receive(self, response):
        if not isinstance(response, dict):
            raise AutomationError('Automation response is invalid')
        if response.get('automationConfig') is not None:
            self.apply(response['automationConfig'])
        if 'acknowledgedTriggerIds' in response:
            self.acknowledge(response['acknowledgedTriggerIds'])

    @serialized
    def close(self):
        self.db.close(); self.lock.close()


class StandaloneAutomationClient:
    def __init__(self, journal, request, clock=time.time):
        self.journal, self.request, self.clock = journal, request, clock
        self.next_sync, self.next_send, self.failures = 0, 0, 0
        self.background = False
        self.wake = threading.Event()

    def run(self, stop):
        self.background = True
        try:
            while not stop.is_set():
                self.wake.clear()
                now = self.clock()
                try:
                    self.poll(now)
                    delay = max(0.1, self.next_sync - now)
                    deadline = self.journal.next_delay(now)
                    if deadline is not None:
                        delay = min(delay, max(0.1, deadline))
                    if self.journal.pending(now):
                        delay = min(delay, max(0.1, self.next_send - now))
                    self.wake.wait(min(60, delay))
                except (OSError, ValueError, RuntimeError):
                    self.wake.wait(5)
        finally:
            self.background = False

    def poll(self, now=None):
        now = self.clock() if now is None else now
        self.journal.tick(now)
        if now >= self.next_sync:
            self.next_sync = now + 30
            try:
                from urllib.parse import urlencode
                query = {'deviceId': self.journal.device_id}
                if self.journal.revision:
                    query['automationConfigRevision'] = self.journal.revision
                self.journal.receive(self.request('GET', '/v1/device-automations?' + urlencode(query), None))
            except AutomationUnsupported:
                self.next_sync = now + 60
            except OSError:
                pass
        self.flush(now)

    def flush(self, now=None):
        now = self.clock() if now is None else now
        pending = self.journal.pending(now)
        if not pending or now < self.next_send:
            return
        body = {'deviceId': self.journal.device_id, 'automationVersion': VERSION, 'automationTriggers': pending}
        if self.journal.revision:
            body['automationConfigRevision'] = self.journal.revision
        try:
            self.journal.receive(self.request('POST', '/v1/device-triggers', body))
            self.failures = 0
            self.next_send = now + 1
        except (OSError, AutomationUnsupported):
            self.failures += 1
            self.next_send = now + min(30, 2 ** min(self.failures, 5))
