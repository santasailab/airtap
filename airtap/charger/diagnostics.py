"""A bounded, redacted picture of this charger for a developer who cannot hold it.

Two halves live here:

- `root_diagnostics` runs inside the root setup service, the only signed-runtime process that can read the
  journal (the MCP service runs as `airtap`, which is not in `systemd-journal`). It reads fixed units
  with fixed bounds and redacts every line before anything crosses to the unprivileged process.
- `collect` runs in the service that answers a diagnostics request. It adds the facts that process already holds, redacts everything a
  second time, and caps the whole snapshot.

Nothing here sends phone input, reads a screen, or opens a file that holds a credential.
"""

import ipaddress
import json
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

VERSION = 1
# The services whose journal explains a failed setup or a dropped phone. A caller cannot name others.
OUR_UNITS = ('airtap-setup', 'airtap-hid', 'airtap-mirror', 'airtap', 'airtap-update')
OTHER_UNITS = ('usbmuxd', 'bluetooth')
UNITS = OUR_UNITS + OTHER_UNITS
DEFAULT_MINUTES, MAX_MINUTES = 30, 360
LINES_PER_UNIT = 150
MAX_LINE = 300
# 7 units of 150 lines at about 120 characters is some 130 KiB; the cap bounds the worst case (every line at
# its full 300 characters is 315 KiB). Five snapshots of this size per charger is little to keep on the server.
MAX_BYTES = 256 * 1024
JOURNAL_SECONDS = 20  # for every unit together
# The files under /var/log/airtap that survive a power cut (airtap/hardware/ios_agent/paths.py), sent
# to a server that listed `boot-history`: each its own newest lines, so one long file cannot push out the others.
KEPT_FILES = ('charger.log', 'phone-connection.log', 'hid.log', 'crash.log')
KEPT_LINES = 100

_MASK = re.compile(r'<(?:email|url|token|secret|hex|number|uuid|text|phone|withheld|masked|ip6?:(?:private|public)|mac:…[0-9A-F:]{5}|serial:…[^<>\s]{1,4})>')
_EMAIL = re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+')
_URL = re.compile(r'\b[A-Za-z][A-Za-z0-9+.-]{1,15}://[^\s"\'<>]+')
_JWT = re.compile(r'\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}(?:\.[A-Za-z0-9_-]*)?')
_VALUE = r'("[^"]*"|\'[^\']*\'|“[^”]*”|[^\s,;)]+)'
# A named secret or a name the person chose: whatever follows the separator goes.
_KEYED = re.compile(r'(?i)\b(pass(?:word|code|phrase|key)|psk|pin|secret|token|bearer|authorization|api[-_ ]?key|key|credential|'
                    r'ssid|network|hostname|host|alias|name|device ?name|user(?:name)?|account|email)(\s*[=:]\s*)' + _VALUE)
_SPOKEN = re.compile(r'(?i)\b(pass(?:word|code|phrase|key)|psk|pin|bearer|ssid)(\s+(?:is |was |of )?)' + _VALUE)
_SERIAL_WORD = re.compile(r'(?i)\b(serial(?: ?number)?|udid)(\s*[=:]?\s*)((?=[A-Za-z0-9-]*\d)[A-Za-z0-9-]{6,})')
_MAC = re.compile(r'(?<![0-9A-Fa-f])(?<![0-9A-Fa-f][:-])(?:[0-9A-Fa-f]{2}([:-]))(?:[0-9A-Fa-f]{2}\1){4}[0-9A-Fa-f]{2}(?![0-9A-Fa-f])(?![:-][0-9A-Fa-f])')
_MAC_PATH = re.compile(r'dev_((?:[0-9A-Fa-f]{2}_){5}[0-9A-Fa-f]{2})')
_IPV4 = re.compile(r'(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?!\w)(?!\.\d)')
_IPV6 = re.compile(r'(?<![\w:.])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![\w:])')
_UUID = re.compile(r'(?<![0-9A-Za-z])[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}(?![0-9A-Za-z])')
_UDID = re.compile(r'(?<![0-9A-Za-z])[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}(?![0-9A-Za-z])')
_RELEASE = re.compile(r'\bpi-([0-9a-f]{7})[0-9a-f]{33}\b')
_HEX = re.compile(r'(?<![0-9A-Za-z])[0-9A-Fa-f]{12,}(?![0-9A-Za-z])')
_DIGITS = re.compile(r'(?<![0-9A-Za-z])\d{11,}(?![0-9A-Za-z])')
_APPLE_SERIAL = re.compile(r'(?<![A-Za-z0-9_-])(?=[A-Z0-9]*[0-9])(?=[A-Z0-9]*[A-Z])[A-Z0-9]{10,12}(?![A-Za-z0-9_-])')
_SECRET = re.compile(r'(?<![A-Za-z0-9+/_=-])[A-Za-z0-9+/_-]{24,}={0,2}(?![A-Za-z0-9+/_=-])')
_POSSESSIVE = re.compile(r'[^\s<>]+(?: [^\s<>]+)?[’\']s (?:iPhone|iPad|iPod|[Pp]hone|Apple Watch|MacBook\S*|AirPods\S*)'
                         r'(?: (?:\d+|Pro|Max|Plus|mini|SE|Air))*')
