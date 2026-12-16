"""Short-lived picture links, for AI apps that cannot see a picture inside a tool result.

Muse hands a tool result to its model as text, so a screenshot inside it arrives as base64 the model cannot see. It
can download a link and look at the picture. So a look can give `screen.url` instead: an address on this Pi,
`/pictures/<name>`, that opens with no secret, because the app downloads it from servers that hold none. The hosted
AirTap connector does the same, and these are its rules:

- the name is 256 random bits and says nothing about the phone or the picture;
- a link lasts LINK_SECONDS, and every link ends when the phone is given back (`clear`);
- at most MAX_LINKS at once, the oldest ending first;
- a link that has ended answers LINK_ENDED and nothing about why.
"""
from collections import OrderedDict
import secrets
import threading
import time

LINK_SECONDS = 120
MAX_LINKS = 32
LINK_ENDED = "This picture link has ended. Call airtap_observe again for the current screen and a new link."
HEADERS = (("Cache-Control", "no-store"), ("Referrer-Policy", "no-referrer"), ("X-Content-Type-Options", "nosniff"))


class Pictures:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self._links = OrderedDict()
        self._lock = threading.Lock()

    def add(self, data: bytes, mime_type: str) -> str:
        name = secrets.token_urlsafe(32)
        with self._lock:
            self._links[name] = (self.clock() + LINK_SECONDS, data, mime_type)
            while len(self._links) > MAX_LINKS:
                self._links.popitem(last=False)
        return name

    def get(self, name: str):
        """(bytes, mime type) while the link lasts, else None."""
        with self._lock:
            found = self._links.get(name)
            if found is None:
                return None
            if found[0] <= self.clock():
                del self._links[name]
                return None
            return found[1], found[2]

    def clear(self) -> None:
        with self._lock:
            self._links.clear()
