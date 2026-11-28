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
