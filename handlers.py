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

    from handlers_part2 import _handle_callback_part2

    return await _handle_callback_part2(update, context)


# Import remaining handlers & helpers defined in handlers_part2
from handlers_part2 import *  # noqa: E402, F401, F403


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



async def _send_auto_order_admin_notification(bot, notification_text: str, order_id):
    """Send formatted admin notice; retry as plain text if Telegram rejects HTML."""
    try:
        await bot.send_message(ADMIN_ID, notification_text, parse_mode="HTML")
        return True
    except Exception:
        log.exception(
            "HTML admin notification failed for automatic order #%s; retrying plain text",
            order_id,
        )

    # Preserve explorer destinations when falling back from Telegram HTML.
    plain_text = re.sub(
        r'<a\s+href="([^"]+)">(.+?)</a>',
        lambda match: f"{re.sub(r'<[^>]+>', '', match.group(2))} ({match.group(1)})",
        notification_text, flags=re.I | re.S,
    )
    plain_text = re.sub(r"</?(?:b|strong|i|em|u|s|code|pre)>", "", plain_text, flags=re.I)
    plain_text = unescape(plain_text)
    try:
        await bot.send_message(ADMIN_ID, plain_text)
        return True
    except Exception:
        log.exception("Plain-text admin notification also failed for automatic order #%s", order_id)
        return False



def _format_auto_rejection_caption(order_id, reason: str, network: str | None = None, tx_hash: str | None = None) -> str:
    """Build a consistent, readable user-facing auto-verification rejection."""
    raw = str(reason or "Transaction যাচাই করা যায়নি।").strip()
    low = raw.casefold()
    title = "Payment Verification Failed — Order Rejected"

    not_found_terms = (
        "transaction পাওয়া যায়নি", "transaction পাওয়া যায়নি", "transaction খুঁজে পাওয়া যায়নি",
        "transaction খুঁজে পাওয়া যায়নি", "transaction not found", "hash not found",
        "txid not found", "transaction does not exist", "not found on chain",
        "লেনদেন পাওয়া যায়নি", "লেনদেন পাওয়া যায়নি", "committed হয়নি বা পাওয়া যায়নি",
        "committed হয়নি", "committed হয়নি",
        "এই transaction hash-এ কোনো transaction পাওয়া যায়নি",
        "এই transaction hash-এ কোনো transaction পাওয়া যায়নি",
    )
    fake_token_terms = (
        "coin সঠিক নয়", "coin সঠিক নয়", "ভুল token", "unsupported token",
        "token contract", "usdt পাঠানো হয়নি", "usdt পাঠানো হয়নি",
        "official usdt", "metadata object", "অন্য token", "অন্য টোকেন",
    )
    if any(term in low for term in not_found_terms):
        reason_lines = "• এই TxID/Transaction Hash-এ কোনো Transaction পাওয়া যায়নি।\n• TxID এবং নির্বাচিত Network সঠিক কি না যাচাই করুন।"
    elif any(term in low for term in fake_token_terms):
        reason_lines = "• পাঠানো Token টি Supported USDT নয়।\n• নির্বাচিত Network-এর Official USDT Contract/Asset পাওয়া যায়নি।"
    else:
        amount_match = re.search(
            r"(?:প্রয়োজন|প্রয়োজন)\s*([0-9]+(?:\.[0-9]+)?)\s*USDT\s*[,;। ]+"
            r"(?:পাওয়া গেছে|পাওয়া গেছে)\s*([0-9]+(?:\.[0-9]+)?)\s*USDT",
            raw, re.IGNORECASE,
        )
        if amount_match:
            expected, actual = amount_match.groups()
            selected = ""
            # Amount in this sell flow is the expected amount; retain explicit details.
            reason_lines = (
                "• Amount সঠিক নয়।\n"
                f"• প্রয়োজন {expected} USDT.\n"
                f"• Transaction থেকে পাওয়া গেছে {actual} USDT."
            )
        elif any(term in low for term in ("already approved", "ইতোমধ্যে", "পুনরায় ব্যবহার")):
            reason_lines = "• এই Transaction ইতোমধ্যে একটি Order-এ ব্যবহার করা হয়েছে।"
        elif any(term in low for term in ("receiving address", "recipient", "প্রাপক ঠিকানা")):
            reason_lines = "• Transaction-এর Receiving Address সঠিক নয়।"
        elif any(term in low for term in ("confirmation", "confirmations")):
            reason_lines = "• Transaction-এ প্রয়োজনীয় Confirmation এখনো পাওয়া যায়নি।"
        else:
            # Keep the verifier's useful detail, but present it as a clean bullet.
            clean = raw.rstrip(" .।")
            reason_lines = f"• {escape(clean)}।"

    return (
        f"📦 Order ID: <code>#{escape(str(order_id))}</code>\n"
        f"🌐 Network: <b>{escape(str(network or 'EVM'))}</b>\n"
        f"🔗 TxID: {tx_explorer_link(network, tx_hash)}\n\n"
        f"❌ <b>{title}</b>\n\n"
        "💬 <b>Reason:</b>\n"
        f"{reason_lines}\n\n"
        "💥 তাই সঠিক তথ্য দিয়ে আবার Order করুন।"
    )


def _extract_photo_file_id(raw_value: str) -> str | None:
    """Extract Telegram photo file_id from a `Photo [File ID: ...]` string."""
    match = re.search(r"Photo \[File ID: ([A-Za-z0-9_-]+)\]", raw_value or "")
    return match.group(1) if match else None


async def _send_media_by_type(bot, chat_id: int, media_file_id: str, media_type: str | None):
    """Send stored media attachment by media_type."""
    senders = {
        "photo": bot.send_photo,
        "video": bot.send_video,
        "document": bot.send_document,
        "animation": bot.send_animation,
        "audio": bot.send_audio,
        "voice": bot.send_voice,
        "video_note": bot.send_video_note,
        "sticker": bot.send_sticker,
    }
    sender = senders.get(media_type or "")
    if not sender:
        return

    if media_type == "photo":
        await sender(chat_id=chat_id, photo=media_file_id)
    elif media_type == "video":
        await sender(chat_id=chat_id, video=media_file_id)
    elif media_type == "document":
        await sender(chat_id=chat_id, document=media_file_id)
    elif media_type == "animation":
        await sender(chat_id=chat_id, animation=media_file_id)
    elif media_type == "audio":
        await sender(chat_id=chat_id, audio=media_file_id)
    elif media_type == "voice":
        await sender(chat_id=chat_id, voice=media_file_id)
    elif media_type == "video_note":
        await sender(chat_id=chat_id, video_note=media_file_id)
    elif media_type == "sticker":
        await sender(chat_id=chat_id, sticker=media_file_id)




async def _edit_message_paid_status(message, status_suffix: str):
    """Append payment status note to a text or caption message."""
    try:
        if message.text:
            await message.edit_text(f"{message.text}\n\n{status_suffix}", reply_markup=None)
        elif message.caption:
            await message.edit_caption(caption=f"{message.caption}\n\n{status_suffix}", reply_markup=None)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Payment Numbers & Payout Helpers
# ---------------------------------------------------------------------------

def get_active_saved_payment_methods(user_id: int):
    """Return active mobile payout methods that have a valid saved number.

    Recharge and Bangla QR are intentionally excluded here: they are payout
    choices, but they do not satisfy the mandatory saved-mobile-number gate.
    """
    active = {str(method).strip().casefold() for method in get_active_payout_methods()}
    user_doc = users_col.find_one({"user_id": user_id}, {"payment_numbers": 1}) or {}
    saved_numbers = user_doc.get("payment_numbers") or {}

    available = []
    for method in PAYMENT_NUMBER_METHODS:
        number = re.sub(r"[\s-]", "", str(saved_numbers.get(method) or ""))
        if method.casefold() in active and BD_PHONE_PATTERN.fullmatch(number):
            available.append(method)
    return available


async def prompt_for_active_payout_number(msg, user_id: int):
    return await msg.reply_text(
        "⚠️ <b>Sell Order করার আগে গুরুত্বপূর্ণ নির্দেশনা</b>\n\n"
        "📌 <b>Number Save করতে নিচের ধাপগুলো অনুসরণ করুন:</b>\n\n"
        "১. নিচের Menu বাটন থেকে <b>'👤 My Profile'</b> এ ক্লিক করুন\n"
        "২. <b>'💳 My Payment Numbers'</b> নির্বাচন করুন।\n"
        "৩. আপনার Payment Number Save করুন।\n\n"
        "✅ Number Save করা সম্পন্ন হলে Sell Order করতে পারবেন।",
        parse_mode="HTML",
    )


def get_saved_payment_number(user_id: int, method: str):
    user_doc = users_col.find_one({"user_id": user_id}, {"payment_numbers": 1})
    numbers = (user_doc or {}).get("payment_numbers") or {}
    return numbers.get(method, "")


def payment_numbers_keyboard(user_id: int):
    user_doc = users_col.find_one({"user_id": user_id}, {"payment_numbers": 1})
    numbers = (user_doc or {}).get("payment_numbers") or {}
    rows = []
    for method in PAYMENT_NUMBER_METHODS:
        saved = numbers.get(method)
        label = f"✏️ Edit {method}" if saved else f"➕ Add {method}"
        rows.append([InlineKeyboardButton(label, callback_data=f"payment_number_edit:{method}")])
    rows.append([InlineKeyboardButton("✕ Close", callback_data="payment_numbers_close")])
    return InlineKeyboardMarkup(rows)


async def show_payment_numbers(target, user_id: int, context=None, notice: str = ""):
    user_doc = users_col.find_one({"user_id": user_id}, {"payment_numbers": 1})
    numbers = (user_doc or {}).get("payment_numbers") or {}
    lines = [
        "💳 <b>My Payment Numbers</b>",
        "",
        "আপনার প্রতিটি পেমেন্ট মেথডের নম্বর আলাদাভাবে সংরক্ষণ করুন।",
        "",
    ]
    for method in PAYMENT_NUMBER_METHODS:
        number = numbers.get(method)
        display = f"<code>{escape(number)}</code>" if number else "<i>Not added</i>"
        lines.append(f"• <b>{method}:</b> {display}")
    if notice:
        lines.extend(["", f"✅ {escape(notice)}"])

    text = "\n".join(lines)
    markup = payment_numbers_keyboard(user_id)
    ui = context.user_data.get("payment_numbers_ui") if context else None
    if ui:
        try:
            await context.bot.edit_message_text(
                chat_id=ui["chat_id"],
                message_id=ui["message_id"],
                text=text,
                parse_mode="HTML",
                reply_markup=markup,
            )
            return
        except Exception:
            context.user_data.pop("payment_numbers_ui", None)

    sent = await target.reply_text(text, parse_mode="HTML", reply_markup=markup)
    if context:
        context.user_data["payment_numbers_ui"] = {
            "chat_id": sent.chat_id,
            "message_id": sent.message_id,
        }


async def show_payment_method_again(user_id: int, context, pending_action: dict):
    action_type = pending_action.get("type")
    action_id = int(pending_action.get("id"))
    ui = context.user_data.pop("payment_number_return_ui", None)
    context.user_data.pop("payment_number_return", None)
    context.user_data.pop("payment_number_method", None)
    context.user_data.pop("step", None)

    if action_type == "sell":
        row = orders_col.find_one({"id": action_id, "user_id": user_id, "status": "approved_pending_payout"})
        if not row:
            return await context.bot.send_message(
                user_id,
                "❌ Sell order পাওয়া যায়নি। Order History থেকে অবস্থা দেখুন।",
                reply_markup=main_menu(),
            )
        if not cancel_order_payout_atomic(action_id, user_id):
            return await context.bot.send_message(
                user_id, "⚠️ আগের payout-এর wallet adjustment নিরাপদে বাতিল করা যায়নি। Admin-এর সাথে যোগাযোগ করুন।",
                reply_markup=main_menu(),
            )
        context.user_data.update({"payout_order_id": action_id, "payout": ""})
        prompt = (
            f"📦 <b>Order ID:</b> <code>#{action_id}</code>\n"
            f"💰 <b>Amount:</b> <code>{row.get('amount', '0')} USDT</code>\n\n"
            "✅ নম্বরটি সফলভাবে সেভ হয়েছে।\n"
            "এবার নিচের বাটন থেকে আপনার <b>Payout Method</b> নির্বাচন করুন:"
        )
        prefix = "payout"
    elif action_type == "withdraw":
        prompt = (
            f"🏧 <b>Withdraw ID:</b> <code>#{action_id}</code>\n"
            f"💰 <b>Requested:</b> ৳<code>{context.user_data.get('withdraw_amount', '0')}</code>\n\n"
            "✅ নম্বরটি সফলভাবে সেভ হয়েছে।\n"
            "এবার নিচের বাটন থেকে আপনার <b>Payout Method</b> নির্বাচন করুন:"
        )
        prefix = "wpayout"
    else:
        return await context.bot.send_message(user_id, "✅ নম্বরটি সেভ হয়েছে।", reply_markup=main_menu(user_id if is_admin(user_id) else None))

    keyboard = create_payout_menu(prefix, action_id, user_id)
    rows = list(keyboard.inline_keyboard)
    rows.append([InlineKeyboardButton("✕ Cancel", callback_data="cancel")])
    keyboard = InlineKeyboardMarkup(rows)

    if ui:
        try:
            return await context.bot.edit_message_text(
                chat_id=ui["chat_id"],
                message_id=ui["message_id"],
                text=prompt,
                parse_mode="HTML",
                reply_markup=keyboard,
            )
        except Exception:
            log.exception("Could not restore payout method selection message")

    return await context.bot.send_message(user_id, prompt, parse_mode="HTML", reply_markup=keyboard)


async def submit_sell_payout_number(oid: int, number: str, user_id: int, context):
    row = orders_col.find_one({"id": oid, "user_id": user_id})
    if not row:
        clear_user_state(context)
        return await context.bot.send_message(
            user_id,
            "❌ অর্ডারটি পাওয়া যায়নি। প্রয়োজনে সাপোর্টে যোগাযোগ করুন।",
            reply_markup=main_menu(),
        )
    orders_col.update_one(
        {"id": oid, "user_id": user_id},
        {"$set": {"payout_number": number, "status": "approved_pending_payment"}},
    )
    row = orders_col.find_one({"id": oid, "user_id": user_id})
    admin_txt = (
        f"💸 <b>Pending Payment — Order ID <code>#{order_public_id(row)}</code></b>\n"
        f"👤 User ID: <code>{row['user_id']}</code>\n"
        f"💰 Amount: <code>{row['amount']} USDT</code>\n"
        f"💵 Total: ৳<code>{row['total_bdt']}</code>\n"
        f"💳 Payout: <b>{row['payout']}</b>\n"
        f"📱 Number: <code>{escape(row['payout_number'])}</code>\n"
        f"⏱️ Time: <i>{row['created_at']}</i>"
    )
    try:
        await context.bot.send_message(
            ADMIN_ID,
            admin_txt,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("💸 Confirm Payment Sent", callback_data=f"paid:{oid}")],
                [InlineKeyboardButton("📱 Request New Payment Details", callback_data=f"req_alt:{oid}")],
            ]),
        )
        await context.bot.send_message(
            ADMIN_ID,
            "⚙️ Admin menu refreshed 🔄.",
            reply_markup=get_dynamic_admin_menu(ADMIN_ID),
        )
    except Exception:
        log.exception("Could not notify admin about payout number for order %s", oid)

    clear_user_state(context)
    return await context.bot.send_photo(
        chat_id=user_id,
        photo=PHOTO_NUMBER_SUBMITTED,
        caption=(
            f"📦 Order ID: <code>#{order_public_id(row)}</code>\n"
            f"💳 Payout: <b>{escape(row['payout'])}</b> (<code>{escape(number)}</code>)\n\n"
            "✅ আপনার অর্ডার সফলভাবে জমা হয়েছে।\n"
            "⏳ অ্যাডমিন পেমেন্ট পাঠানো পর্যন্ত অপেক্ষা করুন।"
        ),
        parse_mode="HTML",
        reply_markup=main_menu(),
    )


