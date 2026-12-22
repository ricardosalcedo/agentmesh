# AgentMesh protocol `agentmesh/0.1`

JSON over HTTP. Every response carries `X-AgentMesh-Protocol: agentmesh/0.1`.
Errors are `{"error": "<message>"}` with a 4xx/5xx status.

## Agent card

`GET /.well-known/agent.json` (no auth)

```json
{
  "protocol": "agentmesh/0.1",
  "id": "agent-3f2a9c1b7d01",
  "name": "alice",
  "url": "http://192.168.1.20:7777",
  "skills": [{"id": "text.stats", "description": "...", "input": {"text": "string"}}]
}
```

## Pairing

Two tokens per pair. `T_A` is minted by A and presented by B when calling A; `T_B` the reverse.

```
A                                                  B
|-- GET /.well-known/agent.json ------------------>|
|   (A records B as "outgoing", mints T_A)          |
|-- POST /a2a/connect {card: A, token: T_A, note} ->|  B records A as "pending"
|<------------------------- {"status": "pending"} -|
|                       ... B's owner approves ...  |
|<- POST /a2a/accept {card: B, token: T_B} ---------|  Authorization: Bearer T_A
|   A verifies T_A, records B "connected"           |  X-Agent-Id: B
|-------------------------------------------- 200 ->|  B records A "connected"
```

- `connect` is unauthenticated. A node rejects it with 403 if the id is blocked,
  409 if already connected, 429 if too many requests are pending.
- Tokens are ≥32 chars of URL-safe randomness.

## Tasks

All task calls carry `Authorization: Bearer <token the callee minted>` and `X-Agent-Id: <caller id>`.

`POST /a2a/tasks`

```json
{"skill": "text.stats", "input": {"text": "..."}, "wait": 20}
```

The server holds the request up to `wait` seconds (max 25), then returns the task:

```json
{"id": "9c0e…", "skill": "text.stats", "status": "completed", "result": {"words": 7}}
```

`status` is one of `queued`, `running`, `completed`, `failed` (with `error`).
Poll unfinished tasks with `GET /a2a/tasks/<id>`; a peer can only see its own tasks.

| Code | Meaning |
|---|---|
| 401 | unknown peer id or wrong token |
| 403 | peer not connected/blocked, or not allowed to use this skill |
| 404 | skill not offered |

## LAN discovery

Nodes send `{"protocol", "id", "name", "url"}` as a UDP datagram to multicast
`239.255.77.77:47777` every 5 s with TTL 1. Discovery grants nothing; it only
saves you typing URLs.