_DOUBLE = re.compile(r'"([^"]{0,400})"')
_CURLY = re.compile(r'“([^”]{0,400})”')
_SINGLE = re.compile(r'(?<![A-Za-z0-9])[\'‘](.{0,400}?)[\'’](?![A-Za-z0-9])')
_SAFE_QUOTED = re.compile(r'/[A-Za-z0-9_./:@+…-]*')
_NON_ASCII = re.compile(r'[^\s<>]*[^\x00-\x7f…’‘“”][^\s<>]*')  # the whole word, so no part of a name is left
_CONTROL = re.compile(r'[\x00-\x1f\x7f]+')
_RELEASE_NAME = re.compile(r'pi-[0-9a-f]{40}(?:-e)?')
# Messages of ours that carry a name the person chose, by their shape.
_SHAPES = (
    (re.compile(r'(paired with \S+ )\(.*\)(; trusting)'), r'\1(<phone>)\2'),
    (re.compile(r'(refusing the pairing with \S+ )\(.*\)(: it is not the phone)'), r'\1(<phone>)\2'),
    (re.compile(r'(mirror state: \S+ -> \S+) \(.*\)\s*$'), r'\1 (<phone>)'),
    (re.compile(r'^(uxplay): .*$'), r'\1: <withheld>'),
    (re.compile(r'(connection request from ).*$'), r'\1<phone>'),
    (re.compile(r'(found ).+( \d+(?:\.\d+)+ for udid )'), r'\1<phone>\2'),
)
# usbmuxd and bluetoothd are not ours. A line is kept when it starts the way their own code's messages do;
# any other line is counted and withheld. The masks below still apply to a line that is kept.
_USBMUXD_PREFIX = re.compile(r'^\[\d\d:\d\d:\d\d\.\d+\]\[\d\]\s*')
_KNOWN = {
    'usbmuxd': re.compile(r'(?:usbmuxd v|usbmuxd shutting|Using libusb|Initialization complete|Enabled exit|Connecting to new device|'
                          r'Connected to v|Removed device|Found new device|New device|Device \S+ (?:is|has) |Could not |Cannot |preflight|'
                          r'Error|ERROR|Failed|Caught signal|No devices|Exiting|Shutdown complete|Waiting for user|Pairing|'
                          r'[Ll]ockdown|Is this device|Config|Skipping|Received|libusb|usb_|USB |device_|client_|get_|set_|\w+: Device )'),
    'bluetooth': re.compile(r'(?:(?:src|profiles|plugins|attrib|gatt|btio|lib|mesh|obexd|client)/[\w./-]+:\S*\(\)|Bluetooth daemon|'
                            r'Starting SDP|Bluetooth management|Endpoint (?:un)?registered|Failed to |Unable to |No |Authentication|'
                            r'Connection|Battery Provider|Admin Policy|Player registered|hci\d|Controller|RFKILL|Loading|Terminating|'
                            r'Stopping|Exit|Disconnect|Refusing|Too |Not |Agent|Pairing|ATT |GATT |HID |input-|sap-|a2dp-|avrcp|avdtp|profile)'),
}


