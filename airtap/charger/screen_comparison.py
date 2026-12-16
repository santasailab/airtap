"""Compare native screen pixels without treating codec noise as a new UI.

This is a bounded native-pixel noise policy. It compares to the original
observation without resizing; it does not identify the semantic meaning of a control.
Pillow and NumPy are loaded only for image comparisons; the text simulator does
not require the hardware dependencies.
"""

import io
import os
import warnings

from .adapters import Frame


COMPARISON_VERSION = "native-pixels-v4"
MAX_IMAGE_BYTES = 32 * 1024 * 1024
MAX_IMAGE_PIXELS = 16 * 1024 * 1024
# With AssistiveTouch on (needed for taps), the phone keeps re-encoding a still screen. Measured on a still
# Home Screen: whole 4x4 codec blocks shift by up to 13 levels and single pixels by up to 55, but
# the signed mean of any 8x8 block moves at most 5 and its mean absolute change at most 6. The smallest
# visible change in the generated screens (a one-pixel layout shift) moves some 8x8 block's signed mean by 26.
# A glyph that becomes another inside one block can cancel out in the signed mean, so the absolute mean is
# bounded too: one changed digit in a tiny 1-pixel font reaches 13. Changes of a few levels that no person
# could see are below the phone's own noise and are not detectable.
BLOCK = 8
MAX_BLOCK_MEAN_DELTA = 12.0
MAX_BLOCK_ABSOLUTE_DELTA = 10.0
# Before an input, at most this share of the screen's 8x8 blocks may have changed anywhere,
MAX_CHANGED_FRACTION = 0.2
# and at most this share inside the input's own area. Animated backgrounds (Weather's sky) move a few blocks there
# (0.1% measured); a popup, dimming, a new label or a shifted layout under the finger moves far more.
MAX_AREA_CHANGED_FRACTION = 0.01
# Task taps on an unsettled screen also check its top navigation area.
HEADER_FRACTION = 0.15
# Tap-run steady-screen check, the same as the AirTap service's:
# downscale to 48x104 grayscale and count pixels whose brightness moved by more than 40/255.
# Selection tints (such as Sudoku.com's ~23-level row/column/box highlight) stay below 40 while
# popups, sheets, keyboards, and new pages move far more than 20% of pixels.
TAP_RUN_WIDTH = 48
TAP_RUN_HEIGHT = 104
TAP_RUN_PIXEL_DELTA = 40
TAP_RUN_MAX_CHANGED_FRACTION = 0.2
FORMATS = {"image/png": "PNG", "image/jpeg": "JPEG"}


def screen_check_applies(mode: str) -> bool:
    """Local MCP and connected tasks share the same optional pre-input pixel check.

    Only the legacy explore mode can skip a tasks-only check. Unknown settings keep it on.
    Observation IDs, age, phone binding and the checks between taps in a run are independent.
    """
    setting = os.environ.get("AIRTAP_SCREEN_GUARD", "off").strip().lower()
    return setting != "off" and not (setting == "tasks" and mode == "explore")


def _same_alpha(first_alpha, second_alpha) -> bool:
    if first_alpha is None and second_alpha is None:
        return True
    if first_alpha is None:
        return second_alpha.count(255) == len(second_alpha)
    if second_alpha is None:
        return first_alpha.count(255) == len(first_alpha)
    return first_alpha == second_alpha


def _decode(frame, np, Image, region=None):
    if (frame.mime_type not in FORMATS or not isinstance(frame.image, bytes)
            or not 0 < len(frame.image) <= MAX_IMAGE_BYTES
            or type(frame.width) is not int or type(frame.height) is not int
            or not 0 < frame.width <= 16384 or not 0 < frame.height <= 16384
            or frame.width * frame.height > MAX_IMAGE_PIXELS):
        return None
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(frame.image)) as image:
            if (image.format != FORMATS[frame.mime_type]
                    or image.size != (frame.width, frame.height)
                    or getattr(image, "n_frames", 1) != 1
                    or image.mode not in {"RGB", "RGBA"}
                    or image.getexif().get(274, 1) != 1):
                return None
            profile = tuple(image.info.get(key) for key in ("icc_profile", "gamma", "srgb"))
            image.load()
            if region is not None:
                image = image.crop(region)
            if image.mode == "RGB":
                # RGB is already opaque; avoid allocating a multi-megabyte 0xff buffer per compare.
                alpha = None
                rgb = np.asarray(image, dtype=np.int16)
            else:
                alpha = image.getchannel("A").tobytes()
                rgb = np.asarray(image.convert("RGB"), dtype=np.int16)
            return rgb, alpha, profile


