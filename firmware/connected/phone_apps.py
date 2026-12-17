"""Read the attached iPhone over its trusted USB link.

App inventory never uses the screen. Only capture_png requests a screenshot, through the
caller's authorized trigger. All reads use the libimobiledevice library installed for setup.
"""

import base64
import ctypes
from contextlib import contextmanager
import hashlib
import io
from .document_checklists import checklist, protected_text
import plistlib
import queue
import re
import threading
import time
from typing import Callable
import unicodedata

MAX_APPS = 600
MAX_NAME = 120
LABEL = b'supercharger-apps'
_SCREENSHOT_SETUP_SECONDS = 2
_SCREENSHOT_WAIT_SECONDS = 5
_SCREENSHOT_POLL_SECONDS = 0.1
_SCREENSHOT_MAX_BYTES = 16 * 1024 * 1024
_SCREENSHOT_LOCK = threading.Lock()


class AppsUnavailable(RuntimeError):
    """The phone's app list could not be read. Fixed message; never phone identifiers or paths."""


def _clean(value):
    # Format characters such as the left-to-right mark some apps put before their name.
    if not isinstance(value, str):
        return ''
    text = ''.join(ch for ch in value if unicodedata.category(ch) not in {'Cf', 'Cc'}).strip()
    return text[:MAX_NAME]


_APPLE_HELPER_PREFIXES = ('com.apple.contactsui',)
_APPLE_HELPER_SUFFIXES = ('viewservice', 'uiservice', 'compositionservice', 'composeservice', 'shareservice', 'contactsshare')
_APPLE_HELPER_NAMES = frozenset({'contactsshare', 'contactsviewservice'})


def _apple_helper_bundle(identifier, name, kind):
    """Remote UI hosts (such as ContactsShare / ContactsViewService) omit `hidden` in SBAppTags on newer iOS
    releases yet have no launchable SpringBoard or Spotlight app tile."""
    lower_id = identifier.lower()
    if not lower_id.startswith('com.apple.'):
        return False
    if lower_id.startswith(_APPLE_HELPER_PREFIXES):
        return True
    if any(part.endswith(_APPLE_HELPER_SUFFIXES) for part in lower_id.split('.')[2:]):
        return True
    lower_name = name.lower()
    return kind == 'System' and (lower_name in _APPLE_HELPER_NAMES or lower_name.endswith(('viewservice', 'uiservice')))


def apps_from(entries, identities=False, sharing=False):
    """Installed App Store apps, then Apple's own apps that the Home Screen can show. Sorted by name, once each."""
    found = {}
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get('CFBundleIdentifier'), str):
            continue
        kind = entry.get('ApplicationType')
        tags = entry.get('SBAppTags') if isinstance(entry.get('SBAppTags'), list) else []
        # System services (setup, web sheets, account panels) carry the hidden tag and never show an icon.
        if kind not in {'User', 'System'} or 'hidden' in tags or entry.get('LSUIElement') in {True, 1, '1'}:
            continue
        # An offloaded app (demoted: its icon stays, its program is gone) or one still downloading
        # is a placeholder. Neither is on the phone to use, so neither is listed.
        if entry.get('IsDemotedApp') is True or entry.get('IsPlaceholder') is True:
            continue
        name = _clean(entry.get('CFBundleDisplayName')) or _clean(entry.get('CFBundleName'))
        if name:
            identifier = entry['CFBundleIdentifier']
            if _apple_helper_bundle(identifier, name, kind):
                continue
            item = {'name': name, 'apple': kind == 'System'}
            if identities and 0 < len(identifier) <= 255 and identifier.isascii() and all(c.isalnum() or c in '.-_' for c in identifier):
                item.update(bundleId=identifier, version=_clean(entry.get('CFBundleVersion')))
                if sharing and entry.get('UIFileSharingEnabled') is True:
                    item['fileSharing'] = True
            found.setdefault(identifier, item)
    apps = sorted(found.values(), key=lambda app: (app['name'].lower(), app['name']))
    return apps if sharing else apps[:MAX_APPS]


