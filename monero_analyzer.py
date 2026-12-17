import json
import statistics
import urllib.request
from bisect import bisect_left
from typing import Any, Dict, List, Optional


class MoneroRealSpaceAnalyzer:
    """Real-space Monero decoy and ring-age analyzer using monerod RPC."""

    def __init__(
        self,
        rpc_url: str = "http://localhost:18081/json_rpc",
        timeout: int = 30,
    ) -> None:
        self.rpc_url = rpc_url.rstrip("/")
        if self.rpc_url.endswith("/json_rpc"):
            self.base_url = self.rpc_url[: -len("/json_rpc")]
        else:
            self.base_url = self.rpc_url
            self.rpc_url = f"{self.base_url}/json_rpc"
        self.timeout = timeout

    def _post_json(self, url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _json_rpc(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": "0",
            "method": method,
        }
        if params is not None:
            payload["params"] = params
        response = self._post_json(self.rpc_url, payload)
        if "error" in response:
            raise RuntimeError(f"RPC error in {method}: {response['error']}")
        return response.get("result", {})

    def get_block_count(self) -> int:
        result = self._json_rpc("get_block_count")
        return int(result["count"])

    def get_block(self, height: int) -> Dict[str, Any]:
        return self._json_rpc("get_block", {"height": height})

    def get_transactions(
        self, tx_hashes: List[str], decode_as_json: bool = True
    ) -> Dict[str, Any]:
        url = f"{self.base_url}/get_transactions"
        payload = {
            "txs_hashes": tx_hashes,
            "decode_as_json": decode_as_json,
        }
        return self._post_json(url, payload)

    def get_output_distribution(
        self,
        amounts: Optional[List[int]] = None,
        from_height: int = 0,
        to_height: int = 0,
        cumulative: bool = True,
    ) -> List[int]:
        params = {
            "amounts": amounts if amounts is not None else [0],
            "from_height": from_height,
            "to_height": to_height,
            "cumulative": cumulative,
        }
        result = self._json_rpc("get_output_distribution", params)
        distributions = result.get("distributions", [])
        if not distributions:
            return []
        return distributions[0].get("data", {}).get("distribution", [])

    @staticmethod
    def estimate_block_height(
        output_offset: int,
        cumulative_distribution: List[int],
        start_height: int = 0,
    ) -> int:
        """Estimate the block height for a cumulative output offset via binary search."""
        if not cumulative_distribution:
            raise ValueError("Cumulative output distribution is empty.")
        idx = bisect_left(cumulative_distribution, output_offset)
        idx = min(idx, len(cumulative_distribution) - 1)
        return start_height + idx

    def analyze_recent_blocks(self, num_blocks: int = 10) -> Dict[str, Any]:
        """Compute ring-age statistics for inputs in recent blocks."""
        tip_height = self.get_block_count() - 1
        start_height = max(0, tip_height - num_blocks + 1)
        cumulative_dist = self.get_output_distribution(
            amounts=[0], from_height=0, to_height=tip_height, cumulative=True
        )

        ages_in_blocks: List[int] = []
        for height in range(start_height, tip_height + 1):
            block = self.get_block(height)
            tx_hashes = block.get("tx_hashes", [])
            if not tx_hashes:
                continue

            tx_resp = self.get_transactions(tx_hashes, decode_as_json=True)
            for tx_entry in tx_resp.get("txs", []):
                tx_json_str = tx_entry.get("as_json")
                if not tx_json_str:
                    continue
                tx_data = json.loads(tx_json_str)
                for vin in tx_data.get("vin", []):
                    key_input = vin.get("key")
                    if not key_input:
                        continue
                    key_offsets = key_input.get("key_offsets", [])
                    cumulative_offset = 0
                    for rel_offset in key_offsets:
                        cumulative_offset += rel_offset
                        est_height = self.estimate_block_height(
                            cumulative_offset, cumulative_dist
                        )
                        age = max(0, height - est_height)
                        ages_in_blocks.append(age)

        if not ages_in_blocks:
            return {
                "min_age_blocks": 0,
                "median_age_blocks": 0.0,
                "max_age_blocks": 0,
                "age_spread_ratio": 0.0,
                "sample_size": 0,
            }

        min_age = min(ages_in_blocks)
        median_age = float(statistics.median(ages_in_blocks))
        max_age = max(ages_in_blocks)
        spread_ratio = (
            float(max_age) / float(min_age)
            if min_age > 0
            else float(max_age)
        )

        return {
            "min_age_blocks": min_age,
            "median_age_blocks": median_age,
            "max_age_blocks": max_age,
            "age_spread_ratio": spread_ratio,
            "sample_size": len(ages_in_blocks),
        }
