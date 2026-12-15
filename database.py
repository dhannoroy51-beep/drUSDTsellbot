import os
import json
import logging
import threading
from pymongo import MongoClient

try:
    import redis
except ImportError:  # Redis is optional; MongoDB remains the source of truth.
    redis = None
from config import DB_NAME, MIN_AMOUNT, MAX_AMOUNT

log = logging.getLogger(__name__)

MONGO_URL = os.environ.get("MONGO_URL")
REDIS_URL = os.environ.get("REDIS_URL", "").strip()
REDIS_TTL = 43200  # 12 ঘণ্টা
if not MONGO_URL:
    raise RuntimeError("MONGO_URL environment variable is required; refusing to start with an unintended local database.")

mongo_client = MongoClient(MONGO_URL, serverSelectionTimeoutMS=10000)
db = mongo_client[DB_NAME]

# Redis is a short-lived cache only. MongoDB remains the permanent data store.
redis_client = None
if REDIS_URL and redis is not None:
    redis_client = redis.Redis.from_url(
        REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=0.5,
        socket_timeout=0.5,
        health_check_interval=30,
        retry_on_timeout=False,
    )
_redis_available = redis_client is not None

def keep_redis_alive():
    """Optional daemon health check; it must never keep the process alive."""
    try:
        if redis_client is not None:
            redis_client.ping()
    except Exception:
        pass
    timer = threading.Timer(240, keep_redis_alive)
    timer.daemon = True
    timer.start()

if redis_client is not None:
    _redis_timer = threading.Timer(240, keep_redis_alive)
    _redis_timer.daemon = True
    _redis_timer.start()
    
def get_cached_setting(setting_key: str):
    """Read a setting through Redis when healthy; always fall back to MongoDB."""
    global _redis_available
    cache_key = f"drsell:setting:{setting_key}"
    if _redis_available:
        try:
            cached = redis_client.get(cache_key)
            if cached is not None:
                return {"setting_key": setting_key, "setting_value": json.loads(cached)}
        except Exception:
            _redis_available = False
            log.warning("Redis cache read failed; using MongoDB fallback", exc_info=True)
    row = settings_col.find_one({"setting_key": setting_key})
    if row and _redis_available:
        try:
            redis_client.setex(cache_key, 2, json.dumps(row.get("setting_value")))
        except Exception:
            _redis_available = False
            log.warning("Redis cache write failed; using MongoDB only", exc_info=True)
    return row

orders_col = db["sell_orders"]
users_col = db["sell_users"]
settings_col = db["sell_bot_settings"]
tickets_col = db["sell_tickets"]
admins_col = db["sell_admins"]
audit_logs_col = db["sell_audit_logs"]
reviews_col = db["sell_user_reviews"]
withdraw_requests_col = db["sell_withdraw_requests"]
# Registry keeps 10-digit Bangla QR IDs globally unique across all QR submissions.
qr_registry_col = db["sell_bangla_qr_registry"]
# A transaction hash becomes globally reserved only after on-chain auto-approval.
verified_tx_claims_col = db["sell_verified_tx_claims"]