async def submit_withdraw_request(user, context, wid: int, method: str, number: str, *, is_photo: bool = False):
    if method == "Bangla QR":
        if not is_photo or not _extract_photo_file_id(number):
            return await context.bot.send_message(user.id, "❌ Bangla QR Withdrawal-এর জন্য QR Code-এর Photo প্রয়োজন।")
    elif not BD_PHONE_PATTERN.fullmatch(re.sub(r"[\s-]", "", str(number or ""))):
        return await context.bot.send_message(user.id, "❌ সঠিক বাংলাদেশি মোবাইল নম্বর দিন।")

    w_amount = context.user_data.get("withdraw_final_amount")
    w_wallet_diff = context.user_data.get("withdraw_wallet_diff", "+0")
    if not wid or not w_amount:
        clear_user_state(context)
        return await context.bot.send_message(
            user.id,
            "❌ Withdraw session পাওয়া যায়নি। আবার চেষ্টা করুন।",
            reply_markup=main_menu(),
        )

    diff_val = Decimal(str(w_wallet_diff).replace("+", "")) if w_wallet_diff != "0" else Decimal("0")
    requested_amount = Decimal(str(context.user_data.get("withdraw_amount", w_amount)).replace(",", ""))
    reserved_debit = requested_amount - diff_val
    if reserved_debit <= 0:
        clear_user_state(context)
        return await context.bot.send_message(
            user.id, "❌ Withdraw amount invalid। আবার চেষ্টা করুন।", reply_markup=main_menu()
        )

    withdrawal_doc = {
        "id": wid,
        "withdrawal_id": generate_withdrawal_id(),
        "log_id": register_transaction_log("withdrawal", user.id, user.username, user.full_name, wid, amount=w_amount, network=method, status="pending"),
        "user_id": user.id,
        "username": user.username or "",
        "amount": w_amount,
        "requested_amount": str(requested_amount),
        "method": method,
        "number": number,
        "wallet_diff": w_wallet_diff,
        "reserved_amount": str(reserved_debit),
        "balance_reserved": True,
        "status": "pending",
        "created_at": get_bd_time(),
    }
    if not reserve_wallet_and_create_withdrawal(
        user.id, reserved_debit, f"withdrawal:{wid}:reserve", withdrawal_doc
    ):
        clear_user_state(context)
        return await context.bot.send_message(
            user.id,
            "❌ Withdraw request নিরাপদে সম্পন্ন করা যায়নি। Wallet balance পুনরায় যাচাই করুন; প্রয়োজনে Support-এ যোগাযোগ করুন।",
            reply_markup=main_menu(),
        )

    withdrawal_display_id = withdrawal_public_id(withdraw_requests_col.find_one({"id": wid}) or {"id": wid})
    wallet_diff_info = f" | Wallet: {w_wallet_diff}৳" if w_wallet_diff != "+0" else ""
    admin_w_msg = (
        f"🏧 <b>Wallet Withdraw Request <code>#{withdrawal_display_id}</code>!</b>\n\n"
        f"👤 User ID: <code>{user.id}</code>\n"
        f"🏷️ Username: <b>@{escape(user.username or 'N/A')}</b>\n"
        f"💰 Amount: ৳<b>{w_amount} BDT</b>{wallet_diff_info}\n"
        f"🌐 Method: <b>{escape(method)}</b>\n"
        f"📱 Number: <code>{escape(number)}</code>\n"
        f"📌 Status: <code>pending</code>\n"
        f"⏱️ Time: <i>{get_bd_time()}</i>"
    )
    admin_kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Paid", callback_data=f"w_paid:{wid}"),
        InlineKeyboardButton("❌ Reject Request", callback_data=f"w_reject:{wid}"),
    ]])

    try:
        photo_id = _extract_photo_file_id(number) if is_photo else None
        if photo_id:
            await context.bot.send_photo(ADMIN_ID, photo_id, caption=admin_w_msg, parse_mode="HTML", reply_markup=admin_kb)
        else:
            await context.bot.send_message(ADMIN_ID, admin_w_msg, parse_mode="HTML", reply_markup=admin_kb)
        await context.bot.send_message(
            ADMIN_ID,
            "📊 Admin menu refreshed.",
            reply_markup=get_dynamic_admin_menu(ADMIN_ID),
        )
    except Exception:
        log.exception("Could not notify admin about withdraw request %s", wid)

    clear_user_state(context)
    if is_photo:
        return await context.bot.send_photo(
            chat_id=user.id,
            photo=PHOTO_WITHDRAWAL_NUMBER_SUBMITTED,
            caption=(
                f"🏧 Withdraw ID: <code>#{withdrawal_display_id}</code>\n"
                f"💳 Payout : <b>{method}</b> (🖼️ [QR Code])\n\n"
                "✅ Successfully submitted.\n"
                "⏳ Waiting for admin's Payment...\n"
                "🔸দয়া করে কিছুক্ষণ অপেক্ষা করুন 🙏"
            ),
            parse_mode="HTML",
            reply_markup=main_menu(),
        )

    return await context.bot.send_photo(
        chat_id=user.id,
        photo=PHOTO_WITHDRAWAL_NUMBER_SUBMITTED,
        caption=(
            f"🏧 Withdraw ID: <code>#{withdrawal_display_id}</code>\n"
            f"💳 Payout: <b>{escape(method)}</b> (<code>{escape(number)}</code>)\n\n"
            "✅ আপনার Withdraw request সফলভাবে জমা হয়েছে।\n"
            "⏳ অ্যাডমিন পেমেন্ট পাঠানো পর্যন্ত অপেক্ষা করুন।"
        ),
        parse_mode="HTML",
        reply_markup=main_menu(),
    )




def _rpc_pending_expiry_for_row(row):
    """Return the effective two-minute RPC deadline, including legacy rows."""
    def parse_datetime(value):
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            try:
                parsed = datetime.strptime(str(value), "%Y-%m-%d %I:%M:%S %p")
            except (TypeError, ValueError):
                return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=BD_TZ)
        return parsed

    started_at = parse_datetime(row.get("rpc_pending_started_at") or row.get("created_at"))
    stored_expiry = parse_datetime(row.get("rpc_pending_expires_at"))

    # Enforce the new 2-minute cap even for orders created by an older release
    # that stored a 5/15-minute expiry. Do not extend a stricter existing expiry.
    if started_at is not None:
        hard_deadline = started_at + timedelta(minutes=2)
        return min(stored_expiry, hard_deadline) if stored_expiry else hard_deadline
    if stored_expiry is not None:
        return stored_expiry

    # Fail closed: malformed legacy timestamps must not hold a hash reservation.
    return datetime.min.replace(tzinfo=BD_TZ)


async def _expire_rpc_pending_order(application, row):
    """Expire unresolved RPC verification after 2 minutes; then finalize as rejected."""
    oid = row.get("id")
    txid = row.get("txid")
    now = datetime.now(BD_TZ)
    expires_at = _rpc_pending_expiry_for_row(row)
    if now < expires_at:
        # Backfill legacy pending orders once so the indexed expiry sweep does
        # not repeatedly scan the same pre-R9.3 rows.
        if not row.get("rpc_pending_expires_at"):
            started_at = expires_at - timedelta(minutes=2)
            orders_col.update_one(
                {"id": oid, "status": "pending_verification",
                 "rpc_pending_expires_at": {"$exists": False}},
                {"$set": {
                    "rpc_pending_started_at": started_at.isoformat(),
                    "rpc_pending_expires_at": expires_at.isoformat(),
                }},
            )
        return False
    reason = "RPC verification ২ মিনিটের মধ্যে সম্পন্ন হয়নি। অনুগ্রহ করে একই Transaction-এর TxID দিয়ে নতুন করে চেষ্টা করুন।"
    changed = orders_col.update_one(
        {"id": oid, "status": "pending_verification"},
        {"$set": {
            "status": "rejected",
            "rpc_pending_expired": True,
            "rpc_pending_expired_at": get_bd_time(),
            "reject_reason": reason,
            "auto_rejected": True,
            "bep20_verification_pending": False,
        }, "$unset": {"verification_lease_token": "", "verification_lease_until": ""}},
    )
    if changed.modified_count != 1:
        return False
    _release_rejected_evm_hash(oid, txid)
    network = row.get("network", "EVM")
    linked_tx = tx_explorer_link(network, txid)
    try:
        await application.bot.send_message(
            row["user_id"],
            f"⌛ <b>Verification Timeout — Order ID #{escape(str(order_public_id(row)))}</b>\n\n"
            f"🌐 Network: <b>{escape(str(network))}</b>\n"
            f"🔗 TxID: {linked_tx}\n\n"
            "RPC verification ২ মিনিটের মধ্যে সম্পন্ন হয়নি। "
            "অনুগ্রহ করে আবার চেষ্টা করুন।",
            parse_mode="HTML",
            reply_markup=main_menu(),
        )
    except Exception:
        log.exception("Could not send RPC timeout notice to user for order #%s", oid)
    try:
        await _send_auto_order_admin_notification(
            application.bot,
            f"⌛ <b>RPC PENDING EXPIRED</b>\n"
            f"📦 Order ID: <code>#{escape(str(order_public_id(row)))}</code>\n"
            f"👤 User ID: <code>{escape(str(row.get('user_id')))}</code>\n"
            f"🌐 Network: <b>{escape(str(network))}</b>\n"
            f"🔗 TxID: {linked_tx}\n"
            f"📌 Status: <b>Expired — retry allowed</b>\n"
            f"⏱️ Time: <code>{escape(get_bd_time())}</code>",
            oid,
        )
    except Exception:
        log.exception("Could not send RPC timeout admin notice for order #%s", oid)
    return True




async def rpc_pending_expiry_worker(application):
    """Dedicated fast sweeper: expire unresolved EVM RPC attempts at the 2-minute deadline."""
    while True:
        try:
            now_iso = datetime.now(BD_TZ).isoformat()
            expired_rows = list(orders_col.find({
                "network": {"$in": ["BEP-20", "Polygon", "Plasma"]},
                "status": "pending_verification",
            }).sort("created_at", 1).limit(100))
            for row in expired_rows:
                await _expire_rpc_pending_order(application, row)
        except Exception:
            log.exception("RPC pending expiry worker failed")
        await asyncio.sleep(5)

async def bep20_auto_verification_worker(application):
    """Recheck automatic-chain orders until final approval or rejection.

    ``pending_verification`` is an internal retry/lease state only. It is not
    an Admin or user decision and must never be presented as an Approve option.
    """
    while True:
        try:
            expiry_rows = list(orders_col.find({
                "network": {"$in": ["BEP-20", "Polygon", "Plasma"]},
                "status": "pending_verification",
                "$or": [
                    {"rpc_pending_expires_at": {"$lte": datetime.now(BD_TZ).isoformat()}},
                    {"rpc_pending_expires_at": {"$exists": False}},
                ],
            }).limit(50))
            for expired_row in expiry_rows:
                await _expire_rpc_pending_order(application, expired_row)

            pending_rows = list(orders_col.find({
                "network": {"$in": ["BEP-20", "Polygon", "Plasma"]},
                "status": "pending_verification",
                "$or": [
                    {"verification_lease_until": {"$exists": False}},
                    {"verification_lease_until": {"$lt": datetime.now(BD_TZ).isoformat()}},
                ],
            }).sort("created_at", 1).limit(20))
            for row in pending_rows:
                if await _expire_rpc_pending_order(application, row):
                    continue
                lease_token = secrets.token_urlsafe(18)
                claim = orders_col.update_one({
                    "id": row["id"], "status": "pending_verification",
                    "$or": [
                        {"verification_lease_until": {"$exists": False}},
                        {"verification_lease_until": {"$lt": datetime.now(BD_TZ).isoformat()}},
                    ],
                }, {"$set": {
                    "verification_lease_token": lease_token,
                    "verification_lease_until": (datetime.now(BD_TZ) + timedelta(seconds=90)).isoformat(),
                    "verification_claimed_at": get_bd_time(),
                }})
                if claim.modified_count != 1:
                    continue
                lease_guard = {"id": row["id"], "status": "pending_verification",
                               "verification_lease_token": lease_token}
                verifier = _auto_chain_verifier(row.get("network"))
                result = await asyncio.to_thread(verifier, row.get("txid"), row.get("amount"), row.get("address"))
                latest_pending = orders_col.find_one({"id": row["id"], "status": "pending_verification"}) or row
                if await _expire_rpc_pending_order(application, latest_pending):
                    continue
                if result["status"] == "pending":
                    orders_col.update_one(
                        lease_guard,
                        {"$set": {
                            "bep20_verification": result,
                            "bep20_verification_pending": True,
                            "bep20_last_checked_at": get_bd_time(),
                        }, "$unset": {"verification_lease_token": "", "verification_lease_until": ""}},
                    )
                    continue

                if result["status"] == "verified":
                    reserved, reserve_reason = _reserve_verified_evm_hash(
                        row["id"], row.get("user_id"), row.get("network"), row.get("txid")
                    )
                    if not reserved:
                        if "Database reservation failed" in reserve_reason:
                            # A database outage is not evidence of an invalid payment.
                            # Preserve the order and retry when the registry is available.
                            orders_col.update_one(
                                lease_guard,
                                {"$set": {
                                    "status": "pending_verification",
                                    "bep20_verification_pending": True,
                                    "bep20_reservation_error": reserve_reason,
                                    "bep20_last_checked_at": get_bd_time(),
                                }, "$unset": {"verification_lease_token": "", "verification_lease_until": ""}},
                            )
                        else:
                            rejected_result = {**result, "status": "rejected", "reason": reserve_reason}
                            rejected_at = get_bd_time()
                            rejected_change = orders_col.update_one(
                                lease_guard,
                                {"$set": {
                                    "status": "rejected",
                                    "reject_reason": reserve_reason,
                                    "rejected_at": rejected_at,
                                    "auto_rejected": True,
                                    "bep20_verification": rejected_result,
                                    "bep20_verification_pending": False,
                                }, "$unset": {"verification_lease_token": "", "verification_lease_until": ""}},
                            )
                            if rejected_change.modified_count == 1:
                                try:
                                    await application.bot.send_photo(
                                        row["user_id"], PHOTO_REJECTED,
                                        caption=_format_auto_rejection_caption(row["id"], reserve_reason, row.get("network"), row.get("txid")),
                                        parse_mode="HTML", reply_markup=main_menu(),
                                    )
                                except Exception:
                                    log.exception("Could not send duplicate-hash rejection notice for order #%s", row["id"])
                                try:
                                    admin_notification = _format_auto_admin_notification(
                                        network=row.get("network", "EVM"), order_id=order_public_id(row),
                                        user_id=row.get("user_id"), username=row.get("username"),
                                        full_name=row.get("full_name") or row.get("name"),
                                        amount=row.get("amount"), total_bdt=row.get("total_bdt"),
                                        receiving_address=row.get("address"), tx_hash=row.get("txid"),
                                        verification=rejected_result, status="AUTO REJECTED ❌",
                                        reason=reserve_reason, timestamp=rejected_at,
                                    )
                                    await _send_auto_order_admin_notification(application.bot, admin_notification, row.get("id"))
                                except Exception:
                                    log.exception("Could not send duplicate-hash admin notice for order #%s", row["id"])
                                log_admin_action(
                                    0, "DR Sell Bot Auto Verifier", str(row["id"]), str(row.get("txid", "")),
                                    str(row.get("network", "EVM")) + " Auto Rejected", str(row.get("amount", "0")),
                                    str(row.get("total_bdt", "0")), audit_logs_col,
                                )
                        continue
                    changed = orders_col.update_one(
                        lease_guard,
                        {"$set": {
                            "status": "approved_pending_payout",
                            "approved_at": get_bd_time(),
                            "auto_approved": True,
                            "bep20_verification": result,
                            "bep20_verification_pending": False,
                        }, "$unset": {"verification_lease_token": "", "verification_lease_until": ""}},
                    )
                    if changed.modified_count != 1:
                        latest = orders_col.find_one({"id": row["id"]}, {"status": 1, "auto_approved": 1}) or {}
                        # Keep the pending lock on ambiguous state-update outcomes.
                        continue
                    _promote_approved_evm_hash(row["id"], row.get("txid"))
                    try:
                        await application.bot.send_photo(
                            row["user_id"], PHOTO_AUTO_APPROVED,
                            caption=(
                                f"📦 Order ID: <code>#{order_public_id(row)}</code>\n\n"
                                f"✅ <b>{escape(row.get('network', 'EVM'))} Payment Verified & Auto Approved!</b>\n"
                                "💳 এখন আপনার Payout Method নির্বাচন করুন।"
                            ),
                            parse_mode="HTML",
                            reply_markup=create_payout_menu("payout", row["id"], row["user_id"]),
                        )
                    except Exception:
                        log.exception("Could not send auto-approval notice for BEP-20 order #%s", row["id"])
                    try:
                        admin_notification = _format_auto_admin_notification(
                            network=row.get("network", "EVM"), order_id=order_public_id(row),
                            user_id=row.get("user_id"), username=row.get("username"),
                            full_name=row.get("full_name") or row.get("name"),
                            amount=row.get("amount"), total_bdt=row.get("total_bdt"),
                            receiving_address=row.get("address"), tx_hash=row.get("txid"),
                            verification=result, status="AUTO APPROVED ✅",
                            reason="Payment verified successfully.", timestamp=get_bd_time(),
                        )
                        await _send_auto_order_admin_notification(application.bot, admin_notification, row.get("id"))
                    except Exception:
                        log.exception("Could not send auto-approval admin notification for order #%s", row.get("id"))
                    log_admin_action(
                        0, "DR Sell Bot Auto Verifier", str(row["id"]), str(row.get("txid", "")),
                        str(row.get("network", "EVM")) + " Auto Approved", str(row.get("amount", "0")),
                        str(row.get("total_bdt", "0")), audit_logs_col,
                    )
                else:
                    reason = result["reason"]
                    changed = orders_col.update_one(
                        lease_guard,
                        {"$set": {
                            "status": "rejected", "reject_reason": reason,
                            "rejected_at": get_bd_time(), "auto_rejected": True,
                            "bep20_verification": result,
                            "bep20_verification_pending": False,
                        }, "$unset": {"verification_lease_token": "", "verification_lease_until": ""}},
                    )
                    if changed.modified_count != 1:
                        continue
                    _release_rejected_evm_hash(row["id"], row.get("txid"))
                    try:
                        await application.bot.send_photo(
                            row["user_id"], PHOTO_REJECTED,
                            caption=_format_auto_rejection_caption(row["id"], reason, row.get("network"), row.get("txid")),
                            parse_mode="HTML", reply_markup=main_menu(),
                        )
                    except Exception:
                        log.exception("Could not send auto-rejection notice for BEP-20 order #%s", row["id"])
                    try:
                        admin_notification = _format_auto_admin_notification(
                            network=row.get("network", "EVM"), order_id=order_public_id(row),
                            user_id=row.get("user_id"), username=row.get("username"),
                            full_name=row.get("full_name") or row.get("name"),
                            amount=row.get("amount"), total_bdt=row.get("total_bdt"),
                            receiving_address=row.get("address"), tx_hash=row.get("txid"),
                            verification=result, status="AUTO REJECTED ❌",
                            reason=reason, timestamp=get_bd_time(),
                        )
                        await _send_auto_order_admin_notification(application.bot, admin_notification, row.get("id"))
                    except Exception:
                        log.exception("Could not send auto-rejection admin notification for order #%s", row.get("id"))
                    log_admin_action(
                        0, "DR Sell Bot Auto Verifier", str(row["id"]), str(row.get("txid", "")),
                        str(row.get("network", "EVM")) + " Auto Rejected", str(row.get("amount", "0")),
                        str(row.get("total_bdt", "0")), audit_logs_col,
                    )
        except Exception:
            log.exception("BEP-20 auto verification worker failed")
        await asyncio.sleep(45)

# ---------------------------------------------------------------------------
# Callback Query Handler (Part 2)
# ---------------------------------------------------------------------------

