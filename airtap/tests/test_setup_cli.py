import base64
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from airtap.charger import local_setup, setup_cli
from airtap.charger.phone_setup import PAIRING_OPEN, PhoneSetupError


class FakePhone:
    """PhoneSetup as `airtap setup` sees it: each step answers from a script, an error or a result."""

    def __init__(self, status, bind, complete, on_pairing_change=None):
        self.scripts = {"status": list(status), "bind": list(bind), "complete": list(complete)}
        self.on_pairing_change, self.calls = on_pairing_change, []

    def _next(self, name):
        self.calls.append(name)
        answer = self.scripts[name].pop(0)
        if isinstance(answer, Exception):
            raise answer
        if name == "bind" and self.on_pairing_change:
            self.on_pairing_change(PAIRING_OPEN)  # bind opens the window while it waits
        return answer

    def status(self):
        return self._next("status")

    def bind(self):
        return self._next("bind")

    def complete(self):
        return self._next("complete")


def result(stage, complete=False):
    return {"stage": stage, "instruction": "x", "complete": complete}


class SetupWalkthrough(unittest.TestCase):
    def run_setup(self, phone, presses=10):
        said, asked = [], []

        def ask(prompt):
            asked.append(prompt)
            if len(asked) > presses:
                raise EOFError()
            return ""
        with patch.object(setup_cli, "charger_name", return_value="AirTap 1C9F"), \
                patch.object(setup_cli, "print_link", return_value=0) as link:
            code = setup_cli.setup(out=said.append, ask=ask, phone=phone)
        return code, "\n".join(said), asked, link

    def test_a_new_phone_is_trusted_paired_and_calibrated_then_the_link_is_printed(self):
        phone = FakePhone([result("usb_trust")], [result("ready_to_calibrate")], [result("complete", True)])
        code, said, asked, link = self.run_setup(phone)
        self.assertEqual(code, 0)
        self.assertEqual(phone.calls, ["status", "bind", "complete"])
        self.assertIn("Step 1 of 3", said)
        self.assertIn("Step 3 of 3", said)
        self.assertIn("AssistiveTouch", said)
        self.assertEqual(len(asked), 1)  # one Enter, before the pointer moves
        link.assert_called_once()

    def test_the_bluetooth_step_is_said_once_the_window_opens(self):
        said = []
        phone = FakePhone([result("usb_trust")], [result("ready_to_calibrate")], [result("complete", True)])
        with patch.object(setup_cli, "charger_name", return_value="AirTap 1C9F"), \
                patch.object(setup_cli, "print_link", return_value=0), \
                patch("airtap.charger.phone_setup.PhoneSetup",
                      side_effect=lambda on_pairing_change: setattr(phone, "on_pairing_change", on_pairing_change) or phone):
            setup_cli.setup(out=said.append, ask=lambda prompt: "")
        text = "\n".join(said)
        self.assertIn('Step 2 of 3: On the iPhone open Settings › Bluetooth and tap "AirTap 1C9F"', text)
        self.assertLess(text.index("Step 1 of 3"), text.index("Step 2 of 3"))

    def test_a_failed_step_says_what_to_do_and_is_tried_again_after_enter(self):
        untrusted = PhoneSetupError("usb_trust_required", "unlock_phone_and_accept_usb_trust")
        phone = FakePhone([result("usb_trust")], [untrusted, result("ready_to_calibrate")], [result("complete", True)])
        code, said, asked, _ = self.run_setup(phone)
        self.assertEqual(code, 0)
        self.assertEqual(phone.calls, ["status", "bind", "bind", "complete"])
        self.assertIn("tap Trust when it asks", said)
        self.assertIn("try again", asked[0])

    def test_pairing_that_was_refused_names_the_charger_to_forget(self):
        refused = PhoneSetupError("bluetooth_keys_refused", "forget_charger_in_iphone_bluetooth_settings_and_retry")
        phone = FakePhone([result("usb_trust")], [refused], [])
        with self.assertRaises(SystemExit):  # the person closes the prompt
            self.run_setup(phone, presses=0)
        self.assertIn('Forget This Device', setup_cli.say(refused.instruction, "AirTap 1C9F"))
        self.assertIn('"AirTap 1C9F"', setup_cli.say(refused.instruction, "AirTap 1C9F"))

    def test_a_phone_already_set_up_is_left_alone(self):
        phone = FakePhone([result("complete", True)], [], [])
        code, said, asked, link = self.run_setup(phone)
        self.assertEqual(phone.calls, ["status"])
        self.assertIn("already set up", said)
        link.assert_called_once()

    def test_a_bound_phone_that_paired_earlier_skips_straight_to_done(self):
        # bind() finds the setup finished (a second pairing after Forget This Device): nothing to calibrate.
        phone = FakePhone([result("ready_to_calibrate")], [result("complete", True)], [])
        code, said, asked, _ = self.run_setup(phone)
        self.assertEqual(phone.calls, ["status", "bind"])
        self.assertEqual(asked, [])

    def test_every_instruction_the_setup_code_can_give_has_words(self):
        source = (Path(setup_cli.__file__).with_name("phone_setup.py")).read_text()
        codes = set(re.findall(r"PhoneSetupError\('[a-z_]+', '([a-z_]+)'\)", source))
        codes |= set(re.findall(r"_result\('[a-z_]+', '([a-z_]+)'", source))
        self.assertTrue(codes)
        self.assertEqual(sorted(codes - set(setup_cli.SAY)), [])


