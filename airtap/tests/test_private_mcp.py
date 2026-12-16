"""A private charger's MCP over HTTP: simulated phone, loopback only, and the official SDK client when installed."""

import asyncio
import contextlib
import importlib.util
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from airtap.charger.adapters import SimulatedPhone
from airtap.charger.private_mcp import (
    Activity, LocalPhone, Session, handler_for, load_secret, write_health,
)
from airtap.charger.runtime import DeviceRuntime, InvalidRequest

HAS_MCP = importlib.util.find_spec("mcp") is not None


class PrivateServer(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.state = Path(self.directory.name)
        self.phone = SimulatedPhone()
        self.runtime = DeviceRuntime(self.phone, self.phone, self.state / "device")
        self.calls, self.updating = [], False
        self.secret = load_secret(self.state)
        self.finished = []
        self.session = session = Session(LocalPhone(self.runtime, self.phone), lambda: self.calls.append(1),
                                         lambda: self.updating, finish=lambda: self.finished.append(1))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(session, self.secret))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:{}".format(self.server.server_port)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.runtime.close()
        self.directory.cleanup()

    def post(self, message, path=None, headers=None):
        request = urllib.request.Request(self.base + (path or "/mcp/" + self.secret), data=json.dumps(message).encode(),
                                         headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                body = response.read()
                return response.status, json.loads(body) if body else None
        except urllib.error.HTTPError as error:
            return error.code, None

    def call(self, name, arguments, **kwargs):
        status, reply = self.post({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                   "params": {"name": name, "arguments": arguments}}, **kwargs)
        self.assertEqual(status, 200)
        return reply["result"]

    def test_an_agent_observes_taps_and_checks_the_result(self):
        status, reply = self.post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                   "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                              "clientInfo": {"name": "test", "version": "1"}}})
        self.assertEqual((status, reply["result"]["protocolVersion"]), (200, "2025-06-18"))
        self.assertEqual(self.post({"jsonrpc": "2.0", "method": "notifications/initialized"}), (202, None))
        tools = self.post({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})[1]["result"]["tools"]
        self.assertEqual([tool["name"] for tool in tools],
                         ["airtap_status", "airtap_observe", "airtap_execute", "airtap_unlock", "airtap_save_passcode",
                          "airtap_guide", "airtap_finish"])
        self.assertIn("apps that have no connector of their own", tools[1]["description"])

        # The first action look brings the connector guide; later looks do not repeat it.
        seen = self.call("airtap_observe", {"purpose": "act"})
        self.assertIn("## Do the work in this conversation", seen["content"][-1]["text"])
        self.assertIn("ask the person to confirm the exact action", seen["content"][-1]["text"])
        observation = json.loads(seen["content"][0]["text"])
        self.assertIn("orders", observation["text"])
        self.assertNotIn("timing", observation)
        receipt = self.call("airtap_execute", {"command": {
            "commandId": "c1", "sessionId": "s1", "expectedObservationId": observation["id"],
            "action": {"kind": "tap", "x": 195, "y": 220, "direction": None, "amount": None, "text": None,
                       "key": None, "milliseconds": None}}})
        self.assertEqual(receipt["structuredContent"]["status"], "executed", receipt)
        again = self.call("airtap_observe", {"purpose": "act"})
        self.assertNotIn("Do the work in this conversation", json.dumps(again["content"]))
        after = json.loads(again["content"][0]["text"])
        self.assertIn("product", after["text"])
        self.assertTrue(self.calls)

    def test_finishing_gives_the_phone_back_and_the_next_task_reads_the_guide_again(self):
        self.call("airtap_observe", {"purpose": "act"})
        finished = self.call("airtap_finish", {})
        self.assertFalse(finished["isError"])
        self.assertEqual(self.finished, [1])
        self.session.released()  # what the given-back phone does in run()
        self.assertIn("Do the work in this conversation", self.call("airtap_observe", {"purpose": "act"})["content"][-1]["text"])
        self.call("airtap_guide", {})
        self.session.released()
        self.call("airtap_guide", {})  # read on its own: the next look does not repeat it
        self.assertNotIn("Do the work in this conversation", json.dumps(self.call("airtap_observe", {"purpose": "act"})["content"]))

    def test_retries_recover_the_entire_move_and_cannot_add_a_step(self):
        seen = self.call("airtap_observe", {"purpose": "act"})["structuredContent"]
        arguments = {"command": {
            "commandId": "first", "sessionId": "job", "expectedObservationId": seen["id"],
            "action": {"kind": "tap", "x": 195, "y": 220, "direction": None, "amount": None, "text": None,
                       "key": None, "milliseconds": None}},
            "steps": [{"kind": "tap", "x": 195, "y": 500}], "stepDelayMs": 0, "look": False}
        first = self.call("airtap_execute", arguments)["structuredContent"]
        self.assertEqual(first["steps"]["completed"], 1)
        self.assertEqual(self.call("airtap_execute", arguments)["structuredContent"], first)
        arguments["steps"].append({"kind": "key", "key": "HOME"})
        self.assertTrue(self.call("airtap_execute", arguments)["isError"])
        self.assertEqual(len(self.phone.actions), 2)

    def test_finish_retires_the_last_action_observation(self):
        seen = self.call("airtap_observe", {"purpose": "act"})["structuredContent"]
        self.call("airtap_finish", {})
        self.session.released()
        result = self.call("airtap_execute", {"command": {
            "commandId": "late", "sessionId": "job", "expectedObservationId": seen["id"],
            "action": {"kind": "tap", "x": 195, "y": 220, "direction": None, "amount": None, "text": None,
                       "key": None, "milliseconds": None}}, "look": False})
        self.assertTrue(result["isError"])
        self.assertEqual(self.phone.actions, [])

    def test_a_wrong_or_missing_secret_finds_nothing(self):
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        self.assertEqual(self.post(message, path="/mcp/" + "x" * 43)[0], 404)
        self.assertEqual(self.post(message, path="/mcp")[0], 404)
        self.assertEqual(self.post(message, path="/mcp", headers={"Authorization": "Bearer wrong"})[0], 404)
        status, reply = self.post(message, path="/mcp", headers={"Authorization": "Bearer " + self.secret})
        self.assertEqual(status, 200)
        self.assertEqual(self.phone.actions, [])

    def test_every_other_request_gets_the_same_bare_404(self):
        # THREAT_MODEL.md: without the secret every path answers 404, whatever the method, and names no software.
        import http.client
        for method, path in (("PUT", "/mcp/" + self.secret), ("OPTIONS", "/"), ("PATCH", "/setup/x"), ("FOO", "/"),
                             ("GET", "/"), ("GET", "/pictures/unknown")):
            connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
            try:
                connection.request(method, path)
                response = connection.getresponse()
                body = response.read()
            finally:
                connection.close()
            if (method, path) != ("GET", "/pictures/unknown"):  # an ended picture link says how to get a new one
                self.assertEqual((method, response.status, body), (method, 404, b'{"error": "Not found"}'))
            self.assertIsNone(response.getheader("Server"))

    def test_tools_wait_while_an_update_installs(self):
        self.updating = True
        result = self.call("airtap_observe", {"purpose": "act"})
        self.assertTrue(result["isError"])
        self.assertIn("installing an update", result["content"][0]["text"])

    def test_no_stream_and_no_batches(self):
        request = urllib.request.Request(self.base + "/mcp/" + self.secret)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)
        self.assertEqual(caught.exception.code, 405)
        self.assertEqual(self.post([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])[0], 400)

    @unittest.skipUnless(HAS_MCP, "official MCP SDK is not installed")
    def test_the_official_sdk_client_drives_the_phone(self):
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        async def drive():
            async with streamable_http_client(self.base + "/mcp/" + self.secret) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    names = [tool.name for tool in (await session.list_tools()).tools]
                    seen = await session.call_tool("airtap_observe", {"purpose": "act"})
                    return names, seen

        names, seen = asyncio.run(drive())
        self.assertIn("airtap_execute", names)
        self.assertFalse(seen.is_error)
        self.assertIn("orders", seen.content[0].text)


