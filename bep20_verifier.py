"""BEP-20 USDT verification through the Etherscan API V2 (BNB Smart Chain).

Transient/API failures are always returned as pending, never as a payment rejection.
"""
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation

ETHERSCAN_API_URL = "https://api.etherscan.io/v2/api"
ETHERSCAN_API_KEY = os.getenv("ETHERSCAN_API_KEY", "").strip()
BSC_CHAIN_ID = "56"
USDT_BSC_CONTRACT = "0x55d398326f99059fF775485246999027B3197955"
MIN_CONFIRMATIONS = max(1, int(os.getenv("BEP20_MIN_CONFIRMATIONS", "12")))
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
HASH_RE = re.compile(r"^(?:0x)?[0-9a-fA-F]{64}$")
ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


class EtherscanUnavailable(Exception):
    """An API/configuration/transport problem; retry later rather than reject."""


def _api_call(action, **params):
    if not ETHERSCAN_API_KEY:
        raise EtherscanUnavailable("ETHERSCAN_API_KEY সেট করা নেই।")

    query = {
        "chainid": BSC_CHAIN_ID,
        "module": "proxy",
        "action": action,
        "apikey": ETHERSCAN_API_KEY,
        **params,
    }
    url = ETHERSCAN_API_URL + "?" + urllib.parse.urlencode(query)
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "DRSellBot/1.0"},
        method="GET",
    )

    last_error = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                raw = response.read(2 * 1024 * 1024 + 1)
                if len(raw) > 2 * 1024 * 1024:
                    raise EtherscanUnavailable("Etherscan response অস্বাভাবিক বড়।")
                payload = json.loads(raw.decode("utf-8"))

            # Proxy endpoints return JSON-RPC result; some API errors use
            # Etherscan's status/message/result envelope instead.
            if isinstance(payload, dict) and payload.get("error"):
                raise EtherscanUnavailable(str(payload["error"]))
            if isinstance(payload, dict) and payload.get("status") == "0":
                message = str(payload.get("result") or payload.get("message") or "Etherscan API error")
                raise EtherscanUnavailable(message)
            if not isinstance(payload, dict) or "result" not in payload:
                raise EtherscanUnavailable("Etherscan থেকে অচেনা response পাওয়া গেছে।")
            return payload["result"]
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read(1000).decode("utf-8", "replace")
            except Exception:
                pass
            last_error = f"HTTP {exc.code}: {body or exc.reason}"
            # Retry only temporary server/rate-limit errors.
            if exc.code not in (408, 425, 429, 500, 502, 503, 504):
                break
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            last_error = str(exc)
        except EtherscanUnavailable as exc:
            last_error = str(exc)
            lowered = last_error.lower()
            retryable = any(word in lowered for word in (
                "rate limit", "max rate", "temporar", "timeout", "timed out",
                "busy", "server", "try again", "502", "503", "504",
            ))
            if not retryable:
                break
        except Exception as exc:
            last_error = f"Unexpected API error: {exc}"
            break

        if attempt < 2:
            time.sleep(0.7 * (2 ** attempt))

    raise EtherscanUnavailable(last_error or "Etherscan API request ব্যর্থ হয়েছে।")


def _normal_address(value):
    return str(value or "").lower()


def _hex_int(value, field_name):
    try:
        return int(str(value), 16)
    except (TypeError, ValueError):
        raise EtherscanUnavailable(f"Etherscan response-এ {field_name} সঠিক নয়।")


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
        # chainid=56 on every Etherscan V2 request explicitly selects BNB Smart Chain.
        tx = _api_call("eth_getTransactionByHash", txhash=tx_hash)
        if tx is None:
            return {"status": "rejected", "reason": "TxID/Hash সঠিক নয়। BNB Smart Chain-এ Transaction পাওয়া যায়নি।"}
        if not isinstance(tx, dict) or str(tx.get("hash", "")).lower() != tx_hash:
            return {"status": "pending", "reason": "Etherscan থেকে Transaction details অসম্পূর্ণ পাওয়া গেছে।"}

        receipt = _api_call("eth_getTransactionReceipt", txhash=tx_hash)
        if receipt is None:
            return {"status": "pending", "reason": "Transaction এখনো mined/confirmed হয়নি।"}
        if not isinstance(receipt, dict):
            return {"status": "pending", "reason": "Transaction Receipt এখনো প্রস্তুত নয়।"}
        if str(receipt.get("transactionHash", "")).lower() != tx_hash:
            return {"status": "pending", "reason": "Transaction Receipt যাচাই করা যায়নি; পুনরায় চেষ্টা হবে।"}
        if _hex_int(receipt.get("status", "0x0"), "status") != 1:
            return {"status": "rejected", "reason": "Transaction Failed (সফল হয়নি)।"}

        block_value = receipt.get("blockNumber")
        if not block_value:
            return {"status": "pending", "reason": "Transaction এখনো block confirmation পায়নি।"}
        latest_block = _api_call("eth_blockNumber")
        confirmations = _hex_int(latest_block, "latest block") - _hex_int(block_value, "receipt block") + 1
        if confirmations < 0:
            return {"status": "pending", "reason": "Block data সামঞ্জস্যপূর্ণ নয়; পুনরায় যাচাই হবে।"}
        if confirmations < MIN_CONFIRMATIONS:
            return {
                "status": "rejected",
                "reason": f"TxID/Hash এখনো প্রয়োজনীয় confirmation পায়নি ({confirmations}/{MIN_CONFIRMATIONS})। একই Hash confirmation সম্পন্ন হলে আবার submit করা যাবে।",
                "confirmations": confirmations,
            }

        recipient = _normal_address(receiving_address)
        token = _normal_address(USDT_BSC_CONTRACT)
        total_units = 0
        other_token_to_recipient = False
        matching_contract_seen = False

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
            return {
                "status": "rejected",
                "reason": f"Amount সঠিক নয়। প্রয়োজন {expected.normalize()} USDT, পাওয়া গেছে {actual.normalize()} USDT।",
            }

        return {
            "status": "verified",
            "reason": "BEP-20 USDT payment verified.",
            "confirmations": confirmations,
            "amount": str(expected),
            "tx_hash": tx_hash,
            "from_address": str(tx.get("from", "")),
            "to_address": str(receiving_address),
            "token_contract": USDT_BSC_CONTRACT,
            "chain_id": int(BSC_CHAIN_ID),
        }
    except EtherscanUnavailable as exc:
        return {"status": "pending", "reason": f"Etherscan API সাময়িকভাবে unavailable: {exc}"}
    except Exception as exc:
        # Never turn unexpected API/parser issues into a false payment rejection.
        return {"status": "pending", "reason": f"Verification সাময়িকভাবে সম্পন্ন হয়নি: {exc}"}
