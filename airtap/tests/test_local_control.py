"""Local MCP must yield the phone even in the middle of a multi-input call."""

import base64
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from airtap.charger.local_control import LocalControl, PhoneHeld, Preparation
from airtap.charger.private_mcp import LocalPhone, Session
from airtap.charger.runtime import DeviceRuntime
from airtap.hardware.ios_agent.hid_client import input_scope
from airtap.tests.test_runtime_tap_runs import GridPhone
from airtap.tests.test_mcp_options import jpeg


class ControlTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.guard = SimpleNamespace(expected_serial="TEST", attachment_id=Mock(return_value="same"))
        self.control = LocalControl(self.guard, self.root, release=Mock())
        self.addCleanup(self.control.close)
        self.monitor = self.control.monitor = Mock()
        self.monitor.state.return_value = "idle"
        self.monitor.riding.return_value = False

    def test_slow_calibration_reports_progress_without_starting_twice(self):
        client = Mock()
        ready = threading.Event()
        self.addCleanup(ready.set)
        client.private_prepare.side_effect = lambda token: ready.wait(3) and {"status": "ready"}
        client.status.return_value = {"controlsState": "calibrating"}
        prepare = Preparation(client, wait=0.02)
        inputs = Mock(input_enabled=False)
        runtime = Mock()
        runtime.observe.return_value = {"id": "current"}
        session = Session(LocalPhone(runtime, inputs, prepare, self.control), updating=lambda: False)
        progress = session._call("airtap_observe", {})["structuredContent"]
        self.assertEqual((progress["status"], progress["stage"], progress["retryAfterSeconds"]),
                         ("preparing", "calibrating", 20))
        runtime.keepalive.assert_not_called()
        ready.set()
        prepare.wait = 2
        self.assertEqual(session._call("airtap_observe", {})["structuredContent"]["observationId"], "current")
        client.private_prepare.assert_called_once_with(self.control.marker.stem)

    def test_touch_stops_a_run_and_only_a_new_look_can_resume_it(self):
        picture = base64.b64decode(jpeg(320, 640))
        phone = GridPhone([picture] * 9)
        runtime = DeviceRuntime(phone, phone, self.root)
        self.addCleanup(runtime.close)
        session = Session(LocalPhone(runtime, phone, control=self.control), updating=lambda: False)
        seen = session._call("airtap_observe", {})["structuredContent"]
        send = phone.execute
        markers = []

        def interrupt(command, observation):
            send(command, observation)
            marker = Path(input_scope.get()["cancelFile"])
            markers.append(marker)
            self.control.interrupt("same", "phone_in_use")
            self.monitor.state.return_value = "active"

        phone.execute = interrupt
        move = {"expectedObservationId": seen["id"], "action": {"kind": "tap", "x": 32, "y": 44},
                "then": [{"x": 44, "y": 66}] * 100, "look": False}
        receipt = session._call("airtap_execute", move)["structuredContent"]
        self.assertEqual(receipt["sent"], 0)
        self.assertIn("stopped", receipt)
        self.assertTrue(markers[0].is_file())
        self.assertIsNone(input_scope.get())
        self.monitor.hold.assert_called_once_with("same")
        self.assertEqual(session._call("airtap_observe", {})["structuredContent"]["reason"], "phone_in_use")
        self.monitor.state.return_value = "idle"
        self.assertTrue(session._call("airtap_execute", move)["isError"])
        self.assertEqual(len(phone.actions), 1)
        self.assertNotEqual(session._call("airtap_observe", {})["structuredContent"]["id"], seen["id"])

    def test_reader_absence_and_attachment_change_prevent_input(self):
        self.monitor.state.return_value = "checking"
        with patch("airtap.charger.local_control.time.monotonic", side_effect=[1, 20]):
            with self.assertRaises(PhoneHeld):
                with self.control.operation(fresh=True):
                    self.fail("reader not ready")
        self.monitor.state.return_value = "idle"
        with self.control.operation(fresh=True):
            self.guard.attachment_id.return_value = "another"
            with self.assertRaises(PhoneHeld):
                self.control.check()

    def test_touch_before_a_move_and_during_unlock(self):
        unlocker = Mock()
        phone = LocalPhone(Mock(), None, control=self.control)
        session = Session(phone, updating=lambda: False, unlocker=unlocker)
        with self.control.operation(fresh=True):
            self.assertFalse(self.control.interrupt("other", "phone_in_use"))
            self.assertTrue(self.control.interrupt("same", "phone_in_use"))
        self.monitor.state.return_value = "active"
        self.assertEqual(session._call("airtap_unlock", {"opening": "home"})["structuredContent"]["status"], "busy")
        unlocker.unlock.assert_not_called()
        phone.runtime.keepalive.assert_not_called()
        session.released()
        self.assertFalse(self.control.interrupt("same", "phone_in_use"))
