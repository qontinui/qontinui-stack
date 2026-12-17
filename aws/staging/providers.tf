terraform {
  required_version = ">= 1.7.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.70"
    }
    # No resource in config uses random any more. It stays until the teardown
    # apply (plan 2026-12-17-tear-down-the-aws-production-stack) has run:
    # destroying the random_password resources still in state needs the
    # provider, and CI's `init -lockfile=readonly` needs it in the lock file.
    # Remove it (and run `terraform providers lock`) once state holds none.
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
    # Used by modules/cross-idp-linking to zip the PreSignUp Lambda source.
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.4"
    }
  }
}

provider "aws" {
  region = var.region

  default_tags {
    tags = {
      Project     = "qontinui"
      Environment = "staging"
      ManagedBy   = "terraform"
      Stack       = "qontinui-stack"
    }
  }
}
