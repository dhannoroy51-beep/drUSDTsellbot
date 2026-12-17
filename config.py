import os

# =====================================
# DR SELL BOT - CONFIGURATION
# =====================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

_admin_id = os.getenv("ADMIN_ID", "7695907394").strip()
try:
    ADMIN_ID = int(_admin_id) if _admin_id else 0
except ValueError:
    raise RuntimeError("ADMIN_ID must contain numbers only.")

BOT_USERNAME = os.getenv("BOT_USERNAME", "drUSDTsellbot").strip().lstrip("@")

# =====================================
# DATABASE (MongoDB Configuration)
# =====================================

MONGO_URL = os.getenv("MONGO_URL", "").strip()
DB_NAME = os.getenv("DB_NAME", "ⒹⓇsellbot").strip()

# =====================================
# USDT AMOUNT LIMITS
# =====================================

try:
    _min_env = os.getenv("MIN_AMOUNT", "0.6").strip()
    _max_env = os.getenv("MAX_AMOUNT", "25").strip()

    MIN_AMOUNT = float(_min_env) if _min_env else 0.6
    MAX_AMOUNT = float(_max_env) if _max_env else 25.0
except ValueError:
    raise RuntimeError("MIN_AMOUNT and MAX_AMOUNT must be numbers.")

if MIN_AMOUNT <= 0 or MAX_AMOUNT < MIN_AMOUNT:
    raise RuntimeError("Invalid minimum or maximum amount.")

# =====================================
# CHANNEL & FAQ LINKS
# =====================================

CHANNEL_ID = os.getenv("CHANNEL_ID", "-1003760112794").strip()

CHANNEL_INVITE_LINK = "https://t.me/drSellChannel"
FAQ_HOW_TO_SEND_LINK = "https://t.me/drsellchannel650533332666dE80130/"
FAQ_HOW_BOT_WORKS_LINK = "https://t.me/drsellchannel650533332666dE80130/106"
FAQ_PAYMENT_TIME_LINK = "https://t.me/drsellchannel650533332666dE80130/9"
FAQ_HOW_TO_SELL_LINK = "https://t.me/drsellchannel650533332666dE80130/113"
FAQ_PAYMENT_PROOF_LINK = "https://t.me/drsellchannel650533332666dE80130/112?single"

# =====================================
# PRIVACY POLICY
# =====================================

PRIVACY_POLICY_URL = "https://drsell51bot-privacy-and-policy.pages.dev"

# =====================================
# PAYMENT METHODS & ADDRESSES
# =====================================

RECEIVING_ADDRESSES = {
    "Binance Pay": os.getenv("BINANCE_PAY", "AgACAgUAAxkBAAIHXGsg9M2BO298QjHxS0rY89aPfpkZAAK-FGsbPyIJVZUlcWP5o4wIAQADAgADeQADPQQ").strip(),
    "Bybit Pay": os.getenv("BYBIT_PAY", "AgACAgUAAxkBAAIDMWscojEkOL9qfIPVfdtxgzXREWwVAAL3GmsbkyzhVBmNV9C6L2jYAQADAgADeQADPQQ").strip(),
    "BEP-20": os.getenv("BEP20_ADDRESS", "").strip(),
    "Polygon": os.getenv("POLYGON_ADDRESS", "").strip(),
    "Aptos": os.getenv("APTOS_ADDRESS", "0xfe3a600bdc26ce2e325812a65c286e84b2d6ab5b7e3889b99bc7ac17c2a7fa33").strip(),
}

# Public BNB Smart Chain JSON-RPC endpoints (comma-separated override is supported).
BSC_RPC_URL = os.getenv("BSC_RPC_URL", "https://bsc-dataseed.bnbchain.org").strip()
BEP20_MIN_CONFIRMATIONS = max(1, int(os.getenv("BEP20_MIN_CONFIRMATIONS", "12")))
POLYGON_RPC_URL = os.getenv("POLYGON_RPC_URL", "https://polygon-rpc.com,https://polygon-bor-rpc.publicnode.com,https://polygon.drpc.org,https://polygon.llamarpc.com").strip()
POLYGON_MIN_CONFIRMATIONS = max(1, int(os.getenv("POLYGON_MIN_CONFIRMATIONS", "128")))
APTOS_RPC_URL = os.getenv("APTOS_RPC_URL", "https://api.mainnet.aptoslabs.com/v1,https://fullnode.mainnet.aptoslabs.com/v1").strip()

# =====================================
# Legacy Bybit links (unused; retained for backward compatibility)
# =====================================

BYBIT_PAY_LINKS = [
    "https://i.bybit.com/16lbabOF",
    "https://i.bybit.com/52abMvj",
    "https://i.bybit.com/ab1rIQ8B",
    "https://i.bybit.com/1abAV3t0",
    "https://i.bybit.com/2KabY0kD",
    "https://i.bybit.com/29rIabFF",
    "https://i.bybit.com/11ab1g4P",
    "https://i.bybit.com/BF5Mabv",
    "https://i.bybit.com/ab1S6D7B",
    "https://i.bybit.com/1QzabKpi",
    "https://i.bybit.com/1tvwCab4",
    "https://i.bybit.com/abz14vw",
]
BYBIT_PAY_LINKS = [link.strip() for link in BYBIT_PAY_LINKS if link.strip()]

