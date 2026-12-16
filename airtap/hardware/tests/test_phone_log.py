"""What the capture keeps of the phone's own log while a handshake goes unanswered; no phone."""

import asyncio
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from airtap.hardware.ios_agent import mirror_daemon


class PhoneLogTests(unittest.TestCase):
    def test_keeps_lines_about_usb_and_video_capture_and_nothing_else(self):
        keep = mirror_daemon.phone_log_line
        self.assertIn("Valeria", keep(b"Dec  3 12:16:49 mediaserverd(CoreMedia)[101] <Notice>: Valeria session refused: busy\n"))
        self.assertIsNotNone(keep(b"Dec  3 12:16:49 usbd[77] <Notice>: USB configuration 5 selected\n"))
        self.assertIsNotNone(keep(b"Dec  3 12:16:49 kernel(AppleUSBDeviceMux)[0] <Notice>: interface closed\n"))
        # Ordinary life on the phone is not kept: a message arriving, an app opening, a touch.
        self.assertIsNone(keep(b"Dec  3 12:16:49 SpringBoard[60] <Notice>: Presenting notification from Messages\n"))
        self.assertIsNone(keep(b"Dec  3 12:16:49 backboardd(MultitouchHID)[66] <Notice>: Dispatching event with Touching=1\n"))
        self.assertIsNone(keep(b"Dec  3 12:16:49 Bumble[900] <Notice>: loaded 8 profiles\n"))
        # What filled the first two catches: audio-accessory and power bookkeeping.
        self.assertIsNone(keep(b"Dec  3 14:00:21 audioaccessoryd(CoreUtils)[89] <Notice>: NearbyInfo set audio routing score: 2\n"))
        self.assertIsNone(keep(b"Dec  3 14:00:20 powerexperienced[128] <Notice>: evaluatePowerMode: display 1, usb 1\n"))
        self.assertIsNone(keep(b"Dec  3 13:59:45 locationd(IAP)[84] <Notice>: Skip IAPLocationActivate, no clientID for iapd\n"))
        self.assertEqual(mirror_daemon.phone_log_process(b"Dec  3 14:00:21 audioaccessoryd(CoreUtils)[89] <Notice>: x\n"), "audioaccessoryd")
        self.assertEqual(mirror_daemon.phone_log_process(b"Dec  3 14:00:21 mediaserverd[101] <Notice>: x\n"), "mediaserverd")
        self.assertIsNone(mirror_daemon.phone_log_process(b"[connected:<id>]\n"))
        # A long line is cut.
        self.assertEqual(len(keep(b"usbd " + b"x" * 5000)), mirror_daemon.PHONE_LOG_WIDTH)

    def tool(self, body):
        folder = tempfile.mkdtemp()
        path = Path(folder) / "idevicesyslog"
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return str(path)

    def watch(self, tool, unanswered, lines=0):
        async def go():
            with patch.dict(os.environ, {"IDEVICESYSLOG_BIN": tool}):
                probe = await mirror_daemon._start_phone_log()
            # Wait for the reader to have seen what the tool printed, not for a fixed time: a busy machine is slow.
            for _ in range(500):
                if not probe or probe[3][0] >= lines:
                    break
                await asyncio.sleep(0.01)
            with self.assertLogs(mirror_daemon.log, "INFO") as logged:
                mirror_daemon.log.info("start")
                await mirror_daemon._finish_phone_log(probe, unanswered=unanswered)
            return probe, logged.output[1:]
        return asyncio.run(go())

    def test_writes_what_it_kept_only_when_the_phone_did_not_answer(self):
        many = "".join(f"echo 'Dec  3 14:00:21 usbd[77] <Notice>: line {n}'\n" for n in range(200))
        tool = self.tool("echo 'Dec  3 14:00:20 SpringBoard[60] <Notice>: a notification'\n"
                         "echo 'Dec  3 14:00:20 audioaccessoryd(CoreUtils)[89] <Notice>: usb score'\n"
                         "echo 'Dec  3 14:00:20 mediaserverd[101] <Notice>: screen capture session busy'\n" + many + "exec sleep 30\n")
        probe, lines = self.watch(tool, unanswered=True, lines=203)
        self.assertEqual(lines[0], "INFO:ios-agent.mirror:the phone's own log during the unanswered handshake: kept 80 of 203 lines")
        # What the phone was busy with is named by process and count, never quoted.
        self.assertEqual(lines[1], "INFO:ios-agent.mirror:phone processes by lines written: usbd 200, SpringBoard 1, audioaccessoryd 1, mediaserverd 1")
        self.assertEqual(lines[2], "INFO:ios-agent.mirror:phone: Dec  3 14:00:20 mediaserverd[101] <Notice>: screen capture session busy")
        # The start of the retry and its newest lines are both kept: the handshake is at the end.
        kept = 2 + mirror_daemon.PHONE_LOG_FIRST + mirror_daemon.PHONE_LOG_LAST
        self.assertTrue(lines[kept - 1].endswith("line 199"))
        # A flood is a few sentences repeated: each is written once with how often it came, numbers taken out.
        # SpringBoard writes what the person sees, so its sentence is not among them.
        self.assertEqual(lines[kept:], [
            "INFO:ios-agent.mirror:phone said 200 times, usbd: <Notice>: line N",
            "INFO:ios-agent.mirror:phone said 1 times, mediaserverd: <Notice>: screen capture session busy"])
        self.assertIsNotNone(probe[0].returncode)  # the reader is not left running
        # A phone that answered leaves nothing in the capture log.
        probe, lines = self.watch(tool, unanswered=False, lines=203)
        self.assertEqual(lines, [])
        self.assertIsNotNone(probe[0].returncode)

    def test_counts_the_sentences_of_a_flood_that_holds_no_word_it_looks_for(self):
        # In one unanswered handshake accessoryd wrote 4,296 lines, and one line in 19,350 was kept.
        shape = mirror_daemon.phone_log_shape
        self.assertEqual(shape(b"Dec  4 11:35:58 accessoryd(CoreAccessories)[77] <Error>: port 0x1f2 state 3 -> 4 for <ab12cd34-0000-4000-8000-00000000abcd>\n"),
                         "<Error>: port N state N -> N for <N>")
        self.assertIsNone(shape(b"[connected:<id>]\n"))
        flood = "".join(f"echo 'Dec  4 11:35:58 accessoryd[77] <Error>: endpoint {n} refused'\n" for n in range(120))
        flood += "".join(f"echo 'Dec  4 11:35:58 kernel[0] <Notice>: AppleThing::retry {n}'\n" for n in range(30))
        _, lines = self.watch(self.tool(flood + "exec sleep 30\n"), unanswered=True, lines=150)
        self.assertEqual(lines[0], "INFO:ios-agent.mirror:the phone's own log during the unanswered handshake: kept 0 of 150 lines")
        self.assertEqual(lines[2:], ["INFO:ios-agent.mirror:phone said 120 times, accessoryd: <Error>: endpoint N refused",
                                     "INFO:ios-agent.mirror:phone said 30 times, kernel: <Notice>: AppleThing::retry N"])
        # Bounded: once the table is full a new sentence is only tallied.
        with patch.object(mirror_daemon, "PHONE_LOG_SHAPES_HELD", 2):
            varied = "".join(f"echo 'Dec  4 11:35:58 usbd[9] <Notice>: {word}'\n" for word in ("one", "two", "three", "four"))
            _, lines = self.watch(self.tool(varied + "exec sleep 30\n"), unanswered=True, lines=4)
        self.assertIn("INFO:ios-agent.mirror:phone said 2 times, usbd: (other sentences)", lines)

    def test_a_missing_tool_is_no_obstacle(self):
        probe, lines = self.watch("/nonexistent/idevicesyslog", unanswered=True)
        self.assertIsNone(probe)
        self.assertEqual(lines, [])


if __name__ == "__main__":
    unittest.main()
