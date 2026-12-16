"""The iPhone passcode and app sign-ins this charger keeps for the people who use it.

No server keeps a copy. The app seals each one to this charger's own key; the server passes it on in the answer to
a report and holds nothing; it stays here, in the state directory, sealed as it arrived. The charger tells the
server which ones it holds, never what is in them, and opens one only in memory, to type it. A card that was wiped
or replaced holds none, and says so.

There is one way out for what is kept here: the keyboard. A password kept on the Pi can be used only through a
command that types it on the phone directly, and there is no way for one to reach a server. So nothing reads,
exports or returns a kept copy or what is in it. `report` gives ids, app names and flags. The two `..._to_type`
methods are the only ones that open a copy, and their only callers are the unlock and the `type_secret` of a task
the server sent (`grants.py`), which hand the words to the HID keyboard and nowhere else. The hosted product's
tests fail if any other code calls them, or if a kept value turns up in anything the charger sends, logs or writes.
"""

import json
import os
import re
import threading
from pathlib import Path

from .unlock import UnlockUnavailable

# The server names each copy when it passes it on. A request to use or forget one names it back, so a copy that was
# replaced meanwhile is never the one typed or dropped.
COPY_ID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
MOST_USERS, MOST_APPS, MOST_CHANGES = 20, 200, 50


def _text(value, most) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= most


def _copy_id(value) -> bool:
    return isinstance(value, str) and COPY_ID.fullmatch(value) is not None


def _valid_save(item) -> bool:
    if not isinstance(item, dict) or not _text(item.get("userId"), 256) or not _copy_id(item.get("id")):
        return False
    if set(item) == {"userId", "id", "passcode"}:
        return isinstance(item["passcode"], dict)
    return (set(item) - {"username"} == {"userId", "id", "app", "savedAt", "password"} and _text(item["app"], 80)
            and _text(item["savedAt"], 40) and isinstance(item["password"], dict)
            and isinstance(item.get("username", {}), dict))


def _valid_forget(item) -> bool:
    if not isinstance(item, dict) or not _text(item.get("userId"), 256):
        return False
    if set(item) == {"userId"}:
        return True
    if item.get("failed", True) is not True:
        return False
    keys = set(item) - {"failed"}
    if keys == {"userId", "passcode"}:
        return _copy_id(item["passcode"])
    return keys == {"userId", "app", "id"} and _text(item["app"], 80) and _copy_id(item["id"])


def valid_changes(value) -> bool:
    """`secrets` in the server's answer to a report: copies to keep (`save`) and copies to drop (`forget`)."""
    return (isinstance(value, dict) and set(value) <= {"save", "forget"}
            and all(isinstance(value[key], list) and len(value[key]) <= MOST_CHANGES for key in value)
            and all(_valid_save(item) for item in value.get("save", ()))
            and all(_valid_forget(item) for item in value.get("forget", ())))


