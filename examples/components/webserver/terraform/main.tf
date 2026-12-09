# The module is copied to components/<name>/<module> beside catalog/ before
# it runs, whatever the component's source, so this relative path holds for
# a module one folder below the component.
module "images" {
  source = "../../../catalog/resolver"

  image_catalog = var.image_catalog
  requests = {
    server = { image = var.image, instance_type = var.instance_type }
  }
}

locals {
  image = module.images.images["server"]
}

resource "aws_security_group" "web" {
  name_prefix = "${var.env_name}-webserver-"
  description = "Web server: SSH and HTTP from the admin addresses"
  vpc_id      = var.networking.demo_vpc_id

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_vpc_security_group_ingress_rule" "admin" {
  for_each = { for pair in setproduct(var.admin_cidrs, [22, 80]) : "${pair[0]}:${pair[1]}" => pair }

  security_group_id = aws_security_group.web.id
  cidr_ipv4         = each.value[0]
  ip_protocol       = "tcp"
  from_port         = each.value[1]
  to_port           = each.value[1]
}

resource "aws_vpc_security_group_egress_rule" "all" {
  security_group_id = aws_security_group.web.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

resource "aws_instance" "web" {
  ami                    = local.image.ami
  instance_type          = var.instance_type
  subnet_id              = var.networking.rancher_subnet_id # public, with public IPs on launch
  vpc_security_group_ids = [aws_security_group.web.id]
  key_name               = var.keypair_name

  metadata_options {
    http_tokens = "required"
  }

  root_block_device {
    volume_type = "gp3"
    volume_size = 20
    encrypted   = true
  }

  tags = {
    Name = "${var.env_name}-webserver"
  }
}
