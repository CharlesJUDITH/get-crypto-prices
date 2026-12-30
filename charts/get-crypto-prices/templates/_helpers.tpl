{{- define "prices.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 50 | trimSuffix "-" }}
{{- end }}

{{/* Kept to 50 characters, to leave room for the "-redis" suffix */}}
{{- define "prices.fullname" -}}
{{- $name := include "prices.name" . }}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 50 | trimSuffix "-" }}
{{- else if contains $name .Release.Name }}
{{- .Release.Name | trunc 50 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 50 | trimSuffix "-" }}
{{- end }}
{{- end }}

{{- define "prices.selectorLabels" -}}
app.kubernetes.io/name: {{ include "prices.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "prices.labels" -}}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{ include "prices.selectorLabels" . }}
{{- end }}

{{- define "prices.redisHost" -}}
{{- if .Values.redis.enabled }}
{{- include "prices.fullname" . }}-redis
{{- else }}
{{- required "Set redis.host when redis.enabled is false" .Values.redis.host }}
{{- end }}
{{- end }}

{{/* Name of the secret that holds the Redis password. Empty when Redis has no password. */}}
{{- define "prices.redisSecretName" -}}
{{- if .Values.redis.existingSecret }}
{{- .Values.redis.existingSecret }}
{{- else if .Values.redis.password }}
{{- include "prices.fullname" . }}-redis
{{- else if not .Values.redis.allowEmptyPassword }}
{{- fail "Set redis.password or redis.existingSecret, or redis.allowEmptyPassword=true to run Redis without a password" }}
{{- end }}
{{- end }}

{{- define "prices.redisPasswordEnv" -}}
{{- with include "prices.redisSecretName" . }}
- name: REDIS_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ . }}
      key: redis-password
{{- end }}
{{- end }}

{{- define "prices.podAnnotations" -}}
# Restarts the pods when the password changes
checksum/redis-password: {{ .Values.redis.password | toString | sha256sum }}
{{- with .Values.podAnnotations }}
{{ toYaml . }}
{{- end }}
{{- end }}

{{- define "prices.scheduling" -}}
{{- with .Values.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.nodeSelector }}
nodeSelector:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.tolerations }}
tolerations:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.affinity }}
affinity:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end }}
