# Outputs of other components that this module consumes. Values are passed
# in rather than read from their state, so this module works with any state
# backend and its inputs describe it completely. Extra attributes in the value
# passed are ignored; only those declared here are used.

variable "networking" {
  description = "Outputs of the networking component."
  type = object({
    mlm_client_sg_id        = string
    mlm_client_subnet_id    = string
    private_domain_name     = string
    route53_zone_forward_id = string
    route53_zone_reverse_id = string
  })
}

variable "mlm_server" {
  description = "Outputs of the MLM server stage. Only the public key is needed; never pass the private key here."
  type = object({
    registration_public_key = string
  })
}
