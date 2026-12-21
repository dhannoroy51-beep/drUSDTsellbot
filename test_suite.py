"""Combined offline regression suite for DR Sell Bot."""


# ===== merged from test_pending_retry_policy.py =====

from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]


def test_all_verifiers_have_no_tx_age_restriction():
    for name in ('bep20_verifier.py', 'polygon_verifier.py', 'plasma_verifier.py'):
        text = (ROOT / name).read_text(encoding='utf-8').lower()
        assert 'transaction_too_old' not in text
        assert '7 * 24 * 60 * 60' not in text
        assert 'seven-day acceptance window' not in text


def test_pending_retry_is_two_minutes_and_user_is_told():
    text = (ROOT / 'handlers.py').read_text(encoding='utf-8')
    assert 'timedelta(minutes=2)' in text
    assert 'সর্বোচ্চ ২ মিনিট স্বয়ংক্রিয়ভাবে পুনরায় verification করবে' in text
    assert 'RPC verification ২ মিনিটের মধ্যে সম্পন্ন হয়নি' in text



def test_legacy_rpc_pending_deadline_is_clamped_to_two_minutes():
    from datetime import datetime, timedelta, timezone
    source = (ROOT / "handlers.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_rpc_pending_expiry_for_row")
    namespace = {"datetime": datetime, "timedelta": timedelta, "BD_TZ": timezone.utc}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(ROOT / "handlers.py"), "exec"), namespace)
    helper = namespace["_rpc_pending_expiry_for_row"]
    started = datetime(2026, 12, 21, 8, 0, tzinfo=timezone.utc)
    legacy_expiry = started + timedelta(minutes=15)
    actual = helper({
        "rpc_pending_started_at": started.isoformat(),
        "rpc_pending_expires_at": legacy_expiry.isoformat(),
    })
    assert actual == started + timedelta(minutes=2)


def test_rpc_retry_deadline_starts_when_order_is_created():
    source = (ROOT / "handlers.py").read_text(encoding="utf-8")
    assert '"rpc_pending_started_at": datetime.now(BD_TZ).isoformat()' in source
    assert '"rpc_pending_expires_at": (datetime.now(BD_TZ) + timedelta(minutes=2)).isoformat()' in source
    assert '{"id": oid, "status": "pending_verification"}, {"$set": update_fields}' in source

def test_background_worker_retries_pending_orders():
    text = (ROOT / 'handlers.py').read_text(encoding='utf-8')
    assert 'async def bep20_auto_verification_worker' in text
    assert 'if result["status"] == "pending":' in text
    assert 'bep20_last_checked_at' in text


# ===== merged from test_rate_tier_sync.py =====

import ast
import re
import unittest
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_parser():
    source = (ROOT / "utils.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    regex_node = next(
        node for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "_RATE_TIER_LINE_RE" for target in node.targets)
    )
    parser_node = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "parse_rate_tiers"
    )
    namespace = {"re": re, "Decimal": Decimal}
    module = ast.Module(body=[regex_node, parser_node], type_ignores=[])
    exec(compile(module, str(ROOT / "utils.py"), "exec"), namespace)
    return namespace["parse_rate_tiers"]


