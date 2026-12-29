"""deploy/mac-mini stays in step with the CLI, and keeps its safe defaults."""

import re
import shlex
from pathlib import Path

from agentmesh import cli

SCRIPT = (Path(__file__).resolve().parent.parent / "deploy" / "mac-mini" / "setup.sh").read_text()


def _agentmesh_commands() -> list[list[str]]:
    joined = SCRIPT.replace("\\\n", " ")  # line continuations
    found = []
    for line in joined.splitlines():
        for match in re.finditer(r'"?\$AGENTMESH"? ([a-z][^>|&;]*?)\s*(?:\d?>|\||&|;|$)', line):
            command = match.group(1).replace('"$PORT"', "7780")
            command = re.sub(r'"[^"]*\$[A-Z_]+[^"]*"', "value", command)  # variables stand in as words
            found.append(shlex.split(command))
    return found


def test_every_agentmesh_command_parses():
    commands = _agentmesh_commands()
    assert {c[0] for c in commands} == {"service", "mcp"}
    for argv in commands:
        if "--help" not in argv:  # --help exits by design
            cli._parser().parse_args(argv)  # exits on an unknown command or flag


def test_the_endpoint_has_oauth_on_and_stays_on_loopback():
    [endpoint] = [c for c in _agentmesh_commands() if c[:2] == ["mcp", "--http"]]
    assert "--oauth" in endpoint and "--public-url" in endpoint
    assert "--host" not in endpoint and "--tls" not in endpoint  # 127.0.0.1, plain HTTP behind the tunnel
    assert "service: http://127.0.0.1:$PORT" in SCRIPT


def test_safe_defaults():
    assert 'ALLOW_SKILLS="echo,text.stats"' in SCRIPT
    assert "--overwrite-dns" not in SCRIPT.replace("# No --overwrite-dns", "")
    assert "sudo " not in SCRIPT
    assert "show-token" not in SCRIPT.split("cat <<DONE")[0]  # the token is never printed before the end
