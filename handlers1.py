"""Primary handlers for ⒹⓇ sell bot.

Contains Flask health check, QR registry helpers, payment completion & referral
commission logic, background wallet transfer worker, user/admin commands,
mandatory channel gate, and part-1 callback query routing.
"""

import asyncio
import hashlib
import hmac
import time
import json
import logging
import os
import random
import secrets
import string
import re
from datetime import datetime, timedelta, timezone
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
    ReplyKeyboardRemove,
    ForceReply,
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
    ADMIN_PIN_HASH,
    ADMIN_PIN_SALT,
    ADMIN_USERNAME,
    BOT_TOKEN,
    BOT_USERNAME,
    CHANNEL_ID,
    CHANNEL_INVITE_LINK,
    FAQ_HOW_TO_SELL_LINK,
    FAQ_GMAIL_FARM_LINK,
    FAQ_PAYMENT_PROOF_LINK,
    PHOTO_ACTIVE_PAYOUT,
    PHOTO_AUTO_APPROVED,
    PHOTO_MY_PROFILE,
    PHOTO_NUMBER_SUBMITTED,
    PHOTO_PAYMENT_SENT_SUCCESSFULLY,
    PHOTO_REJECTED,
    PHOTO_NUMBER_SUBMITTED,
    PHOTO_SUPPORT,
    PHOTO_RATES,
    PHOTO_REFER,
    PHOTO_SELL_AMOUNT,
    PHOTO_WALLET,
    PHOTO_WITHDRAWAL_SENT_SUCCESSFULLY,
    PHOTO_WITHDRAWAL_NUMBER_SUBMITTED,
    PRIVACY_POLICY_URL,
    RECEIVING_ADDRESSES,
)
from database import (
    admins_col,
    audit_logs_col,
    admin_logs_col,
    approved_bep20_hashes_col,
    admin_security_col,
    payment_proofs_col,
    orders_col,
    qr_registry_col,
    reviews_col,
    settings_col,
    users_col,
    withdraw_requests_col,
    financial_outbox_col,
    mongo_client,
    invalidate_cached_setting,
)
from utils import (
    BD_TZ,
    admin_menu_with_counts,
    calculate_payout,
    change_wallet_balance,
    apply_wallet_delta_in_session,
    reserve_wallet_and_create_withdrawal,
    reject_withdrawal_and_refund,
    transfer_referral_bonus_to_wallet,
    admin_credit_wallet_and_record_order,
    complete_paid_transition,
    select_order_payout_atomic,
    cancel_order_payout_atomic,
    create_operator_menu,
    create_payout_menu,
    generate_unique_order_id,
    generate_order_id,
    generate_qr_id,
    generate_proof_id,
    generate_withdrawal_id,
    order_public_id,
    withdrawal_public_id,
    register_transaction_log,
    get_active_payout_methods,
    get_bd_time,
    get_daily_limit,
    get_min_max_limits,
    get_rate_tiers,
    format_rate_tiers,
    parse_rate_tiers,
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


def clear_user_state(context):
    """Clear an in-progress flow without losing the selected panel."""
    panel = context.user_data.get("active_panel")
    context.user_data.clear()
    if panel in ("admin", "user"):
        context.user_data["active_panel"] = panel



# ---------------------------------------------------------------------------
# Constants & Shared Formatting Helpers
# ---------------------------------------------------------------------------

CHANNELS_SETTING_KEY = "mandatory_channels"
PHOTO_FILE_ID_PATTERN = re.compile(r"Photo \[File ID: ([A-Za-z0-9_-]+)\]")
QR_ID_PATTERN = re.compile(r"(?:\d{4}|\d{10}|\d{4}[A-Z]{2}\d{4})", re.IGNORECASE)

PUBLIC_CALLBACK_PREFIXES = (
    "net:",
    "payout:",
    "op:",
    "done",
    "cancel",
    "withdraw_refer_to_wallet",
    "close_faq",
    "notify_admin:",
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
    "pending_verification": "Verification Running 🔄",
    "approved_pending_payout": "Pending Payout Method ⏳",
    "approved_pending_payment": "Pending Payment 💸",
    "paid": "Completed ✅",
    "rejected": "Rejected ❌",
    "permanently_rejected": "Permanently Rejected ❌",
}

def _extract_photo_file_id(raw_value: str) -> str | None:
    """Extract Telegram photo file_id from a `Photo [File ID: ...]` string."""
    match = PHOTO_FILE_ID_PATTERN.search(str(raw_value or ""))
    return match.group(1) if match else None


def _build_welcome_text(min_amt, max_amt) -> str:
    """Return the main welcome message shown on /start and after channel verification."""
    return (
        f"🎉 <b>Welcome to ⒹⓇ sell bot 🇧🇩</b>\n\n"
        "👋 <b>আমাদের প্ল্যাটফর্মে আপনাকে স্বাগতম!</b>\n"
        "💎 সহজে ও নিরাপদে USDT বিক্রি করুন এবং BDT গ্রহণ করুন।\n\n"
        "💰 <b>Transaction Limits</b>\n"
        f"🔹 Minimum: <code>{min_amt} USDT</code>\n"
        f"🔹 Maximum: <code>{max_amt} USDT</code>\n\n"
        "💳 <b>Payment Fees</b>\n"
        "🔹 Recharge ব্যতীত অন্যান্য পেমেন্ট মেথডে "
        "<b>Fee 5৳</b> (Send money fee)।\n\n"
        "🔐 <b>Security & Verification</b>\n"
        "🔹 BEP-20, Polygon ও Plasma Network supported.\n"
        "🔹 Round Figure Amount হিসাবের কারণে "
        "<b>1৳</b> পার্থক্য হতে পারে।\n\n"
        "🆘 পেমেন্ট-সংক্রান্ত সহায়তার জন্য "
        "<b>'📞 Support'</b> অপশনটি ব্যবহার করুন।\n\n"
        "🔰 <b>ⒹⓇ sell bot</b>\n"
        "Fast • Secure • Reliable"
    )


def _get_referral_percentages() -> tuple[Decimal, Decimal]:
    """Load first-sale and lifetime referral commission percentages from settings."""
    ref_percent, lifetime_ref_percent = Decimal("0.025"), Decimal("0.0025")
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
    return "ⒹⓇ sell bot is running successfully."


def run_flask():
    port = int(os.environ.get("PORT", 10000))
    app_flask.run(host="0.0.0.0", port=port, use_reloader=False)


def get_admin_counts():
    pending_orders = orders_col.count_documents({"status": "pending_verification", "network": {"$nin": ["BEP-20", "Polygon", "Plasma"]}})
    pending_payments = orders_col.count_documents({"status": "approved_pending_payment"})
    pending_withdraws = withdraw_requests_col.count_documents({"status": "pending"})
    return pending_orders, pending_payments, pending_withdraws


def get_dynamic_admin_menu(user_id):
    po, pp, pw = get_admin_counts()
    return admin_menu_with_counts(user_id, po, pp, pw)


async def delete_active_inline_message(context, user_id: int):
    """Remove the last tracked sell/network inline keyboard before a new flow."""
    ui = context.user_data.pop("active_network_menu", None)
    if not ui:
        return
    try:
        await context.bot.delete_message(chat_id=ui["chat_id"], message_id=ui["message_id"])
    except Exception:
        try:
            await context.bot.edit_message_reply_markup(
                chat_id=ui["chat_id"], message_id=ui["message_id"], reply_markup=None
            )
        except Exception:
            pass


async def delete_active_payment_info(context, user_id: int):
    """Delete the user's currently displayed Binance/Bybit/BEP-20 payment info."""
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
    """Reserve a unique ID using the 4-digit + 2-letter + 4-digit format."""
    for _ in range(500):
        qr_id = generate_qr_id()
        try:
            qr_registry_col.insert_one({"qr_id": qr_id, "created_at": get_bd_time()})
            return qr_id
        except DuplicateKeyError:
            continue
    raise RuntimeError("Could not allocate a unique Bangla QR ID.")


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
                f"🌟 <b>Order ID <code>#{order_public_id(orders_col.find_one({"id": order_id}) or {"id": order_id})}</code> has been completed!</b>\n\n"
                "আপনার অভিজ্ঞতা কেমন ছিল?\n• নিচে ১–৫ স্টার দিয়ে আমাদের সার্ভিসটি রেট করুন।"
            ),
            parse_mode="HTML",
            reply_markup=kb,
        )
    except Exception:
        pass




