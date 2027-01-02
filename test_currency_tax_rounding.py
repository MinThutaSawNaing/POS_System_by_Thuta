"""Comprehensive unit, parity, and full-stack integration tests for Currency & Tax Rounding.

Covers:
- Pure rounding math & validation (rounding_utils.py)
- Bit-for-bit Python <-> JavaScript parity (actual dashboard.html JS in Node)
- Customer-facing display rounding row publishing/rendering
- Settings API (GET/PUT, authorization, validation, global persistence)
- POS checkout (cash, card, split, debt, coupons, delivery, offline conflict)
- Thermal receipts (sale receipt & exchange receipt)
- Cashier shift reconciliation
- Returns & exchanges (full return of rounded-up & rounded-down sales + rounded exchange)
- Accrual double-entry accounting (post_sale & post_return balance + ROUNDING account)
"""

import json
import os
import subprocess
import tempfile
import uuid
from decimal import Decimal
from pathlib import Path

import pytest

from rounding_utils import (
    DEFAULT_ROUNDING_SETTINGS,
    allocate_rounded_tax,
    compute_sale_rounding,
    normalize_rounding_settings,
    round_to_increment,
    should_apply_rounding,
)

DASHBOARD_HTML = Path('templates/dashboard.html').read_text(encoding='utf-8')


# ---------------------------------------------------------------------------
# 1. Pure math & validation
# ---------------------------------------------------------------------------
def test_user_mmk_example_tax_and_total_modes():
    """Subtotal 166,470 + 5% tax (8,323.50) across increments and modes."""
    # Round Tax Amount to nearest 50 -> 8,300
    r = compute_sale_rounding(
        subtotal=Decimal('166470'),
        raw_tax=Decimal('8323.50'),
        payment_method='cash',
        settings={'increment': 50, 'mode': 'nearest', 'target': 'tax', 'apply_to': 'all'},
    )
    assert r['tax'] == Decimal('8300.00')
    assert r['rounding_adjustment'] == Decimal('0.00')
    assert r['total'] == Decimal('174770.00')

    # Round Tax Amount UP to 50 -> 8,350
    r_up = compute_sale_rounding(
        subtotal=Decimal('166470'),
        raw_tax=Decimal('8323.50'),
        payment_method='cash',
        settings={'increment': 50, 'mode': 'up', 'target': 'tax', 'apply_to': 'all'},
    )
    assert r_up['tax'] == Decimal('8350.00')
    assert r_up['total'] == Decimal('174820.00')

    # Round Tax Amount to nearest 1 -> 8,324
    r_one = compute_sale_rounding(
        subtotal=Decimal('166470'),
        raw_tax=Decimal('8323.50'),
        payment_method='cash',
        settings={'increment': 1, 'mode': 'nearest', 'target': 'tax', 'apply_to': 'all'},
    )
    assert r_one['tax'] == Decimal('8324.00')
    assert r_one['total'] == Decimal('174794.00')

    # Round Final Total to nearest 50 -> raw 174,793.50 -> 174,800 (+6.50)
    r_total = compute_sale_rounding(
        subtotal=Decimal('166470'),
        raw_tax=Decimal('8323.50'),
        payment_method='cash',
        settings={'increment': 50, 'mode': 'nearest', 'target': 'total', 'apply_to': 'all'},
    )
    assert r_total['tax'] == Decimal('8323.50')
    assert r_total['rounding_adjustment'] == Decimal('6.50')
    assert r_total['total'] == Decimal('174800.00')

    # Round Final Total DOWN to 50 -> raw 174,793.50 -> 174,750 (-43.50)
    r_down = compute_sale_rounding(
        subtotal=Decimal('166470'),
        raw_tax=Decimal('8323.50'),
        payment_method='cash',
        settings={'increment': 50, 'mode': 'down', 'target': 'total', 'apply_to': 'all'},
    )
    assert r_down['tax'] == Decimal('8323.50')
    assert r_down['rounding_adjustment'] == Decimal('-43.50')
    assert r_down['total'] == Decimal('174750.00')


def test_half_up_midpoint_and_exact_multiples():
    assert round_to_increment('8325.00', 50, 'nearest') == Decimal('8350.00')
    assert round_to_increment('8324.99', 50, 'nearest') == Decimal('8300.00')
    assert round_to_increment('8350.00', 50, 'nearest') == Decimal('8350.00')
    assert round_to_increment('8350.00', 50, 'up') == Decimal('8350.00')
    assert round_to_increment('8350.00', 50, 'down') == Decimal('8350.00')
    assert round_to_increment('0.00', 50, 'up') == Decimal('0.00')
    assert round_to_increment('10.01', 100, 'up') == Decimal('100.00')
    assert round_to_increment('10.01', 100, 'down') == Decimal('0.00')


def test_apply_to_cash_only_and_off():
    cash_only = {'increment': 50, 'mode': 'nearest', 'target': 'total', 'apply_to': 'cash_only'}
    assert should_apply_rounding(cash_only, 'cash') is True
    for method in ('credit_card', 'debit_card', 'mobile_payment', 'split_payment', 'debt'):
        assert should_apply_rounding(cash_only, method) is False
    off = {'increment': 0, 'mode': 'nearest', 'target': 'total', 'apply_to': 'all'}
    assert should_apply_rounding(off, 'cash') is False


def test_allocate_rounded_tax_preserves_exempt_and_sum():
    alloc = allocate_rounded_tax(Decimal('8300.00'), [Decimal('4161.75'), Decimal('0.00'), Decimal('4161.75')])
    assert alloc[1] == Decimal('0.00')
    assert sum(alloc) == Decimal('8300.00')
    assert alloc == [Decimal('4150.00'), Decimal('0.00'), Decimal('4150.00')]

    alloc2 = allocate_rounded_tax(Decimal('100.00'), [Decimal('33.33'), Decimal('33.33'), Decimal('33.33')])
    assert sum(alloc2) == Decimal('100.00')
    assert alloc2 == [Decimal('33.34'), Decimal('33.33'), Decimal('33.33')]


