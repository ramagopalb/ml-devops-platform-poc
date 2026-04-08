"""
Unit tests for ML DevOps Platform POC

Tests cover:
- ModelDeployer: deploy, rollback, state management
- ModelHealthChecker: metric evaluation, threshold logic
- HealthThresholds: defaults and custom values

Run with: pytest tests/test_platform.py -v
"""

import sys
import time
import json
from unittest.mock import MagicMock, patch

sys.path.insert(0, "ml_platform")

from model_deployer import ModelDeployer, DeploymentStatus, DeploymentState, DeployResult  # noqa: E402
from health_checker import ModelHealthChecker, MetricSnapshot, HealthThresholds  # noqa: E402


# ─────────────────────────────────────────────────────────────────────
# ModelDeployer tests
# ─────────────────────────────────────────────────────────────────────

class TestModelDeployer:
    def _make_deployer(self, **kwargs):
        return ModelDeployer(
            namespace="ml-serving",
            deployment_name="inference-api",
            k8s_client=None,
            poll_interval_s=kwargs.pop("poll_interval_s", 0.01),
            deploy_timeout_s=kwargs.pop("deploy_timeout_s", 1.0),
            **kwargs,
        )

    # ── Instantiation ─────────────────────────────────────────────

    def test_instantiation(self):
        d = self._make_deployer()
        assert d.namespace == "ml-serving"
        assert d.deployment_name == "inference-api"

    def test_default_poll_interval(self):
        d = ModelDeployer(namespace="ns", deployment_name="dep")
        assert d.poll_interval_s == 5.0

    def test_default_deploy_timeout(self):
        d = ModelDeployer(namespace="ns", deployment_name="dep")
        assert d.deploy_timeout_s == 300.0

    def test_initial_state_is_none(self):
        d = self._make_deployer()
        assert d._state is None

    # ── Deploy success path ───────────────────────────────────────

    def test_deploy_sets_image(self):
        d = self._make_deployer()
        # Pre-seed state so _get_current_image works
        d._state = DeploymentState(
            name="inference-api", namespace="ml-serving",
            current_image="gcr.io/proj/model:v1",
            previous_image=None, desired_replicas=2,
            ready_replicas=2, status=DeploymentStatus.READY,
        )
        # Make _wait_for_ready succeed immediately
        with patch.object(d, "_wait_for_ready"):
            result = d.deploy("gcr.io/proj/model:v2")
        assert result.success is True
        assert result.image == "gcr.io/proj/model:v2"

    def test_deploy_stores_previous_image(self):
        d = self._make_deployer()
        d._state = DeploymentState(
            name="inference-api", namespace="ml-serving",
            current_image="gcr.io/proj/model:v1",
            previous_image=None, desired_replicas=2,
            ready_replicas=2, status=DeploymentStatus.READY,
        )
        with patch.object(d, "_wait_for_ready"):
            d.deploy("gcr.io/proj/model:v2")
        assert d._state.previous_image == "gcr.io/proj/model:v1"

    def test_deploy_returns_ready_status_on_success(self):
        d = self._make_deployer()
        d._state = DeploymentState(
            name="inference-api", namespace="ml-serving",
            current_image="gcr.io/proj/model:v1",
            previous_image=None, desired_replicas=2,
            ready_replicas=2, status=DeploymentStatus.READY,
        )
        with patch.object(d, "_wait_for_ready"):
            result = d.deploy("gcr.io/proj/model:v2")
        assert result.status == DeploymentStatus.READY

    def test_deploy_records_duration(self):
        d = self._make_deployer()
        d._state = DeploymentState(
            name="inference-api", namespace="ml-serving",
            current_image="gcr.io/proj/model:v1",
            previous_image=None, desired_replicas=2,
            ready_replicas=2, status=DeploymentStatus.READY,
        )
        with patch.object(d, "_wait_for_ready"):
            result = d.deploy("gcr.io/proj/model:v2")
        assert result.duration_s >= 0.0

    # ── Deploy failure + rollback path ────────────────────────────

    def test_deploy_rolls_back_on_timeout(self):
        d = self._make_deployer(deploy_timeout_s=0.01, poll_interval_s=0.1)
        d._state = DeploymentState(
            name="inference-api", namespace="ml-serving",
            current_image="gcr.io/proj/model:v1",
            previous_image=None, desired_replicas=2,
            ready_replicas=0,  # never becomes ready
            status=DeploymentStatus.PENDING,
        )
        result = d.deploy("gcr.io/proj/model:v2")
        assert result.success is False
        assert result.rolled_back is True

    def test_deploy_failure_status_is_failed(self):
        d = self._make_deployer(deploy_timeout_s=0.01, poll_interval_s=0.1)
        d._state = DeploymentState(
            name="inference-api", namespace="ml-serving",
            current_image="gcr.io/proj/model:v1",
            previous_image=None, desired_replicas=2,
            ready_replicas=0, status=DeploymentStatus.PENDING,
        )
        result = d.deploy("gcr.io/proj/model:v2")
        assert result.status == DeploymentStatus.FAILED

    def test_deploy_failure_message_contains_rollback_info(self):
        d = self._make_deployer(deploy_timeout_s=0.01, poll_interval_s=0.1)
        d._state = DeploymentState(
            name="inference-api", namespace="ml-serving",
            current_image="gcr.io/proj/model:v1",
            previous_image=None, desired_replicas=2,
            ready_replicas=0, status=DeploymentStatus.PENDING,
        )
        result = d.deploy("gcr.io/proj/model:v2")
        assert "Rolled back" in result.message or "rolled back" in result.message.lower()

    # ── Explicit rollback ─────────────────────────────────────────

    def test_explicit_rollback_success(self):
        d = self._make_deployer()
        d._state = DeploymentState(
            name="inference-api", namespace="ml-serving",
            current_image="gcr.io/proj/model:v2",
            previous_image="gcr.io/proj/model:v1",
            desired_replicas=2, ready_replicas=2,
            status=DeploymentStatus.READY,
        )
        result = d.rollback()
        assert result.success is True
        assert result.rolled_back is True
        assert result.image == "gcr.io/proj/model:v1"

    def test_explicit_rollback_fails_without_previous(self):
        d = self._make_deployer()
        d._state = DeploymentState(
            name="inference-api", namespace="ml-serving",
            current_image="gcr.io/proj/model:v1",
            previous_image=None,
            desired_replicas=2, ready_replicas=2,
            status=DeploymentStatus.READY,
        )
        result = d.rollback()
        assert result.success is False

    def test_explicit_rollback_fails_with_no_state(self):
        d = self._make_deployer()
        result = d.rollback()
        assert result.success is False

    def test_rollback_increments_count(self):
        d = self._make_deployer()
        d._state = DeploymentState(
            name="inference-api", namespace="ml-serving",
            current_image="gcr.io/proj/model:v2",
            previous_image="gcr.io/proj/model:v1",
            desired_replicas=2, ready_replicas=2,
            status=DeploymentStatus.READY, rollback_count=0,
        )
        d.rollback()
        assert d._state.rollback_count == 1

    # ── is_ready ──────────────────────────────────────────────────

    def test_is_ready_true_when_all_replicas_ready(self):
        d = self._make_deployer()
        d._state = DeploymentState(
            name="inference-api", namespace="ml-serving",
            current_image="gcr.io/proj/model:v1",
            previous_image=None, desired_replicas=2,
            ready_replicas=2, status=DeploymentStatus.READY,
        )
        assert d.is_ready() is True

    def test_is_ready_false_when_no_replicas_ready(self):
        d = self._make_deployer()
        d._state = DeploymentState(
            name="inference-api", namespace="ml-serving",
            current_image="gcr.io/proj/model:v1",
            previous_image=None, desired_replicas=2,
            ready_replicas=0, status=DeploymentStatus.PENDING,
        )
        assert d.is_ready() is False

    # ── get_status ────────────────────────────────────────────────

    def test_get_status_returns_deployment_state(self):
        d = self._make_deployer()
        state = d.get_status()
        assert isinstance(state, DeploymentState)

    def test_get_status_populates_default_state(self):
        d = self._make_deployer()
        state = d.get_status()
        assert state.name == "inference-api"
        assert state.namespace == "ml-serving"


