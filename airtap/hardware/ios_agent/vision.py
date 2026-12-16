"""Small image helpers on mirrored frames: diffs, pointer blobs, scroll shift."""
from __future__ import annotations

import io
from collections import deque

import numpy as np
from PIL import Image


def gray(src) -> np.ndarray:
    """int16 grayscale array from a Frame, JPEG/PNG bytes, or a PIL image."""
    if hasattr(src, "jpeg"):
        src = src.jpeg
    if isinstance(src, (bytes, bytearray)):
        src = Image.open(io.BytesIO(src))
    return np.asarray(src.convert("L"), dtype=np.int16)


def changed_fraction(a: np.ndarray, b: np.ndarray, thr: int = 25, region=None) -> float:
    """Fraction of pixels whose brightness differs by more than thr."""
    if region:
        x0, y0, x1, y1 = region
        a, b = a[y0:y1, x0:x1], b[y0:y1, x0:x1]
    return float((np.abs(a - b) > thr).mean())


def blobs(mask: np.ndarray, min_area: int = 80, max_area: int = 900):
    """Connected components of a boolean mask (4-connectivity, small windows only).

    Returns [{'cx','cy','area','x0','y0','x1','y1'}] for components within the
    area bounds. Pure Python flood fill: only call on windows of ~100x100.
    """
    h, w = mask.shape
    seen = np.zeros_like(mask, dtype=bool)
    out = []
    for sy, sx in zip(*np.nonzero(mask)):
        if seen[sy, sx]:
            continue
        q = deque([(sy, sx)])
        seen[sy, sx] = True
        pts = []
        while q:
            y, x = q.popleft()
            pts.append((y, x))
            for ny, nx in ((y + 1, x), (y - 1, x), (y, x + 1), (y, x - 1)):
                if 0 <= ny < h and 0 <= nx < w and mask[ny, nx] and not seen[ny, nx]:
                    seen[ny, nx] = True
                    q.append((ny, nx))
        if min_area <= len(pts) <= max_area:
            ys = np.array([p[0] for p in pts])
            xs = np.array([p[1] for p in pts])
            out.append({"cx": float(xs.mean()), "cy": float(ys.mean()), "area": len(pts),
                        "x0": int(xs.min()), "x1": int(xs.max()), "y0": int(ys.min()), "y1": int(ys.max())})
    return out


DISC_PX = 22  # pointer disc diameter in a 498 px short-side frame
DISC_MIN_SCORE = 5.0  # mean |diff| over a disc-sized window needed to count as the disc
DIFF_CLIP = 40.0  # cap per-pixel differences so bright edges do not dominate


def _box_mean(a: np.ndarray, k: int) -> np.ndarray:
    """Mean of every k x k window (integral image); out[y, x] is the window whose top-left is (y, x)."""
    ii = np.zeros((a.shape[0] + 1, a.shape[1] + 1))
    ii[1:, 1:] = a.cumsum(0).cumsum(1)
    return (ii[k:, k:] - ii[:-k, k:] - ii[k:, :-k] + ii[:-k, :-k]) / (k * k)


def _centroid(d: np.ndarray, cx: float, cy: float, k: int) -> tuple:
    """Centre of the disc of diameter ~k in difference image d, starting from a rough position.

    The box-filter peak can sit anywhere inside a disc whose contrast is uneven (a translucent pointer over a
    busy wallpaper), by up to a third of its diameter. So: weighted centroid in a window a little larger than
    the disc, re-centred a few times until it stops moving.
    """
    r = int(0.65 * k) + 2
    h, w = d.shape
    for _ in range(4):
        x0, y0 = int(max(0, cx - r)), int(max(0, cy - r))
        x1, y1 = int(min(w, cx + r)), int(min(h, cy + r))
        win = d[y0:y1, x0:x1]
        if win.size == 0:
            break
        m = win - np.median(win)
        m[m < 0] = 0
        if m.sum() <= 0:
            break
        yy, xx = np.mgrid[:win.shape[0], :win.shape[1]]
        nx, ny = float(x0 + (m * xx).sum() / m.sum()), float(y0 + (m * yy).sum() / m.sum())
        moved = abs(nx - cx) + abs(ny - cy)
        cx, cy = nx, ny
        if moved < 0.5:
            break
    return (cx, cy)


