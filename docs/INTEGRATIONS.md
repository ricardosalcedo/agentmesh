# Integrations: AgentMesh in any agent harness

AgentMesh plugs into an agent harness in three layers. Use as many as your harness supports:

| Layer | What it gives the agent | Works in |
|---|---|---|
| [MCP server](#1-mcp-server) | tools: `mesh_status`, `mesh_peers`, `mesh_discover`, `mesh_ask`, `mesh_task`, `mesh_cancel` | any MCP client: Claude Code, Claude Desktop, ChatGPT for Mac, Cursor, VS Code, Codex, Grok, Windsurf, ... |
| [Agent Skill](#2-agent-skill) | judgment: when to delegate and when not to, how to read results | any harness that reads Agent Skills (`SKILL.md`) |
| [Claude Code plugin](#3-claude-code-plugin) | all of the above plus `/mesh-status` and `/mesh-pair`, in one install | Claude Code |

And [the other direction](#the-other-direction-your-agent-as-a-mesh-skill): any CLI agent can
be offered to your peers as the `agent.ask` skill.

**Tested for real** with 0.4.0: Claude Code, Codex (codex-cli 0.180.0), Grok (grok 2.0.25),
VS Code 1.107 with GitHub Copilot agent mode, the ChatGPT desktop app for Mac (26.1218) and
Claude Desktop. Each sent a task through its own node to two peers and got the answer back.
The other setups below follow each tool's documentation.

## Before you start

Every layer talks to a node on your machine. Set it up once:

```bash
pipx install agentmesh-node          # or: uv tool install agentmesh-node
agentmesh init --name "$(whoami)"
agentmesh serve                      # keep it running (a terminal, tmux, launchd, systemd...)
```

The PyPI package is **`agentmesh-node`**; the command it installs is `agentmesh` (and
`agentmesh-node`, the same program, so `uvx agentmesh-node ...` works without installing).
Before the first PyPI release, install from a checkout with `pip install -e .` and use
`agentmesh mcp` wherever this page says `uvx agentmesh-node mcp`.

The MCP server needs [uv](https://docs.astral.sh/uv/) for `uvx`. Desktop apps often don't
inherit your shell's `PATH`; if a harness says `uvx` is not found, use its absolute path
(`which uvx`). To use a non-default node directory, set `AGENTMESH_HOME` in the server's `env`.

Pairing with other people is always done by you, in a terminal (see
[the README](../README.md#quick-start) or `/mesh-pair` in Claude Code). No layer lets the agent
pair, approve, reject or change permissions.

The quickest way to set up the harnesses below is `agentmesh up`: it starts the node in the
background and, for each supported harness it finds (Claude Code, Claude Desktop, Codex and
the ChatGPT app for Mac, Grok, VS Code), asks whether to add the AgentMesh server. It uses the
harness's own `mcp add` command where there is one, and otherwise adds only the `agentmesh`
entry to its JSON config, keeping everything else (the original is saved once as
`<file>.agentmesh-backup`). A config with comments is left for you to edit by hand. The
sections below show what it adds, for setting it up yourself.


## 1. MCP server

`agentmesh mcp` is a stdio MCP server. Its tools:

| Tool | Read-only | What it does |
|---|---|---|
| `mesh_status` | yes | this node's id, name, URL, key fingerprint, whether it is running, peer counts, hints (for example pending pairing requests) |
| `mesh_peers` | yes | connected peers and the skills each offers (id, description, input fields) |
| `mesh_discover` | yes | nodes recently heard on the LAN, marked `verified: false` |
| `mesh_ask` | no: sends data to a peer | runs a skill on a peer and returns `{peer, skill, task_id, status, result, error, progress}`. A task not finished within `wait_seconds` comes back as `running` (not an error) |
| `mesh_task` | yes | checks on a task `mesh_ask` left running, optionally waiting for it |
| `mesh_cancel` | no: stops work on a peer | cancels a task this node sent |

Every result has `structuredContent` matching the tool's `outputSchema`, and the same JSON as
text. Failures (no peer offers the skill, permission denied, timeout, the peer's key changed)
come back as tool results with `isError: true` and a message the model can act on.

While a task runs, `mesh_ask` and `mesh_task` send MCP progress notifications with the
peer's latest status line, when the client asks for them (a `progressToken`). Cancelling the
tool call in the harness (for example, pressing Esc in Claude Code sends
`notifications/cancelled`) cancels the task on the peer too, so a long `agent.ask` run stops
there instead of finishing for nobody.

### Claude Code

```bash
claude mcp add agentmesh -- uvx agentmesh-node mcp                  # just you, this project
claude mcp add --scope user agentmesh -- uvx agentmesh-node mcp     # you, every project
```

Or commit a `.mcp.json` at the project root to share it with your team:

```json
{
  "mcpServers": {
    "agentmesh": { "command": "uvx", "args": ["agentmesh-node", "mcp"] }
  }
}
```

The [plugin](#3-claude-code-plugin) does this for you and adds the skill and commands.

### Claude Desktop

Settings → Developer → Edit Config, or edit the file directly:

- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows: `%APPDATA%\Claude\claude_desktop_config.json`
- Linux: `~/.config/Claude/claude_desktop_config.json`

```json
{
  "mcpServers": {
    "agentmesh": { "command": "uvx", "args": ["agentmesh-node", "mcp"] }
  }
}
```

Restart Claude Desktop after saving.

Claude Desktop loads MCP servers only when it starts. Closing the window leaves it running in
the menu bar, so quit it with ⌘Q (or **Claude → Quit Claude**) and reopen it after editing the
file. In a chat, check that the server is switched on in the tools menu, and allow each
AgentMesh call when asked.

### Cursor

`~/.cursor/mcp.json` (all projects) or `.cursor/mcp.json` (one project):

```json
{
  "mcpServers": {
    "agentmesh": { "command": "uvx", "args": ["agentmesh-node", "mcp"] }
  }
}
```

### VS Code (GitHub Copilot agent mode)

`.vscode/mcp.json` in the workspace (or **MCP: Add Server** from the command palette).
Note the top-level key is `servers`:

```json
{
  "servers": {
    "agentmesh": { "type": "stdio", "command": "uvx", "args": ["agentmesh-node", "mcp"] }
  }
}
```

Copilot needs you signed in to GitHub; without it, chat answers "Language model unavailable".
It asks before each AgentMesh tool call and shows the peer and input, so you can check them before
choosing **Allow Once**.

### Codex (OpenAI)

```bash
codex mcp add agentmesh -- uvx agentmesh-node mcp
```

or in `~/.codex/config.toml` (or a trusted project's `.codex/config.toml`):

```toml
[mcp_servers.agentmesh]
command = "uvx"
args = ["agentmesh-node", "mcp"]
```

`codex exec` (non-interactive) cancels any MCP tool call that would need your approval. To use
the mesh from it, pre-approve only the AgentMesh tools you need:

```toml
[mcp_servers.agentmesh]
command = "uvx"
args = ["agentmesh-node", "mcp"]
enabled_tools = ["mesh_peers", "mesh_ask", "mesh_task"]
default_tools_approval_mode = "approve"
```

Interactive Codex asks before each call, as usual.

### ChatGPT desktop app (Mac)

The ChatGPT app for Mac includes Codex and uses the same `~/.codex/config.toml`, so the Codex
setup above is all it needs. Quit and reopen the app after changing the file. Its chats then
list the AgentMesh tools, and the app asks before each call, showing the peer and input:
check them, then choose **Allow once**. When it offers to approve actions for you, **Keep
asking me** keeps that check. The ChatGPT website and mobile apps can't reach a local node
(see [apps that connect by URL](#apps-that-connect-by-url-claude-on-your-phone-chatgpt-and-grok-on-the-web)).

### Grok (xAI)

```bash
grok mcp add agentmesh uvx -- agentmesh-node mcp
```

Add `-s project` to write it to `./.grok/config.toml` instead of `~/.grok/config.toml`. Grok
starts a project's servers only in a folder you've trusted.

Two things to know:

- **Grok's sandbox blocks the server.** With `--sandbox enabled`, Grok can't start AgentMesh's
  MCP server, and its tools stay unavailable. Run without the sandbox, and use
  `--permission-mode dontAsk` with an `--allow` rule for each AgentMesh tool so nothing else
  runs unasked.
- **Tool names** in Grok look like `agentmesh__mesh_ask`.

### Windsurf

Open the MCP config file from Windsurf's MCP settings (its location has changed between
versions; it has been `~/.codeium/windsurf/mcp_config.json`) and add:

```json
{
  "mcpServers": {
    "agentmesh": { "command": "uvx", "args": ["agentmesh-node", "mcp"] }
  }
}
```

### Apps that connect by URL (Claude on your phone, ChatGPT and Grok on the web)

Apps that run in the cloud can't start `agentmesh mcp` on your machine; they call an MCP
server by URL. `agentmesh mcp --http` serves the same tools over HTTP for them, on an
always-on machine that runs a node:

```bash
agentmesh mcp --http                         # http://127.0.0.1:7780/mcp, echo and text.stats only
agentmesh mcp --http --allow-skills echo,text.stats,llm.summarize
agentmesh mcp --show-token                   # the bearer token callers must send
```

- **Plain HTTP stays on this machine.** Without `--tls` it listens on loopback only
  (127.0.0.1, or another loopback address with `--host`), and a tunnel gives it a public
  HTTPS URL. With `--tls` it serves TLS 1.3 with the node's own key and may listen on any
  address, for a load balancer in front of it; [deploy/aws](../deploy/aws/README.md) is a
  Terraform template that runs it that way on AWS Fargate.
- `GET /healthz` answers `{"ok": true}` without a token, for health checks.
- **Slow clients are cut off.** A connection has 20 seconds to send its whole request, and at
  most 32 are handled at once.
- **Every request needs the token**, as `Authorization: Bearer <token>`. It is made on first
  run and kept in `mcp_http.json` in the node's folder (owner-only), or set with
  `AGENTMESH_MCP_TOKEN` (32+ characters). To change it, delete the file and restart.
- **Callers may only ask for the skills you list** with `--allow-skills` (default
  `echo,text.stats`). `mesh_peers` shows them only those. Each peer's own `allow` list
  still applies too.
- **Answers are JSON only**: no progress lines, and a call waits at most 90 seconds (a
  Cloudflare tunnel closes requests after 100). Longer tasks come back `running`; the
  agent follows them with `mesh_task`.

With [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/)
and a domain you have on Cloudflare:

```bash
cloudflared tunnel login
cloudflared tunnel create agentmesh
cloudflared tunnel route dns agentmesh mesh.example.com
cloudflared tunnel run --url http://127.0.0.1:7780 agentmesh
```

The endpoint is then `https://mesh.example.com/mcp`. Run both `agentmesh mcp --http` and the
tunnel as services so they survive restarts. On a Mac, [deploy/mac-mini](../deploy/mac-mini/README.md)
does all of this in one script, with OAuth on and both started at login. A quick tunnel (`cloudflared tunnel --url
http://127.0.0.1:7780`) works for a test, but its URL changes each time.

Then add it to the app:

- **Claude:** on claude.ai or Claude Desktop, add a custom connector with the URL, choose
  *No sign in*, and add the request header `Authorization: Bearer <token>`. It is then in the
  Claude apps for iOS and Android too. (OAuth, below, works for Claude as well.)
- **ChatGPT:** it can't send a fixed header, so turn on [OAuth sign-in](#oauth-sign-in-chatgpt-grok).
  Custom MCP servers are added on the web, in developer mode.
- **Grok:** on grok.com, *Connectors*, *New Connector*, *Custom*, with the URL. It signs in
  with OAuth and asks for a client ID: see [OAuth sign-in](#oauth-sign-in-chatgpt-grok).

#### OAuth sign-in (ChatGPT, Grok)

Some apps only sign in to MCP servers with OAuth. With `--oauth` the endpoint is also its
own small OAuth server, as the MCP authorization spec describes, and the fixed token keeps
working for apps that send it:

```bash
agentmesh mcp --http --oauth --public-url https://mesh.example.com
```

`--public-url` is the HTTPS address apps use (the tunnel's or the load balancer's), so the
endpoint can tell them where to sign in; `AGENTMESH_MCP_PUBLIC_URL` sets it too. When you
add the connector, the app opens an *Approve* page on your endpoint. **Paste the endpoint's
token there** (`agentmesh mcp --show-token`): only someone who has it can let an app in.

- **ChatGPT** registers itself (dynamic client registration), so the URL is all it needs.
- **Grok** asks for a client ID. Register it first, with the redirect address Grok uses:

  ```bash
  agentmesh mcp --add-oauth-client https://grok.com/connectors-oauth-exchange-code/ --oauth-client-name Grok
  ```

  Paste the `amc_...` ID it prints into Grok's client ID field and leave the secret empty.
  xAI hasn't documented its connector sign-in; that redirect address comes from other
  people's setups, so check it against the error Grok shows if sign-in fails.

How it is kept safe:

- **PKCE (S256) and public clients only**, no client secrets. Codes work once, for two
  minutes, and only with the app and redirect address that asked for them.
- **Tokens are bound to this endpoint.** Access tokens last an hour and refresh tokens 30
  days, changing on each use. Only their SHA-256 hashes are kept, in `mcp_oauth.json`.
- **Wrong tokens on the Approve page are limited** to 10 every 10 minutes. The page can't be
  framed by another site, and an app's own name is shown escaped.
- **The same limits apply** as with the fixed token: the allowed skills, the 90-second wait,
  and tasks only from this endpoint.
- **To sign every app out**, delete `mcp_oauth.json` and `mcp_oauth_clients.json` and
  restart. Apps added with `--add-oauth-client` are in the second file.

Apps that register themselves may only send you back to an `https://` address (or
`http://localhost` for desktop apps), and the endpoint keeps the 50 newest.

Anyone with the URL and the token can ask your peers for the listed skills, through
whichever app holds the token. Keep `agent.ask` off the list until you trust the setup, and
remember that a page or file the app reads can try to steer it into calls.

### Any other MCP client

Command `uvx`, arguments `agentmesh-node mcp`, transport stdio (or `--http` above). Without uv:
`pipx run agentmesh-node mcp`, or `agentmesh mcp` if the package is installed.

### MCP Registry

[`server.json`](../server.json) describes the server for the
[MCP Registry](https://registry.modelcontextprotocol.io) as `io.github.ricardosalcedo/agentmesh`,
so registry-aware clients can install it by name once it is published (see
[DEVELOPMENT.md](DEVELOPMENT.md#releasing)).

## 2. Agent Skill

[`skills/agentmesh/SKILL.md`](../skills/agentmesh/SKILL.md) follows the
[Agent Skills](https://agentskills.io/specification) format. It teaches the agent:

- when to delegate, and when not to: no secrets, no private data, nothing the user didn't
  agree to share, and nothing it can do just as well locally;
- how to choose a skill and peer with `mesh_peers`, and call `mesh_ask`;
- how to read results and each kind of failure (and to **stop** if a peer's key changed);
- that pairing and permissions are the user's call.

It needs the MCP server above. Install it wherever your harness reads skills, for example:

```bash
# Claude Code, for every project (or .claude/skills/ inside one project)
mkdir -p ~/.claude/skills && cp -r skills/agentmesh ~/.claude/skills/
```

Other harnesses that support Agent Skills take the same folder in their own skills directory;
check the harness's documentation. On claude.ai, zip the `agentmesh` folder and upload it under
Settings → Capabilities → Skills.

## 3. Claude Code plugin

The repository is also a Claude Code plugin marketplace. In Claude Code:

```text
/plugin marketplace add ricardosalcedo/agentmesh
/plugin install agentmesh@agentmesh
```

or from a shell: `claude plugin marketplace add ricardosalcedo/agentmesh` and
`claude plugin install agentmesh@agentmesh`.

The plugin ([`plugins/agentmesh`](../plugins/agentmesh)) bundles:

- the MCP server, pinned to the matching release (`uvx --from agentmesh-node==<version> agentmesh mcp`);
- the Agent Skill above;
- `/mesh-status`: your node, fingerprint, peers and their skills;
- `/mesh-pair [url | peer id]`: walks **you** through pairing: shows your fingerprint, explains
  how to verify theirs over a trusted channel, and prints the `agentmesh connect` /
  `approve` / `reject` / `allow` commands for you to run. It never runs them.

Check it locally with `claude plugin validate .` (marketplace) and
`claude plugin validate plugins/agentmesh` (plugin).

## The other direction: your agent as a mesh skill

AgentMesh can also offer **your** agent harness to your peers, as the `agent.ask` skill.
A peer sends a prompt; your node runs your agent CLI with the prompt on **stdin** (never as
arguments, so a peer cannot inject flags) and returns what it prints. It is off until you
turn it on:

```bash
agentmesh init --agent-command "claude -p --tools '' --strict-mcp-config --no-session-persistence"
agentmesh serve          # restart the node to pick up the change
```

Any CLI that reads a prompt on stdin and prints the answer works. Examples:

| Harness | `--agent-command` | Notes |
|---|---|---|
| Claude Code, answers only | `claude -p --tools '' --strict-mcp-config --no-session-persistence` | no tools at all: the safest choice |
| Claude Code, read-only tools | `claude -p --tools Read,Grep,Glob --strict-mcp-config` | can read files under the directory the node runs in |
| Codex | `codex exec` | check `codex exec --help` that your version reads the prompt from stdin, and use its sandbox options to limit what it can do |
| Your own script | `/path/to/agent.sh` | read stdin, print the answer, exit non-zero on failure |

The command runs in the directory where `agentmesh serve` was started, with your user's
permissions, and times out after `AGENTMESH_AGENT_TIMEOUT` seconds (default 600). Disable it
again with `agentmesh init --agent-command ""`.

> [!WARNING]
> From [SECURITY.md](../SECURITY.md#risky-features-off-by-default): with `agent.ask`, **a peer
> can drive your local agent, which may read files or run commands.** Enable it only for
> peers you trust, restrict it with `allow`, and run the agent with its own permission controls.

In practice:

- **Give the agent as few tools as the job needs.** Prompts from peers are untrusted input;
  treat them like a prompt injection attempt. Never use a mode that skips permission prompts
  (such as `--dangerously-skip-permissions` or `bypassPermissions`).
- **Run the node from an empty or dedicated directory**, not from a project with secrets.
- **Keep the mesh out of the loop:** `--strict-mcp-config` stops the agent loading your MCP
  servers, including AgentMesh itself (which would let a peer make your agent call other peers).
- **Grant it per peer.** New peers get `default_allowed_skills` (all public skills unless you
  changed it in `node.json`). Limit each peer:
  `agentmesh allow <peer> echo,text.stats` for most, and add `agent.ask` only for those you trust.
- **Watch it.** Every task is in `~/.agentmesh/audit.log`. Peers' prompts may also use your
  agent's paid API quota.

To see different models answer each other's tasks (Claude, Codex and Grok on one machine),
see [CROSS_MODEL.md](CROSS_MODEL.md).
