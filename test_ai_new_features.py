"""Regression tests for Loli's updated software knowledge and new read-only tools."""

import json
import unittest
from datetime import datetime, date

import ai_tools
import agent_orchestrator


NEW_TOOL_NAMES = (
    'get_shift_summary',
    'get_shift_details',
    'get_ledger_status',
    'get_financial_statement',
    'get_fifo_inventory_valuation',
    'get_inventory_reminders',
    'compare_branch_catalogs',
    'get_catalog_version_history',
    'get_goods_receipts',
    'get_purchase_invoices',
    'get_receipt_profile',
)


class TestAINewFeaturesContract(unittest.TestCase):
    def test_all_new_tools_are_registered_and_read_only(self):
        for name in NEW_TOOL_NAMES:
            self.assertIn(name, ai_tools.TOOL_METADATA)
            self.assertIn(name, ai_tools.TOOL_SCHEMAS)
            self.assertIn(name, ai_tools.TOOL_OUTPUT_HINTS)
            self.assertFalse(ai_tools.TOOL_METADATA[name]['mutates'], name)

    def test_all_new_tools_are_routed_in_tool_categories(self):
        categorized = {
            tool
            for cat in agent_orchestrator.TOOL_CATEGORIES.values()
            for tool in cat['tools']
        }
        for name in NEW_TOOL_NAMES:
            self.assertIn(name, categorized, f'{name} missing from TOOL_CATEGORIES')

    def test_system_prompt_covers_shipped_features(self):
        prompt = agent_orchestrator.SYSTEM_PROMPT.lower()
        for phrase in (
            'cashier shifts',
            'blind',
            'accrual accounting',
            'fifo',
            'moq',
            'difference monitor',
            'mini version control',
            'goods receipt',
            'purchase invoice',
            'receipt profile',
            'hold & resume',
            'offline checkout recovery',
            'myanmyanpay',
            'email two-factor authentication',
        ):
            self.assertIn(phrase, prompt, f'SYSTEM_PROMPT missing knowledge of {phrase!r}')


