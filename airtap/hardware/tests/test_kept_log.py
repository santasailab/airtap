"""Lines that explain a dropped link or a trust prompt must survive a power cut, in bounded space."""

import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from airtap.hardware.ios_agent import paths


class KeptLogTests(unittest.TestCase):
    def test_a_root_service_never_writes_through_a_link_in_a_folder_another_account_owns(self):
        # The log folder belongs to the runtime account, and the keyboard service writes there as root. A link left
        # in it must not make root create, empty or hand over a file somewhere else.
        logger = logging.getLogger("kept-log-link-test")
        logger.propagate = False
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as elsewhere, \
                patch.object(paths, "LOG_DIR", directory):
            target = Path(elsewhere, "preload")
            for name in ("hid.log", "crash.log"):
                os.symlink(target, Path(directory, name))
            self.assertIsNone(paths.keep_log(logger, "hid.log"))
            self.assertIsNone(paths.crash_log())
            with self.assertRaises(OSError):
                paths.open_private(os.path.join(directory, "hid.log"))
            self.assertFalse(target.exists())
            target.write_text("kept")
            old = time.time() - paths.KEEP_SECONDS - 60
            os.utime(target, (old, old))
            paths.prune_kept()
            self.assertEqual(target.read_text(), "kept")
            os.mkfifo(Path(directory, "pipe.log"))
            with self.assertRaises(OSError):
                paths.open_private(os.path.join(directory, "pipe.log"))
            with paths.open_private(os.path.join(directory, "plain.log")) as file:
                file.write("line\n")
            self.assertEqual(Path(directory, "plain.log").read_text(), "line\n")

    def test_lines_are_also_written_to_a_file_that_stays_small(self):
        logger = logging.getLogger("kept-log-test")
        logger.propagate = False
        with tempfile.TemporaryDirectory() as directory, patch.object(paths, "LOG_DIR", directory):
            handler = paths.keep_log(logger, "charger.log")
            try:
                logger.warning("Cloud link ended (%s)", "TimeoutError")
                self.assertIn("WARNING kept-log-test: Cloud link ended (TimeoutError)", Path(directory, "charger.log").read_text())
                for _ in range(4000):
                    logger.warning("x" * 500)
                self.assertEqual(sorted(os.listdir(directory)), ["charger.log", "charger.log.1"])
                self.assertLess(sum(entry.stat().st_size for entry in os.scandir(directory)), 1_100_000)
            finally:
                logger.removeHandler(handler)
                handler.close()

    def test_a_file_starts_afresh_once_its_first_line_is_a_day_old(self):
        logger = logging.getLogger("kept-log-age-test")
        logger.propagate = False
        with tempfile.TemporaryDirectory() as directory, patch.object(paths, "LOG_DIR", directory):
            path = Path(directory, "phone-connection.log")
            path.write_text("2026-11-20 10:11:12,345 INFO mirror: phone: not on USB\n")
            handler = paths.keep_log(logger, "phone-connection.log")
            try:
                began = time.mktime(time.strptime("2026-11-20 10:11:12", "%Y-%m-%d %H:%M:%S"))
                record = logging.LogRecord("x", logging.INFO, __file__, 1, "later", None, None)
                record.created = began + paths.ROLL_SECONDS - 1
                self.assertFalse(handler.shouldRollover(record))
                record.created = began + paths.ROLL_SECONDS
                self.assertTrue(handler.shouldRollover(record))
                with patch("time.time", return_value=record.created):
                    handler.doRollover()
                record.created += 60
                self.assertFalse(handler.shouldRollover(record))
            finally:
                logger.removeHandler(handler)
                handler.close()

    def test_pruning_drops_what_is_more_than_three_days_old_without_breaking_a_writer(self):
        logger = logging.getLogger("kept-log-prune-test")
        logger.propagate = False
        with tempfile.TemporaryDirectory() as directory, patch.object(paths, "LOG_DIR", directory):
            handler = paths.keep_log(logger, "hid.log")
            try:
                logger.warning("old line")
                older, crash = Path(directory, "hid.log.1"), Path(directory, "crash.log")
                older.write_text("older line\n")
                crash.write_text("Fatal Python error: Segmentation fault\n")
                fresh = Path(directory, "charger.log.1")
                fresh.write_text("recent\n")
                recent = time.time() - (paths.KEEP_SECONDS - paths.ROLL_SECONDS) + 60
                os.utime(fresh, (recent, recent))
                stale = time.time() - (paths.KEEP_SECONDS - paths.ROLL_SECONDS) - 1
                for path in (older, Path(directory, "hid.log")):
                    os.utime(path, (stale, stale))
                os.utime(crash, (time.time() - paths.KEEP_SECONDS - 1,) * 2)
                paths.prune_kept()
                self.assertEqual(sorted(os.listdir(directory)), ["charger.log.1", "crash.log", "hid.log"])
                self.assertEqual((Path(directory, "hid.log").read_text(), crash.read_text()), ("", ""))
                logger.warning("new line")  # the service's open file still writes, at the start of the emptied one
                self.assertTrue(Path(directory, "hid.log").read_text().endswith("WARNING kept-log-prune-test: new line\n"))
                self.assertEqual(len(Path(directory, "hid.log").read_text().splitlines()), 1)
            finally:
                logger.removeHandler(handler)
                handler.close()
        with patch.object(paths, "LOG_DIR", "/nonexistent/airtap"):
            paths.prune_kept()  # nothing to prune is not an error

    def test_a_warning_is_forced_to_disk_at_once_and_an_ordinary_line_is_not(self):
        logger = logging.getLogger("kept-log-sync-test")
        logger.propagate = False
        logger.setLevel(logging.INFO)
        with tempfile.TemporaryDirectory() as directory, patch.object(paths, "LOG_DIR", directory):
            handler = paths.keep_log(logger, "charger.log")
            try:
                with patch("os.fsync") as fsync:
                    logger.info("Phone use: active")
                    self.assertEqual(fsync.call_count, 0)
                    logger.warning("Cloud link ended (TimeoutError)")
                    self.assertEqual(fsync.call_count, 1)
            finally:
                logger.removeHandler(handler)
                handler.close()

    def test_a_crash_trace_older_than_three_days_is_not_kept(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(paths, "LOG_DIR", directory):
            crash = Path(directory, "crash.log")
            crash.write_text("old trace\n")
            os.utime(crash, (time.time() - paths.KEEP_SECONDS - 1,) * 2)
            with paths.crash_log() as file:
                file.write("new trace\n")
            self.assertEqual(crash.read_text(), "new trace\n")

    def test_a_root_service_lets_the_link_read_its_file(self):
        logger = logging.getLogger("kept-log-root-test")
        logger.propagate = False
        with tempfile.TemporaryDirectory() as directory, patch.object(paths, "LOG_DIR", directory), \
                patch("os.geteuid", return_value=0), patch("os.fchown") as chown, patch("os.chown") as by_name:
            handler = paths.keep_log(logger, "hid.log")
            try:
                # The open file is handed over, never its name, which could have become a link.
                group = os.stat(directory).st_gid
                chown.assert_called_with(handler.stream.fileno(), -1, group)
                chown.reset_mock()
                handler.doRollover()
                chown.assert_called_with(handler.stream.fileno(), -1, group)
                by_name.assert_not_called()
            finally:
                logger.removeHandler(handler)
                handler.close()

    def test_a_folder_that_cannot_be_written_never_stops_a_service(self):
        with tempfile.NamedTemporaryFile() as blocker, patch.object(paths, "LOG_DIR", os.path.join(blocker.name, "logs")):
            self.assertIsNone(paths.keep_log(logging.getLogger("kept-log-test"), "charger.log"))
            self.assertIsNone(paths.crash_log())

    def test_runtime_entrypoint_keeps_unlock_phases_without_other_info_or_secrets(self):
        script = ("import logging\n"
                  "from airtap.charger import __main__ as entry\n"
                  "from airtap.charger import ios_hardware\n"
                  "entry._keep_evidence()\n"
                  "logging.getLogger('unrelated').info('private fixture: do not retain')\n"
                  "ios_hardware.LOG.debug('private unlock detail: do not retain')\n"
                  "ios_hardware.LOG.info('Phone unlock phase=%s elapsed_ms=%d', 'reference', 12)\n"
                  "assert logging.getLogger().level == logging.WARNING\n")
        with tempfile.TemporaryDirectory() as directory:
            env = {**os.environ, "IOS_AGENT_LOG_DIR": directory}
            done = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, timeout=60,
                                  cwd=Path(__file__).resolve().parents[3])
            self.assertEqual(done.returncode, 0, done.stderr.decode())
            kept = Path(directory, "charger.log").read_text()
            phase = "Phone unlock phase=reference elapsed_ms=12"
            self.assertIn(phase, kept)
            self.assertIn(phase.encode(), done.stderr)
            self.assertNotIn("private fixture", kept)
            self.assertNotIn("private unlock detail", kept)
            self.assertNotIn(b"private fixture", done.stderr)
            self.assertNotIn(b"private unlock detail", done.stderr)
            self.assertEqual(len(kept.splitlines()), 1)

    def test_the_device_runtime_leaves_a_trace_on_disk_when_it_crashes(self):
        crash = ("import faulthandler, logging\n"
                 "from airtap.charger import __main__ as entry\n"
                 "entry._keep_evidence()\n"
                 "logging.getLogger('airtap.charger.private_mcp').warning('MCP server stopped (TimeoutError)')\n"
                 "faulthandler._sigsegv()\n")
        with tempfile.TemporaryDirectory() as directory:
            env = {**os.environ, "IOS_AGENT_LOG_DIR": directory}
            done = subprocess.run([sys.executable, "-c", crash], env=env, capture_output=True, timeout=60,
                                  cwd=Path(__file__).resolve().parents[3])
            self.assertNotEqual(done.returncode, 0)
            self.assertIn("Segmentation fault", Path(directory, "crash.log").read_text())
            self.assertIn("MCP server stopped (TimeoutError)", Path(directory, "charger.log").read_text())
            self.assertIn(b"MCP server stopped (TimeoutError)", done.stderr)  # the journal still shows it


