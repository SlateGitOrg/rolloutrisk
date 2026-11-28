"""Seeded single-field mutator over the rule catalogue.

Each recipe edits one field of one object of a release and states which findings the
catalogue must produce for it. The expectations are written independently of the
analysis code (plain scans of the manifests), so running every mutation through
``analyze`` tests the diff engine, the defaults and the rules together.
"""

from __future__ import annotations

import copy
import random
import re
from collections.abc import Callable
from dataclasses import dataclass

from .defaults import TEMPLATE_PATHS, default_pull_policy
from .load import Release
from .model import Effect, ObjectKey, Path

WORKLOAD_TEMPLATES = ("Deployment", "StatefulSet", "DaemonSet", "ReplicaSet")
ALL_WORKLOADS = (*WORKLOAD_TEMPLATES, "Job", "CronJob")


@dataclass(frozen=True)
class Expected:
    """One finding the analysis must report for a mutation."""

    rule: str
    effect: Effect
    key: ObjectKey
    path: Path

    def as_tuple(self) -> tuple:
        return (self.rule, self.effect, self.key, self.path)


@dataclass(frozen=True)
class Mutation:
    recipe: str
    key: ObjectKey
    release: Release
    expected: tuple[Expected, ...]


Apply = Callable[[dict, ObjectKey, Release, random.Random], "list[Expected] | None"]


@dataclass(frozen=True)
class Recipe:
    name: str
    rules: tuple[str, ...]
    kinds: tuple[str, ...]
    apply: Apply


# --------------------------------------------------------------------------- helpers


def _template(obj: dict) -> dict | None:
    node: object = obj
    for part in TEMPLATE_PATHS.get(obj.get("kind", ""), ()):
        node = node.get(part) if isinstance(node, dict) else None
    return node if isinstance(node, dict) else None


def _set(obj: dict, path: Path, value: object) -> Path:
    """Set ``path`` creating missing dicts; return the path of the topmost new node."""
    node = obj
    created: Path | None = None
    for i, part in enumerate(path[:-1]):
        child = node.get(part)
        if not isinstance(child, dict):
            node[part] = child = {}
            created = created or path[: i + 1]
        node = child
    if path[-1] not in node and created is None:
        created = path
    node[path[-1]] = value
    return created or path


def _get(obj: object, *path: str, default: object = None) -> object:
    for part in path:
        if not isinstance(obj, dict) or part not in obj:
            return default
        obj = obj[part]
    return obj


def _template_effect(key: ObjectKey, obj: dict) -> tuple[str, Effect]:
    on_delete = _get(obj, "spec", "updateStrategy", "type") == "OnDelete"
    if key.kind == "Deployment":
        return "deployment-template", Effect.ROLLOUT
    if key.kind == "StatefulSet":
        return "sts-template", Effect.PENDING_MANUAL_RESTART if on_delete else Effect.ROLLOUT
    if key.kind == "DaemonSet":
        return "daemonset-template", Effect.PENDING_MANUAL_RESTART if on_delete else Effect.ROLLOUT
    return "replicaset-template", Effect.PENDING_MANUAL_RESTART


def _first_container(obj: dict) -> dict | None:
    template = _template(obj)
    containers = _get(template, "spec", "containers")
    if isinstance(containers, list) and containers and isinstance(containers[0], dict):
        return containers[0]
    return None


def _container_path(obj: dict, container: dict) -> Path:
    return (*TEMPLATE_PATHS[obj["kind"]], "spec", "containers", f"[name={container['name']}]")


def _port_segment(port: dict) -> str:
    if port.get("name"):
        return f"[name={port['name']}]"
    return f"[port={port.get('port')}/{port.get('protocol', 'TCP')}]"


