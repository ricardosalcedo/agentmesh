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
| `input_schema` | the input fields, e.g. `{"text": "string", "style": "string (optional)"}`. The node checks input against it before the skill runs ([Input checks](#input-checks-and-error-codes)) |
| `public` | `False` keeps the skill off the network (local-only helper) |
| `available` | function returning `bool`, checked on every request. Use it to hide a skill whose requirements are missing (no API key, tool not installed) |
| `slow` | `True` for skills that take seconds or more (calling a model, running an agent or a long command). They run on a separate, smaller worker pool (2 threads), so quick skills never wait behind them. `agent.ask` and the `llm.*` skills are slow |

## How a skill runs

```mermaid
flowchart LR
    req["peer request"] --> auth{"authenticated<br/>and allowed?"}
    auth -- no --> deny["401 / 403 / 404"]
    auth -- yes --> check{"input fits the<br/>declared fields?"}
    check -- no --> bad["task: failed, error_code bad_input"]
    check -- yes --> pool["worker pool<br/>(4 fast · 2 slow)"] --> fn["your function(input)"]
    fn -- returns --> ok["task: completed + result"]
    fn -- raises --> err["task: failed + 'ErrorType: message' + error_code"]
```

- Raise an exception to report a failure; its message is sent to the caller.
  Never put secrets in error messages. Raise `SkillError(code, message)` to give the
  failure a code of your own (see below).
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

## Input checks and error codes

The node checks a task's input against the skill's `input_schema` before the skill runs. Input
that doesn't fit fails at once with `error_code` `bad_input`, and the error says what is wrong
and what the skill takes:

```text
bad input for text.stats: missing field `text`. It takes: text (string)
```

- Each declared field is required, unless its description contains `optional`.
- The first word of a description is its type when it is one of `string`, `number`,
  `integer`, `boolean`, `object` or `array`; then a value of another type is refused. An
  integer counts as a number, a boolean doesn't count as an integer. Other descriptions
  (`"a folder on this machine"`) only make the field required.
- A JSON Schema object (`{"type": "object", "properties": {...}, "required": [...]}`) works
  too: fields in `required` must be there, and each property's `type` is checked.
- Fields the skill doesn't declare are allowed, so a skill with no `input_schema` takes anything.
- The error names fields and types, never the values that were sent.

Every failed or cancelled task carries an `error_code`, so a calling agent can act on it
without reading the message:

| `error_code` | meaning |
|---|---|
| `bad_input` | the input didn't fit the declared fields; nothing ran. `ask` doesn't retry it on another peer |
| `skill_failed` | the skill raised an exception |
| `cancelled` | the caller cancelled the task |
| your own | the skill raised `SkillError(code, message)` |

```python
from agentmesh.skills import SkillError, skill


@skill("files.read", "Read a text file from the shared folder.", {"name": "string"})
def read(inp):
    path = SHARED / inp["name"]
    if not path.is_file():
        raise SkillError("not_found", f"no file named {inp['name']}")
    ...
```

A code is lower_snake_case, at most 40 characters.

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

They use `claude-opus-5-5` by default (override with `AGENTMESH_MODEL`) and need
`pip install "agentmesh-node[llm]"` plus credentials (`ant auth login` or `ANTHROPIC_API_KEY`)
on the serving node.
