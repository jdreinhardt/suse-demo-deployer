
resource "aws_vpc" "demos" {
  cidr_block           = "10.0.0.0/16"
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = {
    Name = "${var.env_name}-demos"
  }
}

resource "aws_internet_gateway" "demos" {
  vpc_id = aws_vpc.demos.id

  tags = {
    Name = "Demos Internet Gateway"
  }
}

# The default routes are standalone aws_route resources rather than inline
# `route` blocks. An inline block is authoritative for the whole table:
# Terraform would delete any route it does not know about on the next apply,
# which is exactly what the virtualization module adds here when the Harvester
# VM overlay is enabled (a route for the overlay CIDR at a Harvester node's
# ENI, in both tables). The two forms cannot be mixed on one table.
resource "aws_route_table" "public" {
  vpc_id = aws_vpc.demos.id

  tags = {
    Name = "Public Route Table"
  }
}

resource "aws_route" "public_default" {
  route_table_id         = aws_route_table.public.id
  destination_cidr_block = "0.0.0.0/0"
  gateway_id             = aws_internet_gateway.demos.id
}

resource "aws_route_table_association" "mlm" {
  subnet_id      = aws_subnet.mlm.id
  route_table_id = aws_route_table.public.id
}

resource "aws_route_table_association" "rancher" {
  subnet_id      = aws_subnet.rancher.id
  route_table_id = aws_route_table.public.id
}

resource "aws_route_table_association" "harvester" {
  subnet_id      = aws_subnet.harvester.id
  route_table_id = aws_route_table.public.id
}

# The private subnet's egress. Load-bearing, not removable cost: the MLM
# clients' PAYG images must reach their licence infrastructure at first boot.
# See docs/decisions/0002-nat-gateway-is-load-bearing.md.
resource "aws_eip" "nat" {
  domain = "vpc"

  tags = {
    Name = "NAT Gateway EIP"
  }
}

resource "aws_nat_gateway" "demos" {
  allocation_id = aws_eip.nat.id
  subnet_id     = aws_subnet.mlm.id

  depends_on = [aws_internet_gateway.demos]

  tags = {
    Name = "Demos NAT Gateway"
  }
}

resource "aws_route_table" "private" {
  vpc_id = aws_vpc.demos.id

  tags = {
    Name = "Private Route Table"
  }
}

resource "aws_route" "private_default" {
  route_table_id         = aws_route_table.private.id
  destination_cidr_block = "0.0.0.0/0"
  nat_gateway_id         = aws_nat_gateway.demos.id
}

resource "aws_route_table_association" "mlm_clients" {
  subnet_id      = aws_subnet.mlm_clients.id
  route_table_id = aws_route_table.private.id
}

data "aws_vpc_endpoint_service" "s3" {
  service      = "s3"
  service_type = "Gateway"
}

resource "aws_vpc_endpoint" "s3" {
  vpc_id            = aws_vpc.demos.id
  service_name      = data.aws_vpc_endpoint_service.s3.service_name
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [aws_route_table.private.id]

  tags = {
    Name = "S3 Gateway Endpoint"
  }
}

resource "aws_subnet" "mlm" {
  vpc_id     = aws_vpc.demos.id
  cidr_block = "10.0.1.0/24"

  tags = {
    Name = "MLM Subnet"
  }
}

resource "aws_subnet" "mlm_clients" {
  vpc_id            = aws_vpc.demos.id
  cidr_block        = "10.0.10.0/24"
  availability_zone = aws_subnet.mlm.availability_zone

  tags = {
    Name = "MLM Clients Subnet"
  }
}

resource "aws_subnet" "rancher" {
  vpc_id                  = aws_vpc.demos.id
  cidr_block              = "10.0.20.0/24"
  map_public_ip_on_launch = true

  tags = {
    Name = "Rancher Subnet"
  }
}

# Harvester (SUSE Virtualization) nodes. Public, on the IGW route table, for
# two reasons: an Elastic IP only works on a subnet whose default route is the
# internet gateway, and at import time Harvester's cattle-cluster-agent pulls
# rancher/rancher-agent from docker.io, which is not in the AMI.
#
# The availability zone is left to AWS by default rather than pinned to the MLM
# subnet's the way mlm_clients is - nothing here shares the NAT gateway, and
# the nested-virtualization instance types Harvester needs (m8i and friends)
# are not offered in every zone of every region. Pin it when the zone AWS picks
# cannot place the node type.
resource "aws_subnet" "harvester" {
  vpc_id                  = aws_vpc.demos.id
  cidr_block              = var.harvester_subnet_cidr
  availability_zone       = var.harvester_availability_zone != "" ? var.harvester_availability_zone : null
  map_public_ip_on_launch = true

  tags = {
    Name = "Harvester Subnet"
  }
}
