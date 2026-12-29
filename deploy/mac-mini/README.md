# AgentMesh on a Mac at home, behind a Cloudflare Tunnel

`setup.sh` runs the MCP endpoint (`agentmesh mcp --http --oauth`) on an always-on Mac, such
as a Mac mini, and puts it on the internet through a
[Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/).
Apps that connect by URL, like Claude on your phone and ChatGPT and Grok on the web, can then
use your mesh. It costs nothing to host, and skills that need your files or your local agent
run on the same machine.

```text
apps --HTTPS--> Cloudflare --tunnel (outbound from the Mac)--> cloudflared --> 127.0.0.1:7780  agentmesh mcp --http --oauth
```

- **No open ports.** `cloudflared` connects out to Cloudflare; nothing listens on your
  network. The endpoint listens on 127.0.0.1 only.
- **OAuth on, token kept.** ChatGPT and Grok sign in with OAuth, and you approve each one by
  pasting the endpoint's token on its Approve page. Claude can use OAuth or send the token as
  a header. The token stays in AgentMesh's folder, owner-only.
- **Test skills only.** Callers may ask for `echo` and `text.stats` unless you pass
  `--allow-skills`.
- **Starts on its own.** Two launchd agents for your user (no sudo) start both at login and
  restart them if they crash. The node itself runs as `agentmesh service`.

## You need

- A domain whose DNS is on Cloudflare, and a hostname for the endpoint, e.g.
  `mesh.example.com`. The script adds a CNAME for it, and stops if that name already points
  somewhere else.
- `agentmesh` on your PATH, in a version with `mcp --http --oauth`: until the next release,
  install it from this repository (`pipx install --force .` from its root), since the
  version on PyPI doesn't have it yet. And `cloudflared` (`brew install cloudflared`).
- The Mac set to log in automatically after a restart (System Settings, Users & Groups),
  and not to sleep (Energy: *Prevent automatic sleeping when the display is off*). launchd
  agents run in your login session, so they stop at the login screen.

## Set up

```bash
cd deploy/mac-mini
./setup.sh mesh.example.com
```

The first run opens a browser to log in to Cloudflare and pick the zone. It then creates
the tunnel, adds the CNAME, starts both agents and waits until
`https://mesh.example.com/healthz` answers. Run it again to change the skills or after an
update; it replaces its own files only.

```bash
./setup.sh mesh.example.com --allow-skills echo,text.stats,llm.summarize
```

Then add the connector, with the URL `https://mesh.example.com/mcp`:

- **Claude** (claude.ai or Claude Desktop, *Add custom connector*): OAuth, or *No sign in*
  with the header `Authorization: Bearer <token>`. It then works in the phone apps too.
- **ChatGPT** (chatgpt.com, developer mode): OAuth. ChatGPT registers itself.
- **Grok** (grok.com, *Connectors*, *New Connector*, *Custom*): OAuth with a client ID from
  `agentmesh mcp --add-oauth-client https://grok.com/connectors-oauth-exchange-code/ --oauth-client-name Grok`.
  xAI hasn't documented this; see [OAuth sign-in](../../docs/INTEGRATIONS.md#oauth-sign-in-chatgpt-grok).

On each app's Approve page, paste the token from `agentmesh mcp --show-token`.

## Logs, and taking it down

- Logs: `~/Library/Logs/agentmesh-mcp.log` and `~/Library/Logs/agentmesh-tunnel.log`.
- `./setup.sh --uninstall` stops and removes both agents. The tunnel and its CNAME stay in
  Cloudflare until you run `cloudflared tunnel delete agentmesh` and delete the record.
- To sign every app out, delete `mcp_oauth.json` and `mcp_oauth_clients.json` from
  AgentMesh's folder and run the script again.
