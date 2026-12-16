"""Small authenticated HTTP surface; all execution goes through DeviceRuntime."""

import hmac
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Type

from .runtime import DeviceRuntime, InvalidRequest


def validate_token(token: str) -> str:
    if not isinstance(token, str) or len(token) < 32 or token.lower() in {
        "replace-with-a-random-device-token", "your-long-random-device-token-here",
    } or token.startswith("CHANGE_ME"):
        raise ValueError("Set a unique device token of at least 32 characters")
    if "\n" in token or "\r" in token:
        raise ValueError("Device token cannot contain line breaks")
    return token


def handler_for(runtime: DeviceRuntime, token: str, mode: str = "simulation") -> Type[BaseHTTPRequestHandler]:
    secret = validate_token(token)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(30)

        def log_message(self, format: str, *args: object) -> None:
            # Avoid recording tokens, user goals, screenshots, or arbitrary input.
            return

        def _respond(self, status: int, value: object) -> None:
            body = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _authenticated(self) -> bool:
            supplied = self.headers.get("Authorization", "")
            if not hmac.compare_digest(supplied.encode("utf-8"), ("Bearer " + secret).encode("utf-8")):
                self.close_connection = True
                self._respond(401, {"error": "Unauthorized"})
                return False
            return True

        def _device_result(self, result: dict) -> None:
            if self.headers.get("X-AirTap-Step-Timing") != "1":
                result = {key: value for key, value in result.items() if key != "timing"}
            self._respond(200, result)

        def do_GET(self) -> None:
            if self.path == "/health":
                self._respond(200, {"status": "ok", "protocolVersion": "1", "mode": mode})
                return
            if not self._authenticated():
                return
            if self.path not in {"/v1/observation", "/v1/watch-observation"}:
                self._respond(404, {"error": "Not found"})
                return
            try:
                self._device_result(runtime.observe(for_action=self.path == "/v1/observation"))
            except Exception:
                self._respond(503, {"error": "Screen capture is unavailable"})

        def do_POST(self) -> None:
            if not self._authenticated():
                return
            if self.path != "/v1/actions":
                self.close_connection = True
                self._respond(404, {"error": "Not found"})
                return
            try:
                if self.headers.get_content_type() != "application/json":
                    raise InvalidRequest("Content-Type must be application/json")
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 128 * 1024:
                    raise InvalidRequest("Request body must contain 1..131072 bytes")
                body = self.rfile.read(length)
                if len(body) != length:
                    raise InvalidRequest("Request body ended early")
                def unique_object(pairs):
                    result = {}
                    for key, value in pairs:
                        if key in result:
                            raise InvalidRequest("Duplicate JSON object key")
                        result[key] = value
                    return result

                def invalid_constant(value):
                    raise InvalidRequest("Nonfinite JSON numbers are not supported")

                request = json.loads(body.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=invalid_constant)
                self._device_result(runtime.execute(request))
            except (ValueError, UnicodeDecodeError) as error:
                self.close_connection = True
                self._respond(400, {"error": str(error) if isinstance(error, InvalidRequest) else "Invalid JSON request"})
            except Exception:
                self._respond(503, {"error": "Device execution is unavailable"})

    return Handler


def create_server(runtime: DeviceRuntime, token: str, host: str = "127.0.0.1", port: int = 8788,
                  mode: str = "simulation") -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), handler_for(runtime, token, mode))
    server.daemon_threads = True
    return server
