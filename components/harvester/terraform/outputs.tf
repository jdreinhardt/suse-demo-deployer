output "harvester_management_url" {
  description = "Harvester management endpoint, through the internet-facing load balancer"
  value       = module.harvester.management_url
}

output "harvester_public_ip" {
  description = "Elastic IP of the management load balancer - the fixed address from outside AWS"
  value       = module.harvester.management_public_ip
}

output "harvester_vip" {
  description = "Management VIP, a secondary private address on whichever node kube-vip has elected"
  value       = module.harvester.vip
}

output "harvester_fqdn" {
  description = "Private Route53 name for the management VIP"
  value       = local.harvester_fqdn
}

output "harvester_node_ids" {
  value = module.harvester.node_ids
}

output "harvester_node_private_ips" {
  value = module.harvester.node_private_ips
}

output "harvester_ami_in_use" {
  description = "AMI the nodes were launched from. New nodes follow the SSM parameter; existing ones are pinned (ignore_changes)."
  value       = module.harvester.ami_in_use
}

output "harvester_cluster_token" {
  description = "Join token for the cluster. Needed to add a node by hand, with the join_user_data from the child module."
  value       = random_password.cluster_token.result
  sensitive   = true
}

output "harvester_browser_access" {
  description = "How to reach the Harvester UI from outside AWS"
  value = join(" ", [
    "Open ${module.harvester.management_url} - the load balancer's Elastic IP is ${module.harvester.management_public_ip},",
    "and ${local.harvester_fqdn} resolves to the VIP inside the VPC.",
    "Harvester serves its own self-signed certificate here and does not present these names on it,",
    "so expect a browser warning on whichever address you use.",
    "To use the name instead of the address from outside the VPC, add",
    "'${module.harvester.management_public_ip} ${local.harvester_fqdn}' to /etc/hosts on your workstation.",
    length(var.harvester_ui_allowed_cidrs) > 0
    ? "Reachable on 443 from ${join(", ", var.harvester_ui_allowed_cidrs)}; SSH and 6443 remain restricted to ssh_allowed_ips."
    : "Reachable only from ssh_allowed_ips - set harvester_ui_allowed_cidrs to widen it.",
  ])
}

output "harvester_watch_bootstrap" {
  description = "Follow node 1's console while the cluster bootstraps - the first install takes a while"
  value       = "aws ec2 get-console-output --latest --instance-id ${module.harvester.node_ids[0]} --output text"
}

# A complete Ansible inventory for this component, passed by the import
# stage (component.yaml) alongside the rancher module's own inventory. Two inventories rather than
# one: the import needs a host in each cluster, but this module has no reason
# to read the rancher module's state - Rancher's hostname and TLS source reach
# the play through the inventory that module already emits.
#
# Harvester's node OS is an immutable, stripped-down image with no python
# interpreter, so the role's tasks for these hosts are all raw commands. The
# interpreter is pinned to auto_silent only to keep Ansible from warning about
# a discovery it is never asked to do.
output "inventory_yaml" {
  description = "Ansible inventory for the Harvester nodes, as YAML"
  value = yamlencode({
    all = {
      children = {
        harvester_nodes = {
          vars = {
            ansible_user               = local.harvester_ssh_user
            ansible_python_interpreter = "auto_silent"
          }
          hosts = {
            for i, name in local.node_names : name => {
              ansible_host = module.harvester.node_public_ips[i]
              private_ip   = module.harvester.node_private_ips[i]
              # Nodes 4 and 5 are installed as workers, so the management trio
              # is nodes 1-3 by construction rather than whichever three the
              # promote controller picks.
              harvester_role = i < 3 ? "management" : "worker"
            }
          }
        }
      }
      vars = {
        harvester_cluster_name        = var.harvester_cluster_name
        harvester_cluster_description = var.harvester_cluster_description
        harvester_fqdn                = local.harvester_fqdn
        harvester_vip                 = local.vip_address
        harvester_management_url      = module.harvester.management_url
        harvester_public_ip           = module.harvester.management_public_ip

        # The kube-ovn Subnet the role creates when the overlay is on, and
        # the route tables it hands vip-controller so the VPC route for it
        # follows the VIP.
        harvester_overlay_enabled         = var.harvester_vm_overlay_enabled
        harvester_overlay_cidr            = var.harvester_vm_overlay_cidr
        harvester_overlay_gateway         = local.overlay_gateway
        harvester_overlay_dns_server      = local.vpc_dns_server
        harvester_overlay_route_table_ids = local.route_table_ids
      }
    }
  })
}

# Read by the unimport destroy stage, which removes Rancher's record of the
# cluster before the cluster itself goes away.
output "harvester_cluster_name" {
  description = "Name the imported cluster has in Rancher"
  value       = var.harvester_cluster_name
}
