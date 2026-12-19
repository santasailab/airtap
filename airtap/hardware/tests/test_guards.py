"""Offline hardware regressions. All transport, frames and sysfs fixtures are fake."""

import asyncio
import errno
import json
import os
from pathlib import Path
import runpy
import socket
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import numpy as np
from dbus_fast import Variant

from airtap.hardware.ios_agent import hid_client, screen
from airtap.hardware.ios_agent.hid_core import HidCore, NotConnected
from airtap.hardware.ios_agent.hid_daemon import Daemon, validated_input_scope
from airtap.hardware.ios_agent.hid_descriptor import consumer_report, keyboard_report, mouse_report
from airtap.hardware.ios_agent.le_hid import HID_PATH
from airtap.hardware.ios_agent.identity import HardwareUnavailable, PhoneAbsent, USBPhoneGuard, attached_serial
from airtap.hardware.ios_agent.pointer import Calibration, CalibrationMissing, Pointer, PointerResult, PointerUnverified
from airtap.hardware.ios_agent.vision import pointer_pair


class PointerGuardTests(unittest.IsolatedAsyncioTestCase):
    def pointer(self):
        cal = Calibration.default()
        cal.measured = True
        return Pointer(cal)

    async def test_no_button_for_unverified_or_clamped_target(self):
        for result in (
            PointerResult((100, 100), None, None, False),
            PointerResult((100, 100), (100, 100), (0, 0), True, clamped=True),
            PointerResult((100, 100), None, (0, 0), True),
        ):
            for name, args in (("tap", (100, 100)), ("double_tap", (100, 100)),
                               ("long_press", (100, 100)), ("drag", (100, 100, 200, 200))):
                with self.subTest(action=name, result=result):
                    ptr = self.pointer()
                    ptr.move_to = AsyncMock(return_value=result)
                    with patch.object(hid_client, "call", new_callable=AsyncMock) as send:
                        with self.assertRaises(PointerUnverified):
                            await getattr(ptr, name)(*args)
                        send.assert_not_awaited()

    async def test_unverified_tap_says_why(self):
        from airtap.hardware.ios_agent.pointer import NO_POINTER_NOTE
        ptr = self.pointer()
        ptr.move_to = AsyncMock(return_value=PointerResult((100, 100), None, None, False, notes=[NO_POINTER_NOTE]))
        with patch.object(hid_client, "call", new_callable=AsyncMock) as send:
            with self.assertRaisesRegex(PointerUnverified, "AssistiveTouch"):
                await ptr.tap(100, 100)
            send.assert_not_awaited()

    async def test_button_actions_cannot_disable_verification(self):
        ptr = self.pointer()
        ptr.move_to = AsyncMock()
        for name, args in (("tap", (1, 2)), ("double_tap", (1, 2)),
                           ("long_press", (1, 2)), ("drag", (1, 2, 3, 4))):
            with self.assertRaises(PointerUnverified):
                await getattr(ptr, name)(*args, verify=False)
        ptr.move_to.assert_not_awaited()

    async def test_a_fling_ends_at_full_speed(self):
        # Coarse to fine stops a list where it was dragged; a page only turns when the pointer is still fast at release.
        ptr = self.pointer()
        ptr._scale = lambda: 1.0
        ptr._stream = AsyncMock()
        await ptr.move_by(500, 0)
        careful = [c.args[0] for c in ptr._stream.await_args_list]
        ptr._stream.reset_mock()
        await ptr.move_by(500, 0, fling=True)
        self.assertEqual([c.args[0] for c in ptr._stream.await_args_list], careful[::-1])
        self.assertGreater(careful[0], careful[-1])

    async def test_learned_duration_paces_the_calibrated_reports_without_pausing_after_the_fling(self):
        ptr = self.pointer()
        ptr._scale = lambda: 1
        ptr.plan = lambda *_: [(16, 10), (4, 6), (1, 4)]
        now = [10.]
        reports = []
        async def send(x, y, count):
            reports.append((x, y, count))
            now[0] += count * .008
        async def pause(seconds):
            now[0] += seconds
        ptr._stream = send
        with patch('airtap.hardware.ios_agent.pointer.time.monotonic', side_effect=lambda: now[0]), patch(
                'airtap.hardware.ios_agent.pointer.asyncio.sleep', side_effect=pause):
            await ptr.move_by(0, -200, fling=True, duration=.37)
        self.assertEqual(reports, [(0, -1, 4), (0, -4, 6), (0, -16, 10)])
        self.assertAlmostEqual(now[0] - 10, .37)

    async def test_measured_tap_sends_one_click(self):
        ptr = self.pointer()
        ptr.move_to = AsyncMock(return_value=PointerResult((100, 100), (100, 100), (0, 0), True))
        with patch.object(hid_client, "call", new_callable=AsyncMock) as send, patch(
                "airtap.hardware.ios_agent.pointer.asyncio.sleep", new_callable=AsyncMock):
            await ptr.tap(100, 100)
        send.assert_awaited_once_with("mouse_click", mask=1, hold=0.06)

    async def test_move_path_subdivides_diagonals_keeps_straight_segments_and_sums_reports(self):
        ptr = self.pointer()
        moves = []

        async def record_move(dx, dy, fling=False):
            moves.append((dx, dy, fling))
            return 3

        ptr.move_by = record_move
        # 1) Long diagonal (100, 100) -> (200, 160) with step_px=40 splits into ceil(100/40)=3 sub-steps.
        # 2) Duplicate point is skipped.
        # 3) Purely vertical segment (200, 160) -> (200, 300) stays a single move_by call.
        reports = await ptr.move_path([(100, 100), (200, 160), (200, 160), (200, 300)], step_px=40.0)
        self.assertEqual(len(moves), 4)
        self.assertEqual(reports, 12)
        self.assertTrue(all(not fling for _, _, fling in moves))
        self.assertAlmostEqual(sum(dx for dx, _, _ in moves[:3]), 100.0)
        self.assertAlmostEqual(sum(dy for _, dy, _ in moves[:3]), 60.0)
        self.assertEqual(moves[3], (0.0, 140.0, False))

    async def test_drag_path_holds_button_through_waypoints_and_releases_on_error(self):
        ptr = self.pointer()
        ptr._scale = lambda: 1.0
        ptr.bounds = lambda: (20.0, 20.0, 480.0, 1060.0)
        ptr.pos = (100.0, 100.0)
        ptr.move_to = AsyncMock(return_value=PointerResult((100, 100), (100, 100), (0, 0), True))
        ptr.move_path = AsyncMock(return_value=10)
        with patch.object(hid_client, "call", new_callable=AsyncMock) as send, patch(
                "airtap.hardware.ios_agent.pointer.asyncio.sleep", new_callable=AsyncMock) as sleep:
            await ptr.drag_path([(100, 100), (200, 150), (500, 1100)], verify=True, step_px=30.0)
        self.assertEqual(send.await_args_list[0].args, ("mouse_button",))
        self.assertEqual(send.await_args_list[0].kwargs, dict(mask=1, down=True))
        self.assertEqual(send.await_args_list[-1].kwargs, dict(mask=1, down=False))
        # Out-of-bounds waypoint (500, 1100) was clamped to reachable bounds (480, 1060).
        self.assertEqual(ptr.move_path.await_args.args[0], [(100.0, 100.0), (200.0, 150.0), (480.0, 1060.0)])
        self.assertEqual(ptr.move_path.await_args.kwargs, dict(step_px=30.0))
        self.assertFalse(ptr.trusted_position())
        self.assertGreater(sleep.await_args_list[-1].args[0], 0.35)

        # Mid-drag failure still releases the mouse button.
        ptr.move_path = AsyncMock(side_effect=RuntimeError("link lost"))
        with patch.object(hid_client, "call", new_callable=AsyncMock) as send, patch(
                "airtap.hardware.ios_agent.pointer.asyncio.sleep", new_callable=AsyncMock):
            with self.assertRaisesRegex(RuntimeError, "link lost"):
                await ptr.drag_path([(100, 100), (150, 150)], verify=True)
        self.assertEqual(send.await_args_list[-1].kwargs, dict(mask=1, down=False))

        with self.assertRaises(PointerUnverified):
            await ptr.drag_path([(100, 100), (150, 150)], verify=False)

    async def test_unmeasured_calibration_cannot_move_or_auto_calibrate(self):
        ptr = Pointer(Calibration.default())
        ptr._move_fast = AsyncMock()
        ptr.calibrate = AsyncMock()
        for verify in (False, True):
            with self.assertRaises(CalibrationMissing):
                await ptr.move_to(100, 100, verify=verify)
        ptr._move_fast.assert_not_awaited()
        ptr.calibrate.assert_not_awaited()

    async def test_legacy_calibration_requires_explicit_measured_marker(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "legacy.json"
            values = dict(Calibration.default().__dict__)
            del values["measured"]
            path.write_text(json.dumps(values))
            self.assertFalse(Calibration.load(str(path)).measured)

    async def test_a_calibration_measured_over_classic_bluetooth_is_set_aside_until_the_phone_is_measured_again(self):
        # The gains hold for the rate iOS sees reports at, and over LE they arrive in bursts.
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "pointer-SERIAL.json"
            cal = Calibration.default()
            cal.measured, cal.device = True, "SERIAL"
            cal.save(str(path))
            saved = json.loads(path.read_text())
            self.assertEqual(saved["transport"], "le", "every save says which link it was measured over")
            self.assertTrue(Calibration.load(str(path)).measured)
            del saved["transport"]  # as every calibration saved before the move to LE
            path.write_text(json.dumps(saved))
            ptr = Pointer()
            with patch("airtap.hardware.ios_agent.pointer.attached_phone", return_value="SERIAL"), \
                    patch("airtap.hardware.ios_agent.pointer.cal_path", return_value=str(path)), \
                    patch("airtap.hardware.ios_agent.pointer.latest_frame", side_effect=RuntimeError("no picture")), \
                    self.assertLogs("ios-agent.pointer", "WARNING") as logs:
                self.assertFalse(ptr.cal.measured, "as a phone that was never measured")
                ptr._phone_checked = 0  # its next look at the same file
                self.assertFalse(ptr.cal.measured)
                with self.assertRaises(CalibrationMissing):
                    await ptr.ensure_calibrated()
            self.assertEqual(sum("set aside" in line for line in logs.output), 1, "said once")
            self.assertNotIn("transport", json.loads(path.read_text()), "the old file is left for the new measurement to replace")

    async def test_a_big_step_that_crosses_the_narrow_side_is_measured_on_the_long_side(self):
        # A test iPhone (1206 x 2622 frame): over LE one 16-count report moved the pointer about
        # 317 px, so the 4 reports a run needs crossed the whole width. It saved the screen, not the pointer:
        # 1178 px edge to edge / 4 = 294.5, and y_factor 1.0781.
        # The same phone from its Home screen: each 1-count run ended over a dock icon, whose hover highlight hid the
        # pointer, and the fine step fell back to 16-count speed / 66 (4.83 instead of about 11.4).
        for name, speed, want, fine_seen in (("fast pointer", {"x": 317.5, "y": 317.5}, (317.5, 1.0), True),
                                             ("pointer that fits", {"x": 100.0, "y": 110.0}, (100.0, 1.1), True),
                                             ("fine runs end over an icon", {"x": 317.5, "y": 317.5}, (317.5, 1.0), False)):
            with self.subTest(name), tempfile.TemporaryDirectory() as folder:
                ptr = Pointer()

                async def corner_probe():
                    ptr._measuring_disc = 28.0
                    return (54.0, 2556.0), (min(54 + 4 * speed["x"], 1192.0), 2556 - 4 * speed["y"])

                async def measure(axis, sign, step, n):
                    if step == 1 and not fine_seen:
                        return None
                    per_report = speed[axis] * {16: 1, 4: 52.5 / 317.5, 1: 11.3 / 317.5}[step]
                    return min(n * per_report, 1178.0 if axis == "x" else 2172.0)  # stops at the screen's edge

                ptr._corner_probe, ptr._measure = corner_probe, measure
                ptr._stream, ptr.detect_orientation = AsyncMock(), AsyncMock(return_value=False)
                with patch("airtap.hardware.ios_agent.pointer.latest_frame",
                           return_value=SimpleNamespace(width=1206, height=2622)), \
                        patch("airtap.hardware.ios_agent.pointer.attached_phone", return_value="SERIAL"), \
                        patch("airtap.hardware.ios_agent.pointer.cal_path",
                              return_value=str(Path(folder) / "pointer-SERIAL.json")):
                    cal = await ptr.calibrate()
                self.assertEqual((cal["gains"]["16"], cal["y_factor"]), want)
                self.assertEqual(cal["gains"]["4"], round(want[0] * 52.5 / 317.5, 4), "the finer steps still measured")
                fine = want[0] * 11.3 / 317.5 if fine_seen else cal["gains"]["4"] / 4.65  # unseen: from the medium step
                self.assertAlmostEqual(cal["gains"]["1"], fine, places=3)

    async def test_a_long_run_that_wanders_off_its_line_is_still_measured(self):
        # A test iPhone, 1-count runs along the bottom edge: the pointer ended 26 and 20 px off the
        # line it was sent along, both were set aside, and calibration fell back to 16-count speed / 66 (4.83, not 11.5).
        ptr = self.pointer()
        ptr._measuring_disc = 28.3
        ptr._stream, ptr._frame_after = AsyncMock(), AsyncMock()
        for discs, travel in (([(52, 2578, 9), (834, 2552, 9)], 782), ([(68, 2562, 9), (786, 2582, 9)], 718),
                              ([(66, 2562, 9), (390, 2555, 9)], 324),
                              ([(52, 2578, 9), (400, 2300, 9)], None),  # not one disc moving sideways
                              ([(52, 2578, 9), (70, 2578, 9)], None)):  # too short to tell two discs apart
            with self.subTest(discs=discs), \
                    patch("airtap.hardware.ios_agent.pointer.asyncio.sleep", new_callable=AsyncMock), \
                    patch("airtap.hardware.ios_agent.pointer.gray"), \
                    patch("airtap.hardware.ios_agent.pointer.moved_discs", return_value=discs):
                self.assertEqual(await ptr._measure("x", 1, 1, 68), travel)

    async def test_missing_post_move_frame_is_not_verification(self):
        with patch("airtap.hardware.ios_agent.pointer.fresh_frame", new_callable=AsyncMock,
                   return_value=(Mock(), False)):
            with self.assertRaises(PointerUnverified):
                await self.pointer()._frame_after(time.time())


class FrameGuardTests(unittest.TestCase):
    def test_fresh_frame_keeps_native_pixels(self):
        frame = screen.Frame(b"jpeg", 1260, 2736, time.time())
        with patch.object(screen, "mirror_state", return_value={"state": "mirroring"}), patch.object(
                screen, "_newest_complete", return_value=frame):
            self.assertIs(screen.latest_frame(), frame)

    def test_heartbeat_cannot_make_stale_frame_current(self):
        frame = screen.Frame(b"jpeg", 1260, 2736, time.time() - 10)
        with patch.object(screen, "mirror_state", return_value={"state": "mirroring"}), patch.object(
                screen, "_newest_complete", return_value=frame):
            with self.assertRaises(screen.MirrorInactive):
                screen.latest_frame()


class PointerVisionTests(unittest.TestCase):
    @staticmethod
    def frame(x, y):
        yy, xx = np.mgrid[:400, :498]
        pixels = np.full((400, 498), 100, dtype=np.int16)
        pixels[(xx - x) ** 2 + (yy - y) ** 2 <= 11 ** 2] = 130
        return pixels

    def test_before_after_disc_matches_requested_direction(self):
        for start, end in (((100, 200), (140, 200)), ((140, 200), (100, 200))):
            a, b = pointer_pair(self.frame(*start), self.frame(*end), start, end)
            for measured, expected in ((a, start), (b, end)):
                self.assertIsNotNone(measured)
                self.assertAlmostEqual(measured[0], expected[0], delta=1.5)
                self.assertAlmostEqual(measured[1], expected[1], delta=1.5)

    def test_repeated_move_finds_the_pointer_over_a_moving_background(self):
        # An animated background (Weather's sky) changes between any two frames. Blobs brighter than the pointer
        # jump around each frame; only the pointer changes the same way in both repetitions of the same move.
        rng = np.random.default_rng(7)
        yy, xx = np.mgrid[:400, :498]

        def busy(x, y):
            pixels = self.frame(x, y)
            for bx, by in rng.integers(60, 340, size=(4, 2)):
                pixels[(xx - bx) ** 2 + (yy - by) ** 2 <= 12 ** 2] += 60
            return pixels

        start, end = (100, 200), (140, 200)
        g0, g1, g2, g3 = busy(*start), busy(*end), busy(*start), busy(*end)
        _, alone = pointer_pair(g0, g1, start, end, window=120)
        self.assertTrue(alone is None or abs(alone[0] - end[0]) + abs(alone[1] - end[1]) > 5)
        a, b = pointer_pair(g0, g1, start, end, window=120, again=(g2, g3))
        for measured, expected in ((a, start), (b, end)):
            self.assertIsNotNone(measured)
            self.assertAlmostEqual(measured[0], expected[0], delta=2)
            self.assertAlmostEqual(measured[1], expected[1], delta=2)

    def test_static_image_does_not_invent_verified_pointer(self):
        frame = self.frame(100, 200)
        self.assertEqual(pointer_pair(frame, frame, (100, 200), (140, 200)), (None, None))


class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.usb = self.root / "usb"
        self.usb.mkdir()
        self.boot = self.root / "boot"
        self.boot.write_text("boot-one")
        self.stop = self.root / "STOP"
        self.guard = USBPhoneGuard("ABC123", str(self.stop), usb_root=str(self.usb), boot_id_file=str(self.boot))

    def phone(self, name="1-1", serial="ABC123", address="2"):
        path = self.usb / name
        path.mkdir(exist_ok=True)
        for key, value in {"idVendor": "05ac", "idProduct": "12a8", "serial": serial,
                           "busnum": "1", "devnum": address}.items():
            (path / key).write_text(value)
        return path

    def test_only_expected_single_phone_is_accepted(self):
        with self.assertRaises(HardwareUnavailable):
            self.guard.attachment_id()
        self.phone(serial="WRONG")
        with self.assertRaises(HardwareUnavailable):
            self.guard.attachment_id()
        self.phone(serial="ABC-123")
        self.assertEqual(self.guard.attachment_id(), "boot-one:ABC123:1:2")
        self.phone("1-2")
        with self.assertRaises(HardwareUnavailable):
            self.guard.attachment_id()

    def test_a_phone_that_goes_while_it_is_being_read_is_absent_not_unreadable(self):
        # The charger's own video reconfiguration takes the phone off USB for about a second. A read that
        # meets it must say "not on USB just now" (which callers wait out), not "USB cannot be read":
        # that difference once failed a pairing 3.8 s into its window.
        path = self.phone()
        (path / "devnum").unlink()  # listed, and gone before its address was read
        with self.assertRaises(PhoneAbsent):
            self.guard.attachment_id()
        self.phone()
        real = Path.read_text
        def going(file, *args, **kwargs):
            if file.name == "serial":
                raise OSError(errno.ENODEV, "No such device")  # what sysfs says of a device being removed
            return real(file, *args, **kwargs)
        with patch.object(Path, "read_text", going):
            with self.assertRaises(PhoneAbsent):
                self.guard.attachment_id()
            self.assertEqual(attached_serial(str(self.usb)), None)
        def unreadable(file, *args, **kwargs):
            if file.name == "serial":
                raise PermissionError(errno.EACCES, "Permission denied")
            return real(file, *args, **kwargs)
        with patch.object(Path, "read_text", unreadable):
            with self.assertRaises(HardwareUnavailable) as caught:
                self.guard.attachment_id()
            self.assertNotIsInstance(caught.exception, PhoneAbsent, "a read that is refused is still an error")

    def test_stop_and_replug_are_observable(self):
        path = self.phone()
        first = self.guard.attachment_id()
        (path / "devnum").write_text("3")
        self.assertNotEqual(self.guard.attachment_id(), first)
        self.stop.touch()
        with self.assertRaises(HardwareUnavailable):
            self.guard.attachment_id()

    def test_configured_serial_accepts_sysfs_hyphen_form(self):
        self.phone(serial="abc-123")
        guard = USBPhoneGuard("abc-123", str(self.stop), usb_root=str(self.usb), boot_id_file=str(self.boot))
        self.assertEqual(guard.attachment_id(), "boot-one:ABC123:1:2")


class DaemonGuardTests(unittest.IsolatedAsyncioTestCase):
    def daemon(self):
        guard = Mock()
        guard.attachment_id.return_value = "attachment-one"
        return Daemon("AA:BB:CC:DD:EE:FF", guard=guard, bluez=Mock())

    async def test_wake_evidence_distinguishes_link_and_completed_socket_reports(self):
        daemon = self.daemon()
        daemon.core.key_hold = daemon.core.key_gap = 0
        ia, ib = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        daemon.core.attach(daemon.expected_address, ia.send)
        try:
            with self.assertLogs("ios-agent.hid", level="INFO") as captured:
                result = await daemon.dispatch({"cmd": "key", "combo": "shift",
                                                "expected_attachment": "attachment-one"})
            self.assertEqual(result, {"ok": True})
            messages = [record.getMessage() for record in captured.records]
            self.assertEqual([line.split("phase=")[1].split()[0] for line in messages],
                             ["admitted", "linked", "reports_sent"])
            ib.setblocking(False)
            self.assertEqual(ib.recv(64), keyboard_report(2))
            self.assertEqual(ib.recv(64), keyboard_report(0))
            self.assertNotIn("attachment-one", " ".join(messages))
            self.assertNotIn(daemon.expected_address, " ".join(messages))
        finally:
            daemon.core.detach("test cleanup")
            ia.close(); ib.close()

    async def test_failed_wake_has_no_false_delivery_or_exception_detail(self):
        daemon = self.daemon()
        daemon._link = AsyncMock(side_effect=NotConnected("private diagnostic"))
        with self.assertLogs("ios-agent.hid", level="INFO") as captured:
            with self.assertRaises(NotConnected):
                await daemon.dispatch({"cmd": "key", "combo": "shift",
                                       "expected_attachment": "attachment-one"})
        messages = " ".join(record.getMessage() for record in captured.records)
        self.assertIn("phase=failed_admitted", messages)
        self.assertNotIn("reports_sent", messages)
        self.assertNotIn("private diagnostic", messages)

    async def test_ordinary_input_never_enters_wake_evidence(self):
        daemon = self.daemon()
        daemon._link = AsyncMock()
        daemon.core.peer = daemon.expected_address
        daemon._dispatch = AsyncMock(return_value={"ok": True})
        with patch("airtap.hardware.ios_agent.hid_daemon.log.info") as info:
            for request in ({"cmd": "type", "text": "private diagnostic"},
                            {"cmd": "key", "combo": "enter"}):
                await daemon.dispatch({**request, "expected_attachment": "attachment-one"})
        info.assert_not_called()

    async def test_bad_or_missing_peer_configuration_fails_before_bluetooth(self):
        with self.assertRaises(ValueError):
            Daemon("not-a-mac", guard=Mock(), bluez=Mock())

    async def test_request_attachment_is_required(self):
        daemon = self.daemon()
        daemon._dispatch = AsyncMock()
        for expected in (None, "old-attachment"):
            with self.assertRaises(HardwareUnavailable):
                await daemon.dispatch({"cmd": "key", "combo": "enter", "expected_attachment": expected})
        daemon._dispatch.assert_not_awaited()

    async def test_wrong_bluetooth_peer_rejects_input(self):
        daemon = self.daemon()
        daemon._link = AsyncMock()
        daemon.core.peer = "11:22:33:44:55:66"
        with self.assertRaises(HardwareUnavailable):
            await daemon.dispatch({"cmd": "key", "expected_attachment": "attachment-one"})

    async def test_attachment_change_is_checked_for_each_report(self):
        daemon = self.daemon()
        daemon._link = AsyncMock()
        daemon.core.peer = daemon.expected_address

        async def dispatch(_):
            daemon._before_send()
            daemon.guard.attachment_id.return_value = "attachment-two"
            daemon._before_send()

        daemon._dispatch = dispatch
        with self.assertRaises(HardwareUnavailable):
            await daemon.dispatch({"cmd": "type", "expected_attachment": "attachment-one"})
        self.assertIsNone(daemon._attachment.get())

    async def test_client_carries_pinned_attachment(self):
        reader, writer = Mock(), Mock()
        reader.readline = AsyncMock(return_value=b'{"ok":true}\n')
        writer.drain = AsyncMock()
        token = hid_client.expected_attachment.set("attachment-one")
        try:
            with patch("asyncio.open_unix_connection", new_callable=AsyncMock, return_value=(reader, writer)):
                await hid_client.call("key", combo="enter")
        finally:
            hid_client.expected_attachment.reset(token)
        payload = json.loads(writer.write.call_args.args[0])
        self.assertEqual(payload["expected_attachment"], "attachment-one")

    async def test_client_carries_cloud_expiry_and_cancellation_scope(self):
        reader, writer = Mock(), Mock()
        reader.readline = AsyncMock(return_value=b'{"ok":true}\n')
        writer.drain = AsyncMock()
        value = {"expiresAt": 12345, "cancelFile": "/private/retired/task.stop"}
        token = hid_client.input_scope.set(value)
        try:
            with patch("asyncio.open_unix_connection", new_callable=AsyncMock, return_value=(reader, writer)):
                await hid_client.call("type", text="synthetic")
        finally:
            hid_client.input_scope.reset(token)
        self.assertEqual(json.loads(writer.write.call_args.args[0])["input_scope"], value)

    async def test_scope_cannot_read_arbitrary_files_or_use_an_expired_deadline(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {"AIRTAP_STATE_DIR": folder}):
            root = Path(folder) / "permissions" / "retired"
            root.mkdir(parents=True)
            name = str(root / ("a" * 64 + ".stop"))
            self.assertEqual(validated_input_scope({"expiresAt": time.time() + 60, "cancelFile": name})["cancelFile"], name)
            for value in ({"expiresAt": time.time() + 60, "cancelFile": "/etc/shadow"},
                          {"expiresAt": time.time() - 1, "cancelFile": name},
                          {"expiresAt": time.time() + 500, "cancelFile": name},
                          {"expiresAt": float("inf"), "cancelFile": name}):
                with self.assertRaises(HardwareUnavailable):
                    validated_input_scope(value)

    async def assert_cloud_scope_stops_next_key(self, cancel=False):
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {"AIRTAP_STATE_DIR": folder}):
            root = Path(folder) / "permissions" / "retired"
            root.mkdir(parents=True)
            flag = root / ("a" * 64 + ".stop")
            now = [1000.0]
            daemon = self.daemon()
            daemon.core.key_hold = daemon.core.key_gap = 0
            ia, ib = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
            daemon.core.attach(daemon.expected_address, ia.send)
            original = daemon.core._send

            async def after_first_key(report):
                await original(report)
                if report == keyboard_report(0, [4]):
                    if cancel:
                        flag.touch()
                    else:
                        now[0] = 1061.0

            try:
                with patch.object(daemon.core, "_send", side_effect=after_first_key), patch(
                        "airtap.hardware.ios_agent.hid_daemon.time.time", side_effect=lambda: now[0]):
                    with self.assertRaises(HardwareUnavailable):
                        await daemon.dispatch({"cmd": "type", "text": "ab", "expected_attachment": "attachment-one",
                                               "input_scope": {"expiresAt": 1060, "cancelFile": str(flag)}})
                ib.setblocking(False)
                reports = []
                while True:
                    try:
                        reports.append(ib.recv(64))
                    except BlockingIOError:
                        break
                self.assertIn(keyboard_report(0, [4]), reports)
                self.assertNotIn(keyboard_report(0, [5]), reports)
                self.assertTrue(all(not any(report[1:]) for report in reports[1:]))
                self.assertIsNone(daemon._input_scope.get())
            finally:
                daemon.core.detach("test cleanup")
                ia.close()
                ib.close()

    async def test_cloud_expiry_is_checked_before_each_nonzero_report(self):
        await self.assert_cloud_scope_stops_next_key(cancel=False)

    async def test_cloud_cancellation_is_checked_before_each_nonzero_report(self):
        await self.assert_cloud_scope_stops_next_key(cancel=True)

    async def test_mid_type_guard_failure_releases_without_next_key(self):
        with tempfile.TemporaryDirectory() as folder:
            guard = Mock(side_effect=[None, HardwareUnavailable("disconnected")])
            core = HidCore(estop_flag=str(Path(folder) / "stop"), key_hold=0, key_gap=0, before_send=guard)
            ia, ib = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
            core.attach("AA:BB:CC:DD:EE:FF", ia.send)
            try:
                with self.assertRaises(HardwareUnavailable):
                    await core.type_text("ab")
                ib.setblocking(False)
                reports = []
                while True:
                    try:
                        reports.append(ib.recv(64))
                    except BlockingIOError:
                        break
                self.assertIn(keyboard_report(0, [4]), reports)
                self.assertNotIn(keyboard_report(0, [5]), reports)
                self.assertTrue(all(not any(report[1:]) for report in reports[1:]))
            finally:
                core.detach("test cleanup")
                ia.close()
                ib.close()


