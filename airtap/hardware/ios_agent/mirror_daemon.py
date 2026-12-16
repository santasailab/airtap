"""Supervises UxPlay (the AirPlay receiver) and publishes mirroring state.

UxPlay decodes the iPhone's screen and hands raw video to a GStreamer sink
pipeline that we supply: it throttles to a few fps, encodes JPEG and keeps
the last few numbered files in FRAME_DIR. screen.py reads them. No display
is needed.

State is published atomically to RUN_DIR/mirror.json:
  idle       UxPlay is up and waiting for the iPhone
  connecting an AirPlay client connected, video not started yet
  mirroring  frames are flowing
Backends (MIRROR_BACKEND): "usb" (default) captures over the USB cable with qvh
(QuickTime-style capture, no Wi-Fi/PIN); "airplay" runs UxPlay as before.
Environment: UXPLAY_PIN (4 digits, strongly recommended), UXPLAY_NAME,
UXPLAY_RES (e.g. 1170x2532), FRAME_FPS (0 = every frame), FRAME_QUALITY.
"""
import asyncio
import collections
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import sys
import time
from typing import Literal, Optional

from airtap.charger.maintenance import maintenance_active

from . import paths
from .identity import HardwareUnavailable, PhoneAbsent, SAME_PLUG_IN_SECONDS, USBPhoneGuard, phone_id

log = logging.getLogger("ios-agent.mirror")

FRAME_DIR = os.path.join(paths.RUN_DIR, "frames")
STATE_FILE = os.path.join(paths.RUN_DIR, "mirror.json")
USB_CAPTURE_SILENT = "no frames (screen locked or asleep?)"

_NOISE = re.compile(r"^(request header|Content-|CSeq|DACP-ID|Active-Remote|User-Agent|Session|Transport|"
                    r"Public|Server|Date)", re.I)
_CONNECT = re.compile(r"connection request from (.+?) \((.+?)\) with deviceID")
_BEGIN = "Begin streaming to GStreamer video pipeline"
# UxPlay's wording for a finished session varies between versions; the TCP
# check below is the authoritative fallback.
_END = re.compile(r"(running is no longer true|raop_rtp_mirror exiting|Connection closed|closing connection|"
                  r"stopping video|Stopping video|mirror.*(stopped|exit)|teardown)", re.I)


def _write_state(state: dict) -> None:
    state["updated"] = time.time()
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def _clear_frames() -> None:
    shutil.rmtree(FRAME_DIR, ignore_errors=True)
    os.makedirs(FRAME_DIR, exist_ok=True)


def build_command(env=os.environ) -> list:
    fps = int(env.get("FRAME_FPS", "0"))  # 0 = encode every frame the phone sends
    quality = int(env.get("FRAME_QUALITY", "90"))
    rate = f"videorate drop-only=true ! video/x-raw,framerate={fps}/1 ! " if fps > 0 else ""
    pipeline = (f"videoconvert ! {rate}jpegenc quality={quality} ! "
                f"multifilesink location={FRAME_DIR}/f%06d.jpg max-files=30 post-messages=false")
    cmd = ["stdbuf", "-oL", "-eL", "uxplay",
           "-n", env.get("UXPLAY_NAME", "Pi Agent"), "-nh",
           "-as", "0", "-vd", "avdec_h264", "-fps", "15", "-reg", "-vs", pipeline]
    if env.get("UXPLAY_RES"):
        cmd += ["-s", env["UXPLAY_RES"]]
    if env.get("UXPLAY_PIN"):
        cmd += ["-pin", env["UXPLAY_PIN"]]
    else:
        log.warning("UXPLAY_PIN is not set: any device on the network can mirror to this Pi")
    return cmd


