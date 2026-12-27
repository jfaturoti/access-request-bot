"""Small HTTP helper shared by the ServiceNow and Slack clients.

Retries are limited and deliberate:
  * 429 and 5xx responses and network errors are retried with exponential backoff, and a
    Retry-After header is honoured (capped, so a hostile value cannot stall the bot).
  * Other 4xx responses are returned at once; retrying them would not help.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_RETRY_AFTER = 30.0


@dataclass
class Response:
    status: int
    body: bytes
    headers: dict[str, str]

    def json(self) -> dict:
        return json.loads(self.body.decode() or "{}")


class HttpError(RuntimeError):
    def __init__(self, message: str, response: Response | None = None) -> None:
        super().__init__(message)
        self.response = response


def request(method: str, url: str, *, headers: dict[str, str] | None = None, body: bytes | None = None,
            attempts: int = 4, timeout: float = 10.0, sleep: Callable[[float], None] = time.sleep) -> Response:
    delay = 0.5
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return Response(resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()})
        except urllib.error.HTTPError as exc:
            resp = Response(exc.code, exc.read(), {k.lower(): v for k, v in exc.headers.items()})
            exc.close()
            if exc.code not in RETRY_STATUSES or attempt == attempts:
                return resp
            wait = delay
            retry_after = resp.headers.get("retry-after")
            if retry_after:
                try:
                    wait = min(float(retry_after), MAX_RETRY_AFTER)
                except ValueError:
                    pass
            last_error = exc
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            if attempt == attempts:
                raise HttpError(f"{method} {url} failed: {exc}") from exc
            wait = delay
            last_error = exc
        sleep(wait)
        delay *= 2
    raise HttpError(f"{method} {url} failed after {attempts} attempts: {last_error}")
