import json
import tempfile
import unittest
from pathlib import Path

from airtap.charger.adapters import UnlockEntryChanged
from airtap.charger.local_unlock import LocalUnlock, PasscodeStore, RecipeStore, phone_locked, seal
from airtap.charger.private_mcp import LocalPhone, Session
from airtap.charger.unlock import UnlockKey

SCREEN = {"width": 1179, "height": 2556, "image": {"mimeType": "image/jpeg", "dataBase64": "AAAA"}}
ENTRY = {"field": {"left": 100, "top": 900, "right": 1079, "bottom": 1000}, "submission": "auto"}


class FakeInputs:
    def prepare_unlock(self, method):  # only checked for; the runtime fake below does the work
        raise AssertionError()


class FakeRuntime:
    """DeviceRuntime's unlock steps as LocalUnlock calls them."""

    def __init__(self):
        self.inputs = FakeInputs()
        self.prepared, self.typed, self.recipes_given = [], [], []
        self.known = None
        self.changes = 0  # how many commits find the screen changed
        self.locked = True  # what the phone itself answers; None when it gives no answer
        self.opens = True  # whether a typed passcode opens it

    def keepalive(self):
        pass

    def prepare_unlock(self, method, binding, *, entry_evidence=False, recipe=None):
        self.prepared.append((method, binding))
        self.recipes_given.append(recipe)
        result = {"referenceId": "ref-%d" % len(self.prepared), "observation": SCREEN}
        if recipe is not None and self.known:
            result["knownEntry"] = {"submission": self.known}
        return result

    def commit_unlock(self, passcode, reference_id, binding, submission, *, evidence=None):
        if self.changes:
            self.changes -= 1
            raise UnlockEntryChanged()
        self.typed.append((passcode, submission, evidence))
        if self.opens:
            self.locked = False
        return True

    def confirm_unlock(self, reference_id, binding):
        self.known = "auto"
        return {"learned": reference_id}


