"""Write provisioning changes as db-jml-provisioning feed files.

db-jml-provisioning grants database access by job code. An approved request becomes a
`change` line that moves the account to the entitlement's job code, and expiry or
revocation becomes a `change` line back to the person's normal job code.

Files are written to a temporary name and renamed into the inbox, so the scheduled
runner (bin/scheduled_feed.sh, which also waits for files to settle) never sees half a
file.
"""

from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path

from .config import HR_ID_RE, JOB_CODE_RE, USERNAME_RE

HEADER = "action,hr_id,username,job_code"


class FeedError(ValueError):
    pass


def line(hr_id: str, username: str, job_code: str) -> str:
    if not HR_ID_RE.match(hr_id):
        raise FeedError("hr_id must be 1 to 10 digits")
    if not USERNAME_RE.match(username):
        raise FeedError("bad username")
    if not JOB_CODE_RE.match(job_code):
        raise FeedError("bad job_code")
    return f"change,{hr_id},{username},{job_code}"


def write(inbox: Path, request_id: int, action: str, lines: list[str]) -> Path:
    inbox.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    final = inbox / f"arb-{stamp}-req{request_id}-{action}.csv"
    fd, tmp = tempfile.mkstemp(prefix=".arb-", suffix=".tmp", dir=inbox)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(HEADER + "\n")
            for ln in lines:
                f.write(ln + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, final)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    return final
