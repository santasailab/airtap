#!/usr/bin/env python3
"""Prepare the Pi's phone hardware: Python environment, Bluetooth, USB capture, calibration.

The installer (install.sh) and phone setup (phone_setup.py) call these steps as root. None of them enables
phone input by itself: `airtap setup` does that once the iPhone is paired and calibrated."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import tempfile
import math
import time

COMPETING_HID = ('ios-agent-hid.service', 'phonebox-hid.service')
HARDWARE_UNITS = ('airtap-hid.service', 'airtap-mirror.service')
PACKAGES = ('ca-certificates', 'openssl', 'bluez', 'network-manager', 'python3-venv', 'python3-pip', 'ffmpeg', 'gstreamer1.0-tools',
            'gstreamer1.0-plugins-base', 'gstreamer1.0-plugins-good',
            'gstreamer1.0-plugins-bad', 'gstreamer1.0-plugins-ugly', 'gstreamer1.0-libav',
            'uxplay', 'usbmuxd', 'libimobiledevice-utils', 'sudo')


def run(argv):
    result = subprocess.run([str(item) for item in argv], capture_output=True, text=True)
    if result.returncode:
        # No command output here: it can contain settings from the local device.
        raise RuntimeError('Command failed: ' + str(argv[0]))
    return result.stdout.strip()


def active(unit):
    return subprocess.run(['systemctl', 'is-active', '--quiet', unit], capture_output=True).returncode == 0


def check_platform():
    if platform.system() != 'Linux' or platform.machine() not in {'aarch64', 'arm64'}:
        raise RuntimeError('Hardware setup requires a 64-bit Linux Raspberry Pi')
    os_release = platform.freedesktop_os_release()
    if os_release.get('ID') not in {'debian', 'raspbian'} or os_release.get('VERSION_ID') != '13':
        raise RuntimeError('This hardware setup is validated for Debian/Raspberry Pi OS 13 only')


def put_file(destination, content, mode=0o644, preserve=False):
    """Keep a recoverable copy, never follow a destination symlink."""
    destination = Path(destination)
    if destination.is_symlink():
        raise ValueError('Refusing to replace a symlink: ' + str(destination))
    if destination.exists():
        if preserve or destination.read_bytes() == content:
            return
        backup = destination.with_name(destination.name + '.before-airtap')
        if not backup.exists():
            shutil.copy2(destination, backup)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as file:
        temporary = Path(file.name)
        file.write(content)
        file.flush()
        os.fsync(file.fileno())
    temporary.chmod(mode)
    os.replace(temporary, destination)
    directory = os.open(destination.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def read_settings(path):
    # Deliberately do not evaluate shell syntax from environment files.
    values = {}
    for line in Path(path).read_text().splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        if '=' not in line:
            raise ValueError('Invalid environment file')
        key, value = line.split('=', 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def validate_hardware_settings(values):
    if not re.fullmatch(r'(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}', values.get('IOS_AGENT_PHONE_ADDRESS', '')):
        raise ValueError('Set IOS_AGENT_PHONE_ADDRESS to the intended phone Bluetooth address')
    if not re.fullmatch(r'[A-Za-z0-9-]{8,128}', values.get('AIRTAP_PHONE_SERIAL', '')):
        raise ValueError('Set AIRTAP_PHONE_SERIAL to the same phone USB serial')
    if values.get('MIRROR_BACKEND') != 'usb':
        raise ValueError('AirTap input requires USB capture (MIRROR_BACKEND=usb)')


def update_settings(path, changes):
    """Replace only named settings, preserving unrelated settings and comments."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError('Use a regular installed environment file')
    lines, remaining = [], dict(changes)
    seen = set()
    for line in path.read_text().splitlines():
        key = line.split('=', 1)[0].strip() if '=' in line and not line.lstrip().startswith('#') else None
        if key in changes:
            if key in seen:
                raise ValueError('Duplicate managed setting in environment file')
            seen.add(key)
            lines.append(key + '=' + changes[key])
            remaining.pop(key)
        else:
            lines.append(line)
    lines.extend(key + '=' + value for key, value in remaining.items())
    put_file(path, ('\n'.join(lines) + '\n').encode(), 0o640)


