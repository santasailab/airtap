"""airtap_observe's maxWidth, and airtap_execute's coordinateSpace, steps and look, as the hosted connector has them."""
import base64
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

from airtap.charger.adapters import Frame, SimulatedPhone
from airtap.charger.contract import validate_command
from airtap.charger.mcp_server import complete_action, dispatch, tool_content, tool_definitions
from airtap.charger.private_mcp import LocalPhone
from airtap.charger.runtime import DeviceRuntime, InvalidRequest

WIDTH, HEIGHT = 1179, 2556


def jpeg(width=WIDTH, height=HEIGHT):
    out = io.BytesIO()
    Image.new("RGB", (width, height), (30, 120, 200)).save(out, "JPEG")
    return base64.b64encode(out.getvalue()).decode("ascii")


class FakeRuntime:
    """DeviceRuntime as LocalPhone uses it: each look a new id, each command recorded."""

    def __init__(self, refuse=()):
        self.looks, self.commands, self.refuse = 0, [], set(refuse)
        self.picture = jpeg()

    def keepalive(self):
        pass  # LocalPhone wakes the screen before an act look

    def observe(self, for_action=False):
        self.looks += 1
        return {"id": "obs-%d" % self.looks, "width": WIDTH, "height": HEIGHT, "capturedAt": "now",
                "image": {"mimeType": "image/jpeg", "dataBase64": self.picture}, "timing": {"ms": 1}}

    def execute(self, command, *, screen_check, local_run=False):
        if command["action"]["kind"] == "explode":
            raise InvalidRequest("Unsupported action")
        self.commands.append(command)
        status = "rejected" if command["commandId"] in self.refuse else "executed"
        return {"commandId": command["commandId"], "status": status, "message": "screen changed" if status != "executed" else "ok",
                "timing": {"ms": 2}}


def tap(x, y):
    return {"kind": "tap", "x": x, "y": y, "direction": None, "amount": None, "text": None, "key": None, "milliseconds": None}


def command(action, observation="obs-1", **extra):
    return {"commandId": "c1", "sessionId": "job", "expectedObservationId": observation, "action": action, **extra}


class MovingBanner(SimulatedPhone):
    """An animated banner overlaps the header, far above the stationary Play button."""

    def __init__(self):
        super().__init__()
        self.captures = 0

    def capture(self):
        self.captures += 1
        image = Image.new("RGB", (320, 640), "black")
        if self.captures % 2:
            image.paste("white", (20, 80, 300, 140))
        image.paste("green", (10, 540, 310, 590))
        out = io.BytesIO()
        image.save(out, "PNG")
        return Frame(320, 640, image=out.getvalue(), attachment_id="phone", source_timestamp=self.captures)


