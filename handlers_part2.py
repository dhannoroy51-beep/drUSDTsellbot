"""Second half of  ⒹⓇ sell bot handlers.

Shared imports, database collections, utilities and first-half helpers are
imported from `handlers`.
"""

import secrets
from html import unescape

from handlers import *  # noqa: F401, F403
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

TICKET_STATUS_LABELS = {
    "open": "সচল/অপেক্ষমাণ (Open) ⏳",
    "resolved": "সমাধানকৃত (Resolved) ✅",
    "cancelled": "বাতিলকৃত (Cancelled) ❌",
}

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
PAYMENT_PROOF_CODE_PATTERN = re.compile(r"^(?:D[0-9]{4}R[0-9]{4}|DRP-(?:[A-F0-9]{8}|[A-F0-9]{12}))$", re.IGNORECASE)



def _reserve_verified_evm_hash(order_id, user_id, network, tx_hash):
    """Atomically reserve a verified EVM payment hash across all supported networks.

    A reservation owned by this same order is idempotent; any other owner is a
    hard conflict. Database errors fail closed and must never permit approval.
    """
    normalized = str(tx_hash or "").strip().lower().removeprefix("0x")
    if not TX_HASH_PATTERN.fullmatch(normalized):
        return False, "Transaction Hash format invalid."
    existing = approved_bep20_hashes_col.find_one({"txid_normalized": normalized})
    if existing:
        return (existing.get("order_id") == order_id,
                "" if existing.get("order_id") == order_id else
                "এই Transaction Hash দিয়ে ইতোমধ্যে একটি Payment Approve হয়েছে।")
    try:
        approved_bep20_hashes_col.insert_one({
            "txid_normalized": normalized,
            "txid": str(tx_hash),
            "network": str(network),
            "order_id": order_id,
            "user_id": user_id,
            "reserved_at": get_bd_time(),
        })
        return True, ""
    except Exception as exc:
        # Duplicate key means another order won the race. Other DB failures
        # also fail closed; never approve without durable reservation.
        if getattr(exc, "code", None) == 11000 or "duplicate" in str(exc).lower():
            existing = approved_bep20_hashes_col.find_one({"txid_normalized": normalized})
            if existing and existing.get("order_id") == order_id:
                return True, ""
            return False, "এই Transaction Hash দিয়ে ইতোমধ্যে একটি Payment Approve হয়েছে।"
        log.exception("Could not reserve verified EVM transaction hash")
        return False, "Database reservation failed; approval blocked for security."

def _new_payment_proof_code() -> str:
    """Generate a compact, user-facing Proof ID such as D1345R6789."""
    for _ in range(20):
        code = f"D{secrets.randbelow(10000):04d}R{secrets.randbelow(10000):04d}"
        if not payment_proofs_col.find_one({"proof_code": code}):
            return code
    raise RuntimeError("Could not allocate a unique payment proof ID")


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

    record = payment_proofs_col.find_one({"proof_code": code.upper()})
    if not record:
        return await msg.reply_text(
            "❌ Proof ID পাওয়া যায়নি অথবা এটি দেখার অনুমতি আপনার নেই।"
        )

    # Confirm that the proof belongs to a real sell order and that the owner
    # recorded in the proof matches the owner recorded in the order itself.
    order_id = record.get("order_id")
    sell_order = orders_col.find_one(
        {"id": order_id}, {"id": 1, "user_id": 1, "status": 1}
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
            f"📦 Order ID: <code>#{escape(str(order_id))}</code>\n"
            f"📌 Status: <b>{escape(str(record.get('status', 'Paid')))}</b>"
        ),
        parse_mode="HTML",
    )


def _auto_chain_verifier(network: str):
    return {"BEP-20": verify_bep20_usdt, "Polygon": verify_polygon_usdt, "Plasma": verify_plasma_usdt}.get(network)


def _detect_transaction_on_other_chain(current_network: str, tx_hash: str, amount, receiving_address: str):
    """Check whether a hash missing on the selected chain exists on another supported chain.

    A non-pending result from another chain proves that the hash is known there,
    even if that chain reports wrong token/recipient/amount. Never approves it here.
    """
    not_found_markers = ("not found", "পাওয়া যায়নি", "পাওয়া যায়নি", "committed হয়নি", "committed হয়নি")
    current_reason = ""
    probes = []
    for chain, verifier in (
        ("BEP-20", verify_bep20_usdt),
        ("Polygon", verify_polygon_usdt),
        ("Plasma", verify_plasma_usdt),
    ):
        if chain == current_network:
            continue
        try:
            result = verifier(tx_hash, amount, receiving_address) or {}
            status = str(result.get("status", "")).lower()
            reason = str(result.get("reason", "")).lower()
            # A verifier's verified/rejected result means the hash was found and
            # evaluated on that chain. Pending is only considered a miss when its
            # reason explicitly says the transaction/hash was not found yet.
            if status in ("verified", "rejected") and not any(m in reason for m in not_found_markers):
                probes.append(chain)
        except Exception:
            log.debug("Cross-chain lookup failed for %s", chain, exc_info=True)
    return probes[0] if probes else None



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
        "👤 <b>USER INFORMATION</b>\n"
        f"🆔 User ID: <code>{escape(str(user_id or 'N/A'))}</code>\n"
        f"🏷️ Username: <b>@{escape(str(username or 'N/A').lstrip('@'))}</b>\n"
        f"👤 Name: <b>{escape(str(full_name or 'N/A'))}</b>\n\n"
        "💰 <b>PAYMENT INFORMATION</b>\n"
        f"💵 Amount: <code>{escape(str(amount if amount is not None else 'N/A'))} USDT</code>\n"
        f"💴 Total BDT: <code>৳{escape(str(total_bdt if total_bdt is not None else 'N/A'))}</code>\n\n"
        "🔍 <b>TRANSACTION VERIFICATION</b>\n"
        f"🌐 Network: <b>{escape(network_labels.get(str(network), str(network)))}</b>\n"
        f"🪙 Token Contract: <code>{escape(str(token_contract))}</code>\n"
        f"📥 Receiving Address: <code>{escape(str(receiving_address or 'N/A'))}</code>\n"
        f"🔢 Confirmations: <code>{escape(str(confirmations))}</code>\n\n"
        "🔗 <b>TRANSACTION DETAILS</b>\n"
        f"📤 Sender: <code>{escape(str(sender))}</code>\n"
        f"🔗 TxID/Hash:\n<code>{escape(str(tx_hash or 'N/A'))}</code>\n\n"
        "📋 <b>FINAL RESULT</b>\n"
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

    plain_text = re.sub(r"</?(?:b|strong|i|em|u|s|code|pre)>", "", notification_text, flags=re.I)
    plain_text = unescape(plain_text)
    try:
        await bot.send_message(ADMIN_ID, plain_text)
        return True
    except Exception:
        log.exception("Plain-text admin notification also failed for automatic order #%s", order_id)
        return False



def _format_auto_rejection_caption(order_id, reason: str, network: str | None = None) -> str:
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
    )
    fake_token_terms = (
        "coin সঠিক নয়", "coin সঠিক নয়", "ভুল token", "unsupported token",
        "token contract", "usdt পাঠানো হয়নি", "usdt পাঠানো হয়নি",
        "official usdt", "metadata object", "অন্য token", "অন্য টোকেন",
    )
    other_chain_match = re.search(r"OTHER_CHAIN=([A-Za-z0-9 -]+)", raw)
    if other_chain_match:
        other_chain = escape(other_chain_match.group(1).strip())
        selected_chain = escape(str(network or "নির্বাচিত Network"))
        reason_lines = (
            f"• এই Transaction Hash {other_chain} Network-এ পাওয়া গেছে।\n"
            f"• এটি {selected_chain} Network-এর Transaction নয়।"
        )
    elif any(term in low for term in not_found_terms):
        reason_lines = "• এই Transaction খুঁজে পাওয়া যায় নি।"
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
        f"📦 Order <code>#{escape(str(order_id))}</code>\n\n"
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


