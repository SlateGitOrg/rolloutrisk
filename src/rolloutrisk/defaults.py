"""Apply API-server defaults so that default-only differences are no-ops."""

from __future__ import annotations

import copy

POD_TEMPLATE_KINDS = frozenset({"Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Job"})
TEMPLATE_PATHS: dict[str, tuple[str, ...]] = {
    **{kind: ("spec", "template") for kind in POD_TEMPLATE_KINDS},
    "CronJob": ("spec", "jobTemplate", "spec", "template"),
}

_SERVER_METADATA = (
    "uid",
    "resourceVersion",
    "generation",
    "creationTimestamp",
    "managedFields",
    "selfLink",
)
_LAST_APPLIED = "kubectl.kubernetes.io/last-applied-configuration"


def pod_template(obj: dict) -> dict | None:
    """Return the pod template of a workload object, if it has one."""
    path = TEMPLATE_PATHS.get(obj.get("kind", ""))
    if path is None:
        return None
    node: object = obj
    for part in path:
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node if isinstance(node, dict) else None


def default_pull_policy(image: str) -> str:
    """imagePullPolicy the API server picks: Always for untagged or ``:latest`` images."""
    if "@" in image:
        return "IfNotPresent"
    last = image.rsplit("/", 1)[-1]
    tag = last.split(":", 1)[1] if ":" in last else ""
    return "Always" if tag in ("", "latest") else "IfNotPresent"


def strip_server_fields(obj: dict) -> dict:
    """Drop fields the API server owns (status, uid, managedFields, ...)."""
    out = copy.deepcopy(obj)
    out.pop("status", None)
    meta = out.get("metadata")
    if isinstance(meta, dict):
        for name in _SERVER_METADATA:
            meta.pop(name, None)
        annotations = meta.get("annotations")
        if isinstance(annotations, dict):
            annotations.pop(_LAST_APPLIED, None)
            if not annotations:
                del meta["annotations"]
    return out


def _dict(parent: dict, key: str) -> dict:
    value = parent.get(key)
    if not isinstance(value, dict):
        value = {}
        parent[key] = value
    return value


def _container_defaults(containers: object) -> None:
    if not isinstance(containers, list):
        return
    for container in containers:
        if not isinstance(container, dict):
            continue
        image = container.get("image")
        if isinstance(image, str):
            container.setdefault("imagePullPolicy", default_pull_policy(image))
        container.setdefault("terminationMessagePath", "/dev/termination-log")
        container.setdefault("terminationMessagePolicy", "File")
        for port in container.get("ports") or []:
            if isinstance(port, dict):
                port.setdefault("protocol", "TCP")


_MODE_VOLUMES = ("configMap", "secret", "projected", "downwardAPI")


def _volume_defaults(volumes: object) -> None:
    if not isinstance(volumes, list):
        return
    for volume in volumes:
        if not isinstance(volume, dict):
            continue
        for source in _MODE_VOLUMES:
            if isinstance(volume.get(source), dict):
                volume[source].setdefault("defaultMode", 420)


def _pod_spec_defaults(template: dict, template_kind: str) -> None:
    spec = template.get("spec")
    if not isinstance(spec, dict):
        return
    spec.setdefault("terminationGracePeriodSeconds", 30)
    spec.setdefault("dnsPolicy", "ClusterFirst")
    spec.setdefault("schedulerName", "default-scheduler")
    if not isinstance(spec.get("securityContext"), dict):
        spec["securityContext"] = {}
    if template_kind != "Job":  # Job and CronJob must name Never or OnFailure themselves
        spec.setdefault("restartPolicy", "Always")
    _volume_defaults(spec.get("volumes"))
    _container_defaults(spec.get("containers"))
    _container_defaults(spec.get("initContainers"))


def _rolling(spec: dict, field: str, default_kind: dict) -> None:
    strategy = spec.get(field)
    if not isinstance(strategy, dict):
        strategy = {}
        spec[field] = strategy
    strategy.setdefault("type", "RollingUpdate")
    if strategy["type"] == "RollingUpdate":
        rolling = _dict(strategy, "rollingUpdate")
        for key, value in default_kind.items():
            rolling.setdefault(key, value)


def _pvc_spec_defaults(spec: object) -> None:
    if isinstance(spec, dict):
        spec.setdefault("volumeMode", "Filesystem")


def apply_defaults(obj: dict) -> dict:
    """Return a deep copy of ``obj`` with API-server defaults filled in."""
    out = copy.deepcopy(obj)
    kind = out.get("kind")
    spec = out.get("spec")
    if kind in {"Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Job", "CronJob"}:
        if not isinstance(spec, dict):
            spec = {}
            out["spec"] = spec
    template = pod_template(out)
    if template is not None:
        _pod_spec_defaults(template, str(kind))
    if kind == "Deployment":
        spec.setdefault("replicas", 1)
        spec.setdefault("revisionHistoryLimit", 10)
        spec.setdefault("progressDeadlineSeconds", 600)
        spec.setdefault("minReadySeconds", 0)
        _rolling(spec, "strategy", {"maxSurge": "25%", "maxUnavailable": "25%"})
    elif kind == "StatefulSet":
        spec.setdefault("replicas", 1)
        spec.setdefault("revisionHistoryLimit", 10)
        spec.setdefault("minReadySeconds", 0)
        spec.setdefault("podManagementPolicy", "OrderedReady")
        _rolling(spec, "updateStrategy", {"partition": 0})
        for claim in spec.get("volumeClaimTemplates") or []:
            if isinstance(claim, dict):
                _pvc_spec_defaults(claim.get("spec"))
    elif kind == "DaemonSet":
        spec.setdefault("revisionHistoryLimit", 10)
        spec.setdefault("minReadySeconds", 0)
        _rolling(spec, "updateStrategy", {"maxUnavailable": 1, "maxSurge": 0})
    elif kind == "ReplicaSet":
        spec.setdefault("replicas", 1)
    elif kind == "Service" and isinstance(spec, dict):
        spec.setdefault("type", "ClusterIP")
        spec.setdefault("sessionAffinity", "None")
        for port in spec.get("ports") or []:
            if isinstance(port, dict):
                port.setdefault("protocol", "TCP")
                if "port" in port:
                    port.setdefault("targetPort", port["port"])
    elif kind == "PersistentVolumeClaim":
        _pvc_spec_defaults(spec)
    return out


def normalize(obj: dict) -> dict:
    """Strip server-owned fields, then apply defaults."""
    return apply_defaults(strip_server_fields(obj))
