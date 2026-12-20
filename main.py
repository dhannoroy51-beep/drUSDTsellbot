"""Application entry point for the DR Sell Bot.
Render Start Command: python main.py
MongoDB remains the persistent data store; Redis is optional.
"""
import asyncio
import logging
import os
import time
from functools import wraps
from contextlib import asynccontextmanager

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
    bep20_auto_verification_worker,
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
    show_admin_withdraw_list,
    show_all_withdraw_history,
    start,
    today_command,
    unban_command,
    users_command,
    admin_panel_command,
    user_panel_command,
    admin_panel_command_guard,
    user_panel_command_guard,
    update_user_profile,
)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("drsellbot")


class _UserUpdateLocks:
    """Serialize updates per Telegram user while allowing different users in parallel."""
    def __init__(self):
        self._entries = {}
        self._guard = asyncio.Lock()

    @asynccontextmanager
    async def hold(self, key):
        async with self._guard:
            entry = self._entries.get(key)
            if entry is None:
                entry = {"lock": asyncio.Lock(), "users": 0}
                self._entries[key] = entry
            entry["users"] += 1
        try:
            async with entry["lock"]:
                yield
        finally:
            async with self._guard:
                entry["users"] -= 1
                if entry["users"] == 0 and self._entries.get(key) is entry:
                    self._entries.pop(key, None)


_user_update_locks = _UserUpdateLocks()


def _with_latency_logging(callback, label: str):
    """Log slow handlers and keep each user's multi-step flow ordered."""
    @wraps(callback)
    async def wrapped(update, context):
        user = getattr(update, "effective_user", None)
        chat = getattr(update, "effective_chat", None)
        key = ("user", user.id) if user else (("chat", chat.id) if chat else ("update", update.update_id))
        started = time.perf_counter()
        try:
            async with _user_update_locks.hold(key):
                message = getattr(update, "effective_message", None)
                message_text = (getattr(message, "text", None) or "").strip()
                is_start_command = bool(
                    message_text.startswith("/start")
                    and (message_text == "/start" or message_text.startswith("/start "))
                )
                # start() syncs after referral registration; all other messages,
                # photos and button callbacks refresh Telegram identity here.
                if user and not is_start_command:
                    try:
                        update_user_profile(user)
                    except Exception:
                        log.exception("Could not refresh Telegram profile for user %s", user.id)
                return await callback(update, context)
        finally:
            elapsed = time.perf_counter() - started
            if elapsed >= 1.5:
                log.warning("Slow Telegram handler: %s took %.2fs", label, elapsed)
    return wrapped

async def _post_init(application: Application) -> None:
    """Start the existing background worker."""
    application.create_task(
        auto_wallet_transfer_worker(application),
        name="auto-wallet-transfer-worker",
    )
    application.create_task(
        bep20_auto_verification_worker(application),
        name="chain-auto-verification-worker",
    )
    log.info("Background workers started")

async def _post_shutdown(application: Application) -> None:
    log.info("DR Sell Bot is shutting down")

async def _on_error(update: object, context) -> None:
    log.exception("Unhandled Telegram update error", exc_info=context.error)

def build_application() -> Application:
    application = (
        Application.builder()
        .token(BOT_TOKEN)
        # Bounded concurrency prevents bursts from exhausting the process while
        # allowing many independent users to be handled at the same time.
        .concurrent_updates(128)
        # Bounded buffer absorbs short traffic bursts without unbounded memory growth.
        .update_queue(asyncio.Queue(maxsize=5000))
        # Keep Telegram HTTP connections available under concurrent load.
        .connection_pool_size(128)
        .pool_timeout(10)
        .connect_timeout(5)
        .read_timeout(15)
        .write_timeout(15)
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )

    # Only the explicitly requested slash commands are registered here.
    # Other features remain available through their existing menu buttons.
    command_handlers = [
        ("start", start),
        ("info", info_command),
        ("cancel", cancel_action),
        ("adminpanel", admin_panel_command),
        ("userpanel", user_panel_command),
        ("users", users_command),
        ("today", today_command),
        ("ban", ban_command),
        ("unban", unban_command),
        ("dailylimit", daily_limit_command),
    ]
    admin_only_commands = {"users", "today", "ban", "unban", "dailylimit"}
    for command, callback in command_handlers:
        if command in admin_only_commands:
            callback = admin_panel_command_guard(callback)
        application.add_handler(
            CommandHandler(command, _with_latency_logging(callback, f"/{command}"))
        )

    application.add_handler(
        CallbackQueryHandler(_with_latency_logging(handle_callback, "callback_query"))
    )
    application.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & filters.ALL & ~filters.COMMAND,
            _with_latency_logging(handle_text_or_photo, "private_message"),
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
        webhook_secret = os.getenv("WEBHOOK_SECRET", "").strip() or None
        application.run_webhook(
            listen="0.0.0.0",
            port=PORT,
            url_path=BOT_TOKEN,
            webhook_url=f"{WEBHOOK_URL}/{BOT_TOKEN}",
            secret_token=webhook_secret,
            max_connections=100,
            allowed_updates=Update.ALL_TYPES,
            # Preserve queued updates during deploy/restart; do not silently discard user requests.
            drop_pending_updates=False,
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
