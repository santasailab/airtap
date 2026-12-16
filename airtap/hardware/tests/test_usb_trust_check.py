"""The capture must not restart usbmuxd while it checks the phone's trust; no phone or real sleeps."""

import asyncio
from functools import partial
import os
from pathlib import Path
import shutil
import signal
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from airtap.hardware.ios_agent import mirror_daemon
from airtap.hardware.ios_agent.identity import USBPhoneGuard

_ASKS_THE_PHONE = mirror_daemon._phone_accepts_trust


def setUpModule():
    """These tests have no idevicepair to ask: the trust question is "unavailable" unless a test answers it."""
    asked = patch.object(mirror_daemon, "_phone_accepts_trust", AsyncMock(return_value="unavailable"))
    asked.start()
    unittest.addModuleCleanup(asked.stop)
    # Nor an idevicesyslog: a retry's look at the phone's own log (`_start_phone_log`) finds no tool.
    watched = patch.object(mirror_daemon, "_start_phone_log", AsyncMock(return_value=None))
    watched.start()
    unittest.addModuleCleanup(watched.stop)



class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds


class TrustCheckWaitTests(unittest.IsolatedAsyncioTestCase):
    async def wait(self, answers):
        clock, asked = Clock(), []

        async def lists_phone():
            asked.append(clock.now)
            return answers(clock.now)

        fake_asyncio = SimpleNamespace(sleep=clock.sleep)
        with patch.object(mirror_daemon, "_usbmuxd_lists_phone", lists_phone), \
                patch.object(mirror_daemon, "time", SimpleNamespace(monotonic=clock.monotonic)), \
                patch.object(mirror_daemon, "asyncio", fake_asyncio):
            await mirror_daemon._await_trust_check(lambda: True, asyncio.Event())
        return clock.now, asked

    async def test_waits_while_usbmuxd_checks_trust_then_goes_on_once_it_lists_the_phone(self):
        # Simulate a phone that takes 40 seconds to become visible to usbmuxd.
        waited, asked = await self.wait(lambda now: now >= 40)
        self.assertEqual(waited, 40)
        self.assertEqual(len(asked), 41)

    async def test_a_usbmuxd_that_is_not_running_gets_a_few_seconds_to_start(self):
        waited, _ = await self.wait(lambda now: None)
        self.assertEqual(waited, mirror_daemon.USBMUXD_START_WAIT)
        waited, _ = await self.wait(lambda now: None if now < 3 else now >= 9)
        self.assertEqual(waited, 9)

    async def test_a_usbmuxd_that_never_lists_the_phone_is_reported_after_the_limit(self):
        waited, _ = await self.wait(lambda now: False)
        self.assertEqual(waited, mirror_daemon.TRUST_CHECK_WAIT)

    async def test_every_trust_check_is_logged_with_its_result_and_how_long_it_took(self):
        for answers, line in ((lambda now: True, "trust check: usbmuxd lists the phone after 0s"),
                              (lambda now: now >= 40, "trust check: usbmuxd lists the phone after 40s"),
                              (lambda now: False, "trust check: usbmuxd does not list the phone after 120s"),
                              (lambda now: None, "trust check: usbmuxd is not running after 5s")):
            with self.assertLogs("ios-agent.mirror", "INFO") as logs:
                await self.wait(answers)
            self.assertIn(line, logs.output[-1])

    def test_describes_the_phone_on_usb_and_its_saved_pairing_without_talking_to_the_phone(self):
        with tempfile.TemporaryDirectory() as directory:
            usb, lockdown = Path(directory, "usb"), Path(directory, "lockdown")
            phone = usb / "1-2"
            phone.mkdir(parents=True)
            lockdown.mkdir()
            values = {"idVendor": "05ac", "idProduct": "12a8", "serial": "00008140001A2B3C4D5E6F70",
                      "devnum": "5", "bConfigurationValue": "4", "bNumConfigurations": "6"}
            for name, value in values.items():
                (phone / name).write_text(value + "\n")
            with patch.dict(os.environ, {"AIRTAP_PHONE_SERIAL": "00008140-001A2B3C4D5E6F70"}):
                self.assertEqual(mirror_daemon._usb_attachment(str(usb), str(lockdown)),
                                 "USB device 5, configuration 4 of 6, no saved pairing")
                record = lockdown / "00008140-001A2B3C4D5E6F70.plist"
                record.write_text("pairing")
                os.utime(record, (1_800_000_000, 1_800_000_000))
                saved = mirror_daemon.time.strftime("%Y-%m-%d %H:%M:%S", mirror_daemon.time.localtime(1_800_000_000))
                self.assertEqual(mirror_daemon._usb_attachment(str(usb), str(lockdown)),
                                 f"USB device 5, configuration 4 of 6, pairing saved {saved}")
                (phone / "serial").write_text("ANOTHERPHONE\n")
                self.assertEqual(mirror_daemon._usb_attachment(str(usb), str(lockdown)), "not on USB")

    async def test_reads_the_configured_phone_from_idevice_id(self):
        with tempfile.TemporaryDirectory() as directory:
            socket = Path(directory, "usbmuxd")
            tool = Path(directory, "idevice_id")
            tool.write_text("#!/bin/sh\necho 00008140-001A2B3C4D5E6F70\n")
            tool.chmod(tool.stat().st_mode | stat.S_IEXEC)
            env = {"USBMUXD_SOCKET": str(socket), "IDEVICE_ID_BIN": str(tool),
                   "AIRTAP_PHONE_SERIAL": "00008140001A2B3C4D5E6F70"}
            with patch.dict(os.environ, env):
                self.assertIsNone(await mirror_daemon._usbmuxd_lists_phone())  # usbmuxd is not running
                socket.touch()
                self.assertTrue(await mirror_daemon._usbmuxd_lists_phone())
                with patch.dict(os.environ, {"AIRTAP_PHONE_SERIAL": "00008140OTHERPHONE0001"}):
                    self.assertFalse(await mirror_daemon._usbmuxd_lists_phone())
                tool.write_text("#!/bin/sh\nexit 1\n")
                self.assertIsNone(await mirror_daemon._usbmuxd_lists_phone())  # broken/wedged usbmuxd


