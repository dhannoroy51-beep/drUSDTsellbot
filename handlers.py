"""Primary handlers for DR Sell Bot.

Contains Flask health check, QR registry helpers, payment completion & referral
commission logic, background wallet transfer worker, user/admin commands,
mandatory channel gate, and part-1 callback query routing.
"""

import asyncio
import json
import logging
import os
import random
import re
from datetime import datetime
from decimal import Decimal, ROUND_DOWN
from html import escape
from io import BytesIO
from threading import Thread

from flask import Flask
from pymongo.errors import DuplicateKeyError
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    ForceReply,
    ReplyKeyboardRemove,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import (
    ADMIN_ID,
    BOT_TOKEN,
    BOT_USERNAME,
    BYBIT_PAY_LINKS,
    CHANNEL_ID,
    CHANNEL_INVITE_LINK,
    FAQ_HOW_BOT_WORKS_LINK,
    FAQ_HOW_TO_SELL_LINK,
    FAQ_HOW_TO_SEND_LINK,
    FAQ_PAYMENT_PROOF_LINK,
    FAQ_PAYMENT_TIME_LINK,
    PHOTO_ACTIVE_PAYOUT_METHODS,
    PHOTO_APPROVED_PAYOUT_METHOD,
    PHOTO_MY_PROFILE,
    PHOTO_NUMBER_SUBMITTED,
    PHOTO_ORDER_COMPLETE,
    PHOTO_ORDER_REJECTED,
    PHOTO_ORDER_SUCCESSFULLY_SUBMITTED,
    PHOTO_PAYMENT_ISSUE,
    PHOTO_RATES,
    PHOTO_REFER,
    PHOTO_SELL_USDT,
    PHOTO_WALLET,
    PHOTO_WITHDRAW_PAYMENT_SENT,
    PHOTO_WITHDRAW_SUBMITTED,
    PRIVACY_POLICY_URL,
    RECEIVING_ADDRESSES,
)
from database import (
    admins_col,
    audit_logs_col,
    orders_col,
    qr_registry_col,
    reviews_col,
    settings_col,
    tickets_col,
    users_col,
    withdraw_requests_col,
)
from utils import (
    BD_TZ,
    admin_menu_with_counts,
    calculate_payout,
    change_wallet_balance,
    create_operator_menu,
    create_payout_menu,
    generate_unique_order_id,
    get_active_payout_methods,
    get_bd_time,
    get_daily_limit,
    get_min_max_limits,
    get_rate_tiers,
    is_admin,
    is_user_banned,
    log_admin_action,
    main_menu,
    mask_number,
    money,
    network_menu,
    permanent_admin_others_menu,
    rates_text,
    remove_markup,
    round_to_nearest_ten,
    support_menu,
)

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Constants & Shared Formatting Helpers
# ---------------------------------------------------------------------------

CHANNELS_SETTING_KEY = "mandatory_channels"
PHOTO_FILE_ID_PATTERN = re.compile(r"Photo \[File ID: ([A-Za-z0-9_-]+)\]")
QR_ID_PATTERN = re.compile(r"(?:\d{4}|\d{10})")

PUBLIC_CALLBACK_PREFIXES = (
    "net:",
    "payout:",
    "op:",
    "done",
    "cancel",
    "withdraw_refer_to_wallet",
    "close_faq",
    "notify_admin:",
    "chat_backup:",
    "chat_backup_back",
    "rate:",
    "req_limit_boost:",
    "user_wallet_history",
    "wallet_withdraw_menu",
    "w_bdt_action",
    "wpayout:",
    "w_op:",
    "my_payment_numbers",
    "payment_number_edit:",
    "payment_number_add_order:",
    "payment_numbers_close",
    "payment_number_cancel",
)

ORDER_STATUS_LABELS = {
    "pending_verification": "Pending Verification ⏳",
    "approved_pending_payout": "Pending Payout Method ⏳",
    "approved_pending_payment": "Pending Payment 💸",
    "paid": "Completed ✅",
    "rejected": "Rejected ❌",
    "permanently_rejected": "Permanently Rejected ❌",
}

TICKET_STATUS_LABELS = {
    "open": "Open ⏳",
    "resolved": "Resolved ✅",
    "cancelled": "Cancelled ❌",
}


def _extract_photo_file_id(raw_value: str) -> str | None:
    """Extract Telegram photo file_id from a `Photo [File ID: ...]` string."""
    match = PHOTO_FILE_ID_PATTERN.search(str(raw_value or ""))
    return match.group(1) if match else None


def _build_welcome_text(min_amt, max_amt) -> str:
    """Return the main welcome message shown on /start and after channel verification."""
    return (
        f"🇧🇩 <b>Welcome to DR Sell Bot</b>\n\n"
        "👋 <b>আমাদের প্ল্যাটফর্মে আপনাকে স্বাগতম!</b>\n"
        "💎 সহজে ও নিরাপদে USDT বিক্রি করুন এবং BDT গ্রহণ করুন।\n\n"
        "💰 <b>Transaction Limits</b>\n"
        f"🔹 Minimum: <code>{min_amt} USDT</code>\n"
        f"🔹 Maximum: <code>{max_amt} USDT</code>\n\n"
        "💳 <b>Payment Fees</b>\n"
        "🔹 Recharge ব্যতীত অন্যান্য পেমেন্ট মেথডে "
        "<b>Fee 5৳</b> (প্রতি লেনদেনের জন্য fixed)।\n\n"
        "🔐 <b>Security & Verification</b>\n"
        "🔹 প্রতিটি লেনদেন নিরাপত্তার স্বার্থে ম্যানুয়ালি যাচাই করা হয়।\n"
        "🔹 Round Figure Amount হিসাবের কারণে "
        "<b>1৳</b> পার্থক্য হতে পারে।\n\n"
        "🆘 পেমেন্ট-সংক্রান্ত সহায়তার জন্য "
        "<b>⚠️ Payment Support</b> অপশনটি ব্যবহার করুন।\n\n"
        "🔰 <b>ⒹⓇ sell bot</b>\n"
        "Fast • Secure • Reliable"
    )


def _get_referral_percentages() -> tuple[Decimal, Decimal]:
    """Load first-sale and lifetime referral commission percentages from settings."""
    ref_percent, lifetime_ref_percent = Decimal("0.05"), Decimal("0.005")
    r_row = settings_col.find_one({"setting_key": "ref_percentages"})
    if r_row:
        try:
            r_data = json.loads(r_row["setting_value"])
            ref_percent = Decimal(r_data["first_sale"])
            lifetime_ref_percent = Decimal(r_data["lifetime"])
        except Exception:
            pass
    return ref_percent, lifetime_ref_percent


async def _append_paid_status_to_message(message, status_suffix: str):
    """Append paid status text to a text or caption message and clear markup."""
    try:
        if message.text:
            await message.edit_text(f"{message.text}\n\n{status_suffix}", reply_markup=None)
        elif message.caption:
            await message.edit_caption(caption=f"{message.caption}\n\n{status_suffix}", reply_markup=None)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Flask Keep-Alive Server & Admin Menu Counts
# ---------------------------------------------------------------------------

app_flask = Flask("")


@app_flask.route("/")
def home():
    return "DR Sell Bot is running successfully."


def run_flask():
    port = int(os.environ.get("PORT", 10000))
    app_flask.run(host="0.0.0.0", port=port, use_reloader=False)


def get_admin_counts():
    pending_orders = orders_col.count_documents({"status": "pending_verification"})
    pending_payments = orders_col.count_documents({"status": "approved_pending_payment"})
    pending_withdraws = withdraw_requests_col.count_documents({"status": "pending"})
    pending_support = tickets_col.count_documents({"status": "open"})
    return pending_orders, pending_payments, pending_withdraws, pending_support


def get_dynamic_admin_menu(user_id):
    po, pp, pw, ps = get_admin_counts()
    return admin_menu_with_counts(user_id, po, pp, pw, ps)


async def delete_active_payment_info(context, user_id: int):
    """Delete the user's currently displayed Bybit/BEP-20/Plasma payment info."""
    ui = context.user_data.pop("active_payment_info", None)
    if not ui:
        return
    try:
        await context.bot.delete_message(chat_id=ui["chat_id"], message_id=ui["message_id"])
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Bangla QR Registry Helpers
# ---------------------------------------------------------------------------

def generate_unique_bangla_qr_id():
    """Reserve a globally unique 10-digit ID for a new Bangla QR image."""
    for _ in range(200):
        qr_id = f"{random.SystemRandom().randrange(0, 10**10):010d}"
        try:
            qr_registry_col.insert_one({"qr_id": qr_id, "created_at": get_bd_time()})
            return qr_id
        except DuplicateKeyError:
            continue
    raise RuntimeError("Could not allocate a unique 10-digit Bangla QR ID.")


def ensure_order_bangla_qr_id(row):
    """Return a stable QR ID and keep its registry record recoverable."""
    if not row:
        return None
    photo_id = _extract_photo_file_id(row.get("payout_number", "")) or row.get("bangla_qr_photo_file_id")
    if not photo_id:
        return None

    qr_id = str(row.get("bangla_qr_id") or "")
    if not QR_ID_PATTERN.fullmatch(qr_id):
        qr_id = generate_unique_bangla_qr_id()
        orders_col.update_one(
            {"id": row["id"]},
            {"$set": {"bangla_qr_id": qr_id, "bangla_qr_photo_file_id": photo_id}},
        )
        row["bangla_qr_id"] = qr_id
    elif photo_id and not row.get("bangla_qr_photo_file_id"):
        orders_col.update_one(
            {"id": row["id"]},
            {"$set": {"bangla_qr_photo_file_id": photo_id}},
        )
        row["bangla_qr_photo_file_id"] = photo_id

    qr_registry_col.update_one(
        {"qr_id": qr_id},
        {
            "$set": {
                "qr_id": qr_id,
                "record_type": "sell_order",
                "order_id": row.get("id"),
                "user_id": row.get("user_id"),
                "photo_file_id": photo_id,
                "amount_usdt": row.get("amount", ""),
                "total_bdt": row.get("total_bdt", ""),
                "payout": row.get("payout", "Bangla QR"),
                "status": row.get("status", "N/A"),
                "created_at": row.get("created_at", get_bd_time()),
                "updated_at": get_bd_time(),
            }
        },
        upsert=True,
    )
    return qr_id


def bangla_qr_id_line(row):
    qr_id = ensure_order_bangla_qr_id(row)
    return f"\n🔖 <b>Bangla QR ID:</b> <code>{qr_id}</code>" if qr_id else ""


def format_order_payout(row):
    """Format payout details; Bangla QR IDs always render in Telegram monospace."""
    payout = str(row.get("payout") or row.get("method") or "N/A").strip()
    payout_number = str(row.get("payout_number") or "")
    if payout_number.startswith("Photo [File ID:"):
        qr_id = ensure_order_bangla_qr_id(row)
        if qr_id:
            base = payout.split("(")[0].strip() or "Bangla QR"
            return f"{escape(base)} <code>{qr_id}</code>"
    return escape(payout)


def find_bangla_qr_record(raw_qr_id):
    """Find a QR record by string/int ID and backfill registry from the order if needed."""
    qr_id = str(raw_qr_id or "").strip()
    if not QR_ID_PATTERN.fullmatch(qr_id):
        return None

    record = qr_registry_col.find_one({"qr_id": qr_id})
    if not record:
        try:
            record = qr_registry_col.find_one({"qr_id": int(qr_id)})
        except (TypeError, ValueError):
            record = None

    order = orders_col.find_one({"bangla_qr_id": qr_id})
    if not order:
        try:
            order = orders_col.find_one({"bangla_qr_id": int(qr_id)})
        except (TypeError, ValueError):
            order = None

    if order:
        ensured_id = str(order.get("bangla_qr_id") or qr_id)
        photo_id = (
            _extract_photo_file_id(order.get("payout_number", ""))
            or order.get("bangla_qr_photo_file_id")
            or (record or {}).get("photo_file_id")
        )
        qr_registry_col.update_one(
            {"qr_id": ensured_id},
            {
                "$set": {
                    "qr_id": ensured_id,
                    "record_type": "sell_order",
                    "order_id": order.get("id"),
                    "user_id": order.get("user_id"),
                    "photo_file_id": photo_id,
                    "amount_usdt": order.get("amount", ""),
                    "total_bdt": order.get("total_bdt", ""),
                    "payout": order.get("payout", "Bangla QR"),
                    "status": order.get("status", "N/A"),
                    "created_at": order.get("created_at", get_bd_time()),
                    "updated_at": get_bd_time(),
                }
            },
            upsert=True,
        )
        record = qr_registry_col.find_one({"qr_id": ensured_id}) or record

    if record:
        if order:
            record["order_id"] = order.get("id", record.get("order_id"))
            record["user_id"] = order.get("user_id", record.get("user_id"))
            record["amount_usdt"] = order.get("amount", record.get("amount_usdt", "N/A"))
            record["total_bdt"] = order.get("total_bdt", record.get("total_bdt", "N/A"))
            record["status"] = order.get("status", record.get("status", "N/A"))
            if not record.get("photo_file_id"):
                record["photo_file_id"] = _extract_photo_file_id(order.get("payout_number", "")) or order.get("bangla_qr_photo_file_id")
        return record
    return None


# ---------------------------------------------------------------------------
# Order Completion, Reviews & Background Workers
# ---------------------------------------------------------------------------

async def send_review_request(user_id: int, order_id: int, context: ContextTypes.DEFAULT_TYPE):
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton(f"⭐ {star}", callback_data=f"rate:{star}:{order_id}")
        for star in range(1, 6)
    ]])
    try:
        await context.bot.send_message(
            chat_id=user_id,
            text=(
                f"🌟 <b>Your order <code>#{order_id}</code> has been completed!</b>\n\n"
                "আপনার অভিজ্ঞতা কেমন ছিল? নিচে ১–৫ স্টার দিয়ে আমাদের সার্ভিসটি রেট করুন।"
            ),
            parse_mode="HTML",
            reply_markup=kb,
        )
    except Exception:
        pass


async def auto_resolve_order_tickets(order_id_str, context: ContextTypes.DEFAULT_TYPE):
    open_tickets = list(tickets_col.find({"order_id": str(order_id_str), "status": "open"}))
    for ticket in open_tickets:
        tickets_col.update_one({"ticket_id": ticket["ticket_id"]}, {"$set": {"status": "resolved"}})
        try:
            await context.bot.send_message(
                chat_id=ticket["user_id"],
                text=(
                    f"✅ আপনার অর্ডার (<code>#{order_id_str}</code>) সম্পর্কিত সাপোর্ট টিকিট "
                    f"(<code>{ticket['ticket_id']}</code>) স্বয়ংক্রিয়ভাবে সমাধান (Resolved) করা হয়েছে।"
                ),
                parse_mode="HTML",
            )
        except Exception:
            pass