def _process_auto_wallet_transfer_batch():
    """Run synchronous MongoDB/wallet work off the asyncio event loop."""
    now = datetime.now(BD_TZ)
    notifications = []
    recovery_cutoff = datetime.now(timezone.utc) - timedelta(minutes=15)
    pending_payout_orders = list(orders_col.find({"$or": [
        {"status": "approved_pending_payout"},
        {"status": "auto_wallet_processing", "$or": [
            {"processing_started_at": {"$lt": recovery_cutoff}},
            {"processing_started_at": {"$exists": False}},
        ]},
    ]}))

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

        if row.get("status") == "auto_wallet_processing":
            claimed = orders_col.update_one(
                {"id": oid, "status": "auto_wallet_processing", "$or": [
                    {"processing_started_at": {"$lt": recovery_cutoff}},
                    {"processing_started_at": {"$exists": False}},
                ]},
                {"$set": {"processing_started_at": datetime.now(timezone.utc)}},
            )
        else:
            claimed = orders_col.update_one(
                {"id": oid, "status": "approved_pending_payout"},
                {"$set": {"status": "auto_wallet_processing",
                          "payout": "Auto Wallet 3h timeout",
                          "processing_started_at": datetime.now(timezone.utc)}},
            )
        if claimed.modified_count != 1:
            continue

        # Wallet credit, immutable ledger entry and order completion commit together.
        try:
            with mongo_client.start_session() as session:
                def _complete_timeout(active_session):
                    current = orders_col.find_one(
                        {"id": oid, "status": "auto_wallet_processing"},
                        session=active_session,
                    )
                    if not current:
                        return False
                    if not apply_wallet_delta_in_session(
                        user_id, bdt_val, f"order:{oid}:timeout_wallet_credit",
                        reason="order_timeout_wallet_credit", reference_id=oid,
                        session=active_session,
                    ):
                        return False
                    result = orders_col.update_one(
                        {"id": oid, "status": "auto_wallet_processing"},
                        {"$set": {"status": "paid", "paid_at": get_bd_time(),
                                  "wallet_credit_operation_id": f"order:{oid}:timeout_wallet_credit"},
                         "$unset": {"processing_started_at": ""}},
                        session=active_session,
                    )
                    if result.modified_count != 1:
                        raise RuntimeError("Order state changed during timeout settlement")
                    financial_outbox_col.update_one(
                        {"event_id": f"order:{oid}:timeout_wallet_notice"},
                        {"$setOnInsert": {
                            "event_id": f"order:{oid}:timeout_wallet_notice",
                            "type": "timeout_wallet_notice", "status": "pending",
                            "chat_id": int(user_id), "order_id": int(oid),
                            "public_order_id": order_public_id(current),
                            "amount": str(bdt_val), "created_at": datetime.now(timezone.utc),
                            "attempts": 0,
                        }}, upsert=True, session=active_session,
                    )
                    return True
                completed = session.with_transaction(_complete_timeout)
            if not completed:
                orders_col.update_one(
                    {"id": oid, "status": "auto_wallet_processing"},
                    {"$set": {"status": "approved_pending_payout"}, "$unset": {"payout": ""}},
                )
                log.error("Could not atomically credit wallet for timed-out order #%s", oid)
                continue
        except Exception:
            log.exception("Atomic timeout settlement failed for order #%s", oid)
            # Leave auto_wallet_processing for reconciliation; do not risk a second credit.
            continue
        notifications.append((oid, order_public_id(row), user_id, str(bdt_val)))
        log.info("Auto-transferred order #%s amount ৳%s to user %s wallet due to 3h timeout after approval.", oid, bdt_val, user_id)

    return notifications


async def auto_wallet_transfer_worker(application: Application):
    """Run blocking database work in a thread so updates remain responsive."""
    while True:
        try:
            notifications = await asyncio.to_thread(_process_auto_wallet_transfer_batch)
            # Timeout notification is inserted into the durable outbox inside
            # the same transaction as wallet credit + order completion.
            if notifications:
                log.info("Queued %s timeout wallet notification(s)", len(notifications))
        except Exception:
            log.exception("Error in auto_wallet_transfer_worker")

        await asyncio.sleep(300)


async def process_successful_paid(oid, context, admin_user=None, proof_code=None):
    row = orders_col.find_one({"id": oid})
    is_withdraw = False
    if not row:
        row = withdraw_requests_col.find_one({"id": oid})
        is_withdraw = True
    if not row:
        return False

    ref_percent, lifetime_ref_percent = _get_referral_percentages()
    row = complete_paid_transition(
        oid, is_withdraw=is_withdraw, proof_code=proof_code,
        first_referral_percent=ref_percent,
        lifetime_referral_percent=lifetime_ref_percent,
    )
    if not row:
        log.warning("Atomic paid transition refused or failed for id=%s", oid)
        return False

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

    # Paid user/channel notifications are durably queued in the same transaction.
    # The financial outbox worker retries Telegram delivery without repeating payment mutations.

    # Review requests are now durable outbox events committed with the Paid state.
    return True