async def _established(pid: int) -> bool:
    """True if UxPlay has any established TCP connection (i.e. a client is attached)."""
    proc = await asyncio.create_subprocess_exec(
        "ss", "-H", "-tnp", "state", "established",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await proc.communicate()
    return f"pid={pid}," in out.decode(errors="replace")


USB_DEFAULT_FPS = 10  # pictures a second for the AI and pointer checks; each one costs a full-size JPEG
USB_DEFAULT_DECODE_THREADS = 4


def usb_pipeline(env=os.environ) -> str:
    # The phone sends ~60 full-resolution frames/s and every one must be decoded. Nothing may queue without a
    # limit, or the picture runs further and further behind the phone (30 s after 17 minutes, measured): qvh's
    # bounded hand-off (usb/qvh-buffer-leak.patch) drops to the next keyframe when the decoder falls behind,
    # the queue in front of the decoder holds a few buffers, and frames past the decoder are dropped, not queued.
    fps = int(env.get("FRAME_FPS") or USB_DEFAULT_FPS)  # 0 = every frame (only if the CPU keeps up)
    quality = int(env.get("FRAME_QUALITY", "90"))
    # gst-libav decodes a live source with slice threads only, and the phone sends one slice per frame: one core
    # decodes a busy 60 fps screen at ~42 fps on a Pi 5 (measured). Frame threads add ~3 frames of latency.
    threads = int(env.get("DECODE_THREADS") or USB_DEFAULT_DECODE_THREADS)
    # async=false on both sinks: by default the pipeline plays only once every sink has had a first buffer, and
    # the audio sink gets one only if the phone sends sound. A session that starts silent then never shows a
    # picture (3 of 10 starts on one phone; replayed without audio, 3 of 3).
    rate = f"videorate drop-only=true ! video/x-raw,framerate={fps}/1 ! " if fps > 0 else ""
    return ("queue name=audio_target ! fakesink sync=false async=false "
            "queue name=video_target max-size-buffers=8 max-size-bytes=0 max-size-time=0 ! h264parse ! "
            f"avdec_h264 thread-type=frame max-threads={threads} ! {rate}"
            "queue leaky=downstream max-size-buffers=2 max-size-bytes=0 max-size-time=0 ! videoconvert ! "
            f"jpegenc quality={quality} ! "
            f"multifilesink async=false location={FRAME_DIR}/f%06d.jpg max-files=30 post-messages=false")


def _newest_frame_age() -> float:
    """Seconds since the newest frame was written (inf if there is none)."""
    newest = 0.0
    try:
        with os.scandir(FRAME_DIR) as it:
            for e in it:
                try:
                    newest = max(newest, e.stat().st_mtime)
                except OSError:
                    pass  # the sink keeps only the last 30 files: one deleted mid-listing is not "no frames"
    except OSError:
        return float("inf")
    return time.time() - newest if newest else float("inf")


def _usb_attachment_id() -> str:
    return USBPhoneGuard(os.environ.get("AIRTAP_PHONE_SERIAL", ""),
                         os.environ.get("AIRTAP_STOP_FILE", "/var/lib/airtap-hardware/STOP")).attachment_id()


def _iphone_on_usb() -> bool:
    try:
        _usb_attachment_id()
    except (HardwareUnavailable, ValueError):
        return False
    return True


FRESH_FRAME_SECONDS = 5  # a picture newer than this means the capture is running
USB_STARTUP_GRACE = 6.0  # qvh requests a USB disconnect and reconnect to enable video
# The old video session can still be closing when the service restarts. Video just enabled at plug-in is left
# alone this long too, and then USB_REARM_SETTLE, before its session is opened.
USB_VIDEO_CLOSE_SETTLE = 6.0
USB_REARM_SETTLE = 10.0  # let iOS finish reconfiguring the existing USB session before opening video again


def _usb_video_interface_present(usb_root="/sys/bus/usb/devices") -> bool:
    """A fresh plug-in lacks the QuickTime interface; a stopped capture may leave it enabled."""
    expected = os.environ.get("AIRTAP_PHONE_SERIAL", "").replace("-", "").upper()
    for interface in Path(usb_root).glob("*:*"):
        try:
            if ((interface / "bInterfaceClass").read_text().strip() != "ff"
                    or (interface / "bInterfaceSubClass").read_text().strip() != "2a"):
                continue
            serial = (interface.resolve().parent / "serial").read_text().strip()
        except OSError:
            continue
        if serial.replace("-", "").upper() == expected:
            return True
    return False


async def _qvh_retries_usb_activation(qvh: str) -> Optional[bool]:
    """Identify reopen support; None means the version query must be retried."""
    try:
        proc = await asyncio.create_subprocess_exec(
            qvh, "--version", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    except OSError as error:
        log.warning("qvh capability check could not start (%s); retrying before USB capture", type(error).__name__)
        return None
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 3)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        log.warning("qvh capability check timed out; retrying before USB capture")
        return None
    if proc.returncode != 0:
        log.warning("qvh capability check exited %s; retrying before USB capture", proc.returncode)
        return None
    # Go prints version JSON to stderr. A native-library warning can precede or
    # follow it, so inspect metadata lines rather than assuming the last is JSON.
    for line in reversed(out.splitlines()):
        try:
            metadata = json.loads(line)
        except (TypeError, ValueError):
            continue
        if not isinstance(metadata, dict):
            continue
        if "usbReopenRetry" in metadata:
            if isinstance(metadata["usbReopenRetry"], bool):
                # The supervisor keeps one parked session open (QVH_PARK); an older qvh would die of its signals.
                return metadata["usbReopenRetry"] and metadata.get("parkedSession") is True
        elif isinstance(metadata.get("version"), str) and metadata["version"]:
            return False
    log.warning("qvh capability metadata is unavailable; retrying before USB capture")
    return None


USB_RESET = "/usr/local/sbin/ios-agent-usb-reset"
# A locked phone stops sending video. Keep its USB capture session armed across
# the two-minute charging handoff, so a short wake is not lost to a cold qvh
# restart. A genuinely stalled session is still recycled after three minutes.
NO_FRAMES_TIMEOUT = 180.0


async def _rearm_usb(*, video_only=False, mode=None) -> None:
    """The root helper reselects, deactivates, or resets USB when qvh cannot while usbmuxd holds the interface."""
    helper = os.environ.get("USB_RESET_BIN", USB_RESET)
    if not os.path.exists(helper):
        return
    if mode is None and video_only:
        mode = "reselect-video"
    command = ["sudo", "-n", helper]
    if mode:
        command.append(f"--{mode}")
    try:
        proc = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await asyncio.wait_for(proc.communicate(), 55)
        if proc.returncode != 0:
            # The end of what it printed: a Python traceback names its exception on the last line, and sudo's
            # host warning comes first (the first 300 characters cut the exception off).
            log.warning("usb reset helper failed (%s): %s", proc.returncode, out.decode(errors="replace")[-800:])
    except (OSError, asyncio.TimeoutError) as e:
        log.warning("usb reset helper did not run: %s", e)


USBMUXD_SOCKET = "/var/run/usbmuxd"
TRUST_CHECK_WAIT = 120.0  # allow USB discovery and pairing to settle before reporting a fault
USBMUXD_START_WAIT = 5.0  # a usbmuxd that is not running is given this long to start before it is started


async def _usbmuxd_lists_phone():
    """Whether usbmuxd can see the configured phone, or None if the daemon cannot be asked."""
    if not os.path.exists(os.environ.get("USBMUXD_SOCKET", USBMUXD_SOCKET)):
        return None
    serial = os.environ.get("AIRTAP_PHONE_SERIAL", "").replace("-", "").upper()
    try:
        proc = await asyncio.create_subprocess_exec(
            os.environ.get("IDEVICE_ID_BIN", "idevice_id"), "-l",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    except OSError:
        return None
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 3)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return None
    if proc.returncode != 0:
        return None
    return serial in {line.strip().replace("-", "").upper() for line in out.decode(errors="replace").splitlines()}


# What `idevicepair validate` says while the phone does not accept the charger's record: it is locked ("a
# passcode is set"), is showing or was refused "Trust This Computer" ("trust dialog"), or holds no such record
# ("is not paired with this host"; usbmuxd then asks it to trust again). Only the person changes these.
TRUST_PENDING = ("passcode", "trust dialog", "not paired")


def _has_saved_trust(lockdown="/var/lib/lockdown"):
    """Whether the charger holds a trust record for the configured phone: True, False, or None when it cannot tell."""
    serial = os.environ.get("AIRTAP_PHONE_SERIAL", "").replace("-", "").upper()
    if not serial:
        return None
    try:
        return any(record.endswith(".plist") and record[:-6].replace("-", "").upper() == serial
                   for record in os.listdir(lockdown))
    except OSError:
        return None


async def _phone_accepts_trust(lockdown="/var/lib/lockdown"):
    """Whether the phone accepts the charger's saved trust record now: True, False (the person has to act),
    None when the answer was unclear, or "unavailable" when it cannot be asked on this charger at all.

    A saved record is not proof. An iPhone once no longer accepted the record the charger held: the capture
    session was opened on it, the phone asked for trust again in the middle, and from then on it answered no
    session until it was restarted. Reproduced by putting an out-of-date record back.
    """
    # Only a record the charger already holds is put to the phone. With none, `idevicepair validate` makes a
    # record of its own under a new host identity and sends that (lockdownd_do_pair, libimobiledevice 1.3):
    # a second request beside usbmuxd, which is the one program that may ask a phone to trust.
    if _has_saved_trust(lockdown) is False:
        return False
    try:
        proc = await asyncio.create_subprocess_exec(
            os.environ.get("IDEVICEPAIR_BIN", "idevicepair"), "validate",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    except OSError:
        return "unavailable"
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 10)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return None
    if proc.returncode == 0:
        return True
    said = out.decode(errors="replace").lower()
    return False if any(phrase in said for phrase in TRUST_PENDING) else None


async def _await_trust_check(attached, stop) -> Literal["ready", "not_listed", "unavailable", "detached"]:
    """Wait for USB discovery and surface the exact step blocking capture.

    A phone that says no to the charger's trust record is waited for as long as the person takes. One that
    gives no clear answer (`idevicepair` timed out, or could not reach lockdownd) is given TRUST_CHECK_WAIT
    and then goes on, as before: that answer says nothing about trust, and holding the session back for it
    has not been tried on a phone."""
    started = time.monotonic()
    logged = False
    while attached() and not stop.is_set():
        listed = await _usbmuxd_lists_phone()
        waited = time.monotonic() - started
        if listed:
            accepted = await _phone_accepts_trust()
            if accepted is False or (accepted is None and waited < TRUST_CHECK_WAIT):
                if not logged:
                    log.info("waiting for the phone to accept the charger's trust record (%s)",
                             "unlock it, tap Trust" if accepted is False else "not confirmed yet")
                    logged = True
                await asyncio.sleep(1)
                continue
            log.info("trust check: %s after %.0fs", "the phone accepts the charger's trust record" if accepted is True
                     else "usbmuxd lists the phone" if accepted == "unavailable"
                     else "the phone gave no clear answer about trust", waited)
            return "ready"
        if (listed is None and waited >= USBMUXD_START_WAIT) or waited >= TRUST_CHECK_WAIT:
            # Every result is kept: a phone that asks for trust again is explained by the checks around it.
            log.info("trust check: usbmuxd %s after %.0fs",
                     "is not running" if listed is None else "does not list the phone", waited)
            return "unavailable" if listed is None else "not_listed"
        if not logged and waited >= 2:
            log.info("waiting for usbmuxd to finish the phone's trust check (unlock it, tap Trust if asked)")
            logged = True
        await asyncio.sleep(1)
    return "detached"


def _usb_attachment(usb_root="/sys/bus/usb/devices", lockdown="/var/lib/lockdown") -> str:
    """What the kernel and the saved pairing say about the configured phone, for the connection log. A new
    device number means the phone left USB and came back. Read from files only: nothing here talks to the phone."""
    serial = os.environ.get("AIRTAP_PHONE_SERIAL", "").replace("-", "").upper()
    def read(device, name):
        with open(os.path.join(usb_root, device, name)) as value:
            return value.read().strip()
    try:
        for device in sorted(os.listdir(usb_root)):
            try:
                if (read(device, "idVendor") != "05ac" or not read(device, "idProduct").startswith("12")
                        or read(device, "serial").replace("-", "").upper() != serial):
                    continue
                usb = (f"USB device {read(device, 'devnum')}, configuration "
                       f"{read(device, 'bConfigurationValue') or 'none'} of {read(device, 'bNumConfigurations')}")
            except OSError:
                continue
            saved = "no saved pairing"
            try:
                for record in os.listdir(lockdown):
                    if record.endswith(".plist") and record[:-6].replace("-", "").upper() == serial:
                        changed = os.path.getmtime(os.path.join(lockdown, record))
                        saved = "pairing saved " + time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(changed))
            except OSError:
                saved = "saved pairing unreadable"
            return f"{usb}, {saved}"
    except OSError:
        pass
    return "not on USB"