def test_normalize_rounding_settings_validation():
    assert normalize_rounding_settings(None) == DEFAULT_ROUNDING_SETTINGS
    with pytest.raises(ValueError):
        normalize_rounding_settings({'increment': 25}, strict=True)
    with pytest.raises(ValueError):
        normalize_rounding_settings({'increment': True}, strict=True)
    with pytest.raises(ValueError):
        normalize_rounding_settings({'mode': 'bankers'}, strict=True)
    with pytest.raises(ValueError):
        normalize_rounding_settings({'target': 'subtotal'}, strict=True)
    with pytest.raises(ValueError):
        normalize_rounding_settings({'apply_to': 'card_only'}, strict=True)
    # Non-strict falls back cleanly
    assert normalize_rounding_settings({'increment': 999, 'mode': 'bad'}, strict=False) == DEFAULT_ROUNDING_SETTINGS


# ---------------------------------------------------------------------------
# 2. Python <-> JavaScript parity (actual dashboard.html helpers in Node)
# ---------------------------------------------------------------------------
def _extract_js_rounding_helpers():
    start = DASHBOARD_HTML.index('const VALID_ROUNDING_INCREMENTS')
    end = DASHBOARD_HTML.index('// -----------------------------------------------------------', start)
    return DASHBOARD_HTML[start:end]


def test_python_javascript_rounding_parity():
    js_helpers = _extract_js_rounding_helpers()
    cases = []
    for inc in (0, 1, 5, 10, 50, 100, 500, 1000):
        for mode in ('nearest', 'up', 'down'):
            for target in ('total', 'tax'):
                for apply_to in ('all', 'cash_only'):
                    for pm in ('cash', 'mobile_payment'):
                        cases.append({
                            'subtotal': '166470.00',
                            'raw_tax': '8323.50',
                            'delivery_fee': '1500.00',
                            'coupon_discount': '332.95',
                            'payment_method': pm,
                            'item_taxes': ['4161.75', '0.00', '4161.75'],
                            'settings': {'increment': inc, 'mode': mode, 'target': target, 'apply_to': apply_to},
                        })
    script = f"""
const formatCurrencyWithSymbol = (v, s) => `${{v}} ${{s}}`;
{js_helpers}
const cases = {json.dumps(cases)};
const out = cases.map(c => {{
  const res = computeSaleRoundingCents({{
    subtotalCents: Math.round(Number(c.subtotal) * 100),
    rawTaxCents: Math.round(Number(c.raw_tax) * 100),
    deliveryFeeCents: Math.round(Number(c.delivery_fee) * 100),
    couponDiscountCents: Math.round(Number(c.coupon_discount) * 100),
    paymentMethod: c.payment_method,
    settings: c.settings,
    itemTaxCents: c.item_taxes.map(x => Math.round(Number(x) * 100)),
  }});
  return {{
    tax: res.taxCents,
    total: res.totalCents,
    rounding: res.roundingAdjustmentCents,
    coupon: res.couponDiscountCents,
    items: res.itemTaxCents,
  }};
}});
process.stdout.write(JSON.stringify(out));
"""
    proc = subprocess.run(['node'], input=script, capture_output=True, text=True, check=True)
    js_results = json.loads(proc.stdout)
    assert len(js_results) == len(cases)
    for case, js_res in zip(cases, js_results):
        py_res = compute_sale_rounding(
            subtotal=Decimal(case['subtotal']),
            raw_tax=Decimal(case['raw_tax']),
            delivery_fee=Decimal(case['delivery_fee']),
            coupon_discount=Decimal(case['coupon_discount']),
            payment_method=case['payment_method'],
            settings=case['settings'],
            item_taxes=[Decimal(x) for x in case['item_taxes']],
        )
        assert js_res['tax'] == int(py_res['tax'] * 100), case
        assert js_res['total'] == int(py_res['total'] * 100), case
        assert js_res['rounding'] == int(py_res['rounding_adjustment'] * 100), case
        assert js_res['coupon'] == int(py_res['coupon_discount'] * 100), case
        assert js_res['items'] == [int(x * 100) for x in py_res['item_taxes']], case


def test_dashboard_rounding_ui_and_customer_display_wire():
    for token in (
        'id="settings-rounding-increment"',
        'id="settings-rounding-mode"',
        'id="settings-rounding-target"',
        'id="settings-rounding-apply-to"',
        'id="rounding-settings-preview"',
        'id="save-rounding-settings-btn"',
        'onclick="saveRoundingSettings()"',
        'id="pos-rounding-row"',
        'id="pos-rounding-amount"',
    ):
        assert token in DASHBOARD_HTML
    customer_html = Path('templates/customer_display.html').read_text(encoding='utf-8')
    assert 'id="cd-rounding-row"' in customer_html
    assert 'id="cd-rounding"' in customer_html