class USBHelperTests(IdentityTests):
    def setUp(self):
        super().setUp()
        helper = Path(__file__).parents[1] / "ios_agent/usb/ios-agent-usb-reset"
        self.module = runpy.run_path(str(helper))
        self.config = Mock()
        self.config.stat.return_value = SimpleNamespace(st_uid=0, st_mode=0o640)
        self.config.read_text.return_value = "AIRTAP_PHONE_SERIAL=ABC123\n"

    def test_root_owned_config_and_single_expected_phone_required(self):
        resolve = self.module["configured_phone"]
        with self.assertRaises(RuntimeError):
            resolve(self.config, self.usb)
        self.phone(serial="WRONG")
        with self.assertRaises(RuntimeError):
            resolve(self.config, self.usb)
        expected = self.phone(serial="ABC123")
        self.assertEqual(resolve(self.config, self.usb), expected)
        self.phone("1-2")
        with self.assertRaises(RuntimeError):
            resolve(self.config, self.usb)

    def test_writable_or_nonroot_config_is_rejected(self):
        for uid, mode in ((501, 0o640), (0, 0o660), (0, 0o646)):
            self.config.stat.return_value = SimpleNamespace(st_uid=uid, st_mode=mode)
            with self.assertRaises(RuntimeError):
                self.module["configured_phone"](self.config, self.usb)

    def test_helper_accepts_hyphenated_configured_serial(self):
        expected = self.phone(serial="abc-123")
        self.config.read_text.return_value = "AIRTAP_PHONE_SERIAL=abc-123\n"
        self.assertEqual(self.module["configured_phone"](self.config, self.usb), expected)

    def video_phone(self):
        phone = self.phone()
        (phone / "bConfigurationValue").write_text("6\n")
        interface = phone / f"{phone.name}:6.1"
        interface.mkdir()
        (interface / "bInterfaceClass").write_text("ff\n")
        (interface / "bInterfaceSubClass").write_text("2a\n")
        return phone

    def run_helper(self, sleep, run, *args, ioctl=None, open_fd=None, close_fd=None, monotonic=None, usbmuxd_socket=None):
        main = self.module["main"]
        fake_os = SimpleNamespace(
            geteuid=lambda: 0,
            O_RDWR=os.O_RDWR,
            O_WRONLY=os.O_WRONLY,
            open=open_fd or (lambda path, flags: 99),
            close=close_fd or (lambda fd: None),
        )
        fake_time = SimpleNamespace(sleep=sleep, monotonic=monotonic or (lambda: 0.0))
        if usbmuxd_socket is None:
            usbmuxd_socket = self.root / "usbmuxd.sock"
            usbmuxd_socket.touch()
        fake_subprocess = SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired)
        with patch.dict(main.__globals__, {
            "configured_phone": lambda: self.module["configured_phone"](self.config, self.usb),
            "USBMUXD_SOCKET": usbmuxd_socket,
            "os": fake_os,
            "fcntl": SimpleNamespace(ioctl=ioctl or Mock()),
            "sys": SimpleNamespace(argv=["ios-agent-usb-reset", *args]),
            "subprocess": fake_subprocess,
            "time": fake_time,
        }):
            main()

    def test_reselects_original_video_configuration_and_signals_running_usbmuxd(self):
        value = self.video_phone() / "bConfigurationValue"

        def while_in_base_configuration(_seconds):
            self.assertEqual(value.read_text(), "4\n")

        def rediscover(*_args, **_kwargs):
            self.assertEqual(value.read_text(), "6\n")

        run = Mock(side_effect=rediscover)
        self.run_helper(while_in_base_configuration, run, "--reselect-video")
        self.assertEqual(value.read_text(), "6\n")
        run.assert_called_once_with(
            ["systemctl", "kill", "--kill-whom=main", "--signal=SIGUSR2", "usbmuxd.service"],
            check=True, timeout=5,
        )

    def test_does_not_restore_video_configuration_after_a_new_attachment(self):
        value = self.video_phone() / "bConfigurationValue"

        def replug(_seconds):
            self.assertEqual(value.read_text(), "4\n")
            self.phone(address="3")
            value.write_text("2\n")

        run = Mock()
        with self.assertRaisesRegex(RuntimeError, "attachment changed"):
            self.run_helper(replug, run)
        self.assertEqual(value.read_text(), "2\n")
        run.assert_not_called()

    def test_video_reselect_does_not_restart_usbmuxd_if_video_disappeared(self):
        phone = self.phone()
        value = phone / "bConfigurationValue"
        value.write_text("4\n")
        run = Mock()
        self.run_helper(Mock(), run, "--reselect-video")
        self.assertEqual(value.read_text(), "4\n")
        run.assert_not_called()

    def test_deactivate_video_stops_usbmuxd_disables_qt_drops_to_base_config_and_starts_usbmuxd(self):
        phone = self.video_phone()
        value = phone / "bConfigurationValue"
        events, opened, closed, ioctls = [], [], [], []

        def fake_run(argv, **_kwargs):
            events.append(("cmd", argv))

        def fake_ioctl(fd, req, arg):
            raw = bytes(arg) if isinstance(arg, bytearray) else arg
            ioctls.append((fd, req, raw))
            events.append(("ioctl", req, value.read_text().strip()))

        self.run_helper(
            Mock(), fake_run, "--deactivate-video",
            ioctl=fake_ioctl,
            open_fd=lambda path, flags: (opened.append((path, flags)), 42)[1],
            close_fd=closed.append,
        )
        self.assertEqual(value.read_text(), "4\n")
        self.assertEqual(opened[0], ("/dev/bus/usb/001/002", os.O_RDWR))
        self.assertEqual(ioctls[0][1], self.module["USBDEVFS_CONTROL"])
        self.assertEqual(ioctls[0][2], self.module["QT_DISABLE_CONTROL"])
        self.assertEqual(closed, [42] * len(opened))
        # usbmuxd must be stopped before DisableQTConfig and before writing config 4 so it cannot flip back to config 5.
        self.assertEqual(events[0], ("cmd", ["systemctl", "stop", "usbmuxd.service"]))
        self.assertEqual(events[1], ("ioctl", self.module["USBDEVFS_CONTROL"], "6"))
        self.assertEqual(events[2], ("ioctl", self.module["USBDEVFS_CONTROL"], "4"))
        self.assertEqual(events[-2], ("cmd", ["systemctl", "reset-failed", "usbmuxd.service"]))
        self.assertEqual(events[-1], ("cmd", ["systemctl", "start", "usbmuxd.service"]))

    def test_reset_bus_stops_usbmuxd_sends_qt_disable_then_usbdevfs_reset_and_starts_usbmuxd(self):
        self.video_phone()
        events, opened, closed, ioctls = [], [], [], []

        def fake_run(argv, **_kwargs):
            events.append(("cmd", argv))

        def fake_ioctl(fd, req, arg):
            raw = bytes(arg) if isinstance(arg, bytearray) else arg
            ioctls.append((fd, req, raw))
            events.append(("ioctl", req))

        self.run_helper(
            Mock(), fake_run, "--reset-bus",
            ioctl=fake_ioctl,
            open_fd=lambda path, flags: (opened.append((path, flags)), 50 + len(opened))[1],
            close_fd=closed.append,
        )
        self.assertEqual(opened, [("/dev/bus/usb/001/002", os.O_RDWR), ("/dev/bus/usb/001/002", os.O_WRONLY)])
        self.assertEqual(ioctls[0][1], self.module["USBDEVFS_CONTROL"])
        self.assertEqual(ioctls[1], (52, self.module["USBDEVFS_RESET"], 0))
        self.assertEqual(closed, [51, 52])
        self.assertEqual(events, [
            ("cmd", ["systemctl", "stop", "usbmuxd.service"]),
            ("ioctl", self.module["USBDEVFS_CONTROL"]),
            ("ioctl", self.module["USBDEVFS_RESET"]),
            ("cmd", ["systemctl", "reset-failed", "usbmuxd.service"]),
            ("cmd", ["systemctl", "start", "usbmuxd.service"]),
        ])

    def test_reset_bus_settles_and_waits_when_the_reset_reenumerates_the_phone(self):
        # The reset took the phone from five configurations to four, the kernel re-enumerated it and
        # answered ENODEV, and the helper raised before its settle and wait, starting usbmuxd mid-attach.
        self.video_phone()
        events = []

        def fake_ioctl(_fd, req, _arg):
            events.append(("ioctl", req))
            if req == self.module["USBDEVFS_RESET"]:
                raise OSError(errno.ENODEV, "No such device")

        closed = []
        self.run_helper(
            lambda seconds: events.append(("sleep", seconds)), lambda argv, **_k: events.append(("cmd", argv)), "--reset-bus",
            ioctl=fake_ioctl, close_fd=closed.append,
        )
        reset = events.index(("ioctl", self.module["USBDEVFS_RESET"]))
        self.assertEqual(events[reset + 1], ("sleep", 1.0))
        self.assertEqual(events[-1], ("cmd", ["systemctl", "start", "usbmuxd.service"]))
        self.assertEqual(len(closed), 2)

    def test_reset_bus_still_fails_on_an_error_that_is_not_the_phone_reenumerating(self):
        self.video_phone()
        commands = []

        def fake_ioctl(_fd, req, _arg):
            if req == self.module["USBDEVFS_RESET"]:
                raise OSError(errno.EPERM, "Operation not permitted")

        with self.assertRaises(OSError):
            self.run_helper(Mock(), lambda argv, **_k: commands.append(argv), "--reset-bus", ioctl=fake_ioctl)
        # usbmuxd is started again whatever happened.
        self.assertEqual(commands[-1], ["systemctl", "start", "usbmuxd.service"])

    def test_reset_bus_skips_usbdevfs_reset_if_qt_disable_already_reenumerated(self):
        self.video_phone()
        commands, ioctls = [], []

        def fake_ioctl(fd, req, arg):
            ioctls.append(req)
            if req == self.module["USBDEVFS_CONTROL"]:
                self.phone(address="3")

        self.run_helper(
            Mock(), lambda argv, **_k: commands.append(argv), "--reset-bus",
            ioctl=fake_ioctl,
        )
        self.assertEqual(ioctls, [self.module["USBDEVFS_CONTROL"]])
        self.assertEqual(commands, [
            ["systemctl", "stop", "usbmuxd.service"],
            ["systemctl", "reset-failed", "usbmuxd.service"],
            ["systemctl", "start", "usbmuxd.service"],
        ])

    VBUS_PIN = "42: a2    pd | hi // USB_VBUS_EN/GPIO42 = VBUS_EN1\n"  # `pinctrl get 42` on a test Pi 5

    def power_cycle(self, run, sleep=None):
        def fake_run(argv, **kwargs):
            result = run(argv)
            return SimpleNamespace(stdout=self.VBUS_PIN if argv[:2] == ["pinctrl", "get"] else "") if result is None else result
        self.run_helper(sleep or Mock(), fake_run, "--power-cycle-usb")

    def test_power_cycle_drives_usb_power_off_then_hands_it_back_to_the_usb_controller(self):
        # A phone left answering no capture handshake recovered only when its cable was pulled. In testing,
        # switching its hub port off kept it charging; driving GPIO42 low did not.
        self.phone(name="1-2")
        root_hub = self.usb / "usb1"
        root_hub.mkdir()
        (root_hub / "idVendor").write_text("1d6b\n")
        events = []
        self.power_cycle(lambda argv: events.append(" ".join(argv)), lambda seconds: events.append(seconds))
        self.assertEqual(events, [
            "pinctrl get 42",
            "systemctl stop usbmuxd.service",
            "pinctrl set 42 op dl",
            self.module["POWER_OFF_SECONDS"],
            "pinctrl set 42 a2 pd",
            "systemctl reset-failed usbmuxd.service",
            "systemctl start usbmuxd.service",
        ])

    def test_power_cycle_gives_usb_power_back_and_restarts_usbmuxd_whatever_fails(self):
        self.phone(name="1-2")
        for fails in ("pinctrl set 42 op dl", "sleep", "pinctrl set 42 a2 pd"):
            with self.subTest(fails=fails):
                events = []

                def run(argv):
                    events.append(" ".join(argv))
                    if events[-1] == fails:
                        raise subprocess.CalledProcessError(1, argv)

                def sleep(_seconds):
                    if fails == "sleep":
                        raise OSError(errno.EINTR, "Interrupted")

                with self.assertRaises((subprocess.CalledProcessError, OSError)):
                    self.power_cycle(run, sleep)
                self.assertIn("pinctrl set 42 a2 pd", events, "the power is always handed back")
                self.assertEqual(events[-2:], ["systemctl reset-failed usbmuxd.service", "systemctl start usbmuxd.service"])

    def test_power_cycle_leaves_usb_alone_unless_the_pin_is_usb_power_and_the_phone_is_alone_on_usb(self):
        phone = self.phone(name="1-2")
        for case in ("not a Pi 5", "pin already changed", "another device"):
            with self.subTest(case=case):
                pin = {"not a Pi 5": "42: ip    pd | lo // GPIO42 = input\n",
                       "pin already changed": "42: op dl pd | lo // USB_VBUS_EN/GPIO42 = output\n"}.get(case, self.VBUS_PIN)
                if case == "another device":
                    self.phone(name="1-1", serial="DISK")
                    (self.usb / "1-1" / "idVendor").write_text("0781\n")
                events = []
                with self.assertRaises(RuntimeError):
                    self.power_cycle(lambda argv: (events.append(" ".join(argv)), SimpleNamespace(stdout=pin))[1])
                self.assertEqual(events, ["pinctrl get 42"], "nothing is stopped or switched")
        self.assertTrue(phone.exists())

    def test_restart_usbmuxd_force_kills_wedged_daemon_and_restarts(self):
        self.video_phone()
        commands = []

        def fake_run(argv, **kwargs):
            commands.append(argv)
            if argv == ["systemctl", "stop", "usbmuxd.service"] and len(commands) == 1:
                raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 6))

        self.run_helper(Mock(), fake_run, "--restart-usbmuxd")
        self.assertEqual(commands, [
            ["systemctl", "stop", "usbmuxd.service"],
            ["systemctl", "kill", "--signal=SIGKILL", "usbmuxd.service"],
            ["systemctl", "stop", "usbmuxd.service"],
            ["systemctl", "reset-failed", "usbmuxd.service"],
            ["systemctl", "start", "usbmuxd.service"],
        ])

    def test_failed_stop_leaves_usb_alone_and_attempts_to_restart_usbmuxd(self):
        self.video_phone()
        for mode in ("--deactivate-video", "--reset-bus", "--restart-usbmuxd"):
            for error in (subprocess.CalledProcessError(1, "stop"), subprocess.TimeoutExpired("stop", 5)):
                with self.subTest(mode=mode, error=type(error)):
                    commands = []

                    def fake_run(argv, *, check, timeout):
                        commands.append(argv[1])
                        if commands == ["stop"]:
                            raise subprocess.TimeoutExpired(argv, timeout)
                        if commands == ["stop", "kill", "stop"]:
                            self.assertTrue(check)
                            raise error

                    ioctl = Mock()
                    with self.assertRaises(type(error)):
                        self.run_helper(Mock(), fake_run, mode, ioctl=ioctl)
                    ioctl.assert_not_called()
                    self.assertEqual(commands, ["stop", "kill", "stop", "reset-failed", "start"])

    def test_rejects_unknown_flags(self):
        self.video_phone()
        with self.assertRaisesRegex(RuntimeError, "accepts only"):
            self.run_helper(Mock(), Mock(), "--unknown-flag")