# The signed image's updater prints each result as one JSON object of fixed words. Quoted
# text is masked wholesale further down, which would leave nothing of it: `{"<text>": "<text>"}`. So such a
# line is rewritten as `update status=deferred reason=setup-step-running …`, keeping a value only where it has
# the shape that field's own code gives it. Anything else in the object is masked as before.
# Only in the updater's own journal, where `status` and `reason` are words its code chose.
_UPDATE_UNIT = 'airtap-update'
_UPDATE_KEY = re.compile(r'[A-Za-z]{1,32}')
_UPDATE_WORDS = {'status': re.compile(r'[a-z][a-z-]{0,39}'), 'reason': re.compile(r'[a-z][a-z-]{0,39}'),
                 'cause': re.compile(r'[A-Za-z]{1,40}')}  # cause: an exception's class name
_UPDATE_RELEASES = ('release', 'previous', 'current')


def _update_line(body):
    if not (body.startswith('{"') and body.endswith('}')):
        return None
    try:
        value = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, dict) or not isinstance(value.get('status'), str) or not all(_UPDATE_KEY.fullmatch(key) for key in value):
        return None
    parts = []
    for key, item in value.items():
        if item is None or type(item) in (bool, int):
            word = json.dumps(item)
        elif isinstance(item, str) and ((key in _UPDATE_WORDS and _UPDATE_WORDS[key].fullmatch(item))
                                        or (key in _UPDATE_RELEASES and _RELEASE_NAME.fullmatch(item))):
            word = item
        else:
            word = '<text>'
        parts.append('{}={}'.format(key, word))
    return 'update ' + ' '.join(parts)


_QVH_UNITS = (None, 'airtap-mirror')
_QVH_JSON = re.compile(r'^(.*?\bqvh:\s*)(\{.*\})\s*$')
_QVH_LEVELS = {'trace', 'debug', 'info', 'warn', 'warning', 'error', 'fatal', 'panic'}


def _qvh_line(line):
    """Rewrite qvh's JSON logrus lines into plain text so quote-redaction does not erase them.

    Only known fields (level, msg, error/err/original_error/error_message) survive; the rewritten
    line still passes through every privacy mask below (serials, phone names, secrets, quotes).
    """
    match = _QVH_JSON.match(line)
    if not match:
        return None
    try:
        value = json.loads(match.group(2))
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, dict):
        return None
    level, msg = value.get('level'), value.get('msg')
    if isinstance(level, str) and level.lower() in _QVH_LEVELS and isinstance(msg, str):
        parts = ['[{}] {}'.format(level.lower(), msg)]
        for key in ('error', 'err', 'original_error'):
            detail = value.get(key)
            if isinstance(detail, str) and detail:
                parts.append('{}={}'.format(key, detail))
        return match.group(1) + ' '.join(parts)
    error_message = value.get('error_message')
    if isinstance(error_message, str):
        parts = ['[error] ' + error_message]
        original = value.get('original_error')
        if isinstance(original, str) and original:
            parts.append('original_error=' + original)
        return match.group(1) + ' '.join(parts)
    return None


def _tail(value, keep=4):
    return re.sub(r'[^A-Za-z0-9]', '', value)[-keep:].upper()


def _mac(match):
    octets = re.split(r'[:_-]', match.group(1) if match.re is _MAC_PATH else match.group(0))
    masked = '<mac:…{}:{}>'.format(octets[-2].upper(), octets[-1].upper())
    return 'dev_' + masked if match.re is _MAC_PATH else masked


def _address(match):
    text = match.group(0)
    for tail in ('', ':'):  # an address that ends a clause: "fe80::1: unreachable"
        candidate = text[:len(text) - len(tail)] if tail and text.endswith(tail) else text
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        return '<{}:{}>{}'.format('ip' if address.version == 4 else 'ip6', 'public' if address.is_global else 'private',
                                  text[len(candidate):])
    return text  # a time of day or a version number, not an address


def _hex(match):
    text = match.group(0)
    if len(text) in (24, 25, 40):  # an iPhone's USB serial or older identifier
        return '<serial:…{}>'.format(_tail(text))
    if len(text) >= 16 or re.search(r'[A-Fa-f]', text):
        return '<hex>'
    return '<number>'


