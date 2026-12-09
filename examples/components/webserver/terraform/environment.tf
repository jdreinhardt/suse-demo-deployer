# Inputs every component's modules take, and the provider they configure.
# The tool passes env_name, aws_region and tags to every module that declares
# them; copy this file into a new module and change only the demo:component
# tag.

variable "env_name" {
  type        = string
  description = "Environment name. Prefixes account-wide resource names and is tagged on every resource as demo:env."
}

variable "tags" {
  type        = map(string)
  default     = {}
  description = "Tags applied to every resource, in addition to demo:env and demo:component."
}

variable "aws_region" {
  type        = string
  description = "AWS region to deploy into."
}

provider "aws" {
  region = var.aws_region

  # suse-demo sweep finds what an environment left behind by the demo:env tag.
  default_tags {
    tags = merge(var.tags, {
      "demo:env"       = var.env_name
      "demo:component" = "webserver"
    })
  }
}
