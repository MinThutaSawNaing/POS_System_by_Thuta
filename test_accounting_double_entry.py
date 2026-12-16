"""Tests for the Accounting voucher Double Entry inspection endpoint."""

import uuid

from test_accounting import build_app


def _login(app, fixture, role='manager'):
    client = app.test_client()
    user = fixture['user'] if role == 'manager' else fixture.get(role, fixture['user'])
    with client.session_transaction() as sess:
        sess.update(
            user_id=user.id,
            username=user.username,
            role=role,
            branch_id=fixture['branch'].id,
        )
    return client


def _activate(client, branch_id):
    resp = client.post('/api/accounting/setup', json={
        'key': str(uuid.uuid4()),
        'confirm': True,
        'stock_costs_reviewed': True,
        'opening_balances': [
            {'branch_id': None, 'account_code': 'CASH', 'debit': '5000000.00', 'credit': '0.00'},
            {'branch_id': branch_id, 'account_code': 'CASH', 'debit': '1000000.00', 'credit': '0.00'},
        ],
        'payables': [],
    })
    assert resp.status_code == 200, resp.get_data(as_text=True)


def test_double_entry_for_all_voucher_types_and_reversals():
    app, db, models, service, fixture = build_app()
    client = _login(app, fixture)
    today = service.today().isoformat()

    # Before activation -> 409
    pre = client.get('/api/accounting/double-entry', query_string={'voucher_type': 'journal', 'voucher_id': 1})
    assert pre.status_code == 409

    _activate(client, fixture['branch'].id)

    with app.app_context():
        central = service.location(None)
        shop = service.location(fixture['branch'].id)
        central_id, shop_id = central.id, shop.id

    # 1. Expense voucher
    exp_resp = client.post('/api/accounting/expenses', json={
        'key': str(uuid.uuid4()),
        'date': today,
        'location_id': shop_id,
        'account_code': 'RENT',
        'amount': '25000.00',
        'paid_from': 'CASH',
        'payee': 'Downtown Landlord',
        'description': 'April shop rent',
    })
    assert exp_resp.status_code == 200, exp_resp.get_data(as_text=True)
    exp_id = exp_resp.get_json()['journal']['id']

    exp_de = client.get('/api/accounting/double-entry', query_string={'voucher_type': 'expense', 'voucher_id': exp_id})
    assert exp_de.status_code == 200, exp_de.get_data(as_text=True)
    data = exp_de.get_json()
    assert data['success'] is True
    assert data['balanced'] is True
    assert data['total_debit'] == '25000.00'
    assert data['total_credit'] == '25000.00'
    assert data['voucher']['type'] == 'expense'
    assert len(data['entries']) == 1
    lines = data['entries'][0]['lines']
    assert {(l['account_code'], l['account_name'], l['side'], l['debit'], l['credit']) for l in lines} == {
        ('RENT', 'Rent', 'debit', '25000.00', '0.00'),
        ('CASH', 'Cash', 'credit', '0.00', '25000.00'),
    }

    # 2. Manual journal + reversal linkage
    j_resp = client.post('/api/accounting/journals', json={
        'key': str(uuid.uuid4()),
        'date': today,
        'memo': 'Bank deposit from till',
        'lines': [
            {'location_id': shop_id, 'account_code': 'BANK', 'debit': '12000.00', 'credit': '0.00'},
            {'location_id': shop_id, 'account_code': 'CASH', 'debit': '0.00', 'credit': '12000.00'},
        ],
    })
    assert j_resp.status_code == 200
    j_id = j_resp.get_json()['journal']['id']

    rev_resp = client.post(f'/api/accounting/journals/{j_id}/reverse', json={
        'key': str(uuid.uuid4()),
        'date': today,
    })
    assert rev_resp.status_code == 200
    rev_id = rev_resp.get_json()['journal']['id']

    j_de = client.get('/api/accounting/double-entry', query_string={'voucher_type': 'journal', 'voucher_id': j_id}).get_json()
    assert j_de['entries'][0]['reversed_by'] == rev_id
    assert j_de['entries'][0]['ref'].startswith('JV-')
    rev_de = client.get('/api/accounting/double-entry', query_string={'voucher_type': 'journal', 'voucher_id': rev_id}).get_json()
    assert rev_de['entries'][0]['reversal_of'] == j_id
    assert rev_de['entries'][0]['ref'].startswith('RV-')

    # 3. Supplier bill + Supplier payment (Payable voucher — matches ERP payment scenario)
    bill_resp = client.post('/api/accounting/payables', json={
        'key': str(uuid.uuid4()),
        'date': today,
        'supplier_id': fixture['supplier'].id,
        'reference': 'ACV-11225',
        'amount': '987000.00',
        'expense_account': 'GENERAL_EXPENSE',
    })
    assert bill_resp.status_code == 200, bill_resp.get_data(as_text=True)
    payable_id = bill_resp.get_json()['payable']['id']

    pay_resp = client.post(f'/api/accounting/payables/{payable_id}/pay', json={
        'key': str(uuid.uuid4()),
        'date': today,
        'amount': '987000.00',
        'paid_from': 'CASH',
    })
    assert pay_resp.status_code == 200, pay_resp.get_data(as_text=True)

    pay_de = client.get('/api/accounting/double-entry', query_string={'voucher_type': 'payable', 'voucher_id': payable_id})
    assert pay_de.status_code == 200
    pdata = pay_de.get_json()
    assert pdata['balanced'] is True
    assert pdata['voucher']['ref'] == 'ACV-11225'
    assert [e['source_type'] for e in pdata['entries']] == ['supplier-bill', 'supplier-payment']
    payment_entry = pdata['entries'][1]
    assert payment_entry['ref'].startswith('PV-')
    assert payment_entry['total_debit'] == '987000.00'
    assert payment_entry['total_credit'] == '987000.00'
    assert {(l['account_code'], l['account_name'], l['debit'], l['credit'], l['matched']) for l in payment_entry['lines']} == {
        ('AP', 'Accounts payable', '987000.00', '0.00', True),
        ('CASH', 'Cash', '0.00', '987000.00', True),
    }

    # 4. Fixed Asset lifecycle: acquisition -> depreciation -> disposal
    asset_resp = client.post('/api/accounting/assets', json={
        'key': str(uuid.uuid4()),
        'date': today,
        'location_id': shop_id,
        'name': 'Receipt Printer',
        'category': 'Equipment',
        'cost': '50000.00',
        'salvage_value': '5000.00',
        'life_months': 36,
        'paid_from': 'BANK',
    })
    assert asset_resp.status_code == 200
    asset_id = asset_resp.get_json()['asset']['id']

    dep_resp = client.post(f'/api/accounting/assets/{asset_id}/depreciate', json={
        'key': str(uuid.uuid4()),
        'date': today,
        'amount': '10000.00',
    })
    assert dep_resp.status_code == 200

    disp_resp = client.post(f'/api/accounting/assets/{asset_id}/dispose', json={
        'key': str(uuid.uuid4()),
        'date': today,
        'proceeds': '35000.00',
        'paid_to': 'CASH',
    })
    assert disp_resp.status_code == 200

    asset_de = client.get('/api/accounting/double-entry', query_string={'voucher_type': 'asset', 'voucher_id': asset_id}).get_json()
    assert asset_de['balanced'] is True
    assert [e['source_type'] for e in asset_de['entries']] == ['asset-acquisition', 'asset-depreciation', 'asset-disposal']

    # 5. Credit sale (Invoice + Receivable) + Customer Collection
    with app.app_context():
        sale = models['Sale'](
            transaction_id='TXN-DE-001',
            branch_id=fixture['branch'].id,
            customer_id=fixture['customer'].id,
            total=100.0,
            tax=0.0,
            payment_method='debt',
        )
        db.session.add(sale)
        db.session.flush()
        product = db.session.get(models['Product'], fixture['product'].id)
        product.stock -= 1
        db.session.add(models['SaleItem'](
            sale_id=sale.id,
            product_id=product.id,
            quantity=1,
            price=100.0,
            tax=0.0,
        ))
        debt = models['Debt'](
            customer_id=fixture['customer'].id,
            sale_id=sale.id,
            branch_id=fixture['branch'].id,
            amount=100.0,
            balance=100.0,
            date=service.today(),
            status='pending',
        )
        db.session.add(debt)
        db.session.flush()
        service.post_sale(sale)
        doc = service.Document.query.filter_by(source_key=f'sale:{sale.id}').first()
        assert doc is not None
        doc_id, debt_id = doc.id, debt.id
        db.session.commit()

    col_resp = client.post(f'/api/accounting/receivables/{debt_id}/pay', json={
        'key': str(uuid.uuid4()),
        'date': today,
        'amount': '40.00',
        'paid_to': 'CASH',
    })
    assert col_resp.status_code == 200, col_resp.get_data(as_text=True)

    inv_de = client.get('/api/accounting/double-entry', query_string={'voucher_type': 'invoice', 'voucher_id': doc_id}).get_json()
    assert inv_de['balanced'] is True
    assert inv_de['voucher']['ref'].startswith('SI-')
    assert len(inv_de['entries']) == 1
    assert inv_de['entries'][0]['ref'] == inv_de['voucher']['ref']
    inv_codes = {l['account_code'] for l in inv_de['entries'][0]['lines']}
    assert {'AR', 'SALES', 'COGS', 'INVENTORY'} <= inv_codes

    rec_de = client.get('/api/accounting/double-entry', query_string={'voucher_type': 'receivable', 'voucher_id': debt_id}).get_json()
    assert rec_de['balanced'] is True
    assert [e['source_type'] for e in rec_de['entries']] == ['sale', 'collection']
    assert rec_de['entries'][1]['ref'].startswith('OR-')
    assert {(l['account_code'], l['side'], l['debit'], l['credit']) for l in rec_de['entries'][1]['lines']} == {
        ('CASH', 'debit', '40.00', '0.00'),
        ('AR', 'credit', '0.00', '40.00'),
    }


