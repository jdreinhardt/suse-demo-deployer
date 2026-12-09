variable "env_name" {
  type = string
}

variable "cidr" {
  type = string
}

variable "token" {
  type      = string
  sensitive = true
}

variable "extra" {
  type    = string
  default = "none"
}

resource "terraform_data" "vpc" {
  input = { cidr = var.cidr, env = var.env_name, extra = var.extra }
}

output "vpc_id" {
  value = "vpc-${substr(sha1(terraform_data.vpc.output.cidr), 0, 8)}"
}

output "cidr" {
  value = terraform_data.vpc.output.cidr
}

output "extra" {
  value = terraform_data.vpc.output.extra
}

output "token_length" {
  value     = length(var.token)
  sensitive = true
}