def test_sale_details_rounding_history_html_renderer():
    """Verify buildSaleRoundingHistoryHtml renders audit history for total, tax, skipped, and off."""
    fn_start = DASHBOARD_HTML.index('function buildSaleRoundingHistoryHtml(')
    fn_end = DASHBOARD_HTML.index('function viewSaleDetails(', fn_start)
    fn_src = DASHBOARD_HTML[fn_start:fn_end]
    js_helpers = _extract_js_rounding_helpers()
    script = f"""
const APP_SETTINGS = {{ currencySuffix: 'MMK' }};
function toCents(v) {{ const n = Number(v); return Number.isFinite(n) ? Math.round(n * 100) : 0; }}
function escapeHtml(s) {{ return String(s ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }}
function formatCurrencyWithSymbol(v, sym) {{
  const n = Math.round(Number(v) * 100) / 100;
  const whole = Math.abs(n - Math.trunc(n)) < 1e-9;
  return `${{n.toLocaleString('en-US', {{minimumFractionDigits: whole ? 0 : 2, maximumFractionDigits: whole ? 0 : 2}})}} ${{sym}}`;
}}
function formatCurrency(v) {{ return formatCurrencyWithSymbol(v, 'MMK'); }}
{js_helpers}
{fn_src}
const totalHtml = buildSaleRoundingHistoryHtml({{
  total: 174800, tax: 8323.5, rounding_adjustment: 6.5, payment_method: 'cash',
  rounding_details: {{
    applied: true, increment: 50, mode: 'nearest', target: 'total', apply_to: 'all',
    payment_method: 'cash', raw_tax: 8323.5, final_tax: 8323.5, tax_rounding_delta: 0,
    unrounded_total: 174793.5, rounding_adjustment: 6.5, final_total: 174800
  }}
}}, 166470, 0, 0);
const taxHtml = buildSaleRoundingHistoryHtml({{
  total: 174770, tax: 8300, rounding_adjustment: 0, payment_method: 'cash',
  rounding_details: {{
    applied: true, increment: 50, mode: 'nearest', target: 'tax', apply_to: 'all',
    payment_method: 'cash', raw_tax: 8323.5, final_tax: 8300, tax_rounding_delta: -23.5,
    unrounded_total: 174793.5, rounding_adjustment: 0, final_total: 174770
  }}
}}, 166470, 0, 0);
const skippedHtml = buildSaleRoundingHistoryHtml({{
  total: 174793.5, tax: 8323.5, rounding_adjustment: 0, payment_method: 'credit_card',
  rounding_details: {{
    applied: false, increment: 50, mode: 'nearest', target: 'total', apply_to: 'cash_only',
    payment_method: 'credit_card', raw_tax: 8323.5, final_tax: 8323.5, tax_rounding_delta: 0,
    unrounded_total: 174793.5, rounding_adjustment: 0, final_total: 174793.5
  }}
}}, 166470, 0, 0);
const offHtml = buildSaleRoundingHistoryHtml({{
  total: 174793.5, tax: 8323.5, rounding_adjustment: 0, payment_method: 'cash',
  rounding_details: {{
    applied: false, increment: 0, mode: 'nearest', target: 'total', apply_to: 'all',
    payment_method: 'cash', raw_tax: 8323.5, final_tax: 8323.5, tax_rounding_delta: 0,
    unrounded_total: 174793.5, rounding_adjustment: 0, final_total: 174793.5
  }}
}}, 166470, 0, 0);
process.stdout.write(JSON.stringify({{ totalHtml, taxHtml, skippedHtml, offHtml }}));
"""
    proc = subprocess.run(['node'], input=script, capture_output=True, text=True, check=True)
    res = json.loads(proc.stdout)
    assert 'Total Rounded' in res['totalHtml']
    assert '174,793.50 MMK' in res['totalHtml']
    assert '+6.50 MMK' in res['totalHtml']
    assert '174,800 MMK' in res['totalHtml']
    assert 'Tax Rounded' in res['taxHtml']
    assert '8,323.50 MMK' in res['taxHtml']
    assert '-23.50 MMK' in res['taxHtml']
    assert '8,300 MMK' in res['taxHtml']
    assert 'Not Applied' in res['skippedHtml']
    assert 'Credit Card' in res['skippedHtml']
    assert res['offHtml'] == ''


# ---------------------------------------------------------------------------
# 3. Full-stack Flask integration (isolated temp DB)
# ---------------------------------------------------------------------------
@pytest.fixture()
def isolated_app():
    import app as pos_app

    pos_app.app.config['TESTING'] = True
    setting_keys = (
        'currency_code',
        'rounding_increment',
        'rounding_mode',
        'rounding_target',
        'rounding_apply_to',
    )
    suffix = uuid.uuid4().hex[:8]

    with pos_app.app.app_context():
        saved_settings = {}
        for k in setting_keys:
            row = pos_app.AppSetting.query.filter_by(key=k).first()
            saved_settings[k] = row.value if row is not None else None

        pos_app.set_setting('currency_code', 'MMK')
        pos_app.set_setting('rounding_increment', '0')
        pos_app.set_setting('rounding_mode', 'nearest')
        pos_app.set_setting('rounding_target', 'total')
        pos_app.set_setting('rounding_apply_to', 'all')

        branch = pos_app.Branch(
            name=f'Yangon Rounding {suffix}',
            code=f'RND{suffix}',
            is_active=True,
            is_default=False,
        )
        pos_app.db.session.add(branch)
        pos_app.db.session.flush()

        manager = pos_app.User(
            username=f'mgr_round_{suffix}',
            password=pos_app.generate_password_hash('Pass1234!'),
            role='manager',
            branch_id=branch.id,
        )
        cashier = pos_app.User(
            username=f'cash_round_{suffix}',
            password=pos_app.generate_password_hash('Pass1234!'),
            role='cashier',
            branch_id=branch.id,
        )
        pos_app.db.session.add_all([manager, cashier])
        pos_app.db.session.flush()

        p1 = pos_app.Product(
            name='Phone Case Bundle',
            price=166470.0,
            cost=100000.0,
            stock=50,
            tax_rate=5.0,
            branch_id=branch.id,
        )
        p2 = pos_app.Product(
            name='Charger',
            price=83235.0,
            cost=50000.0,
            stock=50,
            tax_rate=5.0,
            branch_id=branch.id,
        )
        p_exempt = pos_app.Product(
            name='Gift Bag',
            price=500.0,
            cost=100.0,
            stock=50,
            tax_rate=0.0,
            branch_id=branch.id,
        )
        p_down = pos_app.Product(
            name='Headset',
            price=166450.0,
            cost=90000.0,
            stock=50,
            tax_rate=5.0,
            branch_id=branch.id,
        )
        customer = pos_app.Customer(name='U Aung', phone='09123456', branch_id=branch.id)
        pos_app.db.session.add_all([p1, p2, p_exempt, p_down, customer])
        pos_app.db.session.commit()

        try:
            yield {
                'app': pos_app.app,
                'db': pos_app.db,
                'mod': pos_app,
                'branch_id': branch.id,
                'manager_id': manager.id,
                'manager_username': manager.username,
                'cashier_id': cashier.id,
                'cashier_username': cashier.username,
                'p1_id': p1.id,
                'p2_id': p2.id,
                'p_exempt_id': p_exempt.id,
                'p_down_id': p_down.id,
                'customer_id': customer.id,
            }
        finally:
            pos_app.db.session.rollback()
            for k, old_val in saved_settings.items():
                row = pos_app.AppSetting.query.filter_by(key=k).first()
                if old_val is None:
                    if row is not None:
                        pos_app.db.session.delete(row)
                else:
                    if row is not None:
                        row.value = old_val
                    else:
                        pos_app.db.session.add(pos_app.AppSetting(key=k, value=old_val))
            pos_app.db.session.commit()