def keyboard_leds(keyboard):
    """The keyboard's output report, found as a phone finds it: by its Report Reference descriptor."""
    reference = next(o for o in keyboard._objects if getattr(o, "uuid", "") == "2908" and o.value == bytes([1, 2]))
    return next(o for o in keyboard._objects if o.path == reference.characteristic)


class Devices(dict):
    """BlueZ's devices by address. One that is removed is signalled, as bluetoothd does (InterfacesRemoved)."""
    removed = None

    def pop(self, *args):
        if self.removed:
            self.removed()
        return super().pop(*args)


class Room:
    """BlueZ as the daemon sees it, and the phones in range. No bus.

    The owner's iPhone behaves as one did on a test charger (iOS 27.2.1): while it is paired
    and connected it takes a keyboard that is on offer: it subscribes to every input report and then writes
    the keyboard LEDs.
    """
    PHONE, OTHER = "AA:BB:CC:DD:EE:FF", "11:22:33:44:55:66"

    def __init__(self):
        self.bus, self.keyboard = Mock(), None
        self.phones = Devices()  # address -> device, as BlueZ.devices() gives them
        self.log = []  # what the daemon asked of BlueZ and what it sent, in order
        self.takes = True  # the phone has the charger's keys, so it takes a keyboard on offer
        self.open, self.offered = False, False
        self.looks, self.on_look = None, None  # an open window runs out after `looks`; `on_look` is what happens at each
        self.last = self.PHONE  # the phone that came into the room last
        self.reconnecting = None  # the daemon's last word on calling the phone back (`list_in_settings`)

    def phone(self, address=PHONE, *, paired=True, connected=True, path=None):
        self.phones[address] = {"path": path or "/org/bluez/hci0/dev_" + address.replace(":", "_"), "paired": paired,
                                "trusted": paired, "connected": connected, "alias": "iPhone"}
        self.last = address
        self.take()

    def take(self):
        mine = self.phones.get(self.PHONE)
        if self.offered and self.takes and mine and mine["paired"] and mine["connected"]:
            # Later, as on the air: never inside the charger's own call.
            asyncio.get_running_loop().call_soon(self.write_leds, self.PHONE)

    def write_leds(self, address=None):
        """A phone takes the keyboard on offer: the owner's unless told, or whoever came into the room last."""
        device = self.phones.get(address or self.last)
        self.log.append("the phone wrote the keyboard LEDs")
        for report in self.keyboard.reports.values():
            if not report.notifying:  # BlueZ passes on a report's first subscriber and no other
                report.StartNotify()
        keyboard_leds(self.keyboard).WriteValue(b"\x00", {"device": Variant("o", device["path"])} if device else {})

    async def list_in_settings(self, reconnecting=None):
        if reconnecting is not None:
            self.reconnecting = reconnecting

    async def devices(self):
        if self.open and self.looks is not None:
            self.looks -= 1
            if self.looks < 0:
                self.open = False  # the window's time runs out
            elif self.on_look:
                self.on_look()
        return {address: dict(device) for address, device in self.phones.items()}

    async def bonded(self):
        return {address: device for address, device in (await self.devices()).items() if device["paired"]}

    async def register_application(self, path):
        self.log.append(("registered", path))
        if path == HID_PATH:
            self.offered = True
            self.take()

    async def unregister_application(self, path):
        self.log.append(("unregistered", path))
        self.offered = False

    async def disconnect(self, path):
        self.log.append(("disconnected", path))
        next(device for device in self.phones.values() if device["path"] == path)["connected"] = False

    async def drop(self, address, path):
        await self.disconnect(path)

    async def forget(self, address):
        self.log.append(("removed", address))
        return bool(self.phones.pop(address, None))

    async def open_pairing(self, seconds, only=None):
        self.log.append(("window opened for", only))
        self.open = True

    async def close_pairing(self):
        if self.open:
            self.log.append("window closed")
        self.open = False

    def pairing_open(self):
        return self.open

    def charger(self):
        """A daemon in this room, with its real keyboard; what it sends goes in the log."""
        guard = Mock()
        guard.attachment_id.return_value = "attachment-one"
        daemon = Daemon(self.PHONE, guard=guard, bluez=self)
        daemon.core.paused = False
        daemon.core.key_hold = daemon.core.key_gap = 0
        self.keyboard = daemon.keyboard
        self.phones.removed = daemon._changed.set
        send = daemon.keyboard.send
        daemon.keyboard.send = lambda report: (self.log.append(bytes(report)), send(report))
        return daemon

    def sent(self):
        return [entry for entry in self.log if isinstance(entry, bytes)]


