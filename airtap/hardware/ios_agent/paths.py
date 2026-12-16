"""Filesystem locations shared by every ios-agent component."""
import errno
import logging.handlers
import os
import stat
import time

RUN_DIR = os.environ.get("IOS_AGENT_RUN_DIR", "/run/ios-agent")
STATE_DIR = os.environ.get("IOS_AGENT_STATE_DIR", "/var/lib/ios-agent")
LOG_DIR = os.environ.get("IOS_AGENT_LOG_DIR", "/var/log/ios-agent")
CONFIG_DIR = os.environ.get("IOS_AGENT_CONFIG_DIR", "/etc/ios-agent")

HID_SOCKET = os.path.join(RUN_DIR, "hid.sock")
ESTOP_FLAG = os.path.join(STATE_DIR, "estop")  # exists => input paused
ADAPTER = os.environ.get("IOS_AGENT_ADAPTER", "hci0")


# Nothing kept in LOG_DIR is more than three days old (docs/troubleshooting.md, "Logs"):
# a file starts afresh once its first line is a day old, and goes two days after its last line.
KEEP_SECONDS = 3 * 86_400
ROLL_SECONDS = 86_400


def open_private(path, mode="a", **text):
    """Open a file this service writes where another account owns the folder: never through a link, and only a
    regular file. The keyboard service runs as root and keeps its log, lock and calibration in folders that
    belong to the runtime account, so a link left there must not point root's writes at another file."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_TRUNC if "w" in mode else os.O_APPEND)
    descriptor = os.open(path, flags, 0o660)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(errno.EINVAL, "Not a regular file", path)
        return os.fdopen(descriptor, mode, **text)
    except BaseException:
        os.close(descriptor)
        raise


class _KeptLog(logging.handlers.RotatingFileHandler):
    """Two files of 512 KB at most. The newer one starts afresh once its first line is a day old, and
    prune_kept drops the older one two days after its last line, so no line is kept more than three days.
    A warning is forced to disk at once: the lines just before a power cut are the ones worth having."""

    def __init__(self, path):
        super().__init__(path, maxBytes=512_000, backupCount=1)
        self._began = _first_line_time(path)
        self._share()

    def _open(self):
        return open_private(self.baseFilename, self.mode, encoding=self.encoding, errors=self.errors)

    def _share(self):
        # A root service's file is handed to the folder's group, so the AirTap runtime can read and prune it.
        # The open file is handed over, not its name: the name can be swapped for a link.
        if os.geteuid() == 0 and self.stream:
            try:
                os.fchown(self.stream.fileno(), -1, os.stat(LOG_DIR).st_gid)
            except OSError:
                pass

    def shouldRollover(self, record):
        return super().shouldRollover(record) or record.created - self._began >= ROLL_SECONDS

    def doRollover(self):
        super().doRollover()
        self._began = time.time()
        self._share()

    def emit(self, record):
        super().emit(record)
        if record.levelno >= logging.WARNING and self.stream:
            try:
                os.fsync(self.stream.fileno())
            except (OSError, ValueError):
                pass


def _first_line_time(path):
    """When a kept file's first line was written (its own local timestamp), or now for an empty or unreadable one."""
    try:
        with open(path, "rb") as file:
            first = file.readline(64).decode("ascii", "replace")
        return time.mktime(time.strptime(first[:19], "%Y-%m-%d %H:%M:%S"))
    except (OSError, ValueError, OverflowError):
        return time.time()


def keep_log(logger, name):
    """Also write this logger's lines to a file that survives a restart.

    The Pi keeps its journal in memory, so a power cut erased every line that
    could explain a dropped link or a trust prompt. Bounded in bytes and age
    (_KeptLog). Returns the handler, or None when the folder cannot be written:
    logging must never stop a service.
    """
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        handler = _KeptLog(os.path.join(LOG_DIR, name))
    except OSError:
        return None
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logger.addHandler(handler)
    return handler


