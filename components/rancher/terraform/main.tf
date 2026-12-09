# Resolves the server's and every node's image name ("sles-16.0", or
# "sles-16.0:arm64") against the shared catalog (catalog/README.md). Without a
# suffix each follows its instance type's architecture. variables.tf limits
# the names to the SUSE images the roles support.
module "images" {
  source = "../../../catalog/resolver"

  image_catalog = var.image_catalog
  requests = merge(
    {
      rancher = {
        image         = var.rancher_image
        instance_type = var.rancher_instance_type
      }
    },
    {
      for node, cfg in local.nodes : node => {
        image         = cfg.image
        instance_type = cfg.instance_type
      }
    },
  )
}

locals {
  # Per-distro image default when a cluster does not name one.
  #
  # SLES 16 for both, deliberately. On a *downstream* node the distro is
  # installed by rancher-system-agent, not by this repo, so the install method
  # is Rancher's choice and cannot be pinned to rpm the way the Rancher
  # server's own RKE2 can. On a transactional image that means whatever the
  # agent stages needs a reboot before it is active, which the Ansible role
  # does handle but which is the less-travelled path. Set image per cluster
  # to put one on SLE Micro anyway.
  default_image = {
    k3s  = "sles-16.0"
    rke2 = "sles-16.0"
  }

  domain = var.networking.private_domain_name

  subnet_id = var.networking.rancher_subnet_id
  sg_ids    = [var.networking.rancher_sg_id]

  cloud_init_template = "${path.module}/templates/cloud-init.yaml.tftpl"

  # Per-cluster values resolved from var.clusters, so each node and the
  # inventory read one place instead of re-deriving defaults.
  cluster_config = {
    for name, cfg in var.clusters : name => {
      distro             = cfg.distro
      node_count         = cfg.node_count
      kubernetes_version = cfg.kubernetes_version
      image              = coalesce(cfg.image, local.default_image[cfg.distro])
      instance_type      = coalesce(cfg.instance_type, var.node_instance_type)
      nodes              = [for i in range(cfg.node_count) : "${name}-${i + 1}"]
      storage            = coalesce(cfg.storage, cfg.distro == "rke2" ? "longhorn" : "none")
    }
  }

  # One row per downstream node, keyed by hostname, flattened from the
  # clusters so a single aws_instance resource covers all of them. Every node
  # is an etcd + control plane + worker member of its cluster, which is what
  # makes an odd node_count a quorum.
  nodes = merge([
    for name, cfg in local.cluster_config : {
      for node in cfg.nodes : node => {
        cluster       = name
        distro        = cfg.distro
        image         = cfg.image
        instance_type = cfg.instance_type
      }
    }
  ]...)

  # 10.0.20.5 -> ["10", "0", "20", "5"], for the PTR records. Derived from the
  # created instances, so it depends on the resources rather than on the vars.
  rancher_ip_parts = split(".", aws_instance.rancher.private_ip)
  node_ip_parts = {
    for name, instance in aws_instance.node : name => split(".", instance.private_ip)
  }

  # Rancher is reached at a name, which every agent verifies the certificate
  # against: by default the private Route 53 name, or with
  # rancher_public_hostname an sslip.io name for Let's Encrypt. A cluster
  # outside the VPC cannot resolve the private name; see
  # docs/decisions/0004-rancher-server-url-is-a-hostname.md.
  rancher_private_fqdn  = "rancher.${local.domain}"
  rancher_public_fqdn   = "rancher.${replace(aws_eip.rancher.public_ip, ".", "-")}.sslip.io"
  rancher_hostname_auto = var.rancher_public_hostname ? local.rancher_public_fqdn : local.rancher_private_fqdn
  rancher_hostname      = var.rancher_hostname != "" ? var.rancher_hostname : local.rancher_hostname_auto

  # Derived, because the wrong pairing fails in a confusing way: ACME against
  # a private name times out on the challenge rather than erroring clearly.
  rancher_tls_source = (
    var.rancher_tls_source != "" ? var.rancher_tls_source :
    var.rancher_public_hostname && var.rancher_hostname == "" ? "letsEncrypt" : "rancher"
  )
}

resource "aws_instance" "rancher" {
  ami           = module.images.images["rancher"].ami
  instance_type = var.rancher_instance_type
  key_name      = var.keypair_name

  subnet_id              = local.subnet_id
  vpc_security_group_ids = local.sg_ids

  # The Elastic IP below is the address that matters; the launch-time public IP
  # is replaced by it. The subnet assigns one either way.
  associate_public_ip_address = true

  root_block_device {
    volume_type = "gp3"
    volume_size = var.rancher_root_volume_gb
  }

  dynamic "credit_specification" {
    for_each = data.aws_ec2_instance_type.selected[var.rancher_instance_type].burstable_performance_supported ? [1] : []
    content {
      cpu_credits = var.cpu_credits
    }
  }

  user_data = templatefile(local.cloud_init_template, {
    hostname = "rancher"
    fqdn     = "rancher.${local.domain}"
  })

  lifecycle {
    # The SSM parameter moves when SUSE publishes a new image. Without this,
    # an unrelated apply weeks later would propose replacing a live Rancher.
    ignore_changes = [ami]
  }

  tags = {
    Name = "rancher"
    Role = "rancher-server"
  }
}

