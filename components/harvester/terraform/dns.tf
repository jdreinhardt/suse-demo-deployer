# Private forward and reverse records, same pattern as rancher and
# mlm-clients. The cluster forms and registers without any of this - the nodes
# use addresses, not names - so these exist to make the demo legible: a
# management URL you can read out, and reverse lookups that answer.
locals {
  # 10.0.30.250 -> ["10", "0", "30", "250"], for the PTR names in the
  # 0.10.in-addr.arpa zone.
  vip_parts = split(".", local.vip_address)

  node_ip_parts = {
    for i, name in local.node_names :
    name => split(".", module.harvester.node_private_ips[i])
  }
}

# The management name. Points at the VIP rather than at a node, so it follows
# the VIP when vip-controller moves it, and it is in the cluster's certificate
# through additional_tls_sans.
#
# The record name is the first label of harvester_fqdn rather than a literal:
# that same local is what goes into the certificate and into the PTR record, so
# hardcoding the label here is how the forward record ends up naming something
# other than what the certificate covers.
resource "aws_route53_record" "harvester" {
  zone_id = var.networking.route53_zone_forward_id
  name    = split(".", local.harvester_fqdn)[0]
  type    = "A"
  ttl     = 300
  records = [local.vip_address]
}

resource "aws_route53_record" "harvester_reverse" {
  zone_id = var.networking.route53_zone_reverse_id
  name    = "${local.vip_parts[3]}.${local.vip_parts[2]}"
  type    = "PTR"
  ttl     = 300
  records = ["${local.harvester_fqdn}."]
}

resource "aws_route53_record" "node" {
  for_each = { for i, name in local.node_names : name => module.harvester.node_private_ips[i] }

  zone_id = var.networking.route53_zone_forward_id
  name    = each.key
  type    = "A"
  ttl     = 300
  records = [each.value]
}

resource "aws_route53_record" "node_reverse" {
  for_each = local.node_ip_parts

  zone_id = var.networking.route53_zone_reverse_id
  name    = "${each.value[3]}.${each.value[2]}"
  type    = "PTR"
  ttl     = 300
  records = ["${each.key}.${local.domain}."]
}
