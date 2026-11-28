"""The effect catalogue: what each field change does, by kind and field path."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from .defaults import TEMPLATE_PATHS, pod_template
from .diff import Change, element_segment
from .load import Release
from .model import ConsumerEffect, Effect, ListSeg, ObjectKey, Path
from .quantity import parse_quantity
from .refs import PROPAGATION_TEXT, RESTART_MODES, ReferenceGraph

WORKLOADS = ("Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Job", "CronJob")
WITH_SELECTOR = ("Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Job")
CONFIG_KINDS = ("ConfigMap", "Secret")
_DATA_FIELDS = ("data", "binaryData", "stringData")


@dataclass(frozen=True)
class WorkloadState:
    """What the release does to a workload's pods."""

    effect: Effect | None  # ROLLOUT / PENDING_MANUAL_RESTART when the template changed
    pods_restart: bool  # at least one running pod is replaced by the release


@dataclass
class Context:
    key: ObjectKey
    change: Change
    old: dict
    new: dict
    old_release: Release
    new_release: Release
    graph: ReferenceGraph
    states: dict[ObjectKey, WorkloadState]


@dataclass(frozen=True)
class Outcome:
    effect: Effect
    detail: str
    consumers: tuple[ConsumerEffect, ...] = field(default=())


Resolver = Callable[[Context], "Outcome | None"]


@dataclass(frozen=True)
class Rule:
    """One catalogue entry. ``kinds`` empty means every kind; ``engine`` rules are
    evaluated by the analysis rather than matched against a single field change."""

    id: str
    kinds: tuple[str, ...]
    paths: tuple[Path, ...]
    effect: Effect
    summary: str
    resolve: Resolver | None = None
    engine: bool = False

    def matches(self, kind: str, path: Path) -> bool:
        if self.engine or (self.kinds and kind not in self.kinds):
            return False
        return any(path[: len(prefix)] == prefix for prefix in self.paths)


# ---------------------------------------------------------------- template effect


def template_effect(kind: str, obj: dict) -> Effect | None:
    """Effect of a pod-template change on this workload, given its update strategy."""
    spec = obj.get("spec") or {}
    if kind == "Deployment":
        return Effect.ROLLOUT
    if kind in {"StatefulSet", "DaemonSet"}:
        on_delete = (spec.get("updateStrategy") or {}).get("type") == "OnDelete"
        return Effect.PENDING_MANUAL_RESTART if on_delete else Effect.ROLLOUT
    if kind == "ReplicaSet":
        return Effect.PENDING_MANUAL_RESTART
    return None


def _template_outcome(ctx: Context) -> Outcome:
    effect = template_effect(ctx.key.kind, ctx.new)
    if effect is Effect.PENDING_MANUAL_RESTART:
        return Outcome(effect, "pod template changed; pods are replaced only when deleted")
    return Outcome(Effect.ROLLOUT, "pod template changed; pods are replaced")


# ----------------------------------------------------------------------- services


def _matching_templates(release: Release, namespace: str, selector: dict) -> list[dict]:
    matched = []
    for key, obj in release.objects.items():
        if key.namespace != namespace or key.kind not in TEMPLATE_PATHS:
            continue
        template = pod_template(obj)
        labels = ((template or {}).get("metadata") or {}).get("labels") or {}
        if template is not None and all(labels.get(k) == v for k, v in selector.items()):
            matched.append(template)
    return matched


def _declared_port_names(templates: list[dict]) -> set[str]:
    names: set[str] = set()
    for template in templates:
        for container in (template.get("spec") or {}).get("containers") or []:
            for port in container.get("ports") or []:
                if isinstance(port, dict) and isinstance(port.get("name"), str):
                    names.add(port["name"])
    return names


