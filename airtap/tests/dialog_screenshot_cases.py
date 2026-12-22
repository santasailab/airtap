"""One permission screenshot on the current task screen and a single tap back on that screen."""
import base64
import hmac
import io
import json
import secrets
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw, PngImagePlugin

from device.hardware.ios_agent.hid_client import input_scope
from device.supercharger_device.adapters import Frame
from device.supercharger_device.cloud_link import CloudLink, CloudLinkError, LinkJournal, validate_response
from device.supercharger_device.grants import GrantedRuntime, GrantDenied, GrantVerifier
from device.supercharger_device.runtime import DeviceRuntime, InvalidRequest


# A fresh test key exercises the installed grant verifier without any device credentials.
TOKEN = secrets.token_hex(24)
SESSION = {'id': 'session-a', 'userId': 'user-a', 'mode': 'assist'}


def sign_claims(claims):
    def encode(data):
        return base64.urlsafe_b64encode(data).rstrip(b'=').decode()
    message = '.'.join(encode(json.dumps(item).encode()) for item in ({'alg': 'HS256', 'typ': 'JWT'}, claims))
    key = GrantVerifier(TOKEN, 'pi-a').key
    return message + '.' + encode(hmac.digest(key, message.encode(), 'sha256'))


def claims(session=SESSION, **changes):
    value = {'iss': 'supercharger', 'aud': 'pi-a', 'userId': session['userId'], 'sessionId': session['id'],
             'attachmentId': 'attachment-a', 'mode': session['mode'], 'iat': 1000, 'exp': 1060}
    return dict(value, **changes)


def command(observation, command_id='command-a'):
    return {'commandId': command_id, 'sessionId': SESSION['id'], 'expectedObservationId': observation['id'],
            'action': {'kind': 'tap', 'x': 1, 'y': 2, 'direction': None, 'amount': None,
                       'text': None, 'key': None, 'milliseconds': None}}


class FakeTransport:
    device_id = 'pi-a'
    token = TOKEN

    def __init__(self):
        self.replies = []
        self.requests = []

    def post(self, path, body):
        self.requests.append((path, body))
        response = self.replies.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


def picture(background='#212121', dialog=False, size=(200, 420)):
    pixels = Image.new('RGB', size, background)
    if dialog:
        ImageDraw.Draw(pixels).rectangle((25, 60, 175, 360), fill='white')
    data = io.BytesIO()
    info = PngImagePlugin.PngInfo()
    info.add_text('Comment', 'must-stay-on-phone')
    pixels.save(data, format='PNG', pnginfo=info)
    return data.getvalue()


class DialogTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.now = 1001
        self.attachment = 'attachment-a'
        self.hardware = Mock()
        self.hardware.capture.return_value = Frame(200, 420, picture(), attachment_id=self.attachment)
        self.reader = Mock(has_screenshot_api=True)
        self.reader.capture_png.side_effect = self.capture
        self.device = DeviceRuntime(self.hardware, self.hardware, self.root, clock=lambda: self.now)
        self.addCleanup(self.device.close)
        self.granted = GrantedRuntime(self.device, GrantVerifier(TOKEN, 'pi-a', clock=lambda: self.now),
                                      lambda: self.attachment, self.root, phone_apps=self.reader)
        self.addCleanup(self.granted.close)
        self.grant = sign_claims(claims())
        self.live = self.granted.observe(SESSION, self.grant)
        self.scope = {'observationId': self.live['id'], 'phoneId': 'a' * 64}
        self.permit = sign_claims(claims(exp=1030, dialogScreenshot=self.scope))

    def capture(self, phone, trigger, check):
        self.assertEqual(phone, 'a' * 64)
        self.assertEqual(input_scope.get()['expiresAt'], 1030)
        trigger()
        check()
        return picture(dialog=True)

    def take(self):
        return self.granted.dialog_screenshot(SESSION, self.permit, self.live['id'])

    def test_fresh_picture_is_actionable_once_on_an_unchanged_mirror(self):
        result = self.take()
        self.assertNotEqual(result['id'], self.live['id'])
        self.assertEqual((result['width'], result['height']), (200, 420))
        jpeg = base64.b64decode(result['image']['dataBase64'])
        self.assertNotIn(b'must-stay-on-phone', jpeg)
        with Image.open(io.BytesIO(jpeg)) as image:
            self.assertEqual(image.format, 'JPEG')
            self.assertGreater(image.getpixel((100, 200))[0], 245)
        self.hardware.trigger_screenshot.assert_called_once()
        self.hardware.execute.assert_not_called()
        with self.assertRaises(GrantDenied):
            self.take()
        with self.assertRaises(GrantDenied):
            self.granted.execute(command(self.live), SESSION, self.grant)
        tap = command(result)
        tap['action'].update(x=100, y=320)
        self.assertEqual(self.granted.execute(tap, SESSION, self.grant)['status'], 'executed')
        self.assertEqual(self.granted.execute(tap, SESSION, self.grant)['status'], 'executed')
        self.hardware.execute.assert_called_once()

    def test_no_regular_grant_wrong_screen_long_grant_or_background_access(self):
        attempts = [self.grant, sign_claims(claims(dialogScreenshot=self.scope))]
        for key, value in (('observationId', 'elsewhere'), ('phoneId', ''), ('path', '/DCIM')):
            attempts.append(sign_claims(claims(exp=1030, dialogScreenshot={**self.scope, key: value})))
        for permission in attempts:
            with self.assertRaises(GrantDenied):
                self.granted.dialog_screenshot(SESSION, permission, self.live['id'])
        for mode in ('explore', 'learn'):
            other = dict(SESSION, mode=mode)
            permit = sign_claims(claims(other, exp=1030, dialogScreenshot=self.scope))
            with self.assertRaises(GrantDenied):
                self.granted.dialog_screenshot(other, permit, self.live['id'])
        with self.assertRaises(GrantDenied):
            self.granted.observe(SESSION, self.permit)
        self.reader.capture_png.assert_not_called()

    def test_a_new_look_retires_the_granted_screen(self):
        self.granted.observe(SESSION, self.grant)
        with self.assertRaises(InvalidRequest):
            self.take()
        self.reader.capture_png.assert_not_called()

    def test_withheld_picture_cannot_be_recovered_as_a_screenshot(self):
        with patch.object(self.device, '_private_withheld', return_value=True):
            screen = self.granted.observe(SESSION, self.grant)
        self.assertEqual(screen['withheld'], 'private')
        grant = sign_claims(claims(exp=1030, dialogScreenshot={**self.scope, 'observationId': screen['id']}))
        with self.assertRaises(InvalidRequest):
            self.granted.dialog_screenshot(SESSION, grant, screen['id'])
        self.reader.capture_png.assert_not_called()

    def test_unplug_during_preparation_stops_before_key(self):
        def unplug(phone, trigger, check):
            self.attachment = None
            trigger()
        self.reader.capture_png.side_effect = unplug
        with self.assertRaises(GrantDenied):
            self.take()
        self.hardware.trigger_screenshot.assert_not_called()

    def test_unrelated_or_wrong_size_png_is_not_exposed(self):
        for wrong in (picture('red'), picture(size=(420, 200))):
            self.live = self.granted.observe(SESSION, self.grant)
            self.permit = sign_claims(claims(exp=1030, dialogScreenshot={**self.scope, 'observationId': self.live['id']}))
            self.reader.capture_png.side_effect = lambda phone, trigger, check: (trigger(), wrong)[1]
            with self.assertRaises(InvalidRequest):
                self.take()
        self.hardware.execute.assert_not_called()

    def test_screenshot_tap_uses_the_normal_screen_guard_setting(self):
        result = self.take()
        self.hardware.capture.return_value = Frame(200, 420, picture('#484848'), attachment_id=self.attachment)
        with patch.dict('os.environ', SUPERCHARGER_SCREEN_GUARD='off'):
            self.assertEqual(self.granted.execute(command(result), SESSION, self.grant)['status'], 'executed')
            second = command(result, command_id='another-tap')
            self.assertEqual(self.granted.execute(second, SESSION, self.grant)['status'], 'rejected')
        self.hardware.execute.assert_called_once()

    def test_opted_in_screen_guard_still_applies_to_screenshot_taps(self):
        result = self.take()
        self.hardware.capture.return_value = Frame(200, 420, picture('#484848'), attachment_id=self.attachment)
        with patch.dict('os.environ', SUPERCHARGER_SCREEN_GUARD='all'):
            self.assertEqual(self.granted.execute(command(result), SESSION, self.grant)['status'], 'rejected')
        self.hardware.execute.assert_not_called()

    def test_screenshot_tap_still_requires_the_same_attachment(self):
        result = self.take()
        self.hardware.capture.return_value = Frame(200, 420, picture(), attachment_id='attachment-b')
        with patch.dict('os.environ', SUPERCHARGER_SCREEN_GUARD='off'):
            self.assertEqual(self.granted.execute(command(result), SESSION, self.grant)['status'], 'rejected')
        self.hardware.execute.assert_not_called()

    def test_screenshot_that_expires_during_preflight_cannot_be_tapped(self):
        result = self.take()

        def slow_capture():
            self.now += 31
            return self.hardware.capture.return_value

        self.hardware.capture.side_effect = slow_capture
        with patch.dict('os.environ', SUPERCHARGER_SCREEN_GUARD='off'):
            self.assertEqual(self.granted.execute(command(result), SESSION, self.grant)['status'], 'rejected')
        self.hardware.execute.assert_not_called()

    def test_tap_run_is_rejected(self):
        tap = command(self.take())
        tap['then'] = [tap['action']]
        self.assertEqual(self.granted.execute(tap, SESSION, self.grant)['status'], 'rejected')
        self.hardware.execute.assert_not_called()

    def test_expired_screenshot_is_rejected(self):
        tap = command(self.take())
        self.now += 31
        self.assertEqual(self.granted.execute(tap, SESSION, self.grant)['status'], 'rejected')
        self.hardware.execute.assert_not_called()

    def test_cloud_delivery_never_writes_the_picture_to_the_outbox_or_watcher(self):
        transport = FakeTransport()
        link = CloudLink(transport, self.granted, self.root)
        try:
            ask = {'requestId': 'test', 'operation': 'dialog-screenshot', 'session': SESSION,
                   'grant': self.permit, 'payload': {'observationId': self.live['id']}}
            with self.assertRaises(CloudLinkError):
                validate_response(dict(ask, payload={**ask['payload'], 'folder': '/DCIM'}))
            transport.replies = [ask, {'idle': True}]
            with patch.object(link, '_watch_screen') as watch:
                link.poll_once(background=True)
                self.assertIn('dialog-screenshot', transport.requests[0][1]['capabilities'])
                link._worker.join(timeout=5)
                link.poll_once()
                watch.assert_not_called()
            result = link.journal.pending()['result']
            protected = result['image']['dataBase64'].encode()
            for path in self.root.glob('cloud-link.sqlite*'):
                self.assertNotIn(protected, path.read_bytes())
        finally:
            link.close()
        restarted = LinkJournal(self.root, TOKEN)
        self.addCleanup(restarted.close)
        self.assertIn('error', restarted.pending())
        self.assertFalse(restarted.begin(ask))
        self.hardware.trigger_screenshot.assert_called_once()

    def test_old_server_can_still_connect_without_the_capability(self):
        from device.supercharger_device.cloud_link import CloudLinkHTTPError
        transport = FakeTransport()
        link = CloudLink(transport, self.granted, self.root)
        self.addCleanup(link.close)
        # Each word an older server does not know costs it one refusal, the newest first.
        transport.replies = [CloudLinkHTTPError(400), CloudLinkHTTPError(400), {'idle': True}]
        link.poll_once()
        first, second, accepted = (body['capabilities'] for _, body in transport.requests)
        self.assertLessEqual({'flick', 'dialog-screenshot'}, set(first))
        self.assertEqual([cap for cap in first if cap != 'flick'], second)
        self.assertEqual([cap for cap in second if cap != 'dialog-screenshot'], accepted)
        self.assertIn('observe', accepted)
