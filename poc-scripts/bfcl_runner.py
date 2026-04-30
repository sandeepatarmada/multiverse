#!/usr/bin/env python3
"""
BFCL v4 runner for local vLLM servers.

Runs the 5 non-live, AST-graded categories against our two models:
  simple_python, multiple, parallel, parallel_multiple, irrelevance

Uses BFCL's bundled test data and ast_checker grader directly.
No external API, no internet needed beyond the initial gorilla repo clone.

Usage:
  python3 bfcl_runner.py
  python3 bfcl_runner.py --models hypernova-60b
  python3 bfcl_runner.py --limit 50          # 50 tests per category (faster)
  python3 bfcl_runner.py --categories simple_python,multiple
"""
import json, sys, os, time, argparse, re
import concurrent.futures
from datetime import datetime
from pathlib import Path

# ── paths ─────────────────────────────────────────────────────────────────────
BFCL_DIR = Path("/mnt/kvm/poc/gorilla/berkeley-function-call-leaderboard")
DATA_DIR  = BFCL_DIR / "bfcl_eval" / "data"
ANS_DIR   = DATA_DIR / "possible_answer"

sys.path.insert(0, str(BFCL_DIR))

from bfcl_eval.eval_checker.ast_eval.ast_checker import ast_checker
from bfcl_eval.constants.enums import Language

# ast_checker needs a model_name it recognises for config look-ups.
# gorilla-openfunctions-v2 is is_fc_model=True, underscore_to_dot=False — same
# behaviour as our models.
BFCL_MODEL_ALIAS = "gorilla-openfunctions-v2"

# ── model endpoints ────────────────────────────────────────────────────────────
MODELS = {
    "gpt-oss-120b": {
        "base_url":  "http://127.0.0.1:8001/v1",
        "params_b":  120,
        "disk_gb":   195.8,
        "quantization": "bf16",
    },
    "hypernova-60b": {
        "base_url":  "http://127.0.0.1:8002/v1",
        "params_b":  60,
        "disk_gb":   34.2,
        "quantization": "MXFP4",
    },
}

# ── categories ─────────────────────────────────────────────────────────────────
CATEGORIES = [
    "simple_python",
    "multiple",
    "parallel",
    "parallel_multiple",
    "irrelevance",
]

GORILLA_TO_OPENAPI = {
    "integer": "integer", "number": "number", "float": "number",
    "string": "string", "boolean": "boolean", "bool": "boolean",
    "array": "array", "list": "array", "dict": "object", "object": "object",
    "tuple": "array", "any": "string", "byte": "integer", "short": "integer",
    "long": "integer", "double": "number", "char": "string",
    "ArrayList": "array", "Array": "array", "HashMap": "object",
    "Hashtable": "object", "Queue": "array", "Stack": "array",
    "Any": "string", "String": "string", "Bigint": "integer",
}

# ── format conversion ──────────────────────────────────────────────────────────

def gorilla_to_openai(funcs):
    """Convert gorilla-format function list to OpenAI tools[] array."""
    tools = []
    for f in funcs:
        props, required = {}, f.get("parameters", {}).get("required", [])
        for pname, pmeta in f.get("parameters", {}).get("properties", {}).items():
            ptype = GORILLA_TO_OPENAPI.get(pmeta.get("type", "string"), "string")
            prop = {"type": ptype}
            if "description" in pmeta:
                prop["description"] = pmeta["description"]
            if "enum" in pmeta:
                prop["enum"] = pmeta["enum"]
            if ptype == "array" and "items" in pmeta:
                itype = GORILLA_TO_OPENAPI.get(
                    pmeta["items"].get("type", "string"), "string")
                prop["items"] = {"type": itype}
            props[pname] = prop
        tools.append({
            "type": "function",
            "function": {
                "name": f["name"],
                "description": f.get("description", ""),
                "parameters": {
                    "type": "object",
                    "properties": props,
                    "required": required,
                },
            },
        })
    return tools

def openai_to_gorilla(tool_calls):
    """Convert OpenAI tool_calls response to gorilla format [{name: args}]."""
    result = []
    for tc in (tool_calls or []):
        name = tc["function"]["name"]
        try:
            args = json.loads(tc["function"]["arguments"])
        except Exception:
            args = {}
        result.append({name: args})
    return result

# ── API call ───────────────────────────────────────────────────────────────────

def get_model_id(base_url):
    import urllib.request
    try:
        with urllib.request.urlopen(f"{base_url}/models", timeout=5) as r:
            return json.loads(r.read())["data"][0]["id"]
    except Exception:
        return "model"

