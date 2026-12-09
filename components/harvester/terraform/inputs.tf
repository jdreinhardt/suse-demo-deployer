# Outputs of other components that this module consumes. Values are passed
# in rather than read from their state, so this module works with any state
# backend and its inputs describe it completely. Extra attributes in the value
# passed are ignored; only those declared here are used.

variable "networking" {
  description = "Outputs of the networking component."
  type = object({
    demo_vpc_id             = string
    harvester_subnet_arn    = string
    harvester_subnet_cidr   = string
    harvester_subnet_id     = string
    private_domain_name     = string
    private_route_table_id  = string
    public_route_table_id   = string
    route53_zone_forward_id = string
    route53_zone_reverse_id = string
    vpc_cidr_block          = string
  })
}
