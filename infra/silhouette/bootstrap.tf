# What silhouette needs before its own ArgoCD can take over (homelab#4239): Sealed Secrets with its
# own key, ArgoCD, and the root Application that syncs deploy/silhouette/ of the public
# sometimeskind/factory repo from trunk (root-app.yaml). Delivered as
# Talos inline manifests, as talos/ bootstraps home: Talos creates what is missing and never
# updates or prunes, so a chart bump goes through `talosctl upgrade-k8s` (/sync-manifests).
#
# Not home's ArgoCD: the factory must not depend on the cluster it changes (homelab#3898). Not home's
# sealing key: with it the factory host could open every home secret.

data "helm_template" "sealed_secrets" {
  namespace        = "sealed-secrets"
  name             = "sealed-secrets"
  repository       = "https://bitnami.github.io/sealed-secrets"
  chart            = "sealed-secrets"
  version          = var.sealed_secrets_version
  kube_version     = var.kubernetes_version
  create_namespace = true
  include_crds     = true
  values = [yamlencode({
    priorityClassName = "system-cluster-critical"
  })]
}

data "helm_template" "argocd" {
  namespace        = "argocd"
  name             = "argocd"
  repository       = "https://argoproj.github.io/argo-helm"
  chart            = "argo-cd"
  version          = var.argocd_version
  kube_version     = var.kubernetes_version
  create_namespace = true
  values           = [file("${path.module}/argocd-values.yaml")]
}

locals {
  bootstrap_patches = [
    yamlencode({
      apiVersion = "v1alpha1"
      kind       = "KubeInlineManifestConfig"
      name       = "sealed-secrets"
      # helm_template doesn't render the namespace despite create_namespace (as on home).
      manifest = join("\n---\n", [
        yamlencode({ apiVersion = "v1", kind = "Namespace", metadata = { name = "sealed-secrets" } }),
        data.helm_template.sealed_secrets.manifest,
      ])
    }),
    yamlencode({
      apiVersion = "v1alpha1"
      kind       = "KubeInlineManifestConfig"
      name       = "argocd"
      # The factory repo is public, so the root app needs no repo credential.
      manifest = join("\n---\n", [
        yamlencode({ apiVersion = "v1", kind = "Namespace", metadata = { name = "argocd" } }),
        data.helm_template.argocd.manifest,
        file("${path.module}/root-app.yaml"),
      ])
    }),
  ]
}
