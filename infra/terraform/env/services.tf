# The services on ECS: SolveStar's five images from ECR, and Temporal, Keycloak, and Mailpit
# from their public images (observability: observability.tf). Settings come from the environment and secrets, as locally (.env).

data "aws_ecr_repository" "image" {
  for_each = toset(["api", "gateway", "worker", "eastwind", "web", "observability"])
  name     = "solvestar-${each.key}"
}

locals {
  image = { for name, repo in data.aws_ecr_repository.image : name => "${repo.repository_url}:${var.image_tag}" }
  host  = { for name in ["gateway", "eastwind", "temporal", "mailpit", "observability"] : name => "${name}.${local.namespace}" }
  urls  = module.ingress.urls

  # What every SolveStar service shares: Redis, logs as JSON lines for CloudWatch, and traces,
  # metrics, and logs to the observability task's collector (4.6), as locally.
  common_env = {
    REDIS_URL                   = "rediss://${aws_elasticache_replication_group.this.primary_endpoint_address}:6379/0"
    SOLVESTAR_LOG_FORMAT        = "json"
    OTEL_EXPORTER_OTLP_ENDPOINT = "http://${local.host.observability}:4318"
  }

  # The api and the worker read the same settings (solvestar_api.settings).
  app_env = merge(local.common_env, {
    GATEWAY_URL          = "http://${local.host.gateway}:8001"
    EASTWIND_API_URL     = "http://${local.host.eastwind}:8002"
    TEMPORAL_ADDRESS     = "${local.host.temporal}:7233"
    CHAT_ALLOWED_ORIGINS = jsonencode([local.urls.web])
    CONSOLE_ISSUER       = "${local.urls.auth}/realms/solvestar"
    SMTP_HOST            = local.host.mailpit
    SMTP_PORT            = "1025"
  })
  app_secrets = {
    DATABASE_URL         = "${local.secret_ref.db}:solvestar_url::"
    GATEWAY_API_KEY      = "${local.secret_ref["gateway-key"]}:value::"
    PII_ENCRYPTION_KEY   = "${local.secret_ref["pii-key"]}:value::"
    EMAIL_WEBHOOK_SECRET = "${local.secret_ref["email-webhook"]}:value::"
    EASTWIND_MCP_TOKENS  = "${local.secret_ref["eastwind-mcp"]}:tokens::"
  }
  app_secret_arns = [
    local.secret_ref.db, local.secret_ref["gateway-key"], local.secret_ref["pii-key"],
    local.secret_ref["email-webhook"], local.secret_ref["eastwind-mcp"],
  ]

  service_defaults = {
    environment_name               = var.environment
    cluster_arn                    = aws_ecs_cluster.this.arn
    cpu_architecture               = var.cpu_architecture
    subnet_ids                     = module.network.service_subnet_ids
    security_group_ids             = [aws_security_group.services.id]
    assign_public_ip               = module.network.services_need_public_ip
    fargate_spot                   = var.fargate_spot
    service_discovery_namespace_id = aws_service_discovery_private_dns_namespace.this.id
    log_retention_days             = var.log_retention_days
  }
}

module "api" {
  source             = "../modules/ecs-service"
  name               = "api"
  image              = local.image.api
  cpu                = var.sizes.api.cpu
  memory             = var.sizes.api.memory
  port               = 8000
  desired_count      = var.running ? var.replicas : 0
  max_count          = var.max_replicas
  target_group_arn   = module.ingress.target_group_arns.api
  environment        = local.app_env
  secrets            = local.app_secrets
  secret_arns        = local.app_secret_arns
  environment_name   = local.service_defaults.environment_name
  cluster_arn        = local.service_defaults.cluster_arn
  cpu_architecture   = local.service_defaults.cpu_architecture
  subnet_ids         = local.service_defaults.subnet_ids
  security_group_ids = local.service_defaults.security_group_ids
  assign_public_ip   = local.service_defaults.assign_public_ip
  fargate_spot       = local.service_defaults.fargate_spot
  log_retention_days = local.service_defaults.log_retention_days

  service_discovery_namespace_id = local.service_defaults.service_discovery_namespace_id
}

module "worker" {
  source             = "../modules/ecs-service"
  name               = "worker"
  image              = local.image.worker
  cpu                = var.sizes.worker.cpu
  memory             = var.sizes.worker.memory
  desired_count      = var.running ? 1 : 0
  environment        = local.app_env
  secrets            = local.app_secrets
  secret_arns        = local.app_secret_arns
  environment_name   = local.service_defaults.environment_name
  cluster_arn        = local.service_defaults.cluster_arn
  cpu_architecture   = local.service_defaults.cpu_architecture
  subnet_ids         = local.service_defaults.subnet_ids
  security_group_ids = local.service_defaults.security_group_ids
  assign_public_ip   = local.service_defaults.assign_public_ip
  fargate_spot       = local.service_defaults.fargate_spot
  log_retention_days = local.service_defaults.log_retention_days

  service_discovery_namespace_id = local.service_defaults.service_discovery_namespace_id
}

