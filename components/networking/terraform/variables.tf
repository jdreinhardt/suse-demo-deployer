variable "ssh_allowed_ips" {
  type        = list(string)
  description = "List of IPs to be allowed to access SSH ports"
  default     = []
  validation {
    condition     = alltrue([for ip in var.ssh_allowed_ips : can(cidrhost(ip, 0))])
    error_message = "All entries must be valid CIDR notation, e.g. 1.2.3.4/32"
  }
}

variable "private_domain_name" {
  type        = string
  description = "Domain name for private DNS zone"
}

variable "harvester_subnet_cidr" {
  type        = string
  description = "CIDR for the Harvester (SUSE Virtualization) subnet. Must be free inside the VPC's 10.0.0.0/16 and large enough for the node count plus the management VIP."
  default     = "10.0.30.0/24"

  validation {
    condition     = can(cidrhost(var.harvester_subnet_cidr, 0))
    error_message = "harvester_subnet_cidr must be valid CIDR notation, e.g. 10.0.30.0/24"
  }
}

variable "harvester_availability_zone" {
  type        = string
  description = <<-EOT
    Availability zone for the Harvester subnet. Empty lets AWS choose.

    Worth pinning when the zone AWS picks does not offer the instance type
    Harvester needs: it has to support nested virtualization (m8i and
    relatives) or be a Graviton metal type, and neither is in every zone.
    "aws ec2 describe-instance-type-offerings --location-type
    availability-zone --filters Name=instance-type,Values=m8i.4xlarge" lists
    the zones that have one.
  EOT
  default     = ""
}
