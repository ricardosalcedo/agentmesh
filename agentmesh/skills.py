"""Skills: the common tasks a node offers to its peers.

A skill is a plain Python function that takes a JSON-able dict and returns a
JSON-able value. Register one with the @skill decorator. Drop extra skill files
into ~/.agentmesh/skills/*.py and they are loaded when the node starts.

    from agentmesh.skills import skill

    @skill("text.upper", "Upper-case a string", {"text": "string"})
    def upper(inp):
        return {"text": inp["text"].upper()}
"""

from __future__ import annotations

import collections
import datetime as _dt
import importlib.util
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

Handler = Callable[[dict], Any]


@dataclass
class Skill:
    id: str
    description: str
    input_schema: dict
    handler: Handler
    public: bool = True                 # advertised in the agent card and callable by peers
    available: Callable[[], bool] = lambda: True

    def card(self) -> dict:
        return {"id": self.id, "description": self.description, "input": self.input_schema}


REGISTRY: dict[str, Skill] = {}


def skill(skill_id: str, description: str, input_schema: dict | None = None, *,
          public: bool = True, available: Callable[[], bool] | None = None):
    def wrap(fn: Handler) -> Handler:
        REGISTRY[skill_id] = Skill(skill_id, description, input_schema or {}, fn, public,
                                   available or (lambda: True))
        return fn
    return wrap


def public_skills() -> list[Skill]:
    return [s for s in REGISTRY.values() if s.public and s.available()]


def load_plugins(directory: Path) -> list[str]:
    """Import every *.py in `directory`. Returns the names that loaded."""
    loaded = []
    for path in sorted(directory.glob("*.py")):
        spec = importlib.util.spec_from_file_location(f"agentmesh_plugin_{path.stem}", path)
        if spec and spec.loader:
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            loaded.append(path.stem)
    return loaded


# --------------------------------------------------------------------------
# Built-in skills
# --------------------------------------------------------------------------

@skill("echo", "Return the input unchanged. Useful to test a connection.", {"any": "object"})
def _echo(inp: dict) -> dict:
    return inp


@skill("time.now", "Current time on this node (ISO-8601, UTC and local).")
def _now(_: dict) -> dict:
    now = _dt.datetime.now().astimezone()
    return {"local": now.isoformat(), "utc": now.astimezone(_dt.timezone.utc).isoformat()}


@skill("text.stats", "Word, sentence and character counts plus top keywords.", {"text": "string"})
def _text_stats(inp: dict) -> dict:
    text = str(inp.get("text", ""))
    words = re.findall(r"[A-Za-z0-9']+", text.lower())
    stop = {"the", "a", "an", "and", "or", "of", "to", "in", "is", "it", "for", "on", "that", "with", "as", "be"}
    top = collections.Counter(w for w in words if w not in stop and len(w) > 2).most_common(10)
    return {
        "characters": len(text),
        "words": len(words),
        "sentences": len([s for s in re.split(r"[.!?]+", text) if s.strip()]),
        "keywords": [w for w, _ in top],
    }


# --- LLM-backed skills (optional: pip install "agentmesh[llm]") -------------

MODEL = os.environ.get("AGENTMESH_MODEL", "claude-opus-5-5")


def _llm_available() -> bool:
    return importlib.util.find_spec("anthropic") is not None and os.environ.get("AGENTMESH_DISABLE_LLM") != "1"


def _claude(prompt: str, system: str, max_tokens: int = 16000) -> str:
    import anthropic  # optional dependency

    client = anthropic.Anthropic()  # uses ANTHROPIC_API_KEY or an `ant auth login` profile
    response = client.beta.messages.create(
        model=MODEL,
        max_tokens=max_tokens,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": "medium"},
        system=system,
        messages=[{"role": "user", "content": prompt}],
    )
    if response.stop_reason == "refusal":
        raise RuntimeError("the model declined this request")
    return "".join(block.text for block in response.content if block.type == "text")


@skill("llm.summarize", "Summarize text with Claude.", {"text": "string", "style": "string (optional)"},
       available=_llm_available)
def _summarize(inp: dict) -> dict:
    style = inp.get("style", "a short paragraph followed by 3-5 bullet points")
    return {"summary": _claude(str(inp["text"]), f"Summarize the user's text as {style}. Output only the summary.")}


@skill("llm.translate", "Translate text with Claude.", {"text": "string", "to": "string"},
       available=_llm_available)
def _translate(inp: dict) -> dict:
    return {"text": _claude(str(inp["text"]), f"Translate the user's text into {inp['to']}. Output only the translation.")}


@skill("llm.ask", "Answer a question or do a short writing task with Claude.", {"prompt": "string"},
       available=_llm_available)
def _ask(inp: dict) -> dict:
    return {"answer": _claude(str(inp["prompt"]), "You are a helpful agent answering a request from another agent. Be concise.")}


# --- The local agent itself (off unless agent_command is configured) ---------

AGENT_COMMAND: list[str] = []


def _agent_available() -> bool:
    return bool(AGENT_COMMAND) and shutil.which(AGENT_COMMAND[0]) is not None


@skill("agent.ask", "Hand a task to this node's own local agent (e.g. a CLI coding agent).",
       {"prompt": "string"}, available=_agent_available)
def _agent_ask(inp: dict) -> dict:
    proc = subprocess.run(AGENT_COMMAND, input=str(inp["prompt"]), capture_output=True,
                          text=True, timeout=int(os.environ.get("AGENTMESH_AGENT_TIMEOUT", "600")))
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[-2000:] or f"agent exited with {proc.returncode}")
    return {"answer": proc.stdout.strip()}