# While video flows, iOS draws a fixed status bar on the phone itself (9:41, full battery), so video flows only
# while something needs the screen: a task, a wake, phone setup, a screen-watching automation. Each asks with
# screen.request_capture, which touches RUN_DIR/<CAPTURE_REQUEST><uid>, and takes its ask back when it is done
# (screen.release_capture), which stops video at once:
# - the session that used the screen, when the server closes it: a task's phone work has ended and its report
#   needs no screen, so video stops then rather than CAPTURE_LINGER seconds past the close;
# - a task's wake and its controls check, when the step ends (phone_setup.py). They run as root, and the task's
#   own ask, made before them, carries video on to its first look;
# - the last setup step, which needs one picture (the phone showed 9:41 for two more minutes).
# The file is per user, so nobody takes back another's ask: a task asks as the device user, setup as root. A
# screen-watching automation asks again every few seconds and a task's close leaves its ask alone. An ask nobody
# took back (a session the server never closed, a link that dropped) stops counting CAPTURE_LINGER seconds after
# it was last made. The status check every few seconds never asks, and the server asks only when work starts:
# not while the countdown runs, and not to read the app list at plug-in.
#
# The USB session itself stays open, parked, for as long as the phone is plugged in (qvh QVH_PARK=1: SIGUSR1
# starts video, SIGUSR2 stops it). The iPhone keeps its side of a session after the charger closes one, and a
# new session on the same USB configuration then never gets the phone's opening PING: no picture, lit screen
# or not, until the configuration is re-selected (an iPhone 16). An iPhone 17 went silent, and only a restart
# recovered it; both times it began, the session was opened a minute or more after video was enabled at
# plug-in. A parked session is opened as soon as the phone is on the cable (video enabled, then left alone
# for the waits every later session gets: about 20 s after plug-in) and stays open until the phone leaves,
# and a parked session alone does not change the status bar (checked on the phone).
CAPTURE_REQUEST = "capture-wanted-"
# ponytail: one fixed linger, longer than any single setup step (calibration is capped at 120 s); tune on hardware.
# It is the fallback for an ask nobody took back, not how a task's video normally ends.
CAPTURE_LINGER = float(os.environ.get("CAPTURE_LINGER_SECONDS") or 120)
CAPTURE_PAUSED = "capture off until something needs the screen"
SESSION_OPEN = "session open, video not requested"  # qvh's line once the phone answered a parked session
# A phone with a fresh session answers within milliseconds, asleep or not. One that has not in this long never does.
SESSION_OPEN_WAIT = 5.0
# qvh's line when the phone sends the first message of a session. The phone then sends its clock, and only that
# makes the session open. An iPhone once sent PING while "Trust This Computer" was still being settled
# (the pairing record was rewritten 3 s later) and had not sent its clock when SESSION_OPEN_WAIT ran out.
# The session was closed under it, and no later session got a PING until the iPhone was restarted. A phone that
# has said PING is there: it is given SESSION_ANSWERING_WAIT, not closed mid-opening.
SESSION_ANSWERING = "PING received"
SESSION_ANSWERING_WAIT = 90.0
STREAMS_ACCEPTED = "streams accepted"  # qvh's line when the phone answers a request for video, lit or not
STREAMS_ACCEPT_WAIT = 3.0  # a parked session that does not answer in this long is gone: open a new one
UNANSWERED = ("the phone did not answer the screen capture handshake; unplug and replug the cable, "
              "or restart the iPhone if it keeps happening")
# Capture recovery is exhausted by three sessions in a row that do not open, or by three opened sessions in a
# row that answer no request for video: each step has its own tries, and they come back when it succeeds. For
# a missing handshake, retry 1 deactivates USB video and retry 2 cuts USB power once a plug-in (else resets the USB
# bus once). Setup and the backend see the unanswered verdict until unplug.
UNANSWERED_VERDICT = 3


def unanswered_backoff(unanswered: int) -> float:
    """Seconds before trying again after this many sessions in a row the phone never answered. The first retry
    runs at once (deactivating QuickTime/Valeria on no-PING); later retries escalate to a USB power cut and space out."""
    return 0.0 if unanswered <= 1 else min(300.0, 15.0 * 2 ** (unanswered - 2))


# Something asking for the screen cuts the wait above short, so that a phone just put right is seen at once. But
# setup and the server ask every few seconds, so a phone that had stopped answering was asked again about every
# ten seconds for as long as it stayed plugged in: one charger from 19:24 to 19:49 UTC, each try
# selecting the USB video configuration again and reading the phone's log. Nothing brings such a phone back but a
# restart (QuickTime on a Mac could not get its screen either), and a restart or a replug is seen as a new plug-in
# and starts afresh. So once the verdict stands, asking shortens the wait only this far.
UNANSWERED_ASKED_WAIT = 60.0