def _secret(match):
    text = match.group(0)
    if text.startswith('/') and all(len(part) <= 40 for part in text.split('/')):
        return text  # a path; its parts have already passed the masks above
    classes = sum(bool(re.search(pattern, text)) for pattern in (r'[0-9]', r'[A-Z]', r'[a-z]'))
    return '<secret>' if classes == 3 or (classes == 2 and '/' not in text and len(text) >= 32) else text


def _quoted(match):
    inner = match.group(1)
    if not inner or _SAFE_QUOTED.fullmatch(inner) or not _MASK.sub('', inner).strip(' …'):
        return match.group(0)
    return match.group(0)[0] + '<text>' + match.group(0)[-1]


def redact(text, unit=None):
    """One log line or state detail with everything that names the owner, the phone or a network masked.

    Masking is by shape, not by a list of this owner's values, so it does not depend on knowing them:
    whatever looks like an address, an identifier, a secret or quoted text goes, even when it was none.
    Returns '<withheld>' for a line of usbmuxd or bluetoothd that does not start like one of theirs.
    Applying it twice changes nothing.
    """
    if not isinstance(text, str):
        return '<withheld>'
    line = _CONTROL.sub(' ', text)
    if len(line) > 2000:  # bound the work, and never leave half of a secret at the cut
        line = line[:2000].rsplit(' ', 1)[0]
    line = line.rstrip()
    if unit in _KNOWN:
        stamp = _STAMP.match(line)
        body = line[stamp.end():] if stamp else line
        if not body.startswith('systemd: ') and not _KNOWN[unit].match(_USBMUXD_PREFIX.sub('', body)):
            return (stamp.group(0) if stamp else '') + '<withheld>'
    if unit == _UPDATE_UNIT:
        stamp = _STAMP.match(line)
        result = _update_line(line[stamp.end():] if stamp else line)
        if result is not None:
            line = (stamp.group(0) if stamp else '') + result
    elif unit in _QVH_UNITS:
        result = _qvh_line(line)
        if result is not None:
            line = result
    for pattern, replacement in _SHAPES:
        line = pattern.sub(replacement, line)
    line = _EMAIL.sub('<email>', line)
    line = _URL.sub('<url>', line)
    line = _JWT.sub('<token>', line)
    line = _SERIAL_WORD.sub(lambda m: '{}{}<serial:…{}>'.format(m.group(1), m.group(2), _tail(m.group(3))), line)
    line = _KEYED.sub(r'\1\2<masked>', line)
    line = _SPOKEN.sub(r'\1\2<masked>', line)
    line = _MAC_PATH.sub(_mac, line)
    line = _MAC.sub(_mac, line)
    line = _UUID.sub('<uuid>', line)
    line = _UDID.sub(lambda m: '<serial:…{}>'.format(_tail(m.group(0))), line)
    line = _IPV4.sub(_address, line)
    line = _IPV6.sub(_address, line)
    line = _RELEASE.sub(r'pi-\1…', line)
    line = _HEX.sub(_hex, line)
    line = _DIGITS.sub('<number>', line)
    line = _APPLE_SERIAL.sub(lambda m: '<serial:…{}>'.format(_tail(m.group(0))), line)
    line = _SECRET.sub(_secret, line)
    line = _POSSESSIVE.sub('<phone>', line)
    line = _DOUBLE.sub(_quoted, line)
    line = _CURLY.sub(_quoted, line)
    line = _SINGLE.sub(_quoted, line)
    line = _NON_ASCII.sub('<text>', line)
    if len(line) > MAX_LINE:
        line = line[:MAX_LINE - 1] + '…'
    return line