async def auto_wallet_transfer_worker(application: Application):
    while True:
        try:
            now = datetime.now(BD_TZ)
            pending_payout_orders = list(orders_col.find({"status": "approved_pending_payout"}))

            for row in pending_payout_orders:
                approved_at_str = row.get("approved_at") or row.get("created_at")
                try:
                    order_time = datetime.strptime(approved_at_str, "%Y-%m-%d %I:%M:%S %p").replace(tzinfo=BD_TZ)
                except Exception:
                    continue

                if (now - order_time).total_seconds() < 3 * 3600:
                    continue

                oid = row["id"]
                user_id = row["user_id"]
                bdt_val = Decimal(str(row["total_bdt"]).replace(",", ""))

                claimed = orders_col.update_one(
                    {"id": oid, "status": "approved_pending_payout"},
                    {"$set": {"status": "auto_wallet_processing", "payout": "Auto Wallet 3h timeout"}},
                )
                if claimed.modified_count != 1:
                    continue

                if not change_wallet_balance(user_id, bdt_val):
                    orders_col.update_one(
                        {"id": oid, "status": "auto_wallet_processing"},
                        {"$set": {"status": "approved_pending_payout"}, "$unset": {"payout": ""}},
                    )
                    log.error("Could not credit wallet for timed-out order #%s", oid)
                    continue

                orders_col.update_one(
                    {"id": oid, "status": "auto_wallet_processing"},
                    {"$set": {"status": "paid", "paid_at": get_bd_time()}},
                )

                try:
                    await application.bot.send_message(
                        chat_id=user_id,
                        text=(
                            f"⏳ <b>Order Timeout Notification</b>\n\n"
                            f"অর্ডার <code>#{oid}</code> অ্যাডমিন কর্তৃক অনুমোদনের পর আপনি নির্ধারিত ৩ ঘণ্টার মধ্যে পেমেন্ট মেথড ও নম্বর প্রদান করেননি।\n"
                            f"তাই আপনার অর্ডারের মোট ৳<b>{money(bdt_val)}</b> স্বয়ংক্রিয়ভাবে আপনার 💳 <b>Wallet</b>-এ যুক্ত করে দেওয়া হয়েছে।"
                        ),
                        parse_mode="HTML",
                    )
                except Exception:
                    pass

                log.info("Auto-transferred order #%s amount ৳%s to user %s wallet due to 3h timeout after approval.", oid, bdt_val, user_id)

        except Exception as exc:
            log.error("Error in auto_wallet_transfer_worker: %s", exc)

        await asyncio.sleep(300)


async def process_successful_paid(oid, context, admin_user=None):
    row = orders_col.find_one({"id": oid})
    is_withdraw = False
    if not row:
        row = withdraw_requests_col.find_one({"id": oid})
        is_withdraw = True

    if not row:
        return False

    allowed_statuses = ("pending",) if is_withdraw else (
        "approved_pending_payment", "approved_pending_payout", "pending"
    )
    previous_status = row.get("status")
    if previous_status not in allowed_statuses:
        log.warning("Paid transition refused for id=%s from status=%s", oid, previous_status)
        return False

    collection = withdraw_requests_col if is_withdraw else orders_col
    claimed = collection.update_one(
        {"id": oid, "status": previous_status},
        {"$set": {"status": "paid", "paid_at": get_bd_time()}},
    )
    if claimed.modified_count != 1:
        log.warning("Duplicate/late paid callback ignored for id=%s", oid)
        return False

    if not is_withdraw and row.get("bangla_qr_id"):
        qr_registry_col.update_one(
            {"qr_id": str(row["bangla_qr_id"])},
            {"$set": {"status": "paid", "updated_at": get_bd_time()}},
        )

    if not is_withdraw:
        await auto_resolve_order_tickets(oid, context)

    if admin_user:
        log_admin_action(
            admin_id=admin_user.id,
            admin_username=admin_user.username or admin_user.full_name,
            order_id=str(row["id"]),
            trx_id=str(row.get("txid", row.get("trx_id", "N/A"))),
            order_status="Paid / Completed",
            amount_usdt=str(row.get("amount", "0")),
            amount_bdt=str(row.get("total_bdt", row.get("amount", "0"))),
            audit_logs_col=audit_logs_col,
        )

    o_uid = row["user_id"]

    # Referral commission distribution for completed sell orders
    if not is_withdraw:
        bdt_val = Decimal(str(row["bdt"]).replace(",", ""))
        used_bonus = Decimal(str(row["ref_bonus_used"]).replace(",", ""))

        if used_bonus > 0:
            u_row = users_col.find_one({"user_id": o_uid})
            if u_row:
                u_curr_bonus = Decimal(str(u_row.get("referral_bonus_bdt", "0")).replace(",", ""))
                users_col.update_one(
                    {"user_id": o_uid},
                    {
                        "$set": {
                            "referral_bonus_bdt": str(max(u_curr_bonus - used_bonus, Decimal("0"))),
                            "withdraw_requested": False,
                        }
                    },
                )

        paid_count = orders_col.count_documents({"user_id": o_uid, "status": "paid", "type": {"$ne": "admin_add"}})
        u_rec = users_col.find_one({"user_id": o_uid})
        ref_percent, lifetime_ref_percent = _get_referral_percentages()

        if u_rec and u_rec.get("referred_by", 0) > 0:
            ref_id = u_rec["referred_by"]
            ref_data = users_col.find_one({"user_id": ref_id})

            if ref_data:
                total_comm_to_add = Decimal("0")
                notification_text = ""

                if paid_count == 1:
                    first_comm = max((bdt_val * ref_percent).quantize(Decimal("1"), rounding=ROUND_DOWN), Decimal("1"))
                    total_comm_to_add += first_comm
                    notification_text += f"• 1st Sale Bonus ({int(ref_percent * 100)}%): <b>৳{money(first_comm)}</b>\n"

                    users_col.update_one(
                        {"user_id": ref_id},
                        {"$set": {"valid_referrals": ref_data.get("valid_referrals", 0) + 1}},
                    )
                    ref_data = users_col.find_one({"user_id": ref_id})

                lifetime_comm = (bdt_val * lifetime_ref_percent).quantize(Decimal("1"), rounding=ROUND_DOWN)
                if lifetime_comm > 0:
                    total_comm_to_add += lifetime_comm
                    life_pct_str = f"{lifetime_ref_percent * 100:g}%"
                    label = "Transaction Commission" if paid_count > 1 else "Lifetime Commission"
                    notification_text += f"• {label} ({life_pct_str}): <b>৳{money(lifetime_comm)}</b>\n"

                if total_comm_to_add > 0:
                    ref_bonus_val = Decimal(str(ref_data.get("referral_bonus_bdt", "0")).replace(",", ""))
                    users_col.update_one(
                        {"user_id": ref_id},
                        {"$set": {"referral_bonus_bdt": str(ref_bonus_val + total_comm_to_add)}},
                    )
                    try:
                        await context.bot.send_message(
                            ref_id,
                            "🎉 <b>Referral Commission Received!</b>\n\n"
                            "আপনার রেফার করা ইউজার সফলভাবে সেল সম্পন্ন করেছেন।\n"
                            f"{notification_text}"
                            f"মোট যুক্ত হয়েছে: <b>৳{money(total_comm_to_add)}</b>",
                            parse_mode="HTML",
                        )
                    except Exception:
                        pass

    # Post completion notice to live channel
    try:
        if is_withdraw:
            payout_type = row.get("method", "Nagad").split("(")[0].strip()
            payout_num_val = row.get("number", "")
            masked_payout_num = mask_number(payout_num_val) if payout_num_val else ""
            wallet_str = f"{payout_type} ({masked_payout_num})" if masked_payout_num else payout_type
            paid_msg = (
                f"✅ <b>Withdraw Status Update (Payment Sent)</b>\n\n"
                f"🏧 <b>Withdraw ID:</b> #{row['id']}\n"
                f"💵 <b>Amount:</b> ৳{row.get('amount', '0')}\n"
                f"💳 <b>Method:</b> {wallet_str}\n"
                f"📌 <b>Status:</b> Completed / Paid ✅\n"
                f"⏱️ Time : <i>{get_bd_time()}</i>"
            )
        else:
            payout_type = (
                row["payout"].split("(")[0].strip()
                if row.get("payout")
                else row.get("method", "Wallet").split("(")[0].strip()
            )
            payout_num_val = row.get("payout_number") or row.get("number", "")
            if payout_num_val.startswith("Photo [File ID:"):
                wallet_str = format_order_payout(row)
            else:
                masked_payout_num = mask_number(payout_num_val) if payout_num_val else ""
                wallet_str = f"{payout_type} ({masked_payout_num})" if masked_payout_num else payout_type

            bangla_qr_id_line(row)
            paid_msg = (
                f"✅ <b>Order Status Update (Payment Sent)</b>\n\n"
                f"📦 <b>Order ID:</b> #{row['id']}\n"
                f"💵 <b>Amount:</b> ৳{row.get('total_bdt', row.get('amount', '0'))}\n"
                f"💳 <b>Payout:</b> {wallet_str}\n"
                f"📌 <b>Status:</b> Completed / Paid ✅\n"
                f"⏱️ Time : <i>{get_bd_time()}</i>"
            )

        sent_msg = await context.bot.send_message(chat_id=CHANNEL_ID, text=paid_msg, parse_mode="HTML")
        if not is_withdraw:
            orders_col.update_one({"id": oid}, {"$set": {"channel_msg_id": sent_msg.message_id}})
    except Exception as exc:
        log.error("Failed to post to channel: %s", exc)

    # Notify user
    try:
        if is_withdraw:
            await context.bot.send_photo(
                chat_id=o_uid,
                photo=PHOTO_WITHDRAW_PAYMENT_SENT,
                caption=f"🏧 Withdraw ID <code>#{oid}</code>\n\n🎉 আপনার উইথড্র পেমেন্ট সফলভাবে পাঠানো হয়েছে!",
                parse_mode="HTML",
            )
        else:
            await context.bot.send_photo(
                chat_id=o_uid,
                photo=PHOTO_ORDER_COMPLETE,
                caption=f"📦 Order <code>#{oid}</code>\n\n🎉 আপনার পেমেন্ট সফলভাবে পাঠানো হয়েছে!",
                parse_mode="HTML",
            )
    except Exception:
        log.exception("Failed to send payment completion photo for id=%s to user=%s", oid, o_uid)

    if not is_withdraw:
        await send_review_request(o_uid, oid, context)

    return True


# ---------------------------------------------------------------------------
# User Views & Commands
# ---------------------------------------------------------------------------

async def user_profile(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    u_data = users_col.find_one({"user_id": u.id})
    if not u_data:
        return await update.effective_message.reply_text("❌ আপনার প্রোফাইল তথ্য পাওয়া যায়নি।")

    completed_orders = list(orders_col.find({"user_id": u.id, "status": "paid", "type": {"$ne": "admin_add"}}))
    total_usdt_sold = sum(Decimal(str(o.get("amount", "0"))) for o in completed_orders)
    total_bdt_received = sum(Decimal(str(o.get("total_bdt", "0")).replace(",", "")) for o in completed_orders)
    open_tickets_count = tickets_col.count_documents({"user_id": u.id, "status": "open"})
    mini_wallet = u_data.get("mini_wallet", "0")

    profile_text = (
        f"👤 <b>Your Account Overview</b>\n\n"
        f"🆔 <b>User ID:</b> <code>{u.id}</code>\n"
        f"🏷️ <b>Name:</b> <b>{escape(u.full_name)}</b>\n"
        f"🔗 <b>Username:</b> <b>@{escape(u.username or 'N/A')}</b>\n"
        f"💳 <b>Wallet Balance:</b> ৳<code>{money(mini_wallet)}</code>\n"
        f"📅 <b>Joined Date:</b> <i>{u_data.get('created_at', 'N/A')}</i>\n\n"
        f"📊 <b>Account Activity</b>\n"
        f"🔸<b>Successful Orders:</b> <b>{len(completed_orders)}</b> Times\n"
        f"🔸<b>Total USDT Sold:</b> <code>{total_usdt_sold:g}</code> USDT\n"
        f"🔸<b>Total BDT Received:</b> ৳<code>{money(total_bdt_received)}</code> BDT\n"
        f"🔸<b>Active Support Tickets:</b> <b>{open_tickets_count}</b>\n\n"
        f"🔸<b>Referral Summary</b>\n"
        f"🔸<b>Valid Referrals:</b> <b>{u_data.get('valid_referrals', 0)}</b> Users\n"
        f"🔸<b>Current Refer Bonus:</b> ৳<code>{u_data.get('referral_bonus_bdt', '0')}</code>"
    )

    await update.effective_message.reply_photo(
        photo=PHOTO_MY_PROFILE,
        caption=profile_text,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("💳 My Payment Numbers", callback_data="my_payment_numbers"),
        ]]),
    )


async def live_calculator(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["step"] = "awaiting_calc_amount"
    min_l, max_l = get_min_max_limits()
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✕ Cancel", style="danger", callback_data="cancel")]])
    await update.effective_message.reply_text(
        f"🧮 <b>USDT to BDT Calculator</b>\n\n"
        f"👉 আপনি কত USDT বিক্রি করতে চান, সেই পরিমাণটি লিখে পাঠান।\n"
        f"(Limit: <code>{min_l}</code> USDT - <code>{max_l}</code> USDT).",
        parse_mode="HTML",
        reply_markup=kb,
    )


async def my_orders(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    rows = list(orders_col.find({"user_id": user_id, "type": {"$ne": "admin_add"}}).sort("id", -1).limit(25))

    if not rows:
        return await update.effective_message.reply_text(
            "📦 <b>Order History</b>\n\n"
            "ℹ️ আপনার এখনো কোনো Sell Order History নেই।\n"
            "প্রথম USDT Sell Order সম্পন্ন করলে সেটি এখানে দেখা যাবে।",
            parse_mode="HTML",
            reply_markup=main_menu(),
        )

    for r in rows:
        tickets = list(tickets_col.find({"user_id": user_id, "order_id": str(r["id"])}))
        order_txt = (
            f"📦 <b>Order <code>#{r['id']}</code></b> | <code>{r['amount']} USDT</code> ➔ ৳<code>{r['total_bdt']}</code>\n"
            f"🌐 Method: <b>{r['network']}</b>\n"
            f"📌 Status: <i>{ORDER_STATUS_LABELS.get(r['status'], r['status'])}</i>\n"
        )
        if r.get("reject_reason"):
            order_txt += f"💬 Reject Reason: <b>{escape(r['reject_reason'])}</b>\n"
        order_txt += f"⏱️ Time: <i>{r['created_at']}</i>"

        kb_rows = []
        for t in tickets:
            t_status = TICKET_STATUS_LABELS.get(t["status"], t["status"])
            order_txt += f"\n🎫 Token: <code>{t['ticket_id']}</code> ({t_status})"
            kb_rows.append([InlineKeyboardButton(f"💬 Chat Backup ({t['ticket_id']})", callback_data=f"chat_backup:{t['ticket_id']}")])

        await update.effective_message.reply_text(
            order_txt,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(kb_rows) if kb_rows else None,
        )

    await update.effective_message.reply_text(
        "📋 আপনার সর্বশেষ সেল অর্ডার ও সাপোর্ট টিকিট তালিকা উপরে দেখানো হলো।",
        reply_markup=main_menu(),
    )


async def refer_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    row = users_col.find_one({"user_id": u.id})
    v_refs, bonus = (row["valid_referrals"], row["referral_bonus_bdt"]) if row else (0, "0")

    referred_users = list(users_col.find({"referred_by": u.id}))
    pending_refs_count = sum(
        1
        for ref_user in referred_users
        if orders_col.count_documents({"user_id": ref_user["user_id"], "status": "paid", "type": {"$ne": "admin_add"}}) == 0
    )

    ref_percent, lifetime_ref_percent = _get_referral_percentages()
    first_pct_str = f"{int(ref_percent * 100)}%"
    life_pct_str = f"{lifetime_ref_percent * 100:g}%"

    msg_text = (
        f"👥 <b>Referral Program Dashboard</b>\n\n"
        f"🔗 <b>Your Invite Link :</b>\n<code>https://t.me/{BOT_USERNAME}?start={u.id}</code>\n\n"
        f"📊 <b>Referral Statistics :</b>\n"
        f"• <b>Successful Referrals :</b> <b>{v_refs}</b> users\n"
        f"• <b>Pending Referrals :</b> <b>{pending_refs_count}</b> users\n"
        f"• <b>Accumulated Commission :</b> ৳<code>{bonus}</code>\n\n"
        f"<blockquote>১. ১ম সফল সেলে {first_pct_str} এককালীন বোনাস।\n"
        f"২. প্রতি লেনদেনের ওপর অতিরিক্ত {life_pct_str} লাইফটাইম কমিশন।</blockquote>\n\n"
        f"📝 <b>Note:</b>\n"
        f"রেফার ব্যালেন্স সরাসরি আপনার ওয়ালেটে যোগ করতে নিচের বাটনে ক্লিক করুন।"
    )

    await update.effective_message.reply_photo(
        photo=PHOTO_REFER,
        caption=msg_text,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("💳 Transfer to Wallet", callback_data="withdraw_refer_to_wallet"),
        ]]),
    )


