#!/bin/sh
# Runs the node (peers, port 7777) and the MCP HTTP endpoint (TLS, port 7780) side by side.
# The node's key and peers live in $AGENTMESH_HOME, an EFS volume, so they survive restarts.
# AGENTMESH_MCP_TOKEN comes from Secrets Manager (see main.tf); it is never written to disk.
set -eu

: "${AGENTMESH_NAME:=cloud}"
: "${AGENTMESH_ALLOW_SKILLS:=echo,text.stats}"

if [ -n "${AGENTMESH_PUBLIC_URL:-}" ]; then
  agentmesh init --name "$AGENTMESH_NAME" --manual-accept --public-url "$AGENTMESH_PUBLIC_URL"
else
  agentmesh init --name "$AGENTMESH_NAME" --manual-accept
fi

agentmesh serve &
node=$!
# AGENTMESH_MCP_OAUTH=1 adds OAuth sign-in; AGENTMESH_MCP_PUBLIC_URL tells apps where to sign in.
agentmesh mcp --http --tls --host 0.0.0.0 --port 7780 --allow-skills "$AGENTMESH_ALLOW_SKILLS" ${AGENTMESH_MCP_OAUTH:+--oauth} &
endpoint=$!

trap 'kill "$node" "$endpoint" 2>/dev/null || true' TERM INT
# If either one stops, stop the other too, so ECS restarts the task.
while kill -0 "$node" 2>/dev/null && kill -0 "$endpoint" 2>/dev/null; do
  sleep 5
done
kill "$node" "$endpoint" 2>/dev/null || true
exit 1
