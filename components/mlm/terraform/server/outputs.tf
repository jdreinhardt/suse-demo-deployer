output "smlm_public_ip" {
  description = "Public IP for the MLM Server"
  value       = aws_instance.smlm_server.public_ip
}

output "smlm_private_ip" {
  description = "Private IP for the MLM Server"
  value       = aws_instance.smlm_server.private_ip
}

output "smlm_data_disk_size" {
  description = "Size in GB of EBS volume used for data storage"
  value       = var.data_disk_size
}

output "smlm_db_disk_enabled" {
  value = local.db_disk_enabled
}

output "smlm_db_disk_size" {
  description = "Size in GB of EBS volume used for database storage"
  value       = local.db_disk_enabled ? local.db_disk_size : 0
}

output "smlm_fqdn" {
  description = "FQDN of the deployed MLM Server"
  value       = local.smlm_fqdn
}

output "registration_private_key" {
  description = "Private key used for client bootstrapping"
  value       = tls_private_key.client_registration_key.private_key_openssh
  sensitive   = true
}

output "registration_public_key" {
  description = "Public key used for client bootstrapping"
  value       = trimspace(tls_private_key.client_registration_key.public_key_openssh)
}

# A complete Ansible inventory for the server, in the same form the rancher and
# harvester components produce. Both MLM playbooks run against this host: the
# server is configured here, and client registration is pushed from it.
output "inventory_yaml" {
  description = "Ansible inventory for the MLM server, as YAML"
  value = yamlencode({
    all = {
      children = {
        mlm_server = {
          hosts = {
            (var.smlm_host_name) = {
              ansible_host    = aws_instance.smlm_server.public_ip
              ansible_user    = "ec2-user"
              private_ip      = aws_instance.smlm_server.private_ip
              data_disk_size  = "${var.data_disk_size}G"
              db_disk_enabled = local.db_disk_enabled
              db_disk_size    = "${local.db_disk_enabled ? local.db_disk_size : 0}G"
            }
          }
        }
      }
    }
  })
}
