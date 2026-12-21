"""Polygon USDT verification using public Polygon PoS JSON-RPC endpoints.

RPC transport/provider failures are pending/retryable, never payment rejection.
"""
import json
import os
import re
import time
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation

POLYGON_CHAIN_ID = 137
USDT_POLYGON_CONTRACT = "0xc2132D05D31c914a87C6611C10748AEb04B58e8F"
MIN_CONFIRMATIONS = max(1, int(os.getenv("POLYGON_MIN_CONFIRMATIONS", "128")))
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
HASH_RE = re.compile(r"^(?:0x)?[0-9a-fA-F]{64}$")
ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")

# Override with comma-separated URLs in POLYGON_RPC_URL. Defaults are public endpoints.
_DEFAULT_RPC_URLS = (
    "https://polygon-rpc.com",
    "https://polygon-bor-rpc.publicnode.com",
    "https://polygon.drpc.org",
    "https://polygon.llamarpc.com",
)
RPC_URLS = tuple(
    url.strip().rstrip("/")
    for url in os.getenv("POLYGON_RPC_URL", ",".join(_DEFAULT_RPC_URLS)).split(",")
    if url.strip()
)


class RPCUnavailable(Exception):
    """RPC/configuration/transport problem; retry later rather than reject."""


def _rpc_call(url, method, params):
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode("utf-8")
    request = urllib.request.Request(
        url, data=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "DRSellBot/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=12) as response:
        raw = response.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        raise RPCUnavailable("RPC response অস্বাভাবিক বড়।")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or data.get("error"):
        raise RPCUnavailable(str(data.get("error") if isinstance(data, dict) else "অচেনা RPC response"))
    if "result" not in data:
        raise RPCUnavailable("RPC response-এ result পাওয়া যায়নি।")
    return data["result"]


def _rpc_agreement_key(method, value):
    """Build a canonical quorum fingerprint from security-relevant RPC fields.

    Providers may add optional JSON fields or serialize equivalent hex values
    differently. Compare the fields consumed by the verifier, not the entire
    provider-specific JSON object. Unknown methods retain strict comparison.
    """
    def norm(v):
        if isinstance(v, str) and v.startswith("0X"):
            return "0x" + v[2:].lower()
        if isinstance(v, str) and v.startswith("0x"):
            return v.lower()
        return v

    if method == "eth_getTransactionByHash":
        if value is None:
            return ("null",)
        if not isinstance(value, dict):
            return ("malformed", repr(value))
        fields = ("hash", "blockHash", "blockNumber", "from", "to", "value", "input", "nonce", "chainId")
        return tuple(norm(value.get(k)) for k in fields)
    if method == "eth_getTransactionReceipt":
        if value is None:
            return ("null",)
        if not isinstance(value, dict):
            return ("malformed", repr(value))
        logs = value.get("logs")
        if not isinstance(logs, list):
            logs_key = ("invalid-logs",)
        else:
            log_items = [(
                norm(log.get("address")),
                tuple(norm(x) for x in (log.get("topics") or [])),
                norm(log.get("data")), norm(log.get("transactionHash")),
                norm(log.get("blockHash")), norm(log.get("logIndex")),
                bool(log.get("removed", False)),
            ) for log in logs if isinstance(log, dict)]
            logs_key = tuple(sorted(log_items, key=lambda item: json.dumps(item, sort_keys=True)))
            if len(logs_key) != len(logs):
                logs_key = ("malformed-log",)
        return (norm(value.get("transactionHash")), norm(value.get("blockHash")),
                norm(value.get("blockNumber")), norm(value.get("status")), logs_key)
    if method == "eth_getBlockByNumber":
        if value is None:
            return ("null",)
        if not isinstance(value, dict):
            return ("malformed", repr(value))
        return tuple(norm(value.get(k)) for k in ("number", "hash", "parentHash"))
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _rpc_any(method, params):
    """Require quorum on canonical security fields; use conservative head height."""
    if not RPC_URLS:
        raise RPCUnavailable("RPC URL-এ কোনো endpoint সেট করা নেই।")
    quorum = max(2, int(os.getenv("RPC_MIN_AGREEMENT", "2")))
    unique_urls = tuple(dict.fromkeys(RPC_URLS))
    if len(unique_urls) < quorum:
        raise RPCUnavailable(f"RPC quorum-এর জন্য অন্তত {quorum}টি আলাদা endpoint প্রয়োজন।")
    results, errors = [], []
    for url in unique_urls:
        try:
            results.append(_rpc_call(url, method, params))
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError,
                json.JSONDecodeError, RPCUnavailable) as exc:
            errors.append(f"{url}: {exc}")
    if len(results) < quorum:
        raise RPCUnavailable("প্রয়োজনীয় সংখ্যক RPC provider response দেয়নি: " + " | ".join(errors[-3:]))
    if method == "eth_blockNumber":
        heights = [_hex_int(value, "latest block") for value in results]
        return hex(min(heights))
    buckets = {}
    for value in results:
        key = _rpc_agreement_key(method, value)
        buckets.setdefault(key, []).append(value)
    winner = max(buckets.values(), key=len)
    if len(winner) < quorum:
        raise RPCUnavailable("RPC provider-গুলোর গুরুত্বপূর্ণ transaction/block data-তে quorum agreement পাওয়া যায়নি।")
    return winner[0]


