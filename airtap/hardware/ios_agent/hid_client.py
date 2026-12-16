"""Tiny client for the HID daemon's Unix socket (used by iosctl and the MCP server)."""
import asyncio
import contextvars
import json
import re

from . import paths

expected_attachment = contextvars.ContextVar("expected_attachment", default=None)
input_scope = contextvars.ContextVar("input_scope", default=None)


class HidError(Exception):
    """`code` is the daemon's fixed word for an input it did not send (hid_core.refusal), when it gave one.
    The sentence can be built from an exception, so a log takes the word and never the sentence."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,40}", code) else None


async def call(cmd: str, timeout: float = 120.0, **kwargs) -> dict:
    """Send one command; raise HidError on failure or if the daemon is down."""
    try:
        reader, writer = await asyncio.open_unix_connection(paths.HID_SOCKET)
    except (FileNotFoundError, ConnectionRefusedError, PermissionError) as e:
        raise HidError(f"HID daemon not reachable at {paths.HID_SOCKET}: {e}") from e
    try:
        request = {"cmd": cmd, **kwargs}
        if expected_attachment.get() is not None:
            request["expected_attachment"] = expected_attachment.get()
        if input_scope.get() is not None:
            request["input_scope"] = dict(input_scope.get())
        writer.write((json.dumps(request) + "\n").encode())
        await writer.drain()
        try:
            line = await asyncio.wait_for(reader.readline(), timeout)
        except TimeoutError:
            raise HidError(f"HID daemon did not answer within {timeout:.0f} s; the command may still be running. "
                           "Check status; use emergency_stop if input continues.") from None
    finally:
        writer.close()
    if not line:
        raise HidError("HID daemon closed the connection")
    resp = json.loads(line)
    if not resp.get("ok", False) and "error" in resp:
        raise HidError(resp["error"], resp.get("code"))
    return resp


def call_sync(cmd: str, **kwargs) -> dict:
    return asyncio.run(call(cmd, **kwargs))
