"""Cases for the hosted client's sequence runner (firmware/connected/sequences.py).

Run by test_connected_sequences.py against the exported package, under the import names installed chargers
use. Not collected on its own: the hosted client only imports in that layout.
"""
import unittest

from device.supercharger_device.grants import GrantDenied, PhoneUseHold
from device.supercharger_device.runtime import InvalidRequest
from device.supercharger_device.sequences import (INTERRUPTED, NOT_CONFIRMED, NOT_VALID, TURNED, WITHHELD, look_after_ms,
                                                  run_sequence, valid_sequence_payload)

SESSION = {"id": "session-a", "userId": "alice", "mode": "assist"}


def tap(x=195, y=220):
    return {"kind": "tap", "x": x, "y": y, "direction": None, "amount": None, "text": None, "key": None, "milliseconds": None}


def step(n, action=None, delay=0):
    return {"commandId": "command-a:step:{}".format(n), "action": action or tap(195, 500), "delayMs": delay}


class Scripted:
    """A granted runtime whose looks and moves answer from a script."""

    def __init__(self, looks=(), moves=()):
        self.looks, self.moves, self.sent = list(looks), list(moves), []

    def observe(self, session, grant):
        value = self.looks.pop(0) if self.looks else {}
        if isinstance(value, BaseException):
            raise value
        return {"id": "look-{}".format(len(self.sent)), "width": 390, "height": 844, **value}

    def execute(self, value, session, grant):
        self.sent.append(value)
        answer = self.moves.pop(0) if self.moves else {}
        if isinstance(answer, BaseException):
            raise answer
        return {"commandId": value["commandId"], "status": "executed", "message": "sent", **answer}


def chain(runtime, session=SESSION, waits=None, **changes):
    payload = {"command": {"commandId": "command-a", "sessionId": SESSION["id"], "expectedObservationId": "look-0", "action": tap()},
               "width": 390, "height": 844, "steps": [step(1), step(2)], "look": {"afterMs": 0}}
    return run_sequence(runtime, dict(payload, **changes), session, "grant", sleep=(waits if waits is not None else []).append)


