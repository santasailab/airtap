"""Tiny client for the HID daemon's Unix socket (used by iosctl and the MCP server)."""
import asyncio
from contextlib import contextmanager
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


_gesture_link = contextvars.ContextVar("gesture_link", default=None)


@contextmanager
def gesture():
    """Pin the first pointer command's link across the separate socket calls in one gesture."""
    token = _gesture_link.set("")
    try:
        yield
    finally:
        _gesture_link.reset(token)


async def call(cmd: str, timeout: float = 120.0, **kwargs) -> dict:
    """Send one command; raise HidError on failure or if the daemon is down."""
    try:
        reader, writer = await asyncio.open_unix_connection(paths.HID_SOCKET)
    except (FileNotFoundError, ConnectionRefusedError, PermissionError) as e:
        raise HidError(f"HID daemon not reachable at {paths.HID_SOCKET}: {e}") from e
    try:
        request = {"cmd": cmd, **kwargs}
        link = _gesture_link.get() if cmd.startswith("mouse_") else None
        if link is not None:
            request["gesture_link"] = link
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
    if link is not None:
        actual = resp.get("gesture_link")
        if not isinstance(actual, str) or not actual or (link and link != actual):
            raise HidError("Bluetooth link unavailable during gesture", "link_changed")
        _gesture_link.set(actual)
    return resp


def call_sync(cmd: str, **kwargs) -> dict:
    return asyncio.run(call(cmd, **kwargs))
