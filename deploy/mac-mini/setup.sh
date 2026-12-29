#!/bin/bash
# Run AgentMesh's MCP endpoint on this Mac behind a Cloudflare Tunnel, so apps that connect by URL
# (Claude on your phone, ChatGPT and Grok on the web) can reach it. See README.md.
#
#   ./setup.sh mesh.example.com              # set up, or update; safe to run again
#   ./setup.sh mesh.example.com --allow-skills echo,text.stats,llm.summarize
#   ./setup.sh --uninstall                   # stop and remove what this script added
#
# It adds two launchd agents for your user (no sudo): the endpoint, `agentmesh mcp --http --oauth`
# on 127.0.0.1:7780, and `cloudflared tunnel run`. Both start at login and restart if they crash.
# The endpoint's token stays in AgentMesh's folder (owner-only); nothing here writes it anywhere else.
set -euo pipefail

LABEL_MCP="io.github.ricardosalcedo.agentmesh.mcp"
LABEL_TUNNEL="io.github.ricardosalcedo.agentmesh.tunnel"
AGENTS="$HOME/Library/LaunchAgents"
LOGS="$HOME/Library/Logs"
PORT=7780
TUNNEL_NAME="agentmesh"
ALLOW_SKILLS="echo,text.stats"
HOST=""
UNINSTALL=0

die() { echo "setup.sh: $*" >&2; exit 1; }
say() { echo "==> $*"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --uninstall) UNINSTALL=1 ;;
    --allow-skills) [ $# -ge 2 ] || die "--allow-skills needs a value"; ALLOW_SKILLS="$2"; shift ;;
    --tunnel-name) [ $# -ge 2 ] || die "--tunnel-name needs a value"; TUNNEL_NAME="$2"; shift ;;
    -h|--help) sed -n 2,11p "$0"; exit 0 ;;
    -*) die "unknown option $1 (see --help)" ;;
    *) [ -z "$HOST" ] || die "give one hostname"; HOST="$1" ;;
  esac
  shift
done

[ "$(uname -s)" = "Darwin" ] || die "this script is for macOS; on Linux, see docs/INTEGRATIONS.md"
DOMAIN="gui/$(id -u)"

unload() { launchctl bootout "$DOMAIN/$1" 2>/dev/null || true; }

if [ "$UNINSTALL" = 1 ]; then
  for label in "$LABEL_TUNNEL" "$LABEL_MCP"; do
    unload "$label"
    rm -f "$AGENTS/$label.plist"
  done
  say "Stopped and removed the endpoint and tunnel agents."
  echo "The tunnel and its DNS record are still in Cloudflare. To remove them too:"
  echo "  cloudflared tunnel delete $TUNNEL_NAME    # then delete the CNAME in the Cloudflare dashboard"
  exit 0
fi

[ -n "$HOST" ] || die "give the hostname apps will use, e.g. ./setup.sh mesh.example.com"
echo "$HOST" | grep -Eq '^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}$' \
  || die "$HOST doesn't look like a hostname (lower case, like mesh.example.com)"
echo "$TUNNEL_NAME" | grep -Eq '^[A-Za-z0-9_-]+$' || die "--tunnel-name: letters, digits, - and _ only"
echo "$ALLOW_SKILLS" | grep -Eq '^[A-Za-z0-9_.-]+(,[A-Za-z0-9_.-]+)*$' || die "--allow-skills: comma-separated skill ids"
case ",$ALLOW_SKILLS," in
  *,agent.ask,*) echo "Note: agent.ask lets anyone with access drive the agent on this Mac. Keep it off until you trust the setup." >&2 ;;
esac

AGENTMESH="$(command -v agentmesh || true)"
CLOUDFLARED="$(command -v cloudflared || true)"
[ -n "$AGENTMESH" ] || die "agentmesh isn't on your PATH: see You need in README.md"
"$AGENTMESH" mcp --help 2>/dev/null | grep -q -- "--oauth" \
  || die "this agentmesh has no mcp --oauth yet: install it from this repository (pipx install --force .)"
[ -n "$CLOUDFLARED" ] || die "cloudflared isn't installed: brew install cloudflared"
command -v python3 >/dev/null || die "python3 is needed to read cloudflared's output"

# 1. The node, as a user service (agentmesh service), if it isn't one already.
if "$AGENTMESH" service status 2>/dev/null | grep -qi "not installed"; then
  say "Installing the AgentMesh node as a service"
  "$AGENTMESH" service install
fi

# 2. The tunnel: log in once, create it once, point the hostname at it.
if [ ! -f "$HOME/.cloudflared/cert.pem" ]; then
  say "Log in to Cloudflare in the browser window that opens, and pick the zone for $HOST"
  "$CLOUDFLARED" tunnel login