def home_screen_from(state):
    """The Dock, the first Home Screen page and named folders, by app name. Widgets are left out."""
    def names(items):
        return [name for name in (_clean(item.get('displayName')) for item in items
                                  # ponytail: widget entries are assumed to carry gridSize; confirm on a phone with widgets.
                                  if isinstance(item, dict) and item.get('listType') != 'folder' and 'gridSize' not in item
                                  and isinstance(item.get('bundleIdentifier') or item.get('displayIdentifier'), str)) if name]

    def folders(items):
        found = []
        for item in items:
            if isinstance(item, dict) and item.get('listType') == 'folder' and _clean(item.get('displayName')):
                inside = [app for page in item.get('iconLists') or [] if isinstance(page, list) for app in names(page)]
                found.append({'name': _clean(item['displayName']), 'apps': inside[:40]})
        return found

    if not isinstance(state, list) or not state:
        return None
    pages = [page for page in state if isinstance(page, list)]
    if not pages:
        return None
    dock, rest = pages[0], pages[1:]
    return {'dock': names(dock), 'firstPage': names(rest[0]) if rest else [],
            'folders': [folder for page in pages for folder in folders(page)][:40]}


class PhoneApps:
    """One read of the attached phone. `read()` raises AppsUnavailable with a fixed message on any failure."""

    def __init__(self, library='libimobiledevice-1.0.so.6', plist_library='libplist-2.0.so.4'):
        try:
            self.im, self.pl = ctypes.CDLL(library), ctypes.CDLL(plist_library)
            self.usbmuxd, self.libc = ctypes.CDLL('libusbmuxd-2.0.so.7'), ctypes.CDLL(None)
        except OSError:
            raise AppsUnavailable('The phone app list library is unavailable') from None
        vp, cp = ctypes.c_void_p, ctypes.c_char_p
        for name in ('plist_new_dict', 'plist_new_string', 'plist_new_array'):
            getattr(self.pl, name).restype = vp
        self.pl.plist_new_string.argtypes = [cp]
        self.pl.plist_dict_set_item.argtypes = [vp, cp, vp]
        self.pl.plist_array_append_item.argtypes = [vp, vp]
        self.pl.plist_to_xml.argtypes = [vp, ctypes.POINTER(cp), ctypes.POINTER(ctypes.c_uint32)]
        self.pl.plist_free.argtypes = [vp]
        self.usbmuxd.usbmuxd_read_pair_record.argtypes = [cp, ctypes.POINTER(cp), ctypes.POINTER(ctypes.c_uint32)]
        self.usbmuxd.usbmuxd_read_pair_record.restype = ctypes.c_int
        self.libc.free.argtypes = [vp]
        self.libc.free.restype = None

        # libimobiledevice 1.3 (the Trixie arm64 runtime). Handles are pointers, not C ints.
        # Leave ordinary app inventory available on a library that lacks File Sharing.
        pointer = ctypes.POINTER
        document_abi = {
            'house_arrest_client_new': [vp, vp, pointer(vp)],
            'house_arrest_client_free': [vp],
            'house_arrest_send_command': [vp, cp, cp],
            'house_arrest_get_result': [vp, pointer(vp)],
            'afc_client_new_from_house_arrest_client': [vp, pointer(vp)],
        }
        directory_abi = {
            'afc_client_free': [vp],
            'afc_read_directory': [vp, cp, pointer(pointer(cp))],
            'afc_dictionary_free': [pointer(cp)],
        }
        read_abi = {
            'afc_get_file_info': [vp, cp, pointer(pointer(cp))],
            'afc_file_open': [vp, cp, ctypes.c_int, pointer(ctypes.c_uint64)],
            'afc_file_read': [vp, ctypes.c_uint64, vp, ctypes.c_uint32, pointer(ctypes.c_uint32)],
            'afc_file_close': [vp, ctypes.c_uint64],
        }

        def bind(signatures):
            for name, args in signatures.items():
                function = getattr(self.im, name, None)
                if function is None:
                    return False
                function.argtypes = args
                function.restype = ctypes.c_int
            return True

        directories = bind(directory_abi)
        self.has_document_api = directories and bind(document_abi)
        self.has_checklist_api = directories and bind(read_abi)
        self.has_screenshot_api = self.has_checklist_api and bind({'afc_client_new': [vp, vp, pointer(vp)]})

        self._icon_device = None
        self._icons = {}

    def _decode(self, node):
        xml, size = ctypes.c_char_p(), ctypes.c_uint32()
        self.pl.plist_to_xml(node, ctypes.byref(xml), ctypes.byref(size))
        try:
            return plistlib.loads(ctypes.string_at(xml, size.value))
        finally:
            self.libc.free(ctypes.cast(xml, ctypes.c_void_p))

    @contextmanager
    def _trusted_phone(self, expected_phone=None):
        im, vp = self.im, ctypes.c_void_p
        device, client, udid = vp(), vp(), ctypes.c_char_p()
        opened = []
        try:
            if im.idevice_new(ctypes.byref(device), None) != 0:
                raise AppsUnavailable('No phone is attached')
            if im.idevice_get_udid(device, ctypes.byref(udid)) != 0 or not udid.value:
                raise AppsUnavailable('The phone did not identify itself')
            if expected_phone is not None:
                from device.hardware.ios_agent.identity import phone_id
                if phone_id(udid.value.decode('ascii')) != expected_phone:
                    raise AppsUnavailable('Another phone is attached')
            # Only an existing Trust may be used. A handshake without one would ask the phone to trust again.
            record, record_size = ctypes.c_char_p(), ctypes.c_uint32()
            try:
                result = self.usbmuxd.usbmuxd_read_pair_record(udid, ctypes.byref(record), ctypes.byref(record_size))
                if result != 0 or not record or not record_size.value:
                    raise AppsUnavailable('The phone has not trusted this charger')
            finally:
                # libusbmuxd returns allocated bytes, not a libplist node.
                if record:
                    self.libc.free(ctypes.cast(record, vp))
            if im.lockdownd_client_new_with_handshake(device, ctypes.byref(client), LABEL) != 0:
                raise AppsUnavailable('The phone refused the trusted connection')
            yield device, client, udid, opened
        finally:
            for free, handle in reversed(opened):
                free(handle)
            if udid:
                self.libc.free(ctypes.cast(udid, ctypes.c_void_p))
            if client:
                im.lockdownd_client_free(client)
            if device:
                im.idevice_free(device)

    def read(self, with_icons=False, known_icon_ids=()):
        with self._trusted_phone() as (device, client, udid, opened):
            apps = self._apps(device, client, opened, with_icons)
            home = None
            try:
                springboard = self._springboard(device, client, opened)
            except AppsUnavailable:
                springboard = None
            if springboard:
                home = self._home_screen(springboard, opened)
                if with_icons:
                    self._add_icons(springboard, udid.value, apps, home, set(known_icon_ids))
            for app in apps:
                app.pop('version', None)
            return {'apps': apps, **({'homeScreen': home} if home else {})}

    def shared_documents(self, phone_id, source, check):
        """Read titles and, on a separate signed grant, bounded checklist evidence from Finder-shared documents."""
        if not self.has_document_api:
            if source is None:
                return {'sources': []}
            raise AppsUnavailable('File Sharing is unavailable')
        with self._trusted_phone(phone_id) as (device, client, _, opened):
            apps = self._apps(device, client, opened, True, sharing=True)
            counts = {}
            for app in apps:
                name = ' '.join(unicodedata.normalize('NFC', app['name']).casefold().split())
                counts[name] = counts.get(name, 0) + 1
            sources = [{'name': app['name'], 'bundleId': app['bundleId']} for app in apps
                       if app.get('fileSharing') and not protected_text(app['bundleId'])
                       and counts[' '.join(unicodedata.normalize('NFC', app['name']).casefold().split())] == 1][:MAX_APPS]
            check()
            if source is None:
                return {'sources': sources}
            page = source.get('page', 0)
            if (type(page) is not int or not 0 <= page < 50 or ('checklists' in source and source['checklists'] is not True)
                    or {k: v for k, v in source.items() if k not in {'page', 'checklists'}} not in sources):
                raise AppsUnavailable('The shared document source is unavailable')
            im, vp = self.im, ctypes.c_void_p
            house, result, afc = vp(), vp(), vp()
            service = self._service(device, client, b'com.apple.mobile.house_arrest', opened)
            if im.house_arrest_client_new(device, service, ctypes.byref(house)) or not house:
                raise AppsUnavailable('File Sharing is unavailable')
            opened.append((im.house_arrest_client_free, house))
            check()
            if im.house_arrest_send_command(house, b'VendDocuments', source['bundleId'].encode('ascii')):
                raise AppsUnavailable('File Sharing is unavailable')
            if im.house_arrest_get_result(house, ctypes.byref(result)) or not result:
                raise AppsUnavailable('File Sharing is unavailable')
            opened.append((self.pl.plist_free, result))
            if self._decode(result).get('Status') != 'Complete':
                raise AppsUnavailable('The phone refused File Sharing')
            if im.afc_client_new_from_house_arrest_client(house, ctypes.byref(afc)) or not afc:
                raise AppsUnavailable('File Sharing is unavailable')
            opened.append((im.afc_client_free, afc))
            names = ctypes.POINTER(ctypes.c_char_p)()
            check()
            if im.afc_read_directory(afc, b'/Documents', ctypes.byref(names)) or not names:
                raise AppsUnavailable('The phone did not return document names')
            opened.append((im.afc_dictionary_free, names))
            titles = []
            # Only direct child entries from this one sandbox listing can be used for a read.
            for i in range(2000):
                raw = names[i]
                if raw is None:
                    break
                title = visible_document_title(raw)
                if title:
                    titles.append(title)
            check()
            titles = sorted(set(titles), key=lambda title: (title.casefold(), title))
            with_checklists = source.get('checklists') and self.has_checklist_api
            pages = document_pages(titles, with_checklists)
            page_titles = pages[page] if page < len(pages) else []
            result = {'titles': page_titles, **({'more': True} if page + 1 < len(pages) else {})}
            if with_checklists:
                candidates = [title for title in page_titles if title.lower().endswith('.md')]
                result['checklists'] = [item for title in candidates if (item := self._checklist(afc, title, check)) is not None]
            check()
            return result

    def _checklist(self, afc, title, check):
        # Within the VendDocuments sandbox only. No server-supplied paths, links, recursion or writes.
        path = b'/Documents/' + title.encode('utf-8')
        stat = self._afc_info(afc, path, check)
        data = self._afc_read(afc, path, stat, 16384, check)
        return checklist(title, data) if data is not None else None

    def capture_png(self, phone_id: str, trigger: Callable[[], None], check=lambda: None) -> bytes:
        """Take one screenshot after the trusted USB reader is ready. Never reuse an existing picture.

        Native AFC calls can stall on disconnect. One daemon may wait on USB, but only the caller
        can send input, authorize a read or release the result. A late reply cannot trigger anything.
        """
        if not self.has_screenshot_api or not isinstance(phone_id, str) or not re.fullmatch('[a-f0-9]{64}', phone_id):
            raise AppsUnavailable('Screenshot unavailable')
        check()
        replies = queue.Queue()
        proceed, cancelled = threading.Event(), threading.Event()
        started = 0

        def active():
            if cancelled.is_set() or time.monotonic() >= deadline:
                raise AppsUnavailable('Screenshot cancelled')

        def request(step):
            active()
            replies.put(step)
            proceed.wait()
            proceed.clear()
            active()
            return started

        def collect():
            result = None
            try:
                with self._trusted_phone(phone_id) as (device, client, _, opened):
                    active()
                    service = self._service(device, client, b'com.apple.afc', opened)
                    afc = ctypes.c_void_p()
                    if self.im.afc_client_new(device, service, ctypes.byref(afc)) or not afc:
                        raise AppsUnavailable('Screenshot unavailable')
                    opened.append((self.im.afc_client_free, afc))
                    result = self._screenshot(afc, active, request, cancelled)
            except Exception:
                # No file names, phone identifiers or USB errors reach a log or the caller.
                result = None
            finally:
                _SCREENSHOT_LOCK.release()
                replies.put(result)

        deadline = time.monotonic() + _SCREENSHOT_SETUP_SECONDS
        worker = threading.Thread(target=collect, daemon=True)
        if not _SCREENSHOT_LOCK.acquire(blocking=False):
            raise AppsUnavailable('Screenshot busy')
        try:
            worker.start()
        except Exception:
            _SCREENSHOT_LOCK.release()
            raise
        try:
            while time.monotonic() < deadline:
                try:
                    reply = replies.get(timeout=0.05)
                except queue.Empty:
                    check()
                    continue
                check()
                if time.monotonic() >= deadline:
                    break
                if reply == 'trigger' and not started:
                    started = time.time_ns()
                    trigger()
                    deadline = time.monotonic() + _SCREENSHOT_WAIT_SECONDS
                    check()
                elif reply != 'read':
                    if isinstance(reply, bytes) and started:
                        return reply
                    raise AppsUnavailable('Screenshot unavailable')
                proceed.set()
            raise AppsUnavailable('Screenshot timed out')
        finally:
            cancelled.set()
            proceed.set()
            worker.join(timeout=0.05)

    def _screenshot(self, afc, active, request, cancelled):
        """Watch only the two most recently changed DCIM folders and a possible new one."""
        def names(path, limit):
            active()
            items = ctypes.POINTER(ctypes.c_char_p)()
            if self.im.afc_read_directory(afc, path, ctypes.byref(items)) or not items:
                raise AppsUnavailable('Screenshot directory unavailable')
            try:
                result = set()
                for i in range(limit + 1):
                    name = items[i]
                    if name is None:
                        return result
                    if not name.startswith(b'.'):
                        result.add(name)
                raise AppsUnavailable('Screenshot directory too large')
            finally:
                self.im.afc_dictionary_free(items)

        def folders():
            entries = names(b'/DCIM', 1024)
            found = {b'/DCIM/' + name for name in entries
                     if re.fullmatch(rb'[0-9]{3}APPLE|[0-9]{6}_[A-Za-z0-9_]', name)}
            if entries and not found:
                raise AppsUnavailable('Unknown screenshot directory')
            return found

        def modified(folder):
            stat = self._afc_info(afc, folder, active)
            if stat.get(b'st_ifmt') != b'S_IFDIR' or b'LinkTarget' in stat:
                raise AppsUnavailable('Invalid screenshot directory')
            return int(stat[b'st_mtime'])

        def files(directories):
            return {(folder, name) for folder in directories for name in names(folder, 20_000)}

        original = folders()
        recent = set(sorted(original, key=lambda folder: (modified(folder), folder), reverse=True)[:2])
        before = files(recent)
        started = request('trigger')

        def candidate():
            current = folders()
            new = current - original
            if not original <= current or len(new) > 1:
                raise AppsUnavailable('Screenshot folder changed')
            for directory in new | recent:
                modified(directory)  # Reject symlinks before listing a folder, including a rollover.
            added = files(recent | new) - before
            if not added:
                return None
            if len(added) != 1:
                raise AppsUnavailable('Ambiguous screenshot')
            folder, name = added.pop()
            if not re.fullmatch(rb'IMG_[0-9]{4,6}\.PNG', name, re.IGNORECASE):
                raise AppsUnavailable('Unexpected media')
            path = folder + b'/' + name
            stat = self._afc_info(afc, path, active)
            # AFC timestamps are nanoseconds. Allow small differences between the phone and Pi clocks.
            if not started - 2_000_000_000 <= int(stat[b'st_mtime']) <= time.time_ns() + 2_000_000_000:
                raise AppsUnavailable('Stale screenshot')
            return path, stat

        previous = None
        while not cancelled.wait(_SCREENSHOT_POLL_SECONDS):
            found = candidate()
            if previous and (not found or found[0] != previous[0]):
                raise AppsUnavailable('Screenshot changed')
            if found and found == previous and found[1].get(b'st_size') != b'0':
                request('read')  # Recheck authorization on the caller before opening anything.
                if candidate() != found:
                    raise AppsUnavailable('Screenshot changed')
                data = self._afc_read(afc, *found, _SCREENSHOT_MAX_BYTES, active)
                if data and data.startswith(b'\x89PNG\r\n\x1a\n') and candidate() == found:
                    return data  # The caller validates the decoded image against the live display.
                raise AppsUnavailable('Invalid screenshot')
            previous = found

    def _afc_info(self, afc, path, check):
        values = ctypes.POINTER(ctypes.c_char_p)()
        check()
        if self.im.afc_get_file_info(afc, path, ctypes.byref(values)) or not values:
            return {}
        try:
            result = {}
            for i in range(0, 128, 2):
                key = values[i]
                if key is None:
                    return result
                if values[i + 1] is None:
                    break
                if key in (b'st_ifmt', b'st_size', b'st_ino', b'st_nlink', b'st_mtime', b'st_birthtime', b'LinkTarget'):
                    result[key] = values[i + 1]
            return {}
        finally:
            self.im.afc_dictionary_free(values)

    def _afc_read(self, afc, path, stat, limit, check):
        im = self.im
        size = stat.get(b'st_size', b'')
        if (stat.get(b'st_ifmt') != b'S_IFREG' or b'LinkTarget' in stat or stat.get(b'st_nlink', b'1') != b'1'
                or not size.isdigit() or len(size) > len(str(limit)) or int(size) > limit):
            return None
        handle = ctypes.c_uint64()
        check()
        if im.afc_file_open(afc, path, 1, ctypes.byref(handle)) or not handle.value:  # AFC_FOPEN_RDONLY
            return None
        try:
            if self._afc_info(afc, path, check) != stat:
                return None
            # Reading one byte past the listed size also detects a growing file. AFC may return short reads.
            size = int(size)
            data = bytearray()
            while len(data) <= size:
                check()
                buffer = ctypes.create_string_buffer(min(256 * 1024, size + 1 - len(data)))
                count = ctypes.c_uint32()
                code = im.afc_file_read(afc, handle, buffer, len(buffer), ctypes.byref(count))
                if code == 14 and not count.value:  # AFC_E_END_OF_DATA on some device versions.
                    break
                if code or count.value > len(buffer):
                    return None
                if not count.value:
                    break
                data.extend(buffer.raw[:count.value])
            if len(data) != size or self._afc_info(afc, path, check) != stat:
                return None
            check()
            return bytes(data)
        finally:
            im.afc_file_close(afc, handle)

    def _service(self, device, client, name, opened):
        service = ctypes.c_void_p()
        if self.im.lockdownd_start_service(client, name, ctypes.byref(service)) != 0 or not service:
            raise AppsUnavailable('The phone did not open its app service')
        opened.append((self.im.lockdownd_service_descriptor_free, service))
        return service

    def _apps(self, device, client, opened, with_icons, sharing=False):
        im, pl, vp = self.im, self.pl, ctypes.c_void_p
        service = self._service(device, client, b'com.apple.mobile.installation_proxy', opened)
        proxy, result = vp(), vp()
        if im.instproxy_client_new(device, service, ctypes.byref(proxy)) != 0:
            raise AppsUnavailable('The phone did not open its app service')
        opened.append((im.instproxy_client_free, proxy))
        options = vp(pl.plist_new_dict())
        opened.append((pl.plist_free, options))
        pl.plist_dict_set_item(options, b'ApplicationType', pl.plist_new_string(b'Any'))
        attributes = pl.plist_new_array()
        # iOS leaves placeholders (offloaded apps, apps still downloading) out unless asked with
        # ShowPlaceholders, which is never sent. Their two flags are read so `apps_from` drops one anyway.
        for key in (b'CFBundleIdentifier', b'CFBundleDisplayName', b'CFBundleName', b'ApplicationType', b'SBAppTags', b'CFBundleVersion',
                    b'IsDemotedApp', b'IsPlaceholder', b'LSUIElement', b'UIFileSharingEnabled'):
            pl.plist_array_append_item(attributes, pl.plist_new_string(key))
        pl.plist_dict_set_item(options, b'ReturnAttributes', attributes)
        if im.instproxy_browse(proxy, options, ctypes.byref(result)) != 0 or not result:
            raise AppsUnavailable('The phone did not list its apps')
        opened.append((pl.plist_free, result))
        apps = apps_from(self._decode(result), identities=with_icons, sharing=sharing)
        if not apps:
            raise AppsUnavailable('The phone listed no apps')
        return apps

    def _springboard(self, device, client, opened):
        im, vp = self.im, ctypes.c_void_p
        service = self._service(device, client, b'com.apple.springboardservices', opened)
        springboard = vp()
        if im.sbservices_client_new(device, service, ctypes.byref(springboard)) != 0:
            raise AppsUnavailable('The phone did not open its Home Screen service')
        opened.append((im.sbservices_client_free, springboard))
        return springboard

    def _home_screen(self, springboard, opened):
        state = ctypes.c_void_p()
        if self.im.sbservices_get_icon_state(springboard, ctypes.byref(state), b'2') != 0 or not state:
            return None
        opened.append((self.pl.plist_free, state))
        return home_screen_from(self._decode(state))

    def _icon(self, springboard, identifier):
        get_icon = getattr(self.im, 'sbservices_get_icon_pngdata', None)
        if not get_icon:
            return None
        pointer, size = ctypes.c_void_p(), ctypes.c_uint64()
        get_icon.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint64)]
        get_icon.restype = ctypes.c_int
        try:
            status = get_icon(springboard, identifier.encode('ascii'), ctypes.byref(pointer), ctypes.byref(size))
            if status or not pointer or not 0 < size.value <= 2_000_000:
                return None
            return icon_thumbnail(ctypes.string_at(pointer, size.value))
        finally:
            if pointer:
                self.libc.free(pointer)

    def _add_icons(self, springboard, device_id, apps, home, known_icons):
        # Bound extra USB work per census. Later reads can fill in the rest, starting with uncached apps.
        now = time.monotonic()
        if device_id != self._icon_device:
            self._icons.clear()
            self._icon_device = device_id
            # SpringBoard can return its template grid for an unavailable icon, even for an unknown bundle.
            self._missing_icon = self._icon(springboard, 'invalid.meanwhile.missing-icon')
        current = {(app['bundleId'], app['version']) for app in apps if 'bundleId' in app}
        self._icons = {key: value for key, value in self._icons.items() if key in current and value[0] > now}
        front = set((home or {}).get('dock', []) + (home or {}).get('firstPage', []))
        remaining = 2 * 1024 * 1024  # Encoded artwork per response, even on a phone with hundreds of apps.
        for app in sorted((a for a in apps if 'bundleId' in a), key=lambda a: a['name'] not in front):
            key = (app['bundleId'], app['version'])
            if key not in self._icons and time.monotonic() < now + 10:
                icon = self._icon(springboard, app['bundleId'])
                if icon == self._missing_icon:
                    icon = None
                digest = hashlib.sha256(base64.b64decode(icon)).hexdigest() if icon else None
                self._icons[key] = (now + (86400 if icon else 600), icon, digest)
            cached = self._icons.get(key)
            if cached and cached[1]:
                if cached[2] in known_icons:
                    app['iconId'] = cached[2]
                elif len(cached[1]) <= remaining:
                    app['iconPNG'] = cached[1]
                    remaining -= len(cached[1])