def dependency_entry(path, directory=False):
    details = path.lstat()
    if details.st_uid != os.geteuid():
        raise ValueError('Dependency paths must be owned by the updater')
    if directory and not stat.S_ISDIR(details.st_mode):
        raise ValueError('Dependency directories cannot be symlinks or regular files')
    if stat.S_ISLNK(details.st_mode):
        return details  # Venv interpreter/lib64 links are never chmodded or traversed.
    if not (stat.S_ISDIR(details.st_mode) or stat.S_ISREG(details.st_mode)):
        raise ValueError('Dependency paths must be regular files or directories')
    if details.st_mode & 0o022:
        raise ValueError('Dependency paths cannot be writable by group or others')
    if stat.S_ISREG(details.st_mode) and details.st_nlink != 1:
        raise ValueError('Dependency files cannot be hard links')
    return details


def dependency_permissions(root, environment):
    # Validate the entire cache before changing any modes. Making mutable or
    # differently owned code readable must not bless it as a trusted cache.
    entries = [(root, dependency_entry(root, directory=True))]
    dependency_entry(environment, directory=True)
    pending = [environment]
    while pending:
        path = pending.pop()
        details = dependency_entry(path)
        if stat.S_ISLNK(details.st_mode):
            continue
        entries.append((path, details))
        if stat.S_ISDIR(details.st_mode):
            pending.extend(path.iterdir())
    return entries


def make_dependencies_readable(entries):
    for path, details in entries:
        path.chmod(0o755 if stat.S_ISDIR(details.st_mode) or details.st_mode & 0o111 else 0o644)


def prepare_dependencies(release, root=Path('/opt/airtap/venvs'), runner=run, recover_incomplete=False):
    requirements = Path(release) / 'airtap/hardware/requirements.txt'
    raw = requirements.read_bytes()
    # Requirements are source-controlled pins, never arbitrary installer options.
    lines = [line.strip() for line in raw.decode().splitlines() if line.strip() and not line.lstrip().startswith('#')]
    if not lines or any(not re.fullmatch(r'[A-Za-z0-9_.-]+==[A-Za-z0-9_.+-]+', line) for line in lines):
        raise ValueError('Hardware requirements must be exact package version pins')
    root = Path(root)
    missing, parent = [], root
    while not parent.exists() and not parent.is_symlink():
        missing.append(parent)
        parent = parent.parent
    if parent.is_symlink():
        raise ValueError('Dependency directories cannot be symlinks')
    root.mkdir(parents=True, exist_ok=True)
    for directory in reversed(missing):
        dependency_entry(directory, directory=True)
        directory.chmod(0o755)
    dependency_entry(root, directory=True)
    digest = hashlib.sha256(raw).hexdigest()
    environment = root / digest
    ready = environment / '.airtap-requirements-sha256'
    if environment.exists() or environment.is_symlink():
        entries = dependency_permissions(root, environment)
        if ready.is_symlink():
            raise ValueError('Dependency readiness marker cannot be a symlink')
        if ready.is_file() and ready.read_text().strip() == digest and (environment / 'bin/python').is_file():
            dependency_entry(environment / 'bin', directory=True)
            make_dependencies_readable(entries)
            return environment
        if not recover_incomplete:
            raise RuntimeError('Incomplete dependency environment exists; inspect and remove it before retrying')
        shutil.rmtree(environment)
    # Build at the final path: Python venv entrypoints embed their absolute path.
    try:
        runner(['/usr/bin/python3', '-m', 'venv', str(environment)])
        runner([str(environment / 'bin/python'), '-m', 'pip', 'install', '--disable-pip-version-check', '--no-cache-dir', '-r', str(requirements)])
        runner([str(environment / 'bin/python'), '-m', 'pip', 'check'])
        ready.write_text(digest + '\n')
        make_dependencies_readable(dependency_permissions(root, environment))
    except Exception:
        # This directory did not exist when preparation began. Removing only our
        # incomplete result lets the autonomous updater retry a failed download.
        if environment.is_dir() and not environment.is_symlink():
            shutil.rmtree(environment)
        raise
    return environment


