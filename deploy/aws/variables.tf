variable "region" {
  description = "AWS region to deploy to."
  type        = string
  default     = "us-east-1"
}

variable "name" {
  description = "Name for every resource (and the prefix of the token secret)."
  type        = string
  default     = "agentmesh"
}

variable "vpc_id" {
  description = "VPC to run in. The default VPC works."
  type        = string
}

variable "subnet_ids" {
  description = "At least two public subnets in different Availability Zones (the load balancers need two)."
  type        = list(string)
  validation {
    condition     = length(var.subnet_ids) >= 2
    error_message = "Give at least two subnets in different Availability Zones."
  }
}

variable "certificate_arn" {
  description = "ACM certificate for the MCP endpoint's domain, in the same region."
  type        = string
}

variable "domain_name" {
  description = "The endpoint's domain, e.g. mesh.example.com. Used for the DNS record and the outputs."
  type        = string
  default     = ""
}

variable "route53_zone_id" {
  description = "Route 53 hosted zone for domain_name. Leave empty to create the DNS record yourself."
  type        = string
  default     = ""
}

variable "image" {
  description = "Container image built from deploy/aws/Dockerfile, e.g. <ecr_repository_url>:<tag>."
  type        = string
}

variable "node_name" {
  description = "The node's name, as peers see it."
  type        = string
  default     = "cloud"
}

variable "allow_skills" {
  description = "Skills MCP callers may ask peers for. Leave agent.ask out until you trust the setup."
  type        = list(string)
  default     = ["echo", "text.stats"]
  validation {
    condition     = length(var.allow_skills) > 0 && alltrue([for s in var.allow_skills : can(regex("^[A-Za-z0-9_.-]+$", s))])
    error_message = "Give at least one skill id (letters, digits, dot, dash, underscore)."
  }
}

variable "cpu" {
  description = "Task CPU units (256 = 0.25 vCPU)."
  type        = number
  default     = 256
}

variable "memory" {
  description = "Task memory in MiB."
  type        = number
  default     = 512
}

variable "cpu_architecture" {
  description = "ARM64 (Graviton, cheaper) or X86_64. Must match the image."
  type        = string
  default     = "ARM64"
}

variable "enable_oauth" {
  description = "Also let apps sign in with OAuth (ChatGPT, Grok). Needs domain_name: apps sign in at https://<domain_name>."
  type        = bool
  default     = false
}

variable "allowed_cidrs" {
  description = "Who may reach the HTTPS endpoint. Apps such as Claude call it from their providers' clouds, so this is usually everyone; the token is the lock."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

variable "enable_peer_port" {
  description = "Put the node's peer port (7777) behind a Network Load Balancer with a stable name. Pairing needs it: the approving node calls this one back."
  type        = bool
  default     = true
}

variable "peer_cidrs" {
  description = "Addresses of your other nodes (e.g. your home IP as x.x.x.x/32) allowed to reach port 7777."
  type        = list(string)
  default     = []
}

variable "log_retention_days" {
  description = "How long CloudWatch keeps the logs."
  type        = number
  default     = 30
}
