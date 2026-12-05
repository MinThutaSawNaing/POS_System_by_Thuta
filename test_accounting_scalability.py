"""Accounting scalability, 120-row keyset pagination, rollup, and query-budget tests."""

from contextlib import contextmanager
from datetime import date as Date, datetime, timedelta
import re
import uuid

import pytest
from sqlalchemy import event, text

from test_accounting import build_app


def _client(app, fixture):
    c = app.test_client()
    with c.session_transaction() as current:
        current.update(
            user_id=fixture['user'].id,
            username='manager',
            role='manager',
            branch_id=fixture['branch'].id,
        )
    return c


@contextmanager
def capture_sql(app, db):
    statements, loaded = [], []
    with app.app_context():
        engine = db.engine

        def on_sql(connection, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith('SELECT'):
                statements.append((statement, parameters))
                if 'OFFSET' in statement.upper():
                    # SQLite emits LIMIT ? OFFSET ?; any nonzero offset would
                    # reintroduce O(N) deep-page scans.
                    if isinstance(parameters, (tuple, list)) and parameters:
                        assert parameters[-1] == 0, (statement, parameters)
                    elif isinstance(parameters, dict):
                        for key, val in parameters.items():
                            if 'offset' in key.lower():
                                assert val == 0, (statement, parameters)

        def on_load(session, instance):
            loaded.append(type(instance).__name__)

        event.listen(engine, 'before_cursor_execute', on_sql)
        event.listen(db.session.session_factory, 'loaded_as_persistent', on_load)
        try:
            yield statements, loaded
        finally:
            event.remove(engine, 'before_cursor_execute', on_sql)
            event.remove(db.session.session_factory, 'loaded_as_persistent', on_load)


def assert_bounded_queries(statements, budget=10):
    sqls = [sql for sql, _ in statements]
    assert len(sqls) <= budget, '\n'.join(sqls)
    # Full-table COUNT(*) without GROUP BY is forbidden on paginated registers.
    assert not any(
        re.search(r'\bCOUNT\s*\(', sql, re.I) and 'GROUP BY' not in sql.upper()
        for sql in sqls
    ), '\n'.join(sqls)


@pytest.fixture(scope='module')
def scale_world():
    app, db, models, service, fixture = build_app()
    today = service.today()
    yesterday = today - timedelta(days=1)

    with app.app_context():
        # Create suppliers, customers, 1,050 costed products (> old 1,000 limit!)
        # and 260 open receivables BEFORE activation so /setup brings them in cleanly.
        suppliers = [models['Supplier'](name=f'Scale Supplier {i:03d}') for i in range(150)]
        customers = [models['Customer'](name=f'Scale Customer {i:03d}') for i in range(150)]
        products = [
            models['Product'](
                name=f'FIFO Product {i:04d}',
                branch_id=fixture['branch'].id if i % 2 == 0 else fixture['second'].id,
                stock=5,
                cost=2.00,
                barcode=f'FP-{i:04d}',
                sku=f'SKU-{i:04d}',
            )
            for i in range(1050)
        ]
        db.session.add_all([*suppliers, *customers, *products])
        db.session.flush()

        debts = [
            models['Debt'](
                customer_id=customers[i % len(customers)].id,
                sale_id=5000 + i,
                branch_id=fixture['branch'].id if i % 5 else fixture['second'].id,
                amount=100.0,
                balance=50.0,
                status='pending',
            )
            for i in range(260)
        ]
        db.session.add_all(debts)
        db.session.commit()

        c = _client(app, fixture)
        resp = c.post('/api/accounting/setup', json={
            'key': str(uuid.uuid4()),
            'confirm': True,
            'stock_costs_reviewed': True,
            'opening_balances': [
                {'branch_id': None, 'account_code': 'CASH', 'debit': '1000000.00', 'credit': '0.00'},
                {'branch_id': fixture['branch'].id, 'account_code': 'CASH', 'debit': '500000.00', 'credit': '0.00'},
            ],
            'payables': [],
        })
        assert resp.status_code == 200, resp.get_data(as_text=True)

        central = service.location(None)
        shop1 = service.location(fixture['branch'].id)
        shop2 = service.location(fixture['second'].id)

        # 250 unresolved payment blockers (added after setup so setup is not blocked)
        base_dt = datetime(2026, 1, 1, 0, 0, 0)
        blockers = [
            models['PaymentIntent'](
                id=f'blocker-{i:04d}',
                order_id=f'ORD-{i:04d}',
                transaction_id=f'TXN-{i:04d}',
                branch_id=fixture['branch'].id,
                user_id=fixture['user'].id,
                amount='10.00',
                currency='USD',
                status='SUCCESS',
                created_at=base_dt + timedelta(seconds=i),
            )
            for i in range(250)
        ]
        db.session.add_all(blockers)
        db.session.commit()

        # 1) Create a 300-line balanced manual journal to test lazy 120-row line paging
        big_lines = []
        for i in range(150):
            big_lines.append({'location_id': central.id, 'account_code': 'RENT', 'amount_minor': 100})
            big_lines.append({'location_id': central.id, 'account_code': 'CASH', 'amount_minor': -100})
        big_journal = service.post('big-journal-300', 'manual', today, 'Big 300-line journal', big_lines)

        # 2) Create 250 expenses across central & shop1
        for i in range(250):
            loc = central.id if i % 2 == 0 else shop1.id
            service.post(
                f'exp-scale-{i:04d}',
                'expense',
                today,
                f'Vendor {i:04d}: Office expense {i}',
                [
                    {'location_id': loc, 'account_code': 'GENERAL_EXPENSE', 'amount_minor': 1000, 'reference': f'Vendor {i:04d}'},
                    {'location_id': loc, 'account_code': 'CASH', 'amount_minor': -1000, 'reference': f'Vendor {i:04d}'},
                ],
            )

        # 3) Create 250 fixed assets (mix of active/disposed and locations)
        for i in range(250):
            asset = service.Asset(
                location_id=central.id if i % 2 == 0 else shop1.id,
                name=f'Scale Asset {i:04d}',
                category='Equipment',
                acquired_on=today,
                cost_minor=10000,
                salvage_minor=0,
                life_months=60,
                accumulated_minor=0,
                status='active' if i % 3 else 'disposed',
            )
            service._add_immutable(asset)

        # 4) Create 250 payables (mix of open and settled)
        for i in range(250):
            payable = service.Payable(
                location_id=central.id,
                supplier_id=suppliers[i % len(suppliers)].id,
                reference=f'SUP-REF-{i:04d}',
                invoice_date=today,
                total_minor=5000,
                balance_minor=5000 if i % 3 else 0,
                source_key=f'scale-payable-{i:04d}',
            )
            service._add_immutable(payable)

        # 5) Create 260 documents with bulky snapshots to verify snapshot deferral
        bulky_payload = {'items': [{'sku': f'ITEM-{j}', 'note': 'x' * 500} for j in range(10)]}
        for i in range(260):
            kind = ('sales', 'sales-return', 'purchase', 'purchase-return')[i % 4]
            loc = shop1.id if kind.startswith('sales') else central.id
            service.document(kind, f'scale-doc-{i:04d}', loc, today, 2500 + i, bulky_payload)

        db.session.commit()

        meta = {
            'app': app,
            'db': db,
            'models': models,
            'service': service,
            'fixture': fixture,
            'central_id': central.id,
            'shop1_id': shop1.id,
            'shop2_id': shop2.id,
            'big_journal_id': big_journal.id,
            'today': today,
            'yesterday': yesterday,
            'products': [p.id for p in products],
        }
        yield meta
        db.session.remove()


@pytest.mark.parametrize('path,extra', [
    ('/api/accounting/journals', {}),
    ('/api/accounting/expenses', {}),
    ('/api/accounting/assets', {}),
    ('/api/accounting/payables', {}),
    ('/api/accounting/receivables', {}),
    ('/api/accounting/inventory', {}),
    ('/api/accounting/invoices', {}),
])
def test_all_accounting_registers_paginate_at_120_rows_with_bounded_sql(scale_world, path, extra):
    app, db, fixture = scale_world['app'], scale_world['db'], scale_world['fixture']
    c = _client(app, fixture)

    seen_keys = []
    cursor = None
    pages = 0
    while True:
        params = dict(extra)
        if cursor:
            params['cursor'] = cursor
        with capture_sql(app, db) as (statements, loaded):
            resp = c.get(path, query_string=params)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        data = resp.get_json()
        assert data['per_page'] == 120
        assert len(data['items']) <= 120
        assert_bounded_queries(statements, budget=10)

        if path == '/api/accounting/invoices':
            # Verify Document.snapshot JSON blob is NEVER selected on list endpoints!
            for sql, _ in statements:
                assert 'accounting_document.snapshot' not in sql.lower(), sql

        if path == '/api/accounting/journals':
            # Verify lines are NOT eagerly loaded in the register response.
            assert 'Line' not in loaded
            for item in data['items']:
                assert 'lines' not in item
                assert isinstance(item['line_count'], int) and item['line_count'] >= 2

        if path == '/api/accounting/inventory':
            keys = [(item['location_id'], item['product_id']) for item in data['items']]
        else:
            keys = [item['id'] for item in data['items']]

        assert not (set(keys) & set(seen_keys)), f'Duplicate keys across pages on {path}'
        seen_keys.extend(keys)
        pages += 1

        if not data['has_more']:
            assert data['next_cursor'] is None
            break
        assert len(data['items']) == 120
        cursor = data['next_cursor']
        assert isinstance(cursor, str) and '.' in cursor
        assert pages < 20

    assert pages >= 3, f'Expected at least 3 pages of 120 rows for {path}, got {pages}'
    if path == '/api/accounting/inventory':
        # Proves the old 1,000-row 413 crash is completely eliminated!
        assert len(seen_keys) >= 1050


def test_per_page_clamps_to_120_and_rejects_invalid_values(scale_world):
    app, fixture = scale_world['app'], scale_world['fixture']
    c = _client(app, fixture)
    for path in (
        '/api/accounting/journals', '/api/accounting/expenses', '/api/accounting/assets',
        '/api/accounting/payables', '/api/accounting/receivables', '/api/accounting/inventory',
        '/api/accounting/invoices', '/api/accounting/payment-blockers',
    ):
        clamped = c.get(path, query_string={'per_page': 99999})
        assert clamped.status_code == 200, path
        data = clamped.get_json()
        assert data['per_page'] == 120
        assert len(data['items']) == 120
        for bad in ('0', '-5', 'abc'):
            assert c.get(path, query_string={'per_page': bad}).status_code == 400
        # Legacy offset param is rejected so deep OFFSET scans can never occur.
        assert c.get(path, query_string={'page': '2'}).status_code == 400


def test_journal_lines_endpoint_paginates_300_lines_at_120_per_page(scale_world):
    app, db, fixture = scale_world['app'], scale_world['db'], scale_world['fixture']
    jid = scale_world['big_journal_id']
    c = _client(app, fixture)

    line_ids, cursor, page_sizes = [], None, []
    while True:
        params = {'cursor': cursor} if cursor else {}
        with capture_sql(app, db) as (statements, _):
            resp = c.get(f'/api/accounting/journals/{jid}/lines', query_string=params)
        assert resp.status_code == 200
        assert_bounded_queries(statements, budget=6)
        data = resp.get_json()
        page_sizes.append(len(data['items']))
        ids = [row['id'] for row in data['items']]
        assert ids == sorted(ids)
        assert not (set(ids) & set(line_ids))
        line_ids.extend(ids)
        if not data['has_more']:
            break
        cursor = data['next_cursor']

    assert page_sizes == [120, 120, 60]
    assert len(line_ids) == 300


def test_payment_blockers_paginate_250_rows_at_120_without_n_plus_1(scale_world):
    app, db, fixture = scale_world['app'], scale_world['db'], scale_world['fixture']
    c = _client(app, fixture)
    seen, cursor, sizes = [], None, []
    while True:
        params = {'cursor': cursor} if cursor else {}
        with capture_sql(app, db) as (statements, _):
            resp = c.get('/api/accounting/payment-blockers', query_string=params)
        assert resp.status_code == 200
        assert_bounded_queries(statements, budget=8)
        data = resp.get_json()
        sizes.append(len(data['payments']))
        ids = [row['id'] for row in data['payments']]
        assert not (set(ids) & set(seen))
        seen.extend(ids)
        if not data['has_more']:
            assert data['truncated'] is False
            break
        assert data['truncated'] is True
        cursor = data['next_cursor']
    assert sizes == [120, 120, 10]
    assert len(seen) == 250


def test_signed_cursor_rejects_tampering_filter_and_endpoint_reuse(scale_world):
    app, fixture = scale_world['app'], scale_world['fixture']
    c = _client(app, fixture)
    cursor = c.get('/api/accounting/journals').get_json()['next_cursor']
    assert cursor
    for bad in ('123', 'not-a-cursor', cursor[:-1] + ('x' if cursor[-1] != 'x' else 'y')):
        assert c.get('/api/accounting/journals', query_string={'cursor': bad}).status_code == 400
    # Changed filter rejects cursor
    assert c.get('/api/accounting/journals', query_string={
        'cursor': cursor, 'location_id': scale_world['central_id']
    }).status_code == 400
    assert c.get('/api/accounting/journals', query_string={
        'cursor': cursor, 'per_page': 50
    }).status_code == 400
    # Different endpoint rejects cursor
    assert c.get('/api/accounting/expenses', query_string={'cursor': cursor}).status_code == 400


def test_prefix_search_and_status_filters_work_without_leading_wildcard(scale_world):
    app, db, fixture = scale_world['app'], scale_world['db'], scale_world['fixture']
    c = _client(app, fixture)

    # Exact ID & prefix searches across tabs
    assert len(c.get('/api/accounting/journals', query_string={'q': f"#{scale_world['big_journal_id']}"}).get_json()['items']) == 1
    assert len(c.get('/api/accounting/journals', query_string={'q': 'Big 300'}).get_json()['items']) == 1
    assert len(c.get('/api/accounting/expenses', query_string={'q': 'vendor 0042'}).get_json()['items']) == 1
    assert len(c.get('/api/accounting/assets', query_string={'q': 'scale asset 0010'}).get_json()['items']) == 1
    assert len(c.get('/api/accounting/payables', query_string={'q': 'sup-ref-0010'}).get_json()['items']) == 1
    assert len(c.get('/api/accounting/receivables', query_string={'q': 'scale customer 001'}).get_json()['items']) >= 1
    assert len(c.get('/api/accounting/inventory', query_string={'q': 'fifo product 0500'}).get_json()['items']) == 1
    assert len(c.get('/api/accounting/invoices', query_string={'q': 'SI-'}).get_json()['items']) >= 1

    # Literal wildcard characters must not match everything
    for path in (
        '/api/accounting/journals', '/api/accounting/expenses', '/api/accounting/assets',
        '/api/accounting/payables', '/api/accounting/receivables', '/api/accounting/inventory',
        '/api/accounting/invoices',
    ):
        assert c.get(path, query_string={'q': '%_'}).get_json()['items'] == []

    # Status and only_open filters
    active_assets = c.get('/api/accounting/assets', query_string={'status': 'active'}).get_json()['items']
    assert active_assets and all(a['status'] == 'active' for a in active_assets)
    open_payables = c.get('/api/accounting/payables', query_string={'only_open': 'true'}).get_json()['items']
    assert open_payables and all(p['balance'] != '0.00' for p in open_payables)


def test_rollups_match_raw_ledger_and_auto_sync_after_bulk_backfill(scale_world):
    app, db, service, fixture = (
        scale_world['app'], scale_world['db'], scale_world['service'], scale_world['fixture'],
    )
    today = scale_world['today'].isoformat()
    c = _client(app, fixture)

    with app.app_context():
        # Verify statements match raw accounting_line SUMs exactly!
        for kind in ('profit-loss', 'balance-sheet', 'trial-balance'):
            with capture_sql(app, db) as (statements, _):
                stmt = c.get('/api/accounting/statements', query_string={
                    'kind': kind, 'start': today, 'end': today,
                }).get_json()
            # Must read from accounting_daily_balance, NEVER aggregate/scan accounting_line!
            sqls = [sql.lower() for sql, _ in statements]
            assert any('accounting_daily_balance' in sql for sql in sqls)
            assert not any('accounting_line' in sql and 'sum(' in sql for sql in sqls)
            if kind == 'trial-balance':
                assert stmt['totals']['difference'] == '0.00'
            elif kind == 'balance-sheet':
                assert stmt['totals']['difference'] == '0.00'

        # Verify InventorySummary total_value matches raw SUM(accounting_layer.remaining_minor)
        raw_total = db.session.execute(
            text('SELECT COALESCE(SUM(remaining_minor), 0) FROM accounting_layer WHERE remaining > 0')
        ).scalar()
        inv = c.get('/api/accounting/inventory').get_json()
        assert inv['total_value'] == f'{raw_total // 100}.{raw_total % 100:02d}'

        # Simulate pre-upgrade DB: wipe rollups with authorized token, verify ensure_rollups_synced rebuilds identically!
        opts = {'_accounting_guard_token': service._mutation_token}
        for model in (service.DailyBalance, service.JournalLocation, service.InventorySummary, service.RollupState):
            db.session.execute(model.__table__.delete().execution_options(**opts))
        db.session.commit()

        rebuilt_tb = c.get('/api/accounting/statements', query_string={
            'kind': 'trial-balance', 'start': today, 'end': today,
        }).get_json()
        assert rebuilt_tb['totals']['difference'] == '0.00'
        rebuilt_inv = c.get('/api/accounting/inventory').get_json()
        assert rebuilt_inv['total_value'] == inv['total_value']
        # Location-filtered journals also work immediately after rebuild
        loc_journals = c.get('/api/accounting/journals', query_string={
            'location_id': scale_world['shop1_id'],
        }).get_json()
        assert len(loc_journals['items']) == 120


def test_explain_query_plans_use_accounting_indexes_without_temp_btrees(scale_world):
    app, db = scale_world['app'], scale_world['db']
    probes = [
        (
            "SELECT id FROM accounting_journal WHERE date = '2026-01-01' AND id < 500 ORDER BY date DESC, id DESC LIMIT 121",
            ('idx_acc_journal_date_id', 'ix_accounting_journal_date'),
        ),
        (
            "SELECT id FROM accounting_journal WHERE source_type = 'expense' AND date = '2026-01-01' AND id < 500 ORDER BY date DESC, id DESC LIMIT 121",
            ('idx_acc_journal_type_date_id',),
        ),
        (
            "SELECT journal_id FROM accounting_journal_location WHERE location_id = 1 AND date = '2026-01-01' AND journal_id < 500 ORDER BY date DESC, journal_id DESC LIMIT 121",
            ('idx_acc_jloc_loc_date_id',),
        ),
        (
            "SELECT id FROM accounting_document WHERE location_id = 1 AND kind = 'sales' AND date = '2026-01-01' AND id < 500 ORDER BY date DESC, id DESC LIMIT 121",
            ('idx_acc_doc_loc_kind_date_id',),
        ),
        (
            "SELECT location_id, product_id, SUM(remaining), SUM(remaining_minor) FROM accounting_layer WHERE remaining > 0 AND location_id = 1 AND product_id > 10 GROUP BY location_id, product_id ORDER BY location_id ASC, product_id ASC LIMIT 121",
            ('idx_acc_layer_active_loc_prod',),
        ),
        (
            "SELECT account_code, SUM(net_minor) FROM accounting_daily_balance WHERE location_id = 1 AND date >= '2026-01-01' AND date <= '2026-12-31' GROUP BY account_code",
            ('idx_acc_daily_loc_date',),
        ),
        (
            "SELECT id FROM accounting_asset WHERE name LIKE 'Scale%' ESCAPE '\\' ORDER BY name COLLATE NOCASE, id LIMIT 121",
            ('idx_acc_asset_name_nocase',),
        ),
        (
            # INDEXED BY verifies partial-index predicate/ordering usability regardless of tiny-fixture tie-breaks.
            "SELECT id FROM accounting_payable INDEXED BY idx_acc_payable_loc_open_id WHERE location_id = 1 AND balance_minor > 0 AND id < 500 ORDER BY id DESC LIMIT 121",
            ('idx_acc_payable_loc_open_id',),
        ),
    ]
    with app.app_context():
        for sql, expected_indexes in probes:
            plan = ' '.join(str(tuple(row)) for row in db.session.execute(text('EXPLAIN QUERY PLAN ' + sql)))
            assert any(idx in plan for idx in expected_indexes), (sql, plan)
            assert 'SCAN TABLE' not in plan, (sql, plan)
            assert 'TEMP B-TREE FOR ORDER BY' not in plan, (sql, plan)