# A stable address for the Rancher URL. An Elastic IP attached to a running
# instance carries no hourly charge; this one exists so rancher_hostname (and
# therefore the Let's Encrypt certificate and every downstream agent's
# server-url) does not change when the instance is stopped and started.
resource "aws_eip" "rancher" {
  domain   = "vpc"
  instance = aws_instance.rancher.id

  tags = {
    Name = "rancher-server"
  }
}

resource "aws_instance" "node" {
  for_each = local.nodes

  ami           = module.images.images[each.key].ami
  instance_type = each.value.instance_type
  key_name      = var.keypair_name

  subnet_id              = local.subnet_id
  vpc_security_group_ids = local.sg_ids

  associate_public_ip_address = true

  root_block_device {
    volume_type = "gp3"
    volume_size = var.node_root_volume_gb
  }

  dynamic "credit_specification" {
    for_each = data.aws_ec2_instance_type.selected[each.value.instance_type].burstable_performance_supported ? [1] : []
    content {
      cpu_credits = var.cpu_credits
    }
  }

  user_data = templatefile(local.cloud_init_template, {
    hostname = each.key
    fqdn     = "${each.key}.${local.domain}"
  })

  lifecycle {
    ignore_changes = [ami]
  }

  tags = {
    Name    = each.key
    Role    = "${each.value.distro}-node"
    Cluster = each.value.cluster
  }
}

# Private forward and reverse records, same pattern as mlm-clients. Nodes
# reach each other and the Rancher server by private IP, so these are for
# legibility on the hosts rather than for cluster formation.
resource "aws_route53_record" "rancher" {
  zone_id = var.networking.route53_zone_forward_id
  name    = "rancher"
  type    = "A"
  ttl     = 300
  records = [aws_instance.rancher.private_ip]
}

resource "aws_route53_record" "rancher_reverse" {
  zone_id = var.networking.route53_zone_reverse_id
  name    = "${local.rancher_ip_parts[3]}.${local.rancher_ip_parts[2]}"
  type    = "PTR"
  ttl     = 300
  records = ["rancher.${local.domain}."]
}

resource "aws_route53_record" "node" {
  for_each = aws_instance.node

  zone_id = var.networking.route53_zone_forward_id
  name    = each.key
  type    = "A"
  ttl     = 300
  records = [each.value.private_ip]
}

resource "aws_route53_record" "node_reverse" {
  for_each = aws_instance.node

  zone_id = var.networking.route53_zone_reverse_id
  name    = "${local.node_ip_parts[each.key][3]}.${local.node_ip_parts[each.key][2]}"
  type    = "PTR"
  ttl     = 300
  records = ["${each.key}.${local.domain}."]
}

# Rancher's documented "Small" tier is 4 vCPU / 16 GB per upstream node, and
# it covers up to 150 clusters. A check block rather than a precondition: a
# smaller server is a legitimate choice for a throwaway single-cluster test,
# it just should not be silent when several clusters will be attached.
check "rancher_server_meets_rancher_sizing_floor" {
  assert {
    condition = (
      data.aws_ec2_instance_type.selected[var.rancher_instance_type].default_vcpus >= 4 &&
      data.aws_ec2_instance_type.selected[var.rancher_instance_type].memory_size >= 16384
    )
    error_message = format(
      "rancher_instance_type %s is %d vCPU / %d MiB, below Rancher's documented Small tier (4 vCPU / 16 GB per upstream node). Fine for a one-cluster test; expect pressure once the local cluster plus several downstream and imported clusters are attached.",
      var.rancher_instance_type,
      data.aws_ec2_instance_type.selected[var.rancher_instance_type].default_vcpus,
      data.aws_ec2_instance_type.selected[var.rancher_instance_type].memory_size,
    )
  }
}

# Burstable CPU credits are a real failure mode for the Rancher server, which
# carries continuous load rather than bursts. Downstream nodes are mostly
# idle, so this only warns about the server.
check "rancher_server_not_credit_limited" {
  assert {
    condition = (
      !data.aws_ec2_instance_type.selected[var.rancher_instance_type].burstable_performance_supported ||
      var.cpu_credits == "unlimited"
    )
    error_message = format(
      "rancher_instance_type %s is burstable and cpu_credits is %q. A Rancher server with several clusters attached runs above the T-family baseline continuously, so it will exhaust credits and throttle. Use an m-class type, or cpu_credits = \"unlimited\".",
      var.rancher_instance_type,
      var.cpu_credits,
    )
  }
}

# Let's Encrypt has to reach the name over the public internet. Asking for it
# on a private or custom name is accepted here but will sit on the ACME
# challenge instead of failing cleanly, so it is worth saying so at plan time.
check "rancher_tls_source_is_reachable" {
  assert {
    condition = (
      local.rancher_tls_source != "letsEncrypt" ||
      local.rancher_hostname == local.rancher_public_fqdn
    )
    error_message = format(
      "rancher_tls_source is letsEncrypt but Rancher is served at %s, which is not the public sslip.io name. The ACME HTTP-01 challenge needs a publicly resolvable name answering on port 80; it will hang rather than fail. Set rancher_public_hostname = true, or use tls source \"rancher\" or \"secret\".",
      local.rancher_hostname,
    )
  }
}
