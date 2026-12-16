"""How each boot of this charger ended, kept on its own disk.

A charger that loses power or resets leaves no line saying so: the journal is in memory and the last seconds
of any file are not yet on disk. So the cloud link keeps one small record per boot and forces it to disk
when it changes: when the boot began, when the link last saw it, whether the link was stopped (a shutdown,
a reboot or a service stop), and what the Pi said about power. The next boot reads it and says how the last
one ended. Nothing here touches the phone; any failure costs only the record.
"""

import json
import logging
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

LOG = logging.getLogger(__name__)
FILE = 'boots.json'
KEEP_SECONDS = 3 * 86_400
MAX_BOOTS = 20
BEAT_SECONDS = 15  # how often the link calls beat(); a change of power state is written at once
WRITE_SECONDS = 60  # otherwise the record is refreshed once a minute
_FACTS = ('resetReason', 'pmicReset', 'supplyMaxMa', 'usbOverCurrent')
_HEX = re.compile(r'0x[0-9a-f]{1,16}')
_STAMP = re.compile(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ')


def _stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _seconds(stamp):
    return datetime.strptime(stamp, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc).timestamp()


def read_boot_id(path=Path('/proc/sys/kernel/random/boot_id')):
    try:
        value = Path(path).read_text().strip().replace('-', '')
    except OSError:
        return None
    return value if re.fullmatch(r'[0-9a-f]{32}', value) else None


def read_uptime(path=Path('/proc/uptime')):
    try:
        return float(Path(path).read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _cell(path):
    """One 32-bit device-tree cell, or None."""
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return None
    return int.from_bytes(raw, 'big') if len(raw) == 4 else None


def reset_facts(chosen=Path('/proc/device-tree/chosen')):
    """What the Pi's firmware recorded as this boot began, raw: the reset status register (`bootloader/rsts`),
    the power chip's reset reason (`power/power_reset`), the current the supply offered and whether USB was
    over its current. The register values are not decoded: their meanings are not documented."""
    chosen = Path(chosen)
    rsts, pmic = _cell(chosen / 'bootloader' / 'rsts'), _cell(chosen / 'power' / 'power_reset')
    supply, over = _cell(chosen / 'power' / 'max_current'), _cell(chosen / 'power' / 'usb_over_current_detected')
    return {'resetReason': None if rsts is None else '0x{:x}'.format(rsts),
            'pmicReset': None if pmic is None else '0x{:x}'.format(pmic),
            'supplyMaxMa': supply if supply is not None and supply <= 100_000 else None,
            'usbOverCurrent': bool(over) if over in (0, 1) else None}


def read_throttled(*, run=subprocess.run):
    """`vcgencmd get_throttled`: since this boot, whether the supply dipped or the chip throttled. Needs the
    `video` group, which the cloud link's user has."""
    try:
        done = run(['/usr/bin/vcgencmd', 'get_throttled'], capture_output=True, timeout=3, check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.fullmatch(r'throttled=(0x[0-9a-fA-F]{1,16})\s*', done.stdout.decode('ascii', 'replace'))
    return match.group(1).lower() if done.returncode == 0 and match else None


def _valid(entry):
    return (isinstance(entry, dict) and isinstance(entry.get('bootId'), str) and re.fullmatch(r'[0-9a-f]{32}', entry['bootId'])
            and all(isinstance(entry.get(key), str) and _STAMP.fullmatch(entry[key]) for key in ('startedAt', 'lastSeenAt'))
            and (entry.get('stoppedAt') is None or isinstance(entry['stoppedAt'], str) and _STAMP.fullmatch(entry['stoppedAt']))
            and all(entry.get(key) is None or isinstance(entry[key], str) and _HEX.fullmatch(entry[key])
                    for key in ('throttled', 'resetReason', 'pmicReset'))
            and (entry.get('supplyMaxMa') is None or type(entry['supplyMaxMa']) is int and 0 <= entry['supplyMaxMa'] <= 100_000)
            and entry.get('usbOverCurrent') in (None, True, False))


def ended(entry):
    return 'stopped' if entry['stoppedAt'] else 'cut'


def summary(previous, current):
    """The one line a new boot logs about the boot before it. Fixed words, times and hex values only."""
    up = int((_seconds(previous['lastSeenAt']) - _seconds(previous['startedAt'])) // 60)
    how = ('after its software was stopped' if ended(previous) == 'stopped'
           else 'without a stop (power loss, reset or hang)')
    over = {True: 'yes', False: 'no'}.get(current.get('usbOverCurrent'), 'unknown')
    supply = 'unknown' if current.get('supplyMaxMa') is None else '{} mA'.format(current['supplyMaxMa'])
    return ('Previous boot ended {}: up {} min, last seen {}, throttled {}. This boot: reset {}, PMIC {}, supply {}, '
            'USB over-current {}').format(how, up, previous['lastSeenAt'], previous.get('throttled') or 'unknown',
                                          current.get('resetReason') or 'unknown', current.get('pmicReset') or 'unknown', supply, over)


class Boots:
    def __init__(self, directory, *, clock=time.time, uptime=read_uptime, boot_id=read_boot_id, facts=reset_facts,
                 throttled=read_throttled):
        self.path = Path(directory) / FILE
        self.clock, self.uptime, self.boot_id, self.facts, self.throttled = clock, uptime, boot_id, facts, throttled
        self._entries, self._written = [], None

    def _load(self):
        try:
            value = json.loads(self.path.read_text())
            entries = value['boots'] if isinstance(value, dict) and isinstance(value.get('boots'), list) else []
        except (OSError, ValueError, KeyError):
            entries = []
        return [entry for entry in entries if _valid(entry)]

    def _save(self):
        now = self.clock()
        self._entries = [entry for entry in self._entries if now - _seconds(entry['lastSeenAt']) <= KEEP_SECONDS][-MAX_BOOTS:]
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_name(FILE + '.tmp')
            descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(descriptor, json.dumps({'v': 1, 'boots': self._entries}, separators=(',', ':')).encode())
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            os.replace(str(temporary), str(self.path))
            folder = os.open(str(self.path.parent), os.O_RDONLY)
            try:
                os.fsync(folder)
            finally:
                os.close(folder)
            self._written = now
        except OSError:
            pass

    def begin(self):
        """At the link's start. Returns the previous boot's entry, with how it ended, when this is a new boot."""
        boot, now = self.boot_id(), self.clock()
        if boot is None:
            return None
        self._entries = self._load()
        last = self._entries[-1] if self._entries else None
        previous = None
        if last is not None and last['bootId'] == boot:
            last.update(stoppedAt=None, lastSeenAt=_stamp(now))  # the link restarted; the boot goes on
        else:
            up = self.uptime()
            self._entries.append({'bootId': boot, 'startedAt': _stamp(now - (up or 0)), 'lastSeenAt': _stamp(now),
                                  'stoppedAt': None, 'throttled': self.throttled(), **self.facts()})
            if last is not None:
                previous = {**last, 'ended': ended(last)}
                (LOG.info if previous['ended'] == 'stopped' else LOG.warning)('%s', summary(last, self._entries[-1]))
        self._save()
        return previous

    def beat(self):
        """Every BEAT_SECONDS while the link runs: the boot is still alive, and how the supply has done."""
        if not self._entries:
            return
        current, throttled, now = self._entries[-1], self.throttled(), self.clock()
        changed = throttled is not None and throttled != current['throttled']
        if changed or self._written is None or now - self._written >= WRITE_SECONDS:
            current.update(lastSeenAt=_stamp(now), **({'throttled': throttled} if changed else {}))
            up = self.uptime()
            if up is not None:  # the clock reads early after a boot until the network sets it
                current['startedAt'] = _stamp(now - up)
            self._save()

    def stop(self):
        """The link is being stopped: if the boot ends now, it ended after a stop."""
        if self._entries:
            stamp = _stamp(self.clock())
            self._entries[-1].update(stoppedAt=stamp, lastSeenAt=stamp)
            self._save()

    def recent(self, limit=10):
        """For a diagnostic snapshot: the newest boots first, without their ids."""
        current = self._entries[-1]['bootId'] if self._entries else None
        return [{'startedAt': entry['startedAt'], 'lastSeenAt': entry['lastSeenAt'],
                 'ended': 'running' if entry['bootId'] == current else ended(entry), 'throttled': entry['throttled'],
                 **{key: entry[key] for key in _FACTS}} for entry in reversed(self._entries[-limit:])]