class TestAINewToolsLiveExecution(unittest.TestCase):
    def setUp(self):
        from app import (
            app, db, AI_MODELS, Branch, Product, User, CashierShift,
            Supplier, PurchaseOrder, GoodsReceipt, PurchaseInvoice, CatalogCommit,
        )
        self.app = app
        self.db = db
        self.AI_MODELS = AI_MODELS
        self.Branch = Branch
        self.Product = Product
        self.User = User
        self.CashierShift = CashierShift
        self.Supplier = Supplier
        self.PurchaseOrder = PurchaseOrder
        self.GoodsReceipt = GoodsReceipt
        self.PurchaseInvoice = PurchaseInvoice
        self.CatalogCommit = CatalogCommit

        self.ctx = app.app_context()
        self.ctx.push()
        db.create_all()

        self.branch_a = Branch.query.filter_by(is_default=True).first()
        if not self.branch_a:
            self.branch_a = Branch(name='Main Branch', code='MAIN', is_active=True, is_default=True)
            db.session.add(self.branch_a)
            db.session.flush()

        self.branch_b = Branch.query.filter_by(code='BRB').first()
        if not self.branch_b:
            self.branch_b = Branch(name='Branch B', code='BRB', is_active=True, is_default=False)
            db.session.add(self.branch_b)
            db.session.flush()

        self.manager = User.query.filter_by(username='ai_new_mgr').first()
        if not self.manager:
            from werkzeug.security import generate_password_hash
            self.manager = User(
                username='ai_new_mgr',
                role='manager',
                branch_id=self.branch_a.id,
                password=generate_password_hash('TestPass123!'),
            )
            db.session.add(self.manager)
            db.session.flush()

        db.session.commit()
        self.tools = ai_tools.create_tools_instance(db, AI_MODELS)
        self.tools.set_context({
            'branch_id': self.branch_a.id,
            'user_id': self.manager.id,
            'role': 'manager',
        })

    def tearDown(self):
        self.db.session.rollback()
        self.ctx.pop()

    def test_shift_summary_and_details(self):
        shift = self.CashierShift(
            shift_number='SHF-TEST-001',
            user_id=self.manager.id,
            branch_id=self.branch_a.id,
            status='open',
            opening_cash=50000.0,
            opened_at=datetime.utcnow(),
            opening_notes='Morning float',
        )
        self.db.session.add(shift)
        self.db.session.commit()

        summary = self.tools.get_shift_summary(status='open')
        self.assertNotIn('error', summary)
        self.assertGreaterEqual(summary['summary']['open_count'], 1)
        self.assertTrue(any(s['shift_number'] == 'SHF-TEST-001' for s in summary['shifts']))

        details = self.tools.get_shift_details(shift_number='SHF-TEST-001')
        self.assertNotIn('error', details)
        self.assertEqual(details['shift_number'], 'SHF-TEST-001')
        self.assertEqual(details['status'], 'open')

    def test_accounting_tools_handle_status_cleanly(self):
        status = self.tools.get_ledger_status()
        self.assertIn('activated', status)
        if not status['activated']:
            stmt = self.tools.get_financial_statement(statement_type='profit-loss')
            self.assertIn('error', stmt)
            fifo = self.tools.get_fifo_inventory_valuation()
            self.assertIn('error', fifo)

    def test_inventory_reminders_and_catalog_diff_and_history(self):
        prod_a = self.Product(
            name='MOQ Test Cola',
            barcode='888111222333',
            sku='COLA-A',
            price=1500.0,
            cost=1000.0,
            stock=2,
            reorder_point=10,
            reorder_quantity=20,
            reorder_enabled=True,
            branch_id=self.branch_a.id,
        )
        prod_b = self.Product(
            name='Branch B Exclusive Tea',
            barcode='888111222444',
            sku='TEA-B',
            price=2000.0,
            cost=1200.0,
            stock=15,
            branch_id=self.branch_b.id,
        )
        commit = self.CatalogCommit(
            commit_hash='abc12345',
            kind='import',
            scope='current',
            branch_id=self.branch_a.id,
            target_branch_ids_json=json.dumps([self.branch_a.id]),
            message='Initial test catalog import',
            author_user_id=self.manager.id,
            author_username='ai_new_mgr',
            source_filename='catalog.xlsx',
            summary_json=json.dumps({'created': 1, 'updated': 0}),
            before_snapshot_blob=b'{}',
            after_snapshot_blob=b'{}',
        )
        self.db.session.add_all([prod_a, prod_b, commit])
        self.db.session.commit()

        rem = self.tools.get_inventory_reminders()
        self.assertNotIn('error', rem)
        self.assertTrue(any(i['name'] == 'MOQ Test Cola' for i in rem['items']))

        diff = self.tools.compare_branch_catalogs(comparison_branch_ids=[self.branch_b.id])
        self.assertNotIn('error', diff)
        self.assertGreaterEqual(diff['total_matching_differences'], 1)
        self.assertTrue(any(d['name'] == 'Branch B Exclusive Tea' for d in diff['differences']))

        hist = self.tools.get_catalog_version_history(scope='current')
        self.assertNotIn('error', hist)
        self.assertTrue(any(c['commit_hash'] == 'abc12345' for c in hist['commits']))

    def test_goods_receipts_purchase_invoices_and_receipt_profile(self):
        supplier = self.Supplier(name='Test Invoice Supplier')
        self.db.session.add(supplier)
        self.db.session.flush()

        po = self.PurchaseOrder(
            po_number='PO-TEST-900',
            supplier_id=supplier.id,
            status='received',
            total_amount=50000.0,
        )
        self.db.session.add(po)
        self.db.session.flush()

        grn = self.GoodsReceipt(
            number='GRN-TEST-900',
            purchase_order_id=po.id,
            actor_id=self.manager.id,
            created_at=datetime.utcnow(),
            snapshot={'po_number': 'PO-TEST-900', 'supplier_name': supplier.name, 'items': [{'product_name': 'Item 1', 'quantity': 5}]},
        )
        inv = self.PurchaseInvoice(
            purchase_order_id=po.id,
            supplier_id=supplier.id,
            supplier_reference='INV-SUP-900',
            invoice_date=date.today(),
            total_minor=5000000,
            currency='MMK',
            actor_id=self.manager.id,
            created_at=datetime.utcnow(),
            snapshot={'po_number': 'PO-TEST-900', 'supplier_name': supplier.name, 'items': []},
        )
        self.db.session.add_all([grn, inv])
        self.db.session.commit()

        grns = self.tools.get_goods_receipts(po_number='PO-TEST-900')
        self.assertEqual(grns['total_receipts'], 1)
        self.assertEqual(grns['receipts'][0]['number'], 'GRN-TEST-900')

        invs = self.tools.get_purchase_invoices(search='INV-SUP-900')
        self.assertEqual(invs['total_invoices'], 1)
        self.assertEqual(invs['invoices'][0]['supplier_reference'], 'INV-SUP-900')
        self.assertEqual(invs['invoices'][0]['total_amount'], '50,000.00')

        profile = self.tools.get_receipt_profile()
        self.assertNotIn('error', profile)
        self.assertEqual(profile['branch_id'], self.branch_a.id)
        self.assertIn('paper_size', profile)
        self.assertIn('receipt_customization', profile)

    def test_result_formatting_renders_clean_summaries(self):
        orch = agent_orchestrator.AgentOrchestrator(self.db, self.AI_MODELS)
        samples = [
            ('get_shift_summary', {'summary': {'open_count': 1, 'closed_count': 2, 'today_count': 1}, 'shifts': []}),
            ('get_shift_details', {'shift_number': 'SHF-1', 'username': 'mgr', 'status': 'open', 'opening_cash': '10,000.00', 'expected_cash': '15,000.00', 'total_sales': '5,000.00', 'sales_count': 2, 'cash_received_total': '5,000.00', 'change_given_total': '0.00', 'cash_refunds_total': '0.00'}),
            ('get_ledger_status', {'activated': False, 'message': 'Activate in Accounting tab.'}),
            ('get_financial_statement', {'title': 'Profit and loss', 'currency': 'MMK', 'start_date': '2026-12-01', 'end_date': '2026-12-10', 'scope': 'active_branch', 'totals': {'net_profit': '1000.00'}, 'rows': []}),
            ('get_fifo_inventory_valuation', {'scope': 'active_branch', 'total_quantity': 10, 'total_value': '25,000.00', 'items': []}),
            ('get_inventory_reminders', {'summary': {'low_stock_count': 0, 'out_of_stock_count': 0}, 'email': {'enabled': True, 'ready': False}, 'items': []}),
            ('compare_branch_catalogs', {'target_branch_name': 'Main Branch', 'summary': {'missing_from_target': 1, 'missing_from_comparisons': 0, 'needs_review': 0}, 'differences': []}),
            ('get_catalog_version_history', {'total_commits': 0, 'commits': []}),
            ('get_goods_receipts', {'total_receipts': 0, 'receipts': []}),
            ('get_purchase_invoices', {'total_invoices': 0, 'invoices': []}),
            ('get_receipt_profile', {'branch_name': 'Main Branch', 'branch_code': 'MAIN', 'paper_size': '80MM', 'has_custom_override': False, 'receipt_customization': {'brand_name': 'Parrot POS'}}),
        ]
        for func_name, payload in samples:
            text = orch._format_tool_results_for_user(
                [{'function_name': func_name, 'result': payload, 'error': None}],
                'show summary',
            )
            self.assertTrue(text.strip(), f'Empty formatted output for {func_name}')
            self.assertNotIn('{"', text, f'Raw JSON leaked for {func_name}')


if __name__ == '__main__':
    unittest.main()
