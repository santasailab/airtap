import asyncio
import os
import socket
import shutil
import tempfile
import unittest

from airtap.hardware.ios_agent.hid_core import HidCore, NotConnected, Paused
from airtap.hardware.ios_agent.hid_descriptor import REPORT_DESCRIPTOR, absolute_report, keyboard_report, mouse_report
from airtap.hardware.ios_agent.keymap import MOD_GUI, MOD_SHIFT, char_to_key, parse_combo, unsupported_chars


class KeymapTests(unittest.TestCase):
    def test_chars(self):
        self.assertEqual(char_to_key("a"), (0, 0x04))
        self.assertEqual(char_to_key("A"), (MOD_SHIFT, 0x04))
        self.assertEqual(char_to_key("!"), (MOD_SHIFT, 0x1E))
        self.assertEqual(char_to_key("0"), (0, 0x27))
        self.assertEqual(char_to_key("\n"), (0, 0x28))
        self.assertEqual(char_to_key("?"), (MOD_SHIFT, 0x38))

    def test_unsupported(self):
        self.assertEqual(unsupported_chars("héllo ☃"), ["é", "☃"])

    def test_combos(self):
        self.assertEqual(parse_combo("cmd+h"), (MOD_GUI, [0x0B]))
        self.assertEqual(parse_combo("Cmd+Space"), (MOD_GUI, [0x2C]))
        self.assertEqual(parse_combo("cmd+tab"), (MOD_GUI, [0x2B]))
        self.assertEqual(parse_combo("enter"), (0, [0x28]))
        self.assertEqual(parse_combo("escape"), (0, [0x29]))
        self.assertEqual(parse_combo("up"), (0, [0x52]))
        self.assertEqual(parse_combo("cmd+shift+3"), (MOD_GUI | MOD_SHIFT, [0x20]))
        self.assertEqual(parse_combo("cmd"), (MOD_GUI, []))
        with self.assertRaises(ValueError):
            parse_combo("cmd+bogus")


class ReportTests(unittest.TestCase):
    def test_sizes(self):
        self.assertEqual(len(keyboard_report(8, [4])), 9)  # id + 8
        self.assertEqual(len(mouse_report(1, 5, -5)), 6)  # id + 5
        self.assertEqual(mouse_report(0, -1, 200)[2:5], bytes([0xFF, 127, 0]))

    def test_descriptor_balanced(self):
        # every Collection(A1) has an End(C0): count them by walking items
        i, depth = 0, 0
        d = REPORT_DESCRIPTOR
        while i < len(d):
            b = d[i]
            size = {0: 0, 1: 1, 2: 2, 3: 4}[b & 3]
            if b == 0xA1:
                depth += 1
            elif b == 0xC0:
                depth -= 1
            i += 1 + size
        self.assertEqual(depth, 0)

    def test_absolute_pointer_layout(self):
        # absolute X/Y on ID 2, the relative mouse that clicks and drags on ID 6
        self.assertIn(bytes.fromhex("8502"), REPORT_DESCRIPTOR)
        self.assertIn(bytes.fromhex("8506"), REPORT_DESCRIPTOR)
        self.assertIn(bytes.fromhex("26FF7F751095028102"), REPORT_DESCRIPTOR)  # 0..32767, 16 bits, two axes
        self.assertEqual(mouse_report(1)[0], 6)
        self.assertEqual(absolute_report(1, 16384, 40000), bytes([2, 1, 0x00, 0x40, 0xFF, 0x7F]))  # clamped


class CoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.flag = os.path.join(self.tmp, "estop")
        self.cores = []
        self.peers = []
        self.addCleanup(shutil.rmtree, self.tmp)

    async def asyncTearDown(self):
        for core in self.cores:
            core.detach("test cleanup")
        for peer in self.peers:
            peer.close()
        await asyncio.sleep(0)

    def make(self):
        # The link is a socketpair: each datagram the host end reads is one report as the core sent it.
        core = HidCore(estop_flag=self.flag, key_hold=0, key_gap=0)
        ours, host = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        core.attach("AA:BB:CC:DD:EE:FF", ours.send)
        self.cores.append(core)
        self.peers.extend([ours, host])
        return core, ours, host

    def drain(self, sock):
        sock.setblocking(False)
        out = []
        while True:
            try:
                out.append(sock.recv(64))
            except BlockingIOError:
                return out

    async def test_type_text(self):
        core, _, host = self.make()
        self.assertEqual(await core.type_text("Hi"), 2)
        reps = self.drain(host)
        # H = shift+h press/release, i press/release
        self.assertEqual(reps[0], keyboard_report(MOD_SHIFT, [0x0B]))
        self.assertEqual(reps[1], keyboard_report(0))
        self.assertEqual(reps[2], keyboard_report(0, [0x0C]))
        self.assertEqual(len(reps), 4)

    async def test_combo_ends_released(self):
        core, _, host = self.make()
        await core.press_combo("cmd+h")
        reps = self.drain(host)
        self.assertIn(keyboard_report(MOD_GUI, [0x0B]), reps)
        self.assertEqual(reps[-1], keyboard_report(0))

    async def test_unsupported_types_nothing(self):
        core, _, host = self.make()
        with self.assertRaises(ValueError):
            await core.type_text("ok☃")
        self.assertEqual(self.drain(host), [])

    async def test_estop_releases_and_blocks(self):
        core, _, host = self.make()
        await core.mouse_button(1, True)
        self.drain(host)
        await core.estop()
        reps = self.drain(host)
        self.assertEqual(reps, [keyboard_report(0), mouse_report(),
                                b"\x03\x00\x00"])
        self.assertTrue(os.path.exists(self.flag))
        with self.assertRaises(Paused):
            await core.type_text("x")
        with self.assertRaises(Paused):
            await core.mouse_click()
        self.assertEqual(self.drain(host), [])
        core.resume()
        self.assertFalse(os.path.exists(self.flag))
        await core.type_text("x")
        self.assertTrue(self.drain(host))

    async def test_estop_interrupts_running_text(self):
        core, _, host = self.make()
        core.key_hold = core.key_gap = 0.01
        task = asyncio.create_task(core.type_text("a" * 200))
        await asyncio.sleep(0.1)
        await core.estop()
        with self.assertRaises(Paused):
            await task
        sent = self.drain(host)
        self.assertLess(len(sent), 200 * 2)
        # The stop's consumer release is the final non-zero-safe marker; a key *release* from the
        # interrupted keypress may legitimately follow it, but nothing that presses anything may.
        after = sent[sent.index(b"\x03\x00\x00") + 1:]
        self.assertTrue(all(not any(r[1:]) for r in after), after)

    async def test_agent_estop_auto_resumes_but_human_estop_is_latched(self):
        core, _, host = self.make()
        await core.estop(source="agent")
        self.assertEqual(core.estop_source(), "agent")
        self.assertTrue(core.resume(auto=True))  # automatic resume may clear an agent stop
        self.assertFalse(core.paused)
        await core.estop(source="human")
        self.assertFalse(core.resume(auto=True))  # ...but never a human one
        self.assertTrue(core.paused)
        await core.estop(source="agent")  # an agent stop on top of a human stop does not downgrade it
        self.assertEqual(core.estop_source(), "human")
        self.assertFalse(core.resume(auto=True))
        self.assertTrue(core.resume())  # a human resume always works
        self.assertFalse(core.paused)
        self.assertTrue(HidCore(estop_flag=self.flag).estop_source() is None)

    async def test_estop_persists_across_restart(self):
        core, _, _ = self.make()
        await core.estop()
        self.assertTrue(HidCore(estop_flag=self.flag).paused)

    async def test_not_connected(self):
        core = HidCore(estop_flag=self.flag)
        with self.assertRaises(NotConnected):
            await core.type_text("a")

    async def test_mouse_split(self):
        core, _, host = self.make()
        await core.mouse_move(300, -130)
        reps = self.drain(host)
        self.assertEqual(sum(r[2] if r[2] < 128 else r[2] - 256 for r in reps), 300)
        self.assertEqual(sum(r[3] if r[3] < 128 else r[3] - 256 for r in reps), -130)

    async def test_a_link_that_is_gone_is_reported_and_dropped(self):
        core, ours, _ = self.make()
        ours.close()
        with self.assertRaises(NotConnected):
            await core.type_text("a")
        self.assertFalse(core.connected)

    async def test_repeated_down_does_not_extend_hold_and_release_reports_timeout(self):
        core, _, host = self.make()
        core.max_hold_seconds = 0.08
        await core.mouse_button(1, True)
        await asyncio.sleep(0.04)
        await core.mouse_button(1, True)
        await asyncio.sleep(0.06)
        self.assertEqual(self.drain(host)[-1], mouse_report())
        with self.assertRaisesRegex(ValueError, "hold timed out"):
            await core.mouse_button(1, False)

    async def test_a_timed_out_hold_whose_release_never_came_refuses_one_press_only(self):
        core, _, host = self.make()
        core.max_hold_seconds = 0.02
        await core.mouse_button(1, True)
        await asyncio.sleep(0.05)
        self.drain(host)
        with self.assertRaisesRegex(ValueError, "hold timed out"):
            await core.mouse_click(hold=0)
        self.assertEqual(self.drain(host), [])
        await core.mouse_click(hold=0)
        self.assertEqual(self.drain(host), [mouse_report(1), mouse_report()])

    async def test_click_cannot_succeed_if_the_release_never_reaches_the_phone(self):
        core, _, _ = self.make()

        def fail_release(report):
            if report == mouse_report():
                raise OSError("link dropped")

        core.attach("test", fail_release)
        with self.assertRaises(NotConnected):
            await core.mouse_click(hold=0)
        self.assertEqual(core.buttons, 0)

    async def test_click_cannot_release_on_a_replacement_link_even_with_the_same_peer_and_sender(self):
        core, _, host = self.make()
        click = asyncio.create_task(core.mouse_click(hold=0))
        await asyncio.sleep(0)  # after down, before up
        self.assertEqual(self.drain(host), [mouse_report(1)])
        core.attach(core.peer, core._link)
        with self.assertRaises(NotConnected):
            await click
        self.assertEqual(self.drain(host), [])
        self.assertEqual(core.buttons, 0)
        await core.mouse_click(hold=0)
        self.assertEqual(self.drain(host), [mouse_report(1), mouse_report()])

    async def test_queued_click_and_running_movement_stop_at_reconnect(self):
        core, _, host = self.make()
        stream = asyncio.create_task(core.mouse_stream(1, 0, 3, interval=0))
        click = asyncio.create_task(core.mouse_click(hold=0))
        await asyncio.sleep(0)
        self.assertEqual(self.drain(host), [mouse_report(0, 1, 0)])
        core.attach(core.peer, core._link)
        for task in (stream, click):
            with self.assertRaises(NotConnected):
                await task
        self.assertEqual(self.drain(host), [])

    async def test_a_stop_and_immediate_handback_cannot_revive_a_queued_click(self):
        core, _, host = self.make()
        async with core.lock:
            click = asyncio.create_task(core.mouse_click(hold=0))
            await asyncio.sleep(0)
            await core.estop()
            core.resume()
        with self.assertRaises(NotConnected):
            await click
        self.assertFalse(any(any(report[1:]) for report in self.drain(host)))
        await core.mouse_click(hold=0)
        self.assertEqual(self.drain(host), [mouse_report(1), mouse_report()])

    async def test_cancelling_a_click_releases_once_on_the_same_link(self):
        core, _, host = self.make()
        click = asyncio.create_task(core.mouse_click(hold=1))
        await asyncio.sleep(0)
        click.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await click
        self.assertEqual(self.drain(host), [mouse_report(1), mouse_report()])
        self.assertEqual(core.buttons, 0)

    async def test_mouse_absolute_wake_flag_controls_zero_relative_report(self):
        core, _, host = self.make()
        await core.mouse_absolute(1234, 5678, settle=0)
        self.assertEqual(self.drain(host), [mouse_report(0), absolute_report(0, 1234, 5678)])
        await core.mouse_absolute(1234, 5678, settle=0, wake=False)
        self.assertEqual(self.drain(host), [absolute_report(0, 1234, 5678)])


if __name__ == "__main__":
    unittest.main()
