locals {
  # A separate database disk only when one is asked for, by size or by enable_db_disk.
  db_disk_enabled = coalesce(var.enable_db_disk, var.db_disk_size != null)
  db_disk_size    = coalesce(var.db_disk_size, 50)

  smlm_fqdn         = "${var.smlm_host_name}.${var.networking.private_domain_name}"
  smlm_ip_parts     = split(".", aws_instance.smlm_server.private_ip)
  smlm_reverse_name = "${local.smlm_ip_parts[3]}.${local.smlm_ip_parts[2]}"
  smlm_record_name  = "${var.smlm_host_name}.${var.networking.private_domain_name}."
}

resource "aws_iam_role" "smlm_payg_role" {
  name = "${var.env_name}-mlm-payg"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "ec2.amazonaws.com"
        }
      },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "smlm_marketplace" {
  role       = aws_iam_role.smlm_payg_role.name
  policy_arn = "arn:aws:iam::aws:policy/AWSMarketplaceMeteringFullAccess"
}

resource "aws_iam_instance_profile" "smlm_payg_profile" {
  name = "${var.env_name}-mlm-payg"
  role = aws_iam_role.smlm_payg_role.name
}

resource "tls_private_key" "client_registration_key" {
  algorithm = "ED25519"
}

resource "aws_instance" "smlm_server" {
  ami       = data.aws_ami.smlm.id
  subnet_id = var.networking.mlm_subnet_id
  vpc_security_group_ids = [
    var.networking.mlm_sg_id,
  ]
  associate_public_ip_address = true
  instance_type               = var.mlm_instance_type
  key_name                    = var.keypair_name
  iam_instance_profile        = aws_iam_instance_profile.smlm_payg_profile.name

  lifecycle {
    ignore_changes = [ami]
  }

  user_data = <<-EOT
    #cloud-config
    hostname: ${var.smlm_host_name}
    fqdn: ${local.smlm_fqdn}
    manage_etc_hosts: true
  EOT

  root_block_device {
    volume_size = 40
    volume_type = "gp3"
  }

  dynamic "ebs_block_device" {
    for_each = [1]
    content {
      device_name = "sdb"
      volume_size = var.data_disk_size
      volume_type = "gp3"
      tags = {
        Purpose = "Repository Mirror Storage"
      }
    }
  }

  dynamic "ebs_block_device" {
    for_each = local.db_disk_enabled ? [1] : []
    content {
      device_name = "sdc"
      volume_size = local.db_disk_size
      volume_type = "io1"
      iops        = 2500
      tags = {
        Purpose = "PostgreSQL Database"
      }
    }
  }

  tags = {
    Name = "mlm-server"
  }
}

resource "aws_route53_record" "smlm_server" {
  zone_id = var.networking.route53_zone_forward_id
  name    = var.smlm_host_name
  type    = "A"
  ttl     = 300
  records = [aws_instance.smlm_server.private_ip]
}

resource "aws_route53_record" "smlm_server_reverse" {
  zone_id = var.networking.route53_zone_reverse_id
  name    = local.smlm_reverse_name
  type    = "PTR"
  ttl     = 300
  records = [local.smlm_record_name]
}

