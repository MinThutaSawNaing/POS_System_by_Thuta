"""Isolated accrual-ledger, FIFO, subledger and HTTP contract tests."""

from datetime import datetime, timedelta
from decimal import Decimal
from functools import wraps
import unittest
from unittest.mock import patch
import uuid

from flask import Flask, abort, jsonify, session
from sqlalchemy import text
from werkzeug.security import check_password_hash, generate_password_hash

from accounting import AccountingError, parse_money, register_accounting


def build_app(*, missing_cost=False):
    from flask_sqlalchemy import SQLAlchemy

    app = Flask(__name__)
    app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI='sqlite://',
                      SQLALCHEMY_TRACK_MODIFICATIONS=False, SECRET_KEY='ledger-tests')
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
        reorder_point = db.Column(db.Integer, default=10)
        reorder_quantity = db.Column(db.Integer, default=50)
        barcode = db.Column(db.String(120))
        sku = db.Column(db.String(100))
        category = db.Column(db.String(160))
        category_id = db.Column(db.Integer, db.ForeignKey('category.id'))

    class Category(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        name = db.Column(db.String(160), nullable=False)
        branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'))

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
        is_active = db.Column(db.Boolean, nullable=False, default=True)

    class Customer(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        name = db.Column(db.String(160), nullable=False)
        address = db.Column(db.String(200))
        phone = db.Column(db.String(40))

    class User(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        username = db.Column(db.String(80), nullable=False)
        role = db.Column(db.String(16), nullable=False)
        password = db.Column(db.String(255), nullable=False, default=lambda: generate_password_hash('manager-password'))

    class ResetAudit(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        action = db.Column(db.String(32), nullable=False)
        entity_id = db.Column(db.String(128))
        details = db.Column(db.JSON, nullable=False)

    class Sale(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        transaction_id = db.Column(db.String(128), nullable=False, unique=True)
        branch_id = db.Column(db.Integer, nullable=False)
        customer_id = db.Column(db.Integer)
        user_id = db.Column(db.Integer)
        date = db.Column(db.DateTime, default=datetime.utcnow)
        total = db.Column(db.Float, nullable=False)
        tax = db.Column(db.Float, nullable=False, default=0)
        payment_method = db.Column(db.String(32), nullable=False)
        payment_breakdown = db.Column(db.Text)
        receipt_snapshot = db.Column(db.Text)
        cash_received = db.Column(db.Float)
        refund_amount = db.Column(db.Float, default=0)

    class SaleItem(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        sale_id = db.Column(db.Integer, nullable=False)
        product_id = db.Column(db.Integer, nullable=False)
        quantity = db.Column(db.Integer, nullable=False)
        price = db.Column(db.Float, nullable=False)
        tax = db.Column(db.Float, nullable=False, default=0)

    class Debt(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        customer_id = db.Column(db.Integer)
        sale_id = db.Column(db.Integer)
        branch_id = db.Column(db.Integer, nullable=False)
        amount = db.Column(db.Float, nullable=False)
        balance = db.Column(db.Float, nullable=False)
        date = db.Column(db.Date)
        due_date = db.Column(db.Date)
        status = db.Column(db.String(16), default='pending')
        communication_notes = db.Column(db.Text)

    class DebtPayment(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        debt_id = db.Column(db.Integer, nullable=False)
        customer_id = db.Column(db.Integer)
        amount = db.Column(db.Float, nullable=False)
        branch_id = db.Column(db.Integer, nullable=False)
        processed_by = db.Column(db.Integer)
        payment_date = db.Column(db.DateTime)
        notes = db.Column(db.String(300))

    class PurchaseOrder(db.Model):
        id = db.Column(db.Integer, primary_key=True)

    class PurchaseOrderItem(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        purchase_order_id = db.Column(db.Integer, db.ForeignKey('purchase_order.id'), nullable=False)
        received_qty = db.Column(db.Integer, nullable=False, default=0)
        unit_cost = db.Column(db.Float, nullable=False)

    class PurchaseInvoice(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        purchase_order_id = db.Column(db.Integer, nullable=False, unique=True)
        supplier_id = db.Column(db.Integer, nullable=False)
        supplier_reference = db.Column(db.String(120), nullable=False)
        invoice_date = db.Column(db.Date, nullable=False)
        total_minor = db.Column(db.Integer, nullable=False)
        currency = db.Column(db.String(12), nullable=False)
        snapshot = db.Column(db.JSON, nullable=False)

    class GoodsReceipt(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        purchase_order_id = db.Column(db.Integer, nullable=False)
        number = db.Column(db.String(80), nullable=False)
        snapshot = db.Column(db.JSON, nullable=False)
        created_at = db.Column(db.DateTime, default=datetime.utcnow)

    class ReturnExchange(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        workflow_id = db.Column(db.String(80), nullable=False)
        mode = db.Column(db.String(16), nullable=False)
        original_sale_id = db.Column(db.Integer, nullable=False)
        adjustment_sale_id = db.Column(db.Integer)
        return_total = db.Column(db.Float, nullable=False)
        exchange_total = db.Column(db.Float, nullable=False, default=0)
        net_total = db.Column(db.Float, nullable=False)
        refund_amount = db.Column(db.Float, nullable=False)
        collected_amount = db.Column(db.Float, nullable=False, default=0)
        settlement_method = db.Column(db.String(32), nullable=False)
        notes = db.Column(db.String(300))
        user_id = db.Column(db.Integer)

    class ReturnExchangeItem(db.Model):
        id = db.Column(db.Integer, primary_key=True)
        return_exchange_id = db.Column(db.Integer, nullable=False)
        original_sale_item_id = db.Column(db.Integer)
        product_id = db.Column(db.Integer, nullable=False)
        movement = db.Column(db.String(16), nullable=False)
        quantity = db.Column(db.Integer, nullable=False)
        unit_price = db.Column(db.Float, nullable=False)
        tax_rate = db.Column(db.Float, default=0)
        line_total = db.Column(db.Float, nullable=False)
        line_tax = db.Column(db.Float, default=0)

    class PaymentIntent(db.Model):
        id = db.Column(db.String(36), primary_key=True)
        order_id = db.Column(db.String(80), nullable=False, default='order')
        transaction_id = db.Column(db.String(128), nullable=False, default='transaction')
        branch_id = db.Column(db.Integer, nullable=False, default=1)
        user_id = db.Column(db.Integer, nullable=False, default=1)
        amount = db.Column(db.String(40), nullable=False, default='0.00')
        currency = db.Column(db.String(3), nullable=False, default='USD')
        status = db.Column(db.String(24), nullable=False)
        sale_transaction_id = db.Column(db.String(128))
        created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    def manager_or_boss_required(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            if session.get('role') not in ('manager', 'boss'):
                abort(401)
            return fn(*args, **kwargs)
        return wrapped

    models = {model.__name__: model for model in (
        Branch, Product, Category, WarehouseInventory, Supplier, Customer, User, Sale, SaleItem,
        Debt, DebtPayment, PurchaseOrder, PurchaseOrderItem, PurchaseInvoice, GoodsReceipt,
        ReturnExchange, ReturnExchangeItem, PaymentIntent, ResetAudit)}
    def record_audit_event(category, action, entity_type, entity_id=None, changes=None, **kwargs):
        row = ResetAudit(action=action, entity_id=str(entity_id) if entity_id is not None else None,
                         details={'category': category, 'entity_type': entity_type,
                                  'changes': changes or {}, **kwargs})
        db.session.add(row)
        return row
    models.update(get_currency_code=lambda: 'USD', manager_or_boss_required=manager_or_boss_required,
                  verify_password_hash=lambda stored, password: check_password_hash(stored, password),
                  record_audit_event=record_audit_event)
    service = register_accounting(app, db, models)
    with app.app_context():
        db.create_all()
        manager = User(username='manager', role='manager', password=generate_password_hash('manager-password'))
        main = Branch(name='Main Shop')
        second = Branch(name='Second Shop')
        customer = Customer(name='Credit Customer')
        supplier = Supplier(name='Supplier')
        db.session.add_all([manager, main, second, customer, supplier])
        db.session.flush()
        product = Product(name='Main Product', branch_id=main.id, stock=10,
                          cost=None if missing_cost else 5.50)
        other = Product(name='Second Product', branch_id=second.id, stock=2, cost=2.00)
        batch = WarehouseInventory(product_id=product.id, quantity=4, unit_cost=3.25, batch_number='B-1')
        debt = Debt(customer_id=customer.id, branch_id=main.id, amount=20, balance=20, status='pending')
        db.session.add_all([product, other, debt])
        db.session.flush()
        batch = WarehouseInventory(product_id=product.id, quantity=4, unit_cost=3.25, batch_number='B-1')
        db.session.add(batch)
        db.session.commit()
        for row in (manager, main, second, customer, supplier, product, other, batch, debt):
            db.session.refresh(row)
        db.session.expunge_all()
        fixture = dict(user=manager, branch=main, second=second, customer=customer, supplier=supplier,
                       product=product, other=other, batch=batch, debt=debt)
    return app, db, models, service, fixture


class AccountingTests(unittest.TestCase):
    def setUp(self):
        self.app, self.db, self.models, self.service, self.f = build_app()
        self.context = self.app.app_context()
        self.context.push()
        self.f = {name: self.db.session.merge(row) for name, row in self.f.items()}
        self.db.session.commit()
        self.today = self.service.today()
        self.client = self.app.test_client()
        with self.client.session_transaction() as current:
            current.update(user_id=self.f['user'].id, username='manager', role='manager',
                           branch_id=self.f['branch'].id)
        response = self.client.post('/api/accounting/setup', json={
            'key': str(uuid.uuid4()), 'confirm': True, 'stock_costs_reviewed': True,
            'opening_balances': [{'branch_id': None, 'account_code': 'CASH', 'debit': '100.00', 'credit': '0.00'},
                                 {'branch_id': self.f['branch'].id, 'account_code': 'CASH', 'debit': '25.00', 'credit': '0.00'}],
            'payables': []})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))

    def tearDown(self):
        self.db.session.remove()
        self.context.pop()

    def post(self, path, payload, *, status=200):
        response = self.client.post('/api/accounting' + path, json=payload)
        self.assertEqual(response.status_code, status, response.get_data(as_text=True))
        return response.get_json()

    def test_strict_money_and_missing_cost_activation(self):
        self.assertEqual(parse_money('999999999999.99'), 99_999_999_999_999)
        for value in (True, 1.25, '1.234', '-1.00', '1000000000000.00', 'NaN'):
            with self.subTest(value=value), self.assertRaises(AccountingError):
                parse_money(value)
        self.assertEqual(parse_money('-1.25', allow_negative=True), -125)
        app, db, _, service, fixture = build_app(missing_cost=True)
        with app.app_context():
            client = app.test_client()
            with client.session_transaction() as current:
                current.update(user_id=fixture['user'].id, role='manager', branch_id=fixture['branch'].id)
            response = client.post('/api/accounting/setup', json={
                'confirm': True, 'stock_costs_reviewed': True, 'opening_balances': [], 'payables': []})
            self.assertEqual(response.status_code, 409)
            self.assertIs(response.get_json()['retryable'], False)
            self.assertIsNone(service.config())
            db.session.remove()

    def test_payment_blockers_are_found_and_completion_uses_recovery_service(self):
        model = self.models['PaymentIntent']
        pending = model(id='paid-1', order_id='ORDER-1', transaction_id='SALE-1',
                        branch_id=self.f['branch'].id, user_id=self.f['user'].id,
                        amount='42.50', currency='USD', status='SUCCESS')
        resolved = model(id='paid-2', order_id='ORDER-2', transaction_id='SALE-2',
                         branch_id=self.f['branch'].id, user_id=self.f['user'].id,
                         amount='10.00', currency='USD', status='SUCCESS', sale_transaction_id='SALE-2')
        self.db.session.add_all([pending, resolved])
        self.db.session.commit()

        listed = self.client.get('/api/accounting/payment-blockers')
        self.assertEqual(listed.status_code, 200, listed.get_data(as_text=True))
        payments = listed.get_json()['payments']
        self.assertEqual([row['id'] for row in payments], ['paid-1'])
        self.assertEqual((payments[0]['branch'], payments[0]['cashier'], payments[0]['amount']),
                         ('Main Shop', 'manager', '42.50'))

        calls = []
        def complete(intent, *, manager_recovery=False):
            calls.append((intent.id, manager_recovery))
            intent.sale_transaction_id = intent.transaction_id
            self.db.session.commit()
            return jsonify(success=True, transaction_id=intent.transaction_id), 201
        self.app.extensions['payment_recovery'] = {'complete_intent': complete}
        response = self.client.post('/api/accounting/payment-blockers/paid-1/complete', json={})
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        self.assertEqual(calls, [('paid-1', True)])
        self.assertEqual(self.client.get('/api/accounting/payment-blockers').get_json()['payments'], [])

    def test_payment_blocker_completion_replays_resolved_capture_and_rejects_unknown(self):
        self.db.session.add(self.models['PaymentIntent'](
            id='resolved', status='SUCCESS', sale_transaction_id='SALE-X'))
        self.db.session.commit()
        calls = []
        def complete(intent, *, manager_recovery=False):
            calls.append((intent.id, manager_recovery))
            return jsonify(success=True, transaction_id=intent.sale_transaction_id, duplicate=True), 200
        self.app.extensions['payment_recovery'] = {'complete_intent': complete}

        replay = self.client.post('/api/accounting/payment-blockers/resolved/complete', json={})
        self.assertEqual(replay.status_code, 200, replay.get_data(as_text=True))
        self.assertIs(replay.get_json()['duplicate'], True)
        self.assertEqual(calls, [('resolved', True)])

        missing = self.client.post('/api/accounting/payment-blockers/missing/complete', json={})
        self.assertEqual(missing.status_code, 404)
        self.assertIs(missing.get_json()['retryable'], False)

    def test_payment_blockers_revalidate_persisted_manager_role(self):
        self.f['user'].role = 'cashier'
        self.db.session.commit()
        listed = self.client.get('/api/accounting/payment-blockers')
        self.assertEqual(listed.status_code, 403, listed.get_data(as_text=True))
        completed = self.client.post('/api/accounting/payment-blockers/missing/complete', json={})
        self.assertEqual(completed.status_code, 403, completed.get_data(as_text=True))

    def test_large_opening_splits_into_balanced_bounded_journals(self):
        app, db, _, service, fixture = build_app()
        with app.app_context():
            client = app.test_client()
            with client.session_transaction() as current:
                current.update(user_id=fixture['user'].id, role='manager', branch_id=fixture['branch'].id)
            payables = [{'supplier_id': fixture['supplier'].id, 'reference': f'OPEN-{index}',
                         'amount': '1.00'} for index in range(1000)]
            response = client.post('/api/accounting/setup', json={
                'key': str(uuid.uuid4()), 'confirm': True, 'stock_costs_reviewed': True,
                'opening_balances': [], 'payables': payables})
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
            journals = service.Journal.query.filter_by(source_type='opening').all()
            self.assertGreaterEqual(len(journals), 2)
            self.assertTrue(all(2 <= len(journal.lines) <= 1000 for journal in journals))
            self.assertEqual(service.Line.query.filter_by(account_code='AP').count(), 1000)
            for journal in journals:
                totals = {}
                for row in journal.lines:
                    totals[row.location_id] = totals.get(row.location_id, 0) + row.amount_minor
                self.assertTrue(all(total == 0 for total in totals.values()))
            db.session.remove()

    def test_opening_chunks_keep_balancing_equity_within_money_limits(self):
        app, db, models, service, fixture = build_app()
        with app.app_context():
            db.session.get(models['WarehouseInventory'], fixture['batch'].id).quantity = 0
            db.session.commit()
            client = app.test_client()
            with client.session_transaction() as current:
                current.update(user_id=fixture['user'].id, role='manager', branch_id=fixture['branch'].id)
            payables = [{'supplier_id': fixture['supplier'].id, 'reference': f'MAX-{index}',
                         'amount': '999999999999.99'} for index in range(2)]
            response = client.post('/api/accounting/setup', json={
                'key': str(uuid.uuid4()), 'confirm': True, 'stock_costs_reviewed': True,
                'opening_balances': [], 'payables': payables})
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
            journals = [journal for journal in service.Journal.query.filter_by(source_type='opening').all()
                        if any(row.account_code == 'AP' for row in journal.lines)]
            self.assertEqual(len(journals), 2)
            for journal in journals:
                self.assertEqual(len(journal.lines), 2)
                self.assertEqual(sum(row.amount_minor for row in journal.lines), 0)
                self.assertEqual(next(row.amount_minor for row in journal.lines
                                      if row.account_code == 'AP'), -99_999_999_999_999)
                self.assertEqual(next(row.amount_minor for row in journal.lines
                                      if row.account_code == 'OPENING_EQUITY'), 99_999_999_999_999)
            db.session.remove()

    def test_oversized_computed_opening_stock_is_rejected_before_setup(self):
        app, db, models, service, fixture = build_app()
        with app.app_context():
            product = db.session.get(models['Product'], fixture['product'].id)
            product.stock = 2147483647
            product.cost = 1000.00
            db.session.get(models['WarehouseInventory'], fixture['batch'].id).quantity = 0
            db.session.commit()
            client = app.test_client()
            with client.session_transaction() as current:
                current.update(user_id=fixture['user'].id, role='manager', branch_id=fixture['branch'].id)
            payload = {'key': str(uuid.uuid4()), 'confirm': True, 'stock_costs_reviewed': True,
                       'opening_balances': [], 'payables': []}
            for path in ('/api/accounting/opening', '/api/accounting/setup'):
                response = client.get(path) if path.endswith('/opening') else client.post(path, json=payload)
                self.assertEqual(response.status_code, 400, response.get_data(as_text=True))
                self.assertIn('supported money limit', response.get_json()['message'])
            self.assertIsNone(service.config())
            self.assertEqual(service.Layer.query.count(), 0)
            self.assertEqual(service.Journal.query.count(), 0)
            db.session.remove()

    def test_opening_statements_exports_and_permissions(self):
        opening = self.client.get('/api/accounting/opening').get_json()
        self.assertEqual(opening['unbilled_receipts'], '0.00')
        main = next(row for row in opening['locations'] if row['branch_id'] == self.f['branch'].id)
        self.assertEqual((main['stock_value'], main['receivables']), ('55.00', '20.00'))
        balance = self.client.get('/api/accounting/statements', query_string={
            'kind': 'balance-sheet', 'start': self.today.isoformat(), 'end': self.today.isoformat()}).get_json()
        self.assertEqual(balance['totals']['assets'], '217.00')
        self.assertEqual(balance['totals']['difference'], '0.00')
        for fmt, signature in (('pdf', b'%PDF'), ('xlsx', b'PK')):
            response = self.client.get('/api/accounting/statements/export', query_string={
                'kind': 'profit-loss', 'start': self.today.isoformat(), 'end': self.today.isoformat(), 'format': fmt,
                'pos_user_id': str(self.f['user'].id), 'pos_role': 'manager',
                'pos_branch_id': str(self.f['branch'].id)})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.data.startswith(signature))
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
        repeated = self.client.get('/api/accounting/statements/export', query_string=[
            ('kind', 'profit-loss'), ('start', self.today.isoformat()), ('end', self.today.isoformat()),
            ('format', 'pdf'), ('pos_user_id', str(self.f['user'].id)),
            ('pos_user_id', str(self.f['user'].id))])
        self.assertEqual(repeated.status_code, 400)
        anon = self.app.test_client()
        self.assertEqual(anon.get('/api/accounting/status').status_code, 401)
        with self.client.session_transaction() as current:
            current['role'] = 'cashier'
        self.assertEqual(self.client.get('/api/accounting/status').status_code, 401)

    def test_accounting_guide_pdf_download_before_and_after_activation(self):
        # Works before accounting activation (setup=True) on a fresh unconfigured app.
        fresh_app, _fresh_db, _fresh_service, _fresh_models, fresh_f = build_app()
        fresh_client = fresh_app.test_client()
        with fresh_client.session_transaction() as current:
            current['user_id'] = fresh_f['user'].id
            current['role'] = 'manager'
            current['username'] = fresh_f['user'].username
            current['branch_id'] = fresh_f['branch'].id
        for lang, expected_name in (
            ('en', 'Accounting_User_Guide_English.pdf'),
            ('my', 'Accounting_User_Guide_Burmese.pdf'),
            ('both', 'Accounting_User_Guide_English_Burmese.pdf'),
            (None, 'Accounting_User_Guide_English_Burmese.pdf'),
        ):
            qs = {'pos_user_id': str(fresh_f['user'].id), 'pos_role': 'manager'}
            if lang is not None:
                qs['lang'] = lang
            res = fresh_client.get('/api/accounting/guide/pdf', query_string=qs)
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.mimetype, 'application/pdf')
            self.assertTrue(res.data.startswith(b'%PDF'))
            self.assertIn('attachment;', res.headers['Content-Disposition'])
            self.assertIn(expected_name, res.headers['Content-Disposition'])
            self.assertEqual(res.headers['Cache-Control'], 'no-store')

        # Also works after activation on self.client and rejects invalid languages/anonymous access.
        ok = self.client.get('/api/accounting/guide/pdf', query_string={'lang': 'my'})
        self.assertEqual(ok.status_code, 200)
        self.assertTrue(ok.data.startswith(b'%PDF'))
        bad = self.client.get('/api/accounting/guide/pdf', query_string={'lang': 'fr'})
        self.assertEqual(bad.status_code, 400)
        anon = self.app.test_client()
        self.assertEqual(anon.get('/api/accounting/guide/pdf?lang=en').status_code, 401)

    def _sale(self, *, product=None, quantity=3, total=33, tax=3):
        product = product or self.f['product']
        sale = self.models['Sale'](transaction_id='S-' + uuid.uuid4().hex, branch_id=self.f['branch'].id,
            customer_id=self.f['customer'].id, user_id=self.f['user'].id, total=total, tax=tax,
            payment_method='cash', receipt_snapshot='{"items": []}')
        self.db.session.add(sale)
        self.db.session.flush()
        item = self.models['SaleItem'](sale_id=sale.id, product_id=product.id, quantity=quantity,
                                       price=10, tax=tax)
        self.db.session.add(item)
        product.stock -= quantity
        self.db.session.flush()
        return sale, item

    def test_fifo_sale_cost_and_original_allocation_return(self):
        sale, item = self._sale()
        self.service.post_sale(sale)
        self.db.session.commit()
        journal = self.service.Journal.query.filter_by(source_key=f'sale:{sale.id}').one()
        cogs = next(line for line in journal.lines if line.account_code == 'COGS')
        self.assertEqual(cogs.amount_minor, 1650)
        workflow = self.models['ReturnExchange'](workflow_id=str(uuid.uuid4()), mode='return',
            original_sale_id=sale.id, return_total=33, exchange_total=0, net_total=-33,
            refund_amount=33, collected_amount=0, settlement_method='cash', user_id=self.f['user'].id)
        self.db.session.add(workflow)
        self.db.session.flush()
        self.db.session.add(self.models['ReturnExchangeItem'](return_exchange_id=workflow.id,
            original_sale_item_id=item.id, product_id=item.product_id, movement='return', quantity=1,
            unit_price=10, line_total=30, line_tax=3))
        return_item = self.models['ReturnExchangeItem'].query.filter_by(return_exchange_id=workflow.id).one()
        self.f['product'].stock += 1
        self.service.post_return(workflow)
        self.db.session.commit()
        return_item.quantity = 2
        with self.assertRaises(AccountingError):
            self.db.session.commit()
        self.db.session.rollback()
        self.db.session.delete(return_item)
        with self.assertRaises(AccountingError):
            self.db.session.commit()
        self.db.session.rollback()
        item.price = 11
        with self.assertRaises(AccountingError):
            self.db.session.commit()
        self.db.session.rollback()
        self.db.session.delete(item)
        with self.assertRaises(AccountingError):
            self.db.session.commit()
        self.db.session.rollback()
        allocation = self.service.Allocation.query.filter_by(sale_item_id=item.id).one()
        self.assertEqual((allocation.returned, allocation.returned_minor), (1, 550))
        inventory = self.service.inventory_report(self.service.location(self.f['branch'].id).id)
        self.assertEqual(inventory['total_value'], '44.00')
        trial = self.client.get('/api/accounting/statements', query_string={
            'kind': 'trial-balance', 'start': self.today.isoformat(), 'end': self.today.isoformat()}).get_json()
        self.assertEqual(trial['totals']['difference'], '0.00')
        sale.total = 99
        with self.assertRaises(AccountingError):
            self.db.session.commit()
        self.db.session.rollback()
        self.db.session.delete(self.db.session.get(self.models['Sale'], sale.id))
        with self.assertRaises(AccountingError):
            self.db.session.commit()

    def test_document_only_sale_is_immutable(self):
        sale = self.models['Sale'](transaction_id='S-' + uuid.uuid4().hex, branch_id=self.f['branch'].id,
            customer_id=self.f['customer'].id, user_id=self.f['user'].id, total=0, tax=0,
            payment_method='cash', receipt_snapshot='{"items": []}')
        self.db.session.add(sale)
        self.db.session.flush()
        self.service.post_sale(sale)
        self.db.session.commit()
        self.assertIsNone(self.service.Journal.query.filter_by(source_key=f'sale:{sale.id}').first())
        self.assertIsNotNone(self.service.Document.query.filter_by(source_key=f'sale:{sale.id}').first())
        sale.total = 1
        with self.assertRaises(AccountingError):
            self.db.session.commit()
        self.db.session.rollback()
        self.db.session.delete(sale)
        with self.assertRaises(AccountingError):
            self.db.session.commit()
        self.db.session.rollback()

    def test_pre_activation_debt_payment_history_is_immutable_after_activation(self):
        app, db, models, service, fixture = build_app()
        with app.app_context():
            rows = {name: db.session.merge(row) for name, row in fixture.items()}
            db.session.add(models['DebtPayment'](debt_id=rows['debt'].id, customer_id=rows['customer'].id,
                amount=2, branch_id=rows['branch'].id, processed_by=rows['user'].id,
                payment_date=datetime.utcnow(), notes='Historical collection'))
            db.session.commit()
            client = app.test_client()
            with client.session_transaction() as current:
                current.update(user_id=rows['user'].id, role='manager', branch_id=rows['branch'].id)
            response = client.post('/api/accounting/setup', json={
                'key': str(uuid.uuid4()), 'confirm': True, 'stock_costs_reviewed': True,
                'opening_balances': [], 'payables': []})
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
            payment = models['DebtPayment'].query.one()
            payment.notes = 'Tampered history'
            with self.assertRaises(AccountingError):
                db.session.commit()
            db.session.rollback()
            db.session.delete(payment)
            with self.assertRaises(AccountingError):
                db.session.commit()
            db.session.rollback()
            db.session.remove()

    def test_only_customer_unlink_is_allowed_as_bulk_sale_update(self):
        sale, _ = self._sale()
        self.service.post_sale(sale)
        self.db.session.commit()
        document = self.service.Document.query.filter_by(source_key=f'sale:{sale.id}').one()
        self.assertEqual(document.snapshot['customer']['name'], 'Credit Customer')
        self.models['Sale'].query.filter_by(id=sale.id).update(
            {'customer_id': None}, synchronize_session=False)
        self.db.session.commit()
        self.assertIsNone(self.db.session.get(self.models['Sale'], sale.id).customer_id)
        self.assertEqual(document.snapshot['customer']['name'], 'Credit Customer')
        for values in ({'total': 99}, {'customer_id': None, 'total': 99}):
            with self.subTest(values=values), self.assertRaises(AccountingError):
                self.models['Sale'].query.filter_by(id=sale.id).update(values, synchronize_session=False)
            self.db.session.rollback()

    def test_legacy_return_requires_then_uses_reviewed_cost(self):
        sale, item = self._sale(quantity=0, total=0, tax=0)
        sale.payment_method = 'cash'
        workflow = self.models['ReturnExchange'](workflow_id=str(uuid.uuid4()), mode='return',
            original_sale_id=sale.id, return_total=10, exchange_total=0, net_total=-10,
            refund_amount=10, collected_amount=0, settlement_method='cash', user_id=self.f['user'].id)
        self.db.session.add(workflow)
        self.db.session.flush()
        self.db.session.add(self.models['ReturnExchangeItem'](return_exchange_id=workflow.id,
            original_sale_item_id=item.id, product_id=item.product_id, movement='return', quantity=1,
            unit_price=10, line_total=10, line_tax=0))
        self.f['product'].stock += 1
        with self.assertRaises(AccountingError):
            self.service.post_return(workflow)
        self.db.session.rollback()

        sale, item = self._sale(quantity=0, total=0, tax=0)
        workflow = self.models['ReturnExchange'](workflow_id=str(uuid.uuid4()), mode='return',
            original_sale_id=sale.id, return_total=10, exchange_total=0, net_total=-10,
            refund_amount=10, collected_amount=0, settlement_method='cash', user_id=self.f['user'].id)
        self.db.session.add(workflow)
        self.db.session.flush()
        self.db.session.add(self.models['ReturnExchangeItem'](return_exchange_id=workflow.id,
            original_sale_item_id=item.id, product_id=item.product_id, movement='return', quantity=1,
            unit_price=10, line_total=10, line_tax=0))
        self.f['product'].stock += 1
        self.service.post_return(workflow, legacy_costs={str(item.id): '5.50'})
        self.db.session.commit()
        layer = self.service.Layer.query.filter_by(source_key=f'return:{workflow.id}:{item.id}').first()
        self.assertIsNotNone(layer)
        self.assertEqual(layer.remaining_minor, 550)

    def test_central_transfer_preserves_fifo_cost(self):
        self.f['other'].stock += 2
        transfer = type('Transfer', (), dict(id=987, product_id=self.f['product'].id,
            target_product_id=self.f['other'].id, quantity=2, batch_number='B-1',
            branch_id=self.f['second'].id))()
        self.f['batch'].quantity = 2
        self.service.post_transfer(transfer)
        self.db.session.commit()
        central, shop = self.service.location(None), self.service.location(self.f['second'].id)
        self.assertEqual(self.service.inventory_report(central.id)['total_value'], '6.50')
        self.assertEqual(self.service.inventory_report(shop.id)['total_value'], '10.50')

    def test_inventory_adjustment_idempotency_and_fail_closed_stock(self):
        payload = {'key': 'adjust-1', 'date': self.today.isoformat(),
                   'location_id': self.service.location(self.f['branch'].id).id,
                   'product_id': self.f['product'].id, 'quantity': 2, 'unit_cost': '6.00',
                   'reason': 'Reviewed physical count'}
        result = self.post('/inventory/adjust', payload)
        self.assertEqual(result['quantity'], 12)
        self.assertTrue(self.post('/inventory/adjust', payload)['replayed'])
        self.post('/inventory/adjust', dict(payload, quantity=1), status=409)
        self.assertEqual(self.service.inventory_report()['total_value'], '84.00')
        self.f['product'].stock = 13
        with self.assertRaises(AccountingError):
            self.db.session.commit()
        self.db.session.rollback()

    def test_ai_product_stock_changes_post_fifo_and_preserve_omitted_stock(self):
        from ai_tools import AITools
        tools = AITools(self.db, self.models)
        tools.set_context({'user_id': self.f['user'].id, 'role': 'manager',
                           'branch_id': self.f['branch'].id})
        operations = self.service.Operation.query.count()
        catalog = tools.upsert_product('Main Product', price=12, cost=7.25,
                                       product_id=self.f['product'].id)
        self.assertTrue(catalog['success'], catalog)
        self.assertEqual(catalog['stock'], 10)
        self.assertNotIn('stock', catalog['changed_fields'])
        self.assertEqual(self.service.Operation.query.count(), operations)

        increased = tools.upsert_product('Main Product', price=12, cost=6,
                                         product_id=self.f['product'].id, stock=13)
        self.assertTrue(increased['success'], increased)
        self.assertEqual(increased['stock'], 13)
        adjusted = tools.adjust_product_stock(self.f['product'].id, 2, 'Reviewed count increase')
        self.assertTrue(adjusted['success'], adjusted)
        self.assertEqual(adjusted['new_stock'], 15)
        reduced = tools.adjust_product_stock(self.f['product'].id, -1, 'Reviewed count decrease')
        self.assertTrue(reduced['success'], reduced)
        self.assertEqual(reduced['new_stock'], 14)
        location = self.service.location(self.f['branch'].id)
        self.assertEqual(self.service.inventory_report(location.id)['total_value'], '79.50')
        journals = self.service.Journal.query.filter_by(source_type='stock-adjustment').order_by(
            self.service.Journal.id).all()
        self.assertEqual([next(line.amount_minor for line in journal.lines
                              if line.account_code == 'INVENTORY') for journal in journals],
                         [1800, 1200, -550])

        created = tools.upsert_product('AI Created', price=5, cost=2, stock=4)
        self.assertTrue(created['success'], created)
        self.assertEqual(created['stock'], 4)
        no_cost = tools.upsert_product('Needs Reviewed Cost', price=5)
        self.assertTrue(no_cost['success'], no_cost)
        failed = tools.upsert_product('Needs Reviewed Cost', price=5,
                                      product_id=no_cost['product_id'], stock=1)
        self.assertIn('reviewed cost', failed['error'])
        self.assertEqual(self.db.session.get(self.models['Product'], no_cost['product_id']).stock, 0)

    def test_stock_adjustment_rejects_inactive_shop(self):
        location = self.service.location(self.f['branch'].id)
        self.f['branch'].is_active = False
        with self.assertRaises(AccountingError) as caught:
            self.service.adjust_inventory({
                'key': 'inactive-shop', 'location_id': location.id,
                'product_id': self.f['product'].id, 'quantity': 1, 'unit_cost': '1.00',
                'date': self.today.isoformat(), 'reason': 'Inactive shop adjustment',
            })
        self.assertEqual(caught.exception.status, 403)
        self.db.session.rollback()

    def test_asset_depreciation_disposal_and_tamper_guard(self):
        base = {'key': 'asset-1', 'date': self.today.isoformat(),
                'location_id': self.service.location(None).id, 'name': 'Delivery van', 'category': 'Vehicles',
                'cost': '1200.00', 'salvage_value': '200.00', 'life_months': 120, 'paid_from': 'CASH'}
        asset = self.post('/assets', base)['asset']
        self.post(f'/assets/{asset["id"]}/depreciate', {
            'key': 'dep-1', 'date': self.today.isoformat(), 'amount': '100.00'})
        disposed = self.post(f'/assets/{asset["id"]}/dispose', {
            'key': 'dispose-1', 'date': self.today.isoformat(), 'proceeds': '500.00', 'paid_to': 'BANK'})['asset']
        self.assertEqual((disposed['status'], disposed['carrying_value']), ('disposed', '0.00'))
        row = self.db.session.get(self.service.Asset, asset['id'])
        row.name = 'Tampered'
        with self.assertRaises(AccountingError):
            self.db.session.commit()

    def test_payable_payment_idempotency_and_guard(self):
        bill = {'key': 'bill-1', 'date': self.today.isoformat(), 'supplier_id': self.f['supplier'].id,
                'reference': 'SUP-1', 'amount': '100.00', 'expense_account': 'RENT'}
        payable = self.post('/payables', bill)['payable']
        payment = {'key': 'pay-1', 'date': self.today.isoformat(), 'amount': '40.00', 'paid_from': 'CASH'}
        result = self.post(f'/payables/{payable["id"]}/pay', payment)
        self.assertEqual(result['payable']['balance'], '60.00')
        self.assertTrue(self.post(f'/payables/{payable["id"]}/pay', payment)['replayed'])
        self.post(f'/payables/{payable["id"]}/pay', dict(payment, amount='50.00'), status=409)
        self.assertEqual(self.service.Journal.query.filter_by(source_type='supplier-payment').count(), 1)
        row = self.db.session.get(self.service.Payable, payable['id'])
        row.balance_minor = 0
        with self.assertRaises(AccountingError):
            self.db.session.commit()

    def test_receivable_collection_posts_once_and_reconciles(self):
        self.f['debt'].due_date = self.today - timedelta(days=1)
        self.db.session.commit()
        payload = {'key': 'collect-1', 'date': self.today.isoformat(), 'amount': '5.00', 'paid_to': 'BANK'}
        result = self.post(f'/receivables/{self.f["debt"].id}/pay', payload)
        self.assertEqual(result['balance'], '15.00')
        self.assertEqual(self.f['debt'].status, 'overdue')
        self.assertTrue(self.post(f'/receivables/{self.f["debt"].id}/pay', payload)['replayed'])
        self.assertEqual(self.models['DebtPayment'].query.count(), 1)
        payment = self.models['DebtPayment'].query.one()
        self.assertEqual(self.f['debt'].balance, 15)
        self.f['debt'].balance = 14
        with self.assertRaises(AccountingError):
            self.db.session.commit()
        self.db.session.rollback()
        payment.amount = 4
        with self.assertRaises(AccountingError):
            self.db.session.commit()
        self.db.session.rollback()
        self.db.session.delete(payment)
        with self.assertRaises(AccountingError):
            self.db.session.commit()
        self.db.session.rollback()

    def test_ai_debt_payment_idempotency_quantizes_once_and_posts_collection(self):
        from ai_tools import AITools
        tools = AITools(self.db, self.models)
        tools.set_context({'user_id': self.f['user'].id, 'role': 'manager',
                           'branch_id': self.f['branch'].id})
        first = tools.record_debt_payment(self.f['debt'].id, '5.005', notes='Counter cash',
                                          idempotency_key='ai-collect-1')
        self.assertTrue(first['success'], first)
        self.assertEqual(first['amount_paid'], '5.01')
        self.assertEqual(first['remaining_balance'], 14.99)
        payment_id = first['payment_id']
        journal = self.service.Journal.query.filter_by(source_key='collection:ai-collect-1').one()
        self.assertEqual(journal.actor_id, self.f['user'].id)
        self.assertEqual(self.models['DebtPayment'].query.count(), 1)
        stored = self.service.Command.query.filter_by(key='debt-payment:ai-collect-1').one()
        self.assertEqual(stored.response, first)

        replay = tools.record_debt_payment(self.f['debt'].id, 5.005, notes='Counter cash',
                                           idempotency_key='ai-collect-1')
        self.assertTrue(replay['replayed'], replay)
        self.assertEqual(replay['payment_id'], payment_id)
        self.assertEqual(self.f['debt'].balance, 14.99)
        self.assertEqual(self.models['DebtPayment'].query.count(), 1)
        self.assertEqual(self.service.Journal.query.filter_by(source_type='collection').count(), 1)

        conflict = tools.record_debt_payment(self.f['debt'].id, '5.02', notes='Counter cash',
                                             idempotency_key='ai-collect-1')
        self.assertEqual(conflict['status_code'], 409)
        self.assertEqual(self.f['debt'].balance, 14.99)
        self.assertEqual(self.models['DebtPayment'].query.count(), 1)

        settled = tools.record_debt_payment(self.f['debt'].id, '14.99', idempotency_key='ai-collect-2')
        self.assertTrue(settled['success'], settled)
        self.assertEqual(settled['debt_status'], 'paid')
        self.assertTrue(tools.record_debt_payment(
            self.f['debt'].id, '5.005', notes='Counter cash',
            idempotency_key='ai-collect-1')['replayed'])
        self.assertEqual(self.models['DebtPayment'].query.count(), 2)
        self.assertEqual(self.f['debt'].balance, 0)
        self.assertEqual(sum(line.amount_minor for line in self.service.Journal.query.filter_by(
            source_type='collection').all()[0].lines), 0)

    def test_unkeyed_ai_debt_payment_posts_once_and_invalid_input_is_atomic(self):
        from ai_tools import AITools
        tools = AITools(self.db, self.models)
        tools.set_context({'user_id': self.f['user'].id, 'role': 'manager',
                           'branch_id': self.f['branch'].id})
        for amount in (True, 0, -1, 'NaN', '21.00'):
            with self.subTest(amount=amount):
                result = tools.record_debt_payment(self.f['debt'].id, amount)
                self.assertFalse(result['success'])
                self.assertEqual(self.f['debt'].balance, 20)
                self.assertEqual(self.models['DebtPayment'].query.count(), 0)
        result = tools.record_debt_payment(self.f['debt'].id, '5.00')
        self.assertTrue(result['success'], result)
        payment = self.db.session.get(self.models['DebtPayment'], result['payment_id'])
        journal = self.service.Journal.query.filter_by(source_key=f'collection:{payment.id}').one()
        self.assertEqual(journal.actor_id, self.f['user'].id)
        self.assertEqual(self.f['debt'].balance, 15)

    def test_manual_journal_reversal_and_irreversible_period_lock(self):
        location = self.service.location(None).id
        journal = self.post('/journals', {'key': 'journal-1', 'date': self.today.isoformat(), 'memo': 'Reviewed entry',
            'lines': [{'location_id': location, 'account_code': 'RENT', 'debit': '10.00', 'credit': '0.00'},
                      {'location_id': location, 'account_code': 'CASH', 'debit': '0.00', 'credit': '10.00'}]})['journal']
        self.post(f'/journals/{journal["id"]}/reverse', {'key': 'reverse-1', 'date': self.today.isoformat()})
        self.post(f'/journals/{journal["id"]}/reverse', {'key': 'reverse-2', 'date': self.today.isoformat()}, status=409)
        self.post('/period-lock', {'key': 'lock-1', 'through': self.today.isoformat()})
        self.post('/expenses', {'key': 'late', 'date': self.today.isoformat(), 'location_id': location,
            'account_code': 'RENT', 'amount': '1.00', 'paid_from': 'CASH', 'payee': 'Payee',
            'description': 'Locked period'}, status=409)
        self.post('/period-lock', {'key': 'unlock', 'through': '2020-01-01'}, status=409)

    def test_activation_balance_correction_is_audited_idempotent_and_preserves_cutover(self):
        config = self.service.config()
        original = (config.start_date, config.currency, config.activated_at)
        location = self.service.location(None).id
        payload = {'key': 'activation-cash-1', 'date': self.today.isoformat(), 'kind': 'balance',
                   'reason': 'Reviewed till cash omitted at cutover', 'location_id': location,
                   'account_code': 'CASH', 'debit': '12.34', 'credit': '0.00'}
        result = self.post('/activation-corrections', payload)
        self.assertEqual(result['kind'], 'balance')
        self.assertEqual(result['journal']['source_type'], 'activation-correction')
        self.assertEqual({line['account_code'] for line in result['journal']['lines']},
                         {'CASH', 'OPENING_EQUITY'})
        replay = self.post('/activation-corrections', payload)
        self.assertTrue(replay['replayed'])
        self.post('/activation-corrections', dict(payload, debit='13.00'), status=409)
        self.assertEqual(self.service.Journal.query.filter_by(source_type='activation-correction').count(), 1)
        self.assertEqual((config.start_date, config.currency, config.activated_at), original)
        for account in ('INVENTORY', 'AR', 'AP', 'GRNI', 'OPENING_EQUITY'):
            with self.subTest(account=account):
                rejected = dict(payload, key='reject-' + account, account_code=account)
                self.post('/activation-corrections', rejected, status=409)

    def test_activation_payable_correction_is_atomic_and_uses_opening_equity(self):
        payload = {'key': 'activation-payable-1', 'date': self.today.isoformat(), 'kind': 'payable',
                   'reason': 'Supplier statement arrived after cutover', 'supplier_id': self.f['supplier'].id,
                   'reference': 'MISSED-OPENING-1', 'amount': '45.67', 'due_date': '2020-01-01'}
        result = self.post('/activation-corrections', payload)
        self.assertEqual(result['payable']['invoice_date'], self.service.config().start_date.isoformat())
        self.assertEqual(result['payable']['balance'], '45.67')
        lines = {line['account_code']: (line['debit'], line['credit']) for line in result['journal']['lines']}
        self.assertEqual(lines['OPENING_EQUITY'], ('45.67', '0.00'))
        self.assertEqual(lines['AP'], ('0.00', '45.67'))
        before = (self.service.Payable.query.count(), self.service.Journal.query.count())
        duplicate = dict(payload, key='activation-payable-duplicate')
        self.post('/activation-corrections', duplicate, status=409)
        self.assertEqual((self.service.Payable.query.count(), self.service.Journal.query.count()), before)

    def test_activation_corrections_honor_period_lock_and_status_explains_reactivation(self):
        status = self.client.get('/api/accounting/status').get_json()
        self.assertIs(status['reactivation_required'], False)
        self.assertIs(status['activation_corrections_supported'], True)
        self.assertTrue(status['activated_at'])
        self.post('/period-lock', {'key': 'lock-before-correction', 'through': self.today.isoformat()})
        self.post('/activation-corrections', {
            'key': 'locked-correction', 'date': self.today.isoformat(), 'kind': 'balance',
            'reason': 'Must fail in locked period', 'location_id': self.service.location(None).id,
            'account_code': 'BANK', 'debit': '1.00', 'credit': '0.00'}, status=409)

    def reset_payload(self, **changes):
        payload = {'key': 'reset-1', 'username': 'manager', 'password': 'manager-password',
                   'confirmation': 'DELETE ALL ACCOUNTING', 'reason': 'Rebuild books after reviewed migration error'}
        payload.update(changes)
        return payload

    def test_complete_accounting_reset_is_boss_only_and_requires_exact_credentials(self):
        status = self.client.get('/api/accounting/status').get_json()
        self.assertIs(status['accounting_reset_allowed'], False)
        self.post('/reset', self.reset_payload(), status=403)
        self.f['user'].role = 'boss'
        self.db.session.commit()
        with self.client.session_transaction() as current:
            current['role'] = 'boss'
        status = self.client.get('/api/accounting/status').get_json()
        self.assertIs(status['accounting_reset_allowed'], True)
        for changes, expected in (({'password': 'wrong'}, 403), ({'username': 'Manager'}, 403),
                                  ({'confirmation': 'delete all accounting'}, 400), ({'reason': ''}, 400)):
            with self.subTest(changes=changes):
                self.post('/reset', self.reset_payload(**changes), status=expected)
                self.assertIsNotNone(self.service.config())

    def test_complete_accounting_reset_preserves_operational_records_and_audits_digest(self):
        self.f['user'].role = 'boss'
        self.db.session.commit()
        with self.client.session_transaction() as current:
            current['role'] = 'boss'
            current['username'] = 'stale-session-name'
        before = {name: self.models[name].query.count() for name in (
            'Product', 'WarehouseInventory', 'Debt', 'Supplier', 'Branch', 'User')}
        result = self.post('/reset', self.reset_payload())
        self.assertTrue(result['reset'])
        self.assertIsNone(self.service.config())
        for model in (self.service.Allocation, self.service.Layer, self.service.Line, self.service.Journal,
                      self.service.Document, self.service.Command, self.service.Asset, self.service.Payable,
                      self.service.Operation, self.service.Location, self.service.Config):
            self.assertEqual(model.query.count(), 0, model.__tablename__)
        self.assertEqual(before, {name: self.models[name].query.count() for name in before})
        audit = self.models['ResetAudit'].query.one()
        changes = audit.details['changes']
        self.assertEqual(audit.action, 'reset')
        self.assertEqual(audit.details['actor'], {
            'user_id': self.f['user'].id, 'username': 'manager',
            'role': 'boss', 'branch_id': None})
        self.assertEqual(changes['reason'], self.reset_payload()['reason'])
        self.assertRegex(changes['ledger_sha256'], r'^[0-9a-f]{64}$')
        self.assertGreater(changes['deleted_record_counts']['accounting_journal'], 0)
        self.assertEqual(changes['prior_activation']['currency'], 'USD')
        replay = self.post('/reset', self.reset_payload(key='reset-2'))
        self.assertTrue(replay['replayed'])
        self.assertEqual(self.models['ResetAudit'].query.count(), 1)

    def test_reset_audit_failure_is_atomic_and_surviving_records_can_reactivate(self):
        self.f['user'].role = 'boss'
        self.db.session.commit()
        with self.client.session_transaction() as current:
            current['role'] = 'boss'
        original_audit = self.service.ns['record_audit_event']
        self.service.ns['record_audit_event'] = lambda *args, **kwargs: None
        self.post('/reset', self.reset_payload(), status=503)
        self.assertIsNotNone(self.service.config())
        self.assertGreater(self.service.Journal.query.count(), 0)
        self.service.ns['record_audit_event'] = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError('audit failed'))
        with self.assertRaises(RuntimeError):
            self.client.post('/api/accounting/reset', json=self.reset_payload())
        self.assertIsNotNone(self.service.config())
        self.assertGreater(self.service.Journal.query.count(), 0)
        self.service.ns['record_audit_event'] = original_audit
        location = self.service.location(None).id
        manual = self.post('/journals', {
            'key': 'manual-before-reset', 'date': self.today.isoformat(), 'memo': 'Reversible entry',
            'lines': [
                {'location_id': location, 'account_code': 'CASH', 'debit': '5.00', 'credit': '0.00'},
                {'location_id': location, 'account_code': 'CAPITAL', 'debit': '0.00', 'credit': '5.00'},
            ]})
        self.post(f'/journals/{manual["journal"]["id"]}/reverse', {
            'key': 'reverse-before-reset', 'date': self.today.isoformat()})
        self.post('/reset', self.reset_payload())
        reactivated = self.client.post('/api/accounting/setup', json={
            'key': 'reactivate-after-reset', 'confirm': True, 'stock_costs_reviewed': True,
            'opening_balances': [], 'payables': []})
        self.assertEqual(reactivated.status_code, 200, reactivated.get_data(as_text=True))
        self.assertIsNotNone(self.service.config())
        self.assertGreater(self.service.Layer.query.count(), 0)

    def test_financial_tables_reject_direct_orm_and_sql_writes(self):
        layer = self.service.Layer.query.filter_by(source_key=f'opening:product:{self.f["product"].id}').one()
        layer.remaining -= 1
        with self.assertRaises(AccountingError):
            self.db.session.commit()
        self.db.session.rollback()
        for sql in ('UPDATE accounting_journal SET memo = \'tampered\'',
                    'DELETE FROM accounting_document',
                    'INSERT INTO accounting_command (key, fingerprint, response) VALUES (\'raw\', \'x\', \'{}\')'):
            with self.subTest(sql=sql), self.assertRaises(AccountingError):
                self.db.session.execute(text(sql))
                self.db.session.commit()
            self.db.session.rollback()
        self.db.session.add(self.service.Asset(location_id=self.service.location(None).id, name='Raw asset',
            category='Raw', acquired_on=self.today, cost_minor=100, salvage_minor=0,
            life_months=12, accumulated_minor=0, status='active'))
        with self.assertRaises(AccountingError):
            self.db.session.commit()

    def test_new_shop_location_and_unlayered_stock_fail_closed(self):
        branch = self.models['Branch'](name='New Shop', is_active=True)
        self.db.session.add(branch)
        product = self.models['Product'](name='New zero stock', branch_id=branch.id, stock=0, cost=1)
        self.db.session.add(product)
        self.db.session.flush()
        self.db.session.commit()
        self.assertIsNotNone(self.service.Location.query.filter_by(branch_id=branch.id).one())
        self.db.session.delete(branch)
        with self.assertRaises(AccountingError):
            self.db.session.commit()
        self.db.session.rollback()
        product.stock = 1
        with self.assertRaises(AccountingError):
            self.db.session.commit()
        self.db.session.rollback()

    def test_receipt_invoice_and_paid_or_unpaid_purchase_returns(self):
        po = self.models['PurchaseOrder']()
        self.db.session.add(po)
        self.db.session.flush()
        self.db.session.add(self.models['PurchaseOrderItem'](purchase_order_id=po.id, received_qty=2, unit_cost=3.25))
        batch = self.models['WarehouseInventory'](product_id=self.f['product'].id, quantity=2,
                                                  unit_cost=3.25, batch_number='B-2')
        self.db.session.add(batch)
        self.db.session.flush()
        receipt = self.models['GoodsReceipt'](purchase_order_id=po.id, number='GR-1', snapshot={
            'items': [{'product_id': batch.product_id, 'warehouse_inventory_id': batch.id,
                       'received_qty': 2, 'unit_cost': 3.25}]})
        self.db.session.add(receipt)
        self.db.session.flush()
        self.service.post_receipt(receipt)
        invoice = self.models['PurchaseInvoice'](purchase_order_id=po.id, supplier_id=self.f['supplier'].id,
            supplier_reference='SUP-2', invoice_date=self.today, total_minor=650, currency='USD',
            snapshot={'supplier_name': 'Supplier'})
        self.db.session.add(invoice)
        self.db.session.flush()
        with patch.object(self.service, 'today', return_value=self.today + timedelta(days=1)):
            self.service.post_invoice(invoice)
        self.db.session.commit()
        invoice_journal = self.service.Journal.query.filter_by(
            source_key=f'purchase-invoice:{po.id}').one()
        self.assertEqual(invoice_journal.date, invoice.invoice_date)
        line = self.models['PurchaseOrderItem'].query.filter_by(purchase_order_id=po.id).one()
        for row, field, value in ((line, 'unit_cost', 4), (receipt, 'number', 'GR-TAMPERED'),
                                  (batch, 'unit_cost', 4), (invoice, 'supplier_reference', 'SUP-TAMPERED')):
            setattr(row, field, value)
            with self.assertRaises(AccountingError):
                self.db.session.commit()
            self.db.session.rollback()
        payable = self.service.Payable.query.filter_by(source_key=f'purchase-invoice:{po.id}').one()
        payload = {'key': 'return-1', 'date': self.today.isoformat(), 'payable_id': payable.id,
                   'items': [{'warehouse_inventory_id': batch.id, 'quantity': 1}], 'reason': 'Damaged goods'}
        result = self.post('/purchase-returns', payload)
        self.assertEqual(result['total'], '3.25')
        self.assertEqual(payable.balance_minor, 325)
        self.post(f'/payables/{payable.id}/pay', {
            'key': 'pay-purchase', 'date': self.today.isoformat(), 'amount': '3.25', 'paid_from': 'CASH'})
        self.post('/purchase-returns', dict(payload, key='return-2', paid_to='BANK'))
        self.assertEqual(payable.balance_minor, 0)
        self.assertEqual(batch.quantity, 0)
        self.post('/purchase-returns', dict(payload, key='return-3'), status=409)
        batch.unit_cost = 9
        with self.assertRaises(AccountingError):
            self.db.session.commit()
        self.db.session.rollback()
        trial = self.client.get('/api/accounting/statements', query_string={
            'kind': 'trial-balance', 'start': self.today.isoformat(), 'end': self.today.isoformat()}).get_json()
        self.assertEqual(trial['totals']['difference'], '0.00')

    def test_stored_float_noise_on_receivables_does_not_crash(self):
        app, db, models, service, f = build_app()
        with app.app_context():
            noisy = models['Debt'](
                customer_id=f['customer'].id, branch_id=f['branch'].id,
                amount=100.1, balance=66.72999999999999, status='partial',
            )
            dust = models['Debt'](
                customer_id=f['customer'].id, branch_id=f['branch'].id,
                amount=10.3, balance=1e-14, status='partial',
            )
            db.session.add_all([noisy, dust])
            db.session.commit()
            noisy_id = noisy.id
            client = app.test_client()
            with client.session_transaction() as current:
                current.update(user_id=f['user'].id, username='manager', role='manager', branch_id=f['branch'].id)

            preview = client.get('/api/accounting/opening').get_json()
            branch_preview = next(item for item in preview['locations'] if item['branch_id'] == f['branch'].id)
            # Fixture already has one debt of 20.00 + noisy 66.73 (dust 1e-14 rounds to 0.00) = 86.73
            self.assertEqual(branch_preview['receivables'], '86.73')

            setup_resp = client.post('/api/accounting/setup', json={
                'key': str(uuid.uuid4()), 'confirm': True, 'stock_costs_reviewed': True,
                'opening_balances': [], 'payables': [],
            })
            self.assertEqual(setup_resp.status_code, 200, setup_resp.get_data(as_text=True))

            receivables = client.get('/api/accounting/receivables').get_json()
            ids = {item['id']: item for item in receivables['items']}
            self.assertIn(noisy_id, ids)
            self.assertNotIn(dust.id, ids)
            self.assertEqual(ids[noisy_id]['amount'], '100.10')
            self.assertEqual(ids[noisy_id]['balance'], '66.73')

            de = client.get('/api/accounting/double-entry', query_string={
                'voucher_type': 'receivable', 'voucher_id': noisy_id,
            })
            self.assertEqual(de.status_code, 200)
            self.assertIn('66.73', de.get_json()['voucher']['subtitle'])

            pay_resp = client.post(f'/api/accounting/receivables/{noisy_id}/pay', json={
                'key': 'collect-noisy', 'date': service.today().isoformat(),
                'amount': '66.73', 'paid_to': 'CASH',
            })
            self.assertEqual(pay_resp.status_code, 200, pay_resp.get_data(as_text=True))
            self.assertEqual(pay_resp.get_json()['balance'], '0.00')

    def test_coupon_covering_tax_never_books_negative_sales_or_phantom_tax(self):
        loc_a = self.service.location(self.f['branch'].id).id
        # 100% fixed coupon covers both subtotal and pre-coupon tax -> total = 0.00, tax = 5.00
        free_sale = self.models['Sale'](
            transaction_id='COUPON-FREE-1', total=0.0, tax=5.0,
            payment_method='cash', branch_id=self.f['branch'].id,
        )
        self.db.session.add(free_sale)
        self.db.session.flush()
        self.db.session.add(self.models['SaleItem'](
            sale_id=free_sale.id, product_id=self.f['product'].id, quantity=1, price=100.0, tax=5.0,
        ))
        self.f['product'].stock -= 1
        self.service.post_sale(free_sale)
        self.db.session.commit()

        # Partial coupon leaves total = 2.00 < pre-coupon tax = 5.00
        partial_sale = self.models['Sale'](
            transaction_id='COUPON-PARTIAL-1', total=2.0, tax=5.0,
            payment_method='cash', branch_id=self.f['branch'].id,
        )
        self.db.session.add(partial_sale)
        self.db.session.flush()
        self.db.session.add(self.models['SaleItem'](
            sale_id=partial_sale.id, product_id=self.f['product'].id, quantity=1, price=100.0, tax=5.0,
        ))
        self.f['product'].stock -= 1
        self.service.post_sale(partial_sale)
        self.db.session.commit()

        pl = self.client.get('/api/accounting/statements', query_string={
            'kind': 'profit-loss', 'location_id': loc_a,
            'start': self.today.isoformat(), 'end': self.today.isoformat(),
        }).get_json()
        sales_row = next(row for row in pl['rows'] if row['code'] == 'SALES')
        self.assertEqual(sales_row['amount'], '0.00')

        bs = self.client.get('/api/accounting/statements', query_string={
            'kind': 'balance-sheet', 'location_id': loc_a,
            'start': self.today.isoformat(), 'end': self.today.isoformat(),
        }).get_json()
        tax_row = next(row for row in bs['rows'] if row['code'] == 'TAX_PAYABLE')
        self.assertEqual(tax_row['amount'], '2.00')
        self.assertEqual(bs['totals']['difference'], '0.00')

    def test_collection_replay_matches_existing_collection_journal(self):
        debt = self.f['debt']
        # Simulate a collection already posted via POS Debts workflow with key 'shared-col-key'
        payment = self.models['DebtPayment'](
            debt_id=debt.id, customer_id=self.f['customer'].id, amount=10.0, branch_id=self.f['branch'].id,
        )
        payment._accounting_key = 'shared-col-key'
        payment._accounting_date = self.today
        payment._accounting_account = 'CASH'
        debt.balance = 10.0
        debt.status = 'partial'
        self.db.session.add(payment)
        self.db.session.flush()
        self.service.post_collection(payment)
        self.db.session.commit()

        # Replaying the exact same collection key via Accounting API must replay instead of 409
        replay = self.post(f'/receivables/{debt.id}/pay', {
            'key': 'shared-col-key', 'date': self.today.isoformat(), 'amount': '10.00', 'paid_to': 'CASH',
        })
        self.assertTrue(replay.get('replayed'))

    def test_zero_cost_stock_adjustment_respects_period_lock_and_status_today_and_reversed_by(self):
        loc_a = self.service.location(self.f['branch'].id).id
        status = self.client.get('/api/accounting/status').get_json()
        self.assertEqual(status['today'], self.today.isoformat())

        exp = self.post('/expenses', {
            'key': 'exp-rev-1', 'date': self.today.isoformat(), 'location_id': loc_a,
            'account_code': 'RENT', 'amount': '10.00', 'paid_from': 'CASH',
            'payee': 'Landlord', 'description': 'Shop rent',
        })
        exp_id = exp['journal']['id']
        rev = self.post(f'/journals/{exp_id}/reverse', {
            'key': 'rev-exp-1', 'date': self.today.isoformat(),
        })
        rev_id = rev['journal']['id']

        journals = self.client.get('/api/accounting/journals').get_json()['items']
        exp_journal = next(item for item in journals if item['id'] == exp_id)
        self.assertEqual(exp_journal['reversed_by'], rev_id)

        expenses = self.client.get('/api/accounting/expenses').get_json()['items']
        exp_row = next(item for item in expenses if item['id'] == exp_id)
        self.assertEqual(exp_row['reversed_by'], rev_id)

        # Lock today and verify zero-cost stock adjustment is still blocked by period lock
        self.post('/period-lock', {'key': 'lock-today', 'through': self.today.isoformat()})
        self.post('/inventory/adjust', {
            'key': 'adj-zero-locked', 'date': self.today.isoformat(),
            'location_id': loc_a, 'product_id': self.f['product'].id,
            'quantity': 1, 'unit_cost': '0.00', 'reason': 'Zero cost promo item',
        }, status=409)


if __name__ == '__main__':
    unittest.main()
