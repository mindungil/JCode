# JCode 모니터링 (jcode-infra로 이전)

2026-12-20부터 모니터링 구성은 jcode-infra 저장소(mindungil/jcode-infra)의 GitOps(Argo CD)로 관리합니다.
이 디렉터리에 있던 파일은 그쪽으로 옮겼고, 이전 내용은 이 브랜치의 git 기록에 남아 있습니다.

| 예전 경로 | jcode-infra 경로 |
|---|---|
| `grafana/`, `dashboards/` | `gitops/platform/grafana/` |
| `prometheus/monitors.yaml`, `prometheus/mariadb-exporter.yaml`, `prometheus/generator-metrics-networkpolicy.yaml` | `gitops/platform/scrape-targets/` |
| `prometheus/kube-prometheus-stack-otel-values.yaml` | `gitops/platform/kube-prometheus-stack/values.yaml` (전체 values) |
| `logging/loki-values.yaml`, `logging/alloy-values.yaml` | `gitops/platform/loki/`, `gitops/platform/alloy/` |
| `tracing/tempo-values.yaml` | `gitops/platform/tempo/` |

- ingress-nginx용 파일(`prometheus/ingress-nginx-metrics-service.yaml`, Grafana Ingress)은 2026-12-17 ingress-nginx 삭제로 옮기지 않았습니다.
- 대시보드 수정 방법은 jcode-infra의 `gitops/README.md`에 있습니다.