module "gateway" {
  source        = "../modules/ecs-service"
  name          = "gateway"
  image         = local.image.gateway
  cpu           = var.sizes.gateway.cpu
  memory        = var.sizes.gateway.memory
  port          = 8001
  desired_count = var.running ? var.replicas : 0
  max_count     = var.max_replicas
  environment   = merge(local.common_env, var.bedrock_region != "" ? { BEDROCK_REGION = var.bedrock_region } : {})
  secrets = {
    DATABASE_URL      = "${local.secret_ref.db}:solvestar_url::"
    GATEWAY_API_KEY   = "${local.secret_ref["gateway-key"]}:value::"
    ANTHROPIC_API_KEY = "${local.secret_ref["api-keys"]}:anthropic_api_key::"
    VOYAGE_API_KEY    = "${local.secret_ref["api-keys"]}:voyage_api_key::"
  }
  secret_arns = [local.secret_ref.db, local.secret_ref["gateway-key"], local.secret_ref["api-keys"]]
  # The only service with AWS permissions for its code: calling Claude on Bedrock.
  task_policy_json = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
      Resource = [
        "arn:aws:bedrock:*::foundation-model/anthropic.*",
        "arn:aws:bedrock:*:${data.aws_caller_identity.current.account_id}:inference-profile/global.anthropic.*",
      ]
    }]
  })
  environment_name   = local.service_defaults.environment_name
  cluster_arn        = local.service_defaults.cluster_arn
  cpu_architecture   = local.service_defaults.cpu_architecture
  subnet_ids         = local.service_defaults.subnet_ids
  security_group_ids = local.service_defaults.security_group_ids
  assign_public_ip   = local.service_defaults.assign_public_ip
  fargate_spot       = local.service_defaults.fargate_spot
  log_retention_days = local.service_defaults.log_retention_days

  service_discovery_namespace_id = local.service_defaults.service_discovery_namespace_id
}

module "eastwind" {
  source        = "../modules/ecs-service"
  name          = "eastwind"
  image         = local.image.eastwind
  cpu           = var.sizes.eastwind.cpu
  memory        = var.sizes.eastwind.memory
  port          = 8002
  desired_count = var.running ? 1 : 0
  environment = {
    EASTWIND_SMTP_HOST   = local.host.mailpit
    EASTWIND_SMTP_PORT   = "1025"
    SOLVESTAR_LOG_FORMAT = "json"
  }
  secrets = {
    EASTWIND_DATABASE_URL = "${local.secret_ref.db}:eastwind_url::"
    EASTWIND_MCP_TOKENS   = "${local.secret_ref["eastwind-mcp"]}:tokens::"
  }
  secret_arns        = [local.secret_ref.db, local.secret_ref["eastwind-mcp"]]
  environment_name   = local.service_defaults.environment_name
  cluster_arn        = local.service_defaults.cluster_arn
  cpu_architecture   = local.service_defaults.cpu_architecture
  subnet_ids         = local.service_defaults.subnet_ids
  security_group_ids = local.service_defaults.security_group_ids
  assign_public_ip   = local.service_defaults.assign_public_ip
  fargate_spot       = local.service_defaults.fargate_spot
  log_retention_days = local.service_defaults.log_retention_days

  service_discovery_namespace_id = local.service_defaults.service_discovery_namespace_id
}

module "web" {
  source           = "../modules/ecs-service"
  name             = "web"
  image            = local.image.web
  cpu              = var.sizes.web.cpu
  memory           = var.sizes.web.memory
  port             = 3000
  desired_count    = var.running ? var.replicas : 0
  target_group_arn = module.ingress.target_group_arns.web
  environment = merge({
    SOLVESTAR_API_URL     = local.urls.api
    SOLVESTAR_INBOX_URL   = "${local.urls.api}/mailpit/" # the tour's links (/try)
    SOLVESTAR_GRAFANA_URL = "${local.urls.api}/grafana/"
    # Site analytics (4.9): the public pages' visits, to Umami in the observability task.
    SOLVESTAR_ANALYTICS_WEBSITE_ID = local.analytics_website_id
    SOLVESTAR_ANALYTICS_URL        = "http://${local.host.observability}:${local.umami_port}"
    CONSOLE_OIDC_ISSUER            = "${local.urls.auth}/realms/solvestar"
    CONSOLE_OIDC_CLIENT_ID         = "solvestar-console"
    },
    # The demo's published password (4.11), shown on the tour and the home page.
    var.public_password != "" ? { SOLVESTAR_PUBLIC_PASSWORD = var.public_password } : {},
  )
  secrets = {
    CONSOLE_SESSION_SECRET     = "${local.secret_ref.console}:session_secret::"
    CONSOLE_OIDC_CLIENT_SECRET = "${local.secret_ref.console}:client_secret::"
  }
  secret_arns        = [local.secret_ref.console]
  environment_name   = local.service_defaults.environment_name
  cluster_arn        = local.service_defaults.cluster_arn
  cpu_architecture   = local.service_defaults.cpu_architecture
  subnet_ids         = local.service_defaults.subnet_ids
  security_group_ids = local.service_defaults.security_group_ids
  assign_public_ip   = local.service_defaults.assign_public_ip
  fargate_spot       = local.service_defaults.fargate_spot
  log_retention_days = local.service_defaults.log_retention_days