class LocalActions(unittest.TestCase):
    def test_enabling_the_guard_also_checks_a_step_after_an_unconditional_home_press(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"AIRTAP_SCREEN_GUARD": "tasks"}):
            phone = MovingBanner()
            runtime = DeviceRuntime(phone, phone, Path(folder))
            try:
                local = LocalPhone(runtime, phone)
                seen = local.observe("act")
                home = dict(tap(None, None), kind="key", key="HOME")
                receipt = local.execute(command(home, seen["id"]), steps=[tap(160, 565)], step_delay_ms=0, look=False)
                self.assertEqual(receipt["steps"]["completed"], 0)
                self.assertIn("Screen changed", receipt["steps"]["stopped"])
                self.assertEqual(phone.actions, [home])
            finally:
                runtime.close()

    def test_resizing_cannot_turn_a_boolean_into_a_coordinate(self):
        class StillPhone(SimulatedPhone):
            def capture(self):
                return Frame(WIDTH, HEIGHT, image=base64.b64decode(jpeg()), mime_type="image/jpeg")

        with tempfile.TemporaryDirectory() as folder:
            phone = StillPhone()
            runtime = DeviceRuntime(phone, phone, Path(folder))
            try:
                local = LocalPhone(runtime, phone)
                seen = local.observe("act")
                with self.assertRaises(InvalidRequest):
                    local.execute(command(tap(True, 10), seen["id"]), look=False)
                self.assertEqual(phone.actions, [])
            finally:
                runtime.close()

    def test_steps_stop_when_the_phone_turns_with_native_or_picture_coordinates(self):
        class TurningPhone(SimulatedPhone):
            def capture(self):
                width, height = (640, 320) if self.actions else (320, 640)
                return Frame(width, height, image=base64.b64decode(jpeg(width, height)), mime_type="image/jpeg")

        for options in ({}, {"maxWidth": 240, "coordinateSpace": "picture"}):
            with self.subTest(options=options), tempfile.TemporaryDirectory() as folder:
                phone = TurningPhone()
                runtime = DeviceRuntime(phone, phone, Path(folder))
                try:
                    local = LocalPhone(runtime, phone)
                    seen = local.observe("act", max_width=options.get("maxWidth"))
                    receipt = dispatch(local, "airtap_execute", {
                        "command": command(tap(100, 200), seen["id"]), **options,
                        "steps": [{"kind": "tap", "x": 80, "y": 90}], "stepDelayMs": 0, "look": False})
                    self.assertEqual(receipt["steps"]["completed"], 0)
                    self.assertIn("turned", receipt["steps"]["stopped"])
                    self.assertEqual(len(phone.actions), 1)
                finally:
                    runtime.close()

    def test_guard_applies_to_first_and_follow_up_moves_like_cloud_tasks(self):
        for setting, sent in ((None, 2), (" off ", 2), ("tasks", 0), ("ALL", 0), ("unknown", 0)):
            with self.subTest(setting=setting), tempfile.TemporaryDirectory() as folder, patch.dict(os.environ):
                os.environ.pop("AIRTAP_SCREEN_GUARD", None)
                if setting is not None:
                    os.environ["AIRTAP_SCREEN_GUARD"] = setting
                phone = MovingBanner()
                runtime = DeviceRuntime(phone, phone, Path(folder))
                try:
                    local = LocalPhone(runtime, phone)
                    seen = dispatch(local, "airtap_observe", {"purpose": "act"})
                    receipt = dispatch(local, "airtap_execute", {
                        "command": command(tap(160, 565), seen["id"]),
                        "steps": [{"kind": "tap", "x": 160, "y": 565}], "stepDelayMs": 0, "look": False})
                    self.assertEqual(receipt["status"], "executed" if sent else "rejected", receipt)
                    self.assertEqual(receipt["steps"]["completed"], 1 if sent else 0)
                    self.assertEqual(len(phone.actions), sent)
                finally:
                    runtime.close()


