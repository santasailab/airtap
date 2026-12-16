"""Explicit local pointer calibration; never called by an AI or watcher."""
import asyncio
import json
import os

from .ios_agent import hid_client
from .ios_agent.identity import USBPhoneGuard


async def calibrate(guard=None, pointer_factory=None, input_scope=None):
    if guard is None:
        serial = os.environ.get('AIRTAP_PHONE_SERIAL', '').replace('-', '').upper()
        guard = USBPhoneGuard(serial, os.environ.get('AIRTAP_STOP_FILE', '/var/lib/airtap-hardware/STOP'))
    if pointer_factory is None:
        from .ios_agent.pointer import Pointer
        pointer_factory = Pointer
    attachment = guard.attachment_id()
    token = hid_client.expected_attachment.set(attachment)
    scope_token = hid_client.input_scope.set(input_scope)
    try:
        result = await pointer_factory().calibrate()
        if guard.attachment_id() != attachment:
            raise RuntimeError('Phone attachment changed during calibration; retry with the intended phone')
        return result
    finally:
        hid_client.input_scope.reset(scope_token)
        hid_client.expected_attachment.reset(token)


def main():
    scope = os.environ.get('AIRTAP_SETUP_INPUT_SCOPE')
    result = asyncio.run(calibrate(input_scope=json.loads(scope) if scope else None))
    # Do not print the serial, screenshots, or fine-grained calibration record.
    print(json.dumps({'status': 'calibrated', 'width': result['width'], 'height': result['height']}))


if __name__ == '__main__':
    main()
