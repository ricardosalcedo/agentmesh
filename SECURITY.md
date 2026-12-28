# Security

## Reporting a vulnerability

Please **do not open a public issue**. Report it privately through
[GitHub security advisories](https://github.com/ricardosalcedo/agentmesh/security/advisories/new).
Include what an attacker can do, and the steps to reproduce it. You'll get a reply
within 7 days.

Supported versions: the latest release on `main`.

## Threat model

A node is a network service that runs code on its owner's behalf, so the question
is always: *who can make my node do what?*

```mermaid
flowchart LR
    anyone["Anyone who can reach the port"] -- "read agent card<br/>send a pairing request" --> node
    peer["Approved peer"] -- "run allowed public skills<br/>poll its own tasks" --> node
    owner["Owner (local files + CLI)"] -- "approve, reject, allow,<br/>configure, add plugins" --> node
    node(("Your node"))
```

| Actor | Can | Cannot |
|---|---|---|
| Anyone on the network | read your agent card (name, URL, skill list); submit a pairing request (max 50 pending) | run skills, see tasks, see your peers |
| Someone on the network path (Wi-Fi, router, ISP) | see that two nodes talk, and how much | read or change the traffic; impersonate a pinned peer; steal tokens |
| Approved peer | run the public skills you allow it; poll *its own* tasks | see other peers' tasks; run non-public or disallowed skills; re-pair while blocked |
| Owner | everything, through local files and the CLI | — |

### Protections

- **Encrypted transport.** Nodes speak TLS 1.3 only; plain HTTP and older TLS versions are refused.
- **Keys are identities.** Every node has its own key pair. Its agent id is derived from the key's
  fingerprint, so no node can claim another node's id.
- **Key pinning, like SSH.** A peer's key is recorded at first contact and checked on every later
  connection, right after the TLS handshake and *before* anything is sent. If a different key
  answers at a peer's address, the call is refused and no token leaves your machine.
- **Out-of-band verification.** `agentmesh fingerprint` prints your key; give it to the other owner
  through a channel you trust, and they pair with `connect <url> --fingerprint <yours>`. A mismatch
  aborts before any request is sent. Without it, first contact is trust-on-first-use, and the CLI says so.
- **Proof of key ownership.** A pairing request names a key; the request only completes when the
  approver calls that key back over TLS. A copied agent card is useless to an impostor.
- **Consent-based pairing.** Discovery and pairing requests grant nothing until the owner approves (or turns on `auto_accept`).
- **One-time invite links.** `agentmesh invite` is the owner approving in advance, once: the
  link carries the owner's key fingerprint and a random 192-bit code. The joining node pins
  that key before sending anything, so an interceptor's key is refused and the code never
  reaches it. The inviting node stores only a SHA-256 hash of the code and accepts it once,
  before it expires (15 minutes by default, at most 7 days) and unless revoked; a request
  refused for any other reason doesn't use it up. The new peer gets only the skills named with
  `--allow`, or the defaults. Treat an unused link like a password: whoever uses it first is
  paired.
- **Per-direction tokens.** On top of TLS, each pairing mints two 256-bit random tokens. Each side mints the token it checks, so a leaked token works in one direction only. Tokens are compared in constant time and only ever sent to a pinned key.
- **Revocation.** `agentmesh reject` blocks the peer and deletes both tokens.
- **Least privilege per peer.** `agentmesh allow <peer> skill1,skill2` restricts what a peer may run.
- **Input validation.** Request bodies are capped at 1 MB and must be JSON objects. Peer URLs must be `https` with a host (`file://`, `http://` and similar are rejected, so a peer can't make your node read local files or downgrade to plaintext).
- **Slow-client protection.** TLS handshakes run on each connection's own thread with a 30-second timeout, so a slow or hostile client cannot stall the node.
- **No error leakage.** Unexpected errors return a generic 500 without a traceback.
- **Bounded input from strangers.** No token is needed to send a pairing request or a LAN announcement, so both are limited:
  - request bodies are at most 1 MB;
  - at most 128 connections are handled at once;
  - each IP address may send 60 connect requests per minute and have 10 pending requests (50 in all; a request with an invite code skips these two limits);
  - agent cards are at most 16 KB, cut down to the fields AgentMesh uses;
  - discovery keeps the 256 most recent nodes.
- **Bounded work.** Skills run on fixed-size worker pools (slow skills such as `agent.ask` and `llm.*` on their own, smaller pool); task history is capped. Each peer is rate-limited (`rate_limit` tasks per minute) and may have at most `max_in_flight` tasks queued or running; over the limit it gets HTTP 429 and its agent fails over to another peer.
- **Audit log.** Every pairing request, approval and task is appended to `~/.agentmesh/audit.log`.
- **File permissions.** The private key (`node.key`), `peers.json`, `node.json` and `invites.json` are written owner-only (mode 600); JSON files are written atomically. Windows has no such mode bits: there the files rely on the access rules of your user folder (`%USERPROFILE%\.agentmesh` is readable only by you and administrators by default), so keep `AGENTMESH_HOME` inside your user folder.

### Risky features (off by default)

| Feature | Risk | Recommendation |
|---|---|---|
| `agent.ask` | a peer can drive your local agent, which may read files or run commands | enable only for peers you trust; restrict with `allow`; run the agent with its own permission controls |
| `llm.*` skills | peers spend your API credits | restrict with `allow`; watch `audit.log` |
| `auto_accept` | anyone who can reach you becomes a peer | use only on a private network, together with a narrow `default_allowed_skills` |
| Plugins in `skills/` | plugin code runs with your full user privileges | only install plugin files you have read |
| `agentmesh mcp --http` | anyone with its URL and token can ask your peers for the allowed skills, through an app you don't run; text the app reads can steer its calls | keep the default `--allow-skills echo,text.stats` until you trust the setup; leave `agent.ask` off the list; without `--tls` it listens on loopback only, in plain HTTP, so keep the tunnel on the same machine; with `--tls` (any address) put it behind a load balancer; over HTTP, callers can't use `mesh_discover` and can only follow or cancel tasks they started; delete `mcp_http.json` (or change `AGENTMESH_MCP_TOKEN`) to change the token |
| `agentmesh mcp --http --oauth` | an app you approve gets an hour-long token, renewed for 30 days, with the same skills as the fixed token; a look-alike page could ask for the endpoint's token | paste the token only on your own endpoint's *Approve* page, at your `--public-url`; wrong tokens there are limited to 10 every 10 minutes; delete `mcp_oauth.json` and `mcp_oauth_clients.json` to sign every app out |

### How pairing stays secure

```mermaid
sequenceDiagram
    participant A as Alice's node
    participant M as Attacker in the middle
    participant B as Bob's node
    Note over A,B: Bob told Alice his fingerprint by phone
    A->>M: TLS handshake to Bob's address
    M-->>A: presents the attacker's key
    Note over A: fingerprint ≠ Bob's: abort,<br/>nothing sent, error shown
    A->>B: TLS handshake (no attacker)
    B-->>A: presents Bob's key
    Note over A: fingerprint matches: pin it,<br/>send pairing request
```

### Known limitations (0.5)

- **Invite links are bearer secrets until used.** Anyone who gets an unused link first is
  paired with the skills it allows. Send it privately, keep `--expires` short, limit
  `--allow`, and revoke links you no longer need. A used link is worthless.
- **Trust on first use.** If you pair without `--fingerprint` or an invite link, an attacker who is already
  intercepting at that exact moment could pin their own key. Compare fingerprints with the owner,
  or use `--fingerprint`, for any peer that matters.
- **Key rotation needs the old key.** `agentmesh rotate-key` replaces the key and peers follow
  it without re-pairing, because the old key signs the change. If `node.key` is lost or
  deleted instead, the node has a new identity and peers refuse it until they `remove` and
  re-pair. Peers that miss a rotation follow it later, from the node's published chain.
- **A stolen `node.key` is a stolen identity.** Protect the home directory; there is no
  passphrase on the key and no revocation. Rotation doesn't help here: whoever holds the old
  key can sign a rotation too, so after a theft, peers must remove the node and re-pair.
- **Binds to all interfaces** (`0.0.0.0`) so LAN peers can reach it. Firewall the port, or set
  `"host": "127.0.0.1"` in `node.json` if only local access or a tunnel is needed, or to a
  VPN address such as a Tailscale IP to listen only there (see [docs/REMOTE.md](docs/REMOTE.md)).
- **Discovery is unauthenticated.** Anyone on the LAN can announce any name; the fingerprint in an
  announcement is a hint. Keys are verified over TLS at connect time.
- **Cancelling is cooperative.** A cancelled `agent.ask` stops its agent process, but a plugin
  skill that never checks `cancelled()` keeps running until it returns (its result is then
  discarded), still using the worker and any API calls it makes.
- **Rate limits are per peer and in memory.** Each peer may send `rate_limit` tasks per minute (default 120, bursts of 20) and have `max_in_flight` tasks queued or running (default 8); both are set in `node.json`. Limits reset when the node restarts, and there is no global limit across peers: many peers together can still keep a node busy, bounded by the worker pools.
- **TLS proxies must pass TLS through** (SNI passthrough / TCP mode). A proxy that terminates TLS
  presents its own key, which pinning will (correctly) reject.

## Upgrading from v0.1

v0.1 sent everything, tokens included, as plain HTTP. On first start, v0.2 creates a key and
moves the node to its key-derived id. Old pairings have no pinned key and stop working:
`agentmesh remove <peer>` and pair again. Treat v0.1 tokens as exposed.

## How the code is kept secure

Every pull request runs (see [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md)):

- **Bandit** and **Ruff's security rules** (static analysis of the Python code)
- **CodeQL** with the `security-extended` queries (also weekly on `main`)
- **pip-audit** (known vulnerabilities in installed dependencies)
- **Dependency review** (blocks pull requests that add vulnerable dependencies)
- **Dependabot** (weekly updates for Python packages and pinned GitHub Actions)
- **An adversarial AI review** by Claude, following [REVIEW.md](REVIEW.md): it reviews each change
  as an attacker would and posts its findings as comments. It runs when a pull request is opened or
  marked ready, and again when the `ai-review` label is added. It can only read code and comment,
  never approves, and skips pull requests from forks. It runs once the repository has an
  `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN` secret. To control cost, it skips changes
  that only touch docs, reviews changes over 800 lines only with the label, starts at most 20
  reviews a day, and runs one review at a time.
- Regression tests for the protections above: interception (key change at a paired address), wrong
  fingerprint on first contact, spoofed ids, plain HTTP and TLS 1.2 refused, bad tokens, unsafe URLs,
  revocation, permissions, private key file mode

GitHub Actions are pinned to full commit SHAs, and workflows run with read-only
permissions by default.
