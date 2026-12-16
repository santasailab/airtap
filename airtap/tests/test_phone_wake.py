import asyncio
import json
import logging
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from airtap.hardware.ios_agent import hid_daemon, le_hid

from airtap.charger.adapters import Frame
from airtap.charger.phone_setup import PhoneSetup, PhoneSetupError, WAKE_LOG


class PhoneWakeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve(); self.config = self.root / 'config'; self.config.mkdir()
        self.usb = self.root / 'usb'; self.usb.mkdir(); self.phone = self.usb / '1-1'; self.phone.mkdir()
        self.udid = '00008140-0011223344556677'; self.serial = self.udid.replace('-', '')
        self.address = 'AA:BB:CC:DD:EE:FF'; self.boot = self.root / 'boot'
        self.boot.write_text('10000000-0000-4000-8000-000000000001')
        for name, value in {'idVendor':'05ac','idProduct':'12a8','serial':self.serial,'busnum':'1','devnum':'2'}.items():
            (self.phone / name).write_text(value)
        (self.config / 'hardware.env').write_text('MIRROR_BACKEND=usb\nAIRTAP_PHONE_SERIAL='+self.serial
            +'\nIOS_AGENT_PHONE_ADDRESS='+self.address+'\nAIRTAP_STOP_FILE='+str(self.root/'STOP')+'\n')
        (self.config / 'device.env').write_text('AIRTAP_INPUT_ENABLED=false\n')
        state={'schemaVersion':1,'serial':self.serial,'udid':self.udid,'address':self.address,'complete':False}
        (self.config/'phone-setup.json').write_text(json.dumps(state)); (self.config/'phone-setup.json').chmod(0o600)
        (self.config/'phone-prepared.json').write_text(json.dumps({k:v for k,v in state.items() if k!='complete'}))
        (self.config/'phone-prepared.json').chmod(0o600)
        self.profile=self.root/'pointer.json'; self.profile.write_text('{"measured":true}')
        self.retired=self.root/'retired'; self.retired.mkdir(mode=0o700)
        self.now=1000.0; self.keys=[]; self.awake=False; self.allow_frames=True; self.authorized=True
        self.setup=PhoneSetup(self.config,self.usb,self.boot,runner=self.command,hid=self.hid,capture=self.capture,
            clock=lambda:self.now,monotonic=lambda:self.now,sleep=self.sleep,require_root=False,
            cancel_directory=self.retired,request_capture=self.request_capture)
        self.capture_asks=[]

    def request_capture(self, wait=None, check=None):
        self.capture_asks.append((wait, len(self.keys))); check()

    def command(self, argv, timeout):
        self.assertEqual(argv,['idevice_id','-l']); return self.udid

    def hid(self, kind, **kwargs):
        if kind=='status':return {'connected':True,'peer':self.address,'expected_peer':self.address,'paused':False}
        self.assertEqual(kind,'key'); self.assertEqual(kwargs['combo'],'shift')
        self.keys.append(kwargs); self.awake=True
        return {'ok':True}

    def capture(self, guard, address):
        guard.attachment_id(); self.assertEqual(address,self.address)
        if not self.awake or not self.allow_frames:raise PhoneSetupError('screen_not_ready','retry')
        return Frame(1206,2622,source_timestamp=self.now)

    def sleep(self, seconds):self.now+=seconds

    def check(self):
        if not self.authorized:raise RuntimeError('revoked')

    def wake(self):
        return self.setup.wake(expected_attachment=self.setup.current_attachment(),
            ensure_authorized=self.check,remaining_seconds=lambda:10-(self.now-1000))

    def test_sleeping_phone_receives_only_one_scoped_nonprinting_key_and_a_new_frame(self):
        before={p:p.read_bytes() for p in self.config.iterdir() if p.is_file()}
        result=self.wake()
        self.assertEqual(result,{'status':'awake','requiresFreshObservation':True})
        self.assertEqual(len(self.keys),1)
        self.assertGreater(self.now,1000)
        scope=self.keys[0]['input_scope']
        self.assertEqual(scope['expiresAt'],1010)
        self.assertTrue(Path(scope['cancelFile']).exists())
        self.assertEqual(self.keys[0]['expected_attachment'],self.setup.current_attachment())
        self.assertEqual({p:p.read_bytes() for p in before},before)
        self.assertEqual(self.profile.read_text(),'{"measured":true}')

    def test_the_wake_gives_its_ask_for_the_screen_back_when_it_ends(self):
        # Root's ask is not one a task's close can take back (another user): left alone it kept video on,
        # and 9:41 on the phone, for two minutes after the wake. The task holds its own ask meanwhile.
        released=[]
        self.setup.release_capture=lambda:released.append(len(self.keys))
        self.wake()
        self.assertEqual(released,[1])  # last, after the key and its picture
        self.allow_frames=False
        with self.assertRaises(PhoneSetupError):self.wake()
        self.assertEqual(len(released),2)  # a wake that got no picture lets go too

    def test_the_capture_is_asked_for_before_the_key_leaving_the_key_its_ten_seconds(self):
        remaining=lambda:40-(self.now-1000)
        self.setup.wake(expected_attachment=self.setup.current_attachment(),ensure_authorized=self.check,
                        remaining_seconds=remaining)
        self.assertEqual(self.capture_asks,[(30,0)])
        self.capture_asks.clear()
        self.wake()  # a ten-second permit leaves no time to wait for the capture
        self.assertEqual(self.capture_asks,[(0,1)])  # before this wake's key (one key so far)

    def test_a_preparation_waits_longer_for_the_capture_than_a_wake_can(self):
        # A parked session the phone no longer answers is replaced before video starts: about 31 s on one
        # charger, twice. A preparation's two-minute permit has room to wait that out.
        from airtap.hardware.ios_agent import screen
        from airtap.charger import phone_setup
        waits = []
        with patch.object(screen, 'request_capture', lambda wait, check=None: waits.append(wait)):
            phone_setup._request_capture(wait=110)  # a preparation: two minutes, less the wake key's ten seconds
            phone_setup._request_capture(wait=30)  # a wake: forty seconds, less the same ten
            phone_setup._request_capture()  # a step that does not say how long it has
        self.assertEqual(waits, [phone_setup.CAPTURE_REPLACEMENT_WAIT, 30, screen.CAPTURE_START_WAIT])
        self.assertGreater(phone_setup.CAPTURE_REPLACEMENT_WAIT, screen.CAPTURE_START_WAIT)

    def test_even_an_existing_frame_needs_a_frame_after_the_nonprinting_wake_key(self):
        self.awake=True
        self.wake()
        self.assertEqual(len(self.keys),1)
        self.assertGreater(self.now,1000)

    def test_slow_capture_start_keeps_a_separate_ten_second_key_window(self):
        request = self.request_capture
        def slow_capture(wait=None, check=None):
            request(wait, check)
            self.now += 16  # USB close, re-arm, and video setup before the key.
            check()
        self.setup.request_capture = slow_capture
        self.setup.wake(expected_attachment=self.setup.current_attachment(), ensure_authorized=self.check,
                        remaining_seconds=lambda: 40 - (self.now - 1000))
        self.assertEqual(self.capture_asks, [(30, 0)])
        self.assertEqual(len(self.keys), 1)
        self.assertEqual(self.keys[0]['input_scope']['expiresAt'], 1026)
        self.assertTrue(Path(self.keys[0]['input_scope']['cancelFile']).exists())

    def test_frame_must_follow_completed_key_not_request_start(self):
        original=self.hid
        def delayed_key(kind,**kwargs):
            if kind=='key':self.now+=5
            return original(kind,**kwargs)
        self.setup.hid=delayed_key
        self.wake()
        self.assertGreater(self.now,1005)

    def test_stopped_or_changed_phone_never_receives_a_key(self):
        (self.root/'STOP').touch()
        with self.assertRaises(PhoneSetupError):self.wake()
        (self.root/'STOP').unlink()
        with self.assertRaises(PhoneSetupError):
            self.setup.wake(expected_attachment='wrong',ensure_authorized=self.check,remaining_seconds=lambda:10)
        self.assertEqual(self.keys,[])

    def test_no_fresh_frame_times_out_after_one_retry_without_changing_configuration(self):
        self.allow_frames=False
        with self.assertRaises(PhoneSetupError):self.wake()
        self.assertEqual(len(self.keys),2)
        self.assertLessEqual(self.now,1010.01)
        self.assertIn('AIRTAP_INPUT_ENABLED=false',(self.config/'device.env').read_text())
        self.assertEqual(self.profile.read_text(),'{"measured":true}')

    def test_ignored_first_wake_key_is_retried_once_before_screen_timeout(self):
        original = self.hid
        def cold_link(kind, **kwargs):
            if kind == 'key' and not self.keys:
                self.keys.append(kwargs)  # The socket accepted it, but iOS ignored it.
                return {'ok': True}
            return original(kind, **kwargs)
        self.setup.hid = cold_link
        with self.assertLogs(WAKE_LOG, level='INFO') as captured:
            self.wake()
        self.assertEqual(len(self.keys), 2)
        self.assertGreaterEqual(self.now, 1002)
        self.assertIn('stage=retry', ' '.join(x.getMessage() for x in captured.records))

    def test_permission_revoked_after_key_does_not_return_success(self):
        original=self.hid
        def revoke_after_key(kind,**kwargs):
            value=original(kind,**kwargs)
            if kind=='key':self.authorized=False
            return value
        self.setup.hid=revoke_after_key
        with self.assertRaises(PhoneSetupError):self.wake()
        self.assertEqual(len(self.keys),1)
        self.assertTrue(Path(self.keys[0]['input_scope']['cancelFile']).exists())
        self.assertEqual(self.profile.read_text(),'{"measured":true}')

    def test_bound_but_unfinished_setup_cannot_receive_wake_input(self):
        (self.config/'phone-prepared.json').unlink()
        with self.assertRaises(PhoneSetupError):self.wake()
        self.assertEqual(self.keys,[])

    def test_evidence_distinguishes_acknowledged_input_from_a_fresh_frame(self):
        original = self.hid
        def delayed_key(kind, **kwargs):
            if kind == 'key':self.now += .25
            return original(kind, **kwargs)
        self.setup.hid = delayed_key
        with self.assertLogs(WAKE_LOG, level='INFO') as captured:
            self.wake()
        messages = [record.getMessage() for record in captured.records]
        self.assertEqual(messages, [
            'Phone wake stage=start elapsed_ms=0',
            'Phone wake stage=capture_requested elapsed_ms=0',
            'Phone wake stage=hid_acknowledged elapsed_ms=250',
            'Phone wake stage=fresh_frame elapsed_ms=300',
        ])
        self.assertEqual(len(self.keys), 1)
        self.assertNotIn(self.address, '\n'.join(messages))
        self.assertNotIn(self.serial, '\n'.join(messages))
        self.assertNotIn('shift', '\n'.join(messages))

    def test_timeout_evidence_reports_only_allowlisted_capture_category(self):
        private = 'private phone detail /secret/path passcode=654321'
        def unreadable(guard, address):
            raise PhoneSetupError('screen_stale', private)
        self.setup.capture = unreadable
        with self.assertLogs(WAKE_LOG, level='INFO') as captured:
            with self.assertRaises(PhoneSetupError):self.wake()
        messages = [record.getMessage() for record in captured.records]
        self.assertEqual(messages, [
            'Phone wake stage=start elapsed_ms=0',
            'Phone wake stage=capture_requested elapsed_ms=0',
            'Phone wake stage=hid_acknowledged elapsed_ms=0',
            'Phone wake stage=retry elapsed_ms=2050',
            'Phone wake stage=timeout elapsed_ms=10000 last_capture=screen_stale',
        ])
        self.assertNotIn(private, '\n'.join(messages))
        self.assertEqual(len(self.keys), 2)

    def test_unexpected_capture_error_does_not_log_its_code_or_detail(self):
        def unreadable(guard, address):
            raise PhoneSetupError('private-code-654321', 'private detail')
        self.setup.capture = unreadable
        with self.assertLogs(WAKE_LOG, level='INFO') as captured:
            with self.assertRaises(PhoneSetupError):self.wake()
        messages = [record.getMessage() for record in captured.records]
        self.assertEqual(messages[-1], 'Phone wake stage=capture_failed elapsed_ms=0 last_capture=other')
        self.assertNotIn('private', '\n'.join(messages))

    def test_wake_evidence_is_visible_without_enabling_other_module_info(self):
        self.assertEqual(WAKE_LOG.getEffectiveLevel(), logging.INFO)
        self.assertFalse(WAKE_LOG.propagate)
        self.assertTrue(any(isinstance(handler, logging.StreamHandler) for handler in WAKE_LOG.handlers))

    def test_permission_revoked_before_retry_sends_no_second_key(self):
        self.allow_frames = False
        original_sleep = self.setup.sleep
        def revoke_at_retry(seconds):
            original_sleep(seconds)
            if self.now >= 1002:self.authorized = False
        self.setup.sleep = revoke_at_retry
        with self.assertRaises(PhoneSetupError):self.wake()
        self.assertEqual(len(self.keys), 1)


