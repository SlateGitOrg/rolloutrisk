import pytest
from helpers import (
    codes,
    configmap,
    container,
    daemonset,
    deploy,
    edit,
    one_object,
    pvc,
    run,
    service,
    statefulset,
    storage_class,
    summary,
)

from rolloutrisk.rules import CATALOGUE, RULES_BY_ID

# ------------------------------------------------------------------ defaulting


def test_explicit_default_strategy_is_not_a_change():
    old = deploy(replicas=10)
    new = edit(
        old,
        lambda o: o["spec"].update(
            strategy={"rollingUpdate": {"maxSurge": "25%", "maxUnavailable": "25%"}}
        ),
    )
    assert run([old], [new]).findings == ()


def test_explicit_if_not_present_on_a_tagged_image_is_not_a_change():
    old = deploy(image="app:1.4.2")
    analysis = one_object(old, lambda o: container(o).update(imagePullPolicy="IfNotPresent"))
    assert analysis.findings == ()


def test_explicit_if_not_present_on_latest_is_a_rollout():
    old = deploy(image="app:latest")
    analysis = one_object(old, lambda o: container(o).update(imagePullPolicy="IfNotPresent"))
    assert summary(analysis) == [
        (
            "ROLLOUT",
            "Deployment scheduling/web",
            "spec.template.spec.containers[name=main].imagePullPolicy",
        )
    ]


def test_untagged_image_defaults_to_always():
    old = deploy(image="app")
    assert one_object(old, lambda o: container(o).update(imagePullPolicy="Always")).findings == ()


def test_reordering_containers_env_and_ports_is_not_a_finding():
    old = deploy()
    pod = old["spec"]["template"]["spec"]
    pod["containers"] = [
        {
            "name": "a",
            "image": "a:1",
            "env": [{"name": "X", "value": "1"}, {"name": "Y"}],
            "ports": [{"containerPort": 1}, {"containerPort": 2}],
        },
        {"name": "b", "image": "b:1"},
    ]

    def reorder(o):
        p = o["spec"]["template"]["spec"]
        p["containers"].reverse()
        for c in p["containers"]:
            for name in ("env", "ports"):
                c.get(name, []).reverse()

    assert one_object(old, reorder).findings == ()


# --------------------------------------------------------- workload field effects


def test_pod_template_change_is_a_rollout_with_a_plan():
    old = deploy(replicas=10)
    analysis = one_object(old, lambda o: container(o).update(image="app:2.0"))
    assert codes(analysis) == ["ROLLOUT"]
    assert analysis.plans[0].detail["batches"] == [
        {"create": 3, "remove": 5},
        {"create": 5, "remove": 5},
        {"create": 2, "remove": 0},
    ]


def test_replica_and_strategy_changes_apply_in_place():
    old = deploy(replicas=4)
    analysis = one_object(old, lambda o: o["spec"].update(replicas=6, paused=True))
    assert codes(analysis) == ["IN_PLACE", "IN_PLACE"]
    assert analysis.plans == ()


def test_deployment_selector_change_is_rejected():
    analysis = one_object(deploy(), lambda o: o["spec"]["selector"]["matchLabels"].update(x="y"))
    assert summary(analysis) == [
        ("REJECTED_IMMUTABLE", "Deployment scheduling/web", "spec.selector.matchLabels.x")
    ]