def _login_session(client, user_id, username, role, branch_id):
    with client.session_transaction() as sess:
        sess['user_id'] = user_id
        sess['username'] = username
        sess['role'] = role
        sess['branch_id'] = branch_id


def test_settings_api_round_trip_and_validation(isolated_app):
    client = isolated_app['app'].test_client()
    _login_session(client, isolated_app['manager_id'], isolated_app['manager_username'], 'manager', isolated_app['branch_id'])

    # Defaults are off
    resp = client.get('/api/settings')
    assert resp.status_code == 200
    assert resp.get_json()['rounding'] == DEFAULT_ROUNDING_SETTINGS

    # Invalid value rejected
    bad = client.put('/api/settings', json={
        'branch_id': isolated_app['branch_id'],
        'rounding': {'increment': 33, 'mode': 'nearest', 'target': 'total', 'apply_to': 'all'},
    })
    assert bad.status_code == 400

    # Valid update succeeds
    ok = client.put('/api/settings', json={
        'branch_id': isolated_app['branch_id'],
        'rounding': {'increment': 50, 'mode': 'nearest', 'target': 'total', 'apply_to': 'all'},
    })
    assert ok.status_code == 200
    assert ok.get_json()['rounding'] == {
        'increment': 50, 'mode': 'nearest', 'target': 'total', 'apply_to': 'all',
    }

    # Cashier cannot change settings
    cashier_client = isolated_app['app'].test_client()
    _login_session(cashier_client, isolated_app['cashier_id'], isolated_app['cashier_username'], 'cashier', isolated_app['branch_id'])
    denied = cashier_client.put('/api/settings', json={
        'branch_id': isolated_app['branch_id'],
        'rounding': {'increment': 100, 'mode': 'up', 'target': 'tax', 'apply_to': 'all'},
    })
    assert denied.status_code == 403


def test_checkout_total_rounding_receipt_shift_and_full_return(isolated_app):
    mod = isolated_app['mod']
    client = isolated_app['app'].test_client()
    _login_session(client, isolated_app['manager_id'], isolated_app['manager_username'], 'manager', isolated_app['branch_id'])

    # Enable Final Total rounding to nearest 50 MMK
    assert client.put('/api/settings', json={
        'branch_id': isolated_app['branch_id'],
        'rounding': {'increment': 50, 'mode': 'nearest', 'target': 'total', 'apply_to': 'all'},
    }).status_code == 200

    # Open cashier shift so we can verify drawer reconciliation
    shift_resp = client.post('/api/shifts/open', json={'opening_cash': 10000})
    assert shift_resp.status_code == 201
    shift_id = shift_resp.get_json()['shift']['id']

    # Sale 1: 166,470 + 5% (8,323.50) = 174,793.50 -> rounded UP to 174,800 (+6.50)
    sale_resp = client.post('/api/sales', json={
        'items': [{'product_id': isolated_app['p1_id'], 'price': 166470, 'quantity': 1, 'tax_rate': 5}],
        'payment_method': 'cash',
        'cash_received': 180000,
    })
    assert sale_resp.status_code == 201, sale_resp.get_json()
    body = sale_resp.get_json()
    assert body['total'] == 174800.0
    assert body['tax'] == 8323.5
    assert body['rounding_adjustment'] == 6.5
    assert body['refund_amount'] == 5200.0  # Clean 5,200 MMK change!

    tx_id = body['transaction_id']
    # Receipt HTML shows exact tax, +6.50 MMK rounding, and 174,800 MMK total
    receipt_html = client.get(f'/api/sales/{tx_id}/print').get_data(as_text=True)
    assert '<span>Rounding</span>' in receipt_html
    assert '+6.50 MMK' in receipt_html
    assert '174,800 MMK' in receipt_html
    assert '5,200 MMK' in receipt_html

    # Single sale API exposes rounding_adjustment and immutable rounding_details
    single = client.get(f'/api/sales/{tx_id}').get_json()
    assert single['rounding_adjustment'] == 6.5
    rd = single['rounding_details']
    assert rd is not None
    assert rd['applied'] is True
    assert rd['increment'] == 50
    assert rd['mode'] == 'nearest'
    assert rd['target'] == 'total'
    assert rd['apply_to'] == 'all'
    assert rd['raw_tax'] == 8323.5
    assert rd['final_tax'] == 8323.5
    assert rd['unrounded_total'] == 174793.5
    assert rd['rounding_adjustment'] == 6.5
    assert rd['final_total'] == 174800.0
    sale_item_id = single['items'][0]['sale_item_id']

    # Even if store rounding settings change later, the historical sale detail stays unchanged
    assert client.put('/api/settings', json={
        'branch_id': isolated_app['branch_id'],
        'rounding': {'increment': 0, 'mode': 'down', 'target': 'tax', 'apply_to': 'cash_only'},
    }).status_code == 200
    single_later = client.get(f'/api/sales/{tx_id}').get_json()
    assert single_later['rounding_details'] == rd
    # Restore settings for the rest of this test
    assert client.put('/api/settings', json={
        'branch_id': isolated_app['branch_id'],
        'rounding': {'increment': 50, 'mode': 'nearest', 'target': 'total', 'apply_to': 'all'},
    }).status_code == 200

    # Shift expected cash = 10,000 + 174,800 = 184,800 (no decimal variance!)
    shift_detail = client.get(f'/api/shifts/{shift_id}').get_json()['shift']
    assert shift_detail['expected_cash'] == 184800.0

    # Full return refunds the EXACT 174,800 the customer paid (not 174,793.50!)
    ret_resp = client.post('/api/returns_exchanges', json={
        'idempotency_key': str(uuid.uuid4()),
        'original_transaction_id': tx_id,
        'return_items': [{'sale_item_id': sale_item_id, 'quantity': 1}],
        'exchange_items': [],
        'settlement_method': 'cash',
    })
    assert ret_resp.status_code == 201, ret_resp.get_json()
    ret_body = ret_resp.get_json()
    assert ret_body['return_total'] == 174800.0
    assert ret_body['refund_amount'] == 174800.0

    # Shift expected cash returns to exact opening cash 10,000!
    shift_after = client.get(f'/api/shifts/{shift_id}').get_json()['shift']
    assert shift_after['expected_cash'] == 10000.0

    # Sale 2 (rounds DOWN -22.50: 174,772.50 -> 174,750) then exchange for Phone Case Bundle (174,800)
    sale2_resp = client.post('/api/sales', json={
        'items': [{'product_id': isolated_app['p_down_id'], 'price': 166450, 'quantity': 1, 'tax_rate': 5}],
        'payment_method': 'cash',
        'cash_received': 180000,
    })
    assert sale2_resp.status_code == 201
    sale2_body = sale2_resp.get_json()
    assert sale2_body['total'] == 174750.0
    assert sale2_body['rounding_adjustment'] == -22.5
    sale2_single = client.get(f"/api/sales/{sale2_body['transaction_id']}").get_json()
    sale2_item_id = sale2_single['items'][0]['sale_item_id']

    ex_resp = client.post('/api/returns_exchanges', json={
        'idempotency_key': str(uuid.uuid4()),
        'original_transaction_id': sale2_body['transaction_id'],
        'return_items': [{'sale_item_id': sale2_item_id, 'quantity': 1}],
        'exchange_items': [{'product_id': isolated_app['p1_id'], 'quantity': 1, 'price': 166470}],
        'settlement_method': 'cash',
    })
    assert ex_resp.status_code == 201, ex_resp.get_json()
    ex_body = ex_resp.get_json()
    assert ex_body['return_total'] == 174750.0
    assert ex_body['exchange_total'] == 174800.0
    assert ex_body['collected_amount'] == 50.0
    ex_html = client.get(f"/api/returns_exchanges/{ex_body['workflow_id']}/print").get_data(as_text=True)
    assert '<span>Rounding</span>' in ex_html
    assert '+6.50 MMK' in ex_html