def pointer_pair(f0: np.ndarray, f1: np.ndarray, near_a, near_b, window: int = 70, thr: int = 15,
                 disc: float | None = None, again: tuple | None = None):
    """Find the pointer disc at A (in f0) and at B (in f1) from their difference.

    The disc is the only thing that moved between the frames, so |f1-f0| shows
    it twice. The disc is a translucent grey circle, so over mid-grey content
    the difference is faint but spread over the whole disc: a disc-sized box
    filter (matched filter) integrates that, where a per-pixel threshold only
    sees slivers. near_a -> near_b gives the expected direction of the move;
    the two strongest responses are assigned by that direction (not by which
    is nearest, since the whole move may be off by more than the step).
    Returns (a, b) as (x, y) or None for whichever was not found. `thr` is
    kept for compatibility and ignored.

    `again` = (f2, f3): the same move repeated (pointer at A in f2, at B in f3). Only changes with the same sign
    in both repetitions count, so a moving background (an animated sky, a video), which changes differently each
    time, drops out while the pointer stays.
    """
    h, w = f0.shape
    k = max(8, round(disc or DISC_PX * min(h, w) / 498))  # `disc`: this phone's pointer diameter (its size is a setting)
    x0 = int(max(0, min(near_a[0], near_b[0]) - window))
    x1 = int(min(w, max(near_a[0], near_b[0]) + window))
    y0 = int(max(0, min(near_a[1], near_b[1]) - window))
    y1 = int(min(h, max(near_a[1], near_b[1]) + window))
    if x1 - x0 <= k or y1 - y0 <= k:
        return None, None
    d = f1[y0:y1, x0:x1].astype(np.float32) - f0[y0:y1, x0:x1].astype(np.float32)
    if again is not None:
        d2 = again[1][y0:y1, x0:x1].astype(np.float32) - again[0][y0:y1, x0:x1].astype(np.float32)
        d = np.sqrt(np.clip(d * d2, 0, None))
    d = np.minimum(np.abs(d), DIFF_CLIP)
    score = _box_mean(d, k)
    peaks = []
    for _ in range(2):
        iy, ix = np.unravel_index(score.argmax(), score.shape)
        s = float(score[iy, ix])
        if s < DISC_MIN_SCORE:
            break
        peaks.append((ix + k / 2, iy + k / 2, s))
        yy, xx = np.mgrid[:score.shape[0], :score.shape[1]]
        score[(xx - ix) ** 2 + (yy - iy) ** 2 < (k * 0.7) ** 2] = -1  # blank this disc
    if not peaks:
        return None, None
    vx, vy = near_b[0] - near_a[0], near_b[1] - near_a[1]
    vlen = (vx * vx + vy * vy) ** 0.5 or 1.0
    if len(peaks) == 1:
        p = _centroid(d, peaks[0][0], peaks[0][1], k)
        p = (float(p[0] + x0), float(p[1] + y0))
        # one disc only (the other may be faded out or off-window): trust it as B
        # only if it is near where B was expected
        near = (p[0] - near_b[0]) ** 2 + (p[1] - near_b[1]) ** 2 <= (window * 1.2) ** 2
        return None, (p if near else None)
    p1, p2 = peaks
    proj = lambda p: (p[0] * vx + p[1] * vy) / vlen  # noqa: E731
    sep = proj(p2) - proj(p1)
    if abs(sep) < 0.4 * vlen or abs(sep) > 1.7 * vlen:
        return None, None  # not a before/after pair of the same move
    a_pk, b_pk = (p1, p2) if sep > 0 else (p2, p1)
    a = _centroid(d, a_pk[0], a_pk[1], k)
    b = _centroid(d, b_pk[0], b_pk[1], k)
    return (float(a[0] + x0), float(a[1] + y0)), (float(b[0] + x0), float(b[1] + y0))