def test_double_entry_paginates_large_journal_and_validates_inputs():
    app, db, models, service, fixture = build_app()
    client = _login(app, fixture)
    _activate(client, fixture['branch'].id)

    with app.app_context():
        central = service.location(None)
        today = service.today()
        lines = []
        for _ in range(150):
            lines.append({'location_id': central.id, 'account_code': 'RENT', 'amount_minor': 100})
            lines.append({'location_id': central.id, 'account_code': 'CASH', 'amount_minor': -100})
        big = service.post('big-de-journal', 'manual', today, '300-line manual journal', lines)
        big_id = big.id
        db.session.commit()

    seen_ids = []
    cursor = None
    pages = 0
    while True:
        params = {'voucher_type': 'journal', 'voucher_id': big_id}
        if cursor:
            params['cursor'] = cursor
        resp = client.get('/api/accounting/double-entry', query_string=params)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        body = resp.get_json()
        entry = body['entries'][0]
        # Full journal totals are always exact across all 300 lines even on page 1.
        assert entry['total_debit'] == '150.00'
        assert entry['total_credit'] == '150.00'
        assert entry['line_count'] == 300
        assert entry['balanced'] is True
        page_ids = [line['id'] for line in entry['lines']]
        assert not (set(page_ids) & set(seen_ids))
        seen_ids.extend(page_ids)
        pages += 1
        if not entry['has_more_lines']:
            assert entry['next_line_cursor'] is None
            break
        cursor = entry['next_line_cursor']
        assert cursor

    assert pages == 3
    assert len(seen_ids) == 300

    # Validation & 404 checks
    assert client.get('/api/accounting/double-entry', query_string={'voucher_type': 'unknown', 'voucher_id': 1}).status_code == 400
    assert client.get('/api/accounting/double-entry', query_string={'voucher_type': 'journal', 'voucher_id': 'abc'}).status_code == 400
    assert client.get('/api/accounting/double-entry', query_string={'voucher_type': 'journal', 'voucher_id': 999999}).status_code == 404
    assert client.get('/api/accounting/double-entry', query_string={'voucher_type': 'journal', 'voucher_id': big_id, 'cursor': 'bad.cursor'}).status_code == 400
    assert client.get('/api/accounting/double-entry', query_string={'voucher_type': 'journal', 'voucher_id': big_id, 'extra': '1'}).status_code == 400