_DOCUMENT_EXTENSIONS = frozenset(('pdf txt md rtf pages numbers key doc docx xls xlsx ppt pptx epub '
                                  'band logicx als mscz sib musx wav aif aiff mp3 m4a mp4 mov').split())


def document_pages(titles, with_checklists):
    """Every eligible document is reachable within the sweep's fifty-page ceiling."""
    pages = []
    current = []
    markdown = 0
    for title in titles:
        is_markdown = with_checklists and title.lower().endswith('.md')
        if len(current) == 40 or (is_markdown and markdown == 4):
            pages.append(current)
            if len(pages) == 50:
                return pages
            current = []
            markdown = 0
        current.append(title)
        if is_markdown:
            markdown += 1
    if current:
        pages.append(current)
    return pages


def visible_document_title(raw):
    try:
        title = raw.decode('utf-8')
    except UnicodeDecodeError:
        return None
    if (not title or protected_text(title) or title.startswith('.') or len(title) > 200 or '/' in title or chr(92) in title
            or any(unicodedata.category(ch) in {'Cc', 'Cf'} for ch in title)
            or title.rpartition('.')[2].lower() not in _DOCUMENT_EXTENSIONS or '.' not in title):
        return None
    return title


def icon_thumbnail(data):
    """A small square PNG. Missing artwork never prevents reading the installed-app list."""
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(io.BytesIO(data)) as source:
            if source.format != 'PNG' or not 0 < source.width == source.height <= 1024:
                return None
            image = source.convert('RGBA').resize((96, 96), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            image.quantize(colors=256, method=Image.Quantize.FASTOCTREE).save(out, format='PNG')
        raw = out.getvalue()
        return base64.b64encode(raw).decode('ascii') if len(raw) <= 16_384 else None
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def reader():
    """A reader for this Pi, or None where the library is missing (the capability is then not offered)."""
    try:
        return PhoneApps()
    except AppsUnavailable:
        return None
