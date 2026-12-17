# Monero Decoy Analyzer

A passive, real-space Monero decoy and ring-age statistical analyzer for defensive privacy research.

## Overview

`monero_analyzer.py` inspects recent non-coinbase Monero transactions via a local or remote `monerod` JSON-RPC endpoint and computes real-space ring-age distributions, decoy age-bucket histograms, and per-input spread metrics. By mapping cumulative RingCT global output offsets to approximate block heights using binary search (`bisect_left`), the tool helps researchers evaluate decoy selection behavior and ring-age health without active network probing.

## Requirements

- **Python 3.10+** (uses only the Python standard library; no external packages required)
- **Synced `monerod` RPC** (default: `http://localhost:18081/json_rpc`) with access to `get_block_count`, `get_block`, `/get_transactions`, and `get_output_distribution`

## CLI Usage

Run with default settings (scans the latest 10 blocks, up to 25 transactions):

```bash
python3 monero_analyzer.py
```

Scan a custom lookback window, increase retry/timeout limits, and export JSON and CSV reports:

```bash
python3 monero_analyzer.py \
  --rpc-url http://localhost:18081/json_rpc \
  --lookback-blocks 50 \
  --max-txs 100 \
  --timeout 20 \
  --retries 4 \
  --outlier-threshold 5.0 \
  --output-json reports/summary.json \
  --output-csv reports/inputs.csv
```

### CLI Options

| Flag | Default | Description |
| --- | --- | --- |
| `--rpc-url` | `http://localhost:18081/json_rpc` | Monero daemon JSON-RPC URL |
| `--lookback-blocks` | `10` | Number of recent blocks to scan |
| `--max-txs` | `25` | Maximum number of transactions to scan |
| `--timeout` | `15` | HTTP request timeout in seconds |
| `--retries` | `3` | Retry attempts with exponential backoff |
| `--outlier-threshold` | `5.0` | Age spread ratio threshold for flagging outliers |
| `--output-json` | `None` | Optional path to export full JSON report |
| `--output-csv` | `None` | Optional path to export per-input CSV metrics |

## Output Metrics & Age Buckets

### Per-Input Ring Metrics

For each RingCT input analyzed, the tool records:
- `block_height`, `tx_hash`, `input_index`, `ring_size`
- `min_age_blocks`, `median_age_blocks`, `max_age_blocks`, `mean_age_blocks`
- `age_spread_ratio` (`max_age_blocks / median_age_blocks`)
- `is_outlier` (boolean flag when `age_spread_ratio >= outlier_threshold`)

### Global Summary Statistics

- `total_blocks_scanned`, `total_txs_scanned`, `total_inputs_analyzed`
- `ring_size_distribution`
- `outlier_count` and `outlier_rate` (%)
- `age_percentiles` (`p10`, `p50`, `p90` in blocks)

### Age Buckets

All decoy output ages (in blocks) are aggregated into the following histogram buckets (counts and percentages):
- `0-10`
- `11-100`
- `101-1000`
- `1001-10000`
- `10001-100000`
- `100001+`

## Limitations

- **Passive telemetry only:** This tool solely observes public blockchain data exposed by `monerod` RPC.
- **No de-anonymization:** It does **not** reveal senders, receivers, or transaction amounts, nor does it identify the true spent output within any ring.
- **Approximate height mapping:** Output creation heights are approximated from cumulative RingCT output distributions at block granularity.
