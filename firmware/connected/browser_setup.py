"""On a fresh universal image, offer the two setup paths on a trusted home network.

Only the signed launcher starts this process. A separate, unprivileged process
parses HTTP. The privileged side accepts one six-character proof at a time.
The iPhone app still has to complete the normal authenticated BLE grant.
"""
import hashlib
import ipaddress
import os
from pathlib import Path
import pwd
import re
import socket
import subprocess
import time

from . import DIRECTORY, choose, mode
from .console import start_local
from .phone_setup import PhoneSetup, PhoneSetupError, USBPhoneCountError
from .setup_cli import read_secret

OWNER = DIRECTORY / 'browser-owner'
READY = Path('/var/lib/supercharger-factory/ready.json')
SECRET = re.compile(r'[A-Za-z0-9_-]{43,128}')
PROOF = re.compile(r'[A-Z0-9]{6}')


def available():
    state = mode()
    return state == 'pending' or (state == 'local' and OWNER.is_file())


def local_ready():
    if read_secret():
        try:
            with socket.create_connection(('127.0.0.1', 8790), timeout=1):
                return True
        except OSError:
            pass
    return False


def local_link(proof, phone):
    """Only the original cabled phone can retry an interrupted browser setup."""
    if not available() or not PROOF.fullmatch(proof):
        return 'closed'
    serial = phone.verify_setup_phone(proof)
    if not serial:
        return 'check'
    fingerprint = hashlib.sha256(('browser-setup:' + serial).encode('ascii')).hexdigest()
    if mode() == 'pending':
        # Do not take over a concurrent CLI selection, even though both choose local.
        choose('local', exclusive=True)
        with OWNER.open('x') as record:
            record.write(fingerprint)
            record.flush()
            os.fsync(record.fileno())
    if mode() != 'local' or not OWNER.is_file() or OWNER.read_text() != fingerprint:
        return 'closed'
    if not local_ready():
        start_local()
        for _ in range(30):
            if local_ready():
                break
            time.sleep(0.5)
        else:
            return 'retry'
    secret = read_secret()
    if not secret or not SECRET.fullmatch(secret):
        return 'retry'
    # Starting the local services may take a while. Check for unplug or swap again.
    if phone.verify_setup_phone(proof) != serial:
        return 'check'
    return secret


class Broker:
    """Global rate limit, including requests from different LAN addresses."""
    def __init__(self, phone):
        self.phone = phone
        self.attempts = []

    def request(self, data):
        if not re.fullmatch(rb'[A-Z0-9]{6}', data):
            return b'check'
        now = time.monotonic()
        self.attempts = [t for t in self.attempts if t > now - 60]
        if len(self.attempts) >= 5:
            return b'wait'
        self.attempts.append(now)
        try:
            return local_link(data.decode('ascii'), self.phone).encode('ascii')
        except USBPhoneCountError as error:
            return b'no_phone' if error.count == 0 else b'multiple_phones'
        except PhoneSetupError:
            return b'check'
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
            return b'retry' if available() else b'closed'


def lan(address):
    ip = ipaddress.IPv4Address(address)
    return any(ip in ipaddress.IPv4Network(net) for net in
               ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '169.254.0.0/16', '127.0.0.0/8'))


def run():
    if not READY.is_file():
        raise RuntimeError('Waiting for first boot')
    if not available():
        return 0
    from .welcome import Server
    with Server(('', 80)) as server:
        owner, web = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        user = pwd.getpwnam('nobody')
        pid = os.fork()
        if pid == 0:
            try:
                owner.close()
                os.setgroups([])
                os.setgid(user.pw_gid)
                os.setuid(user.pw_uid)
                server.start(web)
            finally:
                os._exit(1)
        web.close()
        server.server_close()
        phone = PhoneSetup()
        broker = Broker(phone)
        with owner:
            owner.settimeout(2)
            while available():
                # Once paired, retire the proof and the welcome page permanently.
                if mode() == 'local' and phone.has_bound_phone():
                    OWNER.unlink(missing_ok=True)
                    break
                try:
                    data = owner.recv(7)
                except socket.timeout:
                    continue
                if not data:
                    return 1
                owner.sendall(broker.request(data))
    # systemd stops the HTTP child with this service.
    return 0