class CaptureStartupTests(unittest.IsolatedAsyncioTestCase):
    # How long after a phone is plugged in its session is launched: video is enabled at once and then left alone
    # for the two waits the video of every later session gets. It is not re-selected: that made the phone ask
    # "Trust This Computer" at every plug-in (one iPhone, for a night).
    OPENS = mirror_daemon.USB_VIDEO_CLOSE_SETTLE + mirror_daemon.USB_REARM_SETTLE
    # What the capture program prints when the phone answers a session and finishes opening it.
    OPENED = b'{"level":"info","msg":"PING received"}\n{"level":"info","msg":"%s"}\n' % mirror_daemon.SESSION_OPEN.encode()

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.usb_root = self.root / "usb"
        self.usb_root.mkdir()
        self.lockdown = self.root / "lockdown"
        self.lockdown.mkdir()
        self.stop_file = self.root / "STOP"
        self.boot_id = self.root / "boot_id"
        self.boot_id.write_text("test-boot\n")
        self.serial = "00008140001A2B3C4D5E6F70"
        self.attach_phone()

    async def test_qvh_capability_is_read_from_its_version_output_on_stderr(self):
        qvh = self.root / "qvh"
        qvh.write_text("#!/bin/sh\necho 'GStreamer warning' >&2\necho '{\"version\":\"v0.6-beta\",\"usbReopenRetry\":true,\"parkedSession\":true}' >&2\n")
        qvh.chmod(0o700)
        self.assertTrue(await mirror_daemon._qvh_retries_usb_activation(str(qvh)))

    async def test_qvh_version_warning_after_metadata_does_not_select_legacy_startup(self):
        qvh = self.root / "qvh"
        qvh.write_text("#!/bin/sh\necho '{\"version\":\"v0.6-beta\",\"usbReopenRetry\":true,\"parkedSession\":true}' >&2\necho 'GStreamer warning' >&2\n")
        qvh.chmod(0o700)
        self.assertTrue(await mirror_daemon._qvh_retries_usb_activation(str(qvh)))

    async def test_unavailable_version_query_is_unknown_instead_of_legacy(self):
        with patch.object(mirror_daemon.asyncio, "create_subprocess_exec", AsyncMock(side_effect=OSError)):
            self.assertIsNone(await mirror_daemon._qvh_retries_usb_activation("/missing/qvh"))

    async def test_timed_out_version_query_is_unknown_and_reaps_the_process(self):
        proc = SimpleNamespace(returncode=None, communicate=AsyncMock(side_effect=asyncio.TimeoutError),
                               kill=Mock(), wait=AsyncMock(return_value=-9))
        with patch.object(mirror_daemon.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc)):
            self.assertIsNone(await mirror_daemon._qvh_retries_usb_activation("/fixture/qvh"))
        proc.kill.assert_called_once()
        proc.wait.assert_awaited_once()

    async def test_failed_version_process_cannot_select_a_startup_mode(self):
        proc = SimpleNamespace(returncode=1, communicate=AsyncMock(return_value=(b'{"version":"v0.6-beta"}\n', None)))
        with patch.object(mirror_daemon.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc)):
            self.assertIsNone(await mirror_daemon._qvh_retries_usb_activation("/fixture/qvh"))

    async def test_known_legacy_version_is_distinct_from_broken_metadata(self):
        for output, expected in ((b'{"version":"v0.6-beta"}\n', False),
                                 (b'{"version":"v0.6-beta","usbReopenRetry":false}\n', False),
                                 (b'{"version":"v0.6-beta","usbReopenRetry":true}\n', False),  # cannot park a session
                                 (b'{"version":"v0.6-beta","usbReopenRetry":"true"}\n', None),
                                 (b'capture version query failed\n', None)):
            with self.subTest(output=output):
                proc = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(output, None)))
                with patch.object(mirror_daemon.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc)):
                    self.assertIs(await mirror_daemon._qvh_retries_usb_activation("/fixture/qvh"), expected)

    def attach_phone(self, *, serial=None, device_number=1):
        phone = self.usb_root / "1-2"
        phone.mkdir(exist_ok=True)
        attributes = {
            "idVendor": "05ac",
            "idProduct": "12a8",
            "serial": self.serial if serial is None else serial,
            "busnum": "1",
            "devnum": str(device_number),
            "bConfigurationValue": "4" if device_number == 1 else "6",
            "bNumConfigurations": "6",
        }
        for name, value in attributes.items():
            (phone / name).write_text(value + "\n")

    def detach_phone(self):
        shutil.rmtree(self.usb_root / "1-2")

    async def run_capture(self, changes, *, first_frame_at=None, shutdown_at=4, retries_usb_activation=True,
                          requested=lambda now: True, on_activate=None, on_rearm=None, capability_answers=None, native_ready=None,
                          phone_answers=True, video_answers=True, opens_at=None, usbmuxd_lists=None):
        """phone_answers: the phone answers each session's PING at once; opens_at: only at that time, as when
        the phone first leaves USB and comes back to enable video."""
        clock = Clock()
        signals = {}
        launches, stops, states = [], [], []
        self.video = []  # (pid, "on" | "off", when) for each SIGUSR1 / SIGUSR2 sent to a parked session
        self.sessions = []  # each launched session's stdout
        self.processes = []  # each launched session's process: a test ends one by setting its returncode
        self.activations = []
        self.reselects = []  # when video was re-selected

        async def sleep(seconds):
            previous = clock.now
            await clock.sleep(seconds)
            for when, change in changes:
                if previous < when <= clock.now:
                    change()
            if opens_at is not None and previous < opens_at <= clock.now and self.sessions:
                self.sessions[-1].feed_data(b'{"level":"info","msg":"%s"}\n' % mirror_daemon.SESSION_OPEN.encode())
            if clock.now >= shutdown_at:
                signals[signal.SIGTERM]()
            await asyncio.sleep(0)

        async def launch(*args, **kwargs):
            if args[1] == "activate":
                self.activations.append(clock.now)
                # Like a real phone: it leaves USB and comes back as a new device with video enabled.
                (on_activate or (lambda: self.enable_video(device_number=2)))()
                return SimpleNamespace(returncode=0, wait=AsyncMock(return_value=0))
            self.assertEqual(kwargs["env"]["QVH_PARK"], "1")
            stdout = asyncio.StreamReader()
            self.sessions.append(stdout)
            if phone_answers and opens_at is None:
                stdout.feed_data(b'{"level":"info","msg":"PING received"}\n{"level":"info","msg":"%s"}\n'
                                 % mirror_daemon.SESSION_OPEN.encode())
            pid = 100 + len(launches)

            def send_signal(sig):
                self.video.append((pid, {signal.SIGUSR1: "on", signal.SIGUSR2: "off"}[sig], clock.now))
                if sig == signal.SIGUSR1 and video_answers:
                    stdout.feed_data(b'{"level":"info","msg":"%s"}\n' % mirror_daemon.STREAMS_ACCEPTED.encode())

            process = SimpleNamespace(pid=pid, returncode=None, stdout=stdout, send_signal=send_signal)
            launches.append(process.pid)
            self.processes.append(process)
            return process

        async def stop(process):
            stops.append((process.pid, clock.now))
            if process.returncode is None:
                process.returncode = 0
            return process.returncode

        def frame_age():
            return 0 if first_frame_at is not None and clock.now >= first_frame_at else float("inf")

        self.captures, self.details, self.phones = [], [], set()
        self.rearm_modes, self.unanswered_counts = [], []

        def write_state(state):
            states.append((clock.now, state["state"], state["pid"]))
            self.captures.append((clock.now, state.get("capture")))
            self.details.append((clock.now, state.get("detail")))
            self.unanswered_counts.append((clock.now, state.get("unanswered")))
            self.phones.add(state.get("phone"))

        async def reselect(**kwargs):
            self.reselects.append(clock.now)
            mode = kwargs.get("mode") or ("reselect-video" if kwargs.get("video_only") else None)
            self.rearm_modes.append((clock.now, mode))
            if on_rearm is not None:
                on_rearm(mode)

        reset = AsyncMock(side_effect=reselect)
        capabilities = (AsyncMock(return_value=retries_usb_activation) if capability_answers is None
                        else AsyncMock(side_effect=capability_answers))
        capture_requested = (mirror_daemon.capture_requested if requested is None
                             else lambda now=None, after=0.0: requested(clock.now))
        loop = SimpleNamespace(add_signal_handler=signals.__setitem__)
        fake_asyncio = SimpleNamespace(
            Event=asyncio.Event, get_running_loop=lambda: loop, sleep=sleep,
            create_task=asyncio.create_task, ensure_future=asyncio.ensure_future,
            wait=asyncio.wait, create_subprocess_exec=launch, subprocess=asyncio.subprocess,
            wait_for=asyncio.wait_for, TimeoutError=asyncio.TimeoutError,
        )
        guard = partial(USBPhoneGuard, usb_root=str(self.usb_root), boot_id_file=str(self.boot_id))
        attachment_info = partial(mirror_daemon._usb_attachment, str(self.usb_root), str(self.lockdown))
        video_interface_present = partial(mirror_daemon._usb_video_interface_present, str(self.usb_root))
        env = {
            "AIRTAP_PHONE_SERIAL": self.serial,
            "AIRTAP_STOP_FILE": str(self.stop_file),
            "QVH_BIN": "/fixture/qvh",
        }
        with patch.dict(os.environ, env), \
                patch('airtap.hardware.ios_agent.capture_readiness.NativeCaptureReadiness', return_value=lambda: native_ready), \
                patch.object(mirror_daemon, "asyncio", fake_asyncio), \
                patch.object(mirror_daemon, "time", SimpleNamespace(
                    time=clock.monotonic, monotonic=clock.monotonic)), \
                patch.object(mirror_daemon.paths, "RUN_DIR", str(self.root)), \
                patch.object(mirror_daemon, "FRAME_DIR", str(self.root / "frames")), \
                patch.object(mirror_daemon, "USBPhoneGuard", guard), \
                patch.object(mirror_daemon, "_usb_attachment", attachment_info), \
                patch.object(mirror_daemon, "_usb_video_interface_present", video_interface_present), \
                patch.object(mirror_daemon, "_newest_frame_age", frame_age), \
                patch.object(mirror_daemon, "_write_state", write_state), \
                patch.object(mirror_daemon, "_qvh_retries_usb_activation", capabilities), \
                patch.object(mirror_daemon, "_rearm_usb", reset), \
                patch.object(mirror_daemon, "_usbmuxd_lists_phone",
                             AsyncMock(return_value=True) if usbmuxd_lists is None else AsyncMock(side_effect=usbmuxd_lists)), \
                patch.object(mirror_daemon, "capture_requested", capture_requested), \
                patch.object(mirror_daemon, "_stop_qvh", stop):
            await asyncio.wait_for(mirror_daemon.run_usb(), timeout=5)
        return launches, stops, states, reset.await_count

    async def test_native_update_pending_never_reconfigures_or_opens_usb(self):
        launches, _, _, resets = await self.run_capture([], native_ready=False)
        self.assertEqual(launches, [])
        self.assertEqual(self.activations, [])
        self.assertEqual(resets, 0)

    async def test_capture_ignores_an_attached_phone_until_update_finishes(self):
        installing = True

        def finish_update():
            nonlocal installing
            installing = False

        with patch.object(mirror_daemon, "maintenance_active", side_effect=lambda: installing):
            await self.run_capture([(3, finish_update)], native_ready=True, shutdown_at=4)
        self.assertEqual(self.activations, [3])

    async def test_matching_signed_components_do_not_depend_on_a_version_query(self):
        launches, _, states, resets = await self.run_capture(
            [(self.OPENS + 1, self.detach_phone), (self.OPENS + 2, partial(self.attach_phone, device_number=2))],
            native_ready=True, capability_answers=AssertionError('must not run qvh --version'),
            first_frame_at=self.OPENS + 2, opens_at=self.OPENS + 2, shutdown_at=self.OPENS + 4)
        self.assertEqual(launches, [100])
        self.assertEqual(resets, 0)
        self.assertIn((self.OPENS + 2, 'mirroring', 100), states)

    async def test_unknown_capabilities_never_launch_capture_or_reset_usb(self):
        launches, stops, _, resets = await self.run_capture([], retries_usb_activation=None)
        self.assertEqual(launches, [])
        self.assertEqual(stops, [])
        self.assertEqual(resets, 0)

    async def test_transient_capability_failure_recovers_before_starting_usb(self):
        opens = 2 + self.OPENS  # the capability check answers on its second try, two seconds in
        changes = [(opens + 1, self.detach_phone), (opens + 2, partial(self.attach_phone, device_number=2))]
        launches, stops, states, resets = await self.run_capture(
            changes, first_frame_at=opens + 2, shutdown_at=opens + 4, capability_answers=[None, True],
            opens_at=opens + 2)
        self.assertEqual(launches, [100])
        self.assertEqual(resets, 0)
        self.assertIn((opens + 2, "mirroring", 100), states)
        self.assertEqual(stops, [(100, opens + 4)])

    async def test_capability_retry_does_not_reuse_a_request_from_before_startup_finished(self):
        video = self.usb_root / "1-2" / "1-2:5.0"
        video.mkdir()
        (video / "bInterfaceClass").write_text("ff\n")
        (video / "bInterfaceSubClass").write_text("2a\n")
        (self.usb_root / video.name).symlink_to(video, target_is_directory=True)
        marker = self.root / (mirror_daemon.CAPTURE_REQUEST + str(os.getuid()))
        marker.touch()
        os.utime(marker, (1, 1))
        launches, stops, _, resets = await self.run_capture(
            [], first_frame_at=7, shutdown_at=30, capability_answers=[None, True], requested=None)
        self.assertEqual(launches, [100], "the session opens parked")
        self.assertEqual(self.video, [], "an ask from before startup never turns video on")
        self.assertEqual([mode for _, mode in self.rearm_modes], ["power-cycle-usb"],
                         "video left enabled by an earlier service is never re-selected")
        self.assertIn("paused", [capture for _, capture in self.captures])

    async def test_startup_usb_gap_keeps_same_process_until_first_frame(self):
        changes = [(self.OPENS + 1, self.detach_phone), (self.OPENS + 2, partial(self.attach_phone, device_number=2))]
        launches, stops, states, resets = await self.run_capture(
            changes, first_frame_at=self.OPENS + 2, opens_at=self.OPENS + 2, shutdown_at=self.OPENS + 4)
        self.assertEqual(launches, [100])
        self.assertEqual(resets, 0)
        self.assertIn((self.OPENS + 2, "mirroring", 100), states)
        self.assertEqual(stops, [(100, self.OPENS + 4)])

    async def test_unsupported_qvh_waits_for_update_without_using_a_legacy_startup(self):
        launches, _, states, resets = await self.run_capture([], first_frame_at=1, retries_usb_activation=False)
        self.assertEqual(launches, [])
        self.assertEqual(resets, 0)
        self.assertNotIn("mirroring", [state for _, state, _ in states])

    async def test_video_left_on_by_the_service_before_is_closed_by_a_power_cut_and_enabled_afresh(self):
        # A firmware install restarts this service with the phone on the cable. The session the service before left
        # open got no PING at 4 of 4 installs, and re-selecting or deactivating video (configuration 5, 4, 5) then
        # made the iPhone ask "Trust This Computer". A power cut never has.
        self.enable_video(device_number=1)

        def power_cut(mode):
            if mode == "power-cycle-usb":
                self.detach_phone()
                self.attach_phone(device_number=2)  # back as after an unplug: video off

        launches, _, states, _ = await self.run_capture([], first_frame_at=17, shutdown_at=19, on_rearm=power_cut)
        self.assertEqual([mode for _, mode in self.rearm_modes], ["power-cycle-usb"],
                         "nothing switches the configuration of the phone's attachment")
        self.assertEqual(self.activations, [mirror_daemon.USB_VIDEO_CLOSE_SETTLE], "video is enabled afresh")
        self.assertEqual(launches, [100])
        self.assertIn((17, "mirroring", 100), states)

    async def test_video_left_on_that_power_cannot_be_cut_for_is_opened_as_it_is(self):
        self.enable_video(device_number=1)  # the cut is refused (something else on USB): USB stays as it was
        launches, _, _, _ = await self.run_capture([], first_frame_at=17, shutdown_at=19)
        self.assertEqual([mode for _, mode in self.rearm_modes], ["power-cycle-usb"])
        self.assertEqual(launches, [100])

    async def test_a_capture_that_crashed_re_selects_video_before_the_next_session(self):
        # Mid-session crashes left the phone's side of the session open: re-selecting recovered 3 of 3.
        launches, _, _, _ = await self.run_capture([(20, lambda: setattr(self.processes[0], "returncode", -5))],
                                                   first_frame_at=17, shutdown_at=45)
        self.assertEqual(launches, [100, 101])
        self.assertEqual([mode for _, mode in self.rearm_modes], ["reselect-video"])

    def enable_video(self, *, device_number):
        self.attach_phone(device_number=device_number)
        video = self.usb_root / "1-2" / "1-2:5.0"
        video.mkdir(exist_ok=True)
        (video / "bInterfaceClass").write_text("ff\n")
        (video / "bInterfaceSubClass").write_text("2a\n")
        if not (self.usb_root / video.name).exists():
            (self.usb_root / video.name).symlink_to(video, target_is_directory=True)

    async def test_the_session_opens_at_plug_in_and_video_flows_only_while_asked(self):
        # The phone shows a fixed 9:41 status bar while video flows: plugged in, it gets none until asked. The
        # session itself is opened once video just enabled at plug-in has had the waits every later session's
        # video gets, and without the re-select a later session needs. Opened at once (as it used to be), none
        # of six plug-ins gave a session that worked. Re-selected first (one night), the start after a plug-in
        # was ready in 1.6 s and the phone asked "Trust This Computer" at every plug-in.
        asked = lambda now: 40 <= now < 50
        launches, stops, states, resets = await self.run_capture(
            [], first_frame_at=45, shutdown_at=200, requested=asked,
            on_activate=lambda: self.enable_video(device_number=2))
        self.assertEqual(self.activations, [0], "enabled once, at plug-in, before anything asks")
        self.assertEqual(launches, [100], "one session for the whole plug-in")
        self.assertEqual(self.reselects, [],
                         "video just enabled at plug-in is never re-selected: the phone would ask to be trusted again")
        opened = next(when for when, _, pid in states if pid == 100)
        self.assertTrue(self.OPENS <= opened <= self.OPENS + 1, "opened once the video just enabled has had both waits")
        waiting = [capture for when, capture in self.captures if when <= opened]
        self.assertNotIn(None, waiting[waiting.index("starting"):],
                         "from plug-in on, whoever asks for the screen waits for the session, asked for or not")
        self.assertIn("paused", {capture for when, capture in self.captures if when < 40})
        self.assertEqual([(pid, video) for pid, video, _ in self.video], [(100, "on"), (100, "off")])
        self.assertTrue(40 <= self.video[0][2] <= 41, "video starts within a second of the ask")
        self.assertGreaterEqual(self.video[1][2], 50, "video lasts until the request expires")
        self.assertEqual(stops, [(100, 200)], "the session stays open until the service stops")
        self.assertTrue(any(state == "mirroring" and pid == 100 for _, state, pid in states))
        self.assertEqual({capture for when, capture in self.captures if 52 <= when < 200}, {"paused"})

    async def test_later_asks_on_the_same_plug_in_reuse_the_session_without_re_selecting_video(self):
        launches, _, states, resets = await self.run_capture(
            [], first_frame_at=45, shutdown_at=230,
            requested=lambda now: 40 <= now < 50 or 200 <= now < 220,
            on_activate=lambda: self.enable_video(device_number=2))
        self.assertEqual(self.activations, [0])
        self.assertEqual(launches, [100])
        self.assertEqual(self.reselects, [], "neither before the session opened nor for a later ask")
        self.assertEqual([video for _, video, _ in self.video], ["on", "off", "on", "off"])

    async def test_a_session_the_phone_never_answers_escalates_from_deactivate_to_power_cut_and_publishes_verdict(self):
        # On iPhone 17 Pro Max and iPhone Air, --reselect-video failed 0/15 retries after an initial
        # no-PING plug-in. Retry 1 deactivates QuickTime/Valeria (--deactivate-video); retry 2 cuts the phone's USB
        # power (--power-cycle-usb); after UNANSWERED_VERDICT consecutive no-PING failures the unanswered count
        # reaches verdict.
        launches, stops, states, resets = await self.run_capture(
            [], shutdown_at=75, phone_answers=False, on_activate=lambda: self.enable_video(device_number=2))
        self.assertEqual(self.video, [], "video is never requested from a session that did not open")
        gave_up = self.OPENS + mirror_daemon.SESSION_OPEN_WAIT
        self.assertEqual(stops[0], (100, gave_up), "given up after the open wait")
        self.assertEqual(self.reselects, [gave_up + mirror_daemon.USB_VIDEO_CLOSE_SETTLE, stops[1][1] + 15],
                         "each retry escalates USB recovery first; the session opened at plug-in did not")
        self.assertEqual([mode for _, mode in self.rearm_modes], ["deactivate-video", "power-cycle-usb"])
        self.assertEqual(len(launches), 3, "retried at once, then after 15 s")
        self.assertIn(mirror_daemon.UNANSWERED, {state for _, state in self.details})
        self.assertEqual(max(count for _, count in self.unanswered_counts), mirror_daemon.UNANSWERED_VERDICT)
        # The first retry begins at once, so whoever asks goes on waiting for it. The next is 15 s off: nobody waits.
        self.assertEqual({capture for when, capture in self.captures if gave_up <= when < stops[1][1]}, {"starting"})
        self.assertEqual({capture for when, capture in self.captures if stops[1][1] <= when < stops[1][1] + 15}, {None})

    async def test_deactivate_video_dropping_video_interface_triggers_fresh_qvh_activate(self):
        def drop_video(mode):
            if mode == "deactivate-video":
                video_dir = self.usb_root / "1-2" / "1-2:5.0"
                shutil.rmtree(video_dir, ignore_errors=True)
                (self.usb_root / "1-2:5.0").unlink(missing_ok=True)
                self.attach_phone(device_number=3)

        activates = [0]
        def activate():
            activates[0] += 1
            self.enable_video(device_number=2 if activates[0] == 1 else 4)

        launches, _, states, _ = await self.run_capture(
            [], shutdown_at=60, phone_answers=False, opens_at=40,
            on_activate=activate, on_rearm=drop_video)
        self.assertEqual(len(self.activations), 2, "deactivating back to config 4 runs a fresh qvh activate")
        self.assertEqual([mode for _, mode in self.rearm_modes], ["deactivate-video"])
        self.assertEqual(self.unanswered_counts[-1][1], 0, "opening clears the unanswered streak")

    async def test_capture_request_during_unanswered_backoff_wakes_one_immediate_recovery(self):
        marker = self.root / (mirror_daemon.CAPTURE_REQUEST + str(os.getuid()))

        def ask_for_capture():
            marker.touch()
            os.utime(marker, (46, 46))

        launches, stops, _, _ = await self.run_capture(
            [(46, ask_for_capture)], shutdown_at=75, phone_answers=False,
            requested=None, on_activate=lambda: self.enable_video(device_number=2))
        self.assertEqual(self.rearm_modes[0][1], "deactivate-video")
        self.assertEqual(self.rearm_modes[1][1], "power-cycle-usb")
        self.assertLess(self.rearm_modes[1][0], stops[1][1] + 15, "request woke retry 2 before the 15 s backoff expired")

    async def test_unanswered_capture_stays_stopped_until_the_phone_is_replugged(self):
        launches, stops, _, _ = await self.run_capture(
            [(90, self.detach_phone), (91, self.attach_phone), (110, self.detach_phone), (115, self.attach_phone)],
            shutdown_at=200, phone_answers=False)
        self.assertEqual(len(launches), 6, "three attempts on each physical plug-in")
        power_cuts = [when for when, mode in self.rearm_modes if mode == "power-cycle-usb"]
        self.assertEqual(len(power_cuts), 2)
        self.assertLess(power_cuts[0], 90)
        self.assertGreater(power_cuts[1], 115, "a brief USB gap does not replenish the power cut")

    async def test_the_power_cut_stays_spent_after_capture_and_supervisor_exit(self):
        def crash_capture():
            self.assertEqual(len(self.processes), 3)
            self.processes[-1].returncode = 1

        launches, _, _, _ = await self.run_capture([(69, crash_capture)], shutdown_at=135, phone_answers=False)
        self.assertEqual(len(launches), 3)
        self.assertEqual([mode for _, mode in self.rearm_modes], ["deactivate-video", "power-cycle-usb"])
        self.assertIn("screen capture failed (qvh exit 1); unplug and replug the cable to retry",
                      [detail for _, detail in self.details])

        launches, _, _, _ = await self.run_capture([], shutdown_at=135, phone_answers=False)
        self.assertEqual(len(launches), 3)
        self.assertEqual([mode for _, mode in self.rearm_modes], ["power-cycle-usb", "deactivate-video", "reset-bus"],
                         "the restarted service cuts power once for the video it finds on; with the no-PING power "
                         "cut spent, retry 2 resets the bus once")

    async def test_unavailable_usbmuxd_while_phone_on_usb_is_restarted_once(self):
        healed = [False]

        def on_rearm(mode):
            if mode == "restart-usbmuxd":
                healed[0] = True

        launches, _, _, _ = await self.run_capture(
            [], first_frame_at=30, shutdown_at=35, on_activate=lambda: self.enable_video(device_number=2),
            on_rearm=on_rearm, usbmuxd_lists=lambda: True if healed[0] else None)
        self.assertEqual([mode for _, mode in self.rearm_modes], ["restart-usbmuxd"])
        self.assertEqual(launches, [100], "capture must recover once restart-usbmuxd heals usbmuxd")

        launches, _, _, _ = await self.run_capture([], shutdown_at=135, usbmuxd_lists=lambda: None)
        self.assertEqual(launches, [])
        self.assertEqual(self.activations, [])
        self.assertEqual([mode for _, mode in self.rearm_modes], ["restart-usbmuxd"])
        self.assertIn("the USB phone service did not respond after restart; unplug and replug the cable",
                      [detail for _, detail in self.details])

    async def test_a_phone_that_cannot_be_discovered_does_not_start_capture(self):
        launches, _, _, _ = await self.run_capture([], shutdown_at=144, usbmuxd_lists=lambda: False)
        self.assertEqual(launches, [])
        self.assertEqual(self.activations, [])
        self.assertEqual(self.rearm_modes, [])
        self.assertIn("the USB phone service could not discover the iPhone; check the cable and unlock the phone",
                      [detail for _, detail in self.details])

    async def test_a_usb_check_that_failed_stays_reported_while_it_is_checked_again(self):
        # The failed step was shown for five seconds and then replaced by "preparing USB capture" for the two
        # minutes of the next check, with whoever asked for the screen told to wait for a session.
        await self.run_capture([], shutdown_at=400, usbmuxd_lists=lambda: False)
        failure = "the USB phone service could not discover the iPhone; check the cable and unlock the phone"
        reported = next(when for when, detail in self.details if detail == failure)
        self.assertEqual({detail for when, detail in self.details if when >= reported}, {failure})
        self.assertEqual({capture for when, capture in self.captures if when >= reported}, {None},
                         "nobody waits for a session the last check ruled out")

    async def test_a_usb_check_that_passes_again_lets_the_session_start(self):
        listed = []
        launches, _, _, _ = await self.run_capture(
            [(150, partial(listed.append, True))], shutdown_at=200, usbmuxd_lists=lambda: bool(listed))
        failure = "the USB phone service could not discover the iPhone; check the cable and unlock the phone"
        self.assertIn(failure, {detail for when, detail in self.details if when < 150})
        passed = next(written for written, (when, capture) in enumerate(self.captures) if when >= 150 and capture == "starting")
        self.assertNotIn(failure, [detail for _, detail in self.details[passed:]], "a check that passed is not reported again")
        self.assertEqual(launches, [100])

    async def test_a_usb_service_that_fails_again_on_the_same_plug_in_is_restarted_again(self):
        # A phone stays on the charger for days. A restart that worked is not the only one that plug-in gets.
        healthy = [False]

        def on_rearm(mode):
            if mode == "restart-usbmuxd":
                healthy[0] = True

        def fail_again():
            healthy[0] = False
            self.processes[-1].returncode = 1  # the session ends, so the next one checks USB first

        launches, _, _, _ = await self.run_capture(
            [(60, fail_again)], shutdown_at=120, requested=lambda now: False, on_rearm=on_rearm,
            usbmuxd_lists=lambda: True if healthy[0] else None)
        self.assertEqual([mode for _, mode in self.rearm_modes].count("restart-usbmuxd"), 2)
        self.assertEqual(len(launches), 2, "capture comes back after the second restart too")

    async def test_a_phone_that_gives_no_clear_answer_about_trust_still_gets_its_session(self):
        # `idevicepair validate` that times out or cannot reach lockdownd says nothing about trust. Each check
        # gives it TRUST_CHECK_WAIT and goes on, as before: only a clear "no" holds the session back.
        with patch.object(mirror_daemon, "_phone_accepts_trust", AsyncMock(return_value=None)):
            launches, _, _, _ = await self.run_capture([], shutdown_at=3 * mirror_daemon.TRUST_CHECK_WAIT + 40)
        self.assertEqual(launches, [100])

    async def test_a_session_that_opens_clears_the_failures_before_it(self):
        # Sessions 2 and 4 open and stay parked for 20 s before the capture program ends; every other session
        # gets no PING. Failures on either side of a session that opened are not three in a row.
        parked = {}

        def phone():
            number = len(self.sessions)
            if number in (2, 4):
                parked[number] = parked.get(number, -1) + 1
                if parked[number] == 0:
                    self.sessions[-1].feed_data(self.OPENED)
                elif parked[number] == 20:
                    self.processes[-1].returncode = 1

        launches, _, _, _ = await self.run_capture(
            [(second, phone) for second in range(1, 400)], shutdown_at=400, phone_answers=False,
            requested=lambda now: False)
        self.assertEqual(len(launches), 7, "sessions 5, 6 and 7 are the three in a row")
        self.assertEqual([mode for _, mode in self.rearm_modes].count("power-cycle-usb"), 1,
                         "the power cut is tried before the charger gives up")

    async def test_an_unanswered_request_for_video_is_counted_apart_from_sessions_that_did_not_open(self):
        # The plug-in needs the whole recovery: two sessions get no PING, the third opens. Later something asks
        # for video and the phone answers no request for it. That step gets its own three tries.
        opened = set()

        def phone():
            number = len(self.sessions)
            if number >= 3 and number not in opened:
                opened.add(number)
                self.sessions[-1].feed_data(self.OPENED)

        launches, _, _, _ = await self.run_capture(
            [(second, phone) for second in range(1, 400)], shutdown_at=400, phone_answers=False,
            video_answers=False, requested=lambda now: now >= 200)
        self.assertEqual(len(launches), 5, "two that did not open, then three whose video went unanswered")
        self.assertIn("screen capture failed (no answer to video); unplug and replug the cable to retry",
                      [detail for _, detail in self.details])

    async def test_video_that_starts_clears_the_unanswered_requests_before_it(self):
        # Every session opens. Sessions 1 and 2 answer no request for video; session 3 answers, and its capture
        # program ends four seconds later. The three sessions after it are the three in a row.
        since_asked = []

        def phone():
            if any(pid == 102 and video == "on" for pid, video, _ in self.video):
                since_asked.append(None)
                if len(since_asked) == 1:
                    self.sessions[-1].feed_data(b'{"level":"info","msg":"%s"}\n' % mirror_daemon.STREAMS_ACCEPTED.encode())
                elif len(since_asked) == 5:
                    self.processes[-1].returncode = 1

        launches, _, _, _ = await self.run_capture(
            [(second, phone) for second in range(1, 400)], shutdown_at=400, video_answers=False)
        self.assertEqual(len(launches), 6)

    async def test_a_parked_session_that_ignores_a_request_for_video_is_replaced_while_the_ask_waits(self):
        # Not seen yet; the iPhone 17 that went silent is the reason to check: a session that does not answer a
        # request for video within seconds is replaced, instead of failing every ask for NO_FRAMES_TIMEOUT.
        launches, stops, states, resets = await self.run_capture(
            [], shutdown_at=60, requested=lambda now: now >= 30, video_answers=False)
        self.assertEqual(stops[0][0], 100)
        self.assertLessEqual(stops[0][1], 30 + mirror_daemon.STREAMS_ACCEPT_WAIT + 1)
        self.assertEqual(resets, 1, "the replacement session re-selects video first")
        self.assertEqual(launches[:2], [100, 101])
        self.assertNotIn("on", {capture for _, capture in self.captures}, "askers never see video that is not coming")
        replaced = next(when for when, _, pid in states if pid == 101)
        self.assertNotIn(None, {capture for when, capture in self.captures if 30 <= when <= replaced},
                         "the ask waits from the request until the replacement is open")

    async def test_a_phone_that_comes_back_between_two_checks_gets_a_new_session(self):
        launches, stops, _, _ = await self.run_capture(
            [(20, partial(self.enable_video, device_number=3))], shutdown_at=40, requested=lambda now: False)
        self.assertEqual(launches, [100, 101])
        self.assertEqual(stops[0], (100, 20))

    def test_unanswered_sessions_are_retried_at_once_then_further_apart(self):
        self.assertEqual([mirror_daemon.unanswered_backoff(n) for n in (0, 1, 2, 3, 4, 10)], [0, 0, 15, 30, 60, 300])
        # Asking for the screen ends that wait at once until the verdict stands; after it, at most once a minute.
        # Setup and the server ask every few seconds, and a phone that has stopped answering was retried each time.
        asking = mirror_daemon.asking_retries_now
        self.assertTrue(asking(1, 0.0) and asking(mirror_daemon.UNANSWERED_VERDICT - 1, 0.0))
        self.assertFalse(asking(mirror_daemon.UNANSWERED_VERDICT, 0.0))
        self.assertFalse(asking(mirror_daemon.UNANSWERED_VERDICT + 4, 59.0))
        self.assertTrue(asking(mirror_daemon.UNANSWERED_VERDICT, 60.0))

    async def test_a_phone_replugged_after_a_capture_gets_video_enabled_again_without_a_crash(self):
        # Seen five times on one charger: after a capture, the replugged phone's paused path
        # called the attachment helper that the capture loop had replaced with a string, and the service died.
        self.enable_video(device_number=1)
        changes = [(140, self.detach_phone), (150, partial(self.attach_phone, device_number=3))]
        launches, stops, _, _ = await self.run_capture(
            changes, first_frame_at=1, shutdown_at=200, requested=lambda now: now < 10)
        self.assertEqual(launches, [100, 101], "a new parked session for the replugged phone")
        self.assertEqual(stops[0], (100, 140))
        self.assertEqual(len(self.activations), 1, "video enabled again for the replugged phone")
        self.assertGreaterEqual(self.activations[0], 150)
        self.assertEqual([when for when in self.reselects if when >= 140], [],
                         "video enabled for the replugged phone is not re-selected either")

    async def test_startup_stops_for_a_different_phone_on_the_first_poll(self):
        first_poll = self.OPENS + 0.5
        changes = [(first_poll, partial(self.attach_phone, serial="ANOTHERPHONE"))]
        launches, stops, states, _ = await self.run_capture(changes, shutdown_at=self.OPENS + 4)
        self.assertEqual(launches, [100])
        self.assertEqual(stops, [(100, first_poll)])
        self.assertFalse(any(state == "mirroring" for _, state, _ in states))

    async def test_startup_stops_for_stop_file_on_the_first_poll(self):
        first_poll = self.OPENS + 0.5
        launches, stops, states, _ = await self.run_capture(
            [(first_poll, self.stop_file.touch)], shutdown_at=self.OPENS + 4)
        self.assertEqual(launches, [100])
        self.assertEqual(stops, [(100, first_poll)])
        self.assertFalse(any(state == "mirroring" for _, state, _ in states))

    async def test_startup_stops_at_grace_deadline_if_phone_never_returns(self):
        launches, stops, states, _ = await self.run_capture(
            [(self.OPENS + 1, self.detach_phone)], shutdown_at=self.OPENS + 8, phone_answers=False)
        self.assertEqual(launches, [100])
        self.assertEqual(stops, [(100, self.OPENS + mirror_daemon.USB_STARTUP_GRACE)])
        self.assertFalse(any(state == "mirroring" for _, state, _ in states))

    async def test_every_state_written_says_whose_capture_this_is(self):
        # Setup starts the capture again only when it holds another phone than the one being bound.
        from airtap.hardware.ios_agent.identity import phone_id
        await self.run_capture([], first_frame_at=1)
        self.assertEqual(self.phones, {phone_id(self.serial)})

    async def test_unplug_after_first_frame_stops_on_the_first_poll(self):
        launches, stops, states, _ = await self.run_capture(
            [(self.OPENS + 2, self.detach_phone)], first_frame_at=self.OPENS + 1, shutdown_at=self.OPENS + 4)
        self.assertEqual(launches, [100])
        self.assertIn((self.OPENS + 1, "mirroring", 100), states)
        self.assertEqual(stops, [(100, self.OPENS + 2)])

    async def test_a_capture_that_ends_by_itself_keeps_whoever_asks_waiting_for_the_next_session(self):
        # The capture program aborts in the middle of a task now and then, and is started again for memory. Its
        # next session is seconds away, so a look at the screen made meanwhile waits for it. It used to be told
        # at once that there was no capture.
        ended = self.OPENS + 14

        def end_capture():
            self.processes[0].returncode = -5

        launches, stops, states, _ = await self.run_capture(
            [(ended, end_capture)], first_frame_at=self.OPENS + 1, shutdown_at=ended + 22)
        self.assertEqual(launches, [100, 101])
        self.assertEqual(stops[0], (100, ended))
        again = next(when for when, _, pid in states if pid == 101)
        self.assertEqual([capture for when, capture in self.captures if when == ended][-1], "starting")
        self.assertEqual({capture for when, capture in self.captures if ended < when < again}, {"starting"})
        self.assertIn("on", {capture for when, capture in self.captures if when > again})

    async def test_brief_usb_reenumeration_preserves_capture_request_while_long_unplug_clears_it(self):
        self.enable_video(device_number=1)
        marker = self.root / (mirror_daemon.CAPTURE_REQUEST + str(os.getuid()))

        def ask():
            marker.touch()
            os.utime(marker, (20, 20))

        changes = [
            (20, ask),
            (25, self.detach_phone),
            (26, partial(self.enable_video, device_number=2)),  # 1 s re-enumeration (< SAME_PLUG_IN_SECONDS)
            (50, self.detach_phone),
            (56, partial(self.enable_video, device_number=3)),  # 6 s real unplug (>= SAME_PLUG_IN_SECONDS)
        ]
        launches, _, _, _ = await self.run_capture(changes, first_frame_at=21, shutdown_at=80, requested=None)
        self.assertEqual(launches, [100, 101, 102])
        self.assertTrue(any(pid == 100 and state == "on" for pid, state, _ in self.video), self.video)
        self.assertTrue(any(pid == 101 and state == "on" for pid, state, _ in self.video),
                        "brief USB re-enumeration must preserve the in-flight capture request")
        self.assertFalse(any(pid == 102 and state == "on" for pid, state, _ in self.video),
                         "a real unplug (>= SAME_PLUG_IN_SECONDS) must clear the old capture request")
        self.assertIn("paused", {capture for when, capture in self.captures if when >= 66})

    def test_request_capture_retouches_while_paused_or_starting_to_break_absent_at_deadlock(self):
        from airtap.hardware.ios_agent import screen
        now = [100.0]
        absent_at = [101.0]  # bumped after the initial touch at 100.0
        touches = []
        real_utime = os.utime

        def fake_utime(path):
            touches.append(now[0])
            real_utime(path, (now[0], now[0]))

        def fake_sleep(seconds):
            now[0] += seconds

        def fake_mirror_state():
            marker = self.root / (mirror_daemon.CAPTURE_REQUEST + str(os.getuid()))
            mtime = marker.stat().st_mtime if marker.exists() else 0.0
            if now[0] < 101.2:
                return {"capture": "starting"}
            return {"capture": "on" if mtime > absent_at[0] else "paused"}

        with patch.object(screen.paths, "RUN_DIR", str(self.root)), \
                patch.object(screen, "mirror_state", fake_mirror_state), \
                patch.object(screen.os, "utime", fake_utime), \
                patch.object(screen.time, "monotonic", lambda: now[0]), \
                patch.object(screen.time, "sleep", fake_sleep):
            screen.request_capture(wait=30.0)
        self.assertGreaterEqual(len(touches), 2, "must re-touch while waiting instead of deadlocking in paused")
        self.assertLess(now[0] - 100.0, 2.0, "must exit promptly once re-touch exceeds absent_at")

        # wait=0 touches once and returns without sleeping.
        touches.clear()
        sleeps = []
        with patch.object(screen.paths, "RUN_DIR", str(self.root)), \
                patch.object(screen, "mirror_state", lambda: {"capture": "paused"}), \
                patch.object(screen.os, "utime", fake_utime), \
                patch.object(screen.time, "monotonic", lambda: now[0]), \
                patch.object(screen.time, "sleep", sleeps.append):
            screen.request_capture(wait=0)
        self.assertEqual(len(touches), 1)
        self.assertEqual(sleeps, [])