async def leaderboard_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    is_adm = is_admin(user_id)

    paid_orders = list(orders_col.find({"status": "paid", "type": {"$ne": "admin_add"}}))
    sell_stats = {}
    for o in paid_orders:
        uid_key = o.get("user_id")
        try:
            amt = Decimal(str(o.get("amount", "0")))
        except Exception:
            amt = Decimal("0")
        sell_stats[uid_key] = sell_stats.get(uid_key, Decimal("0")) + amt

    eligible_sellers = []
    for uid_key, sell_amt in sell_stats.items():
        if sell_amt >= Decimal("25.0"):
            u_info = users_col.find_one({"user_id": uid_key})
            if u_info:
                eligible_sellers.append({
                    "user_id": uid_key,
                    "name": u_info.get("full_name") or f"User {uid_key}",
                    "sell": float(sell_amt),
                })

    eligible_sellers = sorted(eligible_sellers, key=lambda x: x["sell"], reverse=True)[:10]

    sell_txt = "🏆 <b>Top Sellers — Minimum 25 USDT</b>\n\n"
    if not eligible_sellers:
        sell_txt += "<i>এখনো কোনো সেল লিডারবোর্ড ডাটা নেই।</i>"
    else:
        for idx, item in enumerate(eligible_sellers, 1):
            name_display = escape(item["name"])
            sell_amt_str = f"{item['sell']:g}$"
            if is_adm:
                sell_txt += f"{idx}. ID: <code>{item['user_id']}</code> | <b>{name_display}</b> — <b>{sell_amt_str}</b>\n"
            else:
                sell_txt += f"{idx}. <b>{name_display}</b> — <b>{sell_amt_str}</b>\n"

    top_referrers = list(users_col.find({"valid_referrals": {"$gt": 0}}).sort("valid_referrals", -1).limit(10))
    refer_txt = "\n\n🏆 <b>Top Referrers</b>\n\n"
    if not top_referrers:
        refer_txt += "<i>এখনো কোনো রেফার লিডারবোর্ড ডাটা নেই।</i>"
    else:
        for idx, u in enumerate(top_referrers, 1):
            full_name = u.get("full_name") or f"User {u.get('user_id')}"
            refs = u.get("valid_referrals", 0)
            if is_adm:
                refer_txt += f"{idx}. ID: <code>{u.get('user_id')}</code> | <b>{escape(full_name)}</b> — <b>{refs}</b> Referrals\n"
            else:
                refer_txt += f"{idx}. <b>{escape(full_name)}</b> — <b>{refs}</b> Referrals\n"

    await update.effective_message.reply_text(sell_txt + refer_txt, parse_mode="HTML", reply_markup=main_menu())


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if is_user_banned(user.id):
        return await update.effective_message.reply_text("❌ আপনি এই বট থেকে ব্যান (Banned) হয়েছেন।")

    args = context.args
    # Keep all bot messages that carry a Reply Keyboard, including the
    # original Welcome message. Starting the bot must not delete old screens.
    context.user_data.pop("user_menu_screen", None)
    context.user_data.clear()
    ref_id = int(args[0]) if args and args[0].isdigit() and int(args[0]) != user.id else 0

    if not users_col.find_one({"user_id": user.id}):
        has_channels = bool(get_mandatory_channels())
        users_col.insert_one({
            "user_id": user.id,
            "username": user.username or "",
            "full_name": user.full_name or "",
            "referred_by": ref_id,
            "referral_bonus_bdt": "0",
            "mini_wallet": "0",
            "withdraw_requested": False,
            "valid_referrals": 0,
            "is_banned": False,
            "channel_gate_required": has_channels,
            "channel_verified": not has_channels,
            "created_at": get_bd_time(),
        })

    if is_admin(user.id):
        return await update.effective_message.reply_text(
            "🔐 <b>Administrator Dashboard</b>",
            parse_mode="HTML",
            reply_markup=get_dynamic_admin_menu(user.id),
        )

    # First-time registrants must explicitly press Verify, even if they had
    # already joined every channel before opening the bot.
    if user_requires_channel_verification(user.id):
        await send_channel_gate(update.effective_message, context)
        return

    # Returning users are checked against live membership on every /start.
    if get_mandatory_channels() and not await check_channel_membership(context.bot, user.id):
        await send_channel_gate(update.effective_message, context)
        return

    min_amt, max_amt = get_min_max_limits()
    welcome_message = await update.effective_message.reply_text(
        _build_welcome_text(min_amt, max_amt),
        parse_mode="HTML",
        reply_markup=main_menu(),
    )
    return welcome_message


async def info_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    min_amt, max_amt = get_min_max_limits()
    active = get_active_payout_methods()
    methods_lines = "".join(f"• <b>{m}</b>\n" for m in active) if active else "• কোনো মেথড সচল নেই"

    row = settings_col.find_one({"setting_key": "raw_rate_text"})
    if row and row.get("setting_value"):
        rate_content = row["setting_value"]
    else:
        rate_content = "\n".join(
            f"🔹 <code>${tier['min']} - ${tier['max']}</code> ➔ ($1 = ৳{tier['rate']})"
            for tier in get_rate_tiers()
        )

    info_msg = (
        "ℹ️ <b>Platform Information & Transaction Limits</b>\n\n"
        f"🔸 <b>USDT Limits :</b> <code>{min_amt} USDT</code> থেকে <code>{max_amt} USDT</code>\n\n"
        "📈 <b>Current Exchange Rates</b>\n"
        f"{rate_content}\n\n"
        "📥 <b>Available Payment Methods</b>\n"
        f"{methods_lines}\n"
        "• পেমেন্ট-সংক্রান্ত সহায়তার জন্য Help & Support মেনু ব্যবহার করুন।"
    )
    await update.effective_message.reply_text(info_msg, parse_mode="HTML", reply_markup=main_menu())


async def cancel_action(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
        try:
            await update.callback_query.message.delete()
        except Exception:
            pass

    context.user_data.clear()
    uid = update.effective_user.id
    menu = get_dynamic_admin_menu(uid) if is_admin(uid) else main_menu()
    await update.effective_message.reply_text("🚫 <b>Operation cancelled.</b>", parse_mode="HTML", reply_markup=menu)


# ---------------------------------------------------------------------------
# Admin Views & Commands
# ---------------------------------------------------------------------------

async def show_admin_logs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        return await update.effective_message.reply_text("⛔ You are not authorized to access this section.")

    logs = list(audit_logs_col.find({}).sort("_id", -1).limit(15))
    if not logs:
        return await update.effective_message.reply_text("📋 কোনো অ্যাডমিন অ্যাক্টিভিটি রেকর্ড নেই।")

    txt = "📋 <b>Administrator Activity Log — Latest 15 Actions</b>\n\n"
    for entry in logs:
        raw_uname = entry.get("admin_username")
        uname = f"@{raw_uname}" if raw_uname and raw_uname != "N/A" else "N/A"
        txt += (
            f"👤 Admin ID: <code>{entry.get('admin_id')}</code> ({escape(uname)})\n"
            f"📦 Ref ID: <code>#{entry.get('order_id')}</code> | Trx: <code>{escape(entry.get('trx_id'))}</code>\n"
            f"📌 Status: <code>{escape(entry.get('order_status'))}</code>\n"
            f"💰 Amount: <b>{entry.get('amount_usdt')} USDT = ৳{entry.get('amount_bdt')}</b>\n"
            f"⏱️ Time: <i>{entry.get('timestamp')}</i>\n"
            f"───────────────────────────\n"
        )

    await update.effective_message.reply_text(txt, parse_mode="HTML", reply_markup=get_dynamic_admin_menu(uid))


async def show_all_withdraw_history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid != ADMIN_ID:
        return await update.effective_message.reply_text("❌ এই অপশনটি শুধুমাত্র পার্মানেন্ট অ্যাডমিনের জন্য।")

    rows = list(withdraw_requests_col.find({}).sort("id", -1).limit(25))
    if not rows:
        return await update.effective_message.reply_text(
            "📜 কোনো উইথড্র হিস্ট্রি পাওয়া যায়নি।",
            reply_markup=get_dynamic_admin_menu(uid),
        )

    txt = "📜 <b>All Withdrawal History (Last 25) [Permanent Admin]</b>\n\n"
    for r in rows:
        txt += (
            f"🏧 ID: <code>#{r['id']}</code> | User: <code>{r['user_id']}</code>\n"
            f"💰 Amount: ৳<b>{r['amount']}</b> | Method: <b>{r['method']}</b>\n"
            f"📱 Number: <code>{escape(r['number'])}</code>\n"
            f"📌 Status: <code>{r['status']}</code> | Time: <i>{r['created_at']}</i>\n"
            f"───────────────────────────\n"
        )

    await update.effective_message.reply_text(txt, parse_mode="HTML", reply_markup=get_dynamic_admin_menu(uid))


async def show_user_reviews(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid != ADMIN_ID:
        return await update.effective_message.reply_text("❌ শুধুমাত্র পার্মানেন্ট অ্যাডমিনের জন্য।")

    reviews = list(reviews_col.find({}).sort("_id", -1).limit(15))
    if not reviews:
        return await update.effective_message.reply_text("⭐ কোনো ইউজার রেটিং বা রিভিউ এখনো পাওয়া যায়নি।")

    txt = "⭐ <b>User Feedback & Rating Summary</b>\n\n"
    for r in reviews:
        stars = "⭐" * r.get("rating", 5)
        txt += (
            f"📦 Order <code>#{r['order_id']}</code> | User: <code>{r['user_id']}</code>\n"
            f"Rating: {stars} (<b>{r['rating']}/5</b>)\n"
            f"Feedback: <b>{escape(r.get('text', 'No comment'))}</b>\n"
            f"Time: <i>{r['timestamp']}</i>\n"
            f"───────────────────────────\n"
        )

    await update.effective_message.reply_text(txt, parse_mode="HTML", reply_markup=permanent_admin_others_menu())


async def users_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        return await update.effective_message.reply_text("❌ এই কমান্ডটি শুধুমাত্র অ্যাডমিনদের জন্য!")

    total_users = users_col.count_documents({})
    banned_users = users_col.count_documents({"is_banned": True})
    active_users = total_users - banned_users
    all_users = list(users_col.find({}).sort("_id", -1).limit(50))

    txt = (
        f"👥 <b>User Statistics & Recent Registrations</b>\n\n"
        f"• <b>Total Users:</b> <b>{total_users}</b>\n"
        f"• <b>Active Users:</b> <b>{active_users}</b>\n"
        f"• <b>Banned Users:</b> <b>{banned_users}</b>\n\n"
        f"📋 <b>Recent Users List (Last 50):</b>\n"
    )
    for idx, u in enumerate(all_users, 1):
        status_icon = "🔴 [Banned]" if u.get("is_banned") else "🟢 [Active]"
        name = escape(u.get("full_name") or "N/A")
        txt += f"{idx}. {status_icon} (ID: <code>{u.get('user_id')}</code>) — <b>{name}</b>\n"

    if len(txt) > 4000:
        txt = txt[:3950] + "\n...[List truncated due to length]"

    await update.effective_message.reply_text(txt, parse_mode="HTML", reply_markup=get_dynamic_admin_menu(user.id))


async def daily_limit_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if user.id != ADMIN_ID:
        return await update.effective_message.reply_text("❌ এই কমান্ডটি শুধুমাত্র পার্মানেন্ট অ্যাডমিনের জন্য!")

    args = context.args
    current_daily = get_daily_limit()
    if not args:
        return await update.effective_message.reply_text(
            f"📅 <b>Daily Amount Limit Settings</b>\n\n"
            f"বর্তমানে দৈনিক লিমিট সেট আছে: <b>{current_daily} USDT</b>\n\n"
            f"🔸 নতুন লিমিট সেট করতে এভাবে লিখুন:\n"
            f"<code>/dailylimit 100</code>",
            parse_mode="HTML",
        )

    try:
        new_daily = Decimal(args[0])
        if new_daily <= 0:
            raise ValueError("Invalid amount")
    except Exception:
        return await update.effective_message.reply_text("❌ সঠিক সংখ্যা দিন! যেমন: <code>/dailylimit 10000</code>", parse_mode="HTML")

    settings_col.update_one(
        {"setting_key": "daily_amount_limit"},
        {"$set": {"setting_value": str(new_daily)}},
        upsert=True,
    )
    log_admin_action(user.id, user.username or user.full_name, "N/A", "N/A", "Change Daily Limit", "0", str(new_daily), audit_logs_col)
    return await update.effective_message.reply_text(
        f"✅ সফলভাবে দৈনিক লিমিট আপডেট হয়েছে!\n• নতুন Daily Amount Limit: <b>{new_daily} USDT</b>",
        parse_mode="HTML",
    )


async def today_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        return await update.effective_message.reply_text("❌ এই কমান্ডটি শুধুমাত্র অ্যাডমিনদের জন্য!")

    today_date_str = datetime.now(BD_TZ).strftime("%Y-%m-%d")
    today_orders = list(orders_col.find({
        "created_at": {"$regex": f"^{today_date_str}"},
        "status": "paid",
        "type": {"$ne": "admin_add"},
    }))
    today_withdraws = list(withdraw_requests_col.find({
        "created_at": {"$regex": f"^{today_date_str}"},
        "status": "paid",
    }))

    total_usdt_today = sum(Decimal(str(o.get("amount", "0"))) for o in today_orders)
    total_bdt_today = sum(Decimal(str(o.get("total_bdt", "0")).replace(",", "")) for o in today_orders)

    seller_breakdown = {}
    for o in today_orders:
        uid_s = o.get("user_id")
        try:
            amt_s = Decimal(str(o.get("amount", "0")))
        except Exception:
            amt_s = Decimal("0")
        seller_breakdown[uid_s] = seller_breakdown.get(uid_s, Decimal("0")) + amt_s

    today_msg = (
        f"📊 <b>Daily Performance Report — {today_date_str}</b>\n\n"
        f"💎 <b>Total USDT Sold:</b> <code>{total_usdt_today:g} USDT</code>\n"
        f"💵 <b>Total Paid BDT:</b> ৳<code>{money(total_bdt_today)}</code>\n"
        f"👥 <b>Total Unique Sellers:</b> <b>{len(seller_breakdown)}</b> জন\n"
        f"📦 <b>Total Orders Today:</b> <b>{len(today_orders)}</b> টি\n"
        f"🏧 <b>Total Withdraws Today:</b> <b>{len(today_withdraws)}</b> টি\n\n"
        f"👤 <b>User-wise Sell Breakdown:</b>\n"
    )

    if not seller_breakdown:
        today_msg += "<i>আজ এখনো কোনো সেল হয়নি।</i>\n"
    else:
        for s_uid, s_amt in seller_breakdown.items():
            u_info = users_col.find_one({"user_id": s_uid})
            s_name = escape(u_info.get("full_name") or "User") if u_info else "User"
            today_msg += f"• <code>{s_uid}</code> ({s_name}) — <b>{s_amt:g} USDT</b>\n"

    recent_oids = [str(o.get("id")) for o in today_orders[:10]]
    today_msg += "\n📦 <b>Recent Order IDs Today:</b>\n"
    today_msg += ", ".join(f"<code>#{oid}</code>" for oid in recent_oids) if recent_oids else "<i>নেই</i>"

    recent_wids = [str(w.get("id")) for w in today_withdraws[:10]]
    today_msg += "\n\n🏧 <b>Recent Withdraw IDs Today:</b>\n"
    today_msg += ", ".join(f"<code>#{wid}</code>" for wid in recent_wids) if recent_wids else "<i>নেই</i>"

    await update.effective_message.reply_text(today_msg, parse_mode="HTML", reply_markup=get_dynamic_admin_menu(user.id))


async def ban_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        return await update.effective_message.reply_text("❌ এই কমান্ডটি শুধুমাত্র অ্যাডমিনদের জন্য!")

    args = context.args
    if not args:
        ban_users_count = users_col.count_documents({"is_banned": True})
        return await update.effective_message.reply_text(
            f"🚫 <b>Banned Users Summary</b>\n\nবর্তমানে মোট ব্যানড ইউজারের সংখ্যা: <b>{ban_users_count}</b> জন\n\nব্যবহার: <code>/ban <user_id></code>",
            parse_mode="HTML",
        )

    try:
        target_uid = int(args[0])
    except ValueError:
        return await update.effective_message.reply_text("❌ সঠিক ইউজার আইডি (সংখ্যা) দিন!")

    if target_uid in (ADMIN_ID, user.id):
        return await update.effective_message.reply_text("❌ এই ইউজারকে ব্যান করা সম্ভব নয়।")

    users_col.update_one({"user_id": target_uid}, {"$set": {"is_banned": True}}, upsert=True)
    log_admin_action(user.id, user.username or user.full_name, "N/A", "N/A", f"Ban User {target_uid}", "0", "0", audit_logs_col)
    return await update.effective_message.reply_text(f"✅ সফলভাবে ইউজার আইডি <code>{target_uid}</code> কে ব্যান করা হয়েছে।", parse_mode="HTML")


async def unban_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        return await update.effective_message.reply_text("❌ এই কমান্ডটি শুধুমাত্র অ্যাডমিনদের জন্য!")

    args = context.args
    if not args:
        return await update.effective_message.reply_text("❌ সঠিক ফরম্যাট: <code>/unban <user_id></code>", parse_mode="HTML")

    try:
        target_uid = int(args[0])
    except ValueError:
        return await update.effective_message.reply_text("❌ সঠিক ইউজার আইডি (সংখ্যা) দিন!")

    users_col.update_one({"user_id": target_uid}, {"$set": {"is_banned": False}}, upsert=True)
    log_admin_action(user.id, user.username or user.full_name, "N/A", "N/A", f"Unban User {target_uid}", "0", "0", audit_logs_col)
    return await update.effective_message.reply_text(f"✅ সফলভাবে ইউজার আইডি <code>{target_uid}</code> এর ব্যান তুলে নেওয়া হয়েছে।", parse_mode="HTML")


async def show_admin_withdraw_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    rows = list(withdraw_requests_col.find({"status": "pending"}).sort("id", -1).limit(50))
    if not rows:
        return await update.effective_message.reply_text(
            "কোনো পেন্ডিং উইথড্র রিকোয়েস্ট নেই।",
            reply_markup=get_dynamic_admin_menu(user_id),
        )

    for r in rows:
        wallet_diff_info = f" | Wallet: {r.get('wallet_diff', '+0')}৳" if r.get("wallet_diff") else ""
        txt = (
            f"🏧 <b>Withdraw Request <code>#{r['id']}</code></b>\n"
            f"👤 User ID: <code>{r['user_id']}</code>\n"
            f"🏷️ Username: <b>@{escape(r.get('username', 'N/A'))}</b>\n"
            f"💰 Amount: ৳<b>{r['amount']} BDT</b>{wallet_diff_info}\n"
            f"🌐 Method: <b>{r['method']}</b>\n"
            f"📱 Number/Address: <code>{escape(r['number'])}</code>\n"
            f"📌 Status: <code>{r['status']}</code>\n"
            f"⏱️ Time: <i>{r['created_at']}</i>"
        )
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Confirm Payment", style="success", callback_data=f"w_paid:{r['id']}"),
            InlineKeyboardButton("❌ Reject Request", style="danger", callback_data=f"w_reject:{r['id']}"),
        ]])

        photo_id = _extract_photo_file_id(r["number"]) if r["number"].startswith("Photo [File ID:") else None
        if photo_id:
            try:
                await update.effective_message.reply_photo(photo=photo_id, caption=txt, parse_mode="HTML", reply_markup=kb)
                continue
            except Exception:
                pass

        await update.effective_message.reply_text(txt, parse_mode="HTML", reply_markup=kb)

    await update.effective_message.reply_text("📊 Admin Menu", reply_markup=get_dynamic_admin_menu(user_id))


