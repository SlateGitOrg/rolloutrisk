import pytest
from helpers import configmap, container, daemonset, deploy, statefulset

from rolloutrisk.load import Release
from rolloutrisk.model import ObjectKey
from rolloutrisk.refs import ReferenceGraph, references
from rolloutrisk.rollout import (
    RolloutError,
    plan_daemonset,
    plan_deployment,
    plan_statefulset,
    readiness_seconds,
    resolve_int_or_percent,
    validate_strategy,
)


def rolling(surge, unavailable, replicas):
    return deploy(
        replicas=replicas,
        strategy={
            "type": "RollingUpdate",
            "rollingUpdate": {"maxSurge": surge, "maxUnavailable": unavailable},
        },
    )


def test_ten_replicas_at_default_percentages_surge_three_unavailable_two():
    plan = plan_deployment(deploy(replicas=10))
    assert (plan.max_surge, plan.max_unavailable) == (3, 2)
    assert [(b.create, b.remove) for b in plan.batches] == [(3, 5), (5, 5), (2, 0)]


def test_both_zero_is_a_validation_error():
    with pytest.raises(RolloutError, match="cannot both be 0"):
        plan_deployment(rolling(0, 0, 4))
    with pytest.raises(RolloutError):
        validate_strategy(rolling("0%", "0", 4))


def test_percentages_that_round_to_zero_are_valid_and_bump_unavailable_to_one():
    validate_strategy(rolling(0, "25%", 3))
    validate_strategy(rolling("0%", "10%", 4))
    plan = plan_deployment(rolling(0, "25%", 3))
    assert (plan.max_surge, plan.max_unavailable) == (0, 1)
    assert [(b.create, b.remove) for b in plan.batches] == [(0, 1), (1, 1), (1, 1), (1, 0)]


def test_four_replicas_surge_one_unavailable_zero_take_four_batches():
    plan = plan_deployment(rolling(1, 0, 4))
    assert len(plan.batches) == 4
    assert all(b.create == 1 and b.remove == 1 for b in plan.batches)


def test_surge_zero_with_unavailable_replaces_in_place():
    plan = plan_deployment(rolling(0, 2, 6))
    assert [(b.create, b.remove) for b in plan.batches] == [(0, 2), (2, 2), (2, 2), (2, 0)]


@pytest.mark.parametrize(
    ("value", "total", "up", "expected"),
    [("25%", 10, True, 3), ("25%", 10, False, 2), ("25%", 1, True, 1), ("25%", 1, False, 0)],
)
def test_percentages_round_up_for_surge_and_down_for_unavailable(value, total, up, expected):
    assert resolve_int_or_percent(value, total, round_up=up) == expected


@pytest.mark.parametrize("bad", [-1, "-5%", "x%", "abc", True, 1.5])
def test_invalid_surge_values(bad):
    with pytest.raises(RolloutError):
        resolve_int_or_percent(bad, 10, round_up=True)


def test_recreate_means_downtime_and_one_batch():
    plan = plan_deployment(deploy(replicas=4, strategy={"type": "Recreate"}))
    assert len(plan.batches) == 1
    assert "downtime" in plan.describe()


def test_duration_uses_readiness_probe_and_min_ready_seconds():
    dep = deploy(replicas=4, minReadySeconds=10)
    container(dep)["readinessProbe"] = {"initialDelaySeconds": 20, "periodSeconds": 5}
    assert readiness_seconds(dep) == 25
    plan = plan_deployment(dep)
    assert plan.seconds_per_batch == 35
    assert plan.total_seconds == 35 * len(plan.batches)


def test_statefulset_partition_three_on_five_replicas_restarts_ordinals_four_and_three():
    sts = statefulset(replicas=5, updateStrategy={"rollingUpdate": {"partition": 3}})
    plan = plan_statefulset(sts)
    assert plan.ordinals == (4, 3)
    assert "ordinals 4, 3" in plan.describe()


def test_statefulset_defaults_to_all_ordinals_and_partition_above_replicas_to_none():
    assert plan_statefulset(statefulset(replicas=3)).ordinals == (2, 1, 0)
    held = statefulset(replicas=3, updateStrategy={"rollingUpdate": {"partition": 3}})
    assert plan_statefulset(held).ordinals == ()


