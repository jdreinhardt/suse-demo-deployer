output "rancher_public_ip" {
  description = "Elastic IP of the Rancher Prime server"
  value       = aws_eip.rancher.public_ip
}

output "rancher_hostname" {
  description = "Hostname the Rancher server certificate is issued for, and that downstream agents dial"
  value       = local.rancher_hostname
}

output "rancher_tls_source" {
  description = "Rancher chart ingress.tls.source in effect (derived unless set)"
  value       = local.rancher_tls_source
}

output "rancher_browser_access" {
  description = "How to reach the Rancher UI, given the hostname in effect"
  value = (
    local.rancher_hostname == local.rancher_public_fqdn
    ? "Open https://${local.rancher_hostname} directly."
    : "The hostname is private to the VPC. Add '${aws_eip.rancher.public_ip} ${local.rancher_hostname}' to /etc/hosts on your workstation, then open https://${local.rancher_hostname} - or reach it over a VPN or SSH tunnel into the VPC."
  )
}

output "rancher_url" {
  description = "Rancher Prime dashboard URL"
  value       = "https://${local.rancher_hostname}"
}

output "clusters" {
  description = "Downstream clusters as deployed, keyed by cluster name"
  value = {
    for name, cfg in local.cluster_config : name => {
      distro             = cfg.distro
      node_count         = cfg.node_count
      kubernetes_version = cfg.kubernetes_version
      image              = cfg.image
      instance_type      = cfg.instance_type
      nodes = {
        for node in cfg.nodes : node => {
          private_ip = aws_instance.node[node].private_ip
          public_ip  = aws_instance.node[node].public_ip
          fqdn       = "${node}.${local.domain}"
        }
      }
    }
  }
}

# A complete Ansible inventory, so the configure step needs no inventory file
# in the repo and no dynamic-inventory plugin. The configure stage
# writes this to .build/<env>/rancher/. yamlencode rather than a template:
# the structure is checked by Terraform instead of by eye.
#
# Groups: rancher_server holds the one server; one group per downstream
# cluster carries that cluster's name, distro and pinned version as group
# vars, and downstream_nodes is their common parent so a play can target all
# nodes at once. Group names replace '-' with '_' - Ansible warns on hyphens.
output "inventory_yaml" {
  description = "Ansible inventory for this deployment, as YAML"
  value = yamlencode({
    all = {
      vars = {
        rancher_hostname   = local.rancher_hostname
        rancher_server_url = "https://${local.rancher_hostname}"
        rancher_private_ip = aws_instance.rancher.private_ip

        # Named *_default so the playbook can fall back to it without a
        # variable referring to itself. An explicit
        # -e demo_rancher_tls_source still wins.
        rancher_tls_source_default = local.rancher_tls_source

        # The clusters to create, in the shape the rancher-downstream role
        # wants. Terraform already knows which node belongs where, so the
        # role reads this instead of re-deriving it from inventory groups.
        rancher_downstream_clusters = [
          for name in sort(keys(local.cluster_config)) : {
            name               = name
            distro             = local.cluster_config[name].distro
            nodes              = local.cluster_config[name].nodes
            kubernetes_version = local.cluster_config[name].kubernetes_version
            storage            = local.cluster_config[name].storage
          }
        ]
      }
      children = {
        rancher_server = {
          hosts = {
            rancher = {
              ansible_host  = aws_eip.rancher.public_ip
              ansible_user  = module.images.images["rancher"].ssh_user
              private_ip    = aws_instance.rancher.private_ip
              transactional = module.images.images["rancher"].transactional
            }
          }
        }
        downstream_nodes = {
          children = {
            for name, cfg in local.cluster_config :
            replace(name, "-", "_") => {
              vars = {
                rancher_cluster_name    = name
                rancher_cluster_distro  = cfg.distro
                rancher_cluster_version = cfg.kubernetes_version
              }
              hosts = {
                for node in cfg.nodes : node => {
                  ansible_host  = aws_instance.node[node].public_ip
                  ansible_user  = module.images.images[node].ssh_user
                  private_ip    = aws_instance.node[node].private_ip
                  transactional = module.images.images[node].transactional
                }
              }
            }
          }
        }
      }
    }
  })
}
