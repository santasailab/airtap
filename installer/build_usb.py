#!/usr/bin/env python3
"""Build the two programs that read the iPhone's screen over USB, from pinned and patched sources.

- qvh (danielpaulus/quicktime_video_hack, MIT) speaks the phone's screen-recording protocol. It is pinned to one
  commit and patched with qvh-buffer-leak.patch.
- usbmuxd (libimobiledevice, GPL) talks to the phone over USB. Debian's source package is patched with
  usbmuxd-valeria-config.patch so the phone's video configuration can be selected, and installed beside the
  system copy as /usr/local/sbin/usbmuxd-iosagent.

Both patches are in airtap/hardware/ios_agent/usb/. Takes about 10 minutes on a Pi 5.
"""
import argparse
import os
from pathlib import Path
import subprocess
import tempfile

from bootstrap import check_platform, put_file, run

QVH_REPOSITORY = 'https://github.com/danielpaulus/quicktime_video_hack.git'
QVH_COMMIT = 'd81396e2e7758d98c2a594853b64f98b54a8a871'
QVH_PATCHES = ('qvh-buffer-leak.patch',)
# The version the patch was reviewed against. Debian may replace it with a security update; then the current
# source package is used if the patch still applies cleanly (`patch --dry-run` decides).
USBMUXD_VERSION = '1.1.1-6+deb13u1'
PACKAGES = ('git', 'golang-go', 'pkg-config', 'build-essential', 'libusb-1.0-0-dev',
            'libgstreamer1.0-dev', 'libgstreamer-plugins-base1.0-dev', 'libglib2.0-dev',
            'libplist-dev', 'libimobiledevice-dev', 'autoconf', 'automake', 'libtool', 'dpkg-dev')


def usbmuxd_source(work):
    """Debian's signed usbmuxd source package, unpacked: the reviewed version if apt still has it."""
    for wanted in ('usbmuxd=' + USBMUXD_VERSION, 'usbmuxd'):
        if subprocess.run(['apt-get', 'source', '--download-only', wanted], cwd=work).returncode == 0:
            break
    else:
        raise RuntimeError('apt could not download the usbmuxd source package; is deb-src enabled?')
    dsc = sorted(Path(work).glob('usbmuxd_*.dsc'))[-1]
    run(['dpkg-source', '-x', str(dsc), str(Path(work) / 'usbmuxd')])
    return Path(work) / 'usbmuxd'


def build(assets):
    run(['apt-get', 'install', '-y', *PACKAGES])
    with tempfile.TemporaryDirectory(prefix='airtap-usb-build-') as temporary:
        work = Path(temporary)
        qvh = work / 'qvh'
        run(['git', 'clone', QVH_REPOSITORY, str(qvh)])
        run(['git', '-C', str(qvh), 'checkout', '--detach', QVH_COMMIT])
        if run(['git', '-C', str(qvh), 'rev-parse', 'HEAD']) != QVH_COMMIT:
            raise RuntimeError('Unexpected qvh source revision')
        # The leak fix, then a bounded video hand-off so a slow decoder drops frames instead of falling behind.
        for patch in QVH_PATCHES:
            run(['git', '-C', str(qvh), 'apply', '--check', str(assets / patch)])
            run(['git', '-C', str(qvh), 'apply', str(assets / patch)])
        subprocess.run(['go', 'test', '-mod=readonly', './screencapture/', './screencapture/gstadapter/'], cwd=qvh, check=True)
        subprocess.run(['go', 'build', '-mod=readonly', '-o', str(work / 'qvh-bin'), '.'], cwd=qvh, check=True)

        source = usbmuxd_source(work)
        with (assets / 'usbmuxd-valeria-config.patch').open('rb') as patch:
            subprocess.run(['patch', '-p1', '--dry-run'], cwd=source, stdin=patch, check=True)
        with (assets / 'usbmuxd-valeria-config.patch').open('rb') as patch:
            subprocess.run(['patch', '-p1'], cwd=source, stdin=patch, check=True)
        subprocess.run(['./autogen.sh'], cwd=source, env={**os.environ, 'NOCONFIGURE': '1'}, check=True)
        subprocess.run(['./configure', '--prefix=/usr/local', '--sysconfdir=/etc', '--localstatedir=/var', '--runstatedir=/run'], cwd=source, check=True)
        subprocess.run(['make', '-j4'], cwd=source, check=True)
        put_file(Path('/usr/local/bin/qvh'), (work / 'qvh-bin').read_bytes(), 0o755)
        put_file(Path('/usr/local/sbin/usbmuxd-iosagent'), (source / 'src/usbmuxd').read_bytes(), 0o755)
    put_file(Path('/usr/local/sbin/ios-agent-usb-reset'), (assets / 'ios-agent-usb-reset').read_bytes(), 0o755)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--assets', type=Path, required=True, help='airtap/hardware/ios_agent/usb')
    args = parser.parse_args()
    check_platform()
    if os.geteuid() != 0:
        parser.error('run as root on the Pi')
    build(args.assets.resolve(strict=True))
    print('USB capture programs built; no services were started or replaced.')


if __name__ == '__main__':
    main()