def test_daemonset_plan_mentions_nodes():
    ds = daemonset(updateStrategy={"rollingUpdate": {"maxUnavailable": 2}})
    assert plan_daemonset(ds).max_unavailable == "2"


def workload_with(**pod):
    dep = deploy()
    dep["spec"]["template"]["spec"].update(pod)
    return dep


def test_env_and_envfrom_references():
    dep = deploy()
    container(dep)["env"] = [
        {"name": "A", "valueFrom": {"configMapKeyRef": {"name": "cfg", "key": "A"}}},
        {"name": "B", "valueFrom": {"secretKeyRef": {"name": "sec", "key": "B"}}},
        {"name": "C", "value": "plain"},
    ]
    container(dep)["envFrom"] = [{"configMapRef": {"name": "all"}}, {"secretRef": {"name": "s2"}}]
    refs = {(r.kind, r.name, r.mode, r.keys) for r in references(dep)}
    assert refs == {
        ("ConfigMap", "cfg", "env", frozenset({"A"})),
        ("Secret", "sec", "env", frozenset({"B"})),
        ("ConfigMap", "all", "envFrom", None),
        ("Secret", "s2", "envFrom", None),
    }


def test_volume_and_subpath_references():
    dep = workload_with(
        volumes=[
            {"name": "plain", "configMap": {"name": "cfg"}},
            {"name": "sub", "configMap": {"name": "cfg"}},
            {"name": "keys", "secret": {"secretName": "sec", "items": [{"key": "k", "path": "p"}]}},
            {"name": "unused", "configMap": {"name": "idle"}},
        ]
    )
    container(dep)["volumeMounts"] = [
        {"name": "plain", "mountPath": "/a"},
        {"name": "sub", "mountPath": "/b", "subPath": "app.conf"},
        {"name": "keys", "mountPath": "/c", "subPath": "p"},
    ]
    refs = {(r.kind, r.name, r.mode, r.keys) for r in references(dep)}
    assert refs == {
        ("ConfigMap", "cfg", "volume", None),
        ("ConfigMap", "cfg", "subPath", frozenset({"app.conf"})),
        ("Secret", "sec", "subPath", frozenset({"k"})),
        ("ConfigMap", "idle", "volume", None),
    }


def test_projected_volume_sources_are_references():
    dep = workload_with(
        volumes=[
            {
                "name": "p",
                "projected": {
                    "sources": [
                        {"configMap": {"name": "cfg", "items": [{"key": "a", "path": "a"}]}},
                        {"secret": {"name": "sec"}},
                    ]
                },
            }
        ]
    )
    container(dep)["volumeMounts"] = [{"name": "p", "mountPath": "/p"}]
    refs = {(r.kind, r.name, r.mode, r.keys) for r in references(dep)}
    assert refs == {
        ("ConfigMap", "cfg", "volume", frozenset({"a"})),
        ("Secret", "sec", "volume", None),
    }


def test_reads_is_key_specific():
    dep = deploy()
    container(dep)["env"] = [
        {"name": "A", "valueFrom": {"configMapKeyRef": {"name": "cfg", "key": "A"}}}
    ]
    (ref,) = references(dep)
    assert ref.reads({"A"}) and not ref.reads({"B"}) and ref.reads(None)


def test_graph_finds_consumers_by_namespace_and_name():
    reader = deploy("reader")
    container(reader)["envFrom"] = [{"configMapRef": {"name": "cfg"}}]
    other = deploy("other")
    other["metadata"]["namespace"] = "elsewhere"
    container(other)["envFrom"] = [{"configMapRef": {"name": "cfg"}}]
    objs = {}
    for obj in (reader, other, configmap("cfg")):
        key = ObjectKey(
            obj["apiVersion"], obj["kind"], obj["metadata"]["namespace"], obj["metadata"]["name"]
        )
        objs[key] = obj
    graph = ReferenceGraph(Release(objs))
    found = graph.consumers_of("ConfigMap", "scheduling", "cfg")
    assert [c.workload.name for c in found] == ["reader"]
    assert graph.consumers_of("ConfigMap", "scheduling", "missing") == []
