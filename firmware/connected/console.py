"""Local administrator commands on the universal image. Invoked through the trusted launcher."""
import os
from pathlib import Path
import subprocess
import sys
import time

from . import choose, mode
from . import setup_cli
from .setup_activity import setup_activity


def systemctl(*args):
    subprocess.run(['systemctl', *args], check=True, timeout=60)


def start_local():
    systemctl('stop', 'supercharger-update.timer')
    systemctl('restart', 'supercharger-setup.service')
    systemctl('restart', 'supercharger-device.service')
    for _ in range(30):
        if setup_cli.read_secret():
            return
        time.sleep(1)
    raise RuntimeError('The local server has not started yet. Check supercharger-device.service.')


def main(args):
    if os.geteuid() != 0:
        raise SystemExit('Run sudo airtap on the charger.')
    if not args or args == ['--help']:
        print('sudo airtap local      Enable account-free setup on this network')
        print('sudo airtap link       Show the secret setup and MCP addresses')
        print('sudo airtap link --rotate  Revoke the old setup and MCP addresses')
        print('sudo airtap update DIR Install a signed runtime from a local directory')
        print('Other local commands: setup, status, passcode, forget')
        return 0
    if args == ['--browser-setup']:
        from .browser_setup import run
        return run()
    if not Path('/var/lib/supercharger-factory/ready.json').is_file():
        raise SystemExit('First boot has not finished yet.')
    if args == ['local']:
        if mode() == 'local' and setup_cli.read_secret():
            return setup_cli.print_link()
        if mode() not in ('pending', 'local'):
            raise SystemExit('This charger is already connected. Local control was left disabled.')
        choose('local')
        start_local()
        return setup_cli.print_link()
    if mode() != 'local':
        raise SystemExit('Local control is disabled. On a new card, choose sudo airtap local before app setup.')
    if args[0] == 'update':
        if len(args) != 2:
            raise SystemExit('Use sudo airtap update DIR with the signed release files.')
        launcher = '/usr/local/lib/supercharger-updater/ota_launch.py'
        os.execv('/usr/bin/python3', ['python3', '-B', '-E', launcher, '--local-bundle', args[1]])
    if args[0] in ('setup', 'forget', 'passcode') or args == ['link', '--rotate']:
        with setup_activity():
            return setup_cli.main(args)
    return setup_cli.main(args)


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