def endpoint_problems(service: dict, namespace: str, release: Release) -> list[tuple[Path, str]]:
    """Reasons ``service`` would have no working endpoints in ``release``."""
    spec = service.get("spec") or {}
    selector = spec.get("selector")
    if not isinstance(selector, dict) or not selector:
        return []
    templates = _matching_templates(release, namespace, selector)
    if not templates:
        return [(("spec", "selector"), "the selector matches no pod template in the release")]
    declared = _declared_port_names(templates)
    problems: list[tuple[Path, str]] = []
    for port in spec.get("ports") or []:
        target = port.get("targetPort") if isinstance(port, dict) else None
        if isinstance(target, str) and target not in declared:
            seg = element_segment("ports", port)
            path = ("spec", "ports", seg if seg is not None else ListSeg("[?]"), "targetPort")
            problems.append((path, f"no selected container declares a port named {target!r}"))
    return problems


def _service_selector(ctx: Context) -> Outcome | None:
    problems = endpoint_problems(ctx.new, ctx.key.namespace, ctx.new_release)
    for path, text in problems:
        if path == ("spec", "selector"):
            return Outcome(Effect.ENDPOINT_LOSS, f"Service would have no endpoints: {text}")
    return Outcome(Effect.IN_PLACE, "selector still matches pods in the release")


def _service_ports(ctx: Context) -> Outcome | None:
    problems = endpoint_problems(ctx.new, ctx.key.namespace, ctx.new_release)
    touched = ctx.change.path[2] if len(ctx.change.path) > 2 else None
    for path, text in problems:
        if len(path) > 2 and (touched is None or path[2] == touched):
            return Outcome(Effect.ENDPOINT_LOSS, f"Service would drop traffic: {text}")
    return Outcome(Effect.IN_PLACE, "port change keeps working endpoints")


def _service_cluster_ip(ctx: Context) -> Outcome | None:
    if ctx.change.op == "removed":
        return Outcome(Effect.IN_PLACE, "clusterIP left to the API server, allocated one stays")
    return Outcome(
        Effect.REJECTED_IMMUTABLE,
        "an explicit clusterIP different from the allocated one is rejected",
    )


# ------------------------------------------------------------------------- storage


def _storage_class(release: Release, new: dict) -> dict | None:
    name = (new.get("spec") or {}).get("storageClassName")
    classes = [obj for _, obj in release.of_kind("StorageClass")]
    if name is None:
        for obj in classes:
            annotations = (obj.get("metadata") or {}).get("annotations") or {}
            if annotations.get("storageclass.kubernetes.io/is-default-class") == "true":
                return obj
        return None
    for obj in classes:
        if (obj.get("metadata") or {}).get("name") == name:
            return obj
    return None


def _pvc_storage(ctx: Context) -> Outcome | None:
    try:
        old_q = parse_quantity(ctx.change.old)
        new_q = parse_quantity(ctx.change.new)
    except ValueError:
        return Outcome(Effect.REJECTED_FORBIDDEN, "storage request is not a valid quantity")
    if old_q == new_q:
        return Outcome(Effect.IN_PLACE, "same quantity written differently")
    if new_q < old_q:
        return Outcome(Effect.REJECTED_FORBIDDEN, "a PersistentVolumeClaim cannot shrink")
    klass = _storage_class(ctx.new_release, ctx.new) or _storage_class(ctx.old_release, ctx.new)
    if klass is None:
        return Outcome(
            Effect.IN_PLACE,
            "claim grows; its StorageClass is not in the release, expansion assumed allowed",
        )
    if klass.get("allowVolumeExpansion") is True:
        return Outcome(Effect.IN_PLACE, "claim grows; the StorageClass allows volume expansion")
    name = (klass.get("metadata") or {}).get("name")
    return Outcome(
        Effect.REJECTED_FORBIDDEN,
        f"claim grows but StorageClass {name} does not set allowVolumeExpansion",
    )


# ---------------------------------------------------------------- config and secret


def _immutable_data(ctx: Context) -> Outcome | None:
    if ctx.old.get("immutable") is True:
        return Outcome(
            Effect.REJECTED_IMMUTABLE,
            f"{ctx.key.kind} is marked immutable; its data cannot change, only be replaced",
        )
    return None


def _changed_keys(change: Change) -> set[str]:
    if len(change.path) > 1:
        return {change.path[1]}
    keys: set[str] = set()
    for value in (change.old, change.new):
        if isinstance(value, dict):
            keys.update(str(k) for k in value)
    return keys