def moved_discs(f0: np.ndarray, f1: np.ndarray, min_score: float = 8.0, n: int = 2,
                disc: float | None = None) -> list:
    """Where the pointer disc was and is, anywhere on the screen, from two frames around one move.

    Unlike pointer_pair this needs no idea of where the pointer is (used for calibration and recovery).
    Works at half resolution with a disc-sized box filter. Returns up to n (x, y, score), strongest first.
    """
    h, w = f0.shape
    k = max(4, round((disc or DISC_PX * min(h, w) / 498) / 2))
    d = np.minimum(np.abs(f1[::2, ::2].astype(np.float32) - f0[::2, ::2].astype(np.float32)), DIFF_CLIP)
    if d.shape[0] <= k or d.shape[1] <= k:
        return []
    score = _box_mean(d, k)
    out = []
    for _ in range(n):
        iy, ix = np.unravel_index(score.argmax(), score.shape)
        s = float(score[iy, ix])
        if s < min_score:
            break
        out.append(((ix + k / 2) * 2.0, (iy + k / 2) * 2.0, s))
        score[max(0, iy - k):iy + k, max(0, ix - k):ix + k] = -1
    if out:
        full = np.minimum(np.abs(f1.astype(np.float32) - f0.astype(np.float32)), DIFF_CLIP)
        out = [(*_centroid(full, x, y, 2 * k), s) for x, y, s in out]
    return out


def disc_diameter(f0: np.ndarray, f1: np.ndarray, cx: float, cy: float, max_d: float) -> float | None:
    """Diameter of the pointer disc centred near (cx, cy) in |f1 - f0| (it is there in one frame only).

    The pointer's size is a user setting (and differs between iOS versions), so it is measured, not assumed.
    """
    r = int(max_d)
    x0, y0 = int(max(0, cx - r)), int(max(0, cy - r))
    d = np.abs(f1[y0:int(cy + r), x0:int(cx + r)].astype(np.float32) - f0[y0:int(cy + r), x0:int(cx + r)].astype(np.float32))
    if d.size == 0 or d.max() < 8:
        return None
    mask = d > max(6.0, 0.4 * float(np.percentile(d, 99)))
    ys, xs = np.nonzero(mask)
    if len(xs) < 30:
        return None
    # width and height of the changed blob; a disc has both equal, so take the smaller (ignores a stray edge)
    wx = float(np.percentile(xs, 98) - np.percentile(xs, 2))
    wy = float(np.percentile(ys, 98) - np.percentile(ys, 2))
    dia = min(wx, wy)
    return dia if 6 <= dia <= max_d * 1.5 else None


def vertical_shift(a: np.ndarray, b: np.ndarray, y0: int, y1: int, max_shift: int = 700) -> tuple:
    """How many px the content in rows y0..y1 moved up between frame a and b.

    Positive = content moved up (i.e. the page scrolled down). Returns
    (shift, quality) where quality is the match error relative to no-shift.
    """
    ca = a[y0:y1].astype(np.float32)
    cb = b[y0:y1].astype(np.float32)
    # Compare row profiles over a central column band: cheap and robust.
    w = ca.shape[1]
    ca, cb = ca[:, w // 8: -w // 8], cb[:, w // 8: -w // 8]
    best, best_err = 0, float("inf")
    base_err = float(np.abs(ca - cb).mean())
    n = ca.shape[0]
    for s in range(-max_shift, max_shift + 1):
        if abs(s) >= n - 40:
            continue
        # content at row r in a appears at row r - s in b
        if s >= 0:
            ra, rb = ca[s:], cb[: n - s]
        else:
            ra, rb = ca[: n + s], cb[-s:]
        err = float(np.abs(ra - rb).mean())
        if err < best_err:
            best, best_err = s, err
    return best, (best_err / base_err if base_err else 1.0)


def to_png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()
