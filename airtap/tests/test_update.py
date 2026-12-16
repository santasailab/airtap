"""`sudo airtap update` (installer/update.py): what it downloads, what it refuses, and what it runs."""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest

_spec = importlib.util.spec_from_file_location(
    "airtap_update", Path(__file__).resolve().parents[2] / "installer/update.py")
update = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(update)

RELEASE_FILES = "https://github.com/santasailab/airtap/releases/download/2027.1.0/"


def source_archive(version="2027.1.0", folder=None, extra=()):
    """A release source tarball as the release workflow makes it (`git archive --prefix=airtap-<version>/`)."""
    folder = folder or "airtap-" + version
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, content in ((folder + "/VERSION", version + "\n"), (folder + "/install.sh", "#!/bin/sh\n"), *extra):
            data = content.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class Release:
    """GitHub, as update.fetch sees it: the latest-release answer and the release's files."""

    def __init__(self, archive, tag="2027.1.0", sums=None):
        name = "airtap-{}.tar.gz".format(tag)
        if sums is None:
            sums = "{}  {}\n{}  airtap_rpi5-{}.img.xz\n".format(hashlib.sha256(archive).hexdigest(), name, "0" * 64, tag)
        self.files = {RELEASE_FILES + name: archive, RELEASE_FILES + "SHA256SUMS": sums.encode(),
                      RELEASE_FILES + "SHA256SUMS.sig": b"signed:" + sums.encode()}
        self.answer = {"tag_name": tag, "assets": [
            {"name": url.rsplit("/", 1)[1], "browser_download_url": url} for url in self.files]}
        self.fetched = []

    def __call__(self, url):
        self.fetched.append(url)
        if url == update.LATEST:
            return json.dumps(self.answer).encode()
        return self.files[url]


class Runs:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, env):
        self.calls.append((argv, env, Path(argv[1]).read_text()))
        return type("Done", (), {"returncode": 0})()


