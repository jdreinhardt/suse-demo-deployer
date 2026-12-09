output "images" {
  description = <<-EOT
    One resolved image per request, keyed like var.requests: key, ref
    ("<key>:<arch>"), arch, instance_type (as requested, may be null), pinned,
    name, transactional, mlm_base_channel, ssh_user, private,
    required_boot_mode (from the catalog), boot_mode (the AMI's effective
    one), ssm_parameter (null when pinned), and ami.
  EOT
  value       = local.images

  # Every check runs at plan time, before anything is created. Without them
  # the first symptom is RunInstances refusing the pairing halfway through an
  # apply, or an instance that never boots.
  precondition {
    condition = alltrue([for b in local.builds : b.pinned || b.ssm_parameter != null])
    error_message = format(
      "No AWS build in the catalog for: %s. Check the architecture, add the build under sources.aws.ssm_parameters in catalog/images.tfvars.json, or pin one with @ami-....",
      join(", ", [for name, b in local.builds : "${name} (${b.ref})" if !b.pinned && b.ssm_parameter == null]),
    )
  }

  precondition {
    condition = alltrue([for name, b in local.builds : b.ssm_parameter == null || local.amis[name] != null])
    error_message = format(
      "SSM parameter not published in %s for: %s. Vendor images publish everywhere; a private image (Harvester) exists only in the regions it was built in. Build it here, or pin an AMI from this region with <image>@ami-....",
      data.aws_region.current.region,
      join(", ", [for name, b in local.builds : "${name} (${b.ssm_parameter})" if b.ssm_parameter != null && local.amis[name] == null]),
    )
  }

  precondition {
    condition = alltrue([
      for r in local.resolved :
      r.instance_type == null || contains(data.aws_ec2_instance_type.requested[r.instance_type].supported_architectures, r.arch)
    ])
    error_message = format(
      "Image architecture and instance type disagree for: %s. Drop the :arch suffix to follow the instance type, or pick a type of that architecture.",
      join(", ", [
        for name, r in local.resolved : "${name} (${r.key}:${r.arch} on ${r.instance_type})"
        if r.instance_type != null && !contains(data.aws_ec2_instance_type.requested[r.instance_type].supported_architectures, r.arch)
      ]),
    )
  }

  # Catches a suffix that contradicts a pinned AMI, and a catalog parameter
  # that points at the wrong architecture.
  precondition {
    condition = alltrue([
      for name, b in local.builds :
      try(local.ami_info[local.amis[name]].architecture == b.arch, true)
    ])
    error_message = format(
      "AMI architecture does not match the image for: %s.",
      join(", ", [
        for name, b in local.builds : "${name} (${local.amis[name]} is ${local.ami_info[local.amis[name]].architecture}, wanted ${b.arch})"
        if !try(local.ami_info[local.amis[name]].architecture == b.arch, true)
      ]),
    )
  }

  precondition {
    condition = alltrue([
      for name, i in local.images :
      i.required_boot_mode == null || i.boot_mode == null || contains(lookup(local.acceptable_boot_modes, coalesce(i.required_boot_mode, "-"), [coalesce(i.required_boot_mode, "-")]), coalesce(i.boot_mode, "-"))
    ])
    error_message = format(
      "AMI boot mode is wrong for: %s. The catalog requires it for that image (sources.aws.boot_mode); Harvester, for one, no longer boots with legacy BIOS. Rebuild or re-register the AMI with that boot mode.",
      join(", ", [
        for name, i in local.images : "${name} (${i.ami} boots ${i.boot_mode}, needs ${i.required_boot_mode})"
        if i.required_boot_mode != null && i.boot_mode != null && !contains(lookup(local.acceptable_boot_modes, coalesce(i.required_boot_mode, "-"), [coalesce(i.required_boot_mode, "-")]), coalesce(i.boot_mode, "-"))
      ]),
    )
  }
}
