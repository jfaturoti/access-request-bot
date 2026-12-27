"""State, kept in SQLite.

* The idempotency key is unique, so the same Slack request delivered twice can only ever
  create one request.
* Status changes are compare-and-set, so two approvers clicking together cannot both win.
* Ticket and Slack updates go through an outbox table. A grant or a removal never waits on
  ServiceNow or Slack; if either is down, the update is retried later.
* One connection is shared by the server's threads. Every statement runs, and its rows are
  fetched, under one short lock. Network calls never happen while that lock is held.
"""

from __future__ import annotations

import json
import sqlite3
import threading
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
                  ('pending','approved','denied','cancelled','revoked','expired','failed')),
  ticket        text,
  ticket_sys_id text,
  approver      text,
  ended_by      text,
  end_reason    text,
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
create table if not exists outbox (
  id          integer primary key,
  kind        text not null check (kind in ('slack_post','slack_update','itsm_update')),
  payload     text not null,
  order_key   text not null,
  status      text not null default 'queued' check (status in ('queued','sent','dead')),
  attempts    integer not null default 0,
  next_at     real not null,
  last_error  text,
  created_at  real not null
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
create table if not exists renewals (
  id              integer primary key,
  item_id         text not null,
  due             text not null,
  ticket          text,
  ticket_sys_id   text,
  last_threshold  integer,
  status          text not null default 'open' check (status in ('open','closed')),
  opened_at       real not null,
  closed_at       real,
  unique (item_id, due)
);
"""

ACTIVE = ("pending", "approved")
MAX_ATTEMPTS = 10


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("pragma foreign_keys = on")
        self._db.execute("pragma journal_mode = wal")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # every statement goes through one of these two
    def q(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def x(self, sql: str, params: tuple = ()) -> tuple[int, int]:
        """Run a write. Returns (rowcount, lastrowid)."""
        with self._lock:
            cur = self._db.execute(sql, params)
            return cur.rowcount, int(cur.lastrowid or 0)

    def one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        rows = self.q(sql, params)
        return rows[0] if rows else None

    def _insert(self, table: str, row: dict) -> int:
        # Column names come from this package's own code, never from user input.
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        return self.x(f"insert into {table} ({cols}) values ({marks})", tuple(row.values()))[1]

    # ---- requests ---------------------------------------------------------------------
    def by_idem(self, key: str) -> sqlite3.Row | None:
        return self.one("select * from requests where idem_key = ?", (key,))

    def get(self, request_id: int) -> sqlite3.Row | None:
        return self.one("select * from requests where id = ?", (request_id,))

    def active_for(self, requester: str, entitlement: str) -> sqlite3.Row | None:
        return self.one("select * from requests where requester = ? and entitlement = ? and status in (?, ?)",
                        (requester, entitlement, *ACTIVE))

    def active_grant_for_hr(self, hr_id: str) -> sqlite3.Row | None:
        return self.one("select * from requests where hr_id = ? and status = 'approved'", (hr_id,))

    def insert(self, **row: object) -> int:
        row.setdefault("created_at", time.time())
        return self._insert("requests", row)

    def update(self, request_id: int, **fields: object) -> None:
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.x(f"update requests set {sets} where id = ?", (*fields.values(), request_id))

    def transition(self, request_id: int, frm: str, to: str, **fields: object) -> bool:
        """Move a request from one status to another only if it is still in `frm`."""
        sets = ", ".join(["status = ?"] + [f"{k} = ?" for k in fields])
        n, _ = self.x(f"update requests set {sets} where id = ? and status = ?",
                      (to, *fields.values(), request_id, frm))
        return n == 1

    def due_for_expiry(self, now: float) -> list[sqlite3.Row]:
        return self.q("select * from requests where status = 'approved' and expires_at <= ? order by id", (now,))

    def all_requests(self) -> list[sqlite3.Row]:
        return self.q("select * from requests order by id")

    def record_feed(self, request_id: int, action: str, file: str) -> None:
        self.x("insert into feed_writes (request_id, action, file, written_at) values (?,?,?,?)",
               (request_id, action, file, time.time()))

    def claim_feed(self, request_id: int, action: str) -> bool:
        """Claim the right to write a feed file. Exactly one caller wins per request and action."""
        n, _ = self.x("insert or ignore into feed_writes (request_id, action, file, written_at) values (?,?,?,?)",
                      (request_id, action, "", time.time()))
        return n == 1

    def set_feed_file(self, request_id: int, action: str, file: str) -> None:
        self.x("update feed_writes set file = ?, written_at = ? where request_id = ? and action = ?",
               (file, time.time(), request_id, action))

    def release_feed(self, request_id: int, action: str) -> None:
        self.x("delete from feed_writes where request_id = ? and action = ? and file = ''", (request_id, action))

    def feed_write(self, request_id: int, action: str) -> sqlite3.Row | None:
        return self.one("select * from feed_writes where request_id = ? and action = ?", (request_id, action))

    # ---- outbox -----------------------------------------------------------------------
    def enqueue(self, kind: str, payload: dict, order_key: str, now: float | None = None) -> int:
        """Queue an update. Updates with the same order_key (one ticket, one Slack message)
        are sent strictly in order, so a retried old update never lands after a newer one."""
        now = time.time() if now is None else now
        return self._insert("outbox", {"kind": kind, "payload": json.dumps(payload), "order_key": order_key,
                                       "next_at": now, "created_at": now})

    def outbox_due(self, now: float, limit: int = 50) -> list[sqlite3.Row]:
        return self.q("select * from outbox o where status = 'queued' and next_at <= ? and not exists "
                      "(select 1 from outbox e where e.order_key = o.order_key and e.status = 'queued' "
                      "and e.id < o.id) order by id limit ?", (now, limit))

    def outbox_sent(self, item_id: int) -> None:
        self.x("update outbox set status = 'sent', attempts = attempts + 1 where id = ?", (item_id,))

    def outbox_failed(self, item_id: int, error: str, now: float) -> str:
        row = self.one("select attempts from outbox where id = ?", (item_id,))
        attempts = (row["attempts"] if row else 0) + 1
        status = "dead" if attempts >= MAX_ATTEMPTS else "queued"
        wait = min(30 * 2 ** (attempts - 1), 3600)
        self.x("update outbox set attempts = ?, status = ?, last_error = ?, next_at = ? where id = ?",
               (attempts, status, error[:500], now + wait, item_id))
        return status

    def outbox_counts(self) -> dict[str, int]:
        return {r["status"]: r["n"] for r in self.q("select status, count(*) n from outbox group by status")}

    # ---- events and answers -----------------------------------------------------------
    def first_time(self, event_id: str) -> bool:
        """True the first time an event ID is seen. Slack redelivers events it thinks were lost."""
        return self.x("insert or ignore into seen_events values (?, ?)", (event_id, time.time()))[0] == 1

    def add_answer(self, **row: object) -> int:
        row.setdefault("created_at", time.time())
        return self._insert("kb_answers", row)

    def answer(self, answer_id: int) -> sqlite3.Row | None:
        return self.one("select * from kb_answers where id = ?", (answer_id,))

    def review_answer(self, answer_id: int, verdict: str, reviewer: str, status: str) -> bool:
        n, _ = self.x("update kb_answers set verdict = ?, reviewer = ?, status = ?, reviewed_at = ? "
                      "where id = ? and status = 'awaiting_review'",
                      (verdict, reviewer, status, time.time(), answer_id))
        return n == 1

    def recent_verdicts(self, limit: int) -> list[str]:
        rows = self.q("select verdict from kb_answers where verdict is not null order by reviewed_at desc, id desc "
                      "limit ?", (limit,))
        return [r["verdict"] for r in rows]

    # ---- renewals ---------------------------------------------------------------------
    def renewal(self, item_id: str, due: str) -> sqlite3.Row | None:
        return self.one("select * from renewals where item_id = ? and due = ?", (item_id, due))

    def open_renewals(self, item_id: str | None = None) -> list[sqlite3.Row]:
        if item_id is None:
            return self.q("select * from renewals where status = 'open' order by due")
        return self.q("select * from renewals where status = 'open' and item_id = ? order by due", (item_id,))

    def add_renewal(self, **row: object) -> int:
        row.setdefault("opened_at", time.time())
        return self._insert("renewals", row)

    def update_renewal(self, renewal_id: int, **fields: object) -> None:
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.x(f"update renewals set {sets} where id = ?", (*fields.values(), renewal_id))
