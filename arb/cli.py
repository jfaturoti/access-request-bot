"""Command line: python -m arb <command>

  serve           run the Slack endpoints and the delivery loop
  expire          end grants that are due (cron, every 15 minutes)
  deliver         send queued ticket updates and Slack messages (if not running serve)
  renewals        open and update reminders for items due within 90 days (cron, daily)
  reconcile FILE  compare the bot's records with a database export
  review-report   answer accuracy and whether live answers are allowed
  audit-verify    check the audit log's hash chain
  demo            run everything in a temporary folder with fake Slack and ServiceNow

Settings come from the environment so secrets never sit in files or arguments:
  ARB_HOME            folder for state.db and audit.jsonl (default ./var)
  ARB_CONFIG          folder with catalog.json, directory.json, renewals.json, servicenow.json
  ARB_KB              knowledge base folder (default ./kb)
  ARB_INBOX           db-jml-provisioning inbox (default ./var/inbox)
  ARB_KB_MODE         review (default) or live
  SLACK_SIGNING_SECRET, SLACK_BOT_TOKEN
  SNOW_URL, SNOW_CLIENT_ID, SNOW_CLIENT_SECRET   (ServiceNow is faked when SNOW_URL is unset)
  OLLAMA_URL          optional local model for rephrasing answers
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

from . import audit, config, itsm, kb, reconcile, renewals
from .audit import AuditLog
from .itsm import FakeItsm, ServiceNow
from .slack_api import RecordingSlack, Slack, SlackError
from .store import Store
from .workflow import Bot

ROOT = Path(__file__).resolve().parent.parent


def _env_path(name: str, default: Path) -> Path:
    return Path(os.environ.get(name, str(default)))


def config_dir() -> Path:
    return _env_path("ARB_CONFIG", ROOT / "config")


def build(home: Path, slack=None, itsm_client=None, clock=time.time) -> Bot:
    cfg = config.load(config_dir())
    index = kb.Index(kb.load(_env_path("ARB_KB", ROOT / "kb")))
    if itsm_client is None:
        url = os.environ.get("SNOW_URL")
        itsm_client = (ServiceNow(url, os.environ["SNOW_CLIENT_ID"], os.environ["SNOW_CLIENT_SECRET"])
                       if url else FakeItsm())
    if slack is None:
        slack = Slack(os.environ.get("SLACK_BOT_TOKEN", ""))
    rephrase = kb.ollama_rephraser(os.environ["OLLAMA_URL"]) if os.environ.get("OLLAMA_URL") else None
    mode = os.environ.get("ARB_KB_MODE", "review")
    if mode not in ("review", "live"):
        raise config.ConfigError("ARB_KB_MODE must be review or live")
    return Bot(cfg, Store(home / "state.db"), AuditLog(home / "audit.jsonl"), itsm_client, slack,
               _env_path("ARB_INBOX", home / "inbox"), index, kb_mode=mode, rephrase=rephrase,
               snow=itsm.mapping(config_dir()), clock=clock)


def demo() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        now = [time.mktime(time.strptime("2026-12-28", "%Y-%m-%d"))]
        slack, snow = RecordingSlack(), FakeItsm()
        bot = build(home, slack=slack, itsm_client=snow, clock=lambda: now[0])

        print("ACCESS REQUESTS")
        print("1. Jordan asks for claims write access for 3 days")
        print("   ", bot.command("U01JSMITH", "request claims-write 3 Backfill for the claims team during audit prep",
                                  "demo-1"))
        print("2. Jordan tries to approve the request")
        print("   ", bot.action("U01JSMITH", "approve", "1", "U01JSMITH", "1.000"))
        print("3. The claims owner approves it, while ServiceNow is down")
        snow.down = True
        print("   ", bot.action("U04RCHEN", "approve", "1", "U04RCHEN", "1.000"))
        sent, failed = bot.deliver()
        print(f"    Slack messages sent: {sent}; ticket updates waiting for ServiceNow: {failed}")
        now[0] += 3 * 86400 + 1
        ended, errors = bot.expire_due()
        print(f"4. Three days later, with ServiceNow still down, expiry ends {ended} grant(s), {errors} error(s)")
        for f in sorted((home / "inbox").glob("*.csv")):
            print(f"    feed {f.name.split('-', 2)[2]}: {f.read_text().splitlines()[1]}")
        snow.down = False
        now[0] += 3600
        sent, failed = bot.deliver()
        print(f"5. ServiceNow is back: {sent} queued update(s) delivered in order, {failed} still waiting")
        t = next(iter(snow.tickets.values()))
        print(f"    ticket {t['number']}: request_state={t['request_state']} approval={t['approval']}")
        for note in t["notes"]:
            print("     -", note.split(". Grant feed")[0].split(". Revoke feed")[0])

        print("\nRENEWAL REMINDERS")
        register = renewals.load(config_dir() / "renewals.json")
        fake_tls = lambda host, port: "2027-02-14"  # noqa: E731  no network in the demo
        results = renewals.run(bot, register, fetch=fake_tls)
        bot.deliver()
        print(renewals.fmt(results))
        tasks = [t for t in snow.tickets.values() if t["table"] == "sc_task"]
        print(f"    {len(tasks)} reminder task(s) opened; a second run opens none:",
              sum(r.action == "opened" for r in renewals.run(bot, register, fetch=fake_tls)))

        print("\nQUESTIONS")
        print("   ", bot.question("U03MPATEL", "<@UBOT> how long can I keep temporary access?", "U03MPATEL"))
        ok, count, msg = audit.verify(home / "audit.jsonl")
        print(f"\nAudit log: {msg}")
        bot.store.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="arb", description="Slack access requests with tickets, expiry and renewals.")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8080)
    sub.add_parser("expire")
    sub.add_parser("deliver")
    rn = sub.add_parser("renewals")
    rn.add_argument("--dry-run", action="store_true", help="show what would happen; open no tickets")
    rn.add_argument("--json", action="store_true")
    r = sub.add_parser("reconcile")
    r.add_argument("export", type=Path)
    r.add_argument("--json", action="store_true")
    sub.add_parser("review-report")
    sub.add_parser("audit-verify")
    sub.add_parser("demo")
    args = p.parse_args(argv)
    home = _env_path("ARB_HOME", Path("var"))

    try:
        if args.cmd == "demo":
            return demo()
        if args.cmd == "audit-verify":
            ok, count, msg = audit.verify(home / "audit.jsonl")
            print(msg)
            return 0 if ok else 1
        if args.cmd == "serve":
            from .app import App, serve
            secret = os.environ.get("SLACK_SIGNING_SECRET", "").encode()
            if not secret:
                print("SLACK_SIGNING_SECRET is not set", file=sys.stderr)
                return 2
            serve(App(build(home), secret), args.host, args.port)
            return 0
        offline = args.cmd in ("reconcile", "review-report") or getattr(args, "dry_run", False)
        bot = build(home, slack=RecordingSlack() if offline else None)
        if args.cmd == "expire":
            ended, errors = bot.expire_due()
            sent, failed = bot.deliver()
            print(f"{ended} grant(s) ended, {errors} error(s); {sent} update(s) sent, {failed} queued for retry")
            return 1 if errors else 0
        if args.cmd == "deliver":
            sent, failed = bot.deliver()
            print(f"{sent} sent, {failed} queued for retry; outbox {bot.store.outbox_counts()}")
            return 0
        if args.cmd == "renewals":
            results = renewals.run(bot, renewals.load(config_dir() / "renewals.json"), dry_run=args.dry_run)
            if not args.dry_run:
                bot.deliver()
            print(json.dumps([r.__dict__ for r in results], indent=2) if args.json else renewals.fmt(results))
            return renewals.exit_code(results)
        if args.cmd == "review-report":
            live, n, acc = bot.review_gate()
            print(f"reviewed answers in window: {n}; accuracy: {acc:.0%}; live answers allowed: {live}")
            return 0
        if args.cmd == "reconcile":
            findings = reconcile.reconcile(bot.cfg, bot.store, reconcile.read_accounts(args.export))
            if args.json:
                print(json.dumps([f.__dict__ for f in findings], indent=2))
            else:
                for f in findings:
                    print(f"{f.kind:14} {f.username:12} {f.detail}")
                print(f"{len(findings)} finding(s)")
            return 1 if findings else 0
    except (config.ConfigError, reconcile.ReconcileError, SlackError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 2
