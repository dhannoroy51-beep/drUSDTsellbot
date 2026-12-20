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
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "dhannoroy").strip().lstrip("@").split("/")[-1]

# Admin audit log destination: one Telegram group (no forum topic required).
LOG_GROUP_ID = os.getenv("LOG_GROUP_ID", "-1005672364979").strip()
if not ADMIN_USERNAME:
    raise RuntimeError("ADMIN_USERNAME must be configured for the Support button.")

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
FAQ_HOW_TO_SELL_LINK = "https://t.me/drSellChannel/292"
FAQ_GMAIL_FARM_LINK = "https://t.me/drSellChannel/312"
FAQ_PAYMENT_PROOF_LINK = "https://t.me/drSellChannel/294"

# =====================================
# PRIVACY POLICY
# =====================================

PRIVACY_POLICY_URL = "https://drsell51bot-privacy-and-policy.pages.dev"

# =====================================
# RECEIVING ADDRESSES (EVM NETWORKS)
# =====================================

# BEP-20 (BSC), Polygon and Plasma are EVM-compatible networks.
# The same EVM wallet address can be used on all three networks.
# Configure only EVM_ADDRESS in the deployment environment.
EVM_ADDRESS = os.getenv("EVM_ADDRESS", "").strip()

# Keep the network keys because the existing payment and verification
# handlers select the receiving address by network name.
RECEIVING_ADDRESSES = {
    "BEP-20": EVM_ADDRESS,
    "Polygon": EVM_ADDRESS,
    "Plasma": EVM_ADDRESS,
}

# Validate the format when an address has been configured. Leaving it blank
# is allowed at import time so local setup can be completed before deployment.
if EVM_ADDRESS and not (len(EVM_ADDRESS) == 42 and EVM_ADDRESS.startswith("0x") and all(c in "0123456789abcdefABCDEF" for c in EVM_ADDRESS[2:])):
    raise RuntimeError("EVM_ADDRESS must be a valid 0x-prefixed 40-character EVM address.")

# =====================================
# PUBLIC RPC & CONFIRMATION
# =====================================

BSC_RPC_URL = os.getenv("BSC_RPC_URL", "https://bsc-dataseed.bnbchain.org").strip()
BEP20_MIN_CONFIRMATIONS = max(1, int(os.getenv("BEP20_MIN_CONFIRMATIONS", "12")))

POLYGON_RPC_URL = os.getenv("POLYGON_RPC_URL", "https://polygon-rpc.com,https://polygon-bor-rpc.publicnode.com,https://polygon.drpc.org,https://polygon.llamarpc.com").strip()
POLYGON_MIN_CONFIRMATIONS = max(1, int(os.getenv("POLYGON_MIN_CONFIRMATIONS", "128")))

PLASMA_RPC_URL = os.getenv("PLASMA_RPC_URL", "https://rpc.plasma.to,https://plasma.drpc.org,https://plasma.api.onfinality.io/public").strip()
PLASMA_MIN_CONFIRMATIONS = max(1, int(os.getenv("PLASMA_MIN_CONFIRMATIONS", "12")))

# =====================================
# PHOTO URLS / FILE IDs
# =====================================

PHOTO_REJECTED = os.getenv("PHOTO_REJECTED", "AgACAgUAAxkBAAMHaxjxnF2F3cZSVU8T-ar5UapaZrYAApYVaxsWhMhUftyYMneeZ3IBAAMCAAN4AAM9BA").strip()
PHOTO_WALLET = os.getenv("PHOTO_WALLET", "AgACAgUAAxkBAAMNaxj2WfztXJ8y_0-0cDNU8pX-7nEAAq8VaxsWhMhUA88QZEwgc_ABAAMCAAN4AAM9BA").strip()
PHOTO_RATES = os.getenv("PHOTO_RATES", "AgACAgUAAxkBAAMMaxj2AAGb2uD5e2jdQQYaLltlw16lAAKtFWsbFoTIVCU-Y9Il_SfcAQADAgADbQADPQQ").strip()
PHOTO_REFER = os.getenv("PHOTO_REFER", "AgACAgUAAxkBAAMLaxj1n88KyIxswKs-xQABqkGo_HhQAAKrFWsbFoTIVNIWYZpWd6JAAQADAgADeQADPQQ").strip()
PHOTO_SUPPORT = os.getenv("PHOTO_SUPPORT", "AgACAgUAAxkBAAMOaxj2tzXOacfivnE-NT-1aUydKjcAArAVaxsWhMhUKJtmRlrE8q0BAAMCAANtAAM9BA").strip()

PHOTO_MY_PROFILE = os.getenv("PHOTO_MY_PROFILE", "AgACAgUAAxkBAAMKaxj0nWa9ww5_WtwEzWkwt-d5_0oAAqgVaxsWhMhUNAFJwPC3kiQBAAMCAAN4AAM9BA").strip()
PHOTO_SELL_AMOUNT = os.getenv("PHOTO_SELL_AMOUNT", "AgACAgUAAxkBAAMEaxjwA-AUaxqvAAFVQET5J0XcsRP0AAKQFWsbFoTIVNXAQkoWEQRSAQADAgADeAADPQQ").strip()
PHOTO_ACTIVE_PAYOUT = os.getenv("PHOTO_ACTIVE_PAYOUT", "AgACAgUAAxkBAAMPaxj3NyUuFBmCKh3jJ1uF7GbtGHQAArwVaxsWhMhUieVNj6aq0FEBAAMCAAN4AAM9BA").strip()
PHOTO_AUTO_APPROVED = os.getenv("PHOTO_AUTO_APPROVED", "AgACAgUAAxkBAAIGUWsgsvE68GxCZdFvnRv_Uv0LxGzWAAIEFGsbPyIJVbMWdlAvRrQhAQADAgADeQADPQQ").strip()
PHOTO_NUMBER_SUBMITTED = os.getenv("PHOTO_NUMBER_SUBMITTED", "AgACAgUAAxkBAAMQaxj3lCRPcwIsknxQvktZ2qkx3VwAAr0VaxsWhMhUm8A_d6fw4EsBAAMCAAN4AAM9BA").strip()
PHOTO_PAYMENT_SENT_SUCCESSFULLY = os.getenv("PHOTO_PAYMENT_SENT_SUCCESSFULLY", "AgACAgUAAxkBAAIJkmslivxduPbaWGl796yD-I0rTQa_AAJxGmsb-AMpVXIAARUTc_hK8QEAAwIAA3cAAz0E").strip()
PHOTO_WITHDRAWAL_NUMBER_SUBMITTED = os.getenv("PHOTO_WITHDRAWAL_NUMBER_SUBMITTED", "AgACAgUAAxkBAAMRaxj31oDTitJKnOUEoITAwRrmkm8AAr4VaxsWhMhUlhUqWJ1L-vYBAAMCAANtAAM9BA").strip()
PHOTO_WITHDRAWAL_SENT_SUCCESSFULLY = os.getenv("PHOTO_WITHDRAWAL_SENT_SUCCESSFULLY", "AgACAgUAAxkBAAMJaxj0Q88mpHJlr8iVVDY6evLJ9mgAAqYVaxsWhMhU8Hlb8796Yd4BAAMCAAN4AAM9BA").strip()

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