class Sequences(unittest.TestCase):
    def test_a_move_its_steps_and_the_look_after_run_in_order_and_answer_once(self):
        runtime, waits = Scripted(), []
        result = chain(runtime, waits=waits, steps=[step(1, delay=300), step(2, delay=150)], look={})
        self.assertEqual((result["commandId"], result["status"], result["steps"]), ("command-a", "executed", {"completed": 2}))
        # Each step went as its own command on a look of its own, after the wait the server named.
        self.assertEqual([(value["commandId"], value["expectedObservationId"]) for value in runtime.sent],
                         [("command-a", "look-0"), ("command-a:step:1", "look-1"), ("command-a:step:2", "look-2")])
        self.assertEqual(waits, [0.3, 0.15, 0.35])
        self.assertEqual(result["next"]["id"], "look-3")
        self.assertIsInstance(result["sequenceMs"], int)

    def test_a_finger_on_the_screen_ends_the_chain_with_what_was_sent_and_the_hold_by_name(self):
        runtime = Scripted(looks=[{}, PhoneUseHold("phone_in_use")])
        self.assertEqual(chain(runtime)["steps"], {"completed": 1, "stopped": "phone_in_use"})
        self.assertEqual(len(runtime.sent), 2)

    def test_a_permission_that_ran_out_mid_chain_is_named_as_that_not_as_an_invalid_step(self):
        expired = "Task permission is expired or outside its allowed lifetime"
        self.assertEqual(chain(Scripted(looks=[{}, GrantDenied(expired)]))["steps"], {"completed": 1, "stopped": expired})
        self.assertEqual(chain(Scripted(moves=[{}, InvalidRequest("x")]))["steps"], {"completed": 0, "stopped": NOT_VALID})

    def test_an_error_after_the_first_move_never_loses_its_receipt_or_says_the_errors_own_words(self):
        result = chain(Scripted(moves=[{}, RuntimeError("typed 4821 into Bank")]))
        self.assertEqual((result["status"], result["steps"]), ("executed", {"completed": 0, "stopped": INTERRUPTED}))
        self.assertNotIn("4821", str(result))

    def test_a_screen_that_turned_or_was_withheld_ends_the_chain_but_a_key_still_leaves_a_withheld_one(self):
        self.assertEqual(chain(Scripted(looks=[{"width": 844, "height": 390}]))["steps"], {"completed": 0, "stopped": TURNED})
        self.assertEqual(chain(Scripted(looks=[{"withheld": "private"}]))["steps"], {"completed": 0, "stopped": WITHHELD})
        home = dict(tap(), kind="key", key="HOME", x=None, y=None)
        self.assertEqual(chain(Scripted(looks=[{"withheld": "private"}]), steps=[step(1, home)])["steps"], {"completed": 1})

    def test_steps_wait_for_a_first_move_that_was_sent_and_a_run_of_taps_the_charger_confirmed(self):
        refused = Scripted(moves=[{"status": "rejected", "message": "Screen changed; capture a fresh observation"}])
        self.assertEqual(chain(refused)["steps"], {"completed": 0, "stopped": "Screen changed; capture a fresh observation"})
        self.assertEqual(len(refused.sent), 1)
        run = {"command": {"commandId": "command-a", "sessionId": SESSION["id"], "expectedObservationId": "look-0", "action": tap(), "then": [tap(), tap()]}}
        self.assertEqual(chain(Scripted(moves=[{"sent": 1}]), **run)["steps"], {"completed": 0, "stopped": NOT_CONFIRMED})
        self.assertEqual(chain(Scripted(moves=[{"sent": 2, "stopped": "The screen changed."}]), **run)["steps"],
                         {"completed": 0, "stopped": "The screen changed."})
        self.assertEqual(chain(Scripted(moves=[{"sent": 2}]), **run)["steps"], {"completed": 2})

    def test_a_last_look_that_fails_is_left_out_for_the_server_to_take(self):
        result = chain(Scripted(looks=[{}, {}, RuntimeError("no frame")]))
        self.assertEqual(result["steps"], {"completed": 2})
        self.assertNotIn("next", result)

    def test_a_lone_move_with_a_look_waits_as_long_as_its_kind_needs(self):
        for kind, expected in (("tap", [0.35]), ("type", [0.15]), ("wait", [])):
            waits = []
            result = run_sequence(Scripted(), {"command": {"commandId": "c", "sessionId": SESSION["id"], "expectedObservationId": "look-0",
                                                           "action": dict(tap(), kind=kind)},
                                              "width": 390, "height": 844, "steps": [], "look": {}}, SESSION, "grant", sleep=waits.append)
            self.assertEqual(waits, expected)
            self.assertNotIn("steps", result)
        self.assertEqual([look_after_ms("tap", "rejected"), look_after_ms("key", "executed")], [0, 350])

    def test_only_a_task_may_send_one_and_never_with_a_saved_or_private_value(self):
        runtime = Scripted()
        with self.assertRaises(GrantDenied):
            chain(runtime, session={"id": "session-b", "userId": "alice", "mode": "explore"})
        for kind in ("type_secret", "type_private"):
            with self.assertRaises(InvalidRequest):
                chain(runtime, steps=[step(1, dict(tap(), kind=kind, x=None, y=None, text="{}"))])
        self.assertEqual(runtime.sent, [])

    def test_only_the_shape_this_charger_runs_is_taken(self):
        good = {"command": {"commandId": "c", "sessionId": "s", "expectedObservationId": "o", "action": tap()}, "width": 390, "height": 844,
                "steps": [step(1)], "look": {"afterMs": 500}}
        self.assertTrue(valid_sequence_payload(good))
        self.assertTrue(valid_sequence_payload({key: value for key, value in good.items() if key != "look"}))
        for wrong in (
            dict(good, steps=[step(n) for n in range(6)]),
            dict(good, steps=[dict(step(1), delayMs=2001)]),
            dict(good, steps=[dict(step(1), extra=True)]),
            dict(good, steps=[dict(step(1), commandId="")]),
            dict(good, look={"afterMs": 3001}),
            dict(good, look={"picture": "inline"}),
            dict(good, width=0),
            dict(good, extra=1),
            {key: value for key, value in good.items() if key != "steps"},
            dict(good, command="tap"),
        ):
            self.assertFalse(valid_sequence_payload(wrong), wrong)
        with self.assertRaises(InvalidRequest):
            run_sequence(Scripted(), dict(good, extra=1), SESSION, "grant")


if __name__ == "__main__":
    unittest.main()