RELEASED = [keyboard_report(0), mouse_report(), consumer_report(0)]
ENTER = {"cmd": "key", "combo": "enter", "expected_attachment": "attachment-one"}


class PairingWindowTests(unittest.IsolatedAsyncioTestCase):
    """A pairing window: the phone pairs itself over Bluetooth LE, and only the keyboard taken ends it as paired.

    The charger calls nobody. It was once a classic Bluetooth keyboard and called the phone to prove a
    pairing; iOS 27.2.1 refused every pairing the charger started (28 calls of 28).
    """
    PHONE, OTHER = Room.PHONE, Room.OTHER

    def setUp(self):
        self.room = Room()
        self.room.looks = 20
        self.daemon = self.room.charger()

    def at_look(self, **what):
        """`at_look(n3=f)`: the phone does `f` at the window's third look."""
        looks = [0]
        def look():
            looks[0] += 1
            for name, action in what.items():
                if name == f"n{looks[0]}":
                    action()
        self.room.on_look = look

    async def window(self, **patches):
        with patch.multiple("airtap.hardware.ios_agent.hid_daemon", PAIRING_LOOK_SECONDS=0, **patches), \
                self.assertLogs("ios-agent.hid", "INFO") as logs:
            reply = await self.daemon._dispatch({"cmd": "pair", "seconds": 180})
            if self.daemon._window:
                await self.daemon._window
        return reply, "\n".join(logs.output)

    async def status(self):
        return await self.daemon._dispatch({"cmd": "status"})

    async def test_settings_pairing_can_take_two_seconds_without_a_forced_disconnect(self):
        # No companion app will reconnect the iPhone when pairing from Settings.
        clock = Mock()
        clock.monotonic.return_value = 10
        def pairs():
            self.room.takes = False
            self.room.phone()
        def waiting():
            clock.monotonic.return_value = 12
        def takes():
            self.room.takes = True
            self.room.take()
        self.at_look(n2=pairs, n3=waiting, n6=takes)
        with patch("airtap.hardware.ios_agent.hid_daemon.time", clock):
            await self.window()
        self.assertFalse(any(entry[0] == "disconnected" for entry in self.room.log))
        self.assertTrue((await self.status())["connected"])

    async def test_a_phone_that_pairs_and_does_not_take_the_keyboard_has_its_link_dropped_once(self):
        # An iPhone reads the charger's services when it connects, not when told they changed: the
        # keyboard registered as the window opened went unnoticed until a new connection.
        dropped = []
        async def disconnect(path):
            dropped.append(path)
            self.room.phone(connected=False)  # the link goes
        self.room.disconnect = disconnect
        def pairs():
            self.room.takes = False
            self.room.phone()
        def connects_again():
            self.room.takes = True  # a new connection: it reads the services and takes the keyboard
            self.room.phone()
        self.at_look(n2=pairs, n5=connects_again)
        with patch("airtap.charger.mode", return_value="connected"):
            reply, logs = await self.window(RELOOK_SECONDS=0)
        self.assertEqual(dropped, ["/org/bluez/hci0/dev_" + self.PHONE.replace(":", "_")], "once, not at every look")
        self.assertIn("has paired and not taken the keyboard; dropping its link", logs)
        self.assertEqual(self.room.log.count(("registered", HID_PATH)), 1, "the keyboard stays on offer throughout")
        self.assertNotIn(("unregistered", HID_PATH), self.room.log)
        self.assertEqual(self.room.log[-2:], ["the phone wrote the keyboard LEDs", "window closed"])
        state = await self.status()
        self.assertEqual((state["connected"], state["peer"]), (True, self.PHONE))

    async def test_the_window_closes_as_paired_only_once_the_phone_has_taken_the_keyboard(self):
        seen = []
        def pairs():
            self.room.takes = False  # paired, and iOS has not got to the keyboard yet
            self.room.phone()
        def still_open():
            seen.append((self.room.open, self.daemon.core.connected))
        def takes():
            self.room.takes = True
            self.room.take()
        self.at_look(n2=pairs, n5=still_open, n6=takes)
        reply, logs = await self.window()
        self.assertEqual(reply, {"ok": True, "seconds": 180.0})
        self.assertEqual(self.room.log[:2], [("window opened for", self.PHONE), ("registered", HID_PATH)],
                         "the keyboard is on offer before the phone pairs, so that iOS attaches it as soon as it has")
        self.assertEqual(seen, [(True, False)], "a pairing alone ends nothing")
        self.assertEqual(self.room.log[-2:], ["the phone wrote the keyboard LEDs", "window closed"])
        self.assertIn("has paired and taken the keyboard", logs)
        self.assertIn("keyboard registered (pairing window)", logs)
        state = await self.status()
        self.assertEqual((state["connected"], state["peer"], state["pairing_open"]), (True, self.PHONE, False))
        self.assertNotIn(("unregistered", HID_PATH), self.room.log, "it keeps the keyboard until the task is over")
        self.assertEqual(self.room.sent(), [], "the charger sent the phone nothing")

    async def test_in_a_window_a_phone_that_has_only_paired_is_neither_connected_nor_standby(self):
        states = []
        async def ask():
            states.append(await self.status())
        self.room.takes = False
        self.at_look(n2=self.room.phone, n4=lambda: asyncio.get_running_loop().create_task(ask()))
        await self.window()
        self.assertEqual([(s["connected"], s["standby"], s["pairing_open"]) for s in states], [(False, False, True)])
        state = await self.status()
        self.assertEqual((state["connected"], state["standby"]), (False, True), "the window over: the next input offers it")

    async def test_a_window_that_ends_with_nobody_paired_leaves_no_keyboard(self):
        reply, logs = await self.window()
        self.assertEqual(self.room.log, [("window opened for", self.PHONE), ("registered", HID_PATH),
                                         ("unregistered", HID_PATH)])
        self.assertIn("keyboard unregistered (pairing window closed)", logs)
        self.assertFalse((await self.status())["connected"])

    async def test_cancelling_the_window_takes_the_keyboard_back(self):
        self.room.looks = None  # open until cancelled
        with patch("airtap.hardware.ios_agent.hid_daemon.PAIRING_LOOK_SECONDS", 0):
            await self.daemon._dispatch({"cmd": "pair", "seconds": 180})
            await asyncio.sleep(0)
            self.assertEqual(await self.daemon._dispatch({"cmd": "cancel_pair"}), {"ok": True})
        self.assertEqual(self.room.log[-2:], [("unregistered", HID_PATH), "window closed"])
        self.assertFalse(self.daemon.keyboard.registered)

    async def test_a_phone_that_already_has_the_keyboard_needs_no_window(self):
        self.room.phone()
        await self.daemon.dispatch(ENTER)
        reply = await self.daemon._dispatch({"cmd": "pair", "seconds": 180})
        self.assertEqual(reply, {"ok": True, "seconds": 180.0, "paired": True})
        self.assertNotIn(("window opened for", self.PHONE), self.room.log)

    # ---- who may pair

    async def test_the_agent_says_yes_only_while_the_configured_phone_is_on_the_cable(self):
        daemon = self.daemon
        self.assertTrue(daemon._may_pair())
        daemon.guard.physical_attachment_id.side_effect = HardwareUnavailable("no phone")
        with patch("airtap.hardware.ios_agent.hid_daemon.time.monotonic", return_value=daemon._cable_seen + 2.5):
            self.assertTrue(daemon._may_pair(), "off USB for a moment while the charger selects video: still plugged in")
        with patch("airtap.hardware.ios_agent.hid_daemon.time.monotonic", return_value=daemon._cable_seen + 3.5):
            self.assertFalse(daemon._may_pair())
        never = Daemon(self.PHONE, guard=Mock(physical_attachment_id=Mock(side_effect=HardwareUnavailable("no phone"))),
                       bluez=self.room)
        self.assertFalse(never._may_pair())

    async def test_someone_elses_phone_taking_the_keyboard_does_not_end_the_owners_window(self):
        # Another person's iPhone once paired with a charger in the middle of someone else's
        # window. Over LE it can also take the keyboard on offer before the window's watcher removes its pairing.
        def stranger():
            self.room.phone(self.OTHER)
            self.room.write_leds()
        def still_open():
            self.assertTrue(self.room.open)
            self.assertFalse(self.daemon.core.connected)
            self.room.phones.pop(self.OTHER)  # the window's watcher removed it (`BlueZ._trust_new`)
        self.at_look(n2=stranger, n4=still_open, n6=self.room.phone)
        await self.window()
        self.assertTrue(self.daemon.core.connected)
        self.assertEqual(self.daemon.core.peer, self.PHONE)
        self.assertIn(("disconnected", "/org/bluez/hci0/dev_11_22_33_44_55_66"), self.room.log)
        self.assertNotIn(("removed", self.PHONE), self.room.log, "nothing of the owner's was removed")
        self.assertEqual(self.room.sent(), [])

    async def test_someone_elses_phone_taking_the_keyboard_is_not_the_owners_dead_pairing_coming_alive(self):
        # The case above holds while the owner is not paired. Here BlueZ still holds the owner's pairing
        # and the app's own link keeps the phone connected, keys or no keys (Forget This Device):
        # anyone's LED write then used to close the window as the owner's.
        self.room.takes = False
        self.room.phone()
        def stranger():
            self.room.phone(self.OTHER)
            self.room.write_leds()
        self.at_look(n2=stranger)
        await self.window()
        self.assertIn("the phone wrote the keyboard LEDs", self.room.log)
        self.assertIn(("disconnected", "/org/bluez/hci0/dev_11_22_33_44_55_66"), self.room.log)
        self.assertFalse(self.daemon.core.connected)
        self.assertNotIn("window closed", self.room.log, "it ran out; nobody closed it as paired")
        self.assertEqual(self.room.log[-1], ("unregistered", HID_PATH))
        state = await self.status()
        self.assertEqual((state["connected"], state["peer"]), (False, None))

    async def test_the_owner_is_known_by_its_address_whatever_its_device_is_called(self):
        # BlueZ keeps the object path it gave the phone when it first connected, which is named after the
        # private address it paired from; the address it lists the phone under is the one read over USB.
        self.at_look(n2=lambda: self.room.phone(path="/org/bluez/hci0/dev_5A_10_22_33_44_55"))
        await self.window()
        self.assertTrue(self.daemon.core.connected)
        self.assertEqual(self.room.log[-2:], ["the phone wrote the keyboard LEDs", "window closed"])

    async def test_a_write_that_names_nobody_is_nobodys_word(self):
        self.room.takes = False
        self.room.phone()
        self.at_look(n2=lambda: keyboard_leds(self.room.keyboard).WriteValue(b"\x00", {}))
        await self.window()
        self.assertFalse(self.daemon.core.connected)

    # ---- a pairing from before the window

    async def test_an_old_pairing_that_works_takes_the_keyboard_at_once_and_nothing_is_removed(self):
        self.room.phone()
        await self.window()
        self.assertEqual(self.room.log, [("window opened for", self.PHONE), ("registered", HID_PATH),
                                         "the phone wrote the keyboard LEDs", "window closed"])

    async def test_an_old_pairing_the_phone_has_forgotten_is_removed_once_so_that_it_can_pair_again(self):
        # Forget This Device on the iPhone: BlueZ still holds the pairing, the app's own link shows the phone as
        # connected, and BlueZ turns away a new pairing from a phone it holds one for (JustWorksRepairing).
        self.room.takes = False
        self.room.phone()
        def pairs_again():
            self.assertNotIn(self.PHONE, self.room.phones)
            self.room.takes = True
            self.room.phone()
        self.at_look(n8=pairs_again)
        reply, logs = await self.window(PAIRING_CHECK_SECONDS=0)
        self.assertEqual([entry for entry in self.room.log if entry[0] == "removed"], [("removed", self.PHONE)])
        self.assertIn("did not take the keyboard with its old pairing; removed the pairing", logs)
        self.assertTrue(self.daemon.core.connected)

    async def test_a_dead_old_pairing_is_removed_once_and_a_new_one_never(self):
        self.room.takes = False
        self.room.phone()
        self.at_look(n4=self.room.phone)  # it pairs again, and iOS still does not take the keyboard
        await self.window(PAIRING_CHECK_SECONDS=0)
        self.assertEqual([entry for entry in self.room.log if entry[0] == "removed"], [("removed", self.PHONE)],
                         "removing a pairing made in this window would leave the phone holding keys the charger dropped")

    async def test_an_old_pairing_is_kept_while_the_phone_is_not_connected_or_not_on_the_cable(self):
        self.room.takes = False
        self.room.phone(connected=False)  # its Bluetooth may only be off
        await self.window(PAIRING_CHECK_SECONDS=0)
        self.room.looks = 20
        self.room.phone()
        self.daemon.guard.physical_attachment_id.side_effect = HardwareUnavailable("no phone")
        await self.window(PAIRING_CHECK_SECONDS=0)
        self.assertNotIn(("removed", self.PHONE), self.room.log)

    async def test_an_old_pairing_gets_its_time_before_it_is_called_dead(self):
        self.room.takes = False
        self.room.phone()
        await self.window()  # PAIRING_CHECK_SECONDS as shipped: twenty looks at no interval are not six seconds
        self.assertNotIn(("removed", self.PHONE), self.room.log)

    async def test_the_lines_logged_name_the_phone_and_nothing_private(self):
        self.room.takes = False
        self.room.phone()
        def pairs_again():
            self.room.takes = True
            self.room.phone()
        self.at_look(n6=pairs_again)
        reply, logs = await self.window(PAIRING_CHECK_SECONDS=0)
        self.assertNotRegex(logs.replace(self.PHONE, ""), r"[0-9A-Fa-f]{16,}|(?i:link ?key|passcode|pin code)")


