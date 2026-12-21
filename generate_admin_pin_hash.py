#!/usr/bin/env python3
"""Generate Render environment values for the DR Sell Bot Admin 4-digit PIN."""
import getpass
import hashlib
import secrets
import re

pin = getpass.getpass("Choose a new 4-digit Admin PIN: ").strip()
confirm = getpass.getpass("Confirm Admin PIN: ").strip()
if not re.fullmatch(r"\d{4}", pin) or pin != confirm:
    raise SystemExit("PIN must be exactly 4 digits and both entries must match.")
salt = secrets.token_hex(32)
pin_hash = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt.encode("utf-8"), 310000).hex()
print("\nAdd these two values to Render Environment Variables (never share them):")
print("ADMIN_PIN_SALT=" + salt)
print("ADMIN_PIN_HASH=" + pin_hash)
