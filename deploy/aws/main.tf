# AgentMesh in AWS: one Fargate task running a node and its MCP HTTP endpoint.
#
#   apps (Claude, ...) --HTTPS--> ALB (ACM certificate, TLS 1.3) --TLS 1.3--> task :7780
#   your other nodes   --TLS, pinned key--> NLB (TCP passthrough) ----------> task :7777
#
# The token lives in Secrets Manager, set outside Terraform so it is never in the state.
# The node's key and peers live on EFS. Logs go to CloudWatch. Nothing here is account-specific.

data "aws_vpc" "this" {
  id = var.vpc_id
}

locals {
  mcp_host     = var.domain_name != "" ? var.domain_name : aws_lb.mcp.dns_name
  node_url     = var.enable_peer_port ? "https://${aws_lb.peer[0].dns_name}:7777" : ""
  short_name   = substr(var.name, 0, 24) # load balancer and target group names max out at 32
  data_dir     = "/data"
  container    = "agentmesh"
  log_group    = "/ecs/${var.name}"
  allow_skills = join(",", var.allow_skills)
}

# ---------------------------------------------------------------- image, token, logs

resource "aws_ecr_repository" "this" {
  name                 = var.name
  image_tag_mutability = "IMMUTABLE"
  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_secretsmanager_secret" "token" {
  name                    = "${var.name}/mcp-token"
  description             = "Bearer token for the AgentMesh MCP endpoint. Set its value with the command in the outputs."
  recovery_window_in_days = 7
}

resource "aws_cloudwatch_log_group" "this" {
  name              = local.log_group
  retention_in_days = var.log_retention_days
}

# ---------------------------------------------------------------- network rules

resource "aws_security_group" "alb" {
  name        = "${var.name}-alb"
  description = "HTTPS to the MCP endpoint"
  vpc_id      = var.vpc_id
}

resource "aws_security_group" "task" {
  name        = "${var.name}-task"
  description = "The AgentMesh task"
  vpc_id      = var.vpc_id
}

resource "aws_security_group" "efs" {
  name        = "${var.name}-efs"
  description = "NFS from the AgentMesh task"
  vpc_id      = var.vpc_id
}

resource "aws_vpc_security_group_ingress_rule" "alb_https" {
  for_each          = toset(var.allowed_cidrs)
  security_group_id = aws_security_group.alb.id
  cidr_ipv4         = each.value
  from_port         = 443
  to_port           = 443
  ip_protocol       = "tcp"
}

resource "aws_vpc_security_group_egress_rule" "alb_to_task" {
  security_group_id            = aws_security_group.alb.id
  referenced_security_group_id = aws_security_group.task.id
  from_port                    = 7780
  to_port                      = 7780
  ip_protocol                  = "tcp"
}

resource "aws_vpc_security_group_ingress_rule" "task_from_alb" {
  security_group_id            = aws_security_group.task.id
  referenced_security_group_id = aws_security_group.alb.id
  from_port                    = 7780
  to_port                      = 7780
  ip_protocol                  = "tcp"
}

# The NLB keeps the caller's address, so the task sees your nodes' IPs, and the NLB's own
# health checks from inside the VPC.
resource "aws_vpc_security_group_ingress_rule" "task_peers" {
  for_each          = var.enable_peer_port ? toset(concat(var.peer_cidrs, [data.aws_vpc.this.cidr_block])) : toset([])
  security_group_id = aws_security_group.task.id
  cidr_ipv4         = each.value
  from_port         = 7777
  to_port           = 7777
  ip_protocol       = "tcp"
}

# Out: peers anywhere, ECR, Secrets Manager, CloudWatch, EFS.
resource "aws_vpc_security_group_egress_rule" "task_out" {
  security_group_id = aws_security_group.task.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

resource "aws_vpc_security_group_ingress_rule" "efs_from_task" {
  security_group_id            = aws_security_group.efs.id
  referenced_security_group_id = aws_security_group.task.id
  from_port                    = 2049
  to_port                      = 2049
  ip_protocol                  = "tcp"
}

# ---------------------------------------------------------------- the node's files

resource "aws_efs_file_system" "data" {
  encrypted = true
  tags      = { Name = "${var.name}-data" }
}

resource "aws_efs_mount_target" "data" {
  for_each        = toset(var.subnet_ids)
  file_system_id  = aws_efs_file_system.data.id
  subnet_id       = each.value
  security_groups = [aws_security_group.efs.id]
}

resource "aws_efs_access_point" "data" {
  file_system_id = aws_efs_file_system.data.id
  posix_user {
    uid = 1000
    gid = 1000
  }
  root_directory {
    path = "/agentmesh"
    creation_info {
      owner_uid   = 1000
      owner_gid   = 1000
      permissions = "700"
    }
  }
}

# ---------------------------------------------------------------- permissions

data "aws_iam_policy_document" "ecs_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "execution" {
  name               = "${var.name}-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

data "aws_iam_policy_document" "read_token" {
  statement {
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.token.arn]
  }
}

resource "aws_iam_role_policy" "read_token" {
  name   = "read-mcp-token"
  role   = aws_iam_role.execution.id
  policy = data.aws_iam_policy_document.read_token.json
}

