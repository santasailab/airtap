"""Render the official Pi runtime in the package layout accepted by installed launchers.

Only the signed distribution uses the historical paths. Source installs keep
their existing service account, settings and command names. The two entry points
share the drivers, phone binding, controls, unlock checks and command journal.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
CHARGER = 'device/supercharger_device'
HARDWARE = 'device/hardware/ios_agent'
# Keep the older, app-assisted private connector separate from local MCP: it uses
# loopback, hosted authorization and its own guide. Never change the tool names.
LOCAL = {'private_mcp': 'local_mcp', 'mcp_server': 'local_tools',
         'private_guide': 'local_guide', 'private_guide_text': 'local_guide_text'}
BINDINGS = (
    ('airtap.charger', 'device.supercharger_device'), ('airtap.hardware', 'device.hardware'),
    ('airtap/hardware/', 'device/hardware/'),
    ('/usr/local/lib/airtap', '/usr/local/lib/supercharger-updater'),
    ('/var/lib/airtap/', '/var/lib/supercharger-device/'),
    ('/var/lib/airtap"', '/var/lib/supercharger-device"'),
    ('/var/log/airtap', '/var/log/supercharger-hardware'),
    ('/run/airtap-controls/', '/run/supercharger-setup/'),
    ('/run/airtap-setup/setup.sock', '/run/supercharger-local/setup.sock'),
    ('/run/airtap-', '/run/supercharger-'), ('/var/lib/airtap-', '/var/lib/supercharger-'),
    ('/etc/airtap', '/etc/supercharger'), ('/opt/airtap', '/opt/supercharger'),
    ('AIRTAP_STATE_DIR', 'SUPERCHARGER_DEVICE_STATE_DIR'), ('AIRTAP_', 'SUPERCHARGER_'),
    ('airtap.service', 'supercharger-device.service'), ('airtap-hid', 'supercharger-hid'),
    ('airtap-mirror', 'supercharger-mirror'), ('airtap-setup', 'supercharger-setup'),
    ('airtap-update', 'supercharger-update'), ('zz-airtap-', 'zz-supercharger-'),
    ('"airtap", "supercharger-setup"', '"supercharger-device", "supercharger-setup"'),
    ("'airtap', 'supercharger-update'", "'supercharger-device', 'supercharger-update'"),
    ('getpwnam("airtap")', 'getpwnam("supercharger")'), ('getgrnam("airtap")', 'getgrnam("supercharger")'),
    ("getpwnam('airtap')", "getpwnam('supercharger')"), ("getgrnam('airtap')", "getgrnam('supercharger')"),
    ('BLUETOOTH_NAME = "AirTap"', 'BLUETOOTH_NAME = "Meanwhile Charger"'),
    ('bluetooth_name="AirTap"', 'bluetooth_name="Meanwhile Charger"'),
)


def render(source):
    text = source.read_text()
    for old, new in BINDINGS:
        text = text.replace(old, new)
    if source.stem in LOCAL:
        for old, new in LOCAL.items():
            text = text.replace('from .' + old + ' import', 'from .' + new + ' import')
    if source.name == 'setup_page.py':
        # Previously installed signature verifiers only admit Python modules in this directory.
        text = text.replace('PAGE = (Path(__file__).with_name("setup_page.html")).read_bytes()',
                            'from .local_page import PAGE')
    return text.encode()


def welcome_page(template, setup):
    """Share the offline stylesheet and logo, never the private setup scripts or controls."""
    style = re.search(r'<style id="setup-styles">.*?</style>', setup, re.DOTALL)
    logo = re.search(r'<img id="setup-logo"[^>]* src="(data:image/png;base64,[A-Za-z0-9+/=]+)"', setup)
    if not style or not logo:
        raise ValueError('The first-boot page needs setup-styles and setup-logo from setup_page.html')
    return template.replace('<!-- setup styles -->', style[0]).replace('{{logo}}', logo[1])


def files(root=ROOT):
    payload = {}
    for source in sorted((root / 'firmware/connected').glob('*.py')):
        payload[f'{CHARGER}/{source.name}'] = source.read_bytes()
    for source in sorted((root / 'airtap/charger').glob('*.py')):
        if source.stem in {'__init__', '__main__', 'server'}:
            continue
        target = LOCAL.get(source.stem, source.stem)
        if f'{CHARGER}/{target}.py' in payload:
            raise ValueError('Conflicting source for ' + target)
        payload[f'{CHARGER}/{target}.py'] = render(source)
    page = (root / 'airtap/charger/setup_page.html').read_bytes()
    payload[f'{CHARGER}/local_page.py'] = f'PAGE = {page!r}\n'.encode()
    template = (root / 'firmware/connected/welcome_page.html').read_text()
    welcome = welcome_page(template, page.decode())
    payload[f'{CHARGER}/welcome_page.py'] = f'PAGE = {welcome!r}\n'.encode()
    payload[f'{CHARGER}/device-contract.json'] = (root / 'airtap/charger/device-contract.json').read_bytes()
    for source in sorted((root / 'airtap/hardware/ios_agent').glob('*.py')):
        payload[f'{HARDWARE}/{source.name}'] = render(source)
    for name in ('ios-agent-usb-reset', 'qvh-buffer-leak.patch', 'usbmuxd-valeria-config.patch'):
        payload[f'{HARDWARE}/usb/{name}'] = render(root / 'airtap/hardware/ios_agent/usb' / name)
    payload['device/hardware/calibrate.py'] = render(root / 'airtap/hardware/calibrate.py')
    # Match the prebuilt image. A change to these pins requires rebuilding the Python environment.
    payload['device/hardware/requirements.txt'] = (root / 'firmware/requirements.txt').read_bytes()
    return payload


def export(directory):
    payload = files()
    for name, data in payload.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return {name: hashlib.sha256(data).hexdigest() for name, data in sorted(payload.items())}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    print(json.dumps(export(parser.parse_args().directory), indent=2))
