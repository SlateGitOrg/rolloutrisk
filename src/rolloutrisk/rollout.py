"""Rollout arithmetic for Deployments, StatefulSets and DaemonSets."""

from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction

from .defaults import pod_template

#: Seconds a container needs to start (image already on the node) before probes run.
STARTUP_SECONDS = 5


class RolloutError(ValueError):
    """The rollout parameters are invalid and the API server would reject them."""


def resolve_int_or_percent(value: object, total: int, *, round_up: bool) -> int:
    """Resolve ``3`` or ``"25%"`` against ``total``; percentages round as requested."""
    if isinstance(value, bool):
        raise RolloutError(f"invalid value {value!r}")
    if isinstance(value, int):
        if value < 0:
            raise RolloutError(f"value must not be negative: {value}")
        return value
    if isinstance(value, str) and value.endswith("%"):
        try:
            percent = Fraction(value[:-1])
        except ValueError as exc:
            raise RolloutError(f"invalid percentage {value!r}") from exc
        if percent < 0:
            raise RolloutError(f"percentage must not be negative: {value}")
        raw = percent * total / 100
        return math.ceil(raw) if round_up else math.floor(raw)
    if isinstance(value, str) and value.isdigit():
        return int(value)
    raise RolloutError(f"invalid value {value!r}")


def readiness_seconds(obj: dict) -> int:
    """Estimate how long a new pod takes to become Ready."""
    template = pod_template(obj) or {}
    spec = template.get("spec") if isinstance(template.get("spec"), dict) else {}
    delay = 0
    for container in spec.get("containers") or []:
        probe = container.get("readinessProbe") if isinstance(container, dict) else None
        if isinstance(probe, dict):
            initial = int(probe.get("initialDelaySeconds", 0))
            period = int(probe.get("periodSeconds", 10))
            threshold = max(int(probe.get("successThreshold", 1)), 1)
            delay = max(delay, initial + (threshold - 1) * period)
    return STARTUP_SECONDS + delay


@dataclass(frozen=True)
class Batch:
    create: int
    remove: int


@dataclass(frozen=True)
class DeploymentPlan:
    replicas: int
    strategy: str
    max_surge: int
    max_unavailable: int
    batches: tuple[Batch, ...]
    seconds_per_batch: int
    total_seconds: int

    def describe(self) -> str:
        if self.strategy == "Recreate":
            return (
                f"{self.replicas} replicas, strategy Recreate: all pods stop, then start "
                f"(downtime), about {self.total_seconds} s"
            )
        steps = ", ".join(f"+{b.create}/-{b.remove}" for b in self.batches)
        return (
            f"{self.replicas} replicas, maxSurge {self.max_surge}, "
            f"maxUnavailable {self.max_unavailable}: {len(self.batches)} batches "
            f"({steps}), about {self.total_seconds} s"
        )


def _is_zero(value: object) -> bool:
    """True for a raw 0, "0" or "0%" (any spelling of zero), as the API server sees it."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value == 0
    if isinstance(value, str):
        text = value[:-1] if value.endswith("%") else value
        try:
            return Fraction(text) == 0
        except ValueError:
            return False
    return False


def _strategy_numbers(dep: dict) -> tuple[str, int, int, int]:
    spec = dep.get("spec") or {}
    replicas = int(spec.get("replicas", 1))
    strategy = spec.get("strategy") or {}
    kind = strategy.get("type", "RollingUpdate")
    if kind == "Recreate":
        return kind, replicas, 0, 0
    if kind != "RollingUpdate":
        raise RolloutError(f"unknown strategy type {kind!r}")
    rolling = strategy.get("rollingUpdate") or {}
    raw_surge = rolling.get("maxSurge", "25%")
    raw_unavailable = rolling.get("maxUnavailable", "25%")
    surge = resolve_int_or_percent(raw_surge, replicas, round_up=True)
    unavailable = resolve_int_or_percent(raw_unavailable, replicas, round_up=False)
    # The API server validates the raw values; a percentage that rounds to 0 is valid.
    if _is_zero(raw_surge) and _is_zero(raw_unavailable):
        raise RolloutError("maxSurge and maxUnavailable cannot both be 0")
    if surge == 0 and unavailable == 0:
        # The controller raises maxUnavailable to 1 so the rollout can make progress.
        unavailable = 1
    return kind, replicas, surge, unavailable


def validate_strategy(dep: dict) -> None:
    """Raise RolloutError when the Deployment strategy would fail API validation."""
    _strategy_numbers(dep)


def plan_deployment(dep: dict) -> DeploymentPlan:
    """Simulate a rolling update.

    Each round creates new pods while the total stays within replicas + maxSurge, waits
    for them to become Ready, then deletes old pods while available pods stay at or
    above replicas - maxUnavailable.
    """
    kind, replicas, surge, unavailable = _strategy_numbers(dep)
    spec = dep.get("spec") or {}
    per_pod = readiness_seconds(dep) + int(spec.get("minReadySeconds", 0))
    if kind == "Recreate":
        batch = Batch(replicas, replicas)
        return DeploymentPlan(replicas, kind, 0, 0, (batch,), per_pod, per_pod)
    old, new = replicas, 0
    batches: list[Batch] = []
    while old > 0 or new < replicas:
        create = max(min(replicas - new, replicas + surge - old - new), 0)
        new += create
        remove = max(min(old, old + new - (replicas - unavailable)), 0)
        old -= remove
        if create == 0 and remove == 0:
            raise RolloutError("rollout cannot make progress")
        batches.append(Batch(create, remove))
    return DeploymentPlan(
        replicas, kind, surge, unavailable, tuple(batches), per_pod, per_pod * len(batches)
    )


@dataclass(frozen=True)
class StatefulSetPlan:
    replicas: int
    partition: int
    ordinals: tuple[int, ...]
    seconds_per_pod: int
    total_seconds: int

    def describe(self) -> str:
        if not self.ordinals:
            return (
                f"{self.replicas} replicas, partition {self.partition}: "
                "no pod is restarted (every ordinal is below the partition)"
            )
        order = ", ".join(str(o) for o in self.ordinals)
        return (
            f"{self.replicas} replicas, partition {self.partition}: one pod at a time, "
            f"restarting ordinals {order}, about {self.total_seconds} s"
        )


def plan_statefulset(sts: dict) -> StatefulSetPlan:
    """Pods restart one at a time from the highest ordinal down to the partition."""
    spec = sts.get("spec") or {}
    replicas = int(spec.get("replicas", 1))
    rolling = (spec.get("updateStrategy") or {}).get("rollingUpdate") or {}
    partition = int(rolling.get("partition", 0))
    ordinals = tuple(range(replicas - 1, partition - 1, -1)) if partition < replicas else ()
    per_pod = readiness_seconds(sts) + int(spec.get("minReadySeconds", 0))
    return StatefulSetPlan(replicas, partition, ordinals, per_pod, per_pod * len(ordinals))


@dataclass(frozen=True)
class DaemonSetPlan:
    max_unavailable: str
    seconds_per_pod: int

    def describe(self) -> str:
        return (
            f"one pod per node, {self.max_unavailable} node(s) at a time; "
            f"about {self.seconds_per_pod} s per node"
        )


def plan_daemonset(ds: dict) -> DaemonSetPlan:
    spec = ds.get("spec") or {}
    rolling = (spec.get("updateStrategy") or {}).get("rollingUpdate") or {}
    per_node = readiness_seconds(ds) + int(spec.get("minReadySeconds", 0))
    return DaemonSetPlan(str(rolling.get("maxUnavailable", 1)), per_node)
