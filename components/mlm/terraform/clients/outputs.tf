locals {
  # Registration details for each client, shared by both outputs below.
  client_details = {
    for name, instance in aws_instance.client : name => {
      fqdn           = local.client_config[name].fqdn
      private_ip     = instance.private_ip
      ssh_user       = local.client_config[name].ssh_user
      image          = local.client_config[name].image
      arch           = local.client_config[name].arch
      activation_key = local.client_config[name].activation_key
      base_channel   = local.client_config[name].base_channel
      transactional  = local.client_config[name].transactional
      # susemanager's public_cloud grain module crashes on load under Salt 3006
      # ("Cannot run the event loop while another loop is running"), so the
      # instance_id grain it should provide is never set and MLM cannot tell a
      # PAYG client from a BYOS one. Terraform already knows the value, so the
      # role sets the grain by hand.
      instance_id = instance.id
    }
  }
}

output "clients" {
  description = "Registration details for each client, keyed by hostname"
  value       = local.client_details
}

# The clients as inventory variables rather than hosts: registration is pushed
# from the MLM server, so no play connects to a client directly. Passed with a
# second -i alongside the server's inventory, the same way the Harvester import
# combines the rancher and harvester inventories.
output "inventory_yaml" {
  description = "Ansible inventory carrying mlm_clients for the registration play, as YAML"
  value = yamlencode({
    all = {
      vars = {
        mlm_clients = local.client_details
      }
    }
  })
}
