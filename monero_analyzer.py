import argparse
import csv
import json
import statistics
import sys
import time
import urllib.error
import urllib.request
from bisect import bisect_left
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

AGE_BUCKETS: List[Tuple[str, int, Optional[int]]] = [
    ("0-10", 0, 10),
    ("11-100", 11, 100),
    ("101-1000", 101, 1000),
    ("1001-10000", 1001, 10000),
    ("10001-100000", 10001, 100000),
    ("100001+", 100001, None),
]


@dataclass
class InputRingMetrics:
    block_height: int
    tx_hash: str
    input_index: int
    ring_size: int
    min_age_blocks: int
    median_age_blocks: float
    max_age_blocks: int
    mean_age_blocks: float
    age_spread_ratio: float
    is_outlier: bool


def classify_age_bucket(age_blocks: int) -> str:
    age = max(0, age_blocks)
    for label, low, high in AGE_BUCKETS:
        if high is None or low <= age <= high:
            return label
    return "100001+"


def compute_percentile(sorted_values: List[int], percentile: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    k = (len(sorted_values) - 1) * (percentile / 100.0)
    f = int(k)
    c = min(f + 1, len(sorted_values) - 1)
    if f == c:
        return float(sorted_values[f])
    return sorted_values[f] + (sorted_values[c] - sorted_values[f]) * (k - f)


class MoneroRealSpaceAnalyzer:
    """Passive, real-space Monero decoy and ring-age statistical analyzer."""

    def __init__(self, rpc_url: str = "http://localhost:18081/json_rpc", timeout: int = 15, retries: int = 3, outlier_threshold: float = 5.0) -> None:
        clean_url = rpc_url.rstrip("/")
        if clean_url.endswith("/json_rpc"):
            self.base_url = clean_url[: -len("/json_rpc")]
            self.rpc_url = clean_url
        else:
            self.base_url = clean_url
            self.rpc_url = f"{clean_url}/json_rpc"
        self.timeout = timeout
        self.retries = max(1, retries)
        self.outlier_threshold = outlier_threshold

    def _post_json(self, url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        body = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        last_err: Optional[Exception] = None
        for attempt in range(self.retries):
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    if isinstance(data, dict) and data.get("error"):
                        raise RuntimeError(f"RPC error: {data['error']}")
                    return data
            except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError, RuntimeError) as exc:
                last_err = exc
                if attempt < self.retries - 1:
                    time.sleep(0.5 * (2 ** attempt))
        raise RuntimeError(f"Request to {url} failed after {self.retries} attempts: {last_err}")

    def _json_rpc(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "id": "0", "method": method}
        if params is not None:
            payload["params"] = params
        return self._post_json(self.rpc_url, payload).get("result", {})

    def get_block_count(self) -> int:
        return int(self._json_rpc("get_block_count")["count"])

    def get_block(self, height: int) -> Dict[str, Any]:
        return self._json_rpc("get_block", {"height": height})

    def get_transactions(self, tx_hashes: List[str]) -> List[Dict[str, Any]]:
        if not tx_hashes:
            return []
        return self._post_json(f"{self.base_url}/get_transactions", {"txs_hashes": tx_hashes, "decode_as_json": True}).get("txs", [])

    def get_output_distribution(self, to_height: int) -> Tuple[int, List[int]]:
        res = self._json_rpc("get_output_distribution", {"amounts": [0], "from_height": 0, "to_height": to_height, "cumulative": True})
        dists = res.get("distributions", [])
        if not dists:
            raise RuntimeError("Empty output distribution returned by monerod RPC")
        return int(dists[0].get("start_height", 0)), [int(c) for c in dists[0].get("distribution", [])]

    @staticmethod
    def map_offset_to_height(global_offset: int, start_height: int, cumulative_counts: List[int]) -> int:
        if not cumulative_counts:
            return start_height
        idx = min(bisect_left(cumulative_counts, global_offset + 1), len(cumulative_counts) - 1)
        return start_height + idx

    @staticmethod
    def extract_ring_offsets(key_offsets: List[int]) -> List[int]:
        offsets: List[int] = []
        running = 0
        for rel in key_offsets:
            running += int(rel)
            offsets.append(running)
        return offsets

    def analyze(self, lookback_blocks: int = 10, max_txs: int = 25) -> Dict[str, Any]:
        end_height = max(0, self.get_block_count() - 1)
        start_scan = max(0, end_height - max(1, lookback_blocks) + 1)
        dist_start, cum_counts = self.get_output_distribution(end_height)

        blocks_scanned = 0
        txs_scanned = 0
        input_metrics: List[InputRingMetrics] = []
        all_ages: List[int] = []
        hist_counts: Dict[str, int] = {label: 0 for label, _, _ in AGE_BUCKETS}
        ring_dist: Dict[str, int] = {}

        for height in range(end_height, start_scan - 1, -1):
            if txs_scanned >= max_txs:
                break
            block = self.get_block(height)
            blocks_scanned += 1
            tx_hashes = block.get("tx_hashes", [])
            if not tx_hashes:
                continue

            for tx in self.get_transactions(tx_hashes[: max_txs - txs_scanned]):
                txs_scanned += 1
                tx_hash = tx.get("tx_hash", "")
                as_json = tx.get("as_json", "")
                if not as_json:
                    continue
                try:
                    tx_json = json.loads(as_json)
                except json.JSONDecodeError:
                    continue

                for input_idx, vin in enumerate(tx_json.get("vin", [])):
                    key_info = vin.get("key")
                    if not isinstance(key_info, dict) or not key_info.get("key_offsets"):
                        continue
                    global_offsets = self.extract_ring_offsets(key_info["key_offsets"])
                    ring_size = len(global_offsets)
                    ring_dist[str(ring_size)] = ring_dist.get(str(ring_size), 0) + 1

                    ages: List[int] = []
                    for offset in global_offsets:
                        out_h = self.map_offset_to_height(offset, dist_start, cum_counts)
                        age = max(0, height - out_h)
                        ages.append(age)
                        all_ages.append(age)
                        hist_counts[classify_age_bucket(age)] += 1

                    min_age, max_age = min(ages), max(ages)
                    med_age = float(statistics.median(ages))
                    mean_age = float(statistics.mean(ages))
                    spread = (max_age / med_age) if med_age > 0 else float(max_age)
                    input_metrics.append(InputRingMetrics(
                        block_height=height, tx_hash=tx_hash, input_index=input_idx, ring_size=ring_size,
                        min_age_blocks=min_age, median_age_blocks=round(med_age, 2), max_age_blocks=max_age,
                        mean_age_blocks=round(mean_age, 2), age_spread_ratio=round(spread, 4),
                        is_outlier=spread >= self.outlier_threshold,
                    ))

        total_inputs = len(input_metrics)
        outliers = sum(1 for m in input_metrics if m.is_outlier)
        sorted_ages = sorted(all_ages)
        total_offsets = len(sorted_ages)
        histogram = {
            label: {
                "count": hist_counts[label],
                "percentage": round((hist_counts[label] / total_offsets) * 100.0, 2) if total_offsets > 0 else 0.0,
            }
            for label, _, _ in AGE_BUCKETS
        }
        return {
            "summary": {
                "total_blocks_scanned": blocks_scanned,
                "total_txs_scanned": txs_scanned,
                "total_inputs_analyzed": total_inputs,
                "ring_size_distribution": ring_dist,
                "outlier_count": outliers,
                "outlier_rate": round((outliers / total_inputs) * 100.0, 2) if total_inputs > 0 else 0.0,
                "age_percentiles": {
                    "p10": round(compute_percentile(sorted_ages, 10), 2),
                    "p50": round(compute_percentile(sorted_ages, 50), 2),
                    "p90": round(compute_percentile(sorted_ages, 90), 2),
                },
                "histogram": histogram,
            },
            "inputs": [asdict(m) for m in input_metrics],
        }


def print_terminal_summary(report: Dict[str, Any]) -> None:
    s = report["summary"]
    print("=== Monero Real-Space Decoy & Ring-Age Analysis ===")
    print(f"Blocks scanned      : {s['total_blocks_scanned']}")
    print(f"Transactions scanned: {s['total_txs_scanned']}")
    print(f"Inputs analyzed     : {s['total_inputs_analyzed']}")
    print(f"Outliers detected   : {s['outlier_count']} ({s['outlier_rate']}%)")
    print(f"Ring size dist.     : {s['ring_size_distribution']}")
    pct = s["age_percentiles"]
    print(f"Age percentiles     : p10={pct['p10']}, p50={pct['p50']}, p90={pct['p90']} blocks")
    print("\nDecoy Age-Bucket Histogram:")
    for bucket, stats in s["histogram"].items():
        print(f"  {bucket:>12}: {stats['count']:>6} ({stats['percentage']:>6.2f}%)")


def export_json(report: Dict[str, Any], path: str) -> None:
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)


