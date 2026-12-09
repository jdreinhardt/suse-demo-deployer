variable "keypair_name" {
  type        = string
  description = "Name of the AWS keypair to assign to instance"
}

variable "ssh_allowed_ips" {
  type        = list(string)
  description = <<-EOT
    CIDRs allowed to reach the Harvester nodes on SSH (22), the management UI
    (80, 443) and the Kubernetes API (6443), and the management load balancer
    on 443.

    Passed from network.admin_cidrs in the env file, the same value the networking
    module puts in its own prefix list. The child module builds a separate
    prefix list from it rather than sharing that one, because it sizes
    max_entries to the list it is given.
  EOT
  default     = []

  validation {
    condition     = alltrue([for ip in var.ssh_allowed_ips : can(cidrhost(ip, 0))])
    error_message = "All entries must be valid CIDR notation, e.g. 1.2.3.4/32"
  }

  # The child module sizes its managed prefix list to length(admin_cidrs), and
  # AWS rejects a prefix list with no entries. An empty list here would fail at
  # apply, after the security group already exists.
  validation {
    condition     = length(var.ssh_allowed_ips) > 0
    error_message = "At least one CIDR is required: the Harvester nodes' only inbound access is this prefix list."
  }
}

# --- Image ---------------------------------------------------------------
#
# Unlike every other component here, this one does not boot a published SUSE
# image from an AWS public SSM parameter. The Harvester AMI is built by the
# upstream project (harvester-on-aws, `make ami`), which registers the image
# and publishes a *private* SSM parameter pointing at it, in the region the
# build ran in. So this is an external prerequisite: the parameter has to exist
# in AWS_REGION before this module can plan, and the image resolver
# (catalog/resolver) says so plainly when it does not.

variable "harvester_image" {
  type        = string
  default     = "suse-virtualization"
  description = <<-EOT
    Catalog image to install (catalog/images.tfvars.json). These are private
    images built by the upstream project's `make ami`, one per region, which
    publishes an SSM parameter pointing at the AMI.

    The flavour decides the parameter: suse-virtualization reads
    /suse/ami/<arch>/latest, harvester (an upstream Harvester build) reads
    /harvester/ami/<arch>/latest. Check which one your build actually wrote -
    the upstream Makefile's own default is the /harvester path.

    The architecture follows harvester_instance_type, so a Graviton .metal
    type picks the arm64 build. A suffix (suse-virtualization:arm64) pins it,
    and the plan fails if the instance type disagrees.

    To install a specific AMI instead of whatever the parameter points at -
    a one-off build, or a region where none was published - pin it:
    suse-virtualization@ami-0123456789abcdef0. The plan checks the AMI's
    architecture and that it boots UEFI.
  EOT

  validation {
    condition     = contains(["suse-virtualization", "harvester"], regex("^[^:@]*", var.harvester_image))
    error_message = "harvester_image must be suse-virtualization or harvester, optionally with :<arch> and/or @<ami id>."
  }
}

# --- Cluster shape -------------------------------------------------------
#
# This is by far the most expensive component in the repo. Three nodes of a
# nested-virtualization type is 48 vCPUs and 750 GiB of gp3, which is why
# the component is off unless the env file enables it, and 'suse-demo down'
# includes it.

variable "harvester_node_count" {
  type        = number
  default     = 3
  description = <<-EOT
    Harvester nodes: 1, 3 or 5. Nothing in between is useful - Harvester's
    promote controller returns early below three nodes, so the second node of a
    two-node cluster is never promoted.

    3 is the demo default: a real etcd quorum, so the VIP failover and
    Longhorn replication are worth showing. 1 is the cheap option; unset,
    harvester_replica_count follows it.
  EOT

  validation {
    condition     = contains([1, 3, 5], var.harvester_node_count)
    error_message = "harvester_node_count must be 1, 3 or 5."
  }
}

