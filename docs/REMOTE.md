# Peers on other networks

Discovery only finds nodes on your local network, but pairing and tasks work over any
network where the two machines can reach each other. The simplest way to get there is a
private overlay network such as [Tailscale](https://tailscale.com), WireGuard or ZeroTier.
No AgentMesh code or setting is specific to them.

This works because AgentMesh trusts **keys, not addresses**. Every connection is checked
against the peer's pinned key fingerprint, never against a hostname or certificate
authority, so a peer can be reached by an overlay IP address, a MagicDNS name or anything
else that routes to it.

## What the network must allow

- **Both directions.** The node that approves a pairing calls the requester back, and
  either side may later send tasks. Each node must be able to reach the other's URL.
- **TLS passed through untouched.** Anything that terminates TLS in between (an HTTPS
  proxy, a load balancer, `tailscale serve` or Funnel in HTTPS mode) presents its own key,
  which pinning correctly rejects. Plain IP routing, as on a tailnet, is what you want.
- **One TCP port**, 7777 by default.

## With Tailscale

Both machines join the same tailnet (or one owner shares their machine with the other's
tailnet). Then, on **each** machine:

1. Find its tailnet address:

   ```bash
   tailscale ip -4
   ```

   This prints an address like `100.101.102.103`. A MagicDNS name such as
   `laptop.tail1234.ts.net` works too.

2. Tell AgentMesh to advertise that address to peers:

   ```bash
   agentmesh init --name laptop --public-url https://100.101.102.103:7777
   ```

3. Optionally, listen only on the tailnet, so the node isn't reachable on the local
   network or any other interface. In `node.json` (in `~/.agentmesh`, or
   `$AGENTMESH_HOME`), set:

   ```json
   "host": "100.101.102.103",
   "discovery": false
   ```

   Discovery uses LAN multicast, which doesn't cross a tailnet, so it has nothing to do
   there.

4. Start the node:

   ```bash
   agentmesh serve
   ```

Then pair as usual, **with the fingerprint**. Exchange fingerprints over a channel you
already trust (in person, a call, a signed message):

```bash
agentmesh fingerprint
```

The machine requesting the pairing runs:

```bash
agentmesh connect https://100.101.102.103:7777 --fingerprint <their fingerprint>
```

and the other machine's owner approves it:

```bash
agentmesh requests
agentmesh approve <id>
```

From then on, `mesh_ask` and `agentmesh ask` reach that peer like any other.

### Restrict who can reach the port

A tailnet is private, but by default every device on it can reach every other one. Only
paired peers can run tasks, but anyone on the tailnet can still send pairing requests
and fetch your agent card. To limit that, allow the AgentMesh port only between the
machines that should pair, in your tailnet's
[access controls](https://tailscale.com/kb/1018/acls). For example:

```json
{
  "grants": [
    { "src": ["tag:agentmesh"], "dst": ["tag:agentmesh"], "ip": ["tcp:7777"] }
  ]
}
```

and never combine a tailnet node with `auto_accept`, unless every device on the tailnet
should become a peer.

## With WireGuard, ZeroTier or another VPN

The steps are the same: use the machine's address on that network in `--public-url`,
optionally bind `host` to it, turn discovery off, and pair with `--fingerprint`. Make
sure the VPN's firewall allows the port in both directions.

## Without an overlay network

Opening the port to the internet with port forwarding works, since every connection is
TLS 1.3 with a pinned key and every task needs a token. It does expose the node to anyone
who finds the port: they can't run tasks, but they can send pairing requests and fetch
your agent card. If you do it, keep `auto_accept` off, pair only with `--fingerprint`,
and narrow `default_allowed_skills`. See [SECURITY.md](../SECURITY.md).

A rendezvous server with NAT traversal, so peers can find each other across the internet
without a VPN or open ports, is on the roadmap.
