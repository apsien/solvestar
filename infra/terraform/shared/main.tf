# What every environment shares and outlives them: the image repositories (ECR). Applied once
# per account (make aws-shared); environments come and go without touching it.

terraform {
  required_version = "= 1.17.1"
  required_providers {
    aws = { source = "hashicorp/aws", version = "= 6.72.0" }
  }
  backend "s3" {
    key          = "shared.tfstate"
    use_lockfile = true
    encrypt      = true
  }
}

variable "region" {
  type = string
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = "solvestar" }
  }
}

locals {
  images = ["api", "gateway", "worker", "eastwind", "web"]
}

resource "aws_ecr_repository" "image" {
  for_each             = toset(local.images)
  name                 = "solvestar-${each.key}"
  image_tag_mutability = "IMMUTABLE" # a commit's tag always means the same image (rollback)
  force_delete         = true
  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "keep_recent" {
  for_each   = aws_ecr_repository.image
  repository = each.value.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the last 10 images"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 10 }
      action       = { type = "expire" }
    }]
  })
}

output "repositories" {
  value = { for name, repo in aws_ecr_repository.image : name => repo.repository_url }
}
