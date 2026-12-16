import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from airtap.charger.adapters import Frame
from airtap.charger.phone_setup import PhoneSetup, PhoneSetupError
from airtap.charger.phone_status import attachment_fingerprint, bluetooth_ready, bluetooth_reason


UDID = '00008140-0011223344556677'
SERIAL = UDID.replace('-', '').upper()
ADDRESS = 'AA:BB:CC:DD:EE:FF'
BOOT = '10000000-0000-4000-8000-000000000001'


def sample(**changes):
    value = {'v': 1, 'bootId': BOOT, 'instanceId': '20000000-0000-4000-8000-000000000002',
             'sequence': 1, 'ageMs': 0, 'attachmentId': attachment_fingerprint('attachment-a'), 'setupComplete': True, 'usb': 'connected',
             'bluetooth': 'connected', 'screen': 'fresh', 'connectionReady': True,
             'controlsReady': False, 'controlsState': 'pending', 'reason': 'ready'}
    value.update(changes)
    return value


class BluetoothReadyTests(unittest.TestCase):
    def test_an_idle_link_on_standby_counts_and_nothing_else_new_does(self):
        idle = {'connected': False, 'peer': None, 'standby': True, 'expected_peer': ADDRESS, 'paused': False}
        self.assertTrue(bluetooth_ready(idle, ADDRESS.lower()))
        self.assertTrue(bluetooth_ready({'connected': True, 'peer': ADDRESS, 'paused': False}, ADDRESS))
        for status in ({**idle, 'standby': False}, {**idle, 'paused': True}, {**idle, 'expected_peer': '11:22:33:44:55:66'},
                       {'connected': True, 'peer': '11:22:33:44:55:66', 'paused': False}):
            self.assertFalse(bluetooth_ready(status, ADDRESS))

    def test_each_way_of_not_being_ready_has_its_own_fixed_word(self):
        # The status sent to the server says "disconnected" for all of these; the charger's log says which.
        idle = {'connected': False, 'peer': None, 'standby': False, 'expected_peer': ADDRESS, 'paused': False,
                'pairing_open': False, 'keys_refused': False, 'bonded': []}
        mine = {'address': ADDRESS, 'name': 'Alex’s iPhone', 'trusted': True, 'connected': True}
        other = {**mine, 'address': '11:22:33:44:55:66'}
        self.assertIsNone(bluetooth_reason({**idle, 'standby': True, 'bonded': [mine]}, ADDRESS.lower()))
        self.assertIsNone(bluetooth_reason({**idle, 'connected': True, 'peer': ADDRESS, 'bonded': [mine]}, ADDRESS))
        for status, reason in (
                ({**idle, 'standby': True, 'paused': True, 'bonded': [mine]}, 'paused'),
                ({**idle, 'keys_refused': True, 'bonded': [mine]}, 'keys_refused'),
                ({**idle, 'connected': True, 'peer': other['address'], 'bonded': [other]}, 'other_peer'),
                ({**idle, 'standby': True, 'expected_peer': other['address'], 'bonded': [other]}, 'other_peer'),
                ({**idle, 'pairing_open': True}, 'pairing_open'),
                (idle, 'not_paired'),
                ({**idle, 'bonded': [other]}, 'not_paired'),
                ({**idle, 'bonded': [{**mine, 'connected': False}]}, 'not_connected'),
                ({**idle, 'bonded': [mine]}, 'not_ready'),
                ({'connected': False, 'paused': False}, 'not_ready'),  # a keyboard service from before `bonded`
        ):
            self.assertFalse(bluetooth_ready(status, ADDRESS))
            self.assertEqual(bluetooth_reason(status, ADDRESS), reason)


class PhoneStatusTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / 'config'; self.config.mkdir()
        self.usb = self.root / 'usb'; self.usb.mkdir()
        self.device = self.usb / '1-1'; self.device.mkdir()
        for key, value in {'idVendor': '05ac', 'idProduct': '12a8', 'serial': SERIAL,
                           'busnum': '1', 'devnum': '2'}.items():
            (self.device / key).write_text(value)
        self.boot = self.root / 'boot'; self.boot.write_text(BOOT)
        (self.config / 'hardware.env').write_text('MIRROR_BACKEND=usb\nAIRTAP_PHONE_SERIAL=' + SERIAL
            + '\nIOS_AGENT_PHONE_ADDRESS=' + ADDRESS + '\nAIRTAP_STOP_FILE=' + str(self.root / 'STOP') + '\n')
        (self.config / 'device.env').write_text('AIRTAP_INPUT_ENABLED=true\n')
        self.saved = {'schemaVersion': 1, 'serial': SERIAL, 'udid': UDID, 'address': ADDRESS, 'complete': True}
        (self.config / 'phone-setup.json').write_text(json.dumps(self.saved)); (self.config / 'phone-setup.json').chmod(0o600)
        self.connected, self.trusted, self.screen = True, True, 'fresh'
        self.paused = False
        self.now = 0.0
        self.calls = []
        self.phone = PhoneSetup(self.config, self.usb, self.boot, runner=self.command,
            hid=self.hid, capture=self.capture, measurement=lambda *_: True,
            monotonic=lambda: self.now, require_root=False)

    def command(self, argv, timeout):
        self.calls.append(argv)
        if argv[:1] != ['idevice_id']:
            raise AssertionError('Status must not start services or calibration')
        return UDID if self.trusted else ''

    def hid(self, cmd, **kwargs):
        self.assertEqual(cmd, 'status')
        return {'connected': self.connected, 'peer': ADDRESS, 'expected_peer': ADDRESS, 'paused': self.paused}

    def capture(self, guard, address):
        guard.attachment_id()
        if self.screen != 'fresh':
            raise PhoneSetupError('screen_' + self.screen, 'inspect_capture')
        return Frame(1206, 2622, source_timestamp=100)

    def test_saved_completion_survives_usb_loss_but_both_status_paths_report_disconnected(self):
        for item in self.device.iterdir(): item.unlink()
        self.device.rmdir()
        result = self.phone.status()
        self.assertEqual(set(result), {'stage', 'instruction', 'complete', 'inputEnabled', 'bluetoothName'})
        self.assertEqual(result['stage'], 'phone_connection')
        snapshot = self.phone.snapshot()
        self.assertTrue(snapshot['setupComplete'])
        self.assertEqual(snapshot['usb'], 'disconnected')
        self.assertEqual(snapshot['bluetooth'], 'connected')
        self.assertFalse(snapshot['connectionReady'])
        self.assertFalse(snapshot['controlsReady'])
        self.assertEqual(snapshot['reason'], 'phone_disconnected')
        self.assertEqual(self.phone.snapshot()['reason'], snapshot['reason'])
        self.assertEqual(json.loads((self.config / 'phone-setup.json').read_text()), self.saved)
        self.assertFalse(any('calibrate' in item for item in self.calls))

    def test_asleep_phone_on_known_standby_keeps_its_physical_evidence(self):
        self.screen = 'unavailable'
        standby = {'connected': False, 'peer': None, 'standby': True, 'expected_peer': ADDRESS, 'paused': False}
        for status, trusted, expected_reason in [
            (standby, True, 'screen_unavailable'),
            ({**standby, 'expected_peer': '11:22:33:44:55:66'}, True, 'bluetooth_disconnected'),
            ({**standby, 'standby': False}, True, 'bluetooth_disconnected'),
            ({**standby, 'paused': True}, True, 'controls_paused'),
            (standby, False, 'phone_untrusted'),
        ]:
            with self.subTest(expected_reason=expected_reason):
                self.phone.hid = Mock(return_value=status)
                self.trusted = trusted
                result = self.phone.snapshot()
                self.assertEqual(result['reason'], expected_reason)
                self.assertFalse(result['connectionReady'])
                self.assertFalse(result['controlsReady'])
                self.phone.hid.assert_called_once_with('status', timeout=1)
                if not trusted:
                    self.assertIsNone(result['attachmentId'])
                    self.assertEqual(result['usb'], 'untrusted')
                if expected_reason == 'screen_unavailable':
                    self.assertEqual((result['usb'], result['bluetooth']), ('connected', 'connected'))
                    self.assertIsNotNone(result['attachmentId'])

    def test_independent_links_and_specific_capture_failures(self):
        ready = self.phone.snapshot()
        self.assertTrue(ready['connectionReady']); self.assertTrue(ready['controlsReady'])
        self.connected = False
        value = self.phone.snapshot()
        self.assertEqual((value['usb'], value['bluetooth'], value['screen']), ('connected', 'disconnected', 'fresh'))
        self.assertEqual(value['reason'], 'bluetooth_disconnected')
        self.connected = True
        for state in ('stale', 'unavailable'):
            self.screen = state
            value = self.phone.snapshot()
            self.assertEqual(value['screen'], state)
            self.assertEqual(value['reason'], 'screen_unavailable')
            self.assertFalse(value['connectionReady'])

    def test_unknown_phone_needs_setup_and_missing_trust_does_not_erase_saved_setup(self):
        (self.device / 'serial').write_text('F' * 24)
        value = self.phone.snapshot()
        self.assertFalse(value['setupComplete']); self.assertEqual(value['usb'], 'untrusted')
        self.assertEqual(value['reason'], 'setup_required')
        self.assertEqual(json.loads((self.config / 'phone-setup.json').read_text()), self.saved)
        (self.device / 'serial').write_text(SERIAL)
        self.trusted = False
        value = self.phone.snapshot()
        self.assertEqual(value['usb'], 'untrusted'); self.assertEqual(value['reason'], 'phone_untrusted')
        self.assertEqual(value['bluetooth'], 'connected')

    def test_prepared_connection_without_calibration_and_preparation_states(self):
        self.saved['complete'] = False
        (self.config / 'phone-setup.json').write_text(json.dumps(self.saved))
        (self.config / 'device.env').write_text('AIRTAP_INPUT_ENABLED=false\n')
        first = self.phone.snapshot()
        self.assertFalse(first['setupComplete']); self.assertEqual(first['reason'], 'setup_required')
        sidecar = self.config / 'phone-prepared.json'
        sidecar.write_text(json.dumps({k: v for k, v in self.saved.items() if k != 'complete'})); sidecar.chmod(0o600)
        value = self.phone.snapshot()
        self.assertTrue(value['setupComplete']); self.assertTrue(value['connectionReady']); self.assertFalse(value['controlsReady'])
        for state in ('preparing', 'failed', 'unavailable'):
            self.phone.controls_state = state
            value = self.phone.snapshot()
            self.assertEqual(value['controlsState'], state); self.assertFalse(value['controlsReady'])

    def test_snapshot_sequence_and_age_use_the_producer_and_monotonic_clock(self):
        original = self.phone.capture
        def slow_capture(*args):
            self.now += 0.75
            return original(*args)
        self.phone.capture = slow_capture
        one, two = self.phone.snapshot(), self.phone.snapshot()
        self.assertEqual(one['bootId'], BOOT)
        self.assertEqual(one['instanceId'], two['instanceId'])
        self.assertEqual(two['sequence'], one['sequence'] + 1)
        self.assertEqual(one['ageMs'], 750)
        restarted = PhoneSetup(self.config, self.usb, self.boot, require_root=False)
        self.assertNotEqual(restarted.status_producer.instance, self.phone.status_producer.instance)

    def test_unreadable_saved_state_is_unknown_without_claiming_phone_disconnected(self):
        (self.config / 'phone-setup.json').write_text('{')
        value = self.phone.snapshot()
        self.assertIsNone(value['setupComplete']); self.assertFalse(value['connectionReady'])
        self.assertEqual(value['reason'], 'status_unavailable')

    def test_snapshot_and_status_never_change_saved_setup_or_enable_input(self):
        paths = [self.config / name for name in ('device.env', 'hardware.env', 'phone-setup.json')]
        before = {p: p.read_bytes() for p in paths}
        result = self.phone.status()
        self.assertEqual(set(result), {'stage', 'instruction', 'complete', 'inputEnabled', 'bluetoothName'})
        one = self.phone.snapshot()
        two = self.phone.snapshot()
        self.assertEqual(one['instanceId'], two['instanceId'])
        self.assertGreater(two['sequence'], one['sequence'])
        self.assertEqual({p: p.read_bytes() for p in paths}, before)
        self.assertNotIn(SERIAL, json.dumps(one))
        self.assertEqual(len(one['attachmentId']), 64)

    def test_missing_boot_identity_fails_instead_of_fabricating_a_new_producer(self):
        self.boot.unlink()
        with self.assertRaises(OSError):
            self.phone.snapshot()

    def test_unbound_unit_still_reports_cable_presence_without_claiming_trust(self):
        (self.config / 'phone-setup.json').unlink()
        self.assertEqual(self.phone.snapshot()['usb'], 'untrusted')
        for path in self.device.iterdir(): path.unlink()
        self.device.rmdir()
        value = self.phone.snapshot()
        self.assertEqual(value['usb'], 'disconnected')
        self.assertFalse(value['setupComplete'])

    def test_paused_controls_are_physically_connected_but_cannot_be_ready(self):
        self.paused = True
        self.phone.capture = Mock(side_effect=AssertionError('Paused status must not read the screen'))
        value = self.phone.snapshot()
        self.assertEqual(value['bluetooth'], 'connected')
        self.assertEqual(value['screen'], 'unknown')
        self.assertFalse(value['controlsReady'])
        self.assertFalse(value['connectionReady'])
        self.assertEqual(value['reason'], 'controls_paused')
        self.assertEqual(value['controlsState'], 'unavailable')
        self.phone.capture.assert_not_called()

    def test_stop_preserves_physical_facts_and_keeps_action_guard_closed(self):
        from airtap.hardware.ios_agent.identity import HardwareUnavailable, USBPhoneGuard
        stop = self.root / 'STOP'; stop.touch()
        self.phone.capture = Mock(side_effect=AssertionError('STOP status must not read the screen'))
        value = self.phone.snapshot()
        self.assertEqual((value['usb'], value['bluetooth'], value['screen']), ('connected', 'connected', 'unknown'))
        self.assertEqual(value['reason'], 'controls_paused')
        self.assertFalse(value['connectionReady']); self.assertFalse(value['controlsReady'])
        self.assertIsNotNone(value['attachmentId'])
        guard = USBPhoneGuard(SERIAL, str(stop), usb_root=str(self.usb), boot_id_file=str(self.boot))
        with self.assertRaises(HardwareUnavailable):
            guard.attachment_id()
        self.assertEqual(attachment_fingerprint(guard.physical_attachment_id()), value['attachmentId'])
        self.assertTrue(stop.exists())
        self.phone.capture.assert_not_called()

    def test_missing_trust_evidence_is_unknown_not_an_untrusted_phone(self):
        def failed_probe(*args, **kwargs):
            raise PhoneSetupError('setup_command_failed', 'retry')
        self.phone.runner = failed_probe
        value = self.phone.snapshot()
        self.assertEqual(value['usb'], 'unknown')
        self.assertEqual(value['reason'], 'status_unavailable')

    def test_malformed_controls_or_missing_frame_cannot_be_ready(self):
        self.phone.hid = lambda *args, **kwargs: {'connected': 'true', 'paused': False}
        value = self.phone.snapshot()
        self.assertEqual(value['bluetooth'], 'unknown')
        self.assertFalse(value['connectionReady'])
        self.phone.hid = self.hid
        self.phone.capture = lambda *_: None
        self.assertEqual(self.phone.snapshot()['screen'], 'unavailable')

    def test_capture_error_classification_never_guesses_that_the_phone_is_locked(self):
        from airtap.hardware.ios_agent.identity import StaleCapture
        self.phone.capture = self.phone._capture
        with patch('airtap.charger.ios_hardware.IOSHardware') as hardware:
            hardware.return_value.capture.side_effect = StaleCapture('private capture detail')
            self.assertEqual(self.phone.snapshot()['screen'], 'stale')
            hardware.return_value.capture.side_effect = PermissionError('private path')
            value = self.phone.status()
            self.assertEqual(self.phone.snapshot()['screen'], 'unavailable')
            self.assertEqual(value['instruction'], 'check_phone_screen_connection')
            self.assertNotIn('private', json.dumps(value))
            self.assertNotIn('unlock', json.dumps(value))

    def test_unanswered_capture_is_reported_in_snapshot_and_setup_errors(self):
        self.phone.capture = self.phone._capture
        self.phone.capture_unanswered = lambda: True
        with patch('airtap.charger.ios_hardware.IOSHardware') as hardware:
            hardware.return_value.capture.side_effect = RuntimeError('no frames')
            snap = self.phone.snapshot()
            self.assertEqual(snap['screen'], 'unanswered')
            self.assertEqual(snap['reason'], 'screen_unavailable')
            self.assertFalse(snap['connectionReady'])
        from airtap.charger.phone_setup import CAPTURE_UNANSWERED, PhoneSetupError
        converted = self.phone._no_picture(PhoneSetupError('capture_unavailable', 'phone_did_not_wake'))
        self.assertEqual((converted.code, converted.instruction), CAPTURE_UNANSWERED)
        from airtap.hardware.ios_agent import mirror_daemon, screen
        self.assertFalse(screen.capture_unanswered({'backend': 'usb', 'state': 'connecting', 'unanswered': 2}))
        self.assertTrue(screen.capture_unanswered({'backend': 'usb', 'state': 'connecting',
                                                   'unanswered': mirror_daemon.UNANSWERED_VERDICT}))
