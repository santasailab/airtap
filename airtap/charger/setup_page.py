"""The setup page: one web page on the MCP port, behind the same secret as the MCP address.

http://airtap.local:8790/setup/<secret> walks the person through setting up their iPhone and then shows the MCP
address to give their AI. The page asks this process for the state of setup about once a second and sends the
steps the person starts. What needs root is asked of the setup service (local_setup.SetupJobs) over a local
socket. In simulation mode a pretend charger (SimulatedSetup) answers instead, so the page can be tried without
a Pi or a phone.

The address holds the secret, so the page is no more open than the MCP address, which already controls the phone.
"""
import json
from pathlib import Path
import time

PAGE = (Path(__file__).with_name("setup_page.html")).read_bytes()


def _version(root):
    """The release in a checkout or a source install (install.sh copies VERSION); the build on a signed image."""
    try:
        return (root / "VERSION").read_text().strip()
    except OSError:
        pass
    try:  # the release folder on a signed image holds the package and its signed manifest
        build = json.loads((root / "manifest.json").read_bytes())["sequence"]
    except (OSError, ValueError, KeyError, TypeError):
        return "dev"
    return "build {}".format(build) if type(build) is int else "dev"


VERSION = _version(Path(__file__).resolve().parents[2])
SETUP_SOCKET = Path("/run/airtap-setup/setup.sock")
STEPS = ("connect", "calibrate", "cancel", "forget")
# Sent with the page. No referrer: the address holds the secret, and the page links to the docs on GitHub.
PAGE_HEADERS = (
    ("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; "
                                "frame-ancestors 'none'"),
    ("Referrer-Policy", "no-referrer"),
    ("X-Content-Type-Options", "nosniff"),
)


class SetupUnavailable(RuntimeError):
    """The setup service did not answer, or refused."""


class RootSetup:
    """Asks the root setup service (local_setup.serve_setup_page)."""

    def __init__(self, client=None):
        if client is None:
            from .controls_client import ControlsClient
            client = ControlsClient(SETUP_SOCKET)
        self.client = client

    def _ask(self, request):
        from .controls_client import ControlsUnavailable
        try:
            result = self.client._exchange(request, timeout=15, patience=15)
        except ControlsUnavailable as error:
            raise SetupUnavailable(str(error)) from None
        if "error" in result:
            raise SetupUnavailable(result.get("message") or result["error"])
        return result

    def state(self):
        return self._ask({"operation": "state"})

    def step(self, step):
        if step not in STEPS:
            raise ValueError("Unknown setup step")
        if step in ("connect", "calibrate"):
            return self._ask({"operation": "start", "step": step})
        return self._ask({"operation": step})


class SimulatedSetup:
    """A pretend charger for trying the page without hardware. Each step takes a few seconds:
    "connect" waits for Trust, then for Bluetooth pairing; "calibrate" measures; then the phone is set up."""

    NAME = "AirTap SIM1"
    WAIT = 3.0

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.bound = self.complete = False
        self.job, self.started = None, 0.0

    def _advance(self):
        job = self.job
        if job is None or not job["running"]:
            return
        elapsed = self.clock() - self.started
        if job["step"] == "connect" and elapsed >= 2 * self.WAIT:
            job.update(running=False, stage="ready_to_calibrate", instruction="enable_assistive_touch_keep_screen_still_and_complete")
            self.bound = True
        elif job["step"] == "calibrate" and elapsed >= self.WAIT:
            job.update(running=False, stage="complete", instruction="phone_setup_complete")
            self.complete = True

    def state(self):
        from .setup_cli import say
        self._advance()
        job = None if self.job is None else dict(self.job)
        if job is not None:
            job["message"] = say(job["instruction"], self.NAME) if job["instruction"] else None
        pairing = bool(job and job["running"] and job["step"] == "connect" and self.clock() - self.started >= self.WAIT)
        connected = "connected" if self.bound or pairing else "disconnected"
        return {"phone": {"usb": connected, "bluetooth": "connected" if self.bound else "disconnected",
                          "screen": "fresh" if self.bound else "unknown", "setupComplete": self.complete,
                          "reason": "ready" if self.complete else "setup_required"},
                "bound": self.bound, "pairing": pairing, "bluetoothName": self.NAME, "job": job}

    def step(self, step):
        if step not in STEPS:
            raise ValueError("Unknown setup step")
        self._advance()
        if step == "forget":
            self.bound = self.complete = False
            self.job = None
        elif step == "cancel":
            if self.job and self.job["running"]:
                self.job.update(running=False, error="cancelled", instruction="setup_stopped")
        elif not (self.job and self.job["running"]):
            self.job = {"step": step, "running": True, "stage": None, "error": None, "instruction": None}
            self.started = self.clock()
        return self.state()
