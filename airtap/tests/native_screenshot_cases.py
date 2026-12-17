"""A synthetic wired iPhone at the libimobiledevice boundary. Never open a real phone."""

import ctypes
import io
import threading
import time
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from device.hardware.ios_agent.identity import phone_id
from device.supercharger_device import phone_apps
from device.supercharger_device.phone_apps import AppsUnavailable, PhoneApps


USB_ID = b'synthetic-wired-phone'
PHONE = phone_id(USB_ID.decode())
FOLDER = b'/DCIM/101APPLE'
NAME = b'IMG_1234.PNG'


class NativeScreenshotTests(unittest.TestCase):
    def setUp(self):
        # Exercise the same ABI selection, trust check, AFC setup and pointer handling as the Pi.
        with patch.object(ctypes, 'CDLL', side_effect=lambda _: Mock()):
            self.reader = PhoneApps()
        self.im = im = self.reader.im
        self.arrays = []
        im.idevice_new.side_effect = lambda out, _: self.put(out, 1)
        im.idevice_get_udid.side_effect = lambda _, out: self.put(out, USB_ID)
        self.reader.usbmuxd.usbmuxd_read_pair_record.side_effect = (
            lambda _, out, length: self.put(out, b'pair') or self.put(length, 4))
        im.lockdownd_client_new_with_handshake.side_effect = lambda _, out, label: self.put(out, 2)
        im.lockdownd_start_service.side_effect = lambda _, name, out: self.put(out, 3)
        im.afc_client_new.side_effect = lambda _, descriptor, out: self.put(out, 4)
        im.afc_read_directory.side_effect = self.directory
        im.afc_get_file_info.side_effect = self.info
        im.afc_file_open.side_effect = lambda _, path, flags, handle: self.put(handle, 5)
        im.afc_file_read.side_effect = self.read

        png = io.BytesIO()
        Image.new('RGB', (320, 640), 'black').save(png, format='PNG')
        self.image = png.getvalue()
        self.pending = self.image
        self.dirs = {FOLDER: [b'IMG_0001.PNG', b'IMG_0123.HEIC']}
        self.file = {b'st_ifmt': b'S_IFREG', b'st_size': str(len(self.image)).encode(),
                     b'st_mtime': str(time.time_ns()).encode()}
        self.trigger = Mock(side_effect=lambda: self.dirs[FOLDER].append(NAME))
        poll = patch.object(phone_apps, '_SCREENSHOT_POLL_SECONDS', 0.005)
        poll.start()
        self.addCleanup(poll.stop)

    @staticmethod
    def put(target, value):
        target._obj.value = value
        return 0

    def array(self, out, rows):
        values = (ctypes.c_char_p * (len(rows) + 1))(*rows, None)
        self.arrays.append(values)  # Keep the bytes backing the C pointers alive.
        ctypes.cast(out, ctypes.POINTER(ctypes.POINTER(ctypes.c_char_p)))[0] = values
        return 0

    def directory(self, _, path, out):
        names = [key.split(b'/')[-1] for key in self.dirs] if path == b'/DCIM' else self.dirs[path]
        return self.array(out, [b'.', b'..', *names])

    def info(self, _, path, out):
        meta = {b'st_ifmt': b'S_IFDIR', b'st_mtime': b'1'} if path in self.dirs else self.file
        return self.array(out, [value for item in meta.items() for value in item])

    def read(self, _, handle, buffer, length, count):
        if not self.pending:
            return 14  # AFC_E_END_OF_DATA
        part = self.pending[:min(500, length)]
        self.pending = self.pending[len(part):]
        ctypes.memmove(buffer, part, len(part))
        return self.put(count, len(part))

    def test_only_new_file_read_once_after_caller_triggers_on_ready_usb(self):
        caller = threading.current_thread()

        def trigger():
            self.assertIs(threading.current_thread(), caller)
            self.assertEqual(self.im.lockdownd_start_service.call_args.args[1], b'com.apple.afc')
            self.assertEqual(self.im.afc_read_directory.call_args.args[1], FOLDER)
            self.dirs[FOLDER].append(NAME)

        self.trigger.side_effect = trigger
        result = self.reader.capture_png(PHONE, self.trigger, lambda: self.assertIs(threading.current_thread(), caller))
        self.assertEqual(result, self.image)
        self.trigger.assert_called_once_with()
        self.im.afc_file_open.assert_called_once()
        self.assertEqual(self.im.afc_file_open.call_args.args[1:3], (FOLDER + b'/' + NAME, 1))
        self.im.afc_file_close.assert_called_once()
        self.im.afc_client_free.assert_called_once()
        self.im.afc_file_write.assert_not_called()
        self.im.afc_remove_path.assert_not_called()

    def test_no_trigger_on_wrong_untrusted_or_unsupported_phone(self):
        with self.assertRaises(AppsUnavailable):
            self.reader.capture_png(phone_id('other'), self.trigger)
        self.reader.usbmuxd.usbmuxd_read_pair_record.assert_not_called()
        self.reader.usbmuxd.usbmuxd_read_pair_record.side_effect = None
        self.reader.usbmuxd.usbmuxd_read_pair_record.return_value = -1
        with self.assertRaises(AppsUnavailable):
            self.reader.capture_png(PHONE, self.trigger)
        self.im.lockdownd_client_new_with_handshake.assert_not_called()
        self.reader.has_screenshot_api = False
        with self.assertRaises(AppsUnavailable):
            self.reader.capture_png(PHONE, self.trigger)
        self.trigger.assert_not_called()

    def test_requires_native_afc_but_not_the_app_file_sharing_service(self):
        with patch.object(ctypes, 'CDLL', side_effect=lambda _: Mock(house_arrest_client_new=None)):
            reader = PhoneApps()
            self.assertFalse(reader.has_document_api)
            self.assertTrue(reader.has_screenshot_api)
        with patch.object(ctypes, 'CDLL', side_effect=lambda _: Mock(afc_client_new=None)):
            reader = PhoneApps()
            self.assertTrue(reader.has_document_api)
            self.assertFalse(reader.has_screenshot_api)

    def test_unrecognized_dcim_structure_does_not_trigger(self):
        self.dirs = {b'/DCIM/private': [b'IMG_0123.PNG']}
        with self.assertRaises(AppsUnavailable):
            self.reader.capture_png(PHONE, self.trigger)
        self.trigger.assert_not_called()
        self.im.afc_read_directory.assert_called_once()

    def test_new_dcim_folder_on_rollover_is_valid(self):
        self.trigger.side_effect = lambda: self.dirs.update({b'/DCIM/102APPLE': [NAME]})
        self.assertEqual(self.reader.capture_png(PHONE, self.trigger), self.image)
        self.assertEqual(self.im.afc_file_open.call_args.args[1], b'/DCIM/102APPLE/' + NAME)

    def test_missing_or_ambiguous_capture_never_falls_back_to_another_photo(self):
        for new in ([], [NAME, b'IMG_1235.PNG'], [b'IMG_1234.HEIC'], [b'../' + NAME]):
            with self.subTest(new=new), patch.object(phone_apps, '_SCREENSHOT_WAIT_SECONDS', 0.12):
                self.dirs[FOLDER] = [b'IMG_1233.PNG']
                self.trigger.side_effect = lambda: self.dirs[FOLDER].extend(new)
                with self.assertRaisesRegex(AppsUnavailable, '^Screenshot (unavailable|timed out)$'):
                    self.reader.capture_png(PHONE, self.trigger)
        self.assertEqual(self.trigger.call_count, 4)
        self.im.afc_file_open.assert_not_called()

    def test_stale_linked_or_large_files_are_rejected_before_open(self):
        initial = self.file
        for attrs in ({b'st_mtime': b'1'}, {b'st_ifmt': b'S_IFLNK'}, {b'LinkTarget': b'elsewhere'},
                      {b'st_nlink': b'2'}, {b'st_size': b'20000000'}):
            with self.subTest(attrs=attrs), patch.object(phone_apps, '_SCREENSHOT_WAIT_SECONDS', 0.25):
                self.dirs[FOLDER] = []
                self.file = {**initial, **attrs}
                with self.assertRaises(AppsUnavailable):
                    self.reader.capture_png(PHONE, self.trigger)
        self.im.afc_file_open.assert_not_called()

    def test_cancel_between_trigger_and_read_prevents_open(self):
        def check():
            if self.trigger.called and self.im.afc_get_file_info.call_args.args[1].endswith(NAME):
                raise PermissionError('cancelled')

        with self.assertRaises(PermissionError):
            self.reader.capture_png(PHONE, self.trigger, check)
        self.im.afc_file_open.assert_not_called()
        self.im.afc_client_free.assert_called_once()

    def test_trigger_failure_is_not_retried(self):
        self.trigger.side_effect = PermissionError('cancelled')
        with self.assertRaises(PermissionError):
            self.reader.capture_png(PHONE, self.trigger)
        self.trigger.assert_called_once_with()
        self.im.afc_file_open.assert_not_called()

    def test_timed_out_usb_setup_cannot_trigger_later_or_spawn_parallel_reads(self):
        blocked, workers = threading.Event(), []

        def stall(*args):
            workers.append(threading.current_thread())
            blocked.wait(2)
            return self.directory(*args)

        self.im.afc_read_directory.side_effect = stall
        try:
            with patch.object(phone_apps, '_SCREENSHOT_SETUP_SECONDS', 0.05):
                with self.assertRaisesRegex(AppsUnavailable, 'timed out'):
                    self.reader.capture_png(PHONE, self.trigger)
            with self.assertRaisesRegex(AppsUnavailable, 'busy'):
                self.reader.capture_png(PHONE, self.trigger)
        finally:
            blocked.set()
            for worker in workers:
                worker.join(1)
        self.trigger.assert_not_called()
        self.im.afc_file_open.assert_not_called()

    def test_changed_during_read_is_withheld_and_the_handle_is_closed(self):
        def changing(*args):
            self.file[b'st_ino'] = b'other'
            return self.read(*args)

        self.im.afc_file_read.side_effect = changing
        with self.assertRaises(AppsUnavailable):
            self.reader.capture_png(PHONE, self.trigger)
        self.im.afc_file_close.assert_called_once()

    def test_wrong_format_or_truncated_file_is_withheld(self):
        invalid = b'not a PNG'
        for payload, advertised_size in ((invalid, len(invalid)), (self.image[:-1], len(self.image))):
            with self.subTest(length=len(payload)):
                self.dirs[FOLDER] = []
                self.pending = payload
                self.file[b'st_size'] = str(advertised_size).encode()
                with self.assertRaises(AppsUnavailable):
                    self.reader.capture_png(PHONE, self.trigger)
        self.assertEqual(self.im.afc_file_close.call_count, 2)
