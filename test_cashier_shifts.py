"""Tests for cashier shifts, cash drawer reconciliation, and login/logout audit logs."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

import pytest
from werkzeug.security import generate_password_hash


CHILD = os.environ.get('POS_SHIFT_TEST_CHILD') == '1'


@pytest.mark.skipif(CHILD, reason='Parent launcher only')
def test_isolated_cashier_shifts_and_auth_logs():
    with tempfile.TemporaryDirectory(prefix='pos-shifts-') as directory:
        env = dict(os.environ, POS_SHIFT_TEST_CHILD='1', POS_SHIFT_INSTANCE=directory)
        result = subprocess.run(
            [sys.executable, '-m', 'pytest', str(Path(__file__).resolve()), '-q', '--tb=short'],
            env=env, capture_output=True, text=True, timeout=300,
            cwd=Path(__file__).resolve().parent,
        )
    assert result.returncode == 0, result.stdout + '\n' + result.stderr


@pytest.fixture(scope='module')
def backend():
    if not CHILD:
        pytest.skip('Runs in disposable subprocess')
    from flask import Flask
    original = Flask.__init__

    def isolated_init(self, *args, **kwargs):
        kwargs['instance_path'] = os.environ['POS_SHIFT_INSTANCE']
        original(self, *args, **kwargs)

    with patch.object(Flask, '__init__', isolated_init):
        import app as module

    module.app.config.update(TESTING=True)
    with module.app.app_context():
        assert str(module.db.engine.url.database).startswith(os.environ['POS_SHIFT_INSTANCE'])
        from sqlalchemy import event, text

        @event.listens_for(module.db.engine, 'connect')
        def disposable_fast_writes(connection, record):
            connection.execute('PRAGMA synchronous=OFF')

        module.db.session.execute(text('PRAGMA synchronous=OFF'))
        module.db.session.rollback()
    yield module
    with module.app.app_context():
        module.db.session.remove()
        module.db.engine.dispose()


@pytest.fixture
def world(backend):
    m = backend
    with m.app.app_context():
        m.db.session.remove()
        protected = set(m.accounting.protected_tables)
        for table in reversed(m.db.metadata.sorted_tables):
            if table.name in protected:
                continue
            m.db.session.execute(table.delete())
        m.db.session.commit()

        main_branch = m.Branch(name='Main Branch', code='MAIN', is_default=True, is_active=True)
        other_branch = m.Branch(name='Other Branch', code='OTHER', is_active=True)
        m.db.session.add_all([main_branch, other_branch])
        m.db.session.flush()

        pw = generate_password_hash('secret123')
        cashier1 = m.User(username='cashier_one', password=pw, role='cashier', branch_id=main_branch.id)
        cashier2 = m.User(username='cashier_two', password=pw, role='cashier', branch_id=main_branch.id)
        manager = m.User(username='branch_mgr', password=pw, role='manager', branch_id=main_branch.id)
        boss = m.User(username='shop_boss', password=pw, role='boss', branch_id=main_branch.id)
        acct = m.User(username='acct_user', password=pw, role='accounting', branch_id=main_branch.id)
        m.db.session.add_all([cashier1, cashier2, manager, boss, acct])
        m.db.session.flush()

        p1 = m.Product(name='Coffee', barcode='COF-001', price=100.0, cost=50.0, stock=50, tax_rate=0, branch_id=main_branch.id)
        p2 = m.Product(name='Tea', barcode='TEA-001', price=40.0, cost=20.0, stock=50, tax_rate=0, branch_id=main_branch.id)
        m.db.session.add_all([p1, p2])
        m.db.session.commit()

        yield {
            'm': m,
            'branches': [main_branch, other_branch],
            'users': {
                'cashier1': cashier1,
                'cashier2': cashier2,
                'manager': manager,
                'boss': boss,
                'accounting': acct,
            },
            'products': [p1, p2],
        }
        m.db.session.rollback()
        m.db.session.remove()


def _client_as(world, user_key, branch_index=0):
    m = world['m']
    user = world['users'][user_key]
    branch = world['branches'][branch_index]
    client = m.app.test_client()
    with client.session_transaction() as sess:
        sess['user_id'] = user.id
        sess['username'] = user.username
        sess['role'] = user.role
        sess['branch_id'] = branch.id
    return client


def test_cashier_shift_full_lifecycle_with_sales_split_returns_and_reconciliation(world):
    c1 = _client_as(world, 'cashier1')
    p1, p2 = world['products']

    # Initially no open shift
    cur = c1.get('/api/shifts/current')
    assert cur.status_code == 200
    assert cur.get_json()['shift'] is None

    # Invalid negative opening cash rejected
    bad = c1.post('/api/shifts/open', json={'opening_cash': -10})
    assert bad.status_code == 400

    # Open shift with 500.00 float (blind for cashier while open)
    opened = c1.post('/api/shifts/open', json={'opening_cash': 500, 'opening_notes': 'Morning drawer'})
    assert opened.status_code == 201, opened.get_data(as_text=True)
    shift = opened.get_json()['shift']
    shift_id = shift['id']
    assert shift['status'] == 'open'
    assert shift['opening_cash'] == 500.0
    assert shift['report_unlocked'] is False
    assert shift['expected_cash'] is None
    assert shift['total_sales'] is None
    assert shift['shift_number'].startswith('SHF-')

    # Second concurrent open shift blocked with 409
    dup = c1.post('/api/shifts/open', json={'opening_cash': 100})
    assert dup.status_code == 409
    assert dup.get_json()['code'] == 'shift_already_open'

    # Sale 1: Cash sale of 200 (2 x Coffee @ 100)
    s1 = c1.post('/api/sales', json={
        'transaction_id': 'SHF-SALE-1',
        'items': [{'product_id': p1.id, 'quantity': 2, 'price': 100}],
        'payment_method': 'cash',
        'cash_received': 250,
    })
    assert s1.status_code == 201, s1.get_data(as_text=True)
    assert s1.get_json()['shift_id'] == shift_id
    assert s1.get_json()['shift_number'] == shift['shift_number']

    # Sale 2: Split payment (100 total: 60 cash + 40 mobile_payment)
    s2 = c1.post('/api/sales', json={
        'transaction_id': 'SHF-SALE-2',
        'items': [{'product_id': p1.id, 'quantity': 1, 'price': 100}],
        'payment_method': 'split_payment',
        'payment_breakdown': {'cash': 60, 'mobile_payment': 40},
        'cash_received': 60,
    })
    assert s2.status_code == 201, s2.get_data(as_text=True)

    # Sale 3: Card sale (40 total)
    s3 = c1.post('/api/sales', json={
        'transaction_id': 'SHF-SALE-3',
        'items': [{'product_id': p2.id, 'quantity': 1, 'price': 40}],
        'payment_method': 'credit_card',
    })
    assert s3.status_code == 201, s3.get_data(as_text=True)

    # Return 1 item from Sale 1 (100 cash refund)
    with world['m'].app.app_context():
        sale1_obj = world['m'].Sale.query.filter_by(transaction_id='SHF-SALE-1').one()
        sale1_item = world['m'].SaleItem.query.filter_by(sale_id=sale1_obj.id).first()
        sale1_item_id = sale1_item.id

    ret = c1.post('/api/returns_exchanges', json={
        'original_transaction_id': 'SHF-SALE-1',
        'return_items': [{'sale_item_id': sale1_item_id, 'quantity': 1}],
        'settlement_method': 'cash',
    })
    assert ret.status_code == 201, ret.get_data(as_text=True)

    # While open, cashier MUST NOT see sales totals or expected cash on ANY shift endpoint (blind closeout)
    for blind_resp in (
        c1.get('/api/shifts/current'),
        c1.get(f'/api/shifts/{shift_id}'),
    ):
        assert blind_resp.status_code == 200
        blind_shift = blind_resp.get_json()['shift']
        assert blind_shift['report_unlocked'] is False
        assert blind_shift['expected_cash'] is None
        assert blind_shift['total_sales'] is None
        assert blind_shift['cash_sales_total'] is None
        assert blind_shift['payment_breakdown'] is None
        assert 'sales' not in blind_shift

    today_locked = c1.get('/api/shifts/today-report')
    assert today_locked.status_code == 200
    locked_body = today_locked.get_json()
    assert locked_body['report_hidden'] is True
    assert locked_body['active_shift']['id'] == shift_id
    assert locked_body['active_shift']['report_unlocked'] is False
    assert locked_body['active_shift']['expected_cash'] is None
    assert locked_body['active_shift']['total_sales'] is None

    # Cashier cannot save a gap review note before submitting counted physical cash
    premature_note = c1.put(f'/api/shifts/{shift_id}/note', json={'closing_notes': 'Too early'})
    assert premature_note.status_code == 409

    # Manager CAN still see live expected cash and sales while the cashier's shift is open:
    # Opening: 500
    # Cash sales: 200 (Sale 1) + 60 (Sale 2 split) = 260
    # Non-cash sales: 40 (Sale 2 mobile) + 40 (Sale 3 card) = 80
    # Total sales: 340 across 3 sales
    # Cash refunds: 100
    # Expected drawer cash: 500 + 260 - 100 = 660
    mgr = _client_as(world, 'manager')
    live = mgr.get(f'/api/shifts/{shift_id}')
    assert live.status_code == 200
    detail = live.get_json()['shift']
    assert detail['report_unlocked'] is True
    assert detail['sales_count'] == 3
    assert detail['returns_count'] == 1
    assert detail['total_sales'] == 340.0
    assert detail['cash_sales_total'] == 260.0
    assert detail['cash_received_total'] == 310.0  # 250 on Sale 1 + 60 on Sale 2 split
    assert detail['change_given_total'] == 50.0  # 250 - 200 change on Sale 1
    assert detail['non_cash_sales_total'] == 80.0
    assert detail['cash_refunds_total'] == 100.0
    assert detail['expected_cash'] == 660.0
    assert detail['payment_breakdown']['cash'] == 260.0
    assert detail['payment_breakdown']['mobile_payment'] == 40.0
    assert detail['payment_breakdown']['credit_card'] == 40.0
    assert len(detail['sales']) == 3
    assert len(detail['returns']) == 1

    # Closing requires closing_cash
    missing_cash = c1.post(f'/api/shifts/{shift_id}/close', json={})
    assert missing_cash.status_code == 400

    # Cashier submits blind physical cash count (655) -> closes shift and UNLOCKS full report
    closed = c1.post(f'/api/shifts/{shift_id}/close', json={'closing_cash': 655})
    assert closed.status_code == 200, closed.get_data(as_text=True)
    closed_shift = closed.get_json()['shift']
    assert closed_shift['status'] == 'closed'
    assert closed_shift['report_unlocked'] is True
    assert closed_shift['total_sales'] == 340.0
    assert closed_shift['expected_cash'] == 660.0
    assert closed_shift['closing_cash'] == 655.0
    assert closed_shift['cash_variance'] == -5.0
    assert closed_shift['has_gap'] is True
    assert closed_shift['closed_by_username'] == 'cashier_one'
    assert len(closed_shift['sales']) == 3

    # Today's report is now unlocked for the cashier
    today_unlocked = c1.get('/api/shifts/today-report')
    assert today_unlocked.status_code == 200
    unlocked_body = today_unlocked.get_json()
    assert unlocked_body['report_hidden'] is False
    assert unlocked_body['active_shift'] is None
    assert len(unlocked_body['closed_shifts_today']) == 1
    assert unlocked_body['latest_closed_shift']['total_sales'] == 340.0
    assert unlocked_body['latest_closed_shift']['cash_variance'] == -5.0

    # Cashier sees the -5.00 gap and writes a note for management review
    c2 = _client_as(world, 'cashier2')
    assert c2.put(f'/api/shifts/{shift_id}/note', json={'closing_notes': 'Hijack'}).status_code == 404

    note_resp = c1.put(f'/api/shifts/{shift_id}/note', json={'closing_notes': '5.00 coin shortage on register'})
    assert note_resp.status_code == 200
    assert note_resp.get_json()['shift']['closing_notes'] == '5.00 coin shortage on register'

    # Manager sees the cashier's gap note and cash refunds in shift list & details
    mgr_list_closed = mgr.get('/api/shifts?status=closed').get_json()['items']
    assert any(item['id'] == shift_id and item['cash_refunds_total'] == 100.0 for item in mgr_list_closed)
    mgr_review = mgr.get(f'/api/shifts/{shift_id}').get_json()['shift']
    assert mgr_review['closing_notes'] == '5.00 coin shortage on register'
    assert mgr_review['has_gap'] is True
    assert mgr_review['cash_refunds_total'] == 100.0

    # Closing again returns 409
    again = c1.post(f'/api/shifts/{shift_id}/close', json={'closing_cash': 660})
    assert again.status_code == 409

    # Current shift is now None and cashier can open a fresh shift
    assert c1.get('/api/shifts/current').get_json()['shift'] is None
    second = c1.post('/api/shifts/open', json={'opening_cash': 200})
    assert second.status_code == 201


def test_shift_role_permissions_isolation_and_manager_override_close(world):
    c1 = _client_as(world, 'cashier1')
    c2 = _client_as(world, 'cashier2')
    mgr = _client_as(world, 'manager')
    acct = _client_as(world, 'accounting')

    # Accounting cannot access shifts or shift report
    assert acct.get('/api/shifts').status_code == 403
    assert acct.get('/api/shifts/current').status_code == 403
    assert acct.get('/api/shifts/today-report').status_code == 403
    assert acct.post('/api/shifts/open', json={'opening_cash': 0}).status_code == 403

    # Cashier 1 opens a shift
    s1 = c1.post('/api/shifts/open', json={'opening_cash': 100}).get_json()['shift']
    # Cashier 2 cannot view or close Cashier 1's shift, nor see it in list
    assert c2.get(f'/api/shifts/{s1["id"]}').status_code == 404
    assert c2.post(f'/api/shifts/{s1["id"]}/close', json={'closing_cash': 100}).status_code == 404
    c2_list = c2.get('/api/shifts').get_json()
    assert c2_list['total'] == 0

    # Cashier 1 cannot query foreign branch or inverted date range
    other_branch_id = world['branches'][1].id
    assert c1.get(f'/api/shifts?branch_id={other_branch_id}').status_code == 403
    assert c1.get('/api/shifts?start=2026-12-10&end=2026-12-01').status_code == 400

    # Manager sees Cashier 1's open shift and can override-close it
    mgr_list = mgr.get('/api/shifts?status=open').get_json()
    assert mgr_list['total'] == 1
    assert mgr_list['items'][0]['id'] == s1['id']
    assert mgr_list['summary']['open_count'] == 1

    mgr_close = mgr.post(f'/api/shifts/{s1["id"]}/close', json={'closing_cash': 100, 'closing_notes': 'Manager closed'})
    assert mgr_close.status_code == 200
    closed_shift = mgr_close.get_json()['shift']
    assert closed_shift['status'] == 'closed'
    assert closed_shift['closed_by_username'] == 'branch_mgr'
    assert closed_shift['cash_variance'] == 0.0


def test_login_and_logout_recorded_in_audit_logs_and_export(world):
    m = world['m']
    client = m.app.test_client()

    # Cashier logs in via POST /login
    login_resp = client.post('/login', data={'username': 'cashier_one', 'password': 'secret123'})
    assert login_resp.status_code == 302

    # Cashier opens a shift, then logs out via GET /logout
    open_resp = client.post('/api/shifts/open', json={'opening_cash': 50})
    assert open_resp.status_code == 201
    shift_number = open_resp.get_json()['shift']['shift_number']

    logout_resp = client.get('/logout')
    assert logout_resp.status_code == 302

    # Visiting /logout again while unauthenticated must NOT create a spurious logout log
    anon_logout = client.get('/logout')
    assert anon_logout.status_code == 302

    # Manager checks /api/logs for login and logout events
    mgr = _client_as(world, 'manager')

    login_logs = mgr.get('/api/logs?category=Authentication&action=login&actor=cashier_one')
    assert login_logs.status_code == 200
    login_payload = login_logs.get_json()
    assert 'Authentication' in login_payload['categories']
    assert 'Shifts' in login_payload['categories']
    assert len(login_payload['items']) == 1
    login_item = login_payload['items'][0]
    assert login_item['actor_username'] == 'cashier_one'
    assert login_item['actor_role'] == 'cashier'
    assert login_item['action'] == 'login'
    assert 'cashier_one' in login_item['summary']
    assert 'logged in' in login_item['summary'].lower()

    logout_logs = mgr.get('/api/logs?category=Authentication&action=logout&actor=cashier_one')
    assert logout_logs.status_code == 200
    logout_items = logout_logs.get_json()['items']
    assert len(logout_items) == 1
    logout_item = logout_items[0]
    assert logout_item['actor_username'] == 'cashier_one'
    assert logout_item['actor_role'] == 'cashier'
    assert logout_item['action'] == 'logout'
    assert 'cashier_one' in logout_item['summary']
    assert 'logged out' in logout_item['summary'].lower()
    assert logout_item['changes']['active_shift_number'] == shift_number

    # Shift creation is also recorded under Shifts category
    shift_logs = mgr.get('/api/logs?category=Shifts')
    assert shift_logs.status_code == 200
    assert any(item['entity_label'] == shift_number for item in shift_logs.get_json()['items'])

    # TXT export includes both login and logout events
    txt = mgr.get('/api/logs/export.txt?category=Authentication')
    assert txt.status_code == 200
    body = txt.get_data(as_text=True)
    assert 'LOGIN · Authentication' in body
    assert 'LOGOUT · Authentication' in body
    assert 'cashier_one' in body


def test_backfill_links_unlinked_sales_and_returns_from_shift_window(world):
    from datetime import datetime, timedelta
    import pytz

    m = world['m']
    c1 = _client_as(world, 'cashier1')
    mgr = _client_as(world, 'manager')

    opened = c1.post('/api/shifts/open', json={'opening_cash': 100})
    assert opened.status_code == 201
    shift_id = opened.get_json()['shift']['id']

    with m.app.app_context():
        shift = m.db.session.get(m.CashierShift, shift_id)
        # Simulate an unlinked sale and an unlinked cash return created during the shift window
        yangon_now = datetime.now(pytz.timezone('Asia/Yangon')).replace(tzinfo=None) + timedelta(seconds=2)
        unlinked_sale = m.Sale(
            transaction_id='BACKFILL-SALE-1',
            date=yangon_now,
            total=500.0,
            tax=0.0,
            payment_method='cash',
            cash_received=500.0,
            user_id=world['users']['cashier1'].id,
            branch_id=world['branches'][0].id,
            shift_id=None,
        )
        m.db.session.add(unlinked_sale)
        m.db.session.flush()
        unlinked_return = m.ReturnExchange(
            workflow_id='BACKFILL-RET-1',
            mode='return',
            original_sale_id=unlinked_sale.id,
            return_total=150.0,
            exchange_total=0.0,
            net_total=-150.0,
            refund_amount=150.0,
            collected_amount=0.0,
            settlement_method='cash',
            user_id=world['users']['manager'].id,
            shift_id=None,
            created_at=shift.opened_at + timedelta(seconds=5),
        )
        m.db.session.add(unlinked_return)
        m.db.session.commit()

        stats = m.shift_operations.backfill_unlinked_shift_records(m.db, m._shift_models())
        assert stats['sales_linked'] == 1
        assert stats['returns_linked'] == 1

    # Manager now sees both the backfilled sale and cash refund reflected on the shift
    detail = mgr.get(f'/api/shifts/{shift_id}').get_json()['shift']
    assert detail['total_sales'] == 500.0
    assert detail['cash_refunds_total'] == 150.0
    assert detail['expected_cash'] == 450.0  # 100 opening + 500 cash sale - 150 cash refund


def test_cash_sale_change_fallback_when_refund_amount_is_zero(world):
    """Even if a cash sale only stored cash_received > total (refund_amount=0), change is reported."""
    from datetime import datetime, timedelta
    import pytz

    m = world['m']
    mgr = _client_as(world, 'manager')
    opened = mgr.post('/api/shifts/open', json={'opening_cash': 100})
    assert opened.status_code == 201
    shift_id = opened.get_json()['shift']['id']

    with m.app.app_context():
        yangon_now = datetime.now(pytz.timezone('Asia/Yangon')).replace(tzinfo=None) + timedelta(seconds=1)
        sale = m.Sale(
            transaction_id='CHANGE-FALLBACK-1',
            date=yangon_now,
            total=350.0,
            tax=0.0,
            payment_method='cash',
            cash_received=500.0,
            refund_amount=0.0,
            user_id=world['users']['manager'].id,
            branch_id=world['branches'][0].id,
            shift_id=shift_id,
        )
        m.db.session.add(sale)
        m.db.session.commit()

    detail = mgr.get(f'/api/shifts/{shift_id}').get_json()['shift']
    assert detail['cash_received_total'] == 500.0
    assert detail['change_given_total'] == 150.0
    assert detail['sales'][0]['change_given'] == 150.0

    current = mgr.get('/api/shifts/current').get_json()['shift']
    assert current['change_given_total'] == 150.0

    listing = mgr.get('/api/shifts').get_json()['items']
    assert any(item['id'] == shift_id and item['change_given_total'] == 150.0 for item in listing)


def test_dashboard_template_renders_shifts_and_auth_log_filters():
    from jinja2 import Environment, FileSystemLoader
    source = (Path(__file__).parent / 'templates' / 'dashboard.html').read_text(encoding='utf-8')
    env = Environment(loader=FileSystemLoader(Path(__file__).parent / 'templates'))

    def render(role):
        return env.from_string(source).render(
            session={'role': role, 'username': 'Operator', 'user_id': 1},
            pos_name='Parrot POS', currency_code='MMK', currency_suffix='MMK',
        )

    cashier_html = render('cashier')
    cashier_sidebar = cashier_html.split('<!-- Main Content -->', 1)[0]
    assert 'id="pos-shift-bar"' in cashier_html
    assert 'id="shifts-section"' in cashier_html
    assert 'id="cashier_report-section"' in cashier_html
    assert 'onclick="showSection(\'cashier_report\')"' in cashier_sidebar
    assert 'onclick="showSection(\'shifts\')"' in cashier_sidebar
    assert 'id="openShiftModal"' in cashier_html
    assert 'id="closeShiftModal"' in cashier_html
    assert 'id="close-shift-change-given"' in cashier_html
    assert 'id="close-shift-cash-received"' in cashier_html
    assert 'POS Change Given' in cashier_html

    manager_html = render('manager')
    manager_sidebar = manager_html.split('<!-- Main Content -->', 1)[0]
    assert 'id="shifts-section"' in manager_html
    assert 'id="cashier_report-section"' not in manager_html
    assert 'onclick="showSection(\'cashier_report\')"' not in manager_sidebar
    assert '<option value="login">Logged in</option>' in manager_html
    assert '<option value="logout">Logged out</option>' in manager_html

    accounting_html = render('accounting')
    accounting_sidebar = accounting_html.split('<!-- Main Content -->', 1)[0]
    assert 'id="shifts-section"' not in accounting_html
    assert 'id="cashier_report-section"' not in accounting_html
    assert 'id="pos-shift-bar"' not in accounting_html
    assert 'onclick="showSection(\'shifts\')"' not in accounting_sidebar
    assert 'onclick="showSection(\'cashier_report\')"' not in accounting_sidebar
