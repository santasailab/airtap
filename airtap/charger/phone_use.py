"""Watch the paired iPhone’s touchscreen locally and report whether it is idle."""

import logging
import re
import subprocess
import threading
import time

LOG = logging.getLogger(__name__)
# Wait this long after the last finger lift before resuming the task a touch stopped. A touch with no task on the phone
# holds nothing: a task used to wait 20 s behind "iPhone in use" when nothing was running as the person used
# the phone. A task that starts then is stopped by the next touch, and waits from there.
TOUCH_QUIET_SECONDS = 20
# After the touch reader (re)connects, how long without a touch before the phone counts as idle. Someone using the
# phone touches it within seconds, and any touch starts a hold. A phone often sits docked at home, where a 30 s
# wait on every reconnect only delayed watch requests nobody was in the way of.
# ponytail: a guess, not measured; raise it if the charger is seen taking the phone from someone reading.
RECONNECT_QUIET_SECONDS = 5
# Upper bound for a single Touching=1 hold without another touch log line. A dropped
# Touching=0 line under syslog burst pressure or palm cancellation must not deadlock
# the charger in phone_in_use indefinitely.
TOUCH_HOLD_MAX_SECONDS = 90
CONNECT_TIMEOUT = 10
RETRY_SECONDS = 3
# The touch reader's connection to the phone drops for a few seconds many times a day on every charger (5 to 58
# times a day each, over one week) with the phone on the cable and nobody touching it. Each drop was reported at
# once as "phone activity unavailable", and the server stopped the task that was running: three times in fifteen
# minutes on one charger, each then started again from the beginning ("your phone has disconnected from the
# charger ... then it would reconnect and continue").
# A reader lost while the phone was idle is now ridden through. It is started again at once, the link goes on
# reporting idle, and the hold is announced only if the reader is not back and quiet within LOSS_GRACE_SECONDS.
# Nothing is sent to the phone meanwhile: admission still sees `checking` and waits for it (grants.py), so the
# person's touch is never missed by an input, only by a wait. A reader lost during a touch is announced as before.
LOSS_GRACE_SECONDS = 8
LOSS_RETRY_SECONDS = 0.2
# Back after a ridden loss, this long without a touch before the phone counts as idle again. The phone was idle a
# moment ago, so the five seconds a first connection waits (RECONNECT_QUIET_SECONDS) are not asked for again.
LOSS_QUIET_SECONDS = 1.5
# The touchscreen driver produces these records. Bluetooth mouse/keyboard input,
# screen animations and notifications do not come from this driver.
CONTACT = re.compile(rb'\bbackboardd\((?:HSTouchHIDService|MultitouchHID)\)\[\d+\].*?'
                     rb'Dispatching (?:digitizer )?event with .*?\bTouching=([01])\b')


