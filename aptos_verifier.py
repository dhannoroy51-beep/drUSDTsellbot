"""Aptos Mainnet Tether USDt (Fungible Asset) transaction verifier.

Aptos commits transactions with finality; no EVM-style block confirmation count
is needed. A transfer is accepted only when the committed transaction succeeded,
contains the official USDt fungible-asset Deposit event, and the event's store is
the recipient's primary store for Tether's official metadata object.
"""
import json
import os
import re
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation

APTOS_MAINNET_URLS = tuple(
    u.strip().rstrip("/") for u in os.getenv(
        "APTOS_RPC_URL", "https://api.mainnet.aptoslabs.com/v1,https://fullnode.mainnet.aptoslabs.com/v1"
    ).split(",") if u.strip()
)
# Tether's official Aptos USDt object asset ID (metadata object).
USDT_APTOS_METADATA = "0x357b0b74bc833e95a115ad22604854d6b0fca151cecd94111770e5d6ffc9dc2b"
HASH_RE = re.compile(r"^(?:0x)?[0-9a-fA-F]{64}$")
ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{1,64}$")


class AptosRPCError(Exception):
    pass


def _request(url, method="GET", payload=None):
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, method=method, headers={
        "Accept": "application/json", "Content-Type": "application/json", "User-Agent": "DRSellBot/1.0"
    })
    with urllib.request.urlopen(req, timeout=15) as response:
        raw = response.read(3 * 1024 * 1024 + 1)
    if len(raw) > 3 * 1024 * 1024:
        raise AptosRPCError("Aptos RPC response অস্বাভাবিক বড়।")
    return json.loads(raw.decode("utf-8"))


def _get(path):
    errors = []
    for base in APTOS_MAINNET_URLS:
        try:
            return _request(base + path)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            errors.append(f"{base}: HTTP {exc.code}")
        except Exception as exc:
            errors.append(f"{base}: {exc}")
    raise AptosRPCError("Aptos Mainnet RPC unavailable: " + " | ".join(errors[-3:]))


def _view_primary_store(owner):
    errors = []
    for base in APTOS_MAINNET_URLS:
        try:
            result = _request(base + "/view", "POST", {
                "function": "0x1::primary_fungible_store::primary_store_address",
                "type_arguments": [],
                "arguments": [owner, USDT_APTOS_METADATA],
            })
            if isinstance(result, list) and result:
                return str(result[0]).lower()
            raise AptosRPCError("Primary store address পাওয়া যায়নি।")
        except Exception as exc:
            errors.append(f"{base}: {exc}")
    raise AptosRPCError("Aptos primary store view ব্যর্থ: " + " | ".join(errors[-3:]))



def _store_owner_and_metadata(store_address):
    """Read Aptos FungibleStore resource to identify the owner and asset metadata."""
    path = (
        "/accounts/" + str(store_address).lower()
        + "/resource/0x1::fungible_asset::FungibleStore"
    )
    resource = _get(path)
    if not isinstance(resource, dict):
        return None, None
    data = resource.get("data") or {}
    owner = str(data.get("owner", "")).lower()
    metadata = str(data.get("metadata", "")).lower()
    return owner, metadata

def verify_aptos_usdt(tx_hash, expected_amount, receiving_address):
    raw_hash = str(tx_hash or "").strip()
    if not HASH_RE.fullmatch(raw_hash):
        return {"status": "rejected", "reason": "Aptos Transaction Hash সঠিক নয় (64-character hash প্রয়োজন)।"}
    if not ADDR_RE.fullmatch(str(receiving_address or "").strip()):
        return {"status": "pending", "reason": "Aptos Receiving Address Config-এ সঠিকভাবে সেট করা নেই।"}
    try:
        amount = Decimal(str(expected_amount))
        units = amount * Decimal(10**6)
        if not amount.is_finite() or amount <= 0 or units != units.to_integral_value():
            return {"status": "pending", "reason": "অর্ডারের Amount সঠিক নয়।"}
        expected_units = int(units)
    except (InvalidOperation, TypeError, ValueError):
        return {"status": "pending", "reason": "অর্ডারের Amount যাচাই করা যায়নি।"}

    tx_hash = "0x" + raw_hash.removeprefix("0x").removeprefix("0X").lower()
    try:
        tx = _get("/transactions/by_hash/" + tx_hash)
        if tx is None:
            return {"status": "pending", "reason": "Aptos Transaction এখনো committed হয়নি বা পাওয়া যায়নি।"}
        if tx.get("type") == "pending_transaction":
            return {"status": "pending", "reason": "Aptos Transaction এখনো committed হয়নি।"}
        if str(tx.get("hash", "")).lower() != tx_hash:
            return {"status": "pending", "reason": "Aptos RPC থেকে Transaction Hash মিলেনি।"}
        if tx.get("success") is not True:
            return {"status": "rejected", "reason": "Aptos Transaction Failed (সফল হয়নি)।", "vm_status": tx.get("vm_status", "")}

        recipient = str(receiving_address).lower()
        expected_store = _view_primary_store(recipient)
        deposits = []
        other_asset_to_recipient = False
        inspected_stores = set()
        for event in tx.get("events", []) or []:
            event_type = str(event.get("type", "")).lower()
            if not event_type.endswith("::fungible_asset::deposit"):
                continue
            data = event.get("data") or {}
            store = str(data.get("store", "")).lower()
            if not store:
                continue
            if store == expected_store:
                deposits.append(int(str(data.get("amount", "0"))))
                continue
            # Aptos uses a distinct FungibleStore for each asset. Inspect the
            # store resource so a fake/other coin sent to this owner's address
            # is reported as an unsupported token, never as USDT.
            if store in inspected_stores:
                continue
            inspected_stores.add(store)
            try:
                owner, metadata = _store_owner_and_metadata(store)
                if owner == recipient and metadata and metadata != USDT_APTOS_METADATA.lower():
                    other_asset_to_recipient = True
            except Exception:
                # Failure to identify an unrelated asset must never approve it.
                pass

        if not deposits:
            if other_asset_to_recipient:
                return {
                    "status": "rejected",
                    "reason": "Coin সঠিক নয়। এই Transaction-এ Official Aptos USDT পাঠানো হয়নি; অন্য Token পাওয়া গেছে।",
                }
            return {"status": "rejected", "reason": "এই Transaction-এ আপনার Aptos Receiving Address-এ USDT Deposit পাওয়া যায়নি।"}
        actual_units = sum(deposits)
        if actual_units != expected_units:
            return {"status": "rejected", "reason": f"USDT Amount মিলেনি। Expected: {expected_amount}, Received: {Decimal(actual_units) / Decimal(10**6)}"}

        return {
            "status": "verified", "reason": "Aptos USDt transfer verified successfully.",
            "network": "Aptos Mainnet", "chain_id": 1,
            "token_contract": USDT_APTOS_METADATA,
            "to_address": recipient, "from_address": str(tx.get("sender", "N/A")),
            "amount": str(Decimal(actual_units) / Decimal(10**6)),
            "confirmations": "Finalized (Aptos BFT)", "transaction_version": str(tx.get("version", "")),
        }
    except Exception as exc:
        return {"status": "pending", "reason": f"Aptos RPC/verification সমস্যা: {exc}"}
