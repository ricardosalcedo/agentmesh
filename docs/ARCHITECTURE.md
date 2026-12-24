# Architecture

AgentMesh is a set of equal nodes. There is no central server: every install is
both a **server** (it offers skills to approved peers) and a **client** (it asks
peers to run skills). This page explains how the pieces fit together.

## System overview

```mermaid
flowchart LR
    subgraph local["Your machine"]
        agent["Your agent<br/>(Claude Code, scripts…)"]
        cli["agentmesh CLI"]
        mcp["MCP server<br/>agentmesh mcp"]
        node["Node<br/>agentmesh serve"]
        store[("~/.agentmesh<br/>node.key · peers.json<br/>audit.log · skills/")]
        skillsA["Skills<br/>echo · text.stats · llm.*<br/>agent.ask · plugins"]
    end

    subgraph remote["A peer's machine"]
        nodeB["Node"]
        skillsB["Skills"]
    end

    agent -- "mesh_peers / mesh_ask" --> mcp
    mcp --> store
    cli --> store
    node --> store
    node --> skillsA
    mcp -- "TLS 1.3, pinned key" --> nodeB
    cli -- "TLS 1.3, pinned key" --> nodeB
    nodeB -- "TLS 1.3, pinned key" --> node
    nodeB --> skillsB
    node <-. "UDP multicast<br/>announcements" .-> nodeB
```

The node process (`serve`) only *answers* requests. Outgoing requests are made by
whoever needs them, the CLI or the MCP server, reading the same `peers.json`. So
you can ask the mesh for help even when your own node isn't running.

## Modules

```mermaid
flowchart TD
    cli["cli.py<br/>commands"] --> client
    cli --> server
    mcp["mcp.py<br/>MCP stdio server"] --> client
    server["server.py<br/>HTTP node, auth, tasks"] --> client
    server --> discovery["discovery.py<br/>LAN multicast"]
    server --> skills
    client["client.py<br/>pairing, routing, HTTP"] --> skills["skills.py<br/>registry + built-ins"]
    client --> config
    server --> config
    discovery --> config["config.py<br/>settings, peer store, URL checks"]
```

| Module | Responsibility |
|---|---|
| `config.py` | Node identity and settings, the peer store (atomic, owner-only JSON files), URL validation |
| `skills.py` | Skill registry, `@skill` decorator, plugin loading, built-in and LLM skills |
| `client.py` | Every outgoing call: agent cards, pairing, sending tasks, routing to peers |
| `server.py` | The HTTP node: authentication, pairing endpoints, task execution, audit log |
| `discovery.py` | Announcing and hearing nodes on the LAN |
| `mcp.py` | Exposes `mesh_peers` / `mesh_ask` to any MCP client |
| `cli.py` | The `agentmesh` command |

## Pairing

Pairing needs consent on the receiving side. Every arrow below is a TLS 1.3
connection whose key is checked against the pinned fingerprint before anything
is sent. Each direction also gets its own token, minted by the side that will
*check* it.

```mermaid
sequenceDiagram
    autonumber
    actor Bob as Bob (owner)
    participant A as Alice's node
    participant B as Bob's node

    A->>B: GET /.well-known/agent.json (TLS)
    B-->>A: agent card
    Note over A: card must match B's TLS key<br/>with --fingerprint: must match it too<br/>pin B's key, record "outgoing"<br/>mint T_A (B will present it)
    A->>B: POST /a2a/connect {card, token: T_A, note}
    Note over B: validate URL, token, and that<br/>A's id is derived from A's key<br/>record A as "pending"
    B-->>A: {"status": "pending"}
    Bob->>B: agentmesh approve <A>
    Note over B: mint T_B (A will present it)
    Note over B: connect to A, require A's key<br/>(proves A holds it)
    B->>A: POST /a2a/accept {card, token: T_B}<br/>Authorization: Bearer T_A
    Note over A: verify T_A, record B "connected"
    A-->>B: {"status": "connected"}
    Note over B: record A "connected"
```

With `auto_accept` on, step 8 happens immediately, without the owner.

### Peer states

```mermaid
stateDiagram-v2
    [*] --> outgoing: we send connect
    [*] --> pending: they send connect
    outgoing --> connected: they approve (accept)
    pending --> connected: we approve
    pending --> blocked: reject
    connected --> blocked: reject (tokens revoked)
    blocked --> [*]: remove
    connected --> [*]: remove
    outgoing --> [*]: remove
```

A blocked peer cannot send a new pairing request. `remove` forgets the peer
completely, so it could ask again.

## Running a task

