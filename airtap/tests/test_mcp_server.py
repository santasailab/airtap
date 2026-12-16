"""Offline tests: only simulated phones, local HTTP, and optional SDK transports."""

import asyncio
import importlib.util
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from airtap.charger.adapters import Frame, SimulatedPhone
from airtap.charger.mcp_server import (
    DeviceProxy, DeviceUnavailable, create_mcp_server, dispatch, tool_definitions,
)
from airtap.charger.runtime import DeviceRuntime, InvalidRequest
from airtap.charger.server import create_server


TOKEN = "mcp-offline-test-token-with-over-32-characters"
HAS_MCP = importlib.util.find_spec("mcp") is not None


def command(observation, command_id="mcp-command"):
    return {"commandId": command_id, "sessionId": "mcp-session",
            "expectedObservationId": observation["id"],
            "action": {"kind": "tap", "x": 10, "y": 20, "direction": None,
                       "amount": None, "text": None, "key": None, "milliseconds": None}}


class RuntimeFixture(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.phone = SimulatedPhone()
        self.runtime = DeviceRuntime(self.phone, self.phone, Path(self.directory.name))
        self.server = create_server(self.runtime, TOKEN, port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:{}".format(self.server.server_port)
        self.proxy = DeviceProxy(self.url, TOKEN)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.runtime.close()
        self.directory.cleanup()


class ProxyTests(RuntimeFixture):
    def test_proxy_uses_canonical_observation_receipts_and_replay_protection(self):
        self.assertEqual(dispatch(self.proxy, "airtap_status", {})["mode"], "simulation")
        observation = dispatch(self.proxy, "airtap_observe", {"purpose": "act"})
        payload = {"command": command(observation)}
        first = dispatch(self.proxy, "airtap_execute", payload)
        self.assertEqual(first["status"], "executed")
        self.assertEqual(first, dispatch(self.proxy, "airtap_execute", payload))
        self.assertEqual(len(self.phone.actions), 1)
        payload["command"]["action"]["x"] = 30
        self.assertEqual(dispatch(self.proxy, "airtap_execute", payload)["status"], "rejected")
        self.assertEqual(len(self.phone.actions), 1)

    def test_learning_observation_never_primes_input(self):
        observation = self.proxy.observe("learn")
        self.assertEqual(self.proxy.execute(command(observation))["status"], "rejected")
        self.assertEqual(self.phone.actions, [])

    def test_wrong_credential_cannot_observe_or_act(self):
        invalid = DeviceProxy(self.url, "different-token-with-at-least-32-characters")
        with self.assertRaisesRegex(InvalidRequest, "HTTP 401"):
            invalid.observe("act")
        with self.assertRaisesRegex(InvalidRequest, "HTTP 401"):
            invalid.execute(command({"id": "made-up"}))
        self.assertEqual(self.phone.actions, [])

    def test_changed_screen_is_rejected_by_the_runtime(self):
        observation = self.proxy.observe("act")
        self.phone.screen = "cart"
        self.assertEqual(self.proxy.execute(command(observation))["status"], "rejected")
        self.assertEqual(self.phone.actions, [])


class ContractTests(unittest.TestCase):
    def test_local_url_and_credential_restrictions(self):
        for url in ["http://example.com", "http://127.0.0.1:8788/path", "http://user:pass@127.0.0.1",
                    "http://127.0.0.1?x=1", "http://127.0.0.1#fragment", "file:///tmp/device",
                    "http://127.0.0.1:65536"]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                DeviceProxy(url, TOKEN)
        with self.assertRaises(ValueError):
            DeviceProxy("http://127.0.0.1", "short")

    def test_invalid_arguments_never_reach_the_proxy(self):
        proxy = Mock()
        for name, arguments in [
            ("airtap_status", {"shell": "ls"}),
            ("airtap_observe", {"purpose": "act", "session": "invented"}),
            ("airtap_observe", {"purpose": []}),
            ("airtap_execute", {"command": {}, "enableInput": True}),
            ("create_session", {}), ("airtap_status", []),
        ]:
            with self.subTest(name=name, arguments=arguments), self.assertRaises(InvalidRequest):
                dispatch(proxy, name, arguments)
        self.assertEqual(proxy.mock_calls, [])

    def test_input_shape_rejects_shell_and_ambiguous_values_before_transport(self):
        proxy = DeviceProxy("http://127.0.0.1", TOKEN)
        payload = command({"id": "observation"})
        with patch.object(proxy, "_request") as transport:
            payload["action"]["x"] = True
            with self.assertRaises(InvalidRequest):
                proxy.execute(payload)
            payload["action"]["x"] = 10
            payload["executable"] = "sh"
            with self.assertRaises(InvalidRequest):
                proxy.execute(payload)
            transport.assert_not_called()

    def test_lost_response_preserves_identity_and_never_automatically_retries(self):
        proxy = DeviceProxy("http://127.0.0.1", TOKEN)
        payload = command({"id": "observation"})
        with patch.object(proxy, "_request", side_effect=DeviceUnavailable("private response")) as transport:
            result = proxy.execute(payload)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["commandId"], payload["commandId"])
        self.assertNotIn("private response", json.dumps(result))
        self.assertEqual(transport.call_count, 1)

    def test_redirect_is_not_followed_or_given_credentials(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        seen = []

        class Redirect(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                self.send_response(302 if self.path == "/health" else 200)
                self.send_header("Location", "/stolen")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            proxy = DeviceProxy("http://127.0.0.1:{}".format(server.server_port), TOKEN)
            with self.assertRaises(DeviceUnavailable):
                proxy.status()
            self.assertEqual(seen, ["/health"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_tools_expose_only_the_canonical_three_operations(self):
        definitions = tool_definitions()
        self.assertEqual([tool["name"] for tool in definitions],
                         ["airtap_status", "airtap_observe", "airtap_execute"])
        for tool in definitions:
            self.assertFalse(tool["inputSchema"]["additionalProperties"])
        command_schema = definitions[2]["inputSchema"]["properties"]["command"]
        self.assertFalse(command_schema["additionalProperties"])
        kinds = {variant["properties"]["kind"]["const"] for variant in command_schema["properties"]["action"]["oneOf"]}
        self.assertEqual(kinds, {"tap", "scroll", "drag", "type", "key", "wait"})


@unittest.skipUnless(HAS_MCP, "Install requirements_test.txt for SDK protocol tests")
class McpProtocolTests(RuntimeFixture):
    def test_official_client_lists_tools_and_executes_through_existing_runtime(self):
        from mcp import Client

        async def scenario():
            async with Client(create_mcp_server(self.proxy)) as client:
                tools = (await client.list_tools()).tools
                self.assertEqual(len(tools), 3)
                self.assertFalse(tools[2].input_schema["additionalProperties"])
                observed = await client.call_tool("airtap_observe", {"purpose": "act"})
                self.assertFalse(observed.is_error)
                payload = {"command": command(observed.structured_content)}
                first = await client.call_tool("airtap_execute", payload)
                again = await client.call_tool("airtap_execute", payload)
                self.assertEqual(first.structured_content["status"], "executed")
                self.assertEqual(first.structured_content, again.structured_content)
                self.assertEqual(len(self.phone.actions), 1)
                invalid = await client.call_tool("airtap_status", {"shell": "ls"})
                self.assertTrue(invalid.is_error)
                self.assertEqual(len(self.phone.actions), 1)
        asyncio.run(scenario())

    def test_image_content_preserves_bytes_and_observation_metadata(self):
        from mcp import Client
        import base64

        raw = b"synthetic-frame-bytes-with-no-phone-data"
        frame = Frame(1920, 1080, image=raw, mime_type="image/png")

        async def scenario():
            with patch.object(self.phone, "capture", return_value=frame):
                async with Client(create_mcp_server(self.proxy)) as client:
                    result = await client.call_tool("airtap_observe", {"purpose": "learn"})
            images = [content for content in result.content if content.type == "image"]
            self.assertEqual(len(images), 1)
            self.assertEqual(base64.b64decode(images[0].data), raw)
            self.assertEqual(images[0].mime_type, "image/png")
            self.assertEqual(result.structured_content["width"], 1920)
            self.assertEqual(result.structured_content["height"], 1080)
            self.assertIn("id", result.structured_content)
            self.assertNotIn("dataBase64", result.structured_content["image"])
        asyncio.run(scenario())

    def test_stdio_client_can_initialize_and_observe_without_stdout_noise(self):
        from mcp import Client, StdioServerParameters

        async def scenario():
            config = StdioServerParameters(command=sys.executable,
                args=["-m", "airtap.charger.mcp_server"],
                env={"AIRTAP_LOCAL_DEVICE_URL": self.url, "AIRTAP_DEVICE_TOKEN": TOKEN},
                cwd=str(Path(__file__).resolve().parents[2]))
            async with Client(config) as client:
                self.assertEqual(len((await client.list_tools()).tools), 3)
                response = await client.call_tool("airtap_observe", {"purpose": "learn"})
                self.assertFalse(response.is_error)
                self.assertIn("SIMULATED", response.structured_content["text"])
        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
