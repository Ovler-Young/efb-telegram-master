"""Bounded Prometheus instrumentation for ETM's outbound delivery model."""

from __future__ import annotations

import math
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, Metric

from .outbound import QUEUED_OPERATIONS


_PRIORITIES = frozenset({"blocking", "normal", "low"})
_SENDER_KINDS = frozenset({"main", "auxiliary"})
_REMOVAL_OUTCOMES = frozenset({"submitted", "terminal_discard", "cancelled", "replaced"})
_COMPLETION_OUTCOMES = frozenset({"success", "failure"})
_DISPATCH_OUTCOMES = frozenset({"submitted", "deferred", "failed"})
_RETRY_REASONS = frozenset(
    {"rate_limit", "local_limit", "membership", "migration", "transport", "worker_capacity", "acquisition",
     "unconfirmed_edit", "refused_picture"}
)
_FAILURE_STAGES = frozenset({"dispatch", "execution", "terminal", "uncertain"})
_AUXILIARY_STATES = frozenset({"enabled", "disabled"})
_MEMBERSHIP_CACHE_STATES = frozenset({"member", "not_member", "unknown_probe_pending"})
_MEMBERSHIP_PROBE_OUTCOMES = frozenset({"ok_member", "ok_not_member", "forbidden", "bad_request", "error"})
_RATE_LIMIT_SCOPES = frozenset({"global", "chat"})
_DATABASE_METHODS = frozenset({
    "stop_worker",
    "add_chat_assoc",
    "relink_forum_binding",
    "remove_chat_assoc",
    "get_master_msg_id",
    "get_chat_assoc",
    "add_topic_assoc",
    "get_topic_thread_id",
    "get_topic_chat_id",
    "get_topic_slave",
    "get_topic_slaves",
    "remove_topic_assoc",
    "add_or_update_message_log",
    "finalize_aggregate_message",
    "finalize_source_message",
    "finalize_member_redirect",
    "fill_text_message",
    "save_photo_reactions",
    "get_container_members",
    "get_source_message_logs",
    "resolve_source_member",
    "get_msg_log",
    "delete_msg_log",
    "get_slave_chat_info",
    "set_slave_chat_info",
    "set_text_aggregation_override",
    "set_applied_group_photo",
    "set_applied_topic_name",
    "set_applied_topic_photo",
    "set_applied_topic_pin",
    "delete_slave_chat_info",
    "get_recent_slave_chats",
    "get_last_message",
    "get_previous_forum_message",
    "find_quote_sources",
    "get_recent_messages",
    "replace_history_migration_entries",
    "has_pending_history_migrations",
    "get_next_history_migration_target",
    "get_pending_history_migration_target_ids",
    "get_pending_history_migration_targets",
    "get_history_migration_entries",
    "delete_history_migration_entry",
})
_AGGREGATION_PURPOSES = frozenset({"aggregate", "routing_hint", "source", "redirect", "boundary"})
_DATABASE_OUTCOMES = frozenset({"success", "failure"})


@dataclass(frozen=True)
class DestinationQueueSnapshot:
    """One destination's current queue state, supplied by a scrape callback."""

    destination: str
    depth: int
    oldest_age_seconds: float | None


@dataclass(frozen=True)
class WorkerSnapshot:
    """Aggregate liveness and work ownership supplied by a scrape callback."""

    healthy: bool
    in_flight: int


class _CallbackCollector:
    """Expose a bounded callback snapshot without retaining application objects."""

    def __init__(self, collect: Callable[[], Iterable[Metric]]) -> None:
        self._collect = collect

    def collect(self) -> Iterable[Metric]:
        return self._collect()


class MetricsServer:
    """Serving-thread handle with the WSGI server's shutdown compatibility methods."""

    def __init__(self, server: Any, thread: threading.Thread) -> None:
        self._server = server
        self.thread = thread

    def shutdown(self) -> None:
        self._server.shutdown()

    def server_close(self) -> None:
        self._server.server_close()

    @property
    def server_address(self) -> tuple[str, int]:
        return self._server.server_address

    def __getattr__(self, name: str) -> Any:
        return getattr(self._server, name)


