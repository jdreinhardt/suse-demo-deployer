terraform {
  required_version = ">= 1.10.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.74"
    }
  }
}

variable "env_name" {
  type = string
}

variable "tags" {
  type    = map(string)
  default = {}
}

variable "aws_region" {
  type = string
}

provider "aws" {
  region = var.aws_region

  default_tags {
    tags = merge(var.tags, {
      "demo:env"       = var.env_name
      "demo:component" = "ttl-probe"
    })
  }
}

resource "aws_ssm_parameter" "probe" {
  name  = "/${var.env_name}/ttl-probe"
  type  = "String"
  value = "deployed by suse-demo; a TTL teardown in AWS deletes it"
}

output "name" {
  value = aws_ssm_parameter.probe.name
}
