locals {
  # Unset: what suits the node count. Three replicas need three nodes.
  replica_count = coalesce(var.harvester_replica_count, var.harvester_node_count == 1 ? 1 : 3)

  # Load balancer, target group and IAM names are unique per account (or per
  # region), so they carry the environment name; node hostnames live in the
  # environment's own private zone and do not need to.
  aws_name_prefix = "${var.env_name}-${var.harvester_name_prefix}"

  domain = var.networking.private_domain_name

  vpc_id      = var.networking.demo_vpc_id
  vpc_cidr    = var.networking.vpc_cidr_block
  subnet_id   = var.networking.harvester_subnet_id
  subnet_cidr = var.networking.harvester_subnet_cidr
  subnet_arn  = var.networking.harvester_subnet_arn

  route_table_ids = [
    var.networking.public_route_table_id,
    var.networking.private_route_table_id,
  ]

  # Derived from the subnet rather than taken as an address: the VIP has to be
  # free inside the subnet the nodes land in, so the subnet is the only thing
  # that can say what is valid. Assigned as a secondary private address on
  # whichever node holds it - inside a VPC an address only reaches an instance
  # if EC2 knows it is there, and kube-vip's ARP alone means nothing.
  vip_address = cidrhost(local.subnet_cidr, var.vip_host_number)

  # The management name, registered in the private zone (dns.tf) and added to
  # the cluster's certificate through the child module's additional_tls_sans.
  # Nothing has to use it - the VIP, the load balancer name and the Elastic IP
  # all work - but it is the name worth putting on a slide.
  harvester_fqdn = "virtualization.${local.domain}"

  # The VPC resolver, for the overlay's DHCP options. Always the VPC base plus
  # two.
  vpc_dns_server = cidrhost(local.vpc_cidr, 2)

  overlay_gateway = cidrhost(var.harvester_vm_overlay_cidr, 1)

  node_names = [for i in range(var.harvester_node_count) : "${var.harvester_name_prefix}-${i + 1}"]

  # /oem/aws/configure.sh in the AMI adds the EC2 key pair's public key to this
  # user. There is no other login.
  # The image to install, resolved from the shared catalog.
  harvester_image    = module.images.images["harvester"]
  harvester_ssh_user = local.harvester_image.ssh_user
}

# Picks the build matching harvester_instance_type's architecture (x86 or a
# Graviton .metal type), or the AMI pinned with harvester_image's @ami-...
# suffix. The plan fails by name if the parameter is not published in this
# region, or the AMI does not boot UEFI.
module "images" {
  source = "../../../catalog/resolver"

  image_catalog = var.image_catalog
  requests = {
    harvester = {
      image         = var.harvester_image
      instance_type = var.harvester_instance_type
    }
  }
}

# Shared by every node and authorises joining the cluster. Generated rather
# than configured: it is a per-deployment secret with no reason to be chosen by
# hand, and the alphabet the child module accepts is narrower than the default
# special set. It lives in this module's state in plain text either way - as
# does the copy in each instance's user-data - so protect the state bucket.
resource "random_password" "cluster_token" {
  length  = 32
  special = false
}

module "harvester" {
  source = "./modules/harvester-on-aws"

  # --- Image. Resolved above, so the child module's own SSM lookup is skipped.
  ami_id        = local.harvester_image.ami
  instance_type = var.harvester_instance_type

  # --- Placement, from the networking module
  vpc_id    = local.vpc_id
  subnet_id = local.subnet_id
  key_name  = var.keypair_name

  # --- Cluster shape
  node_count    = var.harvester_node_count
  replica_count = local.replica_count
  cluster_token = random_password.cluster_token.result
  name_prefix   = local.aws_name_prefix

  # --- Storage
  volume_size       = var.harvester_volume_size
  volume_type       = var.harvester_volume_type
  volume_iops       = var.harvester_volume_iops
  volume_throughput = var.harvester_volume_throughput

  # --- Addresses
  vip_address = local.vip_address
  admin_cidrs = var.ssh_allowed_ips

