"""Renewal reminders for certificates, licenses, contracts and other things that expire.

Items live in config/renewals.json. Each run (daily, from cron):

  * An item 90 days or less from its due date gets one ServiceNow task for that renewal,
    assigned to its group, with the due date set, and its owner gets a Slack message.
  * At each later threshold (60, 30, 14 and 7 days by default) and once it is overdue,
    the same task gets a note and a higher urgency, and the owner is reminded again.
  * When the due date in the register moves (the renewal happened), the old task is closed
    with a note, and the next cycle starts when the new date comes within 90 days.
  * For a certificate with a `tls` endpoint, the expiry is read from the live certificate,
    so the register cannot drift from what is actually deployed. A certificate that fails
    verification (expired, wrong name, untrusted) is treated as due today.

Ticket creation is idempotent per item and due date, so a rerun never opens a second task.
Exit codes for `arb renewals`: 0 nothing within the window, 1 something due, overdue or
not checkable, 2 the register is invalid.
"""

from __future__ import annotations

import json
import re
import socket
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from .config import SLACK_ID_RE, ConfigError

ITEM_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,59}$")
HOST_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}$")
KINDS = ("certificate", "license", "contract", "subscription", "secret_rotation", "domain", "other")


@dataclass(frozen=True)
class Item:
    id: str
    name: str
    kind: str
    due: str | None
    tls: tuple[str, int] | None
    owner: str
    assignment_group: str
    notes: str


@dataclass(frozen=True)
class Register:
    thresholds: tuple[int, ...]
    items: tuple[Item, ...]


@dataclass
class Result:
    item: str
    due: str | None
    days_left: int | None
    action: str
    ticket: str | None = None
    detail: str = ""


def _need(cond: bool, msg: str) -> None:
    if not cond:
        raise ConfigError(msg)


def _valid_date(text: str) -> bool:
    try:
        date.fromisoformat(text)
    except (TypeError, ValueError):
        return False
    return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", text))


def load(path: Path) -> Register:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read {path.name}: {exc}") from exc
    thresholds = tuple(data.get("thresholds", [90, 60, 30, 14, 7]))
    _need(all(isinstance(t, int) and 1 <= t <= 365 for t in thresholds) and len(set(thresholds)) == len(thresholds),
          "thresholds must be distinct whole days from 1 to 365")
    thresholds = tuple(sorted(thresholds, reverse=True))
    items, seen = [], set()
    for raw in data.get("items", []):
        iid = raw.get("id", "")
        _need(bool(ITEM_ID_RE.match(iid)), f"bad item id {iid!r}")
        _need(iid not in seen, f"duplicate item {iid!r}")
        seen.add(iid)
        _need(raw.get("kind") in KINDS, f"{iid}: kind must be one of {KINDS}")
        due = raw.get("due")
        _need(due is None or _valid_date(due), f"{iid}: due must be YYYY-MM-DD")
        tls = None
        if raw.get("tls"):
            host, _, port = str(raw["tls"]).rpartition(":")
            _need(bool(HOST_RE.match(host)) and port.isdigit() and 1 <= int(port) <= 65535,
                  f"{iid}: tls must be host:port")
            tls = (host, int(port))
        _need(due is not None or tls is not None, f"{iid}: needs a due date or a tls endpoint")
        _need(bool(SLACK_ID_RE.match(raw.get("owner", ""))), f"{iid}: owner must be a Slack user ID")
        group = raw.get("assignment_group", "")
        _need(0 < len(group) <= 80 and not re.search(r"[\x00-\x1f]", group), f"{iid}: bad assignment_group")
        items.append(Item(iid, raw.get("name", iid)[:160], raw["kind"], due, tls, raw["owner"], group,
                          str(raw.get("notes", ""))[:1000]))
    return Register(thresholds, tuple(items))


class CertificateInvalidError(Exception):
    pass


def tls_expiry(host: str, port: int, timeout: float = 10.0) -> str:
    """Return the certificate's notAfter date (YYYY-MM-DD) from a verified TLS connection."""
    ctx = ssl.create_default_context()
    try:
        with socket.create_connection((host, port), timeout=timeout) as raw:
            with ctx.wrap_socket(raw, server_hostname=host) as tls:
                cert = tls.getpeercert()
    except ssl.SSLCertVerificationError as exc:
        raise CertificateInvalidError(exc.verify_message or str(exc)) from exc
    seconds = ssl.cert_time_to_seconds(cert["notAfter"])
    return datetime.fromtimestamp(seconds, tz=UTC).date().isoformat()


def _band(table: dict[str, str], days_left: int) -> str:
    for limit in sorted(int(k) for k in table):
        if days_left <= limit:
            return table[str(limit)]
    return table[str(max(int(k) for k in table))]


