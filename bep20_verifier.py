"""BEP-20 USDT verification using public BNB Smart Chain JSON-RPC endpoints.

RPC transport/provider failures are pending/retryable, never payment rejection.
"""
import json
import os
import re
import time
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation

BSC_CHAIN_ID = 56
USDT_BSC_CONTRACT = "0x55d398326f99059fF775485246999027B3197955"
MIN_CONFIRMATIONS = max(1, int(os.getenv("BEP20_MIN_CONFIRMATIONS", "12")))
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
HASH_RE = re.compile(r"^(?:0x)?[0-9a-fA-F]{64}$")
ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")

# Override with comma-separated URLs in BSC_RPC_URL. Defaults are public endpoints.
_DEFAULT_RPC_URLS = (
    "https://bsc-dataseed.bnbchain.org",
    "https://bsc-dataseed-public.bnbchain.org",
    "https://bsc-rpc.publicnode.com",
    "https://bsc-dataseed.nariox.org",
)
RPC_URLS = tuple(
    url.strip().rstrip("/")
    for url in os.getenv("BSC_RPC_URL", ",".join(_DEFAULT_RPC_URLS)).split(",")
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


def _rpc_any(method, params):
    if not RPC_URLS:
        raise RPCUnavailable("BSC_RPC_URL-এ কোনো RPC URL সেট করা নেই।")
    errors = []
    for url in RPC_URLS:
        for attempt in range(2):
            try:
                return _rpc_call(url, method, params)
            except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError,
                    json.JSONDecodeError, RPCUnavailable) as exc:
                errors.append(f"{url}: {exc}")
                if attempt == 0:
                    time.sleep(0.35)
    raise RPCUnavailable("সব Public RPC endpoint ব্যর্থ: " + " | ".join(errors[-4:]))


def _normal_address(value):
    return str(value or "").lower()


def _hex_int(value, field_name):
    try:
        return int(str(value), 16)
    except (TypeError, ValueError):
        raise RPCUnavailable(f"RPC response-এ {field_name} সঠিক নয়।")


