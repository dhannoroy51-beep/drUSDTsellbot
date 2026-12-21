import json
import re
import random
import secrets
import string
from datetime import datetime, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo
from decimal import Decimal, ROUND_DOWN
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton
from config import ADMIN_ID, RECEIVING_ADDRESSES
from database import admins_col, users_col, orders_col, withdraw_requests_col, settings_col, qr_registry_col, payment_proofs_col, admin_logs_col, wallet_ledger_col, financial_outbox_col, mongo_client, get_cached_setting

BD_TZ = ZoneInfo("Asia/Dhaka")

def get_bd_time():
    return datetime.now(BD_TZ).strftime("%Y-%m-%d %I:%M:%S %p")

def mask_number(phone_number: str) -> str:
    if phone_number.startswith("Photo [File ID:"):
        return "🖼️ [QR Code Image]"
    if len(phone_number) > 6:
        return phone_number[:3] + "******" + phone_number[-2:]
    return phone_number

def log_admin_action(admin_id: int, admin_username: str, order_id: str, trx_id: str, order_status: str, amount_usdt: str, amount_bdt: str, audit_logs_col):
    audit_logs_col.insert_one({
        "admin_id": str(admin_id),
        "admin_username": admin_username or "N/A",
        "order_id": str(order_id),
        "trx_id": trx_id or "N/A",
        "order_status": order_status,
        "amount_usdt": amount_usdt,
        "amount_bdt": amount_bdt,
        "timestamp": get_bd_time()
    })


LOG_ID_CHARACTERS = "abcdefghjkmnpqrstuvwxyz23456789"


def generate_log_id() -> str:
    for _ in range(1000):
        candidate = "".join(secrets.choice(LOG_ID_CHARACTERS) for _ in range(8))
        if not admin_logs_col.find_one({"log_id": candidate}, {"_id": 1}):
            return candidate
    raise RuntimeError("Could not allocate a unique Log ID.")


def register_transaction_log(record_type: str, user_id: int, username: str | None,
                             full_name: str | None, target_id, *, amount=None,
                             amount_bdt=None, network=None, status=None) -> str:
    from pymongo.errors import DuplicateKeyError
    for _ in range(100):
        log_id = generate_log_id()
        try:
            admin_logs_col.insert_one({
                "log_id": log_id,
                "record_type": record_type,
                "actor_id": None,
                "user_id": int(user_id),
                "username_snapshot": (username or "").lstrip("@") or None,
                "full_name_snapshot": full_name or "",
                "order_id": str(target_id),
                "amount": str(amount) if amount is not None else None,
                "amount_bdt": str(amount_bdt) if amount_bdt is not None else None,
                "network": network,
                "status": status,
                "created_at": get_bd_time(),
            })
            return log_id
        except DuplicateKeyError:
            continue
    raise RuntimeError("Could not reserve a unique Log ID.")

def is_admin(user_id: int) -> bool:
    if user_id == ADMIN_ID:
        return True
    return bool(admins_col.find_one({"admin_id": user_id, "status": "active"}))

def is_user_banned(user_id: int) -> bool:
    u = users_col.find_one({"user_id": user_id})
    if u and u.get("is_banned"):
        return True
    return False

def get_min_max_limits():
    row = get_cached_setting("min_max_limits")
    if not row:
        return Decimal("0.5"), Decimal("50")
    try:
        data = json.loads(row["setting_value"])
        return Decimal(data["min"]), Decimal(data["max"])
    except Exception:
        return Decimal("0.5"), Decimal("50")

def get_daily_limit():
    row = get_cached_setting("daily_amount_limit")
    if not row:
        return Decimal("10000")
    try:
        return Decimal(str(row["setting_value"]))
    except Exception:
        return Decimal("10000")

ID_LETTERS = string.ascii_uppercase
ID_DIGITS = string.digits


def _random_id(pattern: str, collection, field: str, attempts: int = 1000) -> str:
    """Create a cryptographically random ID and check the relevant MongoDB field."""
    for _ in range(attempts):
        candidate = "".join(
            secrets.choice(ID_LETTERS if token == "L" else ID_DIGITS)
            for token in pattern
        )
        if not collection.find_one({field: candidate}, {"_id": 1}):
            return candidate
    raise RuntimeError(f"Could not allocate a unique {field}.")


def generate_order_id() -> str:
    """2 random A-Z letters + 8 random digits; stored in sell_orders.order_id."""
    return _random_id("LLDDDDDDDD", orders_col, "order_id")


def generate_withdrawal_id() -> str:
    """8 random digits + 2 random A-Z letters; stored in withdrawals.withdrawal_id."""
    return _random_id("DDDDDDDDLL", withdraw_requests_col, "withdrawal_id")


