# Proving Claude, ChatGPT (Codex) and Grok talk over AgentMesh

AgentMesh doesn't care which model is behind a node: each node offers its owner's agent as
the `agent.ask` skill, and any paired peer can send it a task. This guide runs three nodes
on one machine, one per model, and proves that each can send a task to each of the others
and get an answer back.

| Node | Model | What answers a task |
|---|---|---|
| `claude` | Claude | `claude -p` with no tools |
| `codex` | OpenAI (the ChatGPT models) | `codex exec` in its read-only sandbox |
| `grok` | Grok | the `grok` CLI, single prompt, no memory, web search or subagents, sandboxed |

This test uses OpenAI's Codex CLI for the OpenAI side. The ChatGPT desktop app for Mac can
also use the mesh: it includes Codex and reads the same `~/.codex/config.toml`, so the
AgentMesh server set up there works in its chats too (see
[INTEGRATIONS.md](INTEGRATIONS.md#chatgpt-desktop-app)). The ChatGPT website and mobile apps
can't reach a node on your machine.

## What you need

- **Claude:** the `claude` CLI, signed in.
- **Codex:** the `codex` CLI ([install guide](https://developers.openai.com/codex/cli)), signed
  in with `codex login`. Check that `codex exec --help` lists `--sandbox` and
  `--skip-git-repo-check`, and that `-` reads the prompt from stdin.
- **Grok:** the `grok` CLI, signed in. Without it, run `up --grok-api` to have
  [`grok_agent.py`](../tools/crossmodel/grok_agent.py) call xAI's API instead, with your key
  and a model name from your xAI console:

  ```bash
  export XAI_API_KEY=...        # type it yourself; never paste it into a chat
  export XAI_MODEL=...          # a model name listed in your xAI console
  ```

Run `up` from a terminal where these work: the nodes inherit its environment.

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

Output from a real run on a Mac (Claude Code, codex-cli 0.180.0, grok 2.0.25):

```text
PASS  claude -> codex   completed  5.89s  'am-e99f6040'
PASS  claude -> grok    completed  6.06s  'am-17350ff2'
PASS  codex  -> claude  completed  4.15s  'am-6b161f51'
PASS  codex  -> grok    completed  5.97s  'am-4e9221e9'
PASS  grok   -> claude  completed  3.55s  'am-4ff36674'
PASS  grok   -> codex   completed  4.35s  'am-5d85be9d'
6/6 directions passed
```

A node whose CLI is missing fails with a clear message, for example
``RuntimeError: `codex` is not installed or not on PATH where `agentmesh serve` runs``.

## What a pass proves

`prove` sends, from every node to every other node, a task asking that node's model to
repeat a random code such as `am-3f9a1c2e`. A direction passes only if both hold:

1. **The code came back** in the answer, so the receiving model really got this task.
2. **The receiving node's `audit.log` recorded the task** from the sender's pinned key, so
   it travelled over the paired, encrypted link and not some other way.

Each receiving node also writes `agent-answers.jsonl`, with each answer. For Grok, that line
includes the model name and response id that xAI's API returned when you use `--grok-api`:
evidence from the provider itself, not the model's description of itself. Everything lands in `report.json` in the
nodes' folder.

A model that gets the task but ignores the instruction fails too. In one early run, Grok
answered "Connectivity test received" instead of the code; passing `--verbatim` to the `grok`
CLI, so it sends the prompt as given, fixed it.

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
read-only sandbox, Grok sandboxed, for one turn, without web search, memory or subagents. They run in the node's own folder, not your
project. Even so, a peer's prompt reaches a real model on your account, so pair only nodes
you control, as these are. See [INTEGRATIONS.md](INTEGRATIONS.md#the-other-direction-your-agent-as-a-mesh-skill)
for the general warning about `--agent-command`.
