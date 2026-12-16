"""Owner-authorized setup packets; no phone or network effects live in this module."""

import asyncio
import base64
from collections import OrderedDict
from dataclasses import dataclass, field
import hashlib
import hmac
import inspect
import json
import os
import re
import time
from typing import Optional
import uuid

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


PROTOCOL = "supercharger-setup-v1"
MAX_AGE = 300
REFRESH_AGE = 120
MAX_PRIOR_CHALLENGES = 2
MAX_PACKET = 4096
MAX_SCAN_NETWORKS = 12
MAX_SCAN_RESULT_BYTES = 2300
MAX_PEERS = 8
MAX_RESULTS = 4
RESULT_AGE = 600
UPLOAD_AGE = 30
COMPLETION_DOMAIN = b"supercharger-setup-completion-v1\0"
# The backend stamps a permission's `iat` in whole seconds from its own clock. The Pi has no clock
# battery and can trail by a fraction of a second after an NTP sync, so a fresh permission may look
# issued slightly in the future. Accept up to this much; expiry stays exact.
CLOCK_SKEW_SECONDS = 5


class SetupError(RuntimeError):
    def __init__(self, code="invalid_request", instruction="Reconnect and authorize setup again."):
        self.code, self.instruction = code, instruction
        super().__init__(instruction)


def b64url(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def decode64(value, size=None):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,8192}", value):
        raise SetupError()
    try:
        raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except ValueError:
        raise SetupError() from None
    if b64url(raw) != value or (size is not None and len(raw) != size):
        raise SetupError()
    return raw