async def _handle_callback_part2(update, context):
    q = update.callback_query
    data = q.data or ""
    uid = q.from_user.id
    admin_user = q.from_user

    # Operator selection for sell payout. Validate callback payload and use a
    # compare-and-set transition so stale/replayed buttons cannot rewrite an
    # already advanced order. Ownership is checked before the transition.
    if data.startswith("op:"):
        parts = data.split(":")
        if len(parts) != 3 or parts[1] not in {"GP", "Skito", "Teletalk", "Robi", "Banglalink", "Circle"}:
            return await q.answer("❌ Operator selection সঠিক নয়।", show_alert=True)
        try:
            oid = int(parts[2])
        except (TypeError, ValueError):
            return await q.answer("❌ Order ID সঠিক নয়।", show_alert=True)
        operator = parts[1]
        row = orders_col.find_one({"id": oid, "user_id": uid, "status": "approved_pending_payout"})
        if not row:
            return await q.answer("এই Order আর Payout Selection অবস্থায় নেই।", show_alert=True)

        updated_payout = f"{row.get('payout', '')} ({operator})"
        changed = orders_col.update_one(
            {"id": oid, "user_id": uid, "status": "approved_pending_payout"},
            {"$set": {"payout": updated_payout, "status": "approved_pending_payment",
                      "operator_selected_at": get_bd_time()}},
        )
        if changed.modified_count != 1:
            return await q.answer("এই Order ইতোমধ্যে Update হয়েছে।", show_alert=True)
        await q.answer()
        await remove_markup(q)

        admin_txt = (
            f"💸 <b>Pending Payment — Order ID <code>#{order_public_id(row)}</code></b>\n"
            f"👤 User ID: <code>{row['user_id']}</code>\n"
            f"💰 Amount: <code>{row['amount']} USDT</code>\n"
            f"💵 Total: ৳<code>{row['total_bdt']}</code>\n"
            f"💳 Payout: <b>{updated_payout}</b>\n"
            f"📱 Number: <code>{escape(row['payout_number'])}</code>\n"
            f"⏱️ Time: <i>{row['created_at']}</i>"
        )
        admin_kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("💸 Confirm Payment Sent", callback_data=f"paid:{oid}"),
            InlineKeyboardButton("📱 Request New Payment Details", callback_data=f"req_alt:{oid}"),
        ]])
        try:
            payout_num_val = row.get("payout_number", "")
            qr_file_id = _extract_photo_file_id(payout_num_val) if payout_num_val.startswith("Photo [File ID:") else None
            if qr_file_id:
                await context.bot.send_photo(ADMIN_ID, qr_file_id, caption=admin_txt, parse_mode="HTML", reply_markup=admin_kb)
            else:
                await context.bot.send_message(ADMIN_ID, admin_txt, parse_mode="HTML", reply_markup=admin_kb)
        except Exception:
            pass

        try:
            await context.bot.send_message(ADMIN_ID, "⚙️ Admin menu refreshed 🔄.", reply_markup=get_dynamic_admin_menu(ADMIN_ID))
        except Exception:
            pass

        clear_user_state(context)
        num_display = "🖼️ [QR Code]" if payout_num_val.startswith("Photo [File ID:") else f"<code>{escape(payout_num_val)}</code>"
        return await q.message.reply_photo(
            photo=PHOTO_NUMBER_SUBMITTED,
            caption=(
                f"📦 Order ID: <code>#{order_public_id(row)}</code>\n"
                f"💳 Payout : <b>{updated_payout}</b> ({num_display})\n\n"
                "✅ Successfully submitted.\n"
                "⏳ Waiting for admin's Payment...\n"
                "🔸দয়া করে কিছুক্ষণ অপেক্ষা করুন 🙏"
            ),
            parse_mode="HTML",
            reply_markup=main_menu(),
        )

    # Close FAQ message
    if data == "close_faq":
        await q.answer()
        try:
            await q.message.delete()
        except Exception:
            pass
        return

    # Automatic verification owns all order approval/rejection decisions.
    # Keep only payout confirmation as a manual admin action.
    if is_admin(uid) and ":" in data:
        parts = data.split(":")
        act = parts[0]
        oid = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else parts[1]
        if act in ("approve", "reject", "reapprove", "hard_reject"):
            await q.answer("⛔ Order verification is automatic. Manual approval/rejection is disabled.", show_alert=True)
            return
        if act != "paid":
            return
        row = orders_col.find_one({"id": oid})
        if not row:
            return
        await q.answer()

        if act == "paid" and row["status"] in ("approved_pending_payment", "approved_pending_payout", "pending"):
            if row["status"] == "paid":
                await q.answer("⚠️ অর্ডারটি ইতিমধ্যে পেইড করা হয়েছে!", show_alert=True)
                await _edit_message_paid_status(q.message, "[Status: Already Paid ✅]")
                return
            if not row.get("payout_number"):
                context.user_data["admin_missing_payout_oid"] = oid
                context.user_data["step"] = "admin_force_set_payout"
                await remove_markup(q)
                return await q.message.reply_text(
                    f"⚠️ Order ID <code>#{order_public_id(row)}</code>-এর জন্য কোনো পেমেন্ট নম্বর বা মেথড দেওয়া নেই!\n\n"
                    "🔸 দয়া করে মেথড ও নম্বরটি বা কিউআর ছবি এই ফরম্যাটে লিখে পাঠান:\n"
                    "উদাহরণ: <code>bKash 01712345678</code> বা <code>Bangla QR</code> (ছবিসহসহ)",
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✕ Cancel", callback_data="cancel")]]),
                )
            context.user_data["step"] = "admin_payment_proof_photo"
            context.user_data["admin_payment_proof_order_id"] = oid
            # Callback was already acknowledged above; do not answer it twice.
            await remove_markup(q)
            return await q.message.reply_text(
                f"🧾 <b>Payment Proof Required — Order ID #{order_public_id(row)}</b>\n\n"
                "আপনি যে Payment পাঠিয়েছেন তার একটি পরিষ্কার Screenshot/Photo দিন।\n"
                "ছবিটি শুধু Database-এ সংরক্ষিত হবে; User বা Channel-এ সরাসরি পাঠানো হবে না।\n\n"
                "ছবি জমা হলে Order Paid হবে এবং একটি Proof ID তৈরি হবে।",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✕ Cancel", callback_data="cancel")]]),
            )


# ---------------------------------------------------------------------------
# Text & Photo Sub-Handlers
# ---------------------------------------------------------------------------

async def _handle_payment_number_input(msg, user, context, text: str):
    method = context.user_data.get("payment_number_method")
    if method not in PAYMENT_NUMBER_METHODS:
        clear_user_state(context)
        return await msg.reply_text(
            "❌ Payment number session পাওয়া যায়নি। আবার My Profile থেকে চেষ্টা করুন।",
            reply_markup=main_menu(),
        )
    number = re.sub(r"[\s-]", "", text)
    if not BD_PHONE_PATTERN.fullmatch(number):
        ui = context.user_data.get("payment_numbers_ui")
        if ui:
            return await context.bot.edit_message_text(
                chat_id=ui["chat_id"],
                message_id=ui["message_id"],
                text="❌ সঠিক মোবাইল নম্বর দিন।\nউদাহরণ: <code>01712345678</code>\nআবার সঠিক নম্বরটি পাঠান।",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✕ Cancel", callback_data="payment_number_cancel")]]),
            )
        return await msg.reply_text("❌ সঠিক বাংলাদেশি মোবাইল নম্বর দিন। উদাহরণ: 01712345678")

    users_col.update_one({"user_id": user.id}, {"$set": {f"payment_numbers.{method}": number}}, upsert=True)
    pending_action = context.user_data.get("payment_number_return")
    try:
        await msg.delete()
    except Exception:
        pass

    if pending_action and pending_action.get("type") in ("sell", "withdraw"):
        return await show_payment_method_again(user.id, context, pending_action)

    context.user_data.pop("step", None)
    context.user_data.pop("payment_number_method", None)
    context.user_data.pop("payment_number_return", None)
    return await show_payment_numbers(msg, user.id, context=context, notice=f"আপনার {method} নম্বর সফলভাবে সেভ হয়েছে।")


async def _handle_reject_reason_input(msg, user, context, text: str):
    target_id = context.user_data.get("reject_target_id")
    reject_type = context.user_data.get("reject_type")
    reason_text = text.strip()
    clear_user_state(context)

    if not target_id or not reason_text:
        return await msg.reply_text(
            "❌ সেশন মেয়াদোত্তীর্ণ বা কারণ লেখা হয়নি। আবার চেষ্টা করুন।",
            reply_markup=get_dynamic_admin_menu(user.id),
        )

    if reject_type == "order":
        row = orders_col.find_one({"id": target_id})
        if not row:
            return await msg.reply_text("❌ অর্ডারটি পাওয়া যায়নি।")
        # Only an order awaiting verification can be rejected. This prevents
        # stale admin buttons from changing a paid/approved order.
        changed = orders_col.update_one(
            {"id": target_id, "status": "pending_verification"},
            {"$set": {"status": "rejected", "reject_reason": reason_text, "rejected_at": get_bd_time()}},
        )
        if changed.modified_count != 1:
            return await msg.reply_text(
                f"⚠️ Order #{target_id} আর Pending Verification অবস্থায় নেই। Status পরিবর্তন করা হয়নি।",
                reply_markup=get_dynamic_admin_menu(user.id),
            )
        log_admin_action(
            user.id,
            user.username or user.full_name,
            str(target_id),
            str(row.get("txid", "N/A")),
            "Rejected with Reason",
            str(row.get("amount", "0")),
            str(row.get("total_bdt", "0")),
            audit_logs_col,
        )
        try:
            rej_msg = (
                f"❌ <b>Order Status Update (Rejected)</b>\n\n"
                f"📦 Order ID : <code>#{order_public_id(row)}</code>\n"
                f"💰 USDT : <code>{row['amount']}$</code>\n"
                f"💵 BDT : ৳<code>{row['total_bdt']}</code>\n"
                f"🌐 Method : <b>{row['network']}</b>\n"
                f"📌 Status : <code>Rejected ❌</code>\n"
                f"💬 Reason : <b>{escape(reason_text)}</b>\n"
                f"⏱️ Time : <i>{get_bd_time()}</i>"
            )
            sent_msg = await context.bot.send_message(chat_id=CHANNEL_ID, text=rej_msg, parse_mode="HTML")
            orders_col.update_one({"id": target_id}, {"$set": {"channel_msg_id": sent_msg.message_id}})
        except Exception as exc:
            log.error("Failed to post reject to channel: %s", exc)
        try:
            await context.bot.send_photo(
                chat_id=row["user_id"],
                photo=PHOTO_REJECTED,
                caption=f"💬 <b>ⒹⓇ Reply</b>\n\n📦 Order <code>#{target_id}</code>\n\n🚫 Your order has been rejected!\n💬 <b>কারণ:</b> {escape(reason_text)}",
                parse_mode="HTML",
            )
        except Exception:
            pass
        return await msg.reply_text(
            f"Order <code>#{target_id}</code> Rejected with reason successfully.",
            parse_mode="HTML",
            reply_markup=get_dynamic_admin_menu(user.id),
        )

    w_row = withdraw_requests_col.find_one({"id": target_id})
    if not w_row:
        return await msg.reply_text("❌ উইথড্র রিকোয়েস্টটি পাওয়া যায়নি।")
    if not reject_withdrawal_and_refund(target_id, reason_text):
        return await msg.reply_text(
            f"⚠️ Withdraw #{target_id} reject/refund transaction সম্পন্ন হয়নি। Database ও wallet ledger যাচাই না করে আবার চেষ্টা করবেন না।",
            reply_markup=get_dynamic_admin_menu(user.id),
        )
    log_admin_action(
        user.id,
        user.username or user.full_name,
        str(target_id),
        "N/A",
        "Withdraw Rejected with Reason",
        "0",
        "0",
        audit_logs_col,
    )
    try:
        w_rej_msg = (
            f"❌ <b>Withdraw Status Update (Rejected)</b>\n\n"
            f"🏧 Withdraw ID : <code>#{withdrawal_public_id(w_row)}</code>\n"
            f"💵 Amount : ৳<code>{w_row['amount']}</code>\n"
            f"💳 Method : <b>{w_row['method']}</b>\n"
            f"📌 Status : <code>Rejected ❌</code>\n"
            f"💬 Reason : <b>{escape(reason_text)}</b>\n"
            f"⏱️ Time : <i>{get_bd_time()}</i>"
        )
        await context.bot.send_message(chat_id=CHANNEL_ID, text=w_rej_msg, parse_mode="HTML")
    except Exception as exc:
        log.error("Failed to post withdraw reject to channel: %s", exc)
    try:
        await context.bot.send_message(
            w_row["user_id"],
            f"❌ <b>Withdraw Request Rejected!</b>\n\nআপনার উইথড্র রিকোয়েস্ট <code>#{target_id}</code> বাতিল করা হয়েছে।\n💬 <b>কারণ:</b> {escape(reason_text)}",
            parse_mode="HTML",
        )
    except Exception:
        pass
    return await msg.reply_text(
        f"Withdraw <code>#{target_id}</code> rejected with reason.",
        parse_mode="HTML",
        reply_markup=get_dynamic_admin_menu(user.id),
    )


async def _handle_admin_phone_search(msg, user, context, search_num: str):
    matched_orders = list(orders_col.find({"payout_number": {"$regex": search_num}, "type": {"$ne": "admin_add"}}))
    matched_withdraws = list(withdraw_requests_col.find({"number": {"$regex": search_num}}))
    if not matched_orders and not matched_withdraws:
        return await msg.reply_text(
            f"🔍 মোবাইল নম্বর <code>{search_num}</code> দিয়ে কোনো অর্ডার বা উইথড্র পাওয়া যায়নি।",
            parse_mode="HTML",
        )

    total_bdt_all = Decimal("0")
    method_totals = {}
    details_list = []

    for order in matched_orders:
        bdt_str = str(order.get("total_bdt", "0")).replace(",", "")
        bdt_val = Decimal(bdt_str if bdt_str else "0")
        total_bdt_all += bdt_val
        payout_method = order.get("payout", "Unknown").split("(")[0].strip()
        method_totals[payout_method] = method_totals.get(payout_method, Decimal("0")) + bdt_val
        details_list.append(
            f"• Order ID: <code>#{order_public_id(order)}</code> | User ID: <code>{order['user_id']}</code> | ৳<b>{money(bdt_val)}</b> ({payout_method})"
        )

    for withdraw in matched_withdraws:
        bdt_str = str(withdraw.get("amount", "0")).replace(",", "")
        bdt_val = Decimal(bdt_str if bdt_str else "0")
        total_bdt_all += bdt_val
        w_method = withdraw.get("method", "Unknown").split("(")[0].strip()
        method_totals[w_method] = method_totals.get(w_method, Decimal("0")) + bdt_val
        details_list.append(
            f"• Withdraw ID: <code>#{withdrawal_public_id(withdraw)}</code> | User ID: <code>{withdraw['user_id']}</code> | ৳<b>{money(bdt_val)}</b> ({w_method})"
        )

    breakdown_text = "\n".join(f"• {m}: <b>৳{money(amt)}</b>" for m, amt in method_totals.items())
    res_msg = (
        f"🔍 <b>Mobile Number Search Report</b>\n"
        f"📱 Number: <code>{search_num}</code>\n\n"
        f"💰 <b>Total BDT Transacted:</b> ৳<b>{money(total_bdt_all)}</b>\n\n"
        f"📊 <b>Method Breakdown:</b>\n{breakdown_text}\n\n"
        f"📜 <b>Transactions List:</b>\n" + "\n".join(details_list)
    )
    return await msg.reply_text(res_msg, parse_mode="HTML", reply_markup=get_dynamic_admin_menu(user.id))


