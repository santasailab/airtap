"""Account-free first boot. Runs without privileges; never sees the full phone serial."""
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import subprocess
import threading

from .browser_setup import SECRET, lan
from .welcome_page import PAGE

HOME = """
<div class="intro">
  <h1>Set up your AirTap</h1>
  <p id="lede">Choose how you want to connect to your iPhone.</p>
</div>
<nav class="choices" aria-label="Setup options">
  <a href="/local" class="card">
    <span class="icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"
      stroke-linecap="round" aria-hidden="true">
      <rect x="2" y="4" width="20" height="14" rx="2.5"/><path d="M8 21h8m-4-3v3M6 9l3 2.5L6 14m6 0h4"/>
    </svg></span>
    <h2>Local control</h2>
    <p>Run AirTap on your Pi and connect your own AI. No AirTap account needed.</p>
    <span class="go">Set up locally</span>
  </a>
  <a href="/connect" class="card">
    <span class="icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"
      stroke-linecap="round" aria-hidden="true">
      <rect x="5.5" y="1.5" width="13" height="21" rx="3"/><path d="M10 4h4m-3 15.5h2"/>
    </svg></span>
    <h2>AirTap Connect</h2>
    <p>Use the AirTap iPhone app with your account and get automatic updates.</p>
    <span class="go">See app setup</span>
  </a>
</nav>
<p class="note">You can explore both options now. Switching after setup means erasing the card and pairing again.</p>"""
BACK = '<div class="panel"><a class="back" href="/">← Setup options</a><section class="card">'
CONNECT = BACK + """
<h1>AirTap Connect</h1>
<ol class="guide">
  <li>Open the AirTap app on your iPhone and sign in or create an account.</li>
  <li>Choose <strong>Add an AirTap</strong>. Plug your unlocked iPhone into this Pi with a USB data cable.</li>
  <li>Follow the app to pair over Bluetooth, join Wi-Fi and turn on phone control.</li>
</ol>
</section>
<p class="note">Only the app can connect your account. This page closes when the app authorizes setup.</p></div>"""
LOCAL = BACK + """
<h1>Local control</h1>
<p>Confirm which iPhone you want to use with this Pi.</p>
<ol class="guide">
  <li>Connect your unlocked iPhone to the Pi with a USB data cable. Tap <strong>Trust</strong> if asked.</li>
  <li>Open <strong>Settings › General › About</strong> on your iPhone and find <strong>Serial Number</strong>.</li>
</ol>
<form action="/local" method="post" autocomplete="off">
  <!-- feedback -->
  <label for="proof">Last six characters of the serial number</label>
  <input id="proof" type="text" name="proof" required minlength="6" maxlength="6" aria-describedby="privacy"
   pattern="[A-Za-z0-9]{6}" autocapitalize="characters" autocomplete="off" spellcheck="false">
  <p class="hint" id="privacy">The Pi checks these characters over USB. Use a trusted network because this page uses unencrypted HTTP.</p>
  <button class="primary" type="submit">Continue with local control</button>
</form>
</section>
<p class="note">Choosing local control disables AirTap Connect on this installation. Switching requires a fresh flash.</p></div>"""
ERRORS = {
    'no_phone': 'No iPhone detected. Connect your unlocked iPhone to the Pi with a USB data cable, then try again.',
    'multiple_phones': 'More than one iPhone detected. Disconnect the other phones, then try again.',
    'check': 'Check the six characters, unlock the iPhone and confirm Trust. Then try again.',
    'wait': 'Too many attempts. Wait a minute before trying again.',
    'retry': 'The Pi is still getting ready. Leave the iPhone connected and try again in a moment.',
    'closed': 'Another setup has already started. Continue on the original device.',
}


