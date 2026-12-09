# Inside the cluster, as the identity that created it. The token is minted
# fresh on every plan and apply, so no kubeconfig or AWS CLI is needed.

data "aws_eks_cluster_auth" "this" {
  name = aws_eks_cluster.this.name
}

provider "kubernetes" {
  host                   = aws_eks_cluster.this.endpoint
  cluster_ca_certificate = base64decode(aws_eks_cluster.this.certificate_authority[0].data)
  token                  = data.aws_eks_cluster_auth.this.token
}

# The import stage runs on the Rancher server, which has no AWS identity to
# sign in with. It applies Rancher's registration manifest with this service
# account's token instead. cluster-admin, because the manifest creates a
# namespace, a ClusterRole and the binding that gives Rancher's agent the
# same.
resource "kubernetes_service_account_v1" "rancher_import" {
  metadata {
    name      = "rancher-import"
    namespace = "kube-system"
  }

  depends_on = [aws_eks_node_group.default]
}

resource "kubernetes_cluster_role_binding_v1" "rancher_import" {
  metadata {
    name = "rancher-import"
  }

  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "ClusterRole"
    name      = "cluster-admin"
  }

  subject {
    kind      = "ServiceAccount"
    name      = kubernetes_service_account_v1.rancher_import.metadata[0].name
    namespace = "kube-system"
  }
}

resource "kubernetes_secret_v1" "rancher_import" {
  metadata {
    name      = "rancher-import-token"
    namespace = "kube-system"
    annotations = {
      "kubernetes.io/service-account.name" = kubernetes_service_account_v1.rancher_import.metadata[0].name
    }
  }

  type                           = "kubernetes.io/service-account-token"
  wait_for_service_account_token = true
}

# The default storage class: gp3 through the CSI driver. EKS's own gp2 class
# is not marked default, and uses the in-tree provisioner that no longer
# exists.
resource "kubernetes_storage_class_v1" "gp3" {
  metadata {
    name = "gp3"
    annotations = {
      "storageclass.kubernetes.io/is-default-class" = "true"
    }
  }

  storage_provisioner    = "ebs.csi.aws.com"
  volume_binding_mode    = "WaitForFirstConsumer"
  allow_volume_expansion = true
  reclaim_policy         = "Delete"

  parameters = {
    type      = "gp3"
    encrypted = "true"
  }

  depends_on = [aws_eks_addon.ebs_csi]
}
