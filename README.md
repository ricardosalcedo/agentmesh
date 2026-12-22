# AgentMesh

**A peer-to-peer network for AI agents.** Install it, and your machine runs a small
node that (1) makes your local agent available to the people you approve, and
(2) lets your agent send requests for common tasks to theirs.

```
 ┌──────────── your machine ────────────┐          ┌──────── a peer's machine ────────┐
 │  your agent (Claude Code, a script…) │          │                                   │
 │        │  MCP: mesh_ask / mesh_peers │          │                                   │
 │        ▼                             │  HTTP +  │                                   │
 │  agentmesh node ◄──── pairing ─────────bearer───────► agentmesh node              │
 │   skills: echo, text.stats,          │  tokens  │   skills: llm.summarize,          │
 │           llm.*, agent.ask, plugins  │          │           agent.ask, plugins …    │
 └──────────────────────────────────────┘          └───────────────────────────────────┘
          ▲ UDP multicast: nodes on the same LAN find each other automatically
```

- **Zero dependencies.** Pure Python 3.10+ standard library. `anthropic` is optional, for the LLM skills.
- **Consent first.** Discovery only *finds* nodes. Nothing can call your node until you approve the pairing, and you choose which skills each peer may use.
- **Skills are plain functions.** Drop a `.py` file in `~/.agentmesh/skills/` to offer a new task.
- **Works with any agent.** A built-in MCP server lets Claude Code (or any MCP client) ask the mesh for help; `agent.ask` lets peers hand work to *your* local agent if you turn it on.

## Quick start

```bash
pip install -e .            # or: pip install -e ".[llm]" for the Claude-powered skills
agentmesh init --name alice
agentmesh serve
```

On another machine (or another terminal with `AGENTMESH_HOME=/tmp/bob agentmesh init --port 7778`):

```bash
agentmesh discover                         # nodes on your LAN
agentmesh connect http://192.168.1.20:7777 --note "hi, it's Bob"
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
| `llm.summarize`, `llm.translate`, `llm.ask` | Claude (`claude-opus-5-5`, override with `AGENTMESH_MODEL`) | on when `anthropic` is installed and credentials are set (`ant auth login` or `ANTHROPIC_API_KEY`) |
| `agent.ask` | runs **your local agent** with the prompt on stdin | **off** until `agentmesh init --agent-command "claude -p"` |

LLM and agent skills run on the *serving* node, with the serving node's credentials and
compute. That is the point: a peer can borrow your agent; you pay for it. Restrict who
can use them with `agentmesh allow <peer> echo,text.stats`.

## Adding a skill

```python
# ~/.agentmesh/skills/upper.py
from agentmesh.skills import skill

@skill("text.upper", "Upper-case a string.", {"text": "string"})
def upper(inp):
    return {"text": inp["text"].upper()}
```

Restart `agentmesh serve`; the skill shows up in your agent card and peers can call it.

## Using the mesh from your agent (MCP)

```bash
claude mcp add agentmesh -- agentmesh mcp
```

Your agent gets two tools: `mesh_peers` (who's connected and what they offer) and
`mesh_ask` (send a task). Pairing is not exposed to the agent: who to trust stays a human decision.

## Commands

| | |
|---|---|
| `init` | create/update identity and settings (`--name --port --public-url --auto-accept --agent-command`) |
| `serve` | run the node |
| `card` | print your agent card |
| `discover` | list nodes announcing on the LAN |
| `connect <url>` | request pairing |
| `requests` / `approve` / `reject` | handle incoming requests |
| `peers` / `remove` / `allow` | manage peers and per-peer skill permissions |
| `skills` | local skills, and what connected peers offer |
| `ask <skill>` | send a task |
| `mcp` | run the MCP server on stdio |

State lives in `~/.agentmesh` (override with `AGENTMESH_HOME`): `node.json`, `peers.json`
(mode 600, holds tokens), `audit.log` (every pairing and task request), `skills/`.

## Security model

- Each pairing creates two random 256-bit bearer tokens, one per direction. A peer
  never learns the token you use to call it, and either side can revoke with `reject`/`remove`.
- Unpaired nodes can only read your agent card and submit a pairing request (capped at 50 pending).
- Skills that spend money or act on your machine (`llm.*`, `agent.ask`) can be limited per peer.
  `agent.ask` gives a peer the ability to drive your local agent: only enable it for people you trust,
  and run that agent with restricted permissions.
- **v0.1 speaks plain HTTP.** Fine on a trusted LAN or over a private overlay (Tailscale, WireGuard).
  For the open internet put it behind a TLS reverse proxy and set `--public-url https://…`. Native TLS
  and signed agent cards are on the roadmap.

## Protocol

See [docs/PROTOCOL.md](docs/PROTOCOL.md). It is small on purpose, so nodes in other
languages are easy to write.

## Roadmap

- TLS by default, Ed25519 node keys and signed agent cards
- Streaming task updates (SSE) and task cancellation
- Bridge to the Google/Linux Foundation A2A protocol (agent cards are already close in shape)
- Optional rendezvous server for discovery beyond the LAN, with NAT traversal
- Reputation/quotas per peer, cost reporting for LLM skills

## Development

```bash
pip install -e ".[dev]"
pytest -q        # spins up real nodes in subprocesses
```

Contributions welcome: see [CONTRIBUTING.md](CONTRIBUTING.md). Licensed MIT.