class RateTierSyncTests(unittest.TestCase):
    def test_admin_rate_table_parses_into_calculation_tiers(self):
        parse = load_parser()
        table = (
            "$0.60 - $1.49 ➔ ($1 = ৳120)\n"
            "$1.50 - $2.99 ➔ ($1 = ৳124)\n"
            "$3.00 - $4.99 ➔ ($1 = ৳126)\n"
            "$5.00 - $9.99 ➔ ($1 = ৳127)\n"
            "$10.00 - $15.00 ➔ ($1 = ৳129)"
        )
        tiers = parse(table)
        self.assertEqual(tiers[3], {"min": "5.00", "max": "9.99", "rate": "127"})
        amount = Decimal("5.00")
        matched = next(t for t in tiers if Decimal(t["min"]) <= amount <= Decimal(t["max"]))
        self.assertEqual(amount * Decimal(matched["rate"]), Decimal("635.00"))

    def test_overlapping_ranges_are_rejected(self):
        parse = load_parser()
        with self.assertRaises(ValueError):
            parse("$1.00 - $5.00 ➔ ($1 = ৳120)\n$4.00 - $8.00 ➔ ($1 = ৳125)")

    def test_invalid_or_partial_rate_line_is_rejected(self):
        parse = load_parser()
        with self.assertRaises(ValueError):
            parse("$1.00 - $5.00 ➔ ($1 = ৳120)\n$5.00 - $9.00 ➔ invalid")

    def test_admin_rate_update_writes_both_display_and_calculation_settings(self):
        source = (ROOT / "handlers.py").read_text(encoding="utf-8")
        block = source[source.index('if step == "admin_rate_change"'):source.index('if step == "admin_force_set_payout"')]
        self.assertIn('"setting_key": "rate_tiers"', block)
        self.assertIn('"setting_key": "raw_rate_text"', block)
        self.assertIn('invalidate_cached_setting("rate_tiers")', block)

    def test_sell_calculation_does_not_fall_back_to_an_unmatched_last_tier(self):
        source = (ROOT / "utils.py").read_text(encoding="utf-8")
        block = source[source.index("def calculate_payout("):source.index("def money(")]
        self.assertIn("raise ValueError", block)
        self.assertNotIn('rate = Decimal(tiers[-1]["rate"])', block)

    def test_info_and_live_rates_render_calculation_tiers_not_raw_text(self):
        handlers = (ROOT / "handlers.py").read_text(encoding="utf-8")
        utils = (ROOT / "utils.py").read_text(encoding="utf-8")
        info = handlers[handlers.index("async def info_command"):handlers.index("async def cancel_action")]
        self.assertIn("format_rate_tiers(get_rate_tiers())", info)
        rates = utils[utils.index("def rates_text("):utils.index("def get_active_payout_methods")]
        self.assertIn("format_rate_tiers()", rates)
        self.assertNotIn('get_cached_setting("raw_rate_text")', rates)

    def test_admin_activity_log_has_action_specific_settings_formats(self):
        source = (ROOT / "handlers.py").read_text(encoding="utf-8")
        block = source[source.index("async def show_admin_logs"):source.index("async def show_all_withdraw_history")]
        for action in ("Change Rates", "Change Daily Limit", "Change Refer Percent", "Change Min/Max Limits"):
            self.assertIn(action, block)
        self.assertNotIn("Ref ID: <code>#", block)


if __name__ == "__main__":
    unittest.main()


# ===== merged from test_security_hardening.py =====

"""Offline regression tests for the security-hardening changes.

Run with: python -m unittest discover -s tests -v
No live RPC, Telegram or MongoDB connection is made by these tests.
"""
import importlib.util
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