async def show_admin_all_history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    orders = list(orders_col.find({"type": {"$ne": "admin_add"}}).sort("id", -1).limit(25))
    withdraws = list(withdraw_requests_col.find({}).sort("id", -1).limit(25))

    all_items = [
        *({"type": "order", "data": o, "sort_id": o.get("id", 0)} for o in orders),
        *({"type": "withdraw", "data": w, "sort_id": w.get("id", 0)} for w in withdraws),
    ]
    all_items = sorted(all_items, key=lambda x: x["sort_id"], reverse=True)[:25]

    if not all_items:
        return await update.effective_message.reply_text("কোনো হিস্ট্রি পাওয়া যায়নি।", reply_markup=get_dynamic_admin_menu(user_id))

    await update.effective_message.reply_text(
        "📜 <b>Combined Sell & Withdrawal History (Last 25) [Sub-Admin]</b>",
        parse_mode="HTML",
    )

    for item in all_items:
        if item["type"] == "order":
            r = item["data"]
            wallet_info_str = f" | Wallet: {r.get('wallet_diff', '+0')}৳" if r.get("wallet_diff") else ""
            txt = (
                f"📦 <b>[Sell Order] <code>#{r['id']}</code></b>\n"
                f"👤 User: <code>{r['user_id']}</code> | 💰 <code>{r['amount']} USDT</code>\n"
                f"💵 Total: ৳<code>{r['total_bdt']}</code>{wallet_info_str} | Method: <b>{r['network']}</b>\n"
                f"📌 Status: <code>{r['status']}</code>"
            )
            if bangla_qr_id_line(r):
                txt += f"\n💳 Payout: <b>{format_order_payout(r)}</b>"
            if r.get("reject_reason"):
                txt += f" | Reason: {escape(r['reject_reason'])}"
            txt += f" | Time: <i>{r['created_at']}</i>"
        else:
            w = item["data"]
            wallet_diff_info = f" | Wallet: {w.get('wallet_diff', '+0')}৳" if w.get("wallet_diff") else ""
            txt = (
                f"🏧 <b>[Withdrawal] <code>#{w['id']}</code></b>\n"
                f"👤 User: <code>{w['user_id']}</code> | Amount: ৳<b>{w['amount']} BDT</b>{wallet_diff_info}\n"
                f"🌐 Method: <b>{w['method']}</b> | Status: <code>{w['status']}</code>"
            )
            if w.get("reject_reason"):
                txt += f" | Reason: {escape(w['reject_reason'])}"
            txt += f"\n📱 Number: <code>{escape(w['number'])}</code>"

        await update.effective_message.reply_text(txt, parse_mode="HTML")

    await update.effective_message.reply_text("📊 Admin Menu", reply_markup=get_dynamic_admin_menu(user_id))


async def show_admin_list_from_message(update: Update, context: ContextTypes.DEFAULT_TYPE, kind: str):
    user_id = update.effective_user.id
    statuses = {
        "pending": ["pending_verification"],
        "payments": ["approved_pending_payment"],
    }.get(
        kind,
        [
            "paid",
            "rejected",
            "permanently_rejected",
            "approved_pending_payment",
            "approved_pending_payout",
            "pending_verification",
        ],
    )

    rows = list(orders_col.find({"status": {"$in": statuses}, "type": {"$ne": "admin_add"}}).sort("id", -1).limit(25))
    if not rows:
        return await update.effective_message.reply_text(
            "কোনো সেল অর্ডার হিস্ট্রি পাওয়া যায়নি।",
            reply_markup=get_dynamic_admin_menu(user_id),
        )

    for r in rows:
        payout_num_display = r.get("payout_number", "N/A")
        is_qr_photo = payout_num_display.startswith("Photo [File ID:")
        payout_display_str = "🖼️ [QR Code Image Attached]" if is_qr_photo else f"<code>{escape(payout_num_display)}</code>"
        wallet_info_str = f" | Wallet: {r.get('wallet_diff', '+0')}৳" if r.get("wallet_diff") else ""

        related_tickets = list(tickets_col.find({"order_id": str(r["id"])}))
        token_info_str = "".join(f"\n🔑 Token: <code>{t['ticket_id']}</code> ({t['status']})" for t in related_tickets)

        txt = (
            f"📦 <b>Sell Order <code>#{r['id']}</code></b>\n"
            f"👤 User ID: <code>{r['user_id']}</code>\n"
            f"💰 Amount: <code>{r['amount']} USDT</code>\n"
            f"💵 Total: ৳<code>{r['total_bdt']}</code>{wallet_info_str} "
            f"(Base: ৳{r['bdt']} + Ref: ৳{r['ref_bonus_used']})\n"
            f"🌐 Method: <b>{r['network']}</b>\n"
            f"📌 Status: <code>{r['status']}</code>"
        )
        if r.get("reject_reason"):
            txt += f"\n💬 Reject Reason: <b>{escape(r['reject_reason'])}</b>"
        txt += f"{token_info_str}\n⏱️ Time: <i>{r['created_at']}</i>"

        if r.get("payout"):
            txt += f"\n💳 Payout: <b>{format_order_payout(r)}</b> ({payout_display_str})"
        if kind == "pending":
            txt += f"\n🔑 Proof/TxID: <code>{escape(r['txid'])}</code>"

        if kind == "pending":
            kb_buttons = ([] if r.get("network") in ("BEP-20", "Plasma") else [[
                InlineKeyboardButton("✅ Approve", style="success", callback_data=f"approve:{r['id']}"),
                InlineKeyboardButton("❌ Reject Request", style="danger", callback_data=f"reject:{r['id']}"),
            ]])
        elif kind == "payments":
            kb_buttons = [
                [InlineKeyboardButton("💸 Confirm Payment Sent", style="success", callback_data=f"paid:{r['id']}")],
                [InlineKeyboardButton("📱 Request New Payment Details", callback_data=f"req_alt:{r['id']}")],
            ]
        else:
            kb_buttons = []

        for t in related_tickets:
            kb_buttons.append([InlineKeyboardButton(f"💬 Chat Backup ({t['ticket_id']})", callback_data=f"chat_backup:{t['ticket_id']}")])

        kb = InlineKeyboardMarkup(kb_buttons) if kb_buttons else None
        if r["status"] == "rejected" and r.get("verification_status") != "auto_rejected":
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("♻️ Approve Again", style="success", callback_data=f"reapprove:{r['id']}")],
                [InlineKeyboardButton("🗑️ Reject Permanently", style="danger", callback_data=f"hard_reject:{r['id']}")],
            ])
        elif r["status"] == "rejected" and r.get("verification_status") == "auto_rejected":
            kb = None
        elif r["status"] == "permanently_rejected":
            kb = None

        if is_qr_photo and kind in ("payments", "history"):
            photo_id = _extract_photo_file_id(payout_num_display)
            if photo_id:
                try:
                    await update.effective_message.reply_photo(photo=photo_id, caption=txt, parse_mode="HTML", reply_markup=kb)
                    continue
                except Exception:
                    pass

        await update.effective_message.reply_text(txt, parse_mode="HTML", reply_markup=kb)

    await update.effective_message.reply_text("📊 Admin Menu", reply_markup=get_dynamic_admin_menu(user_id))


async def show_admin_support_tickets(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    rows = list(tickets_col.find({"status": "open"}).sort("id", -1).limit(15))
    if not rows:
        return await update.effective_message.reply_text(
            "কোনো ওপেন সাপোর্ট টিকিট নেই।",
            reply_markup=get_dynamic_admin_menu(user_id),
        )

    for r in rows:
        order_line = f"📌 <b>Order ID:</b> <code>#{r.get('order_id', 'N/A')}</code>\n" if r.get("order_id") else ""
        txt = (
            f"🎫 Ticket ID : <code>{r['ticket_id']}</code>\n"
            f"{order_line}"
            f"📌 Status : <code>{r['status']}</code>\n"
            f"💬 Problem : <b>{escape(r['details'])}</b>\n"
            f"⏱️ Time : <i>{r['created_at']}</i>"
        )
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✍️ Reply to User", callback_data=f"support_reply:{r['user_id']}:{r['ticket_id']}"),
                InlineKeyboardButton("💬 View Support Chat", callback_data=f"chat_backup:{r['ticket_id']}"),
                InlineKeyboardButton("✅ Mark as Resolved", style="success", callback_data=f"resolve_ticket:{r['ticket_id']}"),
            ],
            [InlineKeyboardButton("✕ Cancel", style="danger", callback_data=f"cancel_ticket:{r['ticket_id']}")],
        ])

        media_id = r.get("media_file_id")
        m_type = r.get("media_type")
        try:
            if media_id:
                if m_type == "photo":
                    await update.effective_message.reply_photo(photo=media_id, caption=txt, parse_mode="HTML", reply_markup=kb)
                    continue
                if m_type == "video":
                    await update.effective_message.reply_video(video=media_id, caption=txt, parse_mode="HTML", reply_markup=kb)
                    continue
                if m_type == "document":
                    await update.effective_message.reply_document(document=media_id, caption=txt, parse_mode="HTML", reply_markup=kb)
                    continue
                if m_type == "animation":
                    await update.effective_message.reply_animation(animation=media_id, caption=txt, parse_mode="HTML", reply_markup=kb)
                    continue
                if m_type == "audio":
                    await update.effective_message.reply_audio(audio=media_id, caption=txt, parse_mode="HTML", reply_markup=kb)
                    continue
                if m_type == "voice":
                    await update.effective_message.reply_voice(voice=media_id, caption=txt, parse_mode="HTML", reply_markup=kb)
                    continue
                if m_type == "video_note":
                    await update.effective_message.reply_video_note(video_note=media_id)
                    await update.effective_message.reply_text(txt, parse_mode="HTML", reply_markup=kb)
                    continue
                if m_type == "sticker":
                    await update.effective_message.reply_sticker(sticker=media_id)
                    await update.effective_message.reply_text(txt, parse_mode="HTML", reply_markup=kb)
                    continue
        except Exception:
            pass

        await update.effective_message.reply_text(txt, parse_mode="HTML", reply_markup=kb)

    await update.effective_message.reply_text("📊 Admin Menu", reply_markup=get_dynamic_admin_menu(user_id))


