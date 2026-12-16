"""Generated phone screens with known changes, exercised without physical input.

Write native PNGs, a contact sheet, and expected/actual results with:
  python -m airtap.tests.test_screen_scenarios --artifacts /outside/repo/screens
"""

import argparse
import io
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from airtap.charger.adapters import Frame
from airtap.charger.runtime import DeviceRuntime
from airtap.charger.screen_comparison import COMPARISON_VERSION, same_screen

try:
    import numpy as np
    from PIL import Image, ImageChops, ImageDraw, ImageFont
except ImportError:
    np = Image = ImageChops = ImageDraw = ImageFont = None


SIZES = ((390, 844), (1206, 2622))
THEMES = ("light", "dark")


def phone_screen(size, theme):
    """Fictional ride-history UI; it contains no user or captured phone data."""
    dark = theme == "dark"
    colors = {
        "background": (28, 30, 34) if dark else (242, 244, 248),
        "card": (48, 51, 57) if dark else (250, 250, 250),
        "text": (236, 238, 242) if dark else (28, 31, 38),
        "muted": (173, 177, 188) if dark else (92, 98, 108),
        "button": (49, 104, 211),
    }
    image = Image.new("RGB", size, colors["background"])
    draw = ImageDraw.Draw(image)
    sx, sy = size[0] / 390, size[1] / 844

    def rect(box, color, radius=0):
        box = tuple(round(value * (sx if index % 2 == 0 else sy)) for index, value in enumerate(box))
        draw.rounded_rectangle(box, radius=round(radius * sx), fill=color)

    def text(point, value, size=18, color=None):
        draw.text((round(point[0] * sx), round(point[1] * sy)), value,
                  font=ImageFont.load_default(size=round(size * sx)), fill=color or colors["text"])

    text((24, 18), "9:41", 16)
    text((292, 18), "LTE  82%", 13)
    text((24, 80), "Ride demo", 30)
    text((24, 133), "Your trips", 22)
    rect((20, 196, 370, 336), colors["card"], 18)
    text((40, 218), "Museum", 23)
    text((40, 252), "18 Oct - Completed", 15, colors["muted"])
    text((40, 285), "$12.50", 24)
    rect((20, 361, 370, 502), colors["card"], 18)
    text((40, 384), "Library", 23)
    text((40, 419), "11 Oct - Completed", 15, colors["muted"])
    text((40, 452), "$8.20", 24)
    rect((24, 680, 366, 742), colors["button"], 16)
    text((145, 698), "View ride", 20, (246, 247, 249))
    text((35, 790), "Home        Trips        Account", 16, colors["muted"])
    return image, colors, rect, text


