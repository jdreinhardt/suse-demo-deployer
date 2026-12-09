resource "aws_security_group" "mlm_host_sg" {
  name        = "mlm_host_sg"
  description = "Default SG to be used for MLM subnet"
  vpc_id      = aws_vpc.demos.id

  tags = {
    Name = "MLM Host SG"
  }
}

resource "aws_vpc_security_group_egress_rule" "mlm_default" {
  security_group_id = aws_security_group.mlm_host_sg.id

  ip_protocol = -1
  cidr_ipv4   = "0.0.0.0/0"
}

resource "aws_vpc_security_group_ingress_rule" "mlm_ssh" {
  security_group_id = aws_security_group.mlm_host_sg.id

  ip_protocol    = "tcp"
  prefix_list_id = aws_ec2_managed_prefix_list.allowed_ssh_prefix_list.id
  from_port      = 22
  to_port        = 22
}

resource "aws_vpc_security_group_ingress_rule" "mlm_http" {
  security_group_id = aws_security_group.mlm_host_sg.id

  ip_protocol = "tcp"
  cidr_ipv4   = "0.0.0.0/0"
  from_port   = 80
  to_port     = 80
}

resource "aws_vpc_security_group_ingress_rule" "mlm_https" {
  security_group_id = aws_security_group.mlm_host_sg.id

  ip_protocol = "tcp"
  cidr_ipv4   = "0.0.0.0/0"
  from_port   = 443
  to_port     = 443
}

resource "aws_vpc_security_group_ingress_rule" "mlm_from_clients" {
  security_group_id = aws_security_group.mlm_host_sg.id

  ip_protocol                  = -1
  referenced_security_group_id = aws_security_group.mlm_client_sg.id
}

resource "aws_security_group" "mlm_client_sg" {
  name        = "mlm_client_sg"
  description = "Default SG to be used for clients on MLM subnet"
  vpc_id      = aws_vpc.demos.id

  tags = {
    Name = "MLM Client SG"
  }
}

resource "aws_vpc_security_group_egress_rule" "mlm_client_default" {
  security_group_id = aws_security_group.mlm_client_sg.id

  ip_protocol = -1
  cidr_ipv4   = "0.0.0.0/0"
}

resource "aws_vpc_security_group_ingress_rule" "mlm_client_from_server" {
  security_group_id = aws_security_group.mlm_client_sg.id

  ip_protocol                  = -1
  referenced_security_group_id = aws_security_group.mlm_host_sg.id
}

resource "aws_security_group" "rancher_host_sg" {
  name        = "rancher_host_sg"
  description = "Default SG to be used for Rancher subnet"
  vpc_id      = aws_vpc.demos.id

  tags = {
    Name = "Rancher Host SG"
  }
}

resource "aws_vpc_security_group_egress_rule" "rancher_default" {
  security_group_id = aws_security_group.rancher_host_sg.id

  ip_protocol = -1
  cidr_ipv4   = "0.0.0.0/0"
}

resource "aws_vpc_security_group_ingress_rule" "rancher_ssh" {
  security_group_id = aws_security_group.rancher_host_sg.id

  ip_protocol    = "tcp"
  prefix_list_id = aws_ec2_managed_prefix_list.allowed_ssh_prefix_list.id
  from_port      = 22
  to_port        = 22
}

resource "aws_vpc_security_group_ingress_rule" "rancher_http" {
  security_group_id = aws_security_group.rancher_host_sg.id

  ip_protocol = "tcp"
  cidr_ipv4   = "0.0.0.0/0"
  from_port   = 80
  to_port     = 80
}

resource "aws_vpc_security_group_ingress_rule" "rancher_https" {
  security_group_id = aws_security_group.rancher_host_sg.id

  ip_protocol = "tcp"
  cidr_ipv4   = "0.0.0.0/0"
  from_port   = 443
  to_port     = 443
}

# Cluster traffic between hosts in the Rancher subnet. k3s and RKE2 need a
# spread of ports between their nodes (6443 apiserver, 9345 RKE2 supervisor,
# 2379/2380 etcd, 8472 VXLAN, 10250 kubelet, plus CNI), and the Rancher server
# talks to every downstream node agent. One self-referencing rule covers the
# lot without enumerating ports that change between distro versions - this is
# east-west traffic inside a single demo subnet, not an exposed boundary.
resource "aws_vpc_security_group_ingress_rule" "rancher_intra" {
  security_group_id = aws_security_group.rancher_host_sg.id

  ip_protocol                  = -1
  referenced_security_group_id = aws_security_group.rancher_host_sg.id
}

# Direct kubectl against a downstream cluster's API, scoped to the same IPs
# allowed to SSH. Not needed to drive the clusters from the Rancher UI, which
# proxies through 443 on the Rancher server - this is for the demo operator.
resource "aws_vpc_security_group_ingress_rule" "rancher_kube_api" {
  security_group_id = aws_security_group.rancher_host_sg.id

  ip_protocol    = "tcp"
  prefix_list_id = aws_ec2_managed_prefix_list.allowed_ssh_prefix_list.id
  from_port      = 6443
  to_port        = 6443
}

# Rancher's HTTPS endpoint, reachable from anywhere inside the VPC.
#
# The self-referencing rule above only covers hosts in this security group.
# An EKS node group Rancher provisions, or a Harvester deployed into the same
# subnet, gets its own group - and its cattle-cluster-agent has to reach
# Rancher's server-url to register. This is the rule that lets that work
# without a public hostname.
#
# With that in place, the rancher_http / rancher_https rules above (80 and 443
# from 0.0.0.0/0) are only needed for a public hostname: 80 for the Let's
# Encrypt ACME challenge, 443 for browsing the UI from outside. On a private
# hostname both can be narrowed to allowed_ssh_prefix_list.
resource "aws_vpc_security_group_ingress_rule" "rancher_https_vpc" {
  security_group_id = aws_security_group.rancher_host_sg.id

  ip_protocol = "tcp"
  cidr_ipv4   = aws_vpc.demos.cidr_block
  from_port   = 443
  to_port     = 443
}
