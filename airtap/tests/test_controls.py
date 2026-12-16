import asyncio
from contextlib import contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import AsyncMock, patch

from airtap.charger.controls import ControlsService, RootControlsServer, permit_value
from airtap.charger.phone_setup import PhoneSetupError
from airtap.charger.setup_protocol import SetupError, b64url, decrypt_jwe, derive_setup_key, encrypt_jwe


class Phone:
    def __init__(self):
        self.attachment = 'test-attachment'
        self.calls = 0
        self.ready = False
        self.controls_state = None
        self.sequence = 0
        self.wakes = 0

    def current_attachment(self):
        return self.attachment

    def control_readiness(self):
        return {'connectionReady': True, 'controlsReady': self.ready, 'attachmentId': self.attachment}

    def snapshot(self):
        from airtap.tests.test_phone_status import sample
        from airtap.charger.phone_status import attachment_fingerprint
        self.sequence += 1
        state = self.controls_state or ('ready' if self.ready else 'pending')
        return sample(sequence=self.sequence, controlsState=state, attachmentId=attachment_fingerprint(self.attachment),
                      controlsReady=self.ready and state == 'ready')

    def prepare_controls(self, *, expected_attachment, ensure_authorized, remaining_seconds):
        ensure_authorized()
        assert expected_attachment == self.attachment
        assert remaining_seconds() > 0
        self.calls += 1
        self.ready = True
        return {'status': 'ready', 'calibration': 'reused', 'requiresFreshObservation': True}

    def disable_controls(self):
        self.ready = False

    def wake(self, *, expected_attachment, ensure_authorized, remaining_seconds):
        ensure_authorized(); assert expected_attachment == self.attachment
        self.wakes += 1
        return {'status':'awake','requiresFreshObservation':True}


class ControlsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.phone = Phone()
        self.key = bytes([17]) * 32
        self.now = 1800000000
        self.service = ControlsService('test-pi', self.key, self.phone, self.root / 'state',
            cancellation_dir=self.root / 'retired', clock=lambda: self.now,
            activity=lambda: nullcontext())
        self.addAsyncCleanup(self.service.close)
        self.response_key = bytes([23]) * 32

    async def permit(self, **changes):
        status = await self.service.status()
        value = {'v': 1, 'purpose': 'prepare-controls', 'deviceId': 'test-pi', 'userId': 'owner',
                 'sessionId': '10000000-0000-4000-8000-000000000001', 'mode': 'assist',
                 'attachmentId': self.phone.attachment, 'requestId': '20000000-0000-4000-8000-000000000002',
                 'challenge': status['preparationChallenge']['challenge'], 'iat': self.now,
                 'exp': self.now + 120, 'responseKey': b64url(self.response_key)}
        value.update(changes)
        return encrypt_jwe(value, derive_setup_key(self.key), 'supercharger-controls+jwe').decode()

    async def terminal(self, permit):
        for _ in range(100):
            result = await self.service.prepare(permit)
            if 'reply' in result:
                return result
            await asyncio.sleep(.001)
        self.fail('Root preparation did not finish')

    async def test_root_preparation_replies_are_encrypted_and_replays_never_repeat_work(self):
        permit = await self.permit()
        result = await self.terminal(permit)
        value = decrypt_jwe(result['reply'], self.response_key, 'supercharger-controls-result+jwe')
        self.assertEqual(value['result'], {'status': 'ready', 'calibration': 'reused', 'requiresFreshObservation': True})
        self.assertEqual(value['attachmentId'], 'test-attachment')
        self.assertEqual(await self.service.prepare(permit), result)
        self.assertEqual(self.phone.calls, 1)
        self.assertEqual((self.root / 'state/controls.sqlite').stat().st_mode & 0o777, 0o600)

    async def test_a_private_card_prepares_without_a_permit_and_no_other_card_does(self):
        self.assertEqual(await self.service.private_prepare(private=lambda: True), {'status': 'ready', 'calibration': 'reused'})
        self.assertEqual(self.phone.calls, 1)
        with self.assertRaises(SetupError):
            await self.service.private_prepare(private=lambda: False)
        self.assertEqual(self.phone.calls, 1)

    async def test_private_preparation_checks_for_a_touch_before_calibrating(self):
        self.phone.cancel_directory = self.root
        ident = "a" * 64
        (self.root / (ident + ".stop")).touch()
        result = await self.service.private_prepare(private=lambda: True, cancel_id=ident)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(self.phone.calls, 0)
        with self.assertRaises(SetupError):
            await self.service.private_prepare(private=lambda: True, cancel_id="../bad")

    async def test_observation_only_session_cannot_prepare_controls(self):
        with self.assertRaises(SetupError):
            await self.service.prepare(await self.permit(mode='learn'))
        self.assertEqual(self.phone.calls, 0)

    async def test_status_reads_preserve_challenge_until_its_deadline(self):
        now = [0]
        self.service.monotonic = lambda: now[0]
        packet = await self.permit()
        challenge = (await self.service.status())['preparationChallenge']
        for moment in (2, 30, 119):
            now[0] = moment
            self.assertEqual((await self.service.status())['preparationChallenge'], challenge)
        result = await self.terminal(packet)
        self.assertEqual(decrypt_jwe(result['reply'], self.response_key, 'supercharger-controls-result+jwe')['result']['status'], 'ready')
        self.assertNotEqual((await self.service.status())['preparationChallenge'], challenge)

    async def test_expired_or_changed_attachment_rotates_challenge_and_rejects_old_permit(self):
        now = [0]
        self.service.monotonic = lambda: now[0]
        packet = await self.permit()
        original = (await self.service.status())['preparationChallenge']
        now[0] = 120
        replacement = (await self.service.status())['preparationChallenge']
        self.assertNotEqual(replacement, original)
        with self.assertRaises(SetupError):
            await self.service.prepare(packet)
        packet = await self.permit()
        self.phone.attachment = 'different-attachment'
        self.assertNotEqual((await self.service.status())['preparationChallenge'], replacement)
        with self.assertRaises(SetupError):
            await self.service.prepare(packet)
        self.assertEqual(self.phone.calls, 0)

    async def test_accepted_preparation_uses_permit_lifetime_not_old_challenge_age(self):
        now = [0]
        self.service.monotonic = lambda: now[0]
        challenge = (await self.service.status())['preparationChallenge']['challenge']
        now[0] = 119
        started = threading.Event()
        finish = threading.Event()

        def prepare(**kwargs):
            self.phone.calls += 1
            started.set()
            finish.wait(1)
            kwargs['ensure_authorized']()
            return {'status': 'ready', 'calibration': 'measured', 'requiresFreshObservation': True}

        self.phone.prepare_controls = prepare
        packet = await self.permit(challenge=challenge)
        await self.service.prepare(packet)
        await asyncio.wait_for(asyncio.to_thread(started.wait), 1)
        now[0] = 125
        finish.set()
        result = await self.terminal(packet)
        self.assertEqual(decrypt_jwe(result['reply'], self.response_key, 'supercharger-controls-result+jwe')['result']['status'], 'ready')
        self.assertEqual(self.phone.calls, 1)

    async def test_failed_preparation_logs_only_an_allowlisted_reason(self):
        def fail(**kwargs):
            raise RuntimeError('private phone serial and token')
        self.phone.prepare_controls = fail
        with self.assertLogs('airtap.charger.controls', level='WARNING') as logs:
            result = await self.terminal(await self.permit())
        self.assertEqual(decrypt_jwe(result['reply'], self.response_key, 'supercharger-controls-result+jwe')['result']['reason'], 'setup_unavailable')
        self.assertIn('setup_unavailable', ''.join(logs.output))
        self.assertNotIn('private', ''.join(logs.output))

    async def test_wake_admits_a_bounded_capture_startup_window(self):
        packet = await self.permit(purpose='wake', exp=self.now+40)
        for _ in range(100):
            result = await self.service.wake(packet)
            if not result.get('pending'):
                break
            await asyncio.sleep(.001)
        self.assertEqual(self.phone.wakes, 1)

    async def test_wake_is_ten_second_scoped_and_replays_never_press_again(self):
        packet = await self.permit(purpose='wake', mode='learn', exp=self.now+10)
        for _ in range(100):
            result = await self.service.wake(packet)
            if 'reply' in result:break
            await asyncio.sleep(.001)
        self.assertEqual(decrypt_jwe(result['reply'], self.response_key, 'supercharger-controls-result+jwe')['result'],
                         {'status':'awake','requiresFreshObservation':True})
        self.assertEqual(await self.service.wake(packet), result)
        self.assertEqual(self.phone.wakes, 1)
        with self.assertRaises(SetupError):await self.service.prepare(packet)
        with self.assertRaises(SetupError):await self.service.wake(await self.permit(purpose='wake',exp=self.now+41))

    async def test_failed_wake_preserves_existing_input_and_calibration_state(self):
        self.phone.ready = True
        def fail(**kwargs):raise SetupError('capture_unavailable')
        self.phone.wake = fail
        packet = await self.permit(purpose='wake',exp=self.now+10)
        for _ in range(100):
            result = await self.service.wake(packet)
            if 'reply' in result:break
            await asyncio.sleep(.001)
        self.assertEqual(decrypt_jwe(result['reply'], self.response_key, 'supercharger-controls-result+jwe')['result'],
                         {'status':'blocked','reason':'capture_unavailable'})
        self.assertTrue(self.phone.ready)

    async def test_permit_issued_slightly_after_the_pi_clock_prepares_controls(self):
        result = await self.terminal(await self.permit(iat=self.now + 1, exp=self.now + 121))
        value = decrypt_jwe(result['reply'], self.response_key, 'supercharger-controls-result+jwe')
        self.assertEqual(value['result']['status'], 'ready')

    async def test_clock_skew_refuses_before_preparation_and_fresh_permission_works_after_sync(self):
        server_time = self.now + 200
        permit = await self.permit(iat=server_time, exp=server_time + 120)
        with self.assertRaises(SetupError) as error:
            await self.service.prepare(permit)
        self.assertEqual(error.exception.code, 'clock_not_ready')
        self.assertEqual(self.phone.calls, 0)
        self.now = server_time + 1
        await self.terminal(await self.permit())
        self.assertEqual(self.phone.calls, 1)

    async def test_expired_or_wrong_attachment_cannot_start_preparation(self):
        for changes in ({'exp': self.now}, {'iat': self.now + 6, 'exp': self.now + 126},
                        {'attachmentId': 'other'}, {'deviceId': 'other'}):
            with self.subTest(changes=changes), self.assertRaises(SetupError):
                await self.service.prepare(await self.permit(**changes))
        self.assertEqual(self.phone.calls, 0)

    async def test_challenge_is_bound_to_the_attachment_that_requested_it(self):
        packet = await self.permit()
        value = permit_value(packet, derive_setup_key(self.key))
        self.phone.attachment = 'replacement'
        value['attachmentId'] = self.phone.attachment
        packet = encrypt_jwe(value, derive_setup_key(self.key), 'supercharger-controls+jwe').decode()
        with self.assertRaises(SetupError):
            await self.service.prepare(packet)
        self.assertEqual(self.phone.calls, 0)

    async def test_runtime_key_or_conflicting_replay_cannot_authorize_preparation(self):
        packet = await self.permit()
        value = permit_value(packet, derive_setup_key(self.key))
        wrong = encrypt_jwe(value, bytes([99]) * 32, 'supercharger-controls+jwe').decode()
        with self.assertRaises(SetupError):
            await self.service.prepare(wrong)
        await self.terminal(packet)
        value['responseKey'] = b64url(bytes([24]) * 32)
        conflict = encrypt_jwe(value, derive_setup_key(self.key), 'supercharger-controls+jwe').decode()
        with self.assertRaises(SetupError):
            await self.service.prepare(conflict)
        self.assertEqual(self.phone.calls, 1)

    async def test_local_socket_exposes_only_fixed_operations_to_the_runtime_peer(self):
        path = self.root / 'run/controls.sock'
        server = RootControlsServer(self.service, path, owner_uid=os.geteuid(), runtime_uid=os.geteuid(),
                                    runtime_gid=os.getgid(), peer_uid=lambda writer: os.geteuid())
        await server.start()
        self.addAsyncCleanup(server.close)

        async def request(value):
            reader, writer = await asyncio.open_unix_connection(path)
            writer.write(json.dumps(value).encode() + b'\n'); await writer.drain()
            response = json.loads(await reader.readline())
            writer.close(); await writer.wait_closed()
            return response

        self.assertTrue((await request({'operation': 'status'}))['connectionReady'])
        self.assertEqual(await request({'operation': 'shell', 'command': 'bad'}), {'error': 'not_authorized'})
        self.assertEqual(await request({'operation': 'sync-clock', 'time': 1}), {'error': 'not_authorized'})
        with patch('airtap.charger.controls.asyncio.create_subprocess_exec', new_callable=AsyncMock) as spawn:
            spawn.return_value.wait = AsyncMock(return_value=0)
            self.assertEqual(await request({'operation': 'sync-clock'}), {'clockSyncRequested': True})
            self.assertEqual(await request({'operation': 'sync-clock'}), {'clockSyncRequested': False})
            spawn.assert_awaited_once_with(
                'systemctl', '--no-block', 'try-restart', 'systemd-timesyncd.service',
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        # Forgetting a phone: by its id only, and never while setup or an update holds the charger.
        forgotten = []
        self.phone.forget = forgotten.append
        self.assertEqual(await request({'operation': 'forget-phone', 'phoneId': 'a' * 64}), {'forgotten': True})
        self.assertEqual(await request({'operation': 'forget-phone', 'phoneId': '../../etc'}), {'error': 'not_authorized'})
        self.assertEqual(await request({'operation': 'forget-phone', 'phoneId': 'a' * 64, 'path': '/'}), {'error': 'not_authorized'})

        @contextmanager
        def busy():
            raise SetupError('busy')
            yield

        self.service.activity = busy
        self.assertEqual(await request({'operation': 'forget-phone', 'phoneId': 'b' * 64}), {'error': 'not_authorized'})
        self.phone.forget = lambda item: (_ for _ in ()).throw(PhoneSetupError('bluetooth_not_ready', 'retry'))
        self.service.activity = lambda: nullcontext()
        self.assertEqual(await request({'operation': 'forget-phone', 'phoneId': 'b' * 64}), {'error': 'setup_unavailable'})
        self.assertEqual(forgotten, ['a' * 64])
        self.assertEqual(path.stat().st_mode & 0o777, 0o660)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o750)

    async def test_cancellation_stops_active_preparation_and_replay_stays_cancelled(self):
        started = threading.Event()

        def waiting(**kwargs):
            self.phone.calls += 1
            started.set()
            while True:
                kwargs['ensure_authorized']()
                time.sleep(.001)

        self.phone.prepare_controls = waiting
        permit = await self.permit()
        self.assertEqual(await self.service.prepare(permit), {'pending': True})
        await asyncio.wait_for(asyncio.to_thread(started.wait), 1)
        self.assertEqual(await self.service.cancel(permit), {'cancelled': True})
        result = await self.terminal(permit)
        self.assertEqual(decrypt_jwe(result['reply'], self.response_key, 'supercharger-controls-result+jwe')['result'],
                         {'status': 'blocked', 'reason': 'cancelled'})
        self.assertEqual(self.phone.calls, 1)
        self.assertFalse(self.phone.ready)

    async def test_active_preparation_has_consistent_not_ready_status_even_when_reusing(self):
        from airtap.charger.controls_client import preparation_status
        started = threading.Event()
        self.phone.ready = True
        def waiting(**kwargs):
            started.set()
            while True:
                kwargs['ensure_authorized']()
                time.sleep(.001)
        self.phone.prepare_controls = waiting
        permit = await self.permit()
        await self.service.prepare(permit)
        await asyncio.wait_for(asyncio.to_thread(started.wait), 1)
        status = preparation_status(await self.service.status())
        self.assertEqual(status['controlsState'], 'preparing')
        self.assertFalse(status['controlsReady'])
        self.assertTrue(status['connectionReady'])
        await self.service.cancel(permit)

    async def test_cancel_before_prepare_prevents_a_delayed_request_from_running(self):
        permit = await self.permit()
        self.assertEqual(await self.service.cancel(permit), {'cancelled': True})
        result = await self.terminal(permit)
        self.assertEqual(decrypt_jwe(result['reply'], self.response_key, 'supercharger-controls-result+jwe')['result'],
                         {'status': 'blocked', 'reason': 'cancelled'})
        self.assertEqual(self.phone.calls, 0)

    async def test_busy_setup_does_not_change_another_operations_input_state(self):
        @contextmanager
        def busy():
            raise SetupError('busy')
            yield

        self.phone.ready = True
        self.service.activity = busy
        result = await self.terminal(await self.permit())
        self.assertEqual(decrypt_jwe(result['reply'], self.response_key, 'supercharger-controls-result+jwe')['result']['status'], 'blocked')
        self.assertTrue(self.phone.ready)
        self.assertEqual(self.phone.calls, 0)

    async def test_session_retirement_and_usb_replacement_stop_active_preparation(self):
        for reason in ('cancelled', 'phone_changed'):
            with self.subTest(reason=reason):
                started = threading.Event()

                def waiting(**kwargs):
                    started.set()
                    while True:
                        kwargs['ensure_authorized']()
                        time.sleep(.001)

                self.phone.prepare_controls = waiting
                permit = await self.permit(requestId=str(uuid.uuid4()))
                await self.service.prepare(permit)
                await asyncio.wait_for(asyncio.to_thread(started.wait), 1)
                if reason == 'cancelled':
                    self.service.cancellation_dir.mkdir()
                    (self.service.cancellation_dir / (hashlib.sha256(b'10000000-0000-4000-8000-000000000001').hexdigest() + '.stop')).touch()
                else:
                    self.phone.attachment = 'replacement'
                result = await self.terminal(permit)
                self.assertEqual(decrypt_jwe(result['reply'], self.response_key, 'supercharger-controls-result+jwe')['result']['reason'], reason)
                if reason == 'cancelled':
                    for path in self.service.cancellation_dir.iterdir(): path.unlink()

    async def test_result_survives_restart_and_expiry_without_repeating_preparation(self):
        permit = await self.permit()
        result = await self.terminal(permit)
        await self.service.close()
        self.now += 300
        self.service = ControlsService('test-pi', self.key, self.phone, self.root / 'state',
            cancellation_dir=self.root / 'retired', clock=lambda: self.now, activity=lambda: nullcontext())
        self.addAsyncCleanup(self.service.close)
        self.assertEqual(await self.service.prepare(permit), result)
        self.assertEqual(self.phone.calls, 1)

    async def test_monotonic_deadline_stops_preparation_after_acceptance(self):
        clock = [0]
        self.service.monotonic = lambda: clock[0]
        started = threading.Event()

        def waiting(**kwargs):
            started.set()
            while True:
                kwargs['ensure_authorized']()
                time.sleep(.001)

        self.phone.prepare_controls = waiting
        permit = await self.permit()
        await self.service.prepare(permit)
        await asyncio.wait_for(asyncio.to_thread(started.wait), 1)
        clock[0] = 121
        result = await self.terminal(permit)
        self.assertEqual(decrypt_jwe(result['reply'], self.response_key, 'supercharger-controls-result+jwe')['result'],
                         {'status': 'blocked', 'reason': 'authorization_expired'})

    async def test_cancelled_async_worker_waits_for_physical_worker_cleanup(self):
        started, stopped = threading.Event(), threading.Event()

        def waiting(**kwargs):
            started.set()
            try:
                while True:
                    kwargs['ensure_authorized']()
                    time.sleep(.001)
            finally:
                stopped.set()

        self.phone.prepare_controls = waiting
        permit = await self.permit()
        await self.service.prepare(permit)
        await asyncio.wait_for(asyncio.to_thread(started.wait), 1)
        self.service.active[3].cancel()
        await asyncio.sleep(.01)
        self.assertTrue(stopped.is_set())
        result = await self.terminal(permit)
        self.assertEqual(decrypt_jwe(result['reply'], self.response_key, 'supercharger-controls-result+jwe')['result']['reason'], 'cancelled')

    async def test_daemon_shutdown_waits_for_preparation_to_stop(self):
        started, stopped = threading.Event(), threading.Event()

        def waiting(**kwargs):
            started.set()
            try:
                while True:
                    kwargs['ensure_authorized']()
                    time.sleep(.001)
            finally:
                stopped.set()

        self.phone.prepare_controls = waiting
        await self.service.prepare(await self.permit())
        await asyncio.wait_for(asyncio.to_thread(started.wait), 1)
        await asyncio.wait_for(self.service.close(), 1)
        self.assertTrue(stopped.is_set())
        self.assertFalse(self.phone.ready)

    async def test_killed_root_process_replays_failure_without_repeating_work(self):
        state = self.root / 'crashed'
        source = '''
import asyncio,json,sys,time
from contextlib import nullcontext
from pathlib import Path
from airtap.charger.controls import ControlsService
from airtap.charger.setup_protocol import b64url,derive_setup_key,encrypt_jwe
class Phone:
 def current_attachment(self):return 'test-attachment'
 def control_readiness(self):return {'connectionReady':True,'controlsReady':False,'attachmentId':'test-attachment'}
 def snapshot(self):
  from airtap.tests.test_phone_status import sample
  from airtap.charger.phone_status import attachment_fingerprint
  return sample(attachmentId=attachment_fingerprint('test-attachment'))
 def prepare_controls(self,**kwargs):
  while True:kwargs['ensure_authorized']();time.sleep(.01)
async def main():
 s=ControlsService('test-pi',bytes([17])*32,Phone(),Path(sys.argv[1]),clock=lambda:1800000000,activity=lambda:nullcontext())
 status=await s.status()
 v={'v':1,'purpose':'prepare-controls','deviceId':'test-pi','userId':'owner','sessionId':'10000000-0000-4000-8000-000000000001','mode':'assist','attachmentId':'test-attachment','requestId':'20000000-0000-4000-8000-000000000002','challenge':status['preparationChallenge']['challenge'],'iat':1800000000,'exp':1800000120,'responseKey':b64url(bytes([23])*32)}
 packet=encrypt_jwe(v,derive_setup_key(bytes([17])*32),'supercharger-controls+jwe').decode()
 await s.prepare(packet)
 print(packet,flush=True)
 await asyncio.sleep(100)
asyncio.run(main())
'''
        process = subprocess.Popen([sys.executable, '-B', '-c', source, str(state)], cwd=Path(__file__).parents[2],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            packet = (await asyncio.wait_for(asyncio.to_thread(process.stdout.readline), 3)).strip()
            self.assertTrue(packet)
        finally:
            process.kill(); process.wait(timeout=3)
            process.stdout.close(); process.stderr.close()
        recovered = ControlsService('test-pi', self.key, self.phone, state, clock=lambda: self.now,
                                    cancellation_dir=self.root / 'retired', activity=lambda: nullcontext())
        self.addAsyncCleanup(recovered.close)
        result = await recovered.prepare(packet)
        self.assertEqual(decrypt_jwe(result['reply'], self.response_key, 'supercharger-controls-result+jwe')['result'],
                         {'status': 'blocked', 'reason': 'setup_unavailable'})
        self.assertEqual(self.phone.calls, 0)

    async def test_the_runtime_peer_can_read_redacted_diagnostics_and_choose_only_the_minutes(self):
        from airtap.charger.controls_client import ControlsClient, ControlsUnavailable
        path = self.root / 'run/controls.sock'
        asked, release = [], threading.Event()
        release.set()

        def collect(minutes):
            asked.append(minutes)
            release.wait(2)
            return {'journal': {'airtap-hid': ['HID connected to <mac:…9B:7E> ' + 'x' * 200] * 150}, 'pairedDevices': 1, 'update': None}
        server = RootControlsServer(self.service, path, owner_uid=os.geteuid(), runtime_uid=os.geteuid(),
                                    runtime_gid=os.getgid(), peer_uid=lambda writer: os.geteuid(), diagnostics=collect)
        await server.start()
        self.addAsyncCleanup(server.close)
        client = ControlsClient(path, owner=os.geteuid(), peer_check=lambda connection, owner: None)
        # Larger than every other answer on this socket, and still one line.
        answer = await asyncio.to_thread(client.diagnostics, 45)
        self.assertEqual((asked, answer['pairedDevices'], len(answer['journal']['airtap-hid'])), ([45], 1, 150))
        with self.assertLogs('airtap.charger.controls', level='WARNING'):
            for bad in ({'operation': 'diagnostics'}, {'operation': 'diagnostics', 'minutes': 0},
                        {'operation': 'diagnostics', 'minutes': '30'}, {'operation': 'diagnostics', 'minutes': 30, 'units': ['sshd']}):
                with self.subTest(bad=bad):
                    self.assertEqual(await asyncio.to_thread(client._exchange, bad), {'error': 'not_authorized'})
            self.assertEqual(asked, [45])
            # One at a time: a second request while the first reads is refused, not queued behind it.
            release.clear()
            first = asyncio.create_task(asyncio.to_thread(client.diagnostics, 30))
            while len(asked) < 2:
                await asyncio.sleep(0.01)
            with self.assertRaises(ControlsUnavailable):
                await asyncio.to_thread(client.diagnostics, 30)
            release.set()
            self.assertEqual((await first)['pairedDevices'], 1)
        self.assertEqual(asked, [45, 30])
        # Setup's own status is answered as before.
        self.assertTrue((await asyncio.to_thread(client._exchange, {'operation': 'status'}))['connectionReady'])