def _decode_luma(frame, np, Image, size):
    """Validate the image and read a small grayscale comparison grid."""
    if (frame.mime_type not in FORMATS or not isinstance(frame.image, bytes)
            or not 0 < len(frame.image) <= MAX_IMAGE_BYTES
            or type(frame.width) is not int or type(frame.height) is not int
            or not 0 < frame.width <= 16384 or not 0 < frame.height <= 16384
            or frame.width * frame.height > MAX_IMAGE_PIXELS):
        return None
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(frame.image)) as image:
            if (image.format != FORMATS[frame.mime_type]
                    or image.size != (frame.width, frame.height)
                    or getattr(image, "n_frames", 1) != 1
                    or image.mode not in {"RGB", "RGBA"}
                    or image.getexif().get(274, 1) != 1):
                return None
            if image.format == "JPEG":
                # Let libjpeg decode luminance at reduced DCT scale before loading pixels.
                image.draft("L", size)
            image.load()
            resample = getattr(Image, "Resampling", Image).BILINEAR
            gray = image.convert("L").resize(size, resample)
            return np.asarray(gray, dtype=np.int16)


class SettleSample:
    """Cached luma for observation and wait only. Input still uses native RGB."""

    def __init__(self, frame: Frame, previous=None):
        self.frame = frame
        self.pixels = None
        if (previous is not None
                and (frame.width, frame.height, frame.mime_type, frame.image)
                == (previous.frame.width, previous.frame.height, previous.frame.mime_type, previous.frame.image)):
            self.pixels = previous.pixels
            return
        try:
            import numpy as np
            from PIL import Image
            self.pixels = _decode_luma(frame, np, Image, (120, 260))
        except Exception:
            pass

    def changes(self, other):
        """Changed pixels in the status bar and in the body, or None for incompatible frames."""
        if (self.pixels is None or other.pixels is None
                or (self.frame.width, self.frame.height, self.frame.text, self.frame.attachment_id)
                != (other.frame.width, other.frame.height, other.frame.text, other.frame.attachment_id)):
            return None
        if self.pixels is other.pixels:
            return 0, 0
        import numpy as np
        changed = np.abs(self.pixels - other.pixels) > TAP_RUN_PIXEL_DELTA
        # A status bar is only masked on an upright phone.
        status_rows = int(changed.shape[0] * 0.06) if self.frame.height > self.frame.width else 0
        return int(changed[:status_rows].sum()), int(changed[status_rows:].sum())


class TapRunReference:
    """Cached 48x104 grayscale start frame for a tap run, matching the AirTap service's check."""

    def __init__(self, frame: Frame) -> None:
        self.width = frame.width
        self.height = frame.height
        self.text = frame.text
        self.attachment_id = frame.attachment_id
        self.has_image = frame.image is not None
        self._image = frame.image
        self._mime_type = frame.mime_type
        self._luma = None
        if self.has_image:
            try:
                import numpy as np
                from PIL import Image
                self._luma = _decode_luma(frame, np, Image, (TAP_RUN_WIDTH, TAP_RUN_HEIGHT))
            except Exception:
                self._luma = None

    @property
    def valid(self) -> bool:
        return not self.has_image or self._luma is not None

    def changed_fraction(self, current: Frame):
        """Fraction of 48x104 grayscale pixels differing by > TAP_RUN_PIXEL_DELTA, or None if incomparable."""
        if (current.attachment_id != self.attachment_id
                or (current.width, current.height, current.text) != (self.width, self.height, self.text)):
            return None
        if not self.has_image:
            return 0.0 if current.image is None else None
        if current.image is None or self._luma is None:
            return None
        if current.image == self._image and current.mime_type == self._mime_type:
            return 0.0
        try:
            import numpy as np
            from PIL import Image
            fresh = _decode_luma(current, np, Image, (TAP_RUN_WIDTH, TAP_RUN_HEIGHT))
            if fresh is None or fresh.shape != self._luma.shape:
                return None
            return float((np.abs(fresh - self._luma) > TAP_RUN_PIXEL_DELTA).mean())
        except Exception:
            return None

    def matches(self, current: Frame) -> bool:
        changed = self.changed_fraction(current)
        return changed is not None and changed <= TAP_RUN_MAX_CHANGED_FRACTION


