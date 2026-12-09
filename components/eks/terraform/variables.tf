# Outputs of other components that this module consumes. Values are passed
# in rather than read from their state, so this module works with any state
# backend and its inputs describe it completely. Extra attributes in the value
# passed are ignored; only those declared here are used.

variable "networking" {
  description = "Outputs of the networking component."
  type = object({
    demo_vpc_id            = string
    vpc_cidr_block         = string
    private_route_table_id = string
  })
}

variable "rancher_cluster_name" {
  type        = string
  default     = "eks-demo"
  description = "Name the cluster gets in Rancher. The EKS cluster itself is <env_name>-eks, unique in the account and region."
}

variable "kubernetes_version" {
  type        = string
  default     = null
  description = "EKS Kubernetes version, e.g. 1.34. Unset takes EKS's current default."
}

variable "node_instance_type" {
  type        = string
  default     = "t3.large"
  description = "Worker node instance type. A Graviton type gets the arm64 node image."
}

variable "node_count" {
  type        = number
  default     = 2
  description = "Worker nodes in the managed node group."

  validation {
    condition     = var.node_count >= 1
    error_message = "node_count must be at least 1."
  }
}

# EKS needs subnets in at least two availability zones, which the networking
# component does not have, so this module adds its own. Private, behind the
# demo NAT gateway: nodes pull images through it and reach Rancher at its
# private address.
variable "subnet_cidrs" {
  type        = list(string)
  default     = ["10.0.40.0/24", "10.0.41.0/24"]
  description = "One private subnet per CIDR, each in a different availability zone. At least two."

  validation {
    condition     = length(var.subnet_cidrs) >= 2 && alltrue([for c in var.subnet_cidrs : can(cidrhost(c, 0))])
    error_message = "subnet_cidrs needs at least two valid CIDRs inside the VPC, e.g. 10.0.40.0/24."
  }
}

# The Kubernetes API is reachable inside the VPC (Rancher uses that) and,
# for these CIDRs, from the internet. OpenTofu talks to the public endpoint
# from wherever it runs, on deploy and on teardown, so narrowing this to a
# fixed address can make a later 'suse-demo down' from elsewhere fail.
variable "api_public_cidrs" {
  type        = list(string)
  default     = ["0.0.0.0/0"]
  description = "CIDRs allowed to reach the public API endpoint. Access still needs IAM credentials."
}

variable "admin_principal_arns" {
  type        = list(string)
  default     = []
  description = "IAM users or roles given cluster admin, besides whoever creates the cluster."
}
