"""Notice when the Bluetooth system service (bluetoothd) is replaced under a running daemon.

A daemon registers with bluetoothd: the HID daemon's pairing agent and GATT applications, or
setup's GATT service and advertisement. bluetoothd keeps those in memory. If it crashes and systemd
starts it again, they are gone, while the daemon that made them carries on and looks healthy: the phone
can no longer find or pair with the charger until something restarts the daemon. A restart someone asks
for (`systemctl restart bluetooth`) already takes the daemons with it through `Requires=`; a crash does
not. So each daemon remembers which bluetoothd it registered with and ends itself, for systemd to start
again, when a different one, or none, holds the name.
"""
import asyncio
import logging
from pathlib import Path
import subprocess

from dbus_fast import Message, MessageType

log = logging.getLogger("ios-agent.bluetoothd")

BLUEZ = "org.bluez"
UNKNOWN = object()  # the bus did not answer: nothing can be concluded


async def owner(bus):
    """The bus's own name for the bluetoothd now running, None when none is, UNKNOWN when the bus did not say."""
    try:
        reply = await asyncio.wait_for(bus.call(Message(
            destination="org.freedesktop.DBus", path="/org/freedesktop/DBus", interface="org.freedesktop.DBus",
            member="GetNameOwner", signature="s", body=[BLUEZ])), 5)
    except Exception:  # noqa: BLE001 - a slow or closed bus is not evidence about bluetoothd
        return UNKNOWN
    if reply.message_type == MessageType.METHOD_RETURN and len(reply.body) == 1 and isinstance(reply.body[0], str):
        return reply.body[0]
    if reply.message_type == MessageType.ERROR and reply.error_name == "org.freedesktop.DBus.Error.NameHasNoOwner":
        return None
    return UNKNOWN


def replaced(registered_with, now) -> bool:
    """Whether what this daemon registered is gone. Only a clear answer counts."""
    return registered_with is not UNKNOWN and now is not UNKNOWN and now != registered_with


async def watch(bus, registered_with, every: float = 5, sleep=asyncio.sleep) -> None:
    """Returns once bluetoothd is no longer the one this daemon registered with."""
    while True:
        await sleep(every)
        now = await owner(bus)
        if replaced(registered_with, now):
            log.critical("bluetoothd %s since this daemon registered with it; ending so it is started again",
                         "is not running" if now is None else "was restarted")
            return


# bluetoothd's battery client reads the iPhone's Battery Level the moment any link is up. The iPhone answers
# "Insufficient Authentication", and bluetoothd then asks the phone to pair by itself, with no pairing window
# open: iOS left the app's own pairing request unanswered for forty seconds afterwards (radio capture).
# A charger image made since then starts bluetoothd without that client (`prepare_hardware` in
# installer/bootstrap.py, the same line as here). A charger imaged earlier is put right here instead:
# an update over the air replaces /opt/airtap and nothing in /etc, and setup may not write there.
# /run is rebuilt at every start, so this runs once per start of the charger.
WITHOUT_BATTERY_CLIENT = "/usr/libexec/bluetooth/bluetoothd -P input,a2dp,avrcp,battery"
# Read after the image's own airtap.conf in /etc, whose ExecStart it replaces.
RUNTIME_DROP_IN = Path("/run/systemd/system/bluetooth.service.d/zz-airtap-no-battery-client.conf")


def reads_phone_battery(arguments) -> bool:
    """Whether a bluetoothd started with these arguments runs its battery client."""
    excluded = []
    for index, argument in enumerate(arguments):
        if argument in ("-P", "--noplugin") and index + 1 < len(arguments):
            excluded += arguments[index + 1].split(",")
        elif argument.startswith("--noplugin="):
            excluded += argument.split("=", 1)[1].split(",")
        elif argument.startswith("-P") and len(argument) > 2:
            excluded += argument[2:].split(",")
    return "battery" not in excluded


def stop_battery_client(run=subprocess.run, drop_in=RUNTIME_DROP_IN, proc=Path("/proc")) -> bool:
    """Have bluetoothd started again without its battery client, where it is running with it.

    True when the restart was asked for. It takes every daemon that needs bluetoothd with it (`Requires=`),
    the caller included, and systemd starts them again. Asked at most once per start of the charger: the
    file is what says it was done, so a bluetoothd that still has the client afterwards is left alone.
    """
    if drop_in.exists():
        return False
    pid = run(["systemctl", "show", "bluetooth.service", "--property=MainPID", "--value"],
              capture_output=True, text=True, timeout=10).stdout.strip()
    if not pid.isdigit() or pid == "0":
        return False
    arguments = [part.decode(errors="replace") for part in (proc / pid / "cmdline").read_bytes().split(b"\0") if part]
    if not arguments or not reads_phone_battery(arguments):
        return False
    drop_in.parent.mkdir(parents=True, exist_ok=True)
    drop_in.write_text("[Service]\nExecStart=\nExecStart=" + WITHOUT_BATTERY_CLIENT + "\n")
    run(["systemctl", "daemon-reload"], check=True, timeout=30)
    run(["systemctl", "--no-block", "restart", "bluetooth.service"], check=True, timeout=10)
    return True