class KeyboardOnDemandTests(unittest.IsolatedAsyncioTestCase):
    """The phone has no keyboard from the charger unless input is being sent.

    iOS hides its on-screen keyboard while it has one, and the on-screen one has gone missing until a restart
    of the phone before. The keyboard is registered for input and kept until the runtime says the task is over
    (`release`). No time without input takes it: a task that waited 26 s between taps once lost it in the
    middle and was cut off.
    """
    PHONE, OTHER = Room.PHONE, Room.OTHER

    def setUp(self):
        self.room = Room()
        self.daemon = self.room.charger()

    async def status(self):
        return await self.daemon._dispatch({"cmd": "status"})

    async def test_input_registers_the_keyboard_and_waits_for_the_phone_to_take_it(self):
        self.room.phone()
        state = await self.status()
        self.assertEqual((state["connected"], state["standby"], state["expected_peer"]), (False, True, self.PHONE))
        with self.assertLogs("ios-agent.hid", "INFO") as logs:
            self.assertEqual(await self.daemon.dispatch(ENTER), {"ok": True})
        self.assertEqual(self.room.log[:2], [("registered", HID_PATH), "the phone wrote the keyboard LEDs"])
        self.assertEqual(self.room.log[2:], self.room.sent(), "nothing is sent before the phone has taken the keyboard")
        self.assertIn(keyboard_report(0, [0x28]), self.room.sent())
        self.assertIn("keyboard registered (input)", "\n".join(logs.output))
        self.assertIn("phone took the keyboard", "\n".join(logs.output))
        state = await self.status()
        self.assertEqual((state["connected"], state["peer"], state["standby"]), (True, self.PHONE, False))
        await self.daemon.dispatch(ENTER)
        self.assertEqual(self.room.log.count(("registered", HID_PATH)), 1, "it has it: nothing to register or wait for")

    async def test_the_end_of_the_task_releases_everything_and_then_unregisters_the_keyboard(self):
        self.room.phone()
        await self.daemon.dispatch(ENTER)
        with self.assertLogs("ios-agent.hid", "INFO") as logs:
            self.assertEqual(await self.daemon.dispatch({"cmd": "release"}), {"ok": True})
        self.assertEqual(self.room.log[-4:], RELEASED + [("unregistered", HID_PATH)])
        self.assertIn("keyboard unregistered (the task ended)", "\n".join(logs.output))
        state = await self.status()
        self.assertEqual((state["connected"], state["standby"]), (False, True))
        self.assertEqual(await self.daemon.dispatch({"cmd": "release"}), {"ok": True}, "nothing to take: no error")
        await self.daemon.dispatch(ENTER)  # and the next input offers it again
        self.assertEqual(self.room.log.count(("registered", HID_PATH)), 2)

    async def test_no_time_without_input_takes_the_keyboard(self):
        # A task may wait on purpose for as long as the server lets it: a video playing, a page loading.
        self.room.phone()
        await self.daemon.dispatch(ENTER)
        for _ in range(3):  # the loop's look, each second: there is no clock in it to run out
            await self.daemon._tend_link()
        self.assertTrue(self.daemon.keyboard.registered)
        self.assertNotIn(("unregistered", HID_PATH), self.room.log)

    async def test_the_end_of_a_task_leaves_a_pairing_window_its_keyboard_and_waits_for_a_sequence(self):
        self.room.phone()
        await self.daemon.dispatch(ENTER)
        self.room.open = True
        await self.daemon.dispatch({"cmd": "release"})
        self.assertTrue(self.daemon.keyboard.registered, "the window is waiting on it")
        self.room.open = False
        async with self.daemon.core.lock:  # a sequence is being sent
            going = asyncio.get_running_loop().create_task(self.daemon.dispatch({"cmd": "release"}))
            await asyncio.sleep(0.01)
            self.assertTrue(self.daemon.keyboard.registered, "not in the middle of a sequence")
        await going
        self.assertFalse(self.daemon.keyboard.registered)

    async def test_a_phone_that_is_not_connected_refuses_input_and_is_offered_nothing(self):
        with self.assertRaisesRegex(NotConnected, "not paired"):
            await self.daemon.dispatch(ENTER)
        self.room.phone(connected=False)
        with self.assertRaisesRegex(NotConnected, "paired with the charger but not connected"):
            await self.daemon.dispatch(ENTER)
        self.assertEqual(self.room.log, [])
        state = await self.status()
        self.assertEqual((state["connected"], state["standby"]), (False, False))
        self.assertEqual(state["bonded"], [{"address": self.PHONE, "name": "iPhone", "trusted": True, "connected": False}])
        self.assertFalse(state["keys_refused"])

    async def test_a_phone_that_does_not_take_the_keyboard_refuses_input_and_the_offer_is_withdrawn(self):
        self.room.takes = False
        self.room.phone()
        with patch("airtap.hardware.ios_agent.hid_daemon.KEYBOARD_TAKE_SECONDS", 0.02):
            with self.assertRaisesRegex(NotConnected, "did not take the charger's keyboard"):
                await self.daemon.dispatch(ENTER)
        self.assertEqual(self.room.log, [("registered", HID_PATH), ("unregistered", HID_PATH)])
        self.assertEqual(self.room.sent(), [])

    async def test_the_log_says_why_input_was_not_sent_once_and_when_it_is_sent_again(self):
        # The reason used to go to the caller only, and the runtime passed on "not ready".
        with self.assertLogs("ios-agent.hid", "INFO") as logs:
            for _ in range(3):
                with self.assertRaises(NotConnected) as refused:
                    await self.daemon.dispatch(ENTER)
            self.assertEqual(refused.exception.code, "not_paired")
            self.room.phone(connected=False)
            with self.assertRaises(NotConnected) as refused:
                await self.daemon.dispatch(ENTER)
            self.assertEqual(refused.exception.code, "not_connected")
            self.room.phone()
            self.assertEqual(await self.daemon.dispatch(ENTER), {"ok": True})
            self.assertEqual(await self.daemon.dispatch(ENTER), {"ok": True})
        said = [line.split(":", 2)[2] for line in logs.output if "input" in line.split(":", 2)[2][:12]]
        self.assertEqual(said, ["input not sent: not_paired (key)", "input not sent: not_connected (key)",
                                "input is being sent again; it was not, for: not_connected"])
        self.assertEqual([line.split(":")[0] for line in logs.output if "input not sent" in line], ["WARNING", "WARNING"])

    async def test_a_keyboard_left_untaken_is_named_in_the_log_and_in_the_answer(self):
        self.room.takes = False
        self.room.phone()
        reader, writer = asyncio.StreamReader(), Mock()
        writer.drain = AsyncMock()
        reader.feed_data(json.dumps({**ENTER, "combo": "cmd+h"}).encode() + b"\n")
        reader.feed_eof()
        with patch("airtap.hardware.ios_agent.hid_daemon.KEYBOARD_TAKE_SECONDS", 0.02), \
                self.assertLogs("ios-agent.hid", "WARNING") as logs:
            await self.daemon._client(reader, writer)
        answer = json.loads(writer.write.call_args.args[0])
        self.assertEqual((answer["ok"], answer["code"]), (False, "keyboard_not_taken"))
        self.assertIn("did not take the charger's keyboard", answer["error"])
        self.assertIn("input not sent: keyboard_not_taken (key)", "\n".join(logs.output))
        self.assertNotIn("cmd+h", "\n".join(logs.output), "never the request: a key or type request can hold a secret")

    async def test_a_phone_that_takes_it_late_still_gets_the_key_within_the_limit(self):
        self.room.takes = False
        self.room.phone()
        asyncio.get_running_loop().call_later(0.05, self.room.write_leds)
        started = time.monotonic()
        await self.daemon.dispatch(ENTER)
        self.assertGreaterEqual(time.monotonic() - started, 0.04)
        self.assertIn(keyboard_report(0, [0x28]), self.room.sent())

    async def test_another_paired_phone_is_disconnected_while_the_keyboard_is_registered(self):
        # BlueZ notifies every central that has subscribed; only the phone on the cable may receive input.
        other = "/org/bluez/hci0/dev_11_22_33_44_55_66"
        self.room.phone()
        self.room.phone(self.OTHER)
        await self.daemon._see_phone()
        self.assertEqual(self.room.log, [], "with no keyboard on offer it may stay: there is nothing for it to receive")
        with self.assertLogs("ios-agent.hid", "WARNING") as logs:
            await self.daemon.dispatch(ENTER)
        self.assertEqual(self.room.log[:2], [("disconnected", other), ("registered", HID_PATH)],
                         "gone before the keyboard is on offer")
        self.assertIn("disconnecting 11:22:33:44:55:66", logs.output[0])
        # It connects again by itself. BlueZ says so, and the link loop looks at once.
        loop = asyncio.get_running_loop().create_task(self.daemon._link_loop())
        self.room.phone(self.OTHER)
        self.daemon._changed.set()
        with self.assertLogs("ios-agent.hid", "WARNING"):
            await asyncio.sleep(0.01)
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
        self.assertEqual(self.room.log.count(("disconnected", other)), 2)
        self.assertFalse(self.room.phones[self.OTHER]["connected"])
        self.assertTrue(self.daemon.core.connected, "the phone on the cable keeps the keyboard")

    async def test_a_device_that_is_not_paired_is_left_alone(self):
        # The app on any phone links to the setup service without a pairing; it can read none of the keyboard.
        self.room.phone()
        self.room.phone(self.OTHER, paired=False)
        await self.daemon.dispatch(ENTER)
        self.assertNotIn(("disconnected", "/org/bluez/hci0/dev_11_22_33_44_55_66"), self.room.log)

    async def test_the_phone_leaving_takes_the_keyboard_with_it(self):
        self.room.phone()
        await self.daemon.dispatch(ENTER)
        self.room.phones[self.PHONE]["connected"] = False
        with self.assertLogs("ios-agent.hid", "INFO") as logs:
            await self.daemon._see_phone()
        self.assertFalse(self.daemon.core.connected)
        self.assertEqual(self.room.log[-1], ("unregistered", HID_PATH))
        self.assertIn("keyboard unregistered (the phone disconnected)", "\n".join(logs.output))
        state = await self.status()
        self.assertEqual((state["connected"], state["standby"]), (False, False))
        with self.assertRaises(NotConnected):
            await self.daemon.dispatch(ENTER)
        self.room.phone()  # back: it gets the keyboard again with the next input
        await self.daemon.dispatch(ENTER)
        self.assertTrue(self.daemon.core.connected)

    async def test_a_keyboard_being_unregistered_is_not_taken_for_one_the_phone_has(self):
        # Input arrives while a keyboard is on its way out: it waits and is offered a new one.
        self.room.phone()
        await self.daemon.dispatch(ENTER)
        gate = asyncio.Event()
        unregister = self.room.unregister_application
        async def slow(path):
            await gate.wait()
            await unregister(path)
        self.room.unregister_application = slow
        going = asyncio.get_running_loop().create_task(self.daemon.dispatch({"cmd": "release"}))
        await asyncio.sleep(0)
        key = asyncio.get_running_loop().create_task(self.daemon.dispatch(ENTER))
        await asyncio.sleep(0.01)
        self.assertFalse(key.done())
        gate.set()
        await going
        self.assertEqual(await key, {"ok": True})
        gone = self.room.log.index(("unregistered", HID_PATH))
        self.assertEqual(self.room.log[gone + 1:gone + 3], [("registered", HID_PATH), "the phone wrote the keyboard LEDs"])
        self.assertIn(keyboard_report(0, [0x28]), self.room.log[gone + 3:])

    async def test_the_disconnect_command_takes_the_keyboard_back(self):
        self.room.phone()
        await self.daemon.dispatch(ENTER)
        self.assertEqual(await self.daemon._dispatch({"cmd": "disconnect"}), {"ok": True})
        self.assertEqual(self.room.log[-4:], RELEASED + [("unregistered", HID_PATH)])

    # ---- BlueZ's answer to a disconnect is never waited for by a look

    async def test_a_disconnect_bluez_never_answers_holds_neither_status_nor_the_link_loop(self):
        # BlueZ answers a Disconnect about 2 s later, and never if the device is removed meanwhile.
        self.room.phone()
        await self.daemon.dispatch(ENTER)
        asked, never = [], asyncio.Event()
        async def disconnect(path):
            asked.append(path)
            await never.wait()
        self.room.disconnect = disconnect
        loop = asyncio.get_running_loop().create_task(self.daemon._link_loop())
        self.room.phone(self.OTHER)
        self.daemon._changed.set()
        with self.assertLogs("ios-agent.hid", "WARNING") as logs:
            await asyncio.sleep(0.01)
            state = await asyncio.wait_for(self.status(), 0.5)
            await asyncio.wait_for(self.status(), 0.5)
        self.assertTrue(state["connected"])
        self.assertEqual(asked, ["/org/bluez/hci0/dev_11_22_33_44_55_66"], "asked once while the first is unanswered")
        self.assertEqual(len(logs.output), 1)
        self.room.phones.pop(self.OTHER)  # its pairing is removed while the Disconnect is pending
        looks = []
        listed = self.room.list_in_settings
        async def list_in_settings(wanted):
            looks.append(wanted)
            return await listed(wanted)
        self.room.list_in_settings = list_in_settings
        await asyncio.sleep(1.1)  # the loop's next second
        self.assertTrue(looks, "the loop still runs")
        loop.cancel()
        for leaving in self.daemon._leaving.values():
            leaving.cancel()
        await asyncio.gather(loop, *self.daemon._leaving.values(), return_exceptions=True)

    async def test_a_disconnect_left_unanswered_is_given_up_and_asked_again(self):
        self.room.phone()
        await self.daemon.dispatch(ENTER)
        asked = []
        async def disconnect(path):
            asked.append(path)
            await asyncio.Event().wait()
        self.room.disconnect = disconnect
        self.room.phone(self.OTHER)
        with patch("airtap.hardware.ios_agent.hid_daemon.DISCONNECT_SECONDS", 0.01), \
                self.assertLogs("ios-agent.hid", "DEBUG") as logs:
            await self.daemon._see_phone()
            await asyncio.sleep(0.03)
            await self.daemon._see_phone()
            await asyncio.sleep(0.03)
        self.assertEqual(len(asked), 2)
        self.assertIn("DEBUG:ios-agent.hid:disconnecting 11:22:33:44:55:66: TimeoutError", "\n".join(logs.output))

    async def test_nothing_but_releases_is_sent_while_another_paired_phone_is_still_being_disconnected(self):
        self.room.phone()
        await self.daemon.dispatch(ENTER)
        gone = asyncio.Event()
        disconnect = self.room.disconnect
        async def slow(path):
            await gone.wait()
            await disconnect(path)
        self.room.disconnect = slow
        self.room.phone(self.OTHER)
        with self.assertLogs("ios-agent.hid", "WARNING"):
            await self.daemon._see_phone()
        sent = len(self.room.sent())
        self.daemon._attachment.set("attachment-one")
        with self.assertRaisesRegex(HardwareUnavailable, "Another paired phone"):
            await self.daemon.core.press_combo("enter")  # a sequence already past its checks when the phone connected
        refused = self.room.sent()[sent:]
        self.assertEqual(refused[-3:], RELEASED)
        self.assertFalse(any(any(report[1:]) for report in refused), "no key went out")
        key = asyncio.get_running_loop().create_task(self.daemon.dispatch(ENTER))  # new input waits for it to go
        await asyncio.sleep(0.01)
        self.assertFalse(key.done())
        gone.set()
        self.assertEqual(await key, {"ok": True})
        self.assertIn(keyboard_report(0, [0x28]), self.room.sent()[sent + len(refused):])

    async def test_a_second_paired_phone_that_connects_while_the_keyboard_is_being_registered_is_disconnected(self):
        other = "/org/bluez/hci0/dev_11_22_33_44_55_66"
        self.room.phone()
        gate = asyncio.Event()
        register = self.room.register_application
        async def slow(path):
            await gate.wait()
            await register(path)
        self.room.register_application = slow
        with patch("airtap.hardware.ios_agent.hid_daemon.KEYBOARD_TAKE_SECONDS", 0.05):
            key = asyncio.get_running_loop().create_task(self.daemon.dispatch(ENTER))
            await asyncio.sleep(0.01)
            self.assertTrue(self.daemon.keyboard.registering)
            self.room.phone(self.OTHER)
            with self.assertLogs("ios-agent.hid", "WARNING"):
                await self.daemon._see_phone()  # the link loop's look when BlueZ says a device connected
                await asyncio.sleep(0)
            self.assertEqual(self.room.log, [("disconnected", other)], "gone before BlueZ has answered the registration")
            self.room.takes = False  # and should it have taken the keyboard first, it is not the owner taking it
            gate.set()
            await asyncio.sleep(0.01)
            self.room.write_leds(self.OTHER)
            with self.assertRaisesRegex(NotConnected, "did not take the charger's keyboard"):
                await key
        self.assertEqual(self.room.sent(), [])

    # ---- every input report subscribed, and the owner's own word

    async def test_the_keyboard_is_taken_only_once_every_input_report_has_a_subscriber(self):
        self.room.takes = False
        self.room.phone()
        key = asyncio.get_running_loop().create_task(self.daemon.dispatch(ENTER))
        await asyncio.sleep(0.01)
        reports = list(self.daemon.keyboard.reports.values())
        mine = {"device": Variant("o", self.room.phones[self.PHONE]["path"])}
        for report in reports[:-1]:
            report.StartNotify()
        keyboard_leds(self.daemon.keyboard).WriteValue(b"\x00", mine)
        await asyncio.sleep(0.01)
        self.assertFalse(self.daemon.keyboard.taken.is_set(), "a report sent now could be the one iOS never gets")
        self.assertEqual(self.room.sent(), [])
        reports[-1].StartNotify()
        self.assertEqual(await key, {"ok": True})

    async def test_subscribing_alone_counts_only_with_no_other_paired_device_connected(self):
        # StartNotify names nobody. An iOS that writes no LEDs is believed after the wait, and only alone.
        self.room.takes = False
        self.room.phone()
        self.room.phone(self.OTHER)
        with patch.multiple("airtap.hardware.ios_agent.hid_daemon", KEYBOARD_TAKE_SECONDS=0.05), \
                patch("airtap.hardware.ios_agent.le_hid.SUBSCRIBED_SETTLE_SECONDS", 0.01), \
                self.assertLogs("ios-agent.hid", "INFO") as logs:
            for alone in (False, True):
                key = asyncio.get_running_loop().create_task(self.daemon.dispatch(ENTER))
                await asyncio.sleep(0.005)
                if not alone:
                    self.room.phone(self.OTHER)  # it connects again by itself, and may be the one subscribing
                    await self.daemon._see_phone()
                for report in self.daemon.keyboard.reports.values():
                    report.StartNotify()
                if alone:
                    self.assertEqual(await key, {"ok": True})
                else:
                    with self.assertRaises(NotConnected):
                        await key
        self.assertIn("it subscribed and wrote no keyboard LEDs", "\n".join(logs.output))

    # ---- a send that can fail

    async def test_mouse_subscription_lost_during_a_click_cannot_count_as_a_release(self):
        self.room.phone()
        await self.daemon.dispatch(ENTER)
        mouse = self.daemon.keyboard.reports[mouse_report()[0]]
        sent = []
        def signal(changes):
            sent.append(changes["Value"])
            if changes["Value"][0]:
                asyncio.get_running_loop().call_soon(mouse.StopNotify)
        click = {**ENTER, "cmd": "mouse_click", "hold": 0}
        with patch.object(mouse, "emit_properties_changed", signal):
            with self.assertRaises(NotConnected):
                await self.daemon.dispatch(click)
        self.assertEqual(sent, [mouse_report(1)[1:]])
        self.assertEqual(mouse.value, mouse_report()[1:], "do not keep a down for a future reader")
        self.assertEqual(self.daemon.core.buttons, 0)
        self.room.write_leds()
        await self.daemon.dispatch(click)
        self.assertEqual(self.room.sent()[-2:], [mouse_report(1), mouse_report()])

    async def test_losing_another_subscription_releases_a_still_connected_mouse(self):
        self.room.phone()
        await self.daemon.dispatch({**ENTER, "cmd": "mouse_button", "down": True})
        reports = self.daemon.keyboard.reports
        mouse = reports[mouse_report()[0]]
        with patch.object(mouse, "emit_properties_changed") as signal:
            reports[keyboard_report(0)[0]].StopNotify()
            signal.assert_called_once_with({"Value": mouse_report()[1:]})
        self.assertEqual(self.daemon.core.buttons, 0)

    async def test_reconnect_between_aim_and_press_or_mid_drag_ends_the_gesture(self):
        self.room.phone()
        for held in (False, True):
            with self.subTest(held=held):
                aim = {**ENTER, "cmd": "mouse_abs", "x": 100, "y": 200, "wake": False, "gesture_link": ""}
                reply = await self.daemon.dispatch(aim)
                request = {**ENTER, "gesture_link": reply.get("gesture_link", "")}
                if held:
                    await self.daemon.dispatch({**request, "cmd": "mouse_button", "down": True})
                # Even an immediate resubscription between two checks must invalidate the gesture.
                mouse = self.daemon.keyboard.reports[mouse_report()[0]]
                mouse.StopNotify()
                self.room.write_leds()
                count = len(self.room.sent())
                for cmd in ([{"cmd": "mouse_stream", "dx": 1, "n": 1}, {"cmd": "mouse_button", "down": False}]
                            if held else [{"cmd": "mouse_click", "hold": 0}]):
                    with self.assertRaises(NotConnected):
                        await self.daemon.dispatch({**request, **cmd})
                self.assertEqual(self.room.sent()[count:], [])
                self.assertEqual(self.daemon.core.buttons, 0)

    async def test_adapter_does_not_press_after_reconnect_or_replay_an_uncertain_tap(self):
        from airtap.charger.adapters import Frame
        from airtap.charger.ios_hardware import IOSHardware
        from airtap.charger.runtime import DeviceRuntime

        self.room.phone()
        guard = self.daemon.guard
        frame = Frame(600, 900, text="calculator", attachment_id=guard.attachment_id())
        adapter = IOSHardware(guard, self.PHONE, input_enabled=True, frame_reader=Mock(), state_reader=Mock(),
                              hid_call=hid_client.call, pointer=Mock())
        adapter.absolute = True
        adapter.capture = lambda: frame
        self.addCleanup(adapter.close)
        moves = []
        async def connect(_):
            writer = Mock(drain=AsyncMock())
            async def answer():
                req = json.loads(writer.write.call_args.args[0])
                moves.append(req["cmd"])
                result = await self.daemon.dispatch(req)
                if moves == ["status", "mouse_abs", "mouse_abs"]:
                    self.daemon.keyboard.reports[mouse_report()[0]].StopNotify()
                    self.room.write_leds()
                return json.dumps(result).encode()
            return SimpleNamespace(readline=answer), writer

        with tempfile.TemporaryDirectory() as folder, patch("asyncio.open_unix_connection", connect):
            runtime = DeviceRuntime(adapter, adapter, Path(folder))
            try:
                tap = dict(kind="tap", x=50, y=90, direction=None, amount=None, text=None, key=None, milliseconds=None)
                command = dict(action=tap, commandId="first", sessionId="owner", expectedObservationId=runtime.observe()["id"])
                receipt = await asyncio.to_thread(runtime.execute, command)
                self.assertEqual(receipt["status"], "unknown")
                self.assertEqual(await asyncio.to_thread(runtime.execute, command), receipt)
                self.assertEqual(moves.count("mouse_click"), 1)
                self.assertNotIn(mouse_report(1), self.room.sent())
                fresh = dict(command, commandId="fresh", expectedObservationId=runtime.observe()["id"])
                self.assertEqual((await asyncio.to_thread(runtime.execute, fresh))["status"], "executed")
                self.assertEqual(self.room.sent()[-2:], [mouse_report(1), mouse_report()])
            finally:
                runtime.close()

    async def test_a_phone_that_unsubscribes_no_longer_has_the_keyboard(self):
        self.room.phone()
        await self.daemon.dispatch(ENTER)
        self.room.takes = False  # it does not come back for it
        next(iter(self.daemon.keyboard.reports.values())).StopNotify()
        self.assertTrue(self.daemon._changed.is_set(), "the link loop looks at once")
        sent = len(self.room.sent())
        with patch("airtap.hardware.ios_agent.hid_daemon.KEYBOARD_TAKE_SECONDS", 0.02):
            with self.assertRaisesRegex(NotConnected, "did not take the charger's keyboard"):
                await self.daemon.dispatch({**ENTER, "cmd": "type", "text": "123456"})
        self.assertEqual(self.room.sent()[sent:], [], "typed to nobody and called ok, as it once was")
        self.assertFalse(self.daemon.core.connected)
        self.room.takes = True
        self.assertEqual(await self.daemon.dispatch(ENTER), {"ok": True})  # offered afresh, it takes it again

    async def test_a_phone_whose_pairing_is_removed_no_longer_has_the_keyboard(self):
        # BlueZ removes the device without its Connected ever changing; it says InterfacesRemoved.
        self.room.phone()
        await self.daemon.dispatch(ENTER)
        self.room.phones.pop(self.PHONE)
        sent = len(self.room.sent())
        with self.assertLogs("ios-agent.hid", "INFO") as logs:
            with self.assertRaisesRegex(NotConnected, "not paired"):
                await self.daemon.dispatch({**ENTER, "cmd": "type", "text": "123456"})
        self.assertEqual(self.room.sent()[sent:], RELEASED)
        self.assertIn("keyboard unregistered (the phone disconnected)", "\n".join(logs.output))

    # ---- a phone that does not take the keyboard is not on standby

    async def test_a_phone_that_did_not_take_the_keyboard_reads_as_refusing_it_until_it_takes_one(self):
        # Forget This Device on the iPhone with the app's own link up: paired here, connected, and no keyboard.
        from airtap.charger.phone_status import bluetooth_ready
        self.room.takes = False
        self.room.phone()
        state = await self.status()
        self.assertEqual((state["standby"], state["keys_refused"]), (True, False), "not known until input finds out")
        with patch("airtap.hardware.ios_agent.hid_daemon.KEYBOARD_TAKE_SECONDS", 0.02):
            with self.assertRaises(NotConnected):
                await self.daemon.dispatch(ENTER)
        state = await self.status()
        self.assertEqual((state["connected"], state["standby"], state["keys_refused"]), (False, False, True))
        self.assertIs(type(state["keys_refused"]), bool)
        self.assertFalse(bluetooth_ready(state, self.PHONE), "the app is told to pair again")
        self.room.phones[self.PHONE]["connected"] = False
        state = await self.status()
        self.assertEqual((state["standby"], state["keys_refused"]), (False, False), "not connected is its own answer")
        self.room.phone()
        self.assertTrue((await self.status())["keys_refused"], "back, and nothing says it would take one now")
        self.room.takes = True
        await self.daemon.dispatch(ENTER)
        state = await self.status()
        self.assertEqual((state["connected"], state["keys_refused"]), (True, False))

    async def test_a_new_pairing_is_not_held_to_what_the_old_one_refused(self):
        self.room.takes = False
        self.room.phone()
        with patch("airtap.hardware.ios_agent.hid_daemon.KEYBOARD_TAKE_SECONDS", 0.02):
            with self.assertRaises(NotConnected):
                await self.daemon.dispatch(ENTER)
        self.room.phones.pop(self.PHONE)  # removed in a pairing window, or by forget
        self.assertFalse((await self.status())["keys_refused"])
        self.room.phone()
        state = await self.status()
        self.assertEqual((state["standby"], state["keys_refused"]), (True, False))

    # ---- calling an absent phone back

    async def test_the_phone_is_called_back_while_it_is_on_the_cable_paired_and_not_connected(self):
        # The charger calls nobody: the keyboard advertisement is what iOS connects to.
        async def wanted():
            await self.daemon._see_phone()
            await self.daemon._tend_link()
            return self.room.reconnecting
        self.assertFalse(await wanted(), "not paired: a pairing window lists the charger, nothing else")
        self.room.phone(connected=False)
        self.assertTrue(await wanted())
        self.daemon.guard.physical_attachment_id.side_effect = HardwareUnavailable("no phone")
        self.assertFalse(await wanted(), "off the cable")
        self.daemon.guard.physical_attachment_id.side_effect = None
        self.assertTrue(await wanted())
        self.room.phone()
        self.assertFalse(await wanted(), "connected: there is nobody to call")
        self.room.phones.pop(self.PHONE)
        self.assertFalse(await wanted())

    async def test_a_daemon_that_starts_with_the_phone_away_calls_it_back_without_waiting_for_a_change(self):
        # A charger or bluetoothd that has just started: nothing connects or leaves, so BlueZ signals nothing.
        self.room.phone(connected=False)
        loop = asyncio.get_running_loop().create_task(self.daemon._link_loop())
        await asyncio.sleep(0.01)
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
        self.assertTrue(self.room.reconnecting)


