"""Request state, kept in SQLite.

The idempotency key is unique, so the same Slack request delivered twice (Slack retries
when it does not get a reply in three seconds) can only ever create one request.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

SCHEMA = """
create table if not exists requests (
  id            integer primary key,
  idem_key      text not null unique,
  requester     text not null,
  hr_id         text not null,
  username      text not null,
  entitlement   text not null,
  job_code      text not null,
  base_job_code text not null,
  days          integer not null check (days between 1 and 365),
  justification text not null,
  status        text not null check (status in
                  ('pending','approved','denied','revoked','expired','failed')),
  ticket        text,
  ticket_sys_id text,
  approver      text,
  channel       text,
  message_ts    text,
  created_at    real not null,
  decided_at    real,
  expires_at    real,
  ended_at      real
);
create table if not exists feed_writes (
  id          integer primary key,
  request_id  integer not null references requests(id),
  action      text not null check (action in ('grant','revoke')),
  file        text not null,
  written_at  real not null,
  unique (request_id, action)
);
create table if not exists seen_events (
  event_id   text primary key,
  seen_at    real not null
);
create table if not exists kb_answers (
  id          integer primary key,
  asker       text not null,
  channel     text,
  question    text not null,
  answer      text,
  source      text,
  score       real,
  mode        text not null check (mode in ('review','live')),
  status      text not null check (status in
                ('awaiting_review','sent','rejected','no_answer')),
  verdict     text check (verdict in ('correct','incorrect')),
  reviewer    text,
  created_at  real not null,
  reviewed_at real
);
"""

ACTIVE = ("pending", "approved")


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)  # callers serialise access
        self.db.row_factory = sqlite3.Row
        self.db.execute("pragma foreign_keys = on")
        self.db.executescript(SCHEMA)

    def by_idem(self, key: str) -> sqlite3.Row | None:
        return self.db.execute("select * from requests where idem_key = ?", (key,)).fetchone()

    def get(self, request_id: int) -> sqlite3.Row | None:
        return self.db.execute("select * from requests where id = ?", (request_id,)).fetchone()

    def active_for(self, requester: str, entitlement: str) -> sqlite3.Row | None:
        return self.db.execute(
            "select * from requests where requester = ? and entitlement = ? and status in (?, ?)",
            (requester, entitlement, *ACTIVE)).fetchone()

    def active_grant_for_hr(self, hr_id: str) -> sqlite3.Row | None:
        return self.db.execute(
            "select * from requests where hr_id = ? and status = 'approved'", (hr_id,)).fetchone()

    def insert(self, **row: object) -> int:
        row.setdefault("created_at", time.time())
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        cur = self.db.execute(f"insert into requests ({cols}) values ({marks})", tuple(row.values()))
        return int(cur.lastrowid)

    def update(self, request_id: int, **fields: object) -> None:
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.db.execute(f"update requests set {sets} where id = ?", (*fields.values(), request_id))

    def transition(self, request_id: int, frm: str, to: str, **fields: object) -> bool:
        """Move a request from one status to another only if it is still in `frm`.

        Two approvers clicking at the same moment both call this; exactly one wins.
        """
        sets = ", ".join(["status = ?"] + [f"{k} = ?" for k in fields])
        cur = self.db.execute(f"update requests set {sets} where id = ? and status = ?",
                              (to, *fields.values(), request_id, frm))
        return cur.rowcount == 1

    def due_for_expiry(self, now: float) -> list[sqlite3.Row]:
        return self.db.execute(
            "select * from requests where status = 'approved' and expires_at <= ? order by id",
            (now,)).fetchall()

    def record_feed(self, request_id: int, action: str, file: str) -> None:
        self.db.execute("insert into feed_writes (request_id, action, file, written_at) values (?,?,?,?)",
                        (request_id, action, file, time.time()))

    def feed_write(self, request_id: int, action: str) -> sqlite3.Row | None:
        return self.db.execute("select * from feed_writes where request_id = ? and action = ?",
                               (request_id, action)).fetchone()

    def first_time(self, event_id: str) -> bool:
        """True the first time an event ID is seen. Slack redelivers events it thinks were lost."""
        cur = self.db.execute("insert or ignore into seen_events values (?, ?)", (event_id, time.time()))
        return cur.rowcount == 1

    def add_answer(self, **row: object) -> int:
        row.setdefault("created_at", time.time())
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        cur = self.db.execute(f"insert into kb_answers ({cols}) values ({marks})", tuple(row.values()))
        return int(cur.lastrowid)

    def answer(self, answer_id: int) -> sqlite3.Row | None:
        return self.db.execute("select * from kb_answers where id = ?", (answer_id,)).fetchone()

    def review_answer(self, answer_id: int, verdict: str, reviewer: str, status: str) -> bool:
        cur = self.db.execute(
            "update kb_answers set verdict = ?, reviewer = ?, status = ?, reviewed_at = ? "
            "where id = ? and status = 'awaiting_review'",
            (verdict, reviewer, status, time.time(), answer_id))
        return cur.rowcount == 1

    def recent_verdicts(self, limit: int) -> list[str]:
        rows = self.db.execute(
            "select verdict from kb_answers where verdict is not null order by reviewed_at desc limit ?",
            (limit,)).fetchall()
        return [r["verdict"] for r in rows]

    def all_requests(self) -> list[sqlite3.Row]:
        return self.db.execute("select * from requests order by id").fetchall()
