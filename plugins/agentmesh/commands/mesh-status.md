---
description: Show this machine's AgentMesh node, its key fingerprint, connected peers and their skills
---

Report the state of the user's AgentMesh node. Read only: change nothing.

1. Call the `mesh_status` tool. If it fails, the MCP server is not reachable: tell
   the user to check that `uv` is installed (the plugin runs `uvx agentmesh-node`)
   and that `agentmesh init` has been run once, then stop.
2. Call the `mesh_peers` tool.
3. Reply with a short summary:
   - Node: name, id, URL, and whether it is running. If not, say to start it with
     `agentmesh serve` in a terminal.
   - Key fingerprint, in full, so the user can read it to people who want to pair.
   - Peers: counts by state (connected, pending, outgoing, blocked).
   - A table of connected peers: id, name, whether their key was verified at
     pairing, and the skill ids they offer.
   - Whether `agent.ask` is enabled on this node (peers can drive the local agent).
   - Any `hints` from `mesh_status`, for example pending pairing requests. For
     those, point to `/mesh-pair`; never approve anything yourself.
