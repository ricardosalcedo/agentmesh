"""A small swarm on every test run: real nodes, simulated agents over MCP, checked invariants.

The full-size run is the `swarm` job in ci.yml (python tools/swarm.py).
"""

import sys

from helpers import ROOT

sys.path.insert(0, str(ROOT / "tools"))
import swarm


def test_small_swarm_keeps_every_invariant():
    report = swarm.Swarm(swarm.Config(nodes=6, tasks=6, degree=3, seed=3, max_seconds=240)).run()
    assert not report["hit_time_cap"], report["events"]
    assert report["bugs"] == [], report["bugs"]
    phases = report["phases"]
    assert set(phases) == {"steady", "churn", "permissions", "interception", "flood", "cancel", "rotation"}
    assert phases["steady"]["outcomes"].get("ok", 0) >= 0.8 * phases["steady"]["tasks"]
    assert phases["interception"]["outcomes"] == {"ok": phases["interception"]["tasks"]}
    assert phases["flood"]["outcomes"] == {"ok": 2}  # rate-limited, and the polite neighbour got through
    assert phases["cancel"]["outcomes"] == {"ok": 4}  # cancelled, agents stopped, slots free again
    assert phases["rotation"]["outcomes"] == {"ok": phases["rotation"]["tasks"]}  # every peer followed the new key


def test_every_bug_outcome_fails_the_run():
    assert all(swarm.is_bug(o) for o in swarm.BUG_OUTCOMES)
    assert swarm.is_bug("SOME_NEW_BUG")
    assert not swarm.is_bug("ok") and not swarm.is_bug("no_provider")