class Update(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.current = Path(folder.name)
        (self.current / "VERSION").write_text("2026.12.0\n")
        self.said, self.run = [], Runs()

    def update(self, release, **options):
        options.setdefault("signed", lambda sums, signature: signature == b"signed:" + sums)
        return update.update(out=self.said.append, fetch=release, run=self.run, current=self.current, **options)

    def test_runs_the_new_releases_install_script_with_no_git(self):
        release = Release(source_archive())
        self.assertEqual(self.update(release), 0)
        [(argv, env, script)] = self.run.calls
        self.assertEqual(argv[0], "/bin/bash")
        self.assertTrue(argv[1].endswith("/airtap-2027.1.0/install.sh"))
        self.assertEqual(script, "#!/bin/sh\n")
        self.assertEqual(env["AIRTAP_REVISION"], "release")

    def test_does_nothing_when_the_newest_release_is_installed(self):
        (self.current / "VERSION").write_text("2027.1.0\n")
        release = Release(source_archive())
        self.assertEqual(self.update(release), 0)
        self.assertEqual(release.fetched, [update.LATEST])
        self.assertEqual(self.run.calls, [])
        self.assertIn("Nothing to update", self.said[-1])

    def test_force_reinstalls_the_installed_release(self):
        (self.current / "VERSION").write_text("2027.1.0\n")
        self.update(Release(source_archive()), force=True)
        self.assertEqual(len(self.run.calls), 1)

    def test_never_goes_back_from_a_newer_checkout(self):
        (self.current / "VERSION").write_text("2027.2.0\n")
        self.update(Release(source_archive()))
        self.assertEqual(self.run.calls, [])

    def test_installs_when_no_release_is_installed(self):
        (self.current / "VERSION").unlink()
        self.update(Release(source_archive()))
        self.assertEqual(len(self.run.calls), 1)

    def test_refuses_a_download_that_does_not_match_the_checksums(self):
        release = Release(source_archive(), sums="{}  airtap-2027.1.0.tar.gz\n".format("1" * 64))
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.update(release)
        self.assertEqual(self.run.calls, [])

    def test_refuses_checksums_the_release_key_did_not_sign(self):
        # Whoever can publish a release must not get root on every Pi: the checksums carry the release key's signature.
        release = Release(source_archive())
        release.files[RELEASE_FILES + "SHA256SUMS.sig"] = b"signed:something else"
        with self.assertRaisesRegex(ValueError, "not signed"):
            self.update(release)
        self.assertEqual(self.run.calls, [])
        self.assertNotIn(RELEASE_FILES + "airtap-2027.1.0.tar.gz", release.fetched)

    def test_refuses_a_release_with_no_signature(self):
        release = Release(source_archive())
        release.answer["assets"] = [asset for asset in release.answer["assets"] if asset["name"] != "SHA256SUMS.sig"]
        with self.assertRaisesRegex(ValueError, "SHA256SUMS.sig"):
            self.update(release)
        self.assertEqual(self.run.calls, [])

    def test_refuses_a_release_whose_checksums_leave_the_source_out(self):
        with self.assertRaisesRegex(ValueError, "does not list"):
            self.update(Release(source_archive(), sums="{}  other.tar.gz\n".format("1" * 64)))
        self.assertEqual(self.run.calls, [])

    def test_refuses_source_of_another_version(self):
        with self.assertRaisesRegex(ValueError, "not AirTap 2027.1.0"):
            self.update(Release(source_archive(version="2026.12.0", folder="airtap-2027.1.0")))
        self.assertEqual(self.run.calls, [])

    def test_refuses_an_archive_that_writes_outside_its_folder(self):
        archive = source_archive(extra=(("../escaped", "x"),))
        with self.assertRaises(tarfile.TarError):
            self.update(Release(archive))
        self.assertEqual(self.run.calls, [])

    def test_refuses_a_tag_that_is_not_a_version(self):
        with self.assertRaises(ValueError):
            self.update(Release(source_archive(), tag="latest"))


def _openssl():
    """An openssl that knows Ed25519 (the Pi's and CI's does; macOS's own LibreSSL does not), or None."""
    for program in (os.environ.get("OPENSSL_BIN"), "openssl", "/opt/homebrew/bin/openssl", "/usr/local/bin/openssl"):
        try:
            if program and subprocess.run([program, "genpkey", "-algorithm", "ed25519"], capture_output=True).returncode == 0:
                return program
        except OSError:
            pass
    return None


class Signature(unittest.TestCase):
    @unittest.skipUnless(_openssl(), "needs an openssl with Ed25519")
    def test_only_the_release_keys_signature_over_these_exact_checksums_passes(self):
        openssl = _openssl()
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            sums = b"ab12  airtap-2027.1.0.tar.gz\n"
            (folder / "SHA256SUMS").write_bytes(sums)
            for name in ("release", "other"):
                subprocess.run([openssl, "genpkey", "-algorithm", "ed25519", "-out", folder / (name + ".key")], check=True)
                subprocess.run([openssl, "pkey", "-in", folder / (name + ".key"), "-pubout", "-out", folder / (name + ".pem")],
                               check=True)
            # The command a release manager runs, as firmware/README.md gives it.
            subprocess.run([openssl, "pkeyutl", "-sign", "-rawin", "-inkey", folder / "release.key",
                            "-in", folder / "SHA256SUMS", "-out", folder / "SHA256SUMS.sig"], check=True)
            signature = (folder / "SHA256SUMS.sig").read_bytes()
            self.assertTrue(update.signed(sums, signature, folder / "release.pem", openssl=openssl))
            self.assertFalse(update.signed(sums + b"cd34  extra\n", signature, folder / "release.pem", openssl=openssl))
            self.assertFalse(update.signed(sums, signature, folder / "other.pem", openssl=openssl))
            self.assertFalse(update.signed(sums, b"", folder / "release.pem", openssl=openssl))
            with self.assertRaisesRegex(ValueError, "no release key"):
                update.signed(sums, signature, folder / "missing.pem", openssl=openssl)

    def test_the_installer_puts_the_release_key_beside_the_updater(self):
        root = Path(__file__).resolve().parents[2]
        self.assertIn('"$REPO/firmware/trusted-public.pem" "$PROGRAMS/"', (root / "install.sh").read_text())
        self.assertEqual(update.KEY.name, "trusted-public.pem")


class Pieces(unittest.TestCase):
    def test_versions_compare_as_numbers(self):
        self.assertLess(update.version_key("2026.9.0"), update.version_key("2026.12.0"))
        self.assertLess(update.version_key("2026.12.3"), update.version_key("2027.1.0"))
        for bad in ("v2026.12.0", "2026.12", "2026.12.0b1", ""):
            with self.assertRaises(ValueError):
                update.version_key(bad)

    def test_reads_both_sha256sum_formats(self):
        text = "AB12  airtap-2027.1.0.tar.gz\ncd34 *airtap_rpi5-2027.1.0.img.xz\n\n"
        self.assertEqual(update.checksums(text),
                         {"airtap-2027.1.0.tar.gz": "ab12", "airtap_rpi5-2027.1.0.img.xz": "cd34"})


if __name__ == "__main__":
    unittest.main()
