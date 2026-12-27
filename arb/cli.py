"""Command line: python -m arb <command>

  serve           run the Slack endpoints
  expire          end grants that are due (run from cron or a systemd timer)
  reconcile FILE  compare the bot's records with a database export
  review-report   answer accuracy and whether live answers are allowed
  audit-verify    check the audit log's hash chain
  demo            run a full request in a temporary folder with fake Slack and ServiceNow

Settings come from the environment so secrets never sit in files or arguments:
  ARB_HOME            folder for state.db and audit.jsonl (default ./var)
  ARB_CONFIG          folder with catalog.json and directory.json (default ./config)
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

from . import audit, config, kb, reconcile
from .audit import AuditLog
from .itsm import FakeItsm, ServiceNow
from .slack_api import RecordingSlack, Slack
from .store import Store
from .workflow import Bot

ROOT = Path(__file__).resolve().parent.parent


def _env_path(name: str, default: Path) -> Path:
    return Path(os.environ.get(name, str(default)))


def build(home: Path, slack=None, itsm=None, clock=time.time) -> Bot:
    cfg = config.load(_env_path("ARB_CONFIG", ROOT / "config"))
    index = kb.Index(kb.load(_env_path("ARB_KB", ROOT / "kb")))
    if itsm is None:
        url = os.environ.get("SNOW_URL")
        itsm = (ServiceNow(url, os.environ["SNOW_CLIENT_ID"], os.environ["SNOW_CLIENT_SECRET"])
                if url else FakeItsm())
    if slack is None:
        slack = Slack(os.environ.get("SLACK_BOT_TOKEN", ""))
    rephrase = kb.ollama_rephraser(os.environ["OLLAMA_URL"]) if os.environ.get("OLLAMA_URL") else None
    mode = os.environ.get("ARB_KB_MODE", "review")
    if mode not in ("review", "live"):
        raise config.ConfigError("ARB_KB_MODE must be review or live")
    return Bot(cfg, Store(home / "state.db"), AuditLog(home / "audit.jsonl"), itsm, slack,
               _env_path("ARB_INBOX", home / "inbox"), index, kb_mode=mode, rephrase=rephrase, clock=clock)


def demo() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        now = [time.time()]
        slack, itsm = RecordingSlack(), FakeItsm()
        bot = build(home, slack=slack, itsm=itsm, clock=lambda: now[0])
        print("1. Jordan asks for claims write access for 3 days")
        print("   ", bot.command("U01JSMITH", "request claims-write 3 Backfill for the claims team during audit prep",
                                  "demo-1"))
        print("2. Jordan tries to approve the request")
        print("   ", bot.action("U01JSMITH", "approve", "1", "U01JSMITH", "1.000"))
        print("3. The claims owner approves it")
        print("   ", bot.action("U04RCHEN", "approve", "1", "U04RCHEN", "1.000"))
        now[0] += 3 * 86400 + 1
        print("4. Three days later the expiry job runs:", bot.expire_due(), "grant ended")
        for f in sorted((home / "inbox").glob("*.csv")):
            print(f"   feed {f.name}: {f.read_text().splitlines()[1]}")
        t = next(iter(itsm.tickets.values()))
        print(f"5. Ticket {t['number']} is {t['state']} with notes:")
        for note in t["notes"]:
            print("    -", note)
        print("6. A question answered from the knowledge base (held for review):")
        print("   ", bot.question("U03MPATEL", "<@UBOT> how long can I keep temporary access?", "U03MPATEL"))
        ok, count, msg = audit.verify(home / "audit.jsonl")
        print(f"7. Audit log: {msg}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="arb", description="Slack access requests with tickets and expiry.")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8080)
    sub.add_parser("expire")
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
            print(f"{count} records: {msg}")
            return 0 if ok else 1
        if args.cmd == "serve":
            from .app import App, serve
            secret = os.environ.get("SLACK_SIGNING_SECRET", "").encode()
            if not secret:
                print("SLACK_SIGNING_SECRET is not set", file=sys.stderr)
                return 2
            serve(App(build(home), secret), args.host, args.port)
            return 0
        bot = build(home, slack=None if args.cmd == "expire" else RecordingSlack())
        if args.cmd == "expire":
            print(f"{bot.expire_due()} grant(s) ended")
            return 0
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
    except (config.ConfigError, reconcile.ReconcileError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 2