async def _handle_admin_wallet_adjustment(msg, user, context, text: str, *, is_reward: bool):
    clear_user_state(context)
    parts = text.split()
    cancel_kb = InlineKeyboardMarkup([[InlineKeyboardButton("✕ Cancel", callback_data="cancel")]])

    if len(parts) < 2:
        err_msg = (
            "❌ ভুল ফরম্যাট!\nসঠিক ফরম্যাটে দিন, যেমন: <code>1234567890 20৳</code> (প্রথমে ইউজার আইডি এবং পরে টাকার পরিমাণ)"
            if is_reward
            else "❌ ভুল ফরম্যাট!\nসঠিক ফরম্যাটে দিন, যেমন: <code>123456789 500</code> (প্রথমে User ID এবং পরে BDT অ্যামাউন্ট)"
        )
        return await msg.reply_text(err_msg, parse_mode="HTML", reply_markup=cancel_kb)

    try:
        target_uid = int(parts[0])
        raw_amt = parts[1].replace("৳", "").replace("BDT", "") if is_reward else parts[1]
        amount_val = Decimal(raw_amt)
        if amount_val == 0:
            raise ValueError("Amount must not be zero")
    except Exception:
        err_msg = (
            "❌ সঠিক ইউজার আইডি এবং অ্যামাউন্ট দিন!\nউদাহরণ: <code>1234567890 20৳</code>"
            if is_reward
            else "❌ সঠিক ইউজার আইডি (সংখ্যা) এবং অ্যামাউন্ট দিন!\nপুনরায় চেষ্টা করুন অথবা নিচের বাটন চাপুন"
        )
        return await msg.reply_text(err_msg, parse_mode="HTML", reply_markup=cancel_kb)

    u_doc = users_col.find_one({"user_id": target_uid})
    if not u_doc:
        return await msg.reply_text(
            f"❌ User ID (<code>{target_uid}</code>) ডাটাবেজে পাওয়া যায়নি!",
            parse_mode="HTML",
            reply_markup=permanent_admin_others_menu() if is_reward else None,
        )

    if amount_val < 0:
        debit_amount = abs(amount_val)
        operation_id = f"admin-debit:{user.id}:{secrets.token_hex(12)}"
        if not change_wallet_balance(
            target_uid, -debit_amount, operation_id=operation_id,
            reason="admin_wallet_debit", reference_id=str(user.id),
        ):
            return await msg.reply_text(
                "❌ Wallet থেকে টাকা কমানো যায়নি। পর্যাপ্ত balance নেই অথবা database transaction ব্যর্থ হয়েছে। কোনো পরিবর্তন করা হয়নি।",
                parse_mode="HTML", reply_markup=cancel_kb,
            )
        updated_user = users_col.find_one({"user_id": target_uid}) or {}
        new_wallet = Decimal(str(updated_user.get("mini_wallet", "0")))
        log_admin_action(user.id, user.username or user.full_name, "N/A", "N/A",
                         "Admin Deduct Wallet", "0", str(-debit_amount), audit_logs_col)
        try:
            await context.bot.send_message(
                target_uid,
                f"💳 <b>Wallet Adjustment</b>\nঅ্যাডমিন কর্তৃক ৳<b>{money(debit_amount)}</b> আপনার Wallet থেকে কমানো হয়েছে।\nবর্তমান Balance: ৳<b>{money(new_wallet)}</b>",
                parse_mode="HTML",
            )
        except Exception:
            pass
        return await msg.reply_text(
            f"✅ User <code>{target_uid}</code>-এর Wallet থেকে ৳<b>{money(debit_amount)}</b> বিয়োগ হয়েছে।\nনতুন Balance: ৳<b>{money(new_wallet)}</b>",
            parse_mode="HTML", reply_markup=get_dynamic_admin_menu(user.id),
        )

    admin_credit_order = {
        "id": generate_unique_order_id(),
        "order_id": generate_order_id(),
        "user_id": target_uid,
        "type": "admin_add",
        "amount": "0",
        "total_bdt": str(amount_val),
        "status": "paid",
        "created_at": get_bd_time(),
    }
    if not admin_credit_wallet_and_record_order(target_uid, amount_val, admin_credit_order):
        return await msg.reply_text(
            "❌ Admin wallet adjustment নিরাপদে সম্পন্ন হয়নি। Wallet ও Order History যাচাই না করে পুনরায় credit করবেন না।",
            parse_mode="HTML", reply_markup=cancel_kb,
        )
    log_admin_action(
        user.id,
        user.username or user.full_name,
        "N/A",
        "N/A",
        "Leaderboard Reward" if is_reward else "Admin Add Wallet",
        "0",
        str(amount_val),
        audit_logs_col,
    )

    user_notify = (
        f"🎉 <b>অভিনন্দন!</b>\n\n"
        f"• 🏆 Leaderboard এ থাকার জন্য অ্যাডমিন আপনাকে ৳<b>{money(amount_val)}</b> রিওয়ার্ড দিয়েছেন!\n"
        f"• এটি আপনার 💳 My Wallet-এ যুক্ত হয়েছে।\n"
        f"• <b>বর্তমান ব্যালেন্স:</b> ৳<b>{money(new_wallet)}</b>"
        if is_reward
        else f"💳 <b>Wallet Deposit Notification</b>\n\nঅ্যাডমিন কর্তৃক আপনার ওয়ালেটে ৳<b>{money(amount_val)}</b> যোগ করা হয়েছে!\nবর্তমান ওয়ালেট ব্যালেন্স: ৳<b>{money(new_wallet)}</b>"
    )
    try:
        await context.bot.send_message(target_uid, user_notify, parse_mode="HTML")
    except Exception:
        pass

    admin_reply = (
        f"✅ সফলভাবে ইউজার আইডি (<code>{target_uid}</code>) কে ৳<b>{money(amount_val)}</b> রিওয়ার্ড দেওয়া হয়েছে!\nনতুন ওয়ালেট ব্যালেন্স: ৳<b>{money(new_wallet)}</b>"
        if is_reward
        else f"✅ সফলভাবে User ID (<code>{target_uid}</code>) এর ওয়ালেটে ৳<b>{money(amount_val)}</b> যোগ করা হয়েছে!\nনতুন ওয়ালেট ব্যালেন্স: ৳<b>{money(new_wallet)}</b>"
    )
    return await msg.reply_text(
        admin_reply,
        parse_mode="HTML",
        reply_markup=permanent_admin_others_menu() if is_reward else get_dynamic_admin_menu(user.id),
    )


async def _handle_admin_id_lookup(msg, user, context, text: str):
    if TX_HASH_PATTERN.fullmatch(text.strip()):
        raw_hash = text.strip()
        normalized_hash = raw_hash.lower().removeprefix("0x")
        order_doc = orders_col.find_one({"txid_normalized": normalized_hash})
        if not order_doc:
            order_doc = orders_col.find_one({"txid": {"$in": [raw_hash, "0x" + normalized_hash, normalized_hash]}})
        if not order_doc:
            return await msg.reply_text(
                "❌ <b>Transaction Not Found</b>\n\nএই Transaction Hash দিয়ে কোনো Sell Order পাওয়া যায়নি।",
                parse_mode="HTML",
            )
        user_doc = users_col.find_one({"user_id": order_doc.get("user_id")}) or {}
        verification = order_doc.get("bep20_verification") or order_doc.get("verification") or {}
        status = ("AUTO APPROVED ✅" if order_doc.get("auto_approved")
                  else "AUTO REJECTED ❌" if order_doc.get("auto_rejected")
                  else str(order_doc.get("status", "UNKNOWN")).replace("_", " ").upper())
        notification = _format_auto_admin_notification(
            network=order_doc.get("network", "N/A"), order_id=order_doc.get("id", "N/A"),
            user_id=order_doc.get("user_id", "N/A"),
            username=order_doc.get("username") or user_doc.get("username", "N/A"),
            full_name=order_doc.get("full_name") or user_doc.get("full_name", "N/A"),
            amount=order_doc.get("amount", "N/A"), total_bdt=order_doc.get("total_bdt", "N/A"),
            receiving_address=order_doc.get("receiving_address") or order_doc.get("address", "N/A"),
            tx_hash=order_doc.get("txid") or raw_hash, verification=verification,
            status=status, reason=order_doc.get("reject_reason") or verification.get("reason") or "Stored order result.",
            timestamp=order_doc.get("created_at", "N/A"),
        )
        return await msg.reply_text(notification, parse_mode="HTML")

    qr_search_id = re.sub(r"^QR\s*", "", text.strip().upper().replace("#", "")).strip()
    if re.fullmatch(r"(?:\d{4}|\d{10}|\d{4}[A-Z]{2}\d{4})", qr_search_id, re.IGNORECASE):
        qr_record = find_bangla_qr_record(qr_search_id)
        if qr_record:
            qr_id_display = str(qr_record.get("qr_id", qr_search_id))
            qr_caption = (
                f"🔍 <b>[Bangla QR Found] — QR ID <code>{qr_id_display}</code></b>\n\n"
                f"📦 Order ID: <code>#{qr_record.get('order_id', 'N/A')}</code>\n"
                f"👤 User ID: <code>{qr_record.get('user_id', 'N/A')}</code>\n"
                f"💰 Amount: <code>{qr_record.get('amount_usdt', 'N/A')} USDT</code>\n"
                f"💵 Total: ৳<code>{qr_record.get('total_bdt', 'N/A')}</code>\n"
                f"🌐 Payout: <b>Bangla QR <code>{qr_id_display}</code></b>\n"
                f"📌 Status: <code>{escape(str(qr_record.get('status', 'N/A')))}</code>\n"
                f"⏱️ Created: <i>{qr_record.get('created_at', 'N/A')}</i>"
            )
            photo_id = qr_record.get("photo_file_id")
            order_id = qr_record.get("order_id")
            qr_kb = None
            if order_id is not None:
                qr_order = orders_col.find_one({"id": order_id})
                if qr_order and qr_order.get("status") in ("approved_pending_payment", "approved_pending_payout"):
                    qr_kb = InlineKeyboardMarkup([[
                        InlineKeyboardButton("💸 Confirm Payment Sent", callback_data=f"paid:{order_id}"),
                        InlineKeyboardButton("📱 Request New Payment Details", callback_data=f"req_alt:{order_id}"),
                    ]])
            if photo_id:
                return await msg.reply_photo(photo=photo_id, caption=qr_caption, parse_mode="HTML", reply_markup=qr_kb)
            return await msg.reply_text(qr_caption, parse_mode="HTML", reply_markup=qr_kb)

    search_id_str = text.strip().replace("#", "").upper()

    # New public Order ID (AA00000000); internal numeric IDs remain searchable below.
    if re.fullmatch(r"[A-Z]{2}[0-9]{8}", search_id_str):
        order_doc = orders_col.find_one({"order_id": search_id_str})
        if order_doc:
            search_id_int = order_doc.get("id")
        else:
            return await msg.reply_text("❌ এই Order ID পাওয়া যায়নি।", parse_mode="HTML")
    elif re.fullmatch(r"[0-9]{8}[A-Z]{2}", search_id_str):
        w_doc = withdraw_requests_col.find_one({"withdrawal_id": search_id_str})
        if not w_doc:
            return await msg.reply_text("❌ এই Withdrawal ID পাওয়া যায়নি।", parse_mode="HTML")
        search_id_int = w_doc.get("id")
    elif search_id_str.isdigit():
        search_id_int = int(search_id_str)
    else:
        return await msg.reply_text(
            f"❌ ID (<code>{escape(text)}</code>) সঠিক নয়। Order ID, Withdrawal ID, QR ID অথবা User ID দিন।",
            parse_mode="HTML",
        )

    # 1. Sell Order lookup (new public ID and legacy numeric ID both supported).
    order_doc = orders_col.find_one({"id": search_id_int}) if isinstance(search_id_int, int) else None
    if order_doc:
        payout_info = order_doc.get("payout_number", "N/A")
        payout_display = (
            "🖼️ [QR Code Image Attached]"
            if payout_info.startswith("Photo [File ID:")
            else f"<code>{escape(str(payout_info))}</code>"
        )
        wallet_diff_debug = f" | Wallet Diff: {order_doc.get('wallet_diff', '+0')}" if order_doc.get("wallet_diff") else ""
        order_details = (
            f"🔍 <b>[Sell Order Found] — Order ID <code>#{order_public_id(order_doc)}</code></b>\n\n"
            f"👤 User ID: <code>{order_doc['user_id']}</code>\n"
            f"🏷️ Username: <b>@{escape(order_doc['username'] or 'N/A')}</b>\n"
            f"💰 Amount: <code>{order_doc['amount']} USDT</code>\n"
            f"💵 Total BDT: ৳<code>{order_doc['total_bdt']}</code>{wallet_diff_debug}\n"
            f"🌐 Network: <b>{order_doc['network']}</b>\n"
            f"📌 Status: <code>{order_doc['status']}</code>"
        )
        if order_doc.get("reject_reason"):
            order_details += f"\n💬 Reject Reason: <b>{escape(order_doc['reject_reason'])}</b>"
        order_details += (
            f"💳 Payout: <b>{format_order_payout(order_doc)}</b> ({payout_display})\n"
            f"⏱️ Time: <i>{order_doc['created_at']}</i>\n"
            f"🛡️ Log ID: <code>{escape(str(order_doc.get('log_id') or 'Not Available (Old Order)'))}</code>\n\n"
            f"📝 Proof / TxID:\n{tx_explorer_link(order_doc.get('network'), order_doc.get('txid'))}"
        )

        kb_buttons = []
        if order_doc["status"] in ("approved_pending_payment", "approved_pending_payout"):
            kb_buttons.append([InlineKeyboardButton("💸 Confirm Payment Sent", callback_data=f"paid:{order_doc['id']}")])
            kb_buttons.append([InlineKeyboardButton("📱 Request New Payment Details", callback_data=f"req_alt:{order_doc['id']}")])

        kb = InlineKeyboardMarkup(kb_buttons) if kb_buttons else None
        try:
            photo_file_id = _extract_photo_file_id(order_doc.get("txid", ""))
            if photo_file_id:
                await context.bot.send_photo(
                    chat_id=user.id,
                    photo=photo_file_id,
                    caption=order_details,
                    parse_mode="HTML",
                    reply_markup=kb,
                )
                return
            await context.bot.send_message(chat_id=user.id, text=order_details, parse_mode="HTML", reply_markup=kb)
            return
        except Exception as exc:
            return await msg.reply_text(f"❌ অর্ডার তথ্য পাঠানো যায়নি। {exc}")

    # 2. Withdraw Request lookup
    w_doc = w_doc if "w_doc" in locals() and w_doc else withdraw_requests_col.find_one({"id": search_id_int})
    if w_doc:
        wallet_diff_info = f" | Wallet: {w_doc.get('wallet_diff', '+0')}৳" if w_doc.get("wallet_diff") else ""
        w_txt = (
            f"🔍 <b>[Withdraw Request Found] — <code>#{withdrawal_public_id(w_doc)}</code></b>\n\n"
            f"👤 User ID: <code>{w_doc['user_id']}</code>\n"
            f"🏷️ Username: <b>@{escape(w_doc.get('username', 'N/A'))}</b>\n"
            f"💰 Amount: ৳<b>{w_doc['amount']} BDT</b>{wallet_diff_info}\n"
            f"🌐 Method: <b>{w_doc['method']}</b>\n"
            f"📱 Number/Address: <code>{escape(w_doc['number'])}</code>\n"
            f"📌 Status: <code>{w_doc['status']}</code>"
        )
        if w_doc.get("reject_reason"):
            w_txt += f"\n💬 Reason: <b>{escape(w_doc['reject_reason'])}</b>"
        w_txt += (
            f"\n⏱️ Time: <i>{w_doc['created_at']}</i>"
            f"\n🛡️ Log ID: <code>{escape(str(w_doc.get('log_id') or 'Not Available (Old Withdrawal)'))}</code>"
        )
        w_kb = (
            InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Paid", callback_data=f"w_paid:{w_doc['id']}"),
                InlineKeyboardButton("❌ Reject Request", callback_data=f"w_reject:{w_doc['id']}"),
            ]])
            if w_doc["status"] == "pending"
            else None
        )
        qr_photo_id = _extract_photo_file_id(w_doc["number"]) if w_doc["number"].startswith("Photo [File ID:") else None
        if qr_photo_id:
            await context.bot.send_photo(chat_id=user.id, photo=qr_photo_id, caption=w_txt, parse_mode="HTML", reply_markup=w_kb)
            return
        await msg.reply_text(w_txt, parse_mode="HTML", reply_markup=w_kb)
        return

    # 3. User Profile lookup
    u_doc = users_col.find_one({"user_id": search_id_int})
    if u_doc:
        total_orders_count = orders_col.count_documents({"user_id": search_id_int, "type": {"$ne": "admin_add"}})
        completed_orders = list(orders_col.find({"user_id": search_id_int, "status": "paid", "type": {"$ne": "admin_add"}}))
        completed_orders_count = len(completed_orders)
        completion_rate = (completed_orders_count / total_orders_count * 100) if total_orders_count > 0 else 0.0
        total_usdt_sold = sum((Decimal(str(o.get("amount", "0"))) for o in completed_orders))
        total_bdt_received = sum((Decimal(str(o.get("total_bdt", "0")).replace(",", "")) for o in completed_orders))
        u_stats_txt = (
            f"🔍 <b>[User Profile Found] — <code>{search_id_int}</code></b>\n\n"
            f"🏷️ Username: <b>@{escape(u_doc.get('username', 'N/A'))}</b>\n"
            f"💳 My Wallet Balance: ৳<code>{money(u_doc.get('mini_wallet', '0'))}</code>\n"
            f"👥 Valid Referrals: <b>{u_doc.get('valid_referrals', 0)}</b>\n"
            f"🎁 Refer Bonus: ৳<code>{u_doc.get('referral_bonus_bdt', '0')}</code>\n"
            f"📅 Joined: <i>{u_doc.get('created_at', 'N/A')}</i>\n\n"
            f"📊 <b>Account Activity</b>\n"
            f"🔸<b>Total Orders:</b> <b>{total_orders_count}</b>\n"
            f"🔸<b>Successful Orders:</b> <b>{completed_orders_count}</b> Times\n"
            f"🔸<b>Order Success Rate:</b> <b>{completion_rate:.1f}%</b>\n"
            f"🔸<b>Total USDT Sold:</b> <code>{total_usdt_sold:g}</code> USDT\n"
            f"🔸<b>Total BDT Received:</b> ৳<code>{money(total_bdt_received)}</code> BDT"
        )
        await msg.reply_text(u_stats_txt, parse_mode="HTML")
        return

    return await msg.reply_text(
        f"❌ ID (<code>{text}</code>) দিয়ে সিস্টেমে কোনো অর্ডার, উইথড্র বা ইউজার ডাটা পাওয়া যায়নি।",
        parse_mode="HTML",
    )