def _normal_address(value):
    return str(value or "").lower()


def _hex_int(value, field_name):
    try:
        return int(str(value), 16)
    except (TypeError, ValueError):
        raise RPCUnavailable(f"RPC response-এ {field_name} সঠিক নয়।")


def verify_polygon_usdt(tx_hash, expected_amount, receiving_address):
    """Return status verified/rejected/pending and a human-readable reason."""
    raw_hash = str(tx_hash or "").strip()
    if not HASH_RE.fullmatch(raw_hash):
        return {"status": "rejected", "reason": "Transaction Hash সঠিক নয় (64-character TxHash প্রয়োজন)।"}
    if not ADDRESS_RE.fullmatch(str(receiving_address or "").strip()):
        return {"status": "pending", "reason": "Polygon Receiving Address Config-এ সঠিকভাবে সেট করা নেই।"}
    try:
        expected = Decimal(str(expected_amount))
        if not expected.is_finite() or expected <= 0:
            return {"status": "pending", "reason": "অর্ডারের Amount সঠিক নয়; Admin-এর যাচাই প্রয়োজন।"}
        expected_units = expected * Decimal(10**6)
        if expected_units != expected_units.to_integral_value():
            return {"status": "pending", "reason": "অর্ডারের Amount USDT precision-এর বাইরে; Admin-এর যাচাই প্রয়োজন।"}
    except (InvalidOperation, ValueError, TypeError):
        return {"status": "pending", "reason": "অর্ডারের Amount parse করা যায়নি; Admin-এর যাচাই প্রয়োজন।"}

    tx_hash = "0x" + raw_hash.removeprefix("0x").removeprefix("0X").lower()
    try:
        chain_id = _hex_int(_rpc_any("eth_chainId", []), "chain ID")
        if chain_id != POLYGON_CHAIN_ID:
            raise RPCUnavailable(f"RPC ভুল নেটওয়ার্কে যুক্ত (chain ID {chain_id}; Polygon chain ID 137 প্রয়োজন)।")

        tx = _rpc_any("eth_getTransactionByHash", [tx_hash])
        if tx is None:
            # _rpc_any returns None only when the configured quorum agrees on
            # the JSON-RPC null result. Provider outages/disagreement raise
            # RPCUnavailable and remain retryable in the outer exception path.
            return {"status": "rejected", "reason": "এই Transaction Hash-এ কোনো Transaction পাওয়া যায়নি। TxID সঠিকভাবে দিন এবং সঠিক Network নির্বাচন করুন।", "error_type": "transaction_not_found"}
        if not isinstance(tx, dict) or str(tx.get("hash", "")).lower() != tx_hash:
            return {"status": "pending", "reason": "RPC থেকে Transaction details অসম্পূর্ণ পাওয়া গেছে; আবার চেষ্টা করুন।"}

        receipt = _rpc_any("eth_getTransactionReceipt", [tx_hash])
        if receipt is None:
            return {"status": "pending", "reason": "Transaction এখনো mined হয়নি বা Receipt পাওয়া যায়নি।"}
        if not isinstance(receipt, dict) or str(receipt.get("transactionHash", "")).lower() != tx_hash:
            return {"status": "pending", "reason": "Transaction Receipt যাচাই করা যায়নি; পুনরায় চেষ্টা করুন।"}
        tx_block_hash = str(tx.get("blockHash") or "").lower()
        receipt_block_hash = str(receipt.get("blockHash") or "").lower()
        if not re.fullmatch(r"0x[0-9a-f]{64}", tx_block_hash) or not re.fullmatch(r"0x[0-9a-f]{64}", receipt_block_hash):
            return {"status": "pending", "reason": "Transaction-এর canonical block hash পাওয়া যায়নি; পুনরায় যাচাই হবে।"}
        if tx_block_hash != receipt_block_hash:
            return {"status": "pending", "reason": "Transaction ও Receipt block data মিলেনি; পুনরায় যাচাই প্রয়োজন।"}
        tx_block_number = tx.get("blockNumber")
        block_value = receipt.get("blockNumber")
        if not tx_block_number or not block_value or str(tx_block_number).lower() != str(block_value).lower():
            return {"status": "pending", "reason": "Transaction ও Receipt block number মিলেনি; পুনরায় যাচাই প্রয়োজন।"}
        if _hex_int(receipt.get("status", "0x0"), "status") != 1:
            return {"status": "rejected", "reason": "Transaction Failed (সফল হয়নি)।"}

        # Re-fetch the receipt block by height and compare its canonical hash.
        # This detects a stale/orphaned receipt returned during a reorg window.
        canonical_block = _rpc_any("eth_getBlockByNumber", [block_value, False])
        if not isinstance(canonical_block, dict) or not canonical_block.get("hash"):
            return {"status": "pending", "reason": "Canonical block যাচাই করা যায়নি; পুনরায় যাচাই হবে।"}
        if str(canonical_block.get("hash", "")).lower() != receipt_block_hash:
            return {"status": "pending", "reason": "Transaction block canonical নয় বা reorg হয়েছে; পুনরায় যাচাই হবে।"}

        latest_block = _hex_int(_rpc_any("eth_blockNumber", []), "latest block")
        confirmations = latest_block - _hex_int(block_value, "receipt block") + 1
        if confirmations < 0:
            return {"status": "pending", "reason": "Block data সামঞ্জস্যপূর্ণ নয়; পুনরায় যাচাই হবে।"}
        if confirmations < MIN_CONFIRMATIONS:
            return {"status": "pending", "reason": f"Transaction confirmation সম্পূর্ণ হয়নি ({confirmations}/{MIN_CONFIRMATIONS})। পরে একই Hash দিয়ে আবার চেষ্টা করুন.", "confirmations": confirmations}

        # Verify the expected token contract is deployed and reports the expected decimals
        # at the payment block. This prevents accepting a wrong-chain/wrong-token config.
        contract_code = _rpc_any("eth_getCode", [USDT_POLYGON_CONTRACT, block_value])
        if not isinstance(contract_code, str) or contract_code in ("0x", "0x0", ""):
            return {"status": "pending", "reason": "Token contract-এর on-chain code যাচাই করা যায়নি; payment Pending রাখা হয়েছে."}
        decimals_raw = _rpc_any("eth_call", [{"to": USDT_POLYGON_CONTRACT, "data": "0x313ce567"}, block_value])
        decimals_value = _hex_int(decimals_raw, "token decimals")
        if decimals_value != 6:
            return {"status": "pending", "reason": "Token contract decimals প্রত্যাশিত মানের সঙ্গে মিলেনি; Admin verification প্রয়োজন."}

        recipient = _normal_address(receiving_address)
        token = _normal_address(USDT_POLYGON_CONTRACT)
        total_units = 0
        matching_contract_seen = False
        other_token_to_recipient = False
        transfer_senders = set()
        seen_log_indexes = set()
        receipt_logs = receipt.get("logs")
        if not isinstance(receipt_logs, list):
            return {"status": "pending", "reason": "Receipt logs সঠিক format-এ পাওয়া যায়নি; পুনরায় যাচাই হবে।"}
        for log in receipt_logs:
            if not isinstance(log, dict):
                return {"status": "pending", "reason": "Receipt-এ malformed log পাওয়া গেছে; পুনরায় যাচাই হবে।"}
            if log.get("removed") is True:
                return {"status": "pending", "reason": "Reorg-সংক্রান্ত removed log পাওয়া গেছে; পুনরায় যাচাই হবে।"}
            # Require explicit receipt binding; never fill missing RPC fields
            # with locally expected values (which could mask a malformed response).
            log_tx_hash = str(log.get("transactionHash") or "").lower()
            log_block_hash = str(log.get("blockHash") or "").lower()
            log_index = str(log.get("logIndex") or "").lower()
            if (log_tx_hash != tx_hash or log_block_hash != receipt_block_hash
                    or not re.fullmatch(r"0x[0-9a-f]+", log_index)):
                return {"status": "pending", "reason": "Receipt log transaction/block/index binding যাচাই করা যায়নি; পুনরায় যাচাই হবে।"}
            if log_index in seen_log_indexes:
                return {"status": "pending", "reason": "Receipt-এ duplicate log index পাওয়া গেছে; পুনরায় যাচাই হবে।"}
            seen_log_indexes.add(log_index)
            topics = log.get("topics") or []
            if not topics or str(topics[0]).lower() != TRANSFER_TOPIC:
                continue
            if len(topics) != 3:
                return {"status": "pending", "reason": "ERC-20 Transfer log-এর topic format সঠিক নয়; পুনরায় যাচাই হবে।"}
            try:
                from_topic = str(topics[1]).lower()
                to_topic = str(topics[2]).lower()
                if not re.fullmatch(r"0x[0-9a-f]{64}", from_topic) or not re.fullmatch(r"0x[0-9a-f]{64}", to_topic):
                    raise ValueError("invalid indexed address")
                from_addr = "0x" + from_topic[-40:]
                to_addr = "0x" + to_topic[-40:]
                data_value = str(log.get("data", ""))
                if not re.fullmatch(r"0x[0-9a-fA-F]{64}", data_value):
                    raise ValueError("invalid uint256 data")
                value = int(data_value, 16)
            except (TypeError, ValueError):
                return {"status": "pending", "reason": "Transfer log data malformed; পুনরায় যাচাই হবে।"}
            if _normal_address(to_addr) != recipient:
                continue
            if _normal_address(log.get("address")) == token:
                matching_contract_seen = True
                total_units += value
                transfer_senders.add(_normal_address(from_addr))
            else:
                other_token_to_recipient = True

        if not matching_contract_seen:
            if other_token_to_recipient:
                return {"status": "rejected", "reason": "Coin সঠিক নয়। Polygon USDT পাঠানো হয়নি।"}
            return {"status": "rejected", "reason": "Receiving Address-এ Polygon USDT transfer পাওয়া যায়নি।"}
        if Decimal(total_units) != expected_units:
            actual = Decimal(total_units) / Decimal(10**6)
            return {"status": "rejected", "reason": f"Amount সঠিক নয়। প্রয়োজন {expected.normalize()} USDT, পাওয়া গেছে {actual.normalize()} USDT।"}

        return {
            "status": "verified", "reason": "Polygon USDT payment verified.",
            "confirmations": confirmations, "amount": str(expected), "tx_hash": tx_hash,
            "from_address": next(iter(transfer_senders)) if len(transfer_senders) == 1 else "multiple",
            "transfer_from_addresses": sorted(transfer_senders), "to_address": str(receiving_address),
            "token_contract": USDT_POLYGON_CONTRACT, "chain_id": POLYGON_CHAIN_ID,
        }
    except RPCUnavailable as exc:
        # An RPC/provider failure is not proof that a user's payment is invalid.
        # Keep the order pending so the background verifier can retry safely.
        return {
            "status": "pending",
            "reason": "RPC সাময়িকভাবে পাওয়া যাচ্ছে না। Transaction নিরাপদে Pending রাখা হয়েছে; স্বয়ংক্রিয়ভাবে আবার যাচাই হবে।",
            "error_type": "rpc_error",
        }
    except Exception:
        # Unexpected verifier errors are also inconclusive; never reject on an
        # internal exception. Detailed diagnostics stay in server logs.
        return {
            "status": "pending",
            "reason": "Verification সাময়িকভাবে সম্পন্ন হয়নি। Transaction Pending রাখা হয়েছে এবং আবার যাচাই হবে।",
            "error_type": "verification_error",
        }
