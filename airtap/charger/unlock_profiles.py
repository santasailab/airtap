"""Private empty-entry references promoted only after a verified unlock.

These are phone screens, never passcodes or passcode hashes. Matching preserves
the meaning previously checked by the primary model; it does not recognize UI.
"""
import base64
import hashlib
import io
import json
import logging
import math
from pathlib import Path
import time

from .adapters import Frame
from .screen_comparison import same_screen
from .unlock_timing import replay_timing

PROFILE_TTL_SECONDS = 7 * 86400
MAX_PROFILE_BYTES = 44 * 1024 * 1024
MAX_PIXEL_DELTA = 55  # largest isolated codec change in the recorded capture measurements
LOG = logging.getLogger(__name__)


def _seconds(value, limit):
    return type(value) in (int, float) and 0 <= value <= limit and math.isfinite(value)


def valid_unlock_gesture(gesture, width, height):
    """A completed upward swipe in this reference's native pixels and elapsed seconds."""
    if (not isinstance(gesture, dict) or set(gesture) != {'start', 'end', 'holdSeconds', 'dragSeconds', 'retryAfterSeconds'}):
        return False
    for point in (gesture['start'], gesture['end']):
        if (not isinstance(point, dict) or set(point) != {'x', 'y'}
                or type(point['x']) is not int or not 0 <= point['x'] < width
                or type(point['y']) is not int or not 0 <= point['y'] < height):
            return False
    return (gesture['end']['y'] < gesture['start']['y'] and _seconds(gesture['holdSeconds'], 15)
            and _seconds(gesture['dragSeconds'], 15) and gesture['holdSeconds'] + gesture['dragSeconds'] <= 15
            and (gesture['retryAfterSeconds'] is None or _seconds(gesture['retryAfterSeconds'], 15)))


def valid_entry_evidence(evidence, submission, width=16384, height=16384):
    """Coordinates refer to native pixels of the approved screenshot. Right and bottom are exclusive."""
    if not isinstance(evidence, dict) or set(evidence) != {'field', 'button'}:
        return False
    field = evidence['field']
    if (not isinstance(field, dict) or set(field) != {'left', 'top', 'right', 'bottom'}
            or any(type(n) is not int for n in field.values())
            or not 0 <= field['left'] < field['right'] <= width
            or not 0 <= field['top'] < field['bottom'] <= height):
        return False
    button = evidence['button']
    if submission == 'tap':
        return (isinstance(button, dict) and set(button) == {'x', 'y'}
                and all(type(n) is int for n in button.values())
                and 0 <= button['x'] < width and 0 <= button['y'] < height)
    return submission in ('return', 'auto') and button is None


def unlock_screen_matches(reference, current):
    """Keep the strict whole-screen noise policy and reject high-contrast tiny changes."""
    if not same_screen(reference, current) or reference.image is None or current.image is None:
        return False
    if reference.image == current.image and reference.mime_type == current.mime_type:
        return True
    try:
        import numpy as np
        from PIL import Image
        with Image.open(io.BytesIO(reference.image)) as before, Image.open(io.BytesIO(current.image)) as after:
            delta = np.abs(np.asarray(before.convert('RGB'), dtype=np.int16)
                           - np.asarray(after.convert('RGB'), dtype=np.int16))
            return bool(delta.max() <= MAX_PIXEL_DELTA)
    except Exception:
        return False


