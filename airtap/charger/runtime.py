"""Validate actions and journal dispatch before an external input adapter runs."""

import hashlib
import io
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from airtap.hardware.ios_agent.paths import SaidOnChange

from .adapters import CaptureAdapter, Frame, InputAdapter, InputNotSent, UnlockEntryChanged, scroll_path
from .contract import ContractError, validate_command as validate_contract_command
from .screen_comparison import SettleSample, TapRunReference, same_screen, same_target, typed_still_shown

# What an observation says instead of a picture while private details may be on the screen (_private_withheld).
PRIVATE_WITHHELD = "No picture: private details were just typed, and none is sent until they are off the screen."
from .unlock_profiles import UnlockProfiles, unlock_screen_matches, valid_entry_evidence


LOG = logging.getLogger(__name__)
_CODE = re.compile(r"[a-z_]{1,40}")  # the keyboard service's fixed word for an input it did not send

# Half the side of the square around a tap that must be unchanged at execution, as a fraction of the width: about
# one button. Wider squares took in moving map traffic around Uber's route header and refused every tap there.
TARGET_WINDOW = 0.05
# How long after a tap of a run before its frame is read: a change on the phone reaches the Pi's capture about this
# much later (airtap/hardware/ios_agent/pointer.py, FRAME_LAG). Read sooner, the frame can predate the last tap.
RUN_FRAME_LAG = 0.15
# Maximum extra wait for a frame newer than the previous tap if capture lagged past RUN_FRAME_LAG.
RUN_FRESH_FRAME_TIMEOUT = 1.0


class InvalidRequest(ValueError):
    pass


class _AdmissionStopped(Exception):
    def __init__(self, cause: Exception) -> None:
        super().__init__(str(cause))
        self.cause = cause


def _integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _elapsed_ms(start: float, end: float) -> int:
    return max(0, int(round((end - start) * 1000)))


def validate_command(value: Any, *, local_run=False) -> Dict[str, Any]:
    try:
        return validate_contract_command(value, local_run=local_run)
    except ContractError as error:
        raise InvalidRequest(str(error)) from None


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _dialog_picture(png: bytes, shared: Frame) -> bytes:
    """Validate the new file against the same phone's live display, then drop all metadata.

    The center can contain an entire missing sheet. Compare the exposed margins
    instead. Size alone cannot distinguish an unrelated new PNG from this phone.
    """
    import numpy as np
    from PIL import Image
    from .screen_comparison import MAX_IMAGE_PIXELS
    error = InvalidRequest("The screenshot did not match the shared screen")
    with Image.open(io.BytesIO(png), formats=['PNG']) as image:
        if (image.size != (shared.width, shared.height) or image.width * image.height > MAX_IMAGE_PIXELS
                or image.mode not in ('RGB', 'RGBA') or image.n_frames != 1 or image.getexif().get(274, 1) != 1):
            raise error
        image.load()
        if image.mode == 'RGBA' and image.getchannel('A').getextrema() != (255, 255):
            raise error
        pixels = image.convert('RGB')
        pixels.info.clear()
        # The outer 5% is normally outside the iOS permission sheet. Allow
        # differences around the pointer, live status indicators and USB codec.
        def border(source):
            small = np.array(source.resize((100, 200)), dtype=np.int16)
            return np.concatenate([small[:10].reshape(-1, 3), small[-10:].reshape(-1, 3),
                                   small[10:-10, :5].reshape(-1, 3), small[10:-10, -5:].reshape(-1, 3)])

        with Image.open(io.BytesIO(shared.image)) as mirrored:
            if mirrored.size != pixels.size:
                raise error
            before, after = border(mirrored.convert('RGB')), border(pixels)
        if (np.abs(before - after).max(axis=1) > 32).mean() > 0.08:
            raise error
        # Keep the original pixel grid for the existing coordinate conversion.
        result = io.BytesIO()
        pixels.save(result, format='JPEG', quality=92)
        if result.tell() > 4 * 1024 * 1024:
            raise error
        return result.getvalue()


def _with_opening_measurements(frame, earlier):
    if (frame.width, frame.height) != (earlier.width, earlier.height):
        return frame
    wait = frame.unlock_wait_seconds if frame.unlock_wait_seconds is not None else earlier.unlock_wait_seconds
    gesture = frame.unlock_gesture or earlier.unlock_gesture
    if (frame.unlock_gesture and earlier.unlock_gesture and gesture['retryAfterSeconds'] is None
            and earlier.unlock_gesture['retryAfterSeconds'] is not None
            and all(gesture[key] == earlier.unlock_gesture[key] for key in ('start', 'end'))):
        gesture = {**gesture, 'retryAfterSeconds': earlier.unlock_gesture['retryAfterSeconds']}
    return replace(frame, unlock_wait_seconds=wait, unlock_gesture=gesture)