def call_model(base_url, model_id, messages, tools, timeout=120):
    import urllib.request, urllib.error
    payload = json.dumps({
        "model":       model_id,
        "messages":    messages,
        "tools":       tools,
        "tool_choice": "auto",
        "temperature": 0,
        "max_tokens":  512,
    }).encode()
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            resp = json.loads(r.read())
        return resp, (time.time() - t0) * 1000, None
    except Exception as e:
        return None, (time.time() - t0) * 1000, str(e)

# ── grading ────────────────────────────────────────────────────────────────────

def grade_one(test, possible_answer, base_url, model_id, category):
    messages = test["question"][0]          # use first conversation variant
    funcs    = test["function"]
    tools    = gorilla_to_openai(funcs)

    resp, lat_ms, err = call_model(base_url, model_id, messages, tools)

    if resp is None:
        return {"id": test["id"], "correct": False, "error": err,
                "latency_ms": lat_ms, "detail": "api_error"}

    tool_calls = resp["choices"][0]["message"].get("tool_calls") or []
    model_out  = openai_to_gorilla(tool_calls)

    # irrelevance: expect no call
    if category == "irrelevance":
        correct = len(tool_calls) == 0
        return {"id": test["id"], "correct": correct, "error": None,
                "latency_ms": lat_ms,
                "detail": "no-call=ok" if correct else f"unexpected: {[t['function']['name'] for t in tool_calls]}"}

    # all other categories: use BFCL ast_checker
    pa = possible_answer.get(test["id"], {}).get("ground_truth")
    if pa is None:
        return {"id": test["id"], "correct": False, "error": "no_ground_truth",
                "latency_ms": lat_ms, "detail": "missing"}

    try:
        result = ast_checker(
            func_description=funcs,
            model_output=model_out,
            possible_answer=pa,
            language=Language.PYTHON,
            test_category=category,
            model_name=BFCL_MODEL_ALIAS,
        )
        correct = result.get("valid", False)
        detail  = "; ".join(result.get("error", [])) if not correct else "ok"
    except Exception as ex:
        correct = False
        detail  = f"checker_error: {ex}"

    return {"id": test["id"], "correct": correct, "error": None,
            "latency_ms": lat_ms, "detail": detail,
            "model_output": model_out}

# ── per-model run ──────────────────────────────────────────────────────────────

def run_model(label, cfg, categories, limit, concurrency=4):
    base_url = cfg["base_url"]
    model_id = get_model_id(base_url)
    print(f"\n{'='*65}")
    print(f"  {label}  |  {cfg['params_b']}B params  |  {cfg['quantization']}")
    print(f"  model_id: {model_id}")
    print(f"{'='*65}")

    cat_results = {}
    for cat in categories:
        data_file = DATA_DIR / f"BFCL_v4_{cat}.json"
        ans_file  = ANS_DIR  / f"BFCL_v4_{cat}.json"

        if not data_file.exists():
            print(f"  [{cat}] data file not found, skipping")
            continue

        tests = [json.loads(l) for l in data_file.read_text().splitlines() if l.strip()]
        if limit:
            tests = tests[:limit]

        # load possible answers (irrelevance has none)
        possible_answer = {}
        if ans_file.exists():
            for line in ans_file.read_text().splitlines():
                if line.strip():
                    entry = json.loads(line)
                    possible_answer[entry["id"]] = entry

        print(f"\n  [{cat}] {len(tests)} tests", flush=True)
        results = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as ex:
            futs = {
                ex.submit(grade_one, t, possible_answer, base_url, model_id, cat): t["id"]
                for t in tests
            }
            for i, fut in enumerate(concurrent.futures.as_completed(futs), 1):
                r = fut.result()
                results.append(r)
                if i % 20 == 0 or i == len(tests):
                    acc = sum(x["correct"] for x in results) / len(results) * 100
                    print(f"    {i}/{len(tests)}  acc={acc:.1f}%", flush=True)

        acc = sum(r["correct"] for r in results) / len(results) * 100
        lats = [r["latency_ms"] for r in results]
        lats_s = sorted(lats)
        p50 = lats_s[int(len(lats_s)*0.50)]
        p95 = lats_s[int(len(lats_s)*0.95)]
        cat_results[cat] = {
            "accuracy": acc,
            "n": len(results),
            "p50_ms": p50,
            "p95_ms": p95,
            "results": results,
        }
        print(f"  → {cat}: {acc:.1f}%  p50={p50:.0f}ms  p95={p95:.0f}ms")

    total_correct = sum(r["correct"] for c in cat_results.values() for r in c["results"])
    total_n       = sum(c["n"] for c in cat_results.values())
    total_acc     = total_correct / total_n * 100 if total_n else 0
    print(f"\n  TOTAL: {total_acc:.1f}%  ({total_correct}/{total_n})")

    return {
        "label":        label,
        "model_id":     model_id,
        "quantization": cfg["quantization"],
        "params_b":     cfg["params_b"],
        "disk_gb":      cfg["disk_gb"],
        "total_acc":    total_acc,
        "total_n":      total_n,
        "categories":   cat_results,
    }