class SavedSecrets:
    """One file, private to the charger service: `{"users": {userId: {"passcode": copy, "apps": {name: copy}}}}`.

    A copy is `{"id", "sealed"}` for the passcode and `{"id", "savedAt", "password", "username"?}` for an app, each
    part sealed as the app made it. One that stopped working is kept as `{"id", "failed": true, ...}` with nothing
    sealed in it, so the person is told to enter it again and it is never typed twice.
    """

    def __init__(self, path: Path, unlock_key, device_id: str):
        self.path, self.key, self.device_id = Path(path), unlock_key, device_id
        self._lock = threading.Lock()
        self._users = self._load()

    def _load(self) -> dict:
        try:
            descriptor = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(descriptor, "r", encoding="utf-8") as file:
                users = json.load(file).get("users")
        except (OSError, ValueError, AttributeError):
            return {}  # nothing kept yet, or a file that cannot be read: either way this charger holds nothing
        return users if isinstance(users, dict) and all(isinstance(entry, dict) for entry in users.values()) else {}

    def _keep(self):
        temporary = self.path.with_name(self.path.name + ".new")
        descriptor = os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump({"users": self._users}, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, self.path)

    def _unusable(self, copy, part) -> bool:
        # A charger that made a new key can no longer open what was sealed to the old one.
        sealed = copy.get(part)
        return bool(copy.get("failed")) or not isinstance(sealed, dict) or sealed.get("key") != self.key.public

    def report(self) -> list:
        """What is held, for the server: who, which apps, and each copy's id. Never a value, sealed or not."""
        with self._lock:
            held = []
            for user_id in sorted(self._users):
                entry = self._users[user_id]
                item = {"userId": user_id, "apps": []}
                passcode = entry.get("passcode")
                if passcode:
                    item["passcode"] = {"id": passcode["id"], **({"failed": True} if self._unusable(passcode, "sealed") else {})}
                for app in sorted(entry.get("apps", {})):
                    copy = entry["apps"][app]
                    item["apps"].append({"app": app, "id": copy["id"], "username": bool(copy.get("username")),
                                         "savedAt": copy["savedAt"],
                                         **({"failed": True} if self._unusable(copy, "password") else {})})
                held.append(item)
            return held

    def apply(self, changes) -> bool:
        """Keep and drop what the server's answer says. True when what is held changed, so it is reported again."""
        if not valid_changes(changes):
            raise ValueError("The saved-secret changes are invalid")
        with self._lock:
            before = json.dumps(self._users, sort_keys=True)
            for item in changes.get("save", ()):
                self._save(item)
            for item in changes.get("forget", ()):
                self._forget(item)
            self._users = {user_id: entry for user_id, entry in self._users.items()
                           if entry.get("passcode") or entry.get("apps")}
            if json.dumps(self._users, sort_keys=True) == before:
                return False
            try:
                self._keep()
            except OSError:
                # A card that cannot be written keeps what it had. Nothing new is reported as kept, so the server's
                # save fails in words for the person, and the link to the server stays up.
                self._users = self._load()
                return False
            return True

    def _save(self, item):
        entry = self._users.get(item["userId"])
        if entry is None and len(self._users) >= MOST_USERS:
            return
        try:
            # Only what this charger can open and type is kept: anything else would be a copy that never works.
            if "passcode" in item:
                self.key.open(item["passcode"], self.device_id)
                copy = {"id": item["id"], "sealed": item["passcode"]}
            else:
                self.key.open_secret(item["password"], self.device_id)
                copy = {"id": item["id"], "savedAt": item["savedAt"], "password": item["password"]}
                if item.get("username"):
                    self.key.open_secret(item["username"], self.device_id)
                    copy["username"] = item["username"]
        except UnlockUnavailable:
            return
        entry = self._users.setdefault(item["userId"], {})
        if "passcode" in item:
            entry["passcode"] = copy
        else:
            apps = entry.setdefault("apps", {})
            if item["app"] in apps or len(apps) < MOST_APPS:
                apps[item["app"]] = copy

    def _forget(self, item):
        entry = self._users.get(item["userId"])
        if entry is None:
            return
        if set(item) == {"userId"}:
            del self._users[item["userId"]]
            return
        if "passcode" in item:
            held, copy_id = entry.get("passcode"), item["passcode"]
        else:
            held, copy_id = entry.get("apps", {}).get(item["app"]), item["id"]
        if not held or held["id"] != copy_id:
            return  # replaced since the server asked: the newer copy stays
        failed = {"id": copy_id, "failed": True} if item.get("failed") else None
        if "passcode" in item and failed:
            entry["passcode"] = failed
        elif "passcode" in item:
            del entry["passcode"]
        elif failed:
            entry["apps"][item["app"]] = {**failed, "savedAt": held["savedAt"], "username": bool(held.get("username"))}
        else:
            del entry["apps"][item["app"]]

    def passcode_to_type(self, user_id: str, copy_id: str) -> str:
        """This person's saved passcode, opened in memory for the keyboard to type in one unlock. Never for anything else."""
        with self._lock:
            copy = self._users.get(user_id, {}).get("passcode")
        if not copy or copy["id"] != copy_id or copy.get("failed"):
            raise UnlockUnavailable("The saved passcode is not on this charger")
        return self.key.open(copy["sealed"], self.device_id)

    def sign_in_to_type(self, user_id: str, app: str, part: str, copy_id: str) -> str:
        """One part of this person's saved sign-in for an app, opened in memory for the keyboard to type once. Never for anything else."""
        with self._lock:
            copy = self._users.get(user_id, {}).get("apps", {}).get(app)
        if part not in ("username", "password") or not copy or copy["id"] != copy_id or copy.get("failed") or not copy.get(part):
            raise UnlockUnavailable("The saved sign-in is not on this charger")
        return self.key.open_secret(copy[part], self.device_id)