_WORST_FIRST = (Effect.STALE_CONFIG, Effect.ROLLOUT, Effect.IN_PLACE)


def _config_data(ctx: Context) -> Outcome | None:
    keys = _changed_keys(ctx.change)
    consumers: list[ConsumerEffect] = []
    for consumer in ctx.graph.consumers_of(ctx.key.kind, ctx.key.namespace, ctx.key.name):
        ref = consumer.reference
        if not ref.reads(keys):
            continue
        workload = consumer.workload
        state = ctx.states.get(workload, WorkloadState(None, False))
        if ref.mode not in RESTART_MODES:
            effect, detail = Effect.IN_PLACE, PROPAGATION_TEXT[ref.mode]
        elif workload.kind == "CronJob":
            effect, detail = (
                Effect.IN_PLACE,
                "each scheduled run starts new pods with the new value",
            )
        elif state.pods_restart:
            effect, detail = Effect.ROLLOUT, f"picked up when {workload.label} rolls its pods"
        elif state.effect is Effect.PENDING_MANUAL_RESTART:
            effect = Effect.STALE_CONFIG
            detail = "pods keep the old value until they are deleted by hand"
        else:
            effect = Effect.STALE_CONFIG
            detail = (
                f"{PROPAGATION_TEXT[ref.mode]}; the pod template is unchanged, nothing restarts"
            )
        consumers.append(ConsumerEffect(workload, ref.mode, effect, detail))
    if not consumers:
        return Outcome(Effect.IN_PLACE, f"no workload in the release reads this {ctx.key.kind} key")
    worst = min((c.effect for c in consumers), key=_WORST_FIRST.index)
    summary = {
        Effect.STALE_CONFIG: "running pods keep the old value",
        Effect.ROLLOUT: "applied by the consumers' rollouts",
        Effect.IN_PLACE: "applied to mounted files; no restart needed",
    }[worst]
    return Outcome(worst, f"{ctx.key.kind} data changed; {summary}", tuple(consumers))


# --------------------------------------------------------------------- catalogue

_MUTABLE_STS = (
    ("spec", "replicas"),
    ("spec", "ordinals"),
    ("spec", "updateStrategy"),
    ("spec", "persistentVolumeClaimRetentionPolicy"),
    ("spec", "minReadySeconds"),
)
_DATA_PATHS = tuple((name,) for name in _DATA_FIELDS)

