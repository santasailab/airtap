"""Exercise the actual exported package under the import names used by installed Pis."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from firmware.export import export


class OfficialRuntime(unittest.TestCase):
    def page_version(self, manifest=None):
        """What the exported setup page calls itself, with this signed manifest beside the package."""
        with tempfile.TemporaryDirectory() as folder:
            export(Path(folder))
            if manifest is not None:
                (Path(folder) / 'manifest.json').write_text(manifest)
            code = 'from device.supercharger_device import setup_page; print(setup_page.VERSION)'
            return subprocess.run([sys.executable, '-B', '-c', code], cwd=folder, check=True,
                                  capture_output=True, text=True).stdout.strip()

    def test_connect_reports_the_commit_and_requires_a_standard_release_directory_for_fallback(self):
        with tempfile.TemporaryDirectory() as folder:
            export(Path(folder))
            subprocess.run([sys.executable, '-B', '-c', """
import json
from pathlib import Path
from unittest.mock import patch
from device.supercharger_device.cloud_link import _firmware_version

sha = 'a' * 40
module = Path('device/supercharger_device/cloud_link.py').resolve()
for version in (sha, sha[:7], sha + '-extra', None):
    Path('manifest.json').write_text(json.dumps({'sourceRevision': version}))
    assert _firmware_version(module) == (sha if version == sha else 'development')

with patch.object(Path, 'read_text', side_effect=PermissionError()):
    release = Path('pi-' + sha)
    assert _firmware_version(release / 'device/supercharger_device/cloud_link.py') == sha
    alternate = Path('pi-' + sha + '-e')
    assert _firmware_version(alternate / 'device/supercharger_device/cloud_link.py') == 'development'
"""], cwd=folder, check=True)

    def test_setup_page_names_the_signed_build(self):
        # A signed image has no VERSION file: the release folder holds the package and its manifest.
        self.assertEqual(self.page_version('{"release":"pi-abc","sequence":201}'), 'build 201')

    def test_setup_page_loads_without_a_usable_manifest(self):
        for manifest in (None, 'not json', '[]', '{"release":"pi-abc"}', '{"sequence":"<b>"}', '{"sequence":true}'):
            with self.subTest(manifest=manifest):
                self.assertEqual(self.page_version(manifest), 'dev')

    def test_both_paths_import_and_only_one_can_be_selected(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            hashes = export(output)
            self.assertIn('device/supercharger_device/cloud_link.py', hashes)
            self.assertIn('device/supercharger_device/local_mcp.py', hashes)
            self.assertNotIn('device/supercharger_device/setup_page.html', hashes)
            subprocess.run([sys.executable, '-B', '-c', """
import asyncio
import os
from pathlib import Path
from unittest.mock import patch, AsyncMock, Mock
from device.supercharger_device import (mode, choose, ble_setup, console, cloud_link, local_mcp,
                                        local_setup, setup_page, controls, is_private)
assert setup_page.PAGE.startswith(b'<!') or b'<html' in setup_page.PAGE
assert setup_page.SETUP_SOCKET.parent != controls.SOCKET_PATH.parent
assert local_mcp.PORT == 8790
assert console.setup_cli.STATE_DIR == Path("/var/lib/supercharger-device")
with patch.object(console.setup_cli, "read_secret", side_effect=["a"*43, "b"*43]), \
     patch.object(Path, "unlink") as remove, patch.object(console.setup_cli.subprocess, "run") as systemctl, \
     patch.object(console.setup_cli, "link_status", side_effect=[200,405,404,404]), \
     patch.object(console.setup_cli, "print_link", return_value=0):
    assert console.setup_cli.rotate_link() == 0
    assert [call.args[0] for call in systemctl.call_args_list] == [
        ["systemctl", action, "supercharger-device.service"] for action in ("stop", "start")]
    remove.assert_called_once_with(missing_ok=True)

assert mode(Path('missing')) == 'legacy'
for selected, refused in [('local','connected'),('connected','local')]:
    config = Path(selected)
    d = config / 'connection'
    d.mkdir(parents=True)
    with patch.object(Path, 'lstat', autospec=True) as inspect:
        def stat(path):
            result = list(os.lstat(path))
            result[4] = 0  # the fixture directory models root-owned /etc
            return os.stat_result(result)
        inspect.side_effect = stat
        assert mode(d) == 'pending'
        choose(selected,d)
        choose(selected,d)
        assert mode(d) == selected
        assert is_private(config, Path('missing')) == (selected == 'local')
        try: choose(refused,d)
        except ValueError: pass
        else: raise AssertionError('overrode an earlier choice')
        (d / 'choice').write_text('invalid')
        try: mode(d)
        except ValueError: pass
        else: raise AssertionError('invalid choice failed open')

class Refused:
    def ensure_authorized(self): raise PermissionError()

async def grant():
    with patch.object(ble_setup, 'choose') as select, patch.object(asyncio, 'create_subprocess_exec') as run:
        handler = ble_setup.first_grant(AsyncMock(return_value='ok'))
        try: await handler({}, Refused())
        except PermissionError: pass
        else: raise AssertionError('authorization missing')
        select.assert_not_called()
        run.assert_not_called()
        run.return_value.wait.return_value = 0
        assert await handler({}, Mock()) == 'ok'
        select.assert_called_once_with('connected')
        assert await handler({}, Mock()) == 'ok'
        run.assert_awaited_once()

    # A failed dispatch still schedules the setup-complete callback. The administrator
    # can win the choice in between the BLE grant being issued and its dispatch.
    post = AsyncMock()
    complete = ble_setup.after_first_grant(post)
    for current in ('pending', 'local'):
        with patch.object(ble_setup, 'mode', return_value=current):
            await complete('hold', 'phone', True)
            post.assert_not_awaited()
    with patch.object(ble_setup, 'mode', return_value='connected'):
        await complete('hold', 'phone', True)
        post.assert_awaited_once_with('hold', 'phone', True)
asyncio.run(grant())
from device.supercharger_device import __main__ as runner
with patch('device.supercharger_device.mode', return_value='local'), patch.object(runner, '_keep_evidence'), \
        patch.object(local_mcp, 'run') as serve, patch.object(cloud_link, 'CloudLink') as cloud, \
        patch('sys.argv', ['device', 'link']):
    runner.main()
    serve.assert_called_once()
    cloud.assert_not_called()
with patch('device.supercharger_device.mode', return_value='pending'), \
        patch.object(local_mcp, 'run') as serve, patch.object(cloud_link, 'CloudLink') as cloud, \
        patch('sys.argv', ['device', 'link']):
    runner.main()
    serve.assert_not_called()
    cloud.assert_not_called()
"""], cwd=output, check=True)
