{{- define "memoramum.labels" -}}
app.kubernetes.io/name: memoramum
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "memoramum.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: 10001
runAsGroup: 10001
fsGroup: 10001
seccompProfile:
  type: RuntimeDefault
{{- end }}

{{- define "memoramum.containerSecurityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop: ["ALL"]
{{- end }}

{{- define "memoramum.image" -}}
{{- $digest := required "image.digest is required" .Values.image.digest -}}
{{- if not (regexMatch "^sha256:[0-9a-f]{64}$" $digest) -}}
{{- fail "image.digest must be a sha256 image digest" -}}
{{- end -}}
{{- printf "%s@%s" (required "image.repository is required" .Values.image.repository) $digest -}}
{{- end }}

{{- define "memoramum.baseEnv" -}}
- name: MEMORAMUM_ENV
  value: production
- name: MEMORAMUM_ORG_SCOPE
  value: {{ required "orgScope is required" .Values.orgScope | quote }}
- name: MEMORAMUM_DATABASE_URL_FILE
  value: /run/memoramum/database-url
{{- if .Values.database.caSecret.name }}
- name: PGSSLROOTCERT
  value: /run/memoramum/ca.crt
{{- end }}
{{- end }}

{{- define "memoramum.mounts" -}}
- name: credentials
  mountPath: /run/memoramum
  readOnly: true
- name: tmp
  mountPath: /tmp
{{- end }}

{{- define "memoramum.secretSource" -}}
- secret:
    name: {{ required "set the name of the existing Secret" .secret.name | quote }}
    items:
      - key: {{ required "set the key of the existing Secret" .secret.key | quote }}
        path: {{ .path }}
{{- end }}

{{- define "memoramum.volumes" -}}
- name: tmp
  emptyDir:
    sizeLimit: 128Mi
- name: credentials
  projected:
    defaultMode: 0440
    sources:
      {{- include "memoramum.secretSource" (dict "secret" .databaseSecret "path" "database-url") | nindent 6 }}
      {{- if .attestation }}
      {{- include "memoramum.secretSource" (dict "secret" .values.attestationSecret "path" "attestation-key") | nindent 6 }}
      {{- end }}
      {{- if and .tokenSecret .tokenSecret.name }}
      {{- include "memoramum.secretSource" (dict "secret" .tokenSecret "path" "api-tokens") | nindent 6 }}
      {{- end }}
      {{- if and .oidcSecret .oidcSecret.name }}
      {{- include "memoramum.secretSource" (dict "secret" .oidcSecret "path" "oidc.json") | nindent 6 }}
      {{- end }}
      {{- range .extraSecretFiles }}
      {{- include "memoramum.secretSource" (dict "secret" . "path" (required "extraSecretFiles entries require a path" .path)) | nindent 6 }}
      {{- end }}
      {{- if .values.database.caSecret.name }}
      {{- include "memoramum.secretSource" (dict "secret" .values.database.caSecret "path" "ca.crt") | nindent 6 }}
      {{- end }}
{{- end }}
