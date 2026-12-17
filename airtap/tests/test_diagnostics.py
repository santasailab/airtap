import base64
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from airtap.charger import diagnostics
from airtap.charger.diagnostics import redact

MAC = 'A4:C3:F0:12:9B:7E'
UDID = '00008110-001A2B3C4D5E801E'
USB_SERIAL = '00008110001A2B3C4D5E801E'
# Synthetic shapes for the redactor. No signing key, external issuer or reusable credentials.
def _sample(value):
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


JWT = ".".join((_sample(b'{"alg":"none"}'), _sample(b'{"example":true}'), _sample(b"dummy-signature")))
TOKEN = _sample(bytes(range(34)))
# What must never survive, whatever line it arrived in.
PRIVATE = (MAC, MAC.replace(':', '_'), MAC.replace(':', '-'), 'A4:C3:F0:12', UDID, USB_SERIAL, '001A2B3C4D5E', JWT, TOKEN,
           'Alex', 'HomeNet', 'hunter2', '482913', 'alex@example.com', '192.168.1.24', '8.8.4.4', 'fe80::1ff:fe23:4567:890a',
           'F2LXK0AAKXK1', 'Mum', 'Rivera', 'api.meanwhile.example', 'Zoë')

# Lines as this repository's own log statements write them, with values as a real charger would fill them in.
OURS = [
    # hid_daemon.py, hid_core.py, bluez.py
    'control channel from ' + MAC,
    'refusing interrupt channel from unbonded device ' + MAC,
    'pairing invitation to {} not answered: [Errno 112] Host is down'.format(MAC),
    "paired through the charger's invitation to " + MAC,
    '{} failed authentication (org.bluez.Error.AuthenticationFailed); keeping its pairing unless the next call fails the same way'.format(MAC),
    "{} no longer has the charger's Bluetooth keys (Authentication Failed); dropping its pairing here".format(MAC),
    'could not reach {}: [Errno 113] No route to host'.format(MAC),
    'HID connected to ' + MAC,
    'HID disconnected from {} (peer closed)'.format(MAC),
    'paired with {} (Alex’s iPhone); trusting'.format(MAC),
    "paired with {} (Alex's iPhone 15 Pro); trusting".format(MAC),
    'paired with {} (Mum); trusting'.format(MAC),
    'rejected RequestConfirmation from /org/bluez/hci0/dev_{} (pairing window closed)'.format(MAC.replace(':', '_')),
    'accepted AuthorizeService from /org/bluez/hci0/dev_' + MAC.replace(':', '_'),
    'PAIRING WINDOW OPEN for 120s',
    # hid_daemon.py and bluez.py since one-tap pairing
    'pairing check: {} is linked; no pairing window is needed'.format(MAC),
    'pairing check: nothing is paired with {}; the window opens clean'.format(MAC),
    'pairing check: {} did not link ([Errno 112] Host is down) and is not on the cable; keeping its pairing'.format(MAC),
    'pairing check: {} did not link in 6s (org.bluez.Error.AuthenticationFailed); removed its pairing from BlueZ before '
    'opening the pairing window'.format(MAC),
    'pairing window: {} has paired; waiting up to 20s for it to open the keyboard link'.format(MAC),
    "pairing window: {} is paired and did not answer the charger's call: [Errno 112] Host is down".format(MAC),
    'pairing window: the keyboard link to {} is up; its pairing works. Closing the window'.format(MAC),
    "pairing window: {} still refuses the charger's Bluetooth keys (Authentication Failed) after its pairing was removed "
    '2 times; not removing it again in this window'.format(MAC),
    'pairing window: {} paired here but has no key for the keyboard link (Authentication Failed): a half bond, as a '
    'Bluetooth LE pairing without transport bridging leaves. Removed it from BlueZ; the window stays open for the phone to '
    'pair from its Settings (1 of 2)'.format(MAC),
    "refusing the pairing with {} (Mum): it is not the phone on this charger's cable; removing it".format(MAC),
    "refusing the pairing with {} (Alex’s iPhone): it is not the phone on this charger's cable; removing it".format(MAC),
    'could not remove the pairing with ' + MAC,
    # mirror_daemon.py, pointer.py
    'phone: USB device 7, configuration 4 of 5, pairing saved 2026-11-19 21:04',
    "trust check: the phone accepts the charger's trust record after 3s",
    'trust check: usbmuxd restarted after 12s',
    'mirror state: connecting -> mirroring (Alex’s iPhone)',
    'mirror state: idle -> connecting preparing USB capture (unlock the phone, tap Trust if asked)',
    'qvh: found device with serial {} and udid {}'.format(USB_SERIAL, UDID),
    'uxplay: connection request from Alex’s iPhone ({}) with deviceID {}'.format(MAC, MAC),
    'usb reset helper failed (1): could not open /dev/bus/usb/001/007 for ' + USB_SERIAL,
    'a different phone is attached ({} -> {}): loading its calibration'.format(USB_SERIAL, '00008120000A1B2C3D4E002F'),
    'pointer calibration for phone {} loaded (1179x2556)'.format(USB_SERIAL),
    'no calibration for phone {} yet: pointer input is disabled until it is measured'.format(UDID),
    # lines the charger's own services write
    'Cloud link ended (ConnectionResetError); last report 17 s ago',
    'Cloud link ended (Cloud link request failed (HTTP 502)); no report yet',
    'Phone-control request refused (not_authorized)',
    'Phone wake stage=key_sent elapsed_ms=412',
    'Setup step wifi.configure failed (wifi_failed)',
    'Bluetooth setup is unavailable (DBusError org.bluez.Error.NotReady); check the trusted charger installation.',
    # What a careless future line, a traceback or another program could carry.
    'joining network ssid="HomeNet" password=hunter2',
    "wifi.configure {'kind': 'wifi.configure', 'ssid': 'HomeNet', 'password': 'hunter2', 'security': 'wpa2'}",
    'SSID HomeNet psk hunter2',
    'passcode 482913 accepted',
    'unlock with passcode: 482913',
    'Authorization: Bearer ' + TOKEN,
    'grant ' + JWT,
    'POST https://api.meanwhile.example/v1/device-link/poll?deviceId=charger-001 failed',
    'signed in as alex@example.com',
    'address 192.168.1.24 gateway 192.168.1.1 dns 8.8.4.4 link fe80::1ff:fe23:4567:890a',
    'device name: Alex Rivera’s iPhone',
    'lockdown says DeviceName=Alex SerialNumber=F2LXK0AAKXK1',
    'Serial Number: F2LXK0AAKXK1',
    'screen text “Chase: your code is 482913”',
    "screen showed 'Message from Mum: call me'",
    'phone called Zoë の iPhone',
    'setupKey ' + TOKEN,
    'attachment {}:1d6b0f1e-4a7c-4a53-9f6e-2b8f6a1c9d3e'.format(USB_SERIAL),
    'ValueError: could not parse \'{"owner": "Alex", "ssid": "HomeNet"}\'',
]
OTHERS = {
    'usbmuxd': [
        '[10:11:12.345][3] Connecting to new device on location 0x10004 as ID 3',
        '[10:11:12.512][3] Connected to v2.0 device 3 on location 0x10004 with serial number ' + UDID,
        '[10:11:14.020][3] preflight_worker_handle_device_add: Device {} is not paired, waiting for user to trust'.format(UDID),
        '[10:11:20.900][3] Removed device 3 on location 0x10004',
        '[10:11:21.000][3] Alex’s iPhone said hello',
    ],
    'bluetooth': [
        'src/device.c:device_bonding_complete() bonding {} status 0x05'.format(MAC),
        'profiles/input/server.c:connect_event_cb() Refusing input device connect: No such file or directory (2)',
        'Endpoint registered: sender=:1.42 path=/MediaEndpoint/A2DPSource/sbc',
        'Alex’s iPhone connected with link key ' + '0f' * 16,
    ],
}


