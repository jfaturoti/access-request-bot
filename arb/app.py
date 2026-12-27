"""HTTP endpoints for Slack, built on the standard library.

  POST /slack/commands      slash commands (/access ...)
  POST /slack/interactions  button clicks (approve, deny, answer review)
  POST /slack/events        Events API (app mentions, URL verification)
  GET  /healthz             liveness

Every POST is checked against Slack's signing secret before anything is parsed. Bodies
over 64 KB are refused. Event IDs are remembered so Slack's redeliveries are ignored.
The bot is meant to sit behind a TLS-terminating proxy; it does not serve TLS itself.

Slack expects an answer within three seconds. Slash commands are acknowledged at once and
the work (ticket creation, approver messages) finishes on a worker thread, which then
messages the user directly.
"""

from __future__ import annotations

import json
import threading
import urllib.parse
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import slack_verify
from .workflow import Bot

MAX_BODY = 64 * 1024


class App:
    def __init__(self, bot: Bot, signing_secret: bytes, *, background: bool = True,
                 clock: Callable[[], float] | None = None) -> None:
        self.bot, self.secret, self.background, self.clock = bot, signing_secret, background, clock
        self.lock = threading.Lock()
        self.threads: list[threading.Thread] = []

    def _run(self, fn: Callable[[], None]) -> None:
        if not self.background:
            fn()
            return
        t = threading.Thread(target=fn, daemon=True)
        self.threads.append(t)
        t.start()

    def handle(self, path: str, headers: dict[str, str], body: bytes) -> tuple[int, str, str]:
        """Return (status, content_type, body). Kept separate from the server so tests can call it."""
        now = self.clock() if self.clock else None
        if not slack_verify.verify(self.secret, headers.get("x-slack-request-timestamp"), body,
                                   headers.get("x-slack-signature"), now=now):
            return 401, "text/plain", "bad signature"

        if path == "/slack/commands":
            form = {k: v[0] for k, v in urllib.parse.parse_qs(body.decode(), keep_blank_values=True).items()}
            user, text, trigger = form.get("user_id", ""), form.get("text", ""), form.get("trigger_id", "")
            if not text.strip().lower().startswith("request"):
                with self.lock:
                    return 200, "application/json", _ephemeral(self.bot.command(user, text, trigger))

            def work() -> None:
                with self.lock:
                    reply = self.bot.command(user, text, trigger)
                self.bot.slack.post(user, reply)
            self._run(work)
            return 200, "application/json", _ephemeral("Working on your request.")

        if path == "/slack/interactions":
            form = urllib.parse.parse_qs(body.decode())
            try:
                payload = json.loads(form["payload"][0])
                act = payload["actions"][0]
                user = payload["user"]["id"]
                channel = payload.get("channel", {}).get("id", user)
                ts = payload.get("message", {}).get("ts", "")
            except (KeyError, IndexError, ValueError):
                return 400, "text/plain", "bad payload"
            with self.lock:
                reply = self.bot.action(user, act.get("action_id", ""), str(act.get("value", "")), channel, ts)
            return 200, "application/json", _ephemeral(reply)

        if path == "/slack/events":
            try:
                data = json.loads(body)
            except ValueError:
                return 400, "text/plain", "bad json"
            if data.get("type") == "url_verification":
                return 200, "text/plain", str(data.get("challenge", ""))
            event = data.get("event", {})
            event_id = data.get("event_id", "")
            if data.get("type") != "event_callback" or event.get("type") != "app_mention" or event.get("bot_id"):
                return 200, "text/plain", ""
            with self.lock:
                if not event_id or not self.bot.store.first_time(event_id):
                    return 200, "text/plain", ""

            def answer() -> None:
                with self.lock:
                    reply = self.bot.question(event.get("user", ""), event.get("text", ""),
                                              event.get("channel", ""))
                if reply:
                    self.bot.slack.post(event.get("channel") or event.get("user", ""), reply)
            self._run(answer)
            return 200, "text/plain", ""

        return 404, "text/plain", "not found"


def _ephemeral(text: str) -> str:
    return json.dumps({"response_type": "ephemeral", "text": text})


def serve(app: App, host: str, port: int) -> None:
    class Handler(BaseHTTPRequestHandler):
        server_version = "access-request-bot"

        def _send(self, status: int, ctype: str, text: str) -> None:
            data = text.encode()
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/healthz":
                self._send(200, "text/plain", "ok")
            else:
                self._send(404, "text/plain", "not found")

        def do_POST(self) -> None:  # noqa: N802
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BODY:
                self._send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "text/plain", "too large")
                return
            body = self.rfile.read(length)
            headers = {k.lower(): v for k, v in self.headers.items()}
            status, ctype, text = app.handle(self.path.split("?")[0], headers, body)
            self._send(status, ctype, text)

        def log_message(self, fmt: str, *args: object) -> None:
            # Log method, path and status only. Bodies can hold names and reasons.
            if args and isinstance(args[0], str):
                print(f"{self.address_string()} {args[0].split(' HTTP')[0]} {args[1] if len(args) > 1 else ''}")

    ThreadingHTTPServer((host, port), Handler).serve_forever()
