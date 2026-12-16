"""Deterministic capture timing tests; no phone, sockets, or real sleeps."""

from contextlib import ExitStack
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from airtap.hardware.ios_agent import screen


class FrameClock:
    def __init__(self):
        self.now = 100.0
        self.sleeps = []

    def time(self):
        return self.now

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class FrameFreshnessTests(unittest.IsolatedAsyncioTestCase):
    def capture(self, clock, newest):
        patches = ExitStack()
        patches.enter_context(patch.object(screen, "time", SimpleNamespace(time=clock.time)))
        patches.enter_context(patch.object(screen, "asyncio", SimpleNamespace(sleep=clock.sleep)))
        patches.enter_context(patch.object(screen, "mirror_state", return_value={"state": "mirroring"}))
        patches.enter_context(patch.object(screen, "_newest_complete", side_effect=newest))
        return patches

    async def test_waits_for_strictly_newer_frame_without_extra_poll_delay(self):
        clock = FrameClock()
        old = screen.Frame(b"old", 1170, 2532, clock.now)
        ready_at = clock.now + 0.03
        new = screen.Frame(b"new", 1170, 2532, ready_at)
        with self.capture(clock, lambda: new if clock.now >= ready_at else old):
            frame, fresh = await screen.fresh_frame(after=old.mtime)

        self.assertIs(frame, new)
        self.assertTrue(fresh)
        self.assertTrue(clock.sleeps, "The frame equal to 'after' must not count as new")
        self.assertLess(clock.now - ready_at, 0.04, "A ready frame should not wait another video-frame interval")

    async def test_timeout_returns_unchanged_frame_as_not_fresh(self):
        clock = FrameClock()
        unchanged = screen.Frame(b"unchanged", 1170, 2532, clock.now)
        deadline = clock.now + 0.06
        with self.capture(clock, lambda: unchanged):
            frame, fresh = await screen.fresh_frame(after=unchanged.mtime, timeout=0.06)

        self.assertIs(frame, unchanged)
        self.assertFalse(fresh)
        self.assertGreaterEqual(clock.now, deadline)

    async def test_stale_capture_is_rejected_before_waiting(self):
        clock = FrameClock()
        stale = screen.Frame(b"stale", 1170, 2532, clock.now - screen.MAX_FRAME_AGE - 0.01)
        with self.capture(clock, lambda: stale):
            with self.assertRaisesRegex(screen.MirrorInactive, "stale"):
                await screen.fresh_frame(after=stale.mtime)
        self.assertEqual(clock.sleeps, [])

    async def test_frame_becoming_stale_while_waiting_is_not_a_timeout_result(self):
        clock = FrameClock()
        unchanged = screen.Frame(b"unchanged", 1170, 2532, clock.now)
        with self.capture(clock, lambda: unchanged):
            with self.assertRaisesRegex(screen.MirrorInactive, "stale"):
                await screen.fresh_frame(after=unchanged.mtime, timeout=3.0)
        self.assertGreater(clock.now - unchanged.mtime, screen.MAX_FRAME_AGE)


if __name__ == "__main__":
    unittest.main()


class CapturePipelineTests(unittest.TestCase):
    """Nothing between the phone and the frame files may queue without a limit (see mirror_daemon.usb_pipeline)."""

    def test_decoder_uses_frame_threads_and_a_bounded_input_queue(self):
        from airtap.hardware.ios_agent.mirror_daemon import usb_pipeline
        pipeline = usb_pipeline({})
        self.assertIn("queue name=video_target max-size-buffers=8 max-size-bytes=0 max-size-time=0", pipeline)
        self.assertIn("avdec_h264 thread-type=frame max-threads=4", pipeline)
        self.assertIn("framerate=10/1", pipeline)
        self.assertIn("queue leaky=downstream max-size-buffers=2", pipeline)
        self.assertIn("max-threads=2", usb_pipeline({"DECODE_THREADS": "2"}))

    def test_the_pipeline_plays_without_waiting_for_phone_sound_or_a_first_picture(self):
        # Replayed on the Pi without audio, the old pipeline stayed paused and wrote no picture, 3 times of 3.
        from airtap.hardware.ios_agent.mirror_daemon import usb_pipeline
        pipeline = usb_pipeline({})
        self.assertIn("queue name=audio_target ! fakesink sync=false async=false ", pipeline)
        self.assertIn("multifilesink async=false ", pipeline)


class CaptureRequestTests(unittest.TestCase):
    def test_an_ask_is_seen_by_the_supervisor_and_waits_only_while_the_capture_is_off_or_starting(self):
        from airtap.hardware.ios_agent import mirror_daemon, screen
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(screen.paths, "RUN_DIR", directory), patch.object(screen.time, "sleep", lambda _: None):
            states = iter([{"capture": "paused"}, {"capture": "starting"}, {"capture": "on"}])
            with patch.object(screen, "mirror_state", lambda: next(states)):
                self.assertFalse(mirror_daemon.capture_requested())
                screen.request_capture(wait=5)
                self.assertRaises(StopIteration, next, states)  # waited through paused and starting
            self.assertTrue(mirror_daemon.capture_requested())
            self.assertFalse(mirror_daemon.capture_requested(time.time() + mirror_daemon.CAPTURE_LINGER + 1))
            self.assertFalse(mirror_daemon.capture_requested(after=time.time() + 1), "an ask from an earlier plug-in")
            with patch.object(screen, "mirror_state", lambda: {"state": "mirroring"}):
                screen.request_capture(wait=5)  # an always-on capture (older qvh) never waits

    def test_an_ask_taken_back_stops_counting_at_once_and_the_next_ask_counts_again(self):
        # A task's close takes its ask back, and the next task's first step asks again.
        from airtap.hardware.ios_agent import mirror_daemon, screen
        with tempfile.TemporaryDirectory() as directory, patch.object(screen.paths, "RUN_DIR", directory), \
                patch.object(screen, "mirror_state", lambda: {"capture": "on"}):
            screen.request_capture(wait=0)
            self.assertTrue(mirror_daemon.capture_requested())
            screen.release_capture()
            self.assertFalse(mirror_daemon.capture_requested())  # not CAPTURE_LINGER seconds on
            screen.release_capture()  # nothing left to take back: not an error
            screen.request_capture(wait=0)
            self.assertTrue(mirror_daemon.capture_requested())