def prepare_hardware(release=None, config=Path('/etc/airtap'), system=Path('/etc'), runner=None, active_check=None):
    """Prepare the radio/USB before BLE setup starts; no buyer phone or input needed."""
    runner, active_check = runner or run, active_check or active
    conflicts = [unit for unit in COMPETING_HID if active_check(unit)]
    if conflicts:
        raise RuntimeError('Stop competing hardware services before activation: ' + ', '.join(conflicts))
    config, system = Path(config), Path(system)
    if read_settings(config / 'device.env').get('AIRTAP_INPUT_ENABLED') != 'false':
        raise ValueError('Disable physical input before preparing hardware services')
    from launch import interpreter
    release = Path(release) if release is not None else Path('/opt/airtap/current').resolve(strict=True)
    interpreter(release)
    if not shutil.which('qvh') or not Path('/usr/local/sbin/usbmuxd-iosagent').is_file():
        raise RuntimeError('Prepare patched USB capture with build_usb.py before activation')
    # The charger is a keyboard and mouse only. Left on, Bluetooth audio (bluetoothd's a2dp/avrcp and the desktop
    # PipeWire service) also offers it as headphones and a headset, and the phone sends its sound to the charger.
    # Nor does it read the phone's battery. bluetoothd's battery client reads the iPhone's Battery Level the
    # moment any link is up; the iPhone answers "Insufficient Authentication", and bluetoothd then sends an
    # SMP Security Request by itself: the charger asking the phone to pair, with no pairing window open. The
    # phone's Pairing Request was refused ("Pairing not supported"), after which iOS left the app's own
    # pairing request unanswered for forty seconds (seen in a radio capture; another time the same
    # early pairing ended as "unexpected SMP command 0x0d" and a first Pair tap that failed).
    put_file(system / 'systemd/system/bluetooth.service.d/airtap.conf',
             b'[Service]\nExecStart=\nExecStart=/usr/libexec/bluetooth/bluetoothd -P input,a2dp,avrcp,battery\n')
    put_file(system / 'wireplumber/wireplumber.conf.d/90-airtap-no-bluetooth-audio.conf',
             b'wireplumber.profiles = {\n  main = {\n    monitor.bluez = disabled\n  }\n}\n')
    put_file(system / 'systemd/system/usbmuxd.service.d/airtap.conf',
             b'[Service]\nExecStart=\nExecStart=/usr/local/sbin/usbmuxd-iosagent --user usbmux --systemd\n')
    put_file(system / 'udev/rules.d/90-airtap-phone.rules',
             b'SUBSYSTEM=="usb", ATTR{idVendor}=="05ac", MODE="0660", GROUP="plugdev"\n')
    sudoers = b'airtap ALL=(root) NOPASSWD: /usr/local/sbin/ios-agent-usb-reset\n'
    with tempfile.NamedTemporaryFile() as candidate:
        candidate.write(sudoers)
        candidate.flush()
        runner(['visudo', '-cf', candidate.name])
    put_file(system / 'sudoers.d/airtap-usb-reset', sudoers, 0o440)
    runner(['udevadm', 'control', '--reload-rules'])
    runner(['udevadm', 'trigger', '--subsystem-match=usb'])
    runner(['systemctl', 'daemon-reload'])
    runner(['systemctl', 'restart', 'usbmuxd.service'])
    runner(['systemctl', 'restart', 'bluetooth.service'])
    put_file(config / 'hardware-prepared.json', b'{"schemaVersion":1}\n')
    return {'status': 'hardware-prepared', 'inputEnabled': False}


def start_hardware():
    """Start an already prepared binding without restarting the BLE radio."""
    values = read_settings('/etc/airtap/hardware.env')
    validate_hardware_settings(values)
    marker = Path('/etc/airtap/hardware-prepared.json')
    details = marker.lstat()
    if (not stat.S_ISREG(details.st_mode) or details.st_uid != os.geteuid() or details.st_mode & 0o022
            or json.loads(marker.read_text()) != {'schemaVersion': 1}):
        raise ValueError('Prepare hardware before starting phone setup')
    if any(active(unit) for unit in COMPETING_HID):
        raise RuntimeError('Stop competing hardware services before activation')
    run(['systemctl', 'enable', '--now', *HARDWARE_UNITS])
    return {'status': 'hardware-started', 'inputEnabled': read_settings('/etc/airtap/device.env').get('AIRTAP_INPUT_ENABLED') == 'true'}


