"""The request lifecycle: request, approve or deny, grant, revoke, expire.

Rules enforced here, not left to Slack:
  * Only people in the directory can request, and only catalog entitlements, for no longer
    than the entitlement allows.
  * Nobody approves their own request, and only the entitlement's approver group can approve.
  * A request is decided once. Two approvers clicking at the same moment cannot both win.
  * One temporary grant per person at a time, because db-jml-provisioning grants by job code.
  * Access can be ended early by the person who holds it, the entitlement's approvers, or
    the security team.

Grants and removals are written to the provisioning feed straight away. Ticket notes,
ticket states and Slack messages go to the outbox and are sent by deliver(), so a
ServiceNow or Slack outage delays a notification but never a removal.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import feed, kb
from .audit import AuditLog
from .config import Config
from .itsm import DEFAULTS, Itsm, ItsmError
from .slack_api import approval_blocks, review_blocks
from .store import Store

DAY = 86400
REVIEW_WINDOW = 20
REVIEW_TARGET = 0.95
STALE_CLAIM = 300  # seconds before an unfinished removal claim is taken over
HELP = ("Commands:\n"
        "`/access list` shows what you can request\n"
        "`/access request <entitlement> <days> <reason>` asks for access\n"
        "`/access status` shows your requests\n"
        "`/access revoke <request number> <reason>` ends access early, or cancels a pending request\n"
        "`/access renewals` shows certificates, licenses and contracts due within 90 days\n"
        "Mention me with a question to get an answer from the approved knowledge base.")


def _clean(text: str, limit: int) -> str:
    text = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    text = text.replace("<", "").replace(">", "").replace("&", "and")
    return " ".join(text.split())[:limit]


def _date(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


class Bot:
    def __init__(self, cfg: Config, store: Store, audit: AuditLog, itsm: Itsm, slack, inbox: Path,
                 index: kb.Index, *, kb_mode: str = "review", rephrase=None, snow: dict | None = None,
                 clock=time.time) -> None:
        self.cfg, self.store, self.audit, self.itsm, self.slack = cfg, store, audit, itsm, slack
        self.inbox, self.index, self.kb_mode, self.rephrase, self.clock = inbox, index, kb_mode, rephrase, clock
        self.snow = snow or DEFAULTS

    # ---- outbox ------------------------------------------------------------------------
    def post(self, channel: str, text: str, blocks: list | None = None) -> None:
        self.store.enqueue("slack_post", {"channel": channel, "text": text, "blocks": blocks},
                           f"post:{channel}", self.clock())

    def edit(self, channel: str, ts: str, text: str) -> None:
        if channel and ts:
            self.store.enqueue("slack_update", {"channel": channel, "ts": ts, "text": text},
                               f"msg:{channel}:{ts}", self.clock())

    def ticket(self, sys_id: str, status: str | None = None, note: str | None = None,
               table: str | None = None, fields: dict | None = None) -> None:
        if not sys_id:
            return
        out = dict(fields or {})
        if status:
            out.update(self.snow["request_fields"][status])
        if note:
            out["work_notes"] = note
        self.store.enqueue("itsm_update", {"table": table or self.snow["request_table"], "sys_id": sys_id,
                                           "fields": out}, f"ticket:{sys_id}", self.clock())

    def deliver(self, limit: int = 200) -> tuple[int, int]:
        """Send queued ticket updates and Slack messages. Returns (sent, failed).

        Updates for one ticket or one message go out in order. A pass only sees the oldest
        queued update per ticket, so passes repeat until nothing more can be sent.
        """
        sent = failed = 0
        blocked: set[str] = set()
        while sent + failed < limit:
            batch = [i for i in self.store.outbox_due(self.clock(), limit) if i["order_key"] not in blocked]
            if not batch:
                break
            for item in batch:
                p = json.loads(item["payload"])
                try:
                    if item["kind"] == "slack_post":
                        self.slack.post(p["channel"], p["text"], p.get("blocks"))
                    elif item["kind"] == "slack_update":
                        self.slack.update(p["channel"], p["ts"], p["text"])
                    else:
                        self.itsm.update(p["table"], p["sys_id"], p["fields"])
                except Exception as exc:  # noqa: BLE001  any failure is retried later
                    failed += 1
                    blocked.add(item["order_key"])
                    if self.store.outbox_failed(item["id"], str(exc), self.clock()) == "dead":
                        self.audit.append("delivery_dead", outbox=item["id"], kind=item["kind"],
                                          error=str(exc)[:200])
                    continue
                self.store.outbox_sent(item["id"])
                sent += 1
        return sent, failed

    # ---- slash command -----------------------------------------------------------------
    def command(self, user: str, text: str, idem_key: str) -> str:
        parts = text.strip().split(maxsplit=3)
        verb = parts[0].lower() if parts else "help"
        if verb == "list":
            return "\n".join(f"`{e.id}` {e.name}, up to {e.max_days} days ({e.risk} risk)"
                             for e in self.cfg.entitlements.values())
        if verb == "status":
            rows = [r for r in self.store.all_requests() if r["requester"] == user]
            if not rows:
                return "You have no requests."
            return "\n".join(f"#{r['id']} `{r['entitlement']}` {r['status']} ({r['ticket']})" for r in rows[-10:])
        if verb == "request":
            if len(parts) < 4:
                return "Usage: `/access request <entitlement> <days> <reason>`"
            return self.request(user, parts[1], parts[2], parts[3], idem_key)
        if verb == "revoke":
            rest = text.strip().split(maxsplit=2)
            if len(rest) < 3 or not rest[1].lstrip("#").isdigit():
                return "Usage: `/access revoke <request number> <reason>`"
            return self.revoke(user, int(rest[1].lstrip("#")), rest[2])
        if verb == "renewals":
            rows = self.store.open_renewals()
            if not rows:
                return "Nothing in the renewal register is due within 90 days."
            return "\n".join(f"`{r['item_id']}` due {r['due']} ({r['ticket']})" for r in rows)
        return HELP

    def request(self, user: str, entitlement: str, days_text: str, reason: str, idem_key: str) -> str:
        existing = self.store.by_idem(idem_key)
        if existing:
            return f"Request #{existing['id']} is already open as {existing['ticket']}."
        person = self.cfg.users.get(user)
        if person is None:
            self.audit.append("request_refused", requester=user, reason="not in directory")
            return "You are not in the access directory, so I can't take requests from you."
        ent = self.cfg.entitlements.get(entitlement)
        if ent is None:
            return f"`{_clean(entitlement, 40)}` is not in the catalog. Try `/access list`."
        if not days_text.isdigit() or not 1 <= int(days_text) <= ent.max_days:
            return f"Days must be a whole number from 1 to {ent.max_days} for `{ent.id}`."
        reason = _clean(reason, 500)
        if len(reason) < 10:
            return "Please give a reason of at least 10 characters."
        if ent.job_code == person.base_job_code:
            return f"Your job already gives you `{ent.id}`."
        if self.store.active_for(user, ent.id):
            return f"You already have an open or active request for `{ent.id}`."
        if self.store.active_grant_for_hr(person.hr_id):
            return "You already have a temporary grant. It must end before you can request another."
        approvers = [a for a in self.cfg.approvers_for(ent.id) if a != user]
        if not approvers:
            return "The only approver for this entitlement is you, so it needs a different approver group."

        days = int(days_text)
        # The ticket number is part of the record, so this one call is made before anything
        # is saved. If ServiceNow is down, nothing is requested and the person can retry.
        try:
            number, sys_id = self.itsm.create(self.snow["request_table"], f"arb-{idem_key}", {
                "short_description": f"Access request: {ent.id} for {person.username}",
                "description": f"{person.name} ({person.username}) requests {ent.name} for {days} days. "
                               f"Reason: {reason}",
                **self.snow["request_fields"]["pending"]})
        except (ItsmError, OSError) as exc:
            self.audit.append("request_failed", requester=user, entitlement=ent.id, error=str(exc)[:200])
            return "The ticketing system isn't responding, so nothing was requested. Please try again shortly."
        try:
            rid = self.store.insert(idem_key=idem_key, requester=user, hr_id=person.hr_id,
                                    username=person.username, entitlement=ent.id, job_code=ent.job_code,
                                    base_job_code=person.base_job_code, days=days, justification=reason,
                                    status="pending", ticket=number, ticket_sys_id=sys_id, created_at=self.clock())
        except Exception:  # noqa: BLE001  a duplicate delivery inserted the same key first
            existing = self.store.by_idem(idem_key)
            if existing:
                return f"Request #{existing['id']} is already open as {existing['ticket']}."
            raise
        self.audit.append("requested", request=rid, requester=user, entitlement=ent.id, days=days, ticket=number)
        text = (f"*Access request #{rid}* ({number})\n{person.name} asks for *{ent.name}* "
                f"for {days} days.\nReason: {reason}")
        for approver in approvers:
            self.post(approver, text, approval_blocks(rid, text))
        return f"Request #{rid} is open as {number}. I've asked {len(approvers)} approver(s)."

    # ---- buttons -----------------------------------------------------------------------
    def action(self, user: str, action_id: str, value: str, channel: str, ts: str) -> str:
        if action_id in ("kb_correct", "kb_incorrect"):
            return self.review(user, action_id == "kb_correct", value, channel, ts)
        if action_id not in ("approve", "deny") or not value.isdigit():
            return "Unknown action."
        row = self.store.get(int(value))
        if row is None:
            return "That request no longer exists."
        if user == row["requester"]:
            self.audit.append("decision_refused", request=row["id"], by=user, reason="self-approval")
            return "You can't decide your own request."
        if user not in self.cfg.approvers_for(row["entitlement"]):
            self.audit.append("decision_refused", request=row["id"], by=user, reason="not an approver")
            return "You aren't an approver for this entitlement."
        now = self.clock()
        if action_id == "deny":
            if not self.store.transition(row["id"], "pending", "denied", approver=user, decided_at=now):
                return f"Request #{row['id']} was already {self.store.get(row['id'])['status']}."
            self.audit.append("denied", request=row["id"], by=user)
            self.ticket(row["ticket_sys_id"], "denied", f"Denied by {user} in Slack.")
            self.post(row["requester"], f"Request #{row['id']} for `{row['entitlement']}` was denied.")
            self.edit(channel, ts, f"Request #{row['id']}: denied by <@{user}>.")
            return "Denied."

        expires = now + row["days"] * DAY
        if not self.store.transition(row["id"], "pending", "approved", approver=user, decided_at=now,
                                     expires_at=expires):
            return f"Request #{row['id']} was already {self.store.get(row['id'])['status']}."
        try:
            path = feed.write(self.inbox, row["id"], "grant",
                              [feed.line(row["hr_id"], row["username"], row["job_code"])])
        except (OSError, feed.FeedError) as exc:
            self.store.update(row["id"], status="failed")
            self.audit.append("grant_failed", request=row["id"], error=str(exc))
            self.ticket(row["ticket_sys_id"], "failed", f"Approved by {user}, but the feed could not be written.")
            return "Approved, but provisioning failed. The ticket has the details."
        self.store.record_feed(row["id"], "grant", path.name)
        self.audit.append("approved", request=row["id"], by=user, feed=path.name, expires_at=round(expires))
        until = _date(expires)
        self.ticket(row["ticket_sys_id"], "approved", f"Approved by {user}. Grant feed {path.name}. Ends {until}.")
        self.post(row["requester"], f"Request #{row['id']} was approved. `{row['entitlement']}` is being "
                                    f"granted and ends on {until}.")
        self.edit(channel, ts, f"Request #{row['id']}: approved by <@{user}>, ends {until}.")
        return "Approved."

    # ---- ending access -----------------------------------------------------------------
    def _write_revoke(self, row) -> str | None:
        """Write the removal once. Returns the file name, or None if another caller owns it."""
        if not self.store.claim_feed(row["id"], "revoke"):
            done = self.store.feed_write(row["id"], "revoke")
            if done and done["file"]:
                return done["file"]
            # A claim with no file is either being written right now or was left by a crash.
            if done and time.time() - done["written_at"] > STALE_CLAIM:
                self.store.release_feed(row["id"], "revoke")
                return self._write_revoke(row)
            return None
        # Return to the person's job code as the directory has it now, not as it was when
        # they asked. If HR moved them in the meantime, they land on the new job's profile.
        person = self.cfg.users.get(row["requester"])
        base = person.base_job_code if person else row["base_job_code"]
        try:
            path = feed.write(self.inbox, row["id"], "revoke", [feed.line(row["hr_id"], row["username"], base)])
        except BaseException:
            self.store.release_feed(row["id"], "revoke")
            raise
        self.store.set_feed_file(row["id"], "revoke", path.name)
        return path.name

    def revoke(self, user: str, request_id: int, reason: str) -> str:
        row = self.store.get(request_id)
        if row is None:
            return f"There is no request #{request_id}."
        allowed = (user == row["requester"] or user in self.cfg.approvers_for(row["entitlement"])
                   or user in self.cfg.security_team)
        if not allowed:
            self.audit.append("revoke_refused", request=request_id, by=user)
            return "Only the requester, the entitlement's approvers or the security team can end this access."
        reason = _clean(reason, 300)
        now = self.clock()
        if row["status"] == "pending":
            if not self.store.transition(request_id, "pending", "cancelled", ended_by=user, end_reason=reason,
                                         ended_at=now):
                return f"Request #{request_id} is now {self.store.get(request_id)['status']}."
            self.audit.append("cancelled", request=request_id, by=user, reason=reason)
            self.ticket(row["ticket_sys_id"], "cancelled", f"Cancelled by {user} in Slack. Reason: {reason}")
            return f"Request #{request_id} is cancelled."
        if row["status"] != "approved":
            return f"Request #{request_id} is {row['status']}, so there is no access to end."
        file = self._write_revoke(row)
        if file is None:
            return f"The removal for request #{request_id} is already being written."
        if not self.store.transition(request_id, "approved", "revoked", ended_by=user, end_reason=reason,
                                     ended_at=now):
            return f"Request #{request_id} is now {self.store.get(request_id)['status']}."
        self.audit.append("revoked", request=request_id, by=user, reason=reason, feed=file)
        self.ticket(row["ticket_sys_id"], "revoked", f"Ended early by {user}. Reason: {reason}. Revoke feed {file}.")
        if user != row["requester"]:
            self.post(row["requester"], f"Your `{row['entitlement']}` access (request #{request_id}) was ended "
                                        f"early by <@{user}>. Reason: {reason}")
        return f"Access for request #{request_id} is being removed."

    def expire_due(self) -> tuple[int, int]:
        """End every grant that is due. One bad record never stops the others. Returns (ended, errors)."""
        ended = errors = 0
        for row in self.store.due_for_expiry(self.clock()):
            try:
                file = self._write_revoke(row)
                if file is None:  # another caller is writing it; check again next run
                    continue
                if not self.store.transition(row["id"], "approved", "expired", ended_at=self.clock()):
                    continue
            except Exception as exc:  # noqa: BLE001
                errors += 1
                self.audit.append("expire_failed", request=row["id"], error=str(exc)[:200])
                continue
            self.audit.append("expired", request=row["id"], feed=file)
            self.ticket(row["ticket_sys_id"], "expired", f"Access ended. Revoke feed {file}.")
            self.post(row["requester"], f"Your `{row['entitlement']}` access (request #{row['id']}) has ended.")
            ended += 1
        return ended, errors

    # ---- questions ---------------------------------------------------------------------
    def review_gate(self) -> tuple[bool, int, float]:
        verdicts = self.store.recent_verdicts(REVIEW_WINDOW)
        if len(verdicts) < REVIEW_WINDOW:
            return False, len(verdicts), 0.0
        accuracy = verdicts.count("correct") / len(verdicts)
        return accuracy >= REVIEW_TARGET, len(verdicts), accuracy

    def question(self, user: str, text: str, channel: str) -> str | None:
        question = _clean(re.sub(r"<@[A-Z0-9]+>", "", text), 500)
        found = kb.answer(self.index, question, self.rephrase)
        if found is None:
            self.store.add_answer(asker=user, channel=channel, question=question, mode=self.kb_mode,
                                  status="no_answer")
            self.audit.append("kb_no_answer", asker=user)
            return ("I don't have an approved answer for that. Please ask the service desk, "
                    "or use `/access` for access requests.")
        live = self.kb_mode == "live" and self.review_gate()[0]
        aid = self.store.add_answer(asker=user, channel=channel, question=question, answer=found.text,
                                    source=found.source, score=found.score, mode="live" if live else "review",
                                    status="sent" if live else "awaiting_review")
        self.audit.append("kb_answer", answer=aid, asker=user, source=found.source, live=live)
        if live:
            return f"{found.text}\n_Source: {found.source}_"
        draft = (f"*Draft answer #{aid}* for <@{user}>\n>{question}\n{found.text}\n_Source: {found.source}, "
                 f"score {found.score}_")
        for reviewer in self.cfg.kb_reviewers:
            self.post(reviewer, draft, review_blocks(aid, draft))
        return "Thanks. A reviewer is checking the answer and I'll send it shortly."

    def review(self, user: str, correct: bool, value: str, channel: str, ts: str) -> str:
        if user not in self.cfg.kb_reviewers or not value.isdigit():
            return "You aren't a knowledge base reviewer."
        row = self.store.answer(int(value))
        if row is None or not self.store.review_answer(row["id"], "correct" if correct else "incorrect", user,
                                                       "sent" if correct else "rejected"):
            return "That answer was already reviewed."
        self.audit.append("kb_reviewed", answer=row["id"], by=user, correct=correct)
        if correct:
            self.post(row["channel"] or row["asker"], f"{row['answer']}\n_Source: {row['source']}_")
        else:
            self.post(row["asker"], "I couldn't confirm an answer to your question. Please ask the service desk.")
        self.edit(channel, ts, f"Answer #{row['id']} marked {'correct' if correct else 'incorrect'}.")
        return "Recorded."
