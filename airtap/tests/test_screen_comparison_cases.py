"""Adversarial synthetic screens for the device's noise-tolerant comparison."""

import io
import random
import struct
import unittest
import zlib

from airtap.charger.adapters import Frame

try:
    from PIL import Image, ImageDraw
except ImportError:
    Image = ImageDraw = None


def compare(before, after):
    from airtap.charger.screen_comparison import same_screen
    return same_screen(before, after)


def encoded_frame(image, *, format="PNG", mime_type=None, text=None, **options):
    buffer = io.BytesIO()
    image.save(buffer, format=format, **options)
    return Frame(image.width, image.height, image=buffer.getvalue(),
                 mime_type=mime_type or ("image/jpeg" if format == "JPEG" else "image/png"),
                 text=text)


def make_screen():
    image = Image.new("RGB", (320, 640), (30, 30, 30))
    draw = ImageDraw.Draw(image)
    draw.rectangle((20, 150, 300, 210), fill=(65, 65, 65))
    draw.text((35, 170), "Continue", fill=(235, 235, 235))
    draw.text((40, 280), "$12.50", fill=(220, 220, 220))
    return image


@unittest.skipIf(Image is None, "Pillow is required for synthetic image comparisons")
class ScreenComparisonCases(unittest.TestCase):
    def test_exact_screen_is_accepted(self):
        frame = encoded_frame(make_screen())
        self.assertTrue(compare(frame, frame))

    def test_scattered_one_level_capture_noise_is_accepted(self):
        before = make_screen()
        after = before.copy()
        randomizer = random.Random(42)
        for _ in range(150):
            x, y = randomizer.randrange(before.width), randomizer.randrange(before.height)
            after.putpixel((x, y), tuple(value + 1 for value in after.getpixel((x, y))))
        self.assertTrue(compare(encoded_frame(before), encoded_frame(after)))

    def distributed_noise(self, before, spacing=12):
        after = before.copy()
        for y in range(before.height):
            for x in range((3 * y) % spacing, before.width, spacing):
                change = 1 if (x // spacing + y) % 2 else -1
                after.putpixel((x, y), tuple(value + change for value in before.getpixel((x, y))))
        return after

    def test_distributed_low_amplitude_capture_noise_is_accepted(self):
        before = make_screen()
        # One-level changes on roughly 1/12 of the pixels reproduce the measured
        # whole-image noise (up to 0.0804), without copying a personal screenshot.
        after = self.distributed_noise(before)
        self.assertTrue(compare(encoded_frame(before), encoded_frame(after)))
        self.assertTrue(compare(encoded_frame(after), encoded_frame(before)))

    def test_one_level_dither_on_every_eighth_pixel_is_below_phone_noise(self):
        # native-pixels-v3: the phone's own still-screen noise moves single pixels by up to 55 and 8x8 blocks
        # by up to 5 levels, so a change this faint or this small cannot be told from noise.
        before = make_screen()
        after = self.distributed_noise(before, spacing=8)
        self.assertTrue(compare(encoded_frame(before), encoded_frame(after)))

    def test_three_level_patch_in_noise_is_below_phone_noise(self):
        # native-pixels-v3: the phone's own still-screen noise moves 8x8 blocks by up to 5 levels, so a change
        # this faint cannot be told from noise. A tap still lands on the same control.
        before = make_screen()
        noisy = self.distributed_noise(before)
        for channel in (None, 0, 1, 2):
            with self.subTest(channel=channel):
                changed = noisy.copy()
                # Small low-contrast changes remain below the whole-image limit.
                # The local coherent-change checks must still refuse the tap.
                for y in range(351, 367):
                    for x in range(151, 167):
                        values = list(before.getpixel((x, y)))
                        for index in range(3) if channel is None else [channel]:
                            values[index] += 3
                        changed.putpixel((x, y), tuple(values))
                self.assertTrue(compare(encoded_frame(before), encoded_frame(changed)))

    def test_jpeg_metadata_alone_is_accepted(self):
        before = encoded_frame(make_screen(), format="JPEG", quality=95, subsampling=0)
        comment = b"different encoder metadata; identical raster"
        marker = b"\xff\xfe" + struct.pack(">H", len(comment) + 2) + comment
        after = Frame(before.width, before.height,
                      image=before.image[:2] + marker + before.image[2:], mime_type="image/jpeg")
        self.assertNotEqual(before.image, after.image)
        self.assertTrue(compare(before, after))

    def test_one_changed_price_digit_is_rejected(self):
        before = make_screen()
        after = before.copy()
        draw = ImageDraw.Draw(after)
        draw.rectangle((40, 280, 95, 300), fill=(30, 30, 30))
        draw.text((40, 280), "$12.90", fill=(220, 220, 220))
        self.assertFalse(compare(encoded_frame(before), encoded_frame(after)))

    def test_tiny_tooltip_is_rejected(self):
        before = make_screen()
        after = before.copy()
        ImageDraw.Draw(after).rectangle((230, 470, 245, 480), fill=(220, 220, 220))
        self.assertFalse(compare(encoded_frame(before), encoded_frame(after)))

    def test_single_changed_pixel_is_below_phone_noise(self):
        # native-pixels-v3: the phone's own still-screen noise moves single pixels by up to 55 and 8x8 blocks
        # by up to 5 levels, so a change this faint or this small cannot be told from noise.
        before = make_screen()
        after = before.copy()
        after.putpixel((280, 520), (60, 60, 60))
        self.assertTrue(compare(encoded_frame(before), encoded_frame(after)))

    def test_control_shifted_one_pixel_is_rejected(self):
        before = make_screen()
        after = before.copy()
        control = before.crop((20, 150, 301, 211))
        ImageDraw.Draw(after).rectangle((20, 150, 301, 211), fill=(30, 30, 30))
        after.paste(control, (21, 150))
        self.assertFalse(compare(encoded_frame(before), encoded_frame(after)))

    def test_two_level_patch_is_below_phone_noise(self):
        # native-pixels-v3: the phone's own still-screen noise moves 8x8 blocks by up to 5 levels, so a change
        # this faint cannot be told from noise. A tap still lands on the same control.
        before = make_screen()
        after = before.copy()
        ImageDraw.Draw(after).rectangle((151, 351, 166, 366), fill=(32, 32, 32))
        self.assertTrue(compare(encoded_frame(before), encoded_frame(after)))

    def test_two_level_change_on_texture_is_below_phone_noise(self):
        # native-pixels-v3: the phone's own still-screen noise moves 8x8 blocks by up to 5 levels, so a change
        # this faint cannot be told from noise. A tap still lands on the same control.
        before = make_screen()
        for y in range(340, 380):
            for x in range(140, 180):
                shade = 80 if (x + y) % 2 else 100
                before.putpixel((x, y), (shade, shade, shade))
        after = before.copy()
        for y in range(351, 363):
            for x in range(151, 163):
                after.putpixel((x, y), tuple(channel + 2 for channel in before.getpixel((x, y))))
        self.assertTrue(compare(encoded_frame(before), encoded_frame(after)))

    def test_one_level_patch_is_below_phone_noise(self):
        # native-pixels-v3: the phone's own still-screen noise moves single pixels by up to 55 and 8x8 blocks
        # by up to 5 levels, so a change this faint or this small cannot be told from noise.
        before = make_screen()
        after = before.copy()
        ImageDraw.Draw(after).rectangle((151, 351, 166, 366), fill=(31, 31, 31))
        self.assertTrue(compare(encoded_frame(before), encoded_frame(after)))

    def test_two_level_single_channel_patch_is_below_phone_noise(self):
        # native-pixels-v3: the phone's own still-screen noise moves 8x8 blocks by up to 5 levels, so a change
        # this faint cannot be told from noise. A tap still lands on the same control.
        before = make_screen()
        after = before.copy()
        # A subtle colored indicator can change without changing all channels.
        ImageDraw.Draw(after).rectangle((151, 351, 166, 366), fill=(32, 30, 30))
        self.assertTrue(compare(encoded_frame(before), encoded_frame(after)))

    def test_two_level_single_channel_texture_change_is_below_phone_noise(self):
        # native-pixels-v3: the phone's own still-screen noise moves 8x8 blocks by up to 5 levels, so a change
        # this faint cannot be told from noise. A tap still lands on the same control.
        before = make_screen()
        for y in range(340, 380):
            for x in range(140, 180):
                shade = 80 if (x + y) % 2 else 100
                before.putpixel((x, y), (shade, shade, shade))
        after = before.copy()
        for y in range(351, 363):
            for x in range(151, 163):
                red, green, blue = before.getpixel((x, y))
                after.putpixel((x, y), (red + 2, green, blue))
        self.assertTrue(compare(encoded_frame(before), encoded_frame(after)))

    def test_color_only_toggle_change_is_rejected(self):
        before = make_screen()
        after = before.copy()
        # Nearly equal luminance; RGB comparison must still see this change.
        ImageDraw.Draw(before).rectangle((230, 170, 270, 190), fill=(120, 80, 80))
        ImageDraw.Draw(after).rectangle((230, 170, 270, 190), fill=(80, 100, 80))
        self.assertFalse(compare(encoded_frame(before), encoded_frame(after)))

    def test_one_level_whole_screen_tint_is_below_phone_noise(self):
        # native-pixels-v3: the phone's own still-screen noise moves single pixels by up to 55 and 8x8 blocks
        # by up to 5 levels, so a change this faint or this small cannot be told from noise.
        before = make_screen()
        after = before.point(lambda value: value + 1)
        self.assertTrue(compare(encoded_frame(before), encoded_frame(after)))

    def test_measured_two_level_blue_dc_noise_is_within_the_budget(self):
        before = make_screen()
        after = before.copy()
        for y in range(352, 384):
            for x in range(128, 256):
                red, green, blue = after.getpixel((x, y))
                after.putpixel((x, y), (red, green, blue + 2))
        self.assertTrue(compare(encoded_frame(before), encoded_frame(after)))

    def test_three_level_blue_patch_is_below_phone_noise(self):
        # native-pixels-v3: the phone's own still-screen noise moves 8x8 blocks by up to 5 levels, so a change
        # this faint cannot be told from noise. A tap still lands on the same control.
        before = make_screen()
        after = before.copy()
        for y in range(352, 368):
            for x in range(128, 144):
                red, green, blue = after.getpixel((x, y))
                after.putpixel((x, y), (red, green, blue + 3))
        self.assertTrue(compare(encoded_frame(before), encoded_frame(after)))

    def test_popup_dimming_and_panel_are_rejected(self):
        before = make_screen()
        after = before.point(lambda value: value // 2)
        ImageDraw.Draw(after).rectangle((35, 200, 285, 420), fill=(80, 80, 80))
        self.assertFalse(compare(encoded_frame(before), encoded_frame(after)))

    def test_alpha_change_is_rejected(self):
        before = make_screen().convert("RGBA")
        after = before.copy()
        ImageDraw.Draw(after).rectangle((150, 350, 165, 365), fill=(30, 30, 30, 240))
        self.assertFalse(compare(encoded_frame(before), encoded_frame(after)))

    def test_declared_dimensions_must_match_each_other_and_decoded_image(self):
        before = encoded_frame(make_screen())
        declared_wrong = Frame(321, 640, image=before.image, mime_type=before.mime_type)
        self.assertFalse(compare(before, declared_wrong))
        # Both declarations can agree and still lie about the actual raster.
        second_wrong = Frame(321, 640, image=before.image + b"trailing", mime_type=before.mime_type)
        self.assertFalse(compare(declared_wrong, second_wrong))

    def test_changed_text_metadata_is_rejected_even_with_identical_pixels(self):
        image = make_screen()
        self.assertFalse(compare(encoded_frame(image, text="allowed screen"),
                                 encoded_frame(image, text="different screen")))

    def test_corrupt_image_is_rejected(self):
        before = encoded_frame(make_screen())
        after = Frame(320, 640, image=b"not an image", mime_type="image/png")
        self.assertFalse(compare(before, after))

    def test_identical_corrupt_images_are_rejected(self):
        corrupt = Frame(320, 640, image=b"not an image", mime_type="image/png")
        self.assertFalse(compare(corrupt, corrupt))

    def test_huge_decoded_header_fails_closed_without_large_allocation(self):
        # A parseable PNG makes Pillow inspect the enormous dimensions before
        # loading pixels. The declared Frame dimensions remain small.
        header = struct.pack(">IIBBBBB", 100_000, 100_000, 8, 2, 0, 0, 0)
        def chunk(kind, body):
            return (struct.pack(">I", len(body)) + kind + body
                    + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF))
        data = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
                + chunk(b"IDAT", zlib.compress(b"")) + chunk(b"IEND", b""))
        after = Frame(320, 640, image=data, mime_type="image/png")
        self.assertFalse(compare(encoded_frame(make_screen()), after))

    def test_unsupported_grayscale_mode_fails_closed(self):
        grayscale = encoded_frame(make_screen().convert("L"))
        self.assertFalse(compare(grayscale, grayscale))

    def test_unsupported_image_type_is_rejected(self):
        before = encoded_frame(make_screen())
        after = Frame(320, 640, image=before.image, mime_type="image/svg+xml")
        self.assertFalse(compare(before, after))

    def test_mime_type_must_match_encoded_format(self):
        before = encoded_frame(make_screen(), format="JPEG", quality=95)
        after = encoded_frame(make_screen(), mime_type="image/jpeg")
        self.assertFalse(compare(before, after))

    def test_animated_png_is_rejected(self):
        before = encoded_frame(make_screen())
        other = make_screen()
        other.putpixel((0, 0), (255, 255, 255))
        after = encoded_frame(make_screen(), save_all=True, append_images=[other], duration=100, loop=0)
        self.assertFalse(compare(before, after))

    def test_oversized_encoded_input_is_rejected(self):
        before = encoded_frame(make_screen())
        after = Frame(320, 640, image=before.image + b"\0" * (32 * 1024 * 1024),
                      mime_type="image/png")
        self.assertFalse(compare(before, after))

    def test_rotated_exif_orientation_is_rejected(self):
        before = encoded_frame(make_screen(), format="JPEG", quality=95)
        exif = Image.Exif()
        exif[274] = 6
        after = encoded_frame(make_screen(), format="JPEG", quality=95, exif=exif)
        self.assertFalse(compare(before, after))

    def test_rgb_decode_does_not_allocate_opaque_alpha_buffer_and_preserves_alpha_checks(self):
        import numpy as np
        from airtap.charger.screen_comparison import _decode

        rgb = make_screen()
        rgb_frame = encoded_frame(rgb)
        decoded = _decode(rgb_frame, np, Image)
        self.assertIsNotNone(decoded)
        self.assertIsNone(decoded[1])

        opaque_rgba = encoded_frame(rgb.convert("RGBA"))
        self.assertTrue(compare(rgb_frame, opaque_rgba))
        self.assertTrue(compare(opaque_rgba, rgb_frame))

        transparent_rgba = rgb.convert("RGBA")
        ImageDraw.Draw(transparent_rgba).rectangle((150, 350, 165, 365), fill=(30, 30, 30, 240))
        transparent_frame = encoded_frame(transparent_rgba)
        self.assertFalse(compare(rgb_frame, transparent_frame))
        self.assertFalse(compare(transparent_frame, rgb_frame))

    def test_tap_run_reference_tolerates_selection_tint_and_rejects_transitions_and_corrupt_frames(self):
        from airtap.charger.screen_comparison import TAP_RUN_MAX_CHANGED_FRACTION, TapRunReference

        board = Image.new("RGB", (320, 640), (244, 244, 248))
        start = encoded_frame(board, format="JPEG", quality=90)
        reference = TapRunReference(start)
        self.assertTrue(reference.valid)
        self.assertEqual(reference.changed_fraction(start), 0.0)

        # ~23-level selection tint across >35% of screen stays below 40/255 brightness threshold.
        tinted = board.copy()
        ImageDraw.Draw(tinted).rectangle((0, 140, 320, 380), fill=(221, 224, 233))
        tinted_frame = encoded_frame(tinted, format="JPEG", quality=90)
        self.assertLess(reference.changed_fraction(tinted_frame), 0.02)
        self.assertTrue(reference.matches(tinted_frame))

        # A modal sheet / navigation transition exceeds 20% changed pixels and aborts.
        sheet = board.copy()
        ImageDraw.Draw(sheet).rectangle((0, 300, 320, 640), fill=(35, 35, 40))
        sheet_frame = encoded_frame(sheet, format="JPEG", quality=90)
        self.assertGreater(reference.changed_fraction(sheet_frame), TAP_RUN_MAX_CHANGED_FRACTION)
        self.assertFalse(reference.matches(sheet_frame))

        # Security / comparability invariants remain fail-closed.
        rotated = encoded_frame(Image.new("RGB", (640, 320), (244, 244, 248)), format="JPEG", quality=90)
        self.assertFalse(reference.matches(rotated))
        self.assertFalse(reference.matches(Frame(320, 640, image=b"not a jpeg", mime_type="image/jpeg")))
        self.assertFalse(reference.matches(Frame(320, 640, image=None)))
        self.assertFalse(reference.matches(Frame(320, 640, image=start.image, mime_type="image/jpeg", attachment_id="other")))
        exif = Image.Exif()
        exif[274] = 6
        self.assertFalse(reference.matches(encoded_frame(board, format="JPEG", quality=90, exif=exif)))
        corrupt_ref = TapRunReference(Frame(320, 640, image=b"not an image", mime_type="image/jpeg"))
        self.assertFalse(corrupt_ref.valid)
        self.assertFalse(corrupt_ref.matches(Frame(320, 640, image=b"not an image", mime_type="image/jpeg")))


if __name__ == "__main__":
    unittest.main()
