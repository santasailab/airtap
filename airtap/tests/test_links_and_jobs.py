"""Picture links (for AI apps such as Muse that cannot see a picture inside a result) and workId, as the hosted connector."""
import base64
import json
import threading
import unittest
import urllib.error
import urllib.request
import uuid
from http.server import ThreadingHTTPServer

from airtap.charger.pictures import LINK_ENDED, LINK_SECONDS, Pictures
from airtap.charger.private_mcp import LocalPhone, Session, handler_for
from airtap.tests.test_mcp_options import FakeRuntime

SECRET = "s" * 43
JOB_A, JOB_B = str(uuid.uuid4()), str(uuid.uuid4())


class Server(unittest.TestCase):
    def setUp(self):
        self.runtime = FakeRuntime()
        self.in_use = [True]
        self.activity = []
        self.session = Session(LocalPhone(self.runtime, inputs=None), on_call=lambda: self.activity.append("active"),
                               updating=lambda: False, busy=lambda: self.in_use[0],
                               finish=lambda: self.session.released())
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(self.session, SECRET))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:{}".format(self.server.server_port)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def call(self, name, arguments, headers=None):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
        request = urllib.request.Request(self.base + "/mcp/" + SECRET, data=body.encode(),
                                         headers={"Content-Type": "application/json", **(headers or {})})
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read())["result"]

    def fetch(self, path, method="GET"):
        try:
            with urllib.request.urlopen(urllib.request.Request(self.base + path, method=method), timeout=10) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as error:
            return error.code, dict(error.headers), error.read()

    tunnel = {"Host": "random-words.trycloudflare.com", "X-Forwarded-Proto": "https"}

    def test_a_look_asked_for_as_a_link_opens_with_no_secret(self):
        result = self.call("airtap_observe", {"purpose": "learn", "picture": "link"}, self.tunnel)
        self.assertEqual([part["type"] for part in result["content"]], ["text"])  # no picture inside the result
        url = result["structuredContent"]["screen"]["url"]
        self.assertTrue(url.startswith("https://random-words.trycloudflare.com/pictures/"))
        path = "/pictures/" + url.rsplit("/", 1)[1]
        self.assertNotIn(SECRET, url)
        self.assertNotIn("obs-1", url)
        self.activity.clear()
        status, headers, body = self.fetch(path)
        self.assertEqual(status, 200)
        self.assertEqual(body, base64.b64decode(self.runtime.picture))
        self.assertEqual((headers["Content-Type"], headers["Cache-Control"], headers["Referrer-Policy"], headers["X-Content-Type-Options"]),
                         ("image/jpeg", "no-store", "no-referrer", "nosniff"))
        status, _, body = self.fetch(path, "HEAD")
        self.assertEqual((status, body), (200, b""))
        self.assertEqual(self.activity, ["active"])  # only downloading the picture extends the idle time
        # Every link ends when the phone is given back; an unknown one says only that.
        self.call("airtap_finish", {}, self.tunnel)
        status, headers, body = self.fetch(path)
        self.assertEqual((status, body.decode()), (404, LINK_ENDED))
        self.assertEqual(headers["Cache-Control"], "no-store")

    def initialize(self, name):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": name}}})
        request = urllib.request.Request(self.base + "/mcp/" + SECRET, data=body.encode(),
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=10) as response:
            return {"Mcp-Session-Id": response.headers["Mcp-Session-Id"]}

    def test_client_picture_defaults_and_guide_do_not_leak_between_connections(self):
        claude = self.initialize("Claude Code")
        other = self.initialize("Other")
        self.assertTrue(claude["Mcp-Session-Id"])
        first = self.call("airtap_observe", {}, claude)
        self.assertEqual([part["type"] for part in first["content"]], ["text", "image", "text"])
        self.assertIn("url", first["structuredContent"]["screen"])
        self.assertIn("Do the work in this conversation", first["content"][-1]["text"])
        self.assertEqual(self.call("airtap_finish", {}, other)["structuredContent"]["status"], "busy")
        result = self.call("airtap_execute", {"expectedObservationId": first["structuredContent"]["observationId"],
                           "action": {"kind": "tap", "x": 10, "y": 20}, "lookAfterMs": 0}, claude)
        self.assertEqual(result["content"][1]["type"], "image")
        self.assertIn("url", result["structuredContent"]["next"]["screen"])
        self.assertEqual(result["structuredContent"]["next"]["observationId"], "obs-2")
        self.assertTrue(result["structuredContent"]["next"]["hasScreen"])
        self.call("airtap_finish", {}, claude)
        again = self.call("airtap_observe", {}, claude)
        self.assertIn("airtap_guide", again["content"][-1]["text"])
        self.assertNotIn("Do the work in this conversation", again["content"][-1]["text"])
        self.call("airtap_finish", {}, claude)
        linked = self.call("airtap_observe", {}, other)
        self.assertEqual([part["type"] for part in linked["content"]], ["text", "text"])
        self.assertIn("Do the work in this conversation", linked["content"][-1]["text"])
        self.assertIn("url", linked["structuredContent"]["screen"])
        self.call("airtap_finish", {}, other)
        for headers in [claude, other, self.tunnel]:
            inside = self.call("airtap_observe", {"picture": "inline"}, headers)
            self.assertNotIn("url", inside["structuredContent"]["screen"])
            self.assertEqual(inside["content"][1]["type"], "image")
            link = self.call("airtap_observe", {"picture": "link"}, headers)
            self.assertIn("url", link["structuredContent"]["screen"])
            self.assertNotIn("image", [part["type"] for part in link["content"]])
            self.call("airtap_finish", {}, headers)

    def test_a_smaller_link_says_how_to_measure_on_it(self):
        result = self.call("airtap_observe", {"purpose": "learn", "maxWidth": 600}, self.tunnel)["structuredContent"]
        self.assertEqual((result["screen"]["width"], result["screen"]["height"]), (600, 1301))
        self.assertIn('coordinateSpace: "picture"', result["screen"]["note"])
        self.assertEqual((result["width"], result["height"]), (1179, 2556))

    def test_the_screen_after_a_move_comes_as_a_link_too(self):
        self.call("airtap_observe", {"purpose": "act"})
        move = {"commandId": "c1", "sessionId": "job", "expectedObservationId": "obs-1",
                "action": {"kind": "tap", "x": 5, "y": 5, "direction": None, "amount": None, "text": None, "key": None, "milliseconds": None}}
        result = self.call("airtap_execute", {"command": move, "look": True, "lookAfterMs": 0, "picture": "link"}, self.tunnel)
        self.assertIn("/pictures/", result["structuredContent"]["next"]["screen"]["url"])
        self.assertEqual([part["type"] for part in result["content"]], ["text"])

    def test_a_host_that_is_not_a_host_gets_no_link(self):
        result = self.call("airtap_observe", {"purpose": "learn", "picture": "link"}, {"Host": "evil.example/x?y"})
        self.assertEqual(result["content"][1]["type"], "image")  # treated as unknown: the picture comes inside

    def test_one_job_at_a_time_by_work_id(self):
        first = self.call("airtap_observe", {"purpose": "act", "workId": JOB_A})["structuredContent"]
        self.assertEqual(first["id"], "obs-1")
        other = self.call("airtap_observe", {"purpose": "act", "workId": JOB_B})["structuredContent"]
        self.assertEqual(other["status"], "busy")
        self.assertEqual(self.call("airtap_finish", {"workId": JOB_B})["structuredContent"]["status"], "busy")
        # A read-only look takes nothing, so it is not refused.
        self.assertIn("id", self.call("airtap_observe", {"purpose": "learn", "workId": JOB_B})["structuredContent"])
        self.assertEqual(self.call("airtap_observe", {"purpose": "act", "workId": JOB_A})["structuredContent"]["id"], "obs-3")
        self.call("airtap_finish", {"workId": JOB_A})
        self.assertIn("id", self.call("airtap_observe", {"purpose": "act", "workId": JOB_B})["structuredContent"])

    def test_the_phone_is_free_again_once_the_job_went_quiet(self):
        self.call("airtap_observe", {"purpose": "act", "workId": JOB_A})
        self.in_use[0] = False  # Activity.busy: no call for IDLE_SECONDS
        self.assertIn("id", self.call("airtap_observe", {"purpose": "act", "workId": JOB_B})["structuredContent"])

    def test_a_work_id_must_be_a_uuid(self):
        result = self.call("airtap_observe", {"purpose": "act", "workId": "job-1"})
        self.assertTrue(result["isError"])
        self.assertIn("UUID", result["content"][0]["text"])

    def test_every_job_tool_lists_work_id(self):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode()
        request = urllib.request.Request(self.base + "/mcp/" + SECRET, data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=10) as response:
            tools = {tool["name"]: tool for tool in json.loads(response.read())["result"]["tools"]}
        for name in ("airtap_observe", "airtap_execute", "airtap_unlock", "airtap_finish"):
            self.assertIn("workId", tools[name]["inputSchema"]["properties"], name)
        for name in ("airtap_observe", "airtap_execute"):
            self.assertIn("picture", tools[name]["inputSchema"]["properties"], name)


class Links(unittest.TestCase):
    def test_a_link_lasts_two_minutes_and_only_the_newest_32_are_kept(self):
        now = [0.0]
        pictures = Pictures(clock=lambda: now[0])
        name = pictures.add(b"x", "image/jpeg")
        self.assertGreaterEqual(len(name), 43)
        now[0] = LINK_SECONDS - 1
        self.assertEqual(pictures.get(name), (b"x", "image/jpeg"))
        now[0] = LINK_SECONDS
        self.assertIsNone(pictures.get(name))
        names = [pictures.add(b"y", "image/jpeg") for _ in range(33)]
        self.assertIsNone(pictures.get(names[0]))
        self.assertIsNotNone(pictures.get(names[-1]))


if __name__ == "__main__":
    unittest.main()
