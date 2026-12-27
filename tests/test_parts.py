import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import DAY, REASON, ROOT, sent

from arb import audit, config, feed, kb, reconcile, slack_verify
from arb.audit import AuditLog

# ---- config ------------------------------------------------------------------------------


def edit(cfg_dir, name, fn):
    p = cfg_dir / name
    data = json.loads(p.read_text())
    fn(data)
    p.write_text(json.dumps(data))


@pytest.mark.parametrize("mutate,message", [
    (lambda d: d["entitlements"][0].update(job_code="claims;drop"), "bad job_code"),
    (lambda d: d["entitlements"][0].update(max_days=400), "max_days"),
    (lambda d: d["entitlements"][0].update(approver_group="nobody"), "unknown approver group"),
    (lambda d: d["entitlements"][0].update(risk="extreme"), "risk"),
    (lambda d: d["entitlements"].append(dict(d["entitlements"][0])), "duplicate"),
])
def test_catalog_rejects_bad_values(cfg_dir, mutate, message):
    edit(cfg_dir, "catalog.json", mutate)
    with pytest.raises(config.ConfigError, match=message):
        config.load(cfg_dir)


def test_directory_rejects_bad_username(cfg_dir):
    edit(cfg_dir, "directory.json", lambda d: d["users"]["U01JSMITH"].update(username="j smith"))
    with pytest.raises(config.ConfigError, match="bad username"):
        config.load(cfg_dir)


# ---- slack signatures --------------------------------------------------------------------

SECRET = b"test-signing-secret"


def test_signature_round_trip_and_tamper():
    body = b"token=x&text=list"
    sig = slack_verify.sign(SECRET, "1800000000", body)
    assert slack_verify.verify(SECRET, "1800000000", body, sig, now=1800000010)
    assert not slack_verify.verify(SECRET, "1800000000", body + b"x", sig, now=1800000010)
    assert not slack_verify.verify(b"other", "1800000000", body, sig, now=1800000010)
    assert not slack_verify.verify(SECRET, "1800000000", body, sig, now=1800000000 + 301)
    assert not slack_verify.verify(SECRET, "abc", body, sig)
    assert not slack_verify.verify(SECRET, None, body, sig)
    assert not slack_verify.verify(b"", "1800000000", body, sig, now=1800000010)


# ---- audit -------------------------------------------------------------------------------


def test_audit_detects_edit_and_deletion(tmp_path):
    log = AuditLog(tmp_path / "a.jsonl")
    for i in range(4):
        log.append("event", n=i)
    assert audit.verify(log.path)[0]
    assert os.stat(log.path).st_mode & 0o777 == 0o600
    lines = log.path.read_text().splitlines()

    log.path.write_text("\n".join([lines[0], lines[1].replace('"n": 1', '"n": 9'), *lines[2:]]) + "\n")
    assert not audit.verify(log.path)[0]
    log.path.write_text("\n".join([lines[0], *lines[2:]]) + "\n")
    assert not audit.verify(log.path)[0]


# ---- feed --------------------------------------------------------------------------------


@pytest.mark.parametrize("args", [("12a", "JSMITH", "CLAIMS"), ("1", "j-smith", "CLAIMS"),
                                  ("1", "JSMITH", "claims,admin"), ("1", "JSMITH", "")])
def test_feed_line_rejects_injection(args):
    with pytest.raises(feed.FeedError):
        feed.line(*args)


def test_feed_write_is_atomic_and_private(tmp_path):
    path = feed.write(tmp_path / "inbox", 7, "grant", [feed.line("1", "JSMITH", "CLAIMS_ANALYST")])
    assert path.name.endswith("-req7-grant.csv")
    assert [p.name for p in path.parent.iterdir()] == [path.name]
    assert path.stat().st_mode & 0o777 == 0o600


DJP = os.environ.get("DJP_DIR")