def asking_retries_now(failed: int, since_last_failure: float) -> bool:
    """Whether a request for the screen ends the wait after `failed` unanswered sessions in a row."""
    return failed < UNANSWERED_VERDICT or since_last_failure >= UNANSWERED_ASKED_WAIT


def capture_requested_at(now=None, after=0.0):
    """Newest valid capture-request timestamp after `after` within CAPTURE_LINGER, or None."""
    now = time.time() if now is None else now
    newest = None
    try:
        with os.scandir(paths.RUN_DIR) as it:
            for entry in it:
                if entry.name.startswith(CAPTURE_REQUEST):
                    try:
                        asked = entry.stat().st_mtime
                        if asked > after and abs(now - asked) <= CAPTURE_LINGER:
                            if newest is None or asked > newest:
                                newest = asked
                    except OSError:
                        pass
    except OSError:
        pass
    return newest


def capture_requested(now=None, after=0.0) -> bool:
    """An ask made after `after` (when the phone last arrived on USB) within the last CAPTURE_LINGER seconds. An ask
    from an earlier plug-in never counts: replugged, the phone keeps its own status bar until something asks again."""
    return capture_requested_at(now=now, after=after) is not None


async def _expose_video_interface(qvh) -> None:
    """Enable the phone's USB video interface without starting a capture. The phone leaves USB and comes back as
    a new device to do it, so this runs at plug-in: done later by the first capture, it would look like a replug
    to the work that started it (a wake ends with "phone changed"). qvh gstreamer skips the step once it is done."""
    proc = await asyncio.create_subprocess_exec(
        qvh, "activate", stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    try:
        await asyncio.wait_for(proc.wait(), 30)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
    deadline = time.monotonic() + 10
    while not _usb_video_interface_present() and time.monotonic() < deadline:
        await asyncio.sleep(0.5)
    # qvh prints the phone's identifiers, so only the outcome is logged.
    log.info("qvh activate exited %s; USB video interface %s", proc.returncode,
             "enabled" if _usb_video_interface_present() else "not enabled (the first capture will enable it)")


QVH_MAX_RSS_MB = float(os.environ.get("QVH_MAX_RSS_MB", "900"))  # 0 = never restart for memory


def _rss_mb(pid: int) -> float:
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0.0


# What the iPhone itself logs while a handshake goes unanswered. The charger sees only silence: no PING, on a phone
# that is on the cable, trusted and re-enumerated, which a USB power cut and a replug do not bring back and a restart
# of the iPhone does. Why the phone stays silent can only be read on the phone. Its system log is already read over
# the cable for touches (`phone_use.py`); this reads it for the length of one retry and keeps the lines about USB,
# video capture and the services behind them. Only a retry is watched, never a first attempt, so a phone that
# answers is never touched by it.
PHONE_LOG_WORDS = re.compile(
    rb"(?i)valeria|quicktime|qtconfig|screen ?capture|screen ?record|FigVirtualDisplay|FigScreenCapture|"
    rb"virtual ?display|\bcmio\b|\busbd\b|AppleUSB|IOUSBDevice|USBDeviceMode|\busb\b|usb[ _-]?(config|interface|"
    rb"endpoint|pipe|device|host)|\biapd\b")
# Its first two catches (10,500 and 9,738 lines read) kept 60 lines each and all of them were from
# these: the phone's audio-accessory and power bookkeeping, which matched a looser word list and filled the quota
# before the handshake began. They say nothing about USB video.
PHONE_LOG_NOISE = re.compile(rb"^\S+ +\d+ [\d:]+ (powerexperienced|audioaccessoryd|relatived|locationd)\b")
PHONE_LOG_PROCESS = re.compile(rb"^\S+ +\d+ [\d:]+ ([A-Za-z0-9_.-]+)")
PHONE_LOG_FIRST = 30  # kept from the start of one retry
PHONE_LOG_LAST = 50   # and the newest after that, which is where the handshake is
PHONE_LOG_WIDTH = 300
PHONE_LOG_PROCESSES = 30  # how many of the busiest processes are named in the count
# Its first catch of a real unanswered handshake (an iPhone Air) read 19,350 lines in five seconds
# and kept one. accessoryd, the phone's USB-accessory service, wrote 4,296 of them and the kernel 2,205, and none
# held a word from the list above, so what they said was lost. A flood like that is a few sentences repeated, so
# for the processes that carry USB, accessories and video the sentences are counted with their numbers taken out,
# and the commonest are written with how often each came. Bounded in memory and in what is written.
# Only system services for the cable, accessories and video: nothing that writes what the person sees or plays
# (SpringBoard's notifications, a player's titles) is counted, so no sentence here is about them.
PHONE_LOG_SHAPE_PROCESSES = frozenset({
    "accessoryd", "kernel", "mediaserverd", "usbd", "lockdownd", "remoted", "replayd", "cameracaptured", "configd"})
PHONE_LOG_SHAPES_HELD = 1500   # distinct sentences counted in one retry; later new ones are only tallied
PHONE_LOG_SHAPES_WRITTEN = 40
PHONE_LOG_SHAPE_WIDTH = 200
PHONE_LOG_MESSAGE = re.compile(rb"^\S+ +\d+ [\d:]+ [^\[]*\[\d+\] (.*)$", re.S)
PHONE_LOG_NUMBER = re.compile(r"0x[0-9a-fA-F]+|\b[0-9a-fA-F]{8}-[0-9a-fA-F-]{27}\b|\d+")


def phone_log_line(raw: bytes) -> Optional[str]:
    """One line of the phone's system log if it is about USB or video capture, cut to a bounded length."""
    if PHONE_LOG_NOISE.match(raw) or not PHONE_LOG_WORDS.search(raw):
        return None
    return raw.decode(errors="replace").strip()[:PHONE_LOG_WIDTH]


def phone_log_shape(raw: bytes) -> Optional[str]:
    """The sentence of a line with its numbers taken out, so that repeats of it count as one."""
    found = PHONE_LOG_MESSAGE.match(raw)
    if not found:
        return None
    return PHONE_LOG_NUMBER.sub("N", found.group(1).decode(errors="replace").strip())[:PHONE_LOG_SHAPE_WIDTH]


def phone_log_process(raw: bytes) -> Optional[str]:
    """The name of the process that wrote a line, for the count of what the phone was busy with."""
    found = PHONE_LOG_PROCESS.match(raw)
    return found.group(1).decode(errors="replace")[:40] if found else None


async def _start_phone_log():
    """Begin reading the phone's system log. None when the tool is missing or will not start: a probe never
    stands in the way of the capture it watches."""
    try:
        proc = await asyncio.create_subprocess_exec(
            os.environ.get("IDEVICESYSLOG_BIN", "idevicesyslog"), "-x", "--no-colors",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    except OSError:
        return None
    first, last, seen, busy = [], collections.deque(maxlen=PHONE_LOG_LAST), [0], collections.Counter()
    shapes = collections.Counter()

    async def read():
        async for raw in proc.stdout:
            seen[0] += 1
            name = phone_log_process(raw)
            if name:
                busy[name] += 1
            if name in PHONE_LOG_SHAPE_PROCESSES:
                shape = phone_log_shape(raw)
                if shape:
                    key = (name, shape)
                    if key in shapes or len(shapes) < PHONE_LOG_SHAPES_HELD:
                        shapes[key] += 1
                    else:
                        shapes[(name, "(other sentences)")] += 1
            line = phone_log_line(raw)
            if line:
                (first if len(first) < PHONE_LOG_FIRST else last).append(line)

    return proc, asyncio.ensure_future(read()), (first, last, busy, shapes), seen


async def _finish_phone_log(probe, unanswered: bool) -> None:
    """Stop the reader. What it kept is written to the capture log only when the phone did not answer: the lines
    about USB and video, and how many lines each of the busiest processes wrote, which names what was running on
    the phone without quoting it."""
    if not probe:
        return
    proc, reader, (first, last, busy, shapes), seen = probe
    if proc.returncode is None:
        proc.kill()
    await proc.wait()
    reader.cancel()
    try:
        await reader
    except (asyncio.CancelledError, Exception):
        pass
    if not unanswered:
        return
    kept = first + list(last)
    log.info("the phone's own log during the unanswered handshake: kept %d of %d lines", len(kept), seen[0])
    log.info("phone processes by lines written: %s",
             ", ".join(f"{name} {count}" for name, count in busy.most_common(PHONE_LOG_PROCESSES)) or "none")
    for line in kept:
        log.info("phone: %s", line)
    for (name, shape), count in shapes.most_common(PHONE_LOG_SHAPES_WRITTEN):
        log.info("phone said %d times, %s: %s", count, name, shape)


# What the charger and the phone are, written beside every plug-in that answers and every handshake that does not.
# Over eight days one charger had 0 unanswered plug-ins in 38 and the other four had 21 in 48, on
# the same iOS. Two things set that one apart, a Pi with 4 GB where the others have 2 GB and an iPhone with an older
# chip, and nothing a charger reported said which it had: no memory figure, no phone model. These lines do.
def _meminfo(path="/proc/meminfo") -> dict:
    values = {}
    with open(path) as file:
        for line in file:
            name, _, rest = line.partition(":")
            if name in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                values[name] = int(rest.split()[0]) // 1024  # kB to MB
    return values


def charger_facts(model_path="/proc/device-tree/model", meminfo_path="/proc/meminfo", load_path="/proc/loadavg",
                  pressure_path="/proc/pressure/memory") -> str:
    """The board, its memory now and how hard it is working, in words that pass the diagnostics' masks."""
    def read(step, fallback="unknown"):
        try:
            return step()
        except (OSError, ValueError, IndexError, KeyError):
            return fallback
    model = read(lambda: Path(model_path).read_text().strip("\x00\n ")[:60] or "unknown")
    memory = read(lambda: _meminfo(meminfo_path), {})
    free = (f"memory {memory['MemAvailable']} of {memory['MemTotal']} MB available"
            if "MemAvailable" in memory and "MemTotal" in memory else "memory unknown")
    swap = (f", swap {memory['SwapTotal'] - memory['SwapFree']} of {memory['SwapTotal']} MB used"
            if "SwapTotal" in memory and "SwapFree" in memory else "")
    load = read(lambda: Path(load_path).read_text().split()[0])
    # The share of the last 10 s in which some task waited for memory; a board short of it shows here first.
    pressure = read(lambda: re.search(r"some avg10=([\d.]+)", Path(pressure_path).read_text()).group(1))
    return f"{model}, {free}{swap}, load {load}, memory pressure {pressure}"


async def phone_model() -> str:
    """The iPhone's model identifier (such as iPhone18,2), which names its chip and nothing about its owner."""
    try:
        proc = await asyncio.create_subprocess_exec(
            os.environ.get("IDEVICEINFO_BIN", "ideviceinfo"), "-k", "ProductType",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), 4)
    except (OSError, asyncio.TimeoutError):
        return "unknown"
    found = re.fullmatch(r"(iPhone|iPad|iPod)\d{1,2},\d{1,2}", out.decode(errors="replace").strip())
    return found.group(0) if found else "unknown"


async def _note_hardware(outcome: str) -> None:
    try:
        log.info("capture %s on: %s; phone %s", outcome, charger_facts(), await phone_model())
    except Exception:  # a note about the hardware never stands in the way of the capture
        pass


_hardware_notes: set = set()


def note_hardware_soon(outcome: str) -> None:
    """Write the note without making the capture wait for the phone to say what it is."""
    note = asyncio.ensure_future(_note_hardware(outcome))
    _hardware_notes.add(note)
    note.add_done_callback(_hardware_notes.discard)


async def _stop_qvh(proc) -> int:
    """SIGINT lets qvh close the capture session; it can hang while stopping GStreamer, so kill after a wait."""
    if proc.returncode is None:
        proc.send_signal(signal.SIGINT)
        try:
            return await asyncio.wait_for(proc.wait(), 6)
        except asyncio.TimeoutError:
            proc.kill()
    return await proc.wait()


async def _keeping_state_fresh(step, state: dict, every: float = 2):
    """Readers call the daemon down when its state is ten seconds old (screen.py). Keep reporting through
    the longer trust checks and USB recovery."""
    task = asyncio.ensure_future(step)
    try:
        while not (await asyncio.wait({task}, timeout=every))[0]:
            _write_state(state)
    finally:
        if not task.done():
            task.cancel()
    return task.result()


async def run_usb() -> int:
    """Supervise qvh. A phone that is unplugged / locked / asleep is normal, so retry forever."""
    os.makedirs(paths.RUN_DIR, exist_ok=True)
    _clear_frames()
    qvh = os.environ.get("QVH_BIN") or shutil.which("qvh") or "/usr/local/bin/qvh"
    from .capture_readiness import NativeCaptureReadiness
    native_ready = NativeCaptureReadiness()
    retries_usb_activation = None
    # "capture": what whoever needs the screen does about it (screen.request_capture). "paused": the session is
    # open and video is off until asked. "starting": a session is being opened, or video was asked of an open
    # one; askers wait. "on": the phone accepted a request for video. None: no phone, or the phone is not
    # answering and the next try is some way off; askers do not wait.
    # "phone": whose capture this process is, as the backend's phone id. Its binding is read from the
    # environment once, at start; setup compares this with the phone it binds to know whether the
    # process must be started again (phone_setup, `_running_for`).
    state = {"state": "idle", "client": "USB", "since": time.time(), "pid": None, "backend": "usb",
             "detail": "waiting for an iPhone on USB", "capture": None, "unanswered": 0,
             "phone": phone_id(os.environ.get("AIRTAP_PHONE_SERIAL", ""))}

    def plugged_in_as():
        try:
            return _usb_attachment_id()
        except (HardwareUnavailable, ValueError):
            return None

    async def wait_for_usb_return(seconds: float = USB_STARTUP_GRACE) -> bool:
        deadline = time.monotonic() + seconds
        while not stop.is_set() and not _iphone_on_usb() and time.monotonic() < deadline:
            await asyncio.sleep(0.5)
        return not stop.is_set() and _iphone_on_usb()

    def set_state(new: str, detail: str = ""):
        if state["state"] != new or state.get("detail") != detail:
            log.info("mirror state: %s -> %s %s", state["state"], new, detail)
            if state["state"] != new:
                state["since"] = time.time()
            state.update(state=new, detail=detail)
            if new != "mirroring":
                _clear_frames()
        _write_state(state)

    attachment = None

    def note_usb():
        nonlocal attachment
        now = _usb_attachment()
        if now != attachment:
            attachment = now
            log.info("phone: %s", now)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    proc = None
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    set_state("idle", "waiting for an iPhone on USB")
    exposed_for = None  # the time on the cable `qvh activate` ran for
    unanswered, unanswered_since = 0, 0.0  # sessions in a row that did not open, and when the last failure ended
    hardware_noted = None  # the time on the cable whose answered session has had its hardware written down
    dead_streak = 0  # opened sessions in a row that answered no request for video
    no_ping_streak = 0  # consecutive sessions that never received PING while qvh stayed up waiting
    unanswered_since_wall, unanswered_wake_at = 0.0, 0.0  # wall-clock gate for one wake-on-task retry during backoff
    absent_at = time.time()  # asks from before the phone last arrived on USB belong to an earlier plug-in
    seen_phone = False  # once seen on USB, brief re-enumeration (< SAME_PLUG_IN_SECONDS) keeps in-flight asks
    absent_since = None
    stopped_at = time.monotonic()  # a capture from before this service started may still be closing
    # Video found on at start was left by the service before (a firmware install restarts it), and so was that
    # service's session, on the phone's side: USB power is cut once, as an unplug would, before the first session.
    inherited = True
    usbmuxd_restart_attempted = False
    trust_failure = None  # what the last USB check failed on: reported, with nobody waiting, until one passes
    # Keep a spent reset across mirror service restarts and across USB device-number changes.
    reset_attempted = Path(paths.RUN_DIR) / f"usb-reset-attempted-{state['phone']}"
    power_cycled = Path(paths.RUN_DIR) / f"usb-power-cycled-{state['phone']}"  # spent the same way
    capture_failure = UNANSWERED

    async def ensure_trust_check(announce=None) -> bool:
        """Restart an unavailable USB service once for each time it fails, and advance only when discovery
        and trust pass. `announce` is what the state says while a session is on its way, and whoever asks for
        the screen then waits for it. A check that failed stays reported instead, with nobody waiting, until
        one passes."""
        nonlocal usbmuxd_restart_attempted, trust_failure
        if announce:
            state["capture"] = None if trust_failure else "starting"
            set_state("connecting", trust_failure or announce)
        result = await _keeping_state_fresh(_await_trust_check(_iphone_on_usb, stop), state)
        if stop.is_set() or not _iphone_on_usb():
            return False
        if result == "unavailable" and not usbmuxd_restart_attempted:
            usbmuxd_restart_attempted = True
            log.warning("usbmuxd is unavailable while the phone is on USB; restarting usbmuxd")
            await _keeping_state_fresh(_rearm_usb(mode="restart-usbmuxd"), state)
            if stop.is_set() or not _iphone_on_usb():
                return False
            result = await _keeping_state_fresh(_await_trust_check(_iphone_on_usb, stop), state)
            if stop.is_set() or not _iphone_on_usb():
                return False
        if result == "ready":
            usbmuxd_restart_attempted, trust_failure = False, None  # a service that fails again is restarted again
            if announce:
                state["capture"] = "starting"
                set_state("connecting", announce)
            return True
        failure = {
            "unavailable": "the USB phone service did not respond after restart; unplug and replug the cable",
            "not_listed": "the USB phone service could not discover the iPhone; check the cable and unlock the phone",
            "detached": "the iPhone left USB during the trust check",
        }[result]
        trust_failure = None if result == "detached" else failure  # a phone that left is checked afresh
        state["capture"] = None
        set_state("connecting", failure)
        await asyncio.sleep(USBMUXD_START_WAIT)
        return False

    while not stop.is_set():
        if maintenance_active():
            state["capture"] = None
            set_state("idle", "waiting for the charger update to finish")
            await asyncio.sleep(1)
            continue
        installed = native_ready()
        if installed is False:
            retries_usb_activation = None
            state["capture"] = "starting"
            set_state("connecting", "waiting for the signed USB capture update")
            await asyncio.sleep(2)
            continue
        if retries_usb_activation is None:
            state["capture"] = "starting"
            set_state("connecting", "checking USB capture capabilities")
            # A signed release identifies the exact compatible native bytes. Only
            # unpackaged developer runtimes need to query the binary itself.
            retries_usb_activation = (True if installed is True else
                                     await _keeping_state_fresh(_qvh_retries_usb_activation(qvh), state))
            if stop.is_set():
                break
            if retries_usb_activation is not True:
                retries_usb_activation = None
                set_state("connecting", "compatible USB capture is not ready; waiting for an update or retry")
                await asyncio.sleep(2)
                continue
            log.info("qvh USB startup mode: reopen-aware (%s)", "signed components" if installed else "version metadata")
            # Preserve the original capture-demand cutoff and close grace
            # after startup probing, including any inconclusive attempts.
            absent_at = time.time()
            stopped_at = time.monotonic()
        note_usb()
        state["capture"] = None
        try:
            _usb_attachment_id()
        except PhoneAbsent:
            now_mono = time.monotonic()
            if absent_since is None:
                absent_since = now_mono
            if not seen_phone:
                absent_at = time.time()
            if now_mono - absent_since >= SAME_PLUG_IN_SECONDS:
                absent_at = time.time()
                seen_phone = False
                unanswered, dead_streak, no_ping_streak, unanswered_wake_at = 0, 0, 0, 0.0
                usbmuxd_restart_attempted, trust_failure = False, None
                reset_attempted.unlink(missing_ok=True)
                power_cycled.unlink(missing_ok=True)
                state["unanswered"] = 0
            set_state("idle", "no iPhone on USB: plug it in and unlock it")
            await asyncio.sleep(1)
            continue
        except (HardwareUnavailable, ValueError):
            absent_since = None
            set_state("idle", "cannot verify the configured iPhone on USB")
            await asyncio.sleep(1)
            continue
        seen_phone = True
        absent_since = None
        failed = max(unanswered, dead_streak)
        if failed >= UNANSWERED_VERDICT:
            state["unanswered"] = UNANSWERED_VERDICT
            set_state("connecting", capture_failure)
            await asyncio.sleep(1)
            continue
        if not _usb_video_interface_present() and exposed_for != plugged_in_as() and no_ping_streak == 0:
            # A session follows: a start made in these seconds waits for it.
            if not await ensure_trust_check("preparing USB capture (unlock the phone, tap Trust if asked)") or maintenance_active():
                continue
            await _keeping_state_fresh(_expose_video_interface(qvh), state)
            exposed_for, inherited = plugged_in_as(), False
            stopped_at = time.monotonic()  # video just enabled gets the waits a session just closed gets
            note_usb()
            continue
        if failed:
            retry_at = unanswered_since + unanswered_backoff(failed)
            if time.monotonic() < retry_at:
                asked_at = capture_requested_at(after=max(absent_at, unanswered_since_wall, unanswered_wake_at))
                if asked_at is not None and asking_retries_now(failed, time.monotonic() - unanswered_since):
                    unanswered_wake_at = asked_at
                    log.info("capture requested during unanswered backoff; retrying recovery now")
                else:
                    set_state("connecting", UNANSWERED)
                    await asyncio.sleep(min(1.0, retry_at - time.monotonic()))
                    continue
        # Open the session now, asked or not: it waits parked, and video starts when something asks. Whoever
        # asks while it is being opened waits for it (they used to be told at once that there was no capture, and
        # a start made in these seconds failed ten seconds later with the session a moment away).
        if not await ensure_trust_check("starting USB capture (unlock the phone, tap Trust if asked)") or maintenance_active():
            continue
        video_already_enabled = _usb_video_interface_present()
        closing = USB_VIDEO_CLOSE_SETTLE - (time.monotonic() - stopped_at)
        if (video_already_enabled or no_ping_streak > 0) and closing > 0:
            await _keeping_state_fresh(asyncio.sleep(closing), state)
            if stop.is_set() or not _iphone_on_usb():
                continue
            video_already_enabled = _usb_video_interface_present()
        # Video that has hosted a session is re-selected before the next one, then given a wait: the phone's side
        # of the session before is still there and never sends PING (3/3 recovered on mid-session crashes).
        # Video just enabled at plug-in is given the same wait without re-selecting (re-selecting at plug-in caused
        # "Trust This Computer" on every plug-in). When a plug-in misses initial PING anyway, --reselect-video
        # failed 0/15 retries on iPhone 17 Pro Max / iPhone Air: escalate to --deactivate-video (DisableQTConfig
        # 0x40/0x52/0) on retry 1, which brought PING back 3 of 3 times in testing, then a single
        # --power-cycle-usb on retry 2. A phone left silent by both once recovered only when its cable was
        # pulled, and a bus reset, which keeps USB power on, did not help; the bus reset is retry 2 once the
        # power cut is spent. Both allowances are tied to an unplug, independent of how the capture process exits.
        if video_already_enabled or no_ping_streak > 0:
            step = None
            if no_ping_streak == 1:
                step = ("deactivate-video", "deactivating the phone's USB video configuration after no PING",
                        "reactivated")
            elif no_ping_streak == 2 and not power_cycled.exists():
                power_cycled.touch(exist_ok=False)
                step = "power-cycle-usb", "cutting the phone's USB power after repeated no PING", "re-powered"
            elif no_ping_streak == 2 and not reset_attempted.exists():
                reset_attempted.touch(exist_ok=False)
                step = "reset-bus", "resetting the phone's USB bus after repeated no PING", "reset"
            elif inherited:
                # A firmware install restarts this service with the phone on the cable. A session opened on the video
                # it left got no PING at 4 of 4 installs. At each of the six installs where the person saw
                # "Trust This Computer", video was then re-selected or deactivated: the configuration went
                # 5, 4, 5 on the same attachment. No replug or power cut has made the phone ask.
                # If the cut does not happen (something else is on USB), the session is opened on the video as it is.
                step = ("power-cycle-usb", "cutting the phone's USB power to close the session the last capture "
                        "left open on it", "re-powered")
            if step:
                mode, doing, done = step
                log.info(doing)
                await _keeping_state_fresh(_rearm_usb(mode=mode), state)
                if not await _keeping_state_fresh(wait_for_usb_return(), state):
                    continue
                note_usb()
                if not _usb_video_interface_present():
                    if not await ensure_trust_check():
                        continue
                    await _keeping_state_fresh(_expose_video_interface(qvh), state)
                    note_usb()
                log.info("waiting %.0fs before opening the %s USB video interface", USB_REARM_SETTLE, done)
            elif no_ping_streak >= 2:
                if not video_already_enabled:
                    await _keeping_state_fresh(_expose_video_interface(qvh), state)
                    note_usb()
                    log.info("waiting %.0fs before retrying the USB video interface", USB_REARM_SETTLE)
                else:
                    log.info("the USB reset was already attempted; reselecting video")
                    await _keeping_state_fresh(_rearm_usb(video_only=True), state)
                    note_usb()
                    log.info("waiting %.0fs before retrying the reconfigured USB video interface", USB_REARM_SETTLE)
            elif exposed_for is not None and exposed_for == plugged_in_as():
                log.info("waiting %.0fs before opening the USB video interface enabled at plug-in", USB_REARM_SETTLE)
            else:
                log.info("reselecting the phone's USB video configuration")
                await _keeping_state_fresh(_rearm_usb(video_only=True), state)
                note_usb()
                log.info("waiting %.0fs before opening the reconfigured USB video interface", USB_REARM_SETTLE)
            await _keeping_state_fresh(asyncio.sleep(USB_REARM_SETTLE), state)
            if not await ensure_trust_check():
                continue
        if maintenance_active():
            continue
        exposed_for = None
        inherited = False
        # A retry after a missed PING is watched from the phone's side (`_start_phone_log`).
        phone_log = await _start_phone_log() if no_ping_streak > 0 else None
        proc = await asyncio.create_subprocess_exec(
            qvh, "gstreamer", f"--pipeline={usb_pipeline()}",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env={**os.environ, "QVH_PARK": "1"})
        state["pid"] = proc.pid
        opened, accepted, answering = asyncio.Event(), asyncio.Event(), asyncio.Event()
        open_deadline = time.monotonic() + SESSION_OPEN_WAIT
        answering_noted = False
        accept_deadline = 0.0
        opened_on = None  # the time on the cable the session belongs to: it cannot follow the phone to another
        dead = False
        last_frame = time.time()
        startup_deadline = time.monotonic() + USB_STARTUP_GRACE
        planned = streaming = False

        async def drain():
            async for raw in proc.stdout:
                line = raw.decode(errors="replace").rstrip()
                if SESSION_OPEN in line:
                    opened.set()
                if SESSION_ANSWERING in line:
                    answering.set()
                if STREAMS_ACCEPTED in line:
                    accepted.set()
                if line.strip():
                    log.info("qvh: %s", line[:300])

        drainer = asyncio.create_task(drain())
        while proc.returncode is None and not stop.is_set():
            await asyncio.sleep(0.5)
            note_usb()
            try:
                attached_as = _usb_attachment_id()
            except PhoneAbsent:
                if opened_on is None and time.monotonic() < startup_deadline:  # enabling video re-enumerates
                    _write_state(state)
                    continue
                state["unanswered"] = 0
                set_state("idle", "no iPhone on USB: plug it in and unlock it")
                break
            except (HardwareUnavailable, ValueError):
                state["unanswered"] = 0
                set_state("idle", "cannot verify the configured iPhone on USB")
                break
            asked = capture_requested(after=absent_at)
            if not opened.is_set():
                if answering.is_set() and not answering_noted:
                    answering_noted = True
                    open_deadline = time.monotonic() + SESSION_ANSWERING_WAIT
                    log.info("the phone answered; waiting up to %.0fs for it to finish opening the session",
                             SESSION_ANSWERING_WAIT)
                if time.monotonic() >= open_deadline:
                    break
                state["capture"] = "starting"
                _write_state(state)
                continue
            opened_on = opened_on or attached_as
            unanswered = no_ping_streak = 0
            state["unanswered"] = 0  # the phone opened this session: it is answering
            if hardware_noted != opened_on:  # once for each time on the cable
                hardware_noted = opened_on
                note_hardware_soon("answered")
            if attached_as != opened_on:
                log.warning("the phone left USB and came back; opening a new capture session")
                break
            if asked != streaming:
                if asked:
                    accepted.clear()
                    accept_deadline = time.monotonic() + STREAMS_ACCEPT_WAIT
                proc.send_signal(signal.SIGUSR1 if asked else signal.SIGUSR2)
                streaming = asked
                if asked:
                    log.info("video requested")
                    last_frame = time.time()  # the no-frames limit counts from the ask
                    set_state("connecting", USB_CAPTURE_SILENT)
                else:
                    log.info("nothing is asking for the screen; stopping video, keeping the session")
            if not streaming:
                state["capture"] = "paused"
                set_state("idle", CAPTURE_PAUSED)
                continue
            age = _newest_frame_age()
            if not accepted.is_set() and age >= FRESH_FRAME_SECONDS:
                if time.monotonic() >= accept_deadline:
                    log.warning("the phone did not answer a request for video in %.0fs", STREAMS_ACCEPT_WAIT)
                    dead = True
                    break
                state["capture"] = "starting"  # askers keep waiting while a dead session is replaced
                _write_state(state)
                continue
            dead_streak = 0
            state["capture"] = "on"
            if age < FRESH_FRAME_SECONDS:
                last_frame = time.time()
                state["planned_restart"] = False
                set_state("mirroring", "")
            elif state["state"] == "mirroring":
                set_state("connecting", USB_CAPTURE_SILENT)
            _write_state(state)  # heartbeat
            if time.time() - last_frame > NO_FRAMES_TIMEOUT:
                log.warning("no frames for %.0fs; restarting the capture session", NO_FRAMES_TIMEOUT)
                break
            if QVH_MAX_RSS_MB and _rss_mb(proc.pid) > QVH_MAX_RSS_MB:
                # qvh leaks every sample it forwards to GStreamer (about 1 MB/s): restart it before it matters.
                log.warning("qvh uses more than %.0f MB; restarting the capture session", QVH_MAX_RSS_MB)
                planned = True
                break
        state["planned_restart"] = planned  # readers wait through this instead of reporting "not mirroring"
        silent = proc.returncode is None  # still running: stopped here, not ended by itself
        rc = await _stop_qvh(proc)
        drainer.cancel()
        await _finish_phone_log(phone_log, unanswered=silent and not opened.is_set())
        stopped_at = time.monotonic()
        state["capture"] = None
        if (dead or not opened.is_set()) and not stop.is_set() and _iphone_on_usb():
            # Retried at once with QuickTime deactivated (no PING) or video re-selected (dead stream),
            # then escalated to a USB bus reset and spaced out (unanswered_backoff).
            if dead:
                dead_streak += 1
            else:
                unanswered += 1
            failed, unanswered_since = max(unanswered, dead_streak), time.monotonic()
            unanswered_since_wall = time.time()
            if silent and not opened.is_set():
                no_ping_streak += 1
                state["unanswered"] = no_ping_streak
            else:
                no_ping_streak = 0
                state["unanswered"] = 0
            failure = "no answer to video" if dead else f"no PING in {SESSION_OPEN_WAIT:.0f}s" if silent else f"qvh exit {rc}"
            log.warning("the phone did not answer the capture session (%s; %d in a row)", failure, failed)
            note_hardware_soon("unanswered")
            if failed >= UNANSWERED_VERDICT:
                capture_failure = (UNANSWERED if silent and not dead else
                                   f"screen capture failed ({failure}); unplug and replug the cable to retry")
                state["unanswered"] = UNANSWERED_VERDICT
                set_state("connecting", capture_failure)
                continue
            if unanswered_backoff(failed) == 0:
                state["capture"] = "starting"  # the retry begins now: askers go on waiting for it
            set_state("connecting", f"screen capture failed ({failure}); retrying")
            continue
        if not stop.is_set() and _iphone_on_usb():
            state["capture"] = "starting"  # the next session is seconds away: askers wait for it
        log.warning("qvh exited with code %s; retrying", rc)
        set_state("idle", "restarting the capture (a few seconds)" if planned
                  else f"capture stopped (qvh exit {rc}); retrying")
        # With the phone gone there is nothing to give time to: go back to watching the cable.
        await asyncio.sleep(0.5 if planned or not _iphone_on_usb() else 3)
    state.update(state="down", client=None)
    _write_state(state)
    return 0


async def run() -> int:
    if os.environ.get("MIRROR_BACKEND", "usb") == "usb":
        return await run_usb()
    os.makedirs(paths.RUN_DIR, exist_ok=True)
    _clear_frames()
    state = {"state": "starting", "client": None, "since": time.time(), "pid": None}
    _write_state(state)

    cmd = build_command()
    log.info("starting: %s", " ".join(cmd[:12]) + " ...")
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    state["pid"] = proc.pid

    def set_state(new: str, client=None):
        if state["state"] != new:
            log.info("mirror state: %s -> %s%s", state["state"], new, f" ({client})" if client else "")
            state.update(state=new, since=time.time())
            if new != "mirroring":
                _clear_frames()
        if client is not None or new == "idle":
            state["client"] = client
        _write_state(state)

    async def reader():
        async for raw in proc.stdout:
            line = raw.decode(errors="replace").rstrip()
            if not line.strip():
                continue
            if not _NOISE.match(line):
                log.info("uxplay: %s", line)
            if "Initialized server socket" in line:
                set_state("idle")
            elif (m := _CONNECT.search(line)):
                set_state("connecting", f"{m.group(1)} [{m.group(2)}]")
            elif _BEGIN in line:
                set_state("mirroring", state["client"])
            elif state["state"] != "idle" and _END.search(line):
                set_state("idle")

    async def watchdog():
        misses = 0
        while True:
            await asyncio.sleep(2)
            if state["state"] in ("connecting", "mirroring"):
                misses = 0 if await _established(proc.pid) else misses + 1
                if misses >= 2:  # ~4 s with no client sockets
                    set_state("idle")
                    misses = 0
            _write_state(state)  # heartbeat for readers

    tasks = [asyncio.create_task(reader()), asyncio.create_task(watchdog())]
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, proc.terminate)
    rc = await proc.wait()
    for t in tasks:
        t.cancel()
    state.update(state="down", client=None)
    _write_state(state)
    log.error("uxplay exited with code %s", rc)
    return rc or 1


def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    kept = paths.keep_log(log, "phone-connection.log")
    if kept:
        # qvh's twice-a-minute frame counter would push every other line out of the file within two days.
        kept.addFilter(lambda record: "video gate" not in record.getMessage())
    sys.exit(asyncio.run(run()))


if __name__ == "__main__":
    main()
