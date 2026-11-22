# The environment's secrets in Secrets Manager, generated here, except the model API keys:
# put_api_keys.py writes those from .env after each apply, so they never pass through
# Terraform's state. Each service's execution role reads only the secrets it uses
# (services.tf). Deleted at once with the environment, so a new one can reuse the names.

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

# The PII key is a Fernet key: 32 random bytes, URL-safe base64.
resource "random_bytes" "pii_key" {
  length = 32
}

locals {
  db_host = aws_db_instance.this.address
  db_url  = "postgresql+psycopg://solvestar:${random_password.db.result}@${local.db_host}:5432"
  pii_key = replace(replace(random_bytes.pii_key.base64, "+", "-"), "/", "_")

  # The local realm (users, groups, client), with this environment's addresses and passwords.
  local_realm = jsondecode(file("${path.module}/../../compose/keycloak/solvestar-realm.json"))
  realm = merge(local.local_realm, {
    clients = [
      for c in local.local_realm.clients : c.clientId != "solvestar-console" ? c : merge(c, {
        secret       = random_password.console_client.result
        redirectUris = ["${module.ingress.urls.web}/auth/callback"]
        attributes   = merge(c.attributes, { "post.logout.redirect.uris" = "${module.ingress.urls.web}/*" })
      })
    ]
    users = [
      for u in local.local_realm.users : merge(u, {
        credentials = [{ type = "password", value = random_password.demo_users.result, temporary = false }]
      })
    ]
  })

  secrets = {
    db = {
      password      = random_password.db.result
      solvestar_url = "${local.db_url}/solvestar?sslmode=require"
      eastwind_url  = "${local.db_url}/eastwind_commerce?sslmode=require"
    }
    gateway-key   = { value = random_password.gateway_key.result }
    pii-key       = { value = local.pii_key }
    email-webhook = { value = random_password.email_webhook.result }
    console = {
      session_secret = random_password.console_session.result
      client_secret  = random_password.console_client.result
    }
    keycloak = {
      admin_password = random_password.keycloak_admin.result
      realm          = jsonencode(local.realm)
    }
    demo-users = { password = random_password.demo_users.result }
    mailpit    = { ui_auth = "mailpit:${random_password.mailpit.result}" }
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

# Filled by put_api_keys.py from .env: {"anthropic_api_key": ..., "voyage_api_key": ...}.
resource "aws_secretsmanager_secret" "api_keys" {
  name                    = "solvestar/${var.environment}/api-keys"
  recovery_window_in_days = 0
}

locals {
  # "<secret>:<key>" -> the reference ECS resolves to that value.
  secret_ref = merge(
    { for name, values in local.secrets : name => aws_secretsmanager_secret.this[name].arn },
    { api-keys = aws_secretsmanager_secret.api_keys.arn },
  )
}
