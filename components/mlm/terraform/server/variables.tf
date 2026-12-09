variable "mlm_instance_type" {
  type = string
}

variable "keypair_name" {
  type        = string
  description = "Name of the AWS keypair to assign to instance"
}

variable "smlm_host_name" {
  type        = string
  default     = "mlm"
  description = "The hostname for the Multi-Linux Manager server"
}

variable "data_disk_size" {
  type    = number
  default = 150
}

variable "enable_db_disk" {
  type        = bool
  default     = null
  description = "Create a second disk to be used for the database. Unset: when db_disk_size is set."
}

variable "db_disk_size" {
  type        = number
  default     = null
  description = "Size of the database disk in GiB. Unset: no separate disk (50 GiB if enable_db_disk is true)."
}