def verify_bep20_usdt(tx_hash, expected_amount, receiving_address):
    """Return status verified/rejected/pending and a human-readable reason."""
    raw_hash = str(tx_hash or "").strip()
    if not HASH_RE.fullmatch(raw_hash):
        return {"status": "rejected", "reason": "Transaction Hash সঠিক নয় (64-character TxHash প্রয়োজন)।"}
    if not ADDRESS_RE.fullmatch(str(receiving_address or "").strip()):
        return {"status": "pending", "reason": "BEP-20 Receiving Address Config-এ সঠিকভাবে সেট করা নেই।"}
    try:
        expected = Decimal(str(expected_amount))
        if not expected.is_finite() or expected <= 0:
            return {"status": "pending", "reason": "অর্ডারের Amount সঠিক নয়; Admin-এর যাচাই প্রয়োজন।"}
        expected_units = expected * Decimal(10**18)
        if expected_units != expected_units.to_integral_value():
            return {"status": "pending", "reason": "অর্ডারের Amount USDT precision-এর বাইরে; Admin-এর যাচাই প্রয়োজন।"}
    except (InvalidOperation, ValueError, TypeError):
        return {"status": "pending", "reason": "অর্ডারের Amount parse করা যায়নি; Admin-এর যাচাই প্রয়োজন।"}

    tx_hash = "0x" + raw_hash.removeprefix("0x").removeprefix("0X").lower()
    try:
        chain_id = _hex_int(_rpc_any("eth_chainId", []), "chain ID")
        if chain_id != BSC_CHAIN_ID:
            raise RPCUnavailable(f"RPC ভুল নেটওয়ার্কে যুক্ত (chain ID {chain_id}; BSC chain ID 56 প্রয়োজন)।")

        tx = _rpc_any("eth_getTransactionByHash", [tx_hash])
        if tx is None:
            return {"status": "pending", "reason": "এই Hash-এর Transaction এখনো RPC-তে পাওয়া যায়নি। কিছুক্ষণ পর আবার চেষ্টা করুন।"}
        if not isinstance(tx, dict) or str(tx.get("hash", "")).lower() != tx_hash:
            return {"status": "pending", "reason": "RPC থেকে Transaction details অসম্পূর্ণ পাওয়া গেছে; আবার চেষ্টা করুন।"}

        receipt = _rpc_any("eth_getTransactionReceipt", [tx_hash])
        if receipt is None:
            return {"status": "pending", "reason": "Transaction এখনো mined হয়নি বা Receipt পাওয়া যায়নি।"}
        if not isinstance(receipt, dict) or str(receipt.get("transactionHash", "")).lower() != tx_hash:
            return {"status": "pending", "reason": "Transaction Receipt যাচাই করা যায়নি; পুনরায় চেষ্টা করুন।"}
        tx_block_hash = str(tx.get("blockHash") or "").lower()
        receipt_block_hash = str(receipt.get("blockHash") or "").lower()
        if tx_block_hash and receipt_block_hash and tx_block_hash != receipt_block_hash:
            return {"status": "pending", "reason": "Transaction ও Receipt block data মিলেনি; পুনরায় যাচাই প্রয়োজন।"}
        if _hex_int(receipt.get("status", "0x0"), "status") != 1:
            return {"status": "rejected", "reason": "Transaction Failed (সফল হয়নি)।"}

        block_value = receipt.get("blockNumber")
        if not block_value:
            return {"status": "pending", "reason": "Transaction এখনো block confirmation পায়নি।"}
        latest_block = _hex_int(_rpc_any("eth_blockNumber", []), "latest block")
        confirmations = latest_block - _hex_int(block_value, "receipt block") + 1
        if confirmations < 0:
            return {"status": "pending", "reason": "Block data সামঞ্জস্যপূর্ণ নয়; পুনরায় যাচাই হবে।"}
        if confirmations < MIN_CONFIRMATIONS:
            return {"status": "pending", "reason": f"Transaction confirmation সম্পূর্ণ হয়নি ({confirmations}/{MIN_CONFIRMATIONS})। পরে একই Hash দিয়ে আবার চেষ্টা করুন.", "confirmations": confirmations}

        recipient = _normal_address(receiving_address)
        token = _normal_address(USDT_BSC_CONTRACT)
        total_units = 0
        matching_contract_seen = False
        other_token_to_recipient = False
        for log in receipt.get("logs") or []:
            topics = log.get("topics") or []
            if len(topics) < 3 or str(topics[0]).lower() != TRANSFER_TOPIC:
                continue
            try:
                to_addr = "0x" + str(topics[2])[-40:]
                value = int(str(log.get("data", "0x0")), 16)
            except (TypeError, ValueError):
                continue
            if _normal_address(to_addr) != recipient:
                continue
            if _normal_address(log.get("address")) == token:
                matching_contract_seen = True
                total_units += value
            else:
                other_token_to_recipient = True

        if not matching_contract_seen:
            if other_token_to_recipient:
                return {"status": "rejected", "reason": "Coin সঠিক নয়। BEP-20 USDT পাঠানো হয়নি।"}
            return {"status": "rejected", "reason": "Receiving Address-এ BEP-20 USDT transfer পাওয়া যায়নি।"}
        if Decimal(total_units) != expected_units:
            actual = Decimal(total_units) / Decimal(10**18)
            return {"status": "rejected", "reason": f"Amount সঠিক নয়। প্রয়োজন {expected.normalize()} USDT, পাওয়া গেছে {actual.normalize()} USDT।"}

        return {
            "status": "verified", "reason": "BEP-20 USDT payment verified.",
            "confirmations": confirmations, "amount": str(expected), "tx_hash": tx_hash,
            "from_address": str(tx.get("from", "")), "to_address": str(receiving_address),
            "token_contract": USDT_BSC_CONTRACT, "chain_id": BSC_CHAIN_ID,
        }
    except RPCUnavailable:
        # Fail closed: provider failure is inconclusive, never approval.
        # Keep it retryable internally; handlers must not approve pending results.
        return {
            "status": "rejected",
            "reason": "RPC error = Rejected. Submitted informations invalid. Please try again with valid informations.",
            "error_type": "rpc_error",
        }
    except Exception:
        # Unexpected failures are inconclusive, never evidence of invalid payment.
        return {
            "status": "rejected",
            "reason": "Verification error = Rejected. Submitted informations invalid. Please try again with valid informations.",
            "error_type": "verification_error",
        }
