# Public access to the Harvester management UI, added to the groups the child
# module creates rather than by widening admin_cidrs - which would open SSH and
# the Kubernetes API with it.
#
# TWO rules, not one, and both are required. A Network Load Balancer with
# instance targets preserves the client IP, and that cannot be turned off for
# instance targets: a browser's packets arrive at the node carrying the
# browser's own address, not the load balancer's. So opening the load
# balancer's group alone would let the connection in at the balancer and then
# have it dropped at the node, which looks exactly like a broken listener.
#
# The child module's own rule on the nodes' group covers only health checks,
# which do come from the balancer's addresses - its comment says as much, and
# notes that admin_cidrs is what controls client access at the node. This is
# what changes that for one port.

resource "aws_vpc_security_group_ingress_rule" "ui_via_nlb" {
  for_each = toset(var.harvester_ui_allowed_cidrs)

  security_group_id = module.harvester.nlb_security_group_id
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = each.value
  description       = "Harvester UI from ${each.value}"
}

resource "aws_vpc_security_group_ingress_rule" "ui_at_nodes" {
  for_each = toset(var.harvester_ui_allowed_cidrs)

  security_group_id = module.harvester.security_group_id
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = each.value
  description       = "Harvester UI from ${each.value} (client IP is preserved by the NLB)"
}
