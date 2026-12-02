{{- /*
A Spana Check for the application's Route, the counterpart of common.gatus.
Spana watches every namespace, so the Check lives beside the application and
goes away with it. Pass the root context, or a dict to change the defaults:
  {{ include "common.spana" (dict "ctx" . "path" "/identity") }}
  {{ include "common.spana" (dict "ctx" . "name" "squawk-tar1090" "host" "squawk-tar1090") }}
The check carries the application's group as a label (group: home-automation)
so status page components can select by it.
*/}}
{{- define "common.spana" -}}
{{- $ctx := . -}}
{{- $opts := dict -}}
{{- if hasKey . "ctx" }}{{ $ctx = .ctx }}{{ $opts = . }}{{ end -}}
{{- $v := $ctx.Values -}}
{{- $name := $opts.name | default $ctx.Release.Name -}}
{{- $host := $opts.host | default $ctx.Release.Name -}}
{{- $code := 200 -}}
{{- if and $v.gatus $v.gatus.responseCode }}{{ $code = $v.gatus.responseCode }}{{ end -}}
apiVersion: spana.ullberg.io/v1alpha1
kind: Check
metadata:
  name: {{ $name }}
  annotations:
    argocd.argoproj.io/sync-options: SkipDryRunOnMissingResource=true
spec:
  target: https://{{ $host }}.apps.{{ $v.cluster.name }}.{{ $v.cluster.top_level_domain }}{{ $opts.path | default "" }}
  interval: 60s
  conditions:
    - status == {{ $code }}
  labels:
    tier: apps
    group: {{ $v.application.group | default "other" | lower | replace " " "-" | quote }}
{{- end }}
