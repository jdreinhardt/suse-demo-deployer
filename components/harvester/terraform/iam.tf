# The instance role vip-controller needs to move the VIP (and, with the VM
# overlay on, its route). The upstream module creates no IAM, and without it
# the VIP never fails over. Every pod on a node can assume this role (IMDS
# hop limit 2), so keep it this small. See
# docs/decisions/0005-harvester-vip-controller-role.md.
data "aws_iam_policy_document" "node_assume_role" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "vip_controller" {
  statement {
    sid    = "FindVipHolder"
    effect = "Allow"
    actions = [
      "ec2:DescribeNetworkInterfaces",
    ]
    # Describe calls take no resource-level permissions.
    resources = ["*"]
  }

  # Scoped to the Harvester subnet, so the role cannot move an address onto an
  # interface anywhere else in the VPC.
  statement {
    sid    = "ClaimVipInClusterSubnet"
    effect = "Allow"
    actions = [
      "ec2:AssignPrivateIpAddresses",
    ]
    resources = [
      "arn:${data.aws_partition.current.partition}:ec2:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:network-interface/*",
    ]

    condition {
      test     = "StringEquals"
      variable = "ec2:Subnet"
      values   = [local.subnet_arn]
    }
  }

  dynamic "statement" {
    for_each = var.harvester_vm_overlay_enabled ? [1] : []

    content {
      sid    = "ReadRouteTables"
      effect = "Allow"
      actions = [
        "ec2:DescribeRouteTables",
      ]
      resources = ["*"]
    }
  }

  # ReplaceRoute cannot be scoped to a single destination CIDR, only to the
  # table - the broader grant the upstream readme calls out, because a route
  # table may be shared by several subnets. Listing the tables explicitly is
  # the limit that is available.
  dynamic "statement" {
    for_each = var.harvester_vm_overlay_enabled ? [1] : []

    content {
      sid    = "RepointListedRouteTables"
      effect = "Allow"
      actions = [
        "ec2:ReplaceRoute",
      ]
      resources = [
        for id in local.route_table_ids :
        "arn:${data.aws_partition.current.partition}:ec2:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:route-table/${id}"
      ]
    }
  }
}

resource "aws_iam_role" "node" {
  name               = "${local.aws_name_prefix}-node"
  assume_role_policy = data.aws_iam_policy_document.node_assume_role.json

  tags = {
    Name = "${local.aws_name_prefix}-node"
  }
}

resource "aws_iam_role_policy" "vip_controller" {
  name   = "vip-controller"
  role   = aws_iam_role.node.id
  policy = data.aws_iam_policy_document.vip_controller.json
}

resource "aws_iam_instance_profile" "node" {
  name = "${local.aws_name_prefix}-node"
  role = aws_iam_role.node.name

  tags = {
    Name = "${local.aws_name_prefix}-node"
  }
}
