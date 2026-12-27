"""Outbound Slack calls (chat.postMessage and chat.update), plus a recorder for tests.

The bot token is read from the environment by the caller and sent only in the
Authorization header. Slack answers HTTP 200 with "ok": false for most errors, so both
are checked.
"""

from __future__ import annotations

import json
import time

from . import http


class SlackError(RuntimeError):
    pass


def approval_blocks(request_id: int, text: str) -> list[dict]:
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": text}},
        {"type": "actions", "elements": [
            {"type": "button", "action_id": "approve", "style": "primary", "value": str(request_id),
             "text": {"type": "plain_text", "text": "Approve"}},
            {"type": "button", "action_id": "deny", "style": "danger", "value": str(request_id),
             "text": {"type": "plain_text", "text": "Deny"}},
        ]},
    ]


def review_blocks(answer_id: int, text: str) -> list[dict]:
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": text}},
        {"type": "actions", "elements": [
            {"type": "button", "action_id": "kb_correct", "style": "primary", "value": str(answer_id),
             "text": {"type": "plain_text", "text": "Correct, send it"}},
            {"type": "button", "action_id": "kb_incorrect", "style": "danger", "value": str(answer_id),
             "text": {"type": "plain_text", "text": "Incorrect"}},
        ]},
    ]


class Slack:
    def __init__(self, token: str, base_url: str = "https://slack.com/api", *, sleep=time.sleep) -> None:
        if not token:
            raise SlackError("SLACK_BOT_TOKEN is not set")
        self.token, self.base, self._sleep = token, base_url.rstrip("/"), sleep

    def _call(self, method: str, payload: dict) -> dict:
        resp = http.request("POST", f"{self.base}/{method}", body=json.dumps(payload).encode(),
                            sleep=self._sleep,
                            headers={"Authorization": f"Bearer {self.token}",
                                     "Content-Type": "application/json; charset=utf-8"})
        data = resp.json() if resp.body else {}
        if resp.status != 200 or not data.get("ok"):
            raise SlackError(f"{method} failed: HTTP {resp.status} {data.get('error', '')}".strip())
        return data

    def post(self, channel: str, text: str, blocks: list[dict] | None = None) -> str:
        payload: dict = {"channel": channel, "text": text}
        if blocks:
            payload["blocks"] = blocks
        return self._call("chat.postMessage", payload)["ts"]

    def update(self, channel: str, ts: str, text: str) -> None:
        self._call("chat.update", {"channel": channel, "ts": ts, "text": text, "blocks": []})


class RecordingSlack:
    """Keeps every message in memory. Used by the tests and the demo."""

    def __init__(self) -> None:
        self.messages: list[dict] = []

    def post(self, channel: str, text: str, blocks: list[dict] | None = None) -> str:
        ts = f"{len(self.messages) + 1}.000"
        self.messages.append({"channel": channel, "text": text, "blocks": blocks, "ts": ts})
        return ts

    def update(self, channel: str, ts: str, text: str) -> None:
        self.messages.append({"channel": channel, "text": text, "updates": ts})

    def to(self, channel: str) -> list[dict]:
        return [m for m in self.messages if m["channel"] == channel]
