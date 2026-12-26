"""Offer Grok as an AgentMesh agent: read a prompt on stdin, print Grok's answer.

    agentmesh init --agent-command "python3 /path/to/grok_agent.py"

Needs XAI_API_KEY and XAI_MODEL in the environment of `agentmesh serve` (pick a model
name from your xAI console). No tools, no files: it only sends the prompt to xAI's chat
completions API and prints the reply. Each answer is also logged, with the model name and
response id that xAI returned, to $AGENTMESH_HOME/agent-answers.jsonl, so a test can show
which provider really answered.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

API = "https://api.x.ai/v1/chat/completions"
TIMEOUT = 300


def ask(prompt: str, key: str, model: str) -> dict[str, object]:
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request(
        API,
        data=body,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:  # noqa: S310  # nosec B310
        data: dict[str, object] = json.load(resp)
    return data


def main() -> int:
    key, model = os.environ.get("XAI_API_KEY"), os.environ.get("XAI_MODEL")
    if not key or not model:
        print("set XAI_API_KEY and XAI_MODEL where `agentmesh serve` runs", file=sys.stderr)
        return 2
    prompt = sys.stdin.read()
    try:
        data = ask(prompt, key, model)
    except urllib.error.HTTPError as e:
        print(f"xAI API error {e.code}: {e.read().decode(errors='replace')[:500]}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError) as e:
        print(f"xAI API unreachable: {e}", file=sys.stderr)
        return 1
    choices = data.get("choices")
    answer = choices[0]["message"]["content"] if isinstance(choices, list) and choices else ""
    log_answer("grok", answer, model=data.get("model"), response_id=data.get("id"))
    print(answer)
    return 0


def log_answer(agent: str, answer: str, **meta: object) -> None:
    home = os.environ.get("AGENTMESH_HOME")
    if not home:
        return
    entry = {"ts": time.time(), "agent": agent, "answer": answer[:500], **meta}
    with open(Path(home) / "agent-answers.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


if __name__ == "__main__":
    sys.exit(main())