variable "harvester_instance_type" {
  type        = string
  default     = "m8i.4xlarge"
  description = <<-EOT
    Must give Harvester /dev/kvm and clear its 32 GiB memory floor: either an
    x86 type that supports nested virtualization, or a Graviton *.metal type.
    List the x86 ones with

      aws ec2 describe-instance-types --filters \
        Name=processor-info.supported-features,Values=nested-virtualization

    and check the chosen availability zone offers it - that is the other half
    of networking's harvester_availability_zone. Decides which architecture of
    harvester_image is installed.
  EOT
}

variable "harvester_replica_count" {
  type        = number
  default     = null
  description = <<-EOT
    Longhorn replicas for Harvester's storage class: 1 or 3. Fixed by node 1
    at bootstrap and immutable afterwards, so it cannot be corrected later
    without rebuilding the cluster. Unset: 1 on a single node, otherwise 3.
  EOT

  validation {
    condition     = var.harvester_replica_count == null || contains([1, 3], coalesce(var.harvester_replica_count, 1))
    error_message = "harvester_replica_count must be 1 (single node) or 3."
  }
}

variable "harvester_volume_size" {
  type        = number
  default     = 250
  description = "Root volume per node in GiB, which holds the OS, etcd and every Longhorn replica. 250 is harvester-installer's own floor."
}

variable "harvester_volume_type" {
  type        = string
  default     = "gp3"
  description = "EBS type for each node's root volume: gp3, io1 or io2. io1/io2 require harvester_volume_iops."
}

variable "harvester_volume_iops" {
  type        = number
  default     = null
  description = <<-EOT
    Provisioned IOPS per node root volume. null leaves a new gp3 volume at its
    3,000 baseline, which caps VM disk writes for the whole cluster and can
    destabilise etcd under write-active guests. Raise it before putting real
    load on the demo; it changes in place, without replacing nodes.
  EOT
}

variable "harvester_volume_throughput" {
  type        = number
  default     = null
  description = "Provisioned throughput in MiB/s per node root volume, gp3 only. null leaves a new volume at its 125 MiB/s baseline. AWS allows at most 0.25 MiB/s per provisioned IOPS."
}

variable "harvester_control_plane_via_nlb" {
  type        = bool
  default     = false
  description = <<-EOT
    Also put 6443 behind the management load balancer, so kubectl against
    Harvester works from outside the VPC on an address that survives losing a
    node.

    Off by default because it needs an AMI whose configure.sh writes the RKE2
    tls-san drop-in on every node; without that, kubectl fails certificate
    verification whenever the balancer does not pick node 1. Reaching the API
    through the VIP, or through Rancher's proxy, needs none of this.
  EOT
}

variable "harvester_password_hash" {
  type        = string
  default     = ""
  sensitive   = true
  description = "Optional SHA-512 crypt hash (mkpasswd -m sha-512) for the rancher user, for logging in on the EC2 serial console. SSH stays key-only."
}

variable "harvester_name_prefix" {
  type        = string
  default     = "harvester"
  description = "Node hostname prefix (<prefix>-1..N). AWS resource names use <env_name>-<prefix>, which is capped at 21 characters because it also prefixes load balancer target group names."

  validation {
    condition     = length("${var.env_name}-${var.harvester_name_prefix}") <= 21
    error_message = "\"<env_name>-<harvester_name_prefix>\" must be 21 characters or fewer; shorten one of them."
  }
}

# --- Addressing ----------------------------------------------------------

variable "vip_host_number" {
  type        = number
  default     = 250
  description = <<-EOT
    Host number within the Harvester subnet for the management VIP, which is
    assigned as a secondary private address on whichever node holds it. The
    default puts it at .250.

    It has to be an address EC2 has not already handed to an instance, and
    nothing can reserve one in advance, so it sits high in the range where the
    nodes' own addresses are unlikely to reach. If an apply ever fails because
    the address is taken, move it rather than renumbering the nodes.
  EOT

  validation {
    condition     = var.vip_host_number > 3 && var.vip_host_number < 254
    error_message = "vip_host_number must be between 4 and 253: AWS reserves the first four addresses of a subnet and the last one."
  }
}