fi
tunnel_id() {
  "$CLOUDFLARED" tunnel list --output json --name "$TUNNEL_NAME" 2>/dev/null \
    | python3 -I -c 'import json,sys; t=json.load(sys.stdin) or []; print(t[0]["id"] if t else "")'
}
TUNNEL_ID="$(tunnel_id)"
if [ -z "$TUNNEL_ID" ]; then
  say "Creating the tunnel $TUNNEL_NAME"
  "$CLOUDFLARED" tunnel create "$TUNNEL_NAME" >/dev/null
  TUNNEL_ID="$(tunnel_id)"
fi
[ -n "$TUNNEL_ID" ] || die "couldn't find the tunnel $TUNNEL_NAME after creating it"
CREDENTIALS="$HOME/.cloudflared/$TUNNEL_ID.json"
[ -f "$CREDENTIALS" ] || die "the tunnel's credentials aren't in $CREDENTIALS (was it made on another machine?)"

say "Pointing $HOST at the tunnel (a CNAME in your Cloudflare zone)"
# No --overwrite-dns: if $HOST already points somewhere else, this stops rather than replace it.
"$CLOUDFLARED" tunnel route dns "$TUNNEL_NAME" "$HOST"

CONFIG="$HOME/.cloudflared/$TUNNEL_NAME.yml"
cat > "$CONFIG" <<YAML
# Written by AgentMesh's deploy/mac-mini/setup.sh
tunnel: $TUNNEL_ID
credentials-file: $CREDENTIALS
ingress:
  - hostname: $HOST
    service: http://127.0.0.1:$PORT
  - service: http_status:404
YAML

# 3. The two launchd agents.
xml() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }
plist() {  # label, log file, then the command and its arguments
  local label="$1" log="$2"; shift 2
  local args="" a
  for a in "$@"; do args="$args    <string>$(xml "$a")</string>
"; done
  cat <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key>
  <array>
$args  </array>
  <key>EnvironmentVariables</key>
  <dict><key>PYTHONUNBUFFERED</key><string>1</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$(xml "$log")</string>
  <key>StandardErrorPath</key><string>$(xml "$log")</string>
</dict>
</plist>
PLIST
}

mkdir -p "$AGENTS" "$LOGS"
plist "$LABEL_MCP" "$LOGS/agentmesh-mcp.log" \
  "$AGENTMESH" mcp --http --oauth --public-url "https://$HOST" --port "$PORT" --allow-skills "$ALLOW_SKILLS" \
  > "$AGENTS/$LABEL_MCP.plist"
plist "$LABEL_TUNNEL" "$LOGS/agentmesh-tunnel.log" \
  "$CLOUDFLARED" --no-autoupdate --config "$CONFIG" tunnel run "$TUNNEL_NAME" \
  > "$AGENTS/$LABEL_TUNNEL.plist"
plutil -lint "$AGENTS/$LABEL_MCP.plist" "$AGENTS/$LABEL_TUNNEL.plist" >/dev/null

for label in "$LABEL_MCP" "$LABEL_TUNNEL"; do
  unload "$label"
  launchctl bootstrap "$DOMAIN" "$AGENTS/$label.plist"
done

# 4. Check it end to end.
say "Waiting for https://$HOST/healthz"
ok=0
for _ in $(seq 1 30); do
  if curl -fsS --max-time 5 "https://$HOST/healthz" 2>/dev/null | grep -q '"ok"'; then ok=1; break; fi
  sleep 2
done
if [ "$ok" != 1 ]; then
  echo "The endpoint didn't answer yet. DNS can take a minute; the logs are" >&2
  echo "  $LOGS/agentmesh-mcp.log and $LOGS/agentmesh-tunnel.log" >&2
  exit 1
fi

cat <<DONE

AgentMesh is reachable at https://$HOST/mcp (skills callers may ask for: $ALLOW_SKILLS).

Next, add it to your apps:
  Claude (claude.ai > Settings > Connectors > Add custom connector), URL https://$HOST/mcp:
      choose OAuth, or "No sign in" with the header  Authorization: Bearer <token>
  ChatGPT (chatgpt.com, developer mode > Create connector), URL https://$HOST/mcp, OAuth
  Grok (grok.com > Connectors > New Connector > Custom), URL https://$HOST/mcp, with a client ID from:
      $AGENTMESH mcp --add-oauth-client https://grok.com/connectors-oauth-exchange-code/ --oauth-client-name Grok

When an app opens the Approve page, paste the endpoint's token. Print it with:
  $AGENTMESH mcp --show-token
DONE
