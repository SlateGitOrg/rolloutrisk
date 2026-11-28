"""Read a directory of rendered manifests into an index of Kubernetes objects."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import yaml

from .model import ObjectKey

CLUSTER_SCOPED = frozenset(
    {
        "Namespace",
        "StorageClass",
        "PersistentVolume",
        "ClusterRole",
        "ClusterRoleBinding",
        "CustomResourceDefinition",
        "IngressClass",
        "PriorityClass",
    }
)


class LoadError(Exception):
    """A manifest directory could not be read or holds an invalid object."""


@dataclass
class Release:
    """All objects of one release, indexed by apiVersion, kind, namespace and name."""

    objects: dict[ObjectKey, dict]

    def get(self, key: ObjectKey) -> dict | None:
        return self.objects.get(key)

    def of_kind(self, kind: str) -> list[tuple[ObjectKey, dict]]:
        items = [(k, o) for k, o in self.objects.items() if k.kind == kind]
        return sorted(items, key=lambda item: item[0].sort_key)

    def find(self, kind: str, namespace: str, name: str) -> tuple[ObjectKey, dict] | None:
        for key, obj in self.objects.items():
            if key.kind == kind and key.namespace == namespace and key.name == name:
                return key, obj
        return None


def key_of(obj: dict, origin: str = "manifest") -> ObjectKey:
    kind = obj.get("kind")
    api_version = obj.get("apiVersion")
    meta = obj.get("metadata")
    if not isinstance(kind, str) or not isinstance(api_version, str):
        raise LoadError(f"{origin}: object without apiVersion and kind")
    if not isinstance(meta, dict) or not isinstance(meta.get("name"), str):
        raise LoadError(f"{origin}: {kind} without metadata.name")
    if kind in CLUSTER_SCOPED:
        namespace = ""
    else:
        namespace = str(meta.get("namespace") or "default")
    return ObjectKey(api_version, kind, namespace, meta["name"])


def _documents(path: Path) -> Iterator[dict]:
    try:
        docs = list(yaml.safe_load_all(path.read_text(encoding="utf-8")))
    except yaml.YAMLError as exc:
        raise LoadError(f"{path}: invalid YAML: {exc}") from exc
    for doc in docs:
        if doc is None:
            continue
        if not isinstance(doc, dict):
            raise LoadError(f"{path}: document is not a mapping")
        if doc.get("kind") == "List" and isinstance(doc.get("items"), list):
            for item in doc["items"]:
                if not isinstance(item, dict):
                    raise LoadError(f"{path}: List item is not a mapping")
                yield item
        else:
            yield doc


def load_release(directory: str | Path) -> Release:
    """Load every ``*.yaml`` and ``*.yml`` file below ``directory``."""
    root = Path(directory)
    if not root.is_dir():
        raise LoadError(f"{root}: not a directory")
    files = sorted(p for p in root.rglob("*") if p.suffix in {".yaml", ".yml"} and p.is_file())
    objects: dict[ObjectKey, dict] = {}
    for path in files:
        for doc in _documents(path):
            key = key_of(doc, str(path))
            if key in objects:
                raise LoadError(f"{path}: duplicate object {key.label}")
            objects[key] = doc
    return Release(objects)


def compare_releases(
    old: Release, new: Release
) -> tuple[list[ObjectKey], list[ObjectKey], list[ObjectKey]]:
    """Return (added, removed, common) keys, each sorted."""
    added = sorted(new.objects.keys() - old.objects.keys(), key=lambda k: k.sort_key)
    removed = sorted(old.objects.keys() - new.objects.keys(), key=lambda k: k.sort_key)
    common = sorted(old.objects.keys() & new.objects.keys(), key=lambda k: k.sort_key)
    return added, removed, common