def _format_ticket_details(ticket: dict, *, include_user_id: bool = False) -> str:
    """Format support ticket summary text in HTML."""
    status_display = TICKET_STATUS_LABELS.get(ticket["status"], ticket["status"])
    user_line = f"👤 User ID: <code>{ticket['user_id']}</code>\n" if include_user_id else ""
    problem_label = "💬 Problem/Details" if include_user_id else "💬 Problem"
    return (
        f"🔍 <b>{'[Support Ticket Found]' if include_user_id else 'Ticket Status Result'}</b>\n\n"
        f"🎫 Ticket ID: <code>{ticket['ticket_id']}</code>\n"
        f"{user_line}"
        f"📌 Order ID: <code>#{ticket.get('order_id', 'N/A')}</code>\n"
        f"📌 Status: <code>{status_display}</code>\n"
        f"{problem_label}: <b>{escape(ticket['details'])}</b>\n"
        f"⏱️ Time: <i>{ticket['created_at']}</i>"
    )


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
        credited_diff = Decimal(str(row.get("wallet_diff", "0")).replace("+", ""))
        if credited_diff > 0:
            change_wallet_balance(user_id, -credited_diff)
        orders_col.update_one(
            {"id": action_id, "user_id": user_id, "status": "approved_pending_payout"},
            {
                "$set": {"payout": "", "bdt": "0", "total_bdt": "0", "wallet_diff": "0"},
                "$unset": {"payout_number": "", "payout_selected_at": ""},
            },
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
        return await context.bot.send_message(user_id, "✅ নম্বরটি সেভ হয়েছে।", reply_markup=main_menu())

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
        context.user_data.clear()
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
        f"💸 <b>Pending Payment — Order <code>#{oid}</code></b>\n"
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

    context.user_data.clear()
    return await context.bot.send_photo(
        chat_id=user_id,
        photo=PHOTO_NUMBER_SUBMITTED,
        caption=(
            f"📦 Sell Order ID: <code>#{oid}</code>\n"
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
        context.user_data.clear()
        return await context.bot.send_message(
            user.id,
            "❌ Withdraw session পাওয়া যায়নি। আবার চেষ্টা করুন।",
            reply_markup=main_menu(),
        )

    diff_val = Decimal(str(w_wallet_diff).replace("+", "")) if w_wallet_diff != "0" else Decimal("0")
    requested_amount = Decimal(str(context.user_data.get("withdraw_amount", w_amount)).replace(",", ""))
    reserved_debit = requested_amount - diff_val
    if reserved_debit <= 0 or not change_wallet_balance(user.id, -reserved_debit):
        context.user_data.clear()
        return await context.bot.send_message(
            user.id,
            "❌ পর্যাপ্ত Wallet balance নেই। Withdraw আবার শুরু করুন।",
            reply_markup=main_menu(),
        )

    try:
        withdraw_requests_col.insert_one({
            "id": wid,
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
        })
    except Exception:
        change_wallet_balance(user.id, reserved_debit)
        log.exception("Failed to create withdraw request %s", wid)
        context.user_data.clear()
        return await context.bot.send_message(
            user.id,
            "❌ Withdraw request তৈরি করা যায়নি। Wallet balance ফেরত দেওয়া হয়েছে।",
            reply_markup=main_menu(),
        )

    wallet_diff_info = f" | Wallet: {w_wallet_diff}৳" if w_wallet_diff != "+0" else ""
    admin_w_msg = (
        f"🏧 <b>Wallet Withdraw Request <code>#{wid}</code>!</b>\n\n"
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

    context.user_data.clear()
    if is_photo:
        return await context.bot.send_photo(
            chat_id=user.id,
            photo=PHOTO_WITHDRAWAL_NUMBER_SUBMITTED,
            caption=(
                f"🏧 Withdraw ID: <code>#{wid}</code>\n"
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
            f"🏧 Withdraw ID: <code>#{wid}</code>\n"
            f"💳 Payout: <b>{escape(method)}</b> (<code>{escape(number)}</code>)\n\n"
            "✅ আপনার Withdraw request সফলভাবে জমা হয়েছে।\n"
            "⏳ অ্যাডমিন পেমেন্ট পাঠানো পর্যন্ত অপেক্ষা করুন।"
        ),
        parse_mode="HTML",
        reply_markup=main_menu(),
    )




async def bep20_auto_verification_worker(application):
    """Recheck pending automatic-chain orders until finalized or definitively invalid."""
    while True:
        try:
            pending_rows = list(orders_col.find({
                "network": {"$in": ["BEP-20", "Polygon", "Plasma"]},
                "status": "pending_verification",
            }).limit(20))
            for row in pending_rows:
                verifier = _auto_chain_verifier(row.get("network"))
                result = await asyncio.to_thread(verifier, row.get("txid"), row.get("amount"), row.get("address"))
                if result["status"] == "pending":
                    orders_col.update_one(
                        {"id": row["id"], "status": "pending_verification"},
                        {"$set": {
                            "bep20_verification": result,
                            "bep20_verification_pending": True,
                            "bep20_last_checked_at": get_bd_time(),
                        }},
                    )
                    continue

                if result["status"] == "verified":
                    reserved, reserve_reason = _reserve_verified_evm_hash(
                        row["id"], row.get("user_id"), row.get("network"), row.get("txid")
                    )
                    if not reserved:
                        orders_col.update_one(
                            {"id": row["id"], "status": "pending_verification"},
                            {"$set": {
                                "status": "rejected",
                                "reject_reason": reserve_reason,
                                "rejected_at": get_bd_time(),
                                "auto_rejected": True,
                                "bep20_verification": {**result, "reason": reserve_reason},
                            }},
                        )
                        continue
                    changed = orders_col.update_one(
                        {"id": row["id"], "status": "pending_verification"},
                        {"$set": {
                            "status": "approved_pending_payout",
                            "approved_at": get_bd_time(),
                            "auto_approved": True,
                            "bep20_verification": result,
                            "bep20_verification_pending": False,
                        }},
                    )
                    if changed.modified_count != 1:
                        continue
                    try:
                        await application.bot.send_photo(
                            row["user_id"], PHOTO_AUTO_APPROVED,
                            caption=(
                                f"📦 Order <code>#{row['id']}</code>\n\n"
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
                            network=row.get("network", "EVM"), order_id=row.get("id"),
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
                        {"id": row["id"], "status": "pending_verification"},
                        {"$set": {
                            "status": "rejected", "reject_reason": reason,
                            "rejected_at": get_bd_time(), "auto_rejected": True,
                            "bep20_verification": result,
                            "bep20_verification_pending": False,
                        }},
                    )
                    if changed.modified_count != 1:
                        continue
                    try:
                        await application.bot.send_photo(
                            row["user_id"], PHOTO_REJECTED,
                            caption=_format_auto_rejection_caption(row["id"], reason, row.get("network")),
                            parse_mode="HTML", reply_markup=main_menu(),
                        )
                    except Exception:
                        log.exception("Could not send auto-rejection notice for BEP-20 order #%s", row["id"])
                    try:
                        admin_notification = _format_auto_admin_notification(
                            network=row.get("network", "EVM"), order_id=row.get("id"),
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

    # Operator selection for sell payout
    if data.startswith("op:"):
        _, operator, oid_str = data.split(":")
        oid = int(oid_str)
        row = orders_col.find_one({"id": oid})
        if not row or row["user_id"] != uid:
            return

        updated_payout = f"{row['payout']} ({operator})"
        orders_col.update_one(
            {"id": oid},
            {"$set": {"payout": updated_payout, "status": "approved_pending_payment"}},
        )
        await q.answer()
        await remove_markup(q)

        admin_txt = (
            f"💸 <b>Pending Payment — Order <code>#{oid}</code></b>\n"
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

        context.user_data.clear()
        num_display = "🖼️ [QR Code]" if payout_num_val.startswith("Photo [File ID:") else f"<code>{escape(payout_num_val)}</code>"
        return await q.message.reply_photo(
            photo=PHOTO_NUMBER_SUBMITTED,
            caption=(
                f"📦 Sell Order ID: <code>#{oid}</code>\n"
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

    # Resolve / Cancel support ticket
    if data.startswith(("resolve_ticket:", "cancel_ticket:")) and is_admin(uid):
        action_prefix, t_id = data.split(":", 1)
        is_resolve = action_prefix == "resolve_ticket"
        target_status = "resolved" if is_resolve else "cancelled"
        already_closed_msg = "⚠️ এই টিকিটটি ইতিমধ্যে বন্ধ বা সমাধান করা হয়েছে !" if is_resolve else "⚠️ এই টিকিটটি ইতিমধ্যে বন্ধ বা বাতিল করা হয়েছে !"
        user_notice = (
            f"💬 <b>ⒹⓇ Reply</b>\n\n✅ আপনার পেমেন্ট ইস্যু টিকিট (<code>{t_id}</code>)\nসফলভাবে সমাধান (Resolved) করা হয়েছে।"
            if is_resolve
            else f"💬 <b>ⒹⓇ Reply</b>\n\n❌ আপনার পেমেন্ট ইস্যু টিকিট (<code>{t_id}</code>) বাতিল করা হয়েছে।"
        )
        admin_toast = "Ticket marked as resolved!" if is_resolve else "Ticket cancelled!"
        admin_edit_text = (
            f"✅ Ticket <code>{t_id}</code> has been <b>Resolved</b>."
            if is_resolve
            else f"❌ Ticket <code>{t_id}</code> has been <b>Cancelled</b>."
        )
        log_action = "Ticket Resolved" if is_resolve else "Ticket Cancelled"

        ticket = tickets_col.find_one({"ticket_id": t_id})
        if not ticket or ticket["status"] != "open":
            await q.answer(already_closed_msg, show_alert=True)
            await remove_markup(q)
            return

        tickets_col.update_one({"ticket_id": t_id}, {"$set": {"status": target_status}})
        log_admin_action(
            admin_user.id,
            admin_user.username or admin_user.full_name,
            str(ticket.get("order_id", "N/A")),
            t_id,
            log_action,
            "0",
            "0",
            audit_logs_col,
        )
        try:
            await context.bot.send_message(chat_id=ticket["user_id"], text=user_notice, parse_mode="HTML")
        except Exception:
            pass
        await q.answer(admin_toast, show_alert=True)
        await remove_markup(q)
        try:
            await q.message.edit_text(admin_edit_text, parse_mode="HTML")
        except Exception:
            pass
        try:
            await context.bot.send_message(ADMIN_ID, "📊 Admin menu refreshed.", reply_markup=get_dynamic_admin_menu(ADMIN_ID))
        except Exception:
            pass
        return

    # Support ticket reply prompt
    if data.startswith("support_reply:") and is_admin(uid):
        _, target_user_id, t_id = data.split(":")
        ticket = tickets_col.find_one({"ticket_id": t_id, "status": "open"})
        if not ticket:
            await q.answer("⚠️ এই টিকিটটি ইতিমধ্যে বন্ধ বা সমাধান করা হয়েছে !", show_alert=True)
            await remove_markup(q)
            return
        context.user_data["reply_to_user"] = int(target_user_id)
        context.user_data["reply_ticket_id"] = t_id
        context.user_data["step"] = "admin_reply_to_support"
        await q.answer()
        await q.message.reply_text(
            f"✍️ Ticket <code>{t_id}</code>\n• এর জন্য আপনার উত্তরটি লিখে পাঠান (ইউজারকে সরাসরি পাঠানো হবে)...",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✕ Cancel", callback_data="cancel")]]),
        )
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
                    f"⚠️ Order <code>#{oid}</code>-এর জন্য কোনো পেমেন্ট নম্বর বা মেথড দেওয়া নেই!\n\n"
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
                f"🧾 <b>Payment Proof Required — Order #{oid}</b>\n\n"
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
        context.user_data.clear()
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
    context.user_data.clear()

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
                f"📦 Order ID : <code>#{row['id']}</code>\n"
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
    rejected = withdraw_requests_col.update_one(
        {"id": target_id, "status": "pending"},
        {"$set": {
            "status": "rejected", "reject_reason": reason_text,
            "rejected_at": get_bd_time(), "refund_state": "pending",
        }},
    )
    if rejected.modified_count != 1:
        return await msg.reply_text(
            f"⚠️ Withdraw #{target_id} আর Pending অবস্থায় নেই। Refund করা হয়নি।",
            reply_markup=get_dynamic_admin_menu(user.id),
        )
    if w_row.get("balance_reserved"):
        refund = Decimal(str(w_row.get("reserved_amount", "0")).replace(",", ""))
        if refund > 0:
            if not change_wallet_balance(w_row["user_id"], refund):
                log.error("Withdrawal refund failed; manual reconciliation required for %s", target_id)
                return await msg.reply_text(
                    f"⚠️ Withdraw #{target_id} Reject হয়েছে, কিন্তু Wallet refund ব্যর্থ হয়েছে। Admin-কে manual refund করতে হবে।",
                    reply_markup=get_dynamic_admin_menu(user.id),
                )
        withdraw_requests_col.update_one(
            {"id": target_id, "status": "rejected", "refund_state": "pending"},
            {"$set": {"refund_state": "completed", "balance_reserved": False, "refunded_at": get_bd_time()}},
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
            f"🏧 Withdraw ID : <code>#{w_row['id']}</code>\n"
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
            f"• Order ID: <code>#{order['id']}</code> | User ID: <code>{order['user_id']}</code> | ৳<b>{money(bdt_val)}</b> ({payout_method})"
        )

    for withdraw in matched_withdraws:
        bdt_str = str(withdraw.get("amount", "0")).replace(",", "")
        bdt_val = Decimal(bdt_str if bdt_str else "0")
        total_bdt_all += bdt_val
        w_method = withdraw.get("method", "Unknown").split("(")[0].strip()
        method_totals[w_method] = method_totals.get(w_method, Decimal("0")) + bdt_val
        details_list.append(
            f"• Withdraw ID: <code>#{withdraw['id']}</code> | User ID: <code>{withdraw['user_id']}</code> | ৳<b>{money(bdt_val)}</b> ({w_method})"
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
    context.user_data.clear()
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
        if amount_val <= 0:
            raise ValueError("Amount must be positive")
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

    curr_wallet = Decimal(str(u_doc.get("mini_wallet", "0")))
    new_wallet = curr_wallet + amount_val
    users_col.update_one({"user_id": target_uid}, {"$set": {"mini_wallet": str(new_wallet)}})
    orders_col.insert_one({
        "id": generate_unique_order_id(),
        "user_id": target_uid,
        "type": "admin_add",
        "amount": "0",
        "total_bdt": str(amount_val),
        "status": "paid",
        "created_at": get_bd_time(),
    })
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
                "❌ <b>Transaction Not Found</b>\\n\\nএই Transaction Hash দিয়ে কোনো Sell Order পাওয়া যায়নি।",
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

    if text.startswith("#TICK-"):
        ticket_r = tickets_col.find_one({"ticket_id": text})
        if not ticket_r:
            return await msg.reply_text(
                f"❌ টিকিট আইডি (<code>{text}</code>) দিয়ে কোনো ডাটা পাওয়া যায়নি।",
                parse_mode="HTML",
            )
        res_txt = _format_ticket_details(ticket_r, include_user_id=True)
        kb_buttons = [[
            InlineKeyboardButton("✍️ Reply to User", callback_data=f"support_reply:{ticket_r['user_id']}:{ticket_r['ticket_id']}"),
            InlineKeyboardButton("💬 View Support Chat", callback_data=f"chat_backup:{ticket_r['ticket_id']}"),
            InlineKeyboardButton("✅ Mark as Resolved", callback_data=f"resolve_ticket:{ticket_r['ticket_id']}"),
        ]] if ticket_r["status"] == "open" else [[
            InlineKeyboardButton("💬 View Support Chat", callback_data=f"chat_backup:{ticket_r['ticket_id']}"),
        ]]
        kb = InlineKeyboardMarkup(kb_buttons)
        media_id = ticket_r.get("media_file_id")
        m_type = ticket_r.get("media_type")
        try:
            if media_id:
                if m_type == "photo":
                    return await msg.reply_photo(photo=media_id, caption=res_txt, parse_mode="HTML", reply_markup=kb)
                if m_type == "video":
                    return await msg.reply_video(video=media_id, caption=res_txt, parse_mode="HTML", reply_markup=kb)
                if m_type == "document":
                    return await msg.reply_document(document=media_id, caption=res_txt, parse_mode="HTML", reply_markup=kb)
                if m_type == "animation":
                    return await msg.reply_animation(animation=media_id, caption=res_txt, parse_mode="HTML", reply_markup=kb)
                if m_type == "audio":
                    return await msg.reply_audio(audio=media_id, caption=res_txt, parse_mode="HTML", reply_markup=kb)
                if m_type == "voice":
                    return await msg.reply_voice(voice=media_id, caption=res_txt, parse_mode="HTML", reply_markup=kb)
                if m_type == "video_note":
                    await msg.reply_video_note(video_note=media_id)
                elif m_type == "sticker":
                    await msg.reply_sticker(sticker=media_id)
            return await msg.reply_text(res_txt, parse_mode="HTML", reply_markup=kb)
        except Exception:
            return await msg.reply_text(res_txt, parse_mode="HTML", reply_markup=kb)

    qr_search_id = re.sub(r"^QR\s*", "", text.strip().upper().replace("#", "")).strip()
    if re.fullmatch(r"(?:\d{4}|\d{10})", qr_search_id):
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

    search_id_str = text.strip().replace("#", "")
    if not search_id_str.isdigit():
        return await msg.reply_text(
            f"❌ ID (<code>{escape(text)}</code>) সঠিক নয়। ৪ ডিজিটের QR ID, Order ID, Withdrawal ID অথবা User ID দিন।",
            parse_mode="HTML",
        )

    search_id_int = int(search_id_str)

    # 1. Sell Order lookup
    order_doc = orders_col.find_one({"id": search_id_int})
    if order_doc:
        payout_info = order_doc.get("payout_number", "N/A")
        payout_display = (
            "🖼️ [QR Code Image Attached]"
            if payout_info.startswith("Photo [File ID:")
            else f"<code>{escape(str(payout_info))}</code>"
        )
        wallet_diff_debug = f" | Wallet Diff: {order_doc.get('wallet_diff', '+0')}" if order_doc.get("wallet_diff") else ""
        related_tickets = list(tickets_col.find({"order_id": str(order_doc["id"])}))
        token_info_str = "".join(
            f"\n🔑 Token: <code>{t['ticket_id']}</code> ({t['status']})" for t in related_tickets
        )
        order_details = (
            f"🔍 <b>[Sell Order Found] — <code>#{order_doc['id']}</code></b>\n\n"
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
            f"{token_info_str}\n"
            f"💳 Payout: <b>{format_order_payout(order_doc)}</b> ({payout_display})\n"
            f"⏱️ Time: <i>{order_doc['created_at']}</i>\n\n"
            f"📝 Proof / TxID:\n<code>{escape(order_doc['txid'])}</code>"
        )

        kb_buttons = []
        if order_doc["status"] in ("approved_pending_payment", "approved_pending_payout"):
            kb_buttons.append([InlineKeyboardButton("💸 Confirm Payment Sent", callback_data=f"paid:{order_doc['id']}")])
            kb_buttons.append([InlineKeyboardButton("📱 Request New Payment Details", callback_data=f"req_alt:{order_doc['id']}")])

        for ticket in related_tickets:
            kb_buttons.append([
                InlineKeyboardButton(f"💬 Chat Backup ({ticket['ticket_id']})", callback_data=f"chat_backup:{ticket['ticket_id']}")
            ])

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
    w_doc = withdraw_requests_col.find_one({"id": search_id_int})
    if w_doc:
        wallet_diff_info = f" | Wallet: {w_doc.get('wallet_diff', '+0')}৳" if w_doc.get("wallet_diff") else ""
        w_txt = (
            f"🔍 <b>[Withdraw Request Found] — <code>#{w_doc['id']}</code></b>\n\n"
            f"👤 User ID: <code>{w_doc['user_id']}</code>\n"
            f"🏷️ Username: <b>@{escape(w_doc.get('username', 'N/A'))}</b>\n"
            f"💰 Amount: ৳<b>{w_doc['amount']} BDT</b>{wallet_diff_info}\n"
            f"🌐 Method: <b>{w_doc['method']}</b>\n"
            f"📱 Number/Address: <code>{escape(w_doc['number'])}</code>\n"
            f"📌 Status: <code>{w_doc['status']}</code>"
        )
        if w_doc.get("reject_reason"):
            w_txt += f"\n💬 Reason: <b>{escape(w_doc['reject_reason'])}</b>"
        w_txt += f"\n⏱️ Time: <i>{w_doc['created_at']}</i>"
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
        open_tickets_count = tickets_col.count_documents({"user_id": search_id_int, "status": "open"})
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
            f"🔸<b>Total BDT Received:</b> ৳<code>{money(total_bdt_received)}</code> BDT\n"
            f"🔸<b>Active Support Tickets:</b> <b>{open_tickets_count}</b>"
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
        context.user_data.clear()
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
        context.user_data.clear()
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
        context.user_data.clear()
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
        context.user_data.clear()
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
        context.user_data.clear()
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
        settings_col.update_one({"setting_key": "raw_rate_text"}, {"$set": {"setting_value": text}}, upsert=True)
        context.user_data.pop("step", None)
        log_admin_action(user.id, user.username or user.full_name, "N/A", "N/A", "Change Rates", "0", "0", audit_logs_col)
        return await msg.reply_text(
            "✅ লাইভ রেট লিস্ট সফলভাবে আপডেট হয়েছে!\n\n" + rates_text(),
            parse_mode="HTML",
            reply_markup=permanent_admin_others_menu(),
        )

    if step == "admin_force_set_payout":
        oid = context.user_data.get("admin_missing_payout_oid")
        context.user_data.clear()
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
            f"🧾 <b>Order #{oid} — Payment Proof Required</b>\n\n"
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
            "➕ <b>Add Wallet Balance</b>\n\n🔸 ইউজার আইডি এবং BDT অ্যামাউন্ট একসাথে স্পেস দিয়ে লিখে পাঠান:\nউদাহরণ: <code>123456789 500</code> (অর্থাৎ ঐ ইউজারের ওয়ালেটে ৫০০ টাকা যোগ হবে).",
            parse_mode="HTML",
            reply_markup=cancel_kb,
        )

    if text == "📋 Admin Activity Log":
        return await show_admin_logs(type("Obj", (), {"effective_message": msg, "effective_user": user})(), context)

    if text == "⭐ Customer Reviews":
        return await show_user_reviews(type("Obj", (), {"effective_message": msg, "effective_user": user})(), context)

    if text == "🔙 Admin Dashboard":
        context.user_data.clear()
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
    if text.startswith("🛠️ Support"):
        return await show_admin_support_tickets(fake_update, context)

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

    # Admin ID / Ticket / QR search
    if text.startswith("#TICK-") or TX_HASH_PATTERN.fullmatch(text) or re.fullmatch(r"(?:QR\s*)?#?\d{3,18}", text, re.IGNORECASE):
        return await _handle_admin_id_lookup(msg, user, context, text)

    return None


# ---------------------------------------------------------------------------
# Main Message Handler
# ---------------------------------------------------------------------------

async def handle_text_or_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user

    if await process_channel_admin_text(update, context):
        return

    await delete_active_payment_info(context, user.id)

    if is_user_banned(user.id):
        return await msg.reply_text("❌ আপনি এই বট থেকে ব্যান (Banned) হয়েছেন।")

    if not is_admin(user.id) and get_mandatory_channels():
        if not await check_channel_membership(context.bot, user.id):
            return await send_channel_gate(msg, context)

    text = (msg.text or msg.caption or "").strip()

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
    if step == "admin_payment_proof_photo" and is_admin(user.id):
        oid = context.user_data.get("admin_payment_proof_order_id")
        if not msg.photo:
            return await msg.reply_text("❌ Payment Proof হিসেবে একটি Photo/Screenshot পাঠান।")
        order_row = orders_col.find_one({"id": oid})
        if not order_row or order_row.get("status") not in ("approved_pending_payment", "approved_pending_payout", "pending"):
            context.user_data.clear()
            return await msg.reply_text("⚠️ Order আর Paid করার অবস্থায় নেই। Admin Dashboard থেকে Status যাচাই করুন।")
        photo_file_id = msg.photo[-1].file_id
        proof_code = _new_payment_proof_code()
        proof_record = {
            "proof_code": proof_code,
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
        context.user_data.clear()
        return await msg.reply_text(
            f"✅ <b>Order #{oid} Paid Successfully</b>\n\n"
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

    if step == "awaiting_reject_reason" and is_admin(user.id):
        return await _handle_reject_reason_input(msg, user, context, text)

    if is_admin(user.id) and ADMIN_SEARCH_PHONE_PATTERN.fullmatch(text):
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
        if reserved_debit <= 0 or not change_wallet_balance(user.id, -reserved_debit):
            return await msg.reply_text("❌ আপনার Wallet balance পরিবর্তিত হয়েছে বা পর্যাপ্ত নেই। Withdraw আবার শুরু করুন।", reply_markup=main_menu())

        try:
            withdraw_requests_col.insert_one({
                "id": wid,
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
            })
        except Exception:
            change_wallet_balance(user.id, reserved_debit)
            log.exception("Failed to create withdraw request %s", wid)
            return await msg.reply_text("❌ Withdraw request তৈরি করা যায়নি। Wallet balance ফেরত দেওয়া হয়েছে।", reply_markup=main_menu())

        wallet_diff_info = f" | Wallet: {w_wallet_diff}৳" if w_wallet_diff != "+0" else ""
        admin_w_msg = (
            f"🏧 <b>Wallet Withdraw Request <code>#{wid}</code>!</b>\n\n"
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

        context.user_data.clear()
        num_display = "🖼️ [QR Code]" if num_val.startswith("Photo [File ID:") else f"<code>{escape(num_val)}</code>"
        return await msg.reply_photo(
            photo=PHOTO_WITHDRAWAL_NUMBER_SUBMITTED,
            caption=(
                f"🏧 Withdraw ID: <code>#{wid}</code>\n"
                f"💳 Payout : <b>{w_method}</b> ({num_display})\n\n"
                "✅ Successfully submitted.\n"
                "⏳ Waiting for admin's Payment...\n"
                "🔸দয়া করে কিছুক্ষণ অপেক্ষা করুন 🙏"
            ),
            parse_mode="HTML",
            reply_markup=main_menu(),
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
            context.user_data.clear()
            return await msg.reply_text(calc_res, parse_mode="HTML", reply_markup=main_menu())
        except Exception:
            return await msg.reply_text("❌ সঠিক সংখ্যা (Amount) টাইপ করুন।")

    if is_admin(user.id):
        admin_result = await _handle_admin_menu_and_steps(msg, user, context, text, step)
        if admin_result is not None:
            return admin_result

    # General user menu buttons
    if text == "🏠 Main Menu":
        context.user_data.clear()
        return await msg.reply_text("🏠 আপনি মূল মেনুতে ফিরে এসেছেন...", reply_markup=main_menu())

    if text == "📈 Live Rates":
        return await msg.reply_photo(photo=PHOTO_RATES, caption=rates_text(), parse_mode="HTML", reply_markup=main_menu())

    if text == "🏆 Leaderboard":
        return await leaderboard_command(update, context)

    if text in ("💰 sell $ ₮", "💰 Sell USDT"):
        await delete_active_inline_message(context, user.id)
        context.user_data.clear()
        if not get_active_saved_payment_methods(user.id):
            return await prompt_for_active_payout_number(msg, user.id)
        context.user_data["step"] = "amount"
        min_amt_l, max_amt_l = get_min_max_limits()
        return await msg.reply_photo(
            photo=PHOTO_SELL_AMOUNT,
            caption=f"🔸 আপনি কত পরিমাণ USDT বিক্রি করতে চান তা লিখুন।\n\nMinimum: <code>{min_amt_l} USDT</code> | Max: <code>{max_amt_l} USDT</code>",
            parse_mode="HTML",
            reply_markup=main_menu(),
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
            reply_markup=main_menu(),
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

    if text == "🔍 Track Support Ticket":
        context.user_data["step"] = "waiting_for_ticket_search"
        return await msg.reply_text(
            "🔍 <b>Support Ticket Tracking</b>\n\n• আপনার সঠিক Ticket ID টি (যেমন: <code>#TICK-...</code>) লিখে পাঠান,\nতাহলে বট আপনার টিকিটের বর্তমান অবস্থা জানিয়ে দেবে।",
            parse_mode="HTML",
            reply_markup=cancel_kb,
        )

    if text in ("📞 Support", "✆ Support"):
        context.user_data["step"] = "waiting_for_payment_issue_id"
        support_caption = (
            "⚠️ <b>Payment Support Request</b>\n\n"
            "দয়া করে আপনার সমস্যার সংশ্লিষ্ট <b>Order/Withdraw ID</b> টি শুধু সংখ্যায় লিখে পাঠান (যেমন: <code>1234567</code> বা <code>#1234567</code>):"
        )
        return await msg.reply_photo(photo=PHOTO_SUPPORT, caption=support_caption, parse_mode="HTML", reply_markup=cancel_kb)

    if text == "❓ Help Center (FAQ)":
        faq_inline_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🎬 bot এ কীভাবে sell দিতে হয় ?", url=FAQ_HOW_TO_SELL_LINK)],
            [InlineKeyboardButton("💌 Gmail Farm PRO থেকে সরাসরি sell ?", url=FAQ_GMAIL_FARM_LINK)],
            [InlineKeyboardButton("⚫ bot এর Support কীভাবে কাজ করে ?", url=FAQ_HOW_SUPPORT_WORKS_LINK)],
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

    # Non-admin support ticket steps
    if not is_admin(user.id):
        if step == "waiting_for_ticket_search":
            clean_ticket_id = text.strip() if text.strip().startswith("#") else f"#{text.strip()}"
            ticket_r = tickets_col.find_one({"ticket_id": clean_ticket_id, "user_id": user.id})
            if not ticket_r:
                return await msg.reply_text(
                    f"❌ আপনার এই একাউন্টে (<code>{clean_ticket_id}</code>) দিয়ে কোনো টিকিট পাওয়া যায়নি\\n👉 সঠিক Ticket ID দিয়ে আবার চেষ্টা করুন।",
                    parse_mode="HTML", reply_markup=support_menu(),
                )
            if ticket_r.get("status") != "open":
                context.user_data.clear()
                return await msg.reply_text(
                    _format_ticket_details(ticket_r) + "\\n\\n🔒 এই Ticket বন্ধ। নতুন Reply পাঠানো যাবে না।",
                    parse_mode="HTML", reply_markup=support_menu(),
                )
            context.user_data.update({"step": "waiting_for_ticket_reply", "reply_ticket_id": clean_ticket_id})
            return await msg.reply_text(
                _format_ticket_details(ticket_r)
                + "\\n\\n✍️ আপনার অতিরিক্ত মেসেজ/তথ্য পাঠান। এটি Support Team-এর কাছে যাবে।",
                parse_mode="HTML", reply_markup=cancel_kb,
            )

        if step == "waiting_for_ticket_reply":
            ticket_id = context.user_data.get("reply_ticket_id")
            ticket_r = tickets_col.find_one({"ticket_id": ticket_id, "user_id": user.id, "status": "open"})
            if not ticket_r:
                context.user_data.clear()
                return await msg.reply_text(
                    "⚠️ এই Ticket বন্ধ বা পাওয়া যায়নি। নতুন Ticket খুলতে Support ব্যবহার করুন।",
                    reply_markup=support_menu(),
                )
            reply_text = (msg.text or msg.caption or "").strip()
            media_file_id = None
            media_type = None
            if msg.photo:
                media_file_id, media_type = msg.photo[-1].file_id, "photo"
            elif msg.video:
                media_file_id, media_type = msg.video.file_id, "video"
            elif msg.document:
                media_file_id, media_type = msg.document.file_id, "document"
            elif msg.animation:
                media_file_id, media_type = msg.animation.file_id, "animation"
            elif msg.audio:
                media_file_id, media_type = msg.audio.file_id, "audio"
            elif msg.voice:
                media_file_id, media_type = msg.voice.file_id, "voice"
            elif msg.video_note:
                media_file_id, media_type = msg.video_note.file_id, "video_note"
            elif msg.sticker:
                media_file_id, media_type = msg.sticker.file_id, "sticker"
            if not reply_text and not media_file_id:
                return await msg.reply_text("❌ Text বা Photo/Media পাঠান।")
            admin_message = (
                f"💬 <b>User Support Reply</b>\\n\\n🎫 Ticket: <code>{ticket_id}</code>\\n"
                f"👤 User ID: <code>{user.id}</code>\\n\\n📝 <b>Message:</b>\\n{escape(reply_text or '[Media/File attached]')}"
            )
            admin_kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("✍️ Reply to User", callback_data=f"support_reply:{user.id}:{ticket_id}"),
                InlineKeyboardButton("💬 View Support Chat", callback_data=f"chat_backup:{ticket_id}"),
            ]])
            try:
                await context.bot.send_message(ADMIN_ID, admin_message, parse_mode="HTML", reply_markup=admin_kb)
                if media_file_id:
                    await _send_media_by_type(context.bot, ADMIN_ID, media_file_id, media_type)
                tickets_col.update_one(
                    {"ticket_id": ticket_id, "user_id": user.id, "status": "open"},
                    {"$push": {"chat_history": f"user: {reply_text or '[Media/File attached]'}"}},
                )
            except Exception:
                log.exception("Failed forwarding user support reply for %s", ticket_id)
                return await msg.reply_text("❌ Support Team-এর কাছে পাঠানো যায়নি। আবার চেষ্টা করুন।")
            context.user_data.clear()
            return await msg.reply_text(
                f"✅ আপনার Reply Support Team-এর কাছে পাঠানো হয়েছে।\\n🎫 Ticket: <code>{ticket_id}</code>",
                parse_mode="HTML", reply_markup=support_menu(),
            )

        if step == "waiting_for_payment_issue_id":

            extracted_id = None
            match_id = re.search(r"\b(\d{3,8})\b", text)
            if match_id:
                potential_id = int(match_id.group(1))
                found_order = orders_col.find_one({"id": potential_id, "user_id": user.id})
                found_withdraw = withdraw_requests_col.find_one({"id": potential_id, "user_id": user.id})
                if found_order or found_withdraw:
                    extracted_id = str(potential_id)

            if not extracted_id:
                return await msg.reply_text(
                    "⚠️ <b>সঠিক বা আপনার নিজস্ব কোনো Valid ID (Order ID বা Withdraw ID) পাওয়া যায়নি!</b>\n\n• অনুগ্রহ করে আপনার সঠিক আইডি নম্বরটি আবার লিখে পাঠান।",
                    parse_mode="HTML",
                    reply_markup=cancel_kb,
                )

            target_order = orders_col.find_one({"id": int(extracted_id), "user_id": user.id})
            if target_order and target_order.get("status") == "paid":
                context.user_data.clear()
                return await msg.reply_text(
                    f"⚠️ <b>অর্ডারটির পেমেন্ট ইতিমধ্যেই পাঠানো সম্পন্ন হয়েছে!</b>\n\n📌 ID: <code>#{extracted_id}</code>\n• এই লেনদেনের পেমেন্ট সফলভাবে সম্পন্ন হয়েছে, তাই নতুন টিকিট খোলা যাবে না।",
                    parse_mode="HTML",
                    reply_markup=support_menu(),
                )

            if tickets_col.count_documents({"order_id": extracted_id}) >= 2:
                context.user_data.clear()
                return await msg.reply_text(
                    f"⚠️ ID (<code>#{extracted_id}</code>) দিয়ে ইতিমধ্যে সর্বাধিক ২টি সাপোর্ট টিকিট তৈরি করা হয়েছে!",
                    parse_mode="HTML",
                    reply_markup=support_menu(),
                )

            context.user_data["issue_target_id"] = extracted_id
            context.user_data["step"] = "waiting_for_payment_issue_details"
            return await msg.reply_text(
                f"✅ ID: <code>#{extracted_id}</code> সমর্থিত হয়েছে\n\n🔸 এখন আপনার সমস্যার <b>বিস্তারিত বিবরণ/স্ক্রিনশট/স্ক্রিন রেকর্ড</b> দিন...",
                parse_mode="HTML",
                reply_markup=cancel_kb,
            )

        if step == "waiting_for_payment_issue_details":
            extracted_id = context.user_data.get("issue_target_id")
            issue_text = text or msg.caption or "Media/Proof Attached"
            if not extracted_id:
                context.user_data.clear()
                return await msg.reply_text("❌ সেশন মেয়াদোত্তীর্ণ হয়েছে। আবার চেষ্টা করুন।", reply_markup=main_menu())

            ticket_id = f"#TICK-{user.id}-{msg.message_id}"
            media_file_id = None
            media_type = None
            if msg.photo:
                media_file_id, media_type = msg.photo[-1].file_id, "photo"
            elif msg.video:
                media_file_id, media_type = msg.video.file_id, "video"
            elif msg.document:
                media_file_id, media_type = msg.document.file_id, "document"
            elif msg.animation:
                media_file_id, media_type = msg.animation.file_id, "animation"
            elif msg.audio:
                media_file_id, media_type = msg.audio.file_id, "audio"
            elif msg.voice:
                media_file_id, media_type = msg.voice.file_id, "voice"
            elif msg.video_note:
                media_file_id, media_type = msg.video_note.file_id, "video_note"
            elif msg.sticker:
                media_file_id, media_type = msg.sticker.file_id, "sticker"

            tickets_col.insert_one({
                "user_id": user.id,
                "ticket_id": ticket_id,
                "order_id": extracted_id,
                "details": issue_text,
                "media_file_id": media_file_id,
                "media_type": media_type,
                "status": "open",
                "replied_admin_msg_ids": [],
                "chat_history": [f"user: {issue_text}"],
                "created_at": get_bd_time(),
            })

            admin_notification = (
                f"🚨 <b>New Payment Issue Ticket Created!</b>\n\n"
                f"🎫 Ticket ID: <code>{ticket_id}</code>\n"
                f"📌 <b>ID / Order ID:</b> <code>#{extracted_id}</code>\n"
                f"👤 User Name: <b>{escape(user.full_name)}</b>\n"
                f"🏷️ Username: <b>@{escape(user.username or 'N/A')}</b>\n"
                f"🆔 User Telegram ID: <code>{user.id}</code>\n\n"
                f"📝 User Details/Proof:\n<b>{escape(issue_text)}</b>"
            )
            kb = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("✍️ Reply to User", callback_data=f"support_reply:{user.id}:{ticket_id}"),
                    InlineKeyboardButton("💬 View Support Chat", callback_data=f"chat_backup:{ticket_id}"),
                    InlineKeyboardButton("✅ Mark as Resolved", callback_data=f"resolve_ticket:{ticket_id}"),
                ],
                [InlineKeyboardButton("✕ Cancel", callback_data=f"cancel_ticket:{ticket_id}")],
            ])
            try:
                await context.bot.send_message(ADMIN_ID, admin_notification, parse_mode="HTML", reply_markup=kb)
                if media_file_id:
                    await _send_media_by_type(context.bot, ADMIN_ID, media_file_id, media_type)
                await msg.reply_text(
                    f"✅ আপনার পেমেন্ট ইস্যু সংক্রান্ত তথ্য সফলভাবে জমা হয়েছে!\n\n🎫 Ticket ID: <code>{ticket_id}</code>\n📌 ID: <code>#{extracted_id}</code>\n\n• আমাদের সাপোর্ট টিম আপনার সমস্যাটি যাচাই করছে। শীঘ্রই যোগাযোগ করা হবে...",
                    parse_mode="HTML",
                    reply_markup=support_menu(),
                )
            except Exception:
                await msg.reply_text("❌ দুঃখিত, বর্তমানে সিস্টেমে একটু সমস্যা হচ্ছে। দয়া করে আবার চেষ্টা করুন...", reply_markup=support_menu())
            context.user_data.clear()
            return

    if step == "admin_reply_to_support" and is_admin(user.id):
        target_uid = context.user_data.get("reply_to_user")
        target_ticket_id = context.user_data.get("reply_ticket_id")
        context.user_data.clear()
        ticket_check = tickets_col.find_one({"ticket_id": target_ticket_id, "status": "open"})
        if not ticket_check:
            return await msg.reply_text("⚠️ এই টিকিটটি ইতিমধ্যে বন্ধ বা সমাধান করা হয়েছে!", reply_markup=get_dynamic_admin_menu(user.id))

        tickets_col.update_one({"ticket_id": target_ticket_id}, {"$push": {"chat_history": f"admin: {text or 'Media/File'}"}})
        try:
            if msg.photo:
                await context.bot.send_photo(
                    chat_id=target_uid,
                    photo=msg.photo[-1].file_id,
                    caption=f"💬 <b>ⒹⓇ Reply (Ticket: <code>{target_ticket_id}</code>)</b>\n\n🔸 <b>{escape(msg.caption or '')}</b>",
                    parse_mode="HTML",
                )
            else:
                await context.bot.send_message(
                    chat_id=target_uid,
                    text=f"💬 <b>ⒹⓇ Reply (Ticket: <code>{target_ticket_id}</code>)</b>\n\n🔸 <b>{escape(text)}</b>",
                    parse_mode="HTML",
                )
            log_admin_action(
                user.id,
                user.username or user.full_name,
                str(ticket_check.get("order_id", "N/A")),
                target_ticket_id,
                "Support Reply",
                "0",
                "0",
                audit_logs_col,
            )
            await msg.reply_text("✅ ইউজারের কাছে উত্তর সফলভাবে পাঠানো হয়েছে।", reply_markup=get_dynamic_admin_menu(user.id))
        except Exception as exc:
            await msg.reply_text(f"❌ ইউজারকে মেসেজ পাঠানো যায়নি: {exc}", reply_markup=get_dynamic_admin_menu(user.id))
        return

    if not step:
        return await msg.reply_text("নিচের মেনু বাটন থেকে আপনার অপশন নির্বাচন করুন...", reply_markup=main_menu())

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
                context.user_data.clear()
                return await msg.reply_text(
                    "⛔ এই Transaction Hash দিয়ে ইতোমধ্যে একটি Payment Approve হয়েছে। এই Hash পুনরায় ব্যবহার করা যাবে না।",
                    reply_markup=main_menu(),
                )
        elif orders_col.find_one({"$or": [{"txid": proof_text}, {"txid_normalized": normalized_proof}]}):
            context.user_data.clear()
            return await msg.reply_text(
                "⚠️ এই Trx ID/Hash ইতোমধ্যে ব্যবহার করা হয়েছে।\nঅনুগ্রহ করে সঠিক ও নতুন ID পাঠান।",
                parse_mode="HTML",
                reply_markup=main_menu(),
            )

        data = context.user_data.copy()
        required_keys = ("amount", "rate", "bdt", "ref_bonus_used", "total_bdt", "network", "address")
        if any(key not in data for key in required_keys):
            context.user_data.clear()
            return await msg.reply_text("❌ Sell session পাওয়া যায়নি। অনুগ্রহ করে নতুন করে Sell Order শুরু করুন।", reply_markup=main_menu())

        bd_time = get_bd_time()
        try:
            oid = generate_unique_order_id()
            orders_col.insert_one({
                "id": oid,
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
                "status": "pending_verification",
                "created_at": bd_time,
                "payout": "",
                "payout_number": "",
                "channel_msg_id": 0,
                "fast_payment": False,
            })
        except Exception:
            log.exception("Could not save sell order / duplicate proof")
            context.user_data.clear()
            return await msg.reply_text(
                "⚠️ এই Trx ID/Hash ইতোমধ্যে ব্যবহার করা হয়েছে।\n• অনুগ্রহ করে নতুন ID দিয়ে আবার চেষ্টা করুন।",
                reply_markup=main_menu(),
            )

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
                verification = await asyncio.to_thread(verifier, proof_text, data["amount"], data["address"])
            finally:
                for temporary_message in (verification_animation, loading_message):
                    if temporary_message is not None:
                        try:
                            await temporary_message.delete()
                        except Exception:
                            log.debug("Could not delete temporary verification message", exc_info=True)

            # If the selected chain cannot find the hash, check the other
            # supported chains so a BEP-20 hash submitted under Polygon (or vice
            # versa, including Plasma) gets a precise, chain-specific rejection.
            verification_reason = str(verification.get("reason", ""))
            if any(marker in verification_reason.casefold() for marker in (
                "not found", "পাওয়া যায়নি", "পাওয়া যায়নি", "committed হয়নি", "committed হয়নি"
            )):
                other_chain = await asyncio.to_thread(
                    _detect_transaction_on_other_chain,
                    data["network"], proof_text, data["amount"], data["address"]
                )
                if other_chain:
                    verification["reason"] = f"OTHER_CHAIN={other_chain}"
                    verification["detected_other_chain"] = other_chain

            # Any inconclusive verification (including temporary RPC failure)
            # rejects this order attempt. The hash is NOT reserved as approved,
            # so the user may submit a fresh order after checking the details.
            if verification["status"] == "pending":
                reason = str(verification.get("reason", "সাময়িক verification সমস্যা"))
                update_result = {
                    "status": "rejected",
                    "reject_reason": reason,
                    "rejected_at": get_bd_time(),
                    "auto_rejected": True,
                    "bep20_verification": verification,
                    "bep20_verification_pending": False,
                }
                orders_col.update_one(
                    {"id": oid, "status": "pending_verification"},
                    {"$set": update_result},
                )
                log_admin_action(
                    0, "DR Sell Bot Auto Verifier", str(oid), proof_text,
                    data["network"] + " Auto Rejected (RPC/Verification Inconclusive)",
                    str(data["amount"]), str(data["total_bdt"]), audit_logs_col,
                )
                try:
                    admin_notification = _format_auto_admin_notification(
                        network=data["network"], order_id=oid, user_id=user.id,
                        username=user.username, full_name=user.full_name,
                        amount=data["amount"], total_bdt=data["total_bdt"],
                        receiving_address=data.get("address"), tx_hash=proof_text,
                        verification=verification, status="AUTO REJECTED ❌",
                        reason=reason + " Hash approved হিসেবে reserve হয়নি; একই TxID দিয়ে পুনরায় যাচাই করা যাবে।",
                        timestamp=bd_time,
                    )
                    await _send_auto_order_admin_notification(context.bot, admin_notification, oid)
                except Exception:
                    log.exception("Could not notify admin about inconclusive order #%s", oid)
                pending_reject_caption = _format_auto_rejection_caption(oid, reason, data["network"])
                context.user_data.clear()
                if tx_ui:
                    try:
                        return await context.bot.edit_message_text(
                            chat_id=tx_ui["chat_id"], message_id=tx_ui["message_id"],
                            text=pending_reject_caption, parse_mode="HTML", reply_markup=main_menu(),
                        )
                    except Exception:
                        log.exception("Could not edit pending/rejected transaction prompt for order #%s", oid)
                return await msg.reply_photo(
                    photo=PHOTO_REJECTED,
                    caption=pending_reject_caption,
                    parse_mode="HTML", reply_markup=main_menu(),
                )

            is_verified = verification["status"] == "verified"
            reject_reason = str(verification.get("reason", "TxID/Hash সঠিক নয়।"))

            if is_verified:
                # Atomic unique insert prevents two concurrent orders from
                # approving the same transaction hash.
                try:
                    approved_bep20_hashes_col.insert_one({
                        "txid_normalized": normalized_proof,
                        "txid": proof_text,
                        "network": data["network"],
                        "order_id": oid,
                        "user_id": user.id,
                        "reserved_at": get_bd_time(),
                    })
                except Exception as reserve_error:
                    # Duplicate-key means another approved order already owns it.
                    if "duplicate" in str(reserve_error).lower() or getattr(reserve_error, "code", None) == 11000:
                        is_verified = False
                        reject_reason = "এই Transaction Hash দিয়ে ইতোমধ্যে একটি Payment Approve হয়েছে।"
                    else:
                        log.exception("Could not reserve approved BEP-20 hash")
                        orders_col.delete_one({"id": oid, "status": "pending_verification"})
                        context.user_data.clear()
                        return await msg.reply_text(
                            "⚠️ নিরাপত্তাজনিত কারণে Transaction সম্পন্ন করা যায়নি। কিছুক্ষণ পর আবার চেষ্টা করুন।",
                            reply_markup=main_menu(),
                        )

            if is_verified:
                final_status = "approved_pending_payout"
                update_fields = {
                    "status": final_status, "approved_at": get_bd_time(),
                    "auto_approved": True, "bep20_verification": verification,
                }
                admin_status = "AUTO APPROVED ✅"
                user_caption = (
                    f"📦 Order <code>#{oid}</code>\n\n"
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
                user_caption = _format_auto_rejection_caption(oid, reject_reason, data["network"])

            orders_col.update_one({"id": oid}, {"$set": update_fields})
            log_admin_action(
                0, "DR Sell Bot Auto Verifier", str(oid), proof_text,
                data["network"] + " " + admin_status, str(data["amount"]),
                str(data["total_bdt"]), audit_logs_col,
            )

            # Keep all automatic order notifications in the same serial layout.
            admin_txt = _format_auto_admin_notification(
                network=data["network"], order_id=oid, user_id=user.id,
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
                context.user_data.clear()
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

            context.user_data.clear()
            if tx_ui:
                try:
                    return await context.bot.edit_message_text(
                        chat_id=tx_ui["chat_id"], message_id=tx_ui["message_id"],
                        text=user_caption, parse_mode="HTML", reply_markup=main_menu(),
                    )
                except Exception:
                    log.exception("Could not edit rejected transaction prompt for order #%s", oid)
            return await msg.reply_photo(
                photo=PHOTO_REJECTED,
                caption=user_caption, parse_mode="HTML", reply_markup=main_menu(),
            )

        admin_txt = (
            f"🤝 <b>New Order <code>#{oid}</code></b>\n"
            f"👤 User ID: <code>{user.id}</code>\n"
            f"🏷️ Username: <b>@{escape(user.username or 'N/A')}</b>\n"
            f"💰 Amount: <code>{data['amount']} USDT</code>\n"
            f"💵 Total: ৳<code>{data['total_bdt']}</code> (Base: ৳{data['bdt']} + Ref: ৳{data['ref_bonus_used']})\n"
            f"🌐 Method: <b>{escape(str(data['network']))}</b>\n"
            f"🔑 {proof_type}: <code>{escape(proof_text)}</code>\n"
            f"⏱️ Time: <i>{bd_time}</i>"
        )
        try:
            await _send_auto_order_admin_notification(context.bot, admin_txt, oid)
            await context.bot.send_message(ADMIN_ID, "📊 Admin menu refreshed.", reply_markup=get_dynamic_admin_menu(ADMIN_ID))
        except Exception:
            log.exception("Could not notify admin about order #%s", oid)

        context.user_data.clear()
        if data.get("network") in ("BEP-20", "Polygon", "Plasma"):
            submitted_caption = (
                f"📦 Order <code>#{oid}</code>\n\n"
                f"🔎 <b>{escape(data['network'])} Transaction Verification চলছে...</b>\n"
                "প্রয়োজনীয় block confirmation সম্পন্ন হলে payment স্বয়ংক্রিয়ভাবে approve/reject হবে।\n"
                "অনুগ্রহ করে অপেক্ষা করুন।"
            )
        else:
            submitted_caption = (
                f"📦 Order <code>#{oid}</code>\n\n"
                "✅ Successfully submitted.\n⏳ Waiting for admin approval...\n"
                "🔸দয়া করে কিছুক্ষণ অপেক্ষা করুন 🙏"
            )
        return await msg.reply_photo(
            photo=PHOTO_NUMBER_SUBMITTED,
            caption=submitted_caption,
            parse_mode="HTML",
            reply_markup=main_menu(),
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
            context.user_data.clear()
            return await msg.reply_text(
                "❌ এই Order আর QR গ্রহণের অবস্থায় নেই। Order History থেকে Status যাচাই করুন।",
                reply_markup=main_menu(),
            )
        row = orders_col.find_one({"id": oid, "user_id": user.id})
        if not row:
            context.user_data.clear()
            return await msg.reply_text("Order পাওয়া যায়নি। সাপোর্ট এ যোগাযোগ করুন", reply_markup=main_menu())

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
            f"💸 <b>Pending Payment (Bangla QR) — Order <code>#{oid}</code></b>\n"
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

        context.user_data.clear()
        return await msg.reply_photo(
            photo=PHOTO_NUMBER_SUBMITTED,
            caption=(
                f"📦 Sell Order ID: <code>#{oid}</code>\n"
                f"💳 Payout : <b>{format_order_payout(row)}</b> (🖼️ [QR Code])\n\n"
                "✅ Successfully submitted.\n"
                "⏳ Waiting for admin's Payment...\n"
                "🔸দয়া করে কিছুক্ষণ অপেক্ষা করুন 🙏"
            ),
            parse_mode="HTML",
            reply_markup=main_menu(),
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