def run(bot, register: Register, *, fetch: Callable[[str, int], str] = tls_expiry,
        dry_run: bool = False) -> list[Result]:
    snow = bot.snow
    table = snow["reminder_table"]
    today = datetime.fromtimestamp(bot.clock(), tz=UTC).date()
    window = register.thresholds[0]
    results: list[Result] = []
    known = {i.id for i in register.items}

    def close(row, note: str) -> None:
        if dry_run:
            return
        bot.ticket(row["ticket_sys_id"], table=table, note=note, fields=snow["reminder_close"])
        bot.store.update_renewal(row["id"], status="closed", closed_at=bot.clock())

    for row in bot.store.open_renewals():
        if row["item_id"] not in known:
            close(row, "This item was removed from the renewal register, so the reminder is closed.")
            results.append(Result(row["item_id"], row["due"], None, "removed", row["ticket"]))

    for item in register.items:
        due, detail = item.due, ""
        if item.tls:
            try:
                due = fetch(*item.tls)
            except CertificateInvalidError as exc:
                due, detail = today.isoformat(), f"certificate failed verification: {exc}"
            except (OSError, ValueError, KeyError) as exc:
                detail = f"could not read the certificate ({exc.__class__.__name__}); using the register date"
                if due is None:
                    results.append(Result(item.id, None, None, "check_failed", detail=detail))
                    bot.audit.append("renewal_check_failed", item=item.id, error=str(exc)[:200])
                    continue

        for old in bot.store.open_renewals(item.id):
            if old["due"] != due:
                close(old, f"The register now shows a due date of {due}. Closing this reminder as renewed.")
                bot.audit.append("renewal_closed", item=item.id, old_due=old["due"], new_due=due)
                results.append(Result(item.id, old["due"], None, "renewed", old["ticket"], f"new due date {due}"))

        days_left = (date.fromisoformat(due) - today).days
        if days_left > window:
            results.append(Result(item.id, due, days_left, "ok", detail=detail))
            continue
        threshold = 0 if days_left < 0 else min(t for t in register.thresholds if t >= days_left)
        urgency = _band(snow["reminder_urgency"], days_left)
        when = f"overdue by {-days_left} days" if days_left < 0 else f"due in {days_left} days"
        row = bot.store.renewal(item.id, due)

        if row is None:
            if dry_run:
                results.append(Result(item.id, due, days_left, "would_open", detail=detail))
                continue
            owner = bot.cfg.users[item.owner].name if item.owner in bot.cfg.users else item.owner
            fields = {
                "short_description": f"Renewal due {due}: {item.name}",
                "description": (f"{item.name} ({item.kind}) is {when}.\nRegister item: {item.id}\n"
                                f"Owner: {owner}\n{item.notes}\n{detail}").strip(),
                "due_date": f"{due} 00:00:00",
                "assignment_group": item.assignment_group,
                "urgency": urgency,
            }
            try:
                number, sys_id = bot.itsm.create(table, f"renew-{item.id}-{due}", fields)
            except Exception as exc:  # noqa: BLE001  retried on the next run
                bot.audit.append("renewal_ticket_failed", item=item.id, error=str(exc)[:200])
                results.append(Result(item.id, due, days_left, "ticket_failed", detail=str(exc)[:200]))
                continue
            bot.store.add_renewal(item_id=item.id, due=due, ticket=number, ticket_sys_id=sys_id,
                                  last_threshold=threshold, opened_at=bot.clock())
            bot.audit.append("renewal_opened", item=item.id, due=due, ticket=number, days_left=days_left)
            bot.post(item.owner, f"*Renewal reminder* ({number}): {item.name} is {when} ({due}).")
            results.append(Result(item.id, due, days_left, "opened", number, detail))
        elif threshold < (row["last_threshold"] if row["last_threshold"] is not None else window + 1):
            if not dry_run:
                label = "OVERDUE" if days_left < 0 else f"{days_left} days left"
                bot.ticket(row["ticket_sys_id"], table=table, note=f"Reminder: {label}. Due {due}.",
                           fields={"urgency": urgency})
                bot.store.update_renewal(row["id"], last_threshold=threshold)
                bot.audit.append("renewal_reminded", item=item.id, due=due, days_left=days_left)
                bot.post(item.owner, f"*Renewal reminder* ({row['ticket']}): {item.name} is {when} ({due}).")
            results.append(Result(item.id, due, days_left, "reminded", row["ticket"], detail))
        else:
            results.append(Result(item.id, due, days_left, "waiting", row["ticket"], detail))
    return results


def exit_code(results: list[Result]) -> int:
    return 1 if any(r.action not in ("ok", "renewed", "removed") for r in results) else 0


def fmt(results: list[Result]) -> str:
    lines = [f"{'item':28} {'due':10} {'days':>5}  {'action':13} ticket"]
    for r in sorted(results, key=lambda r: (r.days_left is None, r.days_left if r.days_left is not None else 0)):
        days = "" if r.days_left is None else str(r.days_left)
        lines.append(f"{r.item:28} {r.due or '':10} {days:>5}  {r.action:13} {r.ticket or ''} {r.detail}".rstrip())
    return "\n".join(lines)


def now_utc() -> float:
    return time.time()