def test_double_entry_enforces_roles_handles_zero_amount_and_stays_bounded():
    from test_accounting_scalability import assert_bounded_queries, capture_sql

    app, db, models, service, fixture = build_app()
    client = _login(app, fixture)
    _activate(client, fixture['branch'].id)

    with app.app_context():
        shop = service.location(fixture['branch'].id)
        zero_doc = service.document('sales', 'sale:zero-test', shop.id, service.today(), 0, {'transaction_id': 'ZERO-1'})
        zero_doc_id = zero_doc.id
        db.session.commit()

    # Zero-amount document without journal lines returns cleanly without error.
    with capture_sql(app, db) as (statements, _):
        zresp = client.get('/api/accounting/double-entry', query_string={'voucher_type': 'invoice', 'voucher_id': zero_doc_id})
    assert zresp.status_code == 200
    assert_bounded_queries(statements, budget=10)
    zdata = zresp.get_json()
    assert zdata['entries'] == []
    assert zdata['balanced'] is True
    assert zdata['note']

    # Cashier is denied (unauthorized); boss and manager are allowed (200).
    cashier_client = app.test_client()
    with cashier_client.session_transaction() as sess:
        sess.update(user_id=fixture['user'].id, username='cashier', role='cashier', branch_id=fixture['branch'].id)
    assert cashier_client.get('/api/accounting/double-entry', query_string={'voucher_type': 'invoice', 'voucher_id': zero_doc_id}).status_code in (401, 403)

    boss_client = app.test_client()
    with boss_client.session_transaction() as sess:
        sess.update(user_id=fixture['user'].id, username='boss', role='boss', branch_id=fixture['branch'].id)
    assert boss_client.get('/api/accounting/double-entry', query_string={'voucher_type': 'invoice', 'voucher_id': zero_doc_id}).status_code == 200