class SaidOnChange:
    """A log line for a cause, written when the cause changes and not each time it is met.

    A refused input or a failed probe repeats every second for as long as its cause lasts. Written each
    time, it would push everything else out of a kept file, and as a warning it forces the SD card to write
    (_KeptLog). The same cause is written again after `again` seconds, with how often it was met since, and
    two causes that take turns are each written once in `quiet` seconds.

    `key` is the cause: a fixed word, never anything read from a request or from the phone.
    """

    def __init__(self, logger, again=600, quiet=10, clock=time.monotonic):
        self.logger, self.again, self.quiet, self.clock = logger, again, quiet, clock
        self.last = None  # the cause last written
        self._at = {}  # cause -> when it was last written
        self._met = 0  # times the last cause was met and not written

    def say(self, key, level, message, *args):
        """Write the line for `key` if it is news. Returns whether it was written."""
        now = self.clock()
        written = self._at.get(key)
        if written is not None and now - written < (self.again if key == self.last else self.quiet):
            self._met += key == self.last
            return False
        met, self._met = (self._met if key == self.last else 0), 0
        if len(self._at) >= 32:  # causes are fixed words; this only bounds a mistake
            self._at.clear()
        self.last, self._at[key] = key, now
        self.logger.log(level, message + (" (%d more since it was last written)" if met else ""), *args, *([met] if met else []))
        return True

    def over(self, level, message, *args):
        """The cause last written no longer holds: say so once, with the cause first. Nothing if none was written."""
        if self.last is None:
            return False
        cause, self.last, self._met = self.last, None, 0
        self.logger.log(level, message, cause, *args)
        return True


def prune_kept(now=None):
    """Drop what is more than three days old in LOG_DIR, for files whose service has written nothing lately.

    An older file goes two days after its last line. A newer file two days without a line, or a crash trace
    three days old, is emptied in place: its service writes with O_APPEND and keeps
    its file open, so the next line simply starts the emptied file. Never raises.
    """
    now = time.time() if now is None else now
    try:
        entries = list(os.scandir(LOG_DIR))
    except OSError:
        return
    for entry in entries:
        try:
            age = now - entry.stat().st_mtime
            idle = KEEP_SECONDS - ROLL_SECONDS
            if entry.name.endswith(".log.1") and age > idle:
                os.unlink(entry.path)
            elif entry.name.endswith(".log") and age > (KEEP_SECONDS if entry.name == "crash.log" else idle) and entry.stat().st_size:
                open_private(entry.path, "w").close()
        except OSError:
            continue


def crash_log(name="crash.log"):
    """An open file for a crash trace, begun again once it passes 256 KB or three days; None when the folder cannot be written."""
    path = os.path.join(LOG_DIR, name)
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        stale = os.path.exists(path) and (os.path.getsize(path) > 256_000 or time.time() - os.path.getmtime(path) > KEEP_SECONDS)
        return open_private(path, "w" if stale else "a")
    except OSError:
        return None


# What the phone shows under Settings, Bluetooth, and what setup tells the
# person to tap.
BLUETOOTH_NAME = "AirTap"


def bluetooth_name(configured=None, device=None):
    """The charger's Bluetooth label, as the phone's Settings › Bluetooth lists it.

    "AirTap" and the last four characters of the charger's ID, in capitals: "AirTap 1C9F". With one name for
    every charger, nobody in a room with several could tell which to tap: one person's iPhone once
    paired with a charger next to it in the middle of someone else's setup. A charger whose ID is not known keeps
    the bare name. A label set in IOS_AGENT_BLUETOOTH_NAME is kept as it is.
    """
    if configured and configured != BLUETOOTH_NAME and not configured.startswith("Walkie One Controls"):
        return configured
    end = (device or "")[-4:].upper()
    return BLUETOOTH_NAME + " " + end if end.isalnum() else BLUETOOTH_NAME


def device_id(setup_file=None):
    """This charger's ID, from the root-only setup record; None when it cannot be read.

    Both Bluetooth daemons set the adapter's name and setup tells the app what it is, so all three
    read the ID from the one place the setup service itself takes it from.
    """
    import json
    path = setup_file or os.environ.get("AIRTAP_SETUP_FILE", "/etc/airtap/setup.json")
    try:
        with open(path) as file:
            value = json.loads(file.read(4097)).get("deviceId")
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, str) and 1 <= len(value) <= 100 else None
