"""Read nearby Wi-Fi and apply a personal connection through NetworkManager D-Bus."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Optional
import uuid

from dbus_fast import Message, MessageType, Variant

from . import BOOT_CHOICE, CONFIG, is_private
from .setup_protocol import (MAX_SCAN_NETWORKS, MAX_SCAN_RESULT_BYTES, SetupError,
                             json_bytes, validate_action, validate_scan_result)


NM = "org.freedesktop.NetworkManager"
ROOT = "/org/freedesktop/NetworkManager"
PROPERTIES = "org.freedesktop.DBus.Properties"
DEVICE = NM + ".Device"
ACTIVE = NM + ".Connection.Active"
WIRELESS = NM + ".Device.Wireless"
WIRED = NM + ".Device.Wired"
ACCESS_POINT = NM + ".AccessPoint"
NM_DEVICE_TYPE_ETHERNET = 1
NM_DEVICE_STATE_ACTIVATED = 100
MAX_SCAN_ACCESS_POINTS = 128
SCAN_TIMEOUT = 25
# How long a radio's first look is waited for once it has begun. One took 2.8 s on a test charger.
FIRST_LOOK_SECONDS = 8
# An iPhone on the charging cable is also a network (driver ipheth). With Personal Hotspot on, NetworkManager
# made it the charger's internet and DNS: screenshots went over mobile data, and the network vanished the
# moment capture re-connected the phone. During setup that looked like a charger already online (a new
# charger got 172.20.10.10 from the phone 5 s after plug-in, the app offered to keep that connection, and
# 105 s later it was gone and the last step waited on a charger with no internet). A profile without
# addresses keeps the cable network unused; joining the phone's hotspot over Wi-Fi still works.
PHONE_CABLE_NETWORK = "SuperCharger iPhone cable"
PHONE_CABLE_NETWORK_UUID = str(uuid.uuid5(uuid.NAMESPACE_URL, "supercharger:iphone-cable-network"))
# With an iPad on the cable and no Ethernet, setup reported Ethernet. The likely cause, not yet confirmed on a
# charger, is a USB network that a driver other than ipheth takes (such as cdc_ncm). Any network whose USB device
# is made by Apple is treated as the phone or tablet on the cable, whatever driver took it.
SYS_CLASS_NET = Path("/sys/class/net")
APPLE_USB_VENDOR = "05ac"


def apple_usb_interface(name) -> bool:
    """True when the network interface `name` is a USB device made by Apple (an iPhone or iPad on the cable)."""
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,15}", name):
        return False
    try:
        node = (SYS_CLASS_NET / name / "device").resolve(strict=True)
    except OSError:
        return False
    for _ in range(8):  # interface -> USB interface -> USB device, plus hubs
        try:
            if (node / "idVendor").read_text().strip().lower() == APPLE_USB_VENDOR:
                return True
        except OSError:
            pass
        if node.parent == node:
            break
        node = node.parent
    return False


def scan_security(flags, wpa, rsn, mode):
    """Use NetworkManager security flags; never label enterprise/WEP/OWE as open."""
    if mode != 2 or any(type(value) is not int or not 0 <= value <= 0xffffffff for value in (flags, wpa, rsn)):
        return "unsupported"
    security = wpa | rsn
    if security & (0x200 | 0x800 | 0x1000 | 0x2000) or security & ~0x3fff:
        return "unsupported"
    if rsn & 0x400:
        return "sae"
    if security & 0x100:
        return "wpa-psk"
    return "open" if not flags & 1 and not security else "unsupported"


def object_path(value, prefix):
    if not isinstance(value, str) or not value.startswith(prefix + "/") or not re.fullmatch(r"/[A-Za-z0-9_/]+", value):
        raise SetupError("wifi_unavailable", "Wi-Fi setup is unavailable. Try again.")
    return value


def charger_hostname(device_id: Optional[str]) -> Optional[str]:
    """DHCP client hostname (`airtap-charger-<last4>`) shown in home Wi-Fi router apps."""
    if not device_id:
        return None
    candidate = device_id.strip()
    if not candidate:
        return None
    if len(candidate) >= 4 and re.fullmatch(r"[0-9a-fA-F]{4}", candidate[-4:]):
        suffix = candidate[-4:].lower()
    else:
        suffix = hashlib.sha256(("airtap-charger:" + candidate).encode("utf-8")).hexdigest()[-4:]
    return "airtap-charger-" + suffix


class NetworkManagerWiFi:
    def __init__(self, bus, *, device_id: Optional[str] = None, clock=time.monotonic, sleep=asyncio.sleep, boot_clock=None):
        self.bus, self.clock, self.sleep = bus, clock, sleep
        self.dhcp_hostname = charger_hostname(device_id)
        self.boot_clock = boot_clock or (lambda: time.clock_gettime(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC)))

    async def call(self, path, interface, member, signature="", body=None):
        try:
            response = await asyncio.wait_for(self.bus.call(Message(destination=NM, path=path, interface=interface,
                member=member, signature=signature, body=body or [])), timeout=5)
            if response.message_type != MessageType.METHOD_RETURN:
                raise ValueError()
            return response.body
        except (Exception, asyncio.TimeoutError):
            # D-Bus errors can include SSIDs or secrets. Never forward their text.
            raise SetupError("wifi_failed", "Wi-Fi setup failed. Check the network and password.") from None

    async def keep_phone_cable_network_unused(self):
        settings = ROOT + "/Settings"
        try:
            await self.call(settings, NM + ".Settings", "GetConnectionByUuid", "s", [PHONE_CABLE_NETWORK_UUID])
            return
        except SetupError:
            pass  # not saved yet
        await self.call(settings, NM + ".Settings", "AddConnection", "a{sa{sv}}", [{
            # Outranks the "Wired connection N" NetworkManager would otherwise create for the phone.
            "connection": {"id": Variant("s", PHONE_CABLE_NETWORK), "uuid": Variant("s", PHONE_CABLE_NETWORK_UUID),
                           "type": Variant("s", "802-3-ethernet"), "autoconnect": Variant("b", True),
                           "autoconnect-priority": Variant("i", 100)},
            "802-3-ethernet": {},
            "match": {"driver": Variant("as", ["ipheth"])},
            "ipv4": {"method": Variant("s", "disabled")}, "ipv6": {"method": Variant("s", "disabled")},
        }])

    async def ethernet_link_state(self) -> str:
        """Inspect physical Ethernet devices via NetworkManager, excluding an iPhone or iPad on the USB cable.

        Returns `"connected"` when an 802.3 Ethernet interface is activated, `"carrier"` when a
        physical link is detected while waiting on DHCP, or `"unplugged"` otherwise.
        """
        try:
            devices = await self.call(ROOT, NM, "GetDevices")
            if len(devices) != 1 or not isinstance(devices[0], list) or len(devices[0]) > 16:
                return "unplugged"
            saw_carrier = False
            for raw_path in devices[0]:
                path = object_path(raw_path, ROOT + "/Devices")
                if await self.property(path, DEVICE, "DeviceType") != NM_DEVICE_TYPE_ETHERNET:
                    continue
                try:
                    driver = await self.property(path, DEVICE, "Driver")
                except SetupError:
                    driver = None
                if driver == "ipheth":
                    continue
                try:
                    interface = await self.property(path, DEVICE, "Interface")
                except SetupError:
                    interface = None
                if apple_usb_interface(interface):
                    continue
                if await self.property(path, DEVICE, "State") == NM_DEVICE_STATE_ACTIVATED:
                    return "connected"
                try:
                    if await self.property(path, WIRED, "Carrier") is True:
                        saw_carrier = True
                except SetupError:
                    pass
            return "carrier" if saw_carrier else "unplugged"
        except SetupError:
            return "unplugged"

    async def warm_up(self):
        """Best-effort: turn on the managed Wi-Fi radio and request an initial background scan.

        Factory images ship with WirelessEnabled=false. Warming the radio at setup startup (and
        after phone binding) avoids a 5-8 s wait for radio bring-up and first scan when Step 2
        requests nearby networks. Never raises.
        """
        try:
            devices = await self.call(ROOT, NM, "GetDevices")
            if len(devices) != 1 or not isinstance(devices[0], list) or len(devices[0]) > 16:
                return False
            wireless = []
            for path in devices[0]:
                path = object_path(path, ROOT + "/Devices")
                if await self.property(path, DEVICE, "DeviceType") == 2:
                    wireless.append(path)
            if len(wireless) != 1 or await self.property(wireless[0], DEVICE, "Managed") is not True:
                return False
            if await self.property(ROOT, NM, "WirelessHardwareEnabled") is not True:
                return False
            if await self.property(ROOT, NM, "WirelessEnabled") is not True:
                await self.call(ROOT, PROPERTIES, "Set", "ssv", [NM, "WirelessEnabled", Variant("b", True)])
            try:
                await self.call(wireless[0], WIRELESS, "RequestScan", "a{sv}", [{}])
            except SetupError:
                pass  # NetworkManager throttles scans or is still bringing the radio up; either is fine.
            return True
        except SetupError:
            return False

    async def property(self, path, interface, name):
        body = await self.call(path, PROPERTIES, "Get", "ss", [interface, name])
        if len(body) != 1 or not isinstance(body[0], Variant):
            raise SetupError("wifi_unavailable")
        return body[0].value

    async def _scan_call(self, authorization, *args):
        authorization.ensure_authorized()
        try:
            result = await self.call(*args)
        finally:
            authorization.ensure_authorized()
        return result

    async def _scan_property(self, authorization, path, interface, name, signature):
        body = await self._scan_call(authorization, path, PROPERTIES, "Get", "ss", [interface, name])
        if len(body) != 1 or not isinstance(body[0], Variant) or body[0].signature != signature:
            raise SetupError("wifi_unavailable", "Wi-Fi networks are unavailable. Try again.")
        return body[0].value

    async def _access_points(self, authorization, device):
        paths = await self._scan_call(authorization, device, WIRELESS, "GetAllAccessPoints")
        if len(paths) != 1 or not isinstance(paths[0], list) or len(paths[0]) > 4096:
            raise SetupError("wifi_unavailable", "Wi-Fi networks are unavailable. Try again.")
        return paths[0]

    async def scan(self, action, authorization):
        validate_action(action, "wifi.configure")
        if action != {"kind": "wifi.scan"}:
            raise SetupError("wrong_scope")
        authorization.ensure_authorized()
        try:
            async with asyncio.timeout(SCAN_TIMEOUT):
                return await self._scan(authorization)
        except TimeoutError:
            raise SetupError("wifi_scan_timeout", "Looking for Wi-Fi took too long. Try again or enter the network manually.") from None
        except SetupError as error:
            if error.code in {"authorization_expired", "wifi_disabled", "wifi_unavailable"}:
                raise
            raise SetupError("wifi_scan_failed", "Wi-Fi networks could not be read. Try again or enter the network manually.") from None

    async def _scan(self, authorization):
        devices = await self._scan_call(authorization, ROOT, NM, "GetDevices")
        if len(devices) != 1 or not isinstance(devices[0], list) or len(devices[0]) > 16:
            raise SetupError("wifi_unavailable", "The charger could not find its Wi-Fi adapter.")
        wireless = []
        for path in devices[0]:
            path = object_path(path, ROOT + "/Devices")
            if await self._scan_property(authorization, path, DEVICE, "DeviceType", "u") == 2:
                wireless.append(path)
        if len(wireless) != 1 or await self._scan_property(authorization, wireless[0], DEVICE, "Managed", "b") is not True:
            raise SetupError("wifi_unavailable", "The charger needs one managed Wi-Fi adapter.")
        device = wireless[0]
        if await self._scan_property(authorization, ROOT, NM, "WirelessHardwareEnabled", "b") is not True:
            raise SetupError("wifi_disabled", "The charger's Wi-Fi radio is off. Enable it and try again.")
        # A charger from the factory image starts with Wi-Fi off (NetworkManager.state says
        # WirelessEnabled=false in an earlier image), and only joining a network turned it on:
        # a new charger refused to list networks. Looking for them turns it on too.
        turned_on = await self._scan_property(authorization, ROOT, NM, "WirelessEnabled", "b") is not True
        if turned_on:
            await self._scan_call(authorization, ROOT, PROPERTIES, "Set", "ssv", [NM, "WirelessEnabled", Variant("b", True)])
        previous = await self._scan_property(authorization, device, WIRELESS, "LastScan", "x")
        wait = True
        try:
            await self._scan_call(authorization, device, WIRELESS, "RequestScan", "a{sv}", [{}])
        except SetupError:
            authorization.ensure_authorized()
            # NetworkManager throttles scans. A just-completed scan is still useful
            # when the buyer refreshes; never silently return an old cached list.
            age = self.boot_clock() * 1000 - previous
            if previous >= 0 and 0 <= age <= 30_000:
                wait = False
            elif not turned_on:
                raise
            # A radio turned on a moment ago cannot be asked yet, and looks by itself once it can: wait for that.
        if wait:
            # A radio that has never looked reports the start of its first look as a finished one: LastScan went
            # from -1 to a time 80 ms after the radio came on with no network listed, and moved again 2.8 s later
            # with 50 (a test charger, NetworkManager of Raspberry Pi OS 13). A new charger answered
            # the app's first request with an empty list, and Refresh then showed the networks. So a first look
            # is over at the second move, or once a network is listed; FIRST_LOOK_SECONDS bounds a place with none.
            began = None  # LastScan and the clock when a first look began
            while True:
                scanned = await self._scan_property(authorization, device, WIRELESS, "LastScan", "x")
                if scanned > previous:
                    if previous >= 0:
                        break
                    began = began or (scanned, self.clock())
                    if (scanned > began[0] or self.clock() - began[1] >= FIRST_LOOK_SECONDS
                            or (await self._access_points(authorization, device))):
                        break
                authorization.ensure_authorized()
                await self.sleep(0.25)
                authorization.ensure_authorized()
        paths = [await self._access_points(authorization, device)]
        truncated, networks = len(paths[0]) > MAX_SCAN_ACCESS_POINTS, {}
        for path in paths[0][:MAX_SCAN_ACCESS_POINTS]:
            path = object_path(path, ROOT + "/AccessPoint")
            try:
                values = await self._scan_call(authorization, path, PROPERTIES, "GetAll", "s", [ACCESS_POINT])
            except SetupError:
                authorization.ensure_authorized()
                continue  # Access points may disappear between discovery and reading.
            if len(values) != 1 or not isinstance(values[0], dict) or len(values[0]) > 32:
                continue
            values = values[0]
            signatures = {"Ssid": "ay", "Strength": "y", "Flags": "u", "WpaFlags": "u", "RsnFlags": "u", "Mode": "u"}
            if any(not isinstance(values.get(name), Variant) or values[name].signature != signature
                   for name, signature in signatures.items()):
                continue
            try:
                raw = bytes(values["Ssid"].value)
                ssid = raw.decode("utf-8")
            except (TypeError, ValueError, UnicodeError):
                continue
            if not 1 <= len(raw) <= 32 or not ssid.isprintable():
                continue
            signal = values["Strength"].value
            if type(signal) is not int or not 0 <= signal <= 100:
                continue
            security = scan_security(*(values[name].value for name in ("Flags", "WpaFlags", "RsnFlags", "Mode")))
            identity = ssid, security
            candidate = {"ssid": ssid, "security": security, "signal": signal, "selectable": security != "unsupported"}
            if identity not in networks or signal > networks[identity]["signal"]:
                networks[identity] = candidate
        ordered = sorted(networks.values(), key=lambda value: (-value["signal"], value["ssid"], value["security"]))
        result = {"stage": "wifi_networks", "instruction": "Choose your Wi-Fi network, or enter it manually.",
                  "networks": ordered[:MAX_SCAN_NETWORKS], "truncated": truncated or len(ordered) > MAX_SCAN_NETWORKS}
        while len(json_bytes(result)) > MAX_SCAN_RESULT_BYTES:
            result["networks"].pop()
            result["truncated"] = True
        authorization.ensure_authorized()
        return validate_scan_result(result)

    async def configure(self, action, authorization):
        validate_action(action, "wifi.configure")
        authorization.ensure_authorized()
        # Reserve time for cancellation, rollback and confirmation before the
        # local grant can expire and the server can admit ordinary phone work.
        if authorization.remaining_seconds() < 150:
            raise SetupError("authorization_expired", "Reconnect and authorize Wi-Fi setup again.")
        try:
            async with asyncio.timeout(60):
                return await self._configure(action, authorization)
        except TimeoutError:
            raise SetupError("wifi_timeout", "Wi-Fi setup timed out. Check the network and try again.") from None

    async def _configure(self, action, authorization):
        devices = await self.call(ROOT, NM, "GetDevices")
        if len(devices) != 1 or not isinstance(devices[0], list) or len(devices[0]) > 16:
            raise SetupError("wifi_unavailable", "The charger could not find its Wi-Fi adapter.")
        wireless = []
        for path in devices[0]:
            path = object_path(path, ROOT + "/Devices")
            if await self.property(path, DEVICE, "DeviceType") == 2:
                wireless.append(path)
        if len(wireless) != 1 or await self.property(wireless[0], DEVICE, "Managed") is not True:
            raise SetupError("wifi_unavailable", "The charger needs one managed Wi-Fi adapter.")
        device = wireless[0]
        if await self.property(ROOT, NM, "WirelessHardwareEnabled") is not True:
            raise SetupError("wifi_disabled", "Enable the charger's Wi-Fi radio and try again.")
        authorization.ensure_authorized()
        await self.call(ROOT, PROPERTIES, "Set", "ssv", [NM, "WirelessEnabled", Variant("b", True)])
        ipv4 = {"method": Variant("s", "auto")}
        ipv6 = {"method": Variant("s", "auto")}
        if self.dhcp_hostname:
            ipv4["dhcp-send-hostname"] = Variant("b", True)
            ipv4["dhcp-hostname"] = Variant("s", self.dhcp_hostname)
            ipv6["dhcp-send-hostname"] = Variant("b", True)
            ipv6["dhcp-hostname"] = Variant("s", self.dhcp_hostname)
        settings = {
            "connection": {"id": Variant("s", "SuperCharger Wi-Fi"), "uuid": Variant("s", str(uuid.uuid4())),
                           "type": Variant("s", "802-11-wireless"), "autoconnect": Variant("b", True)},
            "802-11-wireless": {"ssid": Variant("ay", action["ssid"].encode("utf-8")), "mode": Variant("s", "infrastructure")},
            "ipv4": ipv4, "ipv6": ipv6,
        }
        if action["security"] != "open":
            settings["802-11-wireless"]["security"] = Variant("s", "802-11-wireless-security")
            settings["802-11-wireless-security"] = {"key-mgmt": Variant("s", action["security"]),
                "psk": Variant("s", action["password"]), "psk-flags": Variant("u", 0)}
        authorization.ensure_authorized()
        # Delete profiles created after this checkpoint even if activation's
        # reply is lost before we learn the newly persisted connection path.
        checkpoint_body = await self.call(ROOT, NM, "CheckpointCreate", "aouu", [[device], 60, 0x02])
        if len(checkpoint_body) != 1:
            raise SetupError("wifi_unavailable")
        checkpoint = object_path(checkpoint_body[0], ROOT + "/Checkpoint")
        connection, active, successful = None, None, False
        try:
            authorization.ensure_authorized()
            activated = await self.call(ROOT, NM, "AddAndActivateConnection2", "a{sa{sv}}ooa{sv}",
                [settings, device, "/", {"persist": Variant("s", "disk"), "bind-activation": Variant("s", "none")}])
            if len(activated) != 3:
                raise SetupError("wifi_failed")
            connection = object_path(activated[0], ROOT + "/Settings")
            active = object_path(activated[1], ROOT + "/ActiveConnection")
            deadline = min(self.clock() + 60, self.clock() + authorization.remaining_seconds() - 30)
            while self.clock() < deadline:
                authorization.ensure_authorized()
                state = await self.property(active, ACTIVE, "State")
                if state == 2:
                    authorization.ensure_authorized()
                    await self.call(ROOT, NM, "CheckpointDestroy", "o", [checkpoint])
                    successful = True
                    return {"stage": "wifi_connected", "instruction": "Wi-Fi connected. The charger is checking its cloud connection."}
                if state == 4:
                    break
                await self.sleep(0.25)
            raise SetupError("wifi_failed", "Wi-Fi could not connect. Check the network and password.")
        finally:
            if not successful:
                if active is not None:
                    try:
                        await self.call(ROOT, NM, "DeactivateConnection", "o", [active])
                    except SetupError:
                        pass
                try:
                    await self.call(ROOT, NM, "CheckpointRollback", "o", [checkpoint])
                except SetupError:
                    pass  # NetworkManager also rolls back this device after the bounded 60-second checkpoint.
                if connection is not None:
                    try:
                        await self.call(connection, NM + ".Settings.Connection", "Delete")
                    except SetupError:
                        pass


# Private flash and Funnel setup also run in the existing signed root setup module.
PORT = 8790  # private_mcp's loopback port; Funnel publishes it on 443
HOST = re.compile(r'[a-z0-9-]+(\.[a-z0-9-]+)*\.ts\.net')
AUTH_KEY = re.compile(r'tskey-[A-Za-z0-9_-]{8,200}')
SECRET_PATTERN = re.compile(r'[A-Za-z0-9_-]{43,}')
STATE_DIR = Path('/var/lib/supercharger-device')
RETRY_SECONDS = 30


def note(*parts):
    """One fixed line in the journal. Never the key, the address or the secret."""
    print('private:', *parts, file=sys.stderr, flush=True)


def _write(path, text, mode):
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix='.private-')
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, 'w') as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def adopt(boot=BOOT_CHOICE, config=CONFIG):
    """Move a flash-time choice into /etc/supercharger. The marker comes first and stays even when the file
    is unreadable: a card flashed private never falls back to the cloud link."""
    if not boot.exists():
        return
    _write(config / 'private', '', 0o644)
    try:
        value = json.loads(boot.read_text())
        key = value.get('tailscaleAuthKey') if isinstance(value, dict) else None
    except (OSError, ValueError):
        key = None
    if isinstance(key, str) and AUTH_KEY.fullmatch(key):
        _write(config / 'tailscale-authkey', key + '\n', 0o600)
    else:
        note('the flashed choice has no usable Tailscale key; join by hand with `sudo tailscale up`')
    boot.unlink()


def publish(config=CONFIG, run=subprocess.run, which=shutil.which):
    """One try at publishing the phone tools; raises until Funnel serves them. Nothing to do off a private card."""
    if not (config / 'private').exists():
        return
    if which('tailscale') is None:
        raise RuntimeError('tailscale is not installed')

    def tailscale(*args):
        return run(['tailscale', *args], check=True, capture_output=True, text=True, timeout=60).stdout

    key = config / 'tailscale-authkey'
    # The image has Tailscale on every card but runs it only on private ones.
    run(['systemctl', 'start', 'tailscaled.service'], check=True, capture_output=True, text=True, timeout=60)
    status = json.loads(tailscale('status', '--json'))
    if status.get('BackendState') != 'Running':
        if not key.exists():
            raise RuntimeError('not signed in to Tailscale and no flashed key')
        tailscale('up', '--auth-key=file:' + str(key))
        status = json.loads(tailscale('status', '--json'))
    name = ((status.get('Self') or {}).get('DNSName') or '').rstrip('.')
    if not HOST.fullmatch(name):
        raise RuntimeError('Tailscale gave no ts.net name')
    tailscale('funnel', '--bg', str(PORT))
    _write(config / 'private-host', name + '\n', 0o644)
    key.unlink(missing_ok=True)  # the node is in the tailnet; the key is not needed on this card again


class LinkUnavailable(Exception):
    def __init__(self, code, instruction):
        super().__init__(code)
        self.code, self.instruction = code, instruction


def ensure_mcp_secret(state_dir=STATE_DIR, *, rotate=False):
    """Read or create the charger-local 256-bit MCP capability secret shared with private_mcp.py."""
    state_dir = Path(state_dir)
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = state_dir / 'private-mcp-secret'
    if not rotate:
        try:
            existing = path.read_text().strip()
            if SECRET_PATTERN.fullmatch(existing):
                return existing
        except OSError:
            pass
    secret = secrets.token_urlsafe(32)
    _write(path, secret + '\n', 0o600)
    try:
        owner = state_dir.stat()
        if hasattr(os, 'chown') and os.geteuid() == 0:
            os.chown(path, owner.st_uid, owner.st_gid)
    except OSError:
        pass
    return secret


def hand_over(config=CONFIG, run=subprocess.run, state_dir=STATE_DIR, *, rotate=False):
    """The capability address the owner adds to their AI (`https://<name>.ts.net/mcp/<secret>`), working with
    zero AirTap account. Handing it over ends onboarding; `rotate=True` replaces the secret and restarts the
    device service so the previous link stops working immediately."""
    if not (config / 'private').exists():
        raise LinkUnavailable('not_private', 'This charger works with AirTap\u2019s own assistant.')
    try:
        hardware = dict(line.split('=', 1) for line in (config / 'hardware.env').read_text().splitlines() if '=' in line)
    except OSError:
        hardware = {}
    # Setup binds the iPhone and pairs its keyboard; the controls are prepared later, for each use (phone_setup).
    if not (hardware.get('SUPERCHARGER_PHONE_SERIAL') and hardware.get('IOS_AGENT_PHONE_ADDRESS')):
        raise LinkUnavailable('phone_not_ready', 'Finish setting up your iPhone on the charger first.')
    try:
        host = (config / 'private-host').read_text().strip()
    except OSError:
        host = ''
    if not HOST.fullmatch(host):
        raise LinkUnavailable('link_not_ready', 'Your charger is still getting its address. Try again in a minute.')
    secret = ensure_mcp_secret(state_dir, rotate=rotate)
    url = 'https://{}/mcp/{}'.format(host, secret)
    first_handover = not (config / 'private-ready').exists()
    if first_handover:
        _write(config / 'private-ready', '', 0o644)
    if first_handover or rotate:
        run(['systemctl', 'restart', '--no-block', 'supercharger-device.service'], check=False, timeout=30)
        note('rotated MCP secret; restarting device service' if rotate and not first_handover
             else 'onboarding is over; the device service restarts to serve the phone tools')
    return url


def keep_published(sleep=time.sleep, attempt=publish):
    """Try until published: Wi-Fi arrives only during setup, after the first boot."""
    last = None
    while True:
        try:
            attempt()
            note('the phone tools are published')
            return
        except Exception as error:  # noqa: BLE001 - keep trying; only the fixed cause goes to the journal
            cause = type(error).__name__ + (': ' + str(error) if isinstance(error, RuntimeError) else '')
            if cause != last:
                note('not published yet ({}); trying every {} s'.format(cause, RETRY_SECONDS))
                last = cause
        sleep(RETRY_SECONDS)


def start_private_network():
    """Called once by the root setup service at start. Never stops setup."""
    try:
        adopt()
    except Exception as error:  # noqa: BLE001
        note('could not take the flashed choice ({})'.format(type(error).__name__))
    if is_private():
        threading.Thread(target=keep_published, name='private-network', daemon=True).start()
