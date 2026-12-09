# Inputs every component takes, and the provider they configure. Identical in
# every module apart from the demo:component tag.

variable "env_name" {
  type        = string
  description = "Environment name. Prefixes account-wide resource names and is tagged on every resource as demo:env."

  # 11 characters so that "<env_name>-harvester" still fits the 21-character
  # name prefix the Harvester module allows (load balancer target groups).
  validation {
    condition     = can(regex("^[a-z]([a-z0-9-]{0,9}[a-z0-9])?$", var.env_name))
    error_message = "env_name must be a lowercase DNS label of 1 to 11 characters: letters, digits and hyphens, starting with a letter."
  }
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

  default_tags {
    tags = merge(var.tags, {
      "demo:env"       = var.env_name
      "demo:component" = "networking"
    })
  }
}
