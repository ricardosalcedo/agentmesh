# AgentMesh on AWS (optional)

A Terraform template that runs an AgentMesh node and its MCP HTTP endpoint on AWS Fargate,
for apps that call MCP servers by URL (Claude on the web and on phones, for example). It is
one way to host the endpoint; a machine at home with a tunnel
([docs/INTEGRATIONS.md](../../docs/INTEGRATIONS.md#apps-that-connect-by-url-claude-on-your-phone-chatgpt-and-grok-on-the-web))
does the same for free.

```text
apps (Claude, ...) --HTTPS--> Application Load Balancer --TLS 1.3--> Fargate task :7780  agentmesh mcp --http --tls
your other nodes   --TLS (pinned key)--> Network Load Balancer ----> Fargate task :7777  agentmesh serve
```

- **TLS end to end.** The ALB ends public HTTPS with your ACM certificate and connects to the
  task over TLS 1.3, which the task serves with the node's own key. No plain HTTP anywhere.
- **The token** is in Secrets Manager. You set its value with the AWS CLI, so it never
  appears in Terraform's state. The task gets it as `AGENTMESH_MCP_TOKEN`.
- **The node's key and peers** are on an encrypted EFS volume, so they survive restarts.
- **Logs** go to CloudWatch Logs (`/ecs/agentmesh`, kept 30 days). Request bodies and the
  token are never logged.
- **Callers may only ask for `echo` and `text.stats`** unless you change `allow_skills`.

## What it can't do

**The cloud node has no files of yours and no local agent.** Skills that work on your
files or run your agent, such as `agent.ask` with Claude Code or Codex, run on a machine
you own, like a Mac mini at home. That machine joins as a second node, and the cloud node
passes tasks on to it. The cloud node can only reach it if its port (7777) is reachable from
AWS, through port forwarding on your router with `--public-url`, or a VPN. See
[docs/REMOTE.md](../../docs/REMOTE.md). Every connection still checks the pinned key and the
token.

## Cost

A rough estimate for us-east-1 with the defaults (0.25 vCPU, 0.5 GB, ARM, one task), on
AWS's list prices as of December 2026. It is before taxes, and free tier credits are not
counted.

| Item | How it's billed | Per month |
|---|---|---|
| Fargate task | $0.0324 per vCPU-hour, $0.00356 per GB-hour (ARM) | about $7.20 |
| Application Load Balancer | $0.0225 per hour, plus $0.008 per LCU-hour (light use) | about $17 |
| Network Load Balancer (peer port) | $0.0225 per hour, plus $0.006 per NLCU-hour (light use) | about $17 |
| Public IPv4 addresses | $0.005 per hour each: 2 for the ALB, 2 for the NLB, 1 for the task | about $18 |
| Secrets Manager | $0.40 per secret | $0.40 |
| CloudWatch Logs, EFS, ECR | a few MB stored and logged | under $1 |
| **Total** | | **about $60** |

With `enable_peer_port = false` it's about $37, but the node can't be paired: pairing needs
the other node to call this one back. Check the
[AWS Pricing Calculator](https://calculator.aws/) for your region before you deploy.

## Deploy

You need Terraform 1.6+, the AWS CLI, Docker, and an ACM certificate for the endpoint's
domain (e.g. `mesh.example.com`) in the same region.

1. Make the image repository and the token secret first:

   ```bash
   cd deploy/aws
   terraform init
   terraform apply -target=aws_ecr_repository.this -target=aws_secretsmanager_secret.token \
     -var vpc_id=vpc-... -var 'subnet_ids=["subnet-...","subnet-..."]' \
     -var certificate_arn=arn:aws:acm:... -var image=unused
   ```

2. Set the token (the command is in the outputs as `set_token_command`), and keep it for
   the app:

   ```bash
   terraform output -raw set_token_command | sh
   aws secretsmanager get-secret-value --secret-id "$(terraform output -raw token_secret_arn)" \
     --query SecretString --output text
   ```

3. Build and push the image, from the repository root (`--platform linux/arm64` matches the
   default `cpu_architecture`):

   ```bash
   REPO=$(terraform -chdir=deploy/aws output -raw ecr_repository_url)
   aws ecr get-login-password | docker login --username AWS --password-stdin "${REPO%%/*}"
   docker build --platform linux/arm64 -f deploy/aws/Dockerfile -t "$REPO:v1" .
   docker push "$REPO:v1"
   ```

4. Apply everything. Put the variables in a `terraform.tfvars` file (kept out of git) rather
   than on the command line:

   ```hcl
   vpc_id          = "vpc-..."
   subnet_ids      = ["subnet-...", "subnet-..."]
   certificate_arn = "arn:aws:acm:us-east-1:...:certificate/..."
   domain_name     = "mesh.example.com"
   route53_zone_id = ""                      # or your hosted zone, to create the DNS record
   image           = "<ecr_repository_url>:v1"
   peer_cidrs      = ["203.0.113.7/32"]      # your home IP, for the second node
   ```

   ```bash
   terraform apply
   ```

   Without `route53_zone_id`, point `domain_name` at `load_balancer_dns_name` with a CNAME.

5. Pair it with your node at home. On the home node:

   ```bash
   agentmesh invite --allow echo,text.stats
   ```

   Then run `connect` in the cloud task with ECS Exec (the Session Manager plugin for the
   AWS CLI is needed):

   ```bash
   TASK=$(aws ecs list-tasks --cluster agentmesh --query 'taskArns[0]' --output text)
   aws ecs execute-command --cluster agentmesh --task "$TASK" --container agentmesh \
     --interactive --command "agentmesh connect 'agentmesh://invite?...'"
   ```

6. Add the connector in the app: the URL from `terraform output mcp_url`, *No sign in*, and
   the request header `Authorization: Bearer <token>`.

   For apps that sign in with OAuth (ChatGPT, Grok), set `enable_oauth = true` (it needs
   `domain_name`) and apply again. The app then opens the endpoint's *Approve* page, where
   you paste the token. For Grok, register its client ID first with ECS Exec, as in step 5:
   `agentmesh mcp --add-oauth-client https://grok.com/connectors-oauth-exchange-code/ --oauth-client-name Grok`.
   See [OAuth sign-in](../../docs/INTEGRATIONS.md#oauth-sign-in-chatgpt-grok).

To change the token, run `set_token_command` again and restart the task
(`aws ecs update-service --cluster agentmesh --service agentmesh --force-new-deployment`).
`terraform destroy` removes everything, but keeps nothing: the node's key goes with the EFS
volume.

## Hardening you may want

- Narrow `allowed_cidrs` if your app's provider publishes its IP ranges.
- Add AWS WAF to the ALB with a rate-based rule, against token guessing and floods.
- Keep `agent.ask` out of `allow_skills` until you trust the setup: anyone with the token,
  or text an app reads, could otherwise drive the agent on your home machine.