class Waking(unittest.TestCase):
    def test_a_sleeping_phone_is_woken_and_looked_at_again(self):
        class Runtime:
            def __init__(self):
                self.events = []

            def keepalive(self):
                self.events.append("wake")

            def observe(self, for_action):
                self.events.append("look")
                if self.events.count("look") < 3:
                    raise RuntimeError("Captured frame is stale")
                return {"id": "o1", "timing": {}}

        runtime = Runtime()
        self.assertEqual(LocalPhone(runtime, None).observe("act", sleep=lambda seconds: None), {"id": "o1"})
        self.assertEqual(runtime.events, ["wake", "look", "wake", "look", "wake", "look"])

    def test_the_first_act_look_has_root_prepare_the_controls_once(self):
        class Inputs:
            input_enabled = False

            def refresh_prepared_input(self, enabled):
                self.input_enabled = enabled

        class Runtime:
            def keepalive(self):
                pass

            def observe(self, for_action):
                return {"id": "o3"}

        prepared, inputs = [], Inputs()
        phone = LocalPhone(Runtime(), inputs, lambda: prepared.append(1) or {"status": "ready", "calibration": "reused"})
        phone.observe("act")
        phone.observe("act")
        self.assertEqual((len(prepared), inputs.input_enabled), (1, True))
        refused = LocalPhone(Runtime(), Inputs(), lambda: {"status": "blocked", "reason": "phone_not_ready"})
        with self.assertRaises(InvalidRequest) as caught:
            refused.observe("act")
        self.assertIn("phone_not_ready", str(caught.exception))

    def test_a_failed_wake_still_looks_and_a_failed_look_says_why(self):
        class Runtime:
            def keepalive(self):
                raise OSError("keyboard service unreachable")

            def observe(self, for_action):
                return {"id": "o4"}

        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(LocalPhone(Runtime(), None).observe("act"), {"id": "o4"})

        class Broken(Runtime):
            def observe(self, for_action):
                raise RuntimeError("Capture timestamp did not advance consistently\nsecond line")

        session = Session(LocalPhone(Broken(), None), updating=lambda: False)
        with contextlib.redirect_stderr(io.StringIO()):
            failed = session._call("airtap_observe", {"purpose": "act"})
        self.assertEqual(failed["content"][0]["text"], "Device tool is unavailable "
                         "(RuntimeError: Capture timestamp did not advance consistently)")

    def test_a_read_only_look_sends_nothing(self):
        class Runtime:
            def keepalive(self):
                raise AssertionError("no input on a learn look")

            def observe(self, for_action):
                return {"id": "o2"}

        self.assertEqual(LocalPhone(Runtime(), None).observe("learn"), {"id": "o2"})


