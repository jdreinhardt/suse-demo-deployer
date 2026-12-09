# Outputs of the networking component, passed in by component.yaml. Only the
# attributes declared here are used; the rest of the value is ignored.
variable "networking" {
  description = "Outputs of the networking component."
  type = object({
    demo_vpc_id       = string
    rancher_subnet_id = string
  })
}

# The shared image catalog (catalog/images.tfvars.json). Typed loosely here
# and strictly in catalog/resolver, so its shape is defined in one place.
variable "image_catalog" {
  description = "Operating system images components can launch, keyed by image name. See catalog/README.md."
  type        = any
}

variable "image" {
  type        = string
  description = "Catalog image: <name>[:<arch>][@<ami id>]."
}

variable "instance_type" {
  type        = string
  description = "EC2 instance type."
}

variable "keypair_name" {
  type        = string
  description = "EC2 key pair for SSH."
}

variable "admin_cidrs" {
  type        = list(string)
  description = "Addresses allowed to reach SSH and HTTP."
}