class BluetoothNameTests(unittest.TestCase):
    def test_a_configured_label_is_kept(self):
        from airtap.hardware.ios_agent import paths
        self.assertEqual(paths.bluetooth_name(None), "AirTap")
        self.assertEqual(paths.bluetooth_name(""), "AirTap")
        self.assertEqual(paths.bluetooth_name("Bench unit 3"), "Bench unit 3")

    def test_each_charger_has_its_own_name_in_settings_bluetooth(self):
        from airtap.hardware.ios_agent import paths
        self.assertEqual(paths.bluetooth_name(None, "charger-00a1c9f"), "AirTap 1C9F")
        self.assertEqual(paths.bluetooth_name("AirTap", "charger-00a1c9f"), "AirTap 1C9F")
        self.assertEqual(paths.bluetooth_name("Bench unit 3", "charger-00a1c9f"), "Bench unit 3")
        self.assertEqual(paths.bluetooth_name(None, None), "AirTap")
        self.assertEqual(paths.bluetooth_name(None, "a-_-"), "AirTap", "nothing to tell it apart by")
        self.assertLessEqual(len(paths.bluetooth_name(None, "x" * 100)), 64)

    def test_the_charger_id_comes_from_the_setup_record_or_not_at_all(self):
        from airtap.hardware.ios_agent import paths
        with tempfile.TemporaryDirectory() as directory:
            record = Path(directory) / "setup.json"
            record.write_text(json.dumps({"deviceId": "charger-00a1c9f", "setupKey": "private"}))
            self.assertEqual(paths.device_id(record), "charger-00a1c9f")
            with patch.dict("os.environ", {"AIRTAP_SETUP_FILE": str(record)}):
                self.assertEqual(paths.device_id(), "charger-00a1c9f")
            record.write_text("not json")
            self.assertIsNone(paths.device_id(record))
            self.assertIsNone(paths.device_id(Path(directory) / "missing.json"))


if __name__ == "__main__":
    unittest.main()