# ---------------------------------------------------------------------------
# Mandatory Channel Subscription Gate & Admin Controls
# ---------------------------------------------------------------------------

def get_mandatory_channels():
    row = settings_col.find_one({"setting_key": CHANNELS_SETTING_KEY})
    if not row:
        return []
    try:
        value = row.get("setting_value", "[]")
        channels = json.loads(value) if isinstance(value, str) else value
        return channels if isinstance(channels, list) else []
    except (TypeError, ValueError):
        log.exception("Invalid mandatory channel configuration")
        return []


def save_mandatory_channels(channels):
    settings_col.update_one(
        {"setting_key": CHANNELS_SETTING_KEY},
        {"$set": {"setting_value": json.dumps(channels, ensure_ascii=False)}},
        upsert=True,
    )


def user_requires_channel_verification(user_id: int) -> bool:
    """Only newly registered users explicitly marked for the first-time gate."""
    user_row = users_col.find_one({"user_id": user_id}, {"channel_gate_required": 1, "channel_verified": 1})
    return bool(user_row and user_row.get("channel_gate_required") and not user_row.get("channel_verified"))


async def check_channel_membership(bot, user_id: int):
    for channel in get_mandatory_channels():
        try:
            member = await bot.get_chat_member(chat_id=channel["chat_id"], user_id=user_id)
            if member.status in ("member", "administrator", "creator"):
                continue
            if member.status == "restricted" and getattr(member, "is_member", False):
                continue
            return False
        except Exception:
            log.warning("Could not verify user %s in channel %s", user_id, channel.get("chat_id"), exc_info=True)
            return False
    return True


async def send_channel_gate(target, context):
    channels = get_mandatory_channels()
    if not channels:
        return False
    rows = []
    for channel in channels:
        link = channel.get("invite_link") or channel.get("username_link")
        if link:
            rows.append([InlineKeyboardButton(f"📢 {channel.get('title') or 'Join Channel'}", url=link)])
    rows.append([InlineKeyboardButton("✅ Verify Membership", style="success", callback_data="channel_verify")])
    text = (
        "🔒 <b>Channel Subscription Required</b>\n\n"
        "বটের অন্যান্য ফিচার ব্যবহার করার আগে নিচের সবগুলো Channel-এ Join করুন।\n"
        "সবগুলোতে Join করার পর <b>Verify Membership</b> চাপুন।"
    )
    await target.reply_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))
    return True


async def channel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return await update.effective_message.reply_text("⛔ এই কমান্ডটি শুধুমাত্র Permanent Admin ব্যবহার করতে পারবেন।")
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Add Channel", callback_data="ch_add")],
        [InlineKeyboardButton("📋 Channel List / Remove", callback_data="ch_list")],
    ])
    return await update.effective_message.reply_text(
        "📢 <b>Mandatory Channel Manager</b>\n\nএখান থেকে User-দের জন্য বাধ্যতামূলক Channel যুক্ত বা Remove করতে পারবেন।",
        parse_mode="HTML",
        reply_markup=keyboard,
    )


async def handle_channel_admin_callback(q, context):
    uid = q.from_user.id
    data = q.data or ""

    if data == "channel_verify":
        if await check_channel_membership(context.bot, uid):
            users_col.update_one(
                {"user_id": uid},
                {"$set": {"channel_verified": True, "channel_gate_required": False, "channel_verified_at": get_bd_time()}},
            )
            await q.answer("✅ Membership verified!", show_alert=True)
            try:
                await q.message.delete()
            except Exception:
                pass
            min_amt, max_amt = get_min_max_limits()
            return await context.bot.send_message(
                chat_id=uid,
                text=_build_welcome_text(min_amt, max_amt),
                parse_mode="HTML",
                reply_markup=main_menu(),
            )
        await q.answer("❌ সবগুলো Channel-এ Join করে আবার Verify করুন।", show_alert=True)
        return await send_channel_gate(q.message, context)

    if uid != ADMIN_ID:
        return await q.answer("⛔ শুধু Permanent Admin এই কাজটি করতে পারবেন।", show_alert=True)

    if data == "ch_add":
        context.user_data["channel_admin_step"] = "awaiting_channel_id"
        await q.answer()
        return await q.message.reply_text(
            "➕ <b>Channel Add</b>\n\nপ্রথমে Channel-এর <code>@username</code> অথবা numeric ID (যেমন <code>-1001234567890</code>) পাঠান।\n\nবটকে Channel-এ Admin করতে হবে।",
            parse_mode="HTML",
        )

    if data == "ch_list":
        channels = get_mandatory_channels()
        await q.answer()
        if not channels:
            return await q.message.reply_text("এখনো কোনো Mandatory Channel যুক্ত করা হয়নি।")
        buttons = [
            [InlineKeyboardButton(f"🗑 {c.get('title') or c['chat_id']} — Remove", callback_data=f"ch_remove:{i}")]
            for i, c in enumerate(channels)
        ]
        buttons.append([InlineKeyboardButton("➕ Add Channel", callback_data="ch_add")])
        return await q.message.reply_text(
            "📋 <b>Mandatory Channels</b>\nনিচের Remove বাটন চাপলে Channel বাধ্যতামূলক তালিকা থেকে বাদ যাবে।",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(buttons),
        )

    if data.startswith("ch_remove:"):
        try:
            index = int(data.split(":", 1)[1])
            channels = get_mandatory_channels()
            removed = channels.pop(index)
            save_mandatory_channels(channels)
            await q.answer("Channel removed", show_alert=True)
            return await q.message.reply_text(f"✅ {removed.get('title') or removed['chat_id']} তালিকা থেকে Remove করা হয়েছে।")
        except (ValueError, IndexError):
            return await q.answer("Channel পাওয়া যায়নি। তালিকা আবার খুলুন।", show_alert=True)


async def process_channel_admin_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return False
    step = context.user_data.get("channel_admin_step")
    if not step:
        return False

    msg = update.effective_message
    value = (msg.text or "").strip()

    if step == "awaiting_channel_id":
        if not value or len(value) > 128:
            await msg.reply_text("❌ সঠিক @username অথবা Channel ID পাঠান।")
            return True
        try:
            chat = await context.bot.get_chat(value)
            bot_member = await context.bot.get_chat_member(chat.id, context.bot.id)
            if bot_member.status not in ("administrator", "creator"):
                await msg.reply_text("❌ বটকে এই Channel-এ Admin করুন, তারপর আবার Channel ID পাঠান।")
                return True
        except Exception:
            await msg.reply_text("❌ Channel পাওয়া যায়নি বা Bot-এর access নেই। সঠিক @username / ID পাঠান এবং Bot-কে Channel Admin করুন।")
            return True

        context.user_data["pending_channel"] = {
            "chat_id": chat.id,
            "title": chat.title or chat.username or str(chat.id),
            "username_link": f"https://t.me/{chat.username}" if chat.username else "",
        }
        context.user_data["channel_admin_step"] = "awaiting_channel_link"
        await msg.reply_text(
            f"✅ Channel পাওয়া গেছে: <b>{escape(chat.title or str(chat.id))}</b>\n\nএবার Join Link পাঠান। Public Channel হলে <code>https://t.me/username</code>, Private Channel হলে Invite Link পাঠান।",
            parse_mode="HTML",
        )
        return True

    if step == "awaiting_channel_link":
        if not re.match(r"^https?://t\.me/\S+$", value, re.IGNORECASE):
            await msg.reply_text("❌ সঠিক Telegram Join Link পাঠান (https://t.me/...)।")
            return True
        channel = context.user_data.pop("pending_channel", None)
        channels = get_mandatory_channels()
        if any(str(c.get("chat_id")) == str(channel["chat_id"]) for c in channels):
            context.user_data.pop("channel_admin_step", None)
            await msg.reply_text("এই Channel আগে থেকেই যুক্ত আছে।")
            return True
        channel["invite_link"] = value
        channels.append(channel)
        save_mandatory_channels(channels)
        context.user_data.pop("channel_admin_step", None)
        await msg.reply_text(
            f"✅ <b>{escape(channel['title'])}</b> সফলভাবে Mandatory Channel হিসেবে যুক্ত হয়েছে।",
            parse_mode="HTML",
        )
        return True

    return False


# ---------------------------------------------------------------------------
# Callback Query Handlers (Part 1 & Router)
# ---------------------------------------------------------------------------

