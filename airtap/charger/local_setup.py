"""The root service: phone setup for the setup page, and control preparation for the MCP server.

The MCP server and the setup page run as the unprivileged `airtap` user. They ask this service, over two
local sockets that only root and `airtap` may use, for what needs root:

- /run/airtap-controls/controls.sock: before the first move of each use, check the phone on the cable and its
  Bluetooth link and reuse or measure the pointer calibration (controls.py, `private-prepare-controls`).
- /run/airtap-setup/setup.sock: the setup page's steps (SetupJobs). "connect" waits for the iPhone on the cable and
  its Trust, then holds the Bluetooth pairing window (PhoneSetup.bind); "calibrate" measures the pointer and turns
  input on (PhoneSetup.complete). A step runs in a thread for up to a few minutes while the page asks how it goes.

Nothing here listens on the network.
"""
import asyncio
from contextlib import nullcontext
import grp
import json
import math
import os
from pathlib import Path
import pwd
import signal
import stat
import sys
import threading
import time

from airtap.hardware.ios_agent import bluetoothd

from .controls import ControlsService, RootControlsServer, socket_peer_uid
from .phone_setup import PAIRING_OPEN, PhoneSetup, PhoneSetupError, settings
from .setup_page import SETUP_SOCKET
from .setup_activity import setup_activity
from .setup_protocol import decode64

SETUP_FILE = Path("/etc/airtap/setup.json")
HARDWARE_ENV = Path("/etc/airtap/hardware.env")
STATE_DIR = Path("/var/lib/airtap-setup")
SNAPSHOT_SECONDS = 2.0  # the page asks every second or two; one look at the phone serves a few of them


def read_setup(path=SETUP_FILE):
    """The charger's ID and its root-only key, written once by the installer."""
    value = json.loads(Path(path).read_text())
    if not isinstance(value, dict) or set(value) != {"deviceId", "setupKey"}:
        raise ValueError("{} must hold deviceId and setupKey".format(path))
    return value["deviceId"], decode64(value["setupKey"], 32)


class SetupJobs:
    """The setup page's steps, one at a time, each in a thread so the page can ask how it is going."""

    STEPS = ("connect", "calibrate")

    def __init__(self, phone=None, *, hardware_env=HARDWARE_ENV, clock=time.monotonic, start=None, activity=nullcontext):
        self.activity = activity
        self.phone, self.hardware_env, self.clock = phone, Path(hardware_env), clock
        self.lock = threading.Lock()
        self.job = None
        self.pairing = False
        self.cancelled = threading.Event()
        self.snapshot, self.snapshot_at = None, -math.inf
        self.start_thread = start or (lambda work: threading.Thread(target=work, name="setup-step", daemon=True).start())

    def pairing_changed(self, state):
        """PhoneSetup(on_pairing_change=...): the Bluetooth window opened or closed during "connect"."""
        self.pairing = state == PAIRING_OPEN

    def start(self, step):
        if step not in self.STEPS:
            raise ValueError("Unknown setup step")
        with self.lock:
            if self.job is not None and self.job["running"]:
                return self.state()  # one step at a time; the page shows the one running
            self.cancelled.clear()
            job = self.job = {"step": step, "running": True, "stage": None, "error": None, "instruction": None}
        work = self.phone.bind if step == "connect" else self.phone.complete

        def run():
            def ensure():
                if self.cancelled.is_set():
                    raise PhoneSetupError("cancelled", "setup_stopped")
            try:
                with self.activity():
                    try:
                        result = work(ensure_authorized=ensure)
                    finally:
                        # Release setup's USB video request before another step can start.
                        if step == "calibrate":
                            self.phone.release_capture()
                job.update(stage=result.get("stage"), instruction=result.get("instruction"))
            except PhoneSetupError as error:
                # PhoneSetup reports a refused `ensure` as an expired authorization.
                stopped = self.cancelled.is_set()
                job.update(error="cancelled" if stopped else error.code,
                           instruction="setup_stopped" if stopped else error.instruction)
            except Exception:  # noqa: BLE001 - say it failed; the journal has the trace
                job.update(error="setup_unavailable", instruction="retry_charger_setup")
            finally:
                self.pairing = False
                self.snapshot_at = -math.inf  # the next look is fresh
                job["running"] = False
        self.start_thread(run)
        return self.state()

    def cancel(self):
        self.cancelled.set()
        return self.state()

    def forget(self):
        from .setup_cli import forget_local_phone
        with self.lock:
            if self.job is not None and self.job["running"]:
                raise ValueError("A setup step is running")
            serial = self._bound()[0]
            with self.activity():
                forget_local_phone(self.phone, serial)
            self.job, self.snapshot_at = None, -math.inf
        return self.state()

    def _bound(self):
        try:
            values = settings(self.hardware_env)
        except Exception:  # noqa: BLE001 - not installed yet
            return "", ""
        return values.get("AIRTAP_PHONE_SERIAL", ""), values.get("IOS_AGENT_PHONE_ADDRESS", "")

    def _look(self):
        if self.clock() - self.snapshot_at >= SNAPSHOT_SECONDS:
            try:
                facts = self.phone.snapshot()
            except Exception:  # noqa: BLE001
                facts = {}
            self.snapshot = {key: facts.get(key) for key in ("usb", "bluetooth", "screen", "setupComplete", "reason")}
            self.snapshot_at = self.clock()
        return self.snapshot

    def state(self):
        from airtap.hardware.ios_agent.paths import bluetooth_name, device_id
        from .setup_cli import say
        serial, address = self._bound()
        try:
            configured = settings(self.hardware_env).get("IOS_AGENT_BLUETOOTH_NAME")
        except Exception:  # noqa: BLE001
            configured = None
        name = bluetooth_name(configured, device_id())
        job = None if self.job is None else dict(self.job)
        if job is not None:
            job["message"] = say(job["instruction"], name) if job["instruction"] else None
        return {"phone": self._look(), "bound": bool(serial and address), "pairing": self.pairing,
                "bluetoothName": name, "job": job}