async def _handle_admin_menu_and_steps(msg, user, context, text: str, step: str | None):
    cancel_kb = InlineKeyboardMarkup([[InlineKeyboardButton("✕ Cancel", callback_data="cancel")]])

    # Step handlers for admin
    if step == "admin_ld_reward_input":
        return await _handle_admin_wallet_adjustment(msg, user, context, text, is_reward=True)

    if step == "permanent_admin_add_id" and user.id == ADMIN_ID:
        clear_user_state(context)
        try:
            new_admin_id = int(text.strip())
        except ValueError:
            return await msg.reply_text("❌ সঠিক টেলিগ্রাম আইডি (সংখ্যা) দিন!", reply_markup=cancel_kb)
        if new_admin_id == ADMIN_ID:
            return await msg.reply_text("❌ আপনি নিজেই পার্মানেন্ট অ্যাডমিন!")
        if admins_col.find_one({"admin_id": new_admin_id}):
            admins_col.update_one({"admin_id": new_admin_id}, {"$set": {"status": "active"}})
        else:
            admins_col.insert_one({"admin_id": new_admin_id, "status": "active", "added_at": get_bd_time()})
        log_admin_action(user.id, user.username or user.full_name, "N/A", "N/A", "Add Admin", "0", "0", audit_logs_col)
        return await msg.reply_text(
            f"✅ সফলভাবে User ID (<code>{new_admin_id}</code>) কে অ্যাডমিন হিসেবে যুক্ত করা হয়েছে!",
            parse_mode="HTML",
            reply_markup=permanent_admin_others_menu(),
        )

    if step == "admin_set_exchange_rate":
        clear_user_state(context)
        try:
            new_rate = Decimal(text)
            if new_rate <= 0:
                raise ValueError()
        except Exception:
            return await msg.reply_text("❌ সঠিক সংখ্যা দিন (যেমন: 120):")
        settings_col.update_one({"setting_key": "exchange_rate_bdt_usdt"}, {"$set": {"setting_value": str(new_rate)}}, upsert=True)
        log_admin_action(user.id, user.username or user.full_name, "N/A", "N/A", "Set Exchange Rate", "0", str(new_rate), audit_logs_col)
        return await msg.reply_text(
            f"✅ সফলভাবে Exchange Rate আপডেট করা হয়েছে!\n• নতুন রেট: <code>1 USDT = {new_rate} BDT</code>",
            parse_mode="HTML",
            reply_markup=get_dynamic_admin_menu(user.id),
        )

    if step == "admin_add_wallet_input":
        return await _handle_admin_wallet_adjustment(msg, user, context, text, is_reward=False)

    if step == "admin_min_max_change" and user.id == ADMIN_ID:
        clear_user_state(context)
        parts = text.split()
        if len(parts) < 2:
            return await msg.reply_text("❌ ভুল ফরম্যাট! সঠিক ফরম্যাটে দিন, যেমন: '0.5 50'", reply_markup=cancel_kb)
        try:
            new_min = Decimal(parts[0])
            new_max = Decimal(parts[1])
            if new_min >= new_max or new_min <= 0:
                raise ValueError("Invalid range")
        except Exception:
            return await msg.reply_text("❌ সঠিক সংখ্যা দিন! Min অবশ্যই Max এর চেয়ে ছোট হতে হবে। পুনরায় চেষ্টা করুন।")
        settings_col.update_one(
            {"setting_key": "min_max_limits"},
            {"$set": {"setting_value": json.dumps({"min": str(new_min), "max": str(new_max)})}},
            upsert=True,
        )
        log_admin_action(user.id, user.username or user.full_name, "N/A", "N/A", "Change Min/Max Limits", str(new_min), str(new_max), audit_logs_col)
        return await msg.reply_text(
            f"✅ সফলভাবে আপডেট হয়েছে!\n• নতুন Min Limit: <code>{new_min} USDT</code>\n• নতুন Max Limit: <code>{new_max} USDT</code>",
            parse_mode="HTML",
            reply_markup=permanent_admin_others_menu(),
        )

    if step == "admin_ref_percent_change" and user.id == ADMIN_ID:
        clear_user_state(context)
        parts = text.split()
        if len(parts) < 2:
            return await msg.reply_text("❌ ভুল ফরম্যাট! যেমন: <code>5 0.5</code>.", parse_mode="HTML", reply_markup=cancel_kb)
        try:
            first_pct = Decimal(parts[0]) / Decimal("100")
            life_pct = Decimal(parts[1]) / Decimal("100")
        except Exception:
            return await msg.reply_text("❌ সঠিক সংখ্যা দিন!")
        settings_col.update_one(
            {"setting_key": "ref_percentages"},
            {"$set": {"setting_value": json.dumps({"first_sale": str(first_pct), "lifetime": str(life_pct)})}},
            upsert=True,
        )
        log_admin_action(user.id, user.username or user.full_name, "N/A", "N/A", "Change Refer Percent", parts[0], parts[1], audit_logs_col)
        return await msg.reply_text(
            f"✅ সফলভাবে রেফার কমিশন আপডেট হয়েছে!\n• ১ম সেল বোনাস: <b>{parts[0]}%</b>\n• লাইফটাইম কমিশন: <b>{parts[1]}%</b>",
            parse_mode="HTML",
            reply_markup=permanent_admin_others_menu(),
        )

    if step == "admin_broadcast" and user.id == ADMIN_ID:
        clear_user_state(context)
        users = list(users_col.find({}))
        success = 0
        failed = 0
        status_msg = await msg.reply_text("🚀 <b>Broadcasting and Auto-Pinning message to all users...</b>", parse_mode="HTML")
        for idx, u in enumerate(users):
            u_id = u["user_id"]
            try:
                if msg.photo:
                    sent_msg = await context.bot.send_photo(u_id, photo=msg.photo[-1].file_id, caption=msg.caption_html, parse_mode="HTML")
                else:
                    sent_msg = await context.bot.send_message(u_id, text=msg.text_html, parse_mode="HTML")
                try:
                    await context.bot.pin_chat_message(chat_id=u_id, message_id=sent_msg.message_id)
                except Exception:
                    pass
                success += 1
            except Exception:
                failed += 1
            if (idx + 1) % 20 == 0:
                await asyncio.sleep(1)
        log_admin_action(user.id, user.username or user.full_name, "N/A", "N/A", "Broadcast & Auto-Pin", "0", "0", audit_logs_col)
        return await status_msg.edit_text(
            f"✅ <b>Broadcast & Auto-Pin Completed!</b>\n\n• Successfully Sent & Pinned: <b>{success}</b> users\n• Failed/Blocked: <b>{failed}</b> users",
            parse_mode="HTML",
        )

    if step == "admin_rate_change" and user.id == ADMIN_ID:
        try:
            parsed_tiers = parse_rate_tiers(text)
        except ValueError as exc:
            return await msg.reply_text(
                f"❌ Rate format সঠিক নয়: <code>{escape(str(exc))}</code>",
                parse_mode="HTML",
                reply_markup=permanent_admin_others_menu(),
            )
        settings_col.update_one(
            {"setting_key": "raw_rate_text"},
            {"$set": {"setting_value": text}},
            upsert=True,
        )
        settings_col.update_one(
            {"setting_key": "rate_tiers"},
            {"$set": {"setting_value": json.dumps(parsed_tiers)}},
            upsert=True,
        )
        # Ensure Live Rate and payout calculations immediately read the same tier data.
        invalidate_cached_setting("raw_rate_text")
        invalidate_cached_setting("rate_tiers")
        context.user_data.pop("step", None)
        log_admin_action(user.id, user.username or user.full_name, "N/A", "N/A", "Change Rates", "0", "0", audit_logs_col)
        return await msg.reply_text(
            "✅ লাইভ রেট লিস্ট সফলভাবে আপডেট হয়েছে!\\n\\n" + rates_text(),
            parse_mode="HTML",
            reply_markup=permanent_admin_others_menu(),
        )

    if step == "admin_force_set_payout":
        oid = context.user_data.get("admin_missing_payout_oid")
        clear_user_state(context)
        if msg.photo:
            phone_num = f"Photo [File ID: {msg.photo[-1].file_id}]"
            payout_str = "Bangla QR"
        else:
            parts = text.split()
            if len(parts) < 2:
                return await msg.reply_text(
                    "❌ ভুল ফরম্যাট! সঠিক ফরম্যাটে দিন: <code>bKash 01712345678</code> বা Qr আপলোড করুন।",
                    parse_mode="HTML",
                    reply_markup=cancel_kb,
                )
            method_name = parts[0].capitalize()
            if method_name == "Recharge":
                if len(parts) >= 3:
                    operator_name = parts[1].upper()
                    phone_num = re.sub(r"[\s-]", "", parts[2])
                    payout_str = f"Recharge ({operator_name})"
                else:
                    phone_num = re.sub(r"[\s-]", "", parts[1])
                    payout_str = "Recharge"
            else:
                phone_num = re.sub(r"[\s-]", "", parts[1])
                payout_str = method_name

        orders_col.update_one(
            {"id": oid},
            {"$set": {"payout": payout_str, "payout_number": phone_num, "status": "approved_pending_payment"}},
        )
        context.user_data["step"] = "admin_payment_proof_photo"
        context.user_data["admin_payment_proof_order_id"] = oid
        return await msg.reply_text(
            f"🧾 <b>Payment Proof Required — Order ID #{order_public_id(order_row)}</b>\n\n"
            "এখন এই Order-এর Payment পাঠানোর Screenshot/Photo দিন।\n"
            "ছবিটি Database-এ Private Proof হিসেবে সেভ হবে; সরাসরি User বা Channel-এ যাবে না।",
            parse_mode="HTML",
            reply_markup=cancel_kb,
        )

    # Admin menu buttons
    if text == "🏆 Leaderboard Rewards":
        if user.id != ADMIN_ID:
            return await msg.reply_text("❌ এই অপশনটি শুধুমাত্র পার্মানেন্ট অ্যাডমিনের জন্য!")
        context.user_data["step"] = "admin_ld_reward_input"
        pipeline = [
            {"$match": {"status": "paid", "type": {"$ne": "admin_add"}}},
            {"$group": {"_id": "$user_id", "total_sell": {"$sum": {"$toDouble": "$amount"}}}},
        ]
        sell_stats = {item["_id"]: item["total_sell"] for item in orders_col.aggregate(pipeline)}
        eligible_sellers = []
        for uid_key, sell_amt in sell_stats.items():
            if sell_amt >= LEADERBOARD_MIN_SELL_USDT:
                u_info = users_col.find_one({"user_id": uid_key})
                if u_info:
                    eligible_sellers.append({
                        "user_id": uid_key,
                        "name": u_info.get("full_name") or f"User {uid_key}",
                        "sell": sell_amt,
                    })
        eligible_sellers = sorted(eligible_sellers, key=lambda x: x["sell"], reverse=True)[:10]

        ld_text = "🏆 <b>Top Sell Leaderboard (Reward Panel)</b>\n\n"
        if not eligible_sellers:
            ld_text += "<i>এখনো কোনো সেল লিডারবোর্ড ডাটা নেই।</i>\n\n"
        else:
            for idx, item in enumerate(eligible_sellers, 1):
                ld_text += f"{idx}. ID: <code>{item['user_id']}</code> | <b>{escape(item['name'])}</b> — <b>{item['sell']:g}$</b>\n"
        ld_text += (
            "───────────────────────────\n"
            "🔸 <b>রিওয়ার্ড পাঠানোর নিয়ম:</b>\n"
            "উপরের তালিকা থেকে ইউজার আইডি এবং টাকার পরিমাণ একসাথে স্পেস দিয়ে লিখে পাঠান।\n"
            "উদাহরণ: <code>1234567890 200৳</code>"
        )
        return await msg.reply_text(ld_text, parse_mode="HTML", reply_markup=cancel_kb)

    if text == "🏧 Withdrawal History":
        if user.id != ADMIN_ID:
            return await msg.reply_text("❌ এই অপশনটি শুধুমাত্র পার্মানেন্ট অ্যাডমিনের জন্য।")
        return await show_all_withdraw_history(msg._update if hasattr(msg, "_update") else None or type("Obj", (), {"effective_message": msg, "effective_user": user})(), context)

    if text == "📦 Sell Order History":
        if user.id != ADMIN_ID:
            return await msg.reply_text("❌ এই অপশনটি শুধুমাত্র পার্মানেন্ট অ্যাডমিনের জন্য।")
        return await show_admin_list_from_message(type("Obj", (), {"effective_message": msg, "effective_user": user})(), context, "history")

    if text == "📚 Complete Transaction History":
        if user.id == ADMIN_ID:
            return await msg.reply_text("ℹ️ পার্মানেন্ট অ্যাডমিন হিসেবে দেখার জন্য '📦 Sell Order History' অথবা '🏧 Withdrawal History' ব্যবহার করুন।")
        return await show_admin_all_history(type("Obj", (), {"effective_message": msg, "effective_user": user})(), context)

    if text == "➕ Adjust User Wallet":
        context.user_data["step"] = "admin_add_wallet_input"
        return await msg.reply_text(
            "➕ <b>Adjust Wallet Balance</b>\n\n🔸 User ID এবং BDT amount একসাথে লিখুন:\n<code>123456789 500</code> = ৫০০৳ যোগ\n<code>123456789 -500</code> = ৫০০৳ বিয়োগ।",
            parse_mode="HTML",
            reply_markup=ForceReply(selective=True),
        )

    if text == "📋 Admin Activity Log":
        return await show_admin_logs(type("Obj", (), {"effective_message": msg, "effective_user": user})(), context)

    if text == "⭐ Customer Reviews":
        return await show_user_reviews(type("Obj", (), {"effective_message": msg, "effective_user": user})(), context)

    if text == "🔙 Admin Dashboard":
        clear_user_state(context)
        return await msg.reply_text("🔐 <b>Administrator Dashboard</b>", parse_mode="HTML", reply_markup=get_dynamic_admin_menu(user.id))

    if text == "⚙️ More Settings":
        if user.id != ADMIN_ID:
            return await msg.reply_text("❌ এই অপশনটি শুধুমাত্র পার্মানেন্ট অ্যাডমিনের জন্য!")
        return await msg.reply_text(
            "⚙️ <b>Administrator Settings</b>\n\nপ্রয়োজনীয় সেটিংস পরিচালনা করতে নিচের অপশনটি নির্বাচন করুন:",
            parse_mode="HTML",
            reply_markup=permanent_admin_others_menu(),
        )

    if text == "🔄 Refresh Dashboard":
        return await msg.reply_text("✅ <b>Dashboard refreshed successfully.</b>", reply_markup=get_dynamic_admin_menu(user.id))

    if text == "👥 Manage Administrators":
        if user.id != ADMIN_ID:
            return await msg.reply_text("❌ এই অপশনটি শুধুমাত্র পার্মানেন্ট অ্যাডমিনের জন্য!")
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
        return await msg.reply_text(admin_text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb_rows))

    fake_update = type("Obj", (), {"effective_message": msg, "effective_user": user})()
    if text.startswith("🏧 Withdrawal Requests"):
        return await show_admin_withdraw_list(fake_update, context)
    if text.startswith("⏳ Pending Order"):
        return await show_admin_list_from_message(fake_update, context, "pending")
    if text.startswith("💸 Pending Pay"):
        return await show_admin_list_from_message(fake_update, context, "payments")
    if text == "🛠️ Manage Payment Methods":
        if user.id != ADMIN_ID:
            return await msg.reply_text("❌ এই কাজটি শুধুমাত্র পার্মানেন্ট অ্যাডমিন করতে পারবেন!")
        active = get_active_payout_methods()
        kb_rows = [
            [InlineKeyboardButton(f"{'✅' if m in active else '❌'} {m}", callback_data=f"toggle_method:{m}")]
            for m in ALL_PAYOUT_METHODS
        ]
        kb_rows.append([InlineKeyboardButton("🔙 Back to Dashboard", callback_data="admin_back")])
        return await msg.reply_text(
            "🛠️ <b>Payment Method Management</b>\n\nক্লিক করে পেমেন্ট মেথড অন/অফ করুন (সক্রিয় মেথডগুলো ইউজার পেমেন্ট নেওয়ার সময় দেখতে পাবে):",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(kb_rows),
        )

    if text == "⚙️ Set Transaction Limits":
        if user.id != ADMIN_ID:
            return await msg.reply_text("❌ এই কাজটি শুধুমাত্র পার্মানেন্ট অ্যাডমিন করতে পারবেন!")
        context.user_data["step"] = "admin_min_max_change"
        min_l, max_l = get_min_max_limits()
        return await msg.reply_text(
            f"⚙️ <b>Min & Max Amount Settings</b>\n\nবর্তমানে সচল আছে:\n• Min: <code>{min_l} USDT</code>\n• Max: <code>{max_l} USDT</code>\n\n🔸 নতুন Min এবং Max অ্যামাউন্ট একসাথে স্পেস দিয়ে লিখে পাঠান\nউদাহরণ: <code>0.5 50</code>.",
            parse_mode="HTML",
            reply_markup=cancel_kb,
        )

    if text == "👥 Referral Commission":
        if user.id != ADMIN_ID:
            return await msg.reply_text("❌ এই কাজটি শুধুমাত্র পার্মানেন্ট অ্যাডমিন করতে পারবেন!")
        ref_pct, life_pct = (Decimal("0.05"), Decimal("0.005"))
        r_row = settings_col.find_one({"setting_key": "ref_percentages"})
        if r_row:
            try:
                r_data = json.loads(r_row["setting_value"])
                ref_pct = Decimal(r_data["first_sale"])
                life_pct = Decimal(r_data["lifetime"])
            except Exception:
                pass
        context.user_data["step"] = "admin_ref_percent_change"
        return await msg.reply_text(
            f"👥 <b>Change Referral Percentage</b>\n\nবর্তমানে সচল আছে:\n• ১ম সেল বোনাস: <b>{ref_pct * 100:g}%</b>\n• লাইফটাইম কমিশন: <b>{life_pct * 100:g}%</b>\n\n🔸 নতুন ১ম সেল বোনাস % এবং লাইফটাইম কমিশন % একসাথে স্পেস দিয়ে লিখে পাঠান।\nউদাহরণ: <code>5 0.5</code>.",
            parse_mode="HTML",
            reply_markup=cancel_kb,
        )

    if text == "📢 Broadcast Message":
        if user.id != ADMIN_ID:
            return await msg.reply_text("❌ এই কাজটি শুধুমাত্র পার্মানেন্ট অ্যাডমিন করতে পারবেন!")
        context.user_data["step"] = "admin_broadcast"
        return await msg.reply_text(
            "📢 <b>Broadcast & Auto-Pin Mode Active</b>\n\nইউজারদের পাঠানোর জন্য মেসেজ বা ছবি দিন (এটি সকল ইউজারের চ্যাটে স্বয়ংক্রিয়ভাবে পিন হয়ে যাবে)...",
            parse_mode="HTML",
            reply_markup=cancel_kb,
        )

    if text == "💱 Update Exchange Rates":
        if user.id != ADMIN_ID:
            return await msg.reply_text("❌ এই কাজটি শুধুমাত্র পার্মানেন্ট অ্যাডমিনের জন্য!")
        context.user_data["step"] = "admin_rate_change"
        return await msg.reply_text(
            "💱 <b>Rate Change (Custom Text Input)</b>\n\nইউজারদের দেখানোর জন্য লাইভ রেট লিস্টটি যেভাবে পাঠাতে চান, ঠিক সেভাবে লিখে পাঠান। উদাহরণ:\n\n"
            "<code>$0.50 - $1.49 ➔ ($1 = ৳115)\n$1.50 - $2.99 ➔ ($1 = ৳120)\n$3.00 - $4.99 ➔ ($1 = ৳124)\n$5.00 - $10.0 ➔ ($1 = ৳126)\n</code>.",
            parse_mode="HTML",
            reply_markup=cancel_kb,
        )

    # Admin ID / QR search: retain legacy numeric IDs and accept all new public formats.
    if (
        TX_HASH_PATTERN.fullmatch(text)
        or re.fullmatch(
            r"(?:QR\s*)?#?(?:\d{3,18}|[A-Z]{2}\d{8}|\d{8}[A-Z]{2}|\d{4}[A-Z]{2}\d{4})",
            text,
            re.IGNORECASE,
        )
    ):
        return await _handle_admin_id_lookup(msg, user, context, text)

    return None


# ---------------------------------------------------------------------------
# Main Message Handler
# ---------------------------------------------------------------------------

