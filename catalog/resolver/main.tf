# Turns "sles-16.0", "sles-16.0:arm64" or "suse-virtualization@ami-0abc..."
# into a concrete image: which catalog entry, which architecture, which AMI,
# and the per-image facts (login user, MLM base channel, transactional) that
# go with that build.
#
# The AMI is the pinned one after "@", or else whatever the catalog's SSM
# parameter for the architecture points at in this region.
#
# The architecture comes from, in order:
#   1. an explicit suffix on the image name ("sles-16.0:arm64");
#   2. a pinned AMI, which knows its own architecture;
#   3. the instance type, when the component knows it - AWS reports the
#      architectures each type supports, so m7g.large means arm64;
#   4. var.default_arch.
# Anything that disagrees fails the plan by name (outputs.tf): a suffix
# against the instance type or the AMI, an image with no build for the
# architecture, a parameter not published in this region, or an AMI whose
# boot mode the catalog rules out.

locals {
  # Every spelling of the two architectures the catalog uses. Publishers
  # disagree (SUSE says x86_64/aarch64, Ubuntu amd64/arm64), so accept all of
  # them and normalise to the names AWS reports for instance types and AMIs.
  arch_aliases = {
    x86_64  = "x86_64"
    amd64   = "x86_64"
    amd     = "x86_64"
    arm64   = "arm64"
    aarch64 = "arm64"
    arm     = "arm64"
  }

  # Kept in step with the validation in variables.tf, which cannot read locals.
  image_pattern = "^([a-z0-9][a-z0-9.-]*)(?::(x86_64|amd64|amd|arm64|aarch64|arm))?(?:@(ami-[0-9a-f]{8,17}))?$"

  parsed = {
    for name, r in var.requests : name => {
      key            = regex(local.image_pattern, r.image)[0]
      requested_arch = try(local.arch_aliases[regex(local.image_pattern, r.image)[1]], null)
      pinned_ami     = regex(local.image_pattern, r.image)[2]
      instance_type  = r.instance_type
    }
  }
}

data "aws_region" "current" {}

# Keyed by distinct type, so a fleet sharing a few types costs a few lookups.
data "aws_ec2_instance_type" "requested" {
  for_each = toset([for p in local.parsed : p.instance_type if p.instance_type != null])

  instance_type = each.value
}

# Pinned AMIs, read first because their architecture decides the rest. A
# separate block from the published ones below: those depend on the
# architecture, so one block for both would be a cycle.
data "aws_ami" "pinned" {
  for_each = toset([for p in local.parsed : p.pinned_ami if p.pinned_ami != null])

  include_deprecated = true

  filter {
    name   = "image-id"
    values = [each.value]
  }
}

locals {
  # The catalog's architecture for each instance type. Some x86 types also
  # report i386, and Mac types use their own names; only these two matter.
  instance_type_arch = {
    for type, info in data.aws_ec2_instance_type.requested : type =>
    try([for a in ["x86_64", "arm64"] : a if contains(info.supported_architectures, a)][0], null)
  }

  resolved = {
    for name, p in local.parsed : name => merge(p, {
      arch = coalesce(
        p.requested_arch,
        try(data.aws_ami.pinned[p.pinned_ami].architecture, null),
        try(local.instance_type_arch[p.instance_type], null),
        var.default_arch,
      )
    })
  }

  # Everything but the AMI. try() keeps an unbuildable request (no AWS
  # source, no build for the arch) from erroring here, so the output's
  # preconditions can name it instead. A pinned request needs no parameter.
  builds = {
    for name, r in local.resolved : name => {
      key                = r.key
      ref                = "${r.key}:${r.arch}"
      arch               = r.arch
      instance_type      = r.instance_type
      pinned             = r.pinned_ami != null
      name               = var.image_catalog[r.key].name
      transactional      = var.image_catalog[r.key].transactional
      mlm_base_channel   = lookup(var.image_catalog[r.key].mlm_base_channels, r.arch, null)
      ssh_user           = try(var.image_catalog[r.key].sources.aws.ssh_user, null)
      private            = try(var.image_catalog[r.key].sources.aws.private, false)
      required_boot_mode = try(var.image_catalog[r.key].sources.aws.boot_mode, null)
      ssm_parameter      = r.pinned_ami != null ? null : try(var.image_catalog[r.key].sources.aws.ssm_parameters[r.arch], null)
    }
  }
}

# Published AMIs, by the publisher's SSM parameter. Listed by path rather than
# read by name: GetParametersByPath returns nothing for a parameter that does
# not exist, where GetParameter fails the plan with a bare ParameterNotFound.
# That matters for private images (Harvester), which exist only in the regions
# someone built them in - the output's precondition can then say so plainly.
data "aws_ssm_parameters_by_path" "published" {
  for_each = toset([for b in local.builds : dirname(b.ssm_parameter) if b.ssm_parameter != null])

  path = each.value
}

locals {
  published_amis = {
    for path, params in data.aws_ssm_parameters_by_path.published :
    path => nonsensitive(zipmap(params.names, params.values))
  }

  amis = {
    for name, b in local.builds : name => (
      b.pinned ? local.resolved[name].pinned_ami :
      b.ssm_parameter != null ? lookup(local.published_amis[dirname(b.ssm_parameter)], b.ssm_parameter, null) :
      null
    )
  }
}

# Every published AMI in use, for its architecture and boot mode. Keyed by AMI
# id, so clients sharing a build share a lookup.
data "aws_ami" "published" {
  for_each = toset([for name, b in local.builds : local.amis[name] if !b.pinned && local.amis[name] != null])

  include_deprecated = true

  filter {
    name   = "image-id"
    values = [each.value]
  }
}

locals {
  ami_info = merge(data.aws_ami.published, data.aws_ami.pinned)

  images = {
    for name, b in local.builds : name => merge(b, {
      ami = local.amis[name]
      # An AMI with no boot mode set gets the architecture's default: legacy
      # BIOS on x86_64, UEFI on arm64.
      boot_mode = try(
        local.ami_info[local.amis[name]].boot_mode != "" ? local.ami_info[local.amis[name]].boot_mode :
        local.ami_info[local.amis[name]].architecture == "arm64" ? "uefi" : "legacy-bios",
        null
      )
    })
  }

  # Boot modes that satisfy each catalog requirement. uefi-preferred boots
  # UEFI on every instance type that supports it, which is all Nitro and
  # metal types.
  acceptable_boot_modes = {
    uefi          = ["uefi", "uefi-preferred"]
    "legacy-bios" = ["legacy-bios", "uefi-preferred"]
  }
}