def _matching_workloads(release: Release, namespace: str, selector: dict) -> list[ObjectKey]:
    found = []
    for key, obj in release.objects.items():
        if key.namespace != namespace or key.kind not in TEMPLATE_PATHS:
            continue
        labels = _get(_template(obj), "metadata", "labels", default={}) or {}
        if all(labels.get(k) == v for k, v in selector.items()):
            found.append(key)
    return found


def _word(rng: random.Random) -> str:
    return f"mut-{rng.randrange(10_000)}"


# ------------------------------------------------------------------- workload recipes


def _template_label(obj, key, release, rng):
    label = _word(rng)
    path = (*TEMPLATE_PATHS[key.kind], "metadata", "labels", label)
    _set(obj, path, "x")
    rule, effect = _template_effect(key, obj)
    return [Expected(rule, effect, key, path)]


def _template_image(obj, key, release, rng):
    container = _first_container(obj)
    if container is None:
        return None
    container["image"] = f"ghcr.io/example/mutated:{_word(rng)}"
    rule, effect = _template_effect(key, obj)
    return [Expected(rule, effect, key, (*_container_path(obj, container), "image"))]


def _template_env(obj, key, release, rng):
    container = _first_container(obj)
    if container is None:
        return None
    name = _word(rng).upper().replace("-", "_")
    base = _container_path(obj, container)
    path = (*base, "env", f"[name={name}]") if "env" in container else (*base, "env")
    container.setdefault("env", []).append({"name": name, "value": "1"})
    rule, effect = _template_effect(key, obj)
    return [Expected(rule, effect, key, path)]


def _pull_policy(obj, key, release, rng):
    container = _first_container(obj)
    if container is None or not isinstance(container.get("image"), str):
        return None
    current = container.get("imagePullPolicy") or default_pull_policy(container["image"])
    container["imagePullPolicy"] = "Always" if current != "Always" else "IfNotPresent"
    rule, effect = _template_effect(key, obj)
    return [Expected(rule, effect, key, (*_container_path(obj, container), "imagePullPolicy"))]


def _label_removal(obj, key, release, rng):
    """Remove a pod label that a Service selects: the Service loses its endpoints."""
    template = _template(obj)
    labels = _get(template, "metadata", "labels", default={}) or {}
    own_selector = _get(obj, "spec", "selector", "matchLabels", default={}) or {}
    options = []
    for label in sorted(labels):
        if label in own_selector:
            continue
        for skey, service in release.of_kind("Service"):
            selector = _get(service, "spec", "selector", default={}) or {}
            if skey.namespace == key.namespace and label in selector:
                if _matching_workloads(release, key.namespace, selector) == [key]:
                    options.append((label, skey))
    if not options:
        return None
    label, skey = rng.choice(options)
    del labels[label]
    path = (*TEMPLATE_PATHS[key.kind], "metadata", "labels", label)
    rule, effect = _template_effect(key, obj)
    return [
        Expected(rule, effect, key, path),
        Expected("service-endpoints", Effect.ENDPOINT_LOSS, skey, ("spec", "selector")),
    ]


def _reorder(obj, key, release, rng):
    template = _template(obj)
    spec = _get(template, "spec", default={}) or {}
    lists = []
    for name in ("containers", "volumes"):
        lists.append(spec.get(name))
    for container in spec.get("containers") or []:
        for name in ("env", "ports", "volumeMounts"):
            lists.append(container.get(name))
    candidates = [lst for lst in lists if isinstance(lst, list) and len(lst) >= 2]
    if not candidates:
        return None
    rng.choice(candidates).reverse()
    return []


