import json
import urllib.parse

from conftest import REASON, sent

from arb import slack_verify
from arb.app import App

SECRET = b"test-signing-secret"


def signed(app, path, body: bytes, ts=None):
    ts = str(int(app.clock())) if ts is None else ts
    headers = {"x-slack-request-timestamp": ts, "x-slack-signature": slack_verify.sign(SECRET, ts, body)}
    return app.handle(path, headers, body)


def command(user, text, trigger="t1"):
    return urllib.parse.urlencode({"user_id": user, "text": text, "trigger_id": trigger}).encode()


def click(user, action, value):
    payload = {"user": {"id": user}, "actions": [{"action_id": action, "value": value}],
               "channel": {"id": user}, "message": {"ts": "1.000"}}
    return urllib.parse.urlencode({"payload": json.dumps(payload)}).encode()


def make(bot, clock):
    return App(bot, SECRET, background=False, clock=clock)


def test_unsigned_and_stale_requests_are_refused(bot, clock):
    app = make(bot, clock)
    body = command("U01JSMITH", "list")
    assert app.handle("/slack/commands", {}, body)[0] == 401
    bad = {"x-slack-request-timestamp": str(int(clock())), "x-slack-signature": "v0=00"}
    assert app.handle("/slack/commands", bad, body)[0] == 401
    assert signed(app, "/slack/commands", body, ts=str(int(clock()) - 600))[0] == 401
    assert bot.store.all_requests() == []


def test_request_and_approve_through_http(bot, clock):
    app = make(bot, clock)
    status, _, text = signed(app, "/slack/commands", command("U01JSMITH", f"request claims-write 3 {REASON}"))
    assert status == 200 and "Working on your request" in text
    assert "Request #1 is open" in sent(bot, "U01JSMITH")[-1]["text"]

    status, _, text = signed(app, "/slack/interactions", click("U04RCHEN", "approve", "1"))
    assert json.loads(text)["text"] == "Approved."
    assert bot.store.get(1)["status"] == "approved"


def test_events_challenge_and_redelivery(bot, clock):
    app = make(bot, clock)
    challenge = json.dumps({"type": "url_verification", "challenge": "abc"}).encode()
    status, _, text = signed(app, "/slack/events", challenge)
    assert (status, text) == (200, "abc")

    event = {"type": "event_callback", "event_id": "Ev1",
             "event": {"type": "app_mention", "user": "U03MPATEL", "channel": "C1",
                       "text": "<@UBOT> when does my temporary access end"}}
    body = json.dumps(event).encode()
    signed(app, "/slack/events", body)
    signed(app, "/slack/events", body)
    assert bot.store.one("select count(*) n from kb_answers")["n"] == 1


def test_bad_payloads(bot, clock):
    app = make(bot, clock)
    assert signed(app, "/slack/interactions", b"payload=notjson")[0] == 400
    assert signed(app, "/slack/events", b"{not json")[0] == 400
    assert signed(app, "/nope", b"")[0] == 404
