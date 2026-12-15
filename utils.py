import json
import random
from datetime import datetime
from zoneinfo import ZoneInfo
from decimal import Decimal, ROUND_DOWN
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton
from config import ADMIN_ID, RECEIVING_ADDRESSES
from database import admins_col, users_col, orders_col, withdraw_requests_col, settings_col, get_cached_setting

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

def generate_unique_order_id():
    while True:
        oid = random.randint(100, 9999999)
        exists = orders_col.find_one({"id": oid}) or withdraw_requests_col.find_one({"id": oid})
        if not exists:
            return oid

def main_menu():
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("💳 My Wallet"), KeyboardButton("💰 sell $ ₮", style="success")],
            [KeyboardButton("📈 Live Rates"), KeyboardButton("👤 My Profile")],
            [KeyboardButton("📦 Order History"), KeyboardButton("👥 Refer & earn")],
            [KeyboardButton("🏆 Leaderboard")],
            [KeyboardButton("📞 Support & others")]
        ],
        resize_keyboard=True,
        one_time_keyboard=False,
        is_persistent=True,
        selective=False,
    )

def support_menu():
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("📞 Support", style="danger"), KeyboardButton("🧮 Rate Calculator")],
            [KeyboardButton("💸 Live Transactions"), KeyboardButton("📜 Rules & Privacy Policy")],
            [KeyboardButton("🔍 Track Support Ticket"), KeyboardButton("💳 Payment Methods")],
            [KeyboardButton("❓ Help Center (FAQ)")],
            [KeyboardButton("🏠 Main Menu")]
        ],
        resize_keyboard=True,
        one_time_keyboard=False,
        is_persistent=True,
        selective=False,
    )

def get_rate_tiers():
    row = get_cached_setting("rate_tiers")
    min_amt, max_amt = get_min_max_limits()
    if not row:
        return [{"min": str(min_amt), "max": str(max_amt), "rate": "120"}]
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

def admin_menu_with_counts(user_id: int, pending_orders, pending_payments, pending_withdraws, pending_support):
    if user_id == ADMIN_ID:
        return ReplyKeyboardMarkup(
            [
                ["🔄 Refresh Dashboard"],
                [f"💸 Pending Payments ({pending_payments})", f"⏳ Pending Orders ({pending_orders})"],
                [f"🏧 Withdrawal Requests ({pending_withdraws})", f"🛠️ Support Tickets ({pending_support})"],
                [f"📢 Broadcast Message", "➕ Adjust User Wallet"],
                [f"📦 Sell Order History", "🏧 Withdrawal History"],
                [f"⚙️ More Settings"]
            ],
            resize_keyboard=True,
            one_time_keyboard=False,
            is_persistent=True,
            selective=False,
        )
    else:
        return ReplyKeyboardMarkup(
            [
                ["🔄 Refresh Dashboard"],
                [f"💸 Pending Payments ({pending_payments})", f"⏳ Pending Orders ({pending_orders})"],
                [f"📋 Admin Activity Log", f"🛠️ Support Tickets ({pending_support})"],
                [f"🏧 Withdrawal Requests ({pending_withdraws})"],
                [f"📚 Complete Transaction History"]
            ],
            resize_keyboard=True,
            one_time_keyboard=False,
            is_persistent=True,
            selective=False,
        )

def permanent_admin_others_menu():
    return ReplyKeyboardMarkup(
        [
            ["💱 Update Exchange Rates", "👥 Referral Commission"],
            ["🛠️ Manage Payment Methods", "⚙️ Set Transaction Limits"],
            ["👥 Manage Administrators", "🏆 Leaderboard Rewards"],
            ["📋 Admin Activity Log", "⭐ Customer Reviews"],
            ["🔙 Admin Dashboard"]
        ],
        resize_keyboard=True,
        one_time_keyboard=False,
        is_persistent=True,
        selective=False,
    )

def network_menu(amt: Decimal):
    buttons = []
    buttons.append([
        InlineKeyboardButton("USDT (BEP-20)", callback_data="net:BEP-20"),
        InlineKeyboardButton("USDT (Plasma)", callback_data="net:Plasma")
    ])
    if amt >= Decimal("1.0"):
        buttons.append([InlineKeyboardButton("🚀 Bybit Pay", callback_data="net:Bybit Pay")])
    buttons.append([InlineKeyboardButton("✕ Cancel", callback_data="cancel")])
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