```mermaid
sequenceDiagram
    autonumber
    participant C as Caller (CLI / MCP)
    participant N as Peer node
    participant P as Worker pool
    participant S as Skill

    C->>N: TLS 1.3 handshake
    Note over C: key ≠ pinned fingerprint? abort, send nothing
    C->>N: POST /a2a/tasks {skill, input, wait}
    Note over N: authenticate (id + token, constant-time)<br/>check skill exists, is public, is allowed
    N->>P: submit
    P->>S: handler(input)
    alt finishes within "wait" (max 25 s)
        S-->>P: result
        N-->>C: {status: completed, result}
    else still running
        N-->>C: {status: running, id, progress_seq}
        loop until done, cancelled or the caller's deadline
            C->>N: GET /a2a/tasks/{id}?wait=2&after={progress_seq}
            Note over N: held until the skill reports progress or ends
            S-->>N: progress("step 3 of 10")
            N-->>C: {status, progress, progress_seq, result?}
        end
    end
    opt caller cancels (Ctrl-C, mesh_cancel, Esc in the harness)
        C->>N: POST /a2a/tasks/{id}/cancel
        N-->>C: {status: cancelled}
        Note over S: skills.cancelled() turns true;<br/>agent.ask stops the agent process
    end
```

Skills run on bounded thread pools (4 workers, plus 2 for slow skills such as models and
agents), so a burst of requests queues instead of exhausting the machine. Following a task
is a long-poll rather than a stream: each request returns as soon as the skill reports
progress or ends, works through the same pinned, authenticated JSON calls as everything
else, and lets a cancel take effect within about 2 seconds. A failing skill becomes a
`failed` task with an error message, and never a server error.

## Routing

When you don't name a peer, the caller picks one:

```mermaid
flowchart TD
    start(["ask skill X"]) --> named{"--peer given?"}
    named -- yes --> one["send to that peer"] --> done(["return its result, even if failed"])
    named -- no --> refresh["refresh agent cards of connected peers"]
    refresh --> filter["peers whose card lists skill X"]
    filter --> any{"any?"}
    any -- no --> err(["error: no connected peer offers X"])
    any -- yes --> loop["try next candidate"]
    loop --> ok{"completed?"}
    ok -- yes --> win(["return result"])
    ok -- no --> more{"more candidates?"}
    more -- yes --> loop
    more -- no --> fail(["error: all candidates failed"])
```

## Discovery

Every 5 seconds a node sends `{protocol, id, name, url}` to multicast group
`239.255.77.77:47777`, with TTL 1 so it never leaves the local network. Nodes
record what they hear in `discovered.json` for 60 seconds. Discovery is a
convenience: it grants no access, and pairing still needs consent.

## State on disk

| File | Contents | Written by |
|---|---|---|
| `node.key` / `node.crt` | the node's private key (mode 600) and self-signed certificate: its identity | first run |
| `node.json` | id (derived from the key), name, port, public URL, auto-accept, agent command | `init` |
| `peers.json` | every peer, its status, tokens and allowed skills (mode 600) | CLI, MCP, node |
| `discovered.json` | nodes heard on the LAN recently | node, `discover` |
| `audit.log` | one JSON line per pairing request, approval and task | node |
| `skills/*.py` | your plugin skills | you |

Files are written atomically (write to a temp file, then rename), so a crash never
leaves a half-written peer list.

## Design decisions

- **One dependency.** Standard library plus `cryptography`, used only to create the
  node's key and certificate. LLM support is an optional extra.
- **TLS 1.3 with pinned keys instead of certificate authorities.** There is no central
  party to trust or to compromise: each node is its own authority, like SSH hosts.
- **Plain JSON over HTTPS.** Easy to debug (`curl -k`), and easy to reimplement in
  another language (see [PROTOCOL.md](PROTOCOL.md)).
- **Consent over convenience.** Discovery is automatic; trust is not.
- **Owner's resources, owner's rules.** Skills run on the serving node with its
  credentials, so its owner decides who may use which skills.

## Known limits (0.4)

- First contact without `--fingerprint` is trust-on-first-use (see [SECURITY.md](../SECURITY.md)).
- Key rotation needs the old key: a lost or stolen key still means removing the node and re-pairing.
- Tasks are kept in memory: restarting a node forgets unfinished tasks.
- Cancelling is cooperative: a skill that never checks `cancelled()` runs to the end.
- `peers.json` is rewritten on every change, which is fine for hundreds of
  peers but not for tens of thousands.
- Discovery is LAN-only. Peers on other networks pair over a VPN such as Tailscale
  (see [REMOTE.md](REMOTE.md)).
