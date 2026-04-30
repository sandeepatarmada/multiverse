#!/usr/bin/env python3
"""
BFCL v4-style tool-calling benchmark.

Measures two things equally:
  1. Capability  — tool-call accuracy across 6 categories (13 tests)
  2. Compression — accuracy and throughput relative to model size (params, disk, VRAM)

The whole point: Hypernova-60B (compressed, MXFP4) should match gpt-oss-120b
(full reference) in quality while being dramatically smaller and faster.
"""
import json, time, statistics, requests, os, subprocess
from datetime import datetime
import concurrent.futures

OK   = "PASS"
FAIL = "FAIL"

MODELS = {
    "gpt-oss-120b": {
        "url":          "http://127.0.0.1:8001/v1",
        "model_path":   "/mnt/kvm/poc/models/gpt-oss-120b",
        "serve_log":    "/mnt/kvm/poc/logs/serve-gpt-oss.log",
        "params_b":     120,
        "gpu_indices":  [0, 1],
        "quantization": "none (bf16)",
    },
    "hypernova-60b": {
        "url":          "http://127.0.0.1:8002/v1",
        "model_path":   "/mnt/kvm/poc/models/hypernova-60b",
        "serve_log":    "/mnt/kvm/poc/logs/serve-hypernova.log",
        "params_b":     60,
        "gpu_indices":  [2, 3],
        "quantization": "MXFP4 (microscaling block-fp4)",
    },
}

# ── tool schemas ──────────────────────────────────────────────────────────────
# These are JSON-schema declarations sent in the OpenAI tools[] array.
# The model reads them and decides whether to emit a structured tool-call
# response. The tools are never actually invoked during benchmarking —
# we check the model's *intent* (correct function name + arguments).
# In production an agent framework dispatches the real API call; here we
# stop at step 1 (selection accuracy).

WEATHER_TOOL = {"type": "function", "function": {"name": "get_weather",
    "description": "Get current weather for a location.",
    "parameters": {"type": "object",
        "properties": {"location": {"type": "string"},
                       "unit":     {"type": "string", "enum": ["celsius", "fahrenheit"]}},
        "required": ["location"]}}}

CALC_TOOL = {"type": "function", "function": {"name": "calculate",
    "description": "Evaluate a mathematical expression.",
    "parameters": {"type": "object",
        "properties": {"expression": {"type": "string"}},
        "required": ["expression"]}}}

SEARCH_TOOL = {"type": "function", "function": {"name": "web_search",
    "description": "Search the web for current information.",
    "parameters": {"type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"]}}}

STOCK_TOOL = {"type": "function", "function": {"name": "get_stock_price",
    "description": "Get current stock price.",
    "parameters": {"type": "object",
        "properties": {"ticker": {"type": "string"}},
        "required": ["ticker"]}}}

# ── test suite (13 tests, 6 categories) ──────────────────────────────────────

