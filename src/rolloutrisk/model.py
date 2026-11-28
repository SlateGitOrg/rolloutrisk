"""Shared value types: object keys, effects, findings and path rendering."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum


class ListSeg(str):
    """A path segment that addresses a list element, e.g. ``[name=api]``."""

    __slots__ = ()


Path = tuple[str, ...]

_PLAIN_KEY = re.compile(r"^[A-Za-z0-9_/\-]+$")


def render_path(path: Path) -> str:
    """Render a path tuple as ``spec.template.spec.containers[name=api].image``."""
    out = ""
    for seg in path:
        if isinstance(seg, ListSeg):
            out += str(seg)
        elif _PLAIN_KEY.match(str(seg)):
            out += ("." if out else "") + str(seg)
        else:
            out += f'["{seg}"]'
    return out


class Effect(StrEnum):
    REJECTED_IMMUTABLE = "REJECTED_IMMUTABLE"
    REJECTED_FORBIDDEN = "REJECTED_FORBIDDEN"
    ENDPOINT_LOSS = "ENDPOINT_LOSS"
    STALE_CONFIG = "STALE_CONFIG"
    PENDING_MANUAL_RESTART = "PENDING_MANUAL_RESTART"
    ROLLOUT = "ROLLOUT"
    IN_PLACE = "IN_PLACE"


SEVERITY: dict[Effect, int] = {effect: rank for rank, effect in enumerate(Effect)}

FAIL_CLASSES: dict[str, frozenset[Effect]] = {
    "rejected": frozenset({Effect.REJECTED_IMMUTABLE, Effect.REJECTED_FORBIDDEN}),
    "stale": frozenset({Effect.STALE_CONFIG, Effect.PENDING_MANUAL_RESTART, Effect.ENDPOINT_LOSS}),
}


@dataclass(frozen=True)
class ObjectKey:
    api_version: str
    kind: str
    namespace: str
    name: str

    @property
    def sort_key(self) -> tuple[str, str, str, str]:
        return (self.kind, self.namespace, self.name, self.api_version)

    @property
    def label(self) -> str:
        where = f"{self.namespace}/{self.name}" if self.namespace else self.name
        return f"{self.kind} {where}"


@dataclass(frozen=True)
class ConsumerEffect:
    """What a changed ConfigMap or Secret does to one workload that reads it."""

    workload: ObjectKey
    mode: str
    effect: Effect
    detail: str


@dataclass(frozen=True)
class Finding:
    effect: Effect
    key: ObjectKey
    path: Path
    detail: str
    rule: str
    consumers: tuple[ConsumerEffect, ...] = field(default=())

    @property
    def path_text(self) -> str:
        return render_path(self.path)

    @property
    def sort_key(self) -> tuple:
        return (SEVERITY[self.effect], *self.key.sort_key, self.path_text, self.rule)