def generate_qr_id() -> str:
    """4 random digits + 2 random A-Z letters + 4 random digits."""
    return _random_id("DDDDLLDDDD", qr_registry_col, "qr_id")


def generate_proof_id() -> str:
    """8 random uppercase alphanumeric characters; stored in proofs.proof_id."""
    alphabet = string.ascii_uppercase + string.digits
    for _ in range(1000):
        candidate = "".join(secrets.choice(alphabet) for _ in range(8))
        if not payment_proofs_col.find_one({"proof_id": candidate}, {"_id": 1}) and not payment_proofs_col.find_one({"proof_code": candidate}, {"_id": 1}):
            return candidate
    raise RuntimeError("Could not allocate a unique Proof ID.")


def order_public_id(row) -> str:
    """New public Order ID, or the unchanged legacy internal ID."""
    return str(row.get("order_id") or row.get("id") or "N/A")


def withdrawal_public_id(row) -> str:
    """New public Withdrawal ID, or the unchanged legacy internal ID."""
    return str(row.get("withdrawal_id") or row.get("id") or "N/A")


def generate_unique_order_id():
    """Legacy numeric internal key used by existing callbacks and relationships."""
    while True:
        oid = random.randint(100, 9999999)
        exists = orders_col.find_one({"id": oid}) or withdraw_requests_col.find_one({"id": oid})
        if not exists:
            return oid

def main_menu(user_id=None):
    rows = [
        [KeyboardButton("💳 My Wallet"), KeyboardButton("💰 sell $ ₮", style="success")],
        [KeyboardButton("📈 Live Rates"), KeyboardButton("👤 My Profile")],
        [KeyboardButton("📦 Order History"), KeyboardButton("👥 Refer & earn")],
        [KeyboardButton("🏆 Leaderboard")],
        [KeyboardButton("📞 Support & others")],
    ]
    if user_id is not None and is_admin(user_id):
        rows.append([KeyboardButton("🔐 Admin Panel")])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)

def support_menu():
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("📞 Support", style="danger"), KeyboardButton("🧮 Rate Calculator")],
            [KeyboardButton("💸 Live Transactions"), KeyboardButton("📜 Rules & Privacy Policy")],
            [KeyboardButton("💳 Payment Methods")],
            [KeyboardButton("❓ Help Center (FAQ)")],
            [KeyboardButton("🏠 Main Menu")]
        ],
        resize_keyboard=True
    )
_RATE_TIER_LINE_RE = re.compile(
    r"^\s*\$?\s*(?P<min>\d+(?:\.\d+)?)\s*[-–—]\s*\$?\s*(?P<max>\d+(?:\.\d+)?)"
    r".*?৳\s*(?P<rate>\d+(?:\.\d+)?)\s*\)*\s*$",
    re.IGNORECASE,
)

