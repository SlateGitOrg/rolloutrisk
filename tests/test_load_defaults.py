import textwrap

import pytest
from helpers import deploy

from rolloutrisk.defaults import apply_defaults, default_pull_policy, normalize
from rolloutrisk.load import LoadError, compare_releases, load_release
from rolloutrisk.model import ObjectKey


def write(tmp_path, name, text):
    (tmp_path / name).write_text(textwrap.dedent(text))


def test_demo_release_is_indexed_by_kind_namespace_and_name(release41):
    assert len(release41.objects) == 30
    key = ObjectKey("apps/v1", "StatefulSet", "scheduling", "scheduler-db")
    assert release41.get(key)["spec"]["replicas"] == 3
    assert ObjectKey("storage.k8s.io/v1", "StorageClass", "", "fast-ssd") in release41.objects


def test_namespace_defaults_and_cluster_scoped_kinds(tmp_path):
    write(
        tmp_path,
        "a.yaml",
        """
        apiVersion: v1
        kind: ConfigMap
        metadata: {name: plain}
        ---
        apiVersion: v1
        kind: Namespace
        metadata: {name: team, namespace: ignored}
        """,
    )
    keys = {k.label for k in load_release(tmp_path).objects}
    assert keys == {"ConfigMap default/plain", "Namespace team"}


def test_added_and_removed_objects_between_demo_releases(release41, release42):
    added, removed, common = compare_releases(release41, release42)
    assert [k.label for k in added] == [
        "ConfigMap scheduling/holiday-calendar",
        "Job scheduling/schema-migrate-42",
    ]
    assert [k.label for k in removed] == ["Job scheduling/schema-migrate-41"]
    assert len(common) == 29


def test_list_documents_are_expanded(tmp_path):
    write(
        tmp_path,
        "l.yaml",
        """
        apiVersion: v1
        kind: List
        items:
          - {apiVersion: v1, kind: ConfigMap, metadata: {name: a}}
          - {apiVersion: v1, kind: ConfigMap, metadata: {name: b}}
        """,
    )
    assert len(load_release(tmp_path).objects) == 2


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("apiVersion: v1\nkind: ConfigMap\nmetadata: {}\n", "without metadata.name"),
        ("kind: ConfigMap\nmetadata: {name: a}\n", "without apiVersion"),
        ("- just\n- a list\n", "not a mapping"),
        ("a: [unclosed\n", "invalid YAML"),
    ],
)
def test_invalid_manifests_are_reported_with_the_file(tmp_path, text, message):
    write(tmp_path, "bad.yaml", text)
    with pytest.raises(LoadError, match=message):
        load_release(tmp_path)


def test_duplicate_objects_and_missing_directory_are_errors(tmp_path):
    doc = "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: a}\n"
    write(tmp_path, "one.yaml", doc)
    write(tmp_path, "two.yml", doc)
    with pytest.raises(LoadError, match="duplicate object ConfigMap default/a"):
        load_release(tmp_path)
    with pytest.raises(LoadError, match="not a directory"):
        load_release(tmp_path / "missing")


@pytest.mark.parametrize(
    ("image", "policy"),
    [
        ("app", "Always"),
        ("app:latest", "Always"),
        ("app:1.4.2", "IfNotPresent"),
        ("registry.example.com:5000/team/app", "Always"),
        ("registry.example.com:5000/team/app:2", "IfNotPresent"),
        ("app@sha256:" + "ab" * 32, "IfNotPresent"),
    ],
)
def test_default_pull_policy(image, policy):
    assert default_pull_policy(image) == policy


def test_deployment_defaults():
    spec = apply_defaults(deploy(replicas=10))["spec"]
    assert spec["strategy"] == {
        "type": "RollingUpdate",
        "rollingUpdate": {"maxSurge": "25%", "maxUnavailable": "25%"},
    }
    assert spec["revisionHistoryLimit"] == 10
    assert spec["progressDeadlineSeconds"] == 600
    pod = spec["template"]["spec"]
    assert pod["terminationGracePeriodSeconds"] == 30
    assert pod["containers"][0]["imagePullPolicy"] == "IfNotPresent"


def test_recreate_strategy_gets_no_rolling_update_block():
    out = apply_defaults(deploy(strategy={"type": "Recreate"}))
    assert out["spec"]["strategy"] == {"type": "Recreate"}


def test_container_port_protocol_and_replica_defaults():
    obj = deploy()
    del obj["spec"]["replicas"]
    obj["spec"]["template"]["spec"]["containers"][0]["ports"] = [{"containerPort": 80}]
    out = apply_defaults(obj)
    assert out["spec"]["replicas"] == 1
    assert out["spec"]["template"]["spec"]["containers"][0]["ports"][0]["protocol"] == "TCP"


def test_statefulset_service_and_pvc_defaults():
    sts = {
        "apiVersion": "apps/v1",
        "kind": "StatefulSet",
        "metadata": {"name": "db"},
        "spec": {"volumeClaimTemplates": [{"metadata": {"name": "d"}, "spec": {}}]},
    }
    spec = apply_defaults(sts)["spec"]
    assert spec["podManagementPolicy"] == "OrderedReady"
    assert spec["updateStrategy"] == {"type": "RollingUpdate", "rollingUpdate": {"partition": 0}}
    assert spec["volumeClaimTemplates"][0]["spec"]["volumeMode"] == "Filesystem"
    svc = {
        "kind": "Service",
        "metadata": {"name": "s"},
        "spec": {"ports": [{"port": 80}]},
    }
    out = apply_defaults(svc)["spec"]
    assert out["sessionAffinity"] == "None"
    assert out["type"] == "ClusterIP"
    assert out["ports"][0] == {"port": 80, "protocol": "TCP", "targetPort": 80}


def test_defaults_are_idempotent_and_leave_the_input_alone():
    original = deploy()
    once = apply_defaults(original)
    assert apply_defaults(once) == once
    assert "strategy" not in original["spec"]


def test_server_owned_fields_are_stripped():
    obj = deploy()
    obj["status"] = {"readyReplicas": 3}
    obj["metadata"]["resourceVersion"] = "7"
    obj["metadata"]["annotations"] = {"kubectl.kubernetes.io/last-applied-configuration": "{}"}
    out = normalize(obj)
    assert "status" not in out
    assert "resourceVersion" not in out["metadata"]
    assert "annotations" not in out["metadata"]
