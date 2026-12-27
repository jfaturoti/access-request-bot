"""The request lifecycle: request, approve or deny, grant, expire.

Rules enforced here, not left to Slack:
  * Only people in the directory can request, and only catalog entitlements, for no longer
    than the entitlement allows.
  * Nobody approves their own request, and only the entitlement's approver group can approve.
  * A request is decided once. Two approvers clicking at the same moment cannot both win.
  * One temporary grant per person at a time, because db-jml-provisioning grants by job code.
  * Every step writes the audit log and a note on the ticket.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

from . import feed, kb
from .audit import AuditLog
from .config import Config
from .itsm import Itsm
from .slack_api import approval_blocks, review_blocks
from .store import Store

DAY = 86400
REVIEW_WINDOW = 20
REVIEW_TARGET = 0.95
HELP = ("Commands:\n"
        "`/access list` shows what you can request\n"
        "`/access request <entitlement> <days> <reason>` asks for access\n"
        "`/access status` shows your requests\n"
        "Mention me with a question to get an answer from the approved knowledge base.")


def _clean(text: str, limit: int) -> str:
    text = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    text = text.replace("<", "").replace(">", "").replace("&", "and")
    return " ".join(text.split())[:limit]


class Bot:
    def __init__(self, cfg: Config, store: Store, audit: AuditLog, itsm: Itsm, slack, inbox: Path,
                 index: kb.Index, *, kb_mode: str = "review", rephrase=None, clock=time.time) -> None:
        self.cfg, self.store, self.audit, self.itsm, self.slack = cfg, store, audit, itsm, slack
        self.inbox, self.index, self.kb_mode, self.rephrase, self.clock = inbox, index, kb_mode, rephrase, clock

    # ---- slash command -------------------------------------------------------------------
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
        number, sys_id = self.itsm.create_ticket(
            f"arb-{idem_key}", f"Access request: {ent.id} for {person.username}",
            f"{person.name} ({person.username}) requests {ent.name} for {days} days. Reason: {reason}")
        rid = self.store.insert(idem_key=idem_key, requester=user, hr_id=person.hr_id, username=person.username,
                                entitlement=ent.id, job_code=ent.job_code, base_job_code=person.base_job_code,
                                days=days, justification=reason, status="pending", ticket=number,
                                ticket_sys_id=sys_id, created_at=self.clock())
        self.audit.append("requested", request=rid, requester=user, entitlement=ent.id, days=days, ticket=number)
        text = (f"*Access request #{rid}* ({number})\n{person.name} asks for *{ent.name}* "
                f"for {days} days.\nReason: {reason}")
        for approver in approvers:
            self.slack.post(approver, text, approval_blocks(rid, text))
        return f"Request #{rid} is open as {number}. I've asked {len(approvers)} approver(s)."

    # ---- buttons -------------------------------------------------------------------------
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
            self.itsm.add_note(row["ticket_sys_id"], f"Denied by {user} in Slack.")
            self.itsm.set_state(row["ticket_sys_id"], "denied")
            self.slack.post(row["requester"], f"Request #{row['id']} for `{row['entitlement']}` was denied.")
            self.slack.update(channel, ts, f"Request #{row['id']}: denied by <@{user}>.")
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
            self.itsm.add_note(row["ticket_sys_id"], f"Approved by {user}, but the feed could not be written.")
            self.itsm.set_state(row["ticket_sys_id"], "failed")
            return "Approved, but provisioning failed. The ticket has the details."
        self.store.record_feed(row["id"], "grant", path.name)
        self.audit.append("approved", request=row["id"], by=user, feed=path.name, expires_at=round(expires))
        until = time.strftime("%Y-%m-%d", time.gmtime(expires))
        self.itsm.add_note(row["ticket_sys_id"], f"Approved by {user}. Grant feed {path.name}. Ends {until}.")
        self.itsm.set_state(row["ticket_sys_id"], "approved")
        self.slack.post(row["requester"], f"Request #{row['id']} was approved. `{row['entitlement']}` is being "
                                          f"granted and ends on {until}.")
        self.slack.update(channel, ts, f"Request #{row['id']}: approved by <@{user}>, ends {until}.")
        return "Approved."

    # ---- expiry --------------------------------------------------------------------------
    def expire_due(self) -> int:
        count = 0
        for row in self.store.due_for_expiry(self.clock()):
            if self.store.feed_write(row["id"], "revoke") is None:
                # Return to the person's job code as the directory has it now, not as it was when
                # they asked. If HR moved them in the meantime, they land on the new job's profile.
                person = self.cfg.users.get(row["requester"])
                base = person.base_job_code if person else row["base_job_code"]
                path = feed.write(self.inbox, row["id"], "revoke",
                                  [feed.line(row["hr_id"], row["username"], base)])
                self.store.record_feed(row["id"], "revoke", path.name)
            else:
                path = Path(self.store.feed_write(row["id"], "revoke")["file"])
            if not self.store.transition(row["id"], "approved", "expired", ended_at=self.clock()):
                continue
            self.audit.append("expired", request=row["id"], feed=path.name)
            self.itsm.add_note(row["ticket_sys_id"], f"Access ended. Revoke feed {path.name}.")
            self.itsm.set_state(row["ticket_sys_id"], "expired")
            self.slack.post(row["requester"], f"Your `{row['entitlement']}` access (request #{row['id']}) has ended.")
            count += 1
        return count

    # ---- questions -----------------------------------------------------------------------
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
            self.slack.post(reviewer, draft, review_blocks(aid, draft))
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
            self.slack.post(row["channel"] or row["asker"], f"{row['answer']}\n_Source: {row['source']}_")
        else:
            self.slack.post(row["asker"], "I couldn't confirm an answer to your question. Please ask the "
                                          "service desk.")
        self.slack.update(channel, ts, f"Answer #{row['id']} marked {'correct' if correct else 'incorrect'}.")
        return "Recorded."