class Metrics:
    """Expose bounded queue lifecycle metrics and pull-based runtime snapshots."""

    def __init__(
        self,
        namespace: str = "etm",
        process_factory: Callable[[], Any] | None = None,
        network_io_counters: Callable[[], Any] | None = None,
    ) -> None:
        self.registry = CollectorRegistry()
        self.namespace = namespace
        self._collectors: list[_CallbackCollector] = []
        self.enqueued = Counter(
            f"{namespace}_outbound_enqueued_total",
            "Queued rows whose insert transaction committed.",
            ["priority", "operation"],
            registry=self.registry,
        )
        self.queue_depth = Gauge(
            f"{namespace}_outbound_queue_depth",
            "Absolute number of rows currently persisted in the outbound queue.",
            registry=self.registry,
        )
        self.queue_residence = Histogram(
            f"{namespace}_outbound_queue_residence_seconds",
            "Seconds from enqueue until a known queue-row removal commit.",
            ["priority", "operation", "outcome"],
            registry=self.registry,
        )
        self.removals = Counter(
            f"{namespace}_outbound_queue_removals_total",
            "Queued rows whose removal transaction committed.",
            ["priority", "operation", "outcome"],
            registry=self.registry,
        )
        self.dequeued = Counter(
            f"{namespace}_outbound_dequeued_total",
            "Rows deleted before executor submission.",
            ["priority", "operation"],
            registry=self.registry,
        )
        self.dispatch_failures = Counter(
            f"{namespace}_outbound_dispatch_failures_total",
            "Executor submission failures after a queue-row deletion commit.",
            ["priority", "operation"],
            registry=self.registry,
        )
        self.in_flight = Gauge(
            f"{namespace}_outbound_in_flight",
            "Dequeued calls currently owned by the scheduler.",
            ["priority", "operation", "sender_kind"],
            registry=self.registry,
        )
        self.completions = Counter(
            f"{namespace}_outbound_completions_total",
            "Terminal outbound delivery outcomes.",
            ["priority", "operation", "sender_kind", "outcome"],
            registry=self.registry,
        )
        self.queue_dispatches = Counter(
            f"{namespace}_outbound_queue_dispatches_total",
            "Scheduler dispatch decisions by bounded outcome.",
            ["outcome"],
            registry=self.registry,
        )
        self.queue_wait = Histogram(
            f"{namespace}_outbound_queue_wait_seconds",
            "Seconds a queued call waits before a dispatch attempt.",
            ["priority", "operation"],
            registry=self.registry,
        )
        self.executor_attempt_duration = Histogram(
            f"{namespace}_outbound_executor_attempt_duration_seconds",
            "Seconds from executor submission until one attempt completes.",
            ["priority", "operation", "outcome"],
            registry=self.registry,
        )
        self.queue_lifetime = Histogram(
            f"{namespace}_outbound_queue_lifetime_seconds",
            "Seconds from enqueue until terminal completion.",
            ["priority", "operation", "outcome"],
            registry=self.registry,
        )
        self.retries = Counter(
            f"{namespace}_outbound_retries_total",
            "Queue retries by bounded reason.",
            ["priority", "operation", "reason"],
            registry=self.registry,
        )
        self.failures = Counter(
            f"{namespace}_outbound_failures_total",
            "Outbound failures by bounded stage.",
            ["priority", "operation", "stage"],
            registry=self.registry,
        )
        self.membership_probes = Counter(
            f"{namespace}_auxiliary_membership_probes_total",
            "Auxiliary membership probes by bounded outcome.",
            ["outcome"],
            registry=self.registry,
        )
        self.database_method_duration = Histogram(
            f"{namespace}_database_method_duration_seconds",
            "Elapsed seconds for a DatabaseManager method call.",
            ["method"],
            registry=self.registry,
        )
        self.database_method_failures = Counter(
            f"{namespace}_database_method_failures_total",
            "DatabaseManager method calls that raised an exception.",
            ["method"],
            registry=self.registry,
        )
        self.aggregation_sources = Counter(
            f"{namespace}_aggregation_sources_total",
            "New source-to-destination members durably admitted to live aggregation.",
            registry=self.registry,
        )
        self.aggregation_containers = Counter(
            f"{namespace}_aggregation_containers_total",
            "New live aggregate containers whose first handoff committed.",
            registry=self.registry,
        )
        self.aggregation_rpc_requests = Counter(
            f"{namespace}_aggregation_rpc_requests_total",
            "Telegram SDK method invocations for tagged aggregation workflow rows, including retries.",
            ["operation", "purpose", "sender_kind"], registry=self.registry,
        )
        self.aggregation_published_batch_members = Histogram(
            f"{namespace}_aggregation_published_batch_members",
            "New members in each nonempty confirmed aggregate append batch.",
            buckets=(1, 2, 5, 10, 20, 50, 100, 200), registry=self.registry,
        )
        self.aggregation_member_confirmation = Histogram(
            f"{namespace}_aggregation_member_confirmation_seconds",
            "Seconds from member reception to first committed aggregate handoff, including reconciliation.",
            buckets=(0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60, 300, 1800), registry=self.registry,
        )
        self.aggregation_payload = Histogram(
            f"{namespace}_aggregation_payload_bytes",
            "Full protocol-5 pickle bytes of the saved member list per confirmed aggregate publication or update.",
            buckets=(1024, 4096, 16384, 65536, 131072, 262144, 1048576), registry=self.registry,
        )
        self.register_process_collector(process_factory, network_io_counters)

    @staticmethod
    def _priority(priority: str | bool | int) -> str:
        if priority == "blocking" or priority is True or (type(priority) is int and priority == 1):
            return "blocking"
        if priority == "normal" or priority is False or (type(priority) is int and priority == 0):
            return "normal"
        if priority == "low" or (type(priority) is int and priority == -1):
            return "low"
        raise ValueError("priority must be blocking, normal or low")

    @staticmethod
    def _operation(operation: str) -> str:
        if operation not in QUEUED_OPERATIONS:
            raise ValueError("operation is not queueable")
        return operation

    @staticmethod
    def _sender_kind(sender_kind: str) -> str:
        if sender_kind not in _SENDER_KINDS:
            raise ValueError("sender_kind must be main or auxiliary")
        return sender_kind

    @staticmethod
    def _non_negative(value: float, name: str) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ValueError(f"{name} must be a finite non-negative number")
        return float(value)

    @classmethod
    def _count(cls, value: int, name: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{name} must be a non-negative integer")
        return value

    @staticmethod
    def _bounded(value: str, allowed: frozenset[str], name: str) -> str:
        if value not in allowed:
            raise ValueError(f"{name} is invalid")
        return value

    def record_enqueued(self, priority: str | bool | int, operation: str) -> None:
        self.enqueued.labels(self._priority(priority), self._operation(operation)).inc()

    def set_queue_depth(self, depth: int) -> None:
        self.queue_depth.set(self._count(depth, "queue depth"))

    def record_removal(
        self, priority: str | bool | int, operation: str, outcome: str, residence_seconds: float
    ) -> None:
        labels = (
            self._priority(priority),
            self._operation(operation),
            self._bounded(outcome, _REMOVAL_OUTCOMES, "removal outcome"),
        )
        self.queue_residence.labels(*labels).observe(self._non_negative(residence_seconds, "queue residence"))
        self.removals.labels(*labels).inc()

    def record_dequeued(self, priority: str | bool | int, operation: str) -> None:
        self.dequeued.labels(self._priority(priority), self._operation(operation)).inc()

    def record_dispatch_failure(self, priority: str | bool | int, operation: str) -> None:
        self.dispatch_failures.labels(self._priority(priority), self._operation(operation)).inc()

    def increment_in_flight(self, priority: str | bool | int, operation: str, sender_kind: str) -> None:
        self.in_flight.labels(
            self._priority(priority), self._operation(operation), self._sender_kind(sender_kind)
        ).inc()

    def decrement_in_flight(self, priority: str | bool | int, operation: str, sender_kind: str) -> None:
        self.in_flight.labels(
            self._priority(priority), self._operation(operation), self._sender_kind(sender_kind)
        ).dec()

    def record_completion(
        self, priority: str | bool | int, operation: str, sender_kind: str, outcome: str
    ) -> None:
        self.completions.labels(
            self._priority(priority),
            self._operation(operation),
            self._sender_kind(sender_kind),
            self._bounded(outcome, _COMPLETION_OUTCOMES, "completion outcome"),
        ).inc()

    def record_queue_dispatch(self, outcome: str) -> None:
        self.queue_dispatches.labels(self._bounded(outcome, _DISPATCH_OUTCOMES, "dispatch outcome")).inc()

    def record_queue_wait(self, priority: str | bool | int, operation: str, seconds: float) -> None:
        self.queue_wait.labels(self._priority(priority), self._operation(operation)).observe(
            self._non_negative(seconds, "queue wait")
        )

    def record_executor_attempt_duration(
        self, priority: str | bool | int, operation: str, outcome: str, seconds: float
    ) -> None:
        self.executor_attempt_duration.labels(
            self._priority(priority), self._operation(operation),
            self._bounded(outcome, _COMPLETION_OUTCOMES, "completion outcome"),
        ).observe(self._non_negative(seconds, "executor attempt duration"))

    def record_queue_lifetime(
        self, priority: str | bool | int, operation: str, outcome: str, seconds: float
    ) -> None:
        self.queue_lifetime.labels(
            self._priority(priority), self._operation(operation),
            self._bounded(outcome, _COMPLETION_OUTCOMES, "completion outcome"),
        ).observe(self._non_negative(seconds, "queue lifetime"))

    def record_retry(self, priority: str | bool | int, operation: str, reason: str) -> None:
        self.retries.labels(
            self._priority(priority), self._operation(operation),
            self._bounded(reason, _RETRY_REASONS, "retry reason"),
        ).inc()

    def record_failure(self, priority: str | bool | int, operation: str, stage: str) -> None:
        self.failures.labels(
            self._priority(priority), self._operation(operation),
            self._bounded(stage, _FAILURE_STAGES, "failure stage"),
        ).inc()

    def record_membership_probe(self, outcome: str) -> None:
        self.membership_probes.labels(
            self._bounded(outcome, _MEMBERSHIP_PROBE_OUTCOMES, "membership probe outcome")
        ).inc()

    def record_database_method_call(self, method: str, seconds: float, outcome: str) -> None:
        """Record one DatabaseManager call using only statically bounded method names."""
        labels = (self._bounded(method, _DATABASE_METHODS, "database method"),)
        self.database_method_duration.labels(*labels).observe(
            self._non_negative(seconds, "database method duration")
        )
        if self._bounded(outcome, _DATABASE_OUTCOMES, "database method outcome") == "failure":
            self.database_method_failures.labels(*labels).inc()

    def record_aggregation_source(self) -> None:
        self.aggregation_sources.inc()

    def record_aggregation_container(self) -> None:
        self.aggregation_containers.inc()

    def record_aggregation_rpc(self, operation: str, purpose: str, sender_kind: str) -> None:
        self.aggregation_rpc_requests.labels(
            self._operation(operation), self._bounded(purpose, _AGGREGATION_PURPOSES, "aggregation purpose"),
            self._sender_kind(sender_kind),
        ).inc()

    def record_aggregation_batch(self, members: int) -> None:
        self.aggregation_published_batch_members.observe(self._count(members, "published batch members"))

    def record_aggregation_confirmation(self, seconds: float) -> None:
        self.aggregation_member_confirmation.observe(self._non_negative(seconds, "member confirmation"))

    def record_aggregation_payload(self, size_bytes: int) -> None:
        self.aggregation_payload.observe(self._count(size_bytes, "aggregation payload bytes"))

    def membership_probe(self, _bot_id: object, _username: object, outcome: str) -> None:
        """Compatibility entry point for auxiliary probes; bot identity is intentionally unlabelled."""
        self.record_membership_probe(outcome)

    def _register_collector(self, collect: Callable[[], Iterable[Metric]]) -> None:
        collector = _CallbackCollector(collect)
        self.registry.register(collector)
        self._collectors.append(collector)

    def register_process_collector(
        self,
        process_factory: Callable[[], Any] | None = None,
        network_io_counters: Callable[[], Any] | None = None,
    ) -> None:
        """Register scrape-time process and host resource observations.

        ``cpu_percent(None)`` is sampled once during registration to establish
        psutil's baseline. Each scrape then reports utilization since the prior
        sample as a Prometheus ratio. Unsupported process I/O sources are
        omitted, and a failure from one source leaves the other observations
        available for that scrape.
        """
        if process_factory is None or network_io_counters is None:
            try:
                import psutil
            except ImportError:
                if process_factory is None:
                    return
            else:
                if process_factory is None:
                    process_factory = psutil.Process
                if network_io_counters is None:
                    network_io_counters = psutil.net_io_counters

        try:
            process = process_factory()
        except Exception:
            return
        try:
            process.cpu_percent(interval=None)
        except Exception:
            pass

        def collect() -> Iterable[Metric]:
            metrics: list[Metric] = []

            try:
                cpu_percent = self._non_negative(process.cpu_percent(interval=None), "process CPU percent")
                cpu = GaugeMetricFamily(
                    f"{self.namespace}_process_cpu_utilization_ratio",
                    "Process CPU utilization since the previous psutil sample, as a ratio.",
                )
                cpu.add_metric([], cpu_percent / 100)
                metrics.append(cpu)
            except Exception:
                pass

            try:
                memory = process.memory_info()
                resident_memory = self._non_negative(memory.rss, "process resident memory")
                resident = GaugeMetricFamily(
                    f"{self.namespace}_process_resident_memory_bytes",
                    "Resident memory currently used by this process in bytes.",
                )
                resident.add_metric([], resident_memory)
                metrics.append(resident)
            except Exception:
                pass

            try:
                disk = process.io_counters()
                disk_read = CounterMetricFamily(
                    f"{self.namespace}_process_disk_read_bytes_total",
                    "Cumulative bytes read by this process from disk.",
                )
                disk_read.add_metric([], self._non_negative(disk.read_bytes, "process disk read bytes"))
                disk_write = CounterMetricFamily(
                    f"{self.namespace}_process_disk_write_bytes_total",
                    "Cumulative bytes written by this process to disk.",
                )
                disk_write.add_metric([], self._non_negative(disk.write_bytes, "process disk write bytes"))
                metrics.extend((disk_read, disk_write))
            except Exception:
                pass

            if network_io_counters is not None:
                try:
                    network_counters = network_io_counters()
                    network_receive = CounterMetricFamily(
                        f"{self.namespace}_host_network_receive_bytes_total",
                        "Cumulative network bytes received by the host.",
                    )
                    network_receive.add_metric(
                        [], self._non_negative(network_counters.bytes_recv, "host network received bytes")
                    )
                    network_transmit = CounterMetricFamily(
                        f"{self.namespace}_host_network_transmit_bytes_total",
                        "Cumulative network bytes transmitted by the host.",
                    )
                    network_transmit.add_metric(
                        [], self._non_negative(network_counters.bytes_sent, "host network transmitted bytes")
                    )
                    metrics.extend((network_receive, network_transmit))
                except Exception:
                    pass

            return tuple(metrics)

        self._register_collector(collect)

    def register_destination_queue_collector(
        self, snapshot: Callable[[], Iterable[DestinationQueueSnapshot]], top_n: int
    ) -> None:
        """Register a scrape-time top-N destination snapshot with no retained destination state."""
        cap = self._count(top_n, "destination top_n")

        def collect() -> Iterable[GaugeMetricFamily]:
            depth = GaugeMetricFamily(
                f"{self.namespace}_outbound_destination_queue_depth",
                "Current queued rows for the deepest destinations in this scrape.",
                labels=["destination"],
            )
            oldest = GaugeMetricFamily(
                f"{self.namespace}_outbound_destination_oldest_age_seconds",
                "Oldest queued-row age for the deepest destinations in this scrape.",
                labels=["destination"],
            )
            samples = list(snapshot())
            for item in sorted(samples, key=lambda value: value.depth, reverse=True)[:cap]:
                if not isinstance(item.destination, str) or not item.destination:
                    raise ValueError("destination must be a non-empty string")
                depth.add_metric([item.destination], self._count(item.depth, "destination depth"))
                if item.oldest_age_seconds is not None:
                    oldest.add_metric(
                        [item.destination], self._non_negative(item.oldest_age_seconds, "destination oldest age")
                    )
            return (depth, oldest)

        self._register_collector(collect)

    def register_worker_collector(self, snapshot: Callable[[], WorkerSnapshot]) -> None:
        """Register aggregate worker liveness and in-flight state."""
        def collect() -> Iterable[GaugeMetricFamily]:
            health = GaugeMetricFamily(
                f"{self.namespace}_outbound_worker_healthy", "Whether the outbound worker is alive."
            )
            in_flight = GaugeMetricFamily(
                f"{self.namespace}_outbound_worker_in_flight", "Calls currently owned by the outbound worker."
            )
            value = snapshot()
            health.add_metric([], int(value.healthy))
            in_flight.add_metric([], self._count(value.in_flight, "worker in-flight"))
            return (health, in_flight)

        self._register_collector(collect)

    def register_cooldown_collector(self, snapshot: Callable[[], Mapping[str, float]]) -> None:
        self._register_bounded_gauge_collector(
            f"{self.namespace}_outbound_cooldown_seconds",
            "Remaining sender cooldown, aggregated by sender kind.",
            "sender_kind",
            _SENDER_KINDS,
            snapshot,
            lambda value: self._non_negative(value, "cooldown"),
        )

    def register_auxiliary_count_collector(self, snapshot: Callable[[], Mapping[str, int]]) -> None:
        self._register_bounded_gauge_collector(
            f"{self.namespace}_auxiliary_bots",
            "Configured auxiliary bots by enabled state.",
            "state",
            _AUXILIARY_STATES,
            snapshot,
            lambda value: self._count(value, "auxiliary count"),
        )

    def register_membership_cache_collector(self, snapshot: Callable[[], Mapping[str, int]]) -> None:
        self._register_bounded_gauge_collector(
            f"{self.namespace}_auxiliary_membership_cache_entries",
            "Aggregate auxiliary membership-cache entries by state.",
            "state",
            _MEMBERSHIP_CACHE_STATES,
            snapshot,
            lambda value: self._count(value, "membership cache count"),
        )

    def register_rate_limit_occupancy_collector(self, snapshot: Callable[[], Mapping[str, float]]) -> None:
        self._register_bounded_gauge_collector(
            f"{self.namespace}_rate_limit_occupancy",
            "Current rate-limit occupancy ratio by aggregate scope.",
            "scope",
            _RATE_LIMIT_SCOPES,
            snapshot,
            self._rate_limit_occupancy_value,
        )

    def _rate_limit_occupancy_value(self, value: float) -> float:
        value = self._non_negative(value, "rate-limit occupancy")
        if value > 1:
            raise ValueError("rate-limit occupancy must not exceed 1")
        return value

    def _register_bounded_gauge_collector(
        self,
        name: str,
        documentation: str,
        label: str,
        allowed: frozenset[str],
        snapshot: Callable[[], Mapping[str, Any]],
        normalize: Callable[[Any], float | int],
    ) -> None:
        def collect() -> Iterable[GaugeMetricFamily]:
            metric = GaugeMetricFamily(name, documentation, labels=[label])
            for key, value in snapshot().items():
                metric.add_metric([self._bounded(key, allowed, label)], normalize(value))
            return (metric,)

        self._register_collector(collect)


def start_metrics_server(host: str, port: int, registry: CollectorRegistry) -> MetricsServer:
    """Start a daemon WSGI serving thread and return its bounded-shutdown handle."""
    from prometheus_client import make_wsgi_app
    from wsgiref.simple_server import WSGIRequestHandler, make_server

    class QuietHandler(WSGIRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

    server = make_server(host, port, make_wsgi_app(registry), handler_class=QuietHandler)
    thread = threading.Thread(target=server.serve_forever, name="ETM metrics server", daemon=True)
    thread.start()
    return MetricsServer(server, thread)