class Options(unittest.TestCase):
    def setUp(self):
        self.runtime = FakeRuntime()
        self.phone = LocalPhone(self.runtime, inputs=None)
        self.slept = []
        self.sleep = self.slept.append

    def test_move_returns_the_next_screen_by_default_and_can_skip_it(self):
        self.phone.observe("act")
        result = dispatch(self.phone, "airtap_execute", {"command": command(tap(10, 10)), "lookAfterMs": 0})
        self.assertEqual(result["next"]["id"], "obs-2")
        short = dispatch(self.phone, "airtap_execute", {"command": command(tap(10, 10), "obs-2", commandId="c2"), "look": False})
        self.assertNotIn("next", short)

    def test_default_picture_and_next_use_their_own_pixels_for_moves(self):
        seen = self.phone.observe("act")
        self.assertEqual((seen["width"], seen["height"]), (720, 1561))
        with Image.open(io.BytesIO(base64.b64decode(seen["image"]["dataBase64"]))) as image:
            self.assertEqual(image.size, (720, 1561))
        after = self.phone.execute(command(tap(360, 780), seen["id"]),
                                   steps=[tap(240, 0)], sleep=self.sleep)["next"]
        self.assertEqual([c["action"]["x"] for c in self.runtime.commands], [590, 393])
        self.assertEqual(after["width"], 720)
        self.phone.execute(command(tap(360, 780), after["id"], commandId="second"), look=False)
        self.assertEqual(self.runtime.commands[-1]["action"]["x"], 590)
        fresh = self.phone.observe("act")
        self.phone.execute(command(tap(360, 780), fresh["id"], commandId="native"), coordinate_space="screen", look=False)
        self.assertEqual(self.runtime.commands[-1]["action"]["x"], 360)

    def test_max_width_sends_a_smaller_picture_and_keeps_screen_pixels(self):
        looked = self.phone.observe("learn", max_width=600)
        with Image.open(io.BytesIO(base64.b64decode(looked["image"]["dataBase64"]))) as picture:
            self.assertEqual(picture.size, (600, 1301))
        self.assertEqual((looked["width"], looked["height"]), (WIDTH, HEIGHT))
        self.assertEqual((looked["picture"]["width"], looked["picture"]["height"]), (600, 1301))
        self.assertIn("multiply by 1.965", looked["picture"]["note"])
        self.assertNotIn("picture", self.phone.observe("learn"))  # no maxWidth: the screen as it is
        self.assertNotIn("picture", self.phone.observe("learn", max_width=2000))  # wider than the screen: unchanged

    def test_a_read_only_look_cannot_replace_the_last_action_picture(self):
        seen = self.phone.observe("act")
        read = self.phone.observe("learn", max_width=500)
        with self.assertRaises(InvalidRequest):
            self.phone.execute(command(tap(250, 200), read["id"]), look=False)
        self.phone.execute(command(tap(360, 200), seen["id"]), look=False)
        self.assertEqual(self.runtime.commands[-1]["action"]["x"], 590)

    def test_landscape_drag_and_scroll_use_the_picture_axes(self):
        class Landscape(FakeRuntime):
            def observe(self, for_action=False):
                return dict(super().observe(for_action), width=HEIGHT, height=WIDTH)

        runtime = Landscape()
        runtime.picture = jpeg(HEIGHT, WIDTH)
        phone = LocalPhone(runtime, inputs=None)
        seen = phone.observe("act")
        self.assertEqual((seen["width"], seen["height"]), (1561, 720))
        drag = dict(tap(None, None), kind="drag", points=[{"x": 0, "y": 0}, {"x": 780, "y": 360}])
        scroll = dict(tap(0, 360), kind="scroll", direction="left", amount=780)
        phone.execute(command(drag), steps=[scroll], step_delay_ms=0, look=False)
        self.assertEqual(runtime.commands[0]["action"]["points"][-1], {"x": 1277, "y": 590})
        self.assertEqual(runtime.commands[1]["action"], dict(scroll, y=590, amount=1277))
        flick = complete_action(dict(kind="drag", points=[{"x": 0, "y": 0}, {"x": 9, "y": 9}], flick=True))
        self.assertEqual(validate_command(command(flick))["action"], dict(drag, points=flick["points"], flick=True))

    def test_a_move_measured_on_the_smaller_picture_lands_on_the_same_spot(self):
        looked = self.phone.observe("act", max_width=600)
        self.phone.execute(command(tap(300, 650), looked["id"], then=[tap(0, 1300)]), coordinate_space="picture", look=False)
        sent = self.runtime.commands[-1]
        self.assertEqual((sent["action"]["x"], sent["action"]["y"]), (590, 1277))
        self.assertEqual(sent["then"], [tap(0, 2554)])  # 1300 * 2556 / 1301
        # Screen pixels by default, and for a look that was not made smaller.
        fresh = self.phone.observe("act", max_width=600)
        self.phone.execute(command(tap(300, 650), fresh["id"], commandId="native"), look=False)
        self.assertEqual((self.runtime.commands[-1]["action"]["x"], self.runtime.commands[-1]["action"]["y"]), (300, 650))

    def test_steps_run_one_by_one_each_on_a_fresh_look(self):
        self.phone.observe("act")
        steps = [dict(tap(None, None), kind="type", text="WhatsApp"), dict(tap(None, None), kind="key", key="ENTER")]
        receipt = self.phone.execute(command(dict(tap(None, None), kind="key", key="SPOTLIGHT")), steps=steps, look=False, sleep=self.sleep)
        self.assertEqual(receipt["steps"], {"completed": 2, "total": 2})
        self.assertEqual([c["commandId"] for c in self.runtime.commands], ["c1", "c1:step:1", "c1:step:2"])
        self.assertEqual([c["expectedObservationId"] for c in self.runtime.commands[1:]], ["obs-2", "obs-3"])
        self.assertEqual(self.slept, [0.55, 0.4])  # after a key, then after typing (the hosted defaults)

    def test_a_step_that_is_not_sent_stops_the_rest(self):
        self.phone.observe("act")
        self.runtime.refuse = {"c1:step:1"}
        steps = [dict(tap(None, None), kind="type", text="hi"), dict(tap(None, None), kind="key", key="ENTER")]
        receipt = self.phone.execute(command(tap(10, 10)), steps=steps, sleep=self.sleep)
        self.assertEqual(receipt["steps"], {"completed": 0, "total": 2, "stopped": "screen changed"})
        self.assertNotIn("c1:step:2", [c["commandId"] for c in self.runtime.commands])
        invalid = self.phone.execute(command(tap(10, 10), receipt["next"]["id"], commandId="c2"),
                                     steps=[dict(tap(1, 1), kind="explode")], sleep=self.sleep)
        self.assertEqual(invalid["steps"]["completed"], 0)
        self.assertIn("not valid", invalid["steps"]["stopped"])

    def test_no_step_follows_a_first_move_that_was_not_sent(self):
        self.phone.observe("act")
        self.runtime.refuse = {"c1"}
        receipt = self.phone.execute(command(tap(10, 10)), steps=[dict(tap(5, 5))], sleep=self.sleep)
        self.assertEqual(receipt["steps"], {"completed": 0, "total": 1, "stopped": "screen changed"})
        self.assertEqual(len(self.runtime.commands), 1)

    def test_look_returns_the_screen_after_the_move(self):
        self.phone.observe("act")
        receipt = self.phone.execute(command(tap(10, 10)), look=True, max_width=400, sleep=self.sleep)
        self.assertEqual(receipt["next"]["id"], "obs-2")
        self.assertEqual(receipt["next"]["picture"]["width"], 400)
        self.assertNotIn("timing", receipt["next"])
        self.assertEqual(self.slept, [0.6])
        self.phone.execute(command(tap(10, 10), "obs-2", commandId="c2"), look=True, look_after_ms=0, sleep=self.sleep)
        self.assertEqual(self.slept, [0.6, 0.25])  # the hosted on-charger trip allowance


