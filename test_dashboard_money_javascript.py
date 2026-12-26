"""Regression tests for the POS dashboard's client-side money calculations."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest


DASHBOARD = Path(__file__).parent / "templates" / "dashboard.html"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node.js is required to execute dashboard JavaScript")


def _javascript_function(source, name):
    """Extract one named function, including its balanced body, from the template."""
    match = re.search(rf"function\s+{re.escape(name)}\s*\([^)]*\)\s*\{{", source)
    assert match, f"JavaScript function {name} was not found"

    depth = 0
    for index in range(match.end() - 1, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[match.start():index + 1]
    raise AssertionError(f"JavaScript function {name} has an unbalanced body")


def _run_cart_scenario(cart, cash_received):
    source = DASHBOARD.read_text(encoding="utf-8")
    functions = "\n".join(
        _javascript_function(source, name)
        for name in ("toCents", "mulMoney", "getCurrentCartTotal")
    )
    script = f"""
{functions}
const cart = {json.dumps(cart)};
const totalCents = toCents(getCurrentCartTotal());
const cashReceivedCents = toCents({json.dumps(cash_received)});
console.log(JSON.stringify({{
  total: getCurrentCartTotal(),
  change: (cashReceivedCents - totalCents) / 100
}}));
"""
    result = subprocess.run(
        [NODE, "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def test_pos_change_matches_screenshot_scenario():
    result = _run_cart_scenario(
        [
            {"price": 3400, "quantity": 1, "tax_rate": 0},
            {"price": 5500, "quantity": 1, "tax_rate": 0},
        ],
        "9000",
    )

    assert result == {"total": 8900, "change": 100}


def test_pos_change_matches_original_report():
    result = _run_cart_scenario(
        [{"price": 5400, "quantity": 1, "tax_rate": 0}],
        "6000",
    )

    assert result == {"total": 5400, "change": 600}


def test_fixed_promotion_keeps_price_and_discount_in_cents():
    source = DASHBOARD.read_text(encoding="utf-8")

    assert "priceCents - toCents(activePromo.discount_value)" in source
    assert "subMoney(priceCents, activePromo.discount_value)" not in source


def test_ambiguous_money_helpers_cannot_reintroduce_double_conversion():
    source = DASHBOARD.read_text(encoding="utf-8")

    ambiguous_helper = re.search(r"\b(?:addMoney|subMoney)\s*(?:=|\()", source)
    assert ambiguous_helper is None


def test_already_paid_delivery_fee_is_added_to_the_cart_total():
    """Already Paid charges the fee now; cash on delivery leaves it at the door."""
    source = DASHBOARD.read_text(encoding="utf-8")
    functions = "\n".join(
        _javascript_function(source, name)
        for name in ("toCents", "mulMoney", "getCurrentCartTotal")
    )

    def run(payment_status):
        script = f"""
{functions}
globalThis.document = {{
  getElementById: (id) => ({{
    "pos-enable-delivery": {{ checked: true }},
    "pos-delivery-fee": {{ value: "500" }},
    "pos-delivery-payment-status": {{ value: {json.dumps(payment_status)} }},
  }})[id] || null,
}};
const cart = [{{ price: 1000, quantity: 2, tax_rate: 0 }}];
console.log(JSON.stringify({{ total: getCurrentCartTotal() }}));
"""
        result = subprocess.run(
            [NODE, "-e", script], check=True, capture_output=True, text=True)
        return json.loads(result.stdout)["total"]

    assert run("paid") == 2500
    assert run("cash_on_delivery") == 2000


def test_format_currency_uses_thousand_separators():
    source = DASHBOARD.read_text(encoding="utf-8")
    fn = _javascript_function(source, "formatCurrencyWithSymbol")
    script = fn + r"""
console.log(JSON.stringify([
  formatCurrencyWithSymbol(100000, 'MMK'),
  formatCurrencyWithSymbol(1000000, 'MMK'),
  formatCurrencyWithSymbol('1000000.5', 'MMK'),
  formatCurrencyWithSymbol(-1234.5, 'MMK'),
  formatCurrencyWithSymbol(-0, 'MMK'),
  formatCurrencyWithSymbol(5000, 'THB'),
  formatCurrencyWithSymbol(5000.25, 'THB'),
  formatCurrencyWithSymbol(5000, '$'),
]));
"""
    result = subprocess.run([NODE, "-e", script], check=True, capture_output=True, text=True)
    assert json.loads(result.stdout) == [
        "100,000 MMK",
        "1,000,000 MMK",
        "1,000,000.50 MMK",
        "-1,234.50 MMK",
        "0 MMK",
        "5,000 THB",
        "5,000.25 THB",
        "5,000.00 $",
    ]


def test_checkout_money_rows_keep_their_colour_code():
    """Subtotal light green, tax yellow, coupon orange, delivery black, total bold green."""
    source = DASHBOARD.read_text(encoding="utf-8")

    def rule(selector):
        match = re.search(rf"{re.escape(selector)}\s*\{{([^}}]*)\}}", source)
        assert match, f"missing CSS rule for {selector}"
        return match.group(1)

    assert "color: #4caf50;" in rule(".pos-money-subtotal")
    assert "color: #d9a400;" in rule(".pos-money-tax")
    assert "color: #fd7e14;" in rule(".pos-money-coupon")
    assert "color: #000;" in rule(".pos-money-delivery")

    total = rule(".pos-total-row")
    assert "color: #198754;" in total
    assert "font-weight: 700;" in total

    # The rendered rows have to wear those classes.
    assert re.search(r'pos-money-subtotal"[^>]*>\s*<span>Subtotal</span>', source)
    assert re.search(r'pos-money-tax"[^>]*>\s*<span>Tax</span>', source)
    assert re.search(r'pos-money-coupon"[^>]*id="pos-coupon-discount-row"', source)
    assert re.search(r'pos-money-delivery"[^>]*id="pos-delivery-fee-row"', source)
    assert "fw-bold mb-2 pos-total-row" in source
