"""Analyse two releases: default, diff, classify, propagate and plan."""

from __future__ import annotations

from dataclasses import dataclass

from .defaults import TEMPLATE_PATHS, normalize
from .diff import Change, diff_objects
from .load import Release, compare_releases
from .model import Effect, Finding, ObjectKey, Path
from .refs import ReferenceGraph
from .rollout import (
    RolloutError,
    plan_daemonset,
    plan_deployment,
    plan_statefulset,
    validate_strategy,
)
from .rules import (
    RULES_BY_ID,
    Context,
    WorkloadState,
    classify,
    endpoint_problems,
    template_effect,
)


@dataclass(frozen=True)
class RolloutPlan:
    key: ObjectKey
    effect: Effect
    description: str
    detail: dict


@dataclass(frozen=True)
class Analysis:
    findings: tuple[Finding, ...]
    plans: tuple[RolloutPlan, ...]
    added: tuple[ObjectKey, ...]
    removed: tuple[ObjectKey, ...]

    def effects(self) -> set[Effect]:
        return {f.effect for f in self.findings}


def _normalized(release: Release) -> Release:
    return Release({key: normalize(obj) for key, obj in release.objects.items()})


def _touches_template(kind: str, changes: list[Change]) -> bool:
    prefix = TEMPLATE_PATHS.get(kind)
    return prefix is not None and any(c.path[: len(prefix)] == prefix for c in changes)


def _plan(key: ObjectKey, effect: Effect, obj: dict) -> tuple[RolloutPlan | None, bool]:
    """Rollout plan for a template change, and whether any running pod is replaced."""
    if effect is not Effect.ROLLOUT:
        return None, False
    if key.kind == "Deployment":
        try:
            plan = plan_deployment(obj)
        except RolloutError:
            return None, False
        detail = {
            "replicas": plan.replicas,
            "strategy": plan.strategy,
            "maxSurge": plan.max_surge,
            "maxUnavailable": plan.max_unavailable,
            "batches": [{"create": b.create, "remove": b.remove} for b in plan.batches],
            "estimatedSeconds": plan.total_seconds,
        }
        return RolloutPlan(key, effect, plan.describe(), detail), plan.replicas > 0
    if key.kind == "StatefulSet":
        sts = plan_statefulset(obj)
        detail = {
            "replicas": sts.replicas,
            "partition": sts.partition,
            "ordinals": list(sts.ordinals),
            "estimatedSeconds": sts.total_seconds,
        }
        return RolloutPlan(key, effect, sts.describe(), detail), bool(sts.ordinals)
    ds = plan_daemonset(obj)
    detail = {"maxUnavailable": ds.max_unavailable, "secondsPerNode": ds.seconds_per_pod}
    return RolloutPlan(key, effect, ds.describe(), detail), True


def _strategy_finding(key: ObjectKey, obj: dict) -> Finding | None:
    """A forbidden-strategy finding for a Deployment the API server would reject."""
    if key.kind != "Deployment":
        return None
    try:
        validate_strategy(obj)
    except RolloutError as exc:
        rule = RULES_BY_ID["deployment-strategy-invalid"]
        path: Path = ("spec", "strategy", "rollingUpdate")
        return Finding(rule.effect, key, path, str(exc), rule.id)
    return None


def analyze(old_release: Release, new_release: Release) -> Analysis:
    """Predict what applying ``new_release`` over ``old_release`` will do."""
    old, new = _normalized(old_release), _normalized(new_release)
    added, removed, common = compare_releases(old, new)
    graph = ReferenceGraph(new)

    changes: dict[ObjectKey, list[Change]] = {}
    states: dict[ObjectKey, WorkloadState] = {}
    plans: dict[ObjectKey, RolloutPlan] = {}
    for key in common:
        found = diff_objects(old.objects[key], new.objects[key])
        if not found:
            continue
        changes[key] = found
        if _touches_template(key.kind, found):
            effect = template_effect(key.kind, new.objects[key])
            plan, restarts = _plan(key, effect, new.objects[key]) if effect else (None, False)
            states[key] = WorkloadState(effect, restarts)
            if plan is not None:
                plans[key] = plan

    findings: list[Finding] = []
    for key, found in changes.items():
        for change in found:
            ctx = Context(key, change, old.objects[key], new.objects[key], old, new, graph, states)
            rule, outcome = classify(ctx)
            findings.append(
                Finding(
                    outcome.effect, key, change.path, outcome.detail, rule.id, outcome.consumers
                )
            )
        invalid = _strategy_finding(key, new.objects[key])
        if invalid is not None:
            findings.append(invalid)
            plans.pop(key, None)
    for key in sorted(added, key=lambda k: k.sort_key):
        invalid = _strategy_finding(key, new.objects[key])
        if invalid is not None:
            findings.append(invalid)

    findings.extend(_endpoint_regressions(old, new, findings))
    findings.sort(key=lambda f: f.sort_key)
    shown = [plans[k] for k in sorted(plans, key=lambda k: k.sort_key)]
    return Analysis(tuple(findings), tuple(shown), tuple(added), tuple(removed))


def _problem_id(path: Path) -> tuple:
    return ("selector",) if path[:2] == ("spec", "selector") else ("port", path[2])


def _endpoint_regressions(old: Release, new: Release, findings: list[Finding]) -> list[Finding]:
    """Services with no working endpoints, by a workload change or because they are new."""
    reported = {(f.key, _problem_id(f.path)) for f in findings if f.effect is Effect.ENDPOINT_LOSS}
    rule = RULES_BY_ID["service-endpoints"]
    out: list[Finding] = []
    for key, service in new.of_kind("Service"):
        before_obj = old.get(key)
        before = (
            {_problem_id(p) for p, _ in endpoint_problems(before_obj, key.namespace, old)}
            if before_obj is not None
            else set()
        )
        for path, text in endpoint_problems(service, key.namespace, new):
            ident = _problem_id(path)
            if ident in before or (key, ident) in reported:
                continue
            # An added Service has no earlier state, so no workload change caused this.
            detail = text if before_obj is None else f"{text}; caused by workload changes"
            out.append(Finding(Effect.ENDPOINT_LOSS, key, path, detail, rule.id))
    return out