def _changed_fraction(before, after, np):
    """Share of whole 8x8 blocks (top-left grid) whose change exceeds the noise limits."""
    delta = (after - before).astype(np.float32)
    h, w = delta.shape[0] // BLOCK * BLOCK, delta.shape[1] // BLOCK * BLOCK
    if not h or not w:
        return 0.0 if not delta.any() else 1.0
    blocks = delta[:h, :w].reshape(h // BLOCK, BLOCK, w // BLOCK, BLOCK, 3)
    changed = ((np.abs(blocks.mean(axis=(1, 3))).max(axis=2) > MAX_BLOCK_MEAN_DELTA)
               | (np.abs(blocks).mean(axis=(1, 3, 4)) > MAX_BLOCK_ABSOLUTE_DELTA))
    return float(changed.mean())


def _within_noise_budget(before, after, np):
    """Signed and absolute mean change over every whole 8x8 block. Three grids: anchored top-left, anchored
    bottom-right (so edge pixels sit in whole blocks too) and offset by half a block (so a change split
    across block edges is seen whole)."""
    delta = (after - before).astype(np.float32)  # signed: codec noise cancels, a real change does not
    height, width = delta.shape[:2]
    if height < BLOCK or width < BLOCK:
        return not delta.any()
    half = BLOCK // 2
    rows, columns = height // BLOCK * BLOCK, width // BLOCK * BLOCK
    for top, left in ((0, 0), (height - rows, width - columns), (half, half)):
        h, w = (height - top) // BLOCK * BLOCK, (width - left) // BLOCK * BLOCK
        blocks = delta[top:top + h, left:left + w].reshape(h // BLOCK, BLOCK, w // BLOCK, BLOCK, 3)
        if (float(np.abs(blocks.mean(axis=(1, 3))).max()) > MAX_BLOCK_MEAN_DELTA
                or float(np.abs(blocks).mean(axis=(1, 3, 4)).max()) > MAX_BLOCK_ABSOLUTE_DELTA):
            return False
    return True


def screen_patch(frame, region):
    """Read native RGB pixels of a small, in-bounds part of a verified image."""
    import numpy as np
    from PIL import Image

    left, top, right, bottom = region
    if not (0 <= left < right <= frame.width and 0 <= top < bottom <= frame.height):
        return None
    try:
        decoded = _decode(frame, np, Image, region)
        return decoded[0] if decoded is not None else None
    except (OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        return None


def distinctive_patch(pixels):
    # A uniform area of wallpaper can also be present on another screen.
    import numpy as np

    return pixels is not None and np.ptp(pixels, axis=(0, 1)).max() >= 32


def same_patch(before, after):
    if before is None or after is None or before.shape != after.shape:
        return False
    import numpy as np

    # Keep even one high-contrast filled dot. Up to 55 levels of isolated
    # codec noise have been measured on a still phone (see unlock_profiles).
    return bool(np.abs(after - before).max() <= 55 and _within_noise_budget(before, after, np))


def entered_field_changed(empty, current):
    """Characters may fill the input; a wholesale replacement of the field is not the same form."""
    import numpy as np

    if same_patch(empty, current):
        return False
    visible = np.abs(empty - current).max(axis=2) > MAX_BLOCK_MEAN_DELTA
    return 0 < visible.mean() <= .25


def same_button_label(before, after):
    """Match the label's strokes even if iOS brightened the formerly disabled button."""
    import numpy as np

    if not distinctive_patch(before) or not distinctive_patch(after) or before.shape != after.shape:
        return False
    if same_patch(before, after):
        return True
    if min(before.shape[:2]) < 3:
        return False
    def centered_luminance(pixels):
        gray = pixels @ np.array([.299, .587, .114])
        # JPEG ringing changes with glyph contrast. A one-pixel smoothing
        # radius removes that variation while preserving the label's strokes.
        smoothed = (4 * gray[1:-1, 1:-1] + gray[:-2, 1:-1] + gray[2:, 1:-1]
                    + gray[1:-1, :-2] + gray[1:-1, 2:]) / 8
        return smoothed - smoothed.mean()
    source, current = centered_luminance(before), centered_luminance(after)
    norm = np.linalg.norm(source) * np.linalg.norm(current)
    return bool(norm > 0 and (source * current).sum() / norm >= .99)


def same_screen(before: Frame, after: Frame) -> bool:
    """Fail closed unless both frames fit the versioned native-pixel noise policy."""
    return _compare(before, after, None, whole=True)


def same_target(before: Frame, after: Frame, region=None, *, animated_gesture=False, navigation_only=False) -> bool:
    """Whether an input chosen on `before` still acts on the same thing in `after`.

    At most MAX_AREA_CHANGED_FRACTION of the 8x8 blocks in `region` (left, top, right, bottom), where the input
    lands, and at most MAX_CHANGED_FRACTION of the whole screen's may have changed: a new screen, a dialog,
    dimming or a keyboard is refused, while a moving map, an animated sky, a clock or a blinking text cursor
    is not. For an unsettled observation, compare every row around the tap or drag instead. Tasks also require
    the page header to match. Without a region (typing, keys) only the whole-screen fraction is checked."""
    return _compare(before, after, region, whole=False, animated_gesture=animated_gesture, navigation_only=navigation_only)


def _compare(before, after, region, whole, *, animated_gesture=False, navigation_only=False):
    if (before.width, before.height, before.text) != (after.width, after.height, after.text):
        return False
    if before.image is None or after.image is None:
        return before.image is None and after.image is None
    try:
        import numpy as np
        from PIL import Image

        first = _decode(before, np, Image)
        if first is None:
            return False
        if before.image == after.image and before.mime_type == after.mime_type:
            return True
        second = _decode(after, np, Image)
        if second is None or first[2] != second[2] or not _same_alpha(first[1], second[1]):
            return False
        if whole:
            return _within_noise_budget(first[0], second[0], np)
        if region is not None:
            left, top, right, bottom = region
            if not (0 <= left < right <= before.width and 0 <= top < bottom <= before.height):
                return False
            if animated_gesture:
                # A stable button may now belong to a differently labelled item. Check all blocks in
                # the row, so a changed name or price across the screen is not averaged away.
                if not _within_noise_budget(first[0][top:bottom], second[0][top:bottom], np):
                    return False
                if navigation_only:
                    return True
                header = max(1, int(before.height * HEADER_FRACTION))
                return _within_noise_budget(first[0][:header], second[0][:header], np)
            if _changed_fraction(first[0][top:bottom, left:right], second[0][top:bottom, left:right], np) > MAX_AREA_CHANGED_FRACTION:
                return False
        return _changed_fraction(first[0], second[0], np) <= MAX_CHANGED_FRACTION
    except Exception:
        # Missing decoders, malformed data, and unsupported image modes never
        # grant input. Text-only operation still works without these imports.
        return False


# Typed details are small: compare on a finer grid than a tap run's.
TYPED_GRID = (180, 390)
TYPED_PIXEL_DELTA = 40
# Typing changed fewer grid pixels than this: nothing legible was drawn, so nothing can still show.
TYPED_PIXELS_MOST_ABSENT = 4
# What share of the pixels typing changed must still look as typed for the details to count as shown.
TYPED_STILL_SHOWN = 0.4


def typed_still_shown(before: Frame, typed: Frame, current: Frame) -> bool:
    """Whether what was typed between `before` (the empty form) and `typed` (the filled one) still shows in `current`.

    Only the pixels typing changed are looked at, so a new screen of the same white lets them go and a dimmed one,
    such as an alert over the form, does not: dark text stays dark under the dimming. Anything that cannot be
    compared counts as shown, so the charger keeps holding the screen back."""
    if any(frame.image is None for frame in (before, typed, current)) or len({(f.width, f.height) for f in (before, typed, current)}) != 1:
        return True
    try:
        import numpy as np
        from PIL import Image
        grids = [_decode_luma(frame, np, Image, TYPED_GRID) for frame in (before, typed, current)]
        if any(grid is None for grid in grids):
            return True
        empty, filled, now = (grid.astype(np.int16) for grid in grids)
        drawn = np.abs(filled - empty) > TYPED_PIXEL_DELTA
        if int(drawn.sum()) < TYPED_PIXELS_MOST_ABSENT:
            return False
        same = np.abs(now - filled) <= TYPED_PIXEL_DELTA
        return float(same[drawn].mean()) >= TYPED_STILL_SHOWN
    except Exception:
        return True
