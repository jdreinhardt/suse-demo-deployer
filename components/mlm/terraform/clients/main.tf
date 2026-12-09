# Resolves each client's image name ("sles-16.0", "sles-16.0:arm64") against
# the shared catalog (catalog/README.md). Any catalog image with a public AWS
# build is accepted: MLM manages all of them.
module "images" {
  source = "../../../../catalog/resolver"

  image_catalog = var.image_catalog
  requests = {
    for name, c in var.clients : name => {
      image         = c.image
      instance_type = c.instance_type
    }
  }
}

locals {
  # Used when a client sets no instance_type: the architecture then comes from
  # the image name's suffix, or x86_64 without one.
  default_instance_types = {
    x86_64 = "t3.small"
    arm64  = "t4g.small"
  }

  client_cloud_init_template = "${path.module}/templates/cloud-init.yaml.tftpl"

  domain = var.networking.private_domain_name

  # Per-client values that do not depend on the instances existing yet. Keyed by
  # the same names as var.clients, so each resource looks up its own entry with
  # local.client_config[each.key].
  client_config = {
    for name, cfg in var.clients : name => {
      image         = module.images.images[name].ref
      ami           = module.images.images[name].ami
      arch          = module.images.images[name].arch
      base_channel  = module.images.images[name].mlm_base_channel
      transactional = module.images.images[name].transactional
      instance_type = coalesce(cfg.instance_type, local.default_instance_types[module.images.images[name].arch])
      ssh_user      = coalesce(cfg.ssh_user, module.images.images[name].ssh_user)
      fqdn          = "${name}.${local.domain}"
      # One MLM activation key per image build, since the key carries the base
      # channel. Dots are dropped to stay within the characters keys allow.
      activation_key = "${replace(module.images.images[name].key, "/[^A-Za-z0-9_-]/", "")}-${module.images.images[name].arch}"
    }
  }

  # Derived from the created instances, so this one depends on the resource
  # rather than on var.clients. 10.0.1.5 -> ["10", "0", "1", "5"].
  client_ip_parts = {
    for name, instance in aws_instance.client : name => split(".", instance.private_ip)
  }
}

resource "aws_instance" "client" {
  for_each = var.clients

  ami       = local.client_config[each.key].ami
  subnet_id = var.networking.mlm_client_subnet_id
  vpc_security_group_ids = [
    var.networking.mlm_client_sg_id,
  ]

  instance_type = local.client_config[each.key].instance_type
  key_name      = var.keypair_name

  lifecycle {
    # The SSM parameter moves when the publisher releases a new image; without
    # this an unrelated apply would propose replacing every client.
    ignore_changes = [ami]
  }

  user_data = templatefile(local.client_cloud_init_template, {
    hostname                 = each.key
    fqdn                     = local.client_config[each.key].fqdn
    mlm_bootstrap_public_key = var.mlm_server.registration_public_key
  })

  tags = {
    Name = each.key
  }
}

resource "aws_route53_record" "client" {
  for_each = aws_instance.client

  zone_id = var.networking.route53_zone_forward_id
  name    = each.key
  type    = "A"
  ttl     = 300
  records = [each.value.private_ip]
}

resource "aws_route53_record" "client_reverse" {
  for_each = aws_instance.client

  zone_id = var.networking.route53_zone_reverse_id
  name    = "${local.client_ip_parts[each.key][3]}.${local.client_ip_parts[each.key][2]}"
  type    = "PTR"
  ttl     = 300
  records = ["${local.client_config[each.key].fqdn}."]
}
