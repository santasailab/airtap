import hashlib
import lzma
from pathlib import Path
import tempfile
import subprocess
import tarfile
import io
import unittest

from installer.prepare_release import ROOT, check_image, imager
from installer.verify_release import check_source


class OfficialImage(unittest.TestCase):
    def test_one_image_is_used_by_the_factory_and_imager(self):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / 'pi.img.xz'
            data = b'unpersonalized Pi image'
            image.write_bytes(lzma.compress(data))
            selected = {'file': image.name, 'universal': True, 'appEnrollment': True,
                        'compressedBytes': image.stat().st_size, 'uncompressedBytes': len(data),
                        'compressedSha256': hashlib.sha256(image.read_bytes()).hexdigest(),
                        'uncompressedSha256': hashlib.sha256(data).hexdigest()}
            record = {'image': selected, 'platform': {'device': 'Raspberry Pi 5', 'wifiCountry': 'US'}}
            check_image(image, record)
            entry = imager('2026.12.1', selected)['os_list'][0]
            self.assertEqual(entry['image_download_sha256'], selected['compressedSha256'])
            self.assertEqual(entry['extract_sha256'], selected['uncompressedSha256'])
            self.assertEqual(entry['init_format'], 'cloudinit-rpi')
            self.assertIn('/2026.12.1/airtap_rpi5-2026.12.1.img.xz', entry['url'])
            for field in ['universal', 'appEnrollment', 'compressedBytes', 'uncompressedBytes',
                          'compressedSha256', 'uncompressedSha256']:
                invalid = dict(selected)
                invalid[field] = 0
                with self.assertRaises(ValueError):
                    check_image(image, dict(record, image=invalid))

    @unittest.skipUnless((ROOT / ".git").exists(), "needs a git checkout")
    def test_draft_source_must_match_the_approved_commit_including_file_contents(self):
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / "source.tar.gz"
            subprocess.run(["git", "archive", "--prefix=airtap-1.0.0/", "-o", archive, revision], cwd=ROOT, check=True)
            check_source(archive, "1.0.0", revision)
            tampered = Path(folder) / "modified.tar.gz"
            with tarfile.open(archive, "r:gz") as original, tarfile.open(tampered, "w:gz") as modified:
                for entry in original:
                    content = original.extractfile(entry) if entry.isfile() else None
                    if entry.name.endswith("/VERSION"):
                        content = io.BytesIO(b"x" * entry.size)
                    modified.addfile(entry, content)
            with self.assertRaisesRegex(ValueError, "contents differ"):
                check_source(tampered, "1.0.0", revision)
