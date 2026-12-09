variable "keypair_name" {
  type        = string
  description = "Name of the AWS keypair to assign to instance"
}

# --- Clusters -----------------------------------------------------------
#
# The downstream clusters Rancher provisions, keyed by cluster name - the same
# shape as mlm-clients' var.clients, so the pattern is the one already in use
# in this repo. Each entry becomes node_count EC2 instances named
# <cluster>-1..N, all of which join that cluster as etcd + control plane +
# worker members.
#
#   distro              k3s or rke2. Rancher picks the installer from the
#                       Kubernetes version's suffix, so this and the version
#                       have to agree; the module checks that they do.
#   node_count          Instances in the cluster. Odd, because every node is
#                       an etcd member. 3 is an HA demo, 1 is the cheap one.
#   image               sles-16.0 or sl-micro-6.1, from the shared catalog
#                       (catalog/images.tfvars.json), optionally with an
#                       architecture: sles-16.0:arm64. Without one it follows
#                       the instance type. Omitted, local.default_image per
#                       distro.
#   instance_type       Omitted, follows var.node_instance_type.
#   storage             longhorn or none. longhorn installs Longhorn (SUSE
#                       Storage) from Rancher's chart catalog once the cluster
#                       is up, as its default storage class. Omitted: longhorn
#                       on rke2, which has no storage class otherwise, and none
#                       on k3s, which has local-path.
#   kubernetes_version  Omitted, the Ansible role's own default for the
#                       distro applies. Pin it to demo a specific release, or
#                       an upgrade from an older one. Rancher only accepts a
#                       version its own KDM release knows about.
#
# Example - a 3-node RKE2 cluster on SLE Micro and a single-node K3s one:
#
#   clusters = {
#     "rke2-demo" = {
#       distro     = "rke2"
#       node_count = 3
#       image      = "sl-micro-6.1"
#     }
#     "k3s-edge" = {
#       distro     = "k3s"
#       node_count = 1
#     }
#   }
variable "clusters" {
  type = map(object({
    distro             = string
    node_count         = optional(number, 3)
    image              = optional(string)
    instance_type      = optional(string)
    kubernetes_version = optional(string)
    storage            = optional(string)
  }))

  default = {
    "k3s-demo"  = { distro = "k3s" }
    "rke2-demo" = { distro = "rke2" }
  }

  validation {
    condition     = alltrue([for c in var.clusters : contains(["k3s", "rke2"], c.distro)])
    error_message = "Each cluster's distro must be \"k3s\" or \"rke2\". A hosted provider such as EKS is a different cluster type and is not provisioned this way."
  }

  validation {
    condition     = alltrue([for c in var.clusters : c.node_count > 0 && c.node_count % 2 == 1])
    error_message = "Each cluster's node_count must be a positive odd number - every node is an etcd member, so the quorum has to be odd."
  }

  # Rancher picks the installer from the version suffix, so a cluster declared
  # rke2 with a +k3s1 version would quietly get K3s instead. Caught here,
  # before anything is created.
  validation {
    condition = alltrue([
      for c in var.clusters :
      c.kubernetes_version == null || can(regex("\\+${c.distro}", c.kubernetes_version))
    ])
    error_message = "Each cluster's kubernetes_version must carry its distro's suffix: +k3s1 for k3s, +rke2r1 for rke2."
  }

  validation {
    condition     = alltrue([for c in var.clusters : c.storage == null || contains(["longhorn", "none"], coalesce(c.storage, "-"))])
    error_message = "A cluster's storage must be \"longhorn\" or \"none\"."
  }

  validation {
    condition     = length(var.clusters) > 0
    error_message = "Define at least one downstream cluster."
  }

  validation {
    condition     = alltrue([for c in var.clusters : c.image == null || contains(["sles-16.0", "sl-micro-6.1"], regex("^[^:@]*", coalesce(c.image, "-")))])
    error_message = "A cluster's image must be sles-16.0 or sl-micro-6.1 (optionally with :<arch> and/or @<ami id>): the roles here support only the SUSE enterprise images."
  }
}

# --- Sizing -------------------------------------------------------------
#
# This is a demo environment, not a lab: the clusters exist to be looked at in
# Rancher, not loaded. Sizes below are the smallest that each component's own
# documented minimum allows, so there is no headroom for real workloads - give
# a cluster a bigger instance_type before you put a demo app with real
# resource requests on it.
#
# Every instance also carries its image's PAYG licence charge on top of the
# EC2 price. On types this small that licence is a large share of the hourly
# cost, so instance count matters more here than instance size.