def test_both_zero_strategy_is_rejected_as_forbidden():
    old = deploy(strategy={"rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0}})
    analysis = one_object(old, lambda o: o["spec"]["strategy"]["rollingUpdate"].update(maxSurge=0))
    assert sorted(codes(analysis)) == ["IN_PLACE", "REJECTED_FORBIDDEN"]


def test_statefulset_pod_management_policy_is_immutable():
    analysis = one_object(statefulset(), lambda o: o["spec"].update(podManagementPolicy="Parallel"))
    assert codes(analysis) == ["REJECTED_IMMUTABLE"]


def test_statefulset_update_strategy_and_mutable_fields_are_in_place():
    old = statefulset()
    analysis = one_object(
        old,
        lambda o: o["spec"].update(
            updateStrategy={"type": "OnDelete"}, replicas=7, minReadySeconds=5
        ),
    )
    assert set(codes(analysis)) == {"IN_PLACE"}


def test_statefulset_template_change_with_partition_restarts_two_ordinals():
    old = statefulset(replicas=5, updateStrategy={"rollingUpdate": {"partition": 3}})
    analysis = one_object(old, lambda o: container(o).update(image="app:2.0"))
    assert codes(analysis) == ["ROLLOUT"]
    assert analysis.plans[0].detail["ordinals"] == [4, 3]


def test_statefulset_claim_template_change_is_rejected():
    old = statefulset()
    old["spec"]["volumeClaimTemplates"] = [
        {"metadata": {"name": "d"}, "spec": {"resources": {"requests": {"storage": "1Gi"}}}}
    ]
    analysis = one_object(
        old,
        lambda o: o["spec"]["volumeClaimTemplates"][0]["spec"]["resources"]["requests"].update(
            storage="2Gi"
        ),
    )
    assert codes(analysis) == ["REJECTED_IMMUTABLE"]


def test_daemonset_on_delete_template_change_waits_for_a_manual_restart():
    old = daemonset(updateStrategy={"type": "OnDelete"})
    analysis = one_object(old, lambda o: container(o).update(image="app:2.0"))
    assert codes(analysis) == ["PENDING_MANUAL_RESTART"]
    assert analysis.plans == ()


def test_daemonset_rolling_template_change_is_a_rollout():
    analysis = one_object(daemonset(), lambda o: container(o).update(image="app:2.0"))
    assert codes(analysis) == ["ROLLOUT"]


def test_job_selector_and_template_are_immutable_but_parallelism_is_not():
    job = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": "j", "namespace": "scheduling"},
        "spec": {
            "parallelism": 1,
            "template": {
                "spec": {"restartPolicy": "Never", "containers": [{"name": "c", "image": "x:1"}]}
            },
        },
    }
    assert codes(
        one_object(
            job, lambda o: o["spec"]["template"]["spec"]["containers"][0].update(image="x:2")
        )
    ) == ["REJECTED_IMMUTABLE"]
    assert codes(
        one_object(job, lambda o: o["spec"].update(selector={"matchLabels": {"a": "b"}}))
    ) == ["REJECTED_IMMUTABLE"]
    assert codes(one_object(job, lambda o: o["spec"].update(parallelism=2))) == ["IN_PLACE"]


# ----------------------------------------------------------------- Services, PVCs


def test_explicit_cluster_ip_change_is_rejected():
    old = service(clusterIP="10.0.0.1")
    assert codes(one_object(old, lambda o: o["spec"].update(clusterIP="10.0.0.2"))) == [
        "REJECTED_IMMUTABLE"
    ]
    assert codes(one_object(old, lambda o: o["spec"].pop("clusterIP"))) == ["IN_PLACE"]


def test_service_selector_matching_no_pod_template_loses_endpoints():
    workload = deploy("web")
    analysis = one_object(
        service("web"), lambda o: o["spec"]["selector"].update(app="ghost"), workload
    )
    assert summary(analysis) == [("ENDPOINT_LOSS", "Service scheduling/web", "spec.selector.app")]


def test_service_selector_that_still_matches_is_in_place():
    workload = deploy("web")
    workload["spec"]["template"]["metadata"]["labels"]["tier"] = "x"
    old = service("web", selector={"app": "web", "tier": "x"})
    analysis = one_object(old, lambda o: o["spec"]["selector"].pop("tier"), workload)
    assert codes(analysis) == ["IN_PLACE"]


def test_named_target_port_no_container_declares_loses_endpoints():
    workload = deploy("web")
    container(workload)["ports"] = [{"name": "http", "containerPort": 80}]
    analysis = one_object(
        service("web"), lambda o: o["spec"]["ports"][0].update(targetPort="metrics"), workload
    )
    assert summary(analysis) == [
        ("ENDPOINT_LOSS", "Service scheduling/web", "spec.ports[name=http].targetPort")
    ]


def test_workload_change_that_orphans_a_service_is_reported_on_the_service():
    old_workload = deploy("web")
    old_workload["spec"]["template"]["metadata"]["labels"]["tier"] = "x"
    new_workload = edit(
        old_workload, lambda o: o["spec"]["template"]["metadata"]["labels"].pop("tier")
    )
    svc = service("web", selector={"app": "web", "tier": "x"})
    analysis = run([old_workload, svc], [new_workload, svc])
    assert summary(analysis) == [
        ("ENDPOINT_LOSS", "Service scheduling/web", "spec.selector"),
        ("ROLLOUT", "Deployment scheduling/web", "spec.template.metadata.labels.tier"),
    ]


def test_a_service_that_was_already_broken_is_not_blamed_on_the_release():
    broken = service("web", selector={"app": "ghost"})
    analysis = run(
        [deploy("web"), broken],
        [edit(deploy("web"), lambda o: container(o).update(image="app:2")), broken],
    )
    assert codes(analysis) == ["ROLLOUT"]


def test_pvc_growth_needs_a_storage_class_that_allows_expansion():
    fast, slow = storage_class("fast", True), storage_class("slow", False)
    grow = lambda o: o["spec"]["resources"]["requests"].update(storage="20Gi")  # noqa: E731
    ok = one_object(pvc(klass="fast"), grow, fast, slow)
    assert summary(ok) == [
        ("IN_PLACE", "PersistentVolumeClaim scheduling/data", "spec.resources.requests.storage")
    ]
    bad = one_object(pvc(klass="slow"), grow, fast, slow)
    assert codes(bad) == ["REJECTED_FORBIDDEN"]
    assert "slow" in bad.findings[0].detail


def test_pvc_without_a_class_uses_the_default_class():
    default = storage_class(
        "std",
        False,
        metadata={"annotations": {"storageclass.kubernetes.io/is-default-class": "true"}},
    )
    analysis = one_object(
        pvc(klass=None),
        lambda o: o["spec"]["resources"]["requests"].update(storage="20Gi"),
        default,
    )
    assert codes(analysis) == ["REJECTED_FORBIDDEN"]


def test_pvc_shrink_is_forbidden_even_with_expansion():
    analysis = one_object(
        pvc(storage="20Gi"),
        lambda o: o["spec"]["resources"]["requests"].update(storage="10Gi"),
        storage_class("fast", True),
    )
    assert codes(analysis) == ["REJECTED_FORBIDDEN"]


def test_pvc_unit_rewrite_is_not_a_shrink_or_growth():
    analysis = one_object(
        pvc(storage="1Gi"), lambda o: o["spec"]["resources"]["requests"].update(storage="1024Mi")
    )
    assert codes(analysis) == ["IN_PLACE"]


def test_pvc_other_fields_are_immutable():
    analysis = one_object(pvc(), lambda o: o["spec"].update(storageClassName="other"))
    assert codes(analysis) == ["REJECTED_IMMUTABLE"]


# --------------------------------------------------- ConfigMaps, Secrets, propagation


def consumer(name, mode, cm="cfg", key="A"):
    dep = deploy(name)
    c = container(dep)
    pod = dep["spec"]["template"]["spec"]
    if mode == "envFrom":
        c["envFrom"] = [{"configMapRef": {"name": cm}}]
    elif mode == "env":
        c["env"] = [{"name": "A", "valueFrom": {"configMapKeyRef": {"name": cm, "key": key}}}]
    else:
        pod["volumes"] = [{"name": "v", "configMap": {"name": cm}}]
        mount = {"name": "v", "mountPath": "/etc/x"}
        if mode == "subPath":
            mount["subPath"] = key
        c["volumeMounts"] = [mount]
    return dep


def config_change(*consumers, change=lambda o: o["data"].update(A="2")):
    old = configmap("cfg")
    return run([old, *consumers], [edit(old, change), *consumers])


@pytest.mark.parametrize(
    ("mode", "code"),
    [
        ("env", "STALE_CONFIG"),
        ("envFrom", "STALE_CONFIG"),
        ("subPath", "STALE_CONFIG"),
        ("volume", "IN_PLACE"),
    ],
)
def test_propagation_by_consumption_mode(mode, code):
    analysis = config_change(consumer("reader", mode))
    assert codes(analysis) == [code]
    assert analysis.findings[0].consumers[0].mode == mode


def test_changed_checksum_annotation_turns_stale_config_into_rollout():
    reader = consumer("reader", "envFrom")
    annotated = edit(
        reader,
        lambda o: o["spec"]["template"]["metadata"].update(annotations={"checksum/config": "abc"}),
    )
    old = configmap("cfg")
    analysis = run([old, reader], [edit(old, lambda o: o["data"].update(A="2")), annotated])
    assert sorted(codes(analysis)) == ["ROLLOUT", "ROLLOUT"]
    config = next(f for f in analysis.findings if f.key.kind == "ConfigMap")
    assert config.consumers[0].effect.value == "ROLLOUT"


def test_template_change_under_on_delete_does_not_rescue_the_config():
    reader = daemonset("agent", updateStrategy={"type": "OnDelete"})
    container(reader)["envFrom"] = [{"configMapRef": {"name": "cfg"}}]
    bumped = edit(reader, lambda o: container(o).update(image="app:2"))
    old = configmap("cfg")
    analysis = run([old, reader], [edit(old, lambda o: o["data"].update(A="2")), bumped])
    assert sorted(codes(analysis)) == ["PENDING_MANUAL_RESTART", "STALE_CONFIG"]


def test_only_consumers_of_the_changed_key_are_affected():
    analysis = config_change(
        consumer("a", "env", key="A"),
        consumer("b", "env", key="B"),
        change=lambda o: o["data"].update(A="2"),
    )
    (finding,) = analysis.findings
    assert [c.workload.name for c in finding.consumers] == ["a"]


def test_config_with_no_reader_is_in_place():
    analysis = config_change()
    assert codes(analysis) == ["IN_PLACE"]
    assert "no workload" in analysis.findings[0].detail


def test_cronjob_consumers_pick_up_changes_on_the_next_run():
    cron = {
        "apiVersion": "batch/v1",
        "kind": "CronJob",
        "metadata": {"name": "nightly", "namespace": "scheduling"},
        "spec": {
            "schedule": "0 2 * * *",
            "jobTemplate": {
                "spec": {
                    "template": {
                        "spec": {
                            "restartPolicy": "Never",
                            "containers": [
                                {
                                    "name": "c",
                                    "image": "x:1",
                                    "envFrom": [{"configMapRef": {"name": "cfg"}}],
                                }
                            ],
                        }
                    }
                }
            },
        },
    }
    assert codes(config_change(cron)) == ["IN_PLACE"]


def test_worst_consumer_decides_the_finding_code_and_all_are_listed():
    analysis = config_change(consumer("a", "volume"), consumer("b", "envFrom"))
    (finding,) = analysis.findings
    assert finding.effect.value == "STALE_CONFIG"
    assert {(c.workload.name, c.effect.value) for c in finding.consumers} == {
        ("a", "IN_PLACE"),
        ("b", "STALE_CONFIG"),
    }


def test_immutable_config_data_change_is_rejected_but_unlock_is_too():
    old = configmap("cfg")
    old["immutable"] = True
    assert codes(one_object(old, lambda o: o["data"].update(A="2"))) == ["REJECTED_IMMUTABLE"]
    assert codes(one_object(old, lambda o: o.pop("immutable"))) == ["REJECTED_IMMUTABLE"]
    mutable = configmap("cfg")
    assert codes(one_object(mutable, lambda o: o.update(immutable=True))) == ["IN_PLACE"]


def test_secret_values_never_appear_in_findings():
    secret = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": "s", "namespace": "scheduling"},
        "type": "Opaque",
        "data": {"K": "b2xk"},
    }
    analysis = one_object(secret, lambda o: o["data"].update(K="bmV3LXZhbHVl"))
    assert "bmV3LXZhbHVl" not in repr(analysis.findings) and "b2xk" not in repr(analysis.findings)