_STAMP = re.compile(r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ \d ')


def _journal_lines(raw, unit):
    """`journalctl -o json` output as '<UTC time> <priority> <message>' lines, each redacted."""
    lines = []
    for record in raw.splitlines():
        try:
            entry = json.loads(record)
            message = entry['MESSAGE']
            if not isinstance(message, str):  # journald gives bytes that are not text as a list of numbers
                message = '<withheld>'
            at = datetime.fromtimestamp(int(entry['__REALTIME_TIMESTAMP']) / 1_000_000, timezone.utc)
            priority = entry.get('PRIORITY')
            priority = priority if isinstance(priority, str) and re.fullmatch(r'[0-7]', priority) else '6'
            source = 'systemd: ' if entry.get('SYSLOG_IDENTIFIER') == 'systemd' else ''
        except (ValueError, KeyError, TypeError, OverflowError, OSError):
            continue
        for part in message.split('\n')[:40]:  # a traceback is one entry
            lines.append(redact('{} {} {}{}'.format(at.strftime('%Y-%m-%dT%H:%M:%SZ'), priority, source, part), unit))
    return lines[-LINES_PER_UNIT:]


def minutes_value(value):
    if type(value) is not int or not 1 <= value <= MAX_MINUTES:
        raise ValueError('Diagnostics window is invalid')
    return value


def read_journal(minutes, *, run=subprocess.run, clock=time.monotonic):
    """The last lines of each unit's journal, redacted; None for a unit that could not be read. Needs root
    or the systemd-journal group."""
    minutes, deadline, result = minutes_value(minutes), clock() + JOURNAL_SECONDS, {}
    for unit in UNITS:
        remaining = deadline - clock()
        if remaining <= 0.5:
            result[unit] = None
            continue
        try:
            done = run(['/usr/bin/journalctl', '--unit=' + unit + '.service', '--since=-{}min'.format(minutes),
                        '--lines={}'.format(LINES_PER_UNIT), '--output=json',
                        '--output-fields=MESSAGE,PRIORITY,SYSLOG_IDENTIFIER,__REALTIME_TIMESTAMP', '--no-pager', '--quiet'],
                       capture_output=True, timeout=min(6, remaining), check=False, stdin=subprocess.DEVNULL)
            result[unit] = _journal_lines(done.stdout.decode('utf-8', 'replace'), unit) if done.returncode == 0 else None
        except (OSError, subprocess.SubprocessError, ValueError):
            result[unit] = None
    return result


def paired_devices(root=Path('/var/lib/bluetooth')):
    """How many phones BlueZ holds keys for. A count only: the folder names are Bluetooth addresses."""
    try:
        count = 0
        for adapter in Path(root).iterdir():
            if not adapter.is_dir():
                continue
            for device in adapter.iterdir():
                if re.fullmatch(r'(?:[0-9A-F]{2}:){5}[0-9A-F]{2}', device.name):
                    try:
                        info = (device / 'info').read_text(errors='replace')
                    except OSError:
                        continue
                    count += bool(re.search(r'^\[(?:LinkKey|(?:Peripheral|Slave)?LongTermKey)\]', info, re.M))
        return count
    except OSError:
        return None


def update_releases(path=Path('/var/lib/airtap-update/state.json')):
    """The updater's current and previous release, or None when its state cannot be read."""
    try:
        value = json.loads(Path(path).read_text())
        return {key: value[key] if isinstance(value[key], str) and _RELEASE_NAME.fullmatch(value[key]) else None
                for key in ('current', 'previous')}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def root_diagnostics(minutes, *, journal=read_journal, paired=paired_devices, update=update_releases):
    """What only root can read, already redacted. Runs in the setup service; see controls.RootControlsServer."""
    return {'journal': journal(minutes), 'pairedDevices': paired(), 'update': update()}


def checked_root(value):
    """A root answer taken as data: its shape is checked and every line is redacted again on this side."""
    if not isinstance(value, dict) or set(value) != {'journal', 'pairedDevices', 'update'}:
        raise ValueError('Root diagnostics are invalid')
    journal, paired, update = value['journal'], value['pairedDevices'], value['update']
    if not isinstance(journal, dict) or set(journal) - set(UNITS):
        raise ValueError('Root diagnostics are invalid')
    units = {}
    for unit, lines in journal.items():
        if lines is None:
            units[unit] = None
        elif isinstance(lines, list) and all(isinstance(line, str) for line in lines):
            units[unit] = [redact(line, unit) for line in lines[-LINES_PER_UNIT:]]
        else:
            raise ValueError('Root diagnostics are invalid')
    if paired is not None and (type(paired) is not int or not 0 <= paired <= 1000):
        raise ValueError('Root diagnostics are invalid')
    if update is not None:
        if not isinstance(update, dict) or set(update) != {'current', 'previous'} or any(
                item is not None and not (isinstance(item, str) and _RELEASE_NAME.fullmatch(item)) for item in update.values()):
            raise ValueError('Root diagnostics are invalid')
    return {'journal': units, 'pairedDevices': paired, 'update': update}


def uptime_seconds(path='/proc/uptime'):
    try:
        return int(float(Path(path).read_text().split()[0]))
    except (OSError, ValueError, IndexError):
        return None


_SERVICE_STATES = {'active', 'inactive', 'failed', 'activating', 'deactivating', 'reloading'}


def service_states(*, run=subprocess.run):
    """systemd's one-word state of each unit. Reading it needs no privilege."""
    try:
        done = run(['/usr/bin/systemctl', 'is-active', *(unit + '.service' for unit in UNITS)],
                   capture_output=True, timeout=5, check=False, stdin=subprocess.DEVNULL)
        words = done.stdout.decode('ascii', 'replace').split()
    except (OSError, subprocess.SubprocessError, ValueError):
        words = []
    if len(words) != len(UNITS):
        return {unit: 'unknown' for unit in UNITS}
    return {unit: word if word in _SERVICE_STATES else 'unknown' for unit, word in zip(UNITS, words)}


def wifi(interface='wlan0', *, sys_root=Path('/sys/class/net'), wireless=Path('/proc/net/wireless')):
    """Whether Wi-Fi is up and how strong, from the kernel's own counters. No network name is read."""
    try:
        connected = (Path(sys_root) / interface / 'operstate').read_text().strip() == 'up'
    except OSError:
        return {'connected': None, 'signalDbm': None}
    signal = None
    try:
        for line in Path(wireless).read_text().splitlines():
            if line.strip().startswith(interface + ':'):
                signal = int(float(line.split()[3]))
    except (OSError, ValueError, IndexError):
        signal = None
    return {'connected': connected, 'signalDbm': signal if connected and signal is not None and -120 <= signal <= 0 else None}


def _file_tail(path):
    with open(path, 'rb') as file:
        file.seek(0, 2)
        start = max(0, file.tell() - 64 * 1024)
        file.seek(start)
        lines = file.read().decode('utf-8', 'replace').splitlines()
    return lines[1:] if start else lines  # a line cut by the seek is not sent


def kept_log(path, limit=LINES_PER_UNIT):
    """The end of one of the bounded log files kept on disk (paths.keep_log), redacted. Lines from the older file
    come first when the newer one has just been started."""
    path = Path(path)
    try:
        lines = _file_tail(path)
    except OSError:
        return None
    if len(lines) < limit:
        try:
            lines = _file_tail(path.with_name(path.name + '.1')) + lines
        except OSError:
            pass
    return [redact(line) for line in lines[-limit:]]


def kept_files(folder):
    """Every kept file's newest lines, redacted; None for one that is not there."""
    return {name: kept_log(Path(folder) / name, KEPT_LINES) for name in KEPT_FILES}


_PHONE_KEYS = ('usb', 'bluetooth', 'screen', 'controlsState', 'reason', 'setupComplete', 'connectionReady', 'controlsReady')


def phone_facts(attached, status):
    """Whether an iPhone is on the cable and whether it accepts the charger's trust record, from the status
    snapshot the link already holds. No identifier of the phone is included."""
    trust = 'unknown'
    if isinstance(status, dict):
        trust = {'connected': 'accepted', 'untrusted': 'not_accepted', 'disconnected': 'no_phone'}.get(status.get('usb'), 'unknown')
    kept = {key: status.get(key) for key in _PHONE_KEYS} if isinstance(status, dict) else None
    if kept is not None:
        age = status.get('ageMs')
        kept['ageSeconds'] = age // 1000 if type(age) is int and age >= 0 else None
    return {'onUsb': attached if isinstance(attached, bool) else None, 'trust': trust, 'status': kept}


def mirror_facts(state, now):
    if not isinstance(state, dict):
        return None
    since = state.get('since')
    return {'state': redact(str(state.get('state', 'unknown')))[:40], 'detail': redact(str(state.get('detail') or '')),
            'secondsInState': int(now - since) if isinstance(since, (int, float)) and 0 <= now - since < 10 ** 8 else None}


def _size(snapshot):
    return len(json.dumps(snapshot, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))


def fit(snapshot, maximum=MAX_BYTES):
    """Drop the oldest lines of the longest unit or kept file until the snapshot is within its size limit."""
    dropped = 0
    groups = [snapshot['journal']['units'], snapshot.get('keptLogs') or {}]
    while True:
        snapshot['redaction']['droppedForSize'] = dropped  # measured with the count it will carry
        if _size(snapshot) <= maximum:
            return snapshot
        group, name = max(((group, name) for group in groups for name, lines in group.items() if lines), default=(None, None),
                          key=lambda item: sum(len(line) for line in item[0][item[1]]))
        if group is None:
            raise ValueError('Diagnostics exceed their size limit')
        lines = group[name]
        cut = max(1, len(lines) // 10)
        group[name] = lines[cut:]
        dropped += cut


def collect(minutes, *, release, root=None, attached=None, phone_status=None, seconds_since_report=None, mirror=None,
            services=service_states, uptime=uptime_seconds, wireless=wifi, kept_logs=None, boots=None, kept=None, clock=time.time):
    """The whole snapshot. Each fact that cannot be read is None; one unreadable part never loses the rest.

    `root` asks the root setup service for the journal, the paired-phone count and the updater's releases.
    When it cannot answer (the service is down, or still runs a release from before this), the journal is
    marked unavailable and the two log files the link can read itself stand in for its own two services.

    `boots` (the boot record's recent()) and `kept` (kept_files) are given only for a server that listed
    `boot-history`: an older one refuses a snapshot with fields it does not know.
    """
    minutes = minutes_value(minutes)
    now = clock()
    source, reason, privileged = 'root', None, None
    try:
        if root is None:
            raise LookupError()
        privileged = checked_root(root(minutes))
    except Exception as error:  # the reason is the class name only; exception text can carry anything
        source, reason = 'unavailable', 'no_root_helper' if isinstance(error, LookupError) else type(error).__name__
    units = dict(privileged['journal']) if privileged else {}
    if privileged is None:
        for unit, lines in (kept_logs() if kept_logs else {}).items():
            if unit in UNITS and lines is not None:
                units[unit], source = [redact(line) for line in lines[-LINES_PER_UNIT:]], 'kept-logs'
    units = {unit: units.get(unit) for unit in UNITS}
    withheld = sum(line.endswith('<withheld>') for lines in units.values() if lines for line in lines)

    def safe(read, fallback=None):
        try:
            return read()
        except Exception:
            return fallback

    snapshot = {
        'v': VERSION,
        'collectedAt': datetime.fromtimestamp(now, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'windowMinutes': minutes,
        'facts': {
            'release': release if isinstance(release, str) and re.fullmatch(r'development|[0-9a-f]{40}(?:-e)?', release) else 'development',
            'uptimeSeconds': safe(uptime),
            'services': safe(services, {unit: 'unknown' for unit in UNITS}),
            'phone': phone_facts(attached, phone_status),
            'bluetooth': {'pairedDevices': privileged['pairedDevices'] if privileged else None},
            'wifi': safe(wireless, {'connected': None, 'signalDbm': None}),
            'cloud': {'secondsSinceReport': int(seconds_since_report) if isinstance(seconds_since_report, (int, float))
                      and 0 <= seconds_since_report < 10 ** 8 else None},
            'mirror': safe(lambda: mirror_facts(mirror() if mirror else None, now)),
            'update': privileged['update'] if privileged else None,
        },
        'journal': {'source': source, **({'reason': reason[:60]} if reason else {}), 'units': units},
        'redaction': {'v': VERSION, 'withheldLines': withheld, 'droppedForSize': 0},
    }
    if boots is not None:
        snapshot['facts']['boots'] = safe(boots)
    if kept is not None:
        files = safe(kept, {}) or {}
        snapshot['keptLogs'] = {name: None if files.get(name) is None else
                                [redact(line) for line in files[name][-KEPT_LINES:]] for name in KEPT_FILES}
    return fit(snapshot)