async def financial_outbox_worker(application: Application):
    """Retry durable referral notifications without repeating financial mutations."""
    while True:
        try:
            now = datetime.now(timezone.utc)
            events = list(financial_outbox_col.find({
                "type": {"$in": ["referral_commission_notice", "paid_completion_user", "paid_completion_channel", "review_request", "timeout_wallet_notice"]},
                "status": "pending",
                "$or": [{"next_attempt_at": {"$lte": now}}, {"next_attempt_at": {"$exists": False}}],
            }).sort("created_at", 1).limit(25))
            for event in events:
                token = secrets.token_hex(12)
                claimed = financial_outbox_col.update_one(
                    {"_id": event["_id"], "status": "pending"},
                    {"$set": {"status": "processing", "lease_token": token,
                              "lease_until": now + timedelta(minutes=2)}},
                )
                if claimed.modified_count != 1:
                    continue
                try:
                    if event.get("type") in ("paid_completion_user", "paid_completion_channel"):
                        snap = event.get("snapshot") or {}
                        is_withdraw_event = bool(event.get("is_withdraw"))
                        public_id = withdrawal_public_id(snap) if is_withdraw_event else order_public_id(snap)
                        if is_withdraw_event:
                            payout_type = str(snap.get("method", "Nagad")).split("(")[0].strip()
                            number = str(snap.get("number", "") or "")
                            masked = mask_number(number) if number else ""
                            wallet_str = f"{payout_type} ({masked})" if masked else payout_type
                            if event["type"] == "paid_completion_channel":
                                msg = (f"✅ <b>Withdraw Status Update-</b>\n\n"
                                       f"🏧 Withdraw ID : #{public_id}\n"
                                       f"💵 Amount : ৳<code>{snap.get('amount', '0')}</code>\n"
                                       f"💳 Method : <b>{wallet_str}</b>\n"
                                       f"📌 Status : <b>Paid ✅</b>\n⏱️ Time : <i>{get_bd_time()}</i>")
                                await application.bot.send_message(chat_id=CHANNEL_ID, text=msg, parse_mode="HTML")
                            else:
                                await application.bot.send_photo(
                                    chat_id=int(event["chat_id"]), photo=PHOTO_WITHDRAWAL_SENT_SUCCESSFULLY,
                                    caption=f"<b>🏧 Withdraw ID:</b> <code>#{public_id}</code>\n\n🎉 আপনার উইথড্র পেমেন্ট সফলভাবে পাঠানো হয়েছে!",
                                    parse_mode="HTML",
                                )
                        else:
                            payout_type = (snap.get("payout") or snap.get("method") or "N/A").split("(")[0].strip()
                            payout_num = str(snap.get("payout_number") or snap.get("number") or "")
                            if payout_num.startswith("Photo [File ID:"):
                                payout_display = format_order_payout(snap)
                                channel_wallet = payout_display
                            else:
                                masked = mask_number(payout_num) if payout_num else ""
                                payout_display = f"{escape(payout_type)} ({escape(masked)})" if masked else escape(payout_type)
                                channel_wallet = f"{payout_type} ({masked})" if masked else payout_type
                            proof_label = escape(str(snap.get("payment_proof_code") or "N/A"))
                            if event["type"] == "paid_completion_channel":
                                paid_msg = (f"✅ <b>Order status -</b>\n\n"
                                            f"📦 <b>Order ID: #{public_id}</b>\n"
                                            f"💰 <b>Amount:</b> {escape(str(snap.get('total_bdt', snap.get('amount', '0'))))}৳\n"
                                            f"💳 <b>Payout:</b> {channel_wallet}\n"
                                            f"🧾 <b>Proof ID:</b> <code>{proof_label}</code>\n"
                                            f"⏳ <b>Status:</b> Paid ✔️")
                                sent = await application.bot.send_photo(
                                    chat_id=CHANNEL_ID, photo=PHOTO_PAYMENT_SENT_SUCCESSFULLY,
                                    caption=paid_msg, parse_mode="HTML",
                                )
                                orders_col.update_one({"id": int(snap["id"])}, {"$set": {"channel_msg_id": sent.message_id}})
                            else:
                                await application.bot.send_photo(
                                    chat_id=int(event["chat_id"]), photo=PHOTO_PAYMENT_SENT_SUCCESSFULLY,
                                    caption=(f"✅ <b>Order status -</b>\n\n"
                                             f"📦 <b>Order ID: #{public_id}</b>\n"
                                             f"💰 <b>Amount:</b> {escape(str(snap.get('total_bdt', snap.get('amount', '0'))))}৳\n"
                                             f"💳 <b>Payout:</b> {payout_display}\n"
                                             f"🧾 <b>Proof ID:</b> <code>{proof_label}</code>\n"
                                             f"⏳ <b>Status:</b> Paid ✔️\n\n🎉 <b>Payment send Successfully.</b>"),
                                    parse_mode="HTML",
                                )
                    elif event.get("type") == "review_request":
                        oid = int(event["order_id"])
                        public_id = str(event.get("public_order_id") or oid)
                        kb = InlineKeyboardMarkup([[
                            InlineKeyboardButton(f"⭐ {star}", callback_data=f"rate:{star}:{oid}")
                            for star in range(1, 6)
                        ]])
                        await application.bot.send_message(
                            chat_id=int(event["chat_id"]),
                            text=(f"🌟 <b>Order ID <code>#{escape(public_id)}</code> has been completed!</b>\n\n"
                                  "আপনার অভিজ্ঞতা কেমন ছিল?\n• নিচে ১–৫ স্টার দিয়ে আমাদের সার্ভিসটি রেট করুন।"),
                            parse_mode="HTML", reply_markup=kb,
                        )
                    elif event.get("type") == "timeout_wallet_notice":
                        await application.bot.send_message(
                            chat_id=int(event["chat_id"]),
                            text=("⏳ <b>Order Timeout Notification</b>\n\n"
                                  f"অর্ডার <code>#{escape(str(event.get('public_order_id') or event.get('order_id')))}</code> নির্ধারিত ৩ ঘণ্টার মধ্যে payout তথ্য না দেওয়ায়, "
                                  f"৳<b>{money(Decimal(str(event.get('amount', '0'))))}</b> আপনার 💳 <b>Wallet</b>-এ যুক্ত করা হয়েছে।"),
                            parse_mode="HTML",
                        )
                    else:
                        first = Decimal(str(event.get("first_commission", "0")))
                        lifetime = Decimal(str(event.get("lifetime_commission", "0")))
                        total = Decimal(str(event.get("total_commission", "0")))
                        lines = ""
                        if first > 0:
                            lines += f"• 1st Sale Bonus: <b>৳{money(first)}</b>\n"
                        if lifetime > 0:
                            lines += f"• Lifetime Commission: <b>৳{money(lifetime)}</b>\n"
                        await application.bot.send_message(
                            chat_id=int(event["chat_id"]),
                            text=("🎉 <b>Referral Commission Received!</b>\n\n"
                                  "আপনার রেফার করা ইউজার সফলভাবে সেল সম্পন্ন করেছেন।\n"
                                  f"{lines}মোট যুক্ত হয়েছে: <b>৳{money(total)}</b>"),
                            parse_mode="HTML",
                        )
                    financial_outbox_col.update_one(
                        {"_id": event["_id"], "status": "processing", "lease_token": token},
                        {"$set": {"status": "sent", "sent_at": datetime.now(timezone.utc)},
                         "$unset": {"lease_token": "", "lease_until": ""}},
                    )
                except Exception:
                    attempts = int(event.get("attempts", 0)) + 1
                    delay = min(3600, 2 ** min(attempts, 10))
                    financial_outbox_col.update_one(
                        {"_id": event["_id"], "status": "processing", "lease_token": token},
                        {"$set": {"status": "pending", "attempts": attempts,
                                  "next_attempt_at": datetime.now(timezone.utc) + timedelta(seconds=delay),
                                  "last_error": "telegram_delivery_failed"},
                         "$unset": {"lease_token": "", "lease_until": ""}},
                    )
                    log.exception("Referral outbox delivery failed (event_id=%s)", event.get("event_id"))
            # Recover events claimed by a worker that crashed before completion.
            financial_outbox_col.update_many(
                {"status": "processing", "lease_until": {"$lt": now}},
                {"$set": {"status": "pending", "next_attempt_at": now},
                 "$unset": {"lease_token": "", "lease_until": ""}},
            )
        except Exception:
            log.exception("Financial outbox worker failed")
        await asyncio.sleep(5)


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
    mini_wallet = u_data.get("mini_wallet", "0")

    profile_text = (
        f"👤 <b>Your Account Overview</b>\n\n"
        f"🆔 <b>User ID:</b> <code>{u.id}</code>\n"
        f"🏷️ <b>Name:</b> <b>{escape(u.full_name)}</b>\n"
        f"🔗 <b>Username:</b> <b>@{escape(u.username or 'N/A')}</b>\n"
        f"📅 <b>Joined Date:</b> <i>{u_data.get('created_at', 'N/A')}</i>\n\n"
        f"💳 <b>Wallet Balance:</b> ৳<code>{money(mini_wallet)}</code>\n\n"
        f"📊 <b>Account Activity</b>\n\n"
        f"🔸<b>Successful Orders:</b> <b>{len(completed_orders)}</b> Times\n"
        f"🔸<b>Total USDT Sold:</b> <code>{total_usdt_sold:g}</code> USDT\n"
        f"🔸<b>Total BDT Received:</b> ৳<code>{money(total_bdt_received)}</code> BDT\n"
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
        order_txt = (
            f"📦 <b>Order <code>#{order_public_id(r)}</code></b> | <code>{r['amount']} USDT</code> ➔ ৳<code>{r['total_bdt']}</code>\n"
            f"🌐 Method: <b>{r['network']}</b>\n"
            f"📌 Status: <i>{ORDER_STATUS_LABELS.get(r['status'], r['status'])}</i>\n"
        )
        if r.get("reject_reason"):
            order_txt += f"💬 Reject Reason: <b>{escape(r['reject_reason'])}</b>\n"
        order_txt += f"⏱️ Time: <i>{r['created_at']}</i>"

        await update.effective_message.reply_text(order_txt, parse_mode="HTML")

    await update.effective_message.reply_text(
        "📋 আপনার সর্বশেষ সেল অর্ডার তালিকা উপরে দেখানো হলো।",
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
        f"👥 <b>Referral Program-</b>\n\n"
        f"🔗 <b>Invite Link :</b>\n<code>https://t.me/{BOT_USERNAME}?start={u.id}</code>\n\n"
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

    sell_txt = "🏆 <b>Top Sellers —</b> <i>Min 25$</i>\n\n"
    if not eligible_sellers:
        sell_txt += "<i>No information available.</i>"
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
        refer_txt += "<i>No information available.</i>"
    else:
        for idx, u in enumerate(top_referrers, 1):
            full_name = u.get("full_name") or f"User {u.get('user_id')}"
            refs = u.get("valid_referrals", 0)
            if is_adm:
                refer_txt += f"{idx}. ID: <code>{u.get('user_id')}</code> | <b>{escape(full_name)}</b> — <b>{refs}</b> Referrals\n"
            else:
                refer_txt += f"{idx}. <b>{escape(full_name)}</b> — <b>{refs}</b> Referrals\n"

    panel = context.user_data.get("active_panel", "admin" if is_admin(user_id) else "user")
    menu = get_dynamic_admin_menu(user_id) if is_admin(user_id) and panel == "admin" else main_menu(user_id if is_admin(user_id) else None)
    await update.effective_message.reply_text(sell_txt + refer_txt, parse_mode="HTML", reply_markup=menu)


def update_user_profile(user):
    """Refresh the current Telegram identity without overwriting wallet/referral data."""
    if not user or not getattr(user, "id", None):
        return None

    username = getattr(user, "username", None)
    first_name = getattr(user, "first_name", None)
    last_name = getattr(user, "last_name", None)
    full_name = " ".join(part for part in (first_name, last_name) if part) or ""

    return users_col.update_one(
        {"user_id": user.id},
        {"$set": {
            "username": username or "",
            "first_name": first_name or "",
            "last_name": last_name or "",
            "full_name": full_name,
            "last_updated": get_bd_time(),
        }},
        upsert=False,
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if is_user_banned(user.id):
        return await update.effective_message.reply_text("❌ আপনি এই বট থেকে ব্যান (Banned) হয়েছেন।")

    args = context.args
    await delete_active_inline_message(context, user.id)
    clear_user_state(context)
    context.user_data["active_panel"] = "admin" if is_admin(user.id) else "user"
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
    else:
        update_user_profile(user)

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
    await update.effective_message.reply_text(
        _build_welcome_text(min_amt, max_amt),
        parse_mode="HTML",
        reply_markup=main_menu(),
    )


async def info_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    min_amt, max_amt = get_min_max_limits()
    active = get_active_payout_methods()
    methods_lines = "".join(f"• <b>{m}</b>\n" for m in active) if active else "• কোনো মেথড সচল নেই"

    # /info must display the same normalized tier data used by Sell Calculation.
    rate_content = format_rate_tiers(get_rate_tiers())

    info_msg = (
        "ℹ️ <b>🤖 bot's Live Informations-</b>\n\n"
        f"🔸 <b>USDT Limits :</b> <code>{min_amt} USDT</code> থেকে <code>{max_amt} USDT</code>\n\n"
        "📈 <b>Current Exchange Rates</b>\n\n"
        f"{rate_content}\n\n"
        "📥 <b>Available Payment Methods</b>\n\n"
        f"{methods_lines}\n"
        "• পেমেন্ট-সংক্রান্ত সহায়তার জন্য <b>📞 Support</b> ব্যবহার করুন।"
    )
    uid = update.effective_user.id
    panel = context.user_data.get("active_panel", "admin" if is_admin(uid) else "user")
    menu = get_dynamic_admin_menu(uid) if is_admin(uid) and panel == "admin" else main_menu(uid if is_admin(uid) else None)
    await update.effective_message.reply_text(info_msg, parse_mode="HTML", reply_markup=menu)


async def cancel_action(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
        try:
            await update.callback_query.message.delete()
        except Exception:
            pass

    uid = update.effective_user.id
    panel = context.user_data.get("active_panel", "admin" if is_admin(uid) else "user")
    clear_user_state(context)
    context.user_data["active_panel"] = panel
    menu = get_dynamic_admin_menu(uid) if is_admin(uid) and panel == "admin" else main_menu(uid if is_admin(uid) else None)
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
        action = str(entry.get("order_status") or "Admin Action")
        old_value = str(entry.get("amount_usdt") or "")
        new_value = str(entry.get("amount_bdt") or "")
        detail_lines = []

        if action == "Change Rates":
            try:
                tiers = json.loads(new_value)
                detail_lines.append("📈 <b>Updated Exchange Rates:</b>")
                for tier in tiers:
                    detail_lines.append(
                        f"• ${escape(str(tier['min']))}–${escape(str(tier['max']))} → ৳{escape(str(tier['rate']))}/USDT"
                    )
            except Exception:
                detail_lines.append(f"📈 <b>Exchange Rates:</b> <code>{escape(new_value)}</code>")
        elif action == "Set Exchange Rate":
            detail_lines.append(f"📈 <b>Exchange Rate:</b> 1 USDT = ৳{escape(new_value)}")
        elif action == "Change Daily Limit":
            detail_lines.append(f"📅 <b>New Daily Limit:</b> {escape(new_value)} USDT")
        elif action == "Change Refer Percent":
            detail_lines.append(f"👥 <b>First Sale Bonus:</b> {escape(old_value)}%")
            detail_lines.append(f"🔁 <b>Lifetime Commission:</b> {escape(new_value)}%")
        elif action == "Change Min/Max Limits":
            detail_lines.append(f"📏 <b>Minimum:</b> {escape(old_value)} USDT")
            detail_lines.append(f"📏 <b>Maximum:</b> {escape(new_value)} USDT")
        elif action.startswith("Ban User") or action.startswith("Unban User"):
            detail_lines.append(f"👤 <b>Target:</b> <code>{escape(action.split()[-1])}</code>")
        elif action == "Broadcast & Auto-Pin":
            detail_lines.append("📣 <b>Action:</b> Broadcast and auto-pin")
        elif action in ("Add Admin",):
            detail_lines.append("👮 <b>Action:</b> Administrator added")
        else:
            # Preserve the legacy transaction-style layout for payment/order actions.
            detail_lines.append(
                f"📦 <b>Ref ID:</b> <code>{escape(str(entry.get('order_id') or 'N/A'))}</code>"
            )
            detail_lines.append(
                f"🔖 <b>Transaction:</b> <code>{escape(str(entry.get('trx_id') or 'N/A'))}</code>"
            )
            if old_value not in ("", "0") or new_value not in ("", "0"):
                detail_lines.append(f"💰 <b>Amount:</b> {escape(old_value)} USDT = ৳{escape(new_value)}")

        txt += (
            f"👤 <b>Admin:</b> <code>{escape(str(entry.get('admin_id') or 'N/A'))}</code> ({escape(uname)})\n"
            f"⚙️ <b>Action:</b> <code>{escape(action)}</code>\n"
            + "\n".join(detail_lines) + "\n"
            + f"⏱️ <b>Time:</b> <i>{escape(str(entry.get('timestamp') or 'N/A'))}</i>\n"
            "──────────────────────────\n"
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
            f"🏧 ID: <code>#{withdrawal_public_id(r)}</code> | User: <code>{r['user_id']}</code>\n"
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
            f"<code>/dailylimit 25</code>",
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
            f"🏧 <b>Withdraw Request <code>#{withdrawal_public_id(r)}</code></b>\n"
            f"👤 User ID: <code>{r['user_id']}</code>\n"
            f"🏷️ Username: <b>@{escape(r.get('username', 'N/A'))}</b>\n"
            f"💰 Amount: ৳<b>{r['amount']} BDT</b>{wallet_diff_info}\n"
            f"🌐 Method: <b>{r['method']}</b>\n"
            f"📱 Number/Address: <code>{escape(r['number'])}</code>\n"
            f"📌 Status: <code>{r['status']}</code>\n"
            f"⏱️ Time: <i>{r['created_at']}</i>"
        )
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Confirm Payment", callback_data=f"w_paid:{r['id']}"),
            InlineKeyboardButton("❌ Reject Request", callback_data=f"w_reject:{r['id']}"),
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
                f"📦 <b>[Sell Order] <code>#{order_public_id(r)}</code></b>\n"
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
                f"🏧 <b>[Withdrawal] <code>#{withdrawal_public_id(w)}</code></b>\n"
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

    order_query = {"status": {"$in": statuses}, "type": {"$ne": "admin_add"}}
    if kind == "pending":
        order_query["network"] = {"$nin": ["BEP-20", "Polygon", "Plasma"]}
    rows = list(orders_col.find(order_query).sort("id", -1).limit(25))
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

        txt = (
            f"📦 <b>Sell Order <code>#{order_public_id(r)}</code></b>\n"
            f"👤 User ID: <code>{r['user_id']}</code>\n"
            f"💰 Amount: <code>{r['amount']} USDT</code>\n"
            f"💵 Total: ৳<code>{r['total_bdt']}</code>{wallet_info_str} "
            f"(Base: ৳{r['bdt']} + Ref: ৳{r['ref_bonus_used']})\n"
            f"🌐 Method: <b>{r['network']}</b>\n"
            f"📌 Status: <code>{r['status']}</code>"
        )
        if r.get("reject_reason"):
            txt += f"\n💬 Reject Reason: <b>{escape(r['reject_reason'])}</b>"
        txt += f"\n⏱️ Time: <i>{r['created_at']}</i>"

        if r.get("payout"):
            txt += f"\n💳 Payout: <b>{format_order_payout(r)}</b> ({payout_display_str})"
        if kind == "pending":
            txt += f"\n🔑 Proof/TxID: {tx_explorer_link(r.get('network'), r.get('txid'))}"

        if kind == "pending":
            # Verification is automatic; no manual approve/reject controls.
            kb_buttons = []
        elif kind == "payments":
            kb_buttons = [
                [InlineKeyboardButton("💸 Confirm Payment Sent", callback_data=f"paid:{r['id']}")],
                [InlineKeyboardButton("📱 Request New Payment Details", callback_data=f"req_alt:{r['id']}")],
            ]
        else:
            kb_buttons = []

        kb = InlineKeyboardMarkup(kb_buttons) if kb_buttons else None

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




# ---------------------------------------------------------------------------
# Mandatory Channel Subscription Gate & Admin Controls
# ---------------------------------------------------------------------------

def get_mandatory_channels():
    """Return only the configured official channel; never load extra channels from DB."""
    raw_chat_id = str(CHANNEL_ID or "").strip()
    invite_link = str(CHANNEL_INVITE_LINK or "").strip()
    if not raw_chat_id:
        log.error("CHANNEL_ID is not configured; mandatory channel gate is unavailable.")
        return []

    chat_id = int(raw_chat_id) if raw_chat_id.lstrip("-").isdigit() else raw_chat_id
    username_link = raw_chat_id if raw_chat_id.startswith("https://t.me/") else ""
    if raw_chat_id.startswith("@"):
        username_link = f"https://t.me/{raw_chat_id[1:]}"
    link = invite_link or username_link
    if not link:
        log.error("CHANNEL_INVITE_LINK is not configured for the official channel.")

    return [{
        "chat_id": chat_id,
        "title": "Official Channel",
        "invite_link": link,
        "username_link": username_link,
    }]


def save_mandatory_channels(channels):
    """Legacy compatibility: dynamic channel lists are intentionally disabled."""
    log.warning("Ignoring dynamic mandatory-channel update; only CHANNEL_ID is allowed.")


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
    rows.append([InlineKeyboardButton("✅ Verify", callback_data="channel_verify")])
    text = (
        "🔒 <b>ⒹⓇ sell channel-</b>\n\n"
        "• Please join our official channel first.\n"
        "• Then, tap on <b>'✅ verify'</b>."
    )
    await target.reply_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))
    return True


async def channel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show the single official channel configured through environment variables."""
    channels = get_mandatory_channels()
    if not channels:
        return await update.effective_message.reply_text(
            "❌ Official Channel configuration পাওয়া যায়নি। CHANNEL_ID এবং CHANNEL_INVITE_LINK সেট করুন।"
        )
    channel = channels[0]
    link = channel.get("invite_link") or channel.get("username_link")
    rows = [[InlineKeyboardButton("📢 Join Official Channel", url=link)]] if link else []
    return await update.effective_message.reply_text(
        "📢 <b>ⒹⓇ sell channel-</b>\n\n• Please join our official channel first.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(rows) if rows else None,
    )


async def handle_channel_admin_callback(q, context):
    uid = q.from_user.id
    data = q.data or ""

    if data == "channel_verify":
        if await check_channel_membership(context.bot, uid):
            users_col.update_one(
                {"user_id": uid},
                {"$set": {"channel_verified": True, "channel_gate_required": False, "channel_verified_at": get_bd_time()}},
                upsert=True,
            )
            await q.answer("✅ ⒹⓇ sell channel membership verified!", show_alert=True)
            parse_mode="HTML",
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
        await q.answer("❌ Official Channel-এ Join করে আবার Verify করুন।", show_alert=True)
        return await send_channel_gate(q.message, context)

    # Legacy add/remove-channel buttons are intentionally disabled.
    return await q.answer("শুধুমাত্র Official Channel বাধ্যতামূলক। অন্য Channel যোগ করা যাবে না।", show_alert=True)


async def process_channel_admin_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Ignore legacy channel-manager text states; channel is env-configured only."""
    if context.user_data.get("channel_admin_step"):
        context.user_data.pop("channel_admin_step", None)
        context.user_data.pop("pending_channel", None)
        await update.effective_message.reply_text(
            "ℹ️ এখন শুধুমাত্র Environment-এ সেট করা Official Channel ব্যবহার করা হয়।"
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
            reply_markup=None,
        )
        await q.message.reply_text("এখানে আপনার Payment Number লিখুন:", reply_markup=ForceReply(selective=True))
        return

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
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✕ Cancel", style="danger", callback_data="payment_number_cancel")]]),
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
                    f"📱 <b>New Payment Details-</b>\n\n"
                    f"আপনার Order ID <code>#{order_public_id(row)}</code>-এর পেমেন্ট ডিটেইলস পুনরায় প্রয়োজন।\n"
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
            InlineKeyboardButton("✅ Receive this", callback_data=f"accept_limit:{uid}:{requested_amount}"),
            InlineKeyboardButton("❌ Reject Request", callback_data=f"reject_limit:{uid}"),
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
                    InlineKeyboardButton("🔴 Suspend", callback_data=f"toggle_admin:{ad['admin_id']}"),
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
            reply_markup=ForceReply(selective=True),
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

        transferred, transferred_bonus, new_wallet = transfer_referral_bonus_to_wallet(uid)
        if not transferred:
            return await q.answer("❌ Referral balance transfer নিরাপদে সম্পন্ন হয়নি। আবার চেষ্টা করার আগে balance যাচাই করুন।", show_alert=True)
        ref_bonus = transferred_bonus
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
                "line": f"• [Withdraw] ID: <code>#{withdrawal_public_id(w)}</code> | ৳{w['amount']} ({w['method']}) | {w['status']}",
                "time": w.get("created_at", ""),
            })
        for o in o_rows:
            st = o.get("status")
            payout_val = o.get("payout", "")
            if o.get("type") == "admin_add":
                combined_history.append({"line": f"• [Admin add] | ৳{o.get('total_bdt')} (wallet)", "time": o.get("created_at", "")})
            elif o.get("wallet_diff") and o.get("wallet_diff") != "+0":
                combined_history.append({
                    "line": f"• [Order Adjust] ID: <code>#{order_public_id(o)}</code> | ৳{o.get('wallet_diff')} ({o.get('network', 'USDT')}) | {st}",
                    "time": o.get("created_at", ""),
                })
            elif st == "paid":
                if "Auto Wallet" in payout_val:
                    payout_display = "Auto Wallet 3h timeout" if "3h timeout" in payout_val else "Auto Wallet"
                else:
                    payout_display = payout_val or o.get("network", "Wallet")
                combined_history.append({
                    "line": f"• [Order Paid] ID: <code>#{order_public_id(o)}</code> | ৳{o['total_bdt']} ({payout_display}) | paid",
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
        await q.message.reply_text(
            f"💸 <b>Wallet BDT Withdrawal</b>\n\n"
            f"• বর্তমান ওয়ালেট ব্যালেন্স: ৳<b>{money(wallet_bal)}</b>\n\n"
            "🔸 আপনি কত টাকা উইথড্র করতে চান তা সংখ্যায় লিখে পাঠান...",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✕ Cancel", style="danger", callback_data="cancel")]]),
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
            return await q.message.reply_text(prompt_text + "🔸 আপনার Recharge নম্বরটি দিন:", parse_mode="HTML", reply_markup=ForceReply(selective=True))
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

        if not w_amount or reserved_debit <= 0:
            return await q.answer("❌ Withdraw amount invalid। আবার চেষ্টা করুন।", show_alert=True)

        withdrawal_doc = {
            "id": wid,
            "withdrawal_id": generate_withdrawal_id(),
            "log_id": register_transaction_log("withdrawal", uid, q.from_user.username, q.from_user.full_name, wid, amount=w_amount, network=updated_method, status="pending"),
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
        }
        if not reserve_wallet_and_create_withdrawal(
            uid, reserved_debit, f"withdrawal:{wid}:reserve", withdrawal_doc
        ):
            return await q.answer("❌ Withdraw নিরাপদে সম্পন্ন করা যায়নি। Wallet balance পুনরায় যাচাই করুন।", show_alert=True)

        withdrawal_display_id = withdrawal_public_id(withdraw_requests_col.find_one({"id": wid}) or {"id": wid})
        await q.answer()
        await remove_markup(q)
        wallet_diff_info = f" | Wallet: {w_wallet_diff}৳" if w_wallet_diff != "+0" else ""
        admin_w_msg = (
            f"🏧 <b>Wallet Withdraw Request <code>#{withdrawal_display_id}</code>!</b>\n\n"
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
    ADMIN_PIN_HASH,
    ADMIN_PIN_SALT,
                admin_w_msg,
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Paid", callback_data=f"w_paid:{wid}"),
                    InlineKeyboardButton("❌ Reject Request", callback_data=f"w_reject:{wid}"),
                ]]),
            )
            await context.bot.send_message(ADMIN_ID, "📊 Admin menu refreshed 🔄.", reply_markup=get_dynamic_admin_menu(ADMIN_ID))
        except Exception:
            pass

        clear_user_state(context)
        return await q.message.reply_photo(
            photo=PHOTO_WITHDRAWAL_NUMBER_SUBMITTED,
            caption=(
                f"🏧 Withdraw ID: <code>#{withdrawal_display_id}</code>\n"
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
        paid_ok = await process_successful_paid(wid, context, admin_user=admin_user)
        if not paid_ok:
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
                if not cancel_order_payout_atomic(pending_oid, uid):
                    return await q.message.reply_text("⚠️ Wallet reversal সম্পন্ন হয়নি। Admin-কে জানানো হয়েছে।")
        try:
            await q.message.delete()
        except Exception:
            pass
        clear_user_state(context)
        menu = get_dynamic_admin_menu(uid) if is_admin(uid) else main_menu()
        await q.message.reply_text("🚫 <b>Operation Cancelled.</b>", parse_mode="HTML", reply_markup=menu)
        return

    if data.startswith("net:"):
        context.user_data["_callback_part1_handled"] = True
        net = data[4:]
        supported_networks = ("BEP-20", "Polygon", "Plasma")
        if net not in supported_networks:
            return await q.answer("❌ Payment network সঠিক নয়।", show_alert=True)

        if context.user_data.get("step") != "network":
            await remove_markup(q)
            return await q.answer("এই Sell session আর সক্রিয় নেই। নতুন করে Sell শুরু করুন।", show_alert=True)

        info = (RECEIVING_ADDRESSES.get(net) or "").strip()
        valid_address = bool(re.fullmatch(r"0x[a-fA-F0-9]{40}", info))
        if not valid_address:
            return await q.answer(
                f"⚠️ {net} Receiving Address Config-এ সঠিকভাবে সেট করা নেই। Admin-এর সাথে যোগাযোগ করুন।",
                show_alert=True,
            )

        await q.answer()
        context.user_data.update({"network": net, "address": info, "step": "await_done"})
        amt = context.user_data.get("amount", "0")
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✓ Done", style="success", callback_data="done")],
            [InlineKeyboardButton("✕ Cancel", style="danger", callback_data="cancel")],
        ])

        network_label = {
            "BEP-20": "BSC (BEP-20)",
            "Polygon": "Polygon PoS",
            "Plasma": "Plasma Mainnet",
        }[net]
        full_address = str(info).strip()
        safe_address = escape(full_address, quote=True)
        # Single Telegram Rich Message renderer: keeps the inline Copy control
        # inside the monospace address block. Payment/RPC logic is untouched.
        rich_html = (
            "<p><b>💰 USDT Sell Order</b></p>"
            "<p>━━━━━━━━━━━━━━━━━━</p>"
            f"<p>💵 <b>Amount to Pay:</b> <code>{escape(str(amt))} USDT</code><br/>"
            f"🌐 <b>Network:</b> <b>{escape(network_label)}</b><br/>"
            "⏰ <b>Time Limit:</b> 15 minutes</p>"
            "<p>━━━━━━━━━━━━━━━━━━</p>"
            f"<p>📮 <b>{escape(net)} Address:</b></p>"
            f'<p><pre><tg-button type="copy_text" text="{safe_address}">{safe_address}</tg-button></pre></p>'
            "<p>━━━━━━━━━━━━━━━━━━</p>"
            "<p><b>📲 কীভাবে পাঠাবেন:</b><br/>"
            "১. Address-এর পাশে Copy আইকনে চাপ দিয়ে Address কপি করুন।<br/>"
            "২. আপনার Wallet/Exchange-এর Send/Withdraw অপশনে যান।<br/>"
            f"৩. USDT নির্বাচন করে <code>{escape(net)}</code> Network বেছে নিন।<br/>"
            "৪. কপি করা সম্পূর্ণ Address সঠিকভাবে Paste করুন।<br/>"
            f"৫. ঠিক <b>{escape(str(amt))} USDT</b> পাঠিয়ে দিন।</p>"
            "<p>━━━━━━━━━━━━━━━━━━</p>"
            "<p>⚠️ <b>সতর্কতা:</b><br/>"
            "• Network fee সম্পূর্ণ আপনার।<br/>"
            "• কম বা বেশি Amount পাঠালে Verification ব্যর্থ হবে।<br/>"
            "• ভুল Network-এ পাঠালে অর্থ হারানোর ঝুঁকি রয়েছে।</p>"
            "<p>━━━━━━━━━━━━━━━━━━</p>"
            "<p>পাঠানো শেষ হলে নিচে <b>✓ Done</b> বাটনে চাপুন।</p>"
        )

        # Bot API 10.3 Rich Message. Done/Cancel remain in the existing keyboard.
        sent = await context.bot._post(
            "sendRichMessage",
            data={
                "chat_id": q.message.chat_id,
                "rich_message": {"html": rich_html},
                "reply_markup": kb.to_dict(),
            },
        )

        if isinstance(sent, dict):
            sent_chat_id = sent.get("chat", {}).get("id", q.message.chat_id)
            sent_message_id = sent.get("message_id")
        else:
            sent_chat_id = sent.chat_id
            sent_message_id = sent.message_id

        if not sent_message_id:
            raise RuntimeError("sendRichMessage returned no message_id")

        try:
            await q.message.delete()
        except Exception:
            log.debug("Could not delete previous sell prompt after Rich Message send", exc_info=True)

        context.user_data["active_payment_info"] = {
            "chat_id": sent_chat_id,
            "message_id": sent_message_id,
        }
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
            clear_user_state(context)
            return await q.message.reply_text("🚫 <b>পেমেন্ট বাতিল করা হয়েছে।</b>", parse_mode="HTML", reply_markup=main_menu())

        if context.user_data.get("step") == "await_done":
            context.user_data.pop("active_payment_info", None)
            try:
                await q.message.delete()
            except Exception:
                pass
            context.user_data["step"] = "txid"
            selected_network = str(context.user_data.get("network") or "").strip()
            proof_prompt = (
                f"🔐 <b>{escape(selected_network)} Transaction Verification</b>\n\n"
                "আপনার পাঠানো USDT-এর <b>Transaction ID / Hash</b> পাঠান।\n"
                "উদাহরণ: <code>0x...</code>"
            )
            prompt_message = await q.message.reply_text(
                proof_prompt + "\n\n⚠️ কোনো Photo/Screenshot/Document গ্রহণ করা হবে না।",
                parse_mode="HTML",
                reply_markup=ForceReply(selective=True),
            )
            context.user_data["tx_verification_ui"] = {
                "chat_id": prompt_message.chat_id,
                "message_id": prompt_message.message_id,
            }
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

        if not select_order_payout_atomic(
            oid, uid, method, bdt=money(net_amount_after_fee),
            total_bdt=money(rounded_bdt), wallet_diff=diff, selected_at=get_bd_time(),
        ):
            return await q.answer("ওয়ালেট বা Order update করা যায়নি। আবার চেষ্টা করুন।", show_alert=True)

        context.user_data.update({"payout_order_id": oid, "payout": method})
        await q.answer()
        await remove_markup(q)
        updated_row = orders_col.find_one({"id": oid})
        prompt_text = (
            f"📦 Order ID <code>#{order_public_id(updated_row)}</code>\n"
            f"🌐 Method: <b>{method}</b>\n"
            f"💰 Amount: <code>{updated_row.get('amount', '0')}$</code>\n"
            f"💵 You receive: <b>{updated_row.get('total_bdt', '0')} BDT</b>\n"
            f"💳 Wallet adjustment: <b>{updated_row.get('wallet_diff', '0')}৳</b>\n\n"
        )
        if method == "Recharge":
            context.user_data["step"] = "recharge_number"
            return await q.message.reply_text(prompt_text + "👉 আপনার Recharge নম্বর দিন:", parse_mode="HTML", reply_markup=ForceReply(selective=True))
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
                reply_markup=ForceReply(selective=True),
            )
        return await submit_sell_payout_number(oid, saved_number, uid, context)