async def _handle_callback_part1(update, context):
    q = update.callback_query
    data = q.data or ""
    uid = q.from_user.id
    admin_user = q.from_user

    is_public = any(data.startswith(act) for act in PUBLIC_CALLBACK_PREFIXES)
    if not is_public and not is_admin(uid):
        context.user_data["_callback_part1_handled"] = True
        return await q.answer("⛔ You are not authorized to access this section.", show_alert=True)

    # Saved payment numbers management
    if data == "my_payment_numbers":
        context.user_data["_callback_part1_handled"] = True
        await q.answer()
        context.user_data.pop("payment_numbers_ui", None)
        return await show_payment_numbers(q.message, uid, context=context)

    if data == "payment_numbers_close":
        context.user_data["_callback_part1_handled"] = True
        await q.answer()
        for key in ("payment_numbers_ui", "step", "payment_number_method"):
            context.user_data.pop(key, None)
        try:
            await q.message.delete()
        except Exception:
            await remove_markup(q)
        return

    if data == "payment_number_cancel":
        context.user_data["_callback_part1_handled"] = True
        await q.answer()
        for key in ("step", "payment_number_method", "payment_number_return"):
            context.user_data.pop(key, None)
        return await show_payment_numbers(q.message, uid, context=context, notice="পরিবর্তন বাতিল করা হয়েছে।")

    if data.startswith("payment_number_add_order:"):
        context.user_data["_callback_part1_handled"] = True
        parts = data.split(":")
        if len(parts) != 4:
            return await q.answer("❌ অনুরোধটি সঠিক নয়।", show_alert=True)
        _, action_type, method, action_id = parts
        if method not in PAYMENT_NUMBER_METHODS or action_type not in ("sell", "withdraw"):
            return await q.answer("❌ Payment method সঠিক নয়।", show_alert=True)

        context.user_data["step"] = "awaiting_payment_number"
        context.user_data["payment_number_method"] = method
        context.user_data["payment_number_return"] = {"type": action_type, "id": int(action_id)}
        context.user_data["payment_number_return_ui"] = {"chat_id": q.message.chat_id, "message_id": q.message.message_id}
        await q.answer()
        return await q.message.edit_text(
            f"• আপনার <b>{method}</b> Number টি দিন\n\nউদাহরণ: <code>01712345678</code>\nনম্বরটি সেভ হলে আবার Payment Method নির্বাচন করতে পারবেন।",
            parse_mode="HTML",
            reply_markup=ForceReply(selective=False, input_field_placeholder="মোবাইল নম্বর লিখুন..."),
        )

    if data.startswith("payment_number_edit:"):
        context.user_data["_callback_part1_handled"] = True
        method = data.split(":", 1)[1]
        if method not in PAYMENT_NUMBER_METHODS:
            return await q.answer("❌ Payment method সঠিক নয়।", show_alert=True)
        context.user_data["step"] = "awaiting_payment_number"
        context.user_data["payment_number_method"] = method
        await q.answer()
        current_number = get_saved_payment_number(uid, method)
        number_hint = f"বর্তমান নম্বর: <code>{escape(current_number)}</code>" if current_number else "উদাহরণ: <code>01712345678</code>"
        return await q.message.edit_text(
            f"📱 <b>{method}</b>-এর নম্বরটি পাঠান।\n\n"
            f"{number_hint}\n"
            "নম্বরটি আপনার প্রোফাইলে সেভ হবে এবং Sell ও Withdrawal—দুই ক্ষেত্রেই ব্যবহার হবে।",
            parse_mode="HTML",
            reply_markup=ForceReply(selective=False, input_field_placeholder="মোবাইল নম্বর লিখুন..."),
        )

    # Admin: request alternative payment details
    if (data.startswith("req_alt_") or data.startswith("req_alt:")) and is_admin(uid):
        context.user_data["_callback_part1_handled"] = True
        oid = None
        target_uid = None
        try:
            if data.startswith("req_alt:"):
                parts = data.split(":", 1)
                if len(parts) == 2 and parts[1].isdigit():
                    oid = int(parts[1])
            else:
                parts = data[len("req_alt_"):].split("_")
                if len(parts) == 2 and all(part.isdigit() for part in parts):
                    target_uid, oid = int(parts[0]), int(parts[1])
                elif len(parts) == 1 and parts[0].isdigit():
                    oid = int(parts[0])
            if not oid:
                source_text = q.message.caption or q.message.text or ""
                order_match = re.search(r"Order\s*#?([0-9]+)", source_text, re.IGNORECASE)
                user_match = re.search(r"User\s*ID:\s*([0-9]+)", source_text, re.IGNORECASE)
                if order_match:
                    oid = int(order_match.group(1))
                if user_match:
                    target_uid = int(user_match.group(1))
        except (TypeError, ValueError, AttributeError):
            oid = None

        if not oid:
            log.warning("Invalid Request New Payment Details callback from admin %s: %r", uid, data)
            return await q.answer("❌ Order ID পাওয়া যায়নি। নতুন Pending Payment মেসেজ থেকে আবার চেষ্টা করুন।", show_alert=True)

        row = orders_col.find_one({"id": oid})
        if not row or (target_uid is not None and int(row.get("user_id", 0)) != target_uid):
            return await q.answer("⚠️ সংশ্লিষ্ট Sell Order পাওয়া যায়নি।", show_alert=True)

        target_uid = int(row["user_id"])
        if row.get("status") not in ("approved_pending_payment", "approved_pending_payout"):
            return await q.answer("⚠️ এই অর্ডারের জন্য নতুন পেমেন্ট ডিটেইলস চাওয়া যাবে না।", show_alert=True)

        old_status = row.get("status")
        claim = orders_col.update_one(
            {"id": oid, "user_id": target_uid, "status": old_status},
            {"$set": {"status": "approved_pending_payout", "payout": "", "payout_number": "", "payment_details_re_requested_at": get_bd_time()}},
        )
        if claim.modified_count != 1:
            return await q.answer("⚠️ অর্ডারটির অবস্থা পরিবর্তিত হয়েছে। Dashboard Refresh করে আবার চেষ্টা করুন।", show_alert=True)

        try:
            await context.bot.send_message(
                chat_id=target_uid,
                text=(
                    f"📱 <b>New Payment Details Required</b>\n\n"
                    f"আপনার Sell Order <code>#{oid}</code>-এর পেমেন্ট ডিটেইলস পুনরায় প্রয়োজন।\n"
                    "নিচের বাটন থেকে নতুন Payment Method নির্বাচন করে প্রয়োজনীয় তথ্য দিন।"
                ),
                parse_mode="HTML",
                reply_markup=create_payout_menu("payout", oid, target_uid),
            )
        except Exception:
            orders_col.update_one(
                {"id": oid, "user_id": target_uid, "status": "approved_pending_payout"},
                {
                    "$set": {"status": old_status, "payout": row.get("payout", ""), "payout_number": row.get("payout_number", "")},
                    "$unset": {"payment_details_re_requested_at": ""},
                },
            )
            log.exception("Could not request new payment details for order %s", oid)
            return await q.answer("❌ ইউজারকে মেসেজ পাঠানো যায়নি। ইউজারকে আগে বট Start করতে বলুন।", show_alert=True)

        if row.get("bangla_qr_id"):
            qr_registry_col.update_one(
                {"qr_id": str(row["bangla_qr_id"])},
                {"$set": {"status": "approved_pending_payout", "updated_at": get_bd_time()}},
            )

        await q.answer("✅ ইউজারের কাছে নতুন Payment Details চাওয়া হয়েছে।", show_alert=True)
        try:
            await q.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return

    # Daily limit boost request & admin response
    if data.startswith("req_limit_boost:"):
        context.user_data["_callback_part1_handled"] = True
        try:
            _, requested_user_id, requested_amount = data.split(":", 2)
            requested_user_id = int(requested_user_id)
            requested_amount = Decimal(requested_amount)
            if requested_user_id != uid or not requested_amount.is_finite() or requested_amount <= 0:
                raise ValueError("Invalid limit request")
        except Exception:
            return await q.answer("❌ অনুরোধটি সঠিক নয়। আবার Sell USDT থেকে চেষ্টা করুন।", show_alert=True)

        current_limit = get_daily_limit()
        today_date = datetime.now(BD_TZ).strftime("%Y-%m-%d")
        today_orders = list(orders_col.find({"created_at": {"$regex": f"^{today_date}"}, "status": "paid", "type": {"$ne": "admin_add"}}))
        sold_today = sum(Decimal(str(o.get("amount", "0"))) for o in today_orders)
        remaining_now = max(current_limit - sold_today, Decimal("0"))
        user = q.from_user

        admin_notice = (
            f"📨 <b>Daily Sell Limit Increase Request</b>\n\n"
            f"👤 User: <b>{escape(user.full_name or 'N/A')}</b>\n"
            f"🏷️ Username: <b>@{escape(user.username or 'N/A')}</b>\n"
            f"🆔 User ID: <code>{uid}</code>\n"
            f"📅 আজকের Daily Limit: <b>{current_limit} USDT</b>\n"
            f"✅ আজ ইতিমধ্যে বিক্রি: <b>{sold_today} USDT</b>\n"
            f"📉 বর্তমানে বাকি: <b>{remaining_now} USDT</b>\n"
            f"💰 User-এর চাওয়া Sell Amount: <b>{requested_amount} USDT</b>\n\n"
            "অনুগ্রহ করে নিচে থেকে সিদ্ধান্ত নিন:"
        )
        limit_action_kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Receive this", style="success", callback_data=f"accept_limit:{uid}:{requested_amount}"),
            InlineKeyboardButton("❌ Reject Request", style="danger", callback_data=f"reject_limit:{uid}"),
        ]])
        try:
            await context.bot.send_message(chat_id=ADMIN_ID, text=admin_notice, parse_mode="HTML", reply_markup=limit_action_kb)
        except Exception:
            log.exception("Could not deliver daily limit increase request from user %s", uid)
            return await q.answer("❌ অ্যাডমিনের কাছে অনুরোধ পাঠানো যায়নি। কিছুক্ষণ পর আবার চেষ্টা করুন।", show_alert=True)

        try:
            await q.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await q.answer("✅ আপনার অনুরোধ অ্যাডমিনের কাছে পাঠানো হয়েছে।")
        try:
            await q.message.reply_text("✅ আপনার লিমিট বাড়ানোর অনুরোধ অ্যাডমিন বরাবর পাঠানো হয়েছে।")
        except Exception:
            pass
        return

    if data.startswith("accept_limit:") and is_admin(uid):
        context.user_data["_callback_part1_handled"] = True
        _, target_uid_str, req_amt_str = data.split(":")
        target_uid = int(target_uid_str)
        req_amt = Decimal(req_amt_str)
        today_date_str = datetime.now(BD_TZ).strftime("%Y-%m-%d")
        users_col.update_one(
            {"user_id": target_uid},
            {"$set": {f"allowed_extra_limit_{today_date_str}": str(req_amt)}},
            upsert=True,
        )
        try:
            await q.message.edit_text(f"{q.message.text}\n\n[Status: Accepted & Allowed {req_amt} USDT ✅]", reply_markup=None)
        except Exception:
            pass
        try:
            await context.bot.send_message(
                chat_id=target_uid,
                text=(
                    f"✅ <b>অ্যাডমিন আপনার লিমিটের অনুরোধটি গ্রহণ করেছেন!</b>\n\n"
                    f"আপনি এখন আপনার কাঙ্ক্ষিত <b>{req_amt} USDT</b> সেল করতে পারবেন। অনুগ্রহ করে আবার Sell USDT-তে গিয়ে প্রক্রিয়া সম্পন্ন করুন."
                ),
                parse_mode="HTML",
            )
        except Exception:
            pass
        return await q.answer(f"✅ User {target_uid} এর জন্য অতিরিক্ত {req_amt} USDT গ্রহণ করা হয়েছে.", show_alert=True)

    if data.startswith("reject_limit:") and is_admin(uid):
        context.user_data["_callback_part1_handled"] = True
        target_uid = int(data.split(":")[1])
        try:
            await q.message.edit_text(f"{q.message.text}\n\n[Status: Rejected ❌]", reply_markup=None)
        except Exception:
            pass
        try:
            await context.bot.send_message(
                chat_id=target_uid,
                text="❌ দুঃখিত, আপনার দৈনিক লিমিট বাড়ানোর অনুরোধটি অ্যাডমিন কর্তৃক বাতিল করা হয়েছে।",
                parse_mode="HTML",
            )
        except Exception:
            pass
        return await q.answer("❌ লিমিট রিকোয়েস্ট সফলভাবে রিজেক্ট করা হয়েছে.", show_alert=True)

    # Admin management & payout method toggles
    if data.startswith("toggle_admin:"):
        context.user_data["_callback_part1_handled"] = True
        if uid != ADMIN_ID:
            return await q.answer("❌ এই কাজটি শুধুমাত্র পার্মানেন্ট অ্যাডমিন করতে পারবেন!", show_alert=True)
        target_admin_id = int(data.split(":")[1])
        if target_admin_id == ADMIN_ID:
            return await q.answer("❌ পার্মানেন্ট অ্যাডমিনকে সাসপেন্ড করা যাবে না!", show_alert=True)
        admin_doc = admins_col.find_one({"admin_id": target_admin_id})
        if not admin_doc:
            return await q.answer("⚠️ অ্যাডমিনটি ডাটাবেজে পাওয়া যায়নি।", show_alert=True)

        new_status = "suspended" if admin_doc.get("status", "active") == "active" else "active"
        admins_col.update_one({"admin_id": target_admin_id}, {"$set": {"status": new_status}})
        status_msg = "সাসপেন্ড (Suspended)" if new_status == "suspended" else "সক্রিয় (Active)"
        await q.answer(f"✅ অ্যাডমিন ID {target_admin_id} সফলভাবে {status_msg} করা হয়েছে!", show_alert=True)

        admins_list = list(admins_col.find({"status": "active"}))
        admin_text = "👥 <b>Admin Management Dashboard</b>\n\nবর্তমান সক্রিয় সাব-অ্যাডমিনসমূহ:\n"
        kb_rows = []
        if not admins_list:
            admin_text += "<i>কোনো সক্রিয় সাব-অ্যাডমিন নেই।</i>"
        else:
            for ad in admins_list:
                admin_text += f"• ID: <code>{ad['admin_id']}</code>\n"
                kb_rows.append([
                    InlineKeyboardButton(f"👤 {ad['admin_id']}", callback_data="none"),
                    InlineKeyboardButton("🔴 Suspend", style="danger", callback_data=f"toggle_admin:{ad['admin_id']}"),
                ])
        kb_rows.append([InlineKeyboardButton("➕ Add Administrator", callback_data="add_admin_prompt")])
        kb_rows.append([InlineKeyboardButton("🔙 Back to Dashboard", callback_data="admin_back")])
        try:
            await q.message.edit_text(admin_text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb_rows))
        except Exception:
            pass
        return

    if data.startswith("toggle_method:"):
        context.user_data["_callback_part1_handled"] = True
        if uid != ADMIN_ID:
            return await q.answer("❌ এই কাজটি শুধুমাত্র পার্মানেন্ট অ্যাডমিন করতে পারবেন!", show_alert=True)
        method_name = data.split(":")[1]
        active_methods = get_active_payout_methods()
        if method_name in active_methods:
            active_methods.remove(method_name)
            status_text = "বন্ধ (Disabled)"
        else:
            active_methods.append(method_name)
            status_text = "সচল (Enabled)"
        settings_col.update_one(
            {"setting_key": "active_payout_methods"},
            {"$set": {"setting_value": json.dumps(active_methods)}},
            upsert=True,
        )
        await q.answer(f"✅ {method_name} সফলভাবে {status_text} করা হয়েছে!", show_alert=True)
        all_methods = ["bKash", "Nagad", "Rocket", "Upay", "Recharge", "Bangla QR"]
        kb_rows = [
            [InlineKeyboardButton(f"{'✅' if m in active_methods else '❌'} {m}", callback_data=f"toggle_method:{m}")]
            for m in all_methods
        ]
        kb_rows.append([InlineKeyboardButton("🔙 Back to Dashboard", callback_data="admin_back")])
        try:
            await q.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(kb_rows))
        except Exception:
            pass
        return

    if data == "admin_back":
        context.user_data["_callback_part1_handled"] = True
        await q.answer()
        try:
            await q.message.delete()
        except Exception:
            pass
        await context.bot.send_message(
            chat_id=uid,
            text="🔐 <b>Administrator Dashboard</b>",
            parse_mode="HTML",
            reply_markup=get_dynamic_admin_menu(uid),
        )
        return

    if data == "add_admin_prompt":
        context.user_data["_callback_part1_handled"] = True
        if uid != ADMIN_ID:
            return await q.answer("❌ এই কাজটি শুধুমাত্র পার্মানেন্ট অ্যাডমিন করতে পারবেন!", show_alert=True)
        await q.answer()
        context.user_data["step"] = "permanent_admin_add_id"
        await q.message.edit_text(
            "➕ <b>Add New Admin</b>\n\n🔸 নতুন অ্যাডমিনের সঠিক টেলিগ্রাম আইডি (Telegram User ID, যেমন: <code>123456789</code>) সংখ্যায় লিখে পাঠান...",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✕ Cancel", style="danger", callback_data="cancel")]]),
        )
        return

    # Support chat backup & ratings
    if data == "chat_backup_back":
        context.user_data["_callback_part1_handled"] = True
        await q.answer()
        try:
            await q.message.delete()
        except Exception:
            pass
        return

    if data.startswith("chat_backup:"):
        context.user_data["_callback_part1_handled"] = True
        ticket_id = data.split(":")[1]
        ticket = tickets_col.find_one({"ticket_id": ticket_id})
        if not ticket:
            return await q.answer("❌ কোনো চ্যাট হিস্ট্রি পাওয়া যায়নি।", show_alert=True)
        if not is_admin(uid) and ticket.get("user_id") != uid:
            return await q.answer("❌ আপনার এই চ্যাট দেখার অনুমতি নেই।", show_alert=True)
        chat_history = ticket.get("chat_history", [])
        if not chat_history:
            return await q.answer("⚠️ এই টিকিটে কোনো কথোকোপথন বা মেসেজ সংরক্ষিত নেই।", show_alert=True)

        await q.answer()
        history_txt = f"💬 <b>Chat Backup & History (Ticket: <code>{ticket_id}</code>)</b>\n\n"
        for item in chat_history:
            if item.startswith("user:"):
                history_txt += f"👤 <b>User:</b> {escape(item[5:].strip())}\n"
            elif item.startswith("admin:"):
                history_txt += f"🛡️ <b>Admin:</b> {escape(item[6:].strip())}\n"
            else:
                history_txt += f"▫️ {escape(item)}\n"
            history_txt += "───────────────────────────\n"
        if len(history_txt) > 4000:
            history_txt = history_txt[:3950] + "\n...[Truncated]"

        await q.message.reply_text(
            history_txt,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Go Back", callback_data="chat_backup_back")]]),
        )
        return

    if data.startswith("rate:"):
        context.user_data["_callback_part1_handled"] = True
        _, rating_str, oid_str = data.split(":")
        try:
            rating = int(rating_str)
            oid = int(oid_str)
        except (TypeError, ValueError):
            return await q.answer("❌ রেটিং তথ্য সঠিক নয়।", show_alert=True)

        if not orders_col.find_one({"id": oid, "user_id": uid, "status": "paid"}):
            return await q.answer("❌ এই অর্ডারের রেটিং দেওয়ার অনুমতি আপনার নেই।", show_alert=True)
        if not 1 <= rating <= 5:
            return await q.answer("❌ ১ থেকে ৫ স্টারের মধ্যে রেটিং দিন।", show_alert=True)

        try:
            reviews_col.insert_one({
                "user_id": uid,
                "order_id": oid,
                "rating": rating,
                "text": "User Star Rating",
                "timestamp": get_bd_time(),
            })
        except Exception:
            return await q.answer("আপনি এই অর্ডারে ইতোমধ্যে রেটিং দিয়েছেন।", show_alert=True)

        await q.answer("⭐ আপনার মূল্যবান রেটিংয়ের জন্য ধন্যবাদ!", show_alert=True)
        await remove_markup(q)
        try:
            if q.message.text:
                await q.message.edit_text(f"{q.message.text}\n\n[Rated: {rating} ⭐ Successfully ✅]", reply_markup=None)
        except Exception:
            pass
        return

    # Referral transfer & Wallet history / withdraw
    if data == "withdraw_refer_to_wallet":
        context.user_data["_callback_part1_handled"] = True
        u_data = users_col.find_one({"user_id": uid})
        if not u_data:
            return await q.answer("❌ ইউজার ডাটা পাওয়া যায়নি।", show_alert=True)
        ref_bonus = Decimal(str(u_data.get("referral_bonus_bdt", "0")).replace(",", ""))
        if ref_bonus <= 0:
            return await q.answer("❌ আপনার ওয়ালেটে স্থানান্তর করার মতো কোনো balance নেই।", show_alert=True)

        curr_wallet = Decimal(str(u_data.get("mini_wallet", "0")).replace(",", ""))
        new_wallet = curr_wallet + ref_bonus
        users_col.update_one(
            {"user_id": uid},
            {"$set": {"referral_bonus_bdt": "0", "mini_wallet": str(new_wallet), "withdraw_requested": False}},
        )
        await q.answer(f"✅ সফলভাবে ৳{money(ref_bonus)} আপনার ওয়ালেটে যোগ হয়েছে!", show_alert=True)
        try:
            await q.message.edit_text(
                f"🎉 <b>Referral Balance Transferred!</b>\n\n"
                f"সফলভাবে ৳<b>{money(ref_bonus)}</b> আপনার মূল 💳 <b>Wallet</b>-এ যুক্ত করা হয়েছে।\n"
                f"বর্তমান ওয়ালেট ব্যালেন্স: ৳<b>{money(new_wallet)}</b>",
                parse_mode="HTML",
                reply_markup=main_menu(),
            )
        except Exception:
            pass
        return

    if data == "user_wallet_history":
        context.user_data["_callback_part1_handled"] = True
        await q.answer()
        w_rows = list(withdraw_requests_col.find({"user_id": uid}).sort("id", -1).limit(20))
        o_rows = list(orders_col.find({"user_id": uid}).sort("id", -1).limit(20))

        combined_history = []
        for w in w_rows:
            combined_history.append({
                "line": f"• [Withdraw] ID: <code>#{w['id']}</code> | ৳{w['amount']} ({w['method']}) | {w['status']}",
                "time": w.get("created_at", ""),
            })
        for o in o_rows:
            st = o.get("status")
            payout_val = o.get("payout", "")
            if o.get("type") == "admin_add":
                combined_history.append({"line": f"• [Admin add] | ৳{o.get('total_bdt')} (wallet)", "time": o.get("created_at", "")})
            elif o.get("wallet_diff") and o.get("wallet_diff") != "+0":
                combined_history.append({
                    "line": f"• [Order Adjust] ID: <code>#{o['id']}</code> | ৳{o.get('wallet_diff')} ({o.get('network', 'USDT')}) | {st}",
                    "time": o.get("created_at", ""),
                })
            elif st == "paid":
                if "Auto Wallet" in payout_val:
                    payout_display = "Auto Wallet 3h timeout" if "3h timeout" in payout_val else "Auto Wallet"
                else:
                    payout_display = payout_val or o.get("network", "Wallet")
                combined_history.append({
                    "line": f"• [Order Paid] ID: <code>#{o['id']}</code> | ৳{o['total_bdt']} ({payout_display}) | paid",
                    "time": o.get("created_at", ""),
                })

        txt = "📜 <b>Wallet History (Last 20)</b>\n\n"
        if not combined_history:
            txt += "<i>কোনো লেনদেন হিস্ট্রি নেই।</i>\n"
        else:
            txt += "".join(f"{item['line']}\n" for item in combined_history[:20])

        await q.message.reply_text(txt, parse_mode="HTML", reply_markup=main_menu())
        return

    if data == "wallet_withdraw_menu":
        context.user_data["_callback_part1_handled"] = True
        await q.answer()
        u_data = users_col.find_one({"user_id": uid})
        wallet_bal = Decimal(str(u_data.get("mini_wallet", "0"))) if u_data else Decimal("0")
        if wallet_bal < Decimal("50"):
            return await q.answer("❌ আপনার ওয়ালেটে ন্যূনতম ৫০ টাকা থাকতে হবে উইথড্র করার জন্য।", show_alert=True)
        context.user_data["step"] = "awaiting_bdt_withdraw_amount"
        # Telegram does not allow ReplyKeyboardRemove and ForceReply on one message.
        await q.message.reply_text(
            "🏧 <b>Withdrawal Mode</b> — এখন Withdraw-এর তথ্য দিন।",
            parse_mode="HTML",
            reply_markup=ReplyKeyboardRemove(),
        )
        prompt = await q.message.reply_text(
            f"💸 <b>Wallet BDT Withdrawal</b>\n\n"
            f"• বর্তমান ওয়ালেট ব্যালেন্স: ৳<b>{money(wallet_bal)}</b>\n\n"
            "🔸 আপনি কত টাকা উইথড্র করতে চান তা সংখ্যায় লিখে পাঠান...",
            parse_mode="HTML",
            reply_markup=ForceReply(selective=False, input_field_placeholder="Withdrawal Amount লিখুন..."),
        )
        return

    if data.startswith("wpayout:"):
        context.user_data["_callback_part1_handled"] = True
        _, method, wid_str = data.split(":")
        wid = int(wid_str)
        if method not in get_active_payout_methods():
            return await q.answer("এই Payment Method বর্তমানে বন্ধ রয়েছে।", show_alert=True)
        raw_amt_str = context.user_data.get("withdraw_amount")
        if not raw_amt_str:
            return await q.answer("❌ সেশন মেয়াদোত্তীর্ণ হয়েছে। আবার চেষ্টা করুন।", show_alert=True)

        raw_amt = Decimal(raw_amt_str)
        fee = Decimal("0") if method.lower() == "recharge" else Decimal("5")
        net_amount_after_fee = max(raw_amt - fee, Decimal("0"))
        rounded_bdt, diff = round_to_nearest_ten(net_amount_after_fee)
        wallet_diff_str = f"+{diff}" if diff > 0 else "0"

        context.user_data.update({
            "withdraw_req_id": wid,
            "withdraw_method": method,
            "withdraw_final_amount": money(rounded_bdt),
            "withdraw_wallet_diff": wallet_diff_str,
        })
        await q.answer()
        await remove_markup(q)

        fee_display_val = f"-{money(fee)}৳" if method.lower() != "recharge" else "0৳"
        prompt_text = (
            f"🏧 <b>Withdraw ID:</b> <code>#{wid}</code>\n"
            f"🌐 <b>Method:</b> <b>{method}</b>\n"
            f"💰 <b>Requested:</b> ৳<code>{money(raw_amt)}</code>\n"
            f"Fee 5৳ : {fee_display_val}\n"
            f"💵 <b>You will get:</b> <b>৳{money(rounded_bdt)} BDT</b>\n"
            f"💳 <b>Wallet Adjustment:</b> <b>{wallet_diff_str} ৳</b>\n\n"
        )
        if method == "Recharge":
            context.user_data["step"] = "awaiting_withdraw_number"
            return await q.message.reply_text(prompt_text + "🔸 আপনার Recharge নম্বরটি দিন:", parse_mode="HTML", reply_markup=ForceReply(selective=False, input_field_placeholder="মোবাইল নম্বর লিখুন..."))
        if method == "Bangla QR":
            context.user_data["step"] = "awaiting_withdraw_number"
            return await q.message.reply_text(prompt_text + "🔸 আপনার Bangla QR-এর পরিষ্কার ছবি আপলোড করুন:", parse_mode="HTML")

        saved_number = get_saved_payment_number(uid, method)
        if not saved_number:
            context.user_data["step"] = "awaiting_payment_number"
            context.user_data["payment_number_method"] = method
            context.user_data["payment_number_return"] = {"type": "withdraw", "id": wid}
            return await q.message.reply_text(
                prompt_text + f"⚠️ আপনার <b>{method}</b> নম্বরটি প্রোফাইলে সেভ করা নেই।\nWithdraw সম্পন্ন করতে নিচের Add বাটনে চাপ দিয়ে নম্বরটি যুক্ত করুন:",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton(f"➕ Add {method}", callback_data=f"payment_number_add_order:withdraw:{method}:{wid}"),
                ]]),
            )
        return await submit_withdraw_request(q.from_user, context, wid, method, saved_number)

    if data.startswith("w_op:"):
        context.user_data["_callback_part1_handled"] = True
        _, operator, wid_str = data.split(":")
        wid = int(wid_str)
        updated_method = f"{context.user_data.get('withdraw_method', 'Recharge')} ({operator})"
        w_amount = context.user_data.get("withdraw_final_amount")
        w_wallet_diff = context.user_data.get("withdraw_wallet_diff", "+0")
        num_val = context.user_data.get("withdraw_number", "")

        diff_val = Decimal(str(w_wallet_diff).replace("+", "")) if w_wallet_diff != "0" else Decimal("0")
        requested_amount = Decimal(str(context.user_data.get("withdraw_amount", w_amount)).replace(",", ""))
        reserved_debit = requested_amount - diff_val

        if not w_amount or reserved_debit <= 0 or not change_wallet_balance(uid, -reserved_debit):
            return await q.answer("❌ পর্যাপ্ত Wallet balance নেই। Withdraw আবার শুরু করুন।", show_alert=True)

        try:
            withdraw_requests_col.insert_one({
                "id": wid,
                "user_id": uid,
                "username": q.from_user.username or "",
                "amount": w_amount,
                "requested_amount": str(requested_amount),
                "method": updated_method,
                "number": num_val,
                "wallet_diff": w_wallet_diff,
                "reserved_amount": str(reserved_debit),
                "balance_reserved": True,
                "status": "pending",
                "created_at": get_bd_time(),
            })
        except Exception:
            change_wallet_balance(uid, reserved_debit)
            log.exception("Failed to create Recharge withdraw request %s", wid)
            return await q.answer("❌ Withdraw request তৈরি করা যায়নি; balance ফেরত দেওয়া হয়েছে।", show_alert=True)

        await q.answer()
        await remove_markup(q)
        wallet_diff_info = f" | Wallet: {w_wallet_diff}৳" if w_wallet_diff != "+0" else ""
        admin_w_msg = (
            f"🏧 <b>Wallet Withdraw Request <code>#{wid}</code>!</b>\n\n"
            f"👤 User ID: <code>{uid}</code>\n"
            f"🏷️ Username: <b>@{escape(q.from_user.username or 'N/A')}</b>\n"
            f"💰 Amount: ৳<b>{w_amount} BDT</b>{wallet_diff_info}\n"
            f"🌐 Method: <b>{updated_method}</b>\n"
            f"📱 Number: <code>{escape(num_val)}</code>\n"
            f"📌 Status: <code>pending</code>\n"
            f"⏱️ Time: <i>{get_bd_time()}</i>"
        )
        try:
            await context.bot.send_message(
                ADMIN_ID,
                admin_w_msg,
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Paid", style="success", callback_data=f"w_paid:{wid}"),
                    InlineKeyboardButton("❌ Reject Request", style="danger", callback_data=f"w_reject:{wid}"),
                ]]),
            )
            await context.bot.send_message(ADMIN_ID, "📊 Admin menu refreshed 🔄.", reply_markup=get_dynamic_admin_menu(ADMIN_ID))
        except Exception:
            pass

        context.user_data.clear()
        return await q.message.reply_photo(
            photo=PHOTO_WITHDRAW_SUBMITTED,
            caption=(
                f"🏧 Withdraw ID: <code>#{wid}</code>\n"
                f"💳 Payout : <b>{updated_method}</b> (<code>{escape(num_val)}</code>)\n\n"
                "✅ Successfully submitted.\n"
                "⏳ Waiting for admin's Payment...\n"
                "🔸দয়া করে কিছুক্ষণ অপেক্ষা করুন 🙏"
            ),
            parse_mode="HTML",
            reply_markup=main_menu(),
        )

    if data.startswith("w_paid:"):
        context.user_data["_callback_part1_handled"] = True
        if not is_admin(uid):
            return await q.answer("⛔ You are not authorized to access this section.", show_alert=True)
        wid = int(data.split(":")[1])
        w_row = withdraw_requests_col.find_one({"id": wid})
        if not w_row:
            return await q.answer("⚠️ উইথড্র রিকোয়েস্টটি পাওয়া যায়নি!", show_alert=True)
        if w_row["status"] != "pending":
            await q.answer("⚠️ রিকোয়েস্টটি ইতিমধ্যে প্রসেস বা পেইড করা হয়েছে!", show_alert=True)
            await _append_paid_status_to_message(q.message, "[Status: Already Paid ✅]")
            return

        await q.answer()
        # Legacy requests created before balance reservation need their debit
        # applied before marking Paid. New requests already reserve funds.
        legacy_debit = Decimal("0")
        if not w_row.get("balance_reserved"):
            req_amt = Decimal(str(w_row.get("requested_amount", w_row["amount"])).replace(",", ""))
            diff_str = str(w_row.get("wallet_diff", "+0"))
            diff_val = Decimal(diff_str.replace("+", "")) if diff_str != "0" else Decimal("0")
            legacy_debit = req_amt - diff_val
            if legacy_debit > 0 and not change_wallet_balance(w_row["user_id"], -legacy_debit):
                return await q.message.reply_text(
                    "⚠️ Wallet balance পর্যাপ্ত নয়; Withdrawal Paid করা হয়নি। Admin-কে database check করতে হবে।",
                    reply_markup=get_dynamic_admin_menu(uid),
                )

        paid_ok = await process_successful_paid(wid, context, admin_user=admin_user)
        if not paid_ok:
            if legacy_debit > 0:
                change_wallet_balance(w_row["user_id"], legacy_debit)
            return await q.message.reply_text(
                "⚠️ Withdrawal Status পরিবর্তন করা যায়নি। প্রয়োজনে Wallet debit ফেরত দেওয়া হয়েছে।",
                reply_markup=get_dynamic_admin_menu(uid),
            )
        await _append_paid_status_to_message(q.message, "[Status: Paid ✅]")
        return await q.message.reply_text(
            f"Withdraw <code>#{wid}</code> marked as Paid.",
            parse_mode="HTML",
            reply_markup=get_dynamic_admin_menu(uid),
        )

    if data.startswith("w_reject:"):
        context.user_data["_callback_part1_handled"] = True
        if not is_admin(uid):
            return await q.answer("⛔ You are not authorized to access this section.", show_alert=True)
        wid = int(data.split(":")[1])
        context.user_data["reject_target_id"] = wid
        context.user_data["reject_type"] = "withdraw"
        context.user_data["step"] = "awaiting_reject_reason"
        await q.answer()
        await remove_markup(q)
        return await q.message.reply_text(
            f"❌ <b>Withdraw Reject Reason Required</b>\n\n🔸 অনুগ্রহ করে উইথড্র <code>#{wid}</code> রিজেক্ট করার কারণটি লিখে পাঠান:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✕ Cancel", style="danger", callback_data="cancel")]]),
        )

    # General cancel & Sell flow callbacks
    if data == "cancel":
        context.user_data["_callback_part1_handled"] = True
        await q.answer()
        pending_payment_action = context.user_data.get("payment_number_return") or {}
        if pending_payment_action.get("type") == "sell":
            pending_oid = int(pending_payment_action.get("id"))
            pending_order = orders_col.find_one({"id": pending_oid, "user_id": uid, "status": "approved_pending_payout"})
            if pending_order:
                credited_diff = Decimal(str(pending_order.get("wallet_diff", "0")).replace("+", ""))
                if credited_diff > 0:
                    change_wallet_balance(uid, -credited_diff)
                orders_col.update_one(
                    {"id": pending_oid, "user_id": uid, "status": "approved_pending_payout"},
                    {"$set": {"payout": "", "wallet_diff": "0"}, "$unset": {"bdt": "", "total_bdt": "", "payout_selected_at": ""}},
                )
        try:
            await q.message.delete()
        except Exception:
            pass
        context.user_data.clear()
        menu = get_dynamic_admin_menu(uid) if is_admin(uid) else main_menu()
        await q.message.reply_text("🚫 <b>Operation Cancelled.</b>", parse_mode="HTML", reply_markup=menu)
        return

    if data.startswith("net:"):
        context.user_data["_callback_part1_handled"] = True
        net = data[4:]
        supported_networks = ("Bybit Pay", "BEP-20", "Plasma")
        if net not in supported_networks:
            return await q.answer("❌ Payment network সঠিক নয়।", show_alert=True)

        info = RECEIVING_ADDRESSES.get(net)
        if net in ("BEP-20", "Plasma"):
            info = (info or "").strip()
            if not re.fullmatch(r"0x[a-fA-F0-9]{40}", info):
                return await q.answer(
                    f"⚠️ {net} receiving address Environment-এ সঠিকভাবে সেট করা নেই। Admin-এর সাথে যোগাযোগ করুন।",
                    show_alert=True,
                )
        elif not info:
            return await q.answer(
                f"⚠️ {escape(net)} payment details Config-এ পাওয়া যায়নি। Admin-এর সাথে যোগাযোগ করুন।",
                show_alert=True,
            )

        await q.answer()
        context.user_data.update({"network": net, "address": info, "step": "await_done"})
        amt = context.user_data.get("amount", "0")
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✓ Done", style="success", callback_data="done")],
            [InlineKeyboardButton("✕ Cancel", style="danger", callback_data="cancel")],
        ])

        if net == "Bybit Pay":
            if not BYBIT_PAY_LINKS:
                await q.message.reply_text("⚠️ Bybit Pay Payment Link এখনো Config-এ যোগ করা হয়নি। অনুগ্রহ করে Admin-এর সাথে যোগাযোগ করুন।")
                return
            bybit_payment_link = random.choice(BYBIT_PAY_LINKS)
            safe_payment_link = escape(bybit_payment_link, quote=True)
            cap = (
                f"<b>🚀 ⒹⓇ Bybit Pay</b>\n\n"
                f"<b>Amount to Pay :</b> {amt} USDT\n"
                f"<b>Method :</b> Bybit Pay\n"
                f"<b>Bybit UID:</b> <code>531760392</code>\n"
                f'<b>Payment Link :</b> <a href="{safe_payment_link}">{escape(bybit_payment_link)}</a>\n\n'
                f"📲 <b>কীভাবে পাঠাবেন :</b>\n"
                f"১. <b>Payment Link</b>-এ ক্লিক করে open করুন,\n"
                f"২. ছবিতে দেওয়া UID মিলিয়ে নিন\n"
                f"৩. Amount <b>{amt} USDT</b> Confirm করে পাঠিয়ে দিন\n\n"
                f"⚠️ <b>সতর্কতা :</b>\n"
                f"• Bybit Pay-তে 1$ এর নিচে Send/Pay হয় না।\n"
                f"• Exact Amount পাঠাবেন। Amount কম/বেশি হলে Auto Approval হবে না; Admin যাচাই করবেন।\n\n"
                f"পাঠানো শেষ হলে নিচে ✅ Done বাটনে ক্লিক করুন..."
            )
        elif net == "Plasma":
            cap = (
                f"<b>🔵 ⒹⓇ Plasma Network</b>\n\n"
                f"<b>Amount to Pay :</b> <code>{amt} USDT0</code>\n"
                f"<b>Network :</b> <b>Plasma Mainnet</b> (Chain ID: 9745)\n\n"
                f"<b>Address (Plasma):</b>\n<blockquote>👉 <code>{escape(str(info))}</code></blockquote>\n\n"
                f"📲 <b>কীভাবে পাঠাবেন :</b>\n"
                f"১. Address Copy করুন\n"
                f"২. Exchange/Wallet থেকে USDT0 নির্বাচন করুন\n"
                f"৩. Network হিসেবে <b>Plasma</b> নির্বাচন করুন\n"
                f"৪. Exact Amount <b>{amt} USDT0</b> পাঠান\n\n"
                f"⚠️ <b>Note :</b> ভুল Network বা অন্য Token পাঠাবেন না।\n"
                f"Amount কম/বেশি হলে Bot স্বয়ংক্রিয়ভাবে Reject করে কারণ জানাবে।\n"
                f"পাঠানো শেষ হলে নিচে ✅ Done চাপুন..."
            )
        else:
            cap = (
                f"<b>🌐 ⒹⓇ BEP-20 Network</b>\n\n"
                f"<b>Amount to Pay :</b> <code>{amt} USDT</code>\n"
                f"<b>Network :</b> <b>BSC (BEP-20)</b>\n\n"
                f"<b>Address (BEP-20):</b>\n<blockquote>👉       <code>{escape(str(info))}</code></blockquote>\n\n"
                f"📲 <b>কীভাবে পাঠাবেন :</b>\n"
                f"১. Address এর উপর হালকা চাপ দিয়ে Copy করুন\n"
                f"২. Wallet/Exchange এর Send/withdraw Option এ যান\n"
                f"৩. USDT select করুন\n"
                f"৪. Network <b>BSC(BEP-20)</b> Select করুন ও এই Address paste করুন\n"
                f"৫. Amount <b>{amt} USDT</b> নিশ্চিত করুন ও পাঠিয়ে দিন\n\n"
                f"⚠️ <b>Note :</b>\n"
                f"• Network fee সম্পূর্ণ আপনাকে বহন করতে হবে\n"
                f"• Exact Amount পাঠাবেন। Amount কম/বেশি হলে Bot স্বয়ংক্রিয়ভাবে Reject করে কারণ জানাবে।\n"
                f"• Exchange থেকে পাঠালে Minimum 5$ লাগে\n"
                f"• Wallet (Trust/Metamask/Others) থেকে যেকোনো Amount পাঠানো যায়।\n\n"
                f"পাঠানো শেষ হলে নিচে ✅ Done এ ক্লিক করুন..."
            )

        if net == "Bybit Pay" and (str(info).startswith("http") or len(str(info)) > 30):
            if q.message.photo:
                payment_msg = await q.message.edit_media(media=InputMediaPhoto(media=info, caption=cap, parse_mode="HTML"), reply_markup=kb)
            else:
                await q.message.delete()
                payment_msg = await q.message.reply_photo(photo=info, caption=cap, parse_mode="HTML", reply_markup=kb)
        elif q.message.photo:
            await q.message.delete()
            payment_msg = await q.message.reply_text(cap, parse_mode="HTML", reply_markup=kb)
        else:
            payment_msg = await q.message.edit_text(cap, parse_mode="HTML", reply_markup=kb)

        context.user_data["active_payment_info"] = {"chat_id": payment_msg.chat_id, "message_id": payment_msg.message_id}
        return

    if data in ("done", "cancel_qr_action"):
        context.user_data["_callback_part1_handled"] = True
        await q.answer()
        if data == "cancel_qr_action":
            context.user_data.pop("active_payment_info", None)
            try:
                await q.message.delete()
            except Exception:
                pass
            context.user_data.clear()
            return await q.message.reply_text("🚫 <b>পেমেন্ট বাতিল করা হয়েছে।</b>", parse_mode="HTML", reply_markup=main_menu())

        if context.user_data.get("step") == "await_done":
            context.user_data.pop("active_payment_info", None)
            try:
                await q.message.delete()
            except Exception:
                pass
            selected_network = context.user_data.get("network")
            context.user_data["step"] = "txid"
            if selected_network in ("BEP-20", "Plasma"):
                network_label = "BEP-20" if selected_network == "BEP-20" else "Plasma"
                prompt = (
                    f"🔐 <b>Payment Proof Submission — {network_label}</b>\n\n"
                    "শুধু আপনার <b>Transaction ID / Tx Hash</b> Text হিসেবে পাঠান।\n\n"
                    "⚠️ কোনো ছবি, Screenshot বা Document গ্রহণ করা হবে না।"
                )
            else:
                prompt = (
                    "🔐 <b>Payment Proof Submission</b>\n\n"
                    "শুধু আপনার <b>Bybit Pay Order ID</b> Text হিসেবে পাঠান।\n\n"
                    "⚠️ কোনো ছবি, Screenshot বা Document গ্রহণ করা হবে না।"
                )
            proof_prompt = await q.message.reply_text(
                prompt,
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✕ Cancel", style="danger", callback_data="cancel")]]),
            )
            context.user_data["proof_prompt_chat_id"] = proof_prompt.chat_id
            context.user_data["proof_prompt_message_id"] = proof_prompt.message_id
        return

    if data.startswith("payout:"):
        context.user_data["_callback_part1_handled"] = True
        _, method, oid_str = data.split(":")
        oid = int(oid_str)
        if method not in get_active_payout_methods():
            return await q.answer("এই Payment Method বর্তমানে বন্ধ রয়েছে।", show_alert=True)

        row = orders_col.find_one({"id": oid})
        if not row or row["user_id"] != uid or row["status"] != "approved_pending_payout":
            return

        amt_dec = Decimal(str(row["amount"]))
        rate = Decimal(str(row.get("rate") or calculate_payout(amt_dec, method)[1]))
        raw_at_locked_rate = (amt_dec * rate).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        fee = Decimal("0") if method.lower() == "recharge" else Decimal("5")
        net_amount_after_fee = max(raw_at_locked_rate - fee, Decimal("0"))
        used_bonus = Decimal(str(row["ref_bonus_used"]).replace(",", ""))
        rounded_bdt, diff = round_to_nearest_ten(net_amount_after_fee + used_bonus)
        wallet_diff_str = f"+{diff}" if diff > 0 else "0"

        updated = orders_col.update_one(
            {"id": oid, "user_id": uid, "status": "approved_pending_payout", "payout": {"$in": ["", None]}},
            {
                "$set": {
                    "payout": method,
                    "bdt": money(net_amount_after_fee),
                    "total_bdt": money(rounded_bdt),
                    "wallet_diff": wallet_diff_str,
                    "payout_selected_at": get_bd_time(),
                }
            },
        )
        if updated.modified_count != 1:
            return await q.answer("এই অর্ডারের payout method ইতোমধ্যে নির্বাচন করা হয়েছে।", show_alert=True)

        if diff > 0 and not change_wallet_balance(uid, diff):
            orders_col.update_one(
                {"id": oid, "status": "approved_pending_payout", "payout": method},
                {"$set": {"payout": "", "bdt": row.get("bdt", "0"), "total_bdt": row.get("total_bdt", "0"), "wallet_diff": "0"}},
            )
            return await q.answer("ওয়ালেট আপডেট করা যায়নি। আবার চেষ্টা করুন।", show_alert=True)

        context.user_data.update({"payout_order_id": oid, "payout": method})
        await q.answer()
        await remove_markup(q)
        updated_row = orders_col.find_one({"id": oid})
        prompt_text = (
            f"📦 Order ID <code>#{oid}</code>\n"
            f"🌐 Method: <b>{method}</b>\n"
            f"💰 Amount: <code>{updated_row.get('amount', '0')}$</code>\n"
            f"💵 You receive: <b>{updated_row.get('total_bdt', '0')} BDT</b>\n"
            f"💳 Wallet adjustment: <b>{updated_row.get('wallet_diff', '0')}৳</b>\n\n"
        )
        if method == "Recharge":
            context.user_data["step"] = "recharge_number"
            return await q.message.reply_text(prompt_text + "👉 আপনার Recharge নম্বর দিন:", parse_mode="HTML")
        if method == "Bangla QR":
            context.user_data["step"] = "bangla_qr_photo"
            return await q.message.reply_text(prompt_text + "👉 আপনার Bangla QR-এর পরিষ্কার ছবি আপলোড করুন:", parse_mode="HTML")

        saved_number = get_saved_payment_number(uid, method)
        if not saved_number:
            context.user_data["step"] = "awaiting_payment_number"
            context.user_data["payment_number_method"] = method
            context.user_data["payment_number_return"] = {"type": "sell", "id": oid}
            return await q.message.reply_text(
                prompt_text + f"• আপনার <b>{method}</b> Number টি দিন\n\nউদাহরণ: <code>01712345678</code>\nনম্বরটি সেভ হলে আবার Payment Method নির্বাচন করতে পারবেন।",
                parse_mode="HTML",
                reply_markup=None,
            )
        return await submit_sell_payout_number(oid, saved_number, uid, context)


