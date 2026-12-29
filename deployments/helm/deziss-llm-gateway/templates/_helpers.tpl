{{/*
Expand the name of the chart.
*/}}
{{- define "deziss-llm-gateway.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
*/}}
{{- define "deziss-llm-gateway.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "deziss-llm-gateway.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Target namespace for rendered resources.
*/}}
{{- define "deziss-llm-gateway.namespace" -}}
{{- default .Release.Namespace .Values.namespace.name }}
{{- end }}

{{/*
Common labels.
*/}}
{{- define "deziss-llm-gateway.labels" -}}
helm.sh/chart: {{ include "deziss-llm-gateway.chart" . }}
{{ include "deziss-llm-gateway.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- with .Values.commonLabels }}
{{ toYaml . }}
{{- end }}
{{- end }}

{{/*
Gateway selector labels.
*/}}
{{- define "deziss-llm-gateway.selectorLabels" -}}
app.kubernetes.io/name: {{ include "deziss-llm-gateway.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: gateway
{{- end }}

{{/*
Frontend selector labels.
*/}}
{{- define "deziss-llm-gateway.frontendSelectorLabels" -}}
app.kubernetes.io/name: {{ include "deziss-llm-gateway.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: frontend
{{- end }}

{{/*
GPU agent selector labels.
*/}}
{{- define "deziss-llm-gateway.gpuAgentSelectorLabels" -}}
app.kubernetes.io/name: {{ include "deziss-llm-gateway.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: gpu-agent
{{- end }}

{{/*
ServiceAccount name.
*/}}
{{- define "deziss-llm-gateway.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "deziss-llm-gateway.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
ConfigMap name.
*/}}
{{- define "deziss-llm-gateway.configMapName" -}}
{{- printf "%s-config" (include "deziss-llm-gateway.fullname" .) | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Secret name.
*/}}
{{- define "deziss-llm-gateway.secretName" -}}
{{- if .Values.secret.existingSecret }}
{{- .Values.secret.existingSecret }}
{{- else }}
{{- printf "%s-secret" (include "deziss-llm-gateway.fullname" .) | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}

{{/*
Effective gateway replica count passed to GATEWAY_REPLICAS.
*/}}
{{- define "deziss-llm-gateway.effectiveReplicas" -}}
{{- if .Values.hpa.enabled }}
{{- .Values.hpa.minReplicas }}
{{- else }}
{{- .Values.gateway.replicaCount }}
{{- end }}
{{- end }}

{{/*
Image helpers.
*/}}
{{- define "deziss-llm-gateway.gatewayImage" -}}
{{- printf "%s:%s" .Values.gateway.image.repository (default .Chart.AppVersion .Values.gateway.image.tag) }}
{{- end }}

{{- define "deziss-llm-gateway.frontendImage" -}}
{{- printf "%s:%s" .Values.frontend.image.repository (default .Chart.AppVersion .Values.frontend.image.tag) }}
{{- end }}

{{- define "deziss-llm-gateway.gpuAgentImage" -}}
{{- printf "%s:%s" .Values.gpuAgent.image.repository (default .Chart.AppVersion .Values.gpuAgent.image.tag) }}
{{- end }}
