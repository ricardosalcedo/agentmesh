"""deploy/aws stays in step with the CLI: its entrypoint only uses commands and flags that exist."""

import re
import shlex
from pathlib import Path

from agentmesh import cli

DEPLOY = Path(__file__).resolve().parent.parent / "deploy" / "aws"


def _commands() -> list[list[str]]:
    lines = (DEPLOY / "entrypoint.sh").read_text().splitlines()
    found = []
    for raw in lines:
        command = raw.strip().removesuffix("&").strip()
        if command.startswith("agentmesh "):
            command = re.sub(r'"\$[A-Z_]+"', "value", command)  # environment values stand in as plain words
            command = re.sub(r"\$\{[A-Z_]+:\+(--[a-z-]+)\}", r"\1", command)  # flags set by the environment
            found.append(shlex.split(command)[1:])
    return found


def test_entrypoint_commands_parse():
    commands = _commands()
    assert {c[0] for c in commands} == {"init", "serve", "mcp"}
    for argv in commands:
        cli._parser().parse_args(argv)  # exits on an unknown command or flag


def test_entrypoint_serves_tls_off_loopback():
    [mcp] = [c for c in _commands() if c[0] == "mcp"]
    assert "--tls" in mcp and mcp[mcp.index("--host") + 1] == "0.0.0.0"  # noqa: S104 - in a container, behind the ALB


def test_dockerfile_copies_files_that_exist():
    root = DEPLOY.parent.parent
    for line in (DEPLOY / "Dockerfile").read_text().splitlines():
        if line.startswith("COPY "):
            for src in line.split()[1:-1]:
                assert (root / src).exists(), src


def test_terraform_defaults_to_the_safe_skills():
    variables = (DEPLOY / "variables.tf").read_text()
    assert 'default     = ["echo", "text.stats"]' in variables


def test_oauth_is_off_by_default_and_needs_a_domain():
    variables = (DEPLOY / "variables.tf").read_text()
    assert 'variable "enable_oauth"' in variables
    block = variables.split('variable "enable_oauth"')[1].split("}")[0]
    assert "default     = false" in block
    main = (DEPLOY / "main.tf").read_text()
    assert 'var.enable_oauth ? "https://${var.domain_name}" : ""' in main
