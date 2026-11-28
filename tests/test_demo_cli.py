import json
import re
import shutil

import pytest
from conftest import EXAMPLES, GOLDEN

from rolloutrisk.cli import main
from rolloutrisk.engine import analyze
from rolloutrisk.report import exit_code, to_json, to_markdown

PLANTED = [
    (
        "REJECTED_IMMUTABLE",
        "StatefulSet scheduling/scheduler-db",
        "spec.volumeClaimTemplates[name=data].spec.resources.requests.storage",
    ),
    (
        "REJECTED_FORBIDDEN",
        "PersistentVolumeClaim scheduling/reports-pvc",
        "spec.resources.requests.storage",
    ),
    ("ENDPOINT_LOSS", "Service scheduling/billing-api", "spec.selector.tier"),
    ("STALE_CONFIG", "ConfigMap scheduling/notify-config", 'data["gateway.properties"]'),
    (
        "PENDING_MANUAL_RESTART",
        "DaemonSet scheduling/audit-agent",
        "spec.template.spec.containers[name=agent].image",
    ),
    ("ROLLOUT", "Deployment scheduling/appointments-api", "spec.template.metadata.labels.release"),
]


@pytest.fixture(scope="module")
def demo(release41, release42):
    return analyze(release41, release42)


def squash(text: str) -> str:
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    return re.sub(r"\s+", " ", text).strip()


def test_demo_report_contains_exactly_the_planted_findings(demo):
    got = [(f.effect.value, f.key.label, f.path_text) for f in demo.findings]
    assert got == PLANTED


def test_nothing_is_reported_for_portal_web(demo):
    assert not [f for f in demo.findings if f.key.name == "portal-web"]
    assert "portal-web" not in to_markdown(demo)


def test_appointments_api_rolls_in_three_batches_of_surge_three_unavailable_two(demo):
    (plan,) = demo.plans
    assert plan.key.name == "appointments-api"
    assert (plan.detail["maxSurge"], plan.detail["maxUnavailable"]) == (3, 2)
    assert plan.detail["batches"] == [
        {"create": 3, "remove": 5},
        {"create": 5, "remove": 5},
        {"create": 2, "remove": 0},
    ]


def test_notify_config_consumers_and_their_effects(demo):
    finding = next(f for f in demo.findings if f.key.name == "notify-config")
    assert {(c.workload.name, c.mode, c.effect.value) for c in finding.consumers} == {
        ("notifier", "envFrom", "STALE_CONFIG"),
        ("reminders", "volume", "IN_PLACE"),
        ("sms-gateway", "subPath", "STALE_CONFIG"),
    }


def test_findings_are_sorted_by_severity_then_object(demo):
    ranks = [f.effect for f in demo.findings]
    assert [e.value for e in ranks] == [p[0] for p in PLANTED]


def test_markdown_matches_the_golden_file(demo):
    assert to_markdown(demo) == (GOLDEN / "release-41-to-42.md").read_text()


def test_json_output_is_stable_and_complete(demo):
    doc = json.loads(to_json(demo))
    assert doc["summary"]["findings"] == 6
    assert doc["summary"]["byCode"]["STALE_CONFIG"] == 1
    assert doc["findings"][0]["object"] == {
        "apiVersion": "apps/v1",
        "kind": "StatefulSet",
        "namespace": "scheduling",
        "name": "scheduler-db",
    }
    assert doc["rollouts"][0]["batches"][0] == {"create": 3, "remove": 5}
    assert [o["name"] for o in doc["added"]] == ["holiday-calendar", "schema-migrate-42"]
    assert to_json(demo) == to_json(demo)


def test_fail_on_rejected_exits_two_and_clean_run_exits_zero(capsys):
    old, new = str(EXAMPLES / "release-41"), str(EXAMPLES / "release-42")
    assert main(["diff", old, new, "--fail-on", "rejected"]) == 2
    capsys.readouterr()
    assert main(["diff", old, new]) == 0


def test_exit_code_is_zero_once_the_rejected_objects_are_reverted(tmp_path, capsys):
    reverted = tmp_path / "release-42"
    shutil.copytree(EXAMPLES / "release-42", reverted)
    for name in ("scheduler-db.yaml", "reports-pvc.yaml"):
        shutil.copy(EXAMPLES / "release-41" / name, reverted / name)
    old = str(EXAMPLES / "release-41")
    assert main(["diff", old, str(reverted), "--fail-on", "rejected"]) == 0
    capsys.readouterr()
    assert main(["diff", old, str(reverted), "--fail-on", "stale"]) == 2


def test_fail_on_stale_covers_stale_config_endpoint_loss_and_pending(demo):
    assert exit_code(demo, ["stale"]) == 2
    assert exit_code(demo, []) == 0


def test_cli_prints_markdown_and_json(capsys):
    old, new = str(EXAMPLES / "release-41"), str(EXAMPLES / "release-42")
    main(["diff", old, new])
    assert squash(capsys.readouterr().out).startswith("## Rollout risk report 6 findings:")
    main(["diff", old, new, "--format", "json"])
    assert json.loads(capsys.readouterr().out)["summary"]["findings"] == 6


def test_cli_reports_a_load_error_with_exit_code_one(tmp_path, capsys):
    assert main(["diff", str(tmp_path / "nope"), str(tmp_path)]) == 1
    assert "not a directory" in capsys.readouterr().err


def test_identical_releases_produce_a_clean_report(release41):
    report = to_markdown(analyze(release41, release41))
    assert "No findings" in report
