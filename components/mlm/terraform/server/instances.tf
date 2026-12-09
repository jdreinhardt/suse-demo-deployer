data "aws_ami" "smlm" { # Multi-Linux Manager (EMEA Orders)
  most_recent = true

  filter {
    name   = "name"
    values = ["suse-multi-linux-manager-server-5-1-*-x86_64-ltd-*"]
  }

  owners = ["679593333241"] # SUSE
}
