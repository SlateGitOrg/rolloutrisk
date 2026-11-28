import copy
from fractions import Fraction

import pytest
from helpers import container, deploy

from rolloutrisk.defaults import normalize
from rolloutrisk.diff import diff_objects
from rolloutrisk.model import ListSeg, render_path
from rolloutrisk.quantity import parse_quantity


def paths(old, new):
    return [(c.op, render_path(c.path)) for c in diff_objects(normalize(old), normalize(new))]


def two_container_deploy():
    obj = deploy()
    obj["spec"]["template"]["spec"]["containers"] = [
        {
            "name": "a",
            "image": "a:1",
            "env": [{"name": "X", "value": "1"}, {"name": "Y", "value": "2"}],
            "ports": [{"containerPort": 80}, {"containerPort": 81, "protocol": "UDP"}],
            "volumeMounts": [
                {"name": "v", "mountPath": "/one", "subPath": "x"},
                {"name": "v", "mountPath": "/two"},
            ],
        },
        {"name": "b", "image": "b:1"},
    ]
    obj["spec"]["template"]["spec"]["volumes"] = [
        {"name": "v", "emptyDir": {}},
        {"name": "w", "emptyDir": {}},
    ]
    return obj


def test_reordering_keyed_lists_is_not_a_change():
    old = two_container_deploy()
    new = copy.deepcopy(old)
    pod = new["spec"]["template"]["spec"]
    pod["containers"].reverse()
    pod["volumes"].reverse()
    for c in pod["containers"]:
        for name in ("env", "ports", "volumeMounts"):
            if name in c:
                c[name].reverse()
    assert paths(old, new) == []


def test_changes_are_addressed_by_list_key():
    old = two_container_deploy()
    new = copy.deepcopy(old)
    new["spec"]["template"]["spec"]["containers"][0]["env"][1]["value"] = "3"
    new["spec"]["template"]["spec"]["containers"][1]["image"] = "b:2"
    assert paths(old, new) == [
        ("changed", "spec.template.spec.containers[name=a].env[name=Y].value"),
        ("changed", "spec.template.spec.containers[name=b].image"),
    ]


def test_port_is_keyed_by_number_and_protocol():
    old = two_container_deploy()
    new = copy.deepcopy(old)
    new["spec"]["template"]["spec"]["containers"][0]["ports"][1]["protocol"] = "TCP"
    assert paths(old, new) == [
        ("added", "spec.template.spec.containers[name=a].ports[containerPort=81/TCP]"),
        ("removed", "spec.template.spec.containers[name=a].ports[containerPort=81/UDP]"),
    ]


def test_added_and_removed_elements_report_the_whole_element():
    old = two_container_deploy()
    new = copy.deepcopy(old)
    del new["spec"]["template"]["spec"]["containers"][1]
    new["spec"]["template"]["spec"]["volumes"].append({"name": "z", "emptyDir": {}})
    assert paths(old, new) == [
        ("removed", "spec.template.spec.containers[name=b]"),
        ("added", "spec.template.spec.volumes[name=z]"),
    ]


def test_same_volume_mounted_twice_keeps_both_mounts_distinct():
    old = two_container_deploy()
    new = copy.deepcopy(old)
    new["spec"]["template"]["spec"]["containers"][0]["volumeMounts"][0]["subPath"] = "y"
    assert paths(old, new) == [
        (
            "changed",
            "spec.template.spec.containers[name=a].volumeMounts[name=v@/one].subPath",
        )
    ]


def test_command_arguments_are_compared_by_position():
    old, new = deploy(), deploy()
    container(old)["args"] = ["--a", "--b"]
    container(new)["args"] = ["--b", "--a", "--c"]
    assert paths(old, new) == [
        ("changed", "spec.template.spec.containers[name=main].args[0]"),
        ("changed", "spec.template.spec.containers[name=main].args[1]"),
        ("added", "spec.template.spec.containers[name=main].args[2]"),
    ]


def test_env_from_is_compared_as_a_set():
    old, new = deploy(), deploy()
    container(old)["envFrom"] = [{"configMapRef": {"name": "a"}}, {"secretRef": {"name": "b"}}]
    container(new)["envFrom"] = [{"secretRef": {"name": "b"}}, {"configMapRef": {"name": "a"}}]
    assert paths(old, new) == []
    container(new)["envFrom"].append({"configMapRef": {"name": "c"}})
    assert paths(old, new) == [
        ("added", "spec.template.spec.containers[name=main].envFrom[configMapRef:c]")
    ]


def test_scalar_type_change_is_a_change():
    old, new = deploy(replicas=1), deploy(replicas=1)
    new["spec"]["replicas"] = True
    assert paths(old, new) == [("changed", "spec.replicas")]


def test_render_path_quotes_keys_with_dots():
    path = ("metadata", "labels", "app.kubernetes.io/name")
    assert render_path(path) == 'metadata.labels["app.kubernetes.io/name"]'
    assert render_path(("spec", ListSeg("[name=a]"), "image")) == "spec[name=a].image"
    assert render_path(("metadata", "annotations", "checksum/config")) == (
        "metadata.annotations.checksum/config"
    )


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("100Gi", Fraction(100 * 2**30)),
        ("1Ti", Fraction(2**40)),
        ("500m", Fraction(1, 2)),
        ("1G", Fraction(10**9)),
        ("1e3", Fraction(1000)),
        ("1.5Gi", Fraction(3 * 2**29)),
        (42, Fraction(42)),
    ],
)
def test_parse_quantity(text, value):
    assert parse_quantity(text) == value


def test_equal_quantities_written_differently():
    assert parse_quantity("1Gi") == parse_quantity("1024Mi")


@pytest.mark.parametrize("bad", ["", "Gi", "10 Gi", "1Xi", True, None])
def test_parse_quantity_rejects_garbage(bad):
    with pytest.raises(ValueError):
        parse_quantity(bad)


def test_long_set_elements_sharing_a_prefix_do_not_depend_on_order():
    from rolloutrisk.diff import diff_objects

    a = {"key": "dedicated-workload-class-gpu-high-memory", "operator": "Exists"}
    b = {"key": "dedicated-workload-class-gpu-high-memory", "operator": "Equal", "value": "x"}
    left = {"spec": {"tolerations": [a, b]}}
    right = {"spec": {"tolerations": [b, a]}}
    assert diff_objects(left, right) == []


def test_explicit_server_defaults_are_not_changes():
    from rolloutrisk.defaults import normalize
    from rolloutrisk.diff import diff_objects

    def dep(extra):
        return {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": "a", "namespace": "n"},
            "spec": {
                "template": {
                    "spec": {
                        **extra,
                        "containers": [{"name": "c", "image": "app:1"}],
                        "volumes": [{"name": "v", "configMap": {"name": "m"}}],
                    }
                }
            },
        }

    explicit = dep(
        {
            "restartPolicy": "Always",
            "dnsPolicy": "ClusterFirst",
            "schedulerName": "default-scheduler",
            "securityContext": {},
        }
    )
    explicit["spec"]["template"]["spec"]["volumes"][0]["configMap"]["defaultMode"] = 420
    explicit["spec"]["template"]["spec"]["containers"][0]["terminationMessagePath"] = (
        "/dev/termination-log"
    )
    assert diff_objects(normalize(dep({})), normalize(explicit)) == []