ADMIN_SENSITIVE_CALLBACK_PREFIXES = (
    "paid:", "w_paid:", "w_reject:", "req_alt:", "req_alt_",
    "approve:", "reject:", "reapprove:", "hard_reject:",
    "accept_limit:", "reject_limit:", "toggle_admin:", "toggle_method:",
    "wallet_credit:", "wallet_debit:", "admin_add:", "admin_remove:",
    "add_admin_prompt",
)


def tx_explorer_link(network, tx_hash):
    """Return a safe HTML explorer link for a supported EVM transaction hash."""
    value = str(tx_hash or "").strip()
    normalized = value.lower().removeprefix("0x")
    if not re.fullmatch(r"[0-9a-f]{64}", normalized):
        return f"<code>{escape(value or 'N/A')}</code>"
    base = {
        "BEP-20": "https://bscscan.com/tx/",
        "Polygon": "https://polygonscan.com/tx/",
        "Plasma": "https://plasmascan.to/tx/",
    }.get(str(network))
    if not base:
        return f"<code>{escape(value)}</code>"
    return f'<a href="{base}{normalized}"><code>{escape(value)}</code></a>'


def _verify_admin_pin(pin):
    if not ADMIN_PIN_HASH or not ADMIN_PIN_SALT:
        return False, "Admin PIN সেট করা নেই। Render-এ ADMIN_PIN_HASH ও ADMIN_PIN_SALT configure করুন।"
    if not re.fullmatch(r"\d{4}", str(pin or "")):
        return False, "৪ সংখ্যার PIN দিন।"
    calculated = hashlib.pbkdf2_hmac(
        "sha256", str(pin).encode("utf-8"), ADMIN_PIN_SALT.encode("utf-8"), 310000
    ).hex()
    return hmac.compare_digest(calculated, ADMIN_PIN_HASH), "ভুল PIN।"


