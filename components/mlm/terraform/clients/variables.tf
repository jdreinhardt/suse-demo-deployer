variable "keypair_name" {
  type        = string
  description = "Name of the AWS keypair to assign to instance"
}

variable "clients" {
  type = map(object({
    image         = string
    instance_type = optional(string)
    ssh_user      = optional(string)
  }))
  description = <<-EOT
    Map of client instances to create, keyed by hostname. image is a catalog
    name with an optional architecture ("sles-16.0", "sles-16.0:arm64"), and
    optionally a pinned AMI ("sles-16.0@ami-0123456789abcdef0").
    Without a suffix the architecture follows instance_type; with neither set
    it is x86_64 on a t3.small.
  EOT

  # Unknown names and malformed suffixes are rejected by the resolver module.
  validation {
    condition = alltrue([
      for c in var.clients :
      !try(var.image_catalog[regex("^[^:@]*", c.image)].sources.aws.private, false)
    ])
    error_message = "Private images (such as Harvester) are not MLM clients; every client's image needs a public AWS build."
  }
}
