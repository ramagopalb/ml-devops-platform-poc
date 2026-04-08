# ML DevOps Platform POC

A production-ready reference implementation for cloud-native DevOps infrastructure supporting AI/ML workloads — demonstrating Terraform-managed GKE provisioning, Kubernetes model-serving configuration, a security-gated CI/CD pipeline, and Prometheus/Grafana observability.

## Architecture

```
┌──────────────────────────────────────────────────────────────────┐
│                     GCP Project                                   │
│                                                                    │
│  ┌──────────────────────────────────────────────────────────┐    │
│  │                  GKE Cluster                              │    │
│  │                                                           │    │
│  │  ┌─────────────────┐   ┌──────────────────────────────┐  │    │
│  │  │  Standard Pool   │   │       GPU Node Pool           │  │    │
│  │  │  (system/infra)  │   │  (model training/serving)    │  │    │
│  │  └─────────────────┘   └──────────────────────────────┘  │    │
│  │                                                           │    │
│  │  ┌──────────────────────────────────────────────────┐    │    │
│  │  │           ml-serving Namespace                    │    │    │
│  │  │  ResourceQuota | LimitRange | RBAC | NetworkPolicy│    │    │
│  │  │                                                   │    │    │
│  │  │  ┌──────────────┐  ┌──────────────────────────┐  │    │    │
│  │  │  │ Model Server │  │  Prometheus + Grafana     │  │    │    │
│  │  │  │ Deployment   │  │  (inference latency,      │  │    │    │
│  │  │  │ HPA + PDB    │  │   error rate, GPU util)   │  │    │    │
│  │  │  └──────────────┘  └──────────────────────────┘  │    │    │
│  │  └──────────────────────────────────────────────────┘    │    │
│  └──────────────────────────────────────────────────────────┘    │
│                                                                    │
│  ┌──────────────┐  ┌──────────────────┐  ┌───────────────────┐  │
│  │  Secret Mgr  │  │  Artifact Registry│  │  Cloud Monitoring │  │
│  │  (API keys,  │  │  (model images)   │  │  (SLO alerting)   │  │
│  │   creds)     │  │                   │  │                   │  │
│  └──────────────┘  └──────────────────┘  └───────────────────┘  │
└──────────────────────────────────────────────────────────────────┘
```

## Modules

### Terraform (`terraform/modules/`)

| Module | Purpose |
|--------|---------|
| `gke_cluster` | GKE cluster with standard + GPU node pools, Workload Identity, autoscaling |
| `model_serving` | K8s namespace with ResourceQuota, LimitRange, RBAC, NetworkPolicy, HPA |

### Platform (`platform/`)

| File | Purpose |
|------|---------|
| `model_deployer.py` | `ModelDeployer` — manages Kubernetes deployments for ML models (deploy, rollback, health check) |
| `health_checker.py` | `ModelHealthChecker` — queries Prometheus for inference latency, error rate, GPU utilization |

### CI/CD (`cicd/deploy.yml`)

GitHub Actions pipeline:
1. **lint** — ruff + terraform fmt check
2. **security-scan** — Trivy container scan (CRITICAL/HIGH fail), tfsec IaC scan
3. **test** — pytest unit tests
4. **terraform-plan** — plan on PRs, post diff to PR comment
5. **deploy** — `terraform apply` + Helm deploy (main branch only)
6. **smoke-test** — model API health check + Prometheus metric verification

## Key Design Decisions

- **GPU node pool** with `nvidia.com/gpu` toleration — model serving jobs scheduled exclusively here
- **OPA admission controller** — enforces resource limits and image registry policy (no unscanned images)
- **HPA on inference latency** — scales model server pods based on p99 latency, not just CPU
- **PodDisruptionBudget** — ensures at least 1 model server pod available during node upgrades
- **Workload Identity** — pods authenticate to GCP APIs without static service account keys

## Running Tests

```bash
pip install pytest
pytest tests/ -v
```

## Infrastructure Deployment

```bash
cd terraform/environments/dev
terraform init
terraform plan -out=tfplan
terraform apply tfplan
```