def _admin_pin_attempt_blocked(admin_id):
    row = admin_security_col.find_one({"admin_id": int(admin_id)}) or {}
    return float(row.get("locked_until", 0) or 0) > time.time()


def _record_admin_pin_failure(admin_id):
    row = admin_security_col.find_one({"admin_id": int(admin_id)}) or {}
    attempts = int(row.get("failed_attempts", 0) or 0) + 1
    values = {"failed_attempts": attempts, "updated_at": time.time()}
    if attempts >= 5:
        values.update({"failed_attempts": 0, "locked_until": time.time() + 900})
    admin_security_col.update_one(
        {"admin_id": int(admin_id)},
        {"$set": values, "$setOnInsert": {"admin_id": int(admin_id)}},
        upsert=True,
    )
    return attempts >= 5


def _clear_admin_pin_failures(admin_id):
    admin_security_col.update_one(
        {"admin_id": int(admin_id)},
        {"$set": {"failed_attempts": 0, "locked_until": 0, "updated_at": time.time()},
         "$setOnInsert": {"admin_id": int(admin_id)}},
        upsert=True,
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    callback_data = (update.callback_query.data or "") if update.callback_query else ""
    uid = update.effective_user.id
    if is_admin(uid) and callback_data.startswith(("paid:", "w_paid:")):
        armed = context.user_data.get("admin_pin_armed_callback")
        armed_until = float(context.user_data.get("admin_pin_armed_until", 0) or 0)
        if armed == callback_data and armed_until >= time.time():
            context.user_data.pop("admin_pin_armed_callback", None)
            context.user_data.pop("admin_pin_armed_until", None)
        else:
            context.user_data["admin_pin_pending_callback"] = callback_data
            await update.callback_query.answer("Sensitive Admin action: PIN required.", show_alert=True)
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=(
                    "🔐 <b>Admin Security Check</b>\nএই কাজটি সম্পন্ন করতে আপনার ৪-digit Admin PIN পাঠান।\n"
                    "PIN ভুল ৫ বার হলে ১৫ মিনিটের জন্য PIN verification বন্ধ থাকবে।"
                ),
                parse_mode="HTML",
                reply_markup=ForceReply(selective=True),
            )
            return
    # Enforce bans at the server-side callback boundary. Hiding menu buttons is
    # not authorization; previously delivered/stale inline buttons must be denied.
    if not is_admin(uid) and is_user_banned(uid):
        return await update.callback_query.answer(
            "⛔ আপনার Account সীমাবদ্ধ করা হয়েছে। Support-এর সঙ্গে যোগাযোগ করুন।",
            show_alert=True,
        )
    admin_only_callback_prefixes = ("paid:", "w_paid:", "w_reject:", "req_alt:", "req_alt_", "approve:", "reject:", "reapprove:", "hard_reject:", "accept_limit:", "reject_limit:", "toggle_admin:", "toggle_method:")
    if is_admin(uid) and context.user_data.get("active_panel", "admin") != "admin" and (callback_data.startswith(admin_only_callback_prefixes) or callback_data in ("admin_back", "add_admin_prompt")):
        return await update.callback_query.answer("প্রথমে Admin Panel-এ যান।", show_alert=True)
    if callback_data == "channel_verify" or callback_data.startswith("ch_"):
        return await handle_channel_admin_callback(update.callback_query, context)

    if not is_admin(update.effective_user.id) and get_mandatory_channels():
        if not await check_channel_membership(context.bot, update.effective_user.id):
            await update.callback_query.answer("প্রথমে সব বাধ্যতামূলক Channel-এ Join করুন।", show_alert=True)
            return await send_channel_gate(update.callback_query.message, context)

    if callback_data not in ("done", "cancel_qr_action"):
        await delete_active_payment_info(context, update.effective_user.id)

    context.user_data["_callback_part1_handled"] = False
    result = await _handle_callback_part1(update, context)
    if context.user_data.pop("_callback_part1_handled", False):
        return result

    from handlers2 import _handle_callback_part2

    return await _handle_callback_part2(update, context)