resource "aws_iam_role" "task" {
  name               = "${var.name}-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

data "aws_iam_policy_document" "task" {
  statement {
    sid       = "UseItsOwnFolder"
    actions   = ["elasticfilesystem:ClientMount", "elasticfilesystem:ClientWrite"]
    resources = [aws_efs_file_system.data.arn]
    condition {
      test     = "StringEquals"
      variable = "elasticfilesystem:AccessPointArn"
      values   = [aws_efs_access_point.data.arn]
    }
  }
  statement {
    sid = "EcsExecForPairing"
    actions = [
      "ssmmessages:CreateControlChannel",
      "ssmmessages:CreateDataChannel",
      "ssmmessages:OpenControlChannel",
      "ssmmessages:OpenDataChannel",
    ]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "task" {
  name   = "agentmesh-task"
  role   = aws_iam_role.task.id
  policy = data.aws_iam_policy_document.task.json
}

# ---------------------------------------------------------------- load balancers

resource "aws_lb" "mcp" {
  name                       = "${local.short_name}-mcp"
  load_balancer_type         = "application"
  subnets                    = var.subnet_ids
  security_groups            = [aws_security_group.alb.id]
  idle_timeout               = 120 # a call waits up to 90 s
  drop_invalid_header_fields = true
}

resource "aws_lb_target_group" "mcp" {
  name                 = "${local.short_name}-mcp"
  port                 = 7780
  protocol             = "HTTPS" # the task serves TLS 1.3 with the node's own (self-signed) key
  target_type          = "ip"
  vpc_id               = var.vpc_id
  deregistration_delay = 30
  health_check {
    protocol = "HTTPS"
    path     = "/healthz"
    matcher  = "200"
  }
}

resource "aws_lb_listener" "https" {
  load_balancer_arn = aws_lb.mcp.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06" # also makes the ALB speak TLS 1.3 to the task
  certificate_arn   = var.certificate_arn
  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.mcp.arn
  }
}

resource "aws_lb" "peer" {
  count              = var.enable_peer_port ? 1 : 0
  name               = "${local.short_name}-peer"
  load_balancer_type = "network"
  subnets            = var.subnet_ids
}

resource "aws_lb_target_group" "peer" {
  count              = var.enable_peer_port ? 1 : 0
  name               = "${local.short_name}-peer"
  port               = 7777
  protocol           = "TCP" # passthrough: peers check the node's pinned key end to end
  target_type        = "ip"
  vpc_id             = var.vpc_id
  preserve_client_ip = true
  health_check {
    protocol = "TCP"
  }
}

resource "aws_lb_listener" "peer" {
  count             = var.enable_peer_port ? 1 : 0
  load_balancer_arn = aws_lb.peer[0].arn
  port              = 7777
  protocol          = "TCP"
  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.peer[0].arn
  }
}

resource "aws_route53_record" "mcp" {
  count   = var.route53_zone_id != "" && var.domain_name != "" ? 1 : 0
  zone_id = var.route53_zone_id
  name    = var.domain_name
  type    = "A"
  alias {
    name                   = aws_lb.mcp.dns_name
    zone_id                = aws_lb.mcp.zone_id
    evaluate_target_health = true
  }
}

# ---------------------------------------------------------------- the task

resource "aws_ecs_cluster" "this" {
  name = var.name
}

resource "aws_ecs_task_definition" "this" {
  family                   = var.name
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.cpu
  memory                   = var.memory
  execution_role_arn       = aws_iam_role.execution.arn

  lifecycle {
    precondition {
      condition     = !var.enable_oauth || var.domain_name != ""
      error_message = "enable_oauth needs domain_name: apps sign in at https://<domain_name>, the name on your certificate."
    }
  }
  task_role_arn            = aws_iam_role.task.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = var.cpu_architecture
  }

  volume {
    name = "data"
    efs_volume_configuration {
      file_system_id     = aws_efs_file_system.data.id
      transit_encryption = "ENABLED"
      authorization_config {
        access_point_id = aws_efs_access_point.data.id
        iam             = "ENABLED"
      }
    }
  }

  container_definitions = jsonencode([{
    name      = local.container
    image     = var.image
    essential = true
    user      = "1000"
    portMappings = [
      { containerPort = 7780, protocol = "tcp" },
      { containerPort = 7777, protocol = "tcp" },
    ]
    environment = [
      { name = "AGENTMESH_NAME", value = var.node_name },
      { name = "AGENTMESH_PUBLIC_URL", value = local.node_url },
      { name = "AGENTMESH_ALLOW_SKILLS", value = local.allow_skills },
      { name = "AGENTMESH_HOME", value = local.data_dir },
      { name = "AGENTMESH_MCP_OAUTH", value = var.enable_oauth ? "1" : "" },
      { name = "AGENTMESH_MCP_PUBLIC_URL", value = var.enable_oauth ? "https://${var.domain_name}" : "" },
    ]
    secrets = [
      { name = "AGENTMESH_MCP_TOKEN", valueFrom = aws_secretsmanager_secret.token.arn },
    ]
    mountPoints = [
      { sourceVolume = "data", containerPath = local.data_dir, readOnly = false },
    ]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.this.name
        "awslogs-region"        = var.region
        "awslogs-stream-prefix" = local.container
      }
    }
  }])
}

resource "aws_ecs_service" "this" {
  name                   = var.name
  cluster                = aws_ecs_cluster.this.id
  task_definition        = aws_ecs_task_definition.this.arn
  desired_count          = 1
  launch_type            = "FARGATE"
  enable_execute_command = true # to pair it: see README.md
  # One node identity on one EFS folder: never run two tasks at once.
  deployment_minimum_healthy_percent = 0
  deployment_maximum_percent         = 100

  network_configuration {
    subnets          = var.subnet_ids
    security_groups  = [aws_security_group.task.id]
    assign_public_ip = true # reach ECR, Secrets Manager and peers without a NAT gateway
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.mcp.arn
    container_name   = local.container
    container_port   = 7780
  }

  dynamic "load_balancer" {
    for_each = var.enable_peer_port ? [1] : []
    content {
      target_group_arn = aws_lb_target_group.peer[0].arn
      container_name   = local.container
      container_port   = 7777
    }
  }

  depends_on = [aws_lb_listener.https, aws_efs_mount_target.data]
}
