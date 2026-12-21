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

mongo_client = MongoClient(
    MONGO_URL,
    serverSelectionTimeoutMS=5000,
    connectTimeoutMS=5000,
    socketTimeoutMS=10000,
    maxPoolSize=128,
    minPoolSize=10,
    waitQueueTimeoutMS=10000,
    maxConnecting=8,
    retryWrites=True,
)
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
    
def invalidate_cached_setting(setting_key: str) -> None:
    """Remove a setting from Redis so the next read observes MongoDB truth."""
    if not _redis_available or redis_client is None:
        return
    try:
        redis_client.delete(f"drsell:setting:{setting_key}")
    except Exception:
        log.warning("Could not invalidate cached setting %s; short TTL remains active", setting_key, exc_info=True)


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
admins_col = db["sell_admins"]
audit_logs_col = db["sell_audit_logs"]
admin_logs_col = db["sell_admin_logs"]
reviews_col = db["sell_user_reviews"]
withdraw_requests_col = db["sell_withdraw_requests"]
# Registry keeps 10-digit Bangla QR IDs globally unique across all QR submissions.
qr_registry_col = db["sell_bangla_qr_registry"]
# Permanently reserve hashes only after a BEP-20 payment is approved.
approved_bep20_hashes_col = db["sell_approved_bep20_hashes"]
admin_security_col = db["sell_admin_security"]
# Admin-uploaded payment proof images: Telegram file_id + private lookup metadata.
payment_proofs_col = db["sell_payment_proofs"]
# Append-only financial audit trail. Existing wallet balances remain in sell_users.
wallet_ledger_col = db["sell_wallet_ledger"]
# Durable events for retryable post-commit notifications and integrations.
financial_outbox_col = db["sell_financial_outbox"]

def setup_db():
    global _redis_available
    # Financial wallet mutations require multi-document transactions.
    # Replica sets (including Atlas) and mongos deployments support them; standalone MongoDB does not.
    hello = mongo_client.admin.command("hello")
    if not hello.get("setName") and hello.get("msg") != "isdbgrid":
        raise RuntimeError(
            "DR Sell Bot wallet ledger requires MongoDB replica-set or sharded-cluster transactions. "
            "Use a transaction-capable MongoDB deployment before starting this release."
        )
    if _redis_available:
        try:
            redis_client.ping()
            log.info("Redis cache connected")
        except Exception:
            _redis_available = False
            log.warning("Redis unavailable; continuing with MongoDB only", exc_info=True)
    orders_col.create_index("id", unique=True)
    # New public IDs are sparse so legacy records without these fields remain valid.
    orders_col.create_index("order_id", unique=True, sparse=True)
    orders_col.create_index([("user_id", 1), ("id", -1)])
    orders_col.create_index([("status", 1), ("created_at", 1)])
    # Hot-path indexes for pending verification and admin status queues.
    orders_col.create_index([("status", 1), ("network", 1), ("created_at", 1)])
    # Expiring lease index prevents multiple Render instances from verifying
    # the same pending order concurrently; lease expiry enables crash recovery.
    orders_col.create_index([("status", 1), ("verification_lease_until", 1)])
    orders_col.create_index([("status", 1), ("rpc_pending_expires_at", 1)])
    withdraw_requests_col.create_index([("status", 1), ("id", -1)])
    # Rejected/expired EVM verification hashes may be retried after their
    # pending reservation is explicitly released. Approved hashes remain locked.
    for legacy_index in ("txid_1", "txid_normalized_1"):
        try:
            orders_col.drop_index(legacy_index)
        except Exception:
            pass
    orders_col.create_index("txid_normalized")
    approved_bep20_hashes_col.create_index("txid_normalized", unique=True)
    admin_security_col.create_index("admin_id", unique=True)
    payment_proofs_col.create_index("proof_code", unique=True)
    payment_proofs_col.create_index("proof_id", unique=True, sparse=True)
    payment_proofs_col.create_index("order_id", unique=True)
    payment_proofs_col.create_index([("user_id", 1), ("created_at", -1)])
    # Backfill hashes approved before this registry was introduced.
    approved_rows = orders_col.find({
        "network": {"$in": ["BEP-20", "Polygon", "Aptos", "Plasma"]},
        "$or": [
            {"auto_approved": True},
            {"status": {"$in": ["approved_pending_payout", "approved_pending_payment", "paid"]}},
        ],
        "txid_normalized": {"$exists": True, "$ne": ""},
    }, {"id": 1, "txid": 1, "txid_normalized": 1, "user_id": 1})
    for approved_row in approved_rows:
        try:
            approved_bep20_hashes_col.update_one(
                {"txid_normalized": approved_row["txid_normalized"]},
                {"$setOnInsert": {
                    "txid_normalized": approved_row["txid_normalized"],
                    "txid": approved_row.get("txid", ""),
                    "order_id": approved_row.get("id"),
                    "user_id": approved_row.get("user_id"),
                    "state": "approved",
                    "reserved_at": "legacy-backfill",
                    "approved_at": "legacy-backfill",
                }},
                upsert=True,
            )
        except Exception:
            log.exception("Could not backfill approved BEP-20 TxHash")
    # Prevent the exact same uploaded payment image from being reused.
    orders_col.create_index("proof_image_hash", unique=True, sparse=True)
    users_col.create_index("user_id", unique=True)
    wallet_ledger_col.create_index("operation_id", unique=True)
    financial_outbox_col.create_index("event_id", unique=True)
    financial_outbox_col.create_index([("status", 1), ("next_attempt_at", 1), ("created_at", 1)])
    wallet_ledger_col.create_index([("user_id", 1), ("created_at", -1)])
    wallet_ledger_col.create_index([("reference_id", 1), ("created_at", -1)])
    users_col.create_index([("valid_referrals", -1)])
    settings_col.create_index("setting_key", unique=True)
    admins_col.create_index("admin_id", unique=True)
    admin_logs_col.create_index("log_id", unique=True, sparse=True)
    admin_logs_col.create_index([("user_id", 1), ("created_at", -1)])
    withdraw_requests_col.create_index("id", unique=True)
    withdraw_requests_col.create_index("withdrawal_id", unique=True, sparse=True)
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
