# rolloutrisk

[![CI](https://github.com/SlateGitOrg/rolloutrisk/actions/workflows/ci.yml/badge.svg)](https://github.com/SlateGitOrg/rolloutrisk/actions/workflows/ci.yml)

![rolloutrisk](assets/hero.png)

rolloutrisk reads two directories of rendered Kubernetes manifests (the state before and after a release pull request) and predicts what applying the new one will do: which changes the API server will reject as immutable or forbidden, which workloads roll and in how many batches, which changes wait for a manual restart, which Services lose their endpoints, and which ConfigMap or Secret changes no running pod will ever pick up. It prints a Markdown comment for the pull request or JSON, and exits with code 2 when a chosen class of finding is present. It is a static analyser: it needs no cluster access.

## The problem

At a hospital-scheduling SaaS every release is a pull request of rendered manifests, and the change-advisory board reads the YAML diff. A diff does not say that a changed StatefulSet `volumeClaimTemplates` will be rejected as immutable halfway through a sync, that a label added to a pod template restarts every replica, or that a ConfigMap consumed through environment variables changes without restarting anything, leaving the old configuration live until some unrelated deploy. rolloutrisk turns the diff into those consequences before the merge. The manifests in `examples/` are synthetic: a fictional scheduling platform with 30 objects and planted changes.

## How it works

```mermaid
flowchart LR
    A[Old directory] --> C[Load and index<br/>by apiVersion, kind,<br/>namespace, name]
    B[New directory] --> C
    C --> D[Apply API-server<br/>defaults]
    D --> E[Structural diff<br/>with list keys]
    E --> F[Rule catalogue<br/>classifies each change]
    G[ConfigMap and Secret<br/>reference graph] --> F
    H[Rollout planner<br/>batches and ordinals] --> F
    F --> I[Markdown or JSON report]
    F --> J[Exit code 0 or 2]
```

1. `load` indexes every object and reports added and removed ones.
2. `defaults` fills in what the API server would, so a field made explicit at its default value is not a change.
3. `diff` compares the objects field by field; lists of containers, env vars, ports, volumes and mounts are matched by key, so reordering is not a change.
4. `rules` is an ordered catalogue keyed by kind and field path. Each changed field gets one effect: `REJECTED_IMMUTABLE`, `REJECTED_FORBIDDEN`, `ENDPOINT_LOSS`, `STALE_CONFIG`, `PENDING_MANUAL_RESTART`, `ROLLOUT` or `IN_PLACE`.
5. `refs` maps workloads to the ConfigMaps and Secrets they read (env, envFrom, volumes, projected volumes, subPath mounts) and decides whether a changed value reaches a running pod.
6. `rollout` computes Deployment batches from maxSurge and maxUnavailable, and StatefulSet ordinals from the partition.
7. `report` sorts findings by severity, kind, namespace and name and renders them.

## Quick start

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/rolloutrisk diff examples/release-41 examples/release-42
.venv/bin/rolloutrisk diff examples/release-41 examples/release-42 --format json
.venv/bin/rolloutrisk diff examples/release-41 examples/release-42 --fail-on rejected; echo "exit $?"
```

`--fail-on` can be repeated. `rejected` covers `REJECTED_IMMUTABLE` and `REJECTED_FORBIDDEN`; `stale` covers `STALE_CONFIG`, `PENDING_MANUAL_RESTART` and `ENDPOINT_LOSS`, the changes that merge cleanly but do not do what the diff suggests. Exit code 1 means a directory could not be read.

## Example output

Real output of `rolloutrisk diff examples/release-41 examples/release-42`:

````markdown
## Rollout risk report

6 findings: 1 `REJECTED_IMMUTABLE`, 1 `REJECTED_FORBIDDEN`, 1 `ENDPOINT_LOSS`, 1 `STALE_CONFIG`, 1 `PENDING_MANUAL_RESTART`, 1 `ROLLOUT`.

| Code | Object | Field path | Effect |
| --- | --- | --- | --- |
| `REJECTED_IMMUTABLE` | StatefulSet scheduling/scheduler-db | `spec.volumeClaimTemplates[name=data].spec.resources.requests.storage` | StatefulSet spec fields other than replicas, ordinals, template, updateStrategy, retention policy and minReadySeconds are immutable; the apply is rejected |
| `REJECTED_FORBIDDEN` | PersistentVolumeClaim scheduling/reports-pvc | `spec.resources.requests.storage` | claim grows but StorageClass standard-retain does not set allowVolumeExpansion |
| `ENDPOINT_LOSS` | Service scheduling/billing-api | `spec.selector.tier` | Service would have no endpoints: the selector matches no pod template in the release |
| `STALE_CONFIG` | ConfigMap scheduling/notify-config | `data["gateway.properties"]` | ConfigMap data changed; running pods keep the old value |
| `PENDING_MANUAL_RESTART` | DaemonSet scheduling/audit-agent | `spec.template.spec.containers[name=agent].image` | pod template changed; pods are replaced only when deleted |
| `ROLLOUT` | Deployment scheduling/appointments-api | `spec.template.metadata.labels.release` | pod template changed; pods are replaced |

### Rollout plans

- Deployment scheduling/appointments-api: 10 replicas, maxSurge 3, maxUnavailable 2: 3 batches (+3/-5, +5/-5, +2/-0), about 60 s

### Consumers of changed ConfigMaps and Secrets

- ConfigMap scheduling/notify-config, `data["gateway.properties"]`:
  - Deployment scheduling/notifier (envFrom): `STALE_CONFIG`, environment variables are read once at container start; a restart is needed; the pod template is unchanged, nothing restarts
  - Deployment scheduling/reminders (volume): `IN_PLACE`, the mounted files are refreshed by the kubelet; the process must re-read them
  - Deployment scheduling/sms-gateway (subPath): `STALE_CONFIG`, a subPath mount is never refreshed; only a restart picks up the change; the pod template is unchanged, nothing restarts

### Objects added or removed

- added: ConfigMap scheduling/holiday-calendar
- added: Job scheduling/schema-migrate-42
- removed: Job scheduling/schema-migrate-41
````

With `--fail-on rejected` the same run exits with code 2; it exits 0 once the StatefulSet and PersistentVolumeClaim changes are reverted (a test does exactly that).

## Design decisions

- **Default first, then diff.** Defaults are applied to both sides before comparison, so explicit `25%`/`25%`, or `imagePullPolicy: IfNotPresent` on a tagged image, produce no finding, while the same line on an `:latest` image is a rollout because the default there is `Always`. The cost is a hand-maintained list of defaults (strategy, revision history, progress deadline, pull policy, port protocol, grace period, session affinity, pod management policy, restart and DNS policy, scheduler name, termination message path, pod securityContext, volume default mode and a few more); a field missing from the list shows up as a false change rather than a missed one.
- **Keyed lists.** Containers, env vars, volumes and Service ports are matched by name, container ports by number and protocol, volume mounts by name and mount path, claim templates by name; `envFrom` and tolerations are compared as sets; `command` and `args` stay positional because order matters. Mounts use name plus path instead of name alone because one volume is often mounted twice.
- **An explicit catalogue, one finding per changed field.** Every rule is data (kinds, path prefixes, effect, summary) and first match wins, with specific rules before general ones. Rules that need context (Service endpoints, PVC expansion, ConfigMap consumers) have a resolver that may decline, so the next rule applies. The price is more rows in the report when one template edit touches several fields; the gain is that each row names the exact path.
- **Config changes are judged per key and per consumer.** A ConfigMap finding carries the effect for each workload that reads the changed key: environment variables and subPath mounts need a restart, plain volume mounts refresh in place, and a consumer whose pod template also changes (for example a `checksum/config` annotation) turns `STALE_CONFIG` into `ROLLOUT`. The finding's code is the worst consumer outcome. Secret values are never printed.
- **Rollout batches come from a small simulation, not a closed form.** Each round creates pods up to replicas plus maxSurge, waits for them to be Ready, then removes old pods while available pods stay at or above replicas minus maxUnavailable. Duration is batches times (a 5 s start-up constant plus the readiness probe delay plus minReadySeconds); it is an estimate, not a measurement.
- **Strategy validation follows the API server.** `maxSurge` and `maxUnavailable` are checked as written: only a raw `0` or `"0%"` on both is rejected. A percentage that merely rounds to 0 (`maxUnavailable: 25%` on 3 replicas) is valid, and the simulation uses 1, as the controller does. Added Deployments get the same check.
- **Added objects are checked only for strategy and Service endpoints.** An added Service whose selector or named port matches nothing is reported; an added workload that references a ConfigMap or Secret missing from the release is not (the tool models changes to existing objects, and missing references are left to the cluster).
- **Unknowns are stated, not guessed silently.** A growing claim whose StorageClass is not in the release is reported as `IN_PLACE` with the assumption in the text. A DaemonSet plan says how many nodes restart at a time because the node count is not in the manifests.

## Testing

```bash
.venv/bin/python -m pytest
```

135 tests, all offline. They cover loading and indexing, defaulting, the diff engine, each rule in the catalogue, propagation of config changes, rollout arithmetic (10 replicas at 25%/25% give surge 3 and unavailable 2; both 0 or "0%" is rejected, while 0 with "25%" on 3 replicas is valid and runs with maxUnavailable 1; 4 replicas with surge 1 and unavailable 0 take 4 batches; a partition of 3 on 5 replicas restarts ordinals 4 and 3), the exact set of findings for the demo releases, a golden Markdown file and the exit codes. A seeded mutator (`rolloutrisk.mutate`, seed 14) applies 300 single-field edits to the release-41 manifests and checks every classification against what the catalogue says; every catalogue rule has at least one mutation recipe, and every recipe is also applied to every object it fits.

## Project layout

```
src/rolloutrisk/
  model.py      effects, object keys, findings, path rendering
  load.py       multi-document YAML loading and indexing
  defaults.py   API-server defaults and server-field stripping
  diff.py       structural diff with list keys
  rules.py      the effect catalogue and its resolvers
  refs.py       workload to ConfigMap and Secret reference graph
  rollout.py    Deployment batches, StatefulSet ordinals, DaemonSet plan
  quantity.py   Kubernetes quantity parsing
  engine.py     analyze(old, new): ties the pieces together
  report.py     Markdown, JSON and exit code
  mutate.py     seeded single-field mutator over the catalogue
  cli.py        rolloutrisk diff OLD_DIR NEW_DIR
examples/       release-41 and release-42 demo manifests
tests/          pytest suite and the golden report
```

## License

MIT, see [LICENSE](LICENSE).