def _explicit_defaults(obj, key, release, rng):
    template = _template(obj)
    spec = _get(template, "spec", default={}) or {}
    options: list[Callable[[], None]] = []
    if spec.get("terminationGracePeriodSeconds") is None:
        options.append(lambda: spec.__setitem__("terminationGracePeriodSeconds", 30))
    for container in spec.get("containers") or []:
        image = container.get("image")
        if isinstance(image, str) and "imagePullPolicy" not in container:
            options.append(
                lambda c=container, i=image: c.__setitem__(
                    "imagePullPolicy", default_pull_policy(i)
                )
            )
        for port in container.get("ports") or []:
            if "protocol" not in port:
                options.append(lambda p=port: p.__setitem__("protocol", "TCP"))
    if key.kind == "Deployment" and "strategy" not in obj["spec"]:
        options.append(
            lambda: obj["spec"].__setitem__(
                "strategy",
                {
                    "type": "RollingUpdate",
                    "rollingUpdate": {"maxSurge": "25%", "maxUnavailable": "25%"},
                },
            )
        )
    if key.kind == "StatefulSet" and "podManagementPolicy" not in obj["spec"]:
        options.append(lambda: obj["spec"].__setitem__("podManagementPolicy", "OrderedReady"))
    if key.kind in {"Deployment", "StatefulSet", "ReplicaSet"} and "replicas" not in obj["spec"]:
        options.append(lambda: obj["spec"].__setitem__("replicas", 1))
    if not options:
        return None
    rng.choice(options)()
    return []


def _replicas(obj, key, release, rng):
    current = _get(obj, "spec", "replicas", default=1)
    obj["spec"]["replicas"] = current + 1
    rule = "sts-mutable-fields" if key.kind == "StatefulSet" else "workload-spec-in-place"
    return [Expected(rule, Effect.IN_PLACE, key, ("spec", "replicas"))]


def _surge(obj, key, release, rng):
    if _get(obj, "spec", "strategy", "type") == "Recreate":
        return None
    current = _get(obj, "spec", "strategy", "rollingUpdate", "maxSurge")
    value = 2 if current != 2 else 3
    path = ("spec", "strategy", "rollingUpdate", "maxSurge")
    _set(obj, path, value)
    return [Expected("workload-spec-in-place", Effect.IN_PLACE, key, path)]


def _surge_zero(obj, key, release, rng):
    rolling = _get(obj, "spec", "strategy", "rollingUpdate")
    if not isinstance(rolling, dict) or rolling.get("maxUnavailable") != 0:
        return None
    if rolling.get("maxSurge") == 0:
        return None
    rolling["maxSurge"] = 0
    return [
        Expected(
            "workload-spec-in-place",
            Effect.IN_PLACE,
            key,
            ("spec", "strategy", "rollingUpdate", "maxSurge"),
        ),
        Expected(
            "deployment-strategy-invalid",
            Effect.REJECTED_FORBIDDEN,
            key,
            ("spec", "strategy", "rollingUpdate"),
        ),
    ]


def _partition(obj, key, release, rng):
    if _get(obj, "spec", "updateStrategy", "type") == "OnDelete":
        return None
    current = _get(obj, "spec", "updateStrategy", "rollingUpdate", "partition", default=0)
    path = ("spec", "updateStrategy", "rollingUpdate", "partition")
    _set(obj, path, current + 1)
    return [Expected("sts-mutable-fields", Effect.IN_PLACE, key, path)]


def _sts_policy(obj, key, release, rng):
    current = _get(obj, "spec", "podManagementPolicy", default="OrderedReady")
    obj["spec"]["podManagementPolicy"] = "Parallel" if current == "OrderedReady" else "OrderedReady"
    return [
        Expected("sts-immutable", Effect.REJECTED_IMMUTABLE, key, ("spec", "podManagementPolicy"))
    ]


def _sts_service_name(obj, key, release, rng):
    obj["spec"]["serviceName"] = f"{obj['spec'].get('serviceName', 'svc')}-{_word(rng)}"
    return [Expected("sts-immutable", Effect.REJECTED_IMMUTABLE, key, ("spec", "serviceName"))]