def test_checkout_tax_rounding_multi_item_allocation_and_cash_only(isolated_app):
    mod = isolated_app['mod']
    client = isolated_app['app'].test_client()
    _login_session(client, isolated_app['manager_id'], isolated_app['manager_username'], 'manager', isolated_app['branch_id'])

    # Round Tax Amount to nearest 50, Cash Only
    assert client.put('/api/settings', json={
        'branch_id': isolated_app['branch_id'],
        'rounding': {'increment': 50, 'mode': 'nearest', 'target': 'tax', 'apply_to': 'cash_only'},
    }).status_code == 200

    # Cash sale: 2x Charger (83,235 * 2 = 166,470, raw tax 8,323.50 -> rounded tax 8,300) + Gift Bag (500, 0% tax)
    cash_resp = client.post('/api/sales', json={
        'items': [
            {'product_id': isolated_app['p2_id'], 'price': 83235, 'quantity': 2, 'tax_rate': 5},
            {'product_id': isolated_app['p_exempt_id'], 'price': 500, 'quantity': 1, 'tax_rate': 0},
        ],
        'payment_method': 'cash',
        'cash_received': 180000,
    })
    assert cash_resp.status_code == 201, cash_resp.get_json()
    cash_body = cash_resp.get_json()
    assert cash_body['tax'] == 8300.0
    assert cash_body['rounding_adjustment'] == 0.0
    assert cash_body['total'] == 175270.0  # 166,470 + 500 + 8,300

    # Verify SaleItem taxes sum exactly to 8,300 and exempt item stays 0
    sale = mod.Sale.query.filter_by(transaction_id=cash_body['transaction_id']).first()
    items = mod.SaleItem.query.filter_by(sale_id=sale.id).order_by(mod.SaleItem.id).all()
    assert sum(Decimal(str(i.tax)) for i in items) == Decimal('8300.00')
    assert Decimal(str(items[1].tax)) == Decimal('0.00')

    # Thermal receipt should NOT show a Rounding row in tax-rounding mode
    receipt_html = client.get(f'/api/sales/{sale.transaction_id}/print').get_data(as_text=True)
    assert '<span>Rounding</span>' not in receipt_html
    assert '8,300 MMK' in receipt_html

    # Sale details API keeps the exact raw tax vs rounded tax calculation history
    cash_single = client.get(f'/api/sales/{sale.transaction_id}').get_json()
    cash_rd = cash_single['rounding_details']
    assert cash_rd is not None
    assert cash_rd['applied'] is True
    assert cash_rd['target'] == 'tax'
    assert cash_rd['increment'] == 50
    assert cash_rd['raw_tax'] == 8323.5
    assert cash_rd['final_tax'] == 8300.0
    assert cash_rd['tax_rounding_delta'] == -23.5
    assert cash_rd['unrounded_total'] == 175293.5
    assert cash_rd['final_total'] == 175270.0

    # Credit card sale in cash_only mode stays exact (no rounding) and logs why it was skipped
    card_resp = client.post('/api/sales', json={
        'items': [{'product_id': isolated_app['p1_id'], 'price': 166470, 'quantity': 1, 'tax_rate': 5}],
        'payment_method': 'credit_card',
    })
    assert card_resp.status_code == 201
    card_body = card_resp.get_json()
    assert card_body['tax'] == 8323.5
    assert card_body['total'] == 174793.5
    assert card_body['rounding_adjustment'] == 0.0
    card_single = client.get(f"/api/sales/{card_body['transaction_id']}").get_json()
    assert card_single['rounding_details']['applied'] is False
    assert card_single['rounding_details']['increment'] == 50
    assert card_single['rounding_details']['apply_to'] == 'cash_only'
    assert card_single['rounding_details']['payment_method'] == 'credit_card'


