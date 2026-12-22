"""Shared fixtures."""

import pytest
from helpers import NodeProc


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