def _sts_claim_storage(obj, key, release, rng):
    claims = _get(obj, "spec", "volumeClaimTemplates")
    if not claims:
        return None
    claim = claims[0]
    match = re.fullmatch(r"(\d+)Gi", str(_get(claim, "spec", "resources", "requests", "storage")))
    if not match:
        return None
    claim["spec"]["resources"]["requests"]["storage"] = f"{int(match.group(1)) + 7}Gi"
    claim_seg = f"[name={claim['metadata']['name']}]"
    path = ("spec", "volumeClaimTemplates", claim_seg, "spec", "resources", "requests", "storage")
    return [Expected("sts-immutable", Effect.REJECTED_IMMUTABLE, key, path)]


def _selector(obj, key, release, rng):
    label = _word(rng)
    path = ("spec", "selector", "matchLabels", label)
    top = _set(obj, path, "x")
    return [Expected("selector-immutable", Effect.REJECTED_IMMUTABLE, key, top)]


def _job_template(obj, key, release, rng):
    top = _set(obj, ("spec", "template", "metadata", "labels", _word(rng)), "x")
    return [Expected("job-template-immutable", Effect.REJECTED_IMMUTABLE, key, top)]


def _cron_template(obj, key, release, rng):
    base = TEMPLATE_PATHS["CronJob"]
    top = _set(obj, (*base, "metadata", "labels", _word(rng)), "x")
    return [Expected("cronjob-template", Effect.IN_PLACE, key, top)]


def _cron_schedule(obj, key, release, rng):
    obj["spec"]["schedule"] = f"{rng.randrange(60)} {rng.randrange(24)} * * *"
    if obj["spec"]["schedule"] == "0 2 * * *":
        obj["spec"]["schedule"] = "1 2 * * *"
    return [Expected("workload-spec-in-place", Effect.IN_PLACE, key, ("spec", "schedule"))]


# ------------------------------------------------------------------- service recipes


def _service_selector_of(obj: dict) -> dict:
    selector = _get(obj, "spec", "selector", default={})
    return selector if isinstance(selector, dict) else {}


def _svc_cluster_ip(obj, key, release, rng):
    obj["spec"]["clusterIP"] = f"10.96.{rng.randrange(256)}.{rng.randrange(1, 255)}"
    return [Expected("service-clusterip", Effect.REJECTED_IMMUTABLE, key, ("spec", "clusterIP"))]


def _svc_orphan(obj, key, release, rng):
    selector = _service_selector_of(obj)
    if not selector:
        return None
    label = rng.choice(sorted(selector))
    selector[label] = _word(rng)
    return [Expected("service-selector", Effect.ENDPOINT_LOSS, key, ("spec", "selector", label))]


def _svc_widen(obj, key, release, rng):
    selector = _service_selector_of(obj)
    if len(selector) < 2 or not _matching_workloads(release, key.namespace, selector):
        return None
    label = rng.choice(sorted(selector))
    del selector[label]
    return [Expected("service-selector", Effect.IN_PLACE, key, ("spec", "selector", label))]


def _svc_bad_target(obj, key, release, rng):
    selector = _service_selector_of(obj)
    ports = _get(obj, "spec", "ports")
    if not selector or not ports or not _matching_workloads(release, key.namespace, selector):
        return None
    ports[0]["targetPort"] = _word(rng)
    path = ("spec", "ports", _port_segment(ports[0]), "targetPort")
    return [Expected("service-ports", Effect.ENDPOINT_LOSS, key, path)]


def _svc_port_number(obj, key, release, rng):
    for port in _get(obj, "spec", "ports", default=[]):
        if port.get("name") and "targetPort" in port and isinstance(port.get("port"), int):
            port["port"] += 1
            path = ("spec", "ports", _port_segment(port), "port")
            return [Expected("service-ports", Effect.IN_PLACE, key, path)]
    return None


def _svc_affinity(obj, key, release, rng):
    current = _get(obj, "spec", "sessionAffinity", default="None")
    obj["spec"]["sessionAffinity"] = "ClientIP" if current == "None" else "None"
    return [Expected("service-in-place", Effect.IN_PLACE, key, ("spec", "sessionAffinity"))]


