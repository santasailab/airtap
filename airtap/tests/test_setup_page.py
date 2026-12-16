import asyncio
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from airtap.charger.adapters import SimulatedPhone
from airtap.charger.controls_client import ControlsClient
from airtap.charger.local_setup import SetupJobs, serve_setup_page
from airtap.charger.phone_setup import PAIRING_OPEN, PhoneSetupError
from airtap.charger.private_mcp import LocalPhone, Session, handler_for, load_secret
from airtap.charger.runtime import DeviceRuntime
from airtap.charger.setup_page import RootSetup, SetupUnavailable, SimulatedSetup


class FakePhone:
    """PhoneSetup as SetupJobs drives it."""

    def __init__(self):
        self.jobs, self.forgotten, self.waits = None, [], {}

    def bind(self, ensure_authorized):
        self.jobs.pairing_changed(PAIRING_OPEN)
        ensure_authorized()
        if self.waits.get("bind"):
            raise self.waits["bind"]
        return {"stage": "ready_to_calibrate", "instruction": "enable_assistive_touch_keep_screen_still_and_complete"}

    def complete(self, ensure_authorized):
        ensure_authorized()
        return {"stage": "complete", "instruction": "phone_setup_complete"}

    def release_capture(self):
        pass

    def forget(self, phone):
        self.forgotten.append(phone)

    def snapshot(self):
        return {"usb": "connected", "bluetooth": "connected", "screen": "fresh", "setupComplete": False,
                "reason": "setup_required", "attachmentId": "secret-ish"}