class VerifierFailurePolicyTests(unittest.TestCase):
    def _load(self, filename):
        spec = importlib.util.spec_from_file_location(filename[:-3], ROOT / filename)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_rpc_unavailable_is_pending_on_every_chain(self):
        for filename, function_name in (
            ("bep20_verifier.py", "verify_bep20_usdt"),
            ("polygon_verifier.py", "verify_polygon_usdt"),
            ("plasma_verifier.py", "verify_plasma_usdt"),
        ):
            with self.subTest(network=filename):
                module = self._load(filename)

                def unavailable(*_args, **_kwargs):
                    raise module.RPCUnavailable("simulated provider outage")

                module._rpc_any = unavailable
                result = getattr(module, function_name)(
                    "0x" + "a" * 64, "1.00", "0x" + "1" * 40
                )
                self.assertEqual(result["status"], "pending")
                self.assertEqual(result["error_type"], "rpc_error")

    def test_invalid_hash_is_rejected_without_rpc(self):
        for filename, function_name in (
            ("bep20_verifier.py", "verify_bep20_usdt"),
            ("polygon_verifier.py", "verify_polygon_usdt"),
            ("plasma_verifier.py", "verify_plasma_usdt"),
        ):
            with self.subTest(network=filename):
                module = self._load(filename)
                module._rpc_any = lambda *_a, **_k: self.fail("RPC must not be called")
                result = getattr(module, function_name)("bad-hash", "1.00", "0x" + "1" * 40)
                self.assertEqual(result["status"], "rejected")

    def test_rpc_missing_transaction_is_retried_on_every_chain(self):
        for filename, function_name, chain_id in (
            ("bep20_verifier.py", "verify_bep20_usdt", 56),
            ("polygon_verifier.py", "verify_polygon_usdt", 137),
            ("plasma_verifier.py", "verify_plasma_usdt", 9745),
        ):
            with self.subTest(network=filename):
                module = self._load(filename)
                calls = []
                def quorum_results(method, _params):
                    calls.append(method)
                    if method == "eth_chainId":
                        return hex(chain_id)
                    if method == "eth_getTransactionByHash":
                        return None  # _rpc_any only returns this after quorum agreement
                    self.fail(f"Unexpected RPC method after missing transaction: {method}")
                module._rpc_any = quorum_results
                result = getattr(module, function_name)("0x" + "a" * 64, "1.00", "0x" + "1" * 40)
                self.assertEqual(result["status"], "pending")
                self.assertEqual(result.get("error_type"), "transaction_not_found")
                self.assertEqual(calls, ["eth_chainId", "eth_getTransactionByHash"])

    def test_rpc_provider_outage_remains_pending_not_rejected(self):
        for filename, function_name in (
            ("bep20_verifier.py", "verify_bep20_usdt"),
            ("polygon_verifier.py", "verify_polygon_usdt"),
            ("plasma_verifier.py", "verify_plasma_usdt"),
        ):
            with self.subTest(network=filename):
                module = self._load(filename)
                def outage(method, *_args, **_kwargs):
                    if method == "eth_chainId":
                        raise module.RPCUnavailable("provider timeout")
                    return None
                module._rpc_any = outage
                result = getattr(module, function_name)("0x" + "a" * 64, "1.00", "0x" + "1" * 40)
                self.assertEqual(result["status"], "pending")
                self.assertEqual(result["error_type"], "rpc_error")


