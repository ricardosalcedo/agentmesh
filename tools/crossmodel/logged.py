"""Run an agent CLI for AgentMesh and log its answer.

    python3 logged.py claude -- claude -p --tools '' ...
    python3 logged.py stub              # no model: answers with the prompt (free dry run)

The prompt arrives on stdin and goes to the command on stdin; the command's answer is
printed and appended to $AGENTMESH_HOME/agent-answers.jsonl, so a test can show which
agent answered each task.
"""

from __future__ import annotations

import subprocess
import sys

from grok_agent import log_answer


def main(argv: list[str]) -> int:
    if not argv:
        print("usage: logged.py NAME [-- COMMAND ...]", file=sys.stderr)
        return 2
    name, command = argv[0], argv[2:] if argv[1:2] == ["--"] else []
    prompt = sys.stdin.read()
    if not command:  # stub: echo the prompt, so the code in it comes back
        answer = f"[{name} stub] {prompt.strip()}"
    else:
        try:
            proc = subprocess.run(command, input=prompt, capture_output=True, text=True, check=False)  # noqa: S603
        except FileNotFoundError:
            print(f"`{command[0]}` is not installed or not on PATH where `agentmesh serve` runs", file=sys.stderr)
            return 127
        if proc.returncode:
            sys.stderr.write(proc.stderr)
            return proc.returncode
        answer = proc.stdout.strip()
    log_answer(name, answer, command=command[0] if command else "stub")
    print(answer)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
