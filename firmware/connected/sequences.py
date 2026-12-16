"""A move, the steps that follow it and the look after them, run here back to back and answered once.

The server used to ask for each of these as its own command: look, move, look, move, look. Every one of them was
a trip to the server and back, and every look carried a whole picture up with it. Measured on the hosted service,
each extra step of such a chain took 2.5 to 3 seconds that way, almost all of it those trips. A charger that
lists `sequence` makes the same looks and moves itself, with the waits the server names, and sends one answer:
the first move's receipt, how far the steps got, and the last look's screen. This has not been timed on a
charger yet.

Nothing here reaches the phone by a new path. Each look is `GrantedRuntime.observe` and each move is
`GrantedRuntime.execute`, with the session's own permission, so every check a single command gets (the
permission and its lifetime, a finger on the screen, the contract, the screen the move was chosen on, the
receipt kept for its command ID) is made for each one as before.
"""

import time

from .grants import GrantDenied, PhoneUseHold, session_identity
from .runtime import InvalidRequest

MAX_STEPS = 5
MAX_STEP_DELAY_MS = 2_000
MAX_LOOK_AFTER_MS = 3_000

# What a stopped chain says. Fixed sentences: an exception's own words can carry what was typed or seen.
TURNED = 'The screen turned. Look again before continuing.'
WITHHELD = 'That screen was withheld, so no tap or drag can be sent on it.'
NOT_CONFIRMED = 'The charger did not confirm every tap. Look again before continuing.'
NOT_VALID = 'A follow-up step was not valid on the current screen.'
INTERRUPTED = 'A follow-up step could not be run. Look again before continuing.'


def valid_sequence_payload(payload) -> bool:
    """Whether the server's request has the shape this file runs. The command and each step's action are checked
    against the device contract when they are sent (`GrantedRuntime.execute`), not here."""
    if not isinstance(payload, dict) or not {'command', 'width', 'height', 'steps'} <= set(payload) <= {'command', 'width', 'height', 'steps', 'look'}:
        return False
    command, steps, look = payload['command'], payload['steps'], payload.get('look')
    if not isinstance(command, dict) or not isinstance(command.get('sessionId'), str) or not isinstance(command.get('action'), dict):
        return False
    if any(type(payload[side]) is not int or not 1 <= payload[side] <= 100_000 for side in ('width', 'height')):
        return False
    if not isinstance(steps, list) or len(steps) > MAX_STEPS:
        return False
    for step in steps:
        if (not isinstance(step, dict) or set(step) != {'commandId', 'action', 'delayMs'}
                or not isinstance(step['commandId'], str) or not 1 <= len(step['commandId']) <= 256
                or not isinstance(step['action'], dict)
                or type(step['delayMs']) is not int or not 0 <= step['delayMs'] <= MAX_STEP_DELAY_MS):
            return False
    if 'look' in payload and (not isinstance(look, dict) or not set(look) <= {'afterMs'}
                              or ('afterMs' in look and (type(look['afterMs']) is not int or not 0 <= look['afterMs'] <= MAX_LOOK_AFTER_MS))):
        return False
    return True


def look_after_ms(kind, status) -> int:
    """How long after a move the screen is worth looking at, when the server names no wait: a wait has already
    waited, typing took its own time, and a move that was not sent started nothing. The hosted server uses the
    same rule when it waits itself."""
    if status != 'executed' or kind == 'wait':
        return 0
    return 150 if kind == 'type' else 350


def run_sequence(runtime, payload, session, grant, *, sleep=time.sleep, monotonic=time.monotonic) -> dict:
    """Run `payload` (see `valid_sequence_payload`) on `runtime`, a GrantedRuntime, and return the first move's
    receipt with `steps` (when steps were asked for), `next` (when a look was asked for and could be taken) and
    `sequenceMs`.

    The first move's refusals and errors are raised or returned exactly as a lone command's are. After it, nothing
    is raised: a step that cannot run ends the chain with a fixed sentence, so the receipt of what was already
    sent is never lost."""
    if not valid_sequence_payload(payload):
        raise InvalidRequest('Sequence payload is invalid')
    started = monotonic()
    command, steps, look = payload['command'], payload['steps'], payload.get('look')
    # The server's own look between moves is what a look-around session's taps are checked on, so only a task the
    # person asked for may skip it. A saved password or private details are typed alone, never in a chain.
    if session_identity(session)['mode'] != 'assist':
        raise GrantDenied('Only a task can send a sequence')
    if any(action.get('kind') in ('type_secret', 'type_private') for action in (command['action'], *(step['action'] for step in steps))):
        raise InvalidRequest('A sequence cannot type a saved or private value')
    receipt = runtime.execute(command, session, grant)
    result = dict(receipt)
    last_kind, last_status = command['action'].get('kind'), receipt.get('status')
    if steps:
        completed, stopped = 0, None
        run = command.get('then') or []
        if receipt.get('status') != 'executed':
            stopped = receipt.get('message') or INTERRUPTED
        elif receipt.get('stopped') is not None or (run and receipt.get('sent') != len(run)):
            # The first move went out, but the charger stopped its run of taps on a new screen.
            stopped = receipt.get('stopped') or NOT_CONFIRMED
        else:
            for step in steps:
                try:
                    if step['delayMs']:
                        sleep(step['delayMs'] / 1000)
                    screen = runtime.observe(session, grant)
                    if (screen.get('width'), screen.get('height')) != (payload['width'], payload['height']):
                        stopped = TURNED
                        break
                    if screen.get('withheld') and step['action'].get('kind') in ('tap', 'drag'):
                        stopped = WITHHELD
                        break
                    sent = runtime.execute({'commandId': step['commandId'], 'sessionId': command['sessionId'],
                                            'expectedObservationId': screen['id'], 'action': step['action']}, session, grant)
                except PhoneUseHold as error:
                    stopped = str(error)  # one of the fixed holds: phone_in_use, phone_activity_unavailable
                    break
                except GrantDenied as error:
                    # Caught before InvalidRequest, which it is a kind of: the permission ran out or the session
                    # ended mid-chain, and that is not an invalid step. Its message is one of grants.py's fixed reasons.
                    stopped = str(error)
                    break
                except InvalidRequest:
                    stopped = NOT_VALID
                    break
                except Exception:  # noqa: BLE001 - the first receipt must still be answered; the text may be private
                    stopped = INTERRUPTED
                    break
                last_kind, last_status = step['action'].get('kind'), sent.get('status')
                if sent.get('status') != 'executed':
                    stopped = sent.get('message') or INTERRUPTED
                    break
                completed += 1
        result['steps'] = {'completed': completed, **({'stopped': stopped[:500]} if stopped else {})}
    if look is not None:
        try:
            wait = look['afterMs'] if 'afterMs' in look else look_after_ms(last_kind, last_status)
            if wait:
                sleep(wait / 1000)
            result['next'] = runtime.observe(session, grant)
        except Exception:  # noqa: BLE001 - the server looks itself when no screen comes back, and reports why
            pass
    result['sequenceMs'] = max(0, int(round((monotonic() - started) * 1000)))
    return result