class SourceRegressionTests(unittest.TestCase):
    def test_background_duplicate_hash_rejection_notifies_user_and_admin(self):
        source = (ROOT / "handlers.py").read_text()
        start = source.index("async def bep20_auto_verification_worker")
        end = source.index("# Callback Query Handler (Part 2)", start)
        worker = source[start:end]
        self.assertIn("duplicate-hash rejection notice", worker)
        self.assertIn("duplicate-hash admin notice", worker)
        self.assertIn("_format_auto_rejection_caption", worker)
        self.assertIn("_send_auto_order_admin_notification", worker)
        self.assertIn("log_admin_action(", worker)

    def test_pending_payment_is_not_marked_rejected_in_submission_flow(self):
        source = (ROOT / "handlers.py").read_text()
        self.assertIn('"status": "pending_verification"', source)
        self.assertIn('"bep20_verification_pending": True', source)
        self.assertIn("২ মিনিট পর্যন্ত RPC verification retry করবে", source)
        self.assertIn("tx_explorer_link(data['network'], proof_text)", source)

    def test_timeout_worker_no_longer_references_undefined_order(self):
        source = (ROOT / "handlers.py").read_text()
        worker = source[source.index("async def rpc_pending_expiry_worker"):source.index("async def bep20_auto_verification_worker")]
        self.assertNotIn("order_public_id(order)", worker)
        self.assertIn('"type": "timeout_wallet_notice"', source)
        self.assertIn('"order:{oid}:timeout_wallet_notice"', source)
        self.assertIn('"review_request"', source)

    def test_callback_router_enforces_ban_before_dispatch(self):
        source = (ROOT / "handlers.py").read_text()
        start = source.index("async def handle_callback(")
        end = source.index("# Import remaining handlers", start)
        section = source[start:end]
        self.assertIn("is_user_banned(uid)", section)
        self.assertLess(section.index("is_user_banned(uid)"), section.index("_handle_callback_part1"))

    def test_operator_callback_is_validated_and_state_guarded(self):
        source = (ROOT / "handlers.py").read_text()
        self.assertIn('parts[1] not in {"GP", "Skito", "Teletalk", "Robi", "Banglalink", "Circle"}', source)
        self.assertIn('"status": "approved_pending_payout"', source)
        self.assertIn('"operator_selected_at": get_bd_time()', source)


    def test_chain_worker_uses_expiring_distributed_lease(self):
        source = (ROOT / "handlers.py").read_text()
        worker = source[source.index("async def bep20_auto_verification_worker"):
                        source.index("# Callback Query Handler (Part 2)")]
        self.assertIn("verification_lease_until", worker)
        self.assertIn("verification_lease_token", worker)
        self.assertIn("lease_guard", worker)
        self.assertIn("timedelta(seconds=90)", worker)
        self.assertIn("_release_rejected_evm_hash(row[\"id\"], row.get(\"txid\"))", worker)
        self.assertNotIn("approved_bep20_hashes_col.delete_one({", worker)


    def test_network_receiving_addresses_support_separate_values_and_legacy_fallback(self):
        source = (ROOT / "config.py").read_text()
        self.assertIn('os.getenv("BEP20_ADDRESS", "").strip() or EVM_ADDRESS', source)
        self.assertIn('os.getenv("POLYGON_ADDRESS", "").strip() or EVM_ADDRESS', source)
        self.assertIn('os.getenv("PLASMA_ADDRESS", "").strip() or EVM_ADDRESS', source)
        self.assertIn('"BEP-20": BEP20_ADDRESS', source)
        self.assertIn('"Polygon": POLYGON_ADDRESS', source)
        self.assertIn('"Plasma": PLASMA_ADDRESS', source)

    def test_polling_is_default_and_webhook_requires_explicit_mode(self):
        source = (ROOT / "main.py").read_text()
        self.assertIn('os.getenv("BOT_MODE", "polling")', source)
        self.assertIn('bot_mode == "webhook"', source)
        self.assertIn('bot_mode == "polling"', source)


    def test_wallet_ledger_and_atomic_withdrawal_are_wired(self):
        db_source = (ROOT / "database.py").read_text()
        utils_source = (ROOT / "utils.py").read_text()
        handler_source = (ROOT / "handlers.py").read_text()
        self.assertIn('db["sell_wallet_ledger"]', db_source)
        self.assertIn('create_index("operation_id", unique=True)', db_source)
        self.assertIn("apply_wallet_delta_in_session", utils_source)
        self.assertIn("session.with_transaction", utils_source)
        self.assertIn("reserve_wallet_and_create_withdrawal", handler_source)
        self.assertNotIn('change_wallet_balance(user.id, -reserved_debit)', handler_source)

    def test_timeout_wallet_credit_and_order_paid_are_one_transaction(self):
        source = (ROOT / "handlers.py").read_text()
        worker = source[source.index("def _process_auto_wallet_transfer_batch"):
                        source.index("async def auto_wallet_transfer_worker")]
        self.assertIn("session.with_transaction(_complete_timeout)", worker)
        self.assertIn('f"order:{oid}:timeout_wallet_credit"', worker)
        self.assertIn('"status": "paid"', worker)
        self.assertIn('"auto_wallet_processing", "$or"', worker)
        self.assertIn('datetime.now(timezone.utc)', worker)
        self.assertIn('"processing_started_at": {"$exists": False}', worker)


    def test_withdrawal_rejection_refund_is_transactional_and_idempotent(self):
        source = (ROOT / "utils.py").read_text()
        handler = (ROOT / "handlers.py").read_text()
        section = source[source.index("def reject_withdrawal_and_refund"):] 
        self.assertIn("session.with_transaction(_txn)", section)
        self.assertIn('f"withdrawal:{withdrawal_id}:refund"', section)
        self.assertIn('"refund_state": "completed"', section)
        self.assertIn("reject_withdrawal_and_refund(target_id, reason_text)", handler)

    def test_all_new_withdrawal_entry_paths_use_atomic_reservation(self):
        primary = (ROOT / "handlers.py").read_text()
        callback = (ROOT / "handlers.py").read_text()
        self.assertGreaterEqual(primary.count("reserve_wallet_and_create_withdrawal("), 2)
        self.assertIn('f"withdrawal:{wid}:reserve"', primary)
        self.assertIn('f"withdrawal:{wid}:reserve"', callback)


    def test_referral_transfer_and_admin_wallet_credit_are_atomic(self):
        utils_source = (ROOT / "utils.py").read_text()
        primary = (ROOT / "handlers.py").read_text()
        part2 = (ROOT / "handlers.py").read_text()
        self.assertIn("def transfer_referral_bonus_to_wallet", utils_source)
        self.assertIn("def admin_credit_wallet_and_record_order", utils_source)
        self.assertIn("transfer_referral_bonus_to_wallet(uid)", primary)
        self.assertIn("admin_credit_wallet_and_record_order(target_uid, amount_val, admin_credit_order)", part2)
        self.assertIn('reason="referral_bonus_transfer"', utils_source)
        self.assertIn('reason="admin_wallet_credit"', utils_source)


    def test_startup_requires_transaction_capable_mongodb_topology(self):
        source = (ROOT / "database.py").read_text()
        self.assertIn('mongo_client.admin.command("hello")', source)
        self.assertIn('not hello.get("setName") and hello.get("msg") != "isdbgrid"', source)
        self.assertIn("requires MongoDB replica-set or sharded-cluster transactions", source)

    def test_paid_transition_and_referral_outbox_are_transactional(self):
        source = (ROOT / "utils.py").read_text()
        section = source[source.index("def complete_paid_transition"): ]
        self.assertIn("session.with_transaction(_txn)", section)
        self.assertIn('"status": "paid"', section)
        self.assertIn('f"order:{oid}:referral_notice"', section)
        self.assertIn("financial_outbox_col.update_one", section)
        self.assertIn('"paid_completion_user"', section)
        self.assertIn('"paid_completion_channel"', section)

    def test_payout_rounding_credit_and_cancellation_are_atomic(self):
        source = (ROOT / "utils.py").read_text()
        for name in ("select_order_payout_atomic", "cancel_order_payout_atomic"):
            section = source[source.index(f"def {name}"): ]
            self.assertIn("session.with_transaction(_txn)", section)
            self.assertIn("apply_wallet_delta_in_session", section)

    def test_paid_transition_outbox_worker_is_started(self):
        handlers = (ROOT / "handlers.py").read_text()
        main = (ROOT / "main.py").read_text()
        self.assertIn("async def financial_outbox_worker", handlers)
        self.assertIn("(financial_outbox_worker, \"financial-outbox-worker\")", main)
        self.assertIn('"status": "sent"', handlers)
        self.assertIn('"status": "pending"', handlers)

    def test_legacy_withdrawal_paid_debit_is_in_paid_transaction(self):
        source = (ROOT / "utils.py").read_text()
        section = source[source.index("def complete_paid_transition"): ]
        self.assertIn('f"withdrawal:{int(oid)}:legacy_paid_debit"', section)
        self.assertIn("paid_fields[\"balance_reserved\"] = True", section)


    def test_timeout_wallet_notice_is_committed_with_financial_transaction(self):
        source = (ROOT / "handlers.py").read_text()
        start = source.index("def _process_auto_wallet_transfer_batch")
        end = source.index("async def auto_wallet_transfer_worker", start)
        section = source[start:end]
        self.assertIn('"type": "timeout_wallet_notice"', section)
        self.assertIn('session=active_session', section)
        self.assertIn('"order:{oid}:timeout_wallet_notice"', section)

    def test_review_request_is_durable_and_not_sent_inline_after_paid(self):
        utils = (ROOT / "utils.py").read_text()
        handlers = (ROOT / "handlers.py").read_text()
        paid_section = utils[utils.index("def complete_paid_transition"):]
        self.assertIn('"type": "review_request"', paid_section)
        self.assertIn('"order:{int(oid)}:review_request"', paid_section)
        process_section = handlers[handlers.index("async def process_successful_paid"):handlers.index("async def financial_outbox_worker")]
        self.assertNotIn("await send_review_request", process_section)

    def test_outbox_worker_handles_review_and_timeout_notice_events(self):
        source = (ROOT / "handlers.py").read_text()
        self.assertIn('"review_request", "timeout_wallet_notice"', source)
        self.assertIn('event.get("type") == "review_request"', source)
        self.assertIn('event.get("type") == "timeout_wallet_notice"', source)


