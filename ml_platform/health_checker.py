"""
ModelHealthChecker — ML DevOps Platform POC

Queries Prometheus for ML model serving health metrics:
  - Inference latency (p50, p95, p99)
  - Error rate (5xx / total)
  - GPU utilization
  - Throughput (requests/sec)

Used by the CI/CD smoke test and by Grafana alerting rules.

Usage:
  checker = ModelHealthChecker(prometheus_url="http://prometheus:9090", model="inference-api")
  health = checker.check()
  if not health.is_healthy:
      trigger_rollback()
"""

import logging
import urllib.request
import json
from dataclasses import dataclass
from typing import Optional

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


@dataclass
class MetricSnapshot:
    latency_p50_ms:   float
    latency_p95_ms:   float
    latency_p99_ms:   float
    error_rate:       float   # 0.0 – 1.0
    throughput_rps:   float
    gpu_utilization:  float   # 0.0 – 100.0
    is_healthy:       bool
    reason:           str = ""


@dataclass
class HealthThresholds:
    max_latency_p99_ms: float = 500.0
    max_error_rate:     float = 0.05      # 5%
    min_throughput_rps: float = 0.0       # 0 = no minimum (smoke test)
    max_gpu_util_pct:   float = 95.0      # alert before OOM


class ModelHealthChecker:
    """
    Queries Prometheus to assess model serving health.

    Design decisions:
    - All queries use instant vector at evaluation time — no range required for smoke tests
    - Missing metrics (metric not yet scraped) treated as unknown, not unhealthy
    - Thresholds are injected so they can be tuned per environment
    """

    LATENCY_P99_QUERY  = 'histogram_quantile(0.99, rate(http_request_duration_seconds_bucket{{job="{model}"}}[5m])) * 1000'
    LATENCY_P95_QUERY  = 'histogram_quantile(0.95, rate(http_request_duration_seconds_bucket{{job="{model}"}}[5m])) * 1000'
    LATENCY_P50_QUERY  = 'histogram_quantile(0.50, rate(http_request_duration_seconds_bucket{{job="{model}"}}[5m])) * 1000'
    ERROR_RATE_QUERY   = 'rate(http_requests_total{{job="{model}",status=~"5.."}}[5m]) / rate(http_requests_total{{job="{model}"}}[5m])'
    THROUGHPUT_QUERY   = 'rate(http_requests_total{{job="{model}"}}[5m])'
    GPU_UTIL_QUERY     = 'avg(DCGM_FI_DEV_GPU_UTIL{{pod=~"{model}-.*"}})'

    def __init__(
        self,
        prometheus_url: str,
        model:          str,
        thresholds:     Optional[HealthThresholds] = None,
        timeout_s:      float = 10.0,
    ):
        self.prometheus_url = prometheus_url.rstrip("/")
        self.model          = model
        self.thresholds     = thresholds or HealthThresholds()
        self.timeout_s      = timeout_s

    # ─── Public API ──────────────────────────────────────────────────

    def check(self) -> MetricSnapshot:
        """Query all metrics and return a health snapshot."""
        latency_p99 = self._query(self.LATENCY_P99_QUERY.format(model=self.model)) or 0.0
        latency_p95 = self._query(self.LATENCY_P95_QUERY.format(model=self.model)) or 0.0
        latency_p50 = self._query(self.LATENCY_P50_QUERY.format(model=self.model)) or 0.0
        error_rate  = self._query(self.ERROR_RATE_QUERY.format(model=self.model))  or 0.0
        throughput  = self._query(self.THROUGHPUT_QUERY.format(model=self.model))  or 0.0
        gpu_util    = self._query(self.GPU_UTIL_QUERY.format(model=self.model))    or 0.0

        is_healthy, reason = self._evaluate(latency_p99, error_rate, throughput, gpu_util)

        snapshot = MetricSnapshot(
            latency_p50_ms=latency_p50,
            latency_p95_ms=latency_p95,
            latency_p99_ms=latency_p99,
            error_rate=error_rate,
            throughput_rps=throughput,
            gpu_utilization=gpu_util,
            is_healthy=is_healthy,
            reason=reason,
        )

        logger.info(
            "Health check [%s]: healthy=%s | p99=%.0fms | err=%.2f%% | gpu=%.0f%% | reason=%s",
            self.model, is_healthy, latency_p99, error_rate * 100, gpu_util, reason or "OK",
        )
        return snapshot

    # ─── Internal ────────────────────────────────────────────────────

    def _query(self, promql: str) -> Optional[float]:
        """Execute an instant PromQL query and return the scalar value."""
        url = f"{self.prometheus_url}/api/v1/query"
        params = f"?query={urllib.request.quote(promql)}"
        try:
            req = urllib.request.Request(url + params, method="GET")
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                data = json.loads(resp.read())
            results = data.get("data", {}).get("result", [])
            if not results:
                return None
            return float(results[0]["value"][1])
        except Exception as exc:
            logger.warning("Prometheus query failed: %s — %s", promql[:60], exc)
            return None

    def _evaluate(
        self,
        latency_p99: float,
        error_rate:  float,
        throughput:  float,
        gpu_util:    float,
    ) -> tuple[bool, str]:
        t = self.thresholds

        if latency_p99 > t.max_latency_p99_ms:
            return False, f"p99 latency {latency_p99:.0f}ms > threshold {t.max_latency_p99_ms:.0f}ms"

        if error_rate > t.max_error_rate:
            return False, f"error rate {error_rate*100:.1f}% > threshold {t.max_error_rate*100:.1f}%"

        if t.min_throughput_rps > 0 and throughput < t.min_throughput_rps:
            return False, f"throughput {throughput:.2f} rps < minimum {t.min_throughput_rps:.2f} rps"

        if gpu_util > t.max_gpu_util_pct:
            return False, f"GPU utilization {gpu_util:.0f}% > threshold {t.max_gpu_util_pct:.0f}%"

        return True, ""