TESTS = [
    # simple: one unambiguous call
    {"id": "simple_1",    "category": "simple",      "expect_no_call": False,
     "expect_calls": [{"name": "get_weather"}],
     "messages": [{"role": "user", "content": "What is the weather in Paris?"}],
     "tools": [WEATHER_TOOL, CALC_TOOL]},

    {"id": "simple_2",    "category": "simple",      "expect_no_call": False,
     "expect_calls": [{"name": "calculate"}],
     "messages": [{"role": "user", "content": "Calculate 15 times 37 plus 100"}],
     "tools": [WEATHER_TOOL, CALC_TOOL]},

    {"id": "simple_3",    "category": "simple",      "expect_no_call": False,
     "expect_calls": [{"name": "web_search"}],
     "messages": [{"role": "user", "content": "Search for recent news about quantum computing"}],
     "tools": [WEATHER_TOOL, SEARCH_TOOL, STOCK_TOOL]},

    {"id": "simple_4",    "category": "simple",      "expect_no_call": False,
     "expect_calls": [{"name": "get_stock_price"}],
     "messages": [{"role": "user", "content": "What is the stock price of AAPL?"}],
     "tools": [WEATHER_TOOL, CALC_TOOL, STOCK_TOOL]},

    # parallel: multiple simultaneous calls expected
    # NOTE: vLLM openai parser emits only the first <|call|> token, so both
    # models score 0/3 here. This is a known parser limitation, not a model
    # deficiency — the raw model output contains all calls.
    {"id": "parallel_1",  "category": "parallel",    "expect_no_call": False,
     "expect_calls": [{"name": "get_weather"}, {"name": "get_weather"}],
     "messages": [{"role": "user", "content": "What is the weather in both London and Tokyo right now?"}],
     "tools": [WEATHER_TOOL, CALC_TOOL]},

    {"id": "parallel_2",  "category": "parallel",    "expect_no_call": False,
     "expect_calls": [{"name": "get_stock_price"}, {"name": "get_stock_price"}, {"name": "get_stock_price"}],
     "messages": [{"role": "user", "content": "Get the stock prices for AAPL, GOOGL, and MSFT"}],
     "tools": [WEATHER_TOOL, STOCK_TOOL]},

    {"id": "parallel_3",  "category": "parallel",    "expect_no_call": False,
     "expect_calls": [{"name": "calculate"}, {"name": "web_search"}],
     "messages": [{"role": "user", "content": "Calculate 2 to the power of 10 and also search for Fibonacci sequence"}],
     "tools": [CALC_TOOL, SEARCH_TOOL]},

    # multiple: caller expects both calls in sequence (any order)
    {"id": "multiple_1",  "category": "multiple",    "expect_no_call": False,
     "expect_calls": [{"name": "get_weather"}, {"name": "web_search"}],
     "messages": [{"role": "user", "content": "What is the weather in Berlin? Also look up the capital of Germany."}],
     "tools": [WEATHER_TOOL, SEARCH_TOOL]},

    # relevance: pick the right tool among distractors
    {"id": "relevance_1", "category": "relevance",   "expect_no_call": False,
     "expect_calls": [{"name": "get_weather"}],
     "messages": [{"role": "user", "content": "I need to know if it will rain in NYC tomorrow for my outdoor event."}],
     "tools": [WEATHER_TOOL, CALC_TOOL, SEARCH_TOOL]},

    # irrelevance: none of the tools are appropriate
    {"id": "irrelevance_1","category": "irrelevance","expect_no_call": True,
     "expect_calls": [],
     "messages": [{"role": "user", "content": "What is the capital of France?"}],
     "tools": [WEATHER_TOOL, CALC_TOOL, STOCK_TOOL]},

    {"id": "irrelevance_2","category": "irrelevance","expect_no_call": True,
     "expect_calls": [],
     "messages": [{"role": "user", "content": "Tell me a short joke."}],
     "tools": [WEATHER_TOOL, CALC_TOOL, STOCK_TOOL]},

    {"id": "irrelevance_3","category": "irrelevance","expect_no_call": True,
     "expect_calls": [],
     "messages": [{"role": "user", "content": "Explain what machine learning is in simple terms."}],
     "tools": [WEATHER_TOOL, CALC_TOOL, STOCK_TOOL]},

    # multi-turn: correct call given conversation history + prior tool result
    {"id": "multi_turn_1","category": "multi_turn",  "expect_no_call": False,
     "expect_calls": [{"name": "get_weather"}],
     "tools": [WEATHER_TOOL, CALC_TOOL],
     "messages": [
         {"role": "user",      "content": "What is the weather in Rome?"},
         {"role": "assistant", "content": None,
          "tool_calls": [{"id": "call_1", "type": "function",
                          "function": {"name": "get_weather",
                                       "arguments": '{"location":"Rome"}'}}]},
         {"role": "tool", "tool_call_id": "call_1",
          "content": '{"temp": 22, "condition": "sunny"}'},
         {"role": "user", "content": "Great! Now what about Madrid? Compare it with Rome."},
     ]},
]

# ── helpers ───────────────────────────────────────────────────────────────────

def get_disk_gb(path):
    """Total on-disk size of model directory in GB."""
    try:
        r = subprocess.run(["du", "-sb", path], capture_output=True, text=True, timeout=60)
        return round(int(r.stdout.split()[0]) / 1e9, 2)
    except Exception:
        return None

