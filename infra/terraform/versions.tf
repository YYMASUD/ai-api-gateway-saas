# Terraform configuration for the gateway's production infrastructure (Phase 9).
#
# State lives in S3 with DynamoDB locking; the backend block is partial and is
# completed at init time (`terraform init -backend-config=...`) so no bucket
# names or credentials are committed.

terraform {
  required_version = ">= 1.9.0"

  backend "s3" {}

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.60"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }
}

provider "aws" {
  region = var.aws_region

  default_tags {
    tags = local.common_tags
  }
}

locals {
  common_tags = merge(
    {
      project     = var.project_name
      environment = var.environment
      managed_by  = "terraform"
    },
    var.tags,
  )
  name_prefix = "${var.project_name}-${var.environment}"
}
