terraform {
  required_version = "= 1.17.1"
  required_providers {
    aws    = { source = "hashicorp/aws", version = "= 6.72.0" }
    random = { source = "hashicorp/random", version = "= 3.9.1" }
  }
  # The bucket and key (one state per environment) come from `make aws-*` (-backend-config).
  backend "s3" {
    use_lockfile = true
    encrypt      = true
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = "solvestar", Environment = var.environment }
  }
}
