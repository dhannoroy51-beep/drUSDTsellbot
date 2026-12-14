"""On-chain verification for BEP-20 USDT and Plasma USDT0 payments.

No transaction-age cutoff is applied. A transaction is evaluated by its hash,
chain, receipt, token Transfer log, recipient, exact amount and finality.
"""
from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation

from config import (
    BEP20_RPC_URL, PLASMA_RPC_URL,
    BEP20_TOKEN_ADDRESS, PLASMA_TOKEN_ADDRESS,
    BEP20_CHAIN_ID, PLASMA_CHAIN_ID,
    BEP20_TOKEN_DECIMALS, PLASMA_TOKEN_DECIMALS,
    BEP20_MIN_CONFIRMATIONS,
)

log = logging.getLogger(__name__)
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
HASH_RE = re.compile(r"^(?:0x)?[0-9a-fA-F]{64}$")

NETWORKS = {
    "BEP-20": {
        "rpc": BEP20_RPC_URL,
        "chain_id": BEP20_CHAIN_ID,
        "token": BEP20_TOKEN_ADDRESS.lower(),
        "decimals": BEP20_TOKEN_DECIMALS,
        "confirmations": BEP20_MIN_CONFIRMATIONS,
        "finalized_tag": False,
    },
    "Plasma": {
        "rpc": PLASMA_RPC_URL,
        "chain_id": PLASMA_CHAIN_ID,
        "token": PLASMA_TOKEN_ADDRESS.lower(),
        "decimals": PLASMA_TOKEN_DECIMALS,
        "confirmations": 1,
        "finalized_tag": True,
    },
}


def _rpc(url: str, method: str, params: list):
    if not url:
        raise RuntimeError("RPC URL is not configured")
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    request = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=18) as response:
            body = json.loads(response.read().decode())
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"RPC request failed: {exc}") from exc
    if body.get("error"):
        raise RuntimeError(f"RPC error: {body['error']}")
    return body.get("result")