def _svc_explicit_defaults(obj, key, release, rng):
    options = []
    spec = obj["spec"]
    for field, value in (("type", "ClusterIP"), ("sessionAffinity", "None")):
        if field not in spec:
            options.append((field, value))
    if not options:
        return None
    field, value = rng.choice(options)
    spec[field] = value
    return []


# ------------------------------------------------------------- storage and config recipes


def _pvc_quantity(obj: dict) -> int | None:
    match = re.fullmatch(r"(\d+)Gi", str(_get(obj, "spec", "resources", "requests", "storage")))
    return int(match.group(1)) if match else None


def _expansion_allowed(release: Release, obj: dict) -> bool:
    name = _get(obj, "spec", "storageClassName")
    for _, klass in release.of_kind("StorageClass"):
        if klass["metadata"]["name"] == name:
            return klass.get("allowVolumeExpansion") is True
    return True  # class not in the release: expansion assumed allowed


_STORAGE = ("spec", "resources", "requests", "storage")


def _pvc_grow(obj, key, release, rng):
    size = _pvc_quantity(obj)
    if size is None:
        return None
    obj["spec"]["resources"]["requests"]["storage"] = f"{size + 1 + rng.randrange(50)}Gi"
    effect = Effect.IN_PLACE if _expansion_allowed(release, obj) else Effect.REJECTED_FORBIDDEN
    return [Expected("pvc-storage", effect, key, _STORAGE)]


def _pvc_shrink(obj, key, release, rng):
    size = _pvc_quantity(obj)
    if size is None or size < 2:
        return None
    obj["spec"]["resources"]["requests"]["storage"] = f"{size - 1}Gi"
    return [Expected("pvc-storage", Effect.REJECTED_FORBIDDEN, key, _STORAGE)]


def _pvc_class(obj, key, release, rng):
    obj["spec"]["storageClassName"] = _word(rng)
    return [Expected("pvc-immutable", Effect.REJECTED_IMMUTABLE, key, ("spec", "storageClassName"))]


def _walk_templates(release: Release, namespace: str):
    for wkey, wobj in release.objects.items():
        if wkey.namespace == namespace and wkey.kind in ALL_WORKLOADS:
            template = _template(wobj)
            if template is not None:
                yield wkey, _get(template, "spec", default={}) or {}


def _stale_expected(release: Release, key: ObjectKey, data_key: str) -> Effect:
    """STALE_CONFIG when a workload that cannot roll reads the key through env or subPath."""
    ref_field, key_field, vol_field, name_field = (
        ("configMapRef", "configMapKeyRef", "configMap", "name")
        if key.kind == "ConfigMap"
        else ("secretRef", "secretKeyRef", "secret", "secretName")
    )
    for wkey, spec in _walk_templates(release, key.namespace):
        if wkey.kind == "CronJob":
            continue
        containers = (spec.get("containers") or []) + (spec.get("initContainers") or [])
        for container in containers:
            for env in container.get("env") or []:
                ref = _get(env, "valueFrom", key_field)
                if ref and ref.get("name") == key.name and ref.get("key") == data_key:
                    return Effect.STALE_CONFIG
            for source in container.get("envFrom") or []:
                if _get(source, ref_field, "name") == key.name:
                    return Effect.STALE_CONFIG
        for volume in spec.get("volumes") or []:
            source = volume.get(vol_field)
            if not source or source.get(name_field) != key.name:
                continue
            items = source.get("items") or []
            for container in containers:
                for mount in container.get("volumeMounts") or []:
                    sub = mount.get("subPath")
                    if mount.get("name") != volume.get("name") or not sub:
                        continue
                    if items:
                        hit = any(i.get("path") == sub and i.get("key") == data_key for i in items)
                    else:
                        hit = sub == data_key
                    if hit:
                        return Effect.STALE_CONFIG
    return Effect.IN_PLACE


