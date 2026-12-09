output "demo_vpc_id" {
  description = "VPC ID for deployments"
  value       = aws_vpc.demos.id
}

output "mlm_subnet_id" {
  description = "Subnet ID for the MLM server"
  value       = aws_subnet.mlm.id
}

output "mlm_client_subnet_id" {
  description = "Subnet ID for the MLM clients"
  value       = aws_subnet.mlm_clients.id
}

output "rancher_subnet_id" {
  description = "Subnet ID for the Rancher deployments"
  value       = aws_subnet.rancher.id
}

output "mlm_sg_id" {
  description = "Security Group ID for the MLM hosts"
  value       = aws_security_group.mlm_host_sg.id
}

output "mlm_client_sg_id" {
  description = "Security Group ID for the MLM clients"
  value       = aws_security_group.mlm_client_sg.id
}

output "rancher_sg_id" {
  description = "Security Group ID for the Rancher hosts"
  value       = aws_security_group.rancher_host_sg.id
}

output "private_domain_name" {
  description = "Domain name used for Private Route 53 zone"
  value       = var.private_domain_name
}

output "route53_zone_forward_id" {
  description = "Zone ID for the Private Route 53 forward zone"
  value       = aws_route53_zone.private_forward_zone.zone_id
}

output "route53_zone_reverse_id" {
  description = "Zone ID for the Private Route 53 reverse zone"
  value       = aws_route53_zone.private_reverse_zone.zone_id
}

output "harvester_subnet_id" {
  description = "Subnet ID for the Harvester (SUSE Virtualization) nodes"
  value       = aws_subnet.harvester.id
}

# The virtualization module derives the management VIP from this rather than
# taking an address as a variable: the VIP has to be a free address inside the
# subnet, so the subnet is the only thing that can say what is valid.
output "harvester_subnet_cidr" {
  description = "CIDR of the Harvester subnet"
  value       = aws_subnet.harvester.cidr_block
}

output "harvester_subnet_arn" {
  description = "ARN of the Harvester subnet, for IAM conditions scoped to it"
  value       = aws_subnet.harvester.arn
}

output "vpc_cidr_block" {
  description = "CIDR of the demos VPC"
  value       = aws_vpc.demos.cidr_block
}

# Both tables, so the virtualization module can add a route for the Harvester
# VM overlay CIDR that every subnet in the VPC follows. This is why the default
# routes in main.tf are standalone aws_route resources.
output "public_route_table_id" {
  description = "Route table ID for the public subnets (MLM, Rancher, Harvester)"
  value       = aws_route_table.public.id
}

output "private_route_table_id" {
  description = "Route table ID for the private subnets (MLM clients)"
  value       = aws_route_table.private.id
}