def setup_db():
    global _redis_available
    # Fail fast when MongoDB is unreachable; never start a bot with a broken DB connection.
    mongo_client.admin.command("ping")
    if _redis_available:
        try:
            redis_client.ping()
            log.info("Redis cache connected")
        except Exception:
            _redis_available = False
            log.warning("Redis unavailable; continuing with MongoDB only", exc_info=True)
    orders_col.create_index("id", unique=True)
    orders_col.create_index([("user_id", 1), ("id", -1)])
    orders_col.create_index([("status", 1), ("created_at", 1)])
    # Historical unique indexes blocked re-use of rejected/cancelled Tx hashes.
    # Remove only those old unique indexes; hashes are reserved in verified_tx_claims
    # only after a successful automatic approval.
    for index_name in ("txid_1", "txid_normalized_1"):
        try:
            info = orders_col.index_information().get(index_name)
            if info and info.get("unique"):
                orders_col.drop_index(index_name)
        except Exception:
            log.exception("Could not migrate legacy transaction index %s", index_name)
            raise RuntimeError(f"Could not remove legacy unique index {index_name}; transaction hash re-use policy cannot be enforced safely.")
    orders_col.create_index("txid_normalized")
    orders_col.create_index([("network", 1), ("txid_normalized", 1)])
    # One auto-approved hash is globally consumed, regardless of network.
    verified_tx_claims_col.create_index("txid_normalized", unique=True)
    verified_tx_claims_col.create_index("order_id", unique=True)

    # Upgrade migration: preserve the one-time-use rule for hashes that were
    # already auto-approved by an earlier bot version. Rejected/cancelled or
    # merely pending orders are deliberately excluded and remain reusable.
    previously_auto_approved = orders_col.find({
        "network": {"$in": ["BEP-20", "Plasma"]},
        "status": {"$in": ["approved_pending_payout", "approved_pending_payment", "paid", "processing_paid"]},
        "verification_status": "verified",
        "txid_normalized": {"$nin": [None, ""]},
    }, {"id": 1, "network": 1, "txid": 1, "txid_normalized": 1, "user_id": 1})
    for old_order in previously_auto_approved:
        old_hash = str(old_order.get("txid_normalized") or old_order.get("txid") or "").lower().removeprefix("0x")
        if not old_hash:
            continue
        try:
            verified_tx_claims_col.update_one(
                {"txid_normalized": old_hash},
                {"$setOnInsert": {
                    "network": old_order.get("network", ""),
                    "txid_normalized": old_hash,
                    "tx_hash": old_order.get("txid", ""),
                    "order_id": old_order.get("id"),
                    "user_id": old_order.get("user_id"),
                    "claimed_at": old_order.get("approved_at") or old_order.get("created_at"),
                    "migrated_from_approved_order": True,
                }},
                upsert=True,
            )
        except Exception:
            log.exception("Could not migrate previously auto-approved Tx Hash for order %s", old_order.get("id"))
            raise

    # Prevent the exact same uploaded payment image from being reused.
    orders_col.create_index("proof_image_hash", unique=True, sparse=True)
    users_col.create_index("user_id", unique=True)
    users_col.create_index([("valid_referrals", -1)])
    settings_col.create_index("setting_key", unique=True)
    tickets_col.create_index("ticket_id", unique=True)
    tickets_col.create_index([("user_id", 1), ("status", 1)])
    admins_col.create_index("admin_id", unique=True)
    withdraw_requests_col.create_index("id", unique=True)
    withdraw_requests_col.create_index([("user_id", 1), ("id", -1)])
    # Registry enforces global uniqueness for every newly generated 10-digit Bangla QR ID.
    qr_registry_col.create_index("qr_id", unique=True)

    default_rates = [
        {"min": "0.60", "max": "1.49", "rate": "120"},
        {"min": "1.50", "max": "2.99", "rate": "124"},
        {"min": "3.00", "max": "4.99", "rate": "126"},
        {"min": "5.00", "max": "10.0", "rate": "128"}
    ]

    if not settings_col.find_one({"setting_key": "rate_tiers"}):
        settings_col.insert_one({
            "setting_key": "rate_tiers",
            "setting_value": json.dumps(default_rates)
        })
        
    if not settings_col.find_one({"setting_key": "active_payout_methods"}):
        settings_col.insert_one({
            "setting_key": "active_payout_methods",
            "setting_value": json.dumps(["bKash", "Nagad", "Rocket", "Upay", "Recharge", "Bangla QR"])
        })

    else:
        active_methods_row = settings_col.find_one({"setting_key": "active_payout_methods"})
        try:
            active_methods = json.loads(active_methods_row.get("setting_value", "[]"))
            # Upgrade only the untouched legacy defaults; preserve custom admin settings.
            if active_methods == ["bKash", "Nagad", "Recharge", "Bangla QR"]:
                settings_col.update_one(
                    {"setting_key": "active_payout_methods"},
                    {"$set": {"setting_value": json.dumps(["bKash", "Nagad", "Rocket", "Upay", "Recharge", "Bangla QR"])}}
                )
        except Exception:
            log.exception("Could not migrate default payout methods")

    if not settings_col.find_one({"setting_key": "min_max_limits"}):
        settings_col.insert_one({
            "setting_key": "min_max_limits",
            "setting_value": json.dumps({"min": str(MIN_AMOUNT), "max": str(MAX_AMOUNT)})
        })

    if not settings_col.find_one({"setting_key": "daily_amount_limit"}):
        settings_col.insert_one({
            "setting_key": "daily_amount_limit",
            "setting_value": "10000"
        })

    if not settings_col.find_one({"setting_key": "ref_percentages"}):
        settings_col.insert_one({
            "setting_key": "ref_percentages",
            "setting_value": json.dumps({"first_sale": "0.05", "lifetime": "0.005"})
        })
        
    if not settings_col.find_one({"setting_key": "exchange_rate_bdt_usdt"}):
        settings_col.insert_one({
            "setting_key": "exchange_rate_bdt_usdt",
            "setting_value": "120"
        })