def test_split_payment_debt_and_offline_conflict_with_rounding(isolated_app):
    mod = isolated_app['mod']
    client = isolated_app['app'].test_client()
    _login_session(client, isolated_app['manager_id'], isolated_app['manager_username'], 'manager', isolated_app['branch_id'])

    assert client.put('/api/settings', json={
        'branch_id': isolated_app['branch_id'],
        'rounding': {'increment': 50, 'mode': 'nearest', 'target': 'total', 'apply_to': 'all'},
    }).status_code == 200

    # Split payment uses rounded total 174,800
    split_resp = client.post('/api/sales', json={
        'items': [{'product_id': isolated_app['p1_id'], 'price': 166470, 'quantity': 1, 'tax_rate': 5}],
        'payment_method': 'split_payment',
        'payment_breakdown': {'cash': 100000, 'credit_card': 74800},
    })
    assert split_resp.status_code == 201, split_resp.get_json()
    assert split_resp.get_json()['total'] == 174800.0

    # Debt sale records rounded total 174,800 on Debt
    debt_resp = client.post('/api/sales', json={
        'items': [{'product_id': isolated_app['p1_id'], 'price': 166470, 'quantity': 1, 'tax_rate': 5}],
        'payment_method': 'debt',
        'customer_id': isolated_app['customer_id'],
    })
    assert debt_resp.status_code == 201, debt_resp.get_json()
    debt_sale = mod.Sale.query.filter_by(transaction_id=debt_resp.get_json()['transaction_id']).first()
    debt_row = mod.Debt.query.filter_by(sale_id=debt_sale.id).first()
    assert debt_row.amount == 174800.0
    assert debt_row.balance == 174800.0

    # Offline checkout expecting unrounded 174,793.50 gets 409 checkout_conflict
    conflict_resp = client.post('/api/sales', json={
        'transaction_id': 'offline-conflict-' + uuid.uuid4().hex[:8],
        'items': [{'product_id': isolated_app['p1_id'], 'price': 166470, 'quantity': 1, 'tax_rate': 5}],
        'payment_method': 'cash',
        'cash_received': 180000,
        'checkout_context': {
            'branch_id': isolated_app['branch_id'],
            'user_id': isolated_app['manager_id'],
            'device_id': 'dev-1',
            'occurred_at': '2027-01-02T10:00:00+06:30',
            'offline': True,
            'expected_total': 174793.5,
        },
    })
    assert conflict_resp.status_code == 409
    assert conflict_resp.get_json()['code'] == 'checkout_conflict'

    # Offline checkout expecting rounded 174,800 succeeds cleanly
    ok_offline = client.post('/api/sales', json={
        'transaction_id': 'offline-ok-' + uuid.uuid4().hex[:8],
        'items': [{'product_id': isolated_app['p1_id'], 'price': 166470, 'quantity': 1, 'tax_rate': 5}],
        'payment_method': 'cash',
        'cash_received': 180000,
        'checkout_context': {
            'branch_id': isolated_app['branch_id'],
            'user_id': isolated_app['manager_id'],
            'device_id': 'dev-1',
            'occurred_at': '2027-01-02T10:00:00+06:30',
            'offline': True,
            'expected_total': 174800.0,
        },
    })
    assert ok_offline.status_code == 201, ok_offline.get_json()


