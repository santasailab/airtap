"""What the capture writes down about the charger and the phone beside an answered or unanswered handshake."""

import asyncio
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from airtap.hardware.ios_agent import mirror_daemon
from airtap.charger.diagnostics import redact


class HardwareFactsTests(unittest.TestCase):
    def files(self, **contents):
        folder = Path(tempfile.mkdtemp())
        for name, text in contents.items():
            (folder / name).write_text(text)
        return {f"{name}_path": str(folder / name) for name in ("model", "meminfo", "load", "pressure")}

    def test_names_the_board_its_memory_and_how_hard_it_is_working(self):
        paths = self.files(
            model="Raspberry Pi 5 Model B Rev 1.0\x00",
            meminfo="MemTotal:        2037760 kB\nMemFree:          90000 kB\nMemAvailable:     831488 kB\n"
                    "SwapTotal:        204796 kB\nSwapFree:         102400 kB\n",
            load="0.42 0.31 0.20 1/345 9999\n",
            pressure="some avg10=3.25 avg60=1.00 avg300=0.20 total=12345\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")
        line = mirror_daemon.charger_facts(**paths)
        self.assertEqual(line, "Raspberry Pi 5 Model B Rev 1.0, memory 812 of 1990 MB available, swap 99 of 199 MB used, "
                               "load 0.42, memory pressure 3.25")
        # The diagnostics' masks leave every part of it readable, so it reaches a snapshot as written.
        logged = f"2026-12-04 00:00:00,000 INFO ios-agent.mirror: capture unanswered on: {line}; phone iPhone18,2"
        self.assertEqual(redact(logged), logged)

    def test_says_unknown_for_what_it_cannot_read(self):
        paths = self.files(model="Raspberry Pi 5 Model B Rev 1.1")
        self.assertEqual(mirror_daemon.charger_facts(**paths),
                         "Raspberry Pi 5 Model B Rev 1.1, memory unknown, load unknown, memory pressure unknown")

    def tool(self, body):
        path = Path(tempfile.mkdtemp()) / "ideviceinfo"
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return str(path)

    def model(self, tool):
        with patch.dict(os.environ, {"IDEVICEINFO_BIN": tool}):
            return asyncio.run(mirror_daemon.phone_model())

    def test_gives_the_phones_model_and_nothing_else_the_tool_might_print(self):
        self.assertEqual(self.model(self.tool("echo iPhone18,2\n")), "iPhone18,2")
        # Anything that is not a model identifier is not passed on: a name, an error, a serial.
        self.assertEqual(self.model(self.tool("echo \"Sam's iPhone\"\n")), "unknown")
        self.assertEqual(self.model(self.tool("echo 00008140-001A2B3C4D5E6F70\n")), "unknown")
        self.assertEqual(self.model(self.tool("exit 1\n")), "unknown")
        self.assertEqual(self.model("/nonexistent/ideviceinfo"), "unknown")


if __name__ == "__main__":
    unittest.main()