CATALOGUE: tuple[Rule, ...] = (
    Rule(
        "metadata-in-place",
        (),
        (("metadata",),),
        Effect.IN_PLACE,
        "labels and annotations are updated on the object; no pod restarts",
    ),
    Rule(
        "selector-immutable",
        WITH_SELECTOR,
        (("spec", "selector"),),
        Effect.REJECTED_IMMUTABLE,
        "spec.selector is immutable; the apply is rejected",
    ),
    Rule(
        "job-template-immutable",
        ("Job",),
        (("spec", "template"),),
        Effect.REJECTED_IMMUTABLE,
        "a Job pod template is immutable; the apply is rejected",
    ),
    Rule(
        "sts-template",
        ("StatefulSet",),
        (("spec", "template"),),
        Effect.ROLLOUT,
        "pod template changed; pods restart one at a time (or wait for deletion under OnDelete)",
        _template_outcome,
    ),
    Rule(
        "sts-mutable-fields",
        ("StatefulSet",),
        _MUTABLE_STS,
        Effect.IN_PLACE,
        "replicas, ordinals, updateStrategy, retention policy and minReadySeconds apply in place",
    ),
    Rule(
        "sts-immutable",
        ("StatefulSet",),
        (("spec",),),
        Effect.REJECTED_IMMUTABLE,
        "StatefulSet spec fields other than replicas, ordinals, template, updateStrategy, "
        "retention policy and minReadySeconds are immutable; the apply is rejected",
    ),
    Rule(
        "deployment-template",
        ("Deployment",),
        (("spec", "template"),),
        Effect.ROLLOUT,
        "pod template changed; a rolling update replaces every pod",
        _template_outcome,
    ),
    Rule(
        "daemonset-template",
        ("DaemonSet",),
        (("spec", "template"),),
        Effect.ROLLOUT,
        "pod template changed; pods restart node by node (or wait for deletion under OnDelete)",
        _template_outcome,
    ),
    Rule(
        "replicaset-template",
        ("ReplicaSet",),
        (("spec", "template"),),
        Effect.PENDING_MANUAL_RESTART,
        "a ReplicaSet never replaces running pods; the new template applies to new pods only",
        _template_outcome,
    ),
    Rule(
        "cronjob-template",
        ("CronJob",),
        (("spec", "jobTemplate"),),
        Effect.IN_PLACE,
        "applies to the next scheduled run; running jobs are untouched",
    ),
    Rule(
        "workload-spec-in-place",
        WORKLOADS,
        (("spec",),),
        Effect.IN_PLACE,
        "applied in place; no pod is replaced",
    ),
    Rule(
        "service-clusterip",
        ("Service",),
        (("spec", "clusterIP"),),
        Effect.REJECTED_IMMUTABLE,
        "an explicit clusterIP different from the allocated one is rejected",
        _service_cluster_ip,
    ),
    Rule(
        "service-selector",
        ("Service",),
        (("spec", "selector"),),
        Effect.ENDPOINT_LOSS,
        "a selector that matches no pod template leaves the Service without endpoints",
        _service_selector,
    ),
    Rule(
        "service-ports",
        ("Service",),
        (("spec", "ports"),),
        Effect.ENDPOINT_LOSS,
        "a named targetPort that no selected container declares drops the traffic",
        _service_ports,
    ),
    Rule(
        "service-in-place",
        ("Service",),
        (("spec",),),
        Effect.IN_PLACE,
        "applied in place; connections are not interrupted",
    ),
    Rule(
        "pvc-storage",
        ("PersistentVolumeClaim",),
        (("spec", "resources", "requests", "storage"),),
        Effect.REJECTED_FORBIDDEN,
        "a claim can only grow, and only when its StorageClass allows volume expansion",
        _pvc_storage,
    ),
    Rule(
        "pvc-immutable",
        ("PersistentVolumeClaim",),
        (("spec",),),
        Effect.REJECTED_IMMUTABLE,
        "PersistentVolumeClaim spec fields other than storage requests are immutable",
    ),
    Rule(
        "config-immutable-data",
        CONFIG_KINDS,
        (*_DATA_PATHS, ("immutable",)),
        Effect.REJECTED_IMMUTABLE,
        "data of an object marked immutable: true cannot change",
        _immutable_data,
    ),
    Rule(
        "secret-type",
        ("Secret",),
        (("type",),),
        Effect.REJECTED_IMMUTABLE,
        "a Secret type is immutable; the apply is rejected",
    ),
    Rule(
        "config-data",
        CONFIG_KINDS,
        _DATA_PATHS,
        Effect.STALE_CONFIG,
        "new values reach pods only through a restart or a volume refresh, depending on use",
        _config_data,
    ),
    Rule(
        "service-endpoints",
        ("Service",),
        (),
        Effect.ENDPOINT_LOSS,
        "a Service whose selector or named targetPort stopped matching because a workload changed",
        engine=True,
    ),
    Rule(
        "deployment-strategy-invalid",
        ("Deployment",),
        (),
        Effect.REJECTED_FORBIDDEN,
        'maxSurge and maxUnavailable cannot both be 0 (0 or "0%"); validation rejects the apply',
        engine=True,
    ),
    Rule(
        "fallback-in-place",
        (),
        ((),),
        Effect.IN_PLACE,
        "applied in place; this tool models no pod restart for this kind",
    ),
)

RULES_BY_ID = {rule.id: rule for rule in CATALOGUE}


def classify(ctx: Context) -> tuple[Rule, Outcome]:
    """First matching catalogue rule whose resolver (if any) accepts the change."""
    for rule in CATALOGUE:
        if not rule.matches(ctx.key.kind, ctx.change.path):
            continue
        if rule.resolve is None:
            return rule, Outcome(rule.effect, rule.summary)
        outcome = rule.resolve(ctx)
        if outcome is not None:
            return rule, outcome
    raise AssertionError("fallback rule always matches")  # pragma: no cover