class RedactionTests(unittest.TestCase):
    def assert_clean(self, text):
        for private in PRIVATE:
            self.assertNotIn(private, text)

    def test_nothing_that_names_the_owner_or_opens_anything_survives_a_line(self):
        for line in OURS:
            with self.subTest(line=line):
                self.assert_clean(redact(line, 'airtap-hid'))
        for unit, lines in OTHERS.items():
            for line in lines:
                with self.subTest(line=line):
                    self.assert_clean(redact('2026-11-20T10:11:12Z 6 ' + line, unit))

    def test_what_is_kept_still_explains_the_fault(self):
        self.assertEqual(redact('HID connected to ' + MAC), 'HID connected to <mac:…9B:7E>')
        self.assertEqual(redact('accepted AuthorizeService from /org/bluez/hci0/dev_' + MAC.replace(':', '_')),
                         'accepted AuthorizeService from /org/bluez/hci0/dev_<mac:…9B:7E>')
        self.assertEqual(redact('paired with {} (Alex’s iPhone); trusting'.format(MAC)),
                         'paired with <mac:…9B:7E> (<phone>); trusting')
        # One-tap pairing's lines keep the last two bytes of the address, enough to tell two phones apart.
        self.assertEqual(redact('pairing check: {} is linked; no pairing window is needed'.format(MAC)),
                         'pairing check: <mac:…9B:7E> is linked; no pairing window is needed')
        self.assertEqual(redact('pairing window: {} has paired; waiting up to 20s for it to open the keyboard link'.format(MAC)),
                         'pairing window: <mac:…9B:7E> has paired; waiting up to 20s for it to open the keyboard link')
        self.assertEqual(redact("pairing window: {} paired here but has no key for the keyboard link (Authentication Failed): "
                                'a half bond'.format(MAC)),
                         'pairing window: <mac:…9B:7E> paired here but has no key for the keyboard link (Authentication Failed): '
                         'a half bond')
        # Why input was not sent, and what stopped one that had begun: fixed words that a snapshot must not lose.
        for line in ('WARNING ios-agent.hid: input not sent: keyboard_not_taken (key)',
                     'WARNING ios-agent.hid: input not sent: not_connected (mouse_click) (41 more since it was last written)',
                     'WARNING ios-agent.hid: input failed while it was being sent: send_failed (type); part of it may have reached the phone',
                     'INFO ios-agent.hid: input is being sent again; it was not, for: not_paired',
                     'Bluetooth input is not ready: keys_refused',
                     'Bluetooth input is ready again; it was not, for: pairing_open',
                     'Phone Bluetooth input is not ready: not_connected (paired devices 2)',
                     'Phone Bluetooth input state could not be read (HidError)',
                     'Phone Bluetooth input is ready again; it was not, for: unread_HidError',
                     'Phone input may not have been sent: tap stopped by HidError/keyboard_not_taken after it began',
                     'Phone input may not have been sent: type stopped by TimeoutError after it began',
                     'Server asked for execute: rejected in 0.4 s', 'Server asked for execute: unknown in 8.0 s',
                     'Server asked for execute: stopped_early in 1.2 s', 'Server asked for keepalive: not_sent in 0.0 s'):
            self.assertEqual(redact(line), line)
            self.assertEqual(redact('2026-12-09T10:11:12Z 4 ' + line, 'airtap-hid'), '2026-12-09T10:11:12Z 4 ' + line)
        # A phone that is not on the cable is somebody else's: its name goes with its address.
        for name in ('Mum', 'Alex’s iPhone', "Alex's iPhone 15 Pro"):
            self.assertEqual(redact("refusing the pairing with {} ({}): it is not the phone on this charger's cable; "
                                    'removing it'.format(MAC, name)),
                             "refusing the pairing with <mac:…9B:7E> (<phone>): it is not the phone on this charger's cable; "
                             'removing it')
        self.assertEqual(redact('pointer calibration for phone {} loaded (1179x2556)'.format(USB_SERIAL)),
                         'pointer calibration for phone <serial:…801E> loaded (1179x2556)')
        self.assertEqual(redact('no calibration for phone {} yet'.format(UDID)), 'no calibration for phone <serial:…801E> yet')
        self.assertEqual(redact('address 192.168.1.24 dns 8.8.4.4'), 'address <ip:private> dns <ip:public>')
        self.assertEqual(redact('link fe80::1ff:fe23:4567:890a up'), 'link <ip6:private> up')
        self.assertEqual(redact('fe80::1: unreachable from 192.168.1.24.'), '<ip6:private>: unreachable from <ip:private>.')
        self.assertEqual(redact('could not reach {}: [Errno 113] No route to host'.format(MAC)),
                         'could not reach <mac:…9B:7E>: [Errno 113] No route to host')
        self.assertEqual(redact('device name: Alex Rivera’s iPhone'), 'device name: <masked> <phone>')
        self.assertEqual(redact('Authorization: Bearer ' + TOKEN), 'Authorization: <masked> <secret>')
        self.assertEqual(redact('signed in as alex@example.com'), 'signed in as <email>')
        self.assertEqual(redact('release pi-' + 'ab12cd3' + '4' * 33 + ' active'), 'release pi-ab12cd3… active')
        # Our own fixed wording, timings, exit codes and paths pass through unchanged.
        for line in ('Cloud link ended (ConnectionResetError); last report 17 s ago',
                     'Phone wake stage=key_sent elapsed_ms=412',
                     'Setup step wifi.configure failed (wifi_failed)',
                     # The setup log: a client is a short hash already, and the rest is fixed words.
                     'setup client connected peer=ad4338db',
                     'setup request peer=ad4338db op=phone.bind outcome=started',
                     'setup request peer=ad4338db op=phone.bind outcome=bluetooth_half_paired seconds=63.2',
                     'setup request peer=ad4338db op=phone.bind outcome=bluetooth_keys_refused seconds=180.0',
                     'setup request peer=ad4338db op=unknown outcome=not_authorized:challenge_not_issued_here',
                     'setup request peer=ad4338db op=unknown outcome=not_authorized:cannot_decrypt_command',
                     'setup refused peer=ad4338db on=pairing code=pairing_closed',
                     'setup pairing peer=ad4338db on=pairing_state state=open',
                     'setup pairing peer=ad4338db on=pairing state=half',
                     'phone plugged in; updates wait 120 seconds',
                     'setup busy marker could not be written (PermissionError); updates are not being held back',
                     'pairing window: could not read the pairings', 'pairing window closed', 'PAIRING WINDOW OPEN for 180s',
                     "trust check: the phone accepts the charger's trust record after 3s",
                     'phone: USB device 7, configuration 4 of 5, pairing saved 2026-11-19 21:04',
                     'waiting for usbmuxd to finish the phone\'s trust check (unlock it, tap Trust if asked)',
                     'usbmuxd is unavailable while the phone is on USB; restarting usbmuxd',
                     'reselecting the phone\'s USB video configuration after unanswered backoff',
                     'qvh exited with code 1; retrying',
                     'systemd: airtap-setup.service: Main process exited, code=exited, status=1/FAILURE',
                     'systemd: airtap-setup.service: Scheduled restart job, restart counter is at 5.',
                     '  File "/opt/airtap/current/airtap/charger/ble_setup.py", line 431, in serve',
                     "FileNotFoundError: [Errno 2] No such file or directory: '/etc/airtap/setup.json'",
                     '2026-11-20 10:11:12,345 WARNING airtap.charger.cloud_link: Cloud link ended (TimeoutError); no report yet'):
            self.assertEqual(redact(line), line)

    def test_the_updaters_results_keep_their_fixed_words_and_nothing_else(self):
        stamp, release = '2026-11-20T10:11:12Z 6 ', 'pi-' + 'ab12cd3' + '4' * 33
        def said(value, unit='airtap-update'):
            return redact(stamp + json.dumps(value), unit)
        self.assertEqual(said({'status': 'deferred', 'release': release, 'reason': 'setup-step-running',
                               'deferredSeconds': 12, 'busySeconds': 300}),
                         stamp + 'update status=deferred release=pi-ab12cd3… reason=setup-step-running deferredSeconds=12 busySeconds=300')
        self.assertEqual(said({'status': 'setup-marker-ignored', 'cause': 'ValueError'}),
                         stamp + 'update status=setup-marker-ignored cause=ValueError')
        self.assertEqual(said({'status': 'active', 'release': release, 'previous': None}),
                         stamp + 'update status=active release=pi-ab12cd3… previous=null')
        self.assertEqual(redact(json.dumps({'status': 'current'}), 'airtap-update'), 'update status=current')
        # A value is kept only in the shape its field has. Everything else in the object is masked.
        careless = said({'status': 'failed', 'reason': 'could not join HomeNet', 'ssid': 'HomeNet', 'password': 'hunter2',
                         'release': 'Alex', 'cause': 'Mum said no', 'owner': {'name': 'Rivera'}, 'serial': USB_SERIAL})
        self.assertEqual(careless, stamp + 'update status=failed reason=<text> ssid=<masked> password=<masked> release=<text> '
                                           'cause=<text> owner=<text> serial=<text>')
        self.assert_clean(careless)
        # Only the updater's journal is read this way, and only a whole object that names its status.
        for unit in ('airtap-setup', 'airtap', None):
            self.assertEqual(said({'status': 'current'}, unit), stamp + '{"<text>": "<text>"}')
        self.assertEqual(said({'reason': 'setup-step-running'}), stamp + '{"<text>": "<text>"}')
        self.assertEqual(said({'status': 'current', 'not a key': 1}), stamp + '{"<text>": "<text>", "<text>": 1}')
        self.assertEqual(said(['status']), stamp + '["<text>"]')
        for line in (said({'status': 'deferred', 'release': release, 'reason': 'phone-plugged-in', 'deferredSeconds': 5}), careless):
            self.assertEqual(redact(line, 'airtap-update'), line)

    def test_qvh_json_lines_stay_readable_while_redacting_phone_names_serials_and_unknown_fields(self):
        stamp = '2026-11-26T00:12:21Z 6 2026-11-26 00:12:21,792 INFO ios-agent.mirror: qvh: '
        lines = [
            (json.dumps({'level': 'info', 'msg': 'Gstreamer is running!', 'time': '2026-11-26T00:12:21Z'}),
             stamp + '[info] Gstreamer is running!'),
            (json.dumps({'level': 'info', 'msg': f"Device '{USB_SERIAL}' USB connection ready, waiting for ping..", 'time': '2026-11-26T00:12:22Z'}),
             stamp + "[info] Device '<serial:…801E>' USB connection ready, waiting for ping.."),
            (json.dumps({'level': 'info', 'msg': f'found Mum 27.2.1 for udid {UDID}', 'time': '2026-11-26T00:12:21Z'}),
             stamp + '[info] found <phone> 27.2.1 for udid <serial:…801E>'),
            (json.dumps({'level': 'warning', 'msg': 'failed closing context', 'error': 'libusb: bad status', 'secret': TOKEN}),
             stamp + '[warning] failed closing context error=libusb: bad status'),
            (json.dumps({'error_message': 'failed connecting to usb', 'original_error': 'EOF'}),
             stamp + '[error] failed connecting to usb original_error=EOF'),
        ]
        for raw, expected in lines:
            redacted = redact(stamp + raw, 'airtap-mirror')
            self.assertEqual(redacted, expected)
            self.assert_clean(redacted)
            self.assertEqual(redact(redacted, 'airtap-mirror'), redacted)
        # Other units do not unwrap qvh JSON.
        raw = stamp + json.dumps({'level': 'info', 'msg': 'Gstreamer is running!'})
        self.assertNotIn('Gstreamer is running!', redact(raw, 'airtap-setup'))

    def test_a_line_of_another_program_is_kept_only_when_it_starts_like_one_of_its_own(self):
        stamp = '2026-11-20T10:11:12Z 6 '
        self.assertEqual(redact(stamp + OTHERS['usbmuxd'][1], 'usbmuxd'),
                         stamp + '[10:11:12.512][3] Connected to v2.0 device 3 on location 0x10004 with serial number <serial:…801E>')
        self.assertEqual(redact(stamp + '[10:11:12.600][3] Device 1-14 has a mux+Valeria config; using configuration 5', 'usbmuxd'),
                         stamp + '[10:11:12.600][3] Device 1-14 has a mux+Valeria config; using configuration 5')
        self.assertEqual(redact(stamp + OTHERS['usbmuxd'][4], 'usbmuxd'), stamp + '<withheld>')
        self.assertEqual(redact(stamp + OTHERS['bluetooth'][0], 'bluetooth'),
                         stamp + 'src/device.c:device_bonding_complete() bonding <mac:…9B:7E> status 0x05')
        self.assertEqual(redact(stamp + OTHERS['bluetooth'][3], 'bluetooth'), stamp + '<withheld>')
        self.assertEqual(redact(stamp + 'systemd: Started usbmuxd.service - Socket daemon for the usbmux protocol.', 'usbmuxd'),
                         stamp + 'systemd: Started usbmuxd.service - Socket daemon for the usbmux protocol.')

    def test_redacting_twice_changes_nothing(self):
        for line in [*OURS, *('2026-11-20T10:11:12Z 6 ' + line for lines in OTHERS.values() for line in lines)]:
            for unit in (None, 'usbmuxd', 'bluetooth'):
                once = redact(line, unit)
                with self.subTest(line=line, unit=unit):
                    self.assertEqual(redact(once, unit), once)

    def test_a_line_is_capped_and_control_characters_and_other_scripts_go(self):
        long = redact('qvh: ' + 'frame dropped; ' * 400)
        self.assertEqual(len(long), diagnostics.MAX_LINE)
        self.assertTrue(long.endswith('…'))
        self.assertEqual(redact('a\x1b[31mb\x00c'), 'a [31mb c')
        self.assertEqual(redact('phone called 张伟的iPhone'), 'phone called <text>')
        self.assertEqual(redact('phone called Zoë の iPhone (x)'), 'phone called <text> <text> iPhone (x)')
        self.assertEqual(redact(None), '<withheld>')
        # A secret cut by the work limit never leaves its first half behind.
        self.assertNotIn(TOKEN[:12], redact('x ' * 990 + TOKEN + TOKEN))

    def test_times_versions_and_counts_are_not_mistaken_for_addresses(self):
        for line in ('started at 10:11:12 and ran 00:00:07', 'libusb 1.0.27 found', 'frame 1179x2556 at 60 fps, 123456 bytes'):
            self.assertEqual(redact(line), line)


