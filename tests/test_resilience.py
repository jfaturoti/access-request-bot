"""Outages, early revocation and concurrency."""

import threading
import time

from conftest import DAY, REASON, sent, ticket

from arb.app import App


def grant(bot, user="U01JSMITH", ent="claims-write", approver="U04RCHEN", key="k1", days=3):
    bot.command(user, f"request {ent} {days} {REASON}", key)
    rid = bot.store.by_idem(key)["id"]
    assert bot.action(approver, "approve", str(rid), "c", "t") == "Approved."
    return rid


def revokes(bot):
    return sorted(p for p in bot.inbox.glob("*-revoke.csv"))


# ---- ServiceNow and Slack outages never block a removal --------------------------------

def test_expiry_runs_while_servicenow_is_down(bot, clock):
    grant(bot)
    grant(bot, user="U03MPATEL", ent="billing-read", approver="U02ALEE", key="k2")
    bot.itsm.down = True
    clock.advance(3 * DAY + 1)
    assert bot.expire_due() == (2, 0)
    assert len(revokes(bot)) == 2
    assert bot.deliver()[0] >= 0  # Slack still works; ticket updates wait

    bot.itsm.down = False
    clock.advance(3600)
    t = ticket(bot)
    assert t["request_state"] == "closed_complete"
    assert t["notes"][-1].startswith("Access ended")


def test_expiry_runs_while_slack_is_down(bot, clock):
    grant(bot)

    class Down:
        def post(self, *a, **k):
            raise OSError("slack unavailable")

        update = post

    bot.slack = Down()
    clock.advance(3 * DAY + 1)
    assert bot.expire_due() == (1, 0)
    assert len(revokes(bot)) == 1
    sent_count, failed = bot.deliver()
    assert failed >= 1 and ticket(bot)["request_state"] == "closed_complete"


def test_one_bad_record_does_not_stop_the_others(bot, clock):
    grant(bot)
    grant(bot, user="U03MPATEL", ent="billing-read", approver="U02ALEE", key="k2")
    bot.store.x("update requests set username = 'bad name' where id = 1")  # fails feed validation
    clock.advance(3 * DAY + 1)
    assert bot.expire_due() == (1, 1)
    assert bot.store.get(2)["status"] == "expired"
    assert bot.store.get(1)["status"] == "approved"  # retried on the next run


def test_updates_for_one_ticket_stay_in_order(bot, clock):
    grant(bot)
    bot.itsm.down = True
    bot.deliver()
    clock.advance(3 * DAY + 1)
    bot.expire_due()
    bot.itsm.down = False
    clock.advance(3600)
    t = ticket(bot)
    # The approval update was queued first and failed first; it must not land last.
    assert t["request_state"] == "closed_complete"
    assert [n.split(".")[0] for n in t["notes"]] == ["Approved by U04RCHEN", "Access ended"]


def test_request_fails_cleanly_when_servicenow_is_down(bot):
    bot.itsm.down = True
    reply = bot.command("U01JSMITH", f"request claims-write 3 {REASON}", "k1")
    assert "nothing was requested" in reply
    assert bot.store.all_requests() == []
    bot.itsm.down = False
    assert "Request #1 is open" in bot.command("U01JSMITH", f"request claims-write 3 {REASON}", "k1")


def test_dead_letter_after_repeated_failures(bot, clock):
    grant(bot)
    bot.itsm.down = True
    for _ in range(12):
        bot.deliver()
        clock.advance(3600)
    assert bot.store.outbox_counts().get("dead", 0) >= 1
    assert any('"event": "delivery_dead"' in line for line in bot.audit.path.read_text().splitlines())


# ---- ending access early ---------------------------------------------------------------

def test_requester_can_end_own_access_early(bot):
    rid = grant(bot)
    reply = bot.command("U01JSMITH", f"revoke {rid} Audit prep finished early", "x")
    assert "being removed" in reply
    assert revokes(bot)[0].read_text().splitlines()[1] == "change,100201,JSMITH,CLAIMS_ANALYST"
    assert bot.store.get(rid)["status"] == "revoked"
    assert bot.expire_due() == (0, 0)


def test_security_team_can_revoke_and_requester_is_told(bot):
    rid = grant(bot)
    assert "being removed" in bot.command("U02ALEE", f"revoke #{rid} Suspicious activity on account", "x")
    assert "ended early" in sent(bot, "U01JSMITH")[-1]["text"]
    assert ticket(bot)["notes"][-1].startswith("Ended early by U02ALEE")


def test_others_cannot_revoke(bot):
    rid = grant(bot)
    assert "Only the requester" in bot.command("U03MPATEL", f"revoke {rid} I do not like it", "x")
    assert bot.store.get(rid)["status"] == "approved"


def test_pending_request_can_be_cancelled(bot):
    bot.command("U01JSMITH", f"request claims-write 3 {REASON}", "k1")
    assert "cancelled" in bot.command("U01JSMITH", "revoke 1 No longer needed", "x")
    assert "already cancelled" in bot.action("U04RCHEN", "approve", "1", "c", "t")
    assert ticket(bot)["request_state"] == "closed_cancelled"
    assert list(bot.inbox.glob("*.csv")) == []


def test_revoke_and_expiry_race_writes_one_removal(bot, clock):
    rid = grant(bot)
    clock.advance(3 * DAY + 1)
    results = []
    threads = [threading.Thread(target=lambda: results.append(bot.expire_due())),
               threading.Thread(target=lambda: results.append(bot.revoke("U01JSMITH", rid, "done early now")))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(revokes(bot)) == 1
    assert bot.store.get(rid)["status"] in ("expired", "revoked")


# ---- slow ServiceNow does not hold up other people -------------------------------------

def test_slow_ticketing_does_not_block_clicks(bot, clock):
    bot.command("U03MPATEL", f"request billing-read 5 {REASON}", "k0")
    gate = threading.Event()
    real_create = bot.itsm.create

    def slow_create(*a, **k):
        gate.wait(5)
        return real_create(*a, **k)

    bot.itsm.create = slow_create
    app = App(bot, b"s", background=True, clock=clock)
    worker = threading.Thread(target=bot.command, args=("U01JSMITH", f"request claims-write 3 {REASON}", "k1"))
    worker.start()
    time.sleep(0.1)
    started = time.monotonic()
    assert bot.action("U02ALEE", "approve", "1", "c", "t") == "Approved."
    assert time.monotonic() - started < 1.0  # answered while the other request waits on ServiceNow
    gate.set()
    worker.join()
    assert app is not None


def test_claim_left_by_a_crash_is_taken_over(bot, clock):
    rid = grant(bot)
    bot.store.claim_feed(rid, "revoke")  # a process died after claiming, before writing
    clock.advance(3 * DAY + 1)
    assert bot.expire_due() == (0, 0)  # a fresh claim is respected
    assert bot.store.get(rid)["status"] == "approved"
    bot.store.x("update feed_writes set written_at = written_at - 600 where request_id = ?", (rid,))
    assert bot.expire_due() == (1, 0)
    assert len(revokes(bot)) == 1