# =====================================
# PHOTO URLS / FILE IDs
# =====================================
# প্রতিটি ভেরিয়েবলে Telegram photo file_id অথবা সরাসরি image URL দিন।
# কোনো ছবি না থাকলে ফাঁকা "" রাখলে শুধু টেক্সট মেসেজ যাবে।

PHOTO_SELL_USDT = os.getenv("PHOTO_SELL_USDT", "AgACAgUAAxkBAAMEaxjwA-AUaxqvAAFVQET5J0XcsRP0AAKQFWsbFoTIVNXAQkoWEQRSAQADAgADeAADPQQ").strip()
PHOTO_APPROVED_PAYOUT_METHOD = os.getenv("PHOTO_APPROVED_PAYOUT_METHOD", "AgACAgUAAxkBAAIGUWsgsvE68GxCZdFvnRv_Uv0LxGzWAAIEFGsbPyIJVbMWdlAvRrQhAQADAgADeQADPQQ").strip()
PHOTO_ORDER_SUCCESSFULLY_SUBMITTED = os.getenv("PHOTO_ORDER_SUCCESSFULLY_SUBMITTED", "AgACAgUAAxkBAAMFaxjwVn21FxLeB7CIY8X0g8Iv5MEAApIVaxsWhMhUCIVo5LzlbjkBAAMCAAN4AAM9BA").strip()
PHOTO_ORDER_COMPLETE = os.getenv("PHOTO_ORDER_COMPLETE", "AgACAgUAAxkBAAMGaxjxFJosDoH90VfTv3LDt1vz1GEAApQVaxsWhMhUAXr1Tz411LQBAAMCAAN4AAM9BA").strip()
PHOTO_ORDER_REJECTED = os.getenv("PHOTO_ORDER_REJECTED", "AgACAgUAAxkBAAMHaxjxnF2F3cZSVU8T-ar5UapaZrYAApYVaxsWhMhUftyYMneeZ3IBAAMCAAN4AAM9BA").strip()
PHOTO_WITHDRAW_SUBMITTED = os.getenv("PHOTO_WITHDRAW_SUBMITTED", "AgACAgUAAxkBAAMRaxj31oDTitJKnOUEoITAwRrmkm8AAr4VaxsWhMhUlhUqWJ1L-vYBAAMCAANtAAM9BA").strip()
PHOTO_WITHDRAW_PAYMENT_SENT = os.getenv("PHOTO_WITHDRAW_PAYMENT_SENT", "AgACAgUAAxkBAAMJaxj0Q88mpHJlr8iVVDY6evLJ9mgAAqYVaxsWhMhU8Hlb8796Yd4BAAMCAAN4AAM9BA").strip()
PHOTO_MY_PROFILE = os.getenv("PHOTO_MY_PROFILE", "AgACAgUAAxkBAAMKaxj0nWa9ww5_WtwEzWkwt-d5_0oAAqgVaxsWhMhUNAFJwPC3kiQBAAMCAAN4AAM9BA").strip()
PHOTO_REFER = os.getenv("PHOTO_REFER", "AgACAgUAAxkBAAMLaxj1n88KyIxswKs-xQABqkGo_HhQAAKrFWsbFoTIVNIWYZpWd6JAAQADAgADeQADPQQ").strip()
PHOTO_RATES = os.getenv("PHOTO_RATES", "AgACAgUAAxkBAAMMaxj2AAGb2uD5e2jdQQYaLltlw16lAAKtFWsbFoTIVCU-Y9Il_SfcAQADAgADbQADPQQ").strip()
PHOTO_WALLET = os.getenv("PHOTO_WALLET", "AgACAgUAAxkBAAMNaxj2WfztXJ8y_0-0cDNU8pX-7nEAAq8VaxsWhMhUA88QZEwgc_ABAAMCAAN4AAM9BA").strip()
PHOTO_PAYMENT_ISSUE = os.getenv("PHOTO_PAYMENT_ISSUE", "AgACAgUAAxkBAAMOaxj2tzXOacfivnE-NT-1aUydKjcAArAVaxsWhMhUKJtmRlrE8q0BAAMCAANtAAM9BA").strip()
PHOTO_ACTIVE_PAYOUT_METHODS = os.getenv("PHOTO_ACTIVE_PAYOUT_METHODS", "AgACAgUAAxkBAAMPaxj3NyUuFBmCKh3jJ1uF7GbtGHQAArwVaxsWhMhUieVNj6aq0FEBAAMCAAN4AAM9BA").strip()
PHOTO_NUMBER_SUBMITTED = os.getenv("PHOTO_NUMBER_SUBMITTED", "AgACAgUAAxkBAAMQaxj3lCRPcwIsknxQvktZ2qkx3VwAAr0VaxsWhMhUm8A_d6fw4EsBAAMCAAN4AAM9BA").strip()

# =====================================
# REQUIRED SETTINGS VALIDATION
# =====================================

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing in Environment Variables.")

if ADMIN_ID <= 0:
    raise RuntimeError("ADMIN_ID is missing or invalid.")

if not CHANNEL_ID:
    raise RuntimeError("CHANNEL_ID is missing in Environment Variables.")

if not MONGO_URL:
    raise RuntimeError("MONGO_URL is missing in Environment Variables.")
	