if __name__ == "__main__":
    unittest.main()


class SaidOnChangeTests(unittest.TestCase):
    """A cause that repeats every second is one line, not one per time it is met: a kept file holds 512 KB and a
    warning forces the SD card to write."""

    def setUp(self):
        self.now = 0.0
        self.said = paths.SaidOnChange(logging.getLogger("said-on-change-test"), again=600, quiet=10, clock=lambda: self.now)

    def lines(self, act):
        with self.assertLogs("said-on-change-test", "INFO") as logs:
            logging.getLogger("said-on-change-test").info("start")
            act()
        return [line.split(":", 2)[2] for line in logs.output[1:]]

    def test_a_cause_is_written_once_and_again_later_with_how_often_it_was_met(self):
        def act():
            for _ in range(300):
                self.said.say("not_connected", logging.WARNING, "input not sent: %s", "not_connected")
                self.now += 1
            self.now += 300
            self.said.say("not_connected", logging.WARNING, "input not sent: %s", "not_connected")
        self.assertEqual(self.lines(act), ["input not sent: not_connected",
                                           "input not sent: not_connected (299 more since it was last written)"])

    def test_a_new_cause_is_written_at_once(self):
        def act():
            self.assertTrue(self.said.say("not_connected", logging.WARNING, "not sent: %s", "not_connected"))
            self.now += 1
            self.assertTrue(self.said.say("keyboard_not_taken", logging.WARNING, "not sent: %s", "keyboard_not_taken"))
        self.assertEqual(self.lines(act), ["not sent: not_connected", "not sent: keyboard_not_taken"])

    def test_two_causes_that_take_turns_are_each_written_once_in_the_quiet_time(self):
        def act():
            for _ in range(20):  # twenty seconds, a cause a second
                for cause in ("not_connected", "keyboard_not_taken"):
                    self.said.say(cause, logging.WARNING, "not sent: %s", cause)
                    self.now += 0.5
        self.assertEqual(len(self.lines(act)), 4)

    def test_the_end_of_a_cause_is_said_once_and_names_it(self):
        def act():
            self.assertFalse(self.said.over(logging.INFO, "sent again; it was not, for: %s"), "nothing was wrong")
            self.said.say("paused", logging.WARNING, "not sent: %s", "paused")
            self.assertTrue(self.said.over(logging.INFO, "sent again; it was not, for: %s"))
            self.assertFalse(self.said.over(logging.INFO, "sent again; it was not, for: %s"))
        self.assertEqual(self.lines(act), ["not sent: paused", "sent again; it was not, for: paused"])

    def test_a_cause_that_comes_and_goes_every_second_does_not_fill_the_log(self):
        def act():
            for _ in range(60):
                self.said.say("link_dropped", logging.WARNING, "not sent: %s", "link_dropped")
                self.now += 0.5
                self.said.over(logging.INFO, "sent again; it was not, for: %s")
                self.now += 0.5
        self.assertEqual(len(self.lines(act)), 12, "one pair in ten seconds")

