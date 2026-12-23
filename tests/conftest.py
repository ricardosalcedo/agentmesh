"""Shared fixtures."""

import pytest
from helpers import SLOW_PLUGIN, NodeProc, pair


@pytest.fixture
def nodes(tmp_path):
    started = []

    def make(name, **kw):
        n = NodeProc(tmp_path, name, **kw)
        started.append(n)
        return n

    yield make
    for n in started:
        n.stop()


@pytest.fixture
def slow_peer(nodes):
    """alice paired with bob; bob offers test.slow, which notes when it is cancelled."""
    a, b = nodes("alice"), nodes("bob", auto_accept=True)
    b.stop()
    (b.home / "skills" / "slow.py").write_text(SLOW_PLUGIN)
    b.start()
    pair(a, b)
    return a, b, b.home / "skills" / "cancelled.flag"
