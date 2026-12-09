# An EKS cluster inside the demo VPC, so its pods resolve Rancher's private
# name through the VPC's own resolver and reach Rancher at its private
# address. Built in a VPC of its own (Rancher's default when creating EKS from
# its UI), the cluster provisions and then never registers: the private zone
# is not associated there.

data "aws_partition" "current" {}
data "aws_default_tags" "current" {}

locals {
  cluster_name = "${var.env_name}-eks"
  arm          = contains(data.aws_ec2_instance_type.node.supported_architectures, "arm64")
  azs          = slice(sort(data.aws_ec2_instance_type_offerings.node.locations), 0, min(length(var.subnet_cidrs), length(data.aws_ec2_instance_type_offerings.node.locations)))
  policy       = "arn:${data.aws_partition.current.partition}:iam::aws:policy"
}

data "aws_ec2_instance_type" "node" {
  instance_type = var.node_instance_type
}

# Only zones that offer the node type, so a node group never waits on a zone
# that cannot launch it.
data "aws_ec2_instance_type_offerings" "node" {
  location_type = "availability-zone"

  filter {
    name   = "instance-type"
    values = [var.node_instance_type]
  }
}

# --- Subnets --------------------------------------------------------------

resource "aws_subnet" "eks" {
  count = length(var.subnet_cidrs)

  vpc_id            = var.networking.demo_vpc_id
  cidr_block        = var.subnet_cidrs[count.index]
  availability_zone = local.azs[count.index % length(local.azs)]

  tags = {
    Name                              = "${local.cluster_name}-${local.azs[count.index % length(local.azs)]}"
    "kubernetes.io/role/internal-elb" = "1"
  }

  lifecycle {
    precondition {
      condition     = length(local.azs) >= 2
      error_message = "${var.node_instance_type} is offered in fewer than two availability zones here; EKS needs two."
    }
  }
}

resource "aws_route_table_association" "eks" {
  count = length(var.subnet_cidrs)

  subnet_id      = aws_subnet.eks[count.index].id
  route_table_id = var.networking.private_route_table_id
}

# --- IAM ------------------------------------------------------------------

resource "aws_iam_role" "cluster" {
  name = "${local.cluster_name}-cluster"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "eks.amazonaws.com" }
      Action    = ["sts:AssumeRole", "sts:TagSession"]
    }]
  })
}

resource "aws_iam_role_policy_attachment" "cluster" {
  role       = aws_iam_role.cluster.name
  policy_arn = "${local.policy}/AmazonEKSClusterPolicy"
}

resource "aws_iam_role" "node" {
  name = "${local.cluster_name}-node"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

# The EBS CSI policy is on the node role rather than a pod identity, which
# keeps the cluster to one role for everything running on the nodes. Fine for
# a demo; a production cluster would scope it to the driver's service account.
resource "aws_iam_role_policy_attachment" "node" {
  for_each = toset([
    "AmazonEKSWorkerNodePolicy",
    "AmazonEKS_CNI_Policy",
    "AmazonEC2ContainerRegistryReadOnly",
    "service-role/AmazonEBSCSIDriverPolicy",
  ])

  role       = aws_iam_role.node.name
  policy_arn = "${local.policy}/${each.value}"
}

# --- Cluster --------------------------------------------------------------

# The API's private endpoint, for Rancher: its server is in the VPC, so it
# applies the registration manifest there.
resource "aws_security_group" "api" {
  name        = "${local.cluster_name}-api"
  description = "Kubernetes API from inside the demo VPC"
  vpc_id      = var.networking.demo_vpc_id

  tags = {
    Name = "${local.cluster_name}-api"
  }
}

resource "aws_vpc_security_group_ingress_rule" "api_vpc" {
  security_group_id = aws_security_group.api.id
  description       = "Kubernetes API from the demo VPC"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = var.networking.vpc_cidr_block
}

resource "aws_eks_cluster" "this" {
  name     = local.cluster_name
  role_arn = aws_iam_role.cluster.arn
  version  = var.kubernetes_version

  # Access entries, not the aws-auth ConfigMap: whoever creates the cluster
  # is its admin, and admin_principal_arns adds others without editing
  # anything inside the cluster.
  access_config {
    authentication_mode                         = "API"
    bootstrap_cluster_creator_admin_permissions = true
  }

  vpc_config {
    subnet_ids              = aws_subnet.eks[*].id
    security_group_ids      = [aws_security_group.api.id]
    endpoint_private_access = true
    endpoint_public_access  = true
    public_access_cidrs     = var.api_public_cidrs
  }

  # A version past standard support moves to extended support automatically,
  # at six times the hourly price. STANDARD makes EKS upgrade it instead.
  upgrade_policy {
    support_type = "STANDARD"
  }

  depends_on = [aws_iam_role_policy_attachment.cluster]
}

resource "aws_eks_access_entry" "admin" {
  for_each = toset(var.admin_principal_arns)

  cluster_name  = aws_eks_cluster.this.name
  principal_arn = each.value
}

resource "aws_eks_access_policy_association" "admin" {
  for_each = toset(var.admin_principal_arns)

  cluster_name  = aws_eks_cluster.this.name
  principal_arn = each.value
  policy_arn    = "arn:${data.aws_partition.current.partition}:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy"

  access_scope {
    type = "cluster"
  }

  depends_on = [aws_eks_access_entry.admin]
}

# --- Nodes ----------------------------------------------------------------

# Only so the instances, their volumes and ENIs carry the environment's tags:
# a managed node group does not pass its own tags on, and 'suse-demo sweep' finds
# leftovers by tag. The image still comes from the node group's ami_type.
resource "aws_launch_template" "node" {
  name_prefix = "${local.cluster_name}-node-"

  # Pods (the EBS CSI controller among them) reach the instance metadata
  # service through one extra hop.
  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 2
  }

  dynamic "tag_specifications" {
    for_each = ["instance", "volume", "network-interface"]
    content {
      resource_type = tag_specifications.value
      tags          = merge(data.aws_default_tags.current.tags, { Name = "${local.cluster_name}-node" })
    }
  }
}

resource "aws_eks_node_group" "default" {
  cluster_name    = aws_eks_cluster.this.name
  node_group_name = "default"
  node_role_arn   = aws_iam_role.node.arn
  subnet_ids      = aws_subnet.eks[*].id
  instance_types  = [var.node_instance_type]
  ami_type        = local.arm ? "AL2023_ARM_64_STANDARD" : "AL2023_x86_64_STANDARD"

  launch_template {
    id      = aws_launch_template.node.id
    version = aws_launch_template.node.latest_version
  }

  scaling_config {
    desired_size = var.node_count
    min_size     = var.node_count
    max_size     = var.node_count
  }

  update_config {
    max_unavailable = 1
  }

  depends_on = [aws_iam_role_policy_attachment.node, aws_route_table_association.eks]
}

# Persistent volumes. EKS no longer provisions EBS volumes without the CSI
# driver, so a PVC would sit Pending. Volumes it creates carry the
# environment's tags: they outlive the cluster if their PVCs are not deleted
# first, and 'suse-demo sweep --delete' then removes them.
resource "aws_eks_addon" "ebs_csi" {
  cluster_name = aws_eks_cluster.this.name
  addon_name   = "aws-ebs-csi-driver"

  configuration_values = jsonencode({
    controller = {
      extraVolumeTags = data.aws_default_tags.current.tags
    }
  })

  depends_on = [aws_eks_node_group.default]
}