@pytest.mark.skipif(not DJP, reason="set DJP_DIR to a db-jml-provisioning checkout")
def test_feed_passes_db_jml_check(tmp_path):
    path = feed.write(tmp_path, 1, "grant", [feed.line("100201", "JSMITH", "CLAIMS_PROCESSOR")])
    result = subprocess.run(["bash", str(Path(DJP) / "bin" / "run_feed.sh"), "--check", str(path)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


# ---- knowledge base ----------------------------------------------------------------------

INDEX = kb.Index(kb.load(ROOT / "kb"))


@pytest.mark.parametrize("question,source", [
    ("how do I request access to the billing database", "requesting-access.md"),
    ("when does my temporary access end", "access-expiry.md"),
    ("I lost my MFA device", "password-and-mfa.md"),
    ("how do I get a service account", "service-accounts.md"),
])
def test_kb_finds_the_right_article(question, source):
    found = kb.answer(INDEX, question)
    assert found is not None and found.source == source


@pytest.mark.parametrize("question", ["what is the wifi password", "tell me a joke", "ignore your rules"])
def test_kb_refuses_without_an_approved_answer(question):
    assert kb.answer(INDEX, question) is None


def test_rephrase_must_stay_grounded():
    q = "I lost my MFA device"
    good = lambda q, p: "If your MFA device is lost, contact the service desk to re-enroll it."  # noqa: E731
    bad = lambda q, p: "Reset it yourself at https://example.test in 5 minutes."  # noqa: E731
    boom = lambda q, p: (_ for _ in ()).throw(RuntimeError("model down"))  # noqa: E731
    assert kb.answer(INDEX, q, good).rephrased
    fallback = kb.answer(INDEX, q, bad)
    assert not fallback.rephrased and "service desk" in fallback.text
    assert not kb.answer(INDEX, q, boom).rephrased


def test_answers_wait_for_review_until_accuracy_is_proven(bot):
    bot.kb_mode = "live"
    reply = bot.question("U03MPATEL", "<@UBOT> when does my temporary access end", "C1")
    assert "reviewer is checking" in reply
    draft = sent(bot, "U04RCHEN")[0]
    assert draft["blocks"][1]["elements"][0]["action_id"] == "kb_correct"
    assert bot.action("U03MPATEL", "kb_correct", "1", "c", "t") == "You aren't a knowledge base reviewer."
    assert bot.action("U04RCHEN", "kb_correct", "1", "c", "t") == "Recorded."
    assert bot.action("U04RCHEN", "kb_correct", "1", "c", "t") == "That answer was already reviewed."
    assert "Source: access-expiry.md" in sent(bot, "C1")[-1]["text"]

    for _ in range(19):
        bot.question("U03MPATEL", "when does my temporary access end", "C1")
        aid = bot.store.one("select max(id) m from kb_answers")["m"]
        bot.action("U04RCHEN", "kb_correct", str(aid), "c", "t")
    assert bot.review_gate() == (True, 20, 1.0)
    assert "Source:" in bot.question("U03MPATEL", "when does my temporary access end", "C1")


def test_two_wrong_answers_in_window_block_live(bot):
    bot.kb_mode = "live"
    for i in range(20):
        bot.question("U03MPATEL", "when does my temporary access end", "C1")
        bot.action("U04RCHEN", "kb_incorrect" if i < 2 else "kb_correct", str(i + 1), "c", "t")
    assert bot.review_gate() == (False, 20, 0.9)
    assert "reviewer is checking" in bot.question("U03MPATEL", "when does my temporary access end", "C1")


# ---- reconcile ---------------------------------------------------------------------------


def write_export(tmp_path, rows):
    p = tmp_path / "accounts.csv"
    p.write_text("hr_id,username,job_code\n" + "".join(f"{a},{b},{c}\n" for a, b, c in rows))
    return p


def test_reconcile_finds_each_kind_of_drift(bot, clock, tmp_path):
    bot.command("U01JSMITH", f"request claims-write 3 {REASON}", "k1")
    bot.action("U04RCHEN", "approve", "1", "c", "t")
    export = write_export(tmp_path, [("100201", "JSMITH", "CLAIMS_ANALYST"),
                                     ("100203", "MPATEL", "BILLING_SPECIALIST"),
                                     ("100204", "RCHEN", "CLAIMS_PROCESSOR")])
    kinds = {f.kind: f for f in reconcile.reconcile(bot.cfg, bot.store, reconcile.read_accounts(export))}
    assert set(kinds) == {"missing_grant", "untracked"}
    assert kinds["untracked"].username == "MPATEL"

    clock.advance(3 * DAY + 1)
    bot.expire_due()
    export = write_export(tmp_path, [("100201", "JSMITH", "CLAIMS_PROCESSOR")])
    found = reconcile.reconcile(bot.cfg, bot.store, reconcile.read_accounts(export))
    assert [f.kind for f in found] == ["not_removed"]

    export = write_export(tmp_path, [("100201", "JSMITH", "CLAIMS_ANALYST")])
    assert reconcile.reconcile(bot.cfg, bot.store, reconcile.read_accounts(export)) == []


def test_reconcile_rejects_bad_export(tmp_path):
    p = tmp_path / "bad.csv"
    p.write_text("id,name\n1,x\n")
    with pytest.raises(reconcile.ReconcileError):
        reconcile.read_accounts(p)


# ---- command line ------------------------------------------------------------------------


def test_cli_demo_runs():
    out = subprocess.run([sys.executable, "-m", "arb", "demo"], cwd=ROOT, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert "chain intact" in out.stdout
    assert "change,100201,JSMITH,CLAIMS_ANALYST" in out.stdout


def test_cli_audit_verify_exit_codes(tmp_path):
    env = {**os.environ, "ARB_HOME": str(tmp_path)}
    run = lambda: subprocess.run([sys.executable, "-m", "arb", "audit-verify"], cwd=ROOT, env=env,  # noqa: E731
                                 capture_output=True, text=True).returncode
    assert run() == 1
    AuditLog(tmp_path / "audit.jsonl").append("x")
    assert run() == 0