class Jobs(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.env = Path(self.folder.name) / "hardware.env"
        self.env.write_text("MIRROR_BACKEND=usb\nAIRTAP_PHONE_SERIAL=\nIOS_AGENT_PHONE_ADDRESS=\n"
                            "IOS_AGENT_BLUETOOTH_NAME=AirTap 1C9F\n")
        self.env.chmod(0o640)
        self.later = []
        self.phone = FakePhone()
        self.jobs = SetupJobs(self.phone, hardware_env=self.env, start=self.later.append)
        self.phone.jobs = self.jobs

    def tearDown(self):
        self.folder.cleanup()

    def run_step(self, step):
        state = self.jobs.start(step)
        self.assertTrue(state["job"]["running"])
        self.later.pop()()  # the thread's work, run here
        return self.jobs.state()

    def test_connect_then_calibrate_reports_each_stage_in_plain_words(self):
        state = self.run_step("connect")
        self.assertEqual(state["job"]["stage"], "ready_to_calibrate")
        self.assertFalse(state["job"]["running"])
        self.assertIn("AssistiveTouch", state["job"]["message"])
        self.assertFalse(state["pairing"])  # the window closed with the step
        self.assertEqual(state["bluetoothName"], "AirTap 1C9F")
        self.assertEqual(state["phone"]["usb"], "connected")
        self.assertNotIn("attachmentId", state["phone"])  # only what the page shows
        self.assertEqual(self.run_step("calibrate")["job"]["stage"], "complete")

    def test_browser_calibration_returns_the_screen_on_failure_cancel_and_success(self):
        from airtap.hardware.ios_agent import mirror_daemon, paths, screen
        marker = Path(self.folder.name) / ("capture-wanted-" + str(os.getuid()))
        other = Path(self.folder.name) / ("capture-wanted-" + str(os.getuid() + 1))
        self.phone.release_capture = screen.release_capture
        requested = []

        def calibrate(ensure_authorized):
            screen.request_capture(wait=0)
            requested.append(mirror_daemon.capture_requested())
            if outcome == "failure":
                raise PhoneSetupError("setup_unavailable", "retry_charger_setup")
            if outcome == "cancel":
                self.jobs.cancel()
            ensure_authorized()
            return {"stage": "complete"}

        self.phone.complete = calibrate
        with patch.object(paths, "RUN_DIR", self.folder.name):
            for outcome, error in (("failure", "setup_unavailable"), ("cancel", "cancelled"), ("success", None),
                                   ("with_other_request", None)):
                with self.subTest(outcome=outcome):
                    if outcome == "with_other_request":
                        other.touch()
                    job = self.run_step("calibrate")["job"]
                    self.assertEqual(job["error"], error)
                    self.assertFalse(job["running"])
                    self.assertEqual(requested, [True])
                    requested.clear()
                    self.assertFalse(marker.exists(), "the Pi is still asking for screen capture")
                    self.assertEqual(mirror_daemon.capture_requested(), outcome == "with_other_request")

    def test_the_pairing_window_shows_while_connect_runs(self):
        seen = []
        self.phone.bind = lambda ensure_authorized: (self.jobs.pairing_changed(PAIRING_OPEN),
                                                     seen.append(self.jobs.state()["pairing"]), {"stage": "x", "instruction": None})[2]
        self.run_step("connect")
        self.assertEqual(seen, [True])

    def test_a_failed_step_says_what_to_do(self):
        self.phone.waits["bind"] = PhoneSetupError("bluetooth_pairing_timeout", "select_charger_in_bluetooth_settings_and_retry")
        state = self.run_step("connect")
        self.assertEqual(state["job"]["error"], "bluetooth_pairing_timeout")
        self.assertIn('"AirTap 1C9F" under Other Devices', state["job"]["message"])

    def test_stop_ends_the_step_as_stopped(self):
        self.jobs.start("connect")
        self.jobs.cancel()
        self.phone.bind = lambda ensure_authorized: ensure_authorized()  # PhoneSetup turns a refusal into this:
        work = self.later.pop()
        self.phone.bind = lambda ensure_authorized: (_ for _ in ()).throw(
            PhoneSetupError("authorization_expired", "reconnect_and_authorize_setup"))
        work()
        job = self.jobs.state()["job"]
        self.assertEqual((job["error"], job["instruction"]), ("cancelled", "setup_stopped"))

    def test_one_step_at_a_time_and_no_forgetting_while_one_runs(self):
        self.jobs.start("connect")
        self.assertEqual(self.jobs.start("calibrate")["job"]["step"], "connect")
        self.assertEqual(len(self.later), 1)
        with self.assertRaises(ValueError):
            self.jobs.forget()
        with self.assertRaises(ValueError):
            self.jobs.start("rm -rf")

    def test_forget_drops_the_bound_phone(self):
        self.env.write_text(self.env.read_text().replace("AIRTAP_PHONE_SERIAL=", "AIRTAP_PHONE_SERIAL=00008030ABCDEF0123456789")
                            .replace("IOS_AGENT_PHONE_ADDRESS=", "IOS_AGENT_PHONE_ADDRESS=AA:BB:CC:DD:EE:FF"))
        self.assertTrue(self.jobs.state()["bound"])
        from airtap.charger import setup_cli
        from airtap.charger.local_unlock import PasscodeStore, RecipeStore
        from unittest.mock import patch
        directory = Path(self.folder.name)
        code, recipe = PasscodeStore(directory), RecipeStore(directory)
        code.save("482913")
        recipe.save({"sample": True})
        with patch.object(setup_cli, "STATE_DIR", directory):
            self.jobs.forget()
        self.assertFalse(code.saved())
        self.assertIsNone(recipe.load())
        self.assertEqual(len(self.phone.forgotten), 1)
        self.assertIsNone(self.jobs.state()["job"])


class Socket(unittest.TestCase):
    """The setup page's socket, end to end with the client the page server uses."""

    def test_the_page_server_asks_the_root_service_over_its_socket(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            path = Path(folder) / "s" / "setup.sock"
            jobs = SetupJobs(FakePhone(), hardware_env=Path(folder) / "missing.env", start=lambda work: None)
            jobs.phone.jobs = jobs
            answers = {}

            async def go():
                server = await serve_setup_page(jobs, path, runtime_uid=os.getuid(), runtime_gid=os.getgid(),
                                                peer_uid=lambda writer: os.getuid())
                client = RootSetup(ControlsClient(path, owner=os.getuid(), peer_check=lambda connection, owner: None))
                answers["state"] = await asyncio.to_thread(client.state)
                answers["start"] = await asyncio.to_thread(client.step, "connect")
                try:
                    await asyncio.to_thread(client.step, "forget")  # a step is running
                except SetupUnavailable as error:
                    answers["refused"] = str(error)
                answers["mode"] = path.stat().st_mode & 0o777
                server.close()
            asyncio.run(go())
            self.assertEqual(answers["mode"], 0o660)
            self.assertFalse(answers["state"]["bound"])
            self.assertTrue(answers["start"]["job"]["running"])
            self.assertEqual(answers["refused"], "A setup step is running")


class Routes(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        state = Path(self.folder.name)
        phone = SimulatedPhone()
        self.runtime = DeviceRuntime(phone, phone, state / "device")
        self.secret = load_secret(state)
        self.setup = SimulatedSetup()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(Session(LocalPhone(self.runtime, phone)),
                                                                        self.secret, self.setup))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:{}".format(self.server.server_port)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.runtime.close()
        self.folder.cleanup()

    def get(self, path, data=None, content_type="application/json"):
        request = urllib.request.Request(self.base + path, data=data, headers={"Content-Type": content_type})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.headers, error.read()

    def test_the_page_needs_the_secret_and_leaks_it_to_nobody(self):
        status, headers, body = self.get("/setup/" + self.secret)
        self.assertEqual(status, 200)
        self.assertIn(b"Set up your iPhone", body)
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        for path in ("/setup/" + self.secret[:-1], "/setup/wrong", "/setup/" + self.secret + "/other", "/setup/", "/"):
            self.assertEqual(self.get(path)[0], 404, path)

    def test_state_and_steps(self):
        status, _, body = self.get("/setup/{}/state".format(self.secret))
        self.assertEqual((status, json.loads(body)["bound"]), (200, False))
        status, _, body = self.get("/setup/{}/step".format(self.secret), json.dumps({"step": "connect"}).encode())
        self.assertEqual((status, json.loads(body)["job"]["step"]), (200, "connect"))
        self.assertEqual(self.get("/setup/{}/step".format(self.secret), b'{"step": "reboot"}')[0], 400)
        self.assertEqual(self.get("/setup/{}/step".format(self.secret), b"step=connect", "text/plain")[0], 400)
        self.assertEqual(self.get("/setup/wrong/step", json.dumps({"step": "connect"}).encode())[0], 404)

    def test_a_silent_setup_service_is_said_plainly(self):
        def down():
            raise SetupUnavailable("Phone-control preparation is unavailable")
        self.setup.state = down
        status, _, body = self.get("/setup/{}/state".format(self.secret))
        self.assertEqual(status, 503)
        self.assertIn("not answering", json.loads(body)["error"])


class Simulated(unittest.TestCase):
    def test_the_pretend_charger_walks_through_every_step(self):
        now = [0.0]
        setup = SimulatedSetup(clock=lambda: now[0])
        self.assertFalse(setup.step("connect")["pairing"])
        now[0] = 3.5
        self.assertTrue(setup.state()["pairing"])
        now[0] = 7
        state = setup.state()
        self.assertTrue(state["bound"])
        self.assertIn("AssistiveTouch", state["job"]["message"])
        setup.step("calibrate")
        now[0] = 11
        self.assertTrue(setup.state()["phone"]["setupComplete"])
        self.assertFalse(setup.step("forget")["bound"])


if __name__ == "__main__":
    unittest.main()


class PasscodeRoute(unittest.TestCase):
    def setUp(self):
        from airtap.charger.local_unlock import LocalUnlock, PasscodeStore, RecipeStore
        self.folder = tempfile.TemporaryDirectory()
        state = Path(self.folder.name)
        phone = SimulatedPhone()
        self.runtime = DeviceRuntime(phone, phone, state / "runtime")
        self.secret = load_secret(state)
        self.passcodes = PasscodeStore(state)
        unlocker = LocalUnlock(self.runtime, self.passcodes, RecipeStore(state))
        session = Session(LocalPhone(self.runtime, phone), unlocker=unlocker)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(session, self.secret, SimulatedSetup()))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:{}/setup/{}".format(self.server.server_port, self.secret)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.runtime.close()
        self.folder.cleanup()

    def post(self, body, path="/passcode"):
        request = urllib.request.Request(self.base + path, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def test_the_page_saves_and_forgets_the_passcode_and_never_shows_it(self):
        status, body = self.post({"passcode": "482913"})
        self.assertEqual((status, body["passcodeSaved"]), (200, True))
        self.assertEqual(self.passcodes.open(), "482913")
        with urllib.request.urlopen(self.base + "/state", timeout=10) as response:
            state = response.read()
        self.assertIn(b'"passcodeSaved": true', state)
        self.assertNotIn(b"482913", state)
        self.assertEqual(self.post({"forget": True}), (200, {"status": "forgotten", "passcodeSaved": False}))
        self.assertFalse(self.passcodes.saved())

    def test_a_passcode_the_phone_cannot_take_is_refused(self):
        status, body = self.post({"passcode": "12 34"})
        self.assertEqual((status, body["passcodeSaved"]), (400, False))
        self.assertIn("4 to 32", body["error"])
        self.assertEqual(self.post({"passcode": "4829", "extra": 1})[0], 400)

    def test_the_route_needs_the_secret(self):
        request = urllib.request.Request(self.base.replace(self.secret, "wrong") + "/passcode",
                                         data=b'{"passcode": "482913"}', headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(request, timeout=10)
        self.assertEqual(refused.exception.code, 404)
        self.assertFalse(self.passcodes.saved())
