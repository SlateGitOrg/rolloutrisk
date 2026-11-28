"""Structural diff of two Kubernetes objects with keyed lists."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from .model import ListSeg, Path


@dataclass(frozen=True)
class Change:
    path: Path
    op: str  # "added" | "removed" | "changed"
    old: Any = None
    new: Any = None


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _describe(value: Any) -> str:
    """Short, stable label for an element of an unkeyed set-like list."""
    if isinstance(value, dict) and len(value) == 1:
        ((kind, inner),) = value.items()
        if isinstance(inner, dict) and isinstance(inner.get("name"), str):
            return f"{kind}:{inner['name']}"
    text = _canonical(value)
    if len(text) <= 48:
        return text
    # A digest of the whole element keeps long labels distinct and order-independent.
    return f"{text[:30]}...~{hashlib.sha1(text.encode()).hexdigest()[:8]}"


def _container_port(port: dict) -> str:
    return f"containerPort={port['containerPort']}/{port.get('protocol', 'TCP')}"


def _service_port(port: dict) -> str:
    if isinstance(port.get("name"), str) and port["name"]:
        return f"name={port['name']}"
    return f"port={port.get('port')}/{port.get('protocol', 'TCP')}"


def _by_name(element: dict) -> str | None:
    name = element.get("name")
    return f"name={name}" if isinstance(name, str) else None


def _port_key(element: dict) -> str | None:
    if "containerPort" in element:
        return _container_port(element)
    if "port" in element or "name" in element:
        return _service_port(element)
    return None


def _mount_key(element: dict) -> str | None:
    name, mount = element.get("name"), element.get("mountPath", element.get("devicePath"))
    if isinstance(name, str) and isinstance(mount, str):
        return f"name={name}@{mount}"
    return None


def _claim_key(element: dict) -> str | None:
    meta = element.get("metadata")
    if isinstance(meta, dict) and isinstance(meta.get("name"), str):
        return f"name={meta['name']}"
    return None


def _item_key(element: dict) -> str | None:
    return f"key={element['key']}" if isinstance(element.get("key"), str) else None


_KEYED: dict[str, Any] = {
    "containers": _by_name,
    "initContainers": _by_name,
    "ephemeralContainers": _by_name,
    "env": _by_name,
    "volumes": _by_name,
    "ports": _port_key,
    "volumeMounts": _mount_key,
    "volumeDevices": _mount_key,
    "volumeClaimTemplates": _claim_key,
    "items": _item_key,
}
_SETS = frozenset(
    {
        "envFrom",
        "tolerations",
        "accessModes",
        "imagePullSecrets",
        "sources",
        "topologySpreadConstraints",
        "hostAliases",
        "matchExpressions",
    }
)


def element_segment(field: str, element: Any) -> ListSeg | None:
    """Segment naming ``element`` of the list stored under ``field``; None if positional."""
    keyfn = _KEYED.get(field)
    if keyfn is not None and isinstance(element, dict):
        key = keyfn(element)
        return ListSeg(f"[{key}]") if key is not None else None
    if field in _SETS:
        return ListSeg(f"[{_describe(element)}]")
    return None


def _index(field: str, items: list) -> dict[str, Any] | None:
    """Map segment text to element, or None when the list must be compared by position."""
    out: dict[str, Any] = {}
    for element in items:
        seg = element_segment(field, element)
        if seg is None:
            return None
        text = str(seg)
        n = 1
        while text in out:  # duplicate keys: keep every element, number the repeats
            text = f"{str(seg)[:-1]}#{n}]"
            n += 1
        out[text] = element
    return out


def _walk(path: Path, field: str, old: Any, new: Any, out: list[Change]) -> None:
    if not isinstance(old, (dict, list)) and old == new and type(old) is type(new):
        return
    if isinstance(old, dict) and isinstance(new, dict):
        for key in sorted(old.keys() | new.keys(), key=str):
            child = (*path, str(key))
            if key not in new:
                out.append(Change(child, "removed", old[key], None))
            elif key not in old:
                out.append(Change(child, "added", None, new[key]))
            else:
                _walk(child, str(key), old[key], new[key], out)
    elif isinstance(old, list) and isinstance(new, list):
        left, right = _index(field, old), _index(field, new)
        if left is not None and right is not None:
            for text in sorted(left.keys() | right.keys()):
                child = (*path, ListSeg(text))
                if text not in right:
                    out.append(Change(child, "removed", left[text], None))
                elif text not in left:
                    out.append(Change(child, "added", None, right[text]))
                else:
                    _walk(child, field, left[text], right[text], out)
        else:
            for i in range(max(len(old), len(new))):
                child = (*path, ListSeg(f"[{i}]"))
                if i >= len(new):
                    out.append(Change(child, "removed", old[i], None))
                elif i >= len(old):
                    out.append(Change(child, "added", None, new[i]))
                else:
                    _walk(child, field, old[i], new[i], out)
    else:
        out.append(Change(path, "changed", old, new))


def diff_objects(old: dict, new: dict) -> list[Change]:
    """Return the changes between two (already normalised) objects."""
    out: list[Change] = []
    _walk((), "", old, new, out)
    return out