async def serve_setup_page(jobs, path=SETUP_SOCKET, *, runtime_uid=None, runtime_gid=None, peer_uid=socket_peer_uid):
    """The setup page's socket: root-owned, readable and writable by the `airtap` group only."""
    runtime_uid = pwd.getpwnam("airtap").pw_uid if runtime_uid is None else runtime_uid
    runtime_gid = grp.getgrnam("airtap").gr_gid if runtime_gid is None else runtime_gid
    path = Path(path)
    path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    details = path.parent.lstat()
    if not stat.S_ISDIR(details.st_mode) or details.st_uid != os.geteuid():
        raise ValueError("The setup socket directory is not trusted")
    os.chown(path.parent, os.geteuid(), runtime_gid)
    path.parent.chmod(0o750)
    if path.exists() or path.is_symlink():
        path.unlink()

    async def handle(reader, writer):
        try:
            if peer_uid(writer) not in {0, runtime_uid}:
                raise PermissionError()
            request = json.loads(await asyncio.wait_for(reader.readline(), 5))
            operation = request.get("operation") if isinstance(request, dict) else None
            if operation == "state":
                response = await asyncio.to_thread(jobs.state)
            elif operation == "start" and request.get("step") in SetupJobs.STEPS:
                response = await asyncio.to_thread(jobs.start, request["step"])
            elif operation == "cancel":
                response = await asyncio.to_thread(jobs.cancel)
            elif operation == "forget":
                response = await asyncio.to_thread(jobs.forget)
            else:
                response = {"error": "not_understood"}
        except PermissionError:
            response = {"error": "not_authorized"}
        except ValueError as error:
            response = {"error": "refused", "message": str(error)}
        except Exception:  # noqa: BLE001
            response = {"error": "setup_unavailable"}
        try:
            writer.write(json.dumps(response, separators=(",", ":")).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_unix_server(handle, str(path))
    os.chown(path, os.geteuid(), runtime_gid)
    path.chmod(0o660)
    return server


async def serve():
    if os.geteuid() != 0:
        raise ValueError("The setup service must run as root")
    # bluetoothd's battery client asks the phone to pair outside the pairing window (bluetoothd.py).
    if bluetoothd.stop_battery_client():
        print("setup: bluetoothd is being started again without its battery client", file=sys.stderr, flush=True)
        await asyncio.sleep(20)  # systemd stops this service with bluetoothd and starts it again
        raise RuntimeError("bluetoothd was restarted")
    device_id, key = read_setup()
    jobs = SetupJobs(activity=setup_activity)
    phone = jobs.phone = PhoneSetup(on_pairing_change=jobs.pairing_changed)
    controls = ControlsService(device_id, key, phone, STATE_DIR)
    server = RootControlsServer(controls)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop.set)
    await server.start()
    page = await serve_setup_page(jobs)
    print("setup: ready for the MCP server and the setup page", file=sys.stderr, flush=True)
    try:
        await stop.wait()
    finally:
        jobs.cancel()
        page.close()
        await controls.close()
        await server.close()


def main():
    try:
        asyncio.run(serve())
    except Exception as error:  # noqa: BLE001 - systemd starts it again; say why in one line
        raise SystemExit("Setup service stopped ({}: {})".format(type(error).__name__, error)) from None


if __name__ == "__main__":
    main()
