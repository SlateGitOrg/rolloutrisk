"""Reference graph from workloads to the ConfigMaps and Secrets they read."""

from __future__ import annotations

from dataclasses import dataclass

from .defaults import pod_template
from .load import Release
from .model import ObjectKey

#: How a change to a ConfigMap or Secret reaches a running pod, by consumption mode.
PROPAGATION: dict[str, str] = {
    "env": "restart",
    "envFrom": "restart",
    "volume": "in-place",
    "subPath": "never",
}
RESTART_MODES = frozenset({"env", "envFrom", "subPath"})

PROPAGATION_TEXT: dict[str, str] = {
    "env": "environment variables are read once at container start; a restart is needed",
    "envFrom": "environment variables are read once at container start; a restart is needed",
    "volume": "the mounted files are refreshed by the kubelet; the process must re-read them",
    "subPath": "a subPath mount is never refreshed; only a restart picks up the change",
}


@dataclass(frozen=True)
class Reference:
    kind: str  # "ConfigMap" or "Secret"
    name: str
    mode: str  # env | envFrom | volume | subPath
    keys: frozenset[str] | None  # None: every key of the source is read
    container: str | None = None

    def reads(self, keys: set[str] | None) -> bool:
        """True if a change to ``keys`` (None: unknown or all) reaches this reference."""
        if self.keys is None or keys is None:
            return True
        return bool(self.keys & keys)


@dataclass(frozen=True)
class Consumer:
    workload: ObjectKey
    reference: Reference


def _source_ref(kind: str, name: object, mode: str, keys, container) -> Reference | None:
    if not isinstance(name, str):
        return None
    return Reference(kind, name, mode, keys, container)


def _item_keys(items: object) -> frozenset[str] | None:
    if not isinstance(items, list) or not items:
        return None
    return frozenset(i["key"] for i in items if isinstance(i, dict) and "key" in i)


def _subpath_keys(items: object, sub_path: str) -> frozenset[str]:
    if isinstance(items, list) and items:
        return frozenset(
            i["key"]
            for i in items
            if isinstance(i, dict) and i.get("path") == sub_path and "key" in i
        )
    return frozenset({sub_path})


def _volume_sources(volume: dict) -> list[tuple[str, str, object]]:
    """(kind, name, items) for each ConfigMap or Secret a volume projects."""
    found: list[tuple[str, str, object]] = []
    if isinstance(volume.get("configMap"), dict):
        cm = volume["configMap"]
        found.append(("ConfigMap", cm.get("name"), cm.get("items")))
    if isinstance(volume.get("secret"), dict):
        sec = volume["secret"]
        found.append(("Secret", sec.get("secretName"), sec.get("items")))
    projected = volume.get("projected")
    if isinstance(projected, dict):
        for source in projected.get("sources") or []:
            if not isinstance(source, dict):
                continue
            if isinstance(source.get("configMap"), dict):
                cm = source["configMap"]
                found.append(("ConfigMap", cm.get("name"), cm.get("items")))
            if isinstance(source.get("secret"), dict):
                sec = source["secret"]
                found.append(("Secret", sec.get("name"), sec.get("items")))
    return [(k, n, i) for k, n, i in found if isinstance(n, str)]


def references(workload: dict) -> list[Reference]:
    """Every ConfigMap or Secret the pod template of ``workload`` reads."""
    template = pod_template(workload)
    spec = template.get("spec") if template else None
    if not isinstance(spec, dict):
        return []
    refs: list[Reference] = []
    containers = [
        c
        for c in (spec.get("containers") or []) + (spec.get("initContainers") or [])
        if isinstance(c, dict)
    ]
    for container in containers:
        cname = container.get("name")
        for env in container.get("env") or []:
            source = env.get("valueFrom") if isinstance(env, dict) else None
            if not isinstance(source, dict):
                continue
            for field, kind in (("configMapKeyRef", "ConfigMap"), ("secretKeyRef", "Secret")):
                ref = source.get(field)
                if isinstance(ref, dict) and isinstance(ref.get("key"), str):
                    made = _source_ref(kind, ref.get("name"), "env", frozenset({ref["key"]}), cname)
                    if made:
                        refs.append(made)
        for entry in container.get("envFrom") or []:
            if not isinstance(entry, dict):
                continue
            for field, kind in (("configMapRef", "ConfigMap"), ("secretRef", "Secret")):
                ref = entry.get(field)
                if isinstance(ref, dict):
                    made = _source_ref(kind, ref.get("name"), "envFrom", None, cname)
                    if made:
                        refs.append(made)
    for volume in spec.get("volumes") or []:
        if not isinstance(volume, dict) or not isinstance(volume.get("name"), str):
            continue
        mounts = [
            (c.get("name"), m)
            for c in containers
            for m in c.get("volumeMounts") or []
            if isinstance(m, dict) and m.get("name") == volume["name"]
        ]
        for kind, name, items in _volume_sources(volume):
            if not mounts:
                refs.append(Reference(kind, name, "volume", _item_keys(items)))
            for cname, mount in mounts:
                sub = mount.get("subPath") or mount.get("subPathExpr")
                if sub:
                    keys = _subpath_keys(items, str(sub))
                    refs.append(Reference(kind, name, "subPath", keys, cname))
                else:
                    refs.append(Reference(kind, name, "volume", _item_keys(items), cname))
    unique: dict[Reference, None] = {}
    for ref in refs:
        unique[ref] = None
    return list(unique)


class ReferenceGraph:
    """Index of which workloads of a release read which ConfigMaps and Secrets."""

    def __init__(self, release: Release) -> None:
        self._by_source: dict[tuple[str, str, str], list[Consumer]] = {}
        for key, obj in sorted(release.objects.items(), key=lambda item: item[0].sort_key):
            for ref in references(obj):
                source = (ref.kind, key.namespace, ref.name)
                self._by_source.setdefault(source, []).append(Consumer(key, ref))

    def consumers_of(self, kind: str, namespace: str, name: str) -> list[Consumer]:
        return list(self._by_source.get((kind, namespace, name), []))
