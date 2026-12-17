import json
import os
import statistics
import time
import urllib.request
from bisect import bisect_left
from typing import Any, Dict, List, Optional, Tuple

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

MONERO_RPC_URL = os.getenv("MONERO_RPC_URL", "http://node.moneroworld.com:18089/json_rpc")
CACHE_TTL_SECONDS = 120

app = FastAPI(title="Monero Decoy Analyzer API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

_cache: Dict[Tuple[int, int], Tuple[float, Dict[str, Any]]] = {}


def _rpc_base_url() -> str:
    url = MONERO_RPC_URL.rstrip("/")
    if url.endswith("/json_rpc"):
        return url[:-9]
    return url


def _post_json(url: str, payload: Dict[str, Any], timeout: int = 20) -> Dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _json_rpc(method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    payload: Dict[str, Any] = {"jsonrpc": "2.0", "id": "0", "method": method}
    if params is not None:
        payload["params"] = params
    res = _post_json(MONERO_RPC_URL, payload)
    if "error" in res:
        raise RuntimeError(f"RPC {method} error: {res['error']}")
    return res["result"]


def _percentile(sorted_vals: List[int], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    k = (len(sorted_vals) - 1) * pct
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    if f == c:
        return float(sorted_vals[f])
    return round(sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f), 2)


def _bucket_for_age(age: int) -> str:
    if age <= 10:
        return "0-10"
    if age <= 100:
        return "11-100"
    if age <= 1000:
        return "101-1000"
    if age <= 10000:
        return "1001-10000"
    if age <= 100000:
        return "10001-100000"
    return "100001+"


def _analyze_latest(blocks: int = 5, max_txs: int = 40) -> Dict[str, Any]:
    tip_count = _json_rpc("get_block_count")["count"]
    tip_height = tip_count - 1
    start_scan = max(0, tip_height - blocks + 1)

    dist_res = _json_rpc(
        "get_output_distribution",
        {"amounts": [0], "cumulative": True, "from_height": 0, "to_height": tip_height},
    )
    dist_entry = dist_res["distributions"][0]
    distribution = dist_entry["distribution"]
    dist_start_height = dist_entry.get("start_height", 0)

    tx_height_pairs: List[Tuple[str, int]] = []
    for h in range(tip_height, start_scan - 1, -1):
        blk = _json_rpc("get_block", {"height": h})
        for tx_hash in blk.get("tx_hashes", []):
            tx_height_pairs.append((tx_hash, h))
            if len(tx_height_pairs) >= max_txs:
                break
        if len(tx_height_pairs) >= max_txs:
            break

    base_url = _rpc_base_url()
    tx_hashes = [t[0] for t in tx_height_pairs]
    height_by_tx = {t[0]: t[1] for t in tx_height_pairs}
    txs_data: List[Dict[str, Any]] = []
    if tx_hashes:
        resp = _post_json(
            f"{base_url}/get_transactions",
            {"txs_hashes": tx_hashes, "decode_as_json": True},
        )
        txs_data = resp.get("txs", [])

    bucket_names = ["0-10", "11-100", "101-1000", "1001-10000", "10001-100000", "100001+"]
    bucket_counts = {b: 0 for b in bucket_names}
    all_ages: List[int] = []
    inputs_out: List[Dict[str, Any]] = []
    outlier_count = 0

    for tx in txs_data:
        tx_hash = tx.get("tx_hash", "")
        block_height = height_by_tx.get(tx_hash, tip_height)
        as_json_str = tx.get("as_json")
        if not as_json_str:
            continue
        tx_json = json.loads(as_json_str)
        for idx, vin in enumerate(tx_json.get("vin", [])):
            offsets = vin.get("key", {}).get("key_offsets", [])
            if not offsets:
                continue
            abs_indices: List[int] = []
            running = 0
            for off in offsets:
                running += off
                abs_indices.append(running)

            ages: List[int] = []
            for out_idx in abs_indices:
                pos = bisect_left(distribution, out_idx + 1)
                origin_height = max(0, min(block_height, dist_start_height + pos))
                age = max(0, block_height - origin_height)
                ages.append(age)
                all_ages.append(age)
                bucket_counts[_bucket_for_age(age)] += 1

            min_age = min(ages)
            max_age = max(ages)
            med_age = statistics.median(ages)
            spread = round(max_age / med_age, 4) if med_age > 0 else float(max_age)
            is_outlier = med_age > 100000 or spread > 1000
            if is_outlier:
                outlier_count += 1

            inputs_out.append(
                {
                    "block_height": block_height,
                    "tx_hash": tx_hash,
                    "input_index": idx,
                    "ring_size": len(ages),
                    "min_age_blocks": min_age,
                    "median_age_blocks": round(float(med_age), 2),
                    "max_age_blocks": max_age,
                    "age_spread_ratio": spread,
                    "is_outlier": is_outlier,
                }
            )

    all_ages.sort()
    total_decoys = len(all_ages)
    total_inputs = len(inputs_out)
    histogram = {
        b: {
            "count": bucket_counts[b],
            "pct": round(bucket_counts[b] / total_decoys * 100, 2) if total_decoys else 0.0,
        }
        for b in bucket_names
    }

    return {
        "summary": {
            "total_blocks_scanned": tip_height - start_scan + 1,
            "total_txs_scanned": len(txs_data),
            "total_inputs_analyzed": total_inputs,
            "outlier_count": outlier_count,
            "outlier_rate": round(outlier_count / total_inputs * 100, 2) if total_inputs else 0.0,
            "age_percentiles": {
                "p10": _percentile(all_ages, 0.10),
                "p50": _percentile(all_ages, 0.50),
                "p90": _percentile(all_ages, 0.90),
            },
            "histogram": histogram,
        },
        "inputs": inputs_out,
    }


@app.get("/health")
def health() -> Dict[str, str]:
    return {"status": "ok"}


@app.get("/api/latest")
def api_latest(blocks: int = 5, limit: int = 40) -> Dict[str, Any]:
    key = (blocks, limit)
    now = time.time()
    cached = _cache.get(key)
    if cached and (now - cached[0]) < CACHE_TTL_SECONDS:
        return cached[1]
    try:
        result = _analyze_latest(blocks=blocks, max_txs=limit)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Monero RPC error: {exc}") from exc
    _cache[key] = (now, result)
    return result
