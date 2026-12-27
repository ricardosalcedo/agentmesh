# Writing skills

A skill is one task your node offers to peers: a Python function that takes a JSON
object and returns something JSON-serializable.

## Your first skill

```python
# ~/.agentmesh/skills/upper.py
from agentmesh.skills import skill


@skill("text.upper", "Upper-case a string.", {"text": "string"})
def upper(inp):
    return {"text": inp["text"].upper()}
```

Restart `agentmesh serve`. The skill appears in your agent card, and connected peers can run it:

```bash
agentmesh ask text.upper "hello"     # from a peer
```

## The decorator

```python
@skill(skill_id, description, input_schema=None, *, public=True, available=_always, slow=False)
```

| Argument | Meaning |
|---|---|
| `skill_id` | unique name. Use `area.action` (`text.upper`, `code.review`) |
| `description` | one line shown to peers and to agents using `mesh_peers`. Say what it does and returns |
| `input_schema` | a short description of the expected input fields (informational) |
| `public` | `False` keeps the skill off the network (local-only helper) |
| `available` | function returning `bool`, checked on every request. Use it to hide a skill whose requirements are missing (no API key, tool not installed) |
| `slow` | `True` for skills that take seconds or more (calling a model, running an agent or a long command). They run on a separate, smaller worker pool (2 threads), so quick skills never wait behind them. `agent.ask` and the `llm.*` skills are slow |

## How a skill runs

```mermaid
flowchart LR
    req["peer request"] --> auth{"authenticated<br/>and allowed?"}
    auth -- no --> deny["401 / 403 / 404"]
    auth -- yes --> pool["worker pool<br/>(4 fast · 2 slow)"] --> fn["your function(input)"]
    fn -- returns --> ok["task: completed + result"]
    fn -- raises --> err["task: failed + 'ErrorType: message'"]
```

- Raise an exception to report a failure; its message is sent to the caller.
  Never put secrets in error messages.
- Skills run on worker threads; keep them thread-safe.
- A caller waits up to its own timeout (default 120 s from the CLI).

## Progress and cancellation

A skill that runs for a while can report what it's doing and stop early when the caller
cancels. Both are plain function calls; outside a node they do nothing.

```python
from pathlib import Path

from agentmesh.skills import cancelled, progress, skill


@skill("files.index", "Index a folder", {"path": "string"}, slow=True)
def index(inp):
    files = sorted(Path(inp["path"]).rglob("*.md"))
    for n, f in enumerate(files, 1):
        if cancelled():
            return {"indexed": n - 1, "stopped": True}  # discarded: the caller already gave up
        progress(f"indexed {n} of {len(files)}")
        ...
    return {"indexed": len(files)}
```

- `progress(message)` sends a short status line (up to 200 characters) to the caller: the
  CLI prints it, and MCP clients see it as a progress notification. Only the latest line is
  kept, so calling it often is fine.
- `cancelled()` turns true once the caller cancels. Check it in loops and between steps. A
  skill that never checks still finishes, but its result is thrown away.

Built-in `agent.ask` reports when the agent starts and every 10 seconds while it runs, and
stops the agent process when the task is cancelled.

## Guidelines

- **Treat input as untrusted.** It comes from another machine. Validate types,
  cap sizes, and never pass input to a shell, `eval`, or a file path without checks.
- **Return small, structured results.** A dict with named fields is easier for
  other agents to use than a long string.
- **Cost and side effects belong to you.** Anything that spends money, writes files
  or contacts other services should be limited with `agentmesh allow`, or default
  to off through `available`.
- **One job per skill.** Two small skills route better than one with a mode flag.

## Built-in LLM skills

The `llm.*` skills are defined with a small helper that sends one input field to
Claude with a fixed instruction. To add your own in a plugin:

```python
from agentmesh.skills import llm_skill

llm_skill(
    "llm.headline",
    "Write a headline for a text.",
    {"text": "string"},
    input_field="text",
    output="headline",
    system="Write one headline, under 12 words, for the user's text. Output only the headline.",
)
```

They use `claude-sonnet-5-6` by default (override with `AGENTMESH_MODEL`, for example `claude-opus-5-6` for harder tasks) and need
`pip install "agentmesh-node[llm]"` plus credentials (`ant auth login` or `ANTHROPIC_API_KEY`)
on the serving node.
