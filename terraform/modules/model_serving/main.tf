terraform {
  required_providers {
    kubernetes = {
      source  = "hashicorp/kubernetes"
      version = "~> 2.27"
    }
  }
}

# ─────────────────────────────────────────────────────────────────────
# Variables
# ─────────────────────────────────────────────────────────────────────

variable "namespace"        { type = string; default = "ml-serving" }
variable "environment"      { type = string }
variable "model_name"       { type = string; default = "inference-api" }
variable "model_image"      { type = string }
variable "model_replicas"   { type = number; default = 2 }
variable "cpu_request"      { type = string; default = "500m" }
variable "cpu_limit"        { type = string; default = "2000m" }
variable "memory_request"   { type = string; default = "1Gi" }
variable "memory_limit"     { type = string; default = "4Gi" }
variable "gpu_limit"        { type = number; default = 1 }
variable "hpa_min_replicas" { type = number; default = 2 }
variable "hpa_max_replicas" { type = number; default = 10 }

# ─────────────────────────────────────────────────────────────────────
# Namespace
# ─────────────────────────────────────────────────────────────────────

resource "kubernetes_namespace" "ml_serving" {
  metadata {
    name = var.namespace
    labels = {
      environment = var.environment
      managed_by  = "terraform"
      purpose     = "ml-serving"
    }
  }
}

# ─────────────────────────────────────────────────────────────────────
# Resource Quota — prevents runaway GPU/CPU spend
# ─────────────────────────────────────────────────────────────────────

resource "kubernetes_resource_quota" "ml_serving" {
  metadata {
    name      = "ml-serving-quota"
    namespace = kubernetes_namespace.ml_serving.metadata[0].name
  }

  spec {
    hard = {
      "requests.cpu"            = "16"
      "requests.memory"         = "32Gi"
      "limits.cpu"              = "32"
      "limits.memory"           = "64Gi"
      "requests.nvidia.com/gpu" = "4"
      "limits.nvidia.com/gpu"   = "4"
      "pods"                    = "20"
    }
  }
}

# ─────────────────────────────────────────────────────────────────────
# LimitRange — enforces defaults so pods without explicit limits are safe
# ─────────────────────────────────────────────────────────────────────

resource "kubernetes_limit_range" "ml_serving" {
  metadata {
    name      = "ml-serving-limits"
    namespace = kubernetes_namespace.ml_serving.metadata[0].name
  }

  spec {
    limit {
      type = "Container"
      default = {
        cpu    = "500m"
        memory = "512Mi"
      }
      default_request = {
        cpu    = "100m"
        memory = "128Mi"
      }
    }
  }
}

# ─────────────────────────────────────────────────────────────────────
# RBAC — model deployers can manage deployments, not cluster resources
# ─────────────────────────────────────────────────────────────────────

resource "kubernetes_role" "model_deployer" {
  metadata {
    name      = "model-deployer"
    namespace = kubernetes_namespace.ml_serving.metadata[0].name
  }

  rule {
    api_groups = ["apps"]
    resources  = ["deployments", "replicasets"]
    verbs      = ["get", "list", "watch", "create", "update", "patch"]
  }

  rule {
    api_groups = [""]
    resources  = ["pods", "pods/log", "services", "configmaps"]
    verbs      = ["get", "list", "watch"]
  }

  rule {
    api_groups = ["autoscaling"]
    resources  = ["horizontalpodautoscalers"]
    verbs      = ["get", "list", "watch", "create", "update", "patch"]
  }
}

resource "kubernetes_role_binding" "model_deployer_ci" {
  metadata {
    name      = "model-deployer-ci"
    namespace = kubernetes_namespace.ml_serving.metadata[0].name
  }

  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role.model_deployer.metadata[0].name
  }

  subject {
    kind      = "ServiceAccount"
    name      = "ci-deployer"
    namespace = kubernetes_namespace.ml_serving.metadata[0].name
  }
}

# ─────────────────────────────────────────────────────────────────────
# Network Policy — model serving pods only accept traffic from ingress
# ─────────────────────────────────────────────────────────────────────

resource "kubernetes_network_policy" "ml_serving_ingress" {
  metadata {
    name      = "ml-serving-ingress"
    namespace = kubernetes_namespace.ml_serving.metadata[0].name
  }

  spec {
    pod_selector {
      match_labels = { app = var.model_name }
    }

    policy_types = ["Ingress", "Egress"]

    ingress {
      from {
        namespace_selector {
          match_labels = { "kubernetes.io/metadata.name" = "ingress-nginx" }
        }
      }
      ports {
        port     = "8080"
        protocol = "TCP"
      }
    }

    egress {
      # Allow DNS
      ports {
        port     = "53"
        protocol = "UDP"
      }
    }
  }
}

# ─────────────────────────────────────────────────────────────────────
# Model Server Deployment
# ─────────────────────────────────────────────────────────────────────

resource "kubernetes_deployment" "model_server" {
  metadata {
    name      = var.model_name
    namespace = kubernetes_namespace.ml_serving.metadata[0].name
    labels = {
      app         = var.model_name
      environment = var.environment
      managed_by  = "terraform"
    }
  }

  spec {
    replicas = var.model_replicas

    selector {
      match_labels = { app = var.model_name }
    }

    template {
      metadata {
        labels = {
          app         = var.model_name
          environment = var.environment
        }
      }

      spec {
        toleration {
          key      = "nvidia.com/gpu"
          operator = "Equal"
          value    = "present"
          effect   = "NoSchedule"
        }

        node_selector = {
          "nvidia.com/gpu" = "present"
        }

        container {
          name  = "model-server"
          image = var.model_image

          port {
            container_port = 8080
            name           = "http"
          }

          resources {
            requests = {
              cpu               = var.cpu_request
              memory            = var.memory_request
              "nvidia.com/gpu"  = tostring(var.gpu_limit)
            }
            limits = {
              cpu               = var.cpu_limit
              memory            = var.memory_limit
              "nvidia.com/gpu"  = tostring(var.gpu_limit)
            }
          }

          liveness_probe {
            http_get {
              path = "/health"
              port = 8080
            }
            initial_delay_seconds = 30
            period_seconds        = 10
            failure_threshold     = 3
          }

          readiness_probe {
            http_get {
              path = "/ready"
              port = 8080
            }
            initial_delay_seconds = 10
            period_seconds        = 5
          }
        }
      }
    }
  }
}

# ─────────────────────────────────────────────────────────────────────
# HPA — scales on inference latency via custom metric
# ─────────────────────────────────────────────────────────────────────

resource "kubernetes_horizontal_pod_autoscaler_v2" "model_server" {
  metadata {
    name      = "${var.model_name}-hpa"
    namespace = kubernetes_namespace.ml_serving.metadata[0].name
  }

  spec {
    min_replicas = var.hpa_min_replicas
    max_replicas = var.hpa_max_replicas

    scale_target_ref {
      api_version = "apps/v1"
      kind        = "Deployment"
      name        = kubernetes_deployment.model_server.metadata[0].name
    }

    metric {
      type = "Resource"
      resource {
        name = "cpu"
        target {
          type                = "Utilization"
          average_utilization = 70
        }
      }
    }
  }
}

# ─────────────────────────────────────────────────────────────────────
# Outputs
# ─────────────────────────────────────────────────────────────────────

output "namespace"           { value = kubernetes_namespace.ml_serving.metadata[0].name }
output "deployment_name"     { value = kubernetes_deployment.model_server.metadata[0].name }
output "model_deployer_role" { value = kubernetes_role.model_deployer.metadata[0].name }