def journal_entry(message, at=1763633472000000, priority='4', identifier='python3'):
    return json.dumps({'MESSAGE': message, '__REALTIME_TIMESTAMP': str(at), 'PRIORITY': priority, 'SYSLOG_IDENTIFIER': identifier})


class RootSideTests(unittest.TestCase):
    def test_the_journal_is_read_with_fixed_bounds_and_redacted_before_it_is_returned(self):
        calls = []

        def run(argv, **options):
            calls.append((argv, options))
            unit = argv[1].split('=')[1]
            output = '\n'.join([journal_entry('HID connected to ' + MAC),
                                journal_entry('Traceback (most recent call last):\n  File "/opt/x.py", line 1, in f\nValueError: ' + UDID, priority='3'),
                                journal_entry([1, 2, 3]), 'not json',
                                journal_entry('Started ' + unit, identifier='systemd', priority='6')])
            return subprocess.CompletedProcess(argv, 0 if unit != 'bluetooth.service' else 1, output.encode(), b'')

        result = diagnostics.read_journal(45, run=run)
        self.assertEqual(set(result), set(diagnostics.UNITS))
        self.assertIsNone(result['bluetooth'])
        self.assertEqual(result['airtap-hid'], [
            '2025-11-20T10:11:12Z 4 HID connected to <mac:…9B:7E>',
            '2025-11-20T10:11:12Z 3 Traceback (most recent call last):',
            '2025-11-20T10:11:12Z 3   File "/opt/x.py", line 1, in f',
            '2025-11-20T10:11:12Z 3 ValueError: <serial:…801E>',
            '2025-11-20T10:11:12Z 4 <withheld>',
            '2025-11-20T10:11:12Z 6 systemd: Started airtap-hid.service'])
        argv, options = calls[0]
        self.assertEqual(argv, ['/usr/bin/journalctl', '--unit=airtap-setup.service', '--since=-45min', '--lines=150',
                                '--output=json', '--output-fields=MESSAGE,PRIORITY,SYSLOG_IDENTIFIER,__REALTIME_TIMESTAMP',
                                '--no-pager', '--quiet'])
        self.assertLessEqual(options['timeout'], 6)
        self.assertEqual([call[0][1] for call in calls], ['--unit={}.service'.format(unit) for unit in diagnostics.UNITS])

    def test_the_window_is_a_whole_number_of_minutes_within_six_hours(self):
        self.assertEqual(diagnostics.minutes_value(360), 360)
        for bad in (0, 361, 1440, 1.5, '30', True, None):
            with self.assertRaises(ValueError):
                diagnostics.read_journal(bad, run=lambda *a, **k: self.fail('journalctl ran'))

    def test_a_slow_or_missing_journalctl_leaves_units_unread_and_never_raises(self):
        now = [0.0]

        def slow(argv, **options):
            now[0] += 12
            raise subprocess.TimeoutExpired(argv, options['timeout'])
        result = diagnostics.read_journal(30, run=slow, clock=lambda: now[0])
        self.assertEqual(result, {unit: None for unit in diagnostics.UNITS})
        self.assertEqual(now[0], 24)  # the two that fit in the time for all of them

        def missing(argv, **options):
            raise FileNotFoundError(argv[0])
        self.assertEqual(diagnostics.read_journal(30, run=missing), {unit: None for unit in diagnostics.UNITS})

    def test_paired_phones_are_counted_and_never_named(self):
        with tempfile.TemporaryDirectory() as folder:
            adapter = Path(folder) / 'B8:27:EB:00:11:22'
            for name, info in ((MAC, '[General]\nName=Alex’s iPhone\n[LinkKey]\nKey=00\n'),
                               ('11:22:33:44:55:66', '[General]\nName=Old phone\n'), ('cache', '')):
                (adapter / name).mkdir(parents=True)
                (adapter / name / 'info').write_text(info)
            (adapter / 'settings').write_text('')
            self.assertEqual(diagnostics.paired_devices(folder), 1)
            # A phone bonded to the charger's keyboard: BlueZ files the charger's key under the peripheral role.
            # A charger with its phone connected once reported 0 in every snapshot.
            for name, section in (('22:33:44:55:66:77', 'PeripheralLongTermKey'), ('33:44:55:66:77:88', 'SlaveLongTermKey'),
                                  ('44:55:66:77:88:99', 'LongTermKey')):
                (adapter / name).mkdir()
                (adapter / name / 'info').write_text(f'[General]\nName=A phone\n[{section}]\nKey=00\n')
            self.assertEqual(diagnostics.paired_devices(folder), 4)
        self.assertIsNone(diagnostics.paired_devices('/nonexistent/bluetooth'))

    def test_the_updaters_releases_are_read_as_release_names_only(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            path.write_text(json.dumps({'current': 'pi-' + 'a' * 40, 'previous': '../../etc/passwd', 'pending': {'x': 1},
                                        'highestSequence': 3, 'highestRelease': None}))
            self.assertEqual(diagnostics.update_releases(path), {'current': 'pi-' + 'a' * 40, 'previous': None})
            path.write_text(json.dumps({'current': 'pi-' + 'a' * 40 + '-e', 'previous': 'pi-' + 'b' * 40}))
            self.assertEqual(diagnostics.update_releases(path), {'current': None, 'previous': 'pi-' + 'b' * 40})
            path.write_text('[]')
            self.assertIsNone(diagnostics.update_releases(path))

    def test_a_root_answer_is_checked_and_redacted_again_by_the_link(self):
        answer = {'journal': {'airtap-hid': ['HID connected to ' + MAC], 'usbmuxd': None},
                  'pairedDevices': 2, 'update': {'current': 'pi-' + 'a' * 40, 'previous': None}}
        self.assertEqual(diagnostics.checked_root(answer)['journal'], {'airtap-hid': ['HID connected to <mac:…9B:7E>'], 'usbmuxd': None})
        for bad in ({**answer, 'extra': 1}, {**answer, 'journal': {'sshd': []}}, {**answer, 'journal': {'usbmuxd': [1]}},
                    {**answer, 'pairedDevices': '2'}, {**answer, 'update': {'current': 'x', 'previous': None}}, None):
            with self.assertRaises(ValueError):
                diagnostics.checked_root(bad)


def status(**changes):
    return {'v': 1, 'bootId': 'b', 'instanceId': 'i', 'sequence': 4, 'ageMs': 2300, 'attachmentId': 'f' * 64, 'setupComplete': True,
            'usb': 'connected', 'bluetooth': 'disconnected', 'screen': 'paused', 'connectionReady': False, 'controlsReady': False,
            'controlsState': 'pending', 'reason': 'bluetooth_disconnected', **changes}


class SnapshotTests(unittest.TestCase):
    def collect(self, **options):
        defaults = dict(release='c' * 40, attached=True, phone_status=status(), seconds_since_report=3.2,
                        mirror=lambda: {'state': 'connecting', 'detail': 'preparing USB capture for ' + USB_SERIAL, 'since': 990.0, 'pid': 71},
                        services=lambda: {unit: 'active' for unit in diagnostics.UNITS}, uptime=lambda: 4211,
                        wireless=lambda: {'connected': True, 'signalDbm': -58}, clock=lambda: 1000.0,
                        root=lambda minutes: {'journal': {unit: ['2026-11-20T10:11:12Z 4 HID connected to ' + MAC] for unit in diagnostics.OUR_UNITS},
                                              'pairedDevices': 1, 'update': {'current': 'pi-' + 'c' * 40, 'previous': None}})
        return diagnostics.collect(30, **{**defaults, **options})

    def test_a_snapshot_holds_the_facts_and_the_redacted_journal_and_no_identifier(self):
        snapshot = self.collect()
        self.assertEqual(snapshot['facts'], {
            'release': 'c' * 40, 'uptimeSeconds': 4211, 'services': {unit: 'active' for unit in diagnostics.UNITS},
            'phone': {'onUsb': True, 'trust': 'accepted', 'status': {
                'usb': 'connected', 'bluetooth': 'disconnected', 'screen': 'paused', 'controlsState': 'pending',
                'reason': 'bluetooth_disconnected', 'setupComplete': True, 'connectionReady': False, 'controlsReady': False, 'ageSeconds': 2}},
            'bluetooth': {'pairedDevices': 1}, 'wifi': {'connected': True, 'signalDbm': -58}, 'cloud': {'secondsSinceReport': 3},
            'mirror': {'state': 'connecting', 'detail': 'preparing USB capture for <serial:…801E>', 'secondsInState': 10},
            'update': {'current': 'pi-' + 'c' * 40, 'previous': None}})
        self.assertEqual(snapshot['journal']['source'], 'root')
        self.assertEqual(snapshot['journal']['units']['airtap-hid'], ['2026-11-20T10:11:12Z 4 HID connected to <mac:…9B:7E>'])
        self.assertIsNone(snapshot['journal']['units']['usbmuxd'])
        text = json.dumps(snapshot, ensure_ascii=False)
        for private in (MAC, USB_SERIAL, 'f' * 64, 'attachmentId', 'bootId'):
            self.assertNotIn(private, text)
        self.assertEqual((snapshot['v'], snapshot['collectedAt'], snapshot['windowMinutes']), (1, '1970-01-01T00:16:40Z', 30))

    BOOTS = [{'startedAt': '2026-11-29T07:35:00Z', 'lastSeenAt': '2026-11-29T08:10:00Z', 'ended': 'running', 'throttled': '0x0',
              'resetReason': '0x1000', 'pmicReset': '0x0', 'supplyMaxMa': 3000, 'usbOverCurrent': False},
             {'startedAt': '2026-11-29T06:52:40Z', 'lastSeenAt': '2026-11-29T07:34:40Z', 'ended': 'cut', 'throttled': '0x50005',
              'resetReason': '0x1000', 'pmicReset': '0x0', 'supplyMaxMa': 3000, 'usbOverCurrent': None}]

    def test_for_a_server_that_takes_boot_history_the_snapshot_carries_the_boots_and_the_kept_files(self):
        snapshot = self.collect(boots=lambda: self.BOOTS, kept=lambda: {
            'charger.log': ['2026-11-29 07:34:41,002 WARNING root: Cloud link ended (TimeoutError); HID ' + MAC],
            'phone-connection.log': None, 'hid.log': [], 'crash.log': ['Fatal Python error: Segmentation fault'], 'sshd.log': ['x']})
        self.assertEqual(snapshot['facts']['boots'], self.BOOTS)
        self.assertEqual(snapshot['keptLogs'], {
            'charger.log': ['2026-11-29 07:34:41,002 WARNING root: Cloud link ended (TimeoutError); HID <mac:…9B:7E>'],
            'phone-connection.log': None, 'hid.log': [], 'crash.log': ['Fatal Python error: Segmentation fault']})
        # A server that has not said it takes them gets the snapshot it has always had.
        older = self.collect()
        self.assertNotIn('keptLogs', older)
        self.assertNotIn('boots', older['facts'])

    def test_an_unreadable_boot_record_or_kept_file_costs_only_that_part(self):
        def broken():
            raise OSError('boom')
        snapshot = self.collect(boots=broken, kept=broken)
        self.assertIsNone(snapshot['facts']['boots'])
        self.assertEqual(snapshot['keptLogs'], {name: None for name in diagnostics.KEPT_FILES})

    def test_each_kept_file_keeps_its_own_newest_lines_within_the_size_limit(self):
        full = ['2026-11-20T10:11:{:02d}Z 6 '.format(index % 60) + 'x ' * 150 for index in range(150)]
        long = ['2026-11-29 07:34:{:02d},000 WARNING root: '.format(index % 60) + 'y ' * 140 for index in range(500)]
        snapshot = self.collect(root=lambda minutes: {'journal': {unit: list(full) for unit in diagnostics.UNITS},
                                                       'pairedDevices': 0, 'update': None},
                                boots=lambda: self.BOOTS, kept=lambda: {name: list(long) for name in diagnostics.KEPT_FILES})
        size = len(json.dumps(snapshot, ensure_ascii=False, separators=(',', ':')).encode())
        self.assertLessEqual(size, diagnostics.MAX_BYTES)
        for name in diagnostics.KEPT_FILES:
            lines = snapshot['keptLogs'][name]
            self.assertTrue(0 < len(lines) <= diagnostics.KEPT_LINES)
            self.assertEqual(lines[-1], long[-1][:diagnostics.MAX_LINE - 1] + '…')

    def test_kept_files_are_read_from_their_ends_and_from_the_older_file_when_the_newer_is_short(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'charger.log.1').write_text(''.join('2026-11-29 07:{:02d}:00,000 WARNING root: old {}\n'.format(i % 60, i) for i in range(80)))
            (root / 'charger.log').write_text(''.join('2026-11-29 08:{:02d}:00,000 WARNING root: new {} {}\n'.format(i, i, MAC) for i in range(30)))
            (root / 'crash.log').write_text('Fatal Python error: Segmentation fault\n')
            kept = diagnostics.kept_files(root)
        self.assertEqual(set(kept), set(diagnostics.KEPT_FILES))
        self.assertEqual(len(kept['charger.log']), diagnostics.KEPT_LINES)
        self.assertTrue(kept['charger.log'][0].endswith('old 10'))
        self.assertEqual(kept['charger.log'][-1], '2026-11-29 08:29:00,000 WARNING root: new 29 <mac:…9B:7E>')
        self.assertEqual(kept['crash.log'], ['Fatal Python error: Segmentation fault'])
        self.assertIsNone(kept['hid.log'])

    def test_trust_is_said_from_the_status_the_link_already_holds(self):
        self.assertEqual(self.collect(phone_status=status(usb='untrusted', attachmentId=None, reason='phone_untrusted'))['facts']['phone']['trust'], 'not_accepted')
        self.assertEqual(self.collect(phone_status=None, attached=False)['facts']['phone'], {'onUsb': False, 'trust': 'unknown', 'status': None})

    def test_without_the_root_helper_the_links_own_two_logs_stand_in_and_the_rest_is_marked_unread(self):
        def refuses(minutes):
            raise RuntimeError('The preparation permit was not accepted for ' + MAC)
        snapshot = self.collect(root=refuses, kept_logs=lambda: {
            'airtap': ['2026-11-20 10:11:12,345 WARNING root: Cloud link ended (TimeoutError); no report yet'],
            'airtap-mirror': ['2026-11-20 10:11:13,001 INFO mirror: phone called ' + UDID], 'sshd': ['x'], 'usbmuxd': None})
        self.assertEqual(snapshot['journal']['source'], 'kept-logs')
        self.assertEqual(snapshot['journal']['reason'], 'RuntimeError')
        self.assertEqual(snapshot['journal']['units']['airtap-mirror'], ['2026-11-20 10:11:13,001 INFO mirror: phone called <serial:…801E>'])
        self.assertIsNone(snapshot['journal']['units']['airtap-setup'])
        self.assertNotIn('sshd', snapshot['journal']['units'])
        self.assertEqual((snapshot['facts']['bluetooth'], snapshot['facts']['update']), ({'pairedDevices': None}, None))
        self.assertEqual(self.collect(root=None)['journal'], {'source': 'unavailable', 'reason': 'no_root_helper',
                                                               'units': {unit: None for unit in diagnostics.UNITS}})

    def test_one_unreadable_fact_never_loses_the_snapshot(self):
        def broken():
            raise OSError('boom')
        facts = self.collect(services=broken, uptime=broken, wireless=broken, mirror=broken)['facts']
        self.assertEqual((facts['uptimeSeconds'], facts['mirror'], facts['wifi']), (None, None, {'connected': None, 'signalDbm': None}))
        self.assertEqual(set(facts['services'].values()), {'unknown'})

    def test_the_whole_snapshot_stays_within_its_size_limit_by_dropping_the_oldest_lines(self):
        full = ['2026-11-20T10:11:{:02d}Z 6 '.format(index % 60) + 'x ' * 150 for index in range(150)]
        snapshot = self.collect(root=lambda minutes: {'journal': {unit: list(full) for unit in diagnostics.OUR_UNITS},
                                                       'pairedDevices': 0, 'update': None})
        size = lambda value: len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode())
        self.assertLessEqual(size(snapshot), diagnostics.MAX_BYTES)
        self.assertTrue(all(len(line) <= diagnostics.MAX_LINE for lines in snapshot['journal']['units'].values() if lines for line in lines))
        newest = snapshot['journal']['units']['airtap-hid'][-1]
        smaller = diagnostics.fit(snapshot, 60_000)
        self.assertLessEqual(size(smaller), 60_000)
        self.assertGreater(smaller['redaction']['droppedForSize'], 0)
        self.assertEqual(smaller['journal']['units']['airtap-hid'][-1], newest)
        with self.assertRaises(ValueError):
            diagnostics.fit(snapshot, 100)
        self.assertEqual(self.collect()['redaction'], {'v': 1, 'withheldLines': 0, 'droppedForSize': 0})

    def test_wifi_is_read_from_the_kernel_counters_without_a_network_name(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'wlan0').mkdir()
            (root / 'wlan0' / 'operstate').write_text('up\n')
            (root / 'wireless').write_text('Inter-| sta-|   Quality        |   Discarded packets               | Missed | WE\n'
                                           ' face | tus | link level noise |  nwid  crypt   frag  retry   misc | beacon | 22\n'
                                           ' wlan0: 0000   54.  -56.  -256        0      0      0      0     20        0\n')
            self.assertEqual(diagnostics.wifi(sys_root=root, wireless=root / 'wireless'), {'connected': True, 'signalDbm': -56})
            (root / 'wlan0' / 'operstate').write_text('down\n')
            self.assertEqual(diagnostics.wifi(sys_root=root, wireless=root / 'wireless'), {'connected': False, 'signalDbm': None})
            self.assertEqual(diagnostics.wifi('wlan9', sys_root=root), {'connected': None, 'signalDbm': None})

    def test_service_states_are_one_fixed_word_each(self):
        def run(argv, **options):
            return subprocess.CompletedProcess(argv, 3, b'active\nfailed\nactive\nactive\ninactive\nactive\nsomething-new\n', b'')
        states = diagnostics.service_states(run=run)
        self.assertEqual((states['airtap-hid'], states['airtap-update'], states['bluetooth']), ('failed', 'inactive', 'unknown'))
        self.assertEqual(set(diagnostics.service_states(run=lambda *a, **k: subprocess.CompletedProcess(a, 1, b'active\n', b'')).values()), {'unknown'})

    def test_a_kept_log_is_read_from_its_end_and_redacted(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'charger.log'
            path.write_text('cut line\n' + ''.join('2026-11-20 10:11:12,000 WARNING root: line {} for {}\n'.format(index, MAC) for index in range(400)))
            lines = diagnostics.kept_log(path)
            self.assertEqual(len(lines), 150)
            self.assertEqual(lines[-1], '2026-11-20 10:11:12,000 WARNING root: line 399 for <mac:…9B:7E>')
            self.assertIsNone(diagnostics.kept_log(Path(folder) / 'absent.log'))


if __name__ == '__main__':
    unittest.main()
