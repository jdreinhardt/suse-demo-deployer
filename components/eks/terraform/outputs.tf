output "cluster_name" {
  description = "EKS cluster name"
  value       = aws_eks_cluster.this.name
}

output "rancher_cluster_name" {
  description = "The cluster's name in Rancher"
  value       = var.rancher_cluster_name
}

output "kubernetes_version" {
  description = "Kubernetes version EKS runs"
  value       = aws_eks_cluster.this.version
}

output "endpoint" {
  description = "Kubernetes API endpoint"
  value       = aws_eks_cluster.this.endpoint
}

output "certificate_authority" {
  description = "Cluster CA certificate, base64-encoded PEM"
  value       = aws_eks_cluster.this.certificate_authority[0].data
}

output "import_token" {
  description = "Token of the rancher-import service account, for the import stage"
  value       = kubernetes_secret_v1.rancher_import.data["token"]
  sensitive   = true
}

output "kubeconfig_command" {
  description = "Writes a kubeconfig entry for the cluster (needs the AWS CLI)"
  value       = "aws eks update-kubeconfig --region ${var.aws_region} --name ${aws_eks_cluster.this.name}"
}
