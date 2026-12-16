#!/usr/bin/env python3
"""`sudo airtap update`: install the newest AirTap release on this Pi.

It asks GitHub for the newest release and downloads its SHA256SUMS, the signature over them (SHA256SUMS.sig) and
the release's source (airtap-<version>.tar.gz). It checks the signature against the release key this installation
already holds, then the source against the checksums, unpacks it and runs its install.sh: the same steps as
`sudo ./install.sh` in a clone, with no git. The phone setup, the passcode and the MCP address are kept.

install.sh runs as root, so a release is trusted only when the release key signed its checksums. Someone who can
publish on GitHub but does not hold that key cannot get code onto a Pi this way. The key is the one beside this
file, put there by the installation that is running, never one that came with the download. Only the system
Python and openssl are used, so this works even when the installed release does not.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import urllib.error
import urllib.request

REPOSITORY = "santasailab/airtap"
LATEST = "https://api.github.com/repos/" + REPOSITORY + "/releases/latest"
CURRENT = Path("/opt/airtap/current")
KEY = Path(__file__).with_name("trusted-public.pem")  # install.sh copies firmware/trusted-public.pem here


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": "airtap-update"})
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read()


def version_key(version):
    """"2026.12.0" as (2026, 12, 0), so 2026.9.0 sorts before 2026.12.0."""
    parts = version.split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        raise ValueError("Not an AirTap version: " + repr(version))
    return tuple(int(part) for part in parts)


def installed_version(current=CURRENT):
    try:
        return (Path(current) / "VERSION").read_text().strip()
    except FileNotFoundError:
        return None


def newest_release(fetch=fetch):
    """The newest release's version (its tag) and the download address of each of its files."""
    release = json.loads(fetch(LATEST))
    version = release["tag_name"]
    version_key(version)
    return version, {asset["name"]: asset["browser_download_url"] for asset in release.get("assets", [])}


def checksums(text):
    """The lines of a SHA256SUMS file (`<sha256>  <name>`, or `<sha256> *<name>`) as {name: sha256}."""
    sums = {}
    for line in text.splitlines():
        if line.strip():
            digest, name = line.split(None, 1)
            sums[name.strip().lstrip("*")] = digest.lower()
    return sums


def signed(sums, signature, key=KEY, run=subprocess.run, openssl=None):
    """Whether the release key signed exactly these checksums (Ed25519, checked by the system's openssl)."""
    if not Path(key).is_file():
        raise ValueError("This installation has no release key ({}). Update once from a clone: git pull, then "
                         "sudo ./install.sh.".format(key))
    with tempfile.TemporaryDirectory(prefix="airtap-update-") as folder:
        text, mark = Path(folder) / "SHA256SUMS", Path(folder) / "SHA256SUMS.sig"
        text.write_bytes(sums)
        mark.write_bytes(signature)
        return run([openssl or os.environ.get("OPENSSL_BIN", "openssl"), "pkeyutl", "-verify", "-rawin", "-pubin",
                    "-inkey", str(key), "-in", str(text), "-sigfile", str(mark)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def unpack(archive, folder, version):
    """Unpack the release's source into folder and return its top folder, the one with install.sh."""
    with tarfile.open(archive) as tar:
        # "data" refuses absolute paths, links out of the folder and device files.
        tar.extractall(folder, filter="data")
    source = Path(folder) / ("airtap-" + version)
    if not (source / "install.sh").is_file() or (source / "VERSION").read_text().strip() != version:
        raise ValueError("The downloaded source is not AirTap " + version)
    return source


def update(force=False, out=print, fetch=fetch, run=subprocess.run, current=CURRENT, signed=signed):
    version, assets = newest_release(fetch)
    installed = installed_version(current)
    if installed and not force and version_key(installed) >= version_key(version):
        out("AirTap {} is installed, and the newest release is {}. Nothing to update.".format(installed, version))
        return 0
    source = "airtap-{}.tar.gz".format(version)
    missing = [name for name in (source, "SHA256SUMS", "SHA256SUMS.sig") if name not in assets]
    if missing:
        raise ValueError("The {} release has no {} yet. Try again later.".format(version, " or ".join(missing)))
    sums = fetch(assets["SHA256SUMS"])
    if not signed(sums, fetch(assets["SHA256SUMS.sig"])):
        raise ValueError("The {} release's checksums are not signed by the AirTap release key. Nothing was "
                         "changed.".format(version))
    expected = checksums(sums.decode()).get(source)
    if not expected:
        raise ValueError("The {} release's SHA256SUMS does not list {}.".format(version, source))
    out("Downloading AirTap {}".format(version))
    data = fetch(assets[source])
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("The download does not match the release's SHA256SUMS. Nothing was changed.")
    with tempfile.TemporaryDirectory(prefix="airtap-update-") as folder:
        archive = Path(folder) / source
        archive.write_bytes(data)
        root = unpack(archive, Path(folder) / "source", version)
        out("Installing AirTap {} (this charger has {})".format(version, installed or "no release"))
        # install.sh names the release folder after the revision; a release's source has no git to ask.
        return run(["/bin/bash", str(root / "install.sh")], env={**os.environ, "AIRTAP_REVISION": "release"}).returncode


def main(argv=None):
    parser = argparse.ArgumentParser(prog="airtap update", description=__doc__.splitlines()[0])
    parser.add_argument("--force", action="store_true", help="install the newest release even if it is installed")
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        raise SystemExit("Run it as root: sudo airtap update")
    try:
        return update(force=args.force)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise SystemExit("No AirTap release found at https://github.com/{}/releases.".format(REPOSITORY))
        raise SystemExit("AirTap update stopped: GitHub answered {}.".format(error.code))
    except (OSError, ValueError, KeyError, tarfile.TarError) as error:
        raise SystemExit("AirTap update stopped: {}".format(error))


if __name__ == "__main__":
    raise SystemExit(main())
