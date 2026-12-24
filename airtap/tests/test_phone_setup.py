from contextlib import nullcontext
import subprocess
import json
import contextvars
from pathlib import Path
import signal
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from airtap.charger.phone_setup import (PhoneSetup, PhoneSetupError, calibrate_bounded,
                                                   settings, update_settings)
from airtap.hardware.ios_agent.hid_daemon import Daemon
from airtap.hardware.ios_agent.identity import HardwareUnavailable, phone_id
from airtap.charger.adapters import Frame


UDID = '00008140-0011223344556677'
SERIAL = UDID.replace('-', '').upper()
OTHER_UDID = '00008140-1111222233334444'
ADDRESS = 'AA:BB:CC:DD:EE:FF'


class PhoneSetupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.config = self.root / 'config'
        self.config.mkdir()
        self.usb = self.root / 'usb'
        self.usb.mkdir()
        self.boot = self.root / 'boot-id'
        self.boot.write_text('10000000-0000-4000-8000-000000000001')
        self.phone = self.add_phone('1-1', UDID)
        (self.config / 'hardware.env').write_text('MIRROR_BACKEND=usb\nIOS_AGENT_PHONE_ADDRESS=\n'
            'AIRTAP_PHONE_SERIAL=\nAIRTAP_STOP_FILE=' + str(self.root / 'STOP') + '\n')
        (self.config / 'device.env').write_text('AIRTAP_INPUT_ENABLED=false\nAIRTAP_DEVICE_TOKEN=private-local-token\n')
        (self.config / 'hardware-prepared.json').write_text('{"schemaVersion":1}\n')
        self.calls = []
        # What the running keyboard and capture programs read from hardware.env when they last started.
        self.running = settings(self.config / 'hardware.env')
        self.connected = False
        self.standby = False
        self.keys_refused = False
        self.udid = UDID  # what `idevice_id -l` lists
        self.window = None  # given the number of windows opened so far, whether the charger's window is open
        self.peer = ADDRESS
        self.paused = False
        self.frame_ready = True
        self.info = ADDRESS
        self.after_info = None
        self.after_calibration = None
        self.fail_restart = False
        self.permission = True
        self.remaining = 40.0
        self.now = 0.0
        self.connect_while_waiting = True
        self.on_sleep = None
        self.retired = self.root / 'retired'; self.retired.mkdir(mode=0o700)
        self.setup = PhoneSetup(self.config, self.usb, self.boot, runner=self.run_command,
            hid=self.hid, capture=self.capture, calibrator=self.calibrate,
            monotonic=lambda: self.now, sleep=self.sleep, require_root=False,
            pid_reader=lambda timeout: 100, runtime_health=lambda *args: True,
            connection_health=lambda *args: True, cancel_directory=self.retired,
            capture_phone=lambda: phone_id(self.running['AIRTAP_PHONE_SERIAL']),
            lockdown=self.root / 'lockdown')
        # The person has tapped Trust: usbmuxd saved a record for each phone these tests put on the cable.
        self.setup.lockdown.mkdir()
        for name in (UDID, OTHER_UDID):
            (self.setup.lockdown / (name + '.plist')).write_text('record')

    def sleep(self, seconds):
        self.now += seconds
        if self.connect_while_waiting:
            self.connected = True
        if self.on_sleep:
            self.on_sleep()

    def add_phone(self, name, serial):
        device = self.usb / name
        device.mkdir()
        for key, value in {'idVendor': '05ac', 'idProduct': '12a8', 'serial': serial, 'busnum': '1', 'devnum': '2'}.items():
            (device / key).write_text(value)
        return device

    def run_command(self, argv, timeout):
        self.calls.append(tuple(argv))
        self.assertGreater(timeout, 0)
        if argv == ['idevice_id', '-l']:
            return self.udid
        if argv == ['ideviceinfo', '-u', UDID, '-k', 'BluetoothAddress']:
            if self.after_info:
                self.after_info()
            if isinstance(self.info, Exception):
                raise self.info
            return self.info
        if argv == ['systemctl', 'restart', 'airtap.service'] and self.fail_restart:
            raise RuntimeError('private command output must not escape')
        if argv[:2] == ['systemctl', 'restart'] and 'airtap-hid.service' in argv:
            self.running = settings(self.config / 'hardware.env')
        return ''

    def swap_phone(self):
        """Another iPhone on the same port: unplugged and a different one plugged in."""
        (self.phone / 'serial').write_text(OTHER_UDID)
        (self.phone / 'devnum').write_text('3')
        self.udid = OTHER_UDID

    def hid(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        if cmd == 'status':
            return {'ok': True, 'connected': self.connected, 'peer': self.peer, 'keys_refused': self.keys_refused,
                    **({} if self.window is None else {'pairing_open': self.window(len([c for c in self.calls if c[0] == 'pair']))}),
                    'expected_peer': self.running['IOS_AGENT_PHONE_ADDRESS'], 'paused': self.paused,
                    'standby': self.standby}
        return {'ok': True}

    def capture(self, guard, address):
        self.calls.append(('capture',))
        self.assertIn(SERIAL, guard.attachment_id())
        self.assertEqual(address, ADDRESS)
        if not self.frame_ready:
            raise PhoneSetupError('screen_not_ready', 'unlock_phone_keep_screen_still')
        return Frame(1206, 2622, source_timestamp=time.time())

    def calibrate(self, ensure_authorized, remaining_seconds):
        ensure_authorized()
        self.assertGreater(remaining_seconds(), 0)
        self.assertEqual(settings(self.config / 'device.env')['AIRTAP_INPUT_ENABLED'], 'false')
        self.calls.append(('calibrate',))
        if self.after_calibration:
            self.after_calibration()

    def ensure_authorized(self):
        if not self.permission:
            raise RuntimeError('grant is no longer valid')

    def arguments(self):
        return {'ensure_authorized': self.ensure_authorized, 'remaining_seconds': lambda: self.remaining}

    def bind(self):
        return self.setup.bind(**self.arguments())

    def complete(self):
        return self.setup.complete(**self.arguments())

    def assert_disabled(self):
        self.assertEqual(settings(self.config / 'device.env')['AIRTAP_INPUT_ENABLED'], 'false')
        self.assertNotIn(('systemctl', 'restart', 'airtap.service'), self.calls)

    def assert_public(self, result):
        raw = json.dumps(result)
        for identifier in (UDID, SERIAL, ADDRESS, 'private-local-token'):
            self.assertNotIn(identifier, raw)

    def test_bind_uses_exact_usb_udid_and_phone_reported_bluetooth_address_without_radio_restart(self):
        result = self.bind()
        self.assertEqual(result['stage'], 'ready_to_calibrate')
        self.assertIn(('pair', {'seconds': 40, 'timeout': 10}), self.calls)
        self.assertIn(('cancel_pair', {}), self.calls)
        self.assertEqual(result['bluetoothName'], 'AirTap')
        self.assert_public(result)
        self.assertEqual(settings(self.config / 'hardware.env')['AIRTAP_PHONE_SERIAL'], SERIAL)
        self.assertEqual(settings(self.config / 'hardware.env')['IOS_AGENT_PHONE_ADDRESS'], ADDRESS)
        self.assert_disabled()
        self.assertIn(('idevice_id', '-l'), self.calls)
        self.assertIn(('ideviceinfo', '-u', UDID, '-k', 'BluetoothAddress'), self.calls)
        self.assertIn(('/usr/bin/python3', '-B', '-E', '/usr/local/lib/airtap/bootstrap.py', 'start-hardware'), self.calls)
        self.assertFalse(any('bluetooth.service' in item for item in self.calls))
        self.assertEqual((self.config / 'phone-setup.json').stat().st_mode & 0o777, 0o600)

    def test_bind_reloads_already_running_hardware_before_checking_the_phone_screen(self):
        units = ('airtap-hid.service', 'airtap-mirror.service')
        running = {unit: {'AIRTAP_PHONE_SERIAL': '', 'IOS_AGENT_PHONE_ADDRESS': ''} for unit in units}
        original_runner, original_capture = self.setup.runner, self.setup.capture

        def runner(argv, timeout):
            result = original_runner(argv, timeout)
            # Like systemctl enable --now, starting an active service does not
            # replace the environment it inherited before the phone was bound.
            if argv == ['systemctl', 'restart', *units]:
                self.assertGreater(timeout, 0)
                self.assertLessEqual(timeout, self.remaining)
                self.assertEqual(settings(self.config / 'device.env')['AIRTAP_INPUT_ENABLED'], 'false')
                for unit in units:
                    running[unit] = settings(self.config / 'hardware.env')
            return result

        def capture(guard, address):
            if running['airtap-mirror.service']['AIRTAP_PHONE_SERIAL'] != SERIAL:
                raise PhoneSetupError('screen_not_ready', 'unlock_phone_keep_screen_still')
            return original_capture(guard, address)

        self.setup.runner, self.setup.capture = runner, capture
        self.bind()
        result = self.setup.status(**self.arguments())
        self.assertEqual(result['stage'], 'ready_to_calibrate')
        for unit in units:
            self.assertEqual(running[unit]['AIRTAP_PHONE_SERIAL'], SERIAL)
            self.assertEqual(running[unit]['IOS_AGENT_PHONE_ADDRESS'], ADDRESS)
        self.assert_disabled()
        self.assertFalse(any('bluetooth.service' in call or 'airtap-setup.service' in call for call in self.calls))
        self.assertLess(self.calls.index(('systemctl', 'restart', *units)),
                        self.calls.index(('pair', {'seconds': 40, 'timeout': 10})))

    def test_phone_replugged_during_hardware_reload_cannot_report_binding_ready(self):
        self.connected = True
        original = self.setup.runner

        def runner(argv, timeout):
            result = original(argv, timeout)
            if argv == ['systemctl', 'restart', 'airtap-hid.service', 'airtap-mirror.service']:
                self.swap_phone()
            return result

        self.setup.runner = runner
        with self.assertRaises(PhoneSetupError) as error:
            self.bind()
        self.assertEqual(error.exception.code, 'phone_changed')
        self.assert_disabled()

    def test_the_chargers_own_usb_re_enumeration_is_not_a_changed_phone(self):
        # Seen on one charger: phone.bind answered phone_changed 63 s into its pairing window for a
        # phone nobody had touched. Restarting the capture makes the phone re-enumerate: the same serial on the
        # same bus comes back with a new device number, after about a second off USB.
        original = self.setup.runner

        def runner(argv, timeout):
            result = original(argv, timeout)
            if argv == ['systemctl', 'restart', 'airtap-hid.service', 'airtap-mirror.service']:
                (self.phone / 'devnum').write_text('3')
            return result

        self.setup.runner = runner
        self.after_info = lambda: (self.phone / 'devnum').write_text('7')  # and once during the address query
        self.connect_while_waiting = False
        away = self.root / 'unplugged'

        def video_starts():  # in the window: gone at 2 s, back at 3 s as a new USB device
            if 2 <= self.now < 3 and self.phone.exists():
                self.phone.rename(away)
            elif self.now >= 3 and away.exists():
                away.rename(self.phone)
                (self.phone / 'devnum').write_text('4')
            if self.now >= 6:
                self.connected = True

        self.on_sleep = video_starts
        self.assertEqual(self.bind()['stage'], 'ready_to_calibrate')
        self.assertFalse(away.exists(), 'the phone did leave and come back')
        self.assertEqual((self.phone / 'devnum').read_text(), '4')

    def test_a_phone_gone_for_longer_than_a_re_enumeration_ends_the_window(self):
        self.connect_while_waiting = False
        away = self.root / 'unplugged'

        def unplugged():
            if self.now >= 2 and self.phone.exists():
                self.phone.rename(away)

        self.on_sleep = unplugged
        with self.assertRaises(PhoneSetupError) as error:
            self.bind()
        self.assertEqual(error.exception.code, 'phone_changed')
        self.assertLess(self.now, 2 + 3 + 0.5, 'three seconds of grace, no more')
        self.assertEqual(self.calls[-1], ('cancel_pair', {}))

    def test_another_phone_swapped_in_during_the_window_ends_it_at_once(self):
        self.connect_while_waiting = False
        self.on_sleep = lambda: self.swap_phone() if self.now >= 2 and self.udid == UDID else None
        with self.assertRaises(PhoneSetupError) as error:
            self.bind()
        self.assertEqual(error.exception.code, 'phone_changed')
        self.assertLess(self.now, 2.5)
        self.assertEqual(self.calls[-1], ('cancel_pair', {}))
        self.assert_disabled()

    def test_failed_hardware_reload_keeps_input_disabled_and_does_not_open_pairing(self):
        original = self.setup.runner

        def runner(argv, timeout):
            if argv == ['systemctl', 'restart', 'airtap-hid.service', 'airtap-mirror.service']:
                raise RuntimeError('private service error')
            return original(argv, timeout)

        self.setup.runner = runner
        with self.assertRaises(PhoneSetupError) as error:
            self.bind()
        self.assertEqual(error.exception.code, 'setup_unavailable')
        self.assertNotIn('private', str(error.exception))
        self.assertFalse(any(call[0] == 'pair' for call in self.calls))
        self.assert_disabled()

    def test_multiple_usb_phones_or_different_idevice_udid_never_write_binding(self):
        other = self.add_phone('1-2', '00008140-1111222233334444')
        with self.assertRaises(PhoneSetupError) as error:
            self.bind()
        self.assertEqual(error.exception.code, 'exactly_one_usb_phone_required')
        for path in other.iterdir():
            path.unlink()
        other.rmdir()
        original_runner = self.setup.runner
        self.setup.runner = lambda argv, timeout: '00008140-1111222233334444' if argv == ['idevice_id', '-l'] else original_runner(argv, timeout)
        with self.assertRaises(PhoneSetupError) as error:
            self.bind()
        self.assertEqual(error.exception.code, 'usb_trust_required')
        self.assertEqual(settings(self.config / 'hardware.env')['AIRTAP_PHONE_SERIAL'], '')
        self.assertFalse((self.config / 'phone-setup.json').exists())
        self.assert_disabled()

    def test_phone_replugged_during_address_query_is_rejected_before_any_binding_write(self):
        self.after_info = self.swap_phone  # a different iPhone is on the cable when the address comes back
        with self.assertRaises(PhoneSetupError) as error:
            self.bind()
        self.assertEqual(error.exception.code, 'phone_changed')
        self.assertFalse((self.config / 'phone-setup.json').exists())
        self.assertEqual(settings(self.config / 'hardware.env')['IOS_AGENT_PHONE_ADDRESS'], '')
        self.assert_disabled()

    def test_unavailable_or_invalid_bluetooth_address_has_safe_trust_or_unsupported_instruction(self):
        for value in ('', 'not-a-mac', '00:00:00:00:00:00', PhoneSetupError('setup_command_failed', 'private-error')):
            self.info = value
            with self.assertRaises(PhoneSetupError) as error:
                self.bind()
            self.assertEqual(error.exception.code, 'bluetooth_identity_unavailable')
            self.assertEqual(error.exception.instruction, 'unlock_accept_usb_trust_or_phone_unsupported')
            self.assertNotIn('private-error', str(error.exception))
            self.assertFalse((self.config / 'phone-setup.json').exists())
            self.assert_disabled()

    def test_a_paused_capture_is_reported_without_being_turned_on(self):
        self.bind(); self.complete(); self.calls.clear()
        self.setup.capture_paused = lambda: True
        self.setup.capture = lambda *args: self.fail('a status check never turns the capture on')
        snapshot = self.setup.snapshot()
        self.assertEqual((snapshot['screen'], snapshot['reason'], snapshot['connectionReady']),
                         ('paused', 'screen_unavailable', False))

    def test_two_phones_are_kept_and_each_is_recognised_when_attached(self):
        self.bind(); self.complete(); self.calls.clear()
        other_udid, other_address = '00008140-1111222233334444', '11:22:33:44:55:66'
        other = other_udid.replace('-', '')
        (self.phone / 'serial').write_text(other_udid)
        self.assertEqual(self.setup.snapshot()['reason'], 'setup_required')
        original_runner, original_hid = self.setup.runner, self.setup.hid
        self.setup.runner = lambda argv, timeout: (other_udid if argv == ['idevice_id', '-l'] else other_address
            if argv == ['ideviceinfo', '-u', other_udid, '-k', 'BluetoothAddress'] else original_runner(argv, timeout))
        self.setup.hid = lambda cmd, **kwargs: ({'ok': True, 'connected': True, 'peer': other_address,
            'expected_peer': other_address, 'paused': False} if cmd == 'status' else original_hid(cmd, **kwargs))
        self.assertEqual(self.bind()['stage'], 'ready_to_calibrate')
        self.assertEqual(settings(self.config / 'hardware.env')['AIRTAP_PHONE_SERIAL'], other)
        self.assert_disabled()
        phones = json.loads((self.config / 'phone-setup.json').read_text())['phones']
        self.assertEqual({serial: record['complete'] for serial, record in phones.items()}, {SERIAL: True, other: False})
        self.setup.runner, self.setup.hid = original_runner, original_hid
        (self.phone / 'serial').write_text(UDID)
        self.calls.clear()
        self.assertTrue(self.setup.activate(nullcontext))
        self.assertEqual(settings(self.config / 'hardware.env')['IOS_AGENT_PHONE_ADDRESS'], ADDRESS)
        self.assertEqual(settings(self.config / 'device.env')['AIRTAP_INPUT_ENABLED'], 'true')
        self.assertIn(('systemctl', 'restart', 'airtap-hid.service', 'airtap-mirror.service',
                       'airtap.service'), self.calls)
        self.assertTrue(self.bind()['complete'])
        self.assertFalse(self.setup.activate(nullcontext))
        (self.phone / 'serial').write_text(other_udid)
        self.assertTrue(self.setup.activate(nullcontext))
        self.assertEqual(settings(self.config / 'hardware.env')['IOS_AGENT_PHONE_ADDRESS'], other_address)
        self.assert_disabled()
        self.assertEqual(self.setup._state()['serial'], other)
        for path in self.phone.iterdir(): path.unlink()
        self.phone.rmdir()
        self.assertFalse(self.setup.activate(nullcontext))

    def test_only_a_phone_that_finished_setup_here_is_finished_here(self):
        # What the plug-in beacon says of the phone on the cable.
        self.assertFalse(self.setup.finished_here(SERIAL))
        self.bind()
        self.assertFalse(self.setup.finished_here(SERIAL))
        self.complete()
        self.assertTrue(self.setup.finished_here(SERIAL))
        self.assertFalse(self.setup.finished_here(OTHER_UDID.replace('-', '')))
        self.assertFalse(self.setup.finished_here(None))

    def two_phones(self, bound):
        """Two people's phones set up here, each with everything the charger keeps for a phone; `bound` is
        the one the charger is waiting for. Returns what the keyboard program was asked."""
        other = OTHER_UDID.replace('-', '')
        self.other, self.other_address = other, '11:22:33:44:55:66'
        phones = {SERIAL: {'udid': UDID, 'address': ADDRESS}, other: {'udid': OTHER_UDID, 'address': self.other_address}}
        for name, extra in (('phone-setup.json', {'complete': True}), ('phone-prepared.json', {})):
            path = self.config / name
            path.write_text(json.dumps({'schemaVersion': 2, 'phones': {serial: {**record, **extra} for serial, record in phones.items()}}))
            path.chmod(0o600)
        self.kept = self.root / 'kept'; self.kept.mkdir()
        update_settings(self.config / 'hardware.env', {'AIRTAP_PHONE_SERIAL': bound,
            'IOS_AGENT_PHONE_ADDRESS': phones[bound]['address'], 'IOS_AGENT_STATE_DIR': str(self.kept)})
        update_settings(self.config / 'device.env', {'AIRTAP_INPUT_ENABLED': 'true'})
        self.setup.lockdown = self.root / 'lockdown'; self.setup.lockdown.mkdir(exist_ok=True)
        for name in (UDID, OTHER_UDID, 'SystemConfiguration'):
            (self.setup.lockdown / (name + '.plist')).write_text('record')
        for serial in phones:
            (self.kept / ('pointer-' + serial + '.json')).write_text('{}')
        self.bonded, self.daemon_running, asked = [ADDRESS, self.other_address], True, []
        def hid(cmd, **kwargs):
            asked.append((cmd, kwargs))
            if not self.daemon_running:
                raise PhoneSetupError('bluetooth_not_ready', 'pair_phone_in_bluetooth_settings')
            if cmd == 'forget':
                self.bonded.remove(kwargs['address'])
            return {'ok': True, 'connected': False, 'paused': False, 'bonded': [{'address': address} for address in self.bonded]}
        self.setup.hid = hid
        self.calls.clear()
        return asked

    def kept_for(self, serial, udid):
        """Which of the things the charger keeps for one phone are still there."""
        saved = lambda name: serial in json.loads((self.config / name).read_text())['phones']
        return {'setup': saved('phone-setup.json'), 'prepared': saved('phone-prepared.json'),
                'trust': (self.setup.lockdown / (udid + '.plist')).exists(),
                'calibration': (self.kept / ('pointer-' + serial + '.json')).exists()}

    def test_forgetting_a_phone_removes_what_is_kept_for_it_and_nothing_of_anyone_elses(self):
        asked = self.two_phones(bound=OTHER_UDID.replace('-', ''))
        everything = {'setup': True, 'prepared': True, 'trust': True, 'calibration': True}
        self.assertEqual(self.kept_for(SERIAL, UDID), everything)
        with self.assertLogs('airtap.charger.phone_setup', level='WARNING') as logs:
            self.setup.forget(phone_id(SERIAL))
        self.assertEqual(self.kept_for(SERIAL, UDID), {'setup': False, 'prepared': False, 'trust': False, 'calibration': False})
        self.assertEqual([call for call in asked if call[0] != 'status'], [('forget', {'address': ADDRESS})])
        # One line, naming the phone by the start of its id only.
        self.assertEqual(len(logs.output), 1)
        self.assertIn(phone_id(SERIAL)[:8] + ': trust, calibration, pairing, setup', logs.output[0])
        for private in (SERIAL, UDID, ADDRESS, phone_id(SERIAL)):
            self.assertNotIn(private, logs.output[0])
        # The other person's phone, which the charger is waiting for, is as it was, and nothing was restarted.
        self.assertEqual(self.kept_for(self.other, OTHER_UDID), everything)
        self.assertTrue((self.setup.lockdown / 'SystemConfiguration.plist').exists())
        self.assertEqual(self.bonded, [self.other_address])
        hardware = settings(self.config / 'hardware.env')
        self.assertEqual((hardware['AIRTAP_PHONE_SERIAL'], hardware['IOS_AGENT_PHONE_ADDRESS']), (self.other, self.other_address))
        self.assertEqual(settings(self.config / 'device.env')['AIRTAP_INPUT_ENABLED'], 'true')
        self.assertEqual(self.calls, [])

    def test_a_phone_this_charger_does_not_know_is_nothing_to_forget(self):
        asked = self.two_phones(bound=SERIAL)
        saved = lambda: {path.name: path.read_bytes() for path in self.config.iterdir() if path.suffix != '.lock'}
        before = saved()
        self.setup.forget(phone_id('00008140-9999888877776666'))
        self.assertEqual(saved(), before)
        self.assertEqual((asked, self.calls, self.bonded), ([], [], [ADDRESS, self.other_address]))

    def test_forgetting_the_phone_the_charger_waits_for_leaves_it_waiting_for_one_still_set_up(self):
        self.two_phones(bound=SERIAL)
        # The other person's phone is not finished: input stays off for it, as when it is plugged in.
        state = json.loads((self.config / 'phone-setup.json').read_text())
        state['phones'][self.other]['complete'] = False
        (self.config / 'phone-setup.json').write_text(json.dumps(state))
        self.setup.forget(phone_id(SERIAL))
        hardware = settings(self.config / 'hardware.env')
        self.assertEqual((hardware['AIRTAP_PHONE_SERIAL'], hardware['IOS_AGENT_PHONE_ADDRESS']), (self.other, self.other_address))
        self.assertEqual(settings(self.config / 'device.env')['AIRTAP_INPUT_ENABLED'], 'false')
        self.assertEqual(self.calls, [('systemctl', 'restart', 'airtap-hid.service', 'airtap-mirror.service',
                                       'airtap.service')])
        self.assertEqual(self.setup._state(), None)  # the forgotten phone is the one on the cable: unknown now
        self.assertFalse(self.setup.activate(nullcontext))

    def test_forgetting_the_last_phone_leaves_the_charger_as_before_its_first(self):
        self.two_phones(bound=SERIAL)
        self.setup.forget(phone_id(self.other))
        self.assertEqual(self.calls, [])  # not the phone it waits for: nothing restarts
        self.setup.forget(phone_id(SERIAL))
        hardware = settings(self.config / 'hardware.env')
        self.assertEqual((hardware['AIRTAP_PHONE_SERIAL'], hardware['IOS_AGENT_PHONE_ADDRESS']), ('', ''))
        self.assertEqual(settings(self.config / 'device.env')['AIRTAP_INPUT_ENABLED'], 'false')
        self.assertEqual(self.calls, [('systemctl', 'disable', '--now', 'airtap-hid.service', 'airtap-mirror.service'),
                                      ('systemctl', 'restart', 'airtap.service')])
        self.assertEqual(self.bonded, [])
        self.assertEqual(json.loads((self.config / 'phone-setup.json').read_text()), {'schemaVersion': 2, 'phones': {}})
        # Its owner starts from Trust, like anyone with a phone the charger has never seen.
        self.assertEqual(self.setup.snapshot()['reason'], 'setup_required')
        self.assertEqual(self.setup.status(**self.arguments())['stage'], 'usb_trust')

    def test_a_forget_is_asked_again_when_the_keyboard_program_does_not_answer(self):
        asked = self.two_phones(bound=SERIAL)
        self.daemon_running = False
        with self.assertRaises(PhoneSetupError):
            self.setup.forget(phone_id(SERIAL))
        # What needs no keyboard program is gone; the pairing and the record naming its address wait.
        self.assertEqual(self.kept_for(SERIAL, UDID), {'setup': True, 'prepared': True, 'trust': False, 'calibration': False})
        self.assertEqual((self.bonded, self.calls), ([ADDRESS, self.other_address], []))
        self.assertEqual(settings(self.config / 'hardware.env')['AIRTAP_PHONE_SERIAL'], SERIAL)
        self.daemon_running = True
        self.bonded.remove(self.other_address)  # nor is a pairing BlueZ does not hold asked to be removed
        self.setup.forget(phone_id(self.other))
        self.assertNotIn(('forget', {'address': self.other_address}), asked)
        self.setup.forget(phone_id(SERIAL))
        self.assertEqual(self.kept_for(SERIAL, UDID)['setup'], False)
        self.assertEqual(self.bonded, [])

    def test_a_keyboard_program_that_does_not_answer_is_a_wait_and_not_a_failed_step(self):
        self.bind()
        answering = self.setup.hid
        def silent(cmd, **kwargs):
            if cmd == 'status':
                raise PhoneSetupError('bluetooth_not_ready', 'pair_phone_in_bluetooth_settings')
            return answering(cmd, **kwargs)
        self.setup.hid = silent
        waiting = self.setup.status(**self.arguments())
        self.assertEqual((waiting['stage'], waiting['instruction']), ('phone_connection', 'wait_for_charger_controls'))
        self.assert_public(waiting)
        # What the cable says still comes first: the person can act on that.
        self.udid = ''
        self.assertEqual(self.setup.status(**self.arguments())['instruction'], 'unlock_phone_and_accept_usb_trust')
        # A keyboard program that answers "not paired" is still a phone to pair.
        self.udid, self.setup.hid, self.connected = UDID, answering, False
        self.assertEqual(self.setup.status(**self.arguments())['instruction'], 'pair_phone_in_bluetooth_settings')

    def test_status_instructions_and_success_are_nonsensitive(self):
        before = self.setup.status(**self.arguments())
        self.assertEqual(before['stage'], 'usb_trust')
        self.assert_public(before)
        self.bind()
        self.connected = False
        pending = self.setup.status(**self.arguments())
        self.assertEqual(pending['instruction'], 'pair_phone_in_bluetooth_settings')
        self.assert_public(pending)
        self.connected = True
        ready = self.setup.status(**self.arguments())
        self.assertEqual(ready['stage'], 'ready_to_calibrate')
        self.assert_public(ready)

    def test_a_second_pairing_step_for_the_bound_phone_leaves_the_capture_running(self):
        units = ('systemctl', 'restart', 'airtap-hid.service', 'airtap-mirror.service')
        self.bind()
        self.assertEqual(self.calls.count(units), 1)  # the binding was new: both read it again
        self.bind()
        self.assertEqual(self.calls.count(units), 1, 'nothing about the phone changed: the picture must not start over')

    def test_the_pointer_step_waits_for_a_phone_that_is_only_settling(self):
        # The charger takes the phone off USB for a second as its capture starts, and the picture follows:
        # a Finish in that time is not "not trusted" or "screen not ready".
        self.bind()
        original_discover, original_capture, looks = self.setup._discover, self.setup.capture, []

        def discover(check, remaining):
            looks.append('usb')
            if len(looks) == 1:
                raise PhoneSetupError('usb_trust_required', 'unlock_phone_and_accept_usb_trust')
            return original_discover(check, remaining)

        def capture(guard, address):
            looks.append('screen')
            if looks.count('screen') == 1:
                raise PhoneSetupError('screen_not_ready', 'check_phone_screen_connection')
            return original_capture(guard, address)

        self.setup._discover, self.setup.capture = discover, capture
        self.assertEqual(self.setup.prepare(**self.arguments())['stage'], 'phone_prepared')
        self.assertEqual(looks, ['usb', 'usb', 'screen', 'usb', 'screen'])

    def test_the_pointer_step_says_at_once_what_waiting_cannot_cure(self):
        self.bind()

        def discover(check, remaining):
            raise PhoneSetupError('hardware_not_prepared', 'contact_charger_support')
        self.setup._discover = discover
        with self.assertRaises(PhoneSetupError) as stopped:
            self.setup.prepare(**self.arguments())
        self.assertEqual(stopped.exception.code, 'hardware_not_prepared')

    def test_connection_preparation_finishes_without_calibration_or_input(self):
        self.bind()
        self.calls.clear()
        result = self.setup.prepare(**self.arguments())
        self.assertEqual(result['stage'], 'phone_prepared')
        self.assertFalse(result['complete'])
        self.assertFalse(result['inputEnabled'])
        self.assertNotIn(('calibrate',), self.calls)
        self.assertEqual(settings(self.config / 'device.env')['AIRTAP_INPUT_ENABLED'], 'false')
        self.assertIn(('systemctl', 'kill', '--signal=HUP', '--kill-who=main', 'airtap.service'), self.calls)
        self.assertNotIn(('systemctl', 'restart', 'airtap.service'), self.calls)
        self.assert_public(result)
        prepared = json.loads((self.config / 'phone-prepared.json').read_text())
        self.assertEqual(prepared['phones'][SERIAL], {'udid': UDID, 'address': ADDRESS})
        self.assertEqual((self.config / 'phone-prepared.json').stat().st_mode & 0o777, 0o600)

    def test_connection_preparation_falls_back_to_restart_when_live_reload_does_not_confirm(self):
        self.bind()
        self.calls.clear()
        seen_previous_pids = []
        def health(since, previous_pid, remaining):
            seen_previous_pids.append(previous_pid)
            return previous_pid is not None
        self.setup.connection_health = health
        result = self.setup.prepare(**self.arguments())
        self.assertEqual(result['stage'], 'phone_prepared')
        self.assertIn(('systemctl', 'kill', '--signal=HUP', '--kill-who=main', 'airtap.service'), self.calls)
        self.assertIn(('systemctl', 'restart', 'airtap.service'), self.calls)
        self.assertIn(None, seen_previous_pids)
        self.assertIn(100, seen_previous_pids)

    def test_a_phone_off_usb_at_the_moment_of_a_look_is_a_changed_phone_and_never_a_broken_charger(self):
        # The capture starting takes the phone off USB for about a second. A look in that second escaped as
        # `setup_unavailable`, and the app said to unplug the charger; `phone_changed` is what prepare waits out.
        from airtap.hardware.ios_agent.identity import PhoneAbsent
        self.bind()
        attachment = self.setup._discover(lambda: None, lambda: 40)

        class Gone:
            def attachment_id(self):
                raise PhoneAbsent('The iPhone left USB while it was being read')
        with self.assertRaises(PhoneSetupError) as error:
            self.setup._same_attachment(Gone(), attachment)
        self.assertEqual(error.exception.code, 'phone_changed')
        looks = []
        real = self.setup._guard

        def guard(serial):
            looks.append(serial)
            return Gone() if len(looks) == 3 else real(serial)  # the third look of a prepare is `_connected`'s
        self.setup._guard = guard
        self.assertEqual(self.setup.prepare(**self.arguments())['stage'], 'phone_prepared')
        self.assertGreater(len(looks), 3, 'looked again')

    def test_pairing_waits_a_minute_for_the_phone_to_be_plugged_in_and_trusted(self):
        # The app sends the pairing step a second after setup opens. The charger once answered
        # "not trusted" after 0.4 s and the person tapped Trust 2 s later: nothing was wrong.
        record = self.setup.lockdown / (UDID + '.plist')
        record.unlink()  # the phone is on the cable and "Trust This Computer?" is still on its screen

        def trusts_after_ten_seconds():
            if self.now >= 10 and not record.exists():
                record.write_text('record')
        self.on_sleep = trusts_after_ten_seconds
        self.assertEqual(self.bind()['stage'], 'ready_to_calibrate')
        asked = [index for index, call in enumerate(self.calls) if call[0] == 'ideviceinfo']
        self.assertEqual(len(asked), 1, 'the phone is asked nothing until its Trust record is saved')
        self.assertTrue(10 <= self.now < 12, self.now)

    def test_pairing_says_what_is_missing_only_when_the_minute_is_over_and_other_faults_at_once(self):
        self.remaining, self.connect_while_waiting = 300.0, False
        record = self.setup.lockdown / (UDID + '.plist')
        record.unlink()
        with self.assertRaises(PhoneSetupError) as error:
            self.bind()
        self.assertEqual((error.exception.code, error.exception.instruction),
                         ('usb_trust_required', 'unlock_phone_and_accept_usb_trust'))
        self.assertTrue(60 <= self.now < 61, self.now)
        self.assertNotIn('ideviceinfo', [call[0] for call in self.calls])
        record.write_text('record')
        # No phone on the cable for the whole minute.
        self.now = 0

        def gone(check, remaining):
            raise PhoneSetupError('exactly_one_usb_phone_required', 'connect_only_your_iphone_over_usb')
        self.setup._discover = gone
        with self.assertRaises(PhoneSetupError) as error:
            self.bind()
        self.assertEqual(error.exception.code, 'exactly_one_usb_phone_required')
        self.assertTrue(60 <= self.now < 61, self.now)
        # A fault that waiting cannot cure.
        self.now = 0

        def broken(check, remaining):
            raise PhoneSetupError('setup_configuration_invalid', 'contact_charger_support')
        self.setup._discover = broken
        with self.assertRaises(PhoneSetupError):
            self.bind()
        self.assertEqual(self.now, 0)

    def test_pairing_looks_again_for_a_phone_that_is_off_usb_for_a_moment(self):
        real, answers = self.setup._discover, ['exactly_one_usb_phone_required', 'usb_trust_required']

        def discover(check, remaining):
            if answers:
                raise PhoneSetupError(answers.pop(0), 'connect_only_your_iphone_over_usb')
            return real(check, remaining)
        self.setup._discover = discover
        self.assertEqual(self.bind()['stage'], 'ready_to_calibrate')

    def test_a_keyboard_program_that_does_not_answer_is_not_called_an_unpaired_phone(self):
        # The app showed "Your iPhone isn't paired with the charger yet" while the charger's own program started.
        with self.assertRaises(PhoneSetupError) as error:
            PhoneSetup._hid(self.setup, 'status', timeout=0.1)
        self.assertEqual((error.exception.code, error.exception.instruction),
                         ('bluetooth_not_ready', 'wait_for_charger_controls'))

    def test_connection_preparation_lets_go_of_the_screen_when_it_ends(self):
        # While video flows the phone shows 9:41. This step needs one picture: it must not leave video on behind it
        # (9:41 was once seen for two minutes after setup).
        self.bind()
        released = []
        self.setup.release_capture = lambda: released.append(list(self.calls))
        self.calls.clear()
        self.setup.prepare(**self.arguments())
        self.assertEqual(len(released), 1)
        self.assertIn(('systemctl', 'kill', '--signal=HUP', '--kill-who=main', 'airtap.service'), released[0])  # last, not mid-step
        # If reload does not confirm and fallback restart fails, capture is still released.
        self.setup.connection_health = lambda *args: False
        self.fail_restart = True
        with self.assertRaises(PhoneSetupError):
            self.setup.prepare(**self.arguments())
        self.assertEqual(len(released), 2)  # a step that failed lets go too

    def test_connection_preparation_of_a_finished_phone_leaves_the_screen_alone(self):
        # A finished phone may be in a task: nothing was asked for here, so nothing is taken back.
        self.bind()
        self.complete()
        released = []
        self.setup.release_capture = lambda: released.append(True)
        self.setup.prepare(**self.arguments())
        self.assertEqual(released, [])

    def test_a_tasks_controls_check_gives_its_ask_for_the_screen_back_when_it_ends(self):
        # This step runs as root and asks under root. A task's close runs as another user and cannot take that
        # ask back, so it kept video on (9:41 on the phone) for two minutes after a task shorter than that.
        self.bind()
        self.setup.prepare(**self.arguments())
        self.setup.measurement = lambda state, frame: True
        released = []
        self.setup.release_capture = lambda: released.append(list(self.calls))
        self.calls.clear()
        self.setup.prepare_controls(expected_attachment=self.setup.current_attachment(), **self.arguments())
        self.assertEqual(len(released), 1)
        self.assertTrue(any(call[0] == 'key' for call in released[0]))  # last, after the wake and its picture
        self.setup.measurement = lambda state, frame: False
        self.after_calibration = lambda: setattr(self, 'permission', False)
        with self.assertRaises(PhoneSetupError):
            self.setup.prepare_controls(expected_attachment=self.setup.current_attachment(), **self.arguments())
        self.assertEqual(len(released), 2)  # a check that failed lets go too

    def test_deferred_controls_reuse_measurement_without_pointer_input_or_cloud_restart(self):
        self.bind()
        self.setup.prepare(**self.arguments())
        self.setup.measurement = lambda state, frame: True
        self.calls.clear()
        result = self.setup.prepare_controls(expected_attachment=self.setup.current_attachment(), **self.arguments())
        self.assertEqual(result, {'status': 'ready', 'calibration': 'reused', 'requiresFreshObservation': True})
        self.assertNotIn(('calibrate',), self.calls)
        self.assertEqual(sum(call[0]=='key' for call in self.calls),1)
        self.assertNotIn(('systemctl', 'restart', 'airtap.service'), self.calls)
        self.assertEqual(settings(self.config / 'device.env')['AIRTAP_INPUT_ENABLED'], 'true')

    def test_connection_preparation_preserves_already_completed_phone_without_restart(self):
        self.bind()
        self.complete()
        self.calls.clear()
        result = self.setup.prepare(**self.arguments())
        self.assertTrue(result['complete'])
        self.assertTrue(result['inputEnabled'])
        self.assertEqual(self.calls, [])

    def test_new_controls_measure_once_and_failed_preparation_never_enables_input(self):
        self.bind()
        self.setup.prepare(**self.arguments())
        measured = [False]
        self.setup.measurement = lambda state, frame: measured[0]
        self.after_calibration = lambda: measured.__setitem__(0, True)
        self.calls.clear()
        result = self.setup.prepare_controls(expected_attachment=self.setup.current_attachment(), **self.arguments())
        self.assertEqual(result['calibration'], 'measured')
        self.assertEqual(self.calls.count(('calibrate',)), 1)
        self.assertNotIn(('systemctl', 'restart', 'airtap.service'), self.calls)
        self.setup.disable_controls()
        measured[0] = False
        self.after_calibration = lambda: setattr(self, 'permission', False)
        with self.assertRaises(PhoneSetupError):
            self.setup.prepare_controls(expected_attachment=self.setup.current_attachment(), **self.arguments())
        self.assertEqual(settings(self.config / 'device.env')['AIRTAP_INPUT_ENABLED'], 'false')
        self.assertFalse(json.loads((self.config / 'phone-setup.json').read_text())['phones'][SERIAL]['complete'])

    def test_a_failed_preparation_is_not_carried_over_to_the_next_time_on_the_cable(self):
        self.bind()
        self.setup.prepare(**self.arguments())
        self.setup.controls_state = 'failed'  # as the setup service records a blocked preparation
        self.assertEqual(self.setup.snapshot()['controlsState'], 'failed')
        self.assertEqual(self.setup.snapshot()['controlsState'], 'failed', 'kept while nothing has changed')
        (self.phone / 'devnum').write_text('9')  # unplugged and plugged in again
        self.assertNotEqual(self.setup.snapshot()['controlsState'], 'failed')
        self.assertIsNone(self.setup.controls_state)

    def test_calibrating_phase_exists_only_during_actual_measurement_and_cleans_up(self):
        self.bind()
        self.setup.prepare(**self.arguments())
        self.setup.controls_state = 'preparing'
        self.setup.measurement = lambda *_: False
        phases = []
        def failing_calibrator(**kwargs):
            phases.append(self.setup.snapshot()['controlsState'])
            raise PhoneSetupError('calibration_failed', 'retry')
        self.setup.calibrator = failing_calibrator
        with self.assertRaises(PhoneSetupError):
            self.setup.prepare_controls(expected_attachment=self.setup.current_attachment(), **self.arguments())
        self.assertEqual(phases, ['calibrating'])
        self.assertEqual(self.setup.controls_state, 'preparing')
        self.assertEqual(settings(self.config / 'device.env')['AIRTAP_INPUT_ENABLED'], 'false')
        self.setup.measurement = lambda *_: True
        self.setup.prepare_controls(expected_attachment=self.setup.current_attachment(), **self.arguments())
        self.assertEqual(phases, ['calibrating'])

    def test_connection_health_wait_does_not_require_calibrated_setup_ready(self):
        self.bind()
        calls = []
        self.setup.connection_health = lambda *args: (calls.append(True) or len(calls) >= 3)
        self.setup.runtime_health = lambda *args: self.fail('Quick preparation must not wait for calibrated readiness')
        self.setup.prepare(**self.arguments())
        self.assertEqual(len(calls), 3)
        self.assertNotIn(('calibrate',), self.calls)

    def test_saved_measurement_requires_same_phone_frame_size_and_private_regular_file(self):
        self.bind()
        directory = self.root / 'measurements'; directory.mkdir()
        with (self.config / 'hardware.env').open('a') as file:
            file.write('IOS_AGENT_STATE_DIR=' + str(directory) + '\n')
        path = directory / ('pointer-' + SERIAL + '.json')
        value = {'device': SERIAL, 'measured': True, 'width': 1206, 'height': 2622,
                 'gains': {'1': .2, '4': 2.0, '16': 16.0}, 'interval': .01, 'created': 100,
                 'x_factor': 1., 'y_factor': 1., 'origin_x': 20, 'max_x': 1186,
                 'origin_y': 2602, 'min_y': 20, 'transport': 'le'}
        state = self.setup._state()
        frame = SimpleNamespace(width=1206, height=2622)
        for change, expected in (({}, True), ({'device': 'other'}, False), ({'height': 1080}, False),
                                 ({'measured': False}, False), ({'gains': {'1': 0, '4': 2, '16': 16}}, False),
                                 ({'transport': 'classic'}, False)):
            path.write_text(json.dumps({**value, **change})); path.chmod(0o600)
            self.assertEqual(self.setup._measurement(state, frame), expected)
        # One saved before the move to LE has no tag: measured over classic Bluetooth, so the phone is measured again.
        path.write_text(json.dumps({key: item for key, item in value.items() if key != 'transport'})); path.chmod(0o600)
        self.assertFalse(self.setup._measurement(state, frame))
        path.write_text(json.dumps(value)); path.chmod(0o666)
        self.assertFalse(self.setup._measurement(state, frame))

    def test_a_measurement_that_has_placed_the_pointer_is_kept_when_the_screen_turns(self):
        self.bind()
        directory = self.root / 'measurements'; directory.mkdir()
        with (self.config / 'hardware.env').open('a') as file:
            file.write('IOS_AGENT_STATE_DIR=' + str(directory) + '\n')
        path = directory / ('pointer-' + SERIAL + '.json')
        # An iPad measured on its side (2360 x 1640), as the pointer saves it.
        value = {'device': SERIAL, 'measured': True, 'width': 2360, 'height': 1640,
                 'gains': {'1': .2, '4': 2.0, '16': 16.0}, 'interval': .01, 'created': 100,
                 'x_factor': 1., 'y_factor': 1., 'origin_x': 20, 'max_x': 2340,
                 'origin_y': 1620, 'min_y': 20, 'transport': 'le'}
        state = self.setup._state()
        upright, sideways = SimpleNamespace(width=1640, height=2360), SimpleNamespace(width=2360, height=1640)
        for counts, kept in (({}, False), ({'hits': 4, 'misses': 0}, False), ({'hits': 5, 'misses': 0}, True),
                             ({'hits': 5, 'misses': 1}, True), ({'hits': 5, 'misses': 2}, False),
                             ({'hits': 197, 'misses': 15}, True), ({'hits': 1, 'misses': 37}, False),
                             ({'hits': True, 'misses': 0}, False), ({'hits': '9', 'misses': 0}, False),
                             ({'hits': 9, 'misses': -4}, True)):
            with self.subTest(counts=counts):
                path.write_text(json.dumps({**value, **counts})); path.chmod(0o600)
                self.assertTrue(self.setup._measurement(state, sideways))  # the screen it was measured on: as before
                self.assertEqual(self.setup._measurement(state, upright), kept)
        # Only the same screen turned: another size is another phone's picture, however well it did.
        path.write_text(json.dumps({**value, 'hits': 50})); path.chmod(0o600)
        self.assertFalse(self.setup._measurement(state, SimpleNamespace(width=1206, height=2622)))
        # The reachable area is checked against the picture it was measured in. On the turned one,
        # max_x (2340) is past the width (1640) and is still right.
        path.write_text(json.dumps({**value, 'hits': 50, 'max_x': 2360})); path.chmod(0o600)
        self.assertFalse(self.setup._measurement(state, upright))
        self.assertFalse(self.setup._measurement(state, sideways))

    def test_a_job_that_begins_with_the_screen_turned_keeps_a_proven_measurement(self):
        """An iPad was measured on its side and had placed the pointer 205 times. The next job began with it upright,
        and the charger measured again: eleven failures, then a measurement that never worked."""
        self.bind()
        self.setup.prepare(**self.arguments())
        directory = self.root / 'measurements'; directory.mkdir()
        with (self.config / 'hardware.env').open('a') as file:
            file.write('IOS_AGENT_STATE_DIR=' + str(directory) + '\n')
        path = directory / ('pointer-' + SERIAL + '.json')
        on_its_side = {'device': SERIAL, 'measured': True, 'width': 2622, 'height': 1206,
                       'gains': {'1': .2, '4': 2.0, '16': 16.0}, 'interval': .01, 'created': 100,
                       'x_factor': 1., 'y_factor': 1., 'origin_x': 20, 'max_x': 2602,
                       'origin_y': 1186, 'min_y': 20, 'transport': 'le'}
        path.write_text(json.dumps({**on_its_side, 'hits': 205, 'misses': 17})); path.chmod(0o600)
        self.calls.clear()
        result = self.setup.prepare_controls(expected_attachment=self.setup.current_attachment(), **self.arguments())  # upright: 1206 x 2622
        self.assertEqual(result, {'status': 'ready', 'calibration': 'reused', 'requiresFreshObservation': True})
        self.assertNotIn(('calibrate',), self.calls)
        self.assertEqual(settings(self.config / 'device.env')['AIRTAP_INPUT_ENABLED'], 'true')
        # One that has not placed the pointer is measured again on the screen as it is now, as before.
        path.write_text(json.dumps({**on_its_side, 'hits': 1, 'misses': 35})); path.chmod(0o600)
        self.calls.clear()
        with self.assertRaises(PhoneSetupError) as failed:  # this fixture's calibrator writes no file
            self.setup.prepare_controls(expected_attachment=self.setup.current_attachment(), **self.arguments())
        self.assertEqual(failed.exception.code, 'calibration_failed')
        self.assertIn(('calibrate',), self.calls)

    def test_why_a_saved_measurement_is_not_reused_is_said_once(self):
        self.bind()
        directory = self.root / 'measurements'; directory.mkdir()
        with (self.config / 'hardware.env').open('a') as file:
            file.write('IOS_AGENT_STATE_DIR=' + str(directory) + '\n')
        path = directory / ('pointer-' + SERIAL + '.json')
        path.write_text(json.dumps({'device': SERIAL, 'measured': True, 'width': 2360, 'height': 1640,
                                    'gains': {'1': .2, '4': 2.0, '16': 16.0}, 'interval': .01, 'created': 100,
                                    'x_factor': 1., 'y_factor': 1., 'origin_x': 20, 'max_x': 2340,
                                    'origin_y': 1620, 'min_y': 20, 'transport': 'le', 'hits': 1, 'misses': 37}))
        path.chmod(0o600)
        state, upright = self.setup._state(), SimpleNamespace(width=1640, height=2360)
        with self.assertLogs('airtap.charger.phone_setup', 'WARNING') as said:
            for _ in range(3):  # the status check asks every few seconds
                self.assertFalse(self.setup._measurement(state, upright))
        self.assertEqual(len(said.output), 1)
        self.assertIn('is for a 2360x1640 screen and the screen is 1640x2360: measuring again '
                      '(verified moves 1, pointer not found 37)', said.output[0])

    def test_setup_and_the_pointer_agree_on_when_a_measurement_is_proven(self):
        from airtap.hardware.ios_agent.pointer import Calibration, TRUST_HITS, TRUST_RATIO
        from airtap.charger.phone_setup import PROVEN_HITS, PROVEN_RATIO, calibration_proven
        self.assertEqual((PROVEN_HITS, PROVEN_RATIO), (TRUST_HITS, TRUST_RATIO))
        for hits in range(0, 12):
            for misses in range(0, 6):
                calibration = Calibration.default()
                calibration.measured, calibration.hits, calibration.misses = True, hits, misses
                self.assertEqual(calibration_proven({'hits': hits, 'misses': misses}), calibration.trusted(), (hits, misses))

    def test_complete_requires_correct_peer_and_fresh_capture_before_calibration(self):
        self.bind()
        for connected, peer, frame_ready in ((False, ADDRESS, True), (True, '11:22:33:44:55:66', True), (True, ADDRESS, False)):
            self.connected, self.peer, self.frame_ready = connected, peer, frame_ready
            with self.assertRaises(PhoneSetupError):
                self.complete()
            self.assertNotIn(('calibrate',), self.calls)
            self.assert_disabled()

    def test_complete_calibrates_then_enables_and_restarts_cloud_and_retries_are_harmless(self):
        self.bind()
        self.connected = True
        result = self.complete()
        self.assertTrue(result['complete'])
        self.assertTrue(result['inputEnabled'])
        self.assert_public(result)
        self.assertEqual(settings(self.config / 'device.env')['AIRTAP_INPUT_ENABLED'], 'true')
        self.assertLess(self.calls.index(('calibrate',)), self.calls.index(('systemctl', 'restart', 'airtap.service')))
        self.calls.clear()
        # Idempotent completed setup never calibrates, rebinds, or restarts a buyer's phone.
        self.assertTrue(self.complete()['complete'])
        self.assertTrue(self.bind()['complete'])
        self.assertTrue(self.setup.status(**self.arguments())['complete'])
        self.assertTrue(all(call[0] in ('status', 'idevice_id', 'capture') for call in self.calls))

    def test_calibration_failure_or_phone_change_or_expired_authority_never_enable_input(self):
        self.bind()
        self.connected = True
        def failed():
            raise PhoneSetupError('calibration_failed', 'enable_assistive_touch_keep_screen_still_and_retry')
        for action in (failed, lambda: (self.phone / 'devnum').write_text('3'), lambda: setattr(self, 'permission', False)):
            (self.phone / 'devnum').write_text('2')
            self.permission = True
            self.after_calibration = action
            with self.assertRaises(PhoneSetupError):
                self.complete()
            self.assert_disabled()

    def test_restart_failure_rolls_back_input_and_stops_potentially_enabled_runtime(self):
        self.bind()
        self.connected = True
        self.fail_restart = True
        with self.assertRaises(PhoneSetupError) as error:
            self.complete()
        self.assertEqual(error.exception.code, 'setup_completion_failed')
        self.assertEqual(settings(self.config / 'device.env')['AIRTAP_INPUT_ENABLED'], 'false')
        self.assertFalse(json.loads((self.config / 'phone-setup.json').read_text())['phones'][SERIAL]['complete'])
        self.assertFalse((self.config / 'phone-prepared.json').exists())
        self.assertIn(('systemctl', 'stop', 'airtap.service'), self.calls)
        self.assertNotIn('private command output', str(error.exception))

    def test_complete_records_prepared_phone_and_survives_failed_prepare_controls(self):
        self.bind()
        self.connected = True
        self.complete()
        prepared_path = self.config / 'phone-prepared.json'
        self.assertTrue(prepared_path.exists())
        self.assertEqual(prepared_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(prepared_path.read_text())['phones'][SERIAL],
                         {'udid': UDID, 'address': ADDRESS})

        # A failed prepare_controls clears complete=False and disables input, but must not demote setup.
        self.setup.measurement = lambda *_: False
        self.setup.calibrator = lambda **kwargs: (_ for _ in ()).throw(PhoneSetupError('calibration_failed', 'retry'))
        with self.assertRaises(PhoneSetupError) as error:
            self.setup.prepare_controls(expected_attachment=self.setup.current_attachment(), **self.arguments())
        self.assertEqual(error.exception.code, 'calibration_failed')
        self.assertEqual(settings(self.config / 'device.env')['AIRTAP_INPUT_ENABLED'], 'false')
        self.assertFalse(json.loads((self.config / 'phone-setup.json').read_text())['phones'][SERIAL]['complete'])
        snapshot = self.setup.snapshot()
        self.assertTrue(snapshot['setupComplete'])
        self.assertEqual(snapshot['reason'], 'ready')
        self.assertTrue(snapshot['connectionReady'])

        # Subsequent wake and prepare_controls continue to admit the phone instead of raising phone_not_bound.
        self.setup.measurement = lambda *_: True
        self.assertEqual(self.setup.wake(expected_attachment=self.setup.current_attachment(),
                                         **self.arguments())['status'], 'awake')
        result = self.setup.prepare_controls(expected_attachment=self.setup.current_attachment(), **self.arguments())
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(settings(self.config / 'device.env')['AIRTAP_INPUT_ENABLED'], 'true')
        self.assertTrue(json.loads((self.config / 'phone-setup.json').read_text())['phones'][SERIAL]['complete'])

    def test_legacy_completed_phone_without_prepared_file_survives_failure_and_disable_controls(self):
        prepared_path = self.config / 'phone-prepared.json'
        self.bind()
        self.connected = True
        self.complete()
        prepared_path.unlink()  # Legacy phone.complete setup before phone-prepared.json was written.

        # Failure after admission in prepare_controls preserves the phone in phone-prepared.json.
        self.setup.measurement = lambda *_: False
        self.setup.calibrator = lambda **kwargs: (_ for _ in ()).throw(PhoneSetupError('calibration_failed', 'retry'))
        with self.assertRaises(PhoneSetupError):
            self.setup.prepare_controls(expected_attachment=self.setup.current_attachment(), **self.arguments())
        self.assertEqual(json.loads(prepared_path.read_text())['phones'][SERIAL],
                         {'udid': UDID, 'address': ADDRESS})
        self.assertEqual(prepared_path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.setup.snapshot()['setupComplete'])
        self.assertEqual(self.setup.snapshot()['reason'], 'ready')
        self.setup.measurement = lambda *_: True
        self.assertEqual(self.setup.prepare_controls(expected_attachment=self.setup.current_attachment(),
                                                     **self.arguments())['status'], 'ready')

        # Failure on initial check() before admission also preserves a legacy completed phone.
        prepared_path.unlink()
        self.permission = False
        with self.assertRaises(PhoneSetupError) as error:
            self.setup.prepare_controls(expected_attachment=self.setup.current_attachment(), **self.arguments())
        self.assertEqual(error.exception.code, 'authorization_expired')
        self.permission = True
        self.assertTrue(prepared_path.exists())
        self.assertTrue(self.setup.snapshot()['setupComplete'])
        self.assertEqual(self.setup.prepare_controls(expected_attachment=self.setup.current_attachment(),
                                                     **self.arguments())['status'], 'ready')

        # disable_controls() called directly (e.g. after unplug before prepare_controls) preserves it too.
        prepared_path.unlink()
        away = self.root / 'unplugged'
        self.phone.rename(away)
        self.setup.disable_controls()
        away.rename(self.phone)
        self.assertEqual(settings(self.config / 'device.env')['AIRTAP_INPUT_ENABLED'], 'false')
        self.assertFalse(json.loads((self.config / 'phone-setup.json').read_text())['phones'][SERIAL]['complete'])
        self.assertEqual(json.loads(prepared_path.read_text())['phones'][SERIAL],
                         {'udid': UDID, 'address': ADDRESS})
        self.assertTrue(self.setup.snapshot()['setupComplete'])
        self.assertEqual(self.setup.snapshot()['reason'], 'ready')
        self.assertEqual(self.setup.prepare_controls(expected_attachment=self.setup.current_attachment(),
                                                     **self.arguments())['status'], 'ready')

    def test_bound_only_phone_is_never_promoted_to_prepared_on_disable_or_failed_prepare_controls(self):
        self.bind()
        prepared_path = self.config / 'phone-prepared.json'
        self.assertFalse(prepared_path.exists())
        self.setup.disable_controls()
        self.assertFalse(prepared_path.exists())
        with self.assertRaises(PhoneSetupError) as error:
            self.setup.prepare_controls(expected_attachment=self.setup.current_attachment(), **self.arguments())
        self.assertEqual(error.exception.code, 'phone_not_bound')
        self.assertFalse(prepared_path.exists())
        self.assertFalse(self.setup.snapshot()['setupComplete'])
        self.assertEqual(self.setup.snapshot()['reason'], 'setup_required')

    def test_runtime_must_confirm_fresh_authenticated_setup_before_complete(self):
        self.bind()
        attempts = []
        def eventually_ready(since, previous_pid, remaining):
            attempts.append((since, previous_pid))
            return len(attempts) >= 3
        self.setup.runtime_health = eventually_ready
        self.assertTrue(self.complete()['complete'])
        self.assertEqual(len(attempts), 3)
        self.assertEqual(attempts[0][1], 100)

    def test_unready_cloud_runtime_times_out_and_rolls_back_input(self):
        self.bind()
        self.setup.runtime_health = lambda *args: False
        with self.assertRaises(PhoneSetupError):
            self.complete()
        self.assertEqual(settings(self.config / 'device.env')['AIRTAP_INPUT_ENABLED'], 'false')
        self.assertFalse(json.loads((self.config / 'phone-setup.json').read_text())['phones'][SERIAL]['complete'])
        self.assertIn(('systemctl', 'stop', 'airtap.service'), self.calls)

    def test_default_health_checker_requires_new_pid_signed_cwd_and_fresh_authenticated_setup(self):
        release = self.root / 'signed-release'
        release.mkdir()
        current = self.root / 'current'
        current.symlink_to(release, target_is_directory=True)
        proc = self.root / 'proc'
        (proc / '200').mkdir(parents=True)
        cwd = proc / '200/cwd'
        cwd.symlink_to(release, target_is_directory=True)
        health_file = self.root / 'cloud-health.json'
        self.setup.current, self.setup.proc, self.setup.health = current, proc, health_file
        self.setup.clock = lambda: 100.0
        self.setup.pid_reader = lambda timeout: 200
        good = {'pid': 200, 'protocolVersion': '1', 'setupReady': True, 'updatedAt': 100.0, 'authenticatedAt': 100.0}
        for change in ({'pid': 100}, {'setupReady': False}, {'authenticatedAt': 98.0}, {'updatedAt': 80.0}, {}):
            health_file.write_text(json.dumps({**good, **change}))
            self.assertEqual(self.setup._runtime_health(99.0, 100, lambda: 20), not change)
        self.assertFalse(self.setup._runtime_health(99.0, 200, lambda: 20))
        cwd.unlink()
        cwd.symlink_to(self.config, target_is_directory=True)
        self.assertFalse(self.setup._runtime_health(99.0, 100, lambda: 20))

    def test_expired_authorization_blocks_even_status_and_binding_and_never_restarts_radio(self):
        self.permission = False
        for method in (self.setup.status, self.setup.bind, self.setup.complete):
            with self.assertRaises(PhoneSetupError) as error:
                method(**self.arguments())
            self.assertEqual(error.exception.code, 'authorization_expired')
        self.assertEqual(self.calls, [])
        self.assert_disabled()

    def test_bind_holds_until_pairing_finishes_and_always_closes_window_on_timeout_or_disconnect(self):
        self.connect_while_waiting = False
        with self.assertRaises(PhoneSetupError) as error:
            self.bind()
        self.assertEqual(error.exception.code, 'bluetooth_pairing_timeout')
        self.assertEqual(self.now, 40)
        self.assertEqual(self.calls[-1], ('cancel_pair', {}))
        self.assert_disabled()
        self.now = 0
        self.on_sleep = self.swap_phone
        with self.assertRaises(PhoneSetupError) as error:
            self.bind()
        self.assertEqual(error.exception.code, 'phone_changed')
        self.assertEqual(self.calls[-1], ('cancel_pair', {}))
        self.assert_disabled()

    def test_bind_waits_for_starting_hid_socket_and_already_paired_phone_returns_immediately(self):
        normal_hid = self.setup.hid
        attempts = []
        def starting(cmd, **kwargs):
            if cmd == 'status':
                attempts.append(cmd)
                if len(attempts) == 1:
                    raise PhoneSetupError('bluetooth_not_ready', 'pair_phone_in_bluetooth_settings')
            return normal_hid(cmd, **kwargs)
        self.setup.hid = starting
        self.assertEqual(self.bind()['stage'], 'ready_to_calibrate')
        self.assertGreaterEqual(len(attempts), 2)
        self.calls.clear()
        self.now = 0
        self.assertEqual(self.bind()['stage'], 'ready_to_calibrate')
        self.assertEqual(self.now, 0)
        self.assertFalse(any(call[0] == 'pair' for call in self.calls))
        self.assertIn(('cancel_pair', {}), self.calls)

    def test_pair_again_after_setup_reopens_the_window_and_keeps_setup_finished(self):
        # Forget This Device on the iPhone deletes its keys and nothing else, so setup stays finished.
        self.bind()
        self.connected = True
        self.complete()
        enabled = lambda: settings(self.config / 'device.env')['AIRTAP_INPUT_ENABLED']
        # The daemon still says standby from its last call, which it cannot know is out of date.
        self.connected, self.standby = False, True
        self.calls.clear()
        self.now = 0
        result = self.bind()
        self.assertTrue(result['complete'])
        self.assert_public(result)
        self.assertIn(('pair', {'seconds': 40, 'timeout': 10}), self.calls)
        self.assertEqual(self.calls[-1], ('cancel_pair', {}))
        self.assertEqual(enabled(), 'true')
        self.assertFalse(any(call[0] in ('ideviceinfo', 'systemctl', '/usr/bin/python3', 'calibrate') for call in self.calls))
        # A phone that never pairs leaves the window closed and setup as it was.
        self.connected, self.connect_while_waiting = False, False
        self.calls.clear()
        self.now = 0
        with self.assertRaises(PhoneSetupError) as error:
            self.bind()
        self.assertEqual(error.exception.code, 'bluetooth_pairing_timeout')
        self.assertEqual(self.calls[-1], ('cancel_pair', {}))
        self.assertEqual(enabled(), 'true')
        # A phone still refusing the charger's keys when the window ends is not one nobody answered on.
        self.keys_refused = True
        self.now = 0
        with self.assertRaises(PhoneSetupError) as error:
            self.bind()
        self.assertEqual((error.exception.code, error.exception.instruction),
                         ('bluetooth_keys_refused', 'forget_charger_in_iphone_bluetooth_settings_and_retry'))
        self.assertEqual(self.calls[-1], ('cancel_pair', {}))
        self.assertEqual(enabled(), 'true')

    def test_bind_for_an_unfinished_setup_takes_only_the_keyboard_taken_for_paired(self):
        # Setup bound and not finished; Forget This Device on the iPhone. The charger's half of the pairing
        # is left and the app's own link keeps the phone connected, so the daemon says standby. Bind used
        # to take that for paired and open no window.
        self.connected, self.standby, self.connect_while_waiting = False, True, False
        with self.assertRaises(PhoneSetupError) as error:
            self.bind()
        self.assertEqual(error.exception.code, 'bluetooth_pairing_timeout')
        self.assertIn(('pair', {'seconds': 40, 'timeout': 10}), self.calls)
        self.assertEqual(self.calls[-1], ('cancel_pair', {}))
        # A phone whose pairing works is on standby too. The window offers it the keyboard and it takes
        # it at once (0.6-0.7 s in testing): the step is as quick as it was.
        self.calls.clear()
        self.now, self.connect_while_waiting = 0, True
        self.assertEqual(self.bind()['stage'], 'ready_to_calibrate')
        self.assertLessEqual(self.now, 0.25)
        self.assertIn(('pair', {'seconds': 40, 'timeout': 10}), self.calls)

    def test_a_window_that_runs_out_with_the_phone_on_standby_has_paired_nothing(self):
        # In its window the daemon says neither connected nor standby. When the window's time is up with the
        # phone paired, connected and the keyboard never taken, standby turns true again.
        self.connected, self.connect_while_waiting = False, False
        self.window = lambda opened: self.now < 30
        self.on_sleep = lambda: setattr(self, 'standby', self.now >= 30)
        with self.assertRaises(PhoneSetupError) as error:
            self.bind()
        self.assertEqual(error.exception.code, 'bluetooth_pairing_timeout')
        self.assertGreater(self.now, 30)

    def test_the_status_check_logs_why_bluetooth_is_not_ready_when_that_changes_and_nothing_that_names_a_phone(self):
        self.bind()
        self.setup.prepare(**self.arguments())
        bonded = [{'address': ADDRESS, 'name': 'Alex’s iPhone', 'trusted': True, 'connected': False},
                  {'address': '11:22:33:44:55:66', 'name': 'Mum', 'trusted': True, 'connected': False}]
        real = self.setup.hid
        answers = iter([lambda: {**real('status'), 'bonded': bonded}] * 2 + [lambda: (_ for _ in ()).throw(TimeoutError(ADDRESS))] * 2
                       + [lambda: real('status')] * 2)
        self.setup.hid = lambda cmd, **kwargs: next(answers)() if cmd == 'status' else real(cmd, **kwargs)
        with self.assertLogs('airtap.charger.phone_setup', 'WARNING') as logs:
            self.connected, self.standby = False, False
            for expected in ('disconnected', 'disconnected', 'unknown', 'unknown'):
                self.assertEqual(self.setup.snapshot()['bluetooth'], expected)
            self.connected = True
            for _ in range(2):
                self.assertEqual(self.setup.snapshot()['bluetooth'], 'connected')
        self.assertEqual([line.split(':', 2)[2] for line in logs.output], [
            'Phone Bluetooth input is not ready: not_connected (paired devices 2)',
            'Phone Bluetooth input state could not be read (TimeoutError)',
            'Phone Bluetooth input is ready again; it was not, for: unread_TimeoutError'])
        self.assertFalse([word for word in (ADDRESS, 'Alex', 'Mum') if word in '\n'.join(logs.output)])

    def test_a_phone_the_daemon_knows_refuses_the_keyboard_is_not_paired_for_any_step(self):
        # After an input the phone did not take: `keys_refused`, and no standby (hid_daemon, `_link`).
        self.bind()
        self.setup.prepare(**self.arguments())
        self.connected, self.standby, self.keys_refused, self.connect_while_waiting = False, False, True, False
        with self.assertRaises(PhoneSetupError) as error:
            self.setup.prepare(**self.arguments())
        self.assertEqual((error.exception.code, error.exception.instruction),
                         ('bluetooth_not_ready', 'pair_phone_in_bluetooth_settings'))
        with self.assertLogs('airtap.charger.phone_setup', 'WARNING') as logs:
            snapshot = self.setup.snapshot()
            self.setup.snapshot()
        self.assertEqual((snapshot['bluetooth'], snapshot['reason']), ('disconnected', 'bluetooth_disconnected'),
                         'which the app answers with Pair again')
        # The server hears "disconnected" for every cause. The charger's log names this one, once.
        self.assertEqual([line.split(':', 2)[2] for line in logs.output],
                         ['Phone Bluetooth input is not ready: keys_refused (paired devices unknown)'])
        self.now = 0
        with self.assertRaises(PhoneSetupError) as error:
            self.bind()  # and a window the phone still refuses in ends with the way out through Settings
        self.assertEqual((error.exception.code, error.exception.instruction),
                         ('bluetooth_keys_refused', 'forget_charger_in_iphone_bluetooth_settings_and_retry'))

    def test_a_bind_that_failed_after_writing_the_binding_is_still_followed_by_the_restart(self):
        # The programs run for another phone. This bind writes hardware.env and fails before the restart.
        units = ('systemctl', 'restart', 'airtap-hid.service', 'airtap-mirror.service')
        self.running = {'AIRTAP_PHONE_SERIAL': 'OTHERPHONE', 'IOS_AGENT_PHONE_ADDRESS': '11:22:33:44:55:66'}
        normal = self.setup.runner
        def failing(argv, timeout):
            if 'start-hardware' in argv:
                raise PhoneSetupError('setup_unavailable', 'retry_charger_setup')
            return normal(argv, timeout)
        self.setup.runner = failing
        with self.assertRaises(PhoneSetupError):
            self.bind()
        self.assertEqual(settings(self.config / 'hardware.env')['IOS_AGENT_PHONE_ADDRESS'], ADDRESS)
        self.assertNotIn(units, self.calls)
        self.setup.runner = normal
        self.assertEqual(self.bind()['stage'], 'ready_to_calibrate')
        self.assertEqual(self.calls.count(units), 1, 'the file said nothing had changed; the programs said otherwise')
        self.assertEqual(self.running['IOS_AGENT_PHONE_ADDRESS'], ADDRESS)

    def test_the_programs_are_started_again_when_either_holds_another_phone_or_does_not_say(self):
        units = ('systemctl', 'restart', 'airtap-hid.service', 'airtap-mirror.service')
        self.bind()
        self.assertEqual(self.calls.count(units), 1)
        # The keyboard program was started again by itself and read the new binding; the capture was not.
        self.setup.capture_phone = lambda: phone_id('OTHERPHONE')
        self.bind()
        self.assertEqual(self.calls.count(units), 2)
        self.setup.capture_phone = lambda: None  # a capture program from before it said whose it is, or not running
        self.bind()
        self.assertEqual(self.calls.count(units), 3)
        self.setup.capture_phone = lambda: phone_id(SERIAL)
        normal = self.setup.hid
        def silent(cmd, **kwargs):
            if cmd == 'status' and not any(call == units for call in self.calls[mark:]):
                raise PhoneSetupError('bluetooth_not_ready', 'pair_phone_in_bluetooth_settings')
            return normal(cmd, **kwargs)
        mark, self.setup.hid = len(self.calls), silent
        self.bind()
        self.assertEqual(self.calls.count(units), 4, 'a keyboard program that does not answer')
        self.setup.hid = normal
        self.bind()
        self.assertEqual(self.calls.count(units), 4, 'both hold this phone: the picture must not start over')

    def test_the_app_is_told_a_pairing_window_is_open_only_while_bind_holds_one(self):
        from airtap.charger.phone_setup import PAIRING_CLOSED, PAIRING_OPEN
        self.connect_while_waiting = False
        seen = []
        def waiting():
            seen.append(self.setup.pairing_state())
            if self.now >= 2:
                self.connected = True  # the phone paired and linked
        self.on_sleep = waiting
        self.assertEqual(self.setup.pairing_state(), PAIRING_CLOSED)
        self.assertEqual(self.bind()['stage'], 'ready_to_calibrate')
        self.assertEqual(seen[0], PAIRING_OPEN)
        self.assertEqual(set(seen), {PAIRING_OPEN}, 'for the whole of that window')
        self.assertEqual(self.setup.pairing_state(), PAIRING_CLOSED)
        self.assertIn(('cancel_pair', {}), self.calls)
        # An already-paired phone opens no window and offers nothing.
        self.connected, self.now = True, 0
        self.on_sleep = lambda: seen.append('slept')
        seen.clear()
        self.bind()
        self.assertEqual((seen, self.setup.pairing_state()), ([], PAIRING_CLOSED))

    def test_setup_tells_the_app_the_name_settings_bluetooth_will_show(self):
        self.connected = True
        self.assertEqual(self.bind()['bluetoothName'], 'AirTap', 'a charger whose ID cannot be read')
        (self.config / 'setup.json').write_text('{"deviceId": "charger-00a1c9f", "setupKey": "private"}')
        self.assertEqual(self.bind()['bluetoothName'], 'AirTap 1C9F')
        self.assertEqual(self.setup.status(**self.arguments())['bluetoothName'], 'AirTap 1C9F')

    def test_binding_never_waits_on_a_window_the_charger_has_closed(self):
        # Seen in testing: the charger closed its window after 2 s and phone.bind waited another 165 s.
        self.connect_while_waiting = False
        self.window = lambda opened: False
        with self.assertRaises(PhoneSetupError) as error:
            self.bind()
        self.assertEqual(error.exception.code, 'bluetooth_pairing_timeout')
        self.assertLess(self.now, 11.5, 'five seconds for a link, one more window, five more, then the answer')
        pairs = [call for call in self.calls if call[0] == 'pair']
        self.assertEqual(len(pairs), 2, 'the window is opened again once, not kept open by setup')
        self.assertLess(pairs[1][1]['seconds'], 40)
        self.assertEqual(self.calls[-1], ('cancel_pair', {}))
        # Opened again, the window holds and the phone pairs in it.
        self.calls.clear()
        self.now = 0
        self.window = lambda opened: opened >= 2
        self.on_sleep = lambda: setattr(self, 'connected', self.now > 8)
        self.assertEqual(self.bind()['stage'], 'ready_to_calibrate')
        self.assertEqual(len([call for call in self.calls if call[0] == 'pair']), 2)
        self.on_sleep = None

    def test_untrusted_or_symlink_configuration_is_rejected(self):
        env = self.config / 'hardware.env'
        env.chmod(0o666)
        with self.assertRaises(PhoneSetupError):
            self.bind()
        env.chmod(0o640)
        env.rename(self.config / 'real-hardware.env')
        env.symlink_to(self.config / 'real-hardware.env')
        with self.assertRaises(PhoneSetupError):
            self.bind()
        self.assertEqual(self.calls, [])

    def test_linkable_setup_steps_record_verified_serial_and_non_linkable_steps_clear_it(self):
        # Before bind: status is usb_trust (non-linkable) -> last_verified_serial stays None.
        self.assertEqual(self.setup.status(**self.arguments())['stage'], 'usb_trust')
        self.assertIsNone(self.setup.last_verified_serial)
        # bind -> ready_to_calibrate records the verified serial.
        self.assertEqual(self.bind()['stage'], 'ready_to_calibrate')
        self.assertEqual(self.setup.last_verified_serial, SERIAL)
        # prepare -> phone_prepared records the verified serial.
        self.connected = True
        self.assertEqual(self.setup.prepare(**self.arguments())['stage'], 'phone_prepared')
        self.assertEqual(self.setup.last_verified_serial, SERIAL)
        # A non-linkable status (e.g., bluetooth disconnected) clears last_verified_serial so an old serial cannot leak.
        self.connected = False
        self.assertEqual(self.setup.status(**self.arguments())['stage'], 'phone_connection')
        self.assertIsNone(self.setup.last_verified_serial)
        # complete -> complete records the verified serial.
        self.connected = True
        self.assertEqual(self.complete()['stage'], 'complete')
        self.assertEqual(self.setup.last_verified_serial, SERIAL)
        # status on a complete phone also records the verified serial.
        self.assertEqual(self.setup.status(**self.arguments())['stage'], 'complete')
        self.assertEqual(self.setup.last_verified_serial, SERIAL)


class CalibrationProcessTests(unittest.TestCase):
    def test_calibration_failure_reason_reaches_the_setup_journal(self):
        # The child's traceback ("CalibrationFailed: the pointer was not seen moving ...") is the only record
        # of why calibration failed; diagnostics reads it from this service's journal.
        with tempfile.TemporaryDirectory() as directory:
            seen = {}
            class Process:
                pid, returncode = 12345, 0
                def poll(self):
                    return 0
                def wait(self, timeout):
                    pass
            def start(argv, **kwargs):
                seen.update(kwargs)
                return Process()
            calibrate_bounded(popen=start, kill_group=lambda *args: None, cancel_directory=Path(directory).resolve(), stop_hid=lambda: None)
            self.assertIsNone(seen.get('stderr'))
            self.assertEqual(seen['stdout'], subprocess.DEVNULL)

    def test_retirement_flag_failure_still_kills_child_and_stops_separate_hid_daemon(self):
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            class Process:
                pid, returncode = 12345, 0
                def poll(self):
                    return 0
                def wait(self, timeout):
                    calls.append('reaped')
            with patch('airtap.charger.phone_setup.os.open', side_effect=OSError('disk full')):
                with self.assertRaises(PhoneSetupError):
                    calibrate_bounded(popen=lambda *args, **kwargs: Process(),
                        kill_group=lambda *args: calls.append('killed'),
                        cancel_directory=Path(directory).resolve(), stop_hid=lambda: calls.append('hid-stopped'))
            self.assertEqual(calls, ['killed', 'reaped', 'hid-stopped'])

    def test_timeout_or_revocation_kills_and_reaps_the_whole_calibration_group(self):
        for revoke in (False, True):
            with self.subTest(revoke=revoke), tempfile.TemporaryDirectory() as directory:
                now, calls = [0.0], []
                class Process:
                    pid = 12345
                    returncode = None
                    def poll(self):
                        return None
                    def wait(self, timeout):
                        calls.append(('wait', timeout))
                        return -signal.SIGKILL
                def start(argv, **kwargs):
                    calls.append(('start', argv, kwargs))
                    return Process()
                def guard():
                    if revoke and now[0] >= 0.1:
                        raise RuntimeError('grant revoked')
                def sleep(seconds):
                    now[0] += seconds
                with self.assertRaises(PhoneSetupError) as error:
                    calibrate_bounded(guard, lambda: 0.2, popen=start, clock=lambda: now[0], sleep=sleep,
                                      kill_group=lambda pid, sig: calls.append(('kill', pid, sig)), cancel_directory=Path(directory).resolve())
                self.assertIn(error.exception.code, {'authorization_expired', 'calibration_timeout'})
                self.assertTrue(calls[0][2]['start_new_session'])
                self.assertEqual(calls[-2], ('kill', 12345, signal.SIGKILL))
                self.assertEqual(calls[-1], ('wait', 5))
                self.assertLessEqual(now[0], 0.2)
                scope_file = Path(calls[0][1][-1])
                self.assertTrue(scope_file.is_file())
                self.assertEqual(scope_file.stat().st_mode & 0o777, 0o600)

    def test_finished_parent_retires_scope_before_a_late_queued_hid_report(self):
        with tempfile.TemporaryDirectory() as directory:
            reports = []
            class Process:
                pid, returncode = 12345, 0
                def poll(self):
                    return 0
                def wait(self, timeout):
                    return 0
            daemon = object.__new__(Daemon)
            daemon.expected_address = ADDRESS
            daemon.core = SimpleNamespace(peer=ADDRESS)
            daemon.guard = SimpleNamespace(attachment_id=lambda: 'same-attachment')
            daemon._attachment = contextvars.ContextVar('test-setup-attachment', default='same-attachment')
            daemon._leaving = {}
            def start(argv, **kwargs):
                scope = {'expiresAt': float(argv[-3]), 'cancelFile': argv[-1]}
                daemon._input_scope = contextvars.ContextVar('test-setup-scope', default=scope)
                daemon._before_send()  # The scope initially permits the calibrated pointer report.
                reports.append('initial')
                return Process()
            calibrate_bounded(popen=start, kill_group=lambda *args: None, cancel_directory=Path(directory).resolve())
            with self.assertRaises(HardwareUnavailable):
                daemon._before_send()  # Work queued in the daemon cannot outlive its scope.
            self.assertEqual(reports, ['initial'])


if __name__ == '__main__':
    unittest.main()