def test_accrual_accounting_rounding_gain_loss_and_exchange():
    """Verify accrual double-entry journals balance strictly in an isolated ledger app."""
    from datetime import datetime
    from flask import Flask
    from flask_sqlalchemy import SQLAlchemy
    from werkzeug.security import generate_password_hash
    from accounting import register_accounting
    from return_operations import process_return_exchange, register_return_operations

    app = Flask(__name__)
    app.config.update(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI='sqlite://',
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        SECRET_KEY='rounding-ledger-test',
    )
    db = SQLAlchemy(app)

    class Branch(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        name = db.Column(db.String(160), nullable=False)
        is_active = db.Column(db.Boolean, nullable=False, default=True)

    class Product(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        name = db.Column(db.String(160), nullable=False)
        branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'))
        stock = db.Column(db.Integer, nullable=False, default=0)
        cost = db.Column(db.Float)
        price = db.Column(db.Float, default=0)
        tax_rate = db.Column(db.Float, default=0)
        barcode = db.Column(db.String(120))
        sku = db.Column(db.String(100))
        product_number = db.Column(db.String(100))

    class WarehouseInventory(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        product_id = db.Column(db.Integer, nullable=False)
        quantity = db.Column(db.Integer, nullable=False)
        unit_cost = db.Column(db.Float)
        batch_number = db.Column(db.String(80))
        received_date = db.Column(db.DateTime, default=datetime.utcnow)

    class Supplier(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        name = db.Column(db.String(160), nullable=False)

    class Customer(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        name = db.Column(db.String(160), nullable=False)
        address = db.Column(db.String(200))
        phone = db.Column(db.String(40))

    class User(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        username = db.Column(db.String(80), nullable=False)
        password = db.Column(db.String(200), nullable=False)
        role = db.Column(db.String(20), nullable=False)
        branch_id = db.Column(db.Integer)

    class PurchaseOrder(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        supplier_id = db.Column(db.Integer)

    class PurchaseOrderItem(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        purchase_order_id = db.Column(db.Integer, db.ForeignKey('purchase_order.id'))
        received_qty = db.Column(db.Integer, default=0)
        unit_cost = db.Column(db.Float, default=0)

    class GoodsReceipt(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        purchase_order_id = db.Column(db.Integer)
        number = db.Column(db.String(40))
        snapshot = db.Column(db.JSON)
        created_at = db.Column(db.DateTime, default=datetime.utcnow)

    class PurchaseInvoice(db.Model):
        purchase_order_id = db.Column(db.Integer, primary_key=True)
        supplier_id = db.Column(db.Integer)
        supplier_reference = db.Column(db.String(120))
        invoice_date = db.Column(db.Date)
        currency = db.Column(db.String(12))
        total_minor = db.Column(db.BigInteger)
        snapshot = db.Column(db.JSON)

    class WarehouseTransfer(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        product_id = db.Column(db.Integer)
        target_product_id = db.Column(db.Integer)
        branch_id = db.Column(db.Integer)
        quantity = db.Column(db.Integer)
        batch_number = db.Column(db.String(80))

    class Sale(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        transaction_id = db.Column(db.String(128), unique=True)
        date = db.Column(db.DateTime, default=datetime.utcnow)
        total = db.Column(db.Float, nullable=False)
        tax = db.Column(db.Float, nullable=False)
        rounding_adjustment = db.Column(db.Float, default=0.0)
        cash_received = db.Column(db.Float)
        refund_amount = db.Column(db.Float, default=0.0)
        payment_method = db.Column(db.String(20))
        payment_breakdown = db.Column(db.Text)
        receipt_snapshot = db.Column(db.Text)
        customer_id = db.Column(db.Integer)
        user_id = db.Column(db.Integer)
        branch_id = db.Column(db.Integer)
        shift_id = db.Column(db.Integer)

    class SaleItem(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        sale_id = db.Column(db.Integer, db.ForeignKey('sale.id'))
        product_id = db.Column(db.Integer)
        quantity = db.Column(db.Integer, nullable=False)
        price = db.Column(db.Float, nullable=False)
        tax = db.Column(db.Float, nullable=False)

    class Debt(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        sale_id = db.Column(db.Integer)
        branch_id = db.Column(db.Integer)
        amount = db.Column(db.Float, default=0)
        balance = db.Column(db.Float, default=0)
        status = db.Column(db.String(20), default='pending')

    class DebtPayment(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        debt_id = db.Column(db.Integer)
        branch_id = db.Column(db.Integer)
        amount = db.Column(db.Float)

    class ReturnExchange(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        workflow_id = db.Column(db.String(36), unique=True, nullable=False)
        mode = db.Column(db.String(20), nullable=False)
        original_sale_id = db.Column(db.Integer, db.ForeignKey('sale.id'), nullable=False)
        adjustment_sale_id = db.Column(db.Integer, db.ForeignKey('sale.id'))
        return_total = db.Column(db.Float, default=0.0)
        exchange_total = db.Column(db.Float, default=0.0)
        net_total = db.Column(db.Float, default=0.0)
        refund_amount = db.Column(db.Float, default=0.0)
        collected_amount = db.Column(db.Float, default=0.0)
        settlement_method = db.Column(db.String(30))
        notes = db.Column(db.String(300))
        user_id = db.Column(db.Integer)
        shift_id = db.Column(db.Integer)
        created_at = db.Column(db.DateTime, default=datetime.utcnow)

    class ReturnExchangeItem(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        return_exchange_id = db.Column(db.Integer, db.ForeignKey('return_exchange.id'), nullable=False)
        original_sale_item_id = db.Column(db.Integer)
        product_id = db.Column(db.Integer)
        movement = db.Column(db.String(20), nullable=False)
        quantity = db.Column(db.Integer, nullable=False)
        unit_price = db.Column(db.Float, nullable=False)
        tax_rate = db.Column(db.Float, default=0.0)
        line_total = db.Column(db.Float, nullable=False)
        line_tax = db.Column(db.Float, nullable=False)

    register_return_operations(db)
    rounding_cfg = {'increment': 50, 'mode': 'nearest', 'target': 'total', 'apply_to': 'all'}
    ns = {
        'Branch': Branch, 'Product': Product, 'WarehouseInventory': WarehouseInventory,
        'Supplier': Supplier, 'Customer': Customer, 'User': User,
        'PurchaseOrder': PurchaseOrder, 'PurchaseOrderItem': PurchaseOrderItem,
        'GoodsReceipt': GoodsReceipt, 'PurchaseInvoice': PurchaseInvoice,
        'WarehouseTransfer': WarehouseTransfer, 'Sale': Sale, 'SaleItem': SaleItem,
        'Debt': Debt, 'DebtPayment': DebtPayment, 'ReturnExchange': ReturnExchange,
        'ReturnExchangeItem': ReturnExchangeItem,
        'get_currency_code': lambda: 'MMK',
        'get_rounding_settings': lambda: dict(rounding_cfg),
        'accounting_access_required': lambda f: f,
        'manager_or_boss_required': lambda f: f,
        'get_current_branch_id': lambda: 1,
        'record_audit_event': lambda *a, **kw: None,
    }
    accounting = register_accounting(app, db, ns)
    db.accounting = accounting

    with app.app_context():
        db.create_all()
        branch = Branch(name='Yangon Main', is_active=True)
        db.session.add(branch)
        db.session.flush()
        user = User(username='mgr', password=generate_password_hash('Pass1234!'), role='manager', branch_id=branch.id)
        p_gain = Product(name='Bundle', branch_id=branch.id, stock=10, cost=100000.0, price=166470.0, tax_rate=5.0)
        p_loss = Product(name='Headset', branch_id=branch.id, stock=10, cost=90000.0, price=166450.0, tax_rate=5.0)
        db.session.add_all([user, p_gain, p_loss])
        db.session.commit()

        accounting.activate({
            'confirm': True,
            'stock_costs_reviewed': True,
            'opening_balances': [],
            'payables': [],
        })
        db.session.commit()

        # Sale A: Rounding GAIN (+6.50): 166,470 + 8,323.50 = 174,793.50 -> 174,800
        sale_a = Sale(
            transaction_id='sale-gain-1',
            total=174800.0,
            tax=8323.5,
            rounding_adjustment=6.5,
            cash_received=180000.0,
            refund_amount=5200.0,
            payment_method='cash',
            user_id=user.id,
            branch_id=branch.id,
        )
        db.session.add(sale_a)
        db.session.flush()
        db.session.add(SaleItem(sale_id=sale_a.id, product_id=p_gain.id, quantity=1, price=166470.0, tax=8323.5))
        p_gain.stock -= 1
        accounting.post_sale(sale_a)
        db.session.commit()

        j_a = accounting.Journal.query.filter_by(source_key=f'sale:{sale_a.id}').first()
        assert j_a is not None
        by_code_a = {l.account_code: l.amount_minor for l in j_a.lines}
        assert sum(l.amount_minor for l in j_a.lines) == 0
        assert by_code_a['CASH'] == 17480000
        assert by_code_a['SALES'] == -16647000
        assert by_code_a['TAX_PAYABLE'] == -832350
        assert by_code_a['ROUNDING'] == -650  # Credit gain of 6.50 MMK

        # Sale B: Rounding LOSS (-22.50): 166,450 + 8,322.50 = 174,772.50 -> 174,750
        sale_b = Sale(
            transaction_id='sale-loss-1',
            total=174750.0,
            tax=8322.5,
            rounding_adjustment=-22.5,
            cash_received=180000.0,
            refund_amount=5250.0,
            payment_method='cash',
            user_id=user.id,
            branch_id=branch.id,
        )
        db.session.add(sale_b)
        db.session.flush()
        item_b = SaleItem(sale_id=sale_b.id, product_id=p_loss.id, quantity=1, price=166450.0, tax=8322.5)
        db.session.add(item_b)
        p_loss.stock -= 1
        accounting.post_sale(sale_b)
        db.session.commit()

        j_b = accounting.Journal.query.filter_by(source_key=f'sale:{sale_b.id}').first()
        by_code_b = {l.account_code: l.amount_minor for l in j_b.lines}
        assert sum(l.amount_minor for l in j_b.lines) == 0
        assert by_code_b['CASH'] == 17475000
        assert by_code_b['SALES'] == -16645000
        assert by_code_b['TAX_PAYABLE'] == -832250
        assert by_code_b['ROUNDING'] == 2250  # Debit loss of 22.50 MMK

        # Exchange Sale B's Headset (174,750 paid) for Bundle (166,470 + 8,323.50 -> rounded 174,800)
        ex_res, status = process_return_exchange(
            db, ns, {
                'idempotency_key': str(uuid.uuid4()),
                'original_transaction_id': sale_b.transaction_id,
                'return_items': [{'sale_item_id': item_b.id, 'quantity': 1}],
                'exchange_items': [{'product_id': p_gain.id, 'quantity': 1, 'price': 166470}],
                'settlement_method': 'cash',
            },
            actor_id=user.id, branch_id=branch.id, role='manager',
        )
        assert status == 201, ex_res
        assert ex_res['return_total'] == 174750.0
        assert ex_res['exchange_total'] == 174800.0
        assert ex_res['collected_amount'] == 50.0
        assert ex_res['refund_amount'] == 0.0

        wf = ReturnExchange.query.filter_by(workflow_id=ex_res['workflow_id']).first()
        j_ret = accounting.Journal.query.filter_by(source_key=f'return:{wf.id}').first()
        assert j_ret is not None
        assert sum(l.amount_minor for l in j_ret.lines) == 0
        by_code_ret = {l.account_code: l.amount_minor for l in j_ret.lines}
        assert by_code_ret['CASH'] == 5000
        assert by_code_ret['ROUNDING'] == -650
        assert by_code_ret['SALES'] == -16647000


def test_ai_agent_trained_on_tax_rounding_and_tools(isolated_app):
    """Verify Loli's prompt, keyword routing, and live tax/rounding inspection tools."""
    import agent_orchestrator
    from agent_orchestrator import AgentOrchestrator, SYSTEM_PROMPT
    from ai_tools import AITools, TOOL_METADATA

    # 1. System prompt teaches full tax, rounding, coupon, delivery, and accounting calculation rules
    for phrase in (
        'Currency & Tax Rounding',
        'Final Sale Total (`total`)',
        'Tax Amount (`tax`)',
        'Nearest (Half Up)',
        'Always Round Up',
        'Always Round Down',
        'ROUNDING',
        'get_tax_and_rounding_settings',
        'get_sale_calculation_details',
    ):
        assert phrase in SYSTEM_PROMPT

    assert 'get_tax_and_rounding_settings' in TOOL_METADATA
    assert 'get_sale_calculation_details' in TOOL_METADATA
    assert TOOL_METADATA['get_tax_and_rounding_settings']['mutates'] is False
    assert TOOL_METADATA['get_sale_calculation_details']['mutates'] is False

    # 2. Keyword routing exposes tax/rounding tools for English and Burmese queries
    agent_orchestrator.reset_orchestrator()
    orch = AgentOrchestrator(None, {})
    orch.set_request_context({'branch_id': isolated_app['branch_id'], 'user_id': isolated_app['manager_id'], 'role': 'manager'})
    for query in (
        'How does tax rounding work in our store?',
        'Explain the tax calculation for sale TXN12345',
        'အခွန် ဘယ်လို တွက်ချက်လဲ',
    ):
        names = {s['function']['name'] for s in orch._filter_tools_for_query(query)}
        assert 'get_tax_and_rounding_settings' in names, query
        assert 'get_sale_calculation_details' in names, query

    # 3. Live tools read store rounding settings, sale calculation history, and sales summary tax/rounding totals
    mod = isolated_app['mod']
    client = isolated_app['app'].test_client()
    _login_session(client, isolated_app['manager_id'], isolated_app['manager_username'], 'manager', isolated_app['branch_id'])
    assert client.put('/api/settings', json={
        'branch_id': isolated_app['branch_id'],
        'rounding': {'increment': 50, 'mode': 'nearest', 'target': 'total', 'apply_to': 'all'},
    }).status_code == 200

    sale_resp = client.post('/api/sales', json={
        'items': [{'product_id': isolated_app['p1_id'], 'price': 166470, 'quantity': 1, 'tax_rate': 5}],
        'payment_method': 'cash',
        'cash_received': 180000,
    })
    assert sale_resp.status_code == 201
    tx_id = sale_resp.get_json()['transaction_id']

    tools = AITools(isolated_app['db'], mod.AI_MODELS)
    tools.set_context({'branch_id': isolated_app['branch_id'], 'user_id': isolated_app['manager_id'], 'role': 'manager'})

    settings_res = tools.get_tax_and_rounding_settings()
    assert settings_res['currency_code'] == 'MMK'
    assert settings_res['rounding']['enabled'] is True
    assert settings_res['rounding']['increment'] == 50
    assert settings_res['rounding']['target'] == 'total'
    assert '174,800' in settings_res['worked_example']['total']

    # Works with last-8-char receipt suffix too
    calc_res = tools.get_sale_calculation_details(tx_id[-8:])
    assert calc_res['transaction_id'] == tx_id
    assert '174,800' in calc_res['total']
    assert '8,323.50' in calc_res['tax']
    assert calc_res['rounding_details'] is not None
    assert calc_res['rounding_details']['applied'] is True
    assert calc_res['rounding_details']['increment'] == 50
    assert '174,793.50' in calc_res['rounding_details']['unrounded_total']

    summary_res = tools.get_sales_summary(days=30)
    assert 'total_tax' in summary_res
    assert 'total_rounding_adjustment' in summary_res
    assert summary_res['total_tax'] == '8,323.50'
    assert summary_res['total_rounding_adjustment'] == '6.50'
