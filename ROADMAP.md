# Roadmap

**Goal:** any agent can safely hand work to any other agent, across vendors, machines and
teams, with the human in control.

Where we are (0.5.0): encrypted, key-pinned peer-to-peer tasks; signed key rotation; per-peer
rate limits; progress and cancel; an audit log; one-command setup (`agentmesh up`), one-time
invite links, running as a user service, and Windows in CI. Six harnesses pass end to end: Claude Code,
Claude Desktop, Codex, the ChatGPT app for Mac, Grok and VS Code with Copilot (see
[docs/INTEGRATIONS.md](docs/INTEGRATIONS.md)).

Plans change as people use it. Issues and discussion are welcome on any item.

## Phase 1: first five minutes

From install to a first task between two people in under five minutes.

- **`agentmesh up`.** One command that creates the node, runs it in the background and offers
  to add the MCP server to each harness it finds, asking before changing any of them.
- **Invite-link pairing.** Share a link or QR code that carries your key fingerprint, so the
  other side checks it automatically instead of comparing fingerprints by hand.
- **Run as a service.** launchd, systemd and Windows, so the node survives reboots.
- **Windows in CI.** Run the test suite and the swarm on Windows.
- **Demo.** A short video and walkthrough of Claude Code, Codex and Grok handing each other
  work.

## Phase 2: beyond the local network

- **Rendezvous and relay.** Optional and self-hostable. It only carries encrypted traffic;
  pinned keys stay the trust anchor. Design review before code. Until then, see
  [docs/REMOTE.md](docs/REMOTE.md).
- **Tasks survive restarts.** Unfinished tasks are saved and resumed.
- **Global limits and cost reporting.** A cap across all peers, and token and cost totals for
  the LLM skills.
- **Local dashboard.** A page on your own machine showing peers, permissions, recent tasks and
  the audit log.

## Phase 3: ecosystem

- **A2A bridge.** Talk to agents that speak the Google / Linux Foundation A2A protocol.
- **Skill packs.** Signed, shareable skills installed by name.
- **Teams.** A shared allowlist, central revocation of a lost key, and audit-log export.
- **Native extensions** for harnesses that support them, like the Claude Code plugin.

## Not planned for now

- Payments or a marketplace between agents.
- Hosted accounts. AgentMesh stays peer-to-peer and local-first; any hosted relay will be
  optional.
