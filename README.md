<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/logo-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/images/logo.svg">
    <img alt="AgentMesh logo: an M of five connected nodes inside a hexagon" src="docs/images/logo.svg" width="120" height="120">
  </picture>
</p>

# AgentMesh

[![CI](https://github.com/ricardosalcedo/agentmesh/actions/workflows/ci.yml/badge.svg)](https://github.com/ricardosalcedo/agentmesh/actions/workflows/ci.yml)
[![CodeQL](https://github.com/ricardosalcedo/agentmesh/actions/workflows/codeql.yml/badge.svg)](https://github.com/ricardosalcedo/agentmesh/actions/workflows/codeql.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)
![Encrypted: TLS 1.3](https://img.shields.io/badge/transport-TLS%201.3%20%2B%20key%20pinning-brightgreen)

**A peer-to-peer network for AI agents.** Install it, and your machine runs a small
node that (1) makes your local agent available to the people you approve, and
(2) lets your agent send requests for common tasks to theirs.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/mesh-dark.svg">
    <img src="docs/images/mesh-light.svg" width="680" alt="Five robot agents, one per tool, pass tasks and results directly to each other; the view widens to a crowd of agents and then a large mesh with no central server.">
  </picture>
</p>

It plugs into any agent harness: an **MCP server** (Claude Code, Claude Desktop, Cursor,
VS Code, Codex, ChatGPT for Mac, Grok, Windsurf, ...), an **Agent Skill**, and a **Claude Code plugin**. See
[docs/INTEGRATIONS.md](docs/INTEGRATIONS.md).

## Why plug it into your harness

- **Agents from different vendors work together.** Claude Code can hand a task to Codex or
  Grok and get the answer back, and they can do the same in return. Each one runs on its own
  model, subscription and login, so nobody shares API keys or accounts.
  [A real run](docs/CROSS_MODEL.md) passes in all six directions.
- **Your teammate's agent, with their context.** The task runs on their machine, with their
  repo, tools and permissions. You get the result, not access to their machine.
- **No lock-in.** It's plain MCP, so the same node works from Claude Code, Codex, Grok,
  Cursor, VS Code and the rest. Change tools and your peers stay paired.
- **You stay in control.** You pair each peer by checking its key, choose which skills it may
  use, can watch a task's progress and cancel it, and every task is in the audit log.

<!-- MCP registry ownership check; keep in sync with server.json -->
<!-- mcp-name: io.github.ricardosalcedo/agentmesh -->

```mermaid
flowchart LR
    subgraph you["Your machine"]
        agent["Your agent"] -- "MCP: mesh_ask" --> nodeA["agentmesh node<br/>skills: echo, text.stats,<br/>llm.*, agent.ask, plugins"]
    end
    subgraph peer["A peer's machine"]
        nodeB["agentmesh node<br/>skills: llm.summarize,<br/>agent.ask, plugins"]
    end
    nodeA <-- "pairing + tasks<br/>(TLS 1.3, pinned keys)" --> nodeB
    nodeA <-. "LAN discovery" .-> nodeB
```

- **Encrypted and authenticated.** Every connection is TLS 1.3. Each node's identity is its own key, pinned like SSH, so traffic can't be read and peers can't be impersonated.
- **Light.** Python 3.10+ with one dependency (`cryptography`, for keys and certificates). `anthropic` is optional, for the LLM skills.
- **Consent first.** Discovery only *finds* nodes. Nothing can call your node until you approve the pairing, and you choose which skills each peer may use.
- **Skills are plain functions.** Drop a `.py` file in `~/.agentmesh/skills/` to offer a new task.
- **Works with any agent.** A built-in MCP server lets Claude Code (or any MCP client) ask the mesh for help; `agent.ask` lets peers hand work to *your* local agent if you turn it on.

## Quick start

```bash
pipx install agentmesh-node  # or: uv tool install agentmesh-node; add [llm] for the Claude-powered skills
agentmesh up --name alice
```

`agentmesh up` creates the node, runs it in the background (log in `~/.agentmesh/serve.log`),
and offers to add the AgentMesh MCP server to each harness it finds: Claude Code, Claude
Desktop, Codex and the ChatGPT app for Mac, Grok and VS Code. It asks before changing each
one and only adds an `agentmesh` entry; `--harness claude-code,vscode` limits it, `--yes`
agrees to all, `--no-harness` skips this step. `agentmesh down` stops the node.

To keep the node running after you close the terminal, log out or restart, install it as a
user service (launchd on macOS, systemd on Linux; no root needed):

```bash
agentmesh service install     # also: agentmesh service status, agentmesh service uninstall
```

The service restarts the node if it crashes, logs to the same `serve.log`, and `uninstall`
stops the node and removes the one file it added. Windows isn't supported yet: use `agentmesh up`.

To run it in the foreground instead: `agentmesh init --name alice`, then `agentmesh serve`.

The PyPI package is `agentmesh-node` (the name `agentmesh` belongs to another project); the
command it installs is `agentmesh`. From a checkout, or before the first PyPI release: `pip install -e .`.

The quickest way to pair is an invite link. On Alice's machine:

```bash
agentmesh invite --allow text.stats        # prints an agentmesh://invite?... link
```

Alice sends the link to Bob privately. On Bob's machine (or another terminal with
`AGENTMESH_HOME=/tmp/bob agentmesh init --port 7778`):

```bash
agentmesh connect 'agentmesh://invite?...'
```

The link carries Alice's key fingerprint, so Bob's node refuses any other key, and a
one-time code that pairs them without a manual approve. It works once and expires after 15
minutes by default (`--expires 2h`, at most 7 days). `agentmesh invites` lists unused ones;
`agentmesh invites --revoke <id>` cancels one.

Without a link, Bob asks to pair and Alice approves:

```bash
agentmesh discover                         # nodes on your LAN
agentmesh connect https://192.168.1.20:7777 --note "hi, it's Bob" \
    --fingerprint "3F2A 9C1B ..."          # Alice's key, from: agentmesh fingerprint
```

Back on Alice's machine:

```bash
agentmesh requests                         # see who wants in
agentmesh approve agent-3f2a9c1b7d01       # or: agentmesh reject <id>
```

Now either side can ask the other for work:

```bash
agentmesh ask text.stats "Agents talking to agents."
agentmesh ask llm.summarize --input '{"text": "...long text..."}'
agentmesh ask agent.ask "Review this function for bugs: ..." --peer agent-3f2a9c1b7d01
```

`ask` without `--peer` routes to the first connected peer that advertises the skill, and
falls back to the next one if it fails.

## Built-in skills

| Skill | What it does | Default |
|---|---|---|
| `echo` | returns its input; connection test | on |
| `time.now` | the node's local and UTC time | on |
| `text.stats` | word/sentence counts, keywords | on |
| `llm.summarize`, `llm.translate`, `llm.ask` | Claude (`claude-sonnet-5-6`, override with `AGENTMESH_MODEL`, e.g. `claude-opus-5-6`) | on when `anthropic` is installed and credentials are set (`ant auth login` or `ANTHROPIC_API_KEY`) |
| `agent.ask` | runs **your local agent** with the prompt on stdin | **off** until `agentmesh init --agent-command "claude -p"` |

LLM and agent skills run on the *serving* node, with the serving node's credentials and
compute. That is the point: a peer can borrow your agent; you pay for it. Restrict who
can use them with `agentmesh allow <peer> echo,text.stats`.

## Documentation

| Guide | For |
|---|---|
| [Architecture](docs/ARCHITECTURE.md) | how nodes, pairing, tasks, routing and discovery work, with diagrams |
| [Writing skills](docs/SKILLS.md) | offering your own tasks to the mesh |
| [Peers on other networks](docs/REMOTE.md) | pairing across networks with Tailscale, WireGuard or another VPN |
| [Claude, Codex and Grok together](docs/CROSS_MODEL.md) | prove three different models send each other tasks over the mesh |
| [Protocol](docs/PROTOCOL.md) | the wire format, for writing a node in another language |
| [Security](SECURITY.md) | threat model, protections, safe configuration, reporting issues |
| [Changelog](CHANGELOG.md) | what changed in each release |
| [Development](docs/DEVELOPMENT.md) | local setup, quality checks, the CI pipeline, releasing |

## Adding a skill

```python
# ~/.agentmesh/skills/upper.py
from agentmesh.skills import skill


@skill("text.upper", "Upper-case a string.", {"text": "string"})
def upper(inp):
    return {"text": inp["text"].upper()}
```

Restart `agentmesh serve`; the skill shows up in your agent card and peers can call it.

## Using the mesh from your agent

Claude Code, as a plugin (MCP server + skill + `/mesh-status` and `/mesh-pair`):

```text
/plugin marketplace add ricardosalcedo/agentmesh
/plugin install agentmesh@agentmesh
```

Any MCP client, as a server (here Claude Code; snippets for other harnesses are in
[docs/INTEGRATIONS.md](docs/INTEGRATIONS.md)):

```bash
claude mcp add agentmesh -- uvx agentmesh-node mcp
```

Your agent gets six tools: `mesh_status` (this node), `mesh_peers` (who's connected and what
they offer), `mesh_discover` (unverified LAN announcements), `mesh_ask` (send a task), and
`mesh_task` / `mesh_cancel` (follow or stop a long task). Long tasks report progress, and
stopping the call in your harness cancels the task on the peer.
Pairing, approval and permissions are not exposed to the agent: who to trust stays a human
decision. The [Agent Skill](skills/agentmesh/SKILL.md) teaches an agent when to delegate and
when not to (secrets, private data, anything the user didn't agree to share).

The other direction, letting peers use *your* agent CLI (`claude -p`, `codex exec`, ...) as the
`agent.ask` skill, is covered in [docs/INTEGRATIONS.md](docs/INTEGRATIONS.md#the-other-direction-your-agent-as-a-mesh-skill).

## Commands

**For agents and scripts:** add `--json` to any command for one JSON object on stdout, with
errors as `{"error": {"code", "message", "hint"}}` and a distinct exit code for each kind of
failure. `agentmesh schema` describes every command, skill and MCP tool. Instructions for AI
agents are in [AGENTS.md](AGENTS.md), with an [llms.txt](llms.txt) index.

**Terminal app:** `agentmesh tui` opens a full-screen app with tabs for peers, pairing
requests and invites, plus a command bar (`/help`, `/approve`, `/allow`, `/invite`,
`/connect`, `/ask` and more). Approving, removing and connecting ask first and show the full
key. It needs Textual: `pip install "agentmesh-node[tui]"`.

| | |
|---|---|
| `tui` | open the interactive terminal app (needs the `tui` extra) |
| `status` | this node's identity, whether it runs, peer counts, and hints |
| `schema` | every command, skill and MCP tool, with their inputs, as JSON |
| `up [--name N] [--port P] [--harness H] [--yes]` / `down` | set up and start the node in the background, offering to connect your harnesses; stop it |
| `init` | create/update identity and settings (`--name --port --public-url --auto-accept --agent-command`) |
| `serve` | run the node |
| `card` | print your agent card |
| `fingerprint` | print your key fingerprint, to share with people who will pair with you |
| `discover` | list nodes announcing on the LAN |
| `invite [--allow S] [--expires T]` / `invites [--revoke ID]` | make a one-time pairing link; list or cancel unused ones |
| `connect <url or link> [--fingerprint F]` | request pairing; an invite link pins the key and pairs at once; with `--fingerprint`, refuse unless the key matches |
| `requests` / `approve` / `reject` | handle incoming requests |
| `peers` / `remove` / `allow` | manage peers and per-peer skill permissions |
| `rotate-key` | replace this node's key (node stopped); peers follow it without re-pairing |
| `skills` | local skills, and what connected peers offer |
| `ask <skill>` | send a task; shows progress, and Ctrl-C cancels it on the peer |
| `task <peer> <id> [--wait S]` / `cancel <peer> <id>` | follow or cancel a task that `ask` left running |
| `mcp` | run the MCP server on stdio |

State lives in `~/.agentmesh` (override with `AGENTMESH_HOME`): `node.key` and `node.crt`
(your identity; the key is mode 600), `node.json`, `peers.json` (mode 600, holds tokens and pinned keys), `audit.log` (every pairing and task request), `skills/`.

## Security

Nothing can use your node until you approve it. Each pairing gets its own pair of
tokens, you can revoke a peer at any time, and you choose which skills each peer may
use. All traffic is TLS 1.3, and every peer's key is pinned: if a different key ever
answers at a peer's address, AgentMesh refuses to send anything. Compare fingerprints
with the other owner (`agentmesh fingerprint`) before pairing. Read [SECURITY.md](SECURITY.md)
before enabling `agent.ask` or `auto_accept`.

## Roadmap

See [ROADMAP.md](ROADMAP.md). Next up: a demo of harnesses handing each other work, then a
relay for peers beyond the local network.

## Development

```bash
pip install -e ".[dev]" && pre-commit install
pre-commit run --all-files && pytest --cov
```

Every pull request is checked for lint, formatting, strict typing, duplicated code,
security issues, vulnerable dependencies and test coverage on Linux with
Python 3.10 to 3.13, and on macOS. See [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md).

Contributions welcome: see [CONTRIBUTING.md](CONTRIBUTING.md). Licensed MIT.
