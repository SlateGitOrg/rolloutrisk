"""Render an analysis as a Markdown pull-request comment or JSON, and pick the exit code."""

from __future__ import annotations

import json
from collections import Counter

from .engine import Analysis
from .model import FAIL_CLASSES, Effect, Finding, ObjectKey


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _key_json(key: ObjectKey) -> dict:
    return {
        "apiVersion": key.api_version,
        "kind": key.kind,
        "namespace": key.namespace,
        "name": key.name,
    }


def _finding_json(finding: Finding) -> dict:
    out: dict = {
        "code": finding.effect.value,
        "object": _key_json(finding.key),
        "path": finding.path_text,
        "effect": finding.detail,
        "rule": finding.rule,
    }
    if finding.consumers:
        out["consumers"] = [
            {
                "workload": _key_json(c.workload),
                "mode": c.mode,
                "code": c.effect.value,
                "effect": c.detail,
            }
            for c in finding.consumers
        ]
    return out


def to_json(analysis: Analysis) -> str:
    counts = Counter(f.effect.value for f in analysis.findings)
    doc = {
        "summary": {
            "findings": len(analysis.findings),
            "byCode": {
                effect.value: counts[effect.value] for effect in Effect if counts[effect.value]
            },
            "added": len(analysis.added),
            "removed": len(analysis.removed),
        },
        "findings": [_finding_json(f) for f in analysis.findings],
        "rollouts": [
            {"object": _key_json(p.key), "description": p.description, **p.detail}
            for p in analysis.plans
        ],
        "added": [_key_json(k) for k in analysis.added],
        "removed": [_key_json(k) for k in analysis.removed],
    }
    return json.dumps(doc, indent=2, sort_keys=True) + "\n"


def to_markdown(analysis: Analysis) -> str:
    lines = ["## Rollout risk report", ""]
    findings = analysis.findings
    if not findings:
        lines.append("No findings: nothing in this release is rejected, stale or restarted.")
    else:
        counts = Counter(f.effect for f in findings)
        summary = ", ".join(f"{counts[e]} `{e.value}`" for e in Effect if counts[e])
        lines += [f"{len(findings)} findings: {summary}.", ""]
        lines += ["| Code | Object | Field path | Effect |", "| --- | --- | --- | --- |"]
        for f in findings:
            lines.append(
                f"| `{f.effect.value}` | {_cell(f.key.label)} | `{_cell(f.path_text)}` "
                f"| {_cell(f.detail)} |"
            )
    if analysis.plans:
        lines += ["", "### Rollout plans", ""]
        for plan in analysis.plans:
            lines.append(f"- {plan.key.label}: {plan.description}")
    with_consumers = [f for f in findings if f.consumers]
    if with_consumers:
        lines += ["", "### Consumers of changed ConfigMaps and Secrets", ""]
        for f in with_consumers:
            lines.append(f"- {f.key.label}, `{f.path_text}`:")
            for c in f.consumers:
                lines.append(f"  - {c.workload.label} ({c.mode}): `{c.effect.value}`, {c.detail}")
    if analysis.added or analysis.removed:
        lines += ["", "### Objects added or removed", ""]
        lines += [f"- added: {k.label}" for k in analysis.added]
        lines += [f"- removed: {k.label}" for k in analysis.removed]
    return "\n".join(lines) + "\n"


def exit_code(analysis: Analysis, fail_on: list[str]) -> int:
    """2 when a finding belongs to one of the ``fail_on`` classes, otherwise 0."""
    blocked: set[Effect] = set()
    for name in fail_on:
        blocked |= FAIL_CLASSES[name]
    return 2 if analysis.effects() & blocked else 0