  # An internet-facing load balancer on 443 is how the management endpoint gets
  # a fixed public address: the module allocates an Elastic IP for it and lists
  # that address in the nodes' tls_sans. The VIP alone is private to the VPC.
  #
  # Verified against v1.9.1: the addresses do reach the install config, but the
  # certificate Harvester actually serves on 443 carries only the VIP and its
  # internal names. The UI is reachable on the Elastic IP and on the FQDN
  # regardless; the browser warning is unavoidable either way, since the
  # certificate is self-signed.
  management_nlb        = "internet-facing"
  control_plane_via_nlb = var.harvester_control_plane_via_nlb

  # The private Route53 name from dns.tf, passed through to the nodes' tls_sans
  # (see the note above on what Harvester actually serves). Static, derived
  # from the domain rather than from a created resource, so it feeds user-data
  # without a cycle.
  additional_tls_sans = [local.harvester_fqdn]

  # VIP failover. The controller watches kube-vip's lease and moves the VIP's
  # secondary private address to the elected node with one
  # AssignPrivateIpAddresses call, so it does not need the old node to be
  # alive. It is in the AMI either way; this is what makes node 1 deploy it at
  # first boot, and iam.tf is what gives it permission to do anything.
  vip_controller       = true
  iam_instance_profile = aws_iam_instance_profile.node.name

  # Both only matter for reaching guest VM addresses from the VPC, and both are
  # inert without the route in this file.
  overlay_client_cidr       = var.harvester_vm_overlay_enabled ? local.vpc_cidr : ""
  disable_source_dest_check = var.harvester_vm_overlay_enabled

  password_hash = var.harvester_password_hash
}

# The VPC route that carries traffic for the overlay CIDR to a Harvester node,
# which then forwards it to the guest VM. One route per route table, so every
# subnet in the VPC can reach the guests, not just the Harvester subnet.
#
# It targets node 1 at creation and is then vip-controller's to manage:
# ReplaceRoute repoints it at whichever node holds the VIP, so the route
# survives losing node 1. That is drift Terraform must not undo, hence
# ignore_changes - and it is also why the controller only ever repoints a route
# that already exists, rather than creating one.
resource "aws_route" "vm_overlay" {
  for_each = var.harvester_vm_overlay_enabled ? toset(local.route_table_ids) : []

  route_table_id         = each.value
  destination_cidr_block = var.harvester_vm_overlay_cidr
  network_interface_id   = module.harvester.node_primary_eni_ids[0]

  lifecycle {
    ignore_changes = [network_interface_id]
  }
}

# Routed to a node's ENI, so an address the VPC already owns would never leave
# the subnet it was sent from - the local route always wins.
check "vm_overlay_cidr_is_outside_the_vpc" {
  assert {
    condition = (
      !var.harvester_vm_overlay_enabled ||
      !(
        cidrcontains(local.vpc_cidr, cidrhost(var.harvester_vm_overlay_cidr, 0)) ||
        cidrcontains(var.harvester_vm_overlay_cidr, cidrhost(local.vpc_cidr, 0))
      )
    )
    error_message = format(
      "harvester_vm_overlay_cidr %s overlaps the VPC's own %s. A VPC's local route always wins over a route to an ENI, so traffic for an overlapping overlay never leaves the sending subnet. Pick a CIDR outside the VPC, such as 10.60.0.0/24.",
      var.harvester_vm_overlay_cidr,
      local.vpc_cidr,
    )
  }
}

# Longhorn's replica count is fixed by node 1 at bootstrap and cannot be
# changed afterwards, so the wrong pairing is only fixable by rebuilding the
# cluster. A check rather than a precondition: three replicas on one node is a
# legitimate thing to ask for if you intend to add nodes before putting data
# on it.
check "replica_count_suits_the_node_count" {
  assert {
    condition     = var.harvester_node_count > 1 || local.replica_count == 1
    error_message = "harvester_node_count is 1 but harvester_replica_count is ${local.replica_count}: every volume stays degraded until the cluster has that many nodes, and the count is immutable after bootstrap. Set harvester_replica_count = 1 for a single-node cluster."
  }
}
