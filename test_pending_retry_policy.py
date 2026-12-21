from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]


def test_all_verifiers_have_no_tx_age_restriction():
    for name in ('bep20_verifier.py', 'polygon_verifier.py', 'plasma_verifier.py'):
        text = (ROOT / name).read_text(encoding='utf-8').lower()
        assert 'transaction_too_old' not in text
        assert '7 * 24 * 60 * 60' not in text
        assert 'seven-day acceptance window' not in text


def test_pending_retry_is_five_minutes_and_user_is_told():
    text = (ROOT / 'handlers_part2.py').read_text(encoding='utf-8')
    assert 'timedelta(minutes=5)' in text
    assert 'সর্বোচ্চ ৫ মিনিট স্বয়ংক্রিয়ভাবে পুনরায় verification করবে' in text
    assert 'RPC verification ৫ মিনিটের মধ্যে সম্পন্ন হয়নি' in text


def test_background_worker_retries_pending_orders():
    text = (ROOT / 'handlers_part2.py').read_text(encoding='utf-8')
    assert 'async def bep20_auto_verification_worker' in text
    assert 'if result["status"] == "pending":' in text
    assert 'bep20_last_checked_at' in text
