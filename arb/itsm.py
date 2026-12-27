"""Ticketing: a ServiceNow Table API client and an in-memory stand-in for tests and the demo.

Creation is idempotent. The caller's key is stored in correlation_id, a field every
task-based table has, and the client looks for it before each create attempt. A POST is
never retried blindly, because a 504 can mean ServiceNow saved the row and the answer was
lost.

Authentication uses OAuth 2.0 client credentials. The token is cached until shortly
before it expires; if ServiceNow rejects it early (revoked or rotated), the client gets a
new one once and retries.

Which table and which field values to use differ between instances, so they come from
config/servicenow.json. The defaults use out-of-the-box values.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Protocol

from . import http

DEFAULTS: dict = {
    "request_table": "sc_request",
    "reminder_table": "sc_task",
    # Request status in the bot -> fields set on the request ticket.
    "request_fields": {
        "pending": {"request_state": "requested", "approval": "requested"},
        "approved": {"request_state": "in_process", "approval": "approved"},
        "denied": {"request_state": "closed_incomplete", "approval": "rejected"},
        "cancelled": {"request_state": "closed_cancelled"},
        "revoked": {"request_state": "closed_complete"},
        "expired": {"request_state": "closed_complete"},
        "failed": {"request_state": "closed_incomplete"},
    },
    # Reminder urgency (1 high, 3 low) once days left fall to each limit, and the close fields.
    "reminder_urgency": {"90": "3", "30": "2", "7": "1"},
    "reminder_close": {"state": "3"},
}


def mapping(config_dir: Path) -> dict:
    path = config_dir / "servicenow.json"
    if not path.exists():
        return DEFAULTS
    custom = json.loads(path.read_text(encoding="utf-8"))
    merged = {**DEFAULTS, **custom}
    merged["request_fields"] = {**DEFAULTS["request_fields"], **custom.get("request_fields", {})}
    return merged


class Itsm(Protocol):
    def create(self, table: str, key: str, fields: dict) -> tuple[str, str]: ...
    def update(self, table: str, sys_id: str, fields: dict) -> None: ...
    def get(self, table: str, sys_id: str) -> dict: ...


class ItsmError(RuntimeError):
    pass


class ServiceNow:
    def __init__(self, base_url: str, client_id: str, client_secret: str, *, sleep=time.sleep,
                 clock=time.time) -> None:
        if not base_url.startswith("https://") and not base_url.startswith("http://127.0.0.1"):
            raise ItsmError("ServiceNow URL must use https")
        self.base = base_url.rstrip("/")
        self.client_id, self.client_secret = client_id, client_secret
        self._token: str | None = None
        self._token_expires = 0.0
        self._lock = threading.Lock()
        self._sleep, self._clock = sleep, clock

    def _fetch_token(self) -> str:
        body = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": self.client_id,
                                       "client_secret": self.client_secret}).encode()
        resp = http.request("POST", f"{self.base}/oauth_token.do", body=body, sleep=self._sleep,
                            headers={"Content-Type": "application/x-www-form-urlencoded"})
        if resp.status != 200:
            raise ItsmError(f"token request failed with HTTP {resp.status}")
        data = resp.json()
        self._token = data["access_token"]
        self._token_expires = self._clock() + float(data.get("expires_in", 1800)) - 60
        return self._token

    def _token_now(self, force: bool = False) -> str:
        with self._lock:
            if force or not self._token or self._clock() >= self._token_expires:
                return self._fetch_token()
            return self._token

    def _call(self, method: str, path: str, payload: dict | None = None, attempts: int = 4):
        body = json.dumps(payload).encode() if payload is not None else None
        for refresh in (False, True):
            headers = {"Authorization": f"Bearer {self._token_now(force=refresh)}",
                       "Accept": "application/json", "Content-Type": "application/json"}
            resp = http.request(method, f"{self.base}{path}", headers=headers, body=body, sleep=self._sleep,
                                attempts=attempts)
            if resp.status == 401 and not refresh:
                continue
            if resp.status >= 300:
                raise ItsmError(f"{method} {path.split('?')[0]} returned HTTP {resp.status}")
            return resp.json().get("result", {})
        raise ItsmError("authentication failed after a token refresh")

    def _find(self, table: str, key: str) -> dict | None:
        q = urllib.parse.urlencode({"sysparm_query": f"correlation_id={key}", "sysparm_limit": "1",
                                    "sysparm_fields": "sys_id,number"})
        rows = self._call("GET", f"/api/now/table/{table}?{q}")
        return rows[0] if rows else None

    def create(self, table: str, key: str, fields: dict) -> tuple[str, str]:
        delay = 0.5
        last: Exception | None = None
        # Reference fields such as assignment_group are given by name, so ask ServiceNow
        # to resolve display values.
        path = f"/api/now/table/{table}?sysparm_input_display_value=true"
        for _ in range(4):
            found = self._find(table, key)
            if found:
                return found["number"], found["sys_id"]
            try:
                row = self._call("POST", path, {**fields, "correlation_id": key}, attempts=1)
                return row["number"], row["sys_id"]
            except (ItsmError, http.HttpError) as exc:
                last = exc
                self._sleep(delay)
                delay *= 2
        raise ItsmError(f"could not create a ticket for {key}: {last}")

    def update(self, table: str, sys_id: str, fields: dict) -> None:
        self._call("PATCH", f"/api/now/table/{table}/{sys_id}?sysparm_input_display_value=true", fields)

    def get(self, table: str, sys_id: str) -> dict:
        return self._call("GET", f"/api/now/table/{table}/{sys_id}")


class FakeItsm:
    """In-memory tickets with the same behaviour, for tests and `python -m arb demo`."""

    def __init__(self) -> None:
        self.tickets: dict[str, dict] = {}
        self.creates = 0
        self.down = False

    def _check(self) -> None:
        if self.down:
            raise ItsmError("ServiceNow is unavailable")

    def create(self, table: str, key: str, fields: dict) -> tuple[str, str]:
        self._check()
        for sys_id, t in self.tickets.items():
            if t["correlation_id"] == key:
                return t["number"], sys_id
        self.creates += 1
        sys_id = f"sys{self.creates:04d}"
        prefix = "REQ" if table == "sc_request" else "TASK"
        number = f"{prefix}{1000 + self.creates:07d}"
        self.tickets[sys_id] = {"table": table, "number": number, "correlation_id": key, **fields, "notes": []}
        return number, sys_id

    def update(self, table: str, sys_id: str, fields: dict) -> None:
        self._check()
        t = self.tickets[sys_id]
        fields = dict(fields)
        if "work_notes" in fields:
            t["notes"].append(fields.pop("work_notes"))
        t.update(fields)

    def get(self, table: str, sys_id: str) -> dict:
        self._check()
        return self.tickets.get(sys_id, {})
