import json
import random
import secrets
import string
from datetime import datetime
from zoneinfo import ZoneInfo
from decimal import Decimal, ROUND_DOWN
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton
from config import ADMIN_ID, RECEIVING_ADDRESSES
from database import admins_col, users_col, orders_col, withdraw_requests_col, settings_col, qr_registry_col, payment_proofs_col, admin_logs_col, get_cached_setting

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
def get_rate_tiers():
    row = get_cached_setting("rate_tiers")
    min_amt, max_amt = get_min_max_limits()

    if not row:
        return [
            {"min": str(min_amt), "max": str(max_amt), "rate": "120"}
        ]

    try:
        return json.loads(row["setting_value"])
    except (ValueError, TypeError):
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


def change_wallet_balance(user_id: int, delta: Decimal, retries: int = 12) -> bool:
    """Atomically change a string-stored wallet balance using compare-and-set."""
    delta = Decimal(str(delta))
    for _ in range(retries):
        doc = users_col.find_one({"user_id": user_id})
        if not doc:
            return False
        old_raw = doc.get("mini_wallet", "0")
        current = Decimal(str(old_raw or "0").replace(",", ""))
        updated = current + delta
        if updated < 0:
            return False
        if "mini_wallet" in doc:
            query = {"user_id": user_id, "mini_wallet": old_raw}
        else:
            query = {"user_id": user_id, "mini_wallet": {"$exists": False}}
        result = users_col.update_one(query, {"$set": {"mini_wallet": str(updated)}})
        if result.modified_count == 1:
            return True
    return False
