"""Static description of the fictional "Halyard Commerce" platform used by every synthetic incident.

Everything here is invented for the demo. The topology is shared across cases; each case varies telemetry,
deployments and logs on top of it.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from incidentpilot.domain.models import DependencyEdge, RootCause, Runbook


@dataclass(frozen=True)
class MetricSpec:
    name: str
    unit: str
    baseline: float
    #: Hard ceiling (pool size, max connections, ratio=1.0). ``None`` means unbounded.
    capacity: float | None = None
    #: True for metrics where a *drop* is the bad direction (success ratio, ready replicas, consume rate).
    lower_is_worse: bool = False
    noise: float = 0.03


@dataclass(frozen=True)
class ServiceSpec:
    name: str
    owner_team: str
    description: str
    metrics: tuple[MetricSpec, ...] = field(default_factory=tuple)
    external: bool = False


def _http(rate: float, err: float, p99: float, cpu: float) -> tuple[MetricSpec, ...]:
    return (
        MetricSpec("request_rate", "req/min", rate),
        MetricSpec("error_rate", "ratio", err, capacity=1.0, noise=0.15),
        MetricSpec("latency_p99_ms", "ms", p99, noise=0.06),
        MetricSpec("cpu_pct", "%", cpu, capacity=100.0, noise=0.05),
    )


def _pool(in_use: float, size: float) -> tuple[MetricSpec, ...]:
    return (
        MetricSpec("db_pool_in_use", "connections", in_use, capacity=size, noise=0.06),
        MetricSpec("db_pool_wait_ms", "ms", 2.0, noise=0.2),
    )


def _upstream(p99: float) -> tuple[MetricSpec, ...]:
    return (
        MetricSpec("upstream_latency_p99_ms", "ms", p99, noise=0.06),
        MetricSpec("upstream_timeout_rate", "ratio", 0.001, capacity=1.0, noise=0.3),
    )


SERVICES: dict[str, ServiceSpec] = {
    s.name: s
    for s in (
        ServiceSpec(
            "edge-gateway",
            "platform-edge",
            "Public HTTP entry point and synthetic monitoring target.",
            (
                *_http(5200, 0.002, 310, 28),
                MetricSpec("synthetic_check_success", "ratio", 1.0, capacity=1.0, lower_is_worse=True, noise=0.002),
            ),
        ),
        ServiceSpec(
            "checkout-api",
            "checkout",
            "Cart and checkout orchestration.",
            (*_http(1200, 0.002, 260, 35), *_pool(12, 40)),
        ),
        ServiceSpec(
            "payments-api",
            "payments",
            "Payment authorisation; calls the external fraud-partner.",
            (*_http(700, 0.001, 320, 30), *_pool(9, 30), *_upstream(180)),
        ),
        ServiceSpec(
            "inventory-api",
            "inventory",
            "Stock reservation; reads through cache-redis.",
            (
                *_http(1500, 0.001, 140, 33),
                *_pool(7, 20),
                *_upstream(4),
                MetricSpec("cache_hit_ratio", "ratio", 0.94, capacity=1.0, lower_is_worse=True, noise=0.01),
            ),
        ),
        ServiceSpec("search-api", "discovery", "Product search.", _http(2600, 0.001, 180, 30)),
        ServiceSpec(
            "orders-db",
            "data-platform",
            "Primary PostgreSQL-compatible order database (simulated).",
            (
                MetricSpec("connections_active", "connections", 70, capacity=200, noise=0.05),
                MetricSpec("cpu_pct", "%", 38, capacity=100.0, noise=0.05),
                MetricSpec("query_latency_p99_ms", "ms", 15, noise=0.08),
            ),
        ),
        ServiceSpec(
            "cache-redis",
            "data-platform",
            "Inventory read cache.",
            (MetricSpec("cpu_pct", "%", 22, capacity=100.0, noise=0.05), MetricSpec("ops_per_s", "ops/s", 9000)),
        ),
        ServiceSpec(
            "fraud-partner",
            "payments",
            "External fraud-scoring vendor (fictional). No first-party telemetry; observe it via payments-api "
            "upstream metrics.",
            (),
            external=True,
        ),
        ServiceSpec(
            "order-events",
            "data-platform",
            "Order event queue (topic) consumed by fulfillment-worker and notify-worker.",
            (
                MetricSpec("queue_depth", "messages", 40, noise=0.1),
                MetricSpec("publish_rate", "msg/min", 900),
                MetricSpec("oldest_message_age_s", "s", 3, noise=0.15),
            ),
        ),
        ServiceSpec(
            "fulfillment-worker",
            "fulfillment",
            "Consumes order events and creates shipments.",
            (
                MetricSpec("consume_rate", "msg/min", 900, lower_is_worse=True),
                MetricSpec("consumer_lag_s", "s", 5, noise=0.15),
                MetricSpec("replicas_ready", "pods", 6, lower_is_worse=True, noise=0.0),
                MetricSpec("error_rate", "ratio", 0.001, capacity=1.0, noise=0.2),
                MetricSpec("cpu_pct", "%", 45, capacity=100.0, noise=0.05),
            ),
        ),
        ServiceSpec(
            "notify-worker",
            "customer-comms",
            "Consumes order events and sends customer notifications.",
            (
                MetricSpec("consume_rate", "msg/min", 900, lower_is_worse=True),
                MetricSpec("consumer_lag_s", "s", 4, noise=0.15),
                MetricSpec("replicas_ready", "pods", 4, lower_is_worse=True, noise=0.0),
                MetricSpec("error_rate", "ratio", 0.001, capacity=1.0, noise=0.2),
                MetricSpec("cpu_pct", "%", 40, capacity=100.0, noise=0.05),
            ),
        ),
    )
}


def metric_spec(service: str, metric: str) -> MetricSpec | None:
    spec = SERVICES.get(service)
    if spec is None:
        return None
    return next((m for m in spec.metrics if m.name == metric), None)


def _edge(source: str, target: str, kind: str) -> DependencyEdge:
    return DependencyEdge(edge_id=f"edge:{source}>{target}", source=source, target=target, kind=kind)  # type: ignore[arg-type]


EDGES: tuple[DependencyEdge, ...] = (
    _edge("edge-gateway", "checkout-api", "http"),
    _edge("edge-gateway", "search-api", "http"),
    _edge("checkout-api", "payments-api", "http"),
    _edge("checkout-api", "inventory-api", "http"),
    _edge("checkout-api", "orders-db", "sql"),
    _edge("checkout-api", "order-events", "queue_publish"),
    _edge("payments-api", "fraud-partner", "external_http"),
    _edge("payments-api", "orders-db", "sql"),
    _edge("inventory-api", "cache-redis", "cache"),
    _edge("inventory-api", "orders-db", "sql"),
    _edge("fulfillment-worker", "order-events", "queue_consume"),
    _edge("fulfillment-worker", "orders-db", "sql"),
    _edge("notify-worker", "order-events", "queue_consume"),
)


RUNBOOKS: tuple[Runbook, ...] = (
    Runbook(
        runbook_id="rb:db-pool-exhaustion",
        title="Database connection pool exhaustion",
        applies_to=[RootCause.DB_POOL_EXHAUSTION],
        body=(
            "Symptoms: 5xx with 'timeout acquiring connection' or 'pool exhausted'; db_pool_in_use pinned at "
            "pool size; "
            "db_pool_wait_ms rising.\n"
            "Check: recent deploys that change queries per request (N+1), connection leaks, slow queries on orders-db, "
            "and whether orders-db connections_active is near max_connections.\n"
            "Safe actions (require approval): roll back the offending deploy; temporarily raise pool size only if "
            "orders-db has connection headroom; never restart orders-db during peak."
        ),
    ),
    Runbook(
        runbook_id="rb:upstream-latency",
        title="Slow or failing upstream dependency",
        applies_to=[RootCause.SLOW_UPSTREAM],
        body=(
            "Symptoms: upstream_latency_p99_ms and upstream_timeout_rate rise in the caller; 'timed out' or "
            "'circuit breaker opened' logs.\n"
            "Check: whether latency started in the dependency before caller errors, whether caller pools fill "
            "as a side "
            "effect, vendor status for external dependencies.\n"
            "Safe actions (require approval): enable/tune circuit breaker or fallback path; lower client timeout; "
            "escalate to dependency owner or vendor."
        ),
    ),
    Runbook(
        runbook_id="rb:config-regression",
        title="Configuration regression after rollout",
        applies_to=[RootCause.CONFIG_REGRESSION],
        body=(
            "Symptoms: errors begin within minutes of a deploy or config push; 'invalid configuration', 'failed to "
            "parse config', 'missing required setting', or TLS/certificate failures after a config change.\n"
            "Check: deployment config diffs on the failing service and its direct dependencies; error onset aligned "
            "with deploy time.\n"
            "Safe actions (require approval): revert the config change or roll back the deploy; add config validation."
        ),
    ),
    Runbook(
        runbook_id="rb:queue-backlog",
        title="Queue backlog and consumer lag",
        applies_to=[RootCause.QUEUE_BACKLOG],
        body=(
            "Symptoms: queue_depth and oldest_message_age_s growing; consumer_lag_s high; consumers crash-looping "
            "(OOMKilled), rebalancing, or saturated CPU while publish_rate rises.\n"
            "Check: replicas_ready and consume_rate of each consumer group versus publish_rate.\n"
            "Safe actions (require approval): scale consumers if the cause is load; fix memory limits if OOM; "
            "do not purge the queue."
        ),
    ),
    Runbook(
        runbook_id="rb:alert-hygiene",
        title="Alert triage and false alarms",
        applies_to=[RootCause.FALSE_ALARM],
        body=(
            "Before declaring impact, confirm user-facing error_rate, latency_p99_ms and request_rate on the entry "
            "service. Synthetic probe failures from one region, scheduled batch jobs and recently edited alert "
            "thresholds commonly page without customer impact.\n"
            "Safe actions (require approval): tune or silence the alert rule with an expiry; open a ticket with the "
            "probe or job owner."
        ),
    ),
    Runbook(
        runbook_id="rb:general-triage",
        title="General incident triage",
        applies_to=[],
        body=(
            "Establish impact on the entry service, list deploys in the window, walk the dependency graph from the "
            "symptomatic service, and compare competing hypotheses. If the evidence does not distinguish causes, say "
            "so and list the data that would."
        ),
    ),
)

RUNBOOK_IDS: frozenset[str] = frozenset(r.runbook_id for r in RUNBOOKS)
