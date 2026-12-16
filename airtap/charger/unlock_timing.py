"""Timing used to recognize a learned phone opening and to describe the confirmed recipe."""

UNLOCK_STILL_SECONDS = .5
UNLOCK_OPEN_WAIT_SECONDS = 5.
UNLOCK_FRAME_WAIT_SECONDS = 2.
UNLOCK_OPEN_CHECK_SECONDS = 2.


def retry_watch_seconds(gesture, entry_wait, *, default_wait=UNLOCK_OPEN_WAIT_SECONDS, grace=UNLOCK_FRAME_WAIT_SECONDS):
    if gesture is not None and gesture['retryAfterSeconds'] is not None:
        return gesture['retryAfterSeconds']
    return (entry_wait or default_wait) + grace


def replay_timing(gesture, entry_wait):
    observed_retry = gesture is not None and gesture['retryAfterSeconds'] is not None
    return {
        'retryWatchSeconds': retry_watch_seconds(gesture, entry_wait),
        'retryWatchSource': 'observed_retry' if observed_retry else (
            'observed_entry_plus_grace' if entry_wait else 'preset_entry_plus_grace'),
        'entryGraceSeconds': UNLOCK_FRAME_WAIT_SECONDS,
        'stableBeforeTypingSeconds': UNLOCK_STILL_SECONDS,
        'stableBeforeTypingSource': 'preset',
        'coldOpeningCheckSeconds': UNLOCK_OPEN_CHECK_SECONDS,
    }
