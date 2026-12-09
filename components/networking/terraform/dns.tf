resource "aws_route53_zone" "private_forward_zone" {
  name = var.private_domain_name

  vpc {
    vpc_id = aws_vpc.demos.id
  }
}

resource "aws_route53_zone" "private_reverse_zone" {
  name = "0.10.in-addr.arpa"

  vpc {
    vpc_id = aws_vpc.demos.id
  }
}

resource "aws_ec2_managed_prefix_list" "allowed_ssh_prefix_list" {
  name           = "Allowed IPs for SSH"
  address_family = "IPv4"
  max_entries    = max(length(var.ssh_allowed_ips), 10)

  tags = {
    Name = "demo-allow-ssh-prefix-list"
  }
}

resource "aws_ec2_managed_prefix_list_entry" "ssh_allow_list" {
  for_each       = toset(var.ssh_allowed_ips)
  prefix_list_id = aws_ec2_managed_prefix_list.allowed_ssh_prefix_list.id
  cidr           = each.value
}