# ─────────────────────────────────────────────────────────────────────
# HealthThresholds tests
# ─────────────────────────────────────────────────────────────────────

class TestHealthThresholds:
    def test_default_latency_threshold(self):
        assert HealthThresholds().max_latency_p99_ms == 500.0

    def test_default_error_rate_threshold(self):
        assert HealthThresholds().max_error_rate == 0.05

    def test_default_gpu_util_threshold(self):
        assert HealthThresholds().max_gpu_util_pct == 95.0

    def test_default_min_throughput(self):
        assert HealthThresholds().min_throughput_rps == 0.0

    def test_custom_latency_threshold(self):
        assert HealthThresholds(max_latency_p99_ms=200.0).max_latency_p99_ms == 200.0

    def test_custom_error_rate(self):
        assert HealthThresholds(max_error_rate=0.01).max_error_rate == 0.01


# ─────────────────────────────────────────────────────────────────────
# ModelHealthChecker tests
# ─────────────────────────────────────────────────────────────────────

class TestModelHealthChecker:
    def _make_checker(self, **kwargs):
        return ModelHealthChecker(
            prometheus_url="http://prometheus:9090",
            model="inference-api",
            **kwargs,
        )

    def _mock_query(self, checker, return_values: dict):
        """Patch _query to return specific values per promql fragment."""
        def side_effect(promql):
            for key, val in return_values.items():
                if key in promql:
                    return val
            return 0.0
        checker._query = side_effect

    # ── Instantiation ─────────────────────────────────────────────

    def test_instantiation(self):
        c = self._make_checker()
        assert c.model == "inference-api"
        assert c.prometheus_url == "http://prometheus:9090"

    def test_default_thresholds_applied(self):
        c = self._make_checker()
        assert c.thresholds.max_latency_p99_ms == 500.0

    def test_custom_thresholds(self):
        t = HealthThresholds(max_latency_p99_ms=200.0)
        c = self._make_checker(thresholds=t)
        assert c.thresholds.max_latency_p99_ms == 200.0

    # ── Healthy scenarios ─────────────────────────────────────────

    def test_healthy_when_all_metrics_within_thresholds(self):
        c = self._make_checker()
        self._mock_query(c, {"0.99": 300.0, "0.95": 200.0, "0.50": 100.0,
                              "5..": 0.01, "up{": 50.0, "GPU": 60.0})
        snap = c.check()
        assert snap.is_healthy is True

    def test_healthy_snapshot_has_no_reason(self):
        c = self._make_checker()
        self._mock_query(c, {"0.99": 100.0, "5..": 0.0, "GPU": 50.0})
        snap = c.check()
        assert snap.reason == ""

    def test_healthy_at_zero_latency(self):
        c = self._make_checker()
        self._mock_query(c, {})
        snap = c.check()
        assert snap.is_healthy is True  # 0 < threshold

    # ── Unhealthy scenarios ───────────────────────────────────────

    def test_unhealthy_when_p99_exceeds_threshold(self):
        c = self._make_checker(thresholds=HealthThresholds(max_latency_p99_ms=300.0))
        self._mock_query(c, {"0.99": 600.0})
        snap = c.check()
        assert snap.is_healthy is False

    def test_unhealthy_reason_mentions_latency(self):
        c = self._make_checker(thresholds=HealthThresholds(max_latency_p99_ms=300.0))
        self._mock_query(c, {"0.99": 600.0})
        snap = c.check()
        assert "latency" in snap.reason.lower() or "p99" in snap.reason.lower()

    def test_unhealthy_when_error_rate_exceeds_threshold(self):
        c = self._make_checker(thresholds=HealthThresholds(max_error_rate=0.05))
        self._mock_query(c, {"0.99": 100.0, "5..": 0.10})
        snap = c.check()
        assert snap.is_healthy is False

    def test_unhealthy_reason_mentions_error_rate(self):
        c = self._make_checker(thresholds=HealthThresholds(max_error_rate=0.05))
        self._mock_query(c, {"0.99": 100.0, "5..": 0.10})
        snap = c.check()
        assert "error" in snap.reason.lower()

    def test_unhealthy_when_gpu_util_exceeds_threshold(self):
        c = self._make_checker(thresholds=HealthThresholds(max_gpu_util_pct=90.0))
        self._mock_query(c, {"0.99": 100.0, "5..": 0.0, "GPU": 97.0})
        snap = c.check()
        assert snap.is_healthy is False

    def test_unhealthy_reason_mentions_gpu(self):
        c = self._make_checker(thresholds=HealthThresholds(max_gpu_util_pct=90.0))
        self._mock_query(c, {"0.99": 100.0, "5..": 0.0, "GPU": 97.0})
        snap = c.check()
        assert "gpu" in snap.reason.lower()

    def test_unhealthy_when_throughput_below_minimum(self):
        c = self._make_checker(thresholds=HealthThresholds(min_throughput_rps=10.0))
        self._mock_query(c, {"0.99": 100.0, "5..": 0.0, "rate(http_requests_total{": 2.0})
        snap = c.check()
        assert snap.is_healthy is False

    # ── MetricSnapshot fields ─────────────────────────────────────

    def test_snapshot_stores_latency_p99(self):
        c = self._make_checker()
        self._mock_query(c, {"0.99": 350.0})
        snap = c.check()
        assert snap.latency_p99_ms == 350.0

    def test_snapshot_stores_error_rate(self):
        c = self._make_checker()
        self._mock_query(c, {"5..": 0.03})
        snap = c.check()
        assert snap.error_rate == 0.03

    def test_snapshot_stores_gpu_util(self):
        c = self._make_checker()
        self._mock_query(c, {"GPU": 75.0})
        snap = c.check()
        assert snap.gpu_utilization == 75.0

    # ── Prometheus query failure handling ─────────────────────────

    def test_query_failure_returns_none(self):
        c = self._make_checker()
        with patch("urllib.request.urlopen", side_effect=Exception("connection refused")):
            result = c._query("up{}")
        assert result is None

    def test_check_succeeds_when_prometheus_unreachable(self):
        c = self._make_checker()
        with patch("urllib.request.urlopen", side_effect=Exception("connection refused")):
            snap = c.check()
        assert isinstance(snap, MetricSnapshot)
        assert snap.is_healthy is True  # all 0.0 < thresholds
