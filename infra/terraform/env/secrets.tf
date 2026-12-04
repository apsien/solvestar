# The environment's secrets in Secrets Manager, all generated here. The model API keys are the
# account's shared secret (solvestar/shared/api-keys, the shared root), filled from .env by
# put_api_keys.py, so they never pass through Terraform's state. Each service's execution role
# reads only the secrets it uses (services.tf). Deleted at once with the environment, so a new
# one can reuse the names.

resource "random_password" "db" {
  length  = 32
  special = false # it goes into connection URLs
}

resource "random_password" "gateway_key" {
  length  = 48
  special = false
}

resource "random_password" "email_webhook" {
  length  = 48
  special = false
}

# Eastwind Home's token for the store's MCP server (4.8), which its agent takes its order
# tools from: the store, the api, and the worker get it.
resource "random_password" "eastwind_mcp_home" {
  length  = 48
  special = false
}

resource "random_password" "console_session" {
  length  = 48
  special = false
}

resource "random_password" "console_client" {
  length  = 32
  special = false
}

resource "random_password" "keycloak_admin" {
  length  = 32
  special = false
}

# One password for the demo users (olivia, hiro, sam, ada), never the local `solvestar`.
resource "random_password" "demo_users" {
  length  = 20
  special = false
}

resource "random_password" "mailpit" {
  length  = 20
  special = false
}

# With a published password (4.11), the admin (ada) keeps one of her own, so a visitor can't
# change a store's settings.
resource "random_password" "demo_admin" {
  count   = var.public_password != "" ? 1 : 0
  length  = 20
  special = false
}

# Grafana (4.6): its own admin, never used to sign in (sign-in is through Keycloak), and its
# Keycloak client's secret.
resource "random_password" "grafana_admin" {
  length  = 32
  special = false
}

resource "random_password" "grafana_client" {
  length  = 32
  special = false
}

# The PII key is a Fernet key: 32 random bytes, URL-safe base64.
resource "random_bytes" "pii_key" {
  length = 32
}

locals {
  db_host = aws_db_instance.this.address
  db_url  = "postgresql+psycopg://solvestar:${random_password.db.result}@${local.db_host}:5432"
  # Plain postgresql:// for Umami (4.9) and pg_dump / pg_restore (analytics.tf).
  db_libpq_url = "postgresql://solvestar:${random_password.db.result}@${local.db_host}:5432"
  pii_key      = replace(replace(random_bytes.pii_key.base64, "+", "-"), "/", "_")

  # The demo users' and the inbox's passwords: published on the demo (4.11), random elsewhere.
  staff_password   = var.public_password != "" ? var.public_password : random_password.demo_users.result
  admin_password   = var.public_password != "" ? random_password.demo_admin[0].result : random_password.demo_users.result
  mailpit_password = var.public_password != "" ? var.public_password : random_password.mailpit.result

  # The local realm (users, groups, client), with this environment's addresses and passwords.
  # The users' fixed IDs keep Grafana's link to them when Keycloak restarts and re-imports it.
  local_realm = jsondecode(file("${path.module}/../../compose/keycloak/solvestar-realm.json"))
  realm = merge(local.local_realm, {
    clients = concat([
      for c in local.local_realm.clients : c.clientId != "solvestar-console" ? c : merge(c, {
        secret       = random_password.console_client.result
        redirectUris = ["${module.ingress.urls.web}/auth/callback"]
        attributes   = merge(c.attributes, { "post.logout.redirect.uris" = "${module.ingress.urls.web}/*" })
      })
      ], [{
        # Grafana (4.6), at <api address>/grafana: the staff's groups in its ID token, for
        # their Grafana role (observability.tf).
        clientId                  = "grafana"
        name                      = "Grafana"
        enabled                   = true
        protocol                  = "openid-connect"
        publicClient              = false
        clientAuthenticatorType   = "client-secret"
        secret                    = random_password.grafana_client.result
        standardFlowEnabled       = true
        directAccessGrantsEnabled = false
        redirectUris              = ["${module.ingress.urls.api}/grafana/login/generic_oauth"]
        attributes                = { "post.logout.redirect.uris" = "${module.ingress.urls.api}/grafana/*" }
        protocolMappers = [{
          name           = "groups"
          protocol       = "openid-connect"
          protocolMapper = "oidc-group-membership-mapper"
          config = {
            "claim.name"           = "groups"
            "full.path"            = "true"
            "access.token.claim"   = "false"
            "id.token.claim"       = "true"
            "userinfo.token.claim" = "true"
          }
        }]
    }])
    users = [
      for u in local.local_realm.users : merge(u, {
        credentials = [{
          type      = "password"
          value     = u.username == "ada" ? local.admin_password : local.staff_password
          temporary = false
        }]
      })
    ]
  })

  secrets = {
    db = {
      password      = random_password.db.result
      solvestar_url = "${local.db_url}/solvestar?sslmode=require"
      eastwind_url  = "${local.db_url}/eastwind_commerce?sslmode=require"
      # Umami's database (4.9): node-postgres's no-verify is libpq's require (encrypted, the
      # certificate not checked), which Umami's migrations (Prisma) and pg_dump take.
      umami_url        = "${local.db_libpq_url}/umami?sslmode=no-verify"
      umami_direct_url = "${local.db_libpq_url}/umami?sslmode=require"
      postgres_url     = "${local.db_libpq_url}/postgres?sslmode=require"
    }
    gateway-key   = { value = random_password.gateway_key.result }
    pii-key       = { value = local.pii_key }
    email-webhook = { value = random_password.email_webhook.result }
    eastwind-mcp  = { tokens = jsonencode({ home = random_password.eastwind_mcp_home.result }) }
    console = {
      session_secret = random_password.console_session.result
      client_secret  = random_password.console_client.result
    }
    keycloak = {
      admin_password = random_password.keycloak_admin.result
      realm          = jsonencode(local.realm)
    }
    demo-users = { password = local.staff_password, admin_password = local.admin_password }
    mailpit    = { ui_auth = "mailpit:${local.mailpit_password}" }
    grafana = {
      admin_password = random_password.grafana_admin.result
      client_secret  = random_password.grafana_client.result
    }
  }
}

resource "aws_secretsmanager_secret" "this" {
  for_each                = local.secrets
  name                    = "solvestar/${var.environment}/${each.key}"
  recovery_window_in_days = 0
}

resource "aws_secretsmanager_secret_version" "this" {
  for_each      = local.secrets
  secret_id     = aws_secretsmanager_secret.this[each.key].id
  secret_string = jsonencode(each.value)
}

data "aws_secretsmanager_secret" "api_keys" {
  name = "solvestar/shared/api-keys"
}

# Umami's admin password, signing secret, and share link's slug (the shared root; 4.9).
data "aws_secretsmanager_secret" "analytics" {
  name = "solvestar/shared/analytics"
}

locals {
  # "<secret>:<key>" -> the reference ECS resolves to that value.
  secret_ref = merge(
    { for name, values in local.secrets : name => aws_secretsmanager_secret.this[name].arn },
    { api-keys = data.aws_secretsmanager_secret.api_keys.arn },
    { analytics = data.aws_secretsmanager_secret.analytics.arn },
  )
}
