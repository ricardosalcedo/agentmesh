# AgentMesh protocol `agentmesh/0.2`

JSON over HTTPS (TLS 1.3 only). Every response carries `X-AgentMesh-Protocol: agentmesh/0.2`.
Errors are `{"error": "<message>"}` with a 4xx/5xx status.

## Identity and transport

- Each node has a long-lived key pair (ECDSA P-256) and a self-signed certificate for it.
- **Fingerprint** = lowercase hex SHA-256 of the certificate's DER-encoded SubjectPublicKeyInfo
  (the public key), 64 characters. Shown to people in 16 groups of 4, upper case.
- **Agent id** = `agent-` + the first 20 hex characters of the fingerprint.
- Nodes accept only TLS 1.3. There are no certificate authorities: a client completes the
  handshake, computes the fingerprint of the presented key, and compares it with the pinned
  fingerprint **before sending the request**. On mismatch it must abort without sending anything.
- The first contact with a node (fetching its card) may be trust-on-first-use, or pinned to a
  fingerprint the user obtained out of band. Every later request is pinned.
- A card is valid only if its `fingerprint` equals the TLS key's fingerprint and its `id` is
  derived from it.

## Agent card

`GET /.well-known/agent.json` (no auth)

```json
{
  "protocol": "agentmesh/0.2",
  "id": "agent-3f2a9c1b7d01e4c5a6b7",
  "name": "alice",
  "url": "https://192.168.1.20:7777",
  "fingerprint": "3f2a9c1b7d01e4c5a6b7…(64 hex)",
  "skills": [{"id": "text.stats", "description": "...", "input": {"text": "string"}}]
}
```

## Pairing

Two tokens per pair. `T_A` is minted by A and presented by B when calling A; `T_B` the reverse.

```mermaid
sequenceDiagram
    participant A
    participant B
    A->>B: TLS 1.3 handshake, check B's key (pinned or first use)
    A->>B: GET /.well-known/agent.json
    Note over A: check card matches key, pin B's fingerprint<br/>record B "outgoing", mint T_A
    A->>B: POST /a2a/connect {card: A, token: T_A, note}
    Note over B: record A "pending"
    B-->>A: {"status": "pending"}
    Note over B: owner approves, mint T_B
    B->>A: TLS 1.3 handshake, check A's key == card.fingerprint
    B->>A: POST /a2a/accept {card: B, token: T_B}<br/>Authorization: Bearer T_A, X-Agent-Id: B
    Note over A: verify T_A, record B "connected"
    A-->>B: 200
    Note over B: record A "connected"
```

- `connect` is unauthenticated. A node rejects it with 403 if the id is blocked,
  409 if already connected, 429 if too many requests are pending.
- **Invites.** A connect body may carry `"invite": "<code>"` from an invite link
  (`agentmesh://invite?url=<https url>&fp=<fingerprint>&code=<code>`). The requester must pin
  `fp` when fetching the card and sending the request. After the checks above, the node uses
  up the code; if it is unknown, used, revoked or expired, the reply is 403 and nothing is
  recorded. A valid code makes the node approve at once (the usual call back to
  `/a2a/accept`), with the invite's skills, and the reply carries `"invite_accepted": true`.
  Older nodes ignore the field and leave the request pending.
- Tokens must be at least 32 characters (nodes mint 43-character URL-safe random tokens).
- `card.url` must be an `https` URL with a host; anything else is rejected with 400.
- `card.fingerprint` is required and `card.id` must be derived from it (400 otherwise). An id
  already known with a different key is rejected with 409.
- The requester proves it holds the key when B calls it back on approve: B pins `card.fingerprint`,
  so a request made with someone else's card cannot complete.
- `/a2a/accept` must carry a card whose fingerprint equals the one pinned for that peer.

## Tasks

All task calls carry `Authorization: Bearer <token the callee minted>` and `X-Agent-Id: <caller id>`.
Header names are case-insensitive. A request body is at most 1 MB and must be a JSON object.

`POST /a2a/tasks`

```json
{"skill": "text.stats", "input": {"text": "..."}, "wait": 20}
```

The server holds the request up to `wait` seconds (max 25), then returns the task:

```json
{"id": "9c0e…", "skill": "text.stats", "status": "completed", "result": {"words": 7}}
```