def track_user_inline_message(context: ContextTypes.DEFAULT_TYPE, message):
    """Track user-facing inline keyboards for cleanup on the next navigation action."""
    if not message:
        return
    tracked = context.user_data.setdefault("tracked_user_inline_messages", [])
    item = {"chat_id": message.chat_id, "message_id": message.message_id}
    if item not in tracked:
        tracked.append(item)
    context.user_data["tracked_user_inline_messages"] = tracked[-50:]


async def hide_active_inline_keyboard(context: ContextTypes.DEFAULT_TYPE, chat_id: int | None = None):
    """Hide all tracked inline keyboards while preserving their messages."""
    tracked = list(context.user_data.get("tracked_user_inline_messages", []))
    active = context.user_data.get("active_inline_message")
    if active and active not in tracked:
        tracked.append(active)
    for item in tracked:
        if chat_id is not None and item.get("chat_id") != chat_id:
            continue
        try:
            await context.bot.edit_message_reply_markup(
                chat_id=item["chat_id"], message_id=item["message_id"], reply_markup=None
            )
        except Exception:
            pass
    if chat_id is None:
        context.user_data.pop("tracked_user_inline_messages", None)
        context.user_data.pop("active_inline_message", None)
    else:
        remaining = [x for x in tracked if x.get("chat_id") != chat_id]
        if remaining:
            context.user_data["tracked_user_inline_messages"] = remaining
        else:
            context.user_data.pop("tracked_user_inline_messages", None)
        if active and active.get("chat_id") == chat_id:
            context.user_data.pop("active_inline_message", None)


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    callback_data = (update.callback_query.data or "") if update.callback_query else ""
    if update.callback_query and update.callback_query.message:
        # Any inline-button interaction invalidates all previously shown inline menus.
        await hide_active_inline_keyboard(
            context, update.callback_query.message.chat_id
        )
        try:
            await update.callback_query.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
    if callback_data == "channel_verify" or callback_data.startswith("ch_"):
        return await handle_channel_admin_callback(update.callback_query, context)

    if not is_admin(update.effective_user.id) and get_mandatory_channels():
        if not await check_channel_membership(context.bot, update.effective_user.id):
            await update.callback_query.answer("প্রথমে সব বাধ্যতামূলক Channel-এ Join করুন।", show_alert=True)
            return await send_channel_gate(update.callback_query.message, context)

    if callback_data not in ("done", "cancel", "cancel_qr_action"):
        await delete_active_payment_info(context, update.effective_user.id)

    context.user_data["_callback_part1_handled"] = False
    result = await _handle_callback_part1(update, context)
    if context.user_data.pop("_callback_part1_handled", False):
        return result

    from handlers_part2 import _handle_callback_part2

    return await _handle_callback_part2(update, context)


# Import remaining handlers & helpers defined in handlers_part2
from handlers_part2 import *  # noqa: E402, F401, F403
