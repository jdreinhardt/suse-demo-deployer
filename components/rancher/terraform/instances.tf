# Feeds the burstable-credit setting and the sizing checks, keyed by distinct
# type so overlapping choices cost one lookup. The image resolver looks the
# types up again for their architecture; both reads are free.
data "aws_ec2_instance_type" "selected" {
  for_each = toset(concat(
    [var.rancher_instance_type],
    [for name, cfg in var.clusters : coalesce(cfg.instance_type, var.node_instance_type)],
  ))

  instance_type = each.value
}
