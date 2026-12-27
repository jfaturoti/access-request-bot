"""Compare what the bot believes against what the database actually has.

Input is a CSV export of current accounts (hr_id,username,job_code), for example from
db-jml-provisioning's database. Findings:

  missing_grant    approved request, but the account is not on the entitlement's job code
  not_removed      request ended, but the account is still on the entitlement's job code
  untracked        the account is on a temporary entitlement's job code with no active request
                   and that job code is not its normal one

Exit codes: 0 no drift, 1 drift found, 2 the input could not be read.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .store import Store


@dataclass(frozen=True)
class Finding:
    kind: str
    hr_id: str
    username: str
    detail: str


class ReconcileError(ValueError):
    pass


def read_accounts(path: Path) -> dict[str, tuple[str, str]]:
    try:
        with path.open(encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames is None or not {"hr_id", "username", "job_code"} <= set(reader.fieldnames):
                raise ReconcileError("export needs columns hr_id, username, job_code")
            return {r["hr_id"].strip(): (r["username"].strip(), r["job_code"].strip()) for r in reader}
    except OSError as exc:
        raise ReconcileError(str(exc)) from exc


def reconcile(cfg: Config, store: Store, accounts: dict[str, tuple[str, str]]) -> list[Finding]:
    findings: list[Finding] = []
    active: dict[str, str] = {}
    temp_codes = {e.job_code for e in cfg.entitlements.values()}
    base_codes = {u.hr_id: u.base_job_code for u in cfg.users.values()}

    latest: dict[tuple[str, str], object] = {}
    for row in store.all_requests():
        latest[(row["hr_id"], row["job_code"])] = row

    for (hr_id, job_code), row in latest.items():
        username, actual = accounts.get(hr_id, (row["username"], None))
        if row["status"] == "approved":
            active[hr_id] = job_code
            if actual != job_code:
                findings.append(Finding("missing_grant", hr_id, username,
                                        f"request #{row['id']} expects {job_code}, database has {actual}"))
        elif row["status"] in ("expired", "revoked") and actual == job_code and base_codes.get(hr_id) != job_code:
            findings.append(Finding("not_removed", hr_id, username,
                                    f"request #{row['id']} ended, database still has {job_code}"))

    for hr_id, (username, actual) in accounts.items():
        if (actual in temp_codes and active.get(hr_id) != actual and base_codes.get(hr_id) != actual
                and not any(f.hr_id == hr_id for f in findings)):
            findings.append(Finding("untracked", hr_id, username, f"{actual} with no active request"))
    return findings
