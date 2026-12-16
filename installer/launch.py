#!/usr/bin/env python3
"""Run the installed AirTap release with its prepared Python environment.

systemd starts every service through this file (`launch.py mcp|setup|hid|mirror`), and the `airtap`
command runs `launch.py cli <arguments>`. Each runs in /opt/airtap/current with the virtual environment
that `bootstrap.py dependencies` built for that release's pinned requirements.
"""
import hashlib
import os
from pathlib import Path
import sys

CURRENT = Path('/opt/airtap/current')
MODULES = {
    'setup': ('airtap.charger', 'setup-service'),
    'mcp': ('airtap.charger', 'serve'),
    'hid': ('airtap.hardware.ios_agent.hid_daemon',),
    'mirror': ('airtap.hardware.ios_agent.mirror_daemon',),
}


def interpreter(release, environment_root=Path('/opt/airtap/venvs')):
    requirements = Path(release) / 'airtap/hardware/requirements.txt'
    digest = hashlib.sha256(requirements.read_bytes()).hexdigest()
    environment = Path(environment_root) / digest
    ready = environment / '.airtap-requirements-sha256'
    executable = environment / 'bin/python'
    if not executable.is_file() or not ready.is_file() or ready.read_text().strip() != digest:
        raise RuntimeError('Prepare this release with `bootstrap.py dependencies` (run install.sh again)')
    return executable


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == 'cli':
        module, arguments = ('airtap.charger',), sys.argv[2:]
    elif len(sys.argv) == 2 and sys.argv[1] in MODULES:
        module, arguments = MODULES[sys.argv[1]], []
    else:
        raise SystemExit('usage: launch.py mcp|setup|hid|mirror|cli <arguments>')
    release = CURRENT.resolve(strict=True)
    python = interpreter(release)
    os.chdir(release)
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
    os.execv(str(python), [str(python), '-m', *module, *arguments])


if __name__ == '__main__':
    main()