def verify_usdt_transfer(
    network: str, tx_hash: str, receiving_address: str,
    expected_amount: str | Decimal, expected_sender_address: str,
) -> dict:
    """Return {verified, reason, ...}; never approves on an inconclusive result."""
    cfg = NETWORKS.get(network)
    if not cfg:
        return {"verified": False, "reason": "unsupported_network"}
    if not HASH_RE.fullmatch(tx_hash or ""):
        return {"verified": False, "reason": "invalid_hash"}
    if not re.fullmatch(r"0x[a-fA-F0-9]{40}", receiving_address or ""):
        return {"verified": False, "reason": "invalid_receiving_address"}
    if not re.fullmatch(r"0x[a-fA-F0-9]{40}", expected_sender_address or ""):
        return {"verified": False, "reason": "invalid_sender_address"}

    tx_hash = "0x" + tx_hash.lower().removeprefix("0x")
    try:
        chain_hex = _rpc(cfg["rpc"], "eth_chainId", [])
        if int(chain_hex, 16) != cfg["chain_id"]:
            return {"verified": False, "reason": "wrong_rpc_chain"}

        receipt = _rpc(cfg["rpc"], "eth_getTransactionReceipt", [tx_hash])
        if receipt is None:
            # Distinguish a transaction sent on the other supported chain from a
            # genuinely unknown hash. The configured RPC endpoints must support
            # historical receipt lookup so old transactions remain verifiable.
            other_network = "Plasma" if network == "BEP-20" else "BEP-20"
            other_cfg = NETWORKS[other_network]
            try:
                other_chain = _rpc(other_cfg["rpc"], "eth_chainId", [])
                if int(other_chain, 16) == other_cfg["chain_id"]:
                    other_receipt = _rpc(other_cfg["rpc"], "eth_getTransactionReceipt", [tx_hash])
                    if other_receipt is not None:
                        return {"verified": False, "reason": "wrong_network", "detected_network": other_network}
            except Exception:
                # An unavailable alternate RPC does not make the selected-chain
                # result conclusive; let the caller retry instead of rejecting.
                return {"verified": False, "reason": "rpc_unavailable_or_invalid_response"}
            return {"verified": False, "reason": "transaction_not_found"}
        if int(receipt.get("status", "0x0"), 16) != 1:
            return {"verified": False, "reason": "transaction_failed"}

        expected = Decimal(str(expected_amount))
        if not expected.is_finite() or expected <= 0:
            return {"verified": False, "reason": "invalid_expected_amount"}
        scale = 10 ** cfg["decimals"]
        raw_expected = expected * scale
        if raw_expected != raw_expected.to_integral_value():
            return {"verified": False, "reason": "amount_precision_not_supported"}
        raw_expected = int(raw_expected)
        target = receiving_address.lower().replace("0x", "")

        matching = []
        recipient_matching = []
        received_raw_total = 0
        configured_token_transfers = 0
        any_token_transfer_logs = 0
        expected_sender = expected_sender_address.lower().replace("0x", "")
        for event in receipt.get("logs", []):
            topics = event.get("topics") or []
            if len(topics) < 3 or not topics[0] or topics[0].lower() != TRANSFER_TOPIC:
                continue
            any_token_transfer_logs += 1
            if event.get("address", "").lower() != cfg["token"]:
                continue
            configured_token_transfers += 1
            recipient_topic = topics[2].lower()
            recipient = recipient_topic[-40:]
            sender = topics[1][-40:].lower()
            if recipient != target or sender == "0" * 40:
                continue
            try:
                raw_value = int(event.get("data", "0x0"), 16)
            except ValueError:
                continue
            transfer = {
                "log_index": int(event.get("logIndex", "0x0"), 16),
                "from": "0x" + sender,
                "to": receiving_address,
                "raw_amount": str(raw_value),
            }
            recipient_matching.append(transfer)
            if sender == expected_sender:
                received_raw_total += raw_value
                matching.append(transfer)

        if not configured_token_transfers:
            reason = "wrong_token_contract" if any_token_transfer_logs else "no_token_transfer"
            return {"verified": False, "reason": reason}
        if not recipient_matching:
            return {"verified": False, "reason": "wrong_receiving_address"}
        if not matching:
            return {
                "verified": False, "reason": "wrong_sender_address",
                "observed_senders": sorted({item["from"] for item in recipient_matching}),
            }
        if received_raw_total != raw_expected:
            return {
                "verified": False,
                "reason": "amount_mismatch",
                "matching_transfers": len(matching),
                "received_raw_total": str(received_raw_total),
            }

        block_number = int(receipt.get("blockNumber", "0x0"), 16)
        latest = _rpc(cfg["rpc"], "eth_blockNumber", [])
        latest_number = int(latest, 16)
        confirmations = max(0, latest_number - block_number + 1)

        if cfg["finalized_tag"]:
            try:
                finalized = _rpc(cfg["rpc"], "eth_getBlockByNumber", ["finalized", False])
                finalized_number = int(finalized["number"], 16) if finalized and finalized.get("number") else -1
                if finalized_number < block_number:
                    return {"verified": False, "reason": "awaiting_finality", "confirmations": confirmations}
            except Exception:
                # Conservative fallback where the provider does not implement finalized tag.
                if confirmations < 12:
                    return {"verified": False, "reason": "awaiting_confirmations", "confirmations": confirmations}
        elif confirmations < cfg["confirmations"]:
            return {"verified": False, "reason": "awaiting_confirmations", "confirmations": confirmations}

        return {
            "verified": True,
            "reason": "verified",
            "chain_id": cfg["chain_id"],
            "token_contract": cfg["token"],
            "block_number": block_number,
            "confirmations": confirmations,
            "log_indices": [item["log_index"] for item in matching],
            "senders": sorted({item["from"] for item in matching}),
            "expected_sender": expected_sender_address,
            "recipient": matching[0]["to"],
            "amount": str(expected),
            "transaction_hash": tx_hash,
        }
    except (RuntimeError, ValueError, TypeError, InvalidOperation, KeyError) as exc:
        log.warning("Payment verification inconclusive for %s on %s: %s", tx_hash, network, exc)
        return {"verified": False, "reason": "rpc_unavailable_or_invalid_response", "detail": str(exc)[:300]}