def json_bytes(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")


def strict_json(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise SetupError()
            result[key] = value
        return result
    try:
        value = json.loads(raw, object_pairs_hook=unique, parse_constant=lambda _: (_ for _ in ()).throw(SetupError()))
    except (ValueError, UnicodeError, RecursionError):
        raise SetupError() from None
    if not isinstance(value, dict):
        raise SetupError()
    return value


def derive_setup_key(raw):
    if not isinstance(raw, bytes) or len(raw) != 32:
        raise ValueError("A separate root-only 32-byte setup key is required")
    return hmac.digest(raw, b"supercharger-device-setup-v1", "sha256")


def completion_receipt(key, device_id, hold_id, challenge, request_id, phone_id=None, *, cable_confirmed=False):
    """A terminal-operation proof the app can relay without possessing its key."""
    payload = {"v": 1, "deviceId": device_id, "holdId": hold_id, "challenge": challenge, "requestId": request_id}
    if phone_id:
        payload["phoneId"] = phone_id
        if cable_confirmed:
            payload["cableConfirmed"] = True
    body = json_bytes(payload)
    receipt = b64url(body) + "." + b64url(hmac.digest(key, COMPLETION_DOMAIN + body, "sha256"))
    if len(receipt) > 512:
        # Only long device ids get here; the machine call still carries phoneId and cableConfirmed.
        if cable_confirmed and phone_id:
            return completion_receipt(key, device_id, hold_id, challenge, request_id, phone_id, cable_confirmed=False)
        if phone_id:
            return completion_receipt(key, device_id, hold_id, challenge, request_id)
    return receipt


def decrypt_jwe(packet, key, typ):
    if not isinstance(packet, str) or len(packet) > MAX_PACKET:
        raise SetupError()
    parts = packet.split(".")
    if len(parts) != 5 or parts[1] != "":
        raise SetupError()
    protected, _, nonce, ciphertext, tag = parts
    header = strict_json(decode64(protected))
    if header != {"alg": "dir", "enc": "A256GCM", "typ": typ}:
        raise SetupError()
    try:
        plaintext = AESGCM(key).decrypt(decode64(nonce, 12), decode64(ciphertext) + decode64(tag, 16), protected.encode("ascii"))
    except (InvalidTag, ValueError):
        raise SetupError("not_authorized") from None
    return strict_json(plaintext)


def encrypt_jwe(value, key, typ):
    protected = b64url(json_bytes({"alg": "dir", "enc": "A256GCM", "typ": typ}))
    nonce = os.urandom(12)
    sealed = AESGCM(key).encrypt(nonce, json_bytes(value), protected.encode("ascii"))
    return ".".join((protected, "", b64url(nonce), b64url(sealed[:-16]), b64url(sealed[-16:]))).encode("ascii")


def validate_action(action, scope):
    if not isinstance(action, dict):
        raise SetupError()
    if scope == "phone.setup" and isinstance(action.get("kind"), str) and action["kind"] in {"phone.status", "phone.bind", "phone.prepare", "phone.complete", "private.link", "private.rotate"}:
        if set(action) != {"kind"}:
            raise SetupError()
        return action
    if scope == "wifi.configure" and action == {"kind": "wifi.scan"}:
        return action
    if scope != "wifi.configure" or set(action) != {"kind", "ssid", "password", "security"} or action["kind"] != "wifi.configure":
        raise SetupError("wrong_scope")
    ssid, password, security = action["ssid"], action["password"], action["security"]
    if not isinstance(ssid, str) or any(0xD800 <= ord(char) <= 0xDFFF for char in ssid) or not 1 <= len(ssid.encode("utf-8")) <= 32 or "\0" in ssid:
        raise SetupError("invalid_wifi", "Enter a valid Wi-Fi network name.")
    if not isinstance(password, str) or any(0xD800 <= ord(char) <= 0xDFFF for char in password) or "\0" in password:
        raise SetupError("invalid_wifi", "Enter a valid Wi-Fi password.")
    if security == "open":
        valid = password == ""
    elif security == "wpa-psk":
        valid = bool(re.fullmatch(r"[0-9a-fA-F]{64}", password)) or (password.isascii() and 8 <= len(password) <= 63)
    elif security == "sae":
        valid = 1 <= len(password.encode("utf-8")) <= 128
    else:
        valid = False
    if not valid:
        raise SetupError("invalid_wifi", "Check the Wi-Fi security and password.")
    return action


def validate_scan_result(value):
    """Keep nearby network names inside the authenticated, bounded scan result."""
    if (not isinstance(value, dict) or set(value) != {"stage", "instruction", "networks", "truncated"}
            or value["stage"] != "wifi_networks" or not isinstance(value["instruction"], str)
            or len(value["instruction"]) > 300 or type(value["truncated"]) is not bool
            or not isinstance(value["networks"], list) or len(value["networks"]) > MAX_SCAN_NETWORKS):
        raise SetupError("operation_failed", "Wi-Fi networks could not be read. Try again.")
    seen = set()
    for network in value["networks"]:
        if (not isinstance(network, dict) or set(network) != {"ssid", "security", "signal", "selectable"}
                or not isinstance(network["ssid"], str) or not network["ssid"].isprintable()
                or not 1 <= len(network["ssid"].encode("utf-8")) <= 32
                or not isinstance(network["security"], str) or network["security"] not in {"open", "wpa-psk", "sae", "unsupported"}
                or type(network["signal"]) is not int or not 0 <= network["signal"] <= 100
                or type(network["selectable"]) is not bool
                or network["selectable"] != (network["security"] != "unsupported")):
            raise SetupError("operation_failed", "Wi-Fi networks could not be read. Try again.")
        identity = network["ssid"], network["security"]
        if identity in seen:
            raise SetupError("operation_failed", "Wi-Fi networks could not be read. Try again.")
        seen.add(identity)
    if len(json_bytes(value)) > MAX_SCAN_RESULT_BYTES:
        raise SetupError("operation_failed", "Wi-Fi networks could not be read. Try again.")
    return value


@dataclass(frozen=True)
class SetupAuthorization:
    deadline: float
    clock: object
    require_cable_proof: bool = False

    def remaining_seconds(self):
        return max(0.0, self.deadline - self.clock())

    def ensure_authorized(self):
        if self.remaining_seconds() <= 0:
            raise SetupError("authorization_expired")


@dataclass
class _Result:
    key: bytes
    value: bytes
    expires: float
    pending: bool = True


@dataclass
class _Peer:
    challenge: str
    issued: float
    seen: float
    consumed: bool = False
    previous_challenges: OrderedDict = field(default_factory=OrderedDict)
    results: OrderedDict = field(default_factory=OrderedDict)
    latest: Optional[str] = None
    upload: Optional[bytearray] = None
    upload_size: int = 0
    upload_at: float = 0
    committed: bool = False  # the last commit frame was accepted: one sent again is a lost acknowledgment
    identity_snapshot: Optional[bytes] = None
    result_snapshot: Optional[bytes] = None
    result_offset: int = 0
    completion_snapshot: bytes = b""


class SetupService:
    """One bounded setup operation, with per-peer challenges and passive retry results."""

    def __init__(self, device_id, key, dispatch, *, clock=time.monotonic, completed=None,
                 bluetooth_name="AirTap", phone_id=None, cable_confirmed=None,
                 on_result_ready=None, enrollment_public_key=None):
        if not isinstance(device_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", device_id):
            raise ValueError("A valid device identity is required")
        if not isinstance(key, bytes) or len(key) != 32:
            raise ValueError("A separate root-only 32-byte setup key is required")
        self.device_id, self.key, self.dispatch, self.clock = device_id, derive_setup_key(key), dispatch, clock
        if not isinstance(bluetooth_name, str) or not bluetooth_name.isprintable() or not 1 <= len(bluetooth_name.encode("utf-8")) <= 64:
            raise ValueError("A bounded public Bluetooth name is required")
        self.bluetooth_name = bluetooth_name
        self.enrollment_public_key = decode64(enrollment_public_key, 32) if enrollment_public_key is not None else None
        # completed(hold_id, phone_id[, cable_confirmed]) releases the hold; phone_id() and cable_confirmed() report the finished phone step.
        self.completed, self.phone_id, self.cable_confirmed = completed, phone_id, cable_confirmed
        self.on_result_ready = on_result_ready
        self.peers = OrderedDict()
        self._task = None
        self.latest_completion = b""
        self._notifications = set()

    def _peer(self, peer, create=False):
        now = self.clock()
        for name, state in list(self.peers.items()):
            for challenge, issued in list(state.previous_challenges.items()):
                if now - issued >= MAX_AGE:
                    del state.previous_challenges[challenge]
            for digest, result in list(state.results.items()):
                if not result.pending and result.expires <= now:
                    del state.results[digest]
            if state.upload is not None and now - state.upload_at >= UPLOAD_AGE:
                state.upload = None
            if now - state.seen >= RESULT_AGE and not any(item.pending for item in state.results.values()):
                del self.peers[name]
        if not isinstance(peer, str) or not 1 <= len(peer) <= 256:
            raise SetupError()
        state = self.peers.get(peer)
        if state is None:
            if not create:
                raise SetupError("challenge_required")
            if len(self.peers) >= MAX_PEERS:
                raise SetupError("busy", "Try Bluetooth setup again shortly.")
            state = _Peer(b64url(os.urandom(32)), now, now)
            self.peers[peer] = state
        state.seen = now
        return state

    def identity(self, peer):
        state = self._peer(peer, create=True)
        # A challenge that has been used is replaced even while the step that used it still runs. That
        # step keeps its own result and receipt; the next one needs a challenge of its own. Earlier,
        # it was replaced only once nothing was running, so an app that connected again
        # during a long pairing step (Trust, then Pair: 39 s) was handed the used challenge, and the
        # step it sent next was refused as expired: "The Bluetooth connection failed." after a pairing
        # that had worked.
        if state.upload is None and (state.consumed or (self.clock() - state.issued >= MAX_AGE
                                                         and not any(item.pending for item in state.results.values()))):
            self._refresh_challenge(state)
        return {"protocol": PROTOCOL, "deviceId": self.device_id, "challenge": state.challenge,
                "maxAgeSeconds": MAX_AGE, "bluetoothName": self.bluetooth_name}

    def _refresh_challenge(self, state, preserve=False):
        if preserve:
            state.previous_challenges[state.challenge] = state.issued
            while len(state.previous_challenges) > MAX_PRIOR_CHALLENGES:
                state.previous_challenges.popitem(last=False)
        state.challenge, state.issued, state.consumed = b64url(os.urandom(32)), self.clock(), False

    def read_identity(self, peer, offset=0):
        state = self._peer(peer, create=True)
        if offset == 0:
            if (not state.consumed and REFRESH_AGE <= self.clock() - state.issued < MAX_AGE
                    and state.upload is None and not any(item.pending for item in state.results.values())):
                # A fresh read can precede a new grant after time spent entering
                # Wi-Fi details. Earlier grants keep only their original lifetime.
                self._refresh_challenge(state, preserve=True)
            state.identity_snapshot = json_bytes(self.identity(peer))
        if state.identity_snapshot is None or not 0 <= offset <= len(state.identity_snapshot):
            raise SetupError("invalid_offset")
        return state.identity_snapshot[offset:offset + 512]

    def read_enrollment(self, peer, offset=0):
        state = self._peer(peer)
        if (self.enrollment_public_key is None or state.identity_snapshot is None
                or state.consumed or self.clock() - state.issued >= MAX_AGE):
            raise SetupError("challenge_required")
        proof = hmac.digest(self.key, b"airtap-device-enrollment-proof-v1\0" + decode64(state.challenge, 32), "sha256")
        value = self.enrollment_public_key + proof
        if not 0 <= offset <= len(value):
            raise SetupError("invalid_offset")
        return value[offset:]

    def submit(self, peer, packet):
        state = self._peer(peer)
        if not isinstance(packet, bytes) or not 1 <= len(packet) <= MAX_PACKET:
            raise SetupError()
        digest = hashlib.sha256(packet).hexdigest()
        # The exact bytes find their result over any connection: a peer is a BlueZ device path, and the phone's
        # changes when its old pairing is removed mid-step (Forget This Device, then Pair: one
        # phone was sent back on every Try again). Only the sender has the bytes; the result is sealed to their key.
        known = next((peer.results[digest] for peer in (state, *self.peers.values()) if digest in peer.results), None)
        if known is not None:
            state.results[digest], state.latest = known, digest
            return known.value
        envelope = strict_json(packet)
        if set(envelope) != {"grant", "command"}:
            raise SetupError()
        grant = decrypt_jwe(envelope["grant"], self.key, "supercharger-setup+jwe")
        required_grant = {"v", "deviceId", "challenge", "scope", "sessionKey", "maxAgeSeconds", "holdId"}
        if (not required_grant <= set(grant) <= (required_grant | {"requireCableProof"})
                or ("requireCableProof" in grant and grant["requireCableProof"] is not True)
                or type(grant["v"]) is not int or grant["v"] != 1 or grant["deviceId"] != self.device_id
                or not isinstance(grant["challenge"], str) or type(grant["maxAgeSeconds"]) is not int
                or grant["maxAgeSeconds"] != MAX_AGE or not isinstance(grant["scope"], str)
                or grant["scope"] not in {"wifi.configure", "phone.setup"}
                or (grant.get("requireCableProof") is True and grant["scope"] != "phone.setup")):
            raise SetupError("not_authorized")
        try:
            if not isinstance(grant["holdId"], str) or str(uuid.UUID(grant["holdId"])) != grant["holdId"]:
                raise ValueError()
        except (ValueError, AttributeError):
            raise SetupError("not_authorized") from None
        challenge = grant["challenge"]
        decode64(challenge, 32)
        current = challenge == state.challenge
        issued = state.issued if current else state.previous_challenges.get(challenge)
        if issued is None:
            raise SetupError("not_authorized")
        if (current and state.consumed) or self.clock() - issued >= MAX_AGE:
            raise SetupError("authorization_expired")
        session_key = decode64(grant["sessionKey"], 32)
        command = decrypt_jwe(envelope["command"], session_key, "supercharger-command+jwe")
        if (set(command) != {"v", "deviceId", "challenge", "action"} or type(command["v"]) is not int
                or command["v"] != 1 or command["deviceId"] != self.device_id or command["challenge"] != challenge):
            raise SetupError("not_authorized")
        action = validate_action(command["action"], grant["scope"])
        if self._task is not None and not self._task.done():
            raise SetupError("busy", "Wait for the current setup step to finish.")
        authorization = SetupAuthorization(issued + MAX_AGE, self.clock,
                                           require_cable_proof=grant.get("requireCableProof") is True)
        authorization.ensure_authorized()
        # Consume before scheduling any external effect; only exact bytes can retrieve this result again.
        if current:
            state.consumed = True
        else:
            del state.previous_challenges[challenge]
        binding = {"v": 1, "deviceId": self.device_id, "challenge": challenge}
        result = _Result(session_key, encrypt_jwe({**binding, "status": "pending", "requestId": digest}, session_key,
                                                "supercharger-result+jwe"), self.clock() + RESULT_AGE)
        state.results[digest], state.latest = result, digest
        while len(state.results) > MAX_RESULTS:
            state.results.popitem(last=False)
        self._task = asyncio.create_task(self._perform(action, authorization, result, digest, grant["holdId"], binding))
        return result.value

    async def _perform(self, action, authorization, result, digest, hold_id, binding):
        cancelled = False
        try:
            authorization.ensure_authorized()
            value = await self.dispatch(action, authorization)
            if action["kind"] == "wifi.scan":
                validate_scan_result(value)
            elif (not isinstance(value, dict) or not set(value) <= {"stage", "instruction", "inputEnabled", "complete", "pairingSeconds", "bluetoothName", "privateLink"}
                    or not isinstance(value.get("stage"), str) or not re.fullmatch(r"[a-z_]{1,48}", value["stage"])
                    or not isinstance(value.get("instruction"), str) or len(value["instruction"]) > 300
                    or any(type(value[name]) is not bool for name in ("inputEnabled", "complete") if name in value)
                    or ("pairingSeconds" in value and (type(value["pairingSeconds"]) is not int or not 1 <= value["pairingSeconds"] <= 180))
                    or ("bluetoothName" in value and (not isinstance(value["bluetoothName"], str)
                        or not 1 <= len(value["bluetoothName"]) <= 64 or not value["bluetoothName"].isprintable()))
                    # A private charger's address for the owner's AI (network_setup.hand_over), sealed to this app.
                    or ("privateLink" in value and (not isinstance(value["privateLink"], str)
                        or not re.fullmatch(r"https://[a-z0-9.-]+\.ts\.net/mcp(/[A-Za-z0-9_-]{43,})?", value["privateLink"])
                        or len(value["privateLink"]) > 300))):
                raise SetupError("operation_failed", "Setup did not complete. Try again.")
            payload = {**binding, "status": "complete", "requestId": digest, "result": value}
        except asyncio.CancelledError:
            cancelled = True
            payload = {**binding, "status": "failed", "requestId": digest, "code": "operation_cancelled",
                       "instruction": "Setup stopped. Reconnect and authorize setup again."}
        except Exception as error:
            safe = error if isinstance(error, SetupError) else SetupError("operation_failed", "Setup did not complete. Try again.")
            payload = {**binding, "status": "failed", "requestId": digest, "code": safe.code, "instruction": safe.instruction}
        # Dispatch has returned or finished cancellation cleanup, so privileged
        # work no longer owns the setup lock. The phone can relay this proof
        # even when the charger cannot reach the backend yet. Pending work never
        # publishes its receipt, and the app's session key cannot forge one.
        phone = self.phone_id() if self.phone_id is not None else None
        confirmed = bool(phone and self.cable_confirmed is not None and self.cable_confirmed())
        receipt = completion_receipt(self.key, self.device_id, hold_id, binding["challenge"], digest, phone,
                                     cable_confirmed=confirmed).encode("ascii")
        self.latest_completion = receipt
        result.value = encrypt_jwe(payload, result.key, "supercharger-result+jwe")
        if len(result.value) > MAX_PACKET:
            result.value = encrypt_jwe({**binding, "status": "failed", "requestId": digest,
                "code": "invalid_result", "instruction": "Check the app for the charger's setup status."}, result.key, "supercharger-result+jwe")
        result.pending = False
        if self.on_result_ready is not None:
            try:
                self.on_result_ready()
            except Exception:
                pass  # Notifications only accelerate polling; clients still read Result directly.
        if self.completed is not None and len(self._notifications) < MAX_RESULTS:
            task = asyncio.create_task(self._notify_completion(hold_id, phone, confirmed))
            self._notifications.add(task)
            task.add_done_callback(self._notifications.discard)
        if cancelled:
            raise asyncio.CancelledError()

    async def _notify_completion(self, hold_id, phone, confirmed=False):
        try:
            params = inspect.signature(self.completed).parameters.values()
            accepts_confirmed = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params) or len(
                [p for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
            ) >= 3
            call = self.completed(hold_id, phone, confirmed) if accepts_confirmed else self.completed(hold_id, phone)
            await asyncio.wait_for(call, timeout=30)
        except Exception:
            pass  # The app may relay the signed completion; network delivery is not an active setup effect.

    async def wait(self):
        if self._task is not None:
            await asyncio.shield(self._task)

    def result(self, peer):
        state = self._peer(peer)
        result = state.results.get(state.latest)
        return result.value if result else json_bytes({"status": "idle"})

    def read_completion(self, peer, offset=0):
        state = self._peer(peer, create=True)
        if offset == 0:
            state.completion_snapshot = self.latest_completion
        if not 0 <= offset <= len(state.completion_snapshot):
            raise SetupError("invalid_offset")
        return state.completion_snapshot[offset:offset + 512]

    def read_result(self, peer, offset=0):
        state = self._peer(peer)
        if state.result_snapshot is None:
            state.result_snapshot = self.result(peer)
        chunk = len(state.result_snapshot).to_bytes(2, "big") + state.result_snapshot[state.result_offset:state.result_offset + 510]
        if not 0 <= offset <= len(chunk):
            raise SetupError("invalid_offset")
        return chunk[offset:offset + 512]

    def write_frame(self, peer, frame):
        state = self._peer(peer)
        if not isinstance(frame, bytes) or not 1 <= len(frame) <= 512:
            raise SetupError("invalid_frame")
        operation = frame[0]
        if operation in (1, 2) and len(frame) < 3:
            raise SetupError("invalid_frame")
        if operation == 1:
            length, chunk = int.from_bytes(frame[1:3], "big"), frame[3:]
            if not 1 <= length <= MAX_PACKET or len(chunk) > length:
                raise SetupError("invalid_frame")
            if state.upload is not None:
                if state.upload_size == length and len(chunk) <= len(state.upload) and state.upload[:len(chunk)] == chunk:
                    return
                raise SetupError("invalid_frame")
            state.upload, state.upload_size, state.upload_at = bytearray(chunk), length, self.clock()
        elif operation == 2:
            offset, chunk = int.from_bytes(frame[1:3], "big"), frame[3:]
            if state.upload is None or offset > len(state.upload) or offset + len(chunk) > state.upload_size:
                raise SetupError("invalid_frame")
            if offset < len(state.upload):
                if offset + len(chunk) <= len(state.upload) and state.upload[offset:offset + len(chunk)] == chunk:
                    return
                raise SetupError("invalid_frame")
            state.upload.extend(chunk)
        elif operation == 3 and len(frame) == 1:
            if state.upload is None and state.committed and state.latest in state.results:
                return  # A lost commit acknowledgment retrieves the existing result without repeating the effect.
            if state.upload is None or len(state.upload) != state.upload_size:
                raise SetupError("invalid_frame")
            # A commit that is refused (`busy` while another step runs) has committed nothing. Sent again
            # by itself it was taken for a lost acknowledgment, and the app then read the running step's
            # result as its own. The upload still goes either way: the app sends
            # every frame again and never the discard, so one kept here would turn its next request
            # away for UPLOAD_AGE and hold the challenge with it.
            packet, state.upload, state.committed = bytes(state.upload), None, False
            self.submit(peer, packet)
            state.committed = True
        elif operation == 4 and len(frame) == 1:
            state.upload = None  # Discard an incomplete upload; never cancel or repeat a committed effect.
        elif operation == 5 and len(frame) == 3:
            selected = int.from_bytes(frame[1:3], "big")
            if selected == 0:
                state.result_snapshot = self.result(peer)
            if state.result_snapshot is None or selected > len(state.result_snapshot):
                raise SetupError("invalid_offset")
            state.result_offset = selected
        else:
            raise SetupError("invalid_frame")
