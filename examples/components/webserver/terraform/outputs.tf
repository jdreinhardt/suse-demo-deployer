output "public_ip" {
  description = "The instance's public address"
  value       = aws_instance.web.public_ip
}

output "url" {
  description = "The page"
  value       = "http://${aws_instance.web.public_ip}/"
}

# An Ansible inventory as YAML: the shape every component's inventory_yaml
# output takes, so playbooks, suse-demo outputs and other components can read it.
output "inventory_yaml" {
  description = "Ansible inventory for the web server, as YAML"
  value = yamlencode({
    all = {
      children = {
        webserver = {
          hosts = {
            web = {
              ansible_host = aws_instance.web.public_ip
              ansible_user = local.image.ssh_user
              private_ip   = aws_instance.web.private_ip
            }
          }
        }
      }
    }
  })
}
