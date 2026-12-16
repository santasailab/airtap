"""First-boot HTTP and USB proof tests, executed in a clean export."""
import http.client
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from device.supercharger_device import browser_setup as browser, local_page, welcome
from device.supercharger_device.phone_setup import Attachment, PhoneSetup, PhoneSetupError, calibrate_bounded

SECRET = 'X' * 43


class LocalServer(unittest.TestCase):
    def test_clean_card_can_start_and_retire_a_local_calibration(self):
        # No installer-created directories or hosted grant service on a fresh local card.
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder).resolve() / 'state'
            cmd = ('from device.supercharger_device.local_mcp import run; '
                   'import sys; run("simulation", sys.argv[1], host="127.0.0.1", port=0)')
            with subprocess.Popen([sys.executable, '-B', '-c', cmd, str(state)]) as server:
                try:
                    deadline = time.monotonic() + 10
                    while not (state / 'private-mcp-secret').exists():
                        self.assertIsNone(server.poll(), 'local server exited before setup')
                        self.assertLess(time.monotonic(), deadline, 'local server did not start')
                        time.sleep(0.02)
                    directory = state / 'permissions' / 'retired'
                    child = Mock(returncode=0, pid=12345)
                    child.poll.return_value = 0
                    calibrate_bounded(cancel_directory=directory, popen=Mock(return_value=child),
                                      kill_group=Mock(), stop_hid=Mock())
                    self.assertEqual(len(list(directory.glob('*.stop'))), 1)
                    for path in (directory.parent, directory):
                        self.assertEqual(path.stat().st_mode & 0o777, 0o700)
                finally:
                    server.terminate()


class Portal(unittest.TestCase):
    def setUp(self):
        self.server = welcome.Server(('127.0.0.1', 0))
        self.server.confirm = Mock(return_value=SECRET)
        t = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01})
        t.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def send(self, path, body=None, host='airtap.local', origin='http://airtap.local'):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        headers = {'Host': host, 'Content-Type': 'application/x-www-form-urlencoded'}
        if origin:
            headers['Origin'] = origin
        conn.request('GET' if body is None else 'POST', path, body, headers)
        reply = conn.getresponse()
        self.assertEqual(reply.getheader('Cache-Control'), 'no-store')
        self.assertEqual(reply.getheader('Referrer-Policy'), 'same-origin')
        policy = reply.getheader('Content-Security-Policy')
        self.assertIn("frame-ancestors 'none'", policy)
        self.assertIn("default-src 'none'", policy)
        self.assertIn("img-src data:;", policy)
        content = reply.read().decode()
        conn.close()
        return reply.status, content

    def test_browsing_either_option_makes_no_choice(self):
        for path, text in [('/', 'Local control'), ('/connect', 'Add an AirTap'), ('/local', 'Serial Number')]:
            code, html = self.send(path)
            self.assertEqual(code, 200)
            self.assertIn(text, html)
            self.assertNotIn(SECRET, html)
        self.assertEqual(self.send('/', host='127.0.0.1')[0], 200)
        self.assertEqual(self.send('/local?proof=ABCDEF')[0], 404)
        self.server.confirm.assert_not_called()

    def test_first_boot_uses_the_phone_setup_brand_without_its_scripts(self):
        page = local_page.PAGE.decode()
        for path in ('/', '/local', '/connect'):
            with self.subTest(path=path):
                status, html = self.send(path)
                self.assertEqual(status, 200)
                self.assertIn('<meta name="color-scheme" content="light">', html)
                self.assertIn(re.search(r'data:image/png;base64,[^"]+', page)[0], html)
                self.assertIn(re.search(r'--navy: [^;]+;', page)[0], html)
                self.assertNotIn('<script', html)
                self.assertNotIn('/mcp/', html)

    def test_usb_errors_on_submit_do_not_select_a_mode_or_echo_the_proof(self):
        with (tempfile.TemporaryDirectory() as folder, patch.object(browser, 'mode', return_value='pending'),
              patch.object(browser, 'choose') as choose):
            usb = Path(folder)
            phone = PhoneSetup(usb_root=usb)
            phone._locked = unittest.mock.MagicMock()
            phone.has_bound_phone = Mock(return_value=False)
            broker = browser.Broker(phone)
            self.server.confirm = lambda proof: broker.request(proof).decode()
            for count, message in [(0, 'No iPhone detected'), (2, 'More than one iPhone')]:
                with self.subTest(count=count):
                    for index in range(count):
                        device = usb / str(index)
                        device.mkdir()
                        (device / 'idVendor').write_text('05ac')
                        (device / 'idProduct').write_text('12a8')
                        (device / 'serial').write_text(str(index) * 24)
                    status, html = self.send('/local', 'proof=AB12CD')
                    self.assertEqual(status, 409)
                    self.assertIn('role="alert"', html)
                    self.assertIn(message, html)
                    self.assertIn('name="proof"', html)
                    self.assertNotIn('AB12CD', html)
                    self.assertNotIn(SECRET, html)
                    self.assertNotIn('/setup/', html)
                    with self.assertRaises(PhoneSetupError) as caught:
                        phone._discover(lambda: None, lambda: 5)
                    self.assertEqual(caught.exception.code, 'exactly_one_usb_phone_required')
                    self.assertEqual(caught.exception.instruction, 'connect_only_your_iphone_over_usb')
            choose.assert_not_called()

    def test_only_same_origin_proof_can_receive_link(self):
        for host, origin in [('other.example', 'http://other.example'), ('airtap.local', None), ('airtap.local', 'null'),
                             ('airtap.local', 'http://other.local'), ('192.168.1.3', 'http://192.168.1.3')]:
            self.assertEqual(self.send('/local', 'proof=ab12cd', host, origin)[0], 403)
        self.assertEqual(self.send('/local', 'proof=abcdef&more')[0], 403)
        self.assertEqual(self.send('/local', 'proof=abcdef'[:-1] + '!')[0], 400)
        self.server.confirm.assert_not_called()
        self.assertIn('http://127.0.0.1:8790/setup/' + SECRET, self.send('/local', 'proof=ab12cd')[1])
        self.server.confirm.assert_called_once_with(b'AB12CD')
        self.server.confirm.return_value = 'wait'
        status, html = self.send('/local', 'proof=ab12cd')
        self.assertEqual(status, 429)
        self.assertNotIn('ab12cd', html)
        self.assertNotIn(SECRET, html)