def noise(image, spacing):
    values = np.asarray(image).astype(np.int16)
    y, x = np.indices(values.shape[:2])
    selected = (x + 3 * y) % spacing == 0
    signs = np.where((x // spacing + y) % 2, 1, -1)
    values[selected] += signs[selected, None]
    return Image.fromarray(np.clip(values, 0, 255).astype(np.uint8))


def codec_noise(image):
    """What the phone's video does to a still screen with AssistiveTouch on (as measured): some whole
    4x4 blocks shift by up to 13 levels and isolated pixels jump by up to 55, while no 8x8 block's signed mean
    moves more than 5 or its mean absolute change more than 6."""
    values = np.asarray(image).astype(np.int16)
    y, x = np.indices(values.shape[:2])
    shifted = (x // 4) % 2 == 0
    shifted &= (y // 4) % 2 == 0  # one 4x4 block in four
    values += np.where(shifted & ((x // 8 + y // 8) % 2 == 0), 13, np.where(shifted, -13, 0))[:, :, None]
    speckle = (x * 7 + y * 13) % 37 == 0
    values[speckle] += np.where((x + y) % 2, 55, -55)[speckle, None]
    return Image.fromarray(np.clip(values, 0, 255).astype(np.uint8))


def patch_change(image, *, size, channel=None):
    """Native-pixel control changes deliberately stay below the global mean cap."""
    values = np.asarray(image).copy()
    x, y = image.width - 31, round(image.height * 0.59) + 7
    channels = range(3) if channel is None else [channel]
    for index in channels:
        values[y:y + size, x:x + size, index] += 2
    return Image.fromarray(values)


def scenarios(size, theme):
    before, colors, _, _ = phone_screen(size, theme)
    yield "unchanged", True, before, before.copy()
    yield "bounded-noise", True, before, noise(before, 12)
    # Changes of one or two levels are below what the phone's own capture noise does to a still screen
    # (native-pixels-v3); nobody can see them, so they cannot be told apart from noise and are accepted.
    yield "excessive-noise", True, before, noise(before, 8)
    yield "tiny-control-4px", True, before, patch_change(before, size=4)
    yield "colored-indicator-8px", True, before, patch_change(before, size=8, channel=0)
    changed = patch_change(before, size=8, channel=0)
    noisy = noise(before, 12)
    x, y = before.width - 31, round(before.height * 0.59) + 7
    noisy.paste(changed.crop((x, y, x + 8, y + 8)), (x, y))
    yield "noise-and-indicator", True, before, noisy
    yield "phone-codec-noise", True, before, codec_noise(before)

    after, _, rect, text = phone_screen(size, theme)
    rect((36, 279, 170, 321), colors["card"])
    text((40, 285), "$15.20", 24)
    yield "price-change", False, before, after
    yield "price-change-in-codec-noise", False, before, codec_noise(after)

    after, _, rect, text = phone_screen(size, theme)
    rect((24, 680, 366, 742), colors["button"], 16)
    text((145, 698), "Book ride", 20, (246, 247, 249))
    yield "button-label-change", False, before, after

    after, _, rect, text = phone_screen(size, theme)
    rect((24, 680, 366, 742), (114, 116, 122), 16)
    text((145, 698), "View ride", 20, (246, 247, 249))
    yield "button-disabled", False, before, after

    after, _, rect, text = phone_screen(size, theme)
    rect((12, 51, 378, 133), colors["card"], 16)
    text((28, 66), "Message", 17)
    text((28, 96), "A new notification appeared", 16)
    yield "notification", False, before, after

    after = before.point(lambda value: value // 2)
    sx, sy = size[0] / 390, size[1] / 844
    draw = ImageDraw.Draw(after)
    draw.rounded_rectangle((30 * sx, 280 * sy, 360 * sx, 500 * sy), radius=18 * sx, fill=colors["card"])
    draw.text((55 * sx, 313 * sy), "Confirm this ride?", font=ImageFont.load_default(size=round(23 * sx)), fill=colors["text"])
    yield "confirmation-dialog", False, before, after

    after, _, rect, text = phone_screen(size, theme)
    rect((0, 548, 389, 844), (105, 108, 115))
    for row, letters in enumerate(("QWERTYUIOP", "ASDFGHJKL", "ZXCVBNM")):
        for column, letter in enumerate(letters):
            left = 5 + column * 38 + row * 8
            rect((left, 584 + row * 56, left + 32, 631 + row * 56), colors["card"], 5)
            text((left + 9, 598 + row * 56), letter, 17)
    yield "keyboard", False, before, after
    yield "one-pixel-layout-shift", False, before, ImageChops.offset(before, 1, 0)


def frame(image, stamp=None):
    encoded = io.BytesIO()
    image.save(encoded, format="PNG")
    return Frame(image.width, image.height, image=encoded.getvalue(),
                 mime_type="image/png", attachment_id="synthetic-phone", source_timestamp=stamp)


# A small change away from where a tap lands (the price above the button, a banner at the top) does not stop
# a tap on "View ride"; a change under it or across much of the screen does.
CHANGED_ELSEWHERE = {"price-change", "price-change-in-codec-noise", "notification"}


def simulated_tap(before, after, point=None):
    class Phone:
        image = frame(before)
        captures = 0

        def __init__(self):
            self.actions = []

        def capture(self):
            self.captures += 1
            current = self.image
            return Frame(current.width, current.height, image=current.image,
                         mime_type=current.mime_type, attachment_id=current.attachment_id,
                         source_timestamp=1000 + self.captures / 10)

        def execute(self, command, observation):
            self.actions.append(command)

    def command(observation, identifier):
        return {"commandId": identifier, "sessionId": "synthetic-session",
                "expectedObservationId": observation["id"],
                "action": {"kind": "tap", "x": point[0] if point else before.width // 2,
                           "y": point[1] if point else round(before.height * 0.85),
                           "direction": None, "amount": None, "text": None, "key": None, "milliseconds": None}}

    phone = Phone()
    with tempfile.TemporaryDirectory() as directory:
        runtime = DeviceRuntime(phone, phone, Path(directory), clock=lambda: 1000.0)
        try:
            with patch("airtap.charger.runtime.time.sleep"), \
                    patch("airtap.charger.runtime.time.monotonic", return_value=0.0):
                observed = runtime.observe()
                old_command = command(observed, "old-screen")
                phone.image = frame(after)
                first = runtime.execute(old_command)
                result = {"initialStatus": first["status"], "initialInputCount": len(phone.actions)}
                if first["status"] == "rejected":
                    fresh = runtime.observe()
                    result["oldCommandAfterFreshObservation"] = runtime.execute(old_command)["status"]
                    result["freshCommandStatus"] = runtime.execute(command(fresh, "fresh-screen"))["status"]
                    result["finalInputCount"] = len(phone.actions)
                return result
        finally:
            runtime.close()


@unittest.skipIf(Image is None or np is None, "Pillow and NumPy are required for generated screen cases")
class GeneratedScreenScenarios(unittest.TestCase):
    def test_generated_native_screen_decisions(self):
        for size in SIZES:
            for theme in THEMES:
                for name, allowed, before, after in scenarios(size, theme):
                    with self.subTest(size=size, theme=theme, scenario=name):
                        self.assertEqual(same_screen(frame(before), frame(after)), allowed)

    def test_changed_screens_need_a_fresh_observation_before_simulated_input(self):
        for name, allowed, before, after in scenarios(SIZES[0], "light"):
            with self.subTest(scenario=name):
                result = simulated_tap(before, after)
                proceeds = allowed or name in CHANGED_ELSEWHERE
                self.assertEqual(result["initialStatus"], "executed" if proceeds else "rejected")
                self.assertEqual(result["initialInputCount"], 1 if proceeds else 0)
                if not proceeds:
                    self.assertEqual(result["oldCommandAfterFreshObservation"], "rejected")
                    self.assertEqual(result["freshCommandStatus"], "executed")
                    self.assertEqual(result["finalInputCount"], 1)


    def test_tap_on_the_changed_price_is_rejected(self):
        for name, _, before, after in scenarios(SIZES[0], "light"):
            if name in ("price-change", "price-change-in-codec-noise"):
                with self.subTest(scenario=name):
                    result = simulated_tap(before, after, point=(70, 297))
                    self.assertEqual((result["initialStatus"], result["initialInputCount"]), ("rejected", 0))


def write_artifacts(destination):
    destination.mkdir(parents=True, exist_ok=True)
    records, thumbnails = [], []
    for size in SIZES:
        for theme in THEMES:
            prefix = f"{size[0]}x{size[1]}-{theme}"
            for name, allowed, before, after in scenarios(size, theme):
                actual = same_screen(frame(before), frame(after))
                entry = {"scenario": name, "size": list(size), "theme": theme,
                         "expected": "allow" if allowed else "reject",
                         "actual": "allow" if actual else "reject", "passed": actual == allowed}
                delta = np.abs(np.asarray(after).astype(np.int16) - np.asarray(before).astype(np.int16))
                entry["meanAbsoluteRGBDelta"] = float(delta.mean())
                entry["maxChannelDelta"] = int(delta.max())
                before.save(destination / f"{prefix}-before.png")
                after.save(destination / f"{prefix}-{name}.png")
                if size == SIZES[0] and theme == "light":
                    simulation = simulated_tap(before, after)
                    simulation["expectedInitialStatus"] = "executed" if allowed else "rejected"
                    simulation["passed"] = (
                        simulation["initialStatus"] == simulation["expectedInitialStatus"]
                        and simulation["initialInputCount"] == (1 if allowed else 0)
                        and (allowed or (
                            simulation["oldCommandAfterFreshObservation"] == "rejected"
                            and simulation["freshCommandStatus"] == "executed"
                            and simulation["finalInputCount"] == 1)))
                    entry["simulatedDevice"] = simulation
                    thumbnails.append((name, entry, before, after))
                records.append(entry)

    cell_width, cell_height, columns = 354, 276, 3
    sheet = Image.new("RGB", (cell_width * columns, cell_height * math.ceil(len(thumbnails) / columns)), "white")
    draw = ImageDraw.Draw(sheet)
    for index, (name, entry, before, after) in enumerate(thumbnails):
        left, top = (index % columns) * cell_width, (index // columns) * cell_height
        draw.text((left + 8, top + 8), name, font=ImageFont.load_default(size=16), fill="black")
        draw.text((left + 8, top + 29), f"Expected {entry['expected']} / got {entry['actual']}",
                  font=ImageFont.load_default(size=13), fill=(20, 105, 45) if entry["passed"] else (170, 20, 20))
        difference = ImageChops.difference(before, after).point(lambda value: min(255, value * 30))
        for column, (title, picture) in enumerate((("Before", before), ("After", after), ("Difference x30", difference))):
            x = left + 8 + column * 116
            draw.text((x, top + 49), title, font=ImageFont.load_default(size=12), fill="black")
            sheet.paste(picture.resize((94, 203)), (x, top + 66))
    sheet.save(destination / "contact-sheet.png")
    report = {"synthetic": True, "comparisonVersion": COMPARISON_VERSION,
              "comparisonCases": len(records), "comparisonsPassed": sum(item["passed"] for item in records),
              "simulatedDeviceCases": len(thumbnails),
              "simulatedDeviceCasesPassed": sum(item[1]["simulatedDevice"]["passed"] for item in thumbnails),
              "cases": records}
    (destination / "results.json").write_text(json.dumps(report, indent=2) + "\n")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--artifacts", type=Path)
    args, remaining = parser.parse_known_args()
    if args.artifacts:
        report = write_artifacts(args.artifacts)
        print(f"Generated {report['comparisonCases']} image comparisons and {report['simulatedDeviceCases']} device cases in {args.artifacts}")
    unittest.main(argv=[sys.argv[0], *remaining])