class Addresses(unittest.TestCase):
    def test_the_name_comes_first_then_each_ipv4_address(self):
        class Done:
            stdout = "192.168.1.24 fd00::1 10.0.0.5\n"
        found = setup_cli.addresses("S3CRET", hostname="pi", run=lambda *a, **k: Done())
        self.assertEqual(found, ["http://pi.local:8790/mcp/S3CRET", "http://192.168.1.24:8790/mcp/S3CRET",
                                 "http://10.0.0.5:8790/mcp/S3CRET"])

    def test_the_link_waits_for_the_server_to_make_its_secret(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(setup_cli, "STATE_DIR", Path(folder)):
            said = []
            self.assertEqual(setup_cli.print_link(said.append), 1)
            self.assertIn("has not started", said[0])
            (Path(folder) / "private-mcp-secret").write_text("abc\n")
            said.clear()
            with patch.object(setup_cli, "socket") as host, patch.object(setup_cli.subprocess, "run") as run:
                host.gethostname.return_value = "pi"
                run.return_value.stdout = "192.168.1.24\n"
                self.assertEqual(setup_cli.print_link(said.append), 0)
            self.assertLess(said.index("    http://pi.local:8790/setup/abc"), said.index("    http://pi.local:8790/mcp/abc"))
            self.assertIn("    http://192.168.1.24:8790/setup/abc   (if .local names do not work on your computer)", said)
            self.assertIn("Codex", " ".join(said))
            self.assertFalse(any("mcp add" in line for line in said))


class SetupFile(unittest.TestCase):
    def test_the_installer_record_gives_the_id_and_a_32_byte_key(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "setup.json"
            key = base64.urlsafe_b64encode(bytes(range(32))).rstrip(b"=").decode()
            path.write_text(json.dumps({"deviceId": "airtap-1c9f", "setupKey": key}))
            self.assertEqual(local_setup.read_setup(path), ("airtap-1c9f", bytes(range(32))))
            path.write_text(json.dumps({"deviceId": "airtap-1c9f"}))
            with self.assertRaises(ValueError):
                local_setup.read_setup(path)


class PasscodeCommand(unittest.TestCase):
    def run_command(self, answers, folder, forget=False):
        said, asked = [], iter(answers)
        with patch.object(setup_cli, "hardware_settings", return_value={"AIRTAP_PHONE_SERIAL": "00008030ABCDEF0123456789"}):
            code = setup_cli.passcode(forget=forget, out=said.append, ask_secret=lambda prompt: next(asked),
                                      state_dir=folder)
        return code, "\n".join(said)

    def test_saves_after_typing_it_twice(self):
        from airtap.charger.local_unlock import PasscodeStore
        with tempfile.TemporaryDirectory() as folder:
            code, said = self.run_command(["482913", "482913"], folder)
            self.assertEqual(code, 0)
            self.assertIn("never sees", said)
            self.assertEqual(PasscodeStore(folder, serial="00008030ABCDEF0123456789").open(), "482913")
            self.assertNotIn("482913", said)

    def test_a_mismatch_or_an_untypeable_passcode_saves_nothing(self):
        from airtap.charger.local_unlock import PasscodeStore
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(self.run_command(["482913", "482914"], folder)[0], 1)
            self.assertEqual(self.run_command(["12 34", "12 34"], folder)[0], 1)
            self.assertFalse(PasscodeStore(folder, serial="00008030ABCDEF0123456789").saved())

    def test_forget(self):
        from airtap.charger.local_unlock import PasscodeStore
        with tempfile.TemporaryDirectory() as folder:
            self.run_command(["482913", "482913"], folder)
            self.assertEqual(self.run_command([], folder, forget=True)[0], 0)
            self.assertFalse(PasscodeStore(folder, serial="00008030ABCDEF0123456789").saved())


class LocalLink(unittest.TestCase):
    def test_rotation_invalidates_both_links_before_printing_the_new_addresses(self):
        from http.server import ThreadingHTTPServer
        import threading
        from airtap.charger.private_mcp import handler_for, load_secret
        from airtap.charger.setup_page import SimulatedSetup
        with tempfile.TemporaryDirectory() as folder, patch.object(setup_cli, "STATE_DIR", Path(folder)):
            old = load_secret(Path(folder))
            services = []

            def systemctl(command, **kwargs):
                self.assertEqual(command[-1], "airtap.service")
                if command[1] == "stop":
                    services[-1].shutdown()
                    services[-1].server_close()
                elif command[1] == "start":
                    secret = load_secret(Path(folder))
                    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(None, secret, SimulatedSetup()))
                    services.append(server)
                    setup_cli.PORT = server.server_port
                    threading.Thread(target=server.serve_forever, daemon=True).start()

            with patch.object(setup_cli, "PORT", 0), patch.object(setup_cli, "require_root"), \
                    patch.object(setup_cli.subprocess, "run", side_effect=systemctl), \
                    patch.object(setup_cli, "addresses", side_effect=lambda key, kind="mcp": [kind + "/" + key]), \
                    patch.object(setup_cli, "print_link", return_value=0) as output:
                systemctl(["systemctl", "start", "airtap.service"])
                try:
                    self.assertEqual(setup_cli.main(["link", "--rotate"]), 0)
                    new = setup_cli.read_secret()
                    self.assertNotEqual(old, new)
                    output.assert_called_once_with(secret=new)
                    self.assertNotIn(old, str(output.call_args_list))
                    for kind, status in (("setup", 200), ("mcp", 405)):
                        self.assertEqual(setup_cli.link_status(kind, old), 404)
                        self.assertEqual(setup_cli.link_status(kind, new), status)
                finally:
                    systemctl(["systemctl", "stop", "airtap.service"])

    def test_partial_forget_and_retry_cannot_leave_a_saved_passcode(self):
        from airtap.charger.local_unlock import PasscodeStore, RecipeStore
        with tempfile.TemporaryDirectory() as folder, patch.object(setup_cli, "STATE_DIR", Path(folder)), \
                patch.object(setup_cli, "hardware_settings") as settings, \
                patch("airtap.charger.phone_setup.PhoneSetup") as phone:
            settings.return_value = {"AIRTAP_PHONE_SERIAL": "00008030ABCDEF0123456789"}
            phone.return_value.forget.side_effect = OSError("interrupted")
            code, recipe = PasscodeStore(folder), RecipeStore(folder)
            code.save("482913")
            recipe.save({"sample": 1})
            with self.assertRaises(OSError):
                setup_cli.forget()
            self.assertFalse(code.saved())
            self.assertIsNone(recipe.load())
            settings.return_value = {}
            code.save("482913")
            self.assertEqual(setup_cli.forget(out=lambda *_: None), 0)
            self.assertFalse(code.saved())

    def test_cli_calibration_uses_the_mirror_directory_and_ignores_unrelated_env(self):
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as folder:
            env = Path(folder) / "hardware.env"
            env.write_text("IOS_AGENT_RUN_DIR=/run/airtap-hardware\nUNRELATED_FROM_CONFIG=ignore\n")
            env.chmod(0o640)
            subprocess.run([sys.executable, "-B", "-c", """
from pathlib import Path
import os, sys
from airtap.charger import setup_cli
setup_cli.CONFIG = Path(sys.argv[1])
setup_cli.configure_hardware()
from airtap.hardware.ios_agent import paths
assert paths.HID_SOCKET == "/run/airtap-hardware/hid.sock"
assert "UNRELATED_FROM_CONFIG" not in os.environ
""", folder], check=True)


if __name__ == "__main__":
    unittest.main()