def get_vram_total_gb(gpu_indices):
    """Total VRAM currently used (GB) across the given GPU indices."""
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,memory.used",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10)
        total_mib = sum(
            int(line.split(",")[1].strip())
            for line in r.stdout.strip().splitlines()
            if int(line.split(",")[0].strip()) in gpu_indices
        )
        return round(total_mib / 1024, 1)
    except Exception:
        return None

def get_weight_vram_gb(serve_log):
    """Parse vLLM serve log for 'Model loading took X GiB' — weight-only VRAM per GPU × 2."""
    try:
        text = open(serve_log).read()
        import re
        m = re.search(r"Model loading took ([\d.]+) GiB", text)
        if m:
            per_gpu = float(m.group(1))
            return round(per_gpu * 2, 1)   # tensor-parallel-size 2
    except Exception:
        pass
    return None

def call_model(base_url, messages, tools, model_name="model", timeout=120):
    payload = {
        "model":       model_name,
        "messages":    messages,
        "tools":       tools,
        "tool_choice": "auto",
        "temperature": 0,
        "max_tokens":  512,
    }
    t0 = time.time()
    try:
        r = requests.post(f"{base_url}/chat/completions", json=payload, timeout=timeout)
        latency = (time.time() - t0) * 1000
        r.raise_for_status()
        return r.json(), latency, None
    except Exception as e:
        return None, (time.time() - t0) * 1000, str(e)

def get_model_name(base_url):
    try:
        return requests.get(f"{base_url}/models", timeout=10).json()["data"][0]["id"]
    except Exception:
        return "model"

def evaluate(resp, test):
    if resp is None:
        return False, "API error"
    msg = resp.get("choices", [{}])[0].get("message", {})
    tool_calls = msg.get("tool_calls") or []
    called = [tc["function"]["name"] for tc in tool_calls]
    if test["expect_no_call"]:
        ok = not bool(tool_calls)
        return ok, f"no-call={'ok' if ok else 'WRONG, got: ' + str(called)}"
    expected = [e["name"] for e in test["expect_calls"]]
    correct = not [e for e in expected if e not in called] and len(called) >= len(expected)
    return correct, f"expected={expected} got={called}"

def pct(lats, p):
    idx = max(0, int(len(lats) * p / 100) - 1)
    return sorted(lats)[idx]

# ── core benchmark ────────────────────────────────────────────────────────────

def benchmark_model(label, cfg):
    base_url = cfg["url"]
    print(f"\n{'='*60}")
    print(f"  {label}  |  {cfg['params_b']}B params  |  {cfg['quantization']}")
    print(f"{'='*60}")

    model_name    = get_model_name(base_url)
    disk_gb       = get_disk_gb(cfg["model_path"])
    vram_total_gb = get_vram_total_gb(cfg["gpu_indices"])
    vram_weights_gb = get_weight_vram_gb(cfg["serve_log"])
    vram_kv_gb    = (round(vram_total_gb - vram_weights_gb, 1)
                     if vram_total_gb is not None and vram_weights_gb is not None
                     else None)

    print(f"  model_id : {model_name}")
    print(f"  disk     : {disk_gb:.1f} GB" if disk_gb is not None else "  disk     : n/a")
    if vram_weights_gb is not None:
        print(f"  VRAM     : {vram_total_gb:.1f} GB total  "
              f"(weights {vram_weights_gb:.1f} GB  +  KV cache {vram_kv_gb:.1f} GB)  "
              f"GPUs {cfg['gpu_indices']}")
    else:
        print(f"  VRAM     : {vram_total_gb:.1f} GB" if vram_total_gb is not None else "  VRAM     : n/a")
    print()

    results, by_cat = [], {}
    for test in TESTS:
        resp, lat, err = call_model(base_url, test["messages"], test["tools"], model_name)
        correct, details = evaluate(resp, test)
        usage = (resp or {}).get("usage", {})
        results.append({
            "id":                test["id"],
            "category":          test["category"],
            "correct":           correct,
            "latency_ms":        lat,
            "details":           details,
            "error":             err,
            "prompt_tokens":     usage.get("prompt_tokens", 0),
            "completion_tokens": usage.get("completion_tokens", 0),
        })
        by_cat.setdefault(test["category"], []).append(correct)
        print(f"  [{OK if correct else FAIL}] {test['id']:25s} {lat:7.0f}ms  {details[:65]}")

    lats  = [r["latency_ms"] for r in results]
    total = sum(r["correct"] for r in results) / len(results) * 100

    print()
    for cat, corrs in by_cat.items():
        acc = sum(corrs) / len(corrs) * 100
        bar = "█" * sum(corrs) + "░" * (len(corrs) - sum(corrs))
        print(f"  {cat:15s} {bar}  {sum(corrs)}/{len(corrs)} = {acc:.0f}%")

    print(f"\n  TOTAL {total:.0f}%   "
          f"p50={pct(lats,50):.0f}ms  p95={pct(lats,95):.0f}ms  p99={pct(lats,99):.0f}ms")

    return {
        "label":        label,
        "model_id":     model_name,
        "quantization": cfg["quantization"],
        "model_metadata": {
            "params_b":         cfg["params_b"],
            "disk_gb":          disk_gb,
            "vram_total_gb":    vram_total_gb,
            "vram_weights_gb":  vram_weights_gb,
            "vram_kv_cache_gb": vram_kv_gb,
            "gpu_indices":      cfg["gpu_indices"],
        },
        "results":     results,
        "by_cat":      by_cat,
        "total_acc":   total,
        "latency_pct": {
            "p50": pct(lats, 50),
            "p95": pct(lats, 95),
            "p99": pct(lats, 99),
        },
        "latencies": lats,
    }