async def handle_text_or_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user

    pending_sensitive_callback = context.user_data.get("admin_pin_pending_callback")
    pending_sensitive_command = context.user_data.get("admin_pin_pending_command")
    pending_sensitive_text = context.user_data.get("admin_pin_pending_text")
    if (pending_sensitive_callback or pending_sensitive_command or pending_sensitive_text) and is_admin(user.id):
        pin_text = (msg.text or "").strip()
        try:
            await msg.delete()
        except Exception:
            pass
        if _admin_pin_attempt_blocked(user.id):
            context.user_data.pop("admin_pin_pending_callback", None)
            return await context.bot.send_message(
                user.id, "⛔ PIN verification ১৫ মিনিটের জন্য Lock করা আছে। পরে আবার চেষ্টা করুন।"
            )
        pin_ok, pin_error = _verify_admin_pin(pin_text)
        if not ADMIN_PIN_HASH or not ADMIN_PIN_SALT:
            context.user_data.pop("admin_pin_pending_callback", None)
            context.user_data.pop("admin_pin_pending_command", None)
            context.user_data.pop("admin_pin_pending_text", None)
            return await context.bot.send_message(user.id, pin_error)
        if pin_ok:
            _clear_admin_pin_failures(user.id)
            if pending_sensitive_callback:
                context.user_data["admin_pin_armed_callback"] = pending_sensitive_callback
                context.user_data["admin_pin_armed_until"] = time.time() + 120
                context.user_data.pop("admin_pin_pending_callback", None)
                return await context.bot.send_message(
                    user.id,
                    "✅ <b>PIN Verified</b>। এখন আগের Admin button-এ আবার চাপ দিন। "
                    "এই অনুমোদন ২ মিনিটের মধ্যে একবারই ব্যবহার করা যাবে।",
                    parse_mode="HTML",
                )
            if pending_sensitive_command:
                context.user_data["admin_pin_armed_command"] = pending_sensitive_command
                context.user_data["admin_pin_armed_command_until"] = time.time() + 120
                context.user_data.pop("admin_pin_pending_command", None)
                return await context.bot.send_message(
                    user.id,
                    "✅ PIN Verified। এখন আগের Admin command আবার পাঠান। অনুমোদনটি একবারই ব্যবহার করা যাবে।",
                )
            context.user_data["admin_pin_armed_text"] = pending_sensitive_text
            context.user_data["admin_pin_armed_text_until"] = time.time() + 120
            context.user_data.pop("admin_pin_pending_text", None)
            return await context.bot.send_message(
                user.id,
                "✅ PIN Verified। এখন আগের Admin menu button আবার চাপুন। অনুমোদনটি একবারই ব্যবহার করা যাবে।",
            )
        locked = _record_admin_pin_failure(user.id)
        context.user_data.pop("admin_pin_pending_callback", None)
        context.user_data.pop("admin_pin_pending_command", None)
        context.user_data.pop("admin_pin_pending_text", None)
        return await context.bot.send_message(
            user.id,
            "⛔ ভুল PIN।" + (" ৫ বার ভুল হওয়ায় ১৫ মিনিট Lock করা হয়েছে।" if locked else " আবার Admin action চাপ দিয়ে চেষ্টা করুন।"),
        )

    sensitive_admin_text_actions = {"➕ Adjust User Wallet"}
    if is_admin(user.id) and (msg.text or "").strip() in sensitive_admin_text_actions:
        action_text = (msg.text or "").strip()
        armed_text = context.user_data.get("admin_pin_armed_text")
        armed_until = float(context.user_data.get("admin_pin_armed_text_until", 0) or 0)
        if armed_text == action_text and armed_until >= time.time():
            context.user_data.pop("admin_pin_armed_text", None)
            context.user_data.pop("admin_pin_armed_text_until", None)
        else:
            context.user_data["admin_pin_pending_text"] = action_text
            return await msg.reply_text(
                "🔐 এই কাজের জন্য ৪-digit Admin PIN দিন। PIN পাঠানোর পর একই menu button আবার চাপুন।",
                reply_markup=ForceReply(selective=True),
            )

    if await process_channel_admin_text(update, context):
        return

    await delete_active_payment_info(context, user.id)

    if is_user_banned(user.id):
        return await msg.reply_text("❌ আপনি এই বট থেকে ব্যান (Banned) হয়েছেন।")

    if not is_admin(user.id) and get_mandatory_channels():
        if not await check_channel_membership(context.bot, user.id):
            return await send_channel_gate(msg, context)

    text = (msg.text or msg.caption or "").strip()

    # Admins explicitly switch between isolated User and Admin panels.
    if is_admin(user.id):
        context.user_data.setdefault("active_panel", "admin")
        if text == "👤 User Panel":
            clear_user_state(context)
            context.user_data["active_panel"] = "user"
            return await msg.reply_text(
                "👤 <b>User Panel সক্রিয় হয়েছে।</b>\nএখন User Panel-এর অপশনগুলো ব্যবহার করতে পারবেন। Admin Panel-এ ফিরতে /adminpanel লিখুন।",
                parse_mode="HTML", reply_markup=main_menu(user.id),
            )
        if text == "🔐 Admin Panel":
            clear_user_state(context)
            context.user_data["active_panel"] = "admin"
            return await msg.reply_text(
                "🔐 <b>Administrator Dashboard</b>",
                parse_mode="HTML", reply_markup=get_dynamic_admin_menu(user.id),
            )

    active_panel = context.user_data.get("active_panel", "admin" if is_admin(user.id) else "user")

    # Block links/domains from non-admin users
    if not is_admin(user.id) and LINK_PATTERN.search(text):
        try:
            await msg.delete()
        except Exception:
            pass
        return await msg.reply_text(
            "❌ <b>সতর্কতা:</b> এই যেকোনো প্রকার লিংক (Link) বা ডোমেইন শেয়ার করা সম্পূর্ণ নিষিদ্ধ!\n• অনুগ্রহ করে লিংক ছাড়া সঠিক তথ্য দিন।",
            parse_mode="HTML",
        )

    step = context.user_data.get("step")
    cancel_kb = InlineKeyboardMarkup([[InlineKeyboardButton("✕ Cancel", callback_data="cancel")]])

    # Admin-only private payment proof upload. Store only Telegram file_id in MongoDB.
    if step == "admin_payment_proof_photo" and is_admin(user.id) and active_panel == "admin":
        oid = context.user_data.get("admin_payment_proof_order_id")
        if not msg.photo:
            return await msg.reply_text("❌ Payment Proof হিসেবে একটি Photo/Screenshot পাঠান।")
        order_row = orders_col.find_one({"id": oid})
        if not order_row or order_row.get("status") not in ("approved_pending_payment", "approved_pending_payout", "pending"):
            clear_user_state(context)
            return await msg.reply_text("⚠️ Order আর Paid করার অবস্থায় নেই। Admin Dashboard থেকে Status যাচাই করুন।")
        photo_file_id = msg.photo[-1].file_id
        proof_code = _new_payment_proof_code()
        proof_record = {
            "proof_id": proof_code,
            "proof_code": proof_code,  # legacy field retained for existing lookup/display paths
            "order_id": oid,
            "order_type": "sell",
            "user_id": order_row.get("user_id"),
            "photo_file_id": photo_file_id,
            "status": "Paid",
            "uploaded_by": user.id,
            "created_at": get_bd_time(),
        }
        try:
            payment_proofs_col.insert_one(proof_record)
        except Exception:
            log.exception("Could not save payment proof for order #%s", oid)
            return await msg.reply_text("❌ Proof ছবি Database-এ সেভ করা যায়নি। আবার চেষ্টা করুন।")
        orders_col.update_one({"id": oid}, {"$set": {"payment_proof_code": proof_code}})
        paid_ok = await process_successful_paid(oid, context, admin_user=user, proof_code=proof_code)
        if not paid_ok:
            payment_proofs_col.delete_one({"proof_code": proof_code})
            orders_col.update_one({"id": oid}, {"$unset": {"payment_proof_code": ""}})
            return await msg.reply_text("⚠️ Order Paid করা যায়নি। Proof record বাতিল করা হয়েছে; Status যাচাই করুন।")
        try:
            await msg.delete()
        except Exception:
            pass
        clear_user_state(context)
        return await msg.reply_text(
            f"✅ <b>Order ID #{order_public_id(order_row)} Paid Successfully</b>\n\n"
            f"🧾 Proof ID: <code>{proof_code}</code>\n"
            "এই Proof ID Admin ও সংশ্লিষ্ট User বটকে পাঠালে সংরক্ষিত Proof Photo দেখতে পারবেন।",
            parse_mode="HTML",
            reply_markup=get_dynamic_admin_menu(user.id),
        )

    # Proof-code lookup is available to both users and admins.
    if text and PAYMENT_PROOF_CODE_PATTERN.fullmatch(text):
        try:
            await msg.delete()
        except Exception:
            pass
        return await _show_payment_proof_by_code(msg, text)

    if step == "awaiting_payment_number":
        return await _handle_payment_number_input(msg, user, context, text)

    if step == "awaiting_reject_reason" and is_admin(user.id) and active_panel == "admin":
        return await _handle_reject_reason_input(msg, user, context, text)

    if is_admin(user.id) and active_panel == "admin" and ADMIN_SEARCH_PHONE_PATTERN.fullmatch(text):
        return await _handle_admin_phone_search(msg, user, context, text)

    if step == "awaiting_bdt_withdraw_amount":
        try:
            w_amt = Decimal(text)
            if not w_amt.is_finite() or w_amt < MIN_WITHDRAW_BDT:
                return await msg.reply_text("❌ মিনিমাম ৫০ টাকা উইথড্র করতে হবে। সঠিক অ্যামাউন্ট লিখুন:")
        except Exception:
            return await msg.reply_text("❌ সঠিক সংখ্যা লিখুন:")
        try:
            await msg.delete()
        except Exception:
            pass
        u_data = users_col.find_one({"user_id": user.id})
        wallet_bal = Decimal(str(u_data.get("mini_wallet", "0"))) if u_data else Decimal("0")
        if wallet_bal < w_amt:
            return await msg.reply_text(f"❌ পর্যাপ্ত ওয়ালেট ব্যালেন্স নেই! বর্তমান ব্যালেন্স: ৳{money(wallet_bal)}")
        wid = generate_unique_order_id()
        context.user_data.update({"withdraw_req_id": wid, "withdraw_amount": str(w_amt)})
        return await msg.reply_text(
            f"💸 <b>Wallet BDT Withdrawal</b>\n\n• উইথড্র পরিমাণ: ৳<b>{money(w_amt)}</b>\n\n💳 কোন নম্বরে টাকা নিতে চান? পেমেন্ট মেথড নির্বাচন করুন:",
            parse_mode="HTML",
            reply_markup=create_payout_menu("wpayout", wid, user.id),
        )

    if step == "awaiting_withdraw_number":
        wid = context.user_data.get("withdraw_req_id")
        w_method = context.user_data.get("withdraw_method")
        w_amount = context.user_data.get("withdraw_final_amount")
        w_wallet_diff = context.user_data.get("withdraw_wallet_diff", "+0")
        if not wid or not w_method:
            return await msg.reply_text("❌ কোনো সক্রিয় উইথড্র সেশন পাওয়া যায়নি। দয়া করে আবার শুরু করুন।")

        is_photo = bool(msg.photo)
        if w_method == "Bangla QR":
            if not is_photo:
                return await msg.reply_text("❌ Bangla QR Withdrawal-এর জন্য অবশ্যই QR Code-এর Photo পাঠাতে হবে।")
            num_val = f"Photo [File ID: {msg.photo[-1].file_id}]"
        else:
            if is_photo or not msg.text:
                return await msg.reply_text("❌ অনুগ্রহ করে Text হিসেবে বৈধ মোবাইল নম্বর দিন।")
            num_val = re.sub(r"[\s-]", "", text)
            if not BD_PHONE_PATTERN.fullmatch(num_val):
                return await msg.reply_text("❌ সঠিক বাংলাদেশি মোবাইল নম্বর দিন (যেমন 01712345678)।")

        try:
            await msg.delete()
        except Exception:
            pass

        if w_method == "Recharge" and not is_photo:
            context.user_data["withdraw_number"] = num_val
            context.user_data["step"] = "awaiting_withdraw_operator"
            return await msg.reply_text("🔸 আপনার সিমটি সিলেক্ট করুন নিচে থেকে...", reply_markup=create_operator_menu("w_op", wid))

        if w_method in PAYMENT_NUMBER_METHODS and not is_photo:
            return await submit_withdraw_request(user, context, wid, w_method, num_val, is_photo=False)

        diff_val = Decimal(str(w_wallet_diff).replace("+", "")) if w_wallet_diff != "0" else Decimal("0")
        requested_amount = Decimal(str(context.user_data.get("withdraw_amount", w_amount)).replace(",", ""))
        reserved_debit = requested_amount - diff_val
        if reserved_debit <= 0:
            return await msg.reply_text("❌ Withdraw amount invalid। আবার চেষ্টা করুন।", reply_markup=main_menu(user.id if is_admin(user.id) else None))

        withdrawal_doc = {
            "id": wid,
            "withdrawal_id": generate_withdrawal_id(),
            "log_id": register_transaction_log("withdrawal", user.id, user.username, user.full_name, wid, amount=w_amount, network=w_method, status="pending"),
            "user_id": user.id,
            "username": user.username or "",
            "amount": w_amount,
            "requested_amount": str(requested_amount),
            "method": w_method,
            "number": num_val,
            "wallet_diff": w_wallet_diff,
            "reserved_amount": str(reserved_debit),
            "balance_reserved": True,
            "status": "pending",
            "created_at": get_bd_time(),
        }
        if not reserve_wallet_and_create_withdrawal(
            user.id, reserved_debit, f"withdrawal:{wid}:reserve", withdrawal_doc
        ):
            return await msg.reply_text("❌ Withdraw নিরাপদে সম্পন্ন হয়নি। Wallet balance পুনরায় যাচাই করুন; প্রয়োজনে Support-এ যোগাযোগ করুন।", reply_markup=main_menu(user.id if is_admin(user.id) else None))

        withdrawal_display_id = withdrawal_public_id(withdraw_requests_col.find_one({"id": wid}) or {"id": wid})
        wallet_diff_info = f" | Wallet: {w_wallet_diff}৳" if w_wallet_diff != "+0" else ""
        admin_w_msg = (
            f"🏧 <b>Wallet Withdraw Request <code>#{withdrawal_display_id}</code>!</b>\n\n"
            f"👤 User ID: <code>{user.id}</code>\n"
            f"🏷️ Username: <b>@{escape(user.username or 'N/A')}</b>\n"
            f"💰 Amount: ৳<b>{w_amount} BDT</b>{wallet_diff_info}\n"
            f"🌐 Method: <b>{w_method}</b>\n"
            f"📱 Number: <code>{escape(num_val)}</code>\n"
            f"📌 Status: <code>pending</code>\n"
            f"⏱️ Time: <i>{get_bd_time()}</i>"
        )
        admin_kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Paid", callback_data=f"w_paid:{wid}"),
            InlineKeyboardButton("❌ Reject Request", callback_data=f"w_reject:{wid}"),
        ]])
        try:
            if is_photo:
                await context.bot.send_photo(ADMIN_ID, msg.photo[-1].file_id, caption=admin_w_msg, parse_mode="HTML", reply_markup=admin_kb)
            else:
                await context.bot.send_message(ADMIN_ID, admin_w_msg, parse_mode="HTML", reply_markup=admin_kb)
        except Exception:
            pass
        try:
            await context.bot.send_message(ADMIN_ID, "📊 Admin menu refreshed.", reply_markup=get_dynamic_admin_menu(ADMIN_ID))
        except Exception:
            pass

        clear_user_state(context)
        num_display = "🖼️ [QR Code]" if num_val.startswith("Photo [File ID:") else f"<code>{escape(num_val)}</code>"
        return await msg.reply_photo(
            photo=PHOTO_WITHDRAWAL_NUMBER_SUBMITTED,
            caption=(
                f"🏧 Withdraw ID: <code>#{withdrawal_display_id}</code>\n"
                f"💳 Payout : <b>{w_method}</b> ({num_display})\n\n"
                "✅ Successfully submitted.\n"
                "⏳ Waiting for admin's Payment...\n"
                "🔸দয়া করে কিছুক্ষণ অপেক্ষা করুন 🙏"
            ),
            parse_mode="HTML",
            reply_markup=main_menu(user.id if is_admin(user.id) else None),
        )

    if step == "awaiting_withdraw_operator":
        wid = context.user_data.get("withdraw_req_id")
        return await msg.reply_text("⚠️ অনুগ্রহ করে নিচের বাটন থেকে আপনার সিম অপারেটর সিলেক্ট করুন:", reply_markup=create_operator_menu("w_op", wid))

    if text == "💳 My Wallet":
        u_data = users_col.find_one({"user_id": user.id})
        wallet_bal = Decimal(str(u_data.get("mini_wallet", "0"))) if u_data else Decimal("0")
        wallet_msg = f"💳 <b>Wallet Dashboard</b>\n\n• বর্তমান ওয়ালেট ব্যালেন্স: ৳<b>{money(wallet_bal)}</b>\n• সর্বনিম্ন withdraw ৳৫০\n\n"
        wallet_kb_buttons = [[]]
        if wallet_bal >= MIN_WITHDRAW_BDT:
            wallet_kb_buttons[0].append(InlineKeyboardButton("\U0001fa8e BDT Withdraw", callback_data="wallet_withdraw_menu"))
        wallet_kb_buttons[0].append(InlineKeyboardButton("📜 History", callback_data="user_wallet_history"))
        return await msg.reply_photo(
            photo=PHOTO_WALLET,
            caption=wallet_msg,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(wallet_kb_buttons),
        )

    if step == "awaiting_calc_amount" and not is_admin(user.id):
        try:
            amt = Decimal(text)
            min_l, max_l = get_min_max_limits()
            if not min_l <= amt <= max_l:
                return await msg.reply_text(
                    f"❌ অ্যামাউন্ট অবশ্যই <code>{min_l}</code> থেকে <code>{max_l}</code> USDT-এর মধ্যে হতে হবে। পুনরায় সঠিক অ্যামাউন্ট লিখুন:",
                    parse_mode="HTML",
                )
            try:
                await msg.delete()
            except Exception:
                pass
            _, rate, _ = calculate_payout(amt, "bKash")
            gross_bdt = (amt * rate).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            bdt_other_methods = max(gross_bdt - Decimal("5"), Decimal("0"))
            rounded_other, diff_other = round_to_nearest_ten(bdt_other_methods)
            rounded_rec, diff_rec = round_to_nearest_ten(gross_bdt)
            calc_res = (
                f"🧮 <b>Live Rate Calculation Preview</b>\n\n"
                f"💰 <b>Amount:</b> <code>{amt} USDT</code>\n"
                f"📈 <b>Rate:</b> ৳<code>{money(rate)}</code> BDT / USDT\n"
                f"💵 <b>Gross BDT:</b> ৳<code>{money(gross_bdt)}</code>\n\n"
                f"📥 <b>Net Receivable Amounts:</b>\n"
                f"• <b>Other Methods (Fee 5৳):</b> <b>৳<code>{money(rounded_other)}</code> BDT</b> (Wallet Adj: +{diff_other}৳)\n"
                f"• <b>Mobile Recharge (0৳ fee):</b> <b>৳<code>{money(rounded_rec)}</code> BDT</b> (Wallet Adj: +{diff_rec}৳)"
            )
            clear_user_state(context)
            return await msg.reply_text(calc_res, parse_mode="HTML", reply_markup=main_menu(user.id if is_admin(user.id) else None))
        except Exception:
            return await msg.reply_text("❌ সঠিক সংখ্যা (Amount) টাইপ করুন।")

    if is_admin(user.id) and active_panel == "admin":
        admin_result = await _handle_admin_menu_and_steps(msg, user, context, text, step)
        if admin_result is not None:
            return admin_result

    # Do not allow User Panel menu actions while Admin Panel is active.
    user_panel_labels = {
        "🏠 Main Menu", "📈 Live Rates", "🏆 Leaderboard", "💰 sell $ ₮", "💰 Sell USDT",
        "📦 Order History", "👤 My Profile", "🧮 Rate Calculator", "👥 Refer & earn",
        "💳 My Wallet", "📞 Support & others", "📞 Support", "✆ Support",
        "💸 Live Transactions", "❓ Help Center (FAQ)", "📜 Rules & Privacy Policy",
        "💳 Payment Methods", "📥 Payment Methods",
    }
    if is_admin(user.id) and active_panel == "admin" and text in user_panel_labels:
        return await msg.reply_text("⚠️ আপনি এখন Admin Panel-এ আছেন। User Panel ব্যবহার করতে '👤 User Panel' চাপুন।", reply_markup=get_dynamic_admin_menu(user.id))

    # Do not allow Admin Panel menu actions while User Panel is active.
    admin_panel_labels = {
        "🔄 Refresh Dashboard", "📢 Broadcast Message", "➕ Adjust User Wallet",
        "📦 Sell Order History", "🏧 Withdrawal History", "📚 Complete Transaction History", "⚙️ More Settings",
        "💱 Update Exchange Rates", "👥 Referral Commission", "🛠️ Manage Payment Methods",
        "⚙️ Set Transaction Limits", "👥 Manage Administrators", "🏆 Leaderboard Rewards",
        "📋 Admin Activity Log", "⭐ Customer Reviews", "🔙 Admin Dashboard",
    }
    if is_admin(user.id) and active_panel == "user" and (text in admin_panel_labels or text.startswith(("💸 Pending Payments", "⏳ Pending Orders", "🏧 Withdrawal Requests"))):
        return await msg.reply_text("⚠️ আপনি এখন User Panel-এ আছেন। Admin কাজ করতে /adminpanel লিখুন।", reply_markup=main_menu(user.id))

    # General user menu buttons
    if text == "🏠 Main Menu":
        clear_user_state(context)
        return await msg.reply_text("🏠 আপনি মূল মেনুতে ফিরে এসেছেন...", reply_markup=main_menu(user.id if is_admin(user.id) else None))

    if text == "📈 Live Rates":
        return await msg.reply_photo(photo=PHOTO_RATES, caption=rates_text(), parse_mode="HTML", reply_markup=main_menu(user.id if is_admin(user.id) else None))

    if text == "🏆 Leaderboard":
        return await leaderboard_command(update, context)

    if text in ("💰 sell $ ₮", "💰 Sell USDT"):
        await delete_active_inline_message(context, user.id)
        clear_user_state(context)
        if not get_active_saved_payment_methods(user.id):
            return await prompt_for_active_payout_number(msg, user.id)
        context.user_data["step"] = "amount"
        min_amt_l, max_amt_l = get_min_max_limits()
        return await msg.reply_photo(
            photo=PHOTO_SELL_AMOUNT,
            caption=f"🔸 আপনি কত পরিমাণ USDT বিক্রি করতে চান তা লিখুন।\n\nMinimum: <code>{min_amt_l} USDT</code> | Max: <code>{max_amt_l} USDT</code>",
            parse_mode="HTML",
            reply_markup=main_menu(user.id if is_admin(user.id) else None),
        )

    if text == "📦 Order History":
        return await my_orders(update, context)

    if text == "👤 My Profile":
        return await user_profile(update, context)

    if text == "🧮 Rate Calculator":
        return await live_calculator(update, context)

    if text == "👥 Refer & earn":
        return await refer_stats(update, context)

    if text in ("💳 Payment Methods", "📥 Payment Methods"):
        active = get_active_payout_methods()
        methods_str = "\n".join(f"• <b>{m}</b>" for m in active) if active else "দুঃখিত, বর্তমানে কোনো পেমেন্ট মেথড সচল নেই।"
        methods_caption = f"📥 <b>বর্তমানে সচল পেমেন্ট মেথডসমূহ:</b>\n\n{methods_str}\n\n🔸 আপনি এই মাধ্যমগুলোর মাধ্যমে টাকা গ্রহণ করতে পারবেন।"
        return await msg.reply_photo(
            photo=PHOTO_ACTIVE_PAYOUT,
            caption=methods_caption,
            parse_mode="HTML",
            reply_markup=main_menu(user.id if is_admin(user.id) else None),
        )

    if text == "📞 Support & others":
        return await msg.reply_text(
            "📞 <b>Help & Support Center</b>\n\nআপনার প্রয়োজন অনুযায়ী নিচের একটি অপশন নির্বাচন করুন।",
            parse_mode="HTML",
            reply_markup=support_menu(),
        )

    if text == "💸 Live Transactions":
        return await msg.reply_text(
            "অফিশিয়াল লাইভ ট্রানজ্যাকশন আপডেট দেখতে নিচের বাটনে ক্লিক করুন।",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("💸 Live Transactions Channel", url=CHANNEL_INVITE_LINK)]]),
        )

    if text in ("📞 Support", "✆ Support"):
        support_caption = (
            "💬 <b>ⒹⓇ sell bot Support</b>\n\n"
            "কোনো সমস্যা বা সহায়তার প্রয়োজন হলে নিচের বাটনে চাপ দিয়ে সরাসরি Admin-এর সাথে যোগাযোগ করুন।\n\n"
            "🔹 আপনার সমস্যাটি বিস্তারিতভাবে Admin-কে জানাতে পারবেন।"
        )
        support_kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("💬 Contact Admin", url=f"https://t.me/{ADMIN_USERNAME}")
        ]])
        return await msg.reply_photo(
            photo=PHOTO_SUPPORT, caption=support_caption, parse_mode="HTML", reply_markup=support_kb
        )

    if text == "❓ Help Center (FAQ)":
        faq_inline_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🎬 bot এ কীভাবে sell দিতে হয় ?", url=FAQ_HOW_TO_SELL_LINK)],
            [InlineKeyboardButton("💌 Gmail Farm PRO থেকে সরাসরি sell ?", url=FAQ_GMAIL_FARM_LINK)],
            [InlineKeyboardButton("🪧 Trx ID/ Trx hash কী?", url=FAQ_PAYMENT_PROOF_LINK)],
            [InlineKeyboardButton("✕ Close", callback_data="close_faq")],
        ])
        return await msg.reply_text(
            "❓ <b>Help Center — Frequently Asked Questions</b>\n\nআপনার প্রশ্নের উত্তর জানতে নিচের প্রাসঙ্গিক বিষয়টি নির্বাচন করুন।",
            parse_mode="HTML",
            reply_markup=faq_inline_kb,
        )

    if text == "📜 Rules & Privacy Policy":
        rules_pp_kb = InlineKeyboardMarkup([[InlineKeyboardButton("📜 Rules & Privacy Policy", url=PRIVACY_POLICY_URL)]])
        return await msg.reply_text(
            "<b>📜 Rules & Privacy Policy</b>\n\n🔸নিয়মাবলী ও গোপনীয়তা নীতি দেখতে নিচের বাটনে চাপ দিন...",
            parse_mode="HTML",
            reply_markup=rules_pp_kb,
        )

    min_amt_limit, max_amt_limit = get_min_max_limits()

    if not step:
        if is_admin(user.id) and active_panel == "admin":
            return await msg.reply_text("Admin Panel-এর অপশন নির্বাচন করুন অথবা User Panel-এ যেতে '👤 User Panel' চাপুন।", reply_markup=get_dynamic_admin_menu(user.id))
        return await msg.reply_text("নিচের মেনু বাটন থেকে আপনার অপশন নির্বাচন করুন...", reply_markup=main_menu(user.id if is_admin(user.id) else None))

    # Sell flow steps
    if step == "amount":
        if not get_active_saved_payment_methods(user.id):
            context.user_data.pop("step", None)
            return await prompt_for_active_payout_number(msg, user.id)
        try:
            amt = Decimal(text)
        except Exception:
            return await msg.reply_text("😡 একটি সঠিক USDT amount দিন।")
        if not amt.is_finite() or not min_amt_limit <= amt <= max_amt_limit:
            return await msg.reply_text(
                f"🔸USDT amount অবশ্যই <code>{min_amt_limit}</code> থেকে <code>{max_amt_limit}</code> এর মধ্যে হতে হবে।",
                parse_mode="HTML",
            )
        try:
            await msg.delete()
        except Exception:
            pass

        daily_limit = get_daily_limit()
        today_date = datetime.now(BD_TZ).strftime("%Y-%m-%d")
        todays_orders = list(orders_col.find({
            "created_at": {"$regex": f"^{today_date}"},
            "status": "paid",
            "type": {"$ne": "admin_add"},
        }))
        total_today_sold = sum((Decimal(str(o.get("amount", "0"))) for o in todays_orders))
        remaining_limit = max(daily_limit - total_today_sold, Decimal("0"))
        u_doc = users_col.find_one({"user_id": user.id})
        extra_allowed = Decimal(u_doc.get(f"allowed_extra_limit_{today_date}", "0")) if u_doc else Decimal("0")

        if amt > remaining_limit and amt > extra_allowed:
            context.user_data["pending_over_limit_amt"] = str(amt)
            exceeded_kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("📨 অ্যাডমিনকে লিমিট বাড়ানোর অনুরোধ পাঠান", callback_data=f"req_limit_boost:{user.id}:{amt}"),
            ]])
            return await msg.reply_text(
                f"⚠️ <b>Admin এর দৈনিক লিমিট সংক্রান্ত বার্তা!</b>\n\n"
                f"• আজকের দৈনিক লিমিট: <b>{daily_limit} USDT</b>\n"
                f"• ইতিমধ্যেই বিক্রি হয়েছে: <b>{total_today_sold} USDT</b>\n"
                f"• বাকি আছে: <b>{remaining_limit} USDT</b>\n\n"
                f"আপনি সেল করতে চাচ্ছেন: <b>{amt} USDT</b>\n\n"
                f"❌ আপনি সর্বোচ্চ <b>{remaining_limit} USDT</b> sell করতে পারবেন অথবা নিচে বাটনে ক্লিক করে অ্যাডমিনকে নোটিশ পাঠাতে পারেন:",
                parse_mode="HTML",
                reply_markup=exceeded_kb,
            )

        rate = None
        for tier in get_rate_tiers():
            if Decimal(tier["min"]) <= amt <= Decimal(tier["max"]):
                rate = Decimal(tier["rate"])
                break
        if rate is None:
            return await msg.reply_text("🚫 এই amount-এর জন্য কোনো rate নির্ধারিত নেই।")

        base_bdt = (amt * rate).quantize(Decimal("1"), rounding=ROUND_DOWN)
        ref_bonus = Decimal("0")
        total_bdt = base_bdt + ref_bonus
        context.user_data.update({
            "amount": str(amt),
            "rate": str(rate),
            "bdt": money(base_bdt),
            "ref_bonus_used": money(ref_bonus),
            "total_bdt": money(total_bdt),
            "step": "network",
        })
        msg_text = (
            f"💰 <b>Amount:</b> <code>{amt}$ = {money(base_bdt)}৳</code>\n"
            f"📈 <b>Rate:</b> ৳<code>{money(rate)}</code>\n"
            f"💵 <b>Total Receivable:</b> <b>৳<code>{money(total_bdt)}</code></b>\n\n"
            f"🔸 নিচে থেকে পেমেন্ট নেটওয়ার্ক নির্বাচন করুন..."
        )
        network_prompt = await msg.reply_text(msg_text, parse_mode="HTML", reply_markup=network_menu(amt))
        context.user_data["active_network_menu"] = {"chat_id": network_prompt.chat_id, "message_id": network_prompt.message_id}
        return network_prompt

    if step == "txid":
        non_text = (
            not msg.text
            or msg.photo
            or msg.document
            or msg.audio
            or msg.voice
            or msg.video
            or msg.animation
            or msg.sticker
            or msg.video_note
        )
        network = str(context.user_data.get("network") or "").strip()
        is_bep20 = network in ("BEP-20", "Polygon", "Plasma")

        if non_text:
            if is_bep20:
                return await msg.reply_text(
                    f"❌ {escape(network)}-এর ক্ষেত্রে শুধু Transaction ID / Hash Text হিসেবে পাঠান। Screenshot বা অন্য কোনো Media গ্রহণ করা হয় না."
                )
            return await msg.reply_text(
                f"❌ {escape(network)}-এর ক্ষেত্রে শুধু Transaction Hash Text হিসেবে পাঠান। Screenshot বা Document গ্রহণ করা হয় না।",
                parse_mode="HTML",
            )

        proof_text = msg.text.strip()
        if is_bep20:
            # Malformed hashes are still passed to verifier for a clear rejection.
            proof_type = "TxID / Tx Hash"
            normalized_proof = proof_text.lower().removeprefix("0x")
        else:
            return await msg.reply_text(
                "❌ Transaction Hash সঠিক নয়। 64-character Hash পাঠান।",
                parse_mode="HTML",
            )
        try:
            await msg.delete()
        except Exception:
            pass

        data = context.user_data.copy()
        is_bep20 = data.get("network") in ("BEP-20", "Polygon", "Plasma")
        tx_ui = context.user_data.pop("tx_verification_ui", None)
        if is_bep20 and tx_ui:
            try:
                await context.bot.delete_message(
                    chat_id=tx_ui["chat_id"], message_id=tx_ui["message_id"]
                )
            except Exception:
                log.debug("Could not delete transaction verification prompt", exc_info=True)
        if is_bep20:
            # Approved EVM transaction hashes are globally reserved across supported networks.
            already_approved = approved_bep20_hashes_col.find_one({"txid_normalized": normalized_proof})
            if not already_approved and normalized_proof:
                already_approved = orders_col.find_one({
                    "network": {"$in": ["BEP-20", "Polygon", "Plasma"]},
                    "txid_normalized": normalized_proof,
                    "$or": [
                        {"auto_approved": True},
                        {"status": {"$in": ["approved_pending_payout", "approved_pending_payment", "paid"]}},
                    ],
                })
            if already_approved:
                clear_user_state(context)
                return await msg.reply_text(
                    "⛔ এই Transaction Hash ইতোমধ্যে অন্য একটি Order-এ Pending বা Approved আছে। একই Hash দিয়ে নতুন Order করা যাবে না।",
                    reply_markup=main_menu(user.id if is_admin(user.id) else None),
                )
        elif orders_col.find_one({"$or": [{"txid": proof_text}, {"txid_normalized": normalized_proof}]}):
            clear_user_state(context)
            return await msg.reply_text(
                "⚠️ এই Trx ID/Hash ইতোমধ্যে ব্যবহার করা হয়েছে।\nঅনুগ্রহ করে সঠিক ও নতুন ID পাঠান।",
                parse_mode="HTML",
                reply_markup=main_menu(user.id if is_admin(user.id) else None),
            )

        data = context.user_data.copy()
        required_keys = ("amount", "rate", "bdt", "ref_bonus_used", "total_bdt", "network", "address")
        if any(key not in data for key in required_keys):
            clear_user_state(context)
            return await msg.reply_text("❌ Sell session পাওয়া যায়নি। অনুগ্রহ করে নতুন করে Sell Order শুরু করুন।", reply_markup=main_menu(user.id if is_admin(user.id) else None))

        bd_time = get_bd_time()
        try:
            oid = generate_unique_order_id()
            orders_col.insert_one({
                "id": oid,
                "order_id": generate_order_id(),
                "log_id": register_transaction_log("sell_order", user.id, user.username, user.full_name, oid, amount=data["amount"], amount_bdt=data["total_bdt"], network=data["network"], status="pending_verification"),
                "user_id": user.id,
                "username": user.username or "",
                "full_name": user.full_name or "",
                "amount": data["amount"],
                "rate": data["rate"],
                "bdt": data["bdt"],
                "ref_bonus_used": data["ref_bonus_used"],
                "total_bdt": data["total_bdt"],
                "network": data["network"],
                "address": data["address"],
                "txid": proof_text,
                "txid_normalized": normalized_proof,
                "proof_type": proof_type,
                # Internal-only retry state; no Pending choice is exposed to users/admins.
                # ২ মিনিট পর্যন্ত RPC verification retry করবে, এরপর final Reject হবে।
                "status": "pending_verification",
                "created_at": bd_time,
                # The 2-minute verification deadline starts at submission, not
                # after the first RPC call returns.
                "rpc_pending_started_at": datetime.now(BD_TZ).isoformat(),
                "rpc_pending_expires_at": (datetime.now(BD_TZ) + timedelta(minutes=2)).isoformat(),
                "payout": "",
                "payout_number": "",
                "channel_msg_id": 0,
                "fast_payment": False,
            })
        except Exception:
            log.exception("Could not save sell order / duplicate proof")
            clear_user_state(context)
            return await msg.reply_text(
                "⚠️ এই Trx ID/Hash ইতোমধ্যে ব্যবহার করা হয়েছে।\n• অনুগ্রহ করে নতুন ID দিয়ে আবার চেষ্টা করুন।",
                reply_markup=main_menu(user.id if is_admin(user.id) else None),
            )

        # Lock the TxID globally before RPC verification. The unique index is
        # the concurrency arbiter across BEP-20, Polygon and Plasma.
        if is_bep20 and TX_HASH_PATTERN.fullmatch(proof_text):
            locked, lock_reason = _reserve_pending_evm_hash(
                oid, user.id, data["network"], proof_text
            )
            if not locked:
                orders_col.delete_one({"id": oid, "user_id": user.id, "status": "pending_verification"})
                clear_user_state(context)
                return await msg.reply_text(
                    "⛔ এই Transaction Hash ইতোমধ্যে অন্য একটি Order-এ Pending বা ব্যবহৃত আছে। "
                    "একই Payment দিয়ে নতুন Order তৈরি করা যাবে না।",
                    reply_markup=main_menu(user.id if is_admin(user.id) else None),
                )

        order_display_id = order_public_id(orders_col.find_one({"id": oid}) or {"id": oid})

        # BEP-20 and Polygon use the same automatic on-chain verification flow.
        if is_bep20:
            # Keep one temporary loading message visible during RPC verification.
            verification_animation = None
            loading_message = None
            try:
                verification_animation = await context.bot.send_animation(
                    chat_id=user.id, animation=BEP20_VERIFY_ANIMATION_FILE_ID,
                    caption=f"⏳ <b>{escape(data['network'])} USDT যাচাই করা হচ্ছে...</b>\nঅনুগ্রহ করে অপেক্ষা করুন।",
                    parse_mode="HTML",
                )
            except Exception:
                log.warning("Hourglass animation could not be sent; using text fallback", exc_info=True)
                try:
                    loading_message = await context.bot.send_message(
                        chat_id=user.id,
                        text=f"⏳ <b>{escape(data['network'])} Transaction যাচাই করা হচ্ছে...</b>\nঅনুগ্রহ করে অপেক্ষা করুন।",
                        parse_mode="HTML",
                    )
                except Exception:
                    log.exception("Could not send verification loading message")

            try:
                verifier = _auto_chain_verifier(data["network"])
                if verifier is None:
                    raise RuntimeError(f"No verifier configured for selected network: {data['network']}")
                verification = await asyncio.to_thread(
                    verifier, proof_text, data["amount"], data["address"]
                )
                if not isinstance(verification, dict) or not verification.get("status"):
                    raise ValueError("Verifier returned an invalid response.")
            except Exception:
                log.exception(
                    "%s verifier failed for order #%s; closing this attempt as RPC-not-found",
                    data.get("network"), oid,
                )
                verification = {
                    "status": "pending",
                    "reason": "এই Hash-এর Transaction এখনো RPC-তে পাওয়া যায়নি। কিছুক্ষণ পর আবার চেষ্টা করুন।",
                }
            finally:
                for temporary_message in (verification_animation, loading_message):
                    if temporary_message is not None:
                        try:
                            await temporary_message.delete()
                        except Exception:
                            log.debug("Could not delete temporary verification message", exc_info=True)
            # Inconclusive verification must remain pending. The background
            # worker will retry this exact order/hash; do not ask the user to
            # create a second order and do not mark a genuine payment rejected.
            if verification.get("status") == "pending":
                reason = str(verification.get("reason", "সাময়িক verification সমস্যা"))
                pending_now = datetime.now(BD_TZ)
                orders_col.update_one(
                    {"id": oid, "user_id": user.id, "status": "pending_verification",
                     "rpc_pending_started_at": {"$exists": False}},
                    {"$set": {
                        "rpc_pending_started_at": pending_now.isoformat(),
                        "rpc_pending_expires_at": (pending_now + timedelta(minutes=2)).isoformat(),
                    }},
                )
                orders_col.update_one(
                    {"id": oid, "user_id": user.id, "status": "pending_verification"},
                    {"$set": {
                        "bep20_verification": verification,
                        "bep20_verification_pending": True,
                        "bep20_last_checked_at": get_bd_time(),
                    }},
                )
                clear_user_state(context)
                pending_caption = (
                    f"📦 Order ID: <code>#{order_display_id}</code>\n"
                    f"🔗 TxID: {tx_explorer_link(data['network'], proof_text)}\n\n"
                    "🔄 <b>Payment Verification Running</b>\n\n"
                    f"📋 <b>যাচাইয়ের অবস্থা:</b> {escape(reason)}\n\n"
                    "Bot সর্বোচ্চ ২ মিনিট স্বয়ংক্রিয়ভাবে পুনরায় verification করবে। "
                    "২ মিনিটের মধ্যে verification সম্পন্ন না হলে Order Reject হবে; পরে একই TxID দিয়ে আবার চেষ্টা করতে পারবেন।"
                )
                if tx_ui:
                    try:
                        return await context.bot.edit_message_text(
                            chat_id=tx_ui["chat_id"], message_id=tx_ui["message_id"],
                            text=pending_caption, parse_mode="HTML",
                            reply_markup=main_menu(user.id if is_admin(user.id) else None),
                        )
                    except Exception:
                        log.exception("Could not edit pending verification message for order #%s", oid)
                return await msg.reply_text(
                    pending_caption, parse_mode="HTML",
                    reply_markup=main_menu(user.id if is_admin(user.id) else None),
                )

            is_verified = verification.get("status") == "verified"
            reject_reason = str(verification.get("reason", "TxID/Hash সঠিক নয়।"))

            if is_verified:
                # Use the single reservation helper for every approval path.
                # Its unique MongoDB index is the final concurrency arbiter.
                reserved, reserve_reason = _reserve_verified_evm_hash(
                    oid, user.id, data["network"], proof_text
                )
                if not reserved:
                    if "ইতোমধ্যে একটি Payment Approve" in reserve_reason:
                        is_verified = False
                        reject_reason = reserve_reason
                    else:
                        # Keep the order for audit/retry; never delete a financial
                        # record because the reservation store is temporarily unavailable.
                        pending_now = datetime.now(BD_TZ)
                        orders_col.update_one(
                            {"id": oid, "status": "pending_verification",
                             "rpc_pending_started_at": {"$exists": False}},
                            {"$set": {
                                "rpc_pending_started_at": pending_now.isoformat(),
                                "rpc_pending_expires_at": (pending_now + timedelta(minutes=2)).isoformat(),
                            }},
                        )
                        orders_col.update_one(
                            {"id": oid, "status": "pending_verification"},
                            {"$set": {
                                "bep20_verification_pending": True,
                                "bep20_reservation_error": reserve_reason,
                                "bep20_last_checked_at": get_bd_time(),
                            }},
                        )
                        clear_user_state(context)
                        return await msg.reply_text(
                            "⏳ নিরাপত্তাজনিত কারণে Approval সাময়িকভাবে Pending রাখা হয়েছে।\n"
                            f"🔗 TxID: {tx_explorer_link(data['network'], proof_text)}\n"
                            "আপনার Order সংরক্ষিত আছে; ২ মিনিটের মধ্যে যাচাই সম্পন্ন না হলে Order Rejected হবে; একই TxID দিয়ে আবার চেষ্টা করতে পারবেন।",
                            reply_markup=main_menu(user.id if is_admin(user.id) else None),
                        )

            if is_verified:
                final_status = "approved_pending_payout"
                update_fields = {
                    "status": final_status, "approved_at": get_bd_time(),
                    "auto_approved": True, "bep20_verification": verification,
                }
                admin_status = "AUTO APPROVED ✅"
                user_caption = (
                    f"📦 Order <code>#{order_public_id(orders_col.find_one({'id': oid}) or {'id': oid})}</code>\n"
                    f"🔗 TxID: {tx_explorer_link(data['network'], proof_text)}\n\n"
                    "✅ <b>Payment Verified & Auto Approved!</b>\n"
                    "💳 এখন আপনার Payout Method নির্বাচন করুন।"
                )
            else:
                final_status = "rejected"
                update_fields = {
                    "status": final_status, "reject_reason": reject_reason,
                    "rejected_at": get_bd_time(), "auto_rejected": True,
                    "bep20_verification": {**verification, "reason": reject_reason},
                }
                admin_status = "AUTO REJECTED ❌"
                user_caption = _format_auto_rejection_caption(order_display_id, reject_reason, data["network"], proof_text)

            status_change = orders_col.update_one(
                {"id": oid, "status": "pending_verification"}, {"$set": update_fields}
            )
            if status_change.modified_count != 1:
                # The 2-minute expiry worker may have finalized this order while
                # the initial RPC call was still running. Never overwrite it.
                clear_user_state(context)
                return None
            if is_verified and status_change.modified_count == 1:
                _promote_approved_evm_hash(oid, proof_text)
            elif not is_verified:
                _release_rejected_evm_hash(oid, proof_text)
            log_admin_action(
                0, "DR Sell Bot Auto Verifier", str(oid), proof_text,
                data["network"] + " " + admin_status, str(data["amount"]),
                str(data["total_bdt"]), audit_logs_col,
            )

            # Keep all automatic order notifications in the same serial layout.
            admin_txt = _format_auto_admin_notification(
                network=data["network"], order_id=order_display_id, user_id=user.id,
                username=user.username, full_name=user.full_name,
                amount=data["amount"], total_bdt=data["total_bdt"],
                receiving_address=data.get("address"), tx_hash=proof_text,
                verification=verification, status=admin_status,
                reason="Payment verified successfully." if is_verified else reject_reason,
                timestamp=bd_time,
            )
            try:
                await _send_auto_order_admin_notification(context.bot, admin_txt, oid)
            except Exception:
                log.exception("Could not notify admin about order #%s", oid)

            if is_verified:
                clear_user_state(context)
                if tx_ui:
                    try:
                        return await context.bot.edit_message_text(
                            chat_id=tx_ui["chat_id"], message_id=tx_ui["message_id"],
                            text=user_caption, parse_mode="HTML",
                            reply_markup=create_payout_menu("payout", oid, user.id),
                        )
                    except Exception:
                        log.exception("Could not edit verified transaction prompt for order #%s", oid)
                return await msg.reply_photo(
                    photo=PHOTO_AUTO_APPROVED,
                    caption=user_caption, parse_mode="HTML",
                    reply_markup=create_payout_menu("payout", oid, user.id),
                )

            clear_user_state(context)
            if tx_ui:
                try:
                    return await context.bot.edit_message_text(
                        chat_id=tx_ui["chat_id"], message_id=tx_ui["message_id"],
                        text=user_caption, parse_mode="HTML", reply_markup=main_menu(user.id if is_admin(user.id) else None),
                    )
                except Exception:
                    log.exception("Could not edit rejected transaction prompt for order #%s", oid)
            return await msg.reply_photo(
                photo=PHOTO_REJECTED,
                caption=user_caption, parse_mode="HTML", reply_markup=main_menu(user.id if is_admin(user.id) else None),
            )

        admin_txt = (
            f"🤝 <b>New Order <code>#{order_display_id}</code></b>\n"
            f"👤 User ID: <code>{user.id}</code>\n"
            f"🏷️ Username: <b>@{escape(user.username or 'N/A')}</b>\n"
            f"💰 Amount: <code>{data['amount']} USDT</code>\n"
            f"💵 Total: ৳<code>{data['total_bdt']}</code> (Base: ৳{data['bdt']} + Ref: ৳{data['ref_bonus_used']})\n"
            f"🌐 Method: <b>{escape(str(data['network']))}</b>\n"
            f"🔑 {proof_type}: {tx_explorer_link(data.get('network'), proof_text)}\n"
            f"⏱️ Time: <i>{bd_time}</i>"
        )
        try:
            await _send_auto_order_admin_notification(context.bot, admin_txt, oid)
            await context.bot.send_message(ADMIN_ID, "📊 Admin menu refreshed.", reply_markup=get_dynamic_admin_menu(ADMIN_ID))
        except Exception:
            log.exception("Could not notify admin about order #%s", oid)

        clear_user_state(context)
        if data.get("network") in ("BEP-20", "Polygon", "Plasma"):
            submitted_caption = (
                f"📦 Order ID: <code>#{order_display_id}</code>\n"
                f"🔗 TxID: {tx_explorer_link(data['network'], proof_text)}\n\n"
                f"🔎 <b>{escape(data['network'])} Transaction Verification চলছে...</b>\n"
                "প্রয়োজনীয় block confirmation সম্পন্ন হলে payment স্বয়ংক্রিয়ভাবে approve/reject হবে।\n"
                "অনুগ্রহ করে অপেক্ষা করুন।"
            )
        else:
            submitted_caption = (
                f"📦 Order ID: <code>#{order_display_id}</code>\n\n"
                "✅ Successfully submitted.\n⏳ Waiting for admin approval...\n"
                "🔸দয়া করে কিছুক্ষণ অপেক্ষা করুন 🙏"
            )
        return await msg.reply_photo(
            photo=PHOTO_NUMBER_SUBMITTED,
            caption=submitted_caption,
            parse_mode="HTML",
            reply_markup=main_menu(user.id if is_admin(user.id) else None),
        )

    if step == "bangla_qr_photo":
        oid = context.user_data.get("payout_order_id")
        if not msg.photo:
            return await msg.reply_text("❌ দয়া করে আপনার Bangla QR কোডের একটি পরিষ্কার ছবি বা স্ক্রিনশট দিন।")

        qr_photo_id = msg.photo[-1].file_id
        qr_info_str = f"Photo [File ID: {qr_photo_id}]"
        try:
            qr_id = generate_unique_bangla_qr_id()
        except Exception:
            log.exception("Could not allocate Bangla QR ID for order %s", oid)
            return await msg.reply_text("❌ QR ID তৈরি করা যায়নি। অনুগ্রহ করে আবার চেষ্টা করুন।")

        try:
            await msg.delete()
        except Exception:
            pass

        updated_qr_order = orders_col.update_one(
            {"id": oid, "user_id": user.id, "status": "approved_pending_payout", "payout": "Bangla QR"},
            {"$set": {
                "payout_number": qr_info_str,
                "bangla_qr_id": qr_id,
                "bangla_qr_photo_file_id": qr_photo_id,
                "status": "approved_pending_payment",
            }},
        )
        if updated_qr_order.modified_count != 1:
            qr_registry_col.delete_one({"qr_id": qr_id})
            clear_user_state(context)
            return await msg.reply_text(
                "❌ এই Order আর QR গ্রহণের অবস্থায় নেই। Order History থেকে Status যাচাই করুন।",
                reply_markup=main_menu(user.id if is_admin(user.id) else None),
            )
        row = orders_col.find_one({"id": oid, "user_id": user.id})
        if not row:
            clear_user_state(context)
            return await msg.reply_text("Order পাওয়া যায়নি। সাপোর্ট এ যোগাযোগ করুন", reply_markup=main_menu(user.id if is_admin(user.id) else None))

        qr_registry_col.update_one(
            {"qr_id": qr_id},
            {"$set": {
                "order_id": oid,
                "user_id": row["user_id"],
                "photo_file_id": qr_photo_id,
                "amount_usdt": row.get("amount", ""),
                "total_bdt": row.get("total_bdt", ""),
                "payout": row.get("payout", "Bangla QR"),
                "status": row.get("status"),
                "updated_at": get_bd_time(),
            }},
        )
        wallet_diff_info = f" | Wallet: {row.get('wallet_diff', '+0')}৳" if row.get("wallet_diff") else ""
        admin_txt = (
            f"💸 <b>Pending Payment (Bangla QR) — Order ID <code>#{order_public_id(row)}</code></b>\n"
            f"🔖 <b>Bangla QR ID:</b> <code>{qr_id}</code>\n"
            f"👤 User ID: <code>{row['user_id']}</code>\n"
            f"💰 Amount: <code>{row['amount']} USDT</code>\n"
            f"💵 Total: ৳<code>{row['total_bdt']}</code>{wallet_diff_info}\n"
            f"🌐 Payout: <b>{format_order_payout(row)}</b>\n"
            f"⏱️ Time: <i>{row['created_at']}</i>"
        )
        try:
            await context.bot.send_photo(
                ADMIN_ID,
                qr_photo_id,
                caption=admin_txt,
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("💸 Confirm Payment Sent", callback_data=f"paid:{oid}"),
                    InlineKeyboardButton("📱 Request New Payment Details", callback_data=f"req_alt:{oid}"),
                ]]),
            )
            await context.bot.send_message(ADMIN_ID, "📊 Admin-এর মেনু রিফ্রেশ হয়েছে", reply_markup=get_dynamic_admin_menu(ADMIN_ID))
        except Exception:
            pass

        clear_user_state(context)
        return await msg.reply_photo(
            photo=PHOTO_NUMBER_SUBMITTED,
            caption=(
                f"📦 Order ID: <code>#{order_public_id(row)}</code>\n"
                f"💳 Payout : <b>{format_order_payout(row)}</b> (🖼️ [QR Code])\n\n"
                "✅ Successfully submitted.\n"
                "⏳ Waiting for admin's Payment...\n"
                "🔸দয়া করে কিছুক্ষণ অপেক্ষা করুন 🙏"
            ),
            parse_mode="HTML",
            reply_markup=main_menu(user.id if is_admin(user.id) else None),
        )

    if step == "payout_number":
        oid = context.user_data.get("payout_order_id")
        num = re.sub(r"[\s-]", "", text)
        if not BD_PHONE_PATTERN.fullmatch(num):
            return await msg.reply_text("❌ সঠিক বাংলাদেশি মোবাইল নম্বর দিন।")
        try:
            await msg.delete()
        except Exception:
            pass
        return await submit_sell_payout_number(oid, num, user.id, context)

    if step == "recharge_number":
        oid = context.user_data.get("p_order_id") if "p_order_id" in context.user_data else context.user_data.get("payout_order_id")
        num = re.sub(r"[\s-]", "", text, flags=re.M)
        if not BD_PHONE_PATTERN.fullmatch(num):
            return await msg.reply_text("😡 সঠিক BD number দিন...")
        try:
            await msg.delete()
        except Exception:
            pass
        orders_col.update_one({"id": oid}, {"$set": {"payout_number": num}})
        context.user_data["step"] = "recharge_operator"
        return await msg.reply_text("🔸 আপনার সিমটি সিলেক্ট করুন নিচে থেকে...", reply_markup=create_operator_menu("op", oid))
