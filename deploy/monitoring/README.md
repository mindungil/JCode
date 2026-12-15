# JCode 모니터링 (Grafana, 추가 수집 대상)

kube-prometheus-stack(helm release `prometheus`, namespace `monitoring`)은 이 디렉터리 밖에서 설치되어 있습니다.
여기에는 그 위에 얹는 것만 있습니다.

- `prometheus/`: 추가 수집 대상. Longhorn ServiceMonitor, `watcher-postgres` PodMonitor, ingress-nginx 메트릭 Service·ServiceMonitor, MariaDB exporter
- `grafana/`: Grafana Deployment·PVC·Service·Ingress와 provisioning(데이터소스, 대시보드 목록)
- `dashboards/`: 대시보드 JSON. Grafana가 `JCode` 폴더로 읽습니다. `jcode-overview`(홈)는 평소 이것 하나만 보도록 만든 총괄 화면입니다: 맨 위 24칸 상태판(서비스·인프라·데이터·백업·경보), 경보·백업, 서비스 요청, 요청 추적(메트릭·트레이스·로그), 학생 IDE, 클러스터, 저장소, DB. `jcode-ide`(학생 IDE), `jcode-storage`(저장소), `jcode-db`(DB), `jcode-cluster`(클러스터)는 더 자세히 볼 때 씁니다.

Grafana 주소는 `https://jcode.jedutools.io/grafana/`입니다. ingress는 `/grafana` 경로만 추가하고 기존 JCode 경로는 건드리지 않습니다.
데이터소스는 클러스터 안 주소 `http://prometheus-operated.monitoring.svc:9090`을 쓰므로 Prometheus 외부 ingress의 basic auth와 무관합니다.

## 처음 적용

관리자 계정 Secret과 MariaDB exporter 접속 Secret을 먼저 만듭니다. 비밀번호는 저장소에 넣지 않습니다.
MariaDB에는 읽기 전용 계정 `'exporter'@'10.0.0.%'`(PROCESS, BINLOG MONITOR, SLAVE MONITOR, `performance_schema` SELECT, 최대 연결 3)이 있어야 합니다.

```bash
kubectl -n monitoring create secret generic grafana-admin \
  --from-literal=admin-user=admin \
  --from-literal=admin-password="$(openssl rand -base64 24)"
kubectl -n monitoring create secret generic mariadb-exporter --from-file=.my.cnf=<user·password·host=10.0.0.234가 든 my.cnf>
kubectl apply -k deploy/monitoring
```

ingress-nginx 메트릭은 DaemonSet 인자 `--enable-metrics=true`와 컨테이너 포트 `metrics`(10254)가 있어야 수집됩니다.
DaemonSet은 이 디렉터리에서 관리하지 않으므로 바꿀 때 따로 확인합니다. 인자를 바꾸면 ingress 파드가 하나씩 재시작됩니다.

## 대시보드 고치기

1. Grafana 화면에서 고칩니다 (`allowUiUpdates: true`).
2. 대시보드 설정 → JSON Model을 복사해 `dashboards/`의 같은 파일에 덮어씁니다.
3. `kubectl apply -k deploy/monitoring`로 다시 적용합니다. 저장소에 넣지 않은 화면 수정은 Grafana 재시작 후 파일 내용으로 돌아갈 수 있습니다.

새 대시보드는 `dashboards/`에 JSON을 추가하고 `kustomization.yaml`의 `grafana-dashboards` 목록에 넣습니다.

## 이 디렉터리 밖에서 함께 바꾼 것 (2026-10-25)

- kube-prometheus-stack helm 값: Prometheus 저장소 PVC 20Gi(`longhorn-r2-retain`), `retentionSize: 15GB`, requests 500m/2560Mi, memory limit 4Gi
- 옛 kubelet Service 2개(`kube-system/kubelet`, `kube-system/kube-prometheus-stack-kubelet`) 삭제. operator가 쓰는 것은 `prometheus-kube-prometheus-kubelet`

- kube-prometheus-stack helm 값: `kube-state-metrics.metricAnnotationsAllowList`에 `namespaces=[jcode.io/display-name,jcode.io/course-name,jcode.io/course-id]` → 강의명 표시
- `deploy/production-state/configmaps.yaml`의 `jcode-backend-config`: backend `http.server.requests` histogram(5ms~10s) → p95
- router: `jcode_router_websocket_connections`, `jcode_router_websocket_users` (브랜치 `feat/router-socket-metrics`)

## 로그 (Loki, Alloy)

helm으로 설치하며 값 파일은 `logging/`에 있습니다. 이 디렉터리의 kustomization에는 들어 있지 않습니다.