def _config_edit(obj, key, release, rng):
    data = obj.get("data")
    if obj.get("immutable") is True or not isinstance(data, dict) or not data:
        return None
    data_key = rng.choice(sorted(data))
    data[data_key] = f"{data[data_key]}-edited"
    return [
        Expected("config-data", _stale_expected(release, key, data_key), key, ("data", data_key))
    ]


def _config_add(obj, key, release, rng):
    if obj.get("immutable") is True or not isinstance(obj.get("data"), dict):
        return None
    data_key = f"MUT_{rng.randrange(10_000)}"
    obj["data"][data_key] = "1"
    return [
        Expected("config-data", _stale_expected(release, key, data_key), key, ("data", data_key))
    ]


def _config_immutable(obj, key, release, rng):
    data = obj.get("data")
    if obj.get("immutable") is not True or not isinstance(data, dict) or not data:
        return None
    data_key = rng.choice(sorted(data))
    data[data_key] = f"{data[data_key]}-edited"
    return [Expected("config-immutable-data", Effect.REJECTED_IMMUTABLE, key, ("data", data_key))]


def _secret_type(obj, key, release, rng):
    obj["type"] = (
        "kubernetes.io/basic-auth" if obj.get("type") != "kubernetes.io/basic-auth" else "Opaque"
    )
    return [Expected("secret-type", Effect.REJECTED_IMMUTABLE, key, ("type",))]


# ----------------------------------------------------------------------- misc recipes


def _metadata_label(obj, key, release, rng):
    label = _word(rng)
    top = _set(obj, ("metadata", "labels", label), "x")
    return [Expected("metadata-in-place", Effect.IN_PLACE, key, top)]


def _fallback(obj, key, release, rng):
    if key.kind == "PodDisruptionBudget":
        current = _get(obj, "spec", "minAvailable", default=1)
        obj["spec"]["minAvailable"] = current - 1 if current > 1 else current + 1
        return [Expected("fallback-in-place", Effect.IN_PLACE, key, ("spec", "minAvailable"))]
    if key.kind == "ServiceAccount":
        obj["automountServiceAccountToken"] = not obj.get("automountServiceAccountToken", True)
        return [
            Expected("fallback-in-place", Effect.IN_PLACE, key, ("automountServiceAccountToken",))
        ]
    if key.kind == "StorageClass":
        obj["allowVolumeExpansion"] = not obj.get("allowVolumeExpansion", False)
        return [Expected("fallback-in-place", Effect.IN_PLACE, key, ("allowVolumeExpansion",))]
    return None


_TEMPLATE_RULES = (
    "deployment-template",
    "sts-template",
    "daemonset-template",
    "replicaset-template",
)
_SERVICE = ("Service",)
_CONFIG = ("ConfigMap", "Secret")