class Proof(unittest.TestCase):
    def test_trust_exactly_one_phone_and_check_after_read(self):
        phone = PhoneSetup()
        phone._locked = unittest.mock.MagicMock()
        phone.has_bound_phone = Mock(return_value=False)
        phone._discover = Mock(return_value=Attachment('AAA', 'USB', 'one'))
        phone._trust_saved = Mock(return_value=False)
        phone._still_attached = Mock()
        phone.runner = Mock(return_value='1234ABCDEF')
        self.assertIsNone(phone.verify_setup_phone('ABCDEF'))
        phone.runner.assert_not_called()
        phone._trust_saved.return_value = True
        self.assertIsNone(phone.verify_setup_phone('BAD123'))
        self.assertEqual(phone.verify_setup_phone('ABCDEF'), 'AAA')
        phone.runner.assert_called_with(['ideviceinfo', '-u', 'USB', '-k', 'SerialNumber'], timeout=5)
        phone._still_attached.side_effect = PhoneSetupError('phone_changed', 'reconnect')
        with patch.object(browser, 'mode', return_value='pending'):
            self.assertEqual(browser.Broker(phone).request(b'ABCDEF'), b'check')
        with self.assertRaises(PhoneSetupError):
            phone.verify_setup_phone('ABCDEF')
        phone.has_bound_phone.return_value = True
        self.assertIsNone(phone.verify_setup_phone('ABCDEF'))

    def test_app_cli_and_legacy_are_closed(self):
        phone = Mock()
        for state in ('local', 'legacy', 'connected'):
            with patch.object(browser, 'mode', return_value=state):
                self.assertEqual(browser.Broker(phone).request(b'ABCDEF'), b'closed')
        phone.verify_setup_phone.assert_not_called()

    def test_throttle_across_clients_and_reject_invalid_input(self):
        phone = Mock()
        phone.verify_setup_phone.return_value = None
        with patch.object(browser, 'mode', return_value='pending'), patch.object(browser, 'choose') as choose:
            broker = browser.Broker(phone)
            self.assertEqual(broker.request(b'BAD!'), b'check')
            for _ in range(5):
                self.assertEqual(broker.request(b'ABCDEF'), b'check')
            self.assertEqual(broker.request(b'ABCDEF'), b'wait')
            self.assertEqual(phone.verify_setup_phone.call_count, 5)
            choose.assert_not_called()

    def test_first_choice_retry_and_phone_swap(self):
        phone = Mock()
        phone.verify_setup_phone.return_value = 'A'
        owner = Path('owner')
        self.addCleanup(owner.unlink, missing_ok=True)
        with (patch.object(browser, 'OWNER', owner), patch.object(browser, 'mode', return_value='pending') as mode,
              patch.object(browser, 'choose') as choose, patch.object(browser, 'start_local') as start,
              patch.object(browser, 'read_secret', return_value=SECRET), patch.object(browser, 'local_ready') as ready):
            choose.side_effect = lambda *a, **kw: setattr(mode, 'return_value', 'local')
            ready.side_effect = [False, True, True, True]
            broker = browser.Broker(phone)
            self.assertEqual(broker.request(b'ABCDEF'), SECRET.encode())
            choose.assert_called_once_with('local', exclusive=True)
            start.assert_called_once_with()
            self.assertEqual(broker.request(b'ABCDEF'), SECRET.encode())
            phone.verify_setup_phone.return_value = 'B'
            self.assertEqual(broker.request(b'ABCDEF'), b'closed')
            phone.verify_setup_phone.side_effect = ['A', 'B']
            self.assertEqual(broker.request(b'ABCDEF'), b'check')
            self.assertEqual(choose.call_count, 1)

    def test_app_wins_race(self):
        with (patch.object(browser, 'mode', return_value='pending') as mode,
              patch.object(browser, 'choose') as choose, patch.object(browser, 'start_local') as start):
            def grant(*args, **kwargs):
                mode.return_value = 'connected'
                raise ValueError('already configured')
            choose.side_effect = grant
            phone = Mock()
            phone.verify_setup_phone.return_value = 'A'
            self.assertEqual(browser.Broker(phone).request(b'ABCDEF'), b'closed')
            start.assert_not_called()


if __name__ == '__main__':
    unittest.main()