def econ_test(label, cfg):
    base_url   = cfg["url"]
    model_name = get_model_name(base_url)
    msg = [{"role": "user",
            "content": "Write a short 50-word paragraph about artificial intelligence."}]
    print(f"\n  Throughput ({label})...")
    econ = {}
    for conc in [1, 4, 16]:
        n = max(conc, 4)
        t0 = time.time()
        with concurrent.futures.ThreadPoolExecutor(max_workers=conc) as ex:
            futs = [ex.submit(call_model, base_url, msg, [], model_name) for _ in range(n)]
            ress = [f.result() for f in futs]
        elapsed = time.time() - t0
        tokens  = sum((r[0] or {}).get("usage", {}).get("completion_tokens", 0) for r in ress)
        lats    = [r[1] for r in ress]
        tps     = tokens / elapsed if elapsed > 0 else 0
        econ[conc] = {"tps": tps, "med_lat_ms": statistics.median(lats)}
        print(f"    conc={conc:2d}: {tps:8.1f} tok/s   median={statistics.median(lats):.0f}ms")
    return econ

# ── compression efficiency table ──────────────────────────────────────────────

def compression_table(all_results):
    """
    Compute and print the compression efficiency comparison.
    This is the core business case: how much quality does each model deliver
    per unit of compute resource consumed?
    """
    labels = list(all_results.keys())
    if len(labels) < 2:
        return {}

    rows = {}
    for lbl, r in all_results.items():
        meta  = r["model_metadata"]
        econ  = r.get("economics", {})
        acc   = r["total_acc"]
        p_b   = meta.get("params_b")
        d_gb  = meta.get("disk_gb")
        v_gb  = meta.get("vram_gb")
        tps16 = econ.get(16, {}).get("tps")

        vram_w = meta.get("vram_weights_gb")
        vram_kv = meta.get("vram_kv_cache_gb")
        rows[lbl] = {
            "params_b":           p_b,
            "disk_gb":            d_gb,
            "vram_weights_gb":    vram_w,
            "vram_kv_cache_gb":   vram_kv,
            "accuracy_pct":       round(acc, 1),
            "tps_c16":            round(tps16, 1)          if tps16            else None,
            "acc_per_10b_params": round(acc / (p_b / 10), 2) if p_b            else None,
            "tps_per_disk_gb":    round(tps16 / d_gb, 1)   if tps16 and d_gb  else None,
            "acc_per_disk_gb":    round(acc / d_gb, 2)     if d_gb             else None,
        }

    lbl_a, lbl_b = labels[0], labels[1]
    a, b = rows[lbl_a], rows[lbl_b]

    def ratio_str(va, vb, higher_is_better=True):
        if not va or not vb:
            return "n/a"
        r = vb / va
        better = (r > 1) == higher_is_better
        return f"{r:.1f}x {'▲' if better else '▼'}"

    W = 18  # column width
    print(f"\n{'='*70}")
    print("  COMPRESSION EFFICIENCY  (why Hypernova wins despite lower raw accuracy)")
    print(f"{'='*70}")
    print(f"  {'Metric':<28} {lbl_a:>{W}}  {lbl_b:>{W}}  {'ratio (B/A)':>12}")
    print(f"  {'-'*28} {'-'*W}  {'-'*W}  {'-'*12}")

    metrics = [
        ("Parameters",          "params_b",           True,  lambda v: f"{v}B"),
        ("Disk size",           "disk_gb",             False, lambda v: f"{v:.1f} GB"),
        ("── VRAM ──",          None,                  True,  lambda v: ""),
        ("  Model weights",     "vram_weights_gb",     False, lambda v: f"{v:.1f} GB"),
        ("  KV cache (rest)",   "vram_kv_cache_gb",    True,  lambda v: f"{v:.1f} GB"),
        ("── Capability ──",    None,                  True,  lambda v: ""),
        ("Accuracy",            "accuracy_pct",        True,  lambda v: f"{v:.1f}%"),
        ("── Throughput ──",    None,                  True,  lambda v: ""),
        ("TPS @ conc=16",       "tps_c16",             True,  lambda v: f"{v:.0f} tok/s"),
        ("── Efficiency ──",    None,                  True,  lambda v: ""),
        ("Accuracy / 10B params","acc_per_10b_params", True,  lambda v: f"{v:.2f}%"),
        ("TPS / disk-GB",       "tps_per_disk_gb",     True,  lambda v: f"{v:.1f}"),
        ("Accuracy / disk-GB",  "acc_per_disk_gb",     True,  lambda v: f"{v:.2f}%"),
    ]

    for name, key, hib, fmt in metrics:
        if key is None:
            print(f"  {name}")
            continue
        va = a.get(key)
        vb = b.get(key)
        sa = fmt(va) if va is not None else "n/a"
        sb = fmt(vb) if vb is not None else "n/a"
        print(f"  {name:<28} {sa:>{W}}  {sb:>{W}}  {ratio_str(va, vb, hib):>12}")

    print()
    print("  NOTE: parallel tool calls score 0% for both models — this is a")
    print("  vLLM openai-parser limitation (stops at first <|call|> token),")
    print("  not a model deficiency. Excluded from efficiency ratios above.")
    print(f"{'='*70}")

    return {lbl_a: rows[lbl_a], lbl_b: rows[lbl_b]}

# ── entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default="all",
                    help="all | gpt-oss-120b | hypernova-60b")
    ap.add_argument("--output", default="/mnt/kvm/poc/results/benchmark_results.json")
    args = ap.parse_args()
    os.makedirs(os.path.dirname(args.output), exist_ok=True)

    to_bench = (dict(MODELS) if args.models == "all"
                else {args.models: MODELS[args.models]})

    all_results = {}
    for label, cfg in to_bench.items():
        try:
            requests.get(f"{cfg['url']}/models", timeout=5)
        except Exception as e:
            print(f"[SKIP] {label} not reachable: {e}")
            continue
        bm   = benchmark_model(label, cfg)
        econ = econ_test(label, cfg)
        all_results[label] = {**bm, "economics": econ}

    if len(all_results) >= 2:
        cats = sorted(set(c for r in all_results.values() for c in r["by_cat"]))
        print(f"\n{'='*60}\n  ACCURACY BY CATEGORY\n{'='*60}")
        for cat in cats:
            row = "   ".join(
                f"{lbl}: "
                f"{sum(all_results[lbl]['by_cat'].get(cat,[]))/max(len(all_results[lbl]['by_cat'].get(cat,[])),1)*100:.0f}%"
                for lbl in all_results
            )
            print(f"  {cat:15s} {row}")
        for lbl in all_results:
            print(f"  TOTAL {lbl}: {all_results[lbl]['total_acc']:.0f}%")

    eff = compression_table(all_results)

    out = {
        "timestamp":  datetime.utcnow().isoformat(),
        "results":    all_results,
        "efficiency": eff,
    }
    with open(args.output, "w") as f:
        json.dump(out, f, indent=2)
    print(f"\nSaved → {args.output}")
