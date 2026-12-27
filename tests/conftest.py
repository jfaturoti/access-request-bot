import shutil
from pathlib import Path

import pytest

from arb import config, kb
from arb.audit import AuditLog
from arb.itsm import FakeItsm
from arb.slack_api import RecordingSlack
from arb.store import Store
from arb.workflow import Bot

ROOT = Path(__file__).resolve().parent.parent
DAY = 86400


class Clock:
    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def cfg_dir(tmp_path):
    d = tmp_path / "config"
    shutil.copytree(ROOT / "config", d)
    return d


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def bot(tmp_path, clock):
    cfg = config.load(ROOT / "config")
    index = kb.Index(kb.load(ROOT / "kb"))
    b = Bot(cfg, Store(tmp_path / "state.db"), AuditLog(tmp_path / "audit.jsonl"), FakeItsm(),
            RecordingSlack(), tmp_path / "inbox", index, clock=clock)
    yield b
    b.store.close()


REASON = "Covering month-end billing reconciliation"


def sent(bot, channel):
    """Deliver the outbox, then return what Slack received on a channel."""
    bot.deliver()
    return bot.slack.to(channel)


def ticket(bot):
    bot.deliver()
    return next(t for t in bot.itsm.tickets.values() if t["table"] == "sc_request")