variable "rancher_instance_type" {
  type        = string
  default     = "m7i.xlarge"
  description = <<-EOT
    Rancher Prime server (single-node RKE2 + cert-manager + Rancher + Fleet).

    m7i.xlarge is 4 vCPU / 16 GiB, which is Rancher's own documented "Small"
    tier for an upstream node - and that tier covers up to 150 clusters and
    1500 nodes, so cluster count is not what drives this. 4/16 is the floor
    for any Rancher install; the earlier t3.large default was half of it.

    Deliberately not burstable. A Rancher server with several clusters
    permanently attached carries continuous agent and reconcile load, which
    is the profile that drains T-family CPU credits and then throttles - the
    one thing you do not want mid-demo. m-class has no credit system, so
    cpu_credits does not apply to it (the credit block below is conditional).

    t3.xlarge is the cheaper 4/16 option if you accept that risk, ideally
    with cpu_credits = "unlimited".
  EOT
}

variable "node_instance_type" {
  type        = string
  default     = "t3.medium"
  description = <<-EOT
    Default for downstream cluster nodes; a cluster can override it. Every
    node runs etcd + control plane + worker, and RKE2's documented server
    minimum is 2 cores / 4 GiB, which t3.medium meets exactly. Below this,
    RKE2's first start is the thing that fails.
  EOT
}

variable "rancher_image" {
  type        = string
  default     = "sles-16.0"
  description = <<-EOT
    Image for the Rancher server: sles-16.0 or sl-micro-6.1, from the shared
    catalog (catalog/images.tfvars.json). The architecture follows
    rancher_instance_type unless given as a suffix (sles-16.0:arm64).

    Either image works: the server runs RKE2, installed with
    INSTALL_RKE2_METHOD=rpm, which is zypper on SLES 16 and
    transactional-update on SLE Micro. The Ansible role reboots when the
    install stages one, which is what a transactional image needs before the
    packages are active and persistent.

    The default stays SLES 16 only because it is the plainer of the two to
    debug during a demo. Set sl-micro-6.1 if you would rather show the
    immutable platform.
  EOT

  validation {
    condition     = contains(["sles-16.0", "sl-micro-6.1"], regex("^[^:@]*", var.rancher_image))
    error_message = "rancher_image must be sles-16.0 or sl-micro-6.1, optionally with :<arch> and/or @<ami id>."
  }
}

variable "rancher_root_volume_gb" {
  type        = number
  default     = 50
  description = "Root volume for the Rancher server. Holds the K3s image store plus Rancher's own charts."
}

variable "node_root_volume_gb" {
  type        = number
  default     = 30
  description = "Root volume per downstream node. 30 GiB leaves room for a demo app's images after the distro's own."
}

variable "cpu_credits" {
  type        = string
  default     = "standard"
  description = <<-EOT
    Burstable CPU mode, applied only to instances whose type actually
    supports it - the block is driven by the instance type's
    burstable_performance_supported attribute, so an m-class choice is valid
    and simply ignores this.

    "standard" cannot bill beyond the instance price - it throttles instead,
    which an idle downstream node will not notice. Set "unlimited" if a demo
    needs to burst predictably and you accept the surcharge.
  EOT

  validation {
    condition     = contains(["standard", "unlimited"], var.cpu_credits)
    error_message = "cpu_credits must be \"standard\" or \"unlimited\"."
  }
}

# --- How Rancher is addressed -------------------------------------------
#
# Everything in this demo lives in the same VPC: the Rancher server, the
# downstream K3s and RKE2 nodes, a Harvester deployed into the same subnet,
# and an EKS cluster Rancher provisions there. The networking module's private
# Route53 zone resolves for all of them, and this module registers
# rancher.<private_domain_name> in it, so the agents need nothing public.
#
# server-url is a single value shared by every agent, so this is one choice
# for the whole deployment, not per cluster.

variable "rancher_public_hostname" {
  type        = bool
  default     = false
  description = <<-EOT
    Address Rancher by a public sslip.io name derived from its Elastic IP,
    instead of its private Route53 FQDN.

    Only needed when something outside the VPC has to register with Rancher,
    or when you want a browser-trusted certificate: Let's Encrypt can only
    issue for a name that resolves publicly and answers the ACME challenge on
    port 80, which a private name cannot do.

    Left false, Rancher is served at rancher.<private_domain_name> with its
    own generated CA, and downstream agents pin that CA on first contact.
  EOT
}

variable "rancher_hostname" {
  type        = string
  default     = ""
  description = <<-EOT
    Override the hostname Rancher is served at, and that every agent dials.
    Empty follows rancher_public_hostname. Set this if you have a real DNS
    name and certificate of your own.
  EOT
}

variable "rancher_tls_source" {
  type        = string
  default     = ""
  description = <<-EOT
    Rancher chart ingress.tls.source. Empty derives it: letsEncrypt for the
    public sslip.io name, rancher (self-signed, agents pin the CA) otherwise.
    Set "secret" if you are supplying your own certificate.
  EOT

  validation {
    condition     = contains(["", "rancher", "letsEncrypt", "secret"], var.rancher_tls_source)
    error_message = "rancher_tls_source must be \"\", \"rancher\", \"letsEncrypt\" or \"secret\"."
  }
}