class Contract(unittest.TestCase):
    def test_the_tool_schemas_offer_the_options(self):
        tools = {tool["name"]: tool for tool in tool_definitions()}
        self.assertEqual(tools["airtap_observe"]["inputSchema"]["required"], ["purpose"])
        self.assertIn("maxWidth", tools["airtap_observe"]["inputSchema"]["properties"])
        execute = tools["airtap_execute"]["inputSchema"]
        self.assertEqual(execute["required"], ["command"])
        for name in ("coordinateSpace", "steps", "stepDelayMs", "look", "lookAfterMs", "maxWidth"):
            self.assertIn(name, execute["properties"])
        self.assertEqual(execute["properties"]["steps"]["maxItems"], 5)
        self.assertIn("Never chain sends", tools["airtap_execute"]["description"])

    def test_dispatch_checks_the_options(self):
        phone = LocalPhone(FakeRuntime(), inputs=None)
        for arguments in ({"purpose": "learn", "maxWidth": 100}, {"purpose": "learn", "maxWidth": "600"}):
            with self.assertRaises(InvalidRequest):
                dispatch(phone, "airtap_observe", arguments)
        bad = ({"command": command(tap(1, 1)), "steps": [tap(1, 1)] * 6},
               {"command": command(tap(1, 1)), "steps": [{"kind": "tap", "x": 1, "y": 1, "colour": "red"}]},
               {"command": command(tap(1, 1)), "look": "yes"},
               {"command": command(tap(1, 1)), "coordinateSpace": "page"},
               {"command": command(tap(1, 1)), "lookAfterMs": 9000})
        for arguments in bad:
            with self.assertRaises(InvalidRequest):
                dispatch(phone, "airtap_execute", arguments)
        with self.assertRaises(InvalidRequest):
            dispatch(phone, "airtap_execute", {"command": command(tap(1, 1)), "pin": "1234"})

    def test_a_step_names_only_the_fields_it_uses(self):
        runtime = FakeRuntime()
        phone = LocalPhone(runtime, inputs=None)
        phone.observe("act")
        dispatch(phone, "airtap_execute",
                 {"command": command(tap(1, 1)), "steps": [{"kind": "key", "key": "ENTER"}], "stepDelayMs": 0})
        self.assertEqual(runtime.commands[-1]["action"], {"kind": "key", "x": None, "y": None, "direction": None, "amount": None,
                                                          "text": None, "key": "ENTER", "milliseconds": None})

    def test_the_next_screen_comes_as_an_image_beside_the_receipt(self):
        phone = LocalPhone(FakeRuntime(), inputs=None)
        phone.observe("act")
        receipt = phone.execute(command(tap(1, 1)), look=True, look_after_ms=0)
        content, metadata = tool_content("airtap_execute", receipt)
        self.assertEqual(content[1]["type"], "image")
        self.assertNotIn("dataBase64", json.loads(content[0]["text"])["next"]["image"])
        self.assertEqual(metadata["next"]["id"], "obs-2")


if __name__ == "__main__":
    unittest.main()