def _relay(serial):
    listed = subprocess.check_output(['idevice_id', '-l'], stderr=subprocess.DEVNULL, timeout=3).decode('ascii')
    udid = next((item for item in listed.splitlines() if item.replace('-', '').upper() == serial), None)
    if not udid:
        raise OSError('The configured iPhone is unavailable')
    return subprocess.Popen(['idevicesyslog', '-u', udid, '-x', '--no-colors', '-p', 'backboardd', '-m', 'Touching='],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


class PhoneUseMonitor:
    def __init__(self, serial, on_hold, *, clock=time.monotonic, relay=_relay):
        self.serial, self.on_hold, self.clock, self.relay = serial, on_hold, clock, relay
        self.lock = threading.Lock()
        self.attachment = self.reader = self.process = None
        # `on_hold` tells us when a running task needs an idle report as soon as the touch hold ends.
        self.connected = self.touching = self.seen_contact = self.closed = self.interrupted = False
        self.quiet_at = self.retry_at = self.connect_by = 0
        self.touch_started_at = None
        self.ask = False  # a task started mid-burst: its next touch asks on_hold again (task_started)
        self.reported = 'unset'
        # When a reader that was idle was lost on this attachment, until it is back and idle or the grace ends.
        self.lost_at = None
        self.announce = None  # an attachment whose loss outlasted the grace and is still to be told

    def state(self, attachment):
        """Admission and link reports both consult this clock for this USB attachment."""
        with self.lock:
            result = self._state(attachment)
            if result != self.reported:
                # One line per change: why a task waited for the person to put the phone down.
                self.reported = result
                LOG.info('Phone use: %s', result or 'no phone')
            announce, self.announce = self.announce, None
        if announce is not None:
            self.on_hold(announce, 'phone_activity_unavailable')
        return result

    def task_started(self):
        """A task took the phone while it was idle: its next touch stops it, even inside a burst that held nothing."""
        with self.lock:
            self.ask = True

    def hold(self, attachment):
        """A touch stopped a task: hold from now, before `on_hold` wakes the link to report it."""
        with self.lock:
            if self.attachment == attachment:
                self.interrupted = True

    def riding(self, attachment):
        """Whether a reader lost while idle is being waited for on this attachment (LOSS_GRACE_SECONDS)."""
        with self.lock:
            return self.lost_at is not None and self.attachment == attachment and not self.closed

    def reported_state(self, attachment):
        """What the link tells the server: idle through a ridden loss, the true state otherwise."""
        result = self.state(attachment)
        return 'idle' if result == 'checking' and self.riding(attachment) else result

    def report_delay(self, interval):
        """Limit the link's next wait to the interrupted task's quiet deadline."""
        with self.lock:
            if self.reported == 'active' and self.connected and self.interrupted and not self.touching:
                return min(interval, max(0, self.quiet_at - self.clock()))
            return interval

    def _state(self, attachment):
        # The caller (state) holds self.lock.
        now = self.clock()
        if self.attachment != attachment:
            self._detach()
            self.attachment = attachment
            self.quiet_at = 0
            self.retry_at = 0
        if self.closed or attachment is None:
            return None
        if self.lost_at is not None and now - self.lost_at >= LOSS_GRACE_SECONDS:
            # Not back in time: this is the loss it always was.
            self.lost_at = None
            if not self.connected or now < self.quiet_at:
                self.announce = attachment
        if self.reader and not self.connected and now >= self.connect_by:
            # The tool can wait indefinitely for a phone that disappeared at startup.
            self._detach()
            self.retry_at = now + RETRY_SECONDS
        if self.reader is None and now >= self.retry_at:
            self.connect_by = now + CONNECT_TIMEOUT
            self.reader = threading.Thread(target=self._listen, args=(attachment,), daemon=True)
            self.reader.start()
        if not self.connected:
            return 'checking'
        if self.touching and (self.touch_started_at is None or now - self.touch_started_at >= TOUCH_HOLD_MAX_SECONDS):
            self.touching = False
            self.touch_started_at = None
            LOG.warning('Phone touch hold expired after %ds without release', TOUCH_HOLD_MAX_SECONDS)
        if self.touching or now < self.quiet_at:
            if not self.seen_contact:
                return 'checking'
            self.lost_at = None  # a touch after a ridden loss is an ordinary hold
            if self.interrupted:
                return 'active'
        self.lost_at = None
        return 'idle'

    def _detach(self):
        if self.process is not None:
            self.process.kill()
        self.process = self.reader = None
        self.connected = self.touching = self.seen_contact = self.interrupted = False
        self.touch_started_at = None
        self.lost_at = self.announce = None

    def close(self):
        with self.lock:
            self.closed = True
            self._detach()

    def _listen(self, attachment):
        reader = threading.current_thread()
        process = None
        try:
            process = self.relay(self.serial)
            with self.lock:
                if self.reader is not reader:
                    return
                self.process = process
            for line in process.stdout:
                with self.lock:
                    if self.reader is not reader:
                        break
                    if line.startswith((b'[connected]', b'[connected:')):
                        self.connected = True
                        # Let a fresh relay settle and honor any touch hold already in progress.
                        quiet = LOSS_QUIET_SECONDS if self.lost_at is not None else RECONNECT_QUIET_SECONDS
                        self.quiet_at = max(self.quiet_at, self.clock() + quiet)
                        continue
                    if line.startswith(b'[disconnected'):
                        break
                    contact = CONTACT.search(line)
                    if not contact:
                        continue
                    now = self.clock()
                    still_touching = (self.touching and self.touch_started_at is not None
                                      and now - self.touch_started_at < TOUCH_HOLD_MAX_SECONDS)
                    first = self.ask or not self.seen_contact or (not still_touching and now >= self.quiet_at)
                    if first:
                        self.interrupted = self.ask = False
                    self.seen_contact = True
                    self.touching = contact[1] == b'1'
                    self.touch_started_at = now if self.touching else None
                    self.quiet_at = now + TOUCH_QUIET_SECONDS
                # Lines are read one at a time on this thread, so no later touch lands before the answer.
                if first and self.on_hold(attachment, 'phone_in_use'):
                    with self.lock:
                        if self.reader is reader:
                            self.interrupted = True
        except (OSError, subprocess.SubprocessError, UnicodeError):
            pass
        finally:
            with self.lock:
                lost = self.reader is reader and self.connected
                if self.reader is reader:
                    now = self.clock()
                    # Idle when it went, or already being ridden through: wait for it instead of announcing.
                    ride = lost and not self.closed and (self.lost_at is not None or (not self.touching and now >= self.quiet_at))
                    self.connected = self.touching = self.seen_contact = False
                    self.touch_started_at = None
                    self.process = self.reader = None
                    self.retry_at = now + (LOSS_RETRY_SECONDS if ride else RETRY_SECONDS)
                    if ride:
                        self.lost_at = now if self.lost_at is None else self.lost_at
                        lost = False
            if lost:
                self.on_hold(attachment, 'phone_activity_unavailable')
            if process is not None:
                process.kill()
                process.stdout.close()
                process.wait()