class HeartbeatTests(unittest.IsolatedAsyncioTestCase):
    async def test_state_keeps_being_written_through_a_long_wait(self):
        written = []
        async def long_wait():
            await asyncio.sleep(0.12)
            return "done"
        with patch.object(mirror_daemon, "_write_state", lambda state: written.append(dict(state))):
            result = await mirror_daemon._keeping_state_fresh(long_wait(), {"state": "connecting"}, every=0.03)
        self.assertEqual(result, "done")
        self.assertGreaterEqual(len(written), 2)
        self.assertEqual(written[0]["state"], "connecting")


if __name__ == "__main__":
    unittest.main()


class PhoneAcceptsTrust(unittest.IsolatedAsyncioTestCase):
    """The capture session waits for the phone to accept the charger's trust record, not for a saved file."""

    async def answer(self, returncode, text):
        proc = AsyncMock()
        proc.returncode = returncode
        proc.communicate = AsyncMock(return_value=(text.encode(), None))
        with patch.object(mirror_daemon.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc)):
            return await _ASKS_THE_PHONE()

    async def test_reads_what_idevicepair_says(self):
        self.assertIs(await self.answer(0, "SUCCESS: Validated pairing with device 0000"), True)
        for said in ("ERROR: Device 0000 is not paired with this host",
                     "ERROR: Please accept the trust dialog on the screen of device 0000, then attempt to pair again.",
                     "ERROR: Device 0000 said that the user denied the trust dialog.",
                     "ERROR: Could not validate with device 0000 because a passcode is set."):
            self.assertIs(await self.answer(1, said), False, said)
        self.assertIsNone(await self.answer(1, "ERROR: Could not connect to lockdownd, error code -3"))
        with patch.object(mirror_daemon.asyncio, "create_subprocess_exec", AsyncMock(side_effect=OSError())):
            self.assertEqual(await _ASKS_THE_PHONE(), "unavailable")

    async def test_a_phone_with_no_saved_record_is_not_asked_at_all(self):
        # `idevicepair validate` with no record sends one of its own: only usbmuxd may ask a phone to trust.
        ran = AsyncMock()
        with tempfile.TemporaryDirectory() as lockdown, \
                patch.dict(os.environ, {"AIRTAP_PHONE_SERIAL": "00008140-001A2B3C4D5E6F70"}), \
                patch.object(mirror_daemon.asyncio, "create_subprocess_exec", ran):
            self.assertIs(await _ASKS_THE_PHONE(lockdown), False)
            ran.assert_not_called()
            Path(lockdown, "00008140-001A2B3C4D5E6F70.plist").write_bytes(b"record")
            self.assertIs(mirror_daemon._has_saved_trust(lockdown), True)
            ran.side_effect = OSError()
            self.assertEqual(await _ASKS_THE_PHONE(lockdown), "unavailable")  # it holds one: the phone is asked
        self.assertIsNone(mirror_daemon._has_saved_trust("/nonexistent"))

    async def waited(self, answers):
        clock = [0.0]

        async def sleep(seconds):
            clock[0] += seconds

        async def accepts():
            return answers(clock[0])

        with patch.object(mirror_daemon, "_usbmuxd_lists_phone", AsyncMock(return_value=True)), \
                patch.object(mirror_daemon, "_phone_accepts_trust", accepts), \
                patch.object(mirror_daemon.time, "monotonic", lambda: clock[0]), \
                patch.object(mirror_daemon.asyncio, "sleep", sleep), \
                self.assertLogs(mirror_daemon.log, "INFO") as logs:
            await mirror_daemon._await_trust_check(lambda: True, asyncio.Event())
        return clock[0], logs.output[-1]

    async def test_waits_as_long_as_the_person_takes_to_tap_trust(self):
        waited, line = await self.waited(lambda now: now >= 300)  # longer than TRUST_CHECK_WAIT
        self.assertEqual(waited, 300)
        self.assertIn("the phone accepts the charger's trust record after 300s", line)

    async def test_an_unclear_answer_is_given_the_usual_limit_and_no_more(self):
        waited, line = await self.waited(lambda now: None)
        self.assertEqual(waited, mirror_daemon.TRUST_CHECK_WAIT)
        self.assertIn("no clear answer", line)

    async def test_a_charger_that_cannot_ask_goes_on_as_before(self):
        waited, line = await self.waited(lambda now: "unavailable")
        self.assertEqual(waited, 0)
        self.assertIn("usbmuxd lists the phone after 0s", line)
