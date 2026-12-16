import asyncio
from contextlib import nullcontext
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
import uuid

from airtap.charger.adapters import Frame
from airtap.charger.controls import ControlsService
from airtap.charger.phone_setup import PhoneSetupError
from airtap.charger.setup_protocol import SetupError, b64url, decrypt_jwe, derive_setup_key, encrypt_jwe
from airtap.tests.test_controls import Phone


class WakeAuthorizationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.phone, self.key, self.now = Phone(), bytes([17]) * 32, 1_800_000_000
        self.response_key = bytes([23]) * 32
        self.service = self.make_service()
        self.addAsyncCleanup(self.close_service)

    def make_service(self):
        return ControlsService('test-pi', self.key, self.phone, self.root / 'state',
            cancellation_dir=self.root / 'retired', clock=lambda: self.now, activity=lambda: nullcontext())

    async def close_service(self):
        if self.service:
            await self.service.close()

    async def packet(self, **changes):
        status = await self.service.status()
        value = {'v': 1, 'purpose': 'wake', 'deviceId': 'test-pi', 'userId': 'owner',
            'sessionId': str(uuid.uuid4()), 'mode': 'learn', 'attachmentId': self.phone.attachment,
            'requestId': str(uuid.uuid4()), 'challenge': status['preparationChallenge']['challenge'],
            'iat': self.now, 'exp': self.now + 10, 'responseKey': b64url(self.response_key)}
        value.update(changes)
        return encrypt_jwe(value, derive_setup_key(self.key), 'supercharger-controls+jwe').decode()

    async def terminal(self, packet):
        for _ in range(200):
            result = await self.service.wake(packet)
            if 'reply' in result:
                return result
            await asyncio.sleep(.001)
        self.fail('Wake did not finish')

    def result(self, response):
        return decrypt_jwe(response['reply'], self.response_key, 'supercharger-controls-result+jwe')['result']

    async def test_wake_rejects_caller_selected_keys_text_and_wrong_purpose(self):
        for extra in ({'key': 'space'}, {'text': 'private'}, {'purpose': 'prepare-controls'}, {'mode': 'admin'}):
            with self.subTest(extra=extra), self.assertRaises(SetupError):
                await self.service.wake(await self.packet(**extra))
        self.assertEqual(self.phone.wakes, 0)

    async def test_expired_wrong_key_and_old_attachment_challenges_never_send_a_key(self):
        expired = await self.packet()
        self.now += 11
        with self.assertRaises(SetupError):
            await self.service.wake(expired)
        packet = await self.packet()
        value = decrypt_jwe(packet, derive_setup_key(self.key), 'supercharger-controls+jwe')
        wrong_key = encrypt_jwe(value, bytes([1]) * 32, 'supercharger-controls+jwe').decode()
        with self.assertRaises(SetupError):
            await self.service.wake(wrong_key)
        self.phone.attachment = 'replacement'
        await self.service.status()
        value['attachmentId'] = self.phone.attachment
        with self.assertRaises(SetupError):
            await self.service.wake(encrypt_jwe(value, derive_setup_key(self.key), 'supercharger-controls+jwe').decode())
        self.assertEqual(self.phone.wakes, 0)

    async def test_cancel_before_wake_stays_cancelled_and_does_not_send_a_key(self):
        packet = await self.packet()
        await self.service.cancel(packet)
        self.assertEqual(self.result(await self.terminal(packet)), {'status': 'blocked', 'reason': 'cancelled'})
        self.assertEqual(self.phone.wakes, 0)

    async def test_active_cancel_is_accepted_for_wake_and_preserves_existing_controls(self):
        started = threading.Event()
        self.phone.ready = True
        def waiting(**kwargs):
            self.phone.wakes += 1
            started.set()
            while True:
                kwargs['ensure_authorized']()
                time.sleep(.001)
        self.phone.wake = waiting
        packet = await self.packet()
        await self.service.wake(packet)
        await asyncio.wait_for(asyncio.to_thread(started.wait), 1)
        await self.service.cancel(packet)
        self.assertEqual(self.result(await self.terminal(packet)), {'status': 'blocked', 'reason': 'cancelled'})
        self.assertEqual(self.phone.wakes, 1)
        self.assertTrue(self.phone.ready)

    async def test_durable_replay_and_untrusted_awake_result_cannot_repeat_or_claim_success(self):
        packet = await self.packet()
        complete = await self.terminal(packet)
        await self.service.close()
        self.service = self.make_service()
        self.assertEqual(await self.service.wake(packet), complete)
        self.assertEqual(self.phone.wakes, 1)
        self.phone.wake = lambda **_: {'status': 'awake', 'requiresFreshObservation': False}
        self.assertEqual(self.result(await self.terminal(await self.packet())),
                         {'status': 'blocked', 'reason': 'setup_unavailable'})

    async def test_shutdown_ends_active_wake_without_repeating_or_disabling_controls(self):
        started = threading.Event()
        self.phone.ready = True
        def waiting(**kwargs):
            self.phone.wakes += 1
            started.set()
            while True:
                kwargs['ensure_authorized']()
                time.sleep(.001)
        self.phone.wake = waiting
        packet = await self.packet()
        await self.service.wake(packet)
        await asyncio.wait_for(asyncio.to_thread(started.wait), 1)
        await self.service.close()
        self.service = self.make_service()
        self.assertEqual(self.result(await self.terminal(packet)), {'status': 'blocked', 'reason': 'cancelled'})
        self.assertEqual(self.phone.wakes, 1)
        self.assertTrue(self.phone.ready)


class WakeFreshFrameTests(unittest.TestCase):
    def test_pre_key_frame_never_proves_awake_and_wake_is_bounded(self):
        from airtap.tests.test_phone_wake import PhoneWakeTests
        fixture = PhoneWakeTests('test_no_fresh_frame_times_out_after_one_retry_without_changing_configuration')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        state = json.loads((fixture.config / 'phone-setup.json').read_text())
        marker = fixture.config / 'phone-prepared.json'
        marker.write_text(json.dumps({key: value for key, value in state.items() if key != 'complete'}))
        marker.chmod(0o600)
        before = (fixture.config / 'device.env').read_bytes()
        fixture.setup.capture = lambda *_: Frame(1206, 2622, source_timestamp=999.9)
        with self.assertRaises(PhoneSetupError):
            fixture.wake()
        self.assertEqual(len(fixture.keys), 2)
        self.assertEqual((fixture.config / 'device.env').read_bytes(), before)
        self.assertLessEqual(fixture.now, 1010.01)
        self.assertTrue(Path(fixture.keys[0]['input_scope']['cancelFile']).exists())
