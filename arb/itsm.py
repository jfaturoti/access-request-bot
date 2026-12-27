"""Ticketing: a ServiceNow Table API client and an in-memory stand-in for tests and the demo.

Every access request becomes one ticket. Creation is idempotent: the bot's request key is
stored in the ticket's correlation_id, and the client always looks for an existing ticket
with that key before creating one. If a create times out after ServiceNow already saved
it, the retry finds that ticket instead of making a duplicate.

Authentication uses OAuth 2.0 client credentials. The token is cached until shortly
before it expires; if ServiceNow rejects it early (revoked or rotated), the client gets a
new one once and retries.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
from typing import Protocol

from . import http

STATES = {"pending": "requested", "approved": "approved", "denied": "rejected",
          "expired": "closed_complete", "revoked": "closed_complete", "failed": "closed_incomplete"}


class Itsm(Protocol):
    def create_ticket(self, key: str, short: str, description: str) -> tuple[str, str]: ...
    def add_note(self, sys_id: str, note: str) -> None: ...
    def set_state(self, sys_id: str, status: str) -> None: ...
    def get_state(self, sys_id: str) -> str | None: ...


class ItsmError(RuntimeError):
    pass


class ServiceNow:
    def __init__(self, base_url: str, client_id: str, client_secret: str, table: str = "sc_request",
                 *, sleep=time.sleep, clock=time.time) -> None:
        if not base_url.startswith("https://") and not base_url.startswith("http://127.0.0.1"):
            raise ItsmError("ServiceNow URL must use https")
        self.base = base_url.rstrip("/")
        self.client_id, self.client_secret, self.table = client_id, client_secret, table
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

    def _call(self, method: str, path: str, payload: dict | None = None, attempts: int = 4) -> dict:
        body = json.dumps(payload).encode() if payload is not None else None
        for refresh in (False, True):
            headers = {"Authorization": f"Bearer {self._token_now(force=refresh)}",
                       "Accept": "application/json", "Content-Type": "application/json"}
            resp = http.request(method, f"{self.base}{path}", headers=headers, body=body, sleep=self._sleep,
                                attempts=attempts)
            if resp.status == 401 and not refresh:
                continue
            if resp.status >= 300:
                raise ItsmError(f"{method} {path} returned HTTP {resp.status}")
            return resp.json().get("result", {})
        raise ItsmError("authentication failed after a token refresh")

    def _find(self, key: str) -> dict | None:
        q = urllib.parse.urlencode({"sysparm_query": f"correlation_id={key}", "sysparm_limit": "1",
                                    "sysparm_fields": "sys_id,number,request_state"})
        rows = self._call("GET", f"/api/now/table/{self.table}?{q}")
        return rows[0] if rows else None

    def create_ticket(self, key: str, short: str, description: str) -> tuple[str, str]:
        """Create at most one ticket per key.

        A POST is never retried blindly: a 504 can mean ServiceNow saved the row and the
        answer was lost. Before every attempt the client searches for the key, and only
        posts again if nothing was saved.
        """
        delay = 0.5
        last: Exception | None = None
        for _ in range(4):
            found = self._find(key)
            if found:
                return found["number"], found["sys_id"]
            try:
                row = self._call("POST", f"/api/now/table/{self.table}",
                                 {"short_description": short, "description": description,
                                  "correlation_id": key, "request_state": STATES["pending"]}, attempts=1)
                return row["number"], row["sys_id"]
            except (ItsmError, http.HttpError) as exc:
                last = exc
                self._sleep(delay)
                delay *= 2
        raise ItsmError(f"could not create ticket for {key}: {last}")

    def add_note(self, sys_id: str, note: str) -> None:
        self._call("PATCH", f"/api/now/table/{self.table}/{sys_id}", {"work_notes": note})

    def set_state(self, sys_id: str, status: str) -> None:
        self._call("PATCH", f"/api/now/table/{self.table}/{sys_id}", {"request_state": STATES[status]})

    def get_state(self, sys_id: str) -> str | None:
        q = urllib.parse.urlencode({"sysparm_fields": "request_state"})
        row = self._call("GET", f"/api/now/table/{self.table}/{sys_id}?{q}")
        return row.get("request_state")


class FakeItsm:
    """In-memory tickets with the same behaviour, for tests and `python -m arb demo`."""

    def __init__(self) -> None:
        self.tickets: dict[str, dict] = {}
        self.creates = 0

    def create_ticket(self, key: str, short: str, description: str) -> tuple[str, str]:
        for sys_id, t in self.tickets.items():
            if t["correlation_id"] == key:
                return t["number"], sys_id
        self.creates += 1
        sys_id = f"sys{self.creates:04d}"
        number = f"REQ{1000 + self.creates:07d}"
        self.tickets[sys_id] = {"number": number, "correlation_id": key, "short": short,
                                "description": description, "state": STATES["pending"], "notes": []}
        return number, sys_id

    def add_note(self, sys_id: str, note: str) -> None:
        self.tickets[sys_id]["notes"].append(note)

    def set_state(self, sys_id: str, status: str) -> None:
        self.tickets[sys_id]["state"] = STATES[status]

    def get_state(self, sys_id: str) -> str | None:
        t = self.tickets.get(sys_id)
        return t["state"] if t else None
