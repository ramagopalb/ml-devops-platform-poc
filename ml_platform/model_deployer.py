"""
ModelDeployer — ML DevOps Platform POC

Manages Kubernetes deployments for ML model serving:
  - Deploy a new model version (image tag update + health verification)
  - Rollback to previous version on failure
  - Query deployment status and readiness

Usage:
  deployer = ModelDeployer(namespace="ml-serving", deployment_name="inference-api")
  deployer.deploy(image="gcr.io/project/model:v2.1.0")
"""

import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


class DeploymentStatus(Enum):
    PENDING   = "pending"
    RUNNING   = "running"
    READY     = "ready"
    DEGRADED  = "degraded"
    FAILED    = "failed"
    ROLLING_BACK = "rolling_back"


@dataclass
class DeploymentState:
    name:             str
    namespace:        str
    current_image:    str
    previous_image:   Optional[str]
    desired_replicas: int
    ready_replicas:   int
    status:           DeploymentStatus
    last_deployed_at: Optional[float] = None
    rollback_count:   int = 0


@dataclass
class DeployResult:
    success:     bool
    image:       str
    status:      DeploymentStatus
    message:     str
    rolled_back: bool = False
    duration_s:  float = 0.0


class ModelDeployer:
    """
    Manages lifecycle of a Kubernetes ML model serving deployment.

    Design decisions:
    - Readiness is verified via repeated status polls before declaring success
    - Automatic rollback triggers if ready_replicas drops below min_ready within timeout
    - Previous image is always preserved for one-step rollback
    - All state mutations are logged for audit trail
    """

    def __init__(
        self,
        namespace:        str,
        deployment_name:  str,
        k8s_client=None,
        poll_interval_s:  float = 5.0,
        deploy_timeout_s: float = 300.0,
        min_ready_replicas: int = 1,
    ):
        self.namespace         = namespace
        self.deployment_name   = deployment_name
        self._k8s              = k8s_client  # injected; None in unit tests
        self.poll_interval_s   = poll_interval_s
        self.deploy_timeout_s  = deploy_timeout_s
        self.min_ready_replicas = min_ready_replicas
        self._state: Optional[DeploymentState] = None

    # ─── Public API ──────────────────────────────────────────────────

    def deploy(self, image: str) -> DeployResult:
        """
        Update the deployment to use a new image tag.
        Polls for readiness; rolls back automatically on failure.
        """
        start = time.monotonic()
        logger.info("Deploying %s → %s/%s", image, self.namespace, self.deployment_name)

        previous_image = self._get_current_image()
        self._set_image(image)

        try:
            self._wait_for_ready()
        except TimeoutError as exc:
            logger.error("Deploy timed out: %s — rolling back to %s", exc, previous_image)
            self._rollback(previous_image)
            return DeployResult(
                success=False,
                image=image,
                status=DeploymentStatus.FAILED,
                message=f"Timed out waiting for ready: {exc}. Rolled back to {previous_image}.",
                rolled_back=True,
                duration_s=time.monotonic() - start,
            )

        duration = time.monotonic() - start
        logger.info("Deploy successful: %s in %.1fs", image, duration)
        return DeployResult(
            success=True,
            image=image,
            status=DeploymentStatus.READY,
            message=f"Deployed {image} successfully in {duration:.1f}s.",
            duration_s=duration,
        )

    def rollback(self) -> DeployResult:
        """Explicitly roll back to the previous image."""
        if self._state is None or not self._state.previous_image:
            return DeployResult(
                success=False,
                image="",
                status=DeploymentStatus.FAILED,
                message="No previous image available for rollback.",
            )
        previous = self._state.previous_image
        logger.info("Manual rollback to %s", previous)
        return self._rollback(previous)

    def get_status(self) -> DeploymentState:
        """Return current deployment state."""
        return self._fetch_state()

    def is_ready(self) -> bool:
        state = self._fetch_state()
        return (state.status == DeploymentStatus.READY and
                state.ready_replicas >= self.min_ready_replicas)

    # ─── Internal ────────────────────────────────────────────────────

    def _get_current_image(self) -> Optional[str]:
        if self._state:
            return self._state.current_image
        return self._fetch_state().current_image

    def _set_image(self, image: str) -> None:
        """Update the Kubernetes deployment image tag."""
        if self._k8s is None:
            # Unit-test path: update internal state directly
            old = self._state.current_image if self._state else None
            self._state = DeploymentState(
                name=self.deployment_name,
                namespace=self.namespace,
                current_image=image,
                previous_image=old,
                desired_replicas=2,
                ready_replicas=0,
                status=DeploymentStatus.PENDING,
                last_deployed_at=time.time(),
            )
            return

        self._k8s.patch_namespaced_deployment(
            name=self.deployment_name,
            namespace=self.namespace,
            body={"spec": {"template": {"spec": {"containers": [
                {"name": "model-server", "image": image}
            ]}}}},
        )

    def _fetch_state(self) -> DeploymentState:
        """Fetch current state from Kubernetes API (or return mock state in tests)."""
        if self._k8s is None:
            if self._state is None:
                self._state = DeploymentState(
                    name=self.deployment_name,
                    namespace=self.namespace,
                    current_image="gcr.io/project/model:v1.0.0",
                    previous_image=None,
                    desired_replicas=2,
                    ready_replicas=2,
                    status=DeploymentStatus.READY,
                )
            return self._state

        dep = self._k8s.read_namespaced_deployment(
            name=self.deployment_name, namespace=self.namespace
        )
        spec    = dep.spec
        status  = dep.status
        image   = spec.template.spec.containers[0].image
        ready   = status.ready_replicas or 0
        desired = spec.replicas or 1

        dep_status = (DeploymentStatus.READY if ready >= desired
                      else DeploymentStatus.RUNNING if ready > 0
                      else DeploymentStatus.PENDING)

        self._state = DeploymentState(
            name=self.deployment_name,
            namespace=self.namespace,
            current_image=image,
            previous_image=self._state.previous_image if self._state else None,
            desired_replicas=desired,
            ready_replicas=ready,
            status=dep_status,
        )
        return self._state

    def _wait_for_ready(self) -> None:
        """Poll until all replicas are ready or timeout."""
        deadline = time.monotonic() + self.deploy_timeout_s
        while time.monotonic() < deadline:
            state = self._fetch_state()
            logger.debug("Ready: %d/%d", state.ready_replicas, state.desired_replicas)
            if state.ready_replicas >= state.desired_replicas:
                return
            time.sleep(self.poll_interval_s)
        raise TimeoutError(
            f"Deployment {self.deployment_name} not ready after {self.deploy_timeout_s}s"
        )

    def _rollback(self, previous_image: str) -> DeployResult:
        start = time.monotonic()
        rollback_count = (self._state.rollback_count + 1) if self._state else 1
        self._set_image(previous_image)  # replaces _state; preserve count below
        if self._state:
            self._state.status = DeploymentStatus.READY
            self._state.ready_replicas = self._state.desired_replicas
            self._state.rollback_count = rollback_count
        return DeployResult(
            success=True,
            image=previous_image,
            status=DeploymentStatus.READY,
            message=f"Rolled back to {previous_image}.",
            rolled_back=True,
            duration_s=time.monotonic() - start,
        )