class BeforeSetup(unittest.TestCase):
    def test_a_charger_with_no_iphone_set_up_says_how_to_set_one_up(self):
        from airtap.charger.ios_hardware import UnconfiguredIOSHardware
        hardware, asked = UnconfiguredIOSHardware(), []
        with tempfile.TemporaryDirectory() as folder:
            runtime = DeviceRuntime(hardware, hardware, Path(folder))
            try:
                phone = LocalPhone(runtime, hardware, prepare=lambda: asked.append(1))
                with self.assertRaises(InvalidRequest) as refused:
                    phone.observe("act")
                self.assertIn("sudo airtap setup", str(refused.exception))
                self.assertEqual(asked, [])  # root is not asked to prepare a phone that is not there
            finally:
                runtime.close()


class Housekeeping(unittest.TestCase):
    def test_the_phone_is_given_back_once_after_the_agent_goes_quiet(self):
        now, given = [0.0], []
        activity = Activity(lambda: given.append(now[0]), clock=lambda: now[0])
        activity.tick()
        activity.touch()
        now[0] = 119
        activity.tick()
        self.assertTrue(activity.busy())
        now[0] = 120
        activity.tick()
        activity.tick()
        self.assertEqual(given, [120])
        self.assertFalse(activity.busy())
        activity.touch()
        activity.release()  # airtap_finish: at once, and not again when it would have gone quiet
        now[0] = 300
        activity.tick()
        self.assertEqual(given, [120, 120])

    def test_the_secret_stays_and_is_private(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            secret = load_secret(folder)
            self.assertEqual(load_secret(folder), secret)
            self.assertGreaterEqual(len(secret), 43)
            self.assertEqual((folder / "private-mcp-secret").stat().st_mode & 0o777, 0o600)

    def test_health_says_setup_is_ready_only_when_told(self):
        # phone_setup.complete restarts the service and waits for setupReady from the new process.
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            for ready in (False, True):
                write_health(folder, Activity(lambda: None), ready, 1.0)
                health = json.loads((folder / "link" / "health.json").read_text())
                self.assertIs(health["setupReady"], ready)
                self.assertIs(health["connectionReady"], True)
                self.assertEqual(health["authenticatedAt"], 1.0)
                self.assertEqual((folder / "link" / "health.json").stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
