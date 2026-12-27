import json
import subprocess
import sys
import time
from datetime import date

import pytest
from conftest import ROOT, sent

from arb import config, renewals

DAY = 86400


def at(day: str) -> float:
    return time.mktime(date.fromisoformat(day).timetuple()) + 12 * 3600


def register(tmp_path, items, thresholds=(90, 60, 30, 14, 7)):
    p = tmp_path / "renewals.json"
    p.write_text(json.dumps({"thresholds": list(thresholds), "items": items}))
    return renewals.load(p)


def item(**kw):
    base = {"id": "db-license", "name": "Database license", "kind": "license", "due": "2027-03-31",
            "owner": "U04RCHEN", "assignment_group": "Database Engineering"}
    return {**base, **kw}


def tasks(bot):
    bot.deliver()
    return [t for t in bot.itsm.tickets.values() if t["table"] == "sc_task"]


def by_action(results):
    return {r.item: r.action for r in results}


def test_sample_register_is_valid():
    reg = renewals.load(ROOT / "config" / "renewals.json")
    assert {i.kind for i in reg.items} >= {"certificate", "license", "secret_rotation"}


@pytest.mark.parametrize("bad,msg", [
    ({"id": "Bad Id"}, "bad item id"),
    ({"kind": "car"}, "kind"),
    ({"due": "31/03/2027"}, "YYYY-MM-DD"),
    ({"due": "2027-02-30"}, "YYYY-MM-DD"),
    ({"owner": "rchen"}, "Slack user ID"),
    ({"tls": "host-without-port"}, "host:port"),
    ({"due": None}, "due date or a tls endpoint"),
    ({"assignment_group": "x\ny"}, "assignment_group"),
])
def test_register_validation(tmp_path, bad, msg):
    with pytest.raises(config.ConfigError, match=msg):
        register(tmp_path, [item(**bad)])


def test_nothing_happens_outside_the_window(bot, clock, tmp_path):
    clock.now = at("2026-12-01")  # 120 days out
    results = renewals.run(bot, register(tmp_path, [item()]))
    assert by_action(results) == {"db-license": "ok"}
    assert renewals.exit_code(results) == 0
    assert tasks(bot) == []


def test_one_ticket_per_cycle_then_reminders_at_each_threshold(bot, clock, tmp_path):
    reg = register(tmp_path, [item()])
    clock.now = at("2027-01-01")  # 89 days
    assert by_action(renewals.run(bot, reg)) == {"db-license": "opened"}
    [task] = tasks(bot)
    assert task["due_date"] == "2027-03-31 00:00:00"
    assert task["assignment_group"] == "Database Engineering"
    assert task["urgency"] == "3"
    assert "Renewal reminder" in sent(bot, "U04RCHEN")[-1]["text"]

    clock.advance(DAY)
    assert by_action(renewals.run(bot, reg)) == {"db-license": "waiting"}  # rerun opens nothing

    for day, urgency in (("2027-01-31", "3"), ("2027-03-01", "2"), ("2027-03-17", "2"), ("2027-03-24", "1"),
                         ("2027-04-01", "1")):
        clock.now = at(day)
        assert by_action(renewals.run(bot, reg)) == {"db-license": "reminded"}, day
        assert tasks(bot)[0]["urgency"] == urgency
    assert tasks(bot)[0]["notes"][-1].startswith("Reminder: OVERDUE")
    assert len(tasks(bot)) == 1
    assert len([m for m in sent(bot, "U04RCHEN") if "Renewal reminder" in m["text"]]) == 6


def test_renewal_closes_the_old_ticket(bot, clock, tmp_path):
    clock.now = at("2027-02-01")
    renewals.run(bot, register(tmp_path, [item()]))
    renewed = register(tmp_path, [item(due="2028-03-31")])
    results = renewals.run(bot, renewed)
    assert [r.action for r in results] == ["renewed", "ok"]
    [task] = tasks(bot)
    assert task["state"] == "3" and "renewed" in task["notes"][-1]
    assert bot.store.open_renewals() == []


def test_removed_item_is_closed(bot, clock, tmp_path):
    clock.now = at("2027-02-01")
    renewals.run(bot, register(tmp_path, [item()]))
    results = renewals.run(bot, register(tmp_path, [item(id="other", due="2030-01-01")]))
    assert "removed" in [r.action for r in results]
    assert tasks(bot)[0]["state"] == "3"


def test_live_certificate_date_wins_over_register(bot, clock, tmp_path):
    clock.now = at("2027-01-01")
    reg = register(tmp_path, [item(id="tls-portal", kind="certificate", tls="portal.example.test:443",
                                   due="2027-12-31")])
    results = renewals.run(bot, reg, fetch=lambda h, p: "2027-01-20")
    assert results[0].due == "2027-01-20" and results[0].action == "opened"


def test_invalid_certificate_is_due_now(bot, clock, tmp_path):
    clock.now = at("2027-01-01")
    reg = register(tmp_path, [item(id="tls-portal", kind="certificate", tls="portal.example.test:443", due=None)])

    def expired(host, port):
        raise renewals.CertificateInvalidError("certificate has expired")

    [r] = renewals.run(bot, reg, fetch=expired)
    assert (r.days_left, r.action) == (0, "opened") and "expired" in r.detail
    assert tasks(bot)[0]["urgency"] == "1"


def test_unreachable_endpoint_uses_register_date_or_reports(bot, clock, tmp_path):
    clock.now = at("2027-01-01")

    def down(host, port):
        raise OSError("connection refused")

    with_date = register(tmp_path, [item(id="tls-a", kind="certificate", tls="a.example.test:443")])
    [r] = renewals.run(bot, with_date, fetch=down)
    assert r.action == "opened" and "register date" in r.detail

    no_date = register(tmp_path, [item(id="tls-a", kind="certificate", tls="a.example.test:443"),
                                  item(id="tls-b", kind="certificate", tls="b.example.test:443", due=None)])
    r = next(r for r in renewals.run(bot, no_date, fetch=down) if r.item == "tls-b")
    assert r.action == "check_failed"
    assert renewals.exit_code([r]) == 1


def test_ticket_failure_is_retried_next_run(bot, clock, tmp_path):
    clock.now = at("2027-01-01")
    reg = register(tmp_path, [item()])
    bot.itsm.down = True
    assert by_action(renewals.run(bot, reg)) == {"db-license": "ticket_failed"}
    bot.itsm.down = False
    assert by_action(renewals.run(bot, reg)) == {"db-license": "opened"}


def test_dry_run_changes_nothing(bot, clock, tmp_path):
    clock.now = at("2027-01-01")
    assert by_action(renewals.run(bot, register(tmp_path, [item()]), dry_run=True)) == {"db-license": "would_open"}
    assert tasks(bot) == [] and bot.store.open_renewals() == []


def test_slack_command_lists_open_renewals(bot, clock, tmp_path):
    assert "Nothing" in bot.command("U01JSMITH", "renewals", "x")
    clock.now = at("2027-01-01")
    renewals.run(bot, register(tmp_path, [item()]))
    assert "`db-license` due 2027-03-31" in bot.command("U01JSMITH", "renewals", "x")


def test_cli_dry_run(tmp_path):
    out = subprocess.run([sys.executable, "-m", "arb", "renewals", "--dry-run"], cwd=ROOT, capture_output=True,
                         text=True, env={"ARB_HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}, timeout=120)
    assert out.returncode in (0, 1), out.stderr
    assert "example-domain" in out.stdout
