"""Queue one backend task. Scheduling is supplied by the operating system."""

import json
import urllib.parse
import urllib.request
import uuid
from typing import Any, Dict, Optional

from .server import validate_token


def start_session(base_url: str, device_api_token: str, device_id: str, goal: str,
                  playbook: str = "general", allow_insecure_http: bool = False,
                  request_id: Optional[str] = None) -> Dict[str, Any]:
    parsed = urllib.parse.urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Backend URL must be an http(s) origin or base path without credentials, query, or fragment")
    if parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"} and not allow_insecure_http:
        raise ValueError("Use HTTPS, localhost, or explicitly allow HTTP on your protected private network")
    validate_token(device_api_token)
    if not device_id or not goal or not playbook:
        raise ValueError("Device ID, goal, and playbook are required")
    try:
        occurrence_id = str(uuid.uuid4()) if request_id is None else str(uuid.UUID(request_id))
    except (ValueError, AttributeError, TypeError):
        raise ValueError("Trigger request ID must be a UUID") from None
    body = json.dumps({"deviceId": device_id, "goal": goal, "playbook": playbook,
                       "requestId": occurrence_id}).encode("utf-8")
    request = urllib.request.Request(base_url.rstrip("/") + "/v1/device-sessions", data=body, method="POST", headers={
        "Authorization": "Bearer " + device_api_token, "Content-Type": "application/json",
    })
    # A lost response could mean the task was queued. A caller retrying the same
    # occurrence must retain request_id; a later scheduled occurrence gets a new one.
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))