if __name__ == "__main__":
    unittest.main()


class R7VerifierHardeningTests(unittest.TestCase):
    def test_contract_calls_use_actual_contract_constants_not_string_literals(self):
        expected = {
            "bep20_verifier.py": "USDT_BSC_CONTRACT",
            "polygon_verifier.py": "USDT_POLYGON_CONTRACT",
            "plasma_verifier.py": "USDT0_PLASMA_CONTRACT",
        }
        for filename, constant in expected.items():
            source = (ROOT / filename).read_text()
            self.assertIn(f'eth_getCode", [{constant}, block_value]', source)
            self.assertIn(f'"to": {constant}, "data": "0x313ce567"', source)
            self.assertNotIn(f'"to": "{constant}"', source)

    def test_transfer_logs_are_bound_to_receipt_and_validate_indexed_fields(self):
        for filename in ("bep20_verifier.py", "polygon_verifier.py", "plasma_verifier.py"):
            source = (ROOT / filename).read_text()
            self.assertIn('str(log.get("transactionHash") or "").lower()', source)
            self.assertIn('str(log.get("blockHash") or "").lower()', source)
            self.assertIn('str(log.get("logIndex") or "").lower()', source)
            self.assertIn('if log_index in seen_log_indexes:', source)
            self.assertNotIn('log.get("transactionHash") or tx_hash', source)
            self.assertNotIn('log.get("blockHash") or receipt_block_hash', source)
            self.assertIn('re.fullmatch(r"0x[0-9a-f]{64}", from_topic)', source)
            self.assertIn('transfer_senders.add(_normal_address(from_addr))', source)
            self.assertIn('"transfer_from_addresses": sorted(transfer_senders)', source)


