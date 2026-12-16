"""HTTPS requests shared by offline setup and the running device link."""

from email.utils import parsedate_to_datetime
import json
import math
import os
from pathlib import Path
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

from .setup_protocol import CLOCK_SKEW_SECONDS


def validate_token(token: str) -> str:
    if not isinstance(token, str) or len(token) < 32 or token.lower() in {
        "replace-with-a-random-device-token", "your-long-random-device-token-here",
    } or token.startswith("CHANGE_ME"):
        raise ValueError("Set a unique device token of at least 32 characters")
    if "\n" in token or "\r" in token:
        raise ValueError("Device token cannot contain line breaks")
    return token


def _kind(error) -> str:
    """Why a link ended, for the log: this module's own fixed messages, and for any other error its class
    name only. Other exception text can carry addresses, phone identifiers or paths."""
    if isinstance(error, CloudLinkError):
        return str(error) + (': ' + error.cause if error.cause else '')
    reason = getattr(error, 'reason', None)  # urllib wraps the socket error that says what failed
    return type(reason if isinstance(reason, BaseException) else error).__name__


class CloudLinkError(RuntimeError):
    """Safe to report without leaking credentials, screenshots, or typed text."""

    def __init__(self, *args, cause=None):
        super().__init__(*args)
        self.cause = None if cause is None else _kind(cause)


class CloudLinkHTTPError(CloudLinkError):
    def __init__(self, status):
        self.status = status
        super().__init__('Cloud link request failed (HTTP {})'.format(status))


def _origin(url: str, allow_insecure_localhost: bool = False) -> str:
    if not isinstance(url, str):
        raise ValueError("Cloud link URL must be a string")
    parsed = urllib.parse.urlsplit(url)
    if (not parsed.hostname or parsed.username is not None or parsed.password is not None
            or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
        raise ValueError("Cloud link URL must be an origin without credentials or a path")
    if parsed.scheme != "https" and not (allow_insecure_localhost and parsed.scheme == "http"
                                            and parsed.hostname in {"127.0.0.1", "localhost", "::1"}):
        raise ValueError("Cloud link requires HTTPS; local HTTP is only for explicit simulation tests")
    parsed.port
    return url.rstrip("/")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        return None


def report_clock_needs_sync(date_header, now, elapsed):
    try:
        server_time = parsedate_to_datetime(date_header)
        return server_time.tzinfo is not None and abs(now - server_time.timestamp()) > CLOCK_SKEW_SECONDS + elapsed + 1
    except (TypeError, ValueError, OverflowError):
        return False


class DeviceHTTPS:
    def __init__(self, backend_url: str, device_id: str, token: str,
                 allow_insecure_localhost: bool = False, timeout: float = 35):
        self.backend_url = _origin(backend_url, allow_insecure_localhost)
        if not isinstance(device_id, str) or not 1 <= len(device_id) <= 256:
            raise ValueError("Device ID is required")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Cloud link timeout must be positive and finite")
        self.device_id, self.token, self.timeout = device_id, validate_token(token), timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        self.clock_needs_sync = False

    def post(self, path: str, body: dict) -> dict:
        if path not in {"/v1/device-link/poll", "/v1/device-link/report", "/v1/device-link/setup-complete",
                        "/v1/device-link/forgotten", "/v1/device-link/diagnostics",
                        "/v1/device-link/notification-watchers", "/v1/device-link/notification-batches",
                        "/v1/device-link/private-mcp", "/v1/device-link/private-mcp/access"}:
            raise ValueError("Unsupported cloud link route")
        headers = {"Content-Type": "application/json", "Accept": "application/json", "X-Meanwhile-App-Icons": "1", "X-Meanwhile-Shared-Documents": "1", "X-Meanwhile-Document-Checklists": "1",
                   "Authorization": "Bearer " + self.token}
        if path in {'/v1/device-link/poll', '/v1/device-link/report'}:
            completion = body.get('completed', {})
            result = completion.get('result')
            if isinstance(result, dict) and 'timing' in result:
                # Old servers ignore this header. The legacy result body stays valid even
                # when a server rolls back between requesting input and receiving its receipt.
                headers['X-Meanwhile-Completed-Timing'] = json.dumps(result['timing'], separators=(',', ':'))
                body = {**body, 'completed': {**completion, 'result': {k: v for k, v in result.items() if k != 'timing'}}}
        encoded = json.dumps(body, allow_nan=False).encode("utf-8")
        if path in {'/v1/device-link/poll', '/v1/device-link/report'}:
            # Old servers ignore this report header. It is readiness evidence only.
            headers['X-Meanwhile-Clock-Ms'] = str(int(time.time() * 1000))
        request = urllib.request.Request(self.backend_url + path, data=encoded, headers=headers)
        try:
            # The two the link loop sends between reports must not hold the next report up. A report that
            # carries a finished operation gets 15 s, the server's own wait for a report: an observe's result is
            # the whole screen, which a slow home upload cannot send in 5 s. ponytail: an upload slower
            # than 15 s still loses the link; a smaller screen or a separate upload would fix that.
            brief = path in {'/v1/device-link/report', '/v1/device-link/forgotten', '/v1/device-link/private-mcp',
                             '/v1/device-link/private-mcp/access',
                             '/v1/device-link/notification-watchers', '/v1/device-link/notification-batches'} and 'completed' not in body
            started = time.monotonic()
            with self._opener.open(request, timeout=min(5, self.timeout) if brief
                                   else min(15, self.timeout) if path in {'/v1/device-link/report', '/v1/device-link/diagnostics'}
                                   else self.timeout) as response:
                if path in {'/v1/device-link/poll', '/v1/device-link/report'} and self.backend_url.startswith('https://'):
                    # The HTTPS server's Date is a hint to nudge NTP, never an authorization clock.
                    self.clock_needs_sync = report_clock_needs_sync(
                        getattr(response, 'headers', {}).get('Date'), time.time(), time.monotonic() - started)
                if path in {"/v1/device-link/setup-complete", "/v1/device-link/forgotten", "/v1/device-link/private-mcp"} and response.status == 204:
                    return {}
                raw = response.read(8 * 1024 * 1024 + 1)
                if len(raw) > 8 * 1024 * 1024:
                    raise CloudLinkError("Cloud link response is too large")
                value = json.loads(raw)
                if not isinstance(value, dict):
                    raise CloudLinkError("Cloud link response is invalid")
                return value
        except urllib.error.HTTPError as error:
            raise CloudLinkHTTPError(error.code) from None
        except (OSError, ValueError) as error:
            raise CloudLinkError("Cloud link response is unavailable", cause=error) from None


def _atomic_config(path: Path, value: dict):
    path = Path(path)
    if path.is_symlink():
        raise ValueError("Device configuration cannot be a symlink")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".device-enrollment-", delete=False, mode="w") as file:
            temporary = Path(file.name)
            os.chmod(temporary, 0o600)
            json.dump(value, file, sort_keys=True)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
