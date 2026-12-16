import os
from pathlib import Path
import socket
import tempfile
import unittest

from airtap.charger.controls_client import ControlsClient, ControlsUnavailable, preparation_status


def status(ready=False):
    from airtap.tests.test_phone_status import sample
    return {'connectionReady': True, 'controlsReady': ready,
            'controlsState': 'ready' if ready else 'pending',
            'phoneStatus': sample(controlsReady=ready, controlsState='ready' if ready else 'pending'),
            'preparationChallenge': {'v': 1, 'challenge': 'A' * 43}}


class ScriptedClient(ControlsClient):
    def __init__(self, replies, timeout=1):
        self.now, self.calls, self.replies = 0, [], list(replies)
        super().__init__(clock=lambda: self.now, sleep=self.advance, timeout=timeout)

    def advance(self, seconds):
        self.now += seconds

    def _exchange(self, value, timeout=5):
        self.calls.append(value)
        if value['operation'] == 'cancel-controls':
            return {'cancelled': True}
        return self.replies.pop(0)


class ControlsClientTests(unittest.TestCase):
    def test_pending_preparation_forwards_only_the_encrypted_reply(self):
        client = ScriptedClient([{'pending': True}, {'reply': 'opaque.encrypted.reply'}])
        checks = []
        self.assertEqual(client.prepare('sealed-permit', lambda: checks.append(True)),
                         {'reply': 'opaque.encrypted.reply'})
        self.assertEqual([item['operation'] for item in client.calls], ['prepare-controls'] * 2)
        self.assertTrue(all(item['permit'] == 'sealed-permit' for item in client.calls))
        self.assertEqual(len(checks), 4)

    def test_wake_polls_the_same_permit_and_never_interprets_reply(self):
        client=ScriptedClient([{'pending':True},{'reply':'opaque.wake.reply'}])
        self.assertEqual(client.wake('sealed-wake',lambda:None),{'reply':'opaque.wake.reply'})
        self.assertEqual(client.calls,[{'operation':'wake','permit':'sealed-wake'}]*2)

    def test_wake_waits_for_capture_startup_before_its_authenticated_result(self):
        client = ScriptedClient([{'pending': True}] * 100 + [{'reply': 'opaque.wake.reply'}], timeout=50)
        self.assertEqual(client.wake('sealed-wake', lambda: None), {'reply': 'opaque.wake.reply'})
        self.assertGreater(client.now, 15)
        self.assertLess(client.now, 45)

    def test_forget_is_done_only_on_roots_own_word(self):
        client = ScriptedClient([{'forgotten': True}, {'error': 'setup_unavailable'}, {'forgotten': True, 'extra': 1}])
        self.assertEqual([client.forget('a' * 64) for _ in range(3)], [True, False, False])
        self.assertEqual(client.calls[0], {'operation': 'forget-phone', 'phoneId': 'a' * 64})
        self.assertFalse(ControlsClient(Path('/nonexistent/controls.sock')).forget('a' * 64))  # root setup is not running

    def test_plaintext_success_is_rejected_and_cancels_the_same_permit(self):
        client = ScriptedClient([{'status': 'ready', 'controlsReady': True}])
        with self.assertRaises(ControlsUnavailable):
            client.prepare('sealed-permit', lambda: None)
        self.assertEqual(client.calls[-1], {'operation': 'cancel-controls', 'permit': 'sealed-permit'})

    def test_only_explicit_refusal_before_acceptance_can_be_retried(self):
        for reason in ('not_authorized', 'authorization_expired'):
            with self.subTest(reason=reason):
                client = ScriptedClient([{'error': reason}])
                with self.assertRaises(ControlsUnavailable) as failure:
                    client.prepare('sealed-permit', lambda: None)
                self.assertEqual(getattr(failure.exception, 'reason', None), reason)
        for replies in ([{'pending': True}, {'error': 'authorization_expired'}],
                        [{'error': 'setup_unavailable'}],
                        [{'error': ['not_authorized']}],
                        [{'error': 'not_authorized', 'detail': 'private'}]):
            with self.subTest(replies=replies):
                client = ScriptedClient(replies)
                with self.assertRaises(ControlsUnavailable) as failure:
                    client.prepare('sealed-permit', lambda: None)
                self.assertIsNone(getattr(failure.exception, 'reason', None))

    def test_timeout_and_revocation_stop_pending_preparation(self):
        client = ScriptedClient([{'pending': True}] * 4, timeout=0.5)
        with self.assertRaises(ControlsUnavailable):
            client.prepare('sealed-permit', lambda: None)
        self.assertEqual(client.calls[-1]['operation'], 'cancel-controls')
        client = ScriptedClient([{'pending': True}])
        def authorized():
            if client.now:
                raise RuntimeError('permission ended')
        with self.assertRaisesRegex(RuntimeError, 'permission ended'):
            client.prepare('sealed-permit', authorized)
        self.assertEqual(client.calls[-1]['operation'], 'cancel-controls')

    def test_readiness_requires_typed_fields_and_a_bounded_challenge(self):
        self.assertEqual(preparation_status(status()), status())
        for bad in ({**status(), 'controlsReady': 'true'}, {**status(), 'controlsState': 'other'},
                    {**status(), 'controlsState': []},
                    {**status(), 'preparationChallenge': {'v': True, 'challenge': 'A' * 43}},
                    {**status(), 'controlsReady': True}, {**status(), 'extra': 'not allowed'}):
            with self.subTest(bad=bad), self.assertRaises(ControlsUnavailable):
                preparation_status(bad)

    def test_stale_or_conflicting_snapshot_cannot_enable_runtime_input(self):
        from airtap.tests.test_phone_status import sample
        for snapshot in (sample(ageMs=10_000), sample(reason='phone_disconnected'),
                         sample(sequence=2**53), sample(attachmentId='raw-phone-serial')):
            with self.subTest(snapshot=snapshot), self.assertRaises(ControlsUnavailable):
                preparation_status({**status(), 'phoneStatus': snapshot})

    def test_socket_delay_is_included_in_snapshot_age(self):
        client = ScriptedClient([])
        def delayed(value, timeout=5):
            client.now += 3
            return status()
        client._exchange = delayed
        self.assertEqual(client.status()['phoneStatus']['ageMs'], 3000)
        def expired(value, timeout=5):
            client.now += 11
            return status()
        client._exchange = expired
        with self.assertRaises(ControlsUnavailable):
            client.status()

    def test_untrusted_socket_permissions_are_rejected_before_connecting(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            root.chmod(0o750)
            path = root / 'controls.sock'
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(str(path))
                path.chmod(0o666)
                client = ControlsClient(path, owner=os.getuid())
                with self.assertRaisesRegex(ControlsUnavailable, 'not trusted'):
                    client.status()