class R8ReceiptBindingTests(unittest.TestCase):
    def test_transaction_and_receipt_block_numbers_must_match_on_all_chains(self):
        for filename in ("bep20_verifier.py", "polygon_verifier.py", "plasma_verifier.py"):
            with self.subTest(network=filename):
                source = (ROOT / filename).read_text()
                self.assertIn('tx_block_number = tx.get("blockNumber")', source)
                self.assertIn('str(tx_block_number).lower() != str(block_value).lower()', source)

    def test_malformed_receipt_logs_fail_closed_on_all_chains(self):
        for filename in ("bep20_verifier.py", "polygon_verifier.py", "plasma_verifier.py"):
            with self.subTest(network=filename):
                source = (ROOT / filename).read_text()
                self.assertIn('if not isinstance(receipt_logs, list):', source)
                self.assertIn('if not isinstance(log, dict):', source)
                self.assertIn('Receipt-এ malformed log পাওয়া গেছে', source)


class R9_2PendingTxHashLockTests(unittest.TestCase):
    def test_pending_lock_is_created_before_rpc_verification(self):
        source = (ROOT / "handlers.py").read_text()
        lock_pos = source.index("locked, lock_reason = _reserve_pending_evm_hash(")
        verify_pos = source.index("verification = await asyncio.to_thread(", lock_pos)
        self.assertLess(lock_pos, verify_pos)
        self.assertIn('"state": "pending"', source)

    def test_pending_lock_has_two_minute_expiry_and_duplicate_is_blocked(self):
        source = (ROOT / "handlers.py").read_text()
        start = source.index("def _reserve_pending_evm_hash")
        end = source.index("def _reserve_verified_evm_hash", start)
        helper = source[start:end]
        self.assertIn("approved_bep20_hashes_col.insert_one", helper)
        self.assertIn("existing.get(\"order_id\") == order_id", helper)
        self.assertIn("expires_at", helper)
        self.assertIn("timedelta(minutes=2)", helper)
        self.assertIn("_reserve_pending_evm_hash(", source)

    def test_verified_lock_is_promoted_to_permanent_approved_state(self):
        source = (ROOT / "handlers.py").read_text()
        start = source.index("def _reserve_verified_evm_hash")
        end = source.index("def _release_rejected_evm_hash", start)
        helper = source[start:end]
        self.assertIn('"state": "pending"', helper)
        self.assertIn("def _promote_approved_evm_hash", source)
        self.assertIn('"state": "approved"', source)
        self.assertIn('_promote_approved_evm_hash(oid, proof_text)', source)
        self.assertIn('_promote_approved_evm_hash(row["id"], row.get("txid"))', source)

    def test_only_definitively_rejected_pending_lock_is_released(self):
        source = (ROOT / "handlers.py").read_text()
        start = source.index("def _release_rejected_evm_hash")
        end = source.index("def _new_payment_proof_code", start)
        helper = source[start:end]
        self.assertIn('"state": "pending"', helper)
        self.assertIn('"order_id": order_id', helper)
        self.assertIn("_release_rejected_evm_hash(oid, proof_text)", source)
        self.assertIn('_release_rejected_evm_hash(row["id"], row.get("txid"))', source)

    def test_ambiguous_worker_update_does_not_release_hash_lock(self):
        source = (ROOT / "handlers.py").read_text()
        worker = source[source.index("async def bep20_auto_verification_worker"):source.index("# Callback Query Handler (Part 2)")]
        self.assertIn("Keep the pending lock on ambiguous state-update", worker)
        self.assertNotIn("approved_bep20_hashes_col.delete_one", worker)