  service_discovery_namespace_id = local.service_defaults.service_discovery_namespace_id
}

# Temporal's server with its schema set up on the RDS instance (DESIGN.md §19.3: it shares the
# database and its backups), over TLS.
module "temporal" {
  source        = "../modules/ecs-service"
  name          = "temporal"
  image         = "temporalio/auto-setup:1.27.2"
  cpu           = var.sizes.temporal.cpu
  memory        = var.sizes.temporal.memory
  port          = 7233
  desired_count = var.running ? 1 : 0
  environment = {
    DB                                     = "postgres12"
    DB_PORT                                = "5432"
    POSTGRES_USER                          = "solvestar"
    POSTGRES_SEEDS                         = local.db_host
    POSTGRES_TLS_ENABLED                   = "true"
    POSTGRES_TLS_DISABLE_HOST_VERIFICATION = "true"
    SQL_TLS_ENABLED                        = "true"
  }
  secrets            = { POSTGRES_PWD = "${local.secret_ref.db}:password::" }
  secret_arns        = [local.secret_ref.db]
  environment_name   = local.service_defaults.environment_name
  cluster_arn        = local.service_defaults.cluster_arn
  cpu_architecture   = local.service_defaults.cpu_architecture
  subnet_ids         = local.service_defaults.subnet_ids
  security_group_ids = local.service_defaults.security_group_ids
  assign_public_ip   = local.service_defaults.assign_public_ip
  fargate_spot       = local.service_defaults.fargate_spot
  log_retention_days = local.service_defaults.log_retention_days

  service_discovery_namespace_id = local.service_defaults.service_discovery_namespace_id
}

# The console's sign-in: the local realm with this environment's addresses and passwords
# (secrets.tf), imported at each start; served on the sign-in address, its admin console not.
module "keycloak" {
  source           = "../modules/ecs-service"
  name             = "keycloak"
  image            = "quay.io/keycloak/keycloak:26.0"
  cpu              = var.sizes.keycloak.cpu
  memory           = var.sizes.keycloak.memory
  port             = 8080
  desired_count    = var.running ? 1 : 0
  target_group_arn = module.ingress.target_group_arns.keycloak
  # Keycloak takes about a minute to start on half a vCPU (the realm import included).
  health_check_grace_seconds = 180
  entry_point                = ["/bin/bash", "-c"]
  command = [join(" && ", [
    "mkdir -p /opt/keycloak/data/import",
    "printf '%s' \"$SOLVESTAR_REALM\" > /opt/keycloak/data/import/solvestar-realm.json",
    "exec /opt/keycloak/bin/kc.sh start-dev --import-realm",
  ])]
  environment = {
    KC_HOSTNAME                 = local.urls.auth
    KC_HTTP_ENABLED             = "true"
    KC_PROXY_HEADERS            = "xforwarded"
    KC_BOOTSTRAP_ADMIN_USERNAME = "admin"
  }
  secrets = {
    KC_BOOTSTRAP_ADMIN_PASSWORD = "${local.secret_ref.keycloak}:admin_password::"
    SOLVESTAR_REALM             = "${local.secret_ref.keycloak}:realm::"
  }
  secret_arns        = [local.secret_ref.keycloak]
  environment_name   = local.service_defaults.environment_name
  cluster_arn        = local.service_defaults.cluster_arn
  cpu_architecture   = local.service_defaults.cpu_architecture
  subnet_ids         = local.service_defaults.subnet_ids
  security_group_ids = local.service_defaults.security_group_ids
  assign_public_ip   = local.service_defaults.assign_public_ip
  fargate_spot       = local.service_defaults.fargate_spot
  log_retention_days = local.service_defaults.log_retention_days

  service_discovery_namespace_id = local.service_defaults.service_discovery_namespace_id
}

# Where outgoing email goes until SES (no domain): its inbox at <api address>/mailpit, with a
# password.
module "mailpit" {
  source             = "../modules/ecs-service"
  name               = "mailpit"
  image              = "axllent/mailpit:v1.21"
  cpu                = var.sizes.mailpit.cpu
  memory             = var.sizes.mailpit.memory
  port               = 8025
  desired_count      = var.running ? 1 : 0
  target_group_arn   = module.ingress.target_group_arns.mailpit
  environment        = { MP_WEBROOT = "mailpit" }
  secrets            = { MP_UI_AUTH = "${local.secret_ref.mailpit}:ui_auth::" }
  secret_arns        = [local.secret_ref.mailpit]
  environment_name   = local.service_defaults.environment_name
  cluster_arn        = local.service_defaults.cluster_arn
  cpu_architecture   = local.service_defaults.cpu_architecture
  subnet_ids         = local.service_defaults.subnet_ids
  security_group_ids = local.service_defaults.security_group_ids
  assign_public_ip   = local.service_defaults.assign_public_ip
  fargate_spot       = local.service_defaults.fargate_spot
  log_retention_days = local.service_defaults.log_retention_days

  service_discovery_namespace_id = local.service_defaults.service_discovery_namespace_id
}
