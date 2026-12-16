"""Compare a downloaded AirTap draft against independently supplied approval data."""
import json
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile

from installer.prepare_release import ROOT, RUNTIME_FILES, check_image_bytes, check_runtime, digest, imager
from installer.update import signed


def check_source(archive, version, revision):
    """Compare with git archive without extracting any files or depending on gzip timestamps."""
    with tempfile.TemporaryDirectory() as directory:
        clean = Path(directory) / 'source.tar'
        subprocess.run(['git', 'archive', '--format=tar', f'--prefix=airtap-{version}/',
                        '-o', clean, revision], cwd=ROOT, check=True)
        with tarfile.open(clean, 'r:') as expected, tarfile.open(archive, 'r|gz') as staged:
            for member in expected:
                item = staged.next()
                if (item is None or not (item.isdir() or item.isfile())
                        or (item.name, item.type, item.size, item.mode & 0o7777)
                        != (member.name, member.type, member.size, member.mode & 0o7777)):
                    raise ValueError('Source archive layout differs from the reviewed checkout')
                if item.isfile() and staged.extractfile(item).read() != expected.extractfile(member).read():
                    raise ValueError('Source archive contents differ from the reviewed checkout')
            if staged.next() is not None:
                raise ValueError('Unexpected extra source files')


def verify(folder, version, revision, compressed, raw, release, sequence):
    if (not re.fullmatch(r'\d+\.\d+\.\d+', version) or (ROOT / 'VERSION').read_text().strip() != version
            or revision != subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()):
        raise ValueError('Use the exact version and source revision from the factory record')
    image = folder / f'airtap_rpi5-{version}.img.xz'
    manifest = folder / 'airtap_rpi5.rpi-imager-manifest'
    archive = folder / f'airtap-{version}.tar.gz'
    names = {image.name, manifest.name, archive.name, *RUNTIME_FILES}
    if {p.name for p in folder.iterdir()} != names | {'SHA256SUMS', 'SHA256SUMS.sig'}:
        raise ValueError('Unexpected or missing draft assets')
    if any(p.is_symlink() or not p.is_file() for p in folder.iterdir()):
        raise ValueError('Draft assets must be regular files')
    expected = ''.join(f'{digest(folder / name)}  {name}\n' for name in sorted(names))
    if (folder / 'SHA256SUMS').read_text() != expected:
        raise ValueError('Checksums do not match the exact draft files')
    # `airtap update` installs nothing without this signature (installer/update.py).
    if not signed(expected.encode(), (folder / 'SHA256SUMS.sig').read_bytes(), ROOT / 'firmware/trusted-public.pem'):
        raise ValueError('The release key did not sign these checksums')
    check_source(archive, version, revision)
    check_runtime(folder, {'prebuiltSignedRuntime': release, 'runtimeSequence': int(sequence)})
    info = json.loads(manifest.read_bytes())
    entry = info['os_list'][0]
    selected = {'file': image.name,
                'compressedSha256': compressed, 'uncompressedSha256': raw,
                'compressedBytes': image.stat().st_size, 'uncompressedBytes': entry['extract_size']}
    if info != imager(version, selected):
        raise ValueError('Imager metadata differs from the approved image or download URL')
    check_image_bytes(image, selected)


if __name__ == '__main__':
    verify(Path(sys.argv[1]), *sys.argv[2:])