`status` is one of `queued`, `running`, `completed`, `failed` (with `error`) or `cancelled`
(with `error`). A failed or cancelled task also carries `error_code`, a lower_snake_case word
of at most 40 characters: `bad_input`, `skill_failed`, `cancelled`, or a code the skill chose.
A peer can only see and cancel its own tasks.

The server checks `input` against the skill's declared fields (`input` in its agent card)
before it runs anything. Input that doesn't fit gets a task that has already failed, with
`error_code` `bad_input` and an `error` naming what is wrong.

`GET /a2a/tasks/<id>` returns the task. Long tasks also carry `progress`, the skill's latest
status line (at most 200 characters), and `progress_seq`, which goes up by one with each new
line. Two optional query parameters turn the request into a long-poll:

- `wait=S`: hold the request up to `S` seconds (max 25) until something changes;
- `after=N`: return as soon as `progress_seq` passes `N`, or the task ends.

Without `after`, the server waits only for the task to end. Callers follow a task by
repeating `GET /a2a/tasks/<id>?wait=2&after=<last progress_seq>`.

`POST /a2a/tasks/<id>/cancel` (empty body) cancels a task and returns it with status
`cancelled`. A queued task never runs. A running skill is told to stop (built-in
`agent.ask` stops the agent process); if it returns anyway, its result is discarded. A task
that already ended is returned unchanged.

### Compatibility

`progress`, `progress_seq`, the long-poll parameters and the cancel endpoint were added in
AgentMesh 0.4, without changing the protocol identifier: an older node ignores the query
parameters and answers at once, and has no cancel endpoint (404 `not found`). A caller
detects an older peer by the missing `progress_seq` field, polls it at a modest pace, and
reports that it can't cancel.

`error_code` and the input check came after AgentMesh 0.5, also without changing the
protocol identifier. An older node sends no `error_code`; callers treat a failed task without
one as `skill_failed` and a cancelled one as `cancelled`. Callers check the code against the
format above, since it comes from another machine.

| Code | Meaning |
|---|---|
| 400 | malformed body or input |
| 401 | unknown peer id or wrong token |
| 403 | peer not connected/blocked, or not allowed to use this skill |
| 404 | skill not offered, or task not found / not yours, or (on an older node) no cancel endpoint |
| 413 | body larger than 1 MB |

## Key rotation

A node's id comes from its key, so a new key is a new id. A node that replaces its key
(`agentmesh rotate-key`) proves the change with a statement signed by the old key:

```json
{"v": 1, "old_spki": "<base64 DER SubjectPublicKeyInfo of the old key>",
 "new_fingerprint": "<64 hex: SHA-256 of the new key>", "issued": 1767000000,
 "signature": "<base64 ECDSA P-256 / SHA-256 signature>"}
```

The signature covers the other four fields as JSON with sorted keys and no spaces
(`{"issued":…,"new_fingerprint":"…","old_spki":"…","v":1}`). Statements form a chain, oldest
first, at most 32 long; each one after the first must be signed by the key the one before it
named.

To follow a chain from a pinned fingerprint `P`: find the first statement whose `old_spki`
hashes to `P`, then for it and every later one check that `old_spki` hashes to the current
key and the signature verifies; the current key becomes `new_fingerprint`. If the last
statement already names `P`, there is nothing to do. Anything else is refused. On success,
move the peer's record to `agent-` + the first 20 hex characters of the new fingerprint,
keeping its tokens and permissions.

`POST /a2a/rotate` with `{"chain": [...]}` and the usual task headers (the caller's old id
and token). The node follows the chain from the key it pinned for that peer and returns
`{"id", "fingerprint"}`; 400 if the chain doesn't check out. Sending it again is harmless.

`GET /.well-known/agentmesh-rotation` returns `{"chain": [...]}`, or 404 if the node never
rotated. It is public: the chain is self-verifying. A caller whose pinned key no longer
matches fetches it and re-pins only if the chain verifies from the pinned key **and** ends
at the key the node just presented over TLS; otherwise it reports the key change as before.

## LAN discovery

Nodes send `{"protocol", "id", "name", "url", "fingerprint"}` as a UDP datagram to multicast
`239.255.77.77:47777` every 5 s with TTL 1. Announcements are unauthenticated: discovery grants nothing
and its fingerprint is only a hint. Keys are verified over TLS when connecting.