def test_secret_type_is_immutable():
    secret = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": "s", "namespace": "scheduling"},
        "type": "Opaque",
        "data": {},
    }
    assert codes(one_object(secret, lambda o: o.update(type="kubernetes.io/tls"))) == [
        "REJECTED_IMMUTABLE"
    ]


def test_metadata_and_unknown_kinds_apply_in_place():
    ingress = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "Ingress",
        "metadata": {"name": "i", "namespace": "scheduling"},
        "spec": {"ingressClassName": "a"},
    }
    assert codes(one_object(ingress, lambda o: o["spec"].update(ingressClassName="b"))) == [
        "IN_PLACE"
    ]
    assert codes(one_object(deploy(), lambda o: o["metadata"].update(labels={"x": "y"}))) == [
        "IN_PLACE"
    ]


# ------------------------------------------------------------------- the catalogue


def test_catalogue_rule_ids_are_unique_and_indexed():
    ids = [r.id for r in CATALOGUE]
    assert len(ids) == len(set(ids)) == len(RULES_BY_ID)
    assert CATALOGUE[-1].id == "fallback-in-place"


def test_percentage_that_rounds_to_zero_is_not_rejected_and_keeps_its_plan():
    old = deploy(strategy={"rollingUpdate": {"maxSurge": 0, "maxUnavailable": "25%"}})
    analysis = one_object(old, lambda o: container(o).update(image="app:2.0"))
    assert codes(analysis) == ["ROLLOUT"]
    assert len(analysis.plans) == 1
    assert analysis.plans[0].detail["maxUnavailable"] == 1


def test_added_deployment_with_both_zero_strategy_is_rejected():
    bad = deploy("api", strategy={"rollingUpdate": {"maxSurge": 0, "maxUnavailable": "0%"}})
    analysis = run([deploy()], [deploy(), bad])
    assert summary(analysis) == [
        ("REJECTED_FORBIDDEN", "Deployment scheduling/api", "spec.strategy.rollingUpdate")
    ]


def test_added_service_without_pods_is_not_blamed_on_workload_changes():
    analysis = run([deploy()], [deploy(), service("orphan", selector={"app": "nothing"})])
    assert codes(analysis) == ["ENDPOINT_LOSS"]
    assert "caused by workload changes" not in analysis.findings[0].detail


def test_service_broken_by_a_workload_change_still_names_the_cause():
    svc = service("web", selector={"app": "web"})
    analysis = one_object(
        deploy(), lambda o: o["spec"]["template"]["metadata"]["labels"].update(app="x"), svc
    )
    assert any("caused by workload changes" in f.detail for f in analysis.findings)
