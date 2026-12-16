"""Give local phone work the same touch reader and cancellable input as connected work."""

from contextlib import contextmanager
import logging
import secrets
import threading
import time

from airtap.hardware.ios_agent import hid_client

from .phone_use import LOSS_GRACE_SECONDS, PhoneUseMonitor
from .runtime import InvalidRequest

LOG = logging.getLogger(__name__)


class PhoneHeld(InvalidRequest):
    def __init__(self, reason):
        self.reason = reason
        super().__init__("The person is using the phone. Wait until it is idle, then look again."
                         if reason == "phone_in_use" else "Phone activity is unavailable. Check the phone and look again.")


def _release():
    try:
        hid_client.call_sync("release", timeout=5)
    except Exception:
        LOG.warning("Could not release the phone keyboard")


class LocalControl:
    """One cancellation marker per uninterrupted use, shared with the HID daemon and calibration worker."""

    def __init__(self, guard, retired, release=_release):
        self.guard, self.retired, self.release = guard, retired, release
        self.lock = threading.Lock()
        self.monitor = PhoneUseMonitor(guard.expected_serial, self.interrupt)
        self.attachment = self.marker = self.reason = None
        self.old = []

    def _stop(self, reason):
        if self.marker is not None:
            try:
                self.marker.touch(mode=0o600)
                self.old.append((time.monotonic() + 125, self.marker))
            except OSError:
                LOG.exception("Failed to revoke local input")
            self.marker = None
        self.reason = reason

    def interrupt(self, attachment, reason):
        # Never wait for the move lock or the keyboard on the reader thread.
        with self.lock:
            if self.marker is None or attachment != self.attachment:
                return False
            self._stop(reason)
            if reason == "phone_in_use":
                self.monitor.hold(attachment)
        threading.Thread(target=self.release, daemon=True).start()
        return True

    def finish(self):
        with self.lock:
            self._stop(None)
            self.attachment = None

    def close(self):
        self.finish()
        self.monitor.close()

    def _attached(self):
        try:
            return self.guard.attachment_id()
        except Exception:
            return None

    def tick(self):
        # Keep the reader warm and notice a disconnect even between requests.
        attachment = self._attached()
        with self.lock:
            if self.attachment != attachment and self.marker is not None:
                self._stop("phone_activity_unavailable")
            while self.old and self.old[0][0] <= time.monotonic():
                self.old.pop(0)[1].unlink(missing_ok=True)
        self.monitor.state(attachment)

    def _idle(self, attachment):
        if attachment is None:
            raise PhoneHeld("phone_activity_unavailable")
        state = self.monitor.state(attachment)
        if state == "checking":
            until = time.monotonic() + LOSS_GRACE_SECONDS
            while state == "checking" and time.monotonic() < until:
                time.sleep(0.1)
                state = self.monitor.state(attachment)
        if state != "idle":
            raise PhoneHeld("phone_in_use" if state == "active" else "phone_activity_unavailable")

    def check(self):
        """Called by the runtime immediately before input, including every follow-up tap."""
        scope = hid_client.input_scope.get()
        attachment = self._attached()
        with self.lock:
            if self.attachment != attachment and self.marker is not None:
                self._stop("phone_activity_unavailable")
            if self.marker is None or not scope or scope["cancelFile"] != str(self.marker):
                raise PhoneHeld(self.reason or "phone_activity_unavailable")
        self._idle(attachment)
        with self.lock:
            if str(self.marker) != scope["cancelFile"] or time.time() >= scope["expiresAt"]:
                raise PhoneHeld(self.reason or "phone_activity_unavailable")

    @contextmanager
    def operation(self, *, fresh):
        attachment = self._attached()
        self._idle(attachment)
        with self.lock:
            if self.attachment != attachment and self.marker is not None:
                self._stop("phone_activity_unavailable")
            if self.marker is None:
                if not fresh:
                    raise InvalidRequest("Look again with airtap_observe before using the phone.")
                self.attachment, self.reason = attachment, None
                self.marker = self.retired / (secrets.token_hex(32) + ".stop")
                self.monitor.task_started()
            scope = {"cancelFile": str(self.marker), "expiresAt": time.time() + 119}
        token = hid_client.input_scope.set(scope)
        try:
            self.check()
            yield
        finally:
            hid_client.input_scope.reset(token)


class Preparing(Exception):
    def __init__(self, calibrating):
        self.result = {"status": "preparing", "message": "The charger is getting the pointer ready. Look again shortly."}
        if calibrating:
            self.result.update(stage="calibrating", retryAfterSeconds=20)


class Preparation:
    """A slow calibration continues across looks. A new job never inherits the old job's preparation."""

    def __init__(self, client, wait=5):
        self.client, self.wait = client, wait
        self.lock = threading.Lock()
        self.pending = self.cancel_id = None

    def __call__(self):
        from concurrent.futures import Future
        from pathlib import Path

        scope = hid_client.input_scope.get()
        ident = Path(scope["cancelFile"]).stem if scope else None
        with self.lock:
            if self.pending is not None and self.cancel_id != ident:
                if not self.pending.done():
                    raise Preparing(False)
                self.pending = None
            if self.pending is None:
                self.cancel_id = ident
                self.pending = Future()
                threading.Thread(target=self._prepare, args=(self.pending, ident), daemon=True).start()
            pending = self.pending
        try:
            return pending.result(timeout=self.wait)
        except TimeoutError:
            if pending.done():
                return pending.result()
            try:
                calibrating = self.client.status()["controlsState"] == "calibrating"
            except Exception:
                calibrating = False
            raise Preparing(calibrating) from None
        finally:
            with self.lock:
                if self.pending is pending and pending.done():
                    self.pending = None

    def _prepare(self, pending, ident):
        try:
            pending.set_result(self.client.private_prepare(ident))
        except Exception as error:
            pending.set_exception(error)