class Handler(BaseHTTPRequestHandler):
    timeout = 8

    def log_message(self, *args):
        pass

    def send_error(self, code, *args):
        self.page('Request unavailable.', code)

    def page(self, content, status=200):
        body = PAGE.replace('<!-- content -->', content).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        # Browsers also apply this policy to the Origin of form submissions.
        # Keep it on our own POST. Send no referrer to the separate control port.
        self.send_header('Referrer-Policy', 'same-origin')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'none'; img-src data:; style-src 'unsafe-inline'; "
                         "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def valid_host(self):
        our_ip = self.connection.getsockname()[0]
        hosts = self.headers.get_all('Host', [])
        return (len(hosts) == 1 and hosts[0].lower().removesuffix(':80') in ('airtap.local', our_ip)
                and lan(our_ip) and lan(self.client_address[0]))

    def do_GET(self):
        if not self.valid_host():
            return self.send_error(403)
        content = {'/': HOME, '/local': LOCAL, '/connect': CONNECT}.get(self.path)
        if content is None:
            return self.send_error(404)
        self.page(content)

    def do_POST(self):
        if (not self.valid_host() or self.path != '/local'
                or self.headers.get_all('Origin') != ['http://' + self.headers['Host'].lower().removesuffix(':80')]
                or self.headers.get_all('Content-Type') != ['application/x-www-form-urlencoded']
                or self.headers.get_all('Content-Length') != ['12'] or 'Transfer-Encoding' in self.headers):
            return self.send_error(403)
        match = re.fullmatch(rb'proof=([A-Za-z0-9]{6})', self.rfile.read(12))
        if not match:
            return self.send_error(400)
        reply = self.server.confirm(match[1].upper())
        if not SECRET.fullmatch(reply):
            message = ERRORS.get(reply, ERRORS['retry'])
            alert = f'<p class="banner" role="alert">{message}</p>'
            return self.page(LOCAL.replace('<!-- feedback -->', alert), 429 if reply == 'wait' else 409)
        # Never put a secret in a redirect derived from Host, or in a public GET response.
        ip = self.connection.getsockname()[0]
        self.page(f"""<div class="panel"><section class="card">
<h1>Local control is on</h1>
<p>Next, pair Bluetooth and calibrate your pointer. Keep your iPhone plugged in.</p>
<a class="primary" href="http://{ip}:8790/setup/{reply}">Open phone setup</a>
</section><p class="note">Bookmark the next page. Its private link controls your phone. Keep it to yourself.</p></div>""")


class Server(ThreadingHTTPServer):
    def __init__(self, address):
        self.slots = threading.BoundedSemaphore(12)
        self.lock = threading.Lock()
        super().__init__(address, Handler)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            return self.shutdown_request(request)
        super().process_request(request, address)

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()

    def confirm(self, proof):
        if not self.lock.acquire(blocking=False):
            return 'retry'
        try:
            self.channel.sendall(proof)
            return self.channel.recv(160).decode('ascii')
        finally:
            self.lock.release()

    def start(self, channel):
        self.channel = channel
        threading.Thread(target=asyncio.run, args=(advertise(),), daemon=True).start()
        self.serve_forever()


def addresses():
    # Announce on the attached home network only. Keep the unique system hostname.
    data = subprocess.check_output(['/usr/sbin/ip', '-j', '-4', 'address', 'show', 'up'], timeout=5)
    return {(link['ifindex'], addr['local']) for link in json.loads(data)
            if link['ifname'].startswith(('eth', 'en', 'wl'))
            for addr in link['addr_info'] if lan(addr['local'])}


async def announce(bus, ips):
    from dbus_fast import Message, MessageType

    async def call(path, interface, member, signature='', body=None):
        response = await bus.call(Message(destination='org.freedesktop.Avahi', path=path,
                                          interface='org.freedesktop.Avahi.' + interface, member=member,
                                          signature=signature, body=body or []))
        if response.message_type == MessageType.ERROR:
            raise RuntimeError('Local name unavailable')
        return response.body

    group, = await call('/', 'Server', 'EntryGroupNew')
    for index, ip in ips:
        # AVAHI_PROTO_INET, AVAHI_PUBLISH_NO_REVERSE. Never replace the Pi's reverse mapping.
        await call(group, 'EntryGroup', 'AddAddress', 'iiuss', [index, 0, 16, 'airtap.local', ip])
    await call(group, 'EntryGroup', 'Commit')
    while ips == addresses():
        await asyncio.sleep(5)
        state, = await call(group, 'EntryGroup', 'GetState')
        if state in (3, 4):  # collision or failure
            return


async def advertise():
    from dbus_fast import BusType
    from dbus_fast.aio import MessageBus
    while True:
        bus = None
        try:
            ips = addresses()
            if ips:
                bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
                await announce(bus, ips)
        except (OSError, RuntimeError, EOFError, ValueError, subprocess.SubprocessError):
            pass  # The IP address still works while Avahi or DHCP restarts.
        finally:
            if bus is not None:
                bus.disconnect()
        await asyncio.sleep(3)