def export_csv(inputs: List[Dict[str, Any]], path: str) -> None:
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "block_height", "tx_hash", "input_index", "ring_size",
        "min_age_blocks", "median_age_blocks", "max_age_blocks",
        "mean_age_blocks", "age_spread_ratio", "is_outlier",
    ]
    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(inputs)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Passive real-space Monero decoy and ring-age statistical analyzer.")
    p.add_argument("--rpc-url", default="http://localhost:18081/json_rpc", help="Monero daemon JSON-RPC URL")
    p.add_argument("--lookback-blocks", type=int, default=10, help="Number of recent blocks to scan")
    p.add_argument("--max-txs", type=int, default=25, help="Maximum non-coinbase transactions to scan")
    p.add_argument("--timeout", type=int, default=15, help="HTTP request timeout in seconds")
    p.add_argument("--retries", type=int, default=3, help="Retry attempts with exponential backoff")
    p.add_argument("--outlier-threshold", type=float, default=5.0, help="Age spread ratio outlier threshold")
    p.add_argument("--output-json", default=None, help="Optional JSON report output path")
    p.add_argument("--output-csv", default=None, help="Optional CSV per-input metrics output path")
    return p


def main() -> int:
    args = build_arg_parser().parse_args()
    analyzer = MoneroRealSpaceAnalyzer(args.rpc_url, args.timeout, args.retries, args.outlier_threshold)
    try:
        report = analyzer.analyze(lookback_blocks=args.lookback_blocks, max_txs=args.max_txs)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print_terminal_summary(report)
    if args.output_json:
        export_json(report, args.output_json)
    if args.output_csv:
        export_csv(report["inputs"], args.output_csv)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
