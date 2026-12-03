# One environment of SolveStar. The profiles (environments/*.tfvars) differ only in these
# variables (ADR-013).

variable "environment" {
  type = string # demo, staging, production
}

variable "region" {
  type = string
}

variable "image_tag" {
  type        = string
  description = "The images' tag in ECR: a commit."
}

variable "use_nat_gateway" {
  type = bool # services in private subnets behind NAT gateways (production)
}

variable "multi_az" {
  type = bool # the database's standby in a second zone
}

variable "fargate_spot" {
  type = bool
}

variable "cpu_architecture" {
  type = string # ARM64 or X86_64
}

variable "running" {
  type        = bool
  default     = true
  description = "false: every service at zero tasks (make aws-up migrates and seeds before starting them)."
}

variable "replicas" {
  type = number # tasks per service (the worker, Temporal, Keycloak, and Mailpit run one)
}

variable "max_replicas" {
  type = number # the api and gateway add tasks on CPU up to this many (4.7); replicas: none added
}

variable "db_instance_class" {
  type = string
}

variable "db_backup_retention_days" {
  type = number
}

variable "redis_node_type" {
  type = string
}

variable "log_retention_days" {
  type = number
}

# The environment's own addresses (4.5): the web app on `domain`, the api on api.<domain>,
# sign-in on auth.<domain>, site analytics on analytics.<domain>, all in the shared DNS zone. Empty: CloudFront's own names.
variable "domain" {
  type    = string
  default = ""
}

# Names that redirect to the web app's address (4.10), e.g. the zone's plain name. Need a domain.
variable "redirect_names" {
  type    = list(string)
  default = []
}

# A password published on the demo (4.11): the staff sign-ins but the admin's (olivia, hiro,
# sam) and the inbox use it, and the tour and the home page show it. Empty: all random.
variable "public_password" {
  type    = string
  default = ""

  validation {
    condition     = var.public_password == "" || var.environment == "demo"
    error_message = "public_password is published, so it's allowed only on the demo."
  }
}

variable "dns_zone" {
  type    = string
  default = "solvestar.appliedaieng.com"
}

variable "bedrock_region" {
  type        = string
  default     = ""
  description = "Empty: the gateway skips its Bedrock fallbacks (until the account may call Bedrock)."
}

# Service sizes: Fargate CPU units and MiB.
variable "sizes" {
  type = map(object({ cpu = number, memory = number }))
  default = {
    api      = { cpu = 512, memory = 1024 }
    gateway  = { cpu = 256, memory = 512 }
    worker   = { cpu = 512, memory = 1024 }
    eastwind = { cpu = 256, memory = 512 }
    web      = { cpu = 256, memory = 512 }
    temporal = { cpu = 512, memory = 1024 }
    keycloak = { cpu = 512, memory = 1024 }
    mailpit  = { cpu = 256, memory = 512 }
    # Seven containers in one task (observability.tf).
    observability = { cpu = 1024, memory = 3072 }
  }
}
