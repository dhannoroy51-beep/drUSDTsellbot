"""Application entry point for the DR Sell Bot.
Render Start Command: python main.py
MongoDB remains the persistent data store; Redis is optional.
"""
import asyncio
import logging
import os

from telegram import Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)
from config import BOT_TOKEN

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is required.")

from database import setup_db
from handlers import (
    auto_wallet_transfer_worker,
    ban_command,
    cancel_action,
    channel_command,
    daily_limit_command,
    handle_callback,
    handle_text_or_photo,
    info_command,
    leaderboard_command,
    run_flask,
    show_admin_all_history,
    show_admin_logs,
    show_admin_support_tickets,
    show_admin_withdraw_list,
    show_all_withdraw_history,
    start,
    today_command,
    unban_command,
    users_command,
)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("drsellbot")

async def _post_init(application: Application) -> None:
    """Start the existing background worker."""
    application.create_task(
        auto_wallet_transfer_worker(application),
        name="auto-wallet-transfer-worker",
    )
    log.info("Background worker started - Flask removed for Webhook")

async def _post_shutdown(application: Application) -> None:
    log.info("DR Sell Bot is shutting down")

async def _on_error(update: object, context) -> None:
    log.exception("Unhandled Telegram update error", exc_info=context.error)

def build_application() -> Application:
    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .concurrent_updates(True)  # একসাথে অনেক ইউজারকে রিপ্লাই দিবে
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )

    # User and admin commands. All existing menu-button flows remain routed
    # through handle_text_or_photo below.
    command_handlers = [
        ("start", start),
        ("info", info_command),
        ("cancel", cancel_action),
        ("channel", channel_command),
        ("leaderboard", leaderboard_command),
        ("users", users_command),
        ("dailylimit", daily_limit_command),
        ("today", today_command),
        ("ban", ban_command),
        ("unban", unban_command),
        ("adminlogs", show_admin_logs),
        ("withdrawhistory", show_all_withdraw_history),
        ("withdraws", show_admin_withdraw_list),
        ("allhistory", show_admin_all_history),
        ("supporttickets", show_admin_support_tickets),
    ]
    for command, callback in command_handlers:
        application.add_handler(CommandHandler(command, callback))

    application.add_handler(CallbackQueryHandler(handle_callback))
    application.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & filters.ALL & ~filters.COMMAND,
            handle_text_or_photo,
        )
    )
    application.add_error_handler(_on_error)
    return application

def main() -> None:
    log.info("Starting DR Sell Bot...")
    setup_db()
    log.info("MongoDB connection and indexes are ready")
    application = build_application()

    WEBHOOK_URL = os.getenv("WEBHOOK_URL")  # যেমন: https://drusdt...onrender.com
    PORT = int(os.getenv("PORT", 10000))

    if WEBHOOK_URL:
        # FAST WAY - Webhook (Render-এ এটাই চলবে)
        log.info(f"Starting in WEBHOOK mode on port {PORT}")
        application.run_webhook(
            listen="0.0.0.0",
            port=PORT,
            url_path=BOT_TOKEN,
            webhook_url=f"{WEBHOOK_URL}/{BOT_TOKEN}",
            allowed_updates=Update.ALL_TYPES,
            drop_pending_updates=True,  # পুরোনো জমে থাকা মেসেজ ফেলে দিবে
        )
    else:
        # লোকালে টেস্ট করার জন্য Polling
        log.info("Starting in POLLING mode (no WEBHOOK_URL)")
        application.run_polling(
            allowed_updates=Update.ALL_TYPES,
            drop_pending_updates=True,
        )

if __name__ == "__main__":
    main()