class R9HashReservationPathTests(unittest.TestCase):
    def test_every_automatic_approval_path_uses_single_reservation_helper(self):
        source = (ROOT / "handlers.py").read_text()
        self.assertGreaterEqual(source.count("_reserve_verified_evm_hash("), 3)
        helper_start = source.index("def _reserve_verified_evm_hash")
        helper_end = source.index("def _new_payment_proof_code", helper_start)
        helper = source[helper_start:helper_end]
        self.assertIn("approved_bep20_hashes_col.insert_one", helper)
        self.assertEqual(source.count("approved_bep20_hashes_col.insert_one"), 2)
        self.assertIn("def _reserve_pending_evm_hash", source)
        self.assertIn("def _reserve_verified_evm_hash", source)

    def test_interactive_approval_no_longer_bypasses_global_hash_registry(self):
        source = (ROOT / "handlers.py").read_text()
        self.assertIn("reserved, reserve_reason = _reserve_verified_evm_hash(", source)
        self.assertNotIn('approved_bep20_hashes_col.insert_one({\n                        "txid_normalized": normalized_proof', source)

    def test_reservation_database_failure_keeps_interactive_order(self):
        source = (ROOT / "handlers.py").read_text()
        self.assertIn('"bep20_reservation_error": reserve_reason', source)
        self.assertIn("Approval সাময়িকভাবে Pending", source)
        self.assertNotIn('orders_col.delete_one({"id": oid, "status": "pending_verification"})', source)

    def test_worker_database_failure_is_pending_not_rejected(self):
        source = (ROOT / "handlers.py").read_text()
        self.assertIn('if "Database reservation failed" in reserve_reason:', source)
        self.assertIn('\"bep20_verification_pending\": True', source)


