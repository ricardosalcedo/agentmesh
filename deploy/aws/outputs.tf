output "mcp_url" {
  description = "The URL to add as a custom connector."
  value       = "https://${local.mcp_host}/mcp"
}

output "load_balancer_dns_name" {
  description = "Point domain_name here (CNAME or alias) if you didn't give route53_zone_id."
  value       = aws_lb.mcp.dns_name
}

output "node_url" {
  description = "The node's peer URL (its key is pinned, so a load balancer name is fine)."
  value       = local.node_url
}

output "ecr_repository_url" {
  value = aws_ecr_repository.this.repository_url
}

output "token_secret_arn" {
  value = aws_secretsmanager_secret.token.arn
}

output "set_token_command" {
  description = "Run once (and again to change the token, then restart the service)."
  value       = "aws secretsmanager put-secret-value --region ${var.region} --secret-id ${aws_secretsmanager_secret.token.arn} --secret-string \"$(openssl rand -base64 48 | tr -d '\\n=+/')\""
}

output "log_group" {
  value = aws_cloudwatch_log_group.this.name
}

output "cluster" {
  value = aws_ecs_cluster.this.name
}
