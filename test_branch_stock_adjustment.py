"""Tests for Branch Stock Adjustment (Excel) and Product creation date display.

Run via: python run_tests.py test_branch_stock_adjustment.py
"""
import io
import json
import sys
import types
import unittest

import xlsxwriter

try:
    import pandas  # noqa: F401
except ValueError:
    sys.modules['pandas'] = types.ModuleType('pandas')

import app as pos_app
from product_import import _xlsx


def make_workbook(rows):
    output = io.BytesIO()
    book = xlsxwriter.Workbook(output, {'in_memory': True})
    sheet = book.add_worksheet('Branch Stock')
    for idx, row in enumerate(rows):
        sheet.write_row(idx, 0, row)
    book.close()
    return output.getvalue()


class BranchStockAdjustmentTestCase(unittest.TestCase):
    def setUp(self):
        self.app = pos_app.app
        self.app.config['TESTING'] = True
        self.client = self.app.test_client()
        with self.app.app_context():
            pos_app.db.drop_all()
            pos_app.db.create_all()
            branch = pos_app.Branch(code='MAIN', name='Main Branch', is_active=True)
            pos_app.db.session.add(branch)
            pos_app.db.session.flush()
            self.branch_id = branch.id

            manager = pos_app.User(username='mgr', password='unused', role='manager', branch_id=branch.id)
            cashier = pos_app.User(username='cash1', password='unused', role='cashier', branch_id=branch.id)
            pos_app.db.session.add_all([manager, cashier])

            p1 = pos_app.Product(
                name='Green Tea', barcode='200001', sku='SKU-GT', product_number='GT000001',
                price=5000, cost=2500, stock=20, branch_id=branch.id,
            )
            p2 = pos_app.Product(
                name='Black Coffee', barcode='200002', sku='SKU-BC', product_number='BC000001',
                price=7000, cost=4000, stock=15, branch_id=branch.id,
            )
            pos_app.db.session.add_all([p1, p2])
            pos_app.db.session.commit()
            self.p1_id = p1.id
            self.p2_id = p2.id
            self.manager_id = manager.id
            self.cashier_id = cashier.id

    def login_as(self, role='manager'):
        with self.client.session_transaction() as sess:
            sess['user_id'] = self.manager_id if role == 'manager' else self.cashier_id
            sess['username'] = 'mgr' if role == 'manager' else 'cash1'
            sess['role'] = role
            sess['branch_id'] = self.branch_id

    def post_adj(self, path, content, token=None, reason=''):
        data = {
            'file': (io.BytesIO(content), 'branch_count.xlsx'),
            'mapping': json.dumps({}),
            'reason': reason,
        }
        if token is not None:
            data['preview_token'] = token
        return self.client.post(path, data=data, content_type='multipart/form-data')

    def test_product_creation_date_in_api(self):
        self.login_as('manager')
        res = self.client.get('/api/products?view=management')
        self.assertEqual(res.status_code, 200)
        payload = res.get_json()
        items = payload['items'] if isinstance(payload, dict) else payload
        self.assertGreaterEqual(len(items), 2)
        for item in items:
            self.assertTrue(item.get('created_at'))
            self.assertTrue(item.get('created_at_local'))

    def test_template_and_counted_plus_delta_adjustment(self):
        self.login_as('cashier')
        self.assertEqual(self.client.get('/api/products/stock-adjustment/template').status_code, 403)

        self.login_as('manager')
        dl = self.client.get('/api/products/stock-adjustment/template?include_products=1')
        self.assertEqual(dl.status_code, 200)
        rows, _ = _xlsx(dl.data)
        self.assertEqual(len(rows), 3)

        # Counted stock 12 for p1 (-8), signed Qty Adjustment +5 for p2 (15 -> 20)
        sheet = make_workbook([
            ['Product ID', 'Barcode', 'Counted Stock', 'Qty Adjustment', 'Reason'],
            [str(self.p1_id), '200001', 12, '', 'Damaged cans'],
            [str(self.p2_id), '200002', '', '+5', 'Found box in backroom'],
        ])
        prev = self.post_adj('/api/products/stock-adjustment/preview', sheet, reason='Monthly count').get_json()
        self.assertTrue(prev['success'], prev)
        self.assertEqual(prev['preview']['summary'], {'increase': 1, 'decrease': 1, 'skip': 0, 'error': 0, 'net_delta': -3})

        comm = self.post_adj('/api/products/stock-adjustment/commit', sheet, token=prev['preview_token'], reason='Monthly count').get_json()
        self.assertTrue(comm['success'], comm)
        self.assertIn('commit', comm)

        with self.app.app_context():
            self.assertEqual(pos_app.db.session.get(pos_app.Product, self.p1_id).stock, 12)
            self.assertEqual(pos_app.db.session.get(pos_app.Product, self.p2_id).stock, 20)

        hist = self.client.get('/api/products/stock-adjustment/commits').get_json()
        self.assertTrue(hist['success'])
        self.assertEqual(len(hist['commits']), 1)
        detail = self.client.get(f"/api/products/stock-adjustment/commits/{hist['commits'][0]['id']}").get_json()
        self.assertTrue(detail['success'])
        self.assertEqual(len(detail['commit']['diff']), 2)

    def test_accounting_fifo_reconciliation_on_branch_adjustment(self):
        self.login_as('manager')
        with self.app.app_context():
            pos_app.db.accounting.activate({
                'activation_date': '2026-01-15',
                'currency': 'MMK',
                'cash_opening': '0',
                'bank_opening': '0',
                'confirm': True,
                'stock_costs_reviewed': True,
            })
            pos_app.db.session.commit()

        # Reduce p1 by -4 (20 -> 16) and increase p2 by +3 (15 -> 18)
        sheet = make_workbook([
            ['Product ID', 'Qty Adjustment', 'Unit Cost', 'Reason'],
            [str(self.p1_id), -4, '', 'Shrinkage'],
            [str(self.p2_id), 3, 4100, 'Found stock'],
        ])
        prev = self.post_adj('/api/products/stock-adjustment/preview', sheet).get_json()
        self.assertTrue(prev['success'], prev)
        self.assertEqual(prev['preview']['summary']['error'], 0)

        comm = self.post_adj('/api/products/stock-adjustment/commit', sheet, token=prev['preview_token']).get_json()
        self.assertTrue(comm['success'], comm)

        with self.app.app_context():
            loc = pos_app.db.accounting.location(self.branch_id)
            p1 = pos_app.db.session.get(pos_app.Product, self.p1_id)
            p2 = pos_app.db.session.get(pos_app.Product, self.p2_id)
            self.assertEqual(p1.stock, 16)
            self.assertEqual(p2.stock, 18)
            p1_layers = pos_app.db.accounting.Layer.query.filter_by(product_id=self.p1_id, location_id=loc.id).all()
            p2_layers = pos_app.db.accounting.Layer.query.filter_by(product_id=self.p2_id, location_id=loc.id).all()
            self.assertEqual(sum(l.remaining for l in p1_layers), 16)
            self.assertEqual(sum(l.remaining for l in p2_layers), 18)


if __name__ == '__main__':
    unittest.main()
