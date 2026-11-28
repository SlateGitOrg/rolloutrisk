"""Small builders for hand-written releases used by the rule tests."""

from __future__ import annotations

import copy
from collections.abc import Callable

from rolloutrisk.engine import Analysis, analyze
from rolloutrisk.load import Release, key_of

NS = "scheduling"


def meta(name: str, **extra) -> dict:
    return {"name": name, "namespace": NS, **extra}


def deploy(name: str = "web", replicas: int = 3, image: str = "app:1.0", **spec) -> dict:
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": meta(name),
        "spec": {
            "replicas": replicas,
            "selector": {"matchLabels": {"app": name}},
            "template": {
                "metadata": {"labels": {"app": name}},
                "spec": {"containers": [{"name": "main", "image": image}]},
            },
            **spec,
        },
    }


def statefulset(name: str = "db", replicas: int = 5, **spec) -> dict:
    obj = deploy(name, replicas, **spec)
    obj["kind"] = "StatefulSet"
    obj["spec"].setdefault("serviceName", name)
    return obj


def daemonset(name: str = "agent", **spec) -> dict:
    obj = deploy(name, **spec)
    obj["kind"] = "DaemonSet"
    del obj["spec"]["replicas"]
    return obj


def configmap(name: str = "cfg", **data) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": meta(name),
        "data": data or {"A": "1"},
    }


def service(name: str = "web", selector: dict | None = None, **spec) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": meta(name),
        "spec": {
            "selector": selector if selector is not None else {"app": name},
            "ports": [{"name": "http", "port": 80, "targetPort": "http"}],
            **spec,
        },
    }


def pvc(name: str = "data", storage: str = "10Gi", klass: str | None = "fast") -> dict:
    spec: dict = {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": storage}}}
    if klass:
        spec["storageClassName"] = klass
    return {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": meta(name),
        "spec": spec,
    }


def storage_class(name: str = "fast", expand: bool = True, **extra) -> dict:
    return {
        "apiVersion": "storage.k8s.io/v1",
        "kind": "StorageClass",
        "metadata": {"name": name, **extra.pop("metadata", {})},
        "provisioner": "csi.example.com",
        "allowVolumeExpansion": expand,
        **extra,
    }


def container(obj: dict) -> dict:
    return obj["spec"]["template"]["spec"]["containers"][0]


def rel(*objs: dict) -> Release:
    return Release({key_of(o): copy.deepcopy(o) for o in objs})


def run(old: list[dict], new: list[dict]) -> Analysis:
    return analyze(rel(*old), rel(*new))


def edit(obj: dict, change: Callable[[dict], None]) -> dict:
    out = copy.deepcopy(obj)
    change(out)
    return out


def one_object(old: dict, change: Callable[[dict], None], *extra: dict) -> Analysis:
    return run([old, *extra], [edit(old, change), *extra])


def summary(analysis: Analysis) -> list[tuple[str, str, str]]:
    return [(f.effect.value, f.key.label, f.path_text) for f in analysis.findings]


def codes(analysis: Analysis) -> list[str]:
    return [f.effect.value for f in analysis.findings]