```bash
helm repo add grafana https://grafana.github.io/helm-charts
helm install loki grafana/loki --version 7.7.0 -n logging --create-namespace -f deploy/monitoring/logging/loki-values.yaml
helm install alloy grafana/alloy --version 1.17.0 -n logging -f deploy/monitoring/logging/alloy-values.yaml
```

- Loki: 단일 바이너리, 파일시스템 저장(PVC 20Gi, `longhorn-r2-retain`), 14일 보관, worker1을 피해 배치합니다.
- Alloy: 모든 노드의 DaemonSet입니다. `jcode-*`(학생 작업공간)를 뺀 모든 파드 로그와 노드 journal(kubelet, containerd, iscsid, 커널)을 모읍니다. containerd `TaskExit` 줄과 HAProxy 헬스체크 줄은 버립니다.
- Grafana 데이터소스 `Loki`(uid `loki`)는 `grafana/provisioning/datasources.yaml`에 있습니다.
- jcode-router 앱 로그는 파드 안 파일(`/var/log/node.out.log`)로만 남아 수집되지 않습니다.

## 트레이스 (Tempo, OpenTelemetry)

Tempo는 helm으로 설치하며 값 파일은 `tracing/`에 있습니다. 앱은 OTLP로 Alloy(`alloy.logging.svc:4317/4318`)에 보내고 Alloy가 Tempo로 넘깁니다.

```bash
helm install tempo oci://ghcr.io/grafana-community/helm-charts/tempo --version 3.2.2 -n tracing --create-namespace -f deploy/monitoring/tracing/tempo-values.yaml
helm upgrade alloy grafana/alloy --version 1.17.0 -n logging -f deploy/monitoring/logging/alloy-values.yaml
```

- Tempo: 단일 바이너리, 파일시스템 저장(PVC 10Gi, `longhorn-r2-retain`), 7일 보관, worker1을 피해 배치합니다.
- Alloy는 `/actuator`, `/health`, `/metrics` 같은 점검 요청의 span과 그에 딸린 Redis·DB 점검 span을 버립니다.
- 계측 대상: jcode-backend(Java 에이전트, `JCode-Backend` 저장소 `k8s/jcode-backend.yaml`)와 watcher-backend(Python 자동 계측, `JCode-Watcher` 저장소 `deploy/base/backend.yaml`). jcode-router와 jcode-generator는 아직 계측하지 않았습니다.

### 메트릭·로그와 트레이스 연결

- 메트릭 → 트레이스: 두 앱은 OTLP로 HTTP 응답시간 histogram(`http.server.request.duration`, `http.client.request.duration`)도 보냅니다. Alloy가 이 두 지표만 남기고(점검 경로 제외) Prometheus의 OTLP 수신 경로(`/api/v1/otlp`)로 넘깁니다. 각 bucket에는 그 시각 요청의 `trace_id`가 exemplar로 붙습니다. Prometheus에서는 `http_server_request_duration_seconds`, `http_client_request_duration_seconds`이고 `job`은 `jcode/jcode-backend`, `jcode/watcher-backend`입니다. JVM 등 나머지 지표는 기존 스크레이프(Micrometer, prometheus_client) 그대로입니다.
- Prometheus는 kube-prometheus-stack helm 값에 `exemplar-storage`와 OTLP 수신을 켰습니다. 기존 값은 그대로 두고 이 파일만 더합니다:

```bash
helm upgrade prometheus prometheus-community/kube-prometheus-stack --version 70.0.0 -n monitoring --reuse-values -f deploy/monitoring/prometheus/kube-prometheus-stack-otel-values.yaml
```

- 로그 → 트레이스: 로그 줄마다 `[trace_id,span_id]`를 찍습니다(요청 밖에서는 빈 값 또는 0). jcode-backend는 `LOGGING_PATTERN_CORRELATION`, watcher-backend는 uvicorn 로그 설정(ConfigMap `watcher-backend-log-config`)으로 찍습니다. Loki 데이터소스의 derived field `TraceID`가 이 값을 Tempo 링크로 바꿉니다.
- 트레이스 → 로그: Tempo 데이터소스는 같은 파드의 Loki 로그를 trace ID로 걸러 보여 줍니다.
- 대시보드: `JCode 개요`의 "요청 추적" 구역에 응답시간(exemplar 점을 누르면 트레이스), 느린 요청·오류 트레이스 목록, 오류 로그가 있습니다. 상단의 "작업 실패"는 backend 로그(Loki)에서 센 값입니다.

## 아직 없는 것

- Keycloak 로그인: `key.jedutools.io` realm `JEduTools`의 `grafana` 클라이언트가 비활성 상태라 지금은 관리자 계정만 씁니다
- 알림(Alertmanager)
