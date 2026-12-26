# Proving Claude, ChatGPT (Codex) and Grok talk over AgentMesh

AgentMesh doesn't care which model is behind a node: each node offers its owner's agent as
the `agent.ask` skill, and any paired peer can send it a task. This guide runs three nodes
on one machine, one per model, and proves that each can send a task to each of the others
and get an answer back.

| Node | Model | What answers a task |
|---|---|---|
| `claude` | Claude | `claude -p` with no tools |
| `codex` | OpenAI (the ChatGPT models) | `codex exec` in its read-only sandbox |
| `grok` | Grok | [`tools/crossmodel/grok_agent.py`](../tools/crossmodel/grok_agent.py), which sends the prompt to xAI's API |

The ChatGPT app itself can't join: it only connects to remote servers over the internet, not
to a node on your machine. OpenAI's Codex CLI is how an OpenAI model joins the mesh.

## What you need

- **Claude:** the `claude` CLI, signed in.
- **Codex:** the `codex` CLI ([install guide](https://developers.openai.com/codex/cli)), signed
  in with `codex login`. Check that `codex exec --help` lists `--sandbox` and
  `--skip-git-repo-check`, and that `-` reads the prompt from stdin.
- **Grok:** an API key from the xAI console, and a model name your key can use:

  ```bash
  export XAI_API_KEY=...        # type it yourself; never paste it into a chat
  export XAI_MODEL=...          # a model name listed in your xAI console
  ```

Set these in the terminal you run `up` from: the nodes inherit that environment.

A full run sends six short prompts (two per model). It costs a few cents of API usage at
most, on your own accounts.

## Run it

```bash
python3 tools/crossmodel/crossmodel.py up        # create, start and pair the three nodes
python3 tools/crossmodel/crossmodel.py prove     # six directions, each with a random code
python3 tools/crossmodel/crossmodel.py down      # stop the nodes
```

`up` prints each node's id and warns about anything missing. The nodes live in
`~/.agentmesh-crossmodel` (change it with `--dir`), bind 127.0.0.1 with discovery off, and
accept pairing from each other automatically after `up` checks every fingerprint. Your own
`~/.agentmesh` isn't touched.

To check the plumbing first without any model or cost, start the nodes with
`up --stub`: each node then answers by echoing the prompt.

Output from a run with Claude only (Codex not installed, no xAI key):

```text
FAIL  claude -> codex   failed     0.06s  'RuntimeError: `codex` is not installed or not on PATH where `agentmesh serve` runs'
FAIL  claude -> grok    failed     0.05s  'RuntimeError: set XAI_API_KEY and XAI_MODEL where `agentmesh serve` runs'
PASS  codex  -> claude  completed  7.02s  'am-d9f6454e'
...
```

## What a pass proves

`prove` sends, from every node to every other node, a task asking that node's model to
repeat a random code such as `am-3f9a1c2e`. A direction passes only if both hold:

1. **The code came back** in the answer, so the receiving model really got this task.
2. **The receiving node's `audit.log` recorded the task** from the sender's pinned key, so
   it travelled over the paired, encrypted link and not some other way.

Each receiving node also writes `agent-answers.jsonl`, with each answer. For Grok, that line
includes the model name and response id that xAI's API returned: evidence from the provider
itself, not the model's description of itself. Everything lands in `report.json` in the
nodes' folder.

A pass shows the network carries tasks between the three models. It doesn't measure answer
quality, and it runs on one machine: across machines, see [REMOTE.md](REMOTE.md).

## Let a model start the conversation

`prove` sends tasks from each node's command line. To see a model decide on its own to ask
another one, start Claude Code with its AgentMesh plugin pointed at the `claude` node:

```bash
AGENTMESH_HOME=~/.agentmesh-crossmodel/claude claude
```

Then ask it, for example: "Use mesh_peers, then ask the grok peer's agent.ask what 17 × 23
is, and the codex peer the same; compare their answers." Claude calls `mesh_ask` itself;
each receiving node's `audit.log` and `agent-answers.jsonl` show the tasks arriving.

## Safety

Each model runs with the least access its CLI allows: Claude with no tools, Codex in its
read-only sandbox, Grok with no tools at all. They run in the node's own folder, not your
project. Even so, a peer's prompt reaches a real model on your account, so pair only nodes
you control, as these are. See [INTEGRATIONS.md](INTEGRATIONS.md#the-other-direction-your-agent-as-a-mesh-skill)
for the general warning about `--agent-command`.