def calibrate_phone(input_scope=None):
    """Run measured calibration under the hardware service account."""
    values = read_settings('/etc/airtap/hardware.env')
    validate_hardware_settings(values)
    from launch import interpreter
    release = Path('/opt/airtap/current').resolve(strict=True)
    python = interpreter(release)
    allowed = {'IOS_AGENT_RUN_DIR', 'IOS_AGENT_STATE_DIR', 'IOS_AGENT_LOG_DIR',
               'IOS_AGENT_CONFIG_DIR', 'IOS_AGENT_PHONE_ADDRESS', 'AIRTAP_PHONE_SERIAL',
               'AIRTAP_STOP_FILE'}
    environment = ['PATH=/usr/local/bin:/usr/bin:/bin', 'PYTHONDONTWRITEBYTECODE=1']
    environment += [key + '=' + values[key] for key in sorted(allowed) if key in values]
    if input_scope is not None:
        if not isinstance(input_scope, dict):
            raise ValueError('Invalid bounded phone setup input scope')
        expires, cancellation = input_scope.get('expiresAt'), input_scope.get('cancelFile')
        root = Path('/var/lib/airtap/permissions/retired')
        flag = Path(cancellation) if isinstance(cancellation, str) else None
        if (set(input_scope) != {'expiresAt', 'cancelFile'} or type(expires) not in {float, int}
                or not math.isfinite(expires) or not time.time() < expires <= time.time() + 120
                or flag is None or not flag.is_absolute() or flag.is_symlink()
                or flag.parent.resolve() != root.resolve() or not re.fullmatch(r'[0-9a-f]{64}\.stop', flag.name)):
            raise ValueError('Invalid bounded phone setup input scope')
        environment.append('AIRTAP_SETUP_INPUT_SCOPE=' + json.dumps(input_scope, separators=(',', ':')))
    subprocess.run(['runuser', '-u', 'airtap', '--', 'env', '-i', *environment,
                    str(python), '-m', 'airtap.hardware.calibrate'], cwd=release, check=True, timeout=180)
    return {'status': 'calibrated'}


def doctor():
    return {'system': platform.system(), 'architecture': platform.machine(),
            'commands': {name: bool(shutil.which(name)) for name in ('python3', 'ffmpeg', 'gst-launch-1.0', 'bluetoothctl', 'qvh', 'uxplay')},
            'services': {name: active(name) for name in (*COMPETING_HID, *HARDWARE_UNITS, 'airtap.service')},
            'currentRelease': Path('/opt/airtap/current').resolve().name if Path('/opt/airtap/current').exists() else None,
            'patchedUsbmuxd': Path('/usr/local/sbin/usbmuxd-iosagent').is_file()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('dependencies', 'prepare-hardware', 'start-hardware', 'calibrate', 'doctor'))
    parser.add_argument('--release', type=Path)
    parser.add_argument('--input-expires-at', type=float)
    parser.add_argument('--input-cancel-file', type=Path)
    args = parser.parse_args()
    if args.command == 'doctor':
        print(json.dumps(doctor(), indent=2))
        return
    check_platform()
    if os.geteuid() != 0:
        parser.error('run setup as root on the Pi')
    if args.command == 'dependencies':
        if not args.release:
            parser.error('dependencies requires --release /opt/airtap/releases/<name>')
        result = {'status': 'dependencies-prepared', 'environment': str(prepare_dependencies(args.release))}
    elif args.command == 'calibrate':
        if (args.input_expires_at is None) != (args.input_cancel_file is None):
            parser.error('bounded calibration requires both input scope options')
        scope = None if args.input_expires_at is None else {'expiresAt': args.input_expires_at, 'cancelFile': str(args.input_cancel_file)}
        result = calibrate_phone(scope)
    elif args.command == 'prepare-hardware':
        result = prepare_hardware(args.release)
    else:
        result = start_hardware()
    print(json.dumps(result))


if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, ValueError, OSError) as error:
        raise SystemExit(str(error))