class FreshLinkWakeTests(unittest.IsolatedAsyncioTestCase):
    """A wake key sent before the phone has taken the charger's keyboard is lost. On the classic link,
    a Shift sent before the phone's keyboard-LED report left the dark phone dark; sent after it, it lit the phone.
    Over Bluetooth LE the phone takes a keyboard 0.6-0.7 s after it is registered and says so the same way, by
    writing the keyboard LEDs (a test charger and an iPhone, iOS 27.2.1)."""

    async def asyncSetUp(self):
        phone = {'path': '/org/bluez/hci0/dev_AA', 'paired': True, 'trusted': True, 'connected': True, 'alias': 'iPhone'}
        bluez = Mock()
        bluez.devices = AsyncMock(return_value={'AA:BB:CC:DD:EE:FF': phone})
        bluez.pairing_open.return_value = False
        guard = Mock(); guard.attachment_id.return_value = 'attachment-one'
        self.daemon = hid_daemon.Daemon('AA:BB:CC:DD:EE:FF', guard=guard, bluez=bluez)
        self.daemon.core.paused = False
        self.daemon.core.key_hold = self.daemon.core.key_gap = 0
        self.sent = []
        checked = self.daemon.core.before_send
        self.daemon.core.before_send = lambda: (checked(), self.sent.append(time.monotonic()))

    def phone(self, does, after):
        """What the phone does once the keyboard is registered: `does`, `after` seconds later."""
        async def registered(path):
            self.registered_at = time.monotonic()
            asyncio.get_running_loop().call_later(after, does)
        self.daemon.bz.register_application = AsyncMock(side_effect=registered)

    async def wake(self):
        await self.daemon.dispatch({'cmd': 'key', 'combo': 'shift', 'expected_attachment': 'attachment-one'})

    def subscribe(self):
        for report in self.daemon.keyboard.reports.values():
            report.StartNotify()

    async def test_wake_key_waits_for_the_phone_to_take_the_keyboard_and_not_after(self):
        from dbus_fast import Variant
        leds = next(o for o in self.daemon.keyboard._objects if getattr(o, 'on_write', None))
        self.phone(lambda: (self.subscribe(), leds.WriteValue(b'\x00', {'device': Variant('o', '/org/bluez/hci0/dev_AA')})),
                   after=.1)
        with self.assertLogs('ios-agent.hid', level='INFO') as logs:
            await self.wake()
        waited = self.sent[0] - self.registered_at
        self.assertGreater(waited, .05)  # not before the phone's LED write (.1 s after the keyboard was registered)
        self.assertLess(waited, 1)  # and not the whole limit
        self.assertIn('phone took the keyboard', ' '.join(logs.output))
        started = time.monotonic()
        await self.wake()  # the same keyboard, already taken: no wait
        self.assertLess(self.sent[1] - started, .1)
        self.daemon.bz.register_application.assert_awaited_once()

    async def test_a_phone_that_writes_no_leds_gets_the_key_after_the_fallback(self):
        self.phone(self.subscribe, after=0)  # it subscribed to every report, and wrote nothing
        with patch.object(le_hid, 'SUBSCRIBED_SETTLE_SECONDS', .2):
            await self.wake()
        self.assertGreaterEqual(self.sent[0] - self.registered_at, .2)
