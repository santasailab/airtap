#!/usr/bin/env python3
"""Prepare one release from the selected, audited image and its exact signed runtime.

Run from the AirTap revision pinned in the factory record. There are no publishing or
signing credentials here. A release manager signs the output's SHA256SUMS with the
release key (SHA256SUMS.sig; firmware/README.md gives the command) and uploads the
directory as a draft. `airtap update` installs nothing without that signature.
"""
import argparse
import hashlib
import json
import lzma
from pathlib import Path
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from firmware.export import files

RUNTIME_FILES = ('manifest.json', 'manifest.sig', 'firmware.tar.gz')


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def check_image(image, record):
    selected = record['image']
    if selected.get('universal') is not True or selected.get('appEnrollment') is not True:
        raise ValueError('Only the selected universal app-enrollment image is eligible')
    if record['platform']['device'] != 'Raspberry Pi 5' or record['platform']['wifiCountry'] != 'US':
        raise ValueError('Expected the reviewed US Pi 5 platform')
    check_image_bytes(image, selected)


def check_image_bytes(image, selected):
    if (image.name != selected['file'] or image.stat().st_size != selected['compressedBytes']
            or digest(image) != selected['compressedSha256']):
        raise ValueError('Wrong compressed image')
    with lzma.open(image) as stream:
        raw = hashlib.sha256()
        size = 0
        while block := stream.read(4 * 1024 * 1024):
            size += len(block)
            if size > selected['uncompressedBytes']:
                raise ValueError('Image exceeds the approved size')
            raw.update(block)
    if raw.hexdigest() != selected['uncompressedSha256'] or size != selected['uncompressedBytes']:
        raise ValueError('Wrong decompressed image')


def check_runtime(bundle, source):
    manifest = bundle / 'manifest.json'
    subprocess.run(['openssl', 'pkeyutl', '-verify', '-rawin', '-pubin', '-inkey',
                    ROOT / 'firmware/trusted-public.pem', '-in', manifest,
                    '-sigfile', bundle / 'manifest.sig'], check=True)
    runtime = json.loads(manifest.read_bytes())
    if (runtime['repository'] != 'santasailab/SuperCharger' or runtime['schemaVersion'] != 1
            or runtime['release'] != source['prebuiltSignedRuntime']
            or runtime['sequence'] != source['runtimeSequence']
            or digest(bundle / 'firmware.tar.gz') != runtime['archive']['sha256']):
        raise ValueError('Runtime does not match the approved image')
    for name, data in files().items():
        if runtime['files'][name]['sha256'] != hashlib.sha256(data).hexdigest():
            raise ValueError('Official runtime differs from the AirTap source at ' + name)


def imager(version, selected):
    name = f'airtap_rpi5-{version}.img.xz'
    device = {'name': 'Raspberry Pi 5', 'tags': ['pi5-64bit'], 'matching_type': 'exclusive',
              'icon': 'https://downloads.raspberrypi.com/imager/icons/RPi_5.png',
              'description': 'Raspberry Pi 5', 'capabilities': [], 'default': True}
    entry = {
        'name': 'AirTap ' + version, 'description': 'AirTap for Raspberry Pi 5 (US)',
        'icon': 'icons/use_custom.png', 'website': 'https://github.com/santasailab/airtap',
        'url': f'https://github.com/santasailab/airtap/releases/download/{version}/{name}',
        'extract_size': selected['uncompressedBytes'], 'extract_sha256': selected['uncompressedSha256'],
        'image_download_size': selected['compressedBytes'], 'image_download_sha256': selected['compressedSha256'],
        'devices': ['pi5-64bit'], 'init_format': 'cloudinit-rpi',
    }
    return {'imager': {'devices': [device]}, 'os_list': [entry]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ('record', 'image', 'bundle', 'output'):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    record = json.loads(args.record.read_text())
    version = (ROOT / 'VERSION').read_text().strip()
    revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    if not re.fullmatch(r'\d+\.\d+\.\d+', version) or revision != record['source']['airTapRevision']:
        raise SystemExit('Check out the exact AirTap source revision in the approved factory record')
    if subprocess.check_output(['git', 'status', '--porcelain'], cwd=ROOT):
        raise SystemExit('Use a clean checkout')
    check_runtime(args.bundle, record['source'])
    check_image(args.image, record)
    out = args.output.resolve()
    out.mkdir(exist_ok=False)
    shutil.copyfile(args.image, out / f'airtap_rpi5-{version}.img.xz')
    for name in RUNTIME_FILES:
        shutil.copyfile(args.bundle / name, out / name)
    (out / 'airtap_rpi5.rpi-imager-manifest').write_text(json.dumps(imager(version, record['image']), indent=2) + '\n')
    subprocess.run(['git', 'archive', f'--prefix=airtap-{version}/', '-o', out / f'airtap-{version}.tar.gz', revision],
                   cwd=ROOT, check=True)
    checksums = ''.join(f'{digest(path)}  {path.name}\n' for path in sorted(out.iterdir()))
    (out / 'SHA256SUMS').write_text(checksums)


if __name__ == '__main__':
    main()
