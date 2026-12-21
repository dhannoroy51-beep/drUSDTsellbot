"""Application entry point for the DR Sell Bot.
Render Start Command: python main.py
MongoDB remains the persistent data store; Redis is optional.
"""
import asyncio
import logging
import os
import time
import hashlib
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
# Load the second handler module first; it wires shared names into handlers1.
import handlers2 as _handlers2  # noqa: F401
from handlers1 import (
    auto_wallet_transfer_worker,
    financial_outbox_worker,
    bep20_auto_verification_worker,
    rpc_pending_expiry_worker,
    ban_command,
    cancel_action,
    channel_command,
    daily_limit_command,
    handle_callback,
    handle_text_or_photo,
    info_command,
    leaderboard_command,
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
_background_tasks: set[asyncio.Task] = set()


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
                return await callback(update, context)
        finally:
            elapsed = time.perf_counter() - started
            if elapsed >= 1.5:
                log.warning("Slow Telegram handler: %s took %.2fs", label, elapsed)
    return wrapped

async def _post_init(application: Application) -> None:
    """Start background workers without scheduling them before PTB starts."""
    workers = (
        (auto_wallet_transfer_worker, "auto-wallet-transfer-worker"),
        (financial_outbox_worker, "financial-outbox-worker"),
        (bep20_auto_verification_worker, "chain-auto-verification-worker"),
        (rpc_pending_expiry_worker, "rpc-pending-expiry-worker"),
    )
    for worker, name in workers:
        task = asyncio.create_task(worker(application), name=name)
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
    log.info("Background workers started")

async def _post_shutdown(application: Application) -> None:
    """Stop background workers cleanly during webhook/polling shutdown."""
    tasks = tuple(_background_tasks)
    for task in tasks:
        if not task.done():
            task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _background_tasks.clear()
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

    # Render Web Service: webhook mode is the default. Bind to 0.0.0.0:$PORT
    # so Render can detect the open HTTP port.
    # Set WEBHOOK_URL to the public HTTPS service URL, e.g.
    # https://your-service.onrender.com. RENDER_EXTERNAL_URL is a fallback.
    bot_mode = os.getenv("BOT_MODE", "webhook").strip().lower()
    if bot_mode == "webhook":
        webhook_url = (
            os.getenv("WEBHOOK_URL", "").strip()
            or os.getenv("RENDER_EXTERNAL_URL", "").strip()
        ).rstrip("/")
        if not webhook_url.startswith("https://"):
            raise RuntimeError(
                "Webhook mode requires WEBHOOK_URL=https://<your-render-service>.onrender.com "
                "(or a valid RENDER_EXTERNAL_URL)."
            )

        try:
            port = int(os.getenv("PORT", "10000"))
        except (TypeError, ValueError) as exc:
            raise RuntimeError("PORT must be a valid integer supplied by Render.") from exc
        if not 1 <= port <= 65535:
            raise RuntimeError("PORT must be between 1 and 65535.")

        # Telegram secret_token must be 1-256 chars from [A-Za-z0-9_-].
        # A SHA-256 hex digest derived from BOT_TOKEN satisfies this contract.
        webhook_secret = hashlib.sha256(
            ("drsellbot-webhook:" + BOT_TOKEN).encode("utf-8")
        ).hexdigest()
        log.info("Starting in WEBHOOK mode; binding 0.0.0.0:%s", port)
        application.run_webhook(
            listen="0.0.0.0",
            port=port,
            url_path="telegram",
            webhook_url=f"{webhook_url}/telegram",
            secret_token=webhook_secret,
            max_connections=100,
            allowed_updates=Update.ALL_TYPES,
            drop_pending_updates=False,
        )
    elif bot_mode == "polling":
        # Explicit fallback for local development only.
        log.info("Starting in POLLING mode")
        application.run_polling(
            allowed_updates=Update.ALL_TYPES,
            drop_pending_updates=False,
        )
    else:
        raise RuntimeError("BOT_MODE must be either 'polling' or 'webhook'.")

if __name__ == "__main__":
    main()