class UnlockProfiles:
    """Checks and builds unlock recipes. The backend keeps them (`unlock_recipes`) and hands this owner's to each
    preparation, so a recipe follows its owner to any charger. The charger keeps none."""

    def __init__(self, clock=time.time):
        self.clock = clock

    @staticmethod
    def identity(owner, phone):
        if not isinstance(owner, str) or not owner or not isinstance(phone, str) or not phone:
            return None
        return (hashlib.sha256(owner.encode()).hexdigest(), hashlib.sha256(phone.encode()).hexdigest())

    @staticmethod
    def clear_saved(directory):
        """Recipes this charger once kept on disk: private screenshots nothing reads any more."""
        for old in Path(directory).glob('*.json'):
            try:
                old.unlink()
            except OSError:
                pass

    def parse(self, value, identity):
        """The recipe the backend sent, for this owner and the phone on the cable, or None."""
        try:
            if identity is None or not isinstance(value, dict) or len(json.dumps(value)) > MAX_PROFILE_BYTES:
                raise ValueError('No usable unlock recipe')
            value = dict(value)
            fields = {'v', 'owner', 'phone', 'at', 'method', 'submission', 'frame'}
            version = value['v']
            if type(version) is not int or version not in (1, 2, 3):
                raise ValueError('Unsupported unlock profile version')
            if version >= 2:
                fields.update(('evidence', 'waitSeconds'))
            if version == 3:
                fields.update(('gesture', 'replayTiming'))
            if (set(value) != fields or (value['owner'], value['phone']) != identity
                    or type(value['at']) not in (int, float) or not math.isfinite(value['at'])
                    or not 0 <= self.clock() - value['at'] < PROFILE_TTL_SECONDS
                    or value['method'] not in {'swipe_up', 'home', 'already_ready'}
                    or value['submission'] not in {'auto', 'return', 'tap'}):
                raise ValueError('Unlock profile is invalid or expired')
            frame = value['frame']
            if (not isinstance(frame, dict) or set(frame) != {'width', 'height', 'mimeType', 'image'}
                    or type(frame['width']) is not int or type(frame['height']) is not int
                    or not 0 < frame['width'] <= 16384 or not 0 < frame['height'] <= 16384
                    or frame['mimeType'] not in {'image/png', 'image/jpeg'}):
                raise ValueError('Unlock profile frame is invalid')
            image = base64.b64decode(frame['image'], validate=True)
            if not 0 < len(image) <= 32 * 1024 * 1024:
                raise ValueError('Unlock profile frame is invalid')
            evidence, wait = value.get('evidence'), value.get('waitSeconds')
            if ((evidence is not None or value['submission'] == 'tap')
                    and not valid_entry_evidence(evidence, value['submission'], frame['width'], frame['height'])):
                raise ValueError('Unlock profile entry evidence is invalid')
            if wait is not None and not _seconds(wait, 120):
                raise ValueError('Unlock profile timing is invalid')
            gesture = value.get('gesture')
            if version == 3 and (value['method'] != 'swipe_up' or evidence is None
                                 or not valid_unlock_gesture(gesture, frame['width'], frame['height'])):
                raise ValueError('Unlock profile swipe measurements are invalid')
            if version == 3:
                # Recorded policy is diagnostic. Resolve it for this firmware from the observed
                # gesture on load so an old default cannot control a future release.
                value['replayTiming'] = replay_timing(gesture, wait)
            value['frame'] = Frame(frame['width'], frame['height'], image=image, mime_type=frame['mimeType'],
                                   unlock_wait_seconds=wait, unlock_gesture=gesture)
            return value
        except (ValueError, TypeError, KeyError):
            return None

    def build(self, identity, frame, method, submission, evidence=None):
        """The recipe a verified unlock teaches, for the backend to keep, or None."""
        try:
            if identity is None or not unlock_screen_matches(frame, frame):
                return None
            if method not in ('swipe_up', 'home', 'already_ready') or submission not in ('auto', 'return', 'tap'):
                return None
            if frame.unlock_wait_seconds is not None and not _seconds(frame.unlock_wait_seconds, 120):
                return None
            if ((evidence is not None or submission == 'tap')
                    and not valid_entry_evidence(evidence, submission, frame.width, frame.height)):
                return None
            value = dict(v=2, evidence=evidence, waitSeconds=frame.unlock_wait_seconds, owner=identity[0], phone=identity[1], at=self.clock(), method=method,
                submission=submission, frame=dict(width=frame.width, height=frame.height,
                    mimeType=frame.mime_type, image=base64.b64encode(frame.image).decode('ascii')))
            gesture = frame.unlock_gesture if method == 'swipe_up' and evidence is not None else None
            timing = replay_timing(None, frame.unlock_wait_seconds)
            if gesture is not None:
                if not valid_unlock_gesture(gesture, frame.width, frame.height):
                    return None
                timing = replay_timing(gesture, frame.unlock_wait_seconds)
                value.update(v=3, gesture=gesture, replayTiming=timing)
            LOG.info('Phone unlock verified recipe %s', json.dumps(dict(version=value['v'], method=method,
                     submission=submission, width=frame.width, height=frame.height, gesture=gesture,
                     waitSeconds=frame.unlock_wait_seconds, replayTiming=timing), separators=(',', ':')))
            return value
        except (ValueError, TypeError):
            return None