variable "harvester_ui_allowed_cidrs" {
  type        = list(string)
  default     = ["0.0.0.0/0"]
  description = <<-EOT
    CIDRs allowed to reach the Harvester management UI on 443, through the
    load balancer, IN ADDITION to ssh_allowed_ips.

    Defaults to the whole internet, which is the same choice this repo already
    makes for the MLM and Rancher dashboards (both open 80 and 443 to
    0.0.0.0/0) - a demo UI is meant to be opened from a conference network or a
    hotel without editing a prefix list first.

    This is deliberately only 443, and only the management endpoint. SSH and the
    Kubernetes API on 6443 stay on ssh_allowed_ips, because neither is needed to
    show the demo: Rancher proxies kubectl and the Harvester console through its
    own 443. An exposed kube-apiserver is the part of a wide-open security group
    actually worth avoiding.

    Set [] to leave the UI on ssh_allowed_ips alone.
  EOT

  validation {
    condition     = alltrue([for ip in var.harvester_ui_allowed_cidrs : can(cidrhost(ip, 0))])
    error_message = "All entries must be valid CIDR notation, e.g. 0.0.0.0/0 or 1.2.3.4/32"
  }
}

variable "harvester_cluster_name" {
  type        = string
  default     = "harvester"
  description = <<-EOT
    Name the imported cluster takes in Rancher, under Virtualization
    Management. Must be unique among Rancher's clusters.

    This is the metadata.name of a Kubernetes object, not a label, so it has to
    be a DNS name: lowercase letters, digits and hyphens. Put the readable
    version in harvester_cluster_description, which Rancher shows beside the
    name.
  EOT

  validation {
    condition     = can(regex("^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$", var.harvester_cluster_name))
    error_message = "harvester_cluster_name must be a DNS-1123 label - lowercase letters, digits and hyphens, starting and ending alphanumeric, at most 63 characters. It becomes the name of a Kubernetes object, so \"SUSE Virtualization on AWS\" is rejected by the API server; use something like \"suse-virtualization\" and set harvester_cluster_description to the readable name."
  }
}

variable "harvester_cluster_description" {
  type        = string
  default     = "re:Invent demo - SUSE Virtualization"
  description = "Description Rancher shows beside the cluster name, through the field.cattle.io/description annotation. Free text, unlike the name."
}

# --- Guest VM reachability from the VPC ----------------------------------
#
# Off by default. Turning it on makes guest VMs on the kube-ovn overlay
# reachable from the rest of the VPC: a route for the overlay CIDR in both
# route tables, source/destination check off on the nodes, and the nodes
# opened to the VPC on all protocols - which is why it is off by default. The
# Ansible side adds the kube-ovn Subnet and hands vip-controller the route
# tables. See README.md, "Reaching guest VMs from the VPC".

variable "harvester_vm_overlay_enabled" {
  type        = bool
  default     = false
  description = "Make Harvester guest VM addresses reachable from the rest of the VPC. See the comment above: this widens the Harvester nodes' own exposure to the whole VPC."
}

variable "harvester_vm_overlay_cidr" {
  type        = string
  default     = "10.60.0.0/24"
  description = <<-EOT
    CIDR for the kube-ovn overlay the guest VMs attach to. Must be outside the
    VPC's own CIDR - it is routed to a node's ENI, so an address the VPC
    already owns would never leave the subnet it was sent from. The first
    address becomes the overlay's gateway.
  EOT

  validation {
    condition     = can(cidrhost(var.harvester_vm_overlay_cidr, 0))
    error_message = "harvester_vm_overlay_cidr must be valid CIDR notation, e.g. 10.60.0.0/24"
  }
}
