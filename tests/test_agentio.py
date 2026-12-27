"""The agent-friendly CLI: --json output, structured errors, exit codes and `schema`."""

import json

import pytest

from agentmesh import agentio, cli, client, daemon, harnesses
from agentmesh.config import PeerStore


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTMESH_HOME", str(tmp_path))
    monkeypatch.setattr(client, "node_running", lambda settings: False)
    monkeypatch.setattr(daemon, "is_running", lambda settings: False)
    return tmp_path


def run(capsys, *argv):
    """Run the CLI in-process; return (exit code, parsed stdout, stderr)."""
    code = 0
    try:
        cli.main(list(argv))
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
    out = capsys.readouterr()
    return code, (json.loads(out.out) if out.out.strip() else None), out.err


@pytest.mark.parametrize(
    "argv",
    [["status"], ["peers"], ["requests"], ["invites"], ["skills"], ["fingerprint"], ["card"], ["init"], ["schema"]],
)
def test_read_commands_print_one_json_object(home, capsys, argv):
    code, data, err = run(capsys, *argv, *([] if argv == ["schema"] else ["--json"]))
    assert code == 0 and isinstance(data, dict) and err == ""


def test_invites_round_trip(home, capsys):
    _, made, _ = run(capsys, "invite", "--allow", "echo", "--expires", "30m", "--json")
    assert made["link"].startswith("agentmesh://invite?") and made["allowed"] == ["echo"]
    assert made["expires_in_seconds"] == 1800 and "warning" in made
    _, listed, _ = run(capsys, "invites", "--json")
    assert [i["id"] for i in listed["invites"]] == [made["id"]]
    assert "hash" not in listed["invites"][0]  # never the code's hash
    _, revoked, _ = run(capsys, "invites", "--revoke", made["id"], "--json")
    assert revoked == {"id": made["id"], "revoked": True}


def test_peer_output_never_contains_tokens(home, capsys):
    PeerStore().put(
        "agent-bob",
        {
            "name": "bob",
            "status": "connected",
            "token_in": "s1",
            "token_out": "s2",
            "card": {"skills": [{"id": "echo"}]},
        },
    )
    _, data, _ = run(capsys, "peers", "--json")
    (peer,) = data["peers"]
    assert peer["skills"] == ["echo"]
    assert "s1" not in json.dumps(data) and "s2" not in json.dumps(data)


def test_allow_and_remove(home, capsys):
    PeerStore().put("agent-bob", {"name": "bob", "status": "connected"})
    assert run(capsys, "allow", "agent-bob", "echo,text.stats", "--json")[1] == {
        "id": "agent-bob",
        "allowed": ["echo", "text.stats"],
    }
    assert run(capsys, "remove", "agent-bob", "--json")[1] == {"id": "agent-bob", "removed": True}


@pytest.mark.parametrize(
    ("argv", "code"),
    [
        (["approve", "agent-nope"], "not_found"),
        (["allow", "agent-nope", "echo"], "not_found"),
        (["ask", "echo", "--input", "{bad"], "usage"),
        (["peers", "--bogus"], "usage"),
        (["connect", "agentmesh://invite?url=https://x:1"], "usage"),
        (["connect", "https://x:1", "--fingerprint", "abc"], "usage"),
    ],
)
def test_errors_are_json_with_a_code_and_matching_exit(home, capsys, argv, code):
    exit_code, data, _ = run(capsys, *argv, "--json")
    assert data["error"]["code"] == code and data["error"]["message"]
    assert exit_code == agentio.EXIT_CODES[code]


def test_without_json_errors_go_to_stderr(home, capsys):
    exit_code, data, err = run(capsys, "approve", "agent-nope")
    assert data is None and err.startswith("error: ") and exit_code == agentio.EXIT_CODES["not_found"]


def test_key_mismatch_has_its_own_code():
    assert agentio.classify(client.KeyMismatchError("x")) == "key_mismatch"
    assert agentio.classify(client.MeshError("https://x: 403 peer not allowed to use echo")) == "refused"


@pytest.mark.parametrize(("status", "code"), [("running", "task_running"), ("failed", "task_failed")])
def test_task_outcomes_have_exit_codes(home, capsys, monkeypatch, status, code):
    monkeypatch.setattr(client, "ask", lambda *a, **k: {"id": "t1", "peer": "agent-bob", "status": status})
    exit_code, data, _ = run(capsys, "ask", "echo", "hi", "--json")
    assert data["status"] == status and exit_code == agentio.EXIT_CODES[code]


class FakeHarness:
    key, name, note = "fake", "Fake Harness", ""

    def __init__(self):
        self.added = False

    def installed(self):
        return True

    def configured(self):
        return False

    def plan(self, server):
        return "adds an agentmesh entry to fake.json"

    def add(self, server):
        self.added = True


@pytest.mark.parametrize("yes", [False, True])
def test_up_with_json_never_asks_and_only_adds_with_yes(home, capsys, monkeypatch, yes):
    fake = FakeHarness()
    monkeypatch.setattr(daemon, "start", lambda settings: 4242)
    monkeypatch.setattr(harnesses, "all_harnesses", lambda: [fake])
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("asked a question in --json mode"))
    _, data, _ = run(capsys, "up", "--json", *(["--yes"] if yes else []))
    assert data["pid"] == 4242 and data["created"] is True
    (h,) = data["harnesses"]
    assert h["result"] == ("added" if yes else "skipped") and fake.added is yes


def test_schema_describes_every_command(home, capsys):
    _, data, _ = run(capsys, "schema")
    names = {c["name"] for c in data["commands"]}
    assert {"status", "peers", "invite", "connect", "ask", "schema"} <= names
    assert {c["name"] for c in data["commands"] if not c["json"]} == {"serve", "tui", "mcp"}
    ask = next(c for c in data["commands"] if c["name"] == "ask")
    skill_arg = next(x for x in ask["arguments"] if x["name"] == "skill")
    assert skill_arg["positional"] and skill_arg["required"]
    assert {t["name"] for t in data["mcp_tools"]} >= {"mesh_ask", "mesh_peers"}
    assert data["exit_codes"]["key_mismatch"] == 5 and data["human_only"]