# ── comparison table ───────────────────────────────────────────────────────────

def print_comparison(all_results, categories):
    if len(all_results) < 2:
        return
    labels = list(all_results.keys())
    a, b   = all_results[labels[0]], all_results[labels[1]]

    print(f"\n{'='*65}")
    print("  BFCL v4 — ACCURACY BY CATEGORY")
    print(f"{'='*65}")
    print(f"  {'Category':<22} {labels[0]:>18}  {labels[1]:>18}")
    print(f"  {'-'*22} {'-'*18}  {'-'*18}")
    for cat in categories:
        ca = a["categories"].get(cat, {}).get("accuracy")
        cb = b["categories"].get(cat, {}).get("accuracy")
        sa = f"{ca:.1f}%" if ca is not None else "—"
        sb = f"{cb:.1f}%" if cb is not None else "—"
        print(f"  {cat:<22} {sa:>18}  {sb:>18}")
    print(f"  {'─'*22} {'─'*18}  {'─'*18}")
    print(f"  {'TOTAL':<22} {a['total_acc']:>17.1f}%  {b['total_acc']:>17.1f}%")

    print(f"\n{'='*65}")
    print("  COMPRESSION EFFICIENCY")
    print(f"{'='*65}")
    W = 18
    def r(va, vb, hib=True):
        if not va or not vb: return "n/a"
        ratio = vb / va
        return f"{ratio:.1f}x {'▲' if (ratio>1)==hib else '▼'}"

    rows = [
        ("Parameters",          a["params_b"],  b["params_b"],  True,  lambda v: f"{v}B"),
        ("Disk size",           a["disk_gb"],   b["disk_gb"],   False, lambda v: f"{v:.1f} GB"),
        ("Accuracy (BFCL)",     a["total_acc"], b["total_acc"], True,  lambda v: f"{v:.1f}%"),
        ("Acc / 10B params",
            a["total_acc"]/(a["params_b"]/10),
            b["total_acc"]/(b["params_b"]/10),
            True, lambda v: f"{v:.2f}%"),
        ("Acc / disk-GB",
            a["total_acc"]/a["disk_gb"],
            b["total_acc"]/b["disk_gb"],
            True, lambda v: f"{v:.2f}%"),
    ]
    print(f"  {'Metric':<28} {labels[0]:>{W}}  {labels[1]:>{W}}  {'ratio':>10}")
    print(f"  {'-'*28} {'-'*W}  {'-'*W}  {'-'*10}")
    for name, va, vb, hib, fmt in rows:
        print(f"  {name:<28} {fmt(va):>{W}}  {fmt(vb):>{W}}  {r(va,vb,hib):>10}")
    print(f"{'='*65}")

# ── entry point ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--models",     default="all",
                    help="all | gpt-oss-120b | hypernova-60b")
    ap.add_argument("--categories", default=",".join(CATEGORIES),
                    help="comma-separated category names")
    ap.add_argument("--limit",      type=int, default=None,
                    help="max tests per category (default: all)")
    ap.add_argument("--concurrency",type=int, default=4)
    ap.add_argument("--output",     default="/mnt/kvm/poc/results/bfcl_results.json")
    args = ap.parse_args()

    cats       = [c.strip() for c in args.categories.split(",")]
    to_bench   = (dict(MODELS) if args.models == "all"
                  else {args.models: MODELS[args.models]})

    # check servers reachable
    for label, cfg in list(to_bench.items()):
        try:
            get_model_id(cfg["base_url"])
        except Exception as e:
            print(f"[SKIP] {label} not reachable: {e}")
            del to_bench[label]

    all_results = {}
    for label, cfg in to_bench.items():
        all_results[label] = run_model(
            label, cfg, cats, args.limit, args.concurrency)

    print_comparison(all_results, cats)

    os.makedirs(os.path.dirname(args.output), exist_ok=True)
    out = {"timestamp": datetime.utcnow().isoformat(),
           "categories": cats, "results": all_results}
    with open(args.output, "w") as f:
        json.dump(out, f, indent=2)
    print(f"\nSaved → {args.output}")
