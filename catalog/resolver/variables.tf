variable "image_catalog" {
  description = "The shared catalog (catalog/images.tfvars.json), passed through unchanged by the calling component."
  type = map(object({
    name              = string
    transactional     = optional(bool, false)
    mlm_base_channels = optional(map(string), {})
    sources = object({
      aws = optional(object({
        ssh_user       = string
        private        = optional(bool, false)
        boot_mode      = optional(string)
        ssm_parameters = map(string)
      }))
    })
  }))
}

variable "requests" {
  description = <<-EOT
    The images a component wants, keyed by whatever name the component finds
    useful (a hostname, a role). Each names an image as

      <catalog key>                  sles-16.0
      <catalog key>:<arch>           sles-16.0:arm64
      <catalog key>@<ami id>         suse-virtualization@ami-0123456789abcdef0
      <catalog key>:<arch>@<ami id>  (the arch must then match the AMI)

    plus the instance type it will run on when the component already knows
    it. A pinned AMI replaces the catalog's SSM lookup; the catalog entry still
    supplies the login user, boot mode requirement and the rest.
  EOT
  type = map(object({
    image         = string
    instance_type = optional(string)
  }))

  # The pattern is local.image_pattern in main.tf; validations cannot read
  # locals, so it is repeated here.
  validation {
    condition = alltrue([
      for r in var.requests : can(regex("^([a-z0-9][a-z0-9.-]*)(?::(x86_64|amd64|amd|arm64|aarch64|arm))?(?:@(ami-[0-9a-f]{8,17}))?$", r.image))
    ])
    error_message = format(
      "Images are named <catalog key>, optionally followed by :<arch> (x86_64, amd64, amd, arm64, aarch64 or arm) and @<ami id>. Not valid: %s.",
      join(", ", [for r in var.requests : r.image if !can(regex("^([a-z0-9][a-z0-9.-]*)(?::(x86_64|amd64|amd|arm64|aarch64|arm))?(?:@(ami-[0-9a-f]{8,17}))?$", r.image))]),
    )
  }

  validation {
    condition = alltrue([
      for r in var.requests : contains(keys(var.image_catalog), regex("^[^:@]*", r.image))
    ])
    error_message = format(
      "Not in the image catalog (catalog/images.tfvars.json): %s. Known images: %s.",
      join(", ", distinct([
        for r in var.requests : r.image
        if !contains(keys(var.image_catalog), regex("^[^:@]*", r.image))
      ])),
      join(", ", sort(keys(var.image_catalog))),
    )
  }
}

variable "default_arch" {
  description = "Architecture for a request that names neither an arch nor an instance type."
  type        = string
  default     = "x86_64"

  validation {
    condition     = contains(["x86_64", "arm64"], var.default_arch)
    error_message = "default_arch must be x86_64 or arm64."
  }
}