class Unlocking(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.state = Path(self.folder.name)
        self.runtime = FakeRuntime()
        self.passcodes, self.recipes = PasscodeStore(self.state), RecipeStore(self.state)
        self.readied = []
        self.unlock = LocalUnlock(self.runtime, self.passcodes, self.recipes, ready=lambda: self.readied.append(1),
                                  attachment=lambda: "usb-1", locked=lambda: self.runtime.locked,
                                  sleep=lambda seconds: None)

    def tearDown(self):
        self.folder.cleanup()

    def test_the_passcode_is_kept_sealed_and_private(self):
        self.passcodes.save("482913")
        raw = (self.state / "passcode.json").read_text()
        self.assertNotIn("482913", raw)
        self.assertEqual((self.state / "passcode.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.state / "unlock-key").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.passcodes.open(), "482913")
        self.passcodes.forget()
        self.assertFalse(self.passcodes.saved())

    def test_another_phone_and_an_unpaired_pi_cannot_use_saved_unlock_data(self):
        from airtap.charger.unlock import UnlockUnavailable
        # A previous release stored the raw sealed payload without a phone binding.
        key = UnlockKey(self.state / "unlock-key")
        self.passcodes.path.write_text(json.dumps(seal("482913", key.public)))
        self.recipes.path.write_text(json.dumps({"old": 1}))
        first = PasscodeStore(self.state, serial="00008030ABCDEF0123456789")
        how = RecipeStore(self.state, serial="00008030ABCDEF0123456789")
        self.assertFalse(first.saved())
        self.assertIsNone(how.load())
        first.save("482913")
        how.save({"sample": 2})
        self.assertEqual(PasscodeStore(self.state, serial="00008030-abcdef0123456789").open(), "482913")
        self.assertEqual(how.load(), {"sample": 2})
        for other in ("00008030ABCDEF0123456780", ""):
            second = PasscodeStore(self.state, serial=other)
            self.assertFalse(second.saved())
            self.assertIsNone(RecipeStore(self.state, serial=other).load())
            with self.assertRaises(UnlockUnavailable):
                second.open()
        with self.assertRaises(ValueError):
            PasscodeStore(self.state, serial="").save("482913")

    def test_seal_opens_only_with_its_key(self):
        key = UnlockKey(self.state / "k1")
        other = UnlockKey(self.state / "k2")
        sealed = seal("Tr0ub4dor&3", key.public)
        self.assertEqual(key.open(sealed, "airtap-local"), "Tr0ub4dor&3")
        with self.assertRaises(Exception):
            other.open(sealed, "airtap-local")
        with self.assertRaises(ValueError):
            seal("12 34", key.public)  # a space cannot be typed into the passcode field

    def test_nothing_saved_asks_for_the_passcode_and_sends_nothing(self):
        result = self.unlock.unlock("swipe_up")
        self.assertEqual(result["status"], "needs_passcode")
        self.assertEqual(self.runtime.prepared, [])

    def test_first_unlock_shows_the_screen_then_types_and_learns_it(self):
        self.passcodes.save("482913")
        first = self.unlock.unlock("swipe_up")
        self.assertEqual(first["status"], "needs_entry")
        self.assertEqual(first["observation"]["width"], 1179)
        self.assertEqual(self.runtime.typed, [])
        typed = self.unlock.unlock("swipe_up", ENTRY)
        self.assertEqual(typed["status"], "typed")
        self.assertEqual(self.runtime.typed, [("482913", "auto", {"field": ENTRY["field"], "button": None})])
        self.assertEqual(self.recipes.load(), {"learned": "ref-2"})
        self.assertEqual(self.readied, [1, 1])
        method, binding = self.runtime.prepared[-1]
        self.assertEqual((method, binding[1], binding[2], binding[3]), ("swipe_up", "owner", "assist", "usb-1"))

    def test_a_learned_screen_needs_no_entry(self):
        self.passcodes.save("482913")
        self.unlock.unlock("swipe_up", ENTRY)
        self.unlock.released()
        self.runtime.locked = True
        self.assertEqual(self.unlock.unlock("swipe_up")["status"], "typed")
        self.assertEqual(self.runtime.recipes_given[-1], {"learned": "ref-1"})
        self.assertEqual(self.runtime.typed[-1], ("482913", "auto", None))

    def test_a_badly_measured_entry_is_asked_for_again(self):
        self.passcodes.save("482913")
        outside = {"field": {"left": 0, "top": 0, "right": 5000, "bottom": 10}, "submission": "auto"}
        self.assertEqual(self.unlock.unlock("swipe_up", outside)["status"], "needs_entry")
        tap_without_button = dict(ENTRY, submission="tap")
        self.assertEqual(self.unlock.unlock("swipe_up", tap_without_button)["status"], "needs_entry")
        self.assertEqual(self.runtime.typed, [])

    def test_no_more_than_two_passcodes_until_the_phone_is_given_back(self):
        self.passcodes.save("482913")
        self.runtime.opens = False  # a passcode the phone refuses
        for _ in range(2):
            self.assertEqual(self.unlock.unlock("already_ready", ENTRY)["status"], "typed")
        stopped = self.unlock.unlock("already_ready", ENTRY)
        self.assertEqual(stopped["status"], "stopped")
        self.assertEqual(len(self.runtime.typed), 2)
        self.unlock.released()
        self.assertEqual(self.unlock.unlock("already_ready", ENTRY)["status"], "typed")

    def test_a_given_passcode_is_typed_once_and_not_kept(self):
        result = self.unlock.unlock("home", ENTRY, passcode="135790")
        self.assertEqual(result["status"], "typed")
        self.assertIn("airtap_save_passcode", result["message"])
        self.assertFalse(self.passcodes.saved())
        self.assertEqual(self.unlock.unlock("home", ENTRY, passcode="12 34")["status"], "invalid_passcode")

    def test_a_screen_that_changed_before_typing_is_prepared_again(self):
        self.passcodes.save("482913")
        self.runtime.changes = 1
        self.assertEqual(self.unlock.unlock("swipe_up", ENTRY)["status"], "typed")
        self.assertEqual(len(self.runtime.prepared), 2)
        self.runtime.changes = 3
        self.unlock.released()
        self.runtime.locked = True
        self.assertEqual(self.unlock.unlock("swipe_up", ENTRY)["status"], "not_typed")

    def test_saving_a_new_passcode_forgets_the_learned_screen(self):
        self.recipes.save({"learned": "old"})
        self.assertEqual(self.unlock.save("246810")["status"], "saved")
        self.assertIsNone(self.recipes.load())
        self.assertEqual(self.unlock.save("12")["status"], "invalid_passcode")

    def test_a_saved_passcode_is_typed_only_into_a_phone_that_says_it_is_locked(self):
        # An open phone has text boxes everywhere. A caller that marks one as the passcode field must get nothing.
        self.passcodes.save("482913")
        for answer in (False, None):
            self.runtime.locked = answer
            self.assertEqual(self.unlock.unlock("already_ready", ENTRY)["status"], "not_locked")
        self.assertEqual((self.runtime.prepared, self.runtime.typed, self.readied), ([], [], []))

    def test_a_phone_that_opened_while_the_charger_prepared_gets_nothing(self):
        self.passcodes.save("482913")
        answers = iter([True, False])  # locked at the call, opened by its owner before the passcode would be typed
        unlock = LocalUnlock(self.runtime, self.passcodes, self.recipes, locked=lambda: next(answers))
        self.assertEqual(unlock.unlock("swipe_up", ENTRY)["status"], "not_locked")
        self.assertEqual(self.runtime.typed, [])

    def test_no_picture_leaves_after_a_saved_passcode_until_the_phone_says_it_opened(self):
        # On a locked phone the caller can still mark another text box, where the typed passcode would show.
        self.passcodes.save("482913")
        self.runtime.opens = False
        typed = self.unlock.unlock("already_ready", ENTRY)
        self.assertEqual((typed["status"], typed["opened"]), ("typed", False))
        self.assertTrue(self.unlock.holding())
        self.unlock.released()  # giving the phone back does not show it either
        self.assertTrue(self.unlock.holding())
        asked = self.unlock.unlock("already_ready")
        self.assertEqual(asked["status"], "held")
        self.assertNotIn("observation", asked)
        self.runtime.locked = None  # no answer is not an opened phone
        self.assertTrue(self.unlock.holding())
        self.runtime.locked = False
        self.assertFalse(self.unlock.holding())

    def test_an_opened_phone_holds_nothing_back(self):
        self.passcodes.save("482913")
        typed = self.unlock.unlock("swipe_up", ENTRY)
        self.assertEqual((typed["status"], typed["opened"]), ("typed", True))
        self.assertFalse(self.unlock.holding())

    def test_a_screen_is_learned_only_from_an_unlock_the_phone_confirmed(self):
        self.passcodes.save("482913")
        self.runtime.opens = False
        self.unlock.unlock("swipe_up", ENTRY)
        self.assertIsNone(self.recipes.load())
        self.runtime.opens = True
        self.unlock.unlock("swipe_up", ENTRY)
        self.assertEqual(self.recipes.load(), {"learned": "ref-2"})

    def test_a_given_passcode_needs_no_answer_from_the_phone(self):
        self.runtime.locked, self.runtime.opens = None, False  # the phone answers nothing, before or after
        self.assertEqual(self.unlock.unlock("home", ENTRY, passcode="135790")["status"], "typed")
        self.assertFalse(self.unlock.holding())
        self.assertIsNone(self.recipes.load())  # nothing said the phone opened

    def test_the_phone_is_asked_over_usb_whether_it_is_locked(self):
        asked = []

        def run(argv, **options):
            asked.append(argv[1:])
            return type("Done", (), {"returncode": 0, "stdout": self.said})()
        for self.said, answer in (("true\n", True), ("false\n", False), ("", None), ("True 482913", None)):
            self.assertIs(phone_locked("00008030-ABCDEF0123456789", run), answer)
        self.assertEqual(asked[0], ["-u", "00008030-ABCDEF0123456789", "-k", "PasswordProtected"])
        self.assertIs(phone_locked("00008030ABCDEF0123456789", run), None)  # still "True 482913"
        self.assertEqual(asked[-1][1], "00008030-ABCDEF0123456789")

        def failed(argv, **options):
            return type("Done", (), {"returncode": 1, "stdout": "true"})()

        def missing(argv, **options):
            raise FileNotFoundError(argv[0])
        self.assertIsNone(phone_locked("00008030ABCDEF0123456789", failed))
        self.assertIsNone(phone_locked("00008030ABCDEF0123456789", missing))
        self.assertIsNone(phone_locked("", run))

    def test_unknown_opening_is_refused(self):
        from airtap.charger.runtime import InvalidRequest
        with self.assertRaises(InvalidRequest):
            self.unlock.unlock("long_press")


class Tools(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        state = Path(self.folder.name)
        self.runtime = FakeRuntime()
        self.unlocker = LocalUnlock(self.runtime, PasscodeStore(state), RecipeStore(state),
                                    locked=lambda: self.runtime.locked, sleep=lambda seconds: None)
        self.session = Session(phone=None, updating=lambda: False, unlocker=self.unlocker)

    def tearDown(self):
        self.folder.cleanup()

    def call(self, name, arguments, may_act=True):
        reply = self.session.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                     "params": {"name": name, "arguments": arguments}}, may_act)
        return reply["result"]

    def test_needs_entry_returns_the_passcode_screen_as_a_picture(self):
        self.call("airtap_save_passcode", {"passcode": "482913"})
        result = self.call("airtap_unlock", {"opening": "swipe_up"})
        self.assertEqual(result["content"][1], {"type": "image", "data": "AAAA", "mimeType": "image/jpeg"})
        body = json.loads(result["content"][0]["text"])
        self.assertEqual((body["status"], body["screen"]), ("needs_entry", {"width": 1179, "height": 2556}))
        self.assertNotIn("482913", json.dumps(result))

    def test_the_passcode_never_comes_back_in_a_result(self):
        result = self.call("airtap_save_passcode", {"passcode": "482913"})
        self.assertNotIn("482913", json.dumps(result))
        result = self.call("airtap_unlock", {"opening": "swipe_up", "entry": ENTRY})
        self.assertEqual(result["structuredContent"]["status"], "typed")
        self.assertNotIn("482913", json.dumps(result))

    def test_a_held_picture_is_not_handed_out_and_takes_no_tap(self):
        phone = LocalPhone(runtime=None, inputs=None)
        look = dict(SCREEN, width=100, height=200, id="look-1")  # small enough to be handed out as it is
        self.assertIn("image", phone._sized(dict(look), None))
        phone.hold = lambda: True
        held = phone._sized(dict(look), None)
        self.assertNotIn("image", held)
        self.assertEqual(held["withheld"], "passcode")
        self.assertTrue(phone._shown.withheld)

    def test_a_look_only_connection_cannot_unlock_or_save(self):
        for name, arguments in (("airtap_unlock", {"opening": "swipe_up"}), ("airtap_save_passcode", {"passcode": "4829"})):
            self.assertTrue(self.call(name, arguments, may_act=False)["isError"])
        self.assertEqual(self.runtime.prepared, [])

    def test_unexpected_arguments_are_refused(self):
        self.assertTrue(self.call("airtap_unlock", {"opening": "swipe_up", "pin": "1234"})["isError"])


if __name__ == "__main__":
    unittest.main()