class R9_3SecurityFeatureTests(unittest.TestCase):
    def test_rpc_pending_timeout_releases_only_its_own_pending_lock(self):
        source = (ROOT / "handlers.py").read_text()
        self.assertIn("async def _expire_rpc_pending_order", source)
        self.assertIn('"rpc_pending_expired": True', source)
        self.assertIn("_release_rejected_evm_hash(oid, txid)", source)
        self.assertIn("RPC verification ২ মিনিটের মধ্যে সম্পন্ন হয়নি", source)
        self.assertIn('"rpc_pending_expires_at": {"$lte":', source)

    def test_expiry_sweep_runs_even_if_verification_lease_is_active(self):
        source = (ROOT / "handlers.py").read_text()
        worker = source[source.index("async def bep20_auto_verification_worker"):
                        source.index("# Callback Query Handler (Part 2)")]
        self.assertIn("expiry_rows = list(orders_col.find", worker)
        self.assertIn("for expired_row in expiry_rows", worker)
        self.assertIn("await _expire_rpc_pending_order(application, expired_row)", worker)
        source = (ROOT / "handlers.py").read_text()
        expiry_worker = source[source.index("async def rpc_pending_expiry_worker"):
                               source.index("async def bep20_auto_verification_worker")]
        self.assertIn("await asyncio.sleep(5)", expiry_worker)
        main_source = (ROOT / "main.py").read_text()
        self.assertIn("rpc_pending_expiry_worker", main_source)

    def test_explorer_links_are_chain_specific_and_used_in_admin_and_user_messages(self):
        primary = (ROOT / "handlers.py").read_text()
        part2 = (ROOT / "handlers.py").read_text()
        self.assertIn("https://bscscan.com/tx/", primary)
        self.assertIn("https://polygonscan.com/tx/", primary)
        self.assertIn("https://plasmascan.to/tx/", primary)
        self.assertIn("tx_explorer_link(network, tx_hash)", part2)
        self.assertIn("tx_explorer_link(data['network'], proof_text)", part2)
        self.assertIn("tx_explorer_link(r.get('network'), r.get('txid'))", primary)

    def test_admin_sensitive_callbacks_and_mutating_commands_require_second_factor(self):
        primary = (ROOT / "handlers.py").read_text()
        part2 = (ROOT / "handlers.py").read_text()
        config = (ROOT / "config.py").read_text()
        self.assertIn("ADMIN_SENSITIVE_CALLBACK_PREFIXES", primary)
        self.assertIn("admin_pin_pending_callback", primary)
        self.assertIn('callback_data.startswith(("paid:", "w_paid:"))', primary)
        self.assertIn('re.fullmatch(r"\\d{4}"', primary)
        self.assertNotIn('৬-digit Admin PIN', part2)
        self.assertIn('sensitive_admin_text_actions = {"➕ Adjust User Wallet"}', part2)
        self.assertIn("amount_val < 0", part2)
        self.assertIn('reason="admin_wallet_debit"', part2)
        self.assertIn("ForceReply(selective=True)", part2)
        self.assertIn("admin_pin_pending_text", part2)
        self.assertIn("hashlib.pbkdf2_hmac", primary)
        self.assertIn("hmac.compare_digest", primary)
        self.assertIn("admin_security_col", primary)
        db_source = (ROOT / "database.py").read_text()
        self.assertIn('("rpc_pending_expires_at", 1)', db_source)
        self.assertIn("ADMIN_PIN_HASH", config)
        self.assertIn("_verify_admin_pin(pin_text)", part2)
        self.assertIn("time.time() + 900", primary)



# ===== merged from test_single_rpc_policy.py =====

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_each_network_calls_exactly_one_rpc():
    for name in ("bep20_verifier", "polygon_verifier", "plasma_verifier"):
        mod = load(name)
        calls = []
        mod._rpc_call = lambda url, method, params: calls.append((url, method, params)) or "0x1"
        assert mod._rpc_any("eth_chainId", []) == "0x1"
        assert len(calls) == 1
        assert calls[0][0] == mod.RPC_URL


def test_no_quorum_dependency():
    for name in ("bep20_verifier", "polygon_verifier", "plasma_verifier"):
        mod = load(name)
        mod._rpc_call = lambda url, method, params: None
        assert mod._rpc_any("eth_getTransactionReceipt", ["0x" + "1" * 64]) is None
