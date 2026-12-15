import asyncio
import logging
import weakref
from threading import Thread

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Defaults
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, MessageHandler,
    filters, ContextTypes,
)

from config import BOT_TOKEN
from database import setup_db
from handlers import (
    start, info_command, daily_limit_command, ban_command, unban_command,
    users_command, user_profile, live_calculator, cancel_action,
    handle_callback, handle_text_or_photo, auto_wallet_transfer_worker,
    run_flask, is_admin, get_admin_counts, admin_menu_with_counts, today_command,
    delete_active_payment_info, hide_active_inline_keyboard, channel_command, get_mandatory_channels,
    check_channel_membership, send_channel_gate, user_requires_channel_verification,
)
from handlers_part2 import blockchain_verification_worker

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
log = logging.getLogger(__name__)

# Serialize each user's multi-step payment flow while allowing other users
# to be processed concurrently. Locks are process-local; run one bot instance.
_user_locks = weakref.WeakValueDictionary()

def serialize_per_user(handler):
    async def wrapped(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if user is None:
            return await handler(update, context)
        lock = _user_locks.get(user.id)
        if lock is None:
            lock = asyncio.Lock()
            _user_locks[user.id] = lock
        async with lock:
            return await handler(update, context)
    return wrapped

def with_payment_cleanup(handler):
    async def wrapped(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user:
            await hide_active_inline_keyboard(context, update.effective_chat.id if update.effective_chat else None)
            await delete_active_payment_info(context, update.effective_user.id)
            if (handler is not start and not is_admin(update.effective_user.id)
                    and get_mandatory_channels()
                    and not await check_channel_membership(context.bot, update.effective_user.id)):
                return await send_channel_gate(update.effective_message, context)
        return await handler(update, context)
    return serialize_per_user(wrapped)

async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        return await update.effective_message.reply_text(
            "⛔ You are not authorized to access this section."
        )
    po, pp, pw, ps = get_admin_counts()
    return await update.effective_message.reply_text(
        "🔐 <b>Administrator Dashboard</b>",
        parse_mode="HTML",
        reply_markup=admin_menu_with_counts(uid, po, pp, pw, ps),
    )

async def post_init(application: Application):
    application.bot_data["wallet_worker_task"] = asyncio.create_task(
        auto_wallet_transfer_worker(application), name="wallet-transfer-worker"
    )
    application.bot_data["blockchain_verification_task"] = asyncio.create_task(
        blockchain_verification_worker(application), name="blockchain-verification-worker"
    )

async def post_shutdown(application: Application):
    for task_name in ("wallet_worker_task", "blockchain_verification_task"):
        task = application.bot_data.get(task_name)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

def main():
    setup_db()
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .defaults(Defaults(parse_mode=ParseMode.HTML))
        .concurrent_updates(8)
        .connection_pool_size(32)
        .connect_timeout(10)
        .read_timeout(35)
        .write_timeout(20)
        .pool_timeout(10)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    app.add_handler(CommandHandler("start", with_payment_cleanup(start)))
    app.add_handler(CommandHandler("info", with_payment_cleanup(info_command)))
    app.add_handler(CommandHandler("dailylimit", with_payment_cleanup(daily_limit_command)))
    app.add_handler(CommandHandler("ban", with_payment_cleanup(ban_command)))
    app.add_handler(CommandHandler("unban", with_payment_cleanup(unban_command)))
    app.add_handler(CommandHandler("users", with_payment_cleanup(users_command)))
    app.add_handler(CommandHandler("today", with_payment_cleanup(today_command)))
    app.add_handler(CommandHandler("panel", with_payment_cleanup(admin_command)))
    app.add_handler(CommandHandler("channel", with_payment_cleanup(channel_command)))
    app.add_handler(CommandHandler("profile", with_payment_cleanup(user_profile)))
    app.add_handler(CommandHandler("calc", with_payment_cleanup(live_calculator)))
    app.add_handler(CommandHandler("cancel", with_payment_cleanup(cancel_action)))

    app.add_handler(CallbackQueryHandler(serialize_per_user(handle_callback)))
    app.add_handler(MessageHandler(
        (filters.TEXT | filters.PHOTO | filters.Document.ALL | filters.AUDIO |
         filters.VIDEO | filters.VOICE | filters.ANIMATION | filters.Sticker.ALL |
         filters.VIDEO_NOTE) & ~filters.COMMAND,
        serialize_per_user(handle_text_or_photo),
    ))

    log.info("DR Sell Bot starting")
    app.run_polling(
        drop_pending_updates=False,
        allowed_updates=Update.ALL_TYPES,
        poll_interval=0,
        timeout=30,
        bootstrap_retries=3,
        close_loop=True,
    )

if __name__ == "__main__":
    Thread(target=run_flask, daemon=True, name="render-health-server").start()
    main()
