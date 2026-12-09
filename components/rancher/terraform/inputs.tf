# Outputs of other components that this module consumes. Values are passed
# in rather than read from their state, so this module works with any state
# backend and its inputs describe it completely. Extra attributes in the value
# passed are ignored; only those declared here are used.

variable "networking" {
  description = "Outputs of the networking component."
  type = object({
    private_domain_name     = string
    rancher_sg_id           = string
    rancher_subnet_id       = string
    route53_zone_forward_id = string
    route53_zone_reverse_id = string
  })
}