RECIPES: tuple[Recipe, ...] = (
    Recipe("template-label", _TEMPLATE_RULES, WORKLOAD_TEMPLATES, _template_label),
    Recipe("template-image", _TEMPLATE_RULES, WORKLOAD_TEMPLATES, _template_image),
    Recipe("template-env", _TEMPLATE_RULES, WORKLOAD_TEMPLATES, _template_env),
    Recipe("pull-policy", _TEMPLATE_RULES, WORKLOAD_TEMPLATES, _pull_policy),
    Recipe("label-removal", ("service-endpoints",), WORKLOAD_TEMPLATES, _label_removal),
    Recipe("reorder-lists", (), WORKLOAD_TEMPLATES, _reorder),
    Recipe("explicit-defaults", (), (*WORKLOAD_TEMPLATES, "Job"), _explicit_defaults),
    Recipe(
        "replicas",
        ("workload-spec-in-place", "sts-mutable-fields"),
        ("Deployment", "StatefulSet", "ReplicaSet"),
        _replicas,
    ),
    Recipe("surge", ("workload-spec-in-place",), ("Deployment",), _surge),
    Recipe("surge-zero", ("deployment-strategy-invalid",), ("Deployment",), _surge_zero),
    Recipe("partition", ("sts-mutable-fields",), ("StatefulSet",), _partition),
    Recipe("sts-policy", ("sts-immutable",), ("StatefulSet",), _sts_policy),
    Recipe("sts-service-name", ("sts-immutable",), ("StatefulSet",), _sts_service_name),
    Recipe("sts-claim-storage", ("sts-immutable",), ("StatefulSet",), _sts_claim_storage),
    Recipe("selector", ("selector-immutable",), (*WORKLOAD_TEMPLATES, "Job"), _selector),
    Recipe("job-template", ("job-template-immutable",), ("Job",), _job_template),
    Recipe("cron-template", ("cronjob-template",), ("CronJob",), _cron_template),
    Recipe("cron-schedule", ("workload-spec-in-place",), ("CronJob",), _cron_schedule),
    Recipe("service-cluster-ip", ("service-clusterip",), ("Service",), _svc_cluster_ip),
    Recipe("service-orphan", ("service-selector",), ("Service",), _svc_orphan),
    Recipe("service-widen", ("service-selector",), ("Service",), _svc_widen),
    Recipe("service-bad-target", ("service-ports",), ("Service",), _svc_bad_target),
    Recipe("service-port-number", ("service-ports",), ("Service",), _svc_port_number),
    Recipe("service-affinity", ("service-in-place",), ("Service",), _svc_affinity),
    Recipe("service-explicit-defaults", (), ("Service",), _svc_explicit_defaults),
    Recipe("pvc-grow", ("pvc-storage",), ("PersistentVolumeClaim",), _pvc_grow),
    Recipe("pvc-shrink", ("pvc-storage",), ("PersistentVolumeClaim",), _pvc_shrink),
    Recipe("pvc-class", ("pvc-immutable",), ("PersistentVolumeClaim",), _pvc_class),
    Recipe("config-edit", ("config-data",), ("ConfigMap", "Secret"), _config_edit),
    Recipe("config-add", ("config-data",), ("ConfigMap", "Secret"), _config_add),
    Recipe(
        "config-immutable", ("config-immutable-data",), ("ConfigMap", "Secret"), _config_immutable
    ),
    Recipe("secret-type", ("secret-type",), ("Secret",), _secret_type),
    Recipe("metadata-label", ("metadata-in-place",), (), _metadata_label),
    Recipe(
        "fallback",
        ("fallback-in-place",),
        ("PodDisruptionBudget", "ServiceAccount", "StorageClass"),
        _fallback,
    ),
)


def covered_rules() -> set[str]:
    return {rule for recipe in RECIPES for rule in recipe.rules}


def apply_recipe(recipe: Recipe, key: ObjectKey, release: Release, seed: int) -> Mutation | None:
    """Apply one recipe to one object; None when the recipe does not fit the object."""
    obj = copy.deepcopy(release.objects[key])
    expected = recipe.apply(obj, key, release, random.Random(seed))
    if expected is None:
        return None
    mutated = Release({**release.objects, key: obj})
    return Mutation(recipe.name, key, mutated, tuple(expected))


def generate(release: Release, seed: int, count: int) -> list[Mutation]:
    """``count`` single-field mutations chosen by a seeded generator, in a fixed order."""
    rng = random.Random(seed)
    keys = sorted(release.objects, key=lambda k: k.sort_key)
    out: list[Mutation] = []
    attempts = 0
    while len(out) < count and attempts < count * 50:
        attempts += 1
        key = rng.choice(keys)
        recipe = rng.choice(RECIPES)
        if recipe.kinds and key.kind not in recipe.kinds:
            continue
        mutation = apply_recipe(recipe, key, release, rng.randrange(2**31))
        if mutation is not None:
            out.append(mutation)
    return out
