{{- define "rockstar.labels" -}}
app.kubernetes.io/name: rockstar-radar
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end -}}

{{- define "rockstar.image" -}}
{{ .Values.image.repository }}:{{ .Values.image.tag }}
{{- end -}}

{{/* Env shared by both pods: DB, secrets (from the synced k8s Secret), public config. */}}
{{- define "rockstar.commonEnv" -}}
- { name: APP_OCI_AUTH, value: instance_principal }
- { name: OCI_REGION, value: {{ .Values.oci.region | quote }} }
- { name: PUBLIC_BASE_URL, value: {{ .Values.publicBaseUrl | quote }} }
- name: DB_DSN
  valueFrom: { secretKeyRef: { name: rockstar-secrets, key: db-dsn } }
- name: DB_APP_PASSWORD
  valueFrom: { secretKeyRef: { name: rockstar-secrets, key: db-app-password } }
- name: ENCRYPTION_KEY
  valueFrom: { secretKeyRef: { name: rockstar-secrets, key: encryption-key } }
- name: SESSION_SECRET
  valueFrom: { secretKeyRef: { name: rockstar-secrets, key: session-secret } }
- name: GOOGLE_CLIENT_ID
  valueFrom: { secretKeyRef: { name: rockstar-secrets, key: google-client-id } }
- name: GOOGLE_CLIENT_SECRET
  valueFrom: { secretKeyRef: { name: rockstar-secrets, key: google-client-secret } }
- name: INTERNAL_TOKEN
  valueFrom: { secretKeyRef: { name: rockstar-secrets, key: internal-token } }
{{- if .Values.supportBot.enabled }}
- name: SUPPORT_TELEGRAM_BOT_TOKEN
  valueFrom: { secretKeyRef: { name: rockstar-secrets, key: support-telegram-bot-token } }
- name: SUPPORT_TELEGRAM_CHAT_ID
  valueFrom: { secretKeyRef: { name: rockstar-secrets, key: support-telegram-chat-id } }
{{- end }}
{{- if .Values.valkey.enabled }}
- { name: VALKEY_URL, value: {{ .Values.valkey.url | default (printf "redis://valkey:%v/0" .Values.valkey.port) | quote }} }
{{- end }}
{{- end -}}

{{- define "rockstar.podSecurity" -}}
securityContext:
  runAsNonRoot: true
  runAsUser: 10001
  fsGroup: 10001
  seccompProfile: { type: RuntimeDefault }
{{- end -}}

{{- define "rockstar.containerSecurity" -}}
securityContext:
  allowPrivilegeEscalation: false
  capabilities: { drop: ["ALL"] }
{{- end -}}

{{/* OpenAI Ads Conversions API env (server/openai_conversions.py). Only on the pods that EMIT events: web (sign-up,
     broker login, trades placed / confirmed from the app) and whichever pod runs the order engine (fills that open a
     trade) - the order-engine Deployment, or the scanner when orderEngine.enabled=false. NOT on the sim-worker (its
     SimOrder rows are not orders) and not on the scanner while the order-engine Deployment owns the engine. Empty when
     openaiConversions.enabled=false, so those pod templates are byte-identical to before. */}}
{{- define "rockstar.openaiEnv" -}}
{{- if .Values.openaiConversions.enabled -}}
- name: OPENAI_CONVERSIONS_API_KEY
  valueFrom: { secretKeyRef: { name: rockstar-secrets, key: openai-conversions-api-key } }
- name: OPENAI_PIXEL_ID
  valueFrom: { secretKeyRef: { name: rockstar-secrets, key: openai-pixel-id } }
- { name: OPENAI_CONVERSIONS_VALIDATE_ONLY, value: {{ ternary "1" "0" (.Values.openaiConversions.validateOnly | default false) | quote }} }
{{- end }}
{{- end -}}
