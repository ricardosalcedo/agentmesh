# Changelog

AgentMesh is published on PyPI as `agentmesh-node`. The wire protocol identifier is
`agentmesh/0.2` for every release below; nodes of these versions work together.

## Unreleased

### Added

- **`agentmesh mcp --http`, for apps that connect by URL** (Claude on a phone, apps on the
  web). It serves the MCP tools over HTTP on this machine only, for a tunnel such as
  Cloudflare Tunnel to put behind HTTPS. Every request needs a bearer token (made on first
  run; `agentmesh mcp --show-token` prints it), callers may only ask for the skills given
  with `--allow-skills` (default `echo,text.stats`), and a call waits at most 90 seconds.
  Over HTTP, `mesh_discover` isn't offered, and `mesh_task`/`mesh_cancel` only reach tasks
  started from the endpoint. `--tls` serves it with the node's key on any address, behind a
  load balancer, and `GET /healthz` answers health checks.
  See [docs/INTEGRATIONS.md](docs/INTEGRATIONS.md#apps-that-connect-by-url-claude-on-your-phone-chatgpt-and-grok-on-the-web).
- **OAuth sign-in for `agentmesh mcp --http`** (`--oauth --public-url https://...`), for
  apps that can't send a fixed token, such as ChatGPT and Grok on the web. The endpoint
  serves the MCP authorization spec's discovery documents, lets apps register themselves,
  and shows an *Approve* page that takes the endpoint's token. PKCE (S256) only; access
  tokens last an hour and are bound to the endpoint; refresh tokens change on each use; only
  hashes are stored. `agentmesh mcp --add-oauth-client <redirect URI>` registers an app that
  asks for a client ID. The fixed token keeps working.
- **A setup script for a Mac at home** ([deploy/mac-mini](deploy/mac-mini/README.md)): runs
  `agentmesh mcp --http --oauth` behind a Cloudflare Tunnel, as two launchd agents for your
  user that start at login. It creates the tunnel and its CNAME (never replacing an existing
  record), and keeps the default `echo,text.stats` skills.
- **An optional AWS template** ([deploy/aws](deploy/aws/README.md)): Terraform for one Fargate
  task running a node and `mcp --http --tls`, behind an Application Load Balancer, with the
  token in Secrets Manager, the node's files on EFS and logs in CloudWatch. About $60 a month
  with the defaults.
- **Skill input is checked before the skill runs.** The node compares a task's input with
  the skill's declared fields: a missing field, or a value of the wrong type, fails the task
  at once with an error that says what is wrong and what the skill takes. Nothing runs, and
  `ask` doesn't try another peer with the same input. Fields are required unless their
  description says `optional`; undeclared fields are still allowed. Plugin skills that
  declared a field they don't need should mark it `(optional)`. See
  [docs/SKILLS.md](docs/SKILLS.md#input-checks-and-error-codes).
- **Failed and cancelled tasks carry an `error_code`**: `bad_input`, `skill_failed`,
  `cancelled`, or a code a skill sets by raising `SkillError(code, message)`. It is in the
  task on the wire, in `mesh_ask`/`mesh_task`/`mesh_cancel` results and in `ask --json`.
  Tasks from older peers get `skill_failed` or `cancelled`. The protocol identifier stays
  `agentmesh/0.2`.

- **An agent-friendly CLI.**
  - `--json` on every data command: one JSON object on stdout, never a question. `up --json`
    adds harnesses only with `--yes`. Peer output never includes tokens.
  - Errors as `{"error": {"code", "message", "hint"}}`, with an exit code for each kind:
    2 usage, 3 not found, 4 refused, 5 key mismatch, 6 task failed, 7 task still running.
    These codes apply without `--json` too; before, every error exited with 1.
  - `agentmesh schema` describes every command, its arguments, the skills, the MCP tools and
    the exit codes.
  - `agentmesh status`, the CLI's version of the `mesh_status` MCP tool.
  - `AGENTS.md`, with instructions for agents that use AgentMesh or work on it, and an
    `llms.txt` index.
- **`agentmesh tui`, an interactive terminal app** (`pip install "agentmesh-node[tui]"`):
  - tabs for peers (with their keys, skills and permissions), pairing requests, and unused invites;
  - a command bar with slash commands: `/approve`, `/reject`, `/remove`, `/allow`, `/invite`, `/revoke`, `/connect`, `/ask` and `/help`;
  - Approve, remove and connect ask first, and a pairing request shows its full key, where it came from, and its note.

### Changed

- `echo` no longer declares an input field named `any`; it still takes any object.
- `text.stats` now refuses input without `text`, with `bad_input`. Before, it counted an
  empty string.

### Security

- **`mcp --http` limits slow clients and keeps track of every task it starts.** A connection
  now has 20 seconds to send its whole request (TLS handshake, headers and body), so clients
  that trickle bytes can't hold all 32 connection slots and take the endpoint down. A task
  is recorded as soon as the peer accepts it, so a caller whose `mesh_ask` breaks off can
  still follow or cancel it with `mesh_task` and `mesh_cancel`.
- **Text from other machines is printed safely.** Peer names, notes, URLs and skill lists lose
  their control characters before the CLI or the terminal app shows them, so a request can't
  use terminal escape codes to fake what you see. The terminal app also never treats peer text
  as markup.

Limits on what anyone who can reach a node can make it do, without a token. Found in a
security review of 0.5.0.

- **A negative `Content-Length` is refused.** Before, `-1` got past the 1 MB body limit and
  the node read everything the client sent into memory.
- **Pairing requests are bounded.** At most 60 connect requests per minute and 10 pending
  requests from one IP address. Pending requests older than a day no longer count toward
  the limits. A request with an invite code skips the pending limits, so a flood can't block
  invite pairing; a bad code is still refused.
- **Agent cards are cut down.** A card over 16 KB is refused. Only the fields AgentMesh uses
  are kept, each with a size limit, both in connect requests and in cards fetched from peers.
- **At most 128 connections are handled at once**; more are closed straight away.
- **The client reads at most 8 MB of a peer's response.**
- **URLs are limited to 512 characters.**
- **`discovered.json` stays small:** announcements need a real node id, and only the 256 most
  recent nodes from the last hour are kept.

## 0.5.0

Phase 1 of [ROADMAP.md](ROADMAP.md), except the demo: from install to a first shared task in
a few commands.

### Added

- **`agentmesh service install / uninstall / status`.** Runs the node as a user service, so it
  survives closed terminals, logouts and reboots: a launchd agent on macOS, a systemd user unit
  on Linux, no root needed. It restarts the node after a crash but not after a clean stop, logs
  to `serve.log`, and `uninstall` removes only the file it added. Installing it hands over from a
  node that `agentmesh up` started. Not yet on Windows (#23).
- **Windows in CI.** The test suite, including the 6-node swarm, runs on Windows. A node whose
  port is taken now says so plainly instead of crashing with a Windows socket error; reading
  and saving `peers.json` and the other JSON files retries briefly when another process has
  the file open, which Windows refuses; and the swarm simulator checks process state in a way
  that works on Windows (#24).
- **`agentmesh up` and `agentmesh down`.** One command creates the node, runs it in the
  background and offers to add the MCP server to each harness found: Claude Code, Claude
  Desktop, Codex and the ChatGPT app for Mac, Grok and VS Code. It asks before each change,
  adds only an `agentmesh` entry (through the harness's own `mcp add` where it has one),
  keeps every other setting and saves a backup of a JSON config before its first change.
  `down` stops the node, and only ever signals a verified `agentmesh serve` process (#21).
- **Invite links.** `agentmesh invite` prints a one-time `agentmesh://invite?...` link with
  the node's key fingerprint and a random code; `agentmesh connect '<link>'` pins that key and
  pairs without a manual approve, limited to the skills named with `--allow`. Links expire
  (15 minutes by default, at most 7 days), work once, and can be listed or revoked with
  `agentmesh invites`. Only a hash of each code is stored. Older nodes ignore the code and
  leave the request pending (#22).
- **Harness docs.** A Grok section in `docs/INTEGRATIONS.md` (its sandbox blocks MCP
  servers), the tool approval `codex exec` needs, and which setups were tested for real. The
  README has a "Why plug it into your harness" section.
- **Signed key rotation.** `agentmesh rotate-key` (with the node stopped) replaces the
  node's key. The old key signs a statement naming the new one, and connected peers follow
  it without re-pairing, keeping their tokens and permissions. Peers that were offline are
  told when the node starts, every 5 minutes while it runs, or just before it calls them.
  A peer that calls first checks the node's published chain
  (`/.well-known/agentmesh-rotation`) and re-pins only if it is signed by the key it
  pinned. A replaced key without such a chain is still refused as a possible interception.
- `mesh_status` says when peers haven't confirmed a rotation yet.
- The swarm simulation gains a rotation scenario, and any outcome it marks as a bug now
  fails the run (a new scenario's bugs were previously only counted if listed by hand).

### Fixed

- **`agentmesh down` waits for the node to exit.** It used to return as soon as the node stopped
  answering, while its process was still shutting down (#30).
- **Following a key rotation after being offline.** When a peer that missed a rotation came
  back, the rotated node's notice and the peer's own call could both move its record at once,
  and the second one reported "the node's key changed". It now accepts a record already moved
  to the same new key (#24).

## 0.4.0

### Added

- **Progress for long tasks.** Skills report with `skills.progress("...")`. Callers see the
  latest line: `agentmesh ask` prints it, and MCP clients get progress notifications.
  `agent.ask` reports when the agent starts and every 10 seconds.
- **Cancellation.** `POST /a2a/tasks/<id>/cancel`, the `agentmesh cancel` command, the
  `mesh_cancel` MCP tool, Ctrl-C in `agentmesh ask`, and cancelling a tool call in the harness
  (Esc in Claude Code) all cancel the task on the peer. A queued task never runs; a cancelled
  `agent.ask` stops its agent process. Skills check `skills.cancelled()`.
- **Following a task.** `GET /a2a/tasks/<id>?wait=S&after=N` long-polls for progress; new
  `agentmesh task` command and `mesh_task` MCP tool.
- `docs/REMOTE.md`: pairing peers on other networks over Tailscale, WireGuard or ZeroTier.
- The swarm simulation gains a cancel scenario.

### Changed

- `mesh_ask` returns a task that is still running after `wait_seconds` as `running` with its
  `task_id`, instead of an error, and never re-sends it to another peer.
- A `wait` now covers the whole exchange; the first request could add up to 2 s.

### Compatibility

All additions are optional on the wire. A 0.4 client follows a 0.3 peer by polling and
reports that it can't cancel its tasks; a 0.3 client ignores the new fields.

## 0.3.0

First release on PyPI.

- MCP server (`agentmesh mcp`) with `mesh_status`, `mesh_peers`, `mesh_discover`, `mesh_ask`.
- Agent Skill, and a Claude Code plugin and marketplace.
- MCP Registry entry `io.github.ricardosalcedo/agentmesh`.
- Routing spreads tasks across peers and tries recently failed peers last.
- Slow skills (`agent.ask`, `llm.*`) run on their own worker pool.
- Per-peer rate limits (`rate_limit`, `max_in_flight` in `node.json`).
- Cached peer cards; no reverse-DNS lookup at startup.
- `peers.json` updates are safe across processes.
- Swarm simulation in CI.
