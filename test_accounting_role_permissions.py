"""HTTP authorization regressions for all four roles: boss, manager, accounting, cashier.

Runs inside a disposable SQLite subprocess so production/local instance data is
never touched.
"""
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch
import zipfile

import pytest

CHILD = os.environ.get('POS_FOUR_ROLE_CHILD') == '1'


@pytest.mark.skipif(CHILD, reason='Parent launcher only')
def test_isolated_four_role_permissions():
    with tempfile.TemporaryDirectory(prefix='pos-four-roles-') as directory:
        env = dict(os.environ, POS_FOUR_ROLE_CHILD='1', POS_FOUR_ROLE_INSTANCE=directory)
        result = subprocess.run(
            [sys.executable, '-m', 'pytest', str(Path(__file__).resolve()), '-q', '--tb=short'],
            env=env,
            capture_output=True,
            text=True,
            timeout=900,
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
        kwargs['instance_path'] = os.environ['POS_FOUR_ROLE_INSTANCE']
        original(self, *args, **kwargs)

    with patch.object(Flask, '__init__', isolated_init):
        import app as module
    module.app.config.update(TESTING=True)
    with module.app.app_context():
        assert str(module.db.engine.url.database).startswith(os.environ['POS_FOUR_ROLE_INSTANCE'])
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
        accounting = m.accounting
        protected = set(accounting.protected_tables)
        for table in reversed(m.db.metadata.sorted_tables):
            if table.name in protected:
                if m.db.session.execute(table.select().limit(1)).first() is not None:
                    # Reset accounting through the audited guard token between tests.
                    conn = m.db.session.connection()
                    opts = {'_accounting_guard_token': accounting._mutation_token}
                    for model in (
                        accounting.DailyBalance, accounting.JournalLocation,
                        accounting.InventorySummary, accounting.RollupState,
                        accounting.Allocation, accounting.Layer, accounting.Line,
                    ):
                        conn.execute(model.__table__.delete().execution_options(**opts))
                    conn.execute(
                        accounting.Journal.__table__.delete().where(
                            accounting.Journal.reversal_of.isnot(None)
                        ).execution_options(**opts)
                    )
                    conn.execute(accounting.Journal.__table__.delete().execution_options(**opts))
                    for model in (
                        accounting.Document, accounting.Command, accounting.Asset,
                        accounting.Payable, accounting.Operation, accounting.Location,
                        accounting.Config,
                    ):
                        conn.execute(model.__table__.delete().execution_options(**opts))
                continue
            m.db.session.execute(table.delete())
        m.db.session.commit()

        branches = [
            m.Branch(name='Main Shop', code='MAIN', is_default=True),
            m.Branch(name='Second Shop', code='SECOND'),
            m.Branch(name='Closed Shop', code='CLOSED', is_active=False),
        ]
        m.db.session.add_all(branches)
        m.db.session.flush()

        pw = m.hash_user_password('StrongPass!123')
        users = {
            role: m.User(username=f'user_{role}', password=pw, role=role, branch_id=branches[0].id)
            for role in ('boss', 'manager', 'accounting', 'cashier')
        }
        m.db.session.add_all(users.values())
        m.db.session.flush()

        supplier = m.Supplier(name='Acme Supply Co', is_active=True)
        m.db.session.add(supplier)
        m.db.session.flush()

        products = [
            m.Product(name='Widget A', barcode='W-A', branch_id=branches[0].id, price=100, cost=60, stock=20, tax_rate=0),
            m.Product(name='Widget B', barcode='W-B', branch_id=branches[1].id, price=150, cost=80, stock=15, tax_rate=0),
        ]
        customers = [
            m.Customer(name='Alice', branch_id=branches[0].id),
            m.Customer(name='Bob', branch_id=branches[1].id),
        ]
        m.db.session.add_all(products + customers)
        m.db.session.flush()

        sales = []
        workflows = []
        for idx, (branch, product) in enumerate([(branches[0], products[0]), (branches[1], products[1])]):
            sale = m.Sale(
                transaction_id=f'role-sale-{idx}',
                total=200 + idx * 50,
                tax=0,
                payment_method='cash',
                cash_received=200 + idx * 50,
                user_id=users['cashier'].id,
                branch_id=branch.id,
            )
            m.db.session.add(sale)
            m.db.session.flush()
            item = m.SaleItem(sale_id=sale.id, product_id=product.id, quantity=2, price=product.price, tax=0)
            workflow = m.ReturnExchange(
                workflow_id=f'role-ret-{idx}',
                mode='return',
                original_sale_id=sale.id,
                user_id=users['cashier'].id,
                return_total=50,
                exchange_total=0,
                net_total=-50,
                refund_amount=50,
                collected_amount=0,
                settlement_method='cash',
            )
            m.db.session.add_all([item, workflow])
            sales.append(sale)
            workflows.append(workflow)
        m.db.session.commit()

        yield dict(
            m=m,
            client=m.app.test_client(),
            branches=branches,
            users=users,
            supplier=supplier,
            products=products,
            customers=customers,
            sales=sales,
            workflows=workflows,
        )
        m.db.session.rollback()
        m.db.session.remove()


def login_as(w, role, branch_index=0):
    user = w['users'][role]
    with w['client'].session_transaction() as s:
        s.clear()
        s.update(user_id=user.id, username=user.username, role=role)
        if branch_index is not None:
            s['branch_id'] = w['branches'][branch_index].id


ACCOUNTING_DENIED = [
    ('/api/dashboard/sales_data', 'GET'),
    ('/api/dashboard/top_products', 'GET'),
    ('/api/products', 'GET POST'),
    ('/api/products/1', 'GET PUT DELETE'),
    ('/api/products/search?q=Widget', 'GET'),
    ('/api/products/barcode_labels', 'POST'),
    ('/api/products/barcode_labels/print', 'POST'),
    ('/api/branch_inventory', 'GET'),
    ('/api/categories', 'GET POST'),
    ('/api/categories/bulk-update', 'POST'),
    ('/api/units', 'GET POST'),
    ('/api/sales', 'POST'),
    ('/api/sales/role-sale-0', 'DELETE'),
    ('/api/returns_exchanges', 'POST'),
    ('/api/coupons', 'GET POST'),
    ('/api/coupons/validate', 'POST'),
    ('/api/promotions', 'GET POST'),
    ('/api/customers', 'GET POST'),
    ('/api/pos/customers', 'GET'),
    ('/api/debts', 'GET POST'),
    ('/api/debts/summary', 'GET'),
    ('/api/suppliers', 'GET POST'),  # full supplier list (without view=lookup) is denied
    ('/api/suppliers/1', 'GET PUT DELETE'),
    ('/api/purchase_orders', 'GET POST'),
    ('/api/warehouse', 'GET'),
    ('/api/warehouse/transfer', 'POST'),
    ('/api/deliveries', 'GET POST'),
    ('/api/deliveries/stats', 'GET'),
    ('/api/deliveries/export', 'GET'),
    ('/delivery-report', 'GET'),
    ('/api/users', 'GET POST'),
    ('/api/users/1', 'GET PUT DELETE'),
    ('/api/account_barrier/status', 'GET'),
    ('/api/logs', 'GET'),
    ('/api/settings', 'PUT'),
    ('/api/settings/database_backup', 'GET'),
    ('/api/settings/email', 'GET PUT'),
    ('/api/settings/myanmyanpay', 'GET PUT'),
    ('/api/settings/inventory-reminders', 'GET PUT'),
    ('/api/branches', 'POST'),
    ('/api/branches/switch/2', 'POST'),
    ('/api/inventory/alerts', 'GET'),
    ('/api/inventory/reminders', 'GET'),
    ('/api/payments/myanmyanpay/config', 'GET'),
    ('/api/payments/myanmyanpay/intents', 'GET POST'),
    ('/api/agent/chat', 'POST'),
    ('/api/agent/status', 'GET'),
    ('/api/agent/history', 'GET'),
    ('/api/agent/memories', 'GET POST'),
]


@pytest.mark.parametrize('path,method', [(p, v) for p, verbs in ACCOUNTING_DENIED for v in verbs.split()])
def test_accounting_denied_endpoints_return_403(world, path, method):
    login_as(world, 'accounting')
    response = world['client'].open(path, method=method, json={})
    assert response.status_code == 403, (method, path, response.get_data(as_text=True))


def test_accounting_ai_denial_message(world):
    login_as(world, 'accounting')
    response = world['client'].post('/api/agent/chat', json={'command': 'hello'})
    assert response.status_code == 403
    body = response.get_json()
    assert body['success'] is False
    assert 'accounting' in body['message'].lower()


def test_accounting_can_operate_full_ledger_and_supplier_lookup_but_cannot_reset(world):
    login_as(world, 'accounting')
    c = world['client']

    # Required supporting endpoints for Accounting UI
    assert c.get('/api/settings').status_code == 200
    assert c.get('/api/branches').status_code == 200
    assert c.get('/api/branches/current').status_code == 200
    lookup = c.get('/api/suppliers?view=lookup&q=Acme')
    assert lookup.status_code == 200
    assert lookup.get_json() == [{'id': world['supplier'].id, 'name': 'Acme Supply Co', 'is_active': True}]

    # Accounting status & opening preview
    status = c.get('/api/accounting/status')
    assert status.status_code == 200
    assert status.get_json()['configured'] is False
    assert status.get_json()['accounting_reset_allowed'] is False
    assert c.get('/api/accounting/opening').status_code == 200
    assert c.get('/api/accounting/payment-blockers').status_code == 200

    # Activate accounting as accounting role
    setup = c.post('/api/accounting/setup', json={
        'confirm': True,
        'stock_costs_reviewed': True,
        'opening_balances': [
            {'branch_id': world['branches'][0].id, 'account_code': 'CASH', 'debit': '5000.00', 'credit': '0.00'},
        ],
        'payables': [],
    })
    assert setup.status_code == 200, setup.get_data(as_text=True)
    assert setup.get_json()['success'] is True

    # Post an expense and read statements
    status_after = c.get('/api/accounting/status').get_json()
    assert status_after['configured'] is True
    assert status_after['accounting_reset_allowed'] is False
    shop_loc = next(l for l in status_after['locations'] if l['branch_id'] == world['branches'][0].id)
    today = status_after['start_date']
    expense = c.post('/api/accounting/expenses', json={
        'key': 'acc-role-exp-1',
        'date': today,
        'location_id': shop_loc['id'],
        'account_code': 'RENT',
        'amount': '100.00',
        'paid_from': 'CASH',
        'payee': 'Landlord',
        'description': 'Monthly rent',
    })
    assert expense.status_code == 200, expense.get_data(as_text=True)
    assert c.get('/api/accounting/statements?kind=profit-loss').status_code == 200
    assert c.get('/api/accounting/journals').status_code == 200

    # Accounting role MUST NOT be able to reset accounting (boss-only)
    reset = c.post('/api/accounting/reset', json={
        'key': 'acc-role-reset-attempt',
        'username': 'user_accounting',
        'password': 'StrongPass!123',
        'confirmation': 'DELETE ALL ACCOUNTING',
        'reason': 'Unauthorized reset attempt',
    })
    assert reset.status_code == 403


def test_accounting_can_read_multi_branch_reports_sales_and_returns_read_only(world):
    login_as(world, 'accounting')
    c = world['client']

    # Multi-branch sales report + Excel export
    rep = c.get('/api/reports/sales?scope=all')
    assert rep.status_code == 200
    txns = {row['transaction_id'] for row in rep.get_json()}
    assert txns == {'role-sale-0', 'role-sale-1'}

    xlsx = c.get('/api/reports/sales/export?scope=all')
    assert xlsx.status_code == 200
    with zipfile.ZipFile(io.BytesIO(xlsx.data)) as archive:
        xml = '\n'.join(archive.read(n).decode('utf-8') for n in archive.namelist() if n.endswith('.xml'))
    assert 'role-sale-0' in xml and 'role-sale-1' in xml

    # Read-only sales & receipt print
    sales = c.get('/api/sales?scope=all')
    assert sales.status_code == 200
    assert {row['transaction_id'] for row in sales.get_json()['items']} == {'role-sale-0', 'role-sale-1'}
    assert c.get('/api/sales/role-sale-0').status_code == 200
    assert c.get('/api/sales/role-sale-0/print').status_code == 200

    # Read-only returns + export
    rets = c.get('/api/returns_exchanges?scope=all')
    assert rets.status_code == 200
    assert len(rets.get_json()) == 2
    assert c.get('/api/returns_exchanges/role-ret-0').status_code == 200
    assert c.get('/api/returns_exchanges/role-ret-0/print').status_code == 200
    assert c.get('/api/returns_exchanges/export?format=xlsx&scope=all').status_code == 200


def test_accounting_inactive_branch_fails_closed(world):
    login_as(world, 'accounting', branch_index=2)  # Closed Shop (inactive)
    assert world['client'].get('/api/accounting/status').status_code == 403
    assert world['client'].get('/api/reports/sales?scope=all').status_code == 403


def test_boss_has_full_admin_parity_and_can_manage_accounting_users(world):
    login_as(world, 'boss')
    c = world['client']

    # Verify all previously broken boss endpoints now succeed (200)
    for path in (
        '/api/users',
        '/api/account_barrier/status',
        '/api/customers',
        '/api/debts',
        '/api/debts/summary',
        '/api/debts/aging',
        '/api/suppliers',
        '/api/suppliers?view=lookup',
        '/api/warehouse',
        '/api/warehouse/summary',
        '/api/promotions',
        '/api/coupons',
        '/api/inventory/alerts',
        '/api/inventory/reminders',
        '/api/accounting/status',
        '/api/dashboard/sales_data',
        '/api/dashboard/top_products',
    ):
        resp = c.get(path)
        assert resp.status_code == 200, (path, resp.status_code, resp.get_data(as_text=True))

    # Boss can update settings and units and branches
    assert c.put('/api/settings', json={'currency_code': 'MMK'}).status_code == 200
    assert c.post('/api/units', json={'name': 'Carton', 'symbol': 'ctn', 'unit_type': 'count'}).status_code == 201
    assert c.post('/api/branches', json={'name': 'Third Shop', 'code': 'THIRD'}).status_code == 200

    # Boss can create and edit an accounting user when the vendor barrier is unlocked
    import time
    with c.session_transaction() as s:
        s['account_barrier_unlocked'] = True
        s['account_barrier_unlocked_at'] = time.time()
    create_resp = c.post('/api/users', json={
        'username': 'new_accountant',
        'password': 'StrongPassword!99',
        'role': 'accounting',
    })
    assert create_resp.status_code == 201, create_resp.get_data(as_text=True)

    users = c.get('/api/users').get_json()
    created = next(u for u in users if u['username'] == 'new_accountant')
    assert created['role'] == 'accounting'

    # Role change to boss/manager/cashier/accounting works when unlocked and rejects unknown roles
    assert c.put(f"/api/users/{created['id']}", json={'username': 'new_accountant', 'role': 'invalid'}).status_code == 400
    assert c.put(f"/api/users/{created['id']}", json={'username': 'new_accountant', 'role': 'cashier'}).status_code == 200
    assert c.put(f"/api/users/{created['id']}", json={'username': 'new_accountant', 'role': 'accounting'}).status_code == 200


def test_cashier_cannot_access_accounting_or_newly_guarded_endpoints(world):
    login_as(world, 'cashier')
    c = world['client']
    for path, method in (
        ('/api/accounting/status', 'GET'),
        ('/api/accounting/opening', 'GET'),
        ('/api/accounting/double-entry?voucher_type=journal&voucher_id=1', 'GET'),
        ('/api/suppliers?view=lookup', 'GET'),
        ('/api/categories/bulk-update', 'POST'),
        ('/api/products/barcode_labels', 'POST'),
        ('/api/products/barcode_labels/print', 'POST'),
        ('/api/dashboard/sales_data', 'GET'),
        ('/api/dashboard/top_products', 'GET'),
        ('/api/branches/switch/2', 'POST'),
    ):
        resp = c.open(path, method=method, json={})
        assert resp.status_code == 403, (method, path, resp.status_code)
