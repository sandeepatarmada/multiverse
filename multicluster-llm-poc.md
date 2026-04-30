# Multi-Cluster LLM Inference POC — Architecture Document

**Status:** Planning  
**Date:** 2026-04-30  
**Author:** Sandeep Sharma  
**Repo base:** [sandeepatarmada/aicr_argocd](https://github.com/sandeepatarmada/aicr_argocd)

---

## 1. Problem Statement

We want a single, globally load-balanced inference endpoint backed by multiple GPU clusters. Traffic should automatically route to the cluster with the most available GPU capacity. If a cluster fails or becomes overloaded, traffic must shift without client-side changes.

Requirements:
- 4 single-node clusters, each with 1 GPU
- Each cluster runs a vLLM inference server (OpenAI-compatible `/v1/chat/completions`)
- One unified global endpoint: `llm.gslb.poc.internal`
- Routing driven by real-time GPU utilization and active token throughput
- Fully declarative, reproducible via ArgoCD from the aicr_argocd catalog

---

## 2. Technology Decision: Envoy AI Gateway vs K8GB

### 2.1 Why Envoy AI Gateway Was Ruled Out

The [Envoy AI Gateway](https://github.com/envoyproxy/ai-gateway) `InferencePool` CRD selects backends using **pod label selectors within the same cluster**:

```yaml
apiVersion: inference.networking.x-k8s.io/v1alpha2
kind: InferencePool
metadata:
  name: llm-pool
spec:
  selector:
    matchLabels:
      app: vllm          # selects pods — local cluster only
  targetPortNumber: 8000
```

The Endpoint Picker Policy (EPP) sidecar runs inside the gateway pod and communicates with backends via cluster-internal DNS. There is no mechanism to:
- Reference pods in a different cluster
- Use `ExternalName` services as pool members
- Federate pools across clusters

The project roadmap (as of April 2026) has no multi-cluster federation planned. Envoy AI Gateway is **single-cluster only**.

### 2.2 Why K8GB Was Chosen

[K8GB](https://www.k8gb.io/) is a Kubernetes-native Global Server Load Balancer that:
- Runs a controller in **each** cluster
- Controllers peer over a shared external DNS zone
- Publishes weighted DNS A records based on per-cluster health and weight
- Weight can be patched dynamically via the `Gslb` CRD — enabling metric-driven routing
- Supports CoreDNS (local), Route53, Cloudflare, NS1, Infoblox as the DNS backend
- Provides built-in health checking (removes a cluster from DNS if its endpoint fails)

---

## 3. Architecture Overview

```
                    ┌──────────────────────────────────────┐
                    │     Client (curl / application)      │
                    │   GET llm.gslb.poc.internal          │
                    └──────────────┬───────────────────────┘
                                   │ DNS lookup
                    ┌──────────────▼───────────────────────┐
                    │     CoreDNS (gslb.poc.internal zone)  │
                    │   llm  60  IN  A  <cluster-1-ip>  40% │
                    │            IN  A  <cluster-2-ip>  35% │
                    │            IN  A  <cluster-3-ip>  20% │
                    │            IN  A  <cluster-4-ip>   5% │
                    └──────────────────────────────────────┘
                         K8GB controllers update weights
                         every 15 s via DNS zone edit

     ┌───────────────┐  ┌───────────────┐  ┌───────────────┐  ┌───────────────┐
     │  cluster-1    │  │  cluster-2    │  │  cluster-3    │  │  cluster-4    │
     │               │  │               │  │               │  │               │
     │  ┌─────────┐  │  │  ┌─────────┐  │  │  ┌─────────┐  │  │  ┌─────────┐  │
     │  │kgateway │  │  │  │kgateway │  │  │  │kgateway │  │  │  │kgateway │  │
     │  │HTTPRoute│  │  │  │HTTPRoute│  │  │  │HTTPRoute│  │  │  │HTTPRoute│  │
     │  └────┬────┘  │  │  └────┬────┘  │  │  └────┬────┘  │  │  └────┬────┘  │
     │       │       │  │       │       │  │       │       │  │       │       │
     │  ┌────▼────┐  │  │  ┌────▼────┐  │  │  ┌────▼────┐  │  │  ┌────▼────┐  │
     │  │  vLLM   │  │  │  │  vLLM   │  │  │  │  vLLM   │  │  │  │  vLLM   │  │
     │  │  :8000  │  │  │  │  :8000  │  │  │  │  :8000  │  │  │  │  :8000  │  │
     │  └─────────┘  │  │  └─────────┘  │  │  └─────────┘  │  │  └─────────┘  │
     │               │  │               │  │               │  │               │
     │  ┌─────────┐  │  │  ┌─────────┐  │  │  ┌─────────┐  │  │  ┌─────────┐  │
     │  │  DCGM   │  │  │  │  DCGM   │  │  │  │  DCGM   │  │  │  │  DCGM   │  │
     │  │exporter │  │  │  │exporter │  │  │  │exporter │  │  │  │exporter │  │
     │  └─────────┘  │  │  └─────────┘  │  │  └─────────┘  │  │  └─────────┘  │
     │               │  │               │  │               │  │               │
     │  ┌─────────┐  │  │  ┌─────────┐  │  │  ┌─────────┐  │  │  ┌─────────┐  │
     │  │  token  │  │  │  │  token  │  │  │  │  token  │  │  │  │  token  │  │
     │  │ metrics │  │  │  │ metrics │  │  │  │ metrics │  │  │  │ metrics │  │
     │  └─────────┘  │  │  └─────────┘  │  │  └─────────┘  │  │  └─────────┘  │
     │               │  │               │  │               │  │               │
     │  ┌─────────┐  │  │  ┌─────────┐  │  │  ┌─────────┐  │  │  ┌─────────┐  │
     │  │  K8GB   │  │  │  │  K8GB   │  │  │  │  K8GB   │  │  │  │  K8GB   │  │
     │  │  ctrl   │◄─┼──┼──►  ctrl   │◄─┼──┼──►  ctrl   │◄─┼──┼──►  ctrl   │  │
     │  └─────────┘  │  │  └─────────┘  │  │  └─────────┘  │  │  └─────────┘  │
     │               │  │               │  │               │  │               │
     │  ┌─────────┐  │  │  ┌─────────┐  │  │  ┌─────────┐  │  │  ┌─────────┐  │
     │  │ weight  │  │  │  │ weight  │  │  │  │ weight  │  │  │  │ weight  │  │
     │  │ updater │  │  │  │ updater │  │  │  │ updater │  │  │  │ updater │  │
     │  └─────────┘  │  │  └─────────┘  │  │  └─────────┘  │  │  └─────────┘  │
     │   1× GPU H100 │  │   1× GPU H100 │  │   1× GPU H100 │  │   1× GPU H100 │
     └───────────────┘  └───────────────┘  └───────────────┘  └───────────────┘
              ▲                  ▲                  ▲                  ▲
              └──────────────────┴──────────────────┴──────────────────┘
                        ArgoCD hub applies ApplicationSet
                        (matrix: 4 clusters × component catalog)
```

---

## 4. Component Reference

### 4.1 kind + GPU Device Plugin

Each cluster is a single-node [kind](https://kind.sigs.k8s.io/) cluster. The host node has one NVIDIA GPU passed through via `nvidia-container-toolkit`. The kind node config mounts the device plugin socket:

```yaml
# kind-cluster.yaml
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
nodes:
  - role: control-plane
    extraMounts:
      - hostPath: /dev/nvidia0
        containerPath: /dev/nvidia0
      - hostPath: /usr/local/nvidia
        containerPath: /usr/local/nvidia
    extraPortMappings:
      - containerPort: 30080   # kgateway NodePort
        hostPort: <cluster-N-port>
        protocol: TCP
```

One kind cluster per GPU. All 4 clusters run on the same host (or 4 different hosts if GPUs are distributed).

### 4.2 GPU Operator

Deployed via the existing aicr_argocd catalog chart. Provides:
- NVIDIA device plugin (makes GPU visible as `nvidia.com/gpu` resource)
- DCGM Exporter (`dcgm-exporter` DaemonSet) — exposes `DCGM_FI_DEV_GPU_UTIL`, `DCGM_FI_DEV_FB_USED`, `DCGM_FI_DEV_FB_FREE` on `:9400/metrics`
- MIG configuration (not used in this POC — single full GPU per cluster)

**Source:** `aicr_argocd/catalog/gpu-operator/` (existing)  
**Sync wave:** 0

### 4.3 vLLM

OpenAI-compatible inference server. Deployed via the existing aicr_argocd vLLM Helm chart.

Key configuration per cluster:
```yaml
# values override
vllm:
  model: /models/llm          # model path on shared NFS or baked into image
  port: 8000
  tensorParallelSize: 1       # 1 GPU per cluster
  gpuMemoryUtilization: 0.85
  maxModelLen: 8192
  enableAutoToolChoice: true
  toolCallParser: openai
  resources:
    limits:
      nvidia.com/gpu: "1"
```

Exposed inside the cluster as `ClusterIP` service `vllm-svc:8000`. kgateway routes external traffic to it.

**Source:** `aicr_argocd/catalog/vllm/` (existing)  
**Sync wave:** 15

### 4.4 kgateway

In-cluster Kubernetes-native API Gateway (already in aicr_argocd catalog). Provides an `HTTPRoute` that:
- Listens on `NodePort 30080` (reachable from outside the kind cluster)
- Routes `/*` to the `vllm-svc:8000` backend
- Adds `X-Cluster-ID` response header for debugging

```yaml
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: llm-route
spec:
  parentRefs:
    - name: llm-gateway
  rules:
    - matches:
        - path:
            type: PathPrefix
            value: /
      backendRefs:
        - name: vllm-svc
          port: 8000
```

**Source:** `aicr_argocd/catalog/kgateway/` (existing)  
**Sync wave:** 10

### 4.5 Prometheus

Scrapes DCGM exporter and token-metrics-exporter. Already in aicr_argocd catalog. ServiceMonitor CRs are deployed alongside each exporter.

**Source:** `aicr_argocd/catalog/prometheus/` (existing)  
**Sync wave:** 5

### 4.6 token-metrics-exporter (NEW)

A lightweight Python service that polls the vLLM `/metrics` endpoint every 10 seconds and re-exposes a curated subset as a Prometheus-compatible `/metrics` endpoint.

**Metrics exposed:**

| Metric | Source | Meaning |
|--------|--------|---------|
| `llm_requests_running` | `vllm:num_requests_running` | Active inference requests right now |
| `llm_requests_waiting` | `vllm:num_requests_waiting` | Requests queued, not yet scheduled |
| `llm_gpu_cache_usage` | `vllm:gpu_cache_usage_perc` | KV cache occupancy (0.0–1.0) |
| `llm_tokens_per_second` | derived from `vllm:generation_tokens_total` delta | Generation throughput |

**Implementation** (`token-metrics-exporter/main.py`, ~80 lines):

```python
import time, requests
from prometheus_client import start_http_server, Gauge

VLLM_URL = "http://vllm-svc:8000/metrics"
SCRAPE_INTERVAL = 10

g_running  = Gauge("llm_requests_running",   "Active vLLM requests")
g_waiting  = Gauge("llm_requests_waiting",   "Queued vLLM requests")
g_cache    = Gauge("llm_gpu_cache_usage",    "KV cache occupancy fraction")
g_tps      = Gauge("llm_tokens_per_second",  "Token generation throughput")

def scrape():
    prev_tokens, prev_time = 0, time.time()
    while True:
        try:
            lines = requests.get(VLLM_URL, timeout=5).text.splitlines()
            metrics = {}
            for line in lines:
                if line.startswith("#"): continue
                parts = line.split()
                if len(parts) == 2:
                    metrics[parts[0]] = float(parts[1])

            g_running.set(metrics.get("vllm:num_requests_running", 0))
            g_waiting.set(metrics.get("vllm:num_requests_waiting", 0))
            g_cache.set(metrics.get("vllm:gpu_cache_usage_perc", 0))

            now = time.time()
            cur_tokens = metrics.get("vllm:generation_tokens_total", 0)
            tps = (cur_tokens - prev_tokens) / max(now - prev_time, 1)
            g_tps.set(max(tps, 0))
            prev_tokens, prev_time = cur_tokens, now
        except Exception as e:
            print(f"scrape error: {e}")
        time.sleep(SCRAPE_INTERVAL)

if __name__ == "__main__":
    start_http_server(9091)
    scrape()
```

**Source:** `aicr_argocd/catalog/llm-metrics/` (new)  
**Sync wave:** 18

### 4.7 K8GB Controller (NEW)

K8GB runs a controller in each cluster. Controllers peer by writing and reading TXT records in the shared DNS zone (`gslb.poc.internal`). Each controller:
1. Reads the `Gslb` CR in its cluster
2. Health-checks its local endpoint (kgateway NodePort)
3. Writes its health + weight as a DNS TXT record
4. Reads peers' TXT records and synthesizes the weighted A record set
5. Publishes the final A records to CoreDNS (or Route53/Cloudflare)

The `Gslb` CR defines what to expose:

```yaml
apiVersion: k8gb.absa.oss/v1beta1
kind: Gslb
metadata:
  name: llm-gslb
  namespace: llm
spec:
  ingress:
    rules:
      - host: llm.gslb.poc.internal
        http:
          paths:
            - path: /
              pathType: Prefix
              backend:
                service:
                  name: kgateway-svc   # local NodePort service
                  port:
                    number: 30080
  strategy:
    type: roundRobin           # base strategy; weight-updater overrides weights
    dnsTtlSeconds: 30
    splitBrainThresholdSeconds: 300
```

**Source:** `aicr_argocd/catalog/k8gb/` (new)  
**Sync wave:** 20

### 4.8 weight-updater (NEW)

A controller (Python, ~120 lines) that runs in each cluster, queries local Prometheus, computes a routing weight, and patches the `Gslb` CR every 15 seconds.

**Routing weight algorithm:**

```
gpu_util    = DCGM_FI_DEV_GPU_UTIL (0–100)
cache_usage = llm_gpu_cache_usage  (0.0–1.0)
req_waiting = llm_requests_waiting (count)

# Pressure score: 0 = idle, 100 = fully saturated
pressure = (gpu_util * 0.6) + (cache_usage * 100 * 0.3) + (min(req_waiting, 10) * 10 * 0.1)

# Weight: higher weight = more traffic (inverse of pressure)
weight = max(1, int(100 - pressure))
```

The weight is then patched onto the `Gslb` CR:

```python
import subprocess, json, time, requests

PROM = "http://prometheus-svc:9090"
INTERVAL = 15

def query(metric):
    r = requests.get(f"{PROM}/api/v1/query", params={"query": metric}, timeout=5)
    result = r.json()["data"]["result"]
    return float(result[0]["value"][1]) if result else 0.0

def compute_weight():
    gpu_util    = query("DCGM_FI_DEV_GPU_UTIL")
    cache_usage = query("llm_gpu_cache_usage")
    req_waiting = query("llm_requests_waiting")
    pressure    = (gpu_util * 0.6) + (cache_usage * 100 * 0.3) + (min(req_waiting, 10) * 10 * 0.1)
    return max(1, int(100 - pressure))

def patch_gslb(weight):
    patch = {"spec": {"strategy": {"weight": weight}}}
    subprocess.run([
        "kubectl", "patch", "gslb", "llm-gslb", "-n", "llm",
        "--type=merge", "--patch", json.dumps(patch)
    ], check=True)

while True:
    try:
        w = compute_weight()
        patch_gslb(w)
        print(f"weight updated: {w}")
    except Exception as e:
        print(f"error: {e}")
    time.sleep(INTERVAL)
```

**Source:** `aicr_argocd/catalog/llm-metrics/` (alongside token-metrics-exporter)  
**Sync wave:** 25

---

## 5. Extending aicr_argocd

### 5.1 Repository Layout (changes in bold)

```
aicr_argocd/
├── clusters/
│   ├── cluster-1.yaml          existing pattern
│   ├── cluster-2.yaml          NEW
│   ├── cluster-3.yaml          NEW
│   └── cluster-4.yaml          NEW
├── catalog/
│   ├── gpu-operator/           existing — no changes
│   ├── prometheus/             existing — no changes
│   ├── vllm/                   existing — no changes
│   ├── kgateway/               existing — no changes
│   ├── k8gb/                   NEW
│   │   ├── Chart.yaml
│   │   ├── values.yaml
│   │   └── templates/
│   │       ├── gslb.yaml
│   │       ├── coredns-configmap.yaml
│   │       └── rbac.yaml
│   └── llm-metrics/            NEW
│       ├── Chart.yaml
│       ├── values.yaml
│       └── templates/
│           ├── token-exporter-deployment.yaml
│           ├── token-exporter-service.yaml
│           ├── token-exporter-servicemonitor.yaml
│           ├── weight-updater-deployment.yaml
│           └── weight-updater-rbac.yaml
└── appsets/
    ├── (existing appsets)
    └── llm-multicluster.yaml   NEW — matrix generator
```

### 5.2 ApplicationSet: llm-multicluster.yaml

Uses a matrix generator to apply the full LLM stack to all 4 clusters in the correct wave order:

```yaml
apiVersion: argoproj.io/v1alpha1
kind: ApplicationSet
metadata:
  name: llm-multicluster
  namespace: argocd
spec:
  generators:
    - matrix:
        generators:
          - list:
              elements:
                - cluster: cluster-1
                  server: https://cluster-1-api:6443
                  nodeIP: 10.0.0.1
                - cluster: cluster-2
                  server: https://cluster-2-api:6443
                  nodeIP: 10.0.0.2
                - cluster: cluster-3
                  server: https://cluster-3-api:6443
                  nodeIP: 10.0.0.3
                - cluster: cluster-4
                  server: https://cluster-4-api:6443
                  nodeIP: 10.0.0.4
          - list:
              elements:
                - app: gpu-operator
                  wave: "0"
                  chart: catalog/gpu-operator
                - app: prometheus
                  wave: "5"
                  chart: catalog/prometheus
                - app: kgateway
                  wave: "10"
                  chart: catalog/kgateway
                - app: vllm
                  wave: "15"
                  chart: catalog/vllm
                - app: llm-metrics
                  wave: "18"
                  chart: catalog/llm-metrics
                - app: k8gb
                  wave: "20"
                  chart: catalog/k8gb
  template:
    metadata:
      name: "{{cluster}}-{{app}}"
      annotations:
        argocd.argoproj.io/sync-wave: "{{wave}}"
    spec:
      project: default
      source:
        repoURL: https://github.com/sandeepatarmada/aicr_argocd
        targetRevision: HEAD
        path: "{{chart}}"
        helm:
          values: |
            clusterID: "{{cluster}}"
            nodeIP: "{{nodeIP}}"
      destination:
        server: "{{server}}"
        namespace: llm
      syncPolicy:
        automated:
          prune: true
          selfHeal: true
        syncOptions:
          - CreateNamespace=true
```

### 5.3 Sync Wave Summary

| Wave | Component | Dependency |
|------|-----------|------------|
| 0 | GPU Operator | none |
| 5 | Prometheus | GPU Operator (scrapes DCGM) |
| 10 | kgateway | none |
| 15 | vLLM | GPU Operator (device plugin must be ready) |
| 18 | llm-metrics (token exporter) | vLLM running |
| 20 | K8GB | Prometheus (health checks), kgateway (endpoint) |
| 25 | weight-updater | K8GB (Gslb CR must exist), Prometheus |

---

## 6. DNS Design

### 6.1 Local POC (all clusters on one host)

Run a dedicated CoreDNS instance with the etcd backend as the shared DNS zone:

```
                ┌────────────────────────────────────────┐
                │  CoreDNS  (host network, port 53)      │
                │  zone: gslb.poc.internal               │
                │  backend: etcd (localhost:2379)        │
                └────────────────────────────────────────┘
                         ▲            ▲
          K8GB writes    │            │  K8GB peers read
          local weight   │            │  other clusters' TXT records
                    ┌────┘            └────┐
              cluster-1 K8GB         cluster-2 K8GB
              (via host network)     (via host network)
```

Each kind cluster resolves `gslb.poc.internal` by forwarding to the host CoreDNS. Configure each cluster's `coredns` ConfigMap to forward:

```
gslb.poc.internal {
    forward . <host-ip>:53
}
```

K8GB is configured with:
```yaml
dnsZoneName: gslb.poc.internal
edgeDNSServers:
  - host: <host-ip>
    port: 53
exposeIngressAnnotation: "k8gb.io/enabled"
extGslbClustersGeoTags: "cluster-1,cluster-2,cluster-3,cluster-4"
```

### 6.2 Multi-Host / Production

Replace CoreDNS + etcd with Route53 or Cloudflare:
- Create a delegated zone `gslb.poc.internal` → Route53 hosted zone
- Each K8GB controller is given Route53 credentials via an IAM role or secret
- K8GB writes weighted A records directly to Route53
- No shared etcd needed — K8GB peers via DNS TXT records in the same zone

---

## 7. Traffic Flow (Step by Step)

```
Client
  │
  ├─1─► DNS lookup: llm.gslb.poc.internal
  │         CoreDNS returns weighted A records:
  │         cluster-1: 10.0.0.1  weight=80
  │         cluster-2: 10.0.0.2  weight=60
  │         cluster-3: 10.0.0.3  weight=30
  │         cluster-4: 10.0.0.4  weight=10
  │         TTL=30s
  │
  ├─2─► HTTP POST 10.0.0.1:30080/v1/chat/completions
  │         hits kgateway NodePort on cluster-1
  │
  ├─3─► kgateway HTTPRoute forwards to vllm-svc:8000
  │
  ├─4─► vLLM processes request, streams response tokens
  │
  └─5─► Response back to client
         X-Cluster-ID: cluster-1  (debug header)

Meanwhile (every 15s per cluster):
  weight-updater ──► Prometheus query (GPU util, cache, queue)
                 ──► compute pressure score
                 ──► kubectl patch gslb llm-gslb --patch '{"spec":{"strategy":{"weight":N}}}'
                 ──► K8GB controller sees CR change
                 ──► K8GB writes new TXT record to CoreDNS zone
                 ──► CoreDNS re-serves updated A record weights (TTL=30s)
```

---

## 8. Implementation Phases

### Phase 1 — Foundation (Day 1)

**Goal:** 4 independent clusters, each serving LLM traffic.

Steps:
1. Install `nvidia-container-toolkit` on host, configure `/etc/docker/daemon.json` with NVIDIA runtime
2. Create 4 kind clusters with `kind create cluster --config kind-cluster-N.yaml`
3. Register each cluster in ArgoCD hub: `argocd cluster add <context>`
4. Apply `llm-multicluster.yaml` ApplicationSet to ArgoCD hub
5. Wait for waves 0 → 15 to sync (GPU Operator → Prometheus → kgateway → vLLM)
6. Smoke test each cluster independently:
   ```bash
   curl http://10.0.0.1:30080/v1/chat/completions \
     -H "Content-Type: application/json" \
     -d '{"model":"llm","messages":[{"role":"user","content":"ping"}]}'
   ```

**Done when:** All 4 clusters return valid `/v1/chat/completions` responses.

### Phase 2 — Metrics (Day 1–2)

**Goal:** GPU and token metrics visible in Prometheus on each cluster.

Steps:
1. Verify DCGM exporter scrape: `kubectl port-forward ds/dcgm-exporter 9400:9400` → confirm `DCGM_FI_DEV_GPU_UTIL` in output
2. Deploy llm-metrics chart (wave 18 auto-syncs)
3. Verify token exporter: `kubectl port-forward deploy/token-metrics-exporter 9091:9091` → confirm `llm_requests_running` in output
4. Check Prometheus targets UI — both DCGM and token exporter should be `UP`
5. Run a load test against one cluster and confirm `llm_gpu_cache_usage` rises

**Done when:** `DCGM_FI_DEV_GPU_UTIL` and `llm_requests_running` are queryable in each cluster's Prometheus.

### Phase 3 — K8GB + Global DNS (Day 2)

**Goal:** `llm.gslb.poc.internal` resolves and routes to a live cluster.

Steps:
1. Deploy CoreDNS + etcd on the host (or configure Route53 delegated zone)
2. Patch each cluster's CoreDNS ConfigMap to forward `gslb.poc.internal` to host CoreDNS
3. Deploy K8GB chart (wave 20 auto-syncs)
4. Verify K8GB controllers can reach each other via DNS TXT peer records:
   ```bash
   dig TXT k8gb.poc.cluster-1.gslb.poc.internal @<host-ip>
   ```
5. Verify the GSLB A record appears:
   ```bash
   dig llm.gslb.poc.internal @<host-ip>
   # Should return A records for all healthy clusters
   ```
6. Test request via GSLB hostname:
   ```bash
   curl http://llm.gslb.poc.internal/v1/chat/completions ...
   ```

**Done when:** Requests to `llm.gslb.poc.internal` are served by different clusters across multiple calls (DNS round-robin).

### Phase 4 — Dynamic Weight-Updater (Day 2–3)

**Goal:** DNS weights shift automatically in response to GPU load.

Steps:
1. Deploy weight-updater (wave 25 auto-syncs)
2. Baseline: run `kubectl logs -f deploy/weight-updater -n llm` on all clusters — weights should all be near 100 (idle)
3. Load test: run `k6` or `hey` against cluster-1's direct NodePort to saturate its GPU
   ```bash
   hey -n 500 -c 20 -m POST \
     -H "Content-Type: application/json" \
     -d '{"model":"llm","messages":[{"role":"user","content":"Write a 500-word essay"}]}' \
     http://10.0.0.1:30080/v1/chat/completions
   ```
4. Watch cluster-1's weight-updater log: weight should drop from ~100 toward ~10–20
5. Dig the GSLB record repeatedly — cluster-1's weight should decrease, others increase
6. Point `hey` at the GSLB hostname — confirm requests shift away from cluster-1 automatically

**Done when:** DNS weights respond to GPU saturation within one 15s + 30s TTL cycle (45s total lag).

### Phase 5 — ArgoCD Integration + Teardown Proof (Day 3)

**Goal:** Fully declarative. Destroy and redeploy from scratch via ArgoCD.

Steps:
1. Delete all 4 kind clusters: `kind delete cluster --name cluster-N`
2. Recreate clusters and re-register in ArgoCD
3. Re-apply only the `llm-multicluster.yaml` ApplicationSet — everything else auto-syncs
4. Confirm full stack comes up in wave order with zero manual intervention
5. Document the single-command bootstrap: `kubectl apply -f appsets/llm-multicluster.yaml`

**Done when:** Full stack recovers from zero with one `kubectl apply`.

---

## 9. Demo Script

The following sequence demonstrates the key value props in ~15 minutes.

### 9.1 Show the baseline (5 min)

```bash
# Show 4 clusters registered in ArgoCD
argocd cluster list

# Show all apps green
argocd app list | grep llm

# Show DNS round-robins evenly (4 clusters, ~equal weights)
for i in $(seq 1 8); do
  dig +short llm.gslb.poc.internal | head -1
done
# Expected: alternating IPs from all 4 clusters

# Show even GPU utilization (~5% idle)
for cluster in cluster-1 cluster-2 cluster-3 cluster-4; do
  kubectl --context $cluster exec -n llm ds/dcgm-exporter -- \
    curl -s localhost:9400/metrics | grep DCGM_FI_DEV_GPU_UTIL
done
```

### 9.2 Saturate one cluster (3 min)

```bash
# Blast cluster-1's direct endpoint with long-context requests
hey -n 200 -c 16 -m POST \
  -H "Content-Type: application/json" \
  -d '{"model":"llm","messages":[{"role":"user","content":"Write a 1000-word story"}],"max_tokens":1024}' \
  http://10.0.0.1:30080/v1/chat/completions &

# Watch cluster-1 GPU util climb
watch -n2 'kubectl --context cluster-1 exec -n llm ds/dcgm-exporter -- \
  curl -s localhost:9400/metrics | grep DCGM_FI_DEV_GPU_UTIL'
```

### 9.3 Watch DNS re-route (3 min)

```bash
# Watch weight-updater on cluster-1 reduce its weight
kubectl --context cluster-1 logs -f -n llm deploy/weight-updater
# Expected: "weight updated: 75" → "weight updated: 40" → "weight updated: 12"

# Watch DNS weights shift (repeat dig, note cluster-1 IP appears less)
for i in $(seq 1 20); do
  dig +short llm.gslb.poc.internal | head -1
  sleep 3
done
# Expected: cluster-1 IP appears only 1-2× out of 20 (vs 5× before saturation)
```

### 9.4 Kill a cluster — failover (2 min)

```bash
# Stop vLLM on cluster-3
kubectl --context cluster-3 scale -n llm deploy/vllm --replicas=0

# K8GB health check detects failure within 30s, removes cluster-3 from DNS
dig llm.gslb.poc.internal
# Expected: cluster-3 IP gone from A records

# Restore
kubectl --context cluster-3 scale -n llm deploy/vllm --replicas=1
# cluster-3 returns to DNS within ~60s
```

---

## 10. Trade-offs and Limitations

| Topic | Trade-off |
|-------|-----------|
| **DNS TTL lag** | 30s TTL + 15s weight update cycle = up to 45s for routing to fully shift. Acceptable for LLM workloads (requests are long, not microsecond-sensitive). Reduce TTL to 10s for faster response at the cost of more DNS queries. |
| **Sticky sessions** | DNS round-robin has no session affinity. Streaming responses (SSE) work fine since a single TCP connection is not re-routed mid-stream. New conversations may land on different clusters. |
| **Weight-updater RBAC** | The weight-updater pod needs `patch` on the `Gslb` CRD. RBAC is scoped to the `llm` namespace. |
| **K8GB peer discovery** | K8GB controllers discover each other via DNS TXT records. In a multi-host setup each host must be able to reach the shared DNS zone. In a kind-on-one-host setup, all clusters share the host network. |
| **Model consistency** | All 4 clusters serve the same model. If models differ (A/B test), add a `model` label to the `Gslb` CR and deploy separate `Gslb` objects per model variant. |
| **kind GPU passthrough** | Requires `nvidia-container-toolkit` ≥ 1.14 and Docker runtime configured with NVIDIA as default. Does not work with containerd-only kind setups without extra config. |
| **Envoy AI Gateway** | Could be used as the in-cluster gateway (instead of kgateway) for advanced features like token-rate limiting, PII masking, or per-model routing within a single cluster. It is not used for cross-cluster routing. |

---

## 11. Future Extensions

- **Per-model routing:** Add a second `Gslb` CR for `llm-fast.gslb.poc.internal` pointing to clusters running a smaller/quantized model. Route short-context requests there.
- **Envoy AI Gateway inside each cluster:** Replace kgateway with Envoy AI Gateway for per-cluster features (semantic caching, guardrails, token budgets) while K8GB handles the cross-cluster layer.
- **Autoscaling:** K8GB weight can drive a Kubernetes HPA external metrics adapter — when weight drops below 20, scale out another vLLM replica (if resources allow).
- **Observability:** Add Grafana dashboards showing per-cluster GPU util, token throughput, and DNS weight over time. Correlate routing shifts with latency metrics.
- **Multi-region:** Replace CoreDNS + etcd with Route53 and deploy clusters across AWS regions. K8GB supports geolocation-aware routing — direct EU clients to EU clusters.
