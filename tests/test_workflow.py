import threading

from conftest import DAY, REASON, sent, ticket

from arb import audit


def request(bot, user="U01JSMITH", ent="claims-write", days="3", key="k1", reason=REASON):
    return bot.command(user, f"request {ent} {days} {reason}", key)


def feeds(bot):
    return sorted(p for p in bot.inbox.glob("*.csv"))


def test_full_lifecycle(bot, clock):
    assert "Request #1 is open" in request(bot)
    approver_msg = sent(bot, "U04RCHEN")[0]
    assert approver_msg["blocks"][1]["elements"][0]["action_id"] == "approve"

    assert bot.action("U04RCHEN", "approve", "1", "U04RCHEN", "1.000") == "Approved."
    grant = feeds(bot)
    assert len(grant) == 1
    assert grant[0].read_text() == "action,hr_id,username,job_code\nchange,100201,JSMITH,CLAIMS_PROCESSOR\n"
    assert grant[0].stat().st_mode & 0o777 == 0o600

    clock.advance(2 * DAY)
    assert bot.expire_due() == (0, 0)
    clock.advance(DAY + 1)
    assert bot.expire_due() == (1, 0)
    assert bot.expire_due() == (0, 0)
    revoke = [p for p in feeds(bot) if p.name.endswith("-revoke.csv")]
    assert revoke[0].read_text().splitlines()[1] == "change,100201,JSMITH,CLAIMS_ANALYST"

    t = ticket(bot)
    assert (t["request_state"], t["approval"]) == ("closed_complete", "approved")
    assert len(t["notes"]) == 2
    assert bot.store.get(1)["status"] == "expired"
    ok, count, _ = audit.verify(bot.audit.path)
    assert ok and count == 3


def test_requester_cannot_approve_own_request(bot):
    request(bot, user="U04RCHEN", ent="reporting-read")
    # data-owners has RCHEN and ALEE; RCHEN is the requester so only ALEE is asked.
    assert sent(bot, "U04RCHEN") == []
    assert bot.action("U04RCHEN", "approve", "1", "c", "t") == "You can't decide your own request."
    assert bot.store.get(1)["status"] == "pending"


def test_sole_approver_cannot_request_own_entitlement(bot):
    bot.cfg.approver_groups["claims-owners"] = ("U03MPATEL",)
    reply = request(bot, user="U03MPATEL")
    assert "needs a different approver group" in reply
    assert bot.store.all_requests() == []


def test_non_approver_refused(bot):
    request(bot)
    assert bot.action("U03MPATEL", "approve", "1", "c", "t") == "You aren't an approver for this entitlement."
    assert bot.store.get(1)["status"] == "pending"


def test_unknown_user_entitlement_days_and_reason(bot):
    assert "not in the access directory" in request(bot, user="U99NOBODY")
    assert "not in the catalog" in request(bot, ent="prod-dba")
    assert "1 to 14" in request(bot, days="15")
    assert "1 to 14" in request(bot, days="0")
    assert "1 to 14" in request(bot, days="3.5")
    assert "at least 10" in request(bot, reason="because")
    assert "already gives you" in request(bot, ent="reporting-read")
    assert bot.store.all_requests() == []


def test_retry_with_same_key_does_not_duplicate(bot):
    request(bot)
    assert "already open" in request(bot)
    assert len(bot.store.all_requests()) == 1
    assert bot.itsm.creates == 1


def test_one_grant_at_a_time(bot):
    request(bot)
    bot.action("U04RCHEN", "approve", "1", "c", "t")
    reply = request(bot, ent="billing-read", key="k2")
    assert "already have a temporary grant" in reply


def test_decided_once(bot):
    request(bot, user="U03MPATEL", ent="billing-read", days="5")
    bot.cfg.approver_groups["billing-owners"] = ("U02ALEE", "U04RCHEN")
    assert bot.action("U02ALEE", "deny", "1", "c", "t") == "Denied."
    assert "already denied" in bot.action("U04RCHEN", "approve", "1", "c", "t")
    assert feeds(bot) == []
    assert ticket(bot)["approval"] == "rejected"


def test_concurrent_approvals_write_one_feed(bot):
    request(bot, user="U03MPATEL", ent="billing-read", days="5")
    bot.cfg.approver_groups["billing-owners"] = ("U02ALEE", "U04RCHEN")
    results = []

    def click(user):
        results.append(bot.action(user, "approve", "1", "c", "t"))

    threads = [threading.Thread(target=click, args=(u,)) for u in ("U02ALEE", "U04RCHEN")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("Approved.") == 1
    assert len(feeds(bot)) == 1


def test_feed_failure_marks_request_failed(bot, tmp_path):
    request(bot)
    bot.inbox = tmp_path / "blocked"
    bot.inbox.write_text("not a directory")
    assert "provisioning failed" in bot.action("U04RCHEN", "approve", "1", "c", "t")
    assert bot.store.get(1)["status"] == "failed"
    assert ticket(bot)["request_state"] == "closed_incomplete"


def test_revoke_uses_current_job_code_after_a_move(bot, clock):
    request(bot)
    bot.action("U04RCHEN", "approve", "1", "c", "t")
    from dataclasses import replace
    bot.cfg.users["U01JSMITH"] = replace(bot.cfg.users["U01JSMITH"], base_job_code="BILLING_SPECIALIST")
    clock.advance(3 * DAY + 1)
    bot.expire_due()
    revoke = [p for p in feeds(bot) if p.name.endswith("-revoke.csv")][0]
    assert revoke.read_text().splitlines()[1] == "change,100201,JSMITH,BILLING_SPECIALIST"


def test_reason_is_cleaned(bot):
    request(bot, reason="<!channel> please\x07 approve & thanks for this")
    row = bot.store.get(1)
    assert "<" not in row["justification"] and "\x07" not in row["justification"]
    assert "and thanks" in row["justification"]


def test_list_status_help(bot):
    assert "`claims-write`" in bot.command("U01JSMITH", "list", "x")
    assert bot.command("U01JSMITH", "status", "x") == "You have no requests."
    request(bot)
    assert "#1 `claims-write` pending" in bot.command("U01JSMITH", "status", "x")
    assert "Commands" in bot.command("U01JSMITH", "", "x")
    assert "Usage" in bot.command("U01JSMITH", "request claims-write", "x")