async def admin_panel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        return await update.effective_message.reply_text("⛔ এই Panel শুধুমাত্র Admin-এর জন্য।")
    clear_user_state(context)
    context.user_data["active_panel"] = "admin"
    return await update.effective_message.reply_text(
        "🔐 <b>Administrator Dashboard</b>", parse_mode="HTML",
        reply_markup=get_dynamic_admin_menu(uid),
    )


async def user_panel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        return await update.effective_message.reply_text("⛔ এই কমান্ডটি Admin-এর জন্য।")
    clear_user_state(context)
    context.user_data["active_panel"] = "user"
    return await update.effective_message.reply_text(
        "👤 <b>User Panel সক্রিয় হয়েছে।</b>\nAdmin Panel-এ ফিরতে /adminpanel লিখুন।",
        parse_mode="HTML", reply_markup=main_menu(uid),
    )


def admin_panel_command_guard(callback):
    async def guarded(update: Update, context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        if not is_admin(uid):
            return await update.effective_message.reply_text("⛔ You are not authorized to access this section.")
        if context.user_data.get("active_panel", "admin") != "admin":
            return await update.effective_message.reply_text("⚠️ Admin Panel সক্রিয় নেই। আগে /adminpanel লিখুন।")
        command_text = (update.effective_message.text or "").strip()
        command_name = command_text.split(maxsplit=1)[0].split("@", 1)[0].lstrip("/").lower()
        return await callback(update, context)
    return guarded


def user_panel_command_guard(callback):
    async def guarded(update: Update, context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        if is_admin(uid) and context.user_data.get("active_panel", "admin") != "user":
            return await update.effective_message.reply_text("⚠️ User Panel সক্রিয় নেই। আগে /userpanel লিখুন।")
        return await callback(update, context)
    return guarded


# ==================== Consolidated handler section ====================

"""Second half of  ⒹⓇ sell bot handlers.

Shared imports, database collections, utilities and first-half helpers are
imported from `handlers`.
"""

import secrets
from html import unescape

from datetime import timedelta
from bep20_verifier import verify_bep20_usdt
from polygon_verifier import verify_polygon_usdt
from plasma_verifier import verify_plasma_usdt


# ---------------------------------------------------------------------------
# Constants & Shared Helpers
# ---------------------------------------------------------------------------

PAYMENT_NUMBER_METHODS = ("bKash", "Nagad", "Rocket", "Upay")
ALL_PAYOUT_METHODS = ("bKash", "Nagad", "Rocket", "Upay", "Recharge", "Bangla QR")
MIN_WITHDRAW_BDT = Decimal("50")
LEADERBOARD_MIN_SELL_USDT = 25.0

LINK_PATTERN = re.compile(
    r"(https?://|t\.me/|www\.|[a-zA-Z0-9-]+\.(com|net|org|io|me|xyz|info|bd|cc))",
    re.IGNORECASE,
)
BD_PHONE_PATTERN = re.compile(r"(?:\+?88)?01[3-9]\d{8}")
ADMIN_SEARCH_PHONE_PATTERN = re.compile(r"01[3-9]\d{8}")
TX_HASH_PATTERN = re.compile(r"^(?:0x)?[0-9a-fA-F]{64}$")
# Telegram Hourglass animation shown only while a BEP-20 TXID is being verified.
BEP20_VERIFY_ANIMATION_FILE_ID = "AAMCAQADGQEAAghdayKTmkEdhTSjAVcX98o-_y34SmYAAoACAAKhYxlEq1g_ogXCTdwBAAdtAAM9BA"
ORDER_ID_PATTERN = re.compile(r"^[0-9]{6,}$")
PAYMENT_PROOF_CODE_PATTERN = re.compile(r"^(?:[A-Z0-9]{8}|D[0-9]{4}R[0-9]{4}|DRP-(?:[A-F0-9]{8}|[A-F0-9]{12}))$", re.IGNORECASE)



def _reserve_pending_evm_hash(order_id, user_id, network, tx_hash):
    """Create a durable global lock before any EVM verification starts.

    Pending locks expire after 2 minutes if RPC verification remains unresolved.
    Approved locks are permanent; definitive rejection/expiry releases only this order's lock.
    """
    normalized = str(tx_hash or "").strip().lower().removeprefix("0x")
    if not TX_HASH_PATTERN.fullmatch(normalized):
        return False, "Transaction Hash format invalid."
    try:
        existing = approved_bep20_hashes_col.find_one({"txid_normalized": normalized})
        if existing:
            return (existing.get("order_id") == order_id,
                    "" if existing.get("order_id") == order_id else
                    "এই Transaction Hash ইতোমধ্যে অন্য একটি Order-এ ব্যবহৃত বা Pending আছে।")
        approved_bep20_hashes_col.insert_one({
            "txid_normalized": normalized,
            "txid": str(tx_hash),
            "network": str(network),
            "order_id": order_id,
            "user_id": user_id,
            "state": "pending",
            "reserved_at": get_bd_time(),
            "expires_at": (datetime.now(BD_TZ) + timedelta(minutes=2)).isoformat(),
        })
        return True, ""
    except Exception as exc:
        if getattr(exc, "code", None) == 11000 or "duplicate" in str(exc).lower():
            try:
                existing = approved_bep20_hashes_col.find_one({"txid_normalized": normalized})
            except Exception:
                log.exception("Could not inspect duplicate pending EVM hash lock")
                return False, "Database reservation failed; submission blocked for security."
            if existing and existing.get("order_id") == order_id:
                return True, ""
            return False, "এই Transaction Hash ইতোমধ্যে অন্য একটি Order-এ ব্যবহৃত বা Pending আছে।"
        log.exception("Could not create pending EVM transaction hash lock")
        return False, "Database reservation failed; submission blocked for security."


def _reserve_verified_evm_hash(order_id, user_id, network, tx_hash):
    """Confirm this order owns the global lock before committing approval."""
    normalized = str(tx_hash or "").strip().lower().removeprefix("0x")
    if not TX_HASH_PATTERN.fullmatch(normalized):
        return False, "Transaction Hash format invalid."
    try:
        existing = approved_bep20_hashes_col.find_one({"txid_normalized": normalized})
        if existing:
            if existing.get("order_id") != order_id:
                return False, "এই Transaction Hash দিয়ে ইতোমধ্যে একটি Payment Approve বা Pending হয়েছে।"
            return True, ""
        # Backward compatibility for a verified order that predates pending locks.
        approved_bep20_hashes_col.insert_one({
            "txid_normalized": normalized, "txid": str(tx_hash),
            "network": str(network), "order_id": order_id,
            "user_id": user_id, "state": "pending",
            "reserved_at": get_bd_time(),
            "expires_at": (datetime.now(BD_TZ) + timedelta(minutes=2)).isoformat(),
        })
        return True, ""
    except Exception as exc:
        if getattr(exc, "code", None) == 11000 or "duplicate" in str(exc).lower():
            try:
                existing = approved_bep20_hashes_col.find_one({"txid_normalized": normalized})
            except Exception:
                log.exception("Could not inspect duplicate EVM hash reservation")
                return False, "Database reservation failed; approval blocked for security."
            if existing and existing.get("order_id") == order_id:
                return True, ""
            return False, "এই Transaction Hash দিয়ে ইতোমধ্যে একটি Payment Approve বা Pending হয়েছে।"
        log.exception("Could not finalize EVM transaction hash lock")
        return False, "Database reservation failed; approval blocked for security."


def _promote_approved_evm_hash(order_id, tx_hash):
    """Mark a hash permanently approved only after the order status is committed."""
    normalized = str(tx_hash or "").strip().lower().removeprefix("0x")
    if not normalized:
        return False
    try:
        result = approved_bep20_hashes_col.update_one(
            {"txid_normalized": normalized, "order_id": order_id},
            {"$set": {"state": "approved", "approved_at": get_bd_time()}},
        )
        return result.matched_count == 1
    except Exception:
        # The pending lock remains in place even if this metadata promotion fails.
        log.exception("Could not mark approved EVM hash lock for order %s", order_id)
        return False


def _release_rejected_evm_hash(order_id, tx_hash):
    """Release only this order's pending lock after definitive rejection or RPC expiry."""
    normalized = str(tx_hash or "").strip().lower().removeprefix("0x")
    if not normalized:
        return
    try:
        approved_bep20_hashes_col.delete_one({
            "txid_normalized": normalized, "order_id": order_id, "state": "pending"
        })
    except Exception:
        # A retained lock is safer than making a possibly-used hash reusable.
        log.exception("Could not release rejected pending EVM hash lock for order %s", order_id)


def _new_payment_proof_code() -> str:
    """Backward-compatible wrapper; new Proof IDs are fully random uppercase alphanumeric."""
    return generate_proof_id()


async def _show_payment_proof_by_code(msg, code: str):
    """Show a sell-order proof only to its verified owner or an administrator."""
    requester_id = msg.from_user.id if msg.from_user else None
    admin_request = bool(requester_id is not None and is_admin(requester_id))

    # Proof lookup is private-chat only. A publicly shared code must never
    # expose a payment screenshot in a group or channel.
    if not msg.chat or msg.chat.type != "private":
        return await msg.reply_text(
            "🔒 নিরাপত্তার জন্য Payment Proof শুধু Bot-এর Private Chat-এ দেখা যাবে।"
        )

    record = payment_proofs_col.find_one({"$or": [{"proof_id": code.upper()}, {"proof_code": code.upper()}]})
    if not record:
        return await msg.reply_text(
            "❌ Proof ID পাওয়া যায়নি অথবা এটি দেখার অনুমতি আপনার নেই।"
        )

    # Confirm that the proof belongs to a real sell order and that the owner
    # recorded in the proof matches the owner recorded in the order itself.
    order_id = record.get("order_id")
    sell_order = orders_col.find_one(
        {"id": order_id}, {"id": 1, "order_id": 1, "user_id": 1, "status": 1}
    )
    if not sell_order:
        return await msg.reply_text(
            "❌ Proof ID পাওয়া যায়নি অথবা এটি দেখার অনুমতি আপনার নেই।"
        )

    owner_id = sell_order.get("user_id")
    if record.get("user_id") != owner_id:
        log.warning("Payment proof ownership mismatch for order #%s", order_id)
        return await msg.reply_text(
            "❌ Proof ID পাওয়া যায়নি অথবা এটি দেখার অনুমতি আপনার নেই।"
        )

    if not admin_request and requester_id != owner_id:
        # Same response as an unknown code, so other users cannot probe IDs.
        return await msg.reply_text(
            "❌ Proof ID পাওয়া যায়নি অথবা এটি দেখার অনুমতি আপনার নেই।"
        )

    if not record.get("photo_file_id"):
        return await msg.reply_text(
            "⚠️ এই Order-এর Proof Photo বর্তমানে পাওয়া যাচ্ছে না।"
        )

    return await msg.reply_photo(
        photo=record["photo_file_id"],
        caption=(
            f"🔎 <b>Payment Proof Found</b>\n\n"
            f"🧾 Proof ID: <code>{escape(str(record['proof_code']))}</code>\n"
            f"📦 Order ID: <code>#{escape(order_public_id(sell_order))}</code>\n"
            f"📌 Status: <b>{escape(str(record.get('status', 'Paid')))}</b>"
        ),
        parse_mode="HTML",
    )


def _auto_chain_verifier(network: str):
    return {"BEP-20": verify_bep20_usdt, "Polygon": verify_polygon_usdt, "Plasma": verify_plasma_usdt}.get(network)



def _format_auto_admin_notification(
    *, network, order_id, user_id, username, full_name, amount, total_bdt,
    receiving_address, tx_hash, verification=None, status, reason, timestamp,
):
    """Render automatic-order notifications in one consistent serial layout."""
    result = verification or {}
    network_labels = {
        "BEP-20": "BEP-20 (BSC / Chain ID 56)",
        "Polygon": "Polygon PoS (Chain ID 137)",
        "Plasma": "Plasma Mainnet (Chain ID 9745)",
    }
    token_contract = result.get("token_contract") or "N/A"
    sender = result.get("from_address") or "N/A"
    confirmations = result.get("confirmations")
    if confirmations is None:
        confirmations = "N/A"
    safe_status = escape(str(status))
    return (
        f"🌐 <b>{escape(str(network))} ORDER — {safe_status}</b>\n"
        f"📦 <b>Order ID:</b> <code>#{escape(str(order_id))}</code>\n\n"
        "👤 <b>USER INFORMATION-</b>\n\n"
        f"🆔 User ID: <code>{escape(str(user_id or 'N/A'))}</code>\n"
        f"🏷️ Username: <b>@{escape(str(username or 'N/A').lstrip('@'))}</b>\n"
        f"👤 Name: <b>{escape(str(full_name or 'N/A'))}</b>\n\n"
        "💰 <b>PAYMENT INFORMATION-</b>\n\n"
        f"💵 Amount: <code>{escape(str(amount if amount is not None else 'N/A'))} USDT</code>\n"
        f"💴 Total BDT: <code>৳{escape(str(total_bdt if total_bdt is not None else 'N/A'))}</code>\n\n"
        "🔍 <b>TRANSACTION VERIFICATION-</b>\n\n"
        f"🌐 Network: <b>{escape(network_labels.get(str(network), str(network)))}</b>\n"
        f"🪙 Token Contract: <code>{escape(str(token_contract))}</code>\n"
        f"📥 Receiving Address: <code>{escape(str(receiving_address or 'N/A'))}</code>\n"
        f"🔢 Confirmations: <code>{escape(str(confirmations))}</code>\n\n"
        "🔗 <b>TRANSACTION DETAILS-</b>\n\n"
        f"📤 Sender: <code>{escape(str(sender))}</code>\n"
        f"🔗 TxID/Hash:\n{tx_explorer_link(network, tx_hash)}\n\n"
        "📋 <b>FINAL RESULT-</b>\n\n"
        f"📌 Status: <b>{safe_status}</b>\n"
        f"💬 Reason: {escape(str(reason or 'Verification result unavailable.'))}\n"
        f"⏱️ Time: <code>{escape(str(timestamp or 'N/A'))}</code>"
    )



