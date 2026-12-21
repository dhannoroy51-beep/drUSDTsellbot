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
        source = (ROOT / "handlers_part2.py").read_text(encoding="utf-8")
        block = source[source.index('if step == "admin_rate_change"'):source.index('if step == "admin_force_set_payout"')]
        self.assertIn('"setting_key": "rate_tiers"', block)
        self.assertIn('"setting_key": "raw_rate_text"', block)
        self.assertIn('invalidate_cached_setting("rate_tiers")', block)


if __name__ == "__main__":
    unittest.main()
