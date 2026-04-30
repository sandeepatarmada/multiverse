# Multi-Cluster LLM Inference POC — Architecture Document

**Status:** Planning  
**Date:** 2026-04-30  
**Author:** Sandeep Sharma  
**Repo base:** [sandeepatarmada/aicr_argocd](https://github.com/sandeepatarmada/aicr_argocd)

---

## 1. Problem Statement

We want a single, globally load-balanced LLM inference endpoint backed by multiple GPU clusters. Clients send one request to one URL — the system decides which cluster and which model serves it, based on real-time load.

Requirements:
- 2 clusters, each with 2 GPUs
- Each cluster hosts **two LLM endpoints** (one per GPU): a large model and a fast model
- **Envoy AI Gateway** routes within a cluster: picks the right model and the least-loaded replica
- **K8GB** routes across clusters: DNS-weighted GSLB based on per-cluster GPU pressure
- One unified global endpoint: `llm.gslb.poc.internal`
- Fully declarative, reproducible via ArgoCD from the aicr_argocd catalog

---

## 2. Why Two Layers of Routing

The design deliberately splits routing responsibilities across two tools, each doing what it is built for:

```
K8GB (cross-cluster, DNS layer)
  "Which cluster has spare capacity right now?"
  Decision frequency: every 15 s, propagates via DNS TTL 30 s
  Signal: cluster-level GPU utilization + queue depth

Envoy AI Gateway (in-cluster, L7 layer)
  "Which model does this request want, and which replica is least loaded?"
  Decision frequency: per request, sub-millisecond
  Signal: requested model name in JSON body, per-pod KV-cache occupancy via EPP
```

Neither tool can do the other's job:
- K8GB is DNS-based — it cannot inspect HTTP request bodies or route per-request in real time
- Envoy AI Gateway's InferencePool uses pod label selectors — it is single-cluster only, with no cross-cluster federation

---

## 3. Model Layout Per Cluster

Each cluster has 2 GPUs running two different models:

| GPU | Model | Size on disk | VRAM | Role |
|-----|-------|-------------|------|------|
| GPU 0 | **hypernova-60b** (MXFP4) | 34.2 GB | ~40 GB | Large model — high accuracy, higher latency |
| GPU 1 | **fast-llm** (e.g. Llama-3-8B-Instruct, bf16) | ~16 GB | ~18 GB | Fast model — lower accuracy, low latency |

Clients choose a model by setting `"model"` in the request body:
- `"model": "hypernova-60b"` → routed to GPU 0 vLLM
- `"model": "fast-llm"` → routed to GPU 1 vLLM

Envoy AI Gateway reads the `model` field and selects the correct `InferencePool`. When the large model's KV cache is saturated (>85%), the EPP can overflow requests to the fast model (configurable per `InferenceModel` priority class).

---

## 4. Architecture Overview

```
                    ┌──────────────────────────────────────────┐
                    │          Client (app / curl)             │
                    │   POST llm.gslb.poc.internal             │
                    │        {"model": "hypernova-60b", ...}   │
                    └──────────────┬───────────────────────────┘
                                   │ DNS lookup
                    ┌──────────────▼───────────────────────────┐
                    │   CoreDNS  (gslb.poc.internal zone)       │
                    │   llm  30  IN  A  10.0.0.1   weight=75   │
                    │            IN  A  10.0.0.2   weight=25   │
                    │   (K8GB updates weights every 15 s)       │
                    └───────────────┬──────────────────────────┘
                                    │
              ┌─────────────────────┴──────────────────────┐
              │  cluster-1 (2× GPU)                        │  cluster-2 (2× GPU)
              │                                            │
              │  ┌────────────────────────────────────┐   │  ┌─────────────────────────────────────┐
              │  │      Envoy AI Gateway               │   │  │      Envoy AI Gateway               │
              │  │  (single entry point, port 30080)   │   │  │  (single entry point, port 30080)   │
              │  │                                     │   │  │                                     │
              │  │  InferenceModel: hypernova-60b  ──► │   │  │  InferenceModel: hypernova-60b  ──► │
              │  │  InferenceModel: fast-llm       ──► │   │  │  InferenceModel: fast-llm       ──► │
              │  └──────┬─────────────────┬────────┘   │  │  └──────┬─────────────────┬────────┘   │
              │         │  EPP selects    │            │  │         │  EPP selects    │            │
              │    ┌────▼────┐      ┌────▼────┐        │  │    ┌────▼────┐      ┌────▼────┐        │
              │    │  vLLM   │      │  vLLM   │        │  │    │  vLLM   │      │  vLLM   │        │
              │    │hypernova│      │fast-llm │        │  │    │hypernova│      │fast-llm │        │
              │    │  GPU 0  │      │  GPU 1  │        │  │    │  GPU 0  │      │  GPU 1  │        │
              │    └─────────┘      └─────────┘        │  │    └─────────┘      └─────────┘        │
              │                                        │  │                                        │
              │    DCGM exporter (both GPUs)           │  │    DCGM exporter (both GPUs)           │
              │    token-metrics-exporter              │  │    token-metrics-exporter              │
              │    Prometheus                          │  │    Prometheus                          │
              │    K8GB controller ◄──────────────────────────► K8GB controller                   │
              │    weight-updater                      │  │    weight-updater                      │
              └────────────────────────────────────────┘  └────────────────────────────────────────┘
                          ▲                                              ▲
                          └──────────────────────────────────────────────┘
                                  ArgoCD hub — ApplicationSet
                                  (matrix: 2 clusters × component catalog)
```

---

## 5. Envoy AI Gateway — In-Cluster Routing

### 5.1 What it does in this architecture

Envoy AI Gateway is the single HTTP entry point inside each cluster. Every request to `POST /v1/chat/completions` lands here first. The gateway:

1. **Reads the `model` field** from the JSON request body
2. **Matches it to an `InferenceModel` CR** which declares which `InferencePool` (set of vLLM pods) to use
3. **Asks the EPP** (Endpoint Picker Policy) which pod in the pool to send to — EPP picks the pod with the lowest KV-cache pressure, not round-robin
4. **Proxies the request** to that pod, streaming the response back

### 5.2 Custom Resources

```
┌─────────────────────────────────────────────────────────────────────┐
│  AIGatewayRoute  (entry: /*  →  which InferencePool to consider)    │
│                                                                     │
│  InferenceModel: hypernova-60b                                      │
│    criticality: Critical                                            │
│    poolRef: hypernova-pool                                          │
│                                                                     │
│  InferenceModel: fast-llm                                           │
│    criticality: Standard                                            │
│    poolRef: fast-pool                                               │
│                                                                     │
│  InferencePool: hypernova-pool                                      │
│    selector: app=vllm, model=hypernova-60b                          │
│    targetPortNumber: 8000                                           │
│                                                                     │
│  InferencePool: fast-pool                                           │
│    selector: app=vllm, model=fast-llm                               │
│    targetPortNumber: 8000                                           │
└─────────────────────────────────────────────────────────────────────┘
```

**`InferenceModel` manifest (hypernova):**

```yaml
apiVersion: inference.networking.x-k8s.io/v1alpha2
kind: InferenceModel
metadata:
  name: hypernova-60b
  namespace: llm
spec:
  modelName: hypernova-60b        # must match "model" field in request JSON
  criticality: Critical           # this model is preferred; load-shed fast-llm first
  poolRef:
    name: hypernova-pool
```

**`InferencePool` manifest (hypernova):**

```yaml
apiVersion: inference.networking.x-k8s.io/v1alpha2
kind: InferencePool
metadata:
  name: hypernova-pool
  namespace: llm
spec:
  selector:
    matchLabels:
      app: vllm
      model: hypernova-60b        # selects only the hypernova vLLM pod
  targetPortNumber: 8000
  extensionRef:
    name: epp                     # EPP sidecar: picks pod by KV-cache headroom
```

**`InferencePool` manifest (fast-llm):**

```yaml
apiVersion: inference.networking.x-k8s.io/v1alpha2
kind: InferencePool
metadata:
  name: fast-pool
  namespace: llm
spec:
  selector:
    matchLabels:
      app: vllm
      model: fast-llm             # selects only the fast-llm vLLM pod
  targetPortNumber: 8000
  extensionRef:
    name: epp
```

### 5.3 EPP — Endpoint Picker Policy

The EPP is a sidecar deployed alongside Envoy AI Gateway. It maintains a live view of each vLLM pod's:
- `vllm:gpu_cache_usage_perc` — KV cache occupancy (0.0 to 1.0)
- `vllm:num_requests_running` — active inference requests
- `vllm:num_requests_waiting` — queued requests

For each incoming request, EPP picks the pod with the **lowest KV-cache pressure** in the pool — not round-robin. This means a pod that just freed up after a long request gets more traffic than a pod still saturated. This is the core value over a plain load balancer.

### 5.4 Overflow / Fallback Between Models

When `hypernova-60b` KV cache exceeds 85%, the EPP can be configured to overflow `Critical`-priority requests onto the `Standard` pool (fast-llm) rather than queue them. This is configured via the `InferenceModel` `criticality` field and the EPP's overflow policy:

```
request for "hypernova-60b"
  └─► hypernova-pool EPP: cache=91% → overflow threshold exceeded
       └─► fast-pool EPP: cache=20% → route here instead
            └─► response served by fast-llm (lower quality, but no timeout)
```

The client receives the response from fast-llm. The `model` field in the response reflects the actual model used (vLLM returns it from the served model name). This is visible in the demo.

### 5.5 What Envoy AI Gateway gives you that a plain HTTPRoute cannot

| Capability | Plain kgateway HTTPRoute | Envoy AI Gateway |
|---|---|---|
| Route by `model` field in request body | No (L7 path/header only) | Yes — reads JSON body |
| Load balance by KV-cache occupancy | No (round-robin only) | Yes — EPP per-request |
| Overflow to fallback model under load | No | Yes — criticality + pool overflow |
| Token-rate limiting per API key | No | Yes — built-in filter |
| Per-request token usage logging | No | Yes — logs prompt+completion tokens |
| PII / prompt guardrail filters | No | Yes — extensible filter chain |

---

## 6. K8GB — Cross-Cluster Routing

### 6.1 What it does in this architecture

K8GB runs a controller in each cluster. It does not inspect request bodies — it operates at the DNS layer, deciding which cluster gets the connection based on cluster-level health and weighted metrics.

Each K8GB controller:
1. Health-checks its local Envoy AI Gateway NodePort endpoint
2. Reads its computed weight (from the `weight-updater` via the `Gslb` CR)
3. Publishes its weight as a DNS TXT record in the shared `gslb.poc.internal` zone
4. Reads peer TXT records from other clusters
5. Synthesizes weighted A records and publishes them to CoreDNS

### 6.2 Routing decision split

```
Client request arrives
    │
    ├─► DNS lookup → CoreDNS returns weighted A records
    │   K8GB has decided: cluster-1 gets 75% of new connections
    │   (cluster-2 has high GPU util → lower weight)
    │
    ├─► TCP connects to cluster-1's Envoy AI Gateway (NodePort)
    │
    └─► Envoy AI Gateway decides: "model": "hypernova-60b"
        EPP picks: hypernova vLLM pod (KV cache at 40%, healthy)
```

### 6.3 Weight-updater — cluster-level routing signal

The `weight-updater` runs per cluster, queries Prometheus every 15 seconds, and patches the `Gslb` CR weight:

```python
# Cluster-level pressure score (0=idle, 100=saturated)
gpu0_util     = query("DCGM_FI_DEV_GPU_UTIL{gpu='0'}")
gpu1_util     = query("DCGM_FI_DEV_GPU_UTIL{gpu='1'}")
cache0        = query("llm_gpu_cache_usage{model='hypernova-60b'}")
cache1        = query("llm_gpu_cache_usage{model='fast-llm'}")
waiting_total = query("sum(llm_requests_waiting)")

avg_gpu_util  = (gpu0_util + gpu1_util) / 2
avg_cache     = (cache0 + cache1) / 2

pressure = (avg_gpu_util * 0.5) + (avg_cache * 100 * 0.35) + (min(waiting_total, 20) * 5 * 0.15)
weight   = max(1, int(100 - pressure))
# patch Gslb CR → K8GB → CoreDNS A record weight
```

Both GPUs in the cluster contribute to the pressure score. A cluster where both GPUs are at 90% util will have weight ~5; a cluster where both are idle will have weight ~100.

---

## 7. Full Component Stack Per Cluster

| Component | Role | Source | Sync Wave |
|---|---|---|---|
| GPU Operator | Device plugin + DCGM exporter | aicr_argocd catalog (existing) | 0 |
| Prometheus | Scrapes DCGM + token metrics | aicr_argocd catalog (existing) | 5 |
| vLLM (hypernova-60b) | Inference on GPU 0 | aicr_argocd catalog (existing, new values) | 15 |
| vLLM (fast-llm) | Inference on GPU 1 | aicr_argocd catalog (existing, new values) | 15 |
| token-metrics-exporter | Polls vLLM /metrics, re-exposes for Prometheus | New chart | 18 |
| Envoy AI Gateway | In-cluster model routing via InferencePool + EPP | New chart | 20 |
| K8GB | Cross-cluster DNS-based GSLB | New chart | 22 |
| weight-updater | Patches Gslb CR based on Prometheus metrics | New chart | 25 |

---

## 8. Extending aicr_argocd

### 8.1 Repository Layout

```
aicr_argocd/
├── clusters/
│   ├── cluster-1.yaml                  existing
│   └── cluster-2.yaml                  NEW
├── catalog/
│   ├── gpu-operator/                   existing — no changes
│   ├── prometheus/                     existing — no changes
│   ├── vllm/                           existing — parametrised for 2 instances
│   ├── envoy-ai-gateway/               NEW
│   │   ├── Chart.yaml
│   │   ├── values.yaml
│   │   └── templates/
│   │       ├── inferencepool-large.yaml
│   │       ├── inferencepool-fast.yaml
│   │       ├── inferencemodel-large.yaml
│   │       ├── inferencemodel-fast.yaml
│   │       ├── aigatewayroute.yaml
│   │       └── epp-deployment.yaml
│   ├── k8gb/                           NEW
│   │   ├── Chart.yaml
│   │   ├── values.yaml
│   │   └── templates/
│   │       └── gslb.yaml
│   └── llm-metrics/                    NEW
│       ├── Chart.yaml
│       ├── values.yaml
│       └── templates/
│           ├── token-exporter-deployment.yaml
│           ├── token-exporter-servicemonitor.yaml
│           ├── weight-updater-deployment.yaml
│           └── weight-updater-rbac.yaml
└── appsets/
    └── llm-multicluster.yaml           NEW — matrix generator
```

### 8.2 Two vLLM Instances Per Cluster

The existing vLLM chart is deployed twice per cluster with different values overrides:

```yaml
# cluster-1/vllm-hypernova-values.yaml
vllm:
  modelPath: /models/hypernova-60b
  port: 8000
  gpuIndices: "0"               # CUDA_VISIBLE_DEVICES=0
  tensorParallelSize: 1
  quantization: mxfp4
  podLabels:
    app: vllm
    model: hypernova-60b        # InferencePool selector key

# cluster-1/vllm-fast-values.yaml
vllm:
  modelPath: /models/fast-llm
  port: 8000
  gpuIndices: "1"               # CUDA_VISIBLE_DEVICES=1
  tensorParallelSize: 1
  podLabels:
    app: vllm
    model: fast-llm
```

### 8.3 ApplicationSet: llm-multicluster.yaml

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
          - list:
              elements:
                - app: gpu-operator
                  wave: "0"
                  chart: catalog/gpu-operator
                - app: prometheus
                  wave: "5"
                  chart: catalog/prometheus
                - app: vllm-hypernova
                  wave: "15"
                  chart: catalog/vllm
                  valuesFile: vllm-hypernova-values.yaml
                - app: vllm-fast
                  wave: "15"
                  chart: catalog/vllm
                  valuesFile: vllm-fast-values.yaml
                - app: llm-metrics
                  wave: "18"
                  chart: catalog/llm-metrics
                - app: envoy-ai-gateway
                  wave: "20"
                  chart: catalog/envoy-ai-gateway
                - app: k8gb
                  wave: "22"
                  chart: catalog/k8gb
                - app: weight-updater
                  wave: "25"
                  chart: catalog/llm-metrics
                  valuesFile: weight-updater-values.yaml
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
          valueFiles:
            - "{{valuesFile}}"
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

---

## 9. Request Routing — End to End

### 9.1 Normal path: both clusters healthy, GPUs idle

```
Client: POST llm.gslb.poc.internal/v1/chat/completions
        {"model": "hypernova-60b", "messages": [...]}

Step 1  DNS lookup
        CoreDNS returns:
          10.0.0.1  (cluster-1)  weight=90   ← both GPUs ~10% util
          10.0.0.2  (cluster-2)  weight=88

        Client resolves to 10.0.0.1 (cluster-1 wins this round)

Step 2  TCP → Envoy AI Gateway at 10.0.0.1:30080

Step 3  Envoy AI Gateway reads "model": "hypernova-60b"
        Matches → InferenceModel hypernova-60b → InferencePool hypernova-pool

Step 4  EPP queries hypernova-pool pods:
        pod/vllm-hypernova-abc:  gpu_cache=12%  requests_running=2
        (only one pod in pool, no choice needed — EPP confirms it is healthy)

Step 5  Request proxied to vllm-hypernova-abc:8000
        Response streamed back through Envoy AI Gateway → client
```

### 9.2 Load path: hypernova pool under pressure, overflow to fast-llm

```
Client: POST llm.gslb.poc.internal/v1/chat/completions
        {"model": "hypernova-60b", ...}

Step 1  DNS resolves to 10.0.0.1 (cluster-1, same as above)

Step 2  Envoy AI Gateway → InferencePool hypernova-pool

Step 3  EPP checks hypernova pod:
        pod/vllm-hypernova-abc:  gpu_cache=91%  requests_waiting=8
        → cache > overflow threshold (85%)

Step 4  EPP checks InferenceModel priority:
        hypernova-60b criticality=Critical
        → attempt overflow to fast-pool

Step 5  EPP checks fast-pool:
        pod/vllm-fast-xyz:  gpu_cache=18%  requests_running=1
        → healthy, route here

Step 6  Request served by fast-llm
        Response includes "model": "fast-llm" (actual served model)
        Client can detect the downgrade from the response model field
```

### 9.3 Failover path: cluster-1 GPU 0 dies

```
Step 1  GPU 0 on cluster-1 crashes → vllm-hypernova pod enters CrashLoopBackOff

Step 2  EPP health check fails for hypernova-pool in cluster-1
        hypernova-pool is marked unhealthy → no pods to serve

Step 3  K8GB health check: cluster-1 Envoy AI Gateway still up,
        but token-metrics-exporter reports hypernova KV cache = 0
        (pod not running → metrics go to 0)

Step 4  weight-updater: gpu0_util=0 but gpu_cache_usage metric missing
        → weight-updater detects missing scrape → sets weight to 1 (minimal)

Step 5  CoreDNS A record updates:
          10.0.0.1  (cluster-1)  weight=1
          10.0.0.2  (cluster-2)  weight=90

Step 6  New clients almost all land on cluster-2
        cluster-2 Envoy AI Gateway serves hypernova-60b normally
```

---

## 10. DNS Design

### 10.1 Local (both clusters on one host)

```
Host machine
  ├── CoreDNS (host network, :53) — zone: gslb.poc.internal
  ├── etcd (localhost:2379) — K8GB peer coordination backend
  ├── kind cluster-1 (docker network)
  │     K8GB reads/writes TXT via host CoreDNS
  └── kind cluster-2 (docker network)
        K8GB reads/writes TXT via host CoreDNS
```

Each kind cluster's CoreDNS ConfigMap forwards `gslb.poc.internal` to the host:

```
gslb.poc.internal {
    forward . <host-bridge-ip>:53
}
```

### 10.2 Multi-host / Production

Replace CoreDNS + etcd with Route53 or Cloudflare:
- Delegate `gslb.poc.internal` to Route53 hosted zone
- K8GB controllers in both clusters write weighted A records to Route53 directly (via IAM role or secret)
- No shared etcd — peers via DNS TXT records in the same zone

---

## 11. Metrics and Observability

### 11.1 Per-cluster Prometheus metrics

| Metric | Source | Used by |
|--------|--------|---------|
| `DCGM_FI_DEV_GPU_UTIL{gpu="0"}` | DCGM exporter | weight-updater |
| `DCGM_FI_DEV_GPU_UTIL{gpu="1"}` | DCGM exporter | weight-updater |
| `DCGM_FI_DEV_FB_USED` | DCGM exporter | dashboards |
| `llm_gpu_cache_usage{model="hypernova-60b"}` | token-metrics-exporter | weight-updater, dashboards |
| `llm_gpu_cache_usage{model="fast-llm"}` | token-metrics-exporter | weight-updater, dashboards |
| `llm_requests_running{model="*"}` | token-metrics-exporter | EPP (direct from vLLM) |
| `llm_requests_waiting{model="*"}` | token-metrics-exporter | weight-updater |
| `llm_tokens_per_second{model="*"}` | token-metrics-exporter | dashboards |
| `envoy_ai_gateway_tokens_total` | Envoy AI Gateway | cost attribution |
| `k8gb_gslb_healthy_records` | K8GB | alerting |

### 11.2 token-metrics-exporter

Polls `/metrics` on both vLLM pods every 10 seconds, relabels with `model=` label, exposes on `:9091/metrics`:

```python
import time, requests
from prometheus_client import start_http_server, Gauge

VLLM_ENDPOINTS = {
    "hypernova-60b": "http://vllm-hypernova-svc:8000/metrics",
    "fast-llm":      "http://vllm-fast-svc:8000/metrics",
}

g_cache   = Gauge("llm_gpu_cache_usage",   "KV cache occupancy", ["model"])
g_running = Gauge("llm_requests_running",  "Active requests",    ["model"])
g_waiting = Gauge("llm_requests_waiting",  "Queued requests",    ["model"])
g_tps     = Gauge("llm_tokens_per_second", "Token throughput",   ["model"])

prev = {}

def scrape():
    while True:
        for model, url in VLLM_ENDPOINTS.items():
            try:
                lines = requests.get(url, timeout=5).text.splitlines()
                m = {}
                for line in lines:
                    if line.startswith("#"): continue
                    parts = line.split()
                    if len(parts) == 2:
                        m[parts[0]] = float(parts[1])

                g_cache.labels(model=model).set(m.get("vllm:gpu_cache_usage_perc", 0))
                g_running.labels(model=model).set(m.get("vllm:num_requests_running", 0))
                g_waiting.labels(model=model).set(m.get("vllm:num_requests_waiting", 0))

                now = time.time()
                cur = m.get("vllm:generation_tokens_total", 0)
                if model in prev:
                    tps = (cur - prev[model][0]) / max(now - prev[model][1], 1)
                    g_tps.labels(model=model).set(max(tps, 0))
                prev[model] = (cur, now)
            except Exception as e:
                print(f"[{model}] scrape error: {e}")
        time.sleep(10)

if __name__ == "__main__":
    start_http_server(9091)
    scrape()
```

---

## 12. Implementation Phases

### Phase 1 — Foundation: 2 clusters, 2 GPUs each (Day 1)

1. Install `nvidia-container-toolkit` on host, configure Docker NVIDIA runtime
2. Create 2 kind clusters, each with 2 GPUs passed through
3. Deploy GPU Operator on both clusters (wave 0)
4. Deploy Prometheus on both clusters (wave 5)
5. Deploy both vLLM instances per cluster (wave 15):
   - `vllm-hypernova`: `CUDA_VISIBLE_DEVICES=0`, model=hypernova-60b
   - `vllm-fast`: `CUDA_VISIBLE_DEVICES=1`, model=fast-llm
6. Smoke test each model on each cluster directly:
   ```bash
   # hypernova on cluster-1
   curl http://10.0.0.1:<vllm-hypernova-nodeport>/v1/models
   # fast-llm on cluster-1
   curl http://10.0.0.1:<vllm-fast-nodeport>/v1/models
   ```

**Done when:** Both models respond on both clusters.

### Phase 2 — Envoy AI Gateway: in-cluster model routing (Day 1–2)

1. Deploy token-metrics-exporter (wave 18) — verify both model metrics appear in Prometheus
2. Deploy Envoy AI Gateway (wave 20):
   - `InferencePool` hypernova-pool → selects `app=vllm, model=hypernova-60b` pods
   - `InferencePool` fast-pool → selects `app=vllm, model=fast-llm` pods
   - `InferenceModel` for each, with EPP sidecar
3. Test model routing through the gateway:
   ```bash
   # Should be served by hypernova vLLM
   curl http://10.0.0.1:30080/v1/chat/completions \
     -d '{"model":"hypernova-60b","messages":[{"role":"user","content":"hi"}]}'

   # Should be served by fast-llm vLLM
   curl http://10.0.0.1:30080/v1/chat/completions \
     -d '{"model":"fast-llm","messages":[{"role":"user","content":"hi"}]}'
   ```
4. Saturate hypernova → verify overflow to fast-llm triggers (check `"model"` in response)

**Done when:** Single gateway endpoint routes to correct model per request, with overflow working.

### Phase 3 — K8GB: cross-cluster GSLB (Day 2)

1. Deploy CoreDNS + etcd on host (or configure Route53)
2. Patch each cluster's CoreDNS to forward `gslb.poc.internal` to host
3. Deploy K8GB (wave 22) on both clusters
4. Verify K8GB peer TXT records appear:
   ```bash
   dig TXT k8gb.poc.cluster-1.gslb.poc.internal @<host-ip>
   dig TXT k8gb.poc.cluster-2.gslb.poc.internal @<host-ip>
   ```
5. Verify GSLB A record:
   ```bash
   dig llm.gslb.poc.internal @<host-ip>
   # Should return both 10.0.0.1 and 10.0.0.2
   ```
6. Test end-to-end via GSLB hostname:
   ```bash
   curl http://llm.gslb.poc.internal/v1/chat/completions \
     -d '{"model":"hypernova-60b","messages":[{"role":"user","content":"hi"}]}'
   ```

**Done when:** Requests via `llm.gslb.poc.internal` land on different clusters across calls.

### Phase 4 — Dynamic weight-updater (Day 2–3)

1. Deploy weight-updater (wave 25) on both clusters
2. Baseline: both clusters idle → weights ~90–100, DNS roughly equal
3. Load test cluster-1 directly:
   ```bash
   hey -n 300 -c 20 -m POST -H "Content-Type: application/json" \
     -d '{"model":"hypernova-60b","messages":[{"role":"user","content":"Write a 500-word essay"}],"max_tokens":1024}' \
     http://10.0.0.1:30080/v1/chat/completions &
   ```
4. Watch cluster-1 weight drop:
   ```bash
   kubectl --context cluster-1 logs -f -n llm deploy/weight-updater
   # "weight updated: 90" → "weight updated: 45" → "weight updated: 12"
   ```
5. Verify DNS shifts: `dig llm.gslb.poc.internal` shows cluster-1 weight falling

**Done when:** DNS weights respond to GPU pressure within one 15s + 30s TTL cycle (~45s).

### Phase 5 — ArgoCD teardown and rebuild (Day 3)

1. Delete both kind clusters
2. Recreate clusters, re-register in ArgoCD
3. Apply only `llm-multicluster.yaml` ApplicationSet — everything else auto-syncs in wave order
4. Confirm full stack comes up with zero manual steps

**Done when:** `kubectl apply -f appsets/llm-multicluster.yaml` is the only command needed after cluster registration.

---

## 13. Demo Script (~20 minutes)

### 13.1 Setup view (2 min)

```bash
# ArgoCD shows 2 clusters × 8 apps = 16 Application objects, all green
argocd app list | grep llm

# Both models available on both clusters
curl http://llm.gslb.poc.internal/v1/models
# Returns: hypernova-60b, fast-llm
```

### 13.2 Model routing via Envoy AI Gateway (5 min)

```bash
# Request large model — response shows "model": "hypernova-60b"
curl -s http://llm.gslb.poc.internal/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"hypernova-60b","messages":[{"role":"user","content":"Explain transformers in 2 sentences"}]}' \
  | jq .model

# Request fast model — response shows "model": "fast-llm"
curl -s http://llm.gslb.poc.internal/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"fast-llm","messages":[{"role":"user","content":"What is 2+2?"}]}' \
  | jq .model
```

**Point to make:** single endpoint, model field drives routing — client does not need to know pod IPs or cluster locations.

### 13.3 EPP overflow demo (5 min)

```bash
# Saturate hypernova on cluster-1
hey -n 200 -c 16 ... http://10.0.0.1:30080/v1/chat/completions
  -d '{"model":"hypernova-60b", ...}'

# Now send a request via the global endpoint with model=hypernova-60b
# Watch response "model" field — when overflow triggers, it returns "fast-llm"
watch -n2 'curl -s http://llm.gslb.poc.internal/v1/chat/completions \
  -d '\''{\"model\":\"hypernova-60b\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}]}'\'' \
  | jq -r .model'

# Expected output: "hypernova-60b" ... "hypernova-60b" ... "fast-llm" (overflow)
```

**Point to make:** Envoy AI Gateway EPP sees KV-cache saturation and diverts to the fast model automatically — no code change, no client change.

### 13.4 Cross-cluster routing shift (5 min)

```bash
# Keep cluster-1 saturated from above
# Watch DNS weights update
watch -n5 'dig llm.gslb.poc.internal @<host-ip> | grep "IN A"'

# Expected: cluster-1 IP weight drops, cluster-2 IP weight rises
# New connections start landing on cluster-2

# Show weight-updater log on cluster-1
kubectl --context cluster-1 logs -f -n llm deploy/weight-updater
```

**Point to make:** K8GB + weight-updater provides a second safety valve — even if Envoy AI Gateway overflow absorbs some requests, badly overloaded clusters get fewer new connections at the DNS level.

### 13.5 Failover (3 min)

```bash
# Kill vLLM hypernova on cluster-2
kubectl --context cluster-2 scale -n llm deploy/vllm-hypernova --replicas=0

# K8GB health check removes cluster-2 from DNS within ~30s
dig llm.gslb.poc.internal @<host-ip>
# cluster-2 IP disappears from A records

# All traffic now goes to cluster-1 — no client errors
# Restore cluster-2
kubectl --context cluster-2 scale -n llm deploy/vllm-hypernova --replicas=1
# cluster-2 returns to DNS within ~60s once health check passes
```

---

## 14. Trade-offs and Limitations

| Topic | Detail |
|---|---|
| **DNS TTL lag** | 30s TTL + 15s weight-update cycle = up to 45s for routing shift. Long-running LLM requests are not re-routed mid-stream (TCP connection holds). Only new connections are affected. |
| **EPP KV-cache signal** | EPP reads vLLM `/metrics` directly from pods. If vLLM is overloaded and slow to respond to metric scrapes, EPP falls back to round-robin. |
| **Overflow quality** | Overflow from hypernova to fast-llm produces lower-quality responses. The response `model` field signals this, but clients may not be coded to handle it. Add a `X-Model-Downgraded: true` response header via an Envoy filter for better visibility. |
| **Single GPU per model** | Each model has one pod, one GPU. If that GPU fails, that model is unavailable in that cluster until K8GB shifts load to the other cluster. Adding a second GPU per model per cluster removes this single point of failure. |
| **kind GPU passthrough** | Requires `nvidia-container-toolkit ≥ 1.14` and Docker NVIDIA runtime. Containerd-only kind setups need extra configuration. |
| **weight-updater RBAC** | Needs `patch` on `Gslb` CRD in the `llm` namespace. Scoped to namespace, not cluster-wide. |

---

## 15. Summary: What Each Layer Owns

```
┌─────────────────────────────────────────────────────────────────┐
│  Layer          │  Tool               │  Decides                │
│─────────────────│─────────────────────│─────────────────────────│
│  Global / DNS   │  K8GB               │  Which cluster          │
│  In-cluster L7  │  Envoy AI Gateway   │  Which model / replica  │
│  Compute        │  vLLM × 2           │  Token generation       │
│  Metrics        │  DCGM + token-exp   │  Signals for above      │
│  Orchestration  │  ArgoCD AppSet      │  Lifecycle of all       │
└─────────────────────────────────────────────────────────────────┘
```

Each layer has a single, non-overlapping responsibility. Envoy AI Gateway is not asked to cross cluster boundaries; K8GB is not asked to inspect request bodies. The result is a system where each component does exactly what it was designed for.