def parse_rate_tiers(rate_text: str) -> list[dict]:
    """Parse the Admin's displayed rate table into the tiers used by calculations.

    Every non-empty line must be a valid range/rate row. Overlapping ranges are
    rejected so a single amount can never match two Admin-defined rates.
    """
    if not isinstance(rate_text, str) or not rate_text.strip():
        raise ValueError("কমপক্ষে একটি Exchange Rate দিতে হবে।")

    tiers = []
    for line_number, raw_line in enumerate(rate_text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        match = _RATE_TIER_LINE_RE.match(line)
        if not match:
            raise ValueError(f"লাইন {line_number}-এর Rate format সঠিক নয়। উদাহরণ: $5.00 - $9.99 ➔ ($1 = ৳127)")
        try:
            minimum = Decimal(match.group("min"))
            maximum = Decimal(match.group("max"))
            rate = Decimal(match.group("rate"))
        except Exception as exc:
            raise ValueError(f"লাইন {line_number}-এর সংখ্যা সঠিক নয়।") from exc
        if not all(value.is_finite() for value in (minimum, maximum, rate)):
            raise ValueError(f"লাইন {line_number}-এ অবৈধ সংখ্যা রয়েছে।")
        if minimum <= 0 or maximum < minimum or rate <= 0:
            raise ValueError(f"লাইন {line_number}-এর Min/Max/Rate বৈধ নয়।")
        tiers.append({"min": str(minimum), "max": str(maximum), "rate": str(rate)})

    if not tiers:
        raise ValueError("কোনো বৈধ Rate Tier পাওয়া যায়নি।")

    tiers.sort(key=lambda item: Decimal(item["min"]))
    for previous, current in zip(tiers, tiers[1:]):
        if Decimal(current["min"]) <= Decimal(previous["max"]):
            raise ValueError("দুটি Rate Range overlap করছে। প্রতিটি Range আলাদা রাখুন।")
    return tiers


def get_rate_tiers():
    row = get_cached_setting("rate_tiers")
    min_amt, max_amt = get_min_max_limits()

    if not row:
        return [
            {"min": str(min_amt), "max": str(max_amt), "rate": "120"}
        ]

    try:
        raw_tiers = row["setting_value"]
        tiers = json.loads(raw_tiers) if isinstance(raw_tiers, str) else raw_tiers
        if not isinstance(tiers, list):
            return []
        normalized = []
        for tier in tiers:
            minimum = Decimal(str(tier["min"]))
            maximum = Decimal(str(tier["max"]))
            rate = Decimal(str(tier["rate"]))
            if not all(value.is_finite() for value in (minimum, maximum, rate)):
                return []
            if minimum <= 0 or maximum < minimum or rate <= 0:
                return []
            normalized.append({"min": str(minimum), "max": str(maximum), "rate": str(rate)})
        normalized.sort(key=lambda item: Decimal(item["min"]))
        for previous, current in zip(normalized, normalized[1:]):
            if Decimal(current["min"]) <= Decimal(previous["max"]):
                return []
        return normalized
    except (ValueError, TypeError, KeyError, ArithmeticError):
        return []

def rates_text():
    row = get_cached_setting("raw_rate_text")
    
    if row and row.get("setting_value"):
        return f"📊 <b>Live Exchange Rates</b>\n\n{row['setting_value']}"

    tiers = get_rate_tiers()
    lines = []
    for tier in tiers:
        lo = tier["min"]
        hi = tier["max"]
        rate = tier["rate"]
        lines.append(f"🔹 <code>${lo} - ${hi}</code> ➔ <i>($1 = ৳{rate})</i>")

    return "📊 <b>Live Exchange Rates</b>\n\n" + "\n".join(lines)

def get_active_payout_methods():
    row = get_cached_setting("active_payout_methods")
    if not row:
        return ["bKash", "Nagad", "Rocket", "Upay", "Recharge", "Bangla QR"]
    try:
        return json.loads(row["setting_value"])
    except Exception:
        return ["bKash", "Nagad", "Rocket", "Upay", "Recharge", "Bangla QR"]

def admin_menu_with_counts(user_id: int, pending_orders, pending_payments, pending_withdraws):
    if user_id == ADMIN_ID:
        return ReplyKeyboardMarkup(
            [
                ["🔄 Refresh Dashboard"],
                [f"💸 Pending Payments ({pending_payments})", f"⏳ Pending Orders ({pending_orders})"],
                [f"🏧 Withdrawal Requests ({pending_withdraws})"],
                [f"📢 Broadcast Message", "➕ Adjust User Wallet"],
                [f"📦 Sell Order History", "🏧 Withdrawal History"],
                [f"⚙️ More Settings"],
                ["👤 User Panel"]
            ],
            resize_keyboard=True
        )
    else:
        return ReplyKeyboardMarkup(
            [
                ["🔄 Refresh Dashboard"],
                [f"💸 Pending Payments ({pending_payments})", f"⏳ Pending Orders ({pending_orders})"],
                [f"📋 Admin Activity Log"],
                [f"🏧 Withdrawal Requests ({pending_withdraws})"],
                [f"📚 Complete Transaction History"],
                ["👤 User Panel"]
            ],
            resize_keyboard=True
        )

def permanent_admin_others_menu():
    return ReplyKeyboardMarkup(
        [
            ["💱 Update Exchange Rates", "👥 Referral Commission"],
            ["🛠️ Manage Payment Methods", "⚙️ Set Transaction Limits"],
            ["👥 Manage Administrators", "🏆 Leaderboard Rewards"],
            ["📋 Admin Activity Log", "⭐ Customer Reviews"],
            ["🔙 Admin Dashboard"],
            ["👤 User Panel"]
        ],
        resize_keyboard=True
    )

def network_menu(amt: Decimal):
    buttons = [
        [InlineKeyboardButton("🟠 BEP-20 (BSC)", callback_data="net:BEP-20"),
         InlineKeyboardButton("🟣 Polygon PoS", callback_data="net:Polygon")],
        [InlineKeyboardButton("🔵 Plasma", callback_data="net:Plasma")],
        [InlineKeyboardButton("✕ Cancel", callback_data="cancel")],
    ]
    return InlineKeyboardMarkup(buttons)

def create_payout_menu(prefix: str, identifier: int, user_id: int = None):
    active = get_active_payout_methods()
    user_doc = users_col.find_one({"user_id": user_id}, {"payment_numbers": 1}) if user_id else {}
    saved_numbers = (user_doc or {}).get("payment_numbers") or {}
    number_methods = ("bKash", "Nagad", "Rocket", "Upay")
    buttons = []

    # Only enabled methods are offered. Number-based methods require a saved number.
    for name in number_methods:
        saved_number = saved_numbers.get(name)
        if name in active and saved_number:
            buttons.append(InlineKeyboardButton(
                f"{name} - {saved_number}",
                callback_data=f"{prefix}:{name}:{identifier}"
            ))

    if "Recharge" in active:
        buttons.append(InlineKeyboardButton(
            "Recharge", callback_data=f"{prefix}:Recharge:{identifier}"
        ))

    if "Bangla QR" in active:
        buttons.append(InlineKeyboardButton(
            "Bangla QR", callback_data=f"{prefix}:Bangla QR:{identifier}"
        ))

    return InlineKeyboardMarkup([buttons[i:i+2] for i in range(0, len(buttons), 2)]) if buttons else InlineKeyboardMarkup([[InlineKeyboardButton("✕ Cancel", callback_data="cancel")]])

def create_operator_menu(prefix: str, identifier: int):
    operators = [
        ("GP", f"{prefix}:GP:{identifier}"),
        ("Skito", f"{prefix}:Skito:{identifier}"),
        ("Teletalk", f"{prefix}:Teletalk:{identifier}"),
        ("Robi", f"{prefix}:Robi:{identifier}"),
        ("Banglalink", f"{prefix}:Banglalink:{identifier}"),
        ("Circle", f"{prefix}:Circle:{identifier}")
    ]
    buttons = [InlineKeyboardButton(name, callback_data=cb) for name, cb in operators]
    return InlineKeyboardMarkup([buttons[i:i+3] for i in range(0, len(buttons), 3)])

def round_to_nearest_ten(val: Decimal):
    int_val = int(val.quantize(Decimal("1"), rounding=ROUND_DOWN))
    rem = int_val % 10
    if rem == 0:
        return Decimal(int_val), Decimal("0")
    
    rounded_down = int_val - rem
    diff = Decimal(rem)
    return Decimal(rounded_down), diff

def calculate_payout(amt: Decimal, payout_method: str = ""):
    tiers = get_rate_tiers()
    rate = None

    for tier in sorted(tiers, key=lambda x: Decimal(x["min"])):
        if Decimal(tier["min"]) <= amt <= Decimal(tier["max"]):
            rate = Decimal(tier["rate"])
            break

    if rate is None and tiers:
        rate = Decimal(tiers[-1]["rate"])
    elif rate is None:
        rate = Decimal("120")

    raw = (amt * rate).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    fee = Decimal("0")

    net_amt = raw
    if payout_method and payout_method.lower() != "recharge":
        fee = Decimal("5")
        net_amt = max(raw - fee, Decimal("0"))

    return net_amt.quantize(Decimal("0.01"), rounding=ROUND_DOWN), rate, fee

def money(val):
    return f"{Decimal(str(val)).quantize(Decimal('1')):,.0f}"

async def remove_markup(q):
    try:
        await q.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


def apply_wallet_delta_in_session(user_id: int, delta: Decimal, operation_id: str, *,
                                 reason: str, reference_id=None, session=None) -> bool:
    """Apply one wallet mutation and append its immutable ledger row in one Mongo transaction.

    Caller MUST supply an active transaction session. Reusing operation_id is idempotent.
    """
    delta = Decimal(str(delta)).quantize(Decimal("0.01"))
    if not operation_id or not str(operation_id).strip():
        raise ValueError("operation_id is required for wallet mutations")
    existing = wallet_ledger_col.find_one({"operation_id": str(operation_id)}, session=session)
    if existing:
        return (int(existing.get("user_id", -1)) == int(user_id)
                and Decimal(str(existing.get("delta", "0"))) == delta)

    doc = users_col.find_one({"user_id": int(user_id)}, {"mini_wallet": 1}, session=session)
    if not doc:
        return False
    old_raw = doc.get("mini_wallet", "0")
    current = Decimal(str(old_raw or "0").replace(",", ""))
    updated = (current + delta).quantize(Decimal("0.01"))
    if updated < 0:
        return False
    query = {"user_id": int(user_id)}
    if "mini_wallet" in doc:
        query["mini_wallet"] = old_raw
    else:
        query["mini_wallet"] = {"$exists": False}
    result = users_col.update_one(query, {"$set": {"mini_wallet": str(updated)}}, session=session)
    if result.modified_count != 1:
        raise RuntimeError("Wallet balance changed concurrently; transaction must retry")

    wallet_ledger_col.insert_one({
        "operation_id": str(operation_id),
        "user_id": int(user_id),
        "delta": str(delta),
        "balance_before": str(current),
        "balance_after": str(updated),
        "reason": str(reason)[:100],
        "reference_id": str(reference_id) if reference_id is not None else None,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }, session=session)
    return True


def change_wallet_balance(user_id: int, delta: Decimal, retries: int = 12, *,
                          operation_id: str | None = None, reason: str = "wallet_adjustment",
                          reference_id=None) -> bool:
    """Transactionally mutate wallet + append ledger. Fails closed without transaction support."""
    operation_id = str(operation_id or f"wallet:{uuid4().hex}")
    try:
        with mongo_client.start_session() as session:
            def _txn(active_session):
                return apply_wallet_delta_in_session(
                    user_id, delta, operation_id, reason=reason,
                    reference_id=reference_id, session=active_session,
                )
            return bool(session.with_transaction(_txn))
    except Exception:
        # Never fall back to a non-atomic balance update: that could create an
        # unledgered or duplicated financial mutation during an outage.
        import logging
        logging.getLogger(__name__).exception(
            "Wallet transaction failed closed (user_id=%s, operation_id=%s)",
            user_id, operation_id,
        )
        return False


def reserve_wallet_and_create_withdrawal(user_id: int, amount: Decimal, operation_id: str,
                                         withdrawal_doc: dict) -> bool:
    """Atomically debit the wallet, write the ledger, and create the withdrawal request."""
    from pymongo.errors import DuplicateKeyError
    try:
        with mongo_client.start_session() as session:
            def _txn(active_session):
                existing = withdraw_requests_col.find_one(
                    {"id": withdrawal_doc["id"]}, session=active_session
                )
                ledger = wallet_ledger_col.find_one(
                    {"operation_id": operation_id}, session=active_session
                )
                if existing and ledger:
                    return existing.get("user_id") == int(user_id)
                if existing or ledger:
                    raise RuntimeError("Inconsistent withdrawal reservation state")
                if not apply_wallet_delta_in_session(
                    user_id, -Decimal(str(amount)), operation_id,
                    reason="withdrawal_reserve", reference_id=withdrawal_doc["id"],
                    session=active_session,
                ):
                    return False
                withdraw_requests_col.insert_one(withdrawal_doc, session=active_session)
                return True
            return bool(session.with_transaction(_txn))
    except DuplicateKeyError:
        # A duplicate request is only success when the same user and matching
        # idempotency ledger entry both exist.
        existing = withdraw_requests_col.find_one({"id": withdrawal_doc["id"]})
        ledger = wallet_ledger_col.find_one({"operation_id": operation_id})
        return bool(existing and ledger and existing.get("user_id") == int(user_id))
    except Exception:
        import logging
        logging.getLogger(__name__).exception(
            "Atomic withdrawal reservation failed (withdrawal_id=%s)", withdrawal_doc.get("id")
        )
        return False



def reject_withdrawal_and_refund(withdrawal_id: int, reason: str) -> bool:
    """Atomically reject a pending withdrawal and refund its reserved wallet amount."""
    try:
        with mongo_client.start_session() as session:
            def _txn(active_session):
                row = withdraw_requests_col.find_one({"id": int(withdrawal_id)}, session=active_session)
                if not row:
                    return False
                if row.get("status") == "rejected" and row.get("refund_state") == "completed":
                    return True
                if row.get("status") != "pending":
                    return False
                refund = Decimal(str(row.get("reserved_amount", "0")).replace(",", ""))
                if row.get("balance_reserved") and refund > 0:
                    if not apply_wallet_delta_in_session(
                        row["user_id"], refund, f"withdrawal:{withdrawal_id}:refund",
                        reason="withdrawal_rejection_refund", reference_id=withdrawal_id,
                        session=active_session,
                    ):
                        return False
                result = withdraw_requests_col.update_one(
                    {"id": int(withdrawal_id), "status": "pending"},
                    {"$set": {
                        "status": "rejected", "reject_reason": str(reason)[:1000],
                        "rejected_at": get_bd_time(), "refund_state": "completed",
                        "balance_reserved": False, "refunded_at": get_bd_time(),
                    }},
                    session=active_session,
                )
                if result.modified_count != 1:
                    raise RuntimeError("Withdrawal state changed during refund")
                return True
            return bool(session.with_transaction(_txn))
    except Exception:
        import logging
        logging.getLogger(__name__).exception(
            "Atomic withdrawal rejection/refund failed (withdrawal_id=%s)", withdrawal_id
        )
        return False


def transfer_referral_bonus_to_wallet(user_id: int) -> tuple[bool, Decimal, Decimal]:
    """Move the user's referral bonus into the main wallet atomically and idempotently."""
    try:
        with mongo_client.start_session() as session:
            def _txn(active_session):
                user = users_col.find_one({"user_id": int(user_id)}, session=active_session)
                if not user:
                    return False, Decimal("0"), Decimal("0")
                bonus = Decimal(str(user.get("referral_bonus_bdt", "0")).replace(",", ""))
                if bonus <= 0:
                    wallet = Decimal(str(user.get("mini_wallet", "0")).replace(",", ""))
                    return False, Decimal("0"), wallet
                seq = int(user.get("referral_transfer_seq", 0)) + 1
                operation_id = f"referral-transfer:{int(user_id)}:{seq}"
                if not apply_wallet_delta_in_session(
                    user_id, bonus, operation_id, reason="referral_bonus_transfer",
                    reference_id=operation_id, session=active_session,
                ):
                    return False, bonus, Decimal("0")
                user_guard = {
                    "user_id": int(user_id),
                    "referral_bonus_bdt": user.get("referral_bonus_bdt", "0"),
                }
                if "referral_transfer_seq" in user:
                    user_guard["referral_transfer_seq"] = user["referral_transfer_seq"]
                else:
                    user_guard["referral_transfer_seq"] = {"$exists": False}
                updated = users_col.update_one(
                    user_guard,
                    {"$set": {"referral_bonus_bdt": "0", "withdraw_requested": False},
                     "$inc": {"referral_transfer_seq": 1}},
                    session=active_session,
                )
                if updated.modified_count != 1:
                    raise RuntimeError("Referral bonus changed during transfer")
                refreshed = users_col.find_one({"user_id": int(user_id)}, {"mini_wallet": 1}, session=active_session)
                return True, bonus, Decimal(str(refreshed.get("mini_wallet", "0")))
            return session.with_transaction(_txn)
    except Exception:
        import logging
        logging.getLogger(__name__).exception("Atomic referral-to-wallet transfer failed (user_id=%s)", user_id)
        return False, Decimal("0"), Decimal("0")


def admin_credit_wallet_and_record_order(user_id: int, amount: Decimal, order_doc: dict) -> bool:
    """Atomically record an admin wallet credit and its paid admin_add order."""
    operation_id = f"admin-add:{order_doc['id']}"
    try:
        with mongo_client.start_session() as session:
            def _txn(active_session):
                existing = orders_col.find_one({"id": order_doc["id"]}, session=active_session)
                ledger = wallet_ledger_col.find_one({"operation_id": operation_id}, session=active_session)
                if existing and ledger:
                    return existing.get("user_id") == int(user_id)
                if existing or ledger:
                    raise RuntimeError("Inconsistent admin wallet adjustment state")
                if not apply_wallet_delta_in_session(
                    user_id, amount, operation_id, reason="admin_wallet_credit",
                    reference_id=order_doc["id"], session=active_session,
                ):
                    return False
                orders_col.insert_one(order_doc, session=active_session)
                return True
            return bool(session.with_transaction(_txn))
    except Exception:
        import logging
        logging.getLogger(__name__).exception("Atomic admin wallet credit failed (order_id=%s)", order_doc.get("id"))
        return False


def select_order_payout_atomic(order_id: int, user_id: int, method: str, *,
                               bdt: str, total_bdt: str, wallet_diff: Decimal,
                               selected_at: str) -> bool:
    """Atomically lock payout details and credit rounding difference to wallet."""
    try:
        with mongo_client.start_session() as session:
            def _txn(active_session):
                row = orders_col.find_one({"id": int(order_id), "user_id": int(user_id),
                                           "status": "approved_pending_payout",
                                           "payout": {"$in": ["", None]}}, session=active_session)
                if not row:
                    return False
                revision = int(row.get("wallet_diff_revision", 0)) + 1
                diff = Decimal(str(wallet_diff)).quantize(Decimal("0.01"))
                if diff > 0 and not apply_wallet_delta_in_session(
                    user_id, diff, f"order:{int(order_id)}:wallet_diff_credit:{revision}",
                    reason="payout_rounding_wallet_credit", reference_id=order_id,
                    session=active_session,
                ):
                    return False
                revision_guard = ({"wallet_diff_revision": row["wallet_diff_revision"]}
                                  if "wallet_diff_revision" in row else {"wallet_diff_revision": {"$exists": False}})
                result = orders_col.update_one(
                    {"id": int(order_id), "user_id": int(user_id),
                     "status": "approved_pending_payout", "payout": {"$in": ["", None]},
                     **revision_guard},
                    {"$set": {"payout": method, "bdt": str(bdt), "total_bdt": str(total_bdt),
                              "wallet_diff": f"+{diff}" if diff > 0 else "0",
                              "payout_selected_at": selected_at, "wallet_diff_revision": revision}},
                    session=active_session,
                )
                if result.modified_count != 1:
                    raise RuntimeError("Payout selection changed concurrently")
                return True
            return bool(session.with_transaction(_txn))
    except Exception:
        import logging
        logging.getLogger(__name__).exception("Atomic payout selection failed (order_id=%s)", order_id)
        return False


def cancel_order_payout_atomic(order_id: int, user_id: int) -> bool:
    """Atomically reverse rounding credit and clear payout details, exactly once."""
    try:
        with mongo_client.start_session() as session:
            def _txn(active_session):
                row = orders_col.find_one({"id": int(order_id), "user_id": int(user_id),
                                           "status": "approved_pending_payout"}, session=active_session)
                if not row:
                    return False
                diff = Decimal(str(row.get("wallet_diff", "0")).replace("+", "").replace(",", ""))
                revision = int(row.get("wallet_diff_revision", 0))
                if diff > 0:
                    if not apply_wallet_delta_in_session(
                        user_id, -diff, f"order:{int(order_id)}:wallet_diff_cancel:{revision}",
                        reason="payout_rounding_wallet_reversal", reference_id=order_id,
                        session=active_session,
                    ):
                        return False
                revision_guard = ({"wallet_diff_revision": row["wallet_diff_revision"]}
                                  if "wallet_diff_revision" in row else {"wallet_diff_revision": {"$exists": False}})
                result = orders_col.update_one(
                    {"id": int(order_id), "user_id": int(user_id),
                     "status": "approved_pending_payout", **revision_guard,
                     "payout": row.get("payout")},
                    {"$set": {"payout": "", "bdt": "0", "total_bdt": "0", "wallet_diff": "0"},
                     "$unset": {"payout_number": "", "payout_selected_at": ""}},
                    session=active_session,
                )
                if result.modified_count != 1:
                    raise RuntimeError("Payout cancellation changed concurrently")
                return True
            return bool(session.with_transaction(_txn))
    except Exception:
        import logging
        logging.getLogger(__name__).exception("Atomic payout cancellation failed (order_id=%s)", order_id)
        return False


def complete_paid_transition(oid: int, *, is_withdraw: bool, proof_code=None,
                            first_referral_percent=Decimal("0.025"),
                            lifetime_referral_percent=Decimal("0.0025")) -> dict | None:
    """Atomically mark a payment paid, update referral balances, QR state and enqueue referral notice.

    This makes the business transition idempotent: a retry after commit sees paid and
    cannot repeat referral accrual. Telegram delivery is deliberately outside the txn.
    """
    collection = withdraw_requests_col if is_withdraw else orders_col
    allowed = ("pending",) if is_withdraw else (
        "approved_pending_payment", "approved_pending_payout", "pending"
    )
    try:
        with mongo_client.start_session() as session:
            def _txn(active_session):
                row = collection.find_one({"id": int(oid)}, session=active_session)
                if not row or row.get("status") not in allowed:
                    return None
                paid_fields = {"status": "paid", "paid_at": get_bd_time()}
                if not is_withdraw and proof_code:
                    paid_fields["payment_proof_code"] = str(proof_code)

                referral_event = None
                if is_withdraw and not row.get("balance_reserved"):
                    requested = Decimal(str(row.get("requested_amount", row.get("amount", "0"))).replace(",", ""))
                    diff_raw = str(row.get("wallet_diff", "+0"))
                    diff = Decimal(diff_raw.replace("+", "").replace(",", "")) if diff_raw else Decimal("0")
                    legacy_debit = requested - diff
                    if legacy_debit > 0:
                        if not apply_wallet_delta_in_session(
                            int(row["user_id"]), -legacy_debit,
                            f"withdrawal:{int(oid)}:legacy_paid_debit",
                            reason="legacy_withdrawal_paid_debit", reference_id=oid,
                            session=active_session,
                        ):
                            return None
                    paid_fields["balance_reserved"] = True
                    paid_fields["legacy_debit_operation_id"] = f"withdrawal:{int(oid)}:legacy_paid_debit"
                if not is_withdraw:
                    bdt = Decimal(str(row.get("bdt", row.get("total_bdt", "0"))).replace(",", ""))
                    used_bonus = Decimal(str(row.get("ref_bonus_used", "0")).replace(",", ""))
                    buyer = users_col.find_one({"user_id": int(row["user_id"])}, session=active_session)
                    if used_bonus > 0 and buyer:
                        old_bonus = str(buyer.get("referral_bonus_bdt") or "0")
                        new_bonus = max(Decimal(old_bonus.replace(",", "")) - used_bonus, Decimal("0"))
                        changed = users_col.update_one(
                            {"user_id": int(row["user_id"]), "referral_bonus_bdt": buyer.get("referral_bonus_bdt")},
                            {"$set": {"referral_bonus_bdt": str(new_bonus), "withdraw_requested": False}},
                            session=active_session,
                        )
                        if changed.modified_count != 1:
                            raise RuntimeError("Buyer referral bonus changed during paid transition")

                    if buyer and int(buyer.get("referred_by", 0) or 0) > 0:
                        referrer_id = int(buyer["referred_by"])
                        referrer = users_col.find_one({"user_id": referrer_id}, session=active_session)
                        if referrer:
                            paid_before = orders_col.count_documents({
                                "user_id": int(row["user_id"]), "status": "paid", "type": {"$ne": "admin_add"}
                            }, session=active_session)
                            total_commission = Decimal("0")
                            first_commission = Decimal("0")
                            lifetime_commission = (bdt * Decimal(str(lifetime_referral_percent))).quantize(Decimal("1"), rounding=ROUND_DOWN)
                            if paid_before == 0:
                                first_commission = max((bdt * Decimal(str(first_referral_percent))).quantize(Decimal("1"), rounding=ROUND_DOWN), Decimal("1"))
                            total_commission = first_commission + max(lifetime_commission, Decimal("0"))
                            old_ref_bonus = str(referrer.get("referral_bonus_bdt") or "0")
                            new_ref_bonus = Decimal(old_ref_bonus.replace(",", "")) + total_commission
                            set_fields = {"referral_bonus_bdt": str(new_ref_bonus)}
                            if paid_before == 0:
                                set_fields["valid_referrals"] = int(referrer.get("valid_referrals", 0)) + 1
                            if total_commission > 0:
                                changed = users_col.update_one(
                                    {"user_id": referrer_id, "referral_bonus_bdt": referrer.get("referral_bonus_bdt")},
                                    {"$set": set_fields}, session=active_session,
                                )
                                if changed.modified_count != 1:
                                    raise RuntimeError("Referrer bonus changed during paid transition")
                                referral_event = {
                                    "event_id": f"order:{oid}:referral_notice",
                                    "type": "referral_commission_notice", "status": "pending",
                                    "chat_id": referrer_id, "order_id": int(oid),
                                    "first_commission": str(first_commission),
                                    "lifetime_commission": str(max(lifetime_commission, Decimal("0"))),
                                    "total_commission": str(total_commission),
                                    "created_at": datetime.now(timezone.utc), "attempts": 0,
                                }

                changed = collection.update_one(
                    {"id": int(oid), "status": row["status"]},
                    {"$set": paid_fields}, session=active_session,
                )
                if changed.modified_count != 1:
                    raise RuntimeError("Paid status changed concurrently")
                if not is_withdraw and row.get("bangla_qr_id"):
                    qr_registry_col.update_one(
                        {"qr_id": str(row["bangla_qr_id"])},
                        {"$set": {"status": "paid", "updated_at": get_bd_time()}},
                        session=active_session,
                    )
                if referral_event:
                    financial_outbox_col.update_one(
                        {"event_id": referral_event["event_id"]},
                        {"$setOnInsert": referral_event}, upsert=True, session=active_session,
                    )
                snapshot_fields = (
                    "id", "order_id", "withdrawal_id", "user_id", "amount", "bdt", "total_bdt",
                    "payout", "method", "payout_number", "number", "payment_proof_code",
                    "txid", "trx_id", "bangla_qr_id", "network", "created_at",
                )
                snapshot = {key: row.get(key) for key in snapshot_fields if key in row}
                snapshot.update(paid_fields)
                snapshot["payment_proof_code"] = proof_code or snapshot.get("payment_proof_code")
                for suffix, event_type, target in (
                    ("user", "paid_completion_user", int(row["user_id"])),
                    ("channel", "paid_completion_channel", None),
                ):
                    event = {
                        "event_id": f"{('withdrawal' if is_withdraw else 'order')}:{int(oid)}:paid_notice:{suffix}",
                        "type": event_type, "status": "pending", "chat_id": target,
                        "is_withdraw": bool(is_withdraw), "snapshot": snapshot,
                        "created_at": datetime.now(timezone.utc), "attempts": 0,
                    }
                    financial_outbox_col.update_one(
                        {"event_id": event["event_id"]}, {"$setOnInsert": event},
                        upsert=True, session=active_session,
                    )
                if not is_withdraw:
                    review_event = {
                        "event_id": f"order:{int(oid)}:review_request",
                        "type": "review_request", "status": "pending",
                        "chat_id": int(row["user_id"]), "order_id": int(oid),
                        "public_order_id": order_public_id(row),
                        "created_at": datetime.now(timezone.utc), "attempts": 0,
                    }
                    financial_outbox_col.update_one(
                        {"event_id": review_event["event_id"]},
                        {"$setOnInsert": review_event}, upsert=True, session=active_session,
                    )
                row.update(paid_fields)
                return row
            return session.with_transaction(_txn)
    except Exception:
        import logging
        logging.getLogger(__name__).exception("Atomic paid transition failed (id=%s)", oid)
        return None

