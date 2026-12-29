{{- define "hookdrill.labels" -}}
app.kubernetes.io/name: hookdrill
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Values.image.tag | default .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end }}

{{- define "hookdrill.selector" -}}
app.kubernetes.io/name: hookdrill
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end }}

{{- define "hookdrill.image" -}}
{{ .Values.image.repository }}:{{ .Values.image.tag | default .Chart.AppVersion }}
{{- end }}

{{- define "hookdrill.workersMax" -}}
{{ if .Values.worker.autoscaling.enabled }}{{ .Values.worker.autoscaling.max }}{{ else }}{{ .Values.worker.replicas }}{{ end }}
{{- end }}

{{/* Connections at the worst moment. "+1": a rolling update starts one new pod before an old one ends (maxSurge 1).
     Relay and consumers have a fixed pool of 2, the migration job 1. */}}
{{- define "hookdrill.connections" -}}
{{- $pool := int .Values.database.poolSize -}}
{{- $n := mul (add (int .Values.api.replicas) 1 (int (include "hookdrill.workersMax" .)) 1) $pool -}}
{{- if .Values.bus.brokers -}}
{{- $n = add $n 4 -}}
{{- range .Values.bus.consumers }}{{ $n = add $n (mul 2 (add (int .) 1)) }}{{ end -}}
{{- end -}}
{{ add $n 1 }}
{{- end }}

{{- define "hookdrill.check" -}}
{{- $_ := required "existingSecret is required, see values.yaml" .Values.existingSecret -}}
{{- $need := int (include "hookdrill.connections" .) -}}
{{- $have := sub (int .Values.database.maxConnections) (int .Values.database.reserved) | int -}}
{{- if gt $need $have -}}
{{- fail (printf "these pods can open %d database connections, but only %d are available. Lower worker.autoscaling.max or database.poolSize, or put PgBouncer in between" $need $have) -}}
{{- end -}}
{{- if and .Values.worker.autoscaling.enabled (not .Values.worker.autoscaling.redis.address) -}}
{{- fail "worker.autoscaling.redis.address is required for autoscaling" -}}
{{- end -}}
{{- if and .Values.worker.autoscaling.enabled (not (contains "." .Values.worker.autoscaling.redis.address)) -}}
{{- fail "worker.autoscaling.redis.address needs the namespace (redis.my-namespace:6379): KEDA runs in another one and would not find a short name" -}}
{{- end -}}
{{- if and .Values.worker.autoscaling.enabled (ge (int .Values.worker.autoscaling.inProgressPerWorker) (int .Values.config.HOOKDRILL_WORKER_CONCURRENCY)) -}}
{{- fail "worker.autoscaling.inProgressPerWorker must be lower than HOOKDRILL_WORKER_CONCURRENCY, otherwise workers that are full never ask for help" -}}
{{- end -}}
{{- end }}

{{/* Same for every pod. checksum/config: a changed ConfigMap restarts the pods; Kubernetes does not do that by itself. */}}
{{- define "hookdrill.podAnnotations" -}}
checksum/config: {{ include (print .Template.BasePath "/configmap.yaml") . | sha256sum }}
{{- end }}

{{- define "hookdrill.podSecurity" -}}
automountServiceAccountToken: false # nothing here talks to Kubernetes
securityContext:
  runAsNonRoot: true
  runAsUser: 10001
  runAsGroup: 10001
  seccompProfile: { type: RuntimeDefault }
{{- end }}

{{- define "hookdrill.container" -}}
image: {{ include "hookdrill.image" . | quote }}
imagePullPolicy: {{ .Values.image.pullPolicy }}
securityContext:
  allowPrivilegeEscalation: false
  readOnlyRootFilesystem: true
  capabilities: { drop: [ALL] }
envFrom:
  - configMapRef: { name: {{ .Release.Name }}-config }
env:
  - name: HOOKDRILL_DATABASE_URL
    valueFrom: { secretKeyRef: { name: {{ .Values.existingSecret }}, key: database-url } }
  - name: HOOKDRILL_REDIS_URL
    valueFrom: { secretKeyRef: { name: {{ .Values.existingSecret }}, key: redis-url } }
  - name: HOOKDRILL_ENCRYPTION_KEY
    valueFrom: { secretKeyRef: { name: {{ .Values.existingSecret }}, key: encryption-key } }
{{- end }}

{{/* Processes without a web server answer on the metrics port, see app/health.py. */}}
{{- define "hookdrill.backgroundProbes" -}}
ports:
  - { name: metrics, containerPort: 9100 }
startupProbe:
  httpGet: { path: /healthz, port: metrics }
  periodSeconds: 2
  failureThreshold: 60
readinessProbe:
  httpGet: { path: /readyz, port: metrics }
  periodSeconds: 3
livenessProbe:
  httpGet: { path: /healthz, port: metrics }
  periodSeconds: 10
  timeoutSeconds: 5
  failureThreshold: 3
{{- end }}