class DeviceRuntime:
    def __init__(self, capture: CaptureAdapter, inputs: InputAdapter, state_dir: Path,
                 max_observation_age: float = 120, clock: Callable[[], float] = time.time) -> None:
        if not math.isfinite(max_observation_age) or max_observation_age <= 0:
            raise ValueError("Observation age must be positive and finite")
        self.capture = capture
        self.inputs = inputs
        self.clock = clock
        self.max_observation_age = max_observation_age
        self._mutex = threading.Lock()
        self._uncertain_said = SaidOnChange(LOG)  # what stopped an input after it began (_say_uncertain)
        self._latest: Optional[Dict[str, Any]] = None
        self._latest_at: Optional[float] = None
        self._latest_frame: Optional[Frame] = None
        self._latest_attachment: Optional[str] = None
        self._latest_moving = False
        self._latest_is_screenshot = False
        self._unlock_reference = None
        self._unlock_confirmation = None
        self._unlock_retry_entry = None
        # After private details are typed (`type_private`): the session they were typed for, the screen before the first,
        # and the filled form (None until the next look). No picture leaves until the typed pixels are gone.
        self._private_session: Optional[str] = None
        self._private_empty: Optional[Frame] = None
        self._private_filled: Optional[Frame] = None
        self._unlock_reference_lock = threading.RLock()
        state_dir = Path(state_dir)
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._unlock_profiles = UnlockProfiles(clock)
        UnlockProfiles.clear_saved(state_dir / 'unlock-profiles')
        self._process_lock = open(state_dir / "runtime.lock", "a+b")
        os.chmod(state_dir / "runtime.lock", 0o600)
        try:
            import fcntl
            fcntl.flock(self._process_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (ImportError, OSError) as error:
            self._process_lock.close()
            raise RuntimeError("A device runtime already owns this state directory, or file locking is unavailable") from error
        path = state_dir / "commands.sqlite"
        descriptor = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
        os.close(descriptor)
        os.chmod(path, 0o600)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute("CREATE TABLE IF NOT EXISTS commands (id TEXT PRIMARY KEY, digest TEXT NOT NULL, receipt TEXT NOT NULL)")
        self._db.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, attachment TEXT NOT NULL)")
        self._db.commit()

    def close(self) -> None:
        with self._mutex:
            self._clear_observation()
            self.clear_unlock_reference()
            self._db.close()
            self._process_lock.close()
            close = getattr(self.inputs, "close", None)
            if close:
                close()

    def _clear_observation(self) -> None:
        self._latest_moving = False
        self._latest_is_screenshot = False
        self._latest = None
        self._latest_at = None
        self._latest_frame = None
        self._latest_attachment = None

    def prepare_controls(self, prepare, admission):
        """Serialize preparation without recording it as a business action."""
        with self._mutex:
            admission()
            self._clear_observation()
            try:
                result = prepare()
                admission()
                return result
            finally:
                # Pointer movement during preparation invalidates every prior
                # target, even when preparation is cancelled or fails.
                self._clear_observation()

    @staticmethod
    def _exact_content(original: Frame, current: Frame) -> bool:
        return ((original.width, original.height, original.text, original.mime_type, original.image)
                == (current.width, current.height, current.text, current.mime_type, current.image))

    @classmethod
    def _same_screen(cls, original: Frame, current: Frame, region=None, *, animated_gesture=False, navigation_only=False) -> bool:
        # Preserve the dependency-free exact path, ignoring local capture IDs.
        return cls._exact_content(original, current) or same_target(
            original, current, region, animated_gesture=animated_gesture, navigation_only=navigation_only)

    @staticmethod
    def _input_region(action, width, height):
        """The part of the screen an input acts on. Elsewhere a map, carousel or clock may keep moving.

        A tap needs the square around its point unchanged, a scroll the band its drag runs through (adapters.scroll_path:
        through the middle, or from the action's point). Typing and keys act on whatever has focus,
        so they have no area of their own. Returns None then."""
        half = TARGET_WINDOW * width
        if action["kind"] == "tap":
            x0, y0, x1, y1 = action["x"] - half, action["y"] - half, action["x"] + half, action["y"] + half
        elif action["kind"] == "scroll":
            start_x, start_y, end_x, end_y = scroll_path(action, width, height)
            x0, y0 = min(start_x, end_x) - half, min(start_y, end_y) - half
            x1, y1 = max(start_x, end_x) + half, max(start_y, end_y) + half
        elif action["kind"] == "drag":
            xs = [point["x"] for point in action["points"]]
            ys = [point["y"] for point in action["points"]]
            x0, y0 = min(xs) - half, min(ys) - half
            x1, y1 = max(xs) + half, max(ys) + half
        else:
            return None
        return (max(0, int(x0)), max(0, int(y0)), min(width, int(x1) + 1), min(height, int(y1) + 1))

    def _settled_observation(self, first: Frame, admission) -> Frame:
        frame, _ = self._settle_frame(first, admission)
        return frame

    def _settle_frame(self, first: Frame, admission) -> Tuple[Frame, int]:
        """Choose a stable native frame before publishing an action observation.

        The video encoder can emit an isolated alternate rendering. Comparing
        subsequent frames to that outlier forever cannot recover. Selection may
        advance here, before the AI sees an image; execute keeps that final
        published image immutable. Watcher and untimestamped adapters stay cheap.
        """
        if first.image is None or first.source_timestamp is None:
            return first, 0
        stamp = first.source_timestamp
        if type(stamp) not in (int, float) or not math.isfinite(stamp):
            raise RuntimeError("Capture timestamp is invalid")
        previous = first
        sample = SettleSample(first)
        deadline = time.monotonic() + 2.0
        fresh_frames = 0
        for _ in range(50):
            if fresh_frames >= 6 or time.monotonic() >= deadline:
                break
            if admission:
                admission()
            time.sleep(0.04)
            current = self.capture.capture()
            if admission:
                admission()
            if current.attachment_id != first.attachment_id:
                raise RuntimeError("Phone attachment changed while observing")
            if current.image is None:
                raise RuntimeError("Image capture disappeared while observing")
            stamp = current.source_timestamp
            previous_stamp = previous.source_timestamp
            if (type(stamp) not in (int, float) or not math.isfinite(stamp)
                    or stamp < previous_stamp):
                raise RuntimeError("Capture timestamp did not advance consistently")
            if stamp == previous_stamp:
                if not self._exact_content(previous, current):
                    raise RuntimeError("Capture content changed without a new timestamp")
                continue
            fresh_frames += 1
            next_sample = SettleSample(current, sample)
            change = sample.changes(next_sample)
            if change is None or change[1] == 0:
                # Status-bar motion can end the wait early, but it must keep the
                # stricter tap admission for moving screens.
                moving = change is not None and change[0] > 0
                if same_screen(current if moving else previous, current):
                    if time.monotonic() <= deadline:
                        self._latest_moving = moving
                        return current, fresh_frames
                    break
            previous, sample = current, next_sample
        # A screen that keeps moving (a map, a carousel, an app opening) never settles. Publish its newest
        # frame and remember that a tap or drag must be checked across the full rows it touches.
        if fresh_frames and same_screen(previous, previous):
            self._latest_moving = True
            return previous, fresh_frames
        raise RuntimeError("Screen did not settle before the observation deadline")

    def _wait_for_screen(self, milliseconds: int, baseline: SettleSample, admission) -> None:
        """End a wait on persistent screen change. A still screen can still be loading."""
        deadline = time.monotonic() + milliseconds / 1000
        previous = baseline
        candidate = None
        while (remaining := deadline - time.monotonic()) > 0:
            if admission:
                admission()
            time.sleep(min(0.25, remaining))
            if admission:
                admission()
            if time.monotonic() >= deadline:
                break
            try:
                current = self.capture.capture()
            except Exception:
                # A wait sends nothing, so a look that fails must not fail it. Keep waiting
                # unseen, as the wait did before it looked; the next observation reports the capture.
                candidate = None
                continue
            if admission:
                admission()
            if current.attachment_id != baseline.frame.attachment_id:
                raise InputNotSent("Phone attachment changed while waiting")
            if (type(current.source_timestamp) not in (int, float)
                    or not math.isfinite(current.source_timestamp)
                    or current.source_timestamp <= previous.frame.source_timestamp):
                continue
            sample = SettleSample(current, previous)
            changed = baseline.changes(sample)
            if changed is not None and changed[1] >= 4:
                steady = candidate.changes(sample) if candidate is not None else None
                if steady is not None and steady[1] < 4:
                    return
                candidate = sample
            else:
                candidate = None
            previous = sample

    def _confirm_screen(self, current: Frame, admission, region=None, *, home=False, animated_gesture=False, navigation_only=False) -> bool:
        original = self._latest_frame
        if original is None:
            return False
        original_stamp, current_stamp = original.source_timestamp, current.source_timestamp
        if original_stamp is not None or current_stamp is not None:
            if (type(original_stamp) not in (int, float) or not math.isfinite(original_stamp)
                    or type(current_stamp) not in (int, float) or not math.isfinite(current_stamp)
                    or current_stamp < original_stamp
                    or (current_stamp == original_stamp and not self._exact_content(original, current))):
                return False
        if home:  # Home can leave a changed page once capture continuity has been checked.
            return True
        def matches(candidate):
            return self._same_screen(original, candidate, region, animated_gesture=animated_gesture, navigation_only=navigation_only)

        if matches(current):
            return True
        # A transient damaged video frame must not loosen the comparison. Only
        # adapters supplying real capture timestamps can recover by showing two
        # distinct fresh matching frames, always against the original anchor.
        if (original.image is None or current.image is None
                or original_stamp is None or current_stamp is None):
            return False
        last_timestamp = current_stamp
        last_frame = current
        deadline = time.monotonic() + 1.2
        matching = 0
        fresh_frames = 0
        for _ in range(30):
            if fresh_frames >= 3 or time.monotonic() >= deadline:
                break
            if admission:
                admission()
            age = self.clock() - self._latest_at
            if age < 0 or age > self.max_observation_age:
                return False
            time.sleep(0.04)
            candidate = self.capture.capture()
            if admission:
                admission()
            if candidate.attachment_id != self._latest_attachment:
                return False
            stamp = candidate.source_timestamp
            if type(stamp) not in (int, float) or not math.isfinite(stamp):
                return False
            if stamp < last_timestamp:
                return False
            if stamp == last_timestamp:
                if not self._exact_content(last_frame, candidate):
                    return False
                continue
            fresh_frames += 1
            last_timestamp = stamp
            last_frame = candidate
            matching = matching + 1 if matches(candidate) else 0
            if matching == 2:
                age = self.clock() - self._latest_at
                return 0 <= age <= self.max_observation_age and time.monotonic() <= deadline
        return False

    def private_session(self, session_id: str) -> None:
        """A look for `session_id`: details typed for another session no longer hold the screen back."""
        with self._mutex:
            if self._private_session is not None and session_id != self._private_session:
                self._private_session = self._private_empty = self._private_filled = None

    def _private_withheld(self, frame: Frame) -> bool:
        """Whether this frame's picture must stay on the charger: private details were typed and may still be on the
        screen. The typed pixels gone, or a look for another session, end it."""
        if self._private_session is None:
            return False
        if self._private_filled is None:
            self._private_filled = frame
            return True
        if self._private_empty is not None and not typed_still_shown(self._private_empty, self._private_filled, frame):
            self._private_session = self._private_empty = self._private_filled = None
            return False
        return True

    def observe(self, for_action: bool = True, *, admission=None) -> Dict[str, Any]:
        total_started = time.monotonic()
        with self._mutex:
            if admission:
                admission()
            if for_action:
                self._clear_observation()
            capture_started = time.monotonic()
            frame = self.capture.capture()
            capture_ended = time.monotonic()
            if admission:
                admission()
            settle_ms = 0
            frames_compared = 0
            if for_action:
                settle_started = time.monotonic()
                frame, frames_compared = self._settle_frame(frame, admission)
                settle_ms = _elapsed_ms(settle_started, time.monotonic())
            if admission:
                admission()
            now = self.clock()
            capture_ms = _elapsed_ms(capture_started, capture_ended)
            total_ms = max(_elapsed_ms(total_started, time.monotonic()), capture_ms + settle_ms)
            content = frame.content()
            if self._private_withheld(frame):
                # The charger keeps the frame for its own screen checks; the picture goes nowhere.
                content = {"width": frame.width, "height": frame.height, "text": PRIVATE_WITHHELD, "withheld": "private"}
            observation = dict(
                content,
                id=str(uuid.uuid4()),
                capturedAt=datetime.fromtimestamp(now, timezone.utc).isoformat().replace("+00:00", "Z"),
                timing={
                    "captureMs": capture_ms,
                    "settleMs": settle_ms,
                    "framesCompared": frames_compared,
                    "totalMs": total_ms,
                },
            )
            if for_action:
                self._latest = observation
                self._latest_at = now
                self._latest_frame = frame
                self._latest_attachment = frame.attachment_id
            return json.loads(json.dumps(observation))

    def dialog_screenshot(self, observation_id, phone_apps, phone_id, admission):
        """Consume one ordinary observation. Never make the saved PNG the live guard frame."""
        with self._mutex:
            claims = admission()
            frame, observed_at = self._latest_frame, self._latest_at
            if (self._latest is None or self._latest['id'] != observation_id or self._latest_is_screenshot
                    or self._private_session is not None or self._latest.get('withheld')
                    or not frame or not frame.image or frame.attachment_id != claims['attachmentId']
                    or not 0 <= self.clock() - observed_at <= self.max_observation_age):
                raise InvalidRequest("A screenshot requires the current visible screen")
            self._clear_observation()
            self.clear_unlock_reference()
            started = time.monotonic()
            captured = None

            def trigger():
                nonlocal captured
                admission()
                if captured is not None or not 0 <= self.clock() - observed_at <= self.max_observation_age:
                    raise InvalidRequest("Screenshot no longer available")
                captured = self.clock()
                self.inputs.trigger_screenshot(frame, admission)

            png = phone_apps.capture_png(phone_id, trigger, admission)
            if captured is None:
                raise InvalidRequest("Screenshot was not triggered")
            pixels = _dialog_picture(png, frame)
            admission()
            total = _elapsed_ms(started, time.monotonic())
            observation = dict(Frame(frame.width, frame.height, pixels, 'image/jpeg').content(),
                               id=str(uuid.uuid4()),
                               capturedAt=datetime.fromtimestamp(captured, timezone.utc).isoformat().replace('+00:00', 'Z'),
                               timing=dict(captureMs=total, settleMs=0, framesCompared=0, totalMs=total))
            self._latest = observation
            self._latest_at = captured
            self._latest_frame, self._latest_attachment = frame, frame.attachment_id
            self._latest_is_screenshot = True
            return observation

    def unlock(self, passcode: str, *, admission=None) -> None:
        raise InvalidRequest("Prepare and verify the passcode-entry screen before unlocking")

    def clear_unlock_reference(self):
        # Cancellation retires the reference without waiting for a slow hardware
        # operation holding the ordinary input mutex.
        with self._unlock_reference_lock:
            self._unlock_reference = None
            self._unlock_confirmation = None
            self._unlock_retry_entry = None

    def _unlock_profile_identity(self, binding):
        phone = getattr(getattr(self.inputs, 'guard', None), 'expected_serial', None)
        return self._unlock_profiles.identity(binding[1], phone)

    def _matches_unlock_entry(self, reference, frame, entry_evidence):
        matches_entry = getattr(self.inputs, 'matches_unlock_entry', None)
        if entry_evidence and reference.get('evidence') is not None and matches_entry:
            return matches_entry(reference['frame'], frame, reference['submission'], reference['evidence'])
        return unlock_screen_matches(reference['frame'], frame)

    def prepare_unlock(self, method, binding, *, entry_evidence=False, admission=None, recipe=None):
        prepare = getattr(self.inputs, 'prepare_unlock', None)
        if prepare is None:
            raise InvalidRequest('This phone connection cannot prepare an unlock')
        with self._mutex:
            if admission:
                admission()
            self._clear_observation()
            with self._unlock_reference_lock:
                previous = self._unlock_reference
                retry = self._unlock_retry_entry
                if (not entry_evidence or not retry or retry['binding'] != tuple(binding)
                        or not 0 <= self.clock() - retry['at'] < 120):
                    retry = self._unlock_retry_entry = None
                self._unlock_reference = None
                self._unlock_confirmation = None
            profile_identity = self._unlock_profile_identity(binding)
            profile = self._unlock_profiles.parse(recipe, profile_identity) if recipe is not None else None
            # The first verified field also guides this session's retry before
            # a successful unlock has enrolled a long-lived recipe.
            if retry and method in ('already_ready', retry['method']):
                profile = retry
            learned_opening = getattr(self.inputs, 'prepare_learned_unlock', None)
            retrying_visible_field = retry is not None and profile is retry and method == 'already_ready'
            if (entry_evidence and profile and profile.get('evidence') is not None and learned_opening
                    and (retrying_visible_field or method in ('swipe_up', 'home') and method == profile['method'])):
                if admission:
                    admission()
                frame, stable = learned_opening(method, profile['frame'], profile['submission'], profile['evidence'])
                if not stable:
                    profile = None
            else:
                frame = prepare(method)
            if admission:
                admission()
            if frame.attachment_id != binding[-1]:
                raise InvalidRequest('Phone attachment changed during unlock preparation')
            now = self.clock()
            if profile is not None and not self._matches_unlock_entry(profile, frame, entry_evidence):
                # An ignored swipe or biometric transition also produces a mismatch. Withhold the recipe from this
                # look; the backend keeps it until a typed attempt retires it.
                profile = None
            # A pre-upgrade recipe has no verified field or OK target. Learn those once
            # when the server requests the new flow. Older callers cannot submit a tap.
            if profile and ((entry_evidence and profile.get('evidence') is None)
                            or (not entry_evidence and profile['submission'] == 'tap')):
                profile = None
            if retry is not None and profile is retry and not 0 <= now - retry['at'] < 120:
                profile = None
            reopen_method = profile['method'] if profile is not None and method == 'already_ready' else method
            # A second look at the same session's screen sends no gesture, but commit must still be able
            # to reopen a phone that slept meanwhile the way the first look did.
            if (method == 'already_ready' and previous and previous['binding'] == tuple(binding)
                    and previous['method'] != 'already_ready' and 0 <= now - previous['at'] < 120):
                reopen_method = previous['method']
                frame = _with_opening_measurements(frame, previous['frame'])
            if profile and profile['method'] == reopen_method:
                frame = _with_opening_measurements(frame, profile['frame'])
            reference_id = str(uuid.uuid4())
            observation = dict(frame.content(), id=str(uuid.uuid4()),
                capturedAt=datetime.fromtimestamp(now, timezone.utc).isoformat().replace('+00:00', 'Z'))
            with self._unlock_reference_lock:
                if admission:
                    admission()
                self._unlock_reference = dict(id=reference_id, binding=tuple(binding), method=reopen_method,
                    frame=frame, at=now, profile_identity=profile_identity,
                    entry_evidence=entry_evidence, evidence=profile.get('evidence') if profile else None,
                    known_submission=profile['submission'] if profile else None)
            result = dict(referenceId=reference_id, observation=observation)
            if profile is not None:
                result['knownEntry'] = {'submission': profile['submission']}
            return result

    def commit_unlock(self, passcode, reference_id, binding, submission, *, evidence=None, admission=None):
        commit = getattr(self.inputs, 'commit_unlock', None)
        if commit is None:
            return False
        with self._mutex:
            if admission:
                admission()
            with self._unlock_reference_lock:
                reference = self._unlock_reference
                if not reference or reference['id'] != reference_id or reference['binding'] != tuple(binding):
                    return False
                # Consume before any input. A lost response cannot authorize a replay.
                self._unlock_reference = None
                self._unlock_retry_entry = None
            self._clear_observation()
            if not 0 <= self.clock() - reference['at'] < 120:
                return False
            if reference['known_submission'] is not None:
                if reference['known_submission'] != submission or evidence is not None:
                    return False
                evidence = reference['evidence']
            frame = reference['frame']
            if ((reference['entry_evidence'] or evidence is not None or submission == 'tap')
                    and not valid_entry_evidence(evidence, submission, frame.width, frame.height)):
                return False
            entry_args = (evidence,) if evidence is not None else ()

            def before_typing():
                if admission:
                    admission()

            try:
                attempted = commit(passcode, reference['method'], frame, submission, *entry_args,
                                   before_typing=before_typing)
            except UnlockEntryChanged:
                if not reference['entry_evidence']:
                    return False  # legacy servers only understand not_attempted
                with self._unlock_reference_lock:
                    if admission:
                        admission()
                    self._unlock_retry_entry = {**reference, 'submission': submission, 'evidence': evidence}
                raise
            if attempted:
                with self._unlock_reference_lock:
                    if admission:
                        admission()
                    self._unlock_confirmation = {**reference, 'submission': submission, 'evidence': evidence, 'at': self.clock()}
            return attempted

    def confirm_unlock(self, reference_id, binding, *, admission=None):
        """The recipe this verified unlock teaches, for the backend to keep, or None."""
        with self._mutex:
            if admission:
                admission()
            with self._unlock_reference_lock:
                reference = self._unlock_confirmation
                if not reference or reference['id'] != reference_id or reference['binding'] != tuple(binding):
                    return None
                self._unlock_confirmation = None
            if not 0 <= self.clock() - reference['at'] < 120:
                return None
            return self._unlock_profiles.build(reference['profile_identity'], reference['frame'],
                reference['method'], reference['submission'], reference['evidence'])

    def _receipt(self, command_id: str, status: str, message: str,
                 timing: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
        receipt: Dict[str, Any] = {"commandId": command_id, "status": status, "message": message}
        if timing is not None:
            receipt["timing"] = timing
        return receipt

    def _save(self, command: Dict[str, Any], digest: str, receipt: Dict[str, Any]) -> None:
        self._db.execute("INSERT OR REPLACE INTO commands(id,digest,receipt) VALUES(?,?,?)",
                         (command["commandId"], digest, json.dumps(receipt, sort_keys=True)))
        # A receipt only guards against re-sending while its observation can still authorize
        # input (max_observation_age), so the newest 1,000 are plenty. Older rows would only
        # grow the SD card with every tap.
        self._db.execute("DELETE FROM commands WHERE rowid <= (SELECT max(rowid) FROM commands) - 1000")
        self._db.execute("DELETE FROM sessions WHERE rowid <= (SELECT max(rowid) FROM sessions) - 1000")
        self._db.commit()

    def _adapter_timing(self, fallback_hid_ms: int) -> Tuple[int, int]:
        """Read hardware adapter guard/HID split when exposed (IOSHardware), else attribute dispatch to HID."""
        reported = getattr(self.inputs, "last_timing", None)
        if isinstance(reported, dict):
            hw_guard = reported.get("guardMs")
            hw_hid = reported.get("hidMs")
            if _integer(hw_guard) and hw_guard >= 0 and _integer(hw_hid) and hw_hid >= 0:
                return hw_guard, hw_hid
        return 0, fallback_hid_ms

    def execute(self, value: Any, *, admission=None, screen_check: bool = True, secret=None, local_run=False) -> Dict[str, Any]:
        """Send one input chosen on the latest observation.

        With `screen_check` the input is refused when the screen changed where it acts. Without it the
        input is sent at once, with no comparison, as a computer-use agent sends it.

        A `type_secret` input is a saved app password sealed to this charger: `secret` opens it, here, after
        every check and just before typing, so the words never reach the receipt store or any log."""
        total_started = time.monotonic()
        command = validate_command(value, local_run=local_run)
        digest = _digest(command)
        command_id = command["commandId"]

        def build_timing(guard_ms: Optional[int] = None, hid_ms: Optional[int] = None) -> Dict[str, int]:
            total_ms = _elapsed_ms(total_started, time.monotonic())
            parts = (guard_ms or 0) + (hid_ms or 0)
            timing: Dict[str, int] = {"totalMs": max(total_ms, parts)}
            if guard_ms is not None:
                timing["guardMs"] = guard_ms
            if hid_ms is not None:
                timing["hidMs"] = hid_ms
            return timing

        with self._mutex:
            # Only a verified explore grant can request the navigation-only comparison.
            # When enabled, local MCP uses the same comparison as a connected task.
            claims = admission() if admission else None
            navigation_only = isinstance(claims, dict) and claims.get("mode") == "explore"
            existing = self._db.execute("SELECT digest,receipt FROM commands WHERE id=?", (command_id,)).fetchone()
            if existing:
                if existing[0] != digest:
                    return self._receipt(command_id, "rejected", "Command ID was already used with different content", build_timing())
                return json.loads(existing[1])
            if self._latest is None or self._latest["id"] != command["expectedObservationId"]:
                return self._receipt(command_id, "rejected", "Capture a fresh observation before sending this action", build_timing())
            # A screenshot permits one tap for at most 30 seconds. A thumbnail
            # or a clock tick can change the mirror before that tap, so use the
            # same optional screen comparison as for every other tap.
            max_age = min(30, self.max_observation_age) if self._latest_is_screenshot else self.max_observation_age
            if not 0 <= self.clock() - self._latest_at <= max_age:
                self._clear_observation()
                return self._receipt(command_id, "rejected", "Observation expired; capture a fresh observation", build_timing())
            action = command["action"]
            if self._latest_is_screenshot and (action['kind'] != 'tap' or command.get('then')):
                self._clear_observation()
                return self._receipt(command_id, "rejected", "Only one prompt tap on a recent screenshot is allowed", build_timing())
            if action["kind"] == "tap" and not (0 <= action["x"] < self._latest["width"] and 0 <= action["y"] < self._latest["height"]):
                return self._receipt(command_id, "rejected", "Tap is outside the observed screen", build_timing())
            if action["kind"] == "drag" and any(
                not (0 <= point["x"] < self._latest["width"] and 0 <= point["y"] < self._latest["height"])
                for point in action["points"]
            ):
                return self._receipt(command_id, "rejected", "Drag point is outside the observed screen", build_timing())
            if action.get("flick") and len(action["points"]) != 2:
                return self._receipt(command_id, "rejected", "A flick needs exactly two points", build_timing())
            run = command.get("then", [])
            if run and action["kind"] != "tap":
                return self._receipt(command_id, "rejected", "A run of taps can only follow a tap", build_timing())
            if any(not (0 <= tap["x"] < self._latest["width"] and 0 <= tap["y"] < self._latest["height"]) for tap in run):
                return self._receipt(command_id, "rejected", "A tap of the run is outside the observed screen", build_timing())
            # Compare to the original observation, never to an intermediate
            # watcher frame. Only differences within the fixed pixel-noise
            # budget may pass; this is not a semantic recognition guarantee.
            guard_started = time.monotonic()
            current = self.capture.capture()
            if current.attachment_id != self._latest_attachment:
                guard_ms = _elapsed_ms(guard_started, time.monotonic())
                self._clear_observation()
                return self._receipt(command_id, "rejected", "Phone attachment changed; start a new session", build_timing(guard_ms=guard_ms))
            if current.attachment_id is not None:
                bound = self._db.execute("SELECT attachment FROM sessions WHERE id=?", (command["sessionId"],)).fetchone()
                if bound and bound[0] != current.attachment_id:
                    guard_ms = _elapsed_ms(guard_started, time.monotonic())
                    self._clear_observation()
                    return self._receipt(command_id, "rejected", "This session belongs to an ended phone attachment", build_timing(guard_ms=guard_ms))
            region = self._input_region(action, self._latest["width"], self._latest["height"])
            # Home leaves whatever is showing for the Home Screen, so it acts the same on any screen and is
            # never refused for a screen change: it is how a stuck or animating screen is left.
            home = action["kind"] == "key" and action.get("key") == "HOME"
            animated_gesture = self._latest_moving and action["kind"] in ("tap", "scroll", "drag")
            if (action["kind"] != "wait" and screen_check and not self._confirm_screen(
                    current, admission, region, home=home, animated_gesture=animated_gesture, navigation_only=navigation_only)
                    or not 0 <= self.clock() - self._latest_at <= max_age):
                guard_ms = _elapsed_ms(guard_started, time.monotonic())
                self._clear_observation()
                return self._receipt(command_id, "rejected", "Screen changed; capture a fresh observation", build_timing(guard_ms=guard_ms))
            observed, start = self._latest, self._latest_frame
            if admission:
                admission()
            prepared_command = command
            if action["kind"] == "type":
                prepare_text = getattr(self.inputs, "prepare_type_text", None)
                if prepare_text is not None:
                    # Adapt plain typing before validation. Sealed values are opened below and must be typed exactly.
                    prepared_command = dict(command, action=dict(action, text=prepare_text(action["text"])))
            preflight = getattr(self.inputs, "validate_execution", None)
            if preflight:
                try:
                    preflight(prepared_command, observed)
                except Exception as error:
                    guard_ms = _elapsed_ms(guard_started, time.monotonic())
                    message = "Input is disabled or hardware is not ready"
                    if isinstance(error, InputNotSent):
                        message = f"No input was sent: {error}"[:500]
                    return self._receipt(command_id, "rejected", message, build_timing(guard_ms=guard_ms))
            guard_ms = _elapsed_ms(guard_started, time.monotonic())
            if current.attachment_id is not None:
                self._db.execute("INSERT OR IGNORE INTO sessions(id,attachment) VALUES(?,?)",
                                 (command["sessionId"], current.attachment_id))
            if action["kind"] == "wait" and type(current.source_timestamp) in (int, float) and math.isfinite(current.source_timestamp):
                baseline = SettleSample(current)
                if baseline.pixels is not None:
                    self._clear_observation()
                    self.clear_unlock_reference()
                    try:
                        self._wait_for_screen(action["milliseconds"], baseline, admission)
                    except InputNotSent as error:
                        result = self._receipt(command_id, "rejected", str(error), build_timing(guard_ms=guard_ms))
                    else:
                        result = self._receipt(command_id, "executed", "Wait completed; observe the screen to continue",
                                               build_timing(guard_ms=guard_ms))
                    self._save(command, digest, result)
                    return result
            # The phone gets one input at a time; a run's taps follow in _send_run.
            typed = single = {key: value for key, value in prepared_command.items() if key != "then"}
            if action["kind"] in ("type_secret", "type_private"):
                from .unlock import UnlockUnavailable
                if secret is None:
                    return self._receipt(command_id, "rejected", "No input was sent: this charger cannot type a saved password", build_timing(guard_ms=guard_ms))
                try:
                    typed = dict(single, action=dict(action, kind="type", text=secret()))
                except UnlockUnavailable:
                    return self._receipt(command_id, "rejected", "No input was sent: The saved password could not be opened", build_timing(guard_ms=guard_ms))
            unknown = self._receipt(command_id, "unknown", "Dispatch began; verify the phone before attempting another command",
                                    build_timing(guard_ms=guard_ms))
            self._save(command, digest, unknown)
            self._clear_observation()
            self.clear_unlock_reference()
            hid_started = time.monotonic()
            try:
                self.inputs.execute(typed, observed)
            except InputNotSent as error:
                dispatch_ms = _elapsed_ms(hid_started, time.monotonic())
                hw_guard_ms, hw_hid_ms = self._adapter_timing(dispatch_ms)
                # The adapter vouches that nothing reached the phone, so a fresh look may follow.
                rejected = self._receipt(
                    command_id, "rejected", f"No input was sent: {error}"[:500],
                    build_timing(guard_ms=guard_ms + hw_guard_ms, hid_ms=hw_hid_ms),
                )
                self._save(command, digest, rejected)
                return rejected
            except Exception as error:
                # A subprocess can time out after physical input took effect. Never
                # convert uncertainty into an automatic retry or claim no action ran.
                cause = self._say_uncertain(action["kind"], error)
                stopped = self._receipt(
                    command_id, "unknown", f"The input began but did not finish ({cause}). Part of it may have reached "
                    "the phone; verify the phone before attempting another command",
                    build_timing(guard_ms=guard_ms, hid_ms=_elapsed_ms(hid_started, time.monotonic())))
                self._save(command, digest, stopped)
                return stopped
            dispatch_ms = _elapsed_ms(hid_started, time.monotonic())
            hw_guard_ms, hw_hid_ms = self._adapter_timing(dispatch_ms)
            total_guard_ms = guard_ms + hw_guard_ms
            total_hid_ms = hw_hid_ms
            executed = self._receipt(
                command_id, "executed", "Input dispatched; a new observation is required to verify its effect",
                build_timing(guard_ms=total_guard_ms, hid_ms=total_hid_ms),
            )
            if action["kind"] == "type_private":
                # From the first value typed, no picture of the screen leaves until the typed pixels are gone (_private_withheld).
                if self._private_session != command["sessionId"]:
                    self._private_session, self._private_empty = command["sessionId"], start
                self._private_filled = None
            if run:
                executed = self._send_run(
                    single, run, observed, start, admission, executed, unknown,
                    total_guard_ms, total_hid_ms, build_timing,
                )
            self._save(command, digest, executed)
            return executed

    def _say_uncertain(self, kind: str, error: Exception) -> str:
        """Write what stopped an input after it had begun, when that changes, and return it for the receipt.

        Written: the kind of input, the error's class, and the keyboard service's fixed word when it gave one
        (hid_client.HidError.code). Never the error's text, which can be built from what was typed or from the phone.
        """
        code = getattr(error, "code", None)
        cause = type(error).__name__ + ("/" + code if isinstance(code, str) and _CODE.fullmatch(code) else "")
        self._uncertain_said.say((kind, cause), logging.WARNING,
                                 "Phone input may not have been sent: %s stopped by %s after it began", kind, cause)
        return cause

    @staticmethod
    def _check_run_admission(admission) -> None:
        if admission is None:
            return
        try:
            admission()
        except Exception as error:
            raise _AdmissionStopped(error) from None

    def _fresh_run_frame(self, start: Frame, after: float, previous: Frame, admission) -> Frame:
        """Read one fresh frame captured after the previous tap without waiting for whole-screen stillness."""
        self._check_run_admission(admission)
        current = self.capture.capture()
        self._check_run_admission(admission)
        if current.attachment_id != start.attachment_id:
            raise RuntimeError("Phone attachment changed during tap run")
        if start.image is not None and current.image is None:
            raise RuntimeError("Image capture disappeared during tap run")
        if start.image is None or start.source_timestamp is None:
            return current
        stamp = current.source_timestamp
        if type(stamp) not in (int, float) or not math.isfinite(stamp):
            raise RuntimeError("Capture timestamp is invalid")
        previous_stamp = previous.source_timestamp
        if previous_stamp is not None:
            if stamp < previous_stamp:
                raise RuntimeError("Capture timestamp did not advance consistently")
            if stamp == previous_stamp and not self._exact_content(previous, current):
                raise RuntimeError("Capture content changed without a new timestamp")
        threshold = after if previous_stamp is None else max(after, previous_stamp)
        if stamp > threshold:
            return current
        deadline = time.monotonic() + RUN_FRESH_FRAME_TIMEOUT
        last_frame, last_stamp = current, stamp
        for _ in range(30):
            if time.monotonic() >= deadline:
                break
            self._check_run_admission(admission)
            time.sleep(0.04)
            candidate = self.capture.capture()
            self._check_run_admission(admission)
            if candidate.attachment_id != start.attachment_id:
                raise RuntimeError("Phone attachment changed during tap run")
            if candidate.image is None:
                raise RuntimeError("Image capture disappeared during tap run")
            stamp = candidate.source_timestamp
            if type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp < last_stamp:
                raise RuntimeError("Capture timestamp did not advance consistently")
            if stamp == last_stamp:
                if not self._exact_content(last_frame, candidate):
                    raise RuntimeError("Capture content changed without a new timestamp")
                continue
            last_frame, last_stamp = candidate, stamp
            if stamp > threshold:
                return candidate
        raise RuntimeError("No fresh frame arrived after the previous tap")

    def _send_run(self, single, run, observed, start, admission, executed, unknown,
                  guard_ms=0, hid_ms=0, build_timing=None):
        """Send the taps of `then` (`run`) after the action, while the screen stays the one the action was chosen on.

        Before each tap: wait for the phone's frame to catch up with the last tap, read one fresh frame (without
        waiting for whole-screen pixel stillness), and stop if more than TAP_RUN_MAX_CHANGED_FRACTION of the
        downscaled grayscale screen differs from `start` by more than TAP_RUN_PIXEL_DELTA (the same check the AirTap
        service makes). Here the frame never leaves the charger. The receipt says how many taps went out (`sent`)
        and why the run stopped early (`stopped`)."""
        sent = 0
        reference = TapRunReference(start)
        last_frame = start
        tap_sent_at = self.clock()
        run_tap = getattr(self.inputs, "execute_run_tap", None)

        def finish(base, **extra):
            result = dict(base, **extra)
            if build_timing is not None:
                result["timing"] = build_timing(guard_ms=guard_ms, hid_ms=hid_ms)
            return result

        for tap in run:
            # Nothing of this tap has been sent in any refusal below. The next operation meets the same refusal.
            try:
                self._check_run_admission(admission)
            except _AdmissionStopped as error:  # the person took the phone, the task ended, or the charger is updating
                return finish(executed, sent=sent, stopped=f"Input is no longer permitted: {error.cause}"[:500])
            time.sleep(RUN_FRAME_LAG)
            run_guard_started = time.monotonic()
            try:
                current = self._fresh_run_frame(start, tap_sent_at, last_frame, admission)
            except _AdmissionStopped as error:
                guard_ms += _elapsed_ms(run_guard_started, time.monotonic())
                return finish(executed, sent=sent, stopped=f"Input is no longer permitted: {error.cause}"[:500])
            except Exception as error:
                guard_ms += _elapsed_ms(run_guard_started, time.monotonic())
                return finish(executed, sent=sent, stopped=f"No fresh screen to check the next tap against: {error}"[:500])
            last_frame = current
            matched = reference.matches(current)
            guard_ms += _elapsed_ms(run_guard_started, time.monotonic())
            if not matched:
                return finish(executed, sent=sent, stopped="The screen changed.")
            try:
                self._check_run_admission(admission)
            except _AdmissionStopped as error:
                return finish(executed, sent=sent, stopped=f"Input is no longer permitted: {error.cause}"[:500])
            tap_command = dict(single, action=tap)
            tap_hid_started = time.monotonic()
            try:
                if run_tap is not None:
                    run_tap(tap_command, observed, current)
                else:
                    self.inputs.execute(tap_command, observed)
            except InputNotSent as error:
                dispatch_ms = _elapsed_ms(tap_hid_started, time.monotonic())
                hw_guard_ms, hw_hid_ms = self._adapter_timing(dispatch_ms)
                guard_ms += hw_guard_ms
                hid_ms += hw_hid_ms
                return finish(executed, sent=sent, stopped=f"The charger did not send the tap: {error}"[:500])
            except Exception as error:
                # As for the action: a tap that may have landed is never reported as not sent.
                self._say_uncertain("tap", error)
                return finish(unknown, sent=sent)
            dispatch_ms = _elapsed_ms(tap_hid_started, time.monotonic())
            hw_guard_ms, hw_hid_ms = self._adapter_timing(dispatch_ms)
            guard_ms += hw_guard_ms
            hid_ms += hw_hid_ms
            tap_sent_at = self.clock()
            sent += 1
        return finish(executed, sent=sent)

    def keepalive(self, *, admission=None) -> Dict[str, Any]:
        """Keep the attached phone screen lit while a live remote task waits for a user reply."""
        with self._mutex:
            if admission is not None:
                admission()
            keepalive_fn = getattr(self.inputs, "keepalive", None)
            if not callable(keepalive_fn):
                return {"status": "not_sent"}
            sent = keepalive_fn(admission=admission)
            return {"status": "sent" if sent else "not_sent"}
