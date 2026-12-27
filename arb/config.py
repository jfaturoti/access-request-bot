"""Load and validate the entitlement catalog and the user directory.

Both files are plain JSON. Every value that later reaches the provisioning feed is checked
here with the same rules db-jml-provisioning's run_feed.sh uses, so a bad catalog fails at
start-up instead of producing feed lines the runner would reject.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

HR_ID_RE = re.compile(r"^[0-9]{1,10}$")
USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{2,29}$")
JOB_CODE_RE = re.compile(r"^[A-Z0-9_]{1,30}$")
ENTITLEMENT_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
SLACK_ID_RE = re.compile(r"^[UW][A-Z0-9]{2,20}$")
RISKS = ("low", "medium", "high")


class ConfigError(ValueError):
    """The catalog or directory is unusable."""


@dataclass(frozen=True)
class Entitlement:
    id: str
    name: str
    description: str
    job_code: str
    max_days: int
    approver_group: str
    risk: str


@dataclass(frozen=True)
class User:
    slack_id: str
    name: str
    hr_id: str
    username: str
    base_job_code: str


@dataclass(frozen=True)
class Config:
    entitlements: dict[str, Entitlement]
    users: dict[str, User]
    approver_groups: dict[str, tuple[str, ...]]
    kb_reviewers: tuple[str, ...]
    security_team: tuple[str, ...] = ()

    def approvers_for(self, entitlement_id: str) -> tuple[str, ...]:
        return self.approver_groups[self.entitlements[entitlement_id].approver_group]


def _require(cond: bool, message: str) -> None:
    if not cond:
        raise ConfigError(message)


def load(config_dir: Path) -> Config:
    try:
        catalog = json.loads((config_dir / "catalog.json").read_text(encoding="utf-8"))
        directory = json.loads((config_dir / "directory.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read config: {exc}") from exc

    groups: dict[str, tuple[str, ...]] = {}
    for group, members in directory.get("approver_groups", {}).items():
        _require(isinstance(members, list) and members, f"approver group {group!r} has no members")
        for m in members:
            _require(bool(SLACK_ID_RE.match(m)), f"approver {m!r} in {group!r} is not a Slack user ID")
        groups[group] = tuple(members)

    users: dict[str, User] = {}
    for slack_id, u in directory.get("users", {}).items():
        _require(bool(SLACK_ID_RE.match(slack_id)), f"{slack_id!r} is not a Slack user ID")
        _require(bool(HR_ID_RE.match(str(u.get("hr_id", "")))), f"{slack_id}: hr_id must be 1 to 10 digits")
        _require(bool(USERNAME_RE.match(u.get("username", ""))), f"{slack_id}: bad username")
        _require(bool(JOB_CODE_RE.match(u.get("base_job_code", ""))), f"{slack_id}: bad base_job_code")
        users[slack_id] = User(slack_id, u.get("name", slack_id), str(u["hr_id"]), u["username"],
                               u["base_job_code"])

    ents: dict[str, Entitlement] = {}
    for e in catalog.get("entitlements", []):
        eid = e.get("id", "")
        _require(bool(ENTITLEMENT_ID_RE.match(eid)), f"bad entitlement id {eid!r}")
        _require(eid not in ents, f"duplicate entitlement {eid!r}")
        _require(bool(JOB_CODE_RE.match(e.get("job_code", ""))), f"{eid}: bad job_code")
        _require(isinstance(e.get("max_days"), int) and 1 <= e["max_days"] <= 365,
                 f"{eid}: max_days must be 1 to 365")
        _require(e.get("approver_group") in groups, f"{eid}: unknown approver group")
        _require(e.get("risk") in RISKS, f"{eid}: risk must be one of {RISKS}")
        ents[eid] = Entitlement(eid, e.get("name", eid), e.get("description", ""), e["job_code"],
                                e["max_days"], e["approver_group"], e["risk"])
    _require(bool(ents), "catalog has no entitlements")

    reviewers = tuple(directory.get("kb_reviewers", []))
    security = tuple(directory.get("security_team", []))
    for r in reviewers + security:
        _require(bool(SLACK_ID_RE.match(r)), f"{r!r} in kb_reviewers or security_team is not a Slack user ID")
    return Config(ents, users, groups, reviewers, security)
