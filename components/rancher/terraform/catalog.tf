# The shared image catalog, from catalog/images.tfvars.json (suse-demo
# passes it as the image_catalog variable). Typed loosely here and strictly in the resolver
# module (catalog/resolver), so its shape is defined in one place.
variable "image_catalog" {
  description = "Operating system images components can launch, keyed by image name. See catalog/README.md."
  type        = any
}
