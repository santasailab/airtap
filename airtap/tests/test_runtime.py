import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from airtap.charger.adapters import CommandInput, FFmpegCapture, InputNotSent, SimulatedPhone
from airtap.charger.runtime import DeviceRuntime, InvalidRequest, validate_command
from airtap.charger.server import create_server


TOKEN = "device-test-token-with-at-least-32-characters"


def action(kind="tap", **fields):
    result = {"kind": kind, "x": None, "y": None, "direction": None, "amount": None,
              "text": None, "key": None, "milliseconds": None}
    result.update(fields or ({"x": 10, "y": 20} if kind == "tap" else {}))
    return result


def command(observation, command_id="command-1", value=None):
    return {"commandId": command_id, "sessionId": "session-1", "expectedObservationId": observation["id"],
            "action": value or action()}


class DeviceRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.phone = SimulatedPhone()
        self.now = [1000.0]
        self.runtime = DeviceRuntime(self.phone, self.phone, Path(self.directory.name), 120, lambda: self.now[0])

    def tearDown(self):
        self.runtime.close()
        self.directory.cleanup()

    def test_valid_dispatch_requires_fresh_observation_afterward(self):
        observed = self.runtime.observe()
        receipt = self.runtime.execute(command(observed))
        self.assertEqual(receipt["status"], "executed")
        self.assertEqual(len(self.phone.actions), 1)
        self.assertEqual(self.runtime.execute(command(observed, "command-2"))["status"], "rejected")
        fresh = self.runtime.observe()
        self.assertNotEqual(fresh["id"], observed["id"])
        self.assertIn("product", fresh["text"])

    def test_preparation_invalidates_old_observations_without_a_business_action(self):
        observed = self.runtime.observe()
        result = self.runtime.prepare_controls(lambda: {'reply': 'sealed'}, lambda: None)
        self.assertEqual(result, {'reply': 'sealed'})
        self.assertEqual(self.phone.actions, [])
        self.assertEqual(self.runtime.execute(command(observed))['status'], 'rejected')
        fresh = self.runtime.observe()
        self.assertEqual(self.runtime.execute(command(fresh, 'after-preparation'))['status'], 'executed')

    def test_failed_preparation_also_invalidates_old_observations(self):
        observed = self.runtime.observe()
        def fail():
            raise RuntimeError('preparation failed')
        with self.assertRaisesRegex(RuntimeError, 'preparation failed'):
            self.runtime.prepare_controls(fail, lambda: None)
        self.assertEqual(self.runtime.execute(command(observed))['status'], 'rejected')
        self.assertEqual(self.phone.actions, [])

    def test_same_command_returns_receipt_without_executing_twice(self):
        payload = command(self.runtime.observe())
        first = self.runtime.execute(payload)
        self.assertEqual(first, self.runtime.execute(payload))
        self.assertEqual(len(self.phone.actions), 1)
        payload["action"]["x"] = 30
        self.assertEqual(self.runtime.execute(payload)["status"], "rejected")
        self.assertEqual(len(self.phone.actions), 1)

    def test_receipt_survives_runtime_restart(self):
        payload = command(self.runtime.observe())
        receipt = self.runtime.execute(payload)
        self.runtime.close()
        self.runtime = DeviceRuntime(self.phone, self.phone, Path(self.directory.name), clock=lambda: self.now[0])
        self.assertEqual(self.runtime.execute(payload), receipt)
        self.assertEqual(len(self.phone.actions), 1)

    def test_uncertain_input_is_not_retried_after_restart(self):
        payload = command(self.runtime.observe())
        with patch.object(self.phone, "execute", side_effect=RuntimeError("input may have taken effect")) as dispatch:
            receipt = self.runtime.execute(payload)
            self.assertEqual(receipt["status"], "unknown")
            self.assertEqual(self.runtime.execute(payload), receipt)
            self.assertEqual(dispatch.call_count, 1)
        self.runtime.close()
        self.runtime = DeviceRuntime(self.phone, self.phone, Path(self.directory.name))
        self.assertEqual(self.runtime.execute(payload)["status"], "unknown")
        self.assertEqual(len(self.phone.actions), 0)

    def test_what_stopped_an_input_after_it_began_is_logged_once_by_kind_and_never_by_its_text(self):
        # The error used to be dropped: the server heard "uncertain" and the charger's log nothing.
        from airtap.hardware.ios_agent.hid_client import HidError
        typed = "hunter2 was typed"
        with self.assertLogs("airtap.charger.runtime", "WARNING") as logs:
            for number, error in enumerate((
                    HidError("the phone dropped its Bluetooth connection to the charger", "link_dropped"),
                    HidError("the phone dropped its Bluetooth connection to the charger", "link_dropped"),
                    HidError(f"KeyError: {typed}"), TimeoutError(typed))):
                self.now[0] += 1
                with patch.object(self.phone, "execute", side_effect=error):
                    payload = command(self.runtime.observe(), f"command-{number}")
                    receipt = self.runtime.execute(payload)
                    self.assertEqual(receipt["status"], "unknown")
                    # The receipt says why too, in the same fixed words, and a retry of the command is told the same.
                    self.assertIn("(HidError/link_dropped)" if number < 2 else f"({type(error).__name__})", receipt["message"])
                    self.assertNotIn("hunter2", receipt["message"])
                    self.assertEqual(self.runtime.execute(payload), receipt)
        self.assertEqual([line.split(":", 2)[2] for line in logs.output], [
            "Phone input may not have been sent: tap stopped by HidError/link_dropped after it began",
            "Phone input may not have been sent: tap stopped by HidError after it began",
            "Phone input may not have been sent: tap stopped by TimeoutError after it began"])
        self.assertNotIn("hunter2", "\n".join(logs.output))

    def test_input_known_not_sent_is_rejected_not_uncertain(self):
        # An unverified pointer target sends no button, so the backend may look again instead of stopping.
        observed = self.runtime.observe()
        payload = command(observed)
        reason = "Pointer target was not verified; no button input was sent"
        with patch.object(self.phone, "execute", side_effect=InputNotSent(reason)) as dispatch:
            receipt = self.runtime.execute(payload)
            self.assertEqual(receipt["status"], "rejected")
            self.assertIn(reason, receipt["message"])
            self.assertEqual(self.runtime.execute(payload), receipt)
            self.assertEqual(dispatch.call_count, 1)
        self.runtime.close()
        self.runtime = DeviceRuntime(self.phone, self.phone, Path(self.directory.name), clock=lambda: self.now[0])
        self.assertEqual(self.runtime.execute(payload), receipt)
        self.assertEqual(self.runtime.execute(command(observed, "command-2"))["status"], "rejected")
        self.assertEqual(len(self.phone.actions), 0)

    def test_process_interruption_keeps_pending_receipt(self):
        payload = command(self.runtime.observe())
        with patch.object(self.phone, "execute", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.runtime.execute(payload)
        self.runtime.close()
        self.runtime = DeviceRuntime(self.phone, self.phone, Path(self.directory.name))
        self.assertEqual(self.runtime.execute(payload)["status"], "unknown")
        self.assertEqual(len(self.phone.actions), 0)

    def test_concurrent_duplicate_commands_dispatch_once(self):
        payload = command(self.runtime.observe())
        with ThreadPoolExecutor(max_workers=8) as pool:
            receipts = list(pool.map(lambda _: self.runtime.execute(payload), range(12)))
        self.assertTrue(all(value["status"] == "executed" for value in receipts))
        self.assertEqual(len(self.phone.actions), 1)

    def test_old_or_changed_observation_rejects_actions(self):
        payload = command(self.runtime.observe())
        self.now[0] += 121
        self.assertEqual(self.runtime.execute(payload)["status"], "rejected")
        payload = command(self.runtime.observe(), "changed")
        self.phone.screen = "cart"
        self.assertEqual(self.runtime.execute(payload)["status"], "rejected")
        self.assertEqual(len(self.phone.actions), 0)

    def test_new_observation_supersedes_old_one(self):
        old = self.runtime.observe()
        self.runtime.observe()
        self.assertEqual(self.runtime.execute(command(old))["status"], "rejected")

    def test_out_of_bounds_tap_never_dispatches(self):
        observed = self.runtime.observe()
        for x, y in [(-1, 0), (390, 0), (0, 844)]:
            receipt = self.runtime.execute(command(observed, "{}:{}".format(x, y), action(x=x, y=y)))
            self.assertEqual(receipt["status"], "rejected")
        self.assertEqual(len(self.phone.actions), 0)

    def test_drag_path_checks_bounds_and_executes_when_valid(self):
        observed = self.runtime.observe()
        outside = action("drag", points=[dict(x=10, y=20), dict(x=390, y=20)])
        receipt = self.runtime.execute(command(observed, "drag-out", outside))
        self.assertEqual(receipt["status"], "rejected")
        self.assertIn("outside", receipt["message"])
        self.assertEqual(len(self.phone.actions), 0)

        observed = self.runtime.observe()
        valid = action("drag", points=[dict(x=10, y=20), dict(x=120, y=80), dict(x=100, y=200)])
        receipt = self.runtime.execute(command(observed, "drag-ok", valid))
        self.assertEqual(receipt["status"], "executed")
        self.assertEqual(len(self.phone.actions), 1)
        self.assertEqual(self.phone.actions[0]["kind"], "drag")
        three = action("drag", points=[dict(x=10, y=20), dict(x=120, y=80), dict(x=100, y=200)], flick=True)
        refused = self.runtime.execute(command(self.runtime.observe(), "flick-3", three))
        self.assertEqual((refused["status"], refused["message"]), ("rejected", "A flick needs exactly two points"))
        self.assertEqual(len(self.phone.actions), 1)
        self.assertEqual(self.phone.actions[0]["points"], valid["points"])

    def test_second_process_owner_is_rejected(self):
        with self.assertRaises(RuntimeError):
            DeviceRuntime(self.phone, self.phone, Path(self.directory.name))

    def test_all_action_fields_are_validated(self):
        observed = self.runtime.observe()
        for invalid in [
            action(x=True, y=1), action(x=1.3, y=1), action(text="extra"),
            action("scroll", direction="down", amount=0), action("scroll", direction=[], amount=5),
            action("type", text=""), action("key", key="SHELL"), action("key", key=[]),
            action("wait", milliseconds=10001), action("wait", milliseconds=True),
        ]:
            with self.subTest(invalid=invalid):
                with self.assertRaises(InvalidRequest):
                    validate_command(command(observed, value=invalid))
        extra = command(observed)
        extra["executable"] = "bad"
        with self.assertRaises(InvalidRequest):
            validate_command(extra)


class DeviceHttpTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.phone = SimulatedPhone()
        self.runtime = DeviceRuntime(self.phone, self.phone, Path(self.directory.name))
        self.server = create_server(self.runtime, TOKEN, port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:{}".format(self.server.server_port)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.runtime.close()
        self.directory.cleanup()

    def request(self, path, body=None, token=TOKEN):
        request = urllib.request.Request(self.url + path,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        with urllib.request.urlopen(request) as response:
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            return json.loads(response.read())

    def test_auth_and_protocol_over_real_http(self):
        with urllib.request.urlopen(self.url + "/health") as response:
            self.assertEqual(json.loads(response.read())["mode"], "simulation")
        for path, body in [("/v1/observation", None), ("/v1/actions", {})]:
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.request(path, body, "incorrect-token")
            self.assertEqual(error.exception.code, 401)
        observed = self.request("/v1/observation")
        self.assertIn("SIMULATED", observed["text"])
        self.assertEqual(self.request("/v1/actions", command(observed))["status"], "executed")
        self.assertEqual(len(self.phone.actions), 1)

    def test_invalid_http_body_is_rejected_before_dispatch(self):
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request("/v1/actions", {"action": "shell"})
        self.assertEqual(error.exception.code, 400)
        self.assertEqual(len(self.phone.actions), 0)


class AdapterTests(unittest.TestCase):
    def test_input_bridge_passes_json_on_stdin_without_a_shell(self):
        adapter = CommandInput(["/usr/bin/python3", "/opt/phone-input.py"])
        observed = {"width": 390, "height": 844}
        payload = {"commandId": "cmd", "sessionId": "session", "action": action("type", text="$(touch nope)")}
        with patch("airtap.charger.adapters.subprocess.run") as run:
            adapter.execute(payload, observed)
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["/usr/bin/python3", "/opt/phone-input.py"])
        self.assertNotIn("shell", kwargs)
        self.assertEqual(json.loads(kwargs["input"])["action"]["text"], "$(touch nope)")

    def test_ffmpeg_capture_preserves_dimensions(self):
        import struct
        png = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + struct.pack(">II", 1920, 1080)
        with patch("airtap.charger.adapters.subprocess.run") as run:
            run.return_value.stdout = png
            frame = FFmpegCapture("/dev/video2").capture()
        self.assertEqual((frame.width, frame.height), (1920, 1080))
        self.assertEqual(frame.image, png)
        self.assertIn("/dev/video2", run.call_args.args[0])
        self.assertNotIn("shell", run.call_args.kwargs)

if __name__ == "__main__":
    unittest.main()
