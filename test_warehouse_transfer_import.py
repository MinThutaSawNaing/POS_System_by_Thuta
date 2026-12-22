"""Warehouse-to-branch bulk transfer Excel template export & import tests.

Run via: python run_tests.py test_warehouse_transfer_import.py
"""
import importlib.util
import io
import json
import shutil
import sys
import tempfile
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from flask import Flask
import xlsxwriter

try:
    import pandas  # noqa: F401
except ValueError:
    sys.modules['pandas'] = types.ModuleType('pandas')

from product_import import _xlsx


def make_workbook(rows):
    output = io.BytesIO()
    book = xlsxwriter.Workbook(output, {'in_memory': True})
    sheet = book.add_worksheet('Warehouse Transfer')
    for idx, row in enumerate(rows):
        sheet.write_row(idx, 0, row)
    book.close()
    return output.getvalue()


class WarehouseTransferImportTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix='pos-wh-tx-import-')
        root = Path(cls.temporary.name)
        shutil.copytree(Path(__file__).parent / 'templates', root / 'templates')
        original = Flask.__init__

        def isolated_init(application, *args, **kwargs):
            kwargs.update(root_path=str(root), instance_path=str(root / 'instance'))
            original(application, *args, **kwargs)

        spec = importlib.util.spec_from_file_location('_wh_tx_import_test_app', Path(__file__).with_name('app.py'))
        cls.m = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.m
        with patch.object(Flask, '__init__', isolated_init):
            spec.loader.exec_module(cls.m)
        cls.m.app.config.update(TESTING=True)

    @classmethod
    def tearDownClass(cls):
        with cls.m.app.app_context():
            cls.m.db.session.remove()
            cls.m.db.engine.dispose()
        sys.modules.pop('_wh_tx_import_test_app', None)
        cls.temporary.cleanup()

    def setUp(self):
        self.app = self.m.app
        self.client = self.app.test_client()
        with self.app.app_context():
            self.m.db.drop_all()
            self.m.db.create_all()
            b1 = self.m.Branch(code='MAIN', name='Main Branch', is_active=True)
            b2 = self.m.Branch(code='WEST', name='West Branch', is_active=True)
            b3 = self.m.Branch(code='OLD', name='Closed Branch', is_active=False)
            self.m.db.session.add_all([b1, b2, b3])
            self.m.db.session.flush()
            self.b1_id, self.b2_id, self.b3_id = b1.id, b2.id, b3.id

            manager = self.m.User(username='mgr', password='unused', role='manager', branch_id=b1.id)
            cashier = self.m.User(username='cash1', password='unused', role='cashier', branch_id=b1.id)
            self.m.db.session.add_all([manager, cashier])

            cat = self.m.Category(name='Coffee', branch_id=b1.id, is_active=True)
            self.m.db.session.add(cat)
            self.m.db.session.flush()

            p1 = self.m.Product(
                catalog_id='cat-arabica',
                name='Arabica Beans', barcode='100001', sku='SKU-ARB', product_number='CF000001',
                price=15000, cost=9000, stock=5, category='Coffee', category_id=cat.id, branch_id=b1.id,
            )
            p2 = self.m.Product(
                catalog_id='cat-oat',
                name='Oat Milk', barcode='100002', sku='SKU-OAT', product_number='DR000001',
                price=6000, cost=3500, stock=10, branch_id=b1.id,
            )
            self.m.db.session.add_all([p1, p2])
            self.m.db.session.flush()
            self.p1_id, self.p2_id = p1.id, p2.id

            w1 = self.m.WarehouseInventory(
                product_id=p1.id, quantity=30, unit_cost=9000, location='A1',
                batch_number='B-OLD', received_date=datetime(2026, 1, 10), branch_id=b1.id,
            )
            w2 = self.m.WarehouseInventory(
                product_id=p1.id, quantity=20, unit_cost=9500, location='A2',
                batch_number='B-NEW', received_date=datetime(2026, 2, 10), branch_id=b1.id,
            )
            w3 = self.m.WarehouseInventory(
                product_id=p2.id, quantity=4, unit_cost=3500, location='B1',
                batch_number='OAT-01', received_date=datetime(2026, 1, 15), branch_id=b1.id,
            )
            self.m.db.session.add_all([w1, w2, w3])
            self.m.db.session.commit()
            self.w1_id, self.w2_id, self.w3_id = w1.id, w2.id, w3.id
            self.manager_id, self.cashier_id = manager.id, cashier.id

    def login_as(self, role='manager'):
        with self.client.session_transaction() as sess:
            sess['user_id'] = self.manager_id if role == 'manager' else self.cashier_id
            sess['username'] = 'mgr' if role == 'manager' else 'cash1'
            sess['role'] = role
            sess['branch_id'] = self.b1_id

    def post_transfer(self, path, content, filename='transfer.xlsx', target_branch_id='', notes='', token=None):
        data = {
            'file': (io.BytesIO(content), filename),
            'mapping': json.dumps({}),
            'target_branch_id': str(target_branch_id) if target_branch_id else '',
            'notes': notes,
        }
        if token is not None:
            data['preview_token'] = token
        return self.client.post(path, data=data, content_type='multipart/form-data')

    def test_authorization_and_template_downloads(self):
        self.assertEqual(self.client.get('/api/warehouse/transfer/import/template').status_code, 401)
        self.login_as('cashier')
        self.assertEqual(self.client.get('/api/warehouse/transfer/import/template').status_code, 403)
        self.assertEqual(
            self.post_transfer('/api/warehouse/transfer/import/preview', make_workbook([['Product Name']])).status_code,
            403,
        )

        self.login_as('manager')
        blank_resp = self.client.get('/api/warehouse/transfer/import/template')
        self.assertEqual(blank_resp.status_code, 200)
        blank_rows, _ = _xlsx(blank_resp.data)
        self.assertEqual(len(blank_rows), 1)
        self.assertIn('Transfer Qty', [c[0] for c in blank_rows[0][1]])
        self.assertIn('Target Branch', [c[0] for c in blank_rows[0][1]])

        full_resp = self.client.get(
            f'/api/warehouse/transfer/import/template?include_items=1&target_branch_id={self.b2_id}'
        )
        self.assertEqual(full_resp.status_code, 200)
        rows, _ = _xlsx(full_resp.data)
        self.assertEqual(len(rows), 4)  # header + 3 active warehouse rows
        headers = [c[0] for c in rows[0][1]]
        self.assertEqual(headers[0], 'Warehouse ID')
        self.assertIn('Available Qty', headers)
        self.assertIn('Transfer Qty', headers)
        # Pre-filled Target Branch code should be WEST
        target_col = headers.index('Target Branch')
        self.assertEqual(rows[1][1][target_col][0], 'WEST')

        # Low-stock filter should only include Oat Milk (qty=4 <= 5)
        low_resp = self.client.get('/api/warehouse/transfer/import/template?include_items=1&low_stock=true')
        self.assertEqual(low_resp.status_code, 200)
        low_rows, _ = _xlsx(low_resp.data)
        self.assertEqual(len(low_rows), 2)
        self.assertEqual(low_rows[1][1][headers.index('Product Name')][0], 'Oat Milk')

    def test_multi_branch_transfer_fifo_and_auto_create(self):
        self.login_as('manager')
        # Row 1: Transfer 35 Arabica Beans (FIFO across B-OLD=30 and B-NEW=20) to West Branch (auto-creates product)
        # Row 2: Transfer 4 Oat Milk from specific Warehouse ID to Main Branch (uses default branch)
        # Row 3: Blank Transfer Qty -> skipped cleanly
        book = make_workbook([
            ['Warehouse ID', 'Product ID', 'Product Name', 'Transfer Qty', 'Target Branch', 'Notes'],
            ['', str(self.p1_id), 'Arabica Beans', 35, 'WEST', 'West replenishment'],
            [str(self.w3_id), str(self.p2_id), 'Oat Milk', 4, '', ''],
            [str(self.w2_id), str(self.p1_id), 'Arabica Beans', '', '', ''],
        ])

        prev = self.post_transfer(
            '/api/warehouse/transfer/import/preview', book,
            target_branch_id=self.b1_id, notes='Weekly run',
        )
        self.assertEqual(prev.status_code, 200, prev.get_data(as_text=True))
        pdata = prev.get_json()
        self.assertTrue(pdata['success'])
        self.assertEqual(pdata['preview']['summary']['transfer'], 2)
        self.assertEqual(pdata['preview']['summary']['skip'], 1)
        self.assertEqual(pdata['preview']['summary']['error'], 0)
        self.assertEqual(pdata['preview']['summary']['total_units'], 39)
        self.assertEqual(pdata['preview']['summary']['branch_count'], 2)
        self.assertEqual(pdata['preview']['summary']['new_branch_products'], 1)

        comm = self.post_transfer(
            '/api/warehouse/transfer/import/commit', book,
            target_branch_id=self.b1_id, notes='Weekly run', token=pdata['preview_token'],
        )
        self.assertEqual(comm.status_code, 200, comm.get_data(as_text=True))
        cdata = comm.get_json()
        self.assertTrue(cdata['success'])
        self.assertEqual(cdata['transfers_count'], 2)
        self.assertEqual(cdata['total_units'], 39)
        self.assertEqual(len(cdata['batches']), 2)

        with self.app.app_context():
            # FIFO deducted B-OLD (30 -> 0) and B-NEW (20 -> 15)
            self.assertEqual(self.m.db.session.get(self.m.WarehouseInventory, self.w1_id).quantity, 0)
            self.assertEqual(self.m.db.session.get(self.m.WarehouseInventory, self.w2_id).quantity, 15)
            # Specific batch w3 deducted (4 -> 0)
            self.assertEqual(self.m.db.session.get(self.m.WarehouseInventory, self.w3_id).quantity, 0)
            # Main branch Oat Milk stock: 10 + 4 = 14
            self.assertEqual(self.m.db.session.get(self.m.Product, self.p2_id).stock, 14)
            # West branch Arabica Beans auto-created with stock 35 and Coffee category
            west_prod = self.m.Product.query.filter_by(branch_id=self.b2_id, catalog_id='cat-arabica').first()
            self.assertIsNotNone(west_prod)
            self.assertEqual(west_prod.stock, 35)
            self.assertEqual(west_prod.category, 'Coffee')
            # Two distinct transfer_batch_ids (one per target branch)
            transfers = self.m.WarehouseTransfer.query.order_by(self.m.WarehouseTransfer.id.asc()).all()
            self.assertEqual(len(transfers), 2)
            self.assertNotEqual(transfers[0].transfer_batch_id, transfers[1].transfer_batch_id)

    def test_cumulative_stock_shortage_and_conflict_checks(self):
        self.login_as('manager')
        # Arabica Beans has 50 total (30 + 20). Two rows requesting 30 + 25 = 55 must fail on row 2.
        # Inactive branch 'OLD' must fail too.
        book = make_workbook([
            ['Product ID', 'Transfer Qty', 'Target Branch'],
            [str(self.p1_id), 30, 'MAIN'],
            [str(self.p1_id), 25, 'WEST'],
            [str(self.p2_id), 2, 'OLD'],
        ])
        prev = self.post_transfer('/api/warehouse/transfer/import/preview', book)
        self.assertEqual(prev.status_code, 200)
        pdata = prev.get_json()
        self.assertEqual(pdata['preview']['summary']['transfer'], 1)
        self.assertEqual(pdata['preview']['summary']['error'], 2)
        self.assertIn('Insufficient', pdata['preview']['rows'][1]['message'])
        self.assertIn('inactive', pdata['preview']['rows'][2]['message'].lower())

        # Commit must be rejected while errors exist
        comm = self.post_transfer(
            '/api/warehouse/transfer/import/commit', book, token=pdata['preview_token'],
        )
        self.assertEqual(comm.status_code, 400)

        # Destination barcode conflict check
        with self.app.app_context():
            conflicting = self.m.Product(
                catalog_id='cat-arabica',
                name='Arabica Beans', barcode='999999', sku='SKU-ARB', product_number='CF000001',
                price=15000, cost=9000, stock=0, branch_id=self.b2_id,
            )
            self.m.db.session.add(conflicting)
            self.m.db.session.commit()

        conflict_book = make_workbook([
            ['Product ID', 'Transfer Qty', 'Target Branch'],
            [str(self.p1_id), 5, 'WEST'],
        ])
        cprev = self.post_transfer('/api/warehouse/transfer/import/preview', conflict_book)
        self.assertEqual(cprev.status_code, 200)
        cdata = cprev.get_json()
        self.assertEqual(cdata['preview']['summary']['error'], 1)
        self.assertIn('barcode differs', cdata['preview']['rows'][0]['message'].lower())

    def test_stale_preview_rejected_when_warehouse_stock_changes(self):
        self.login_as('manager')
        book = make_workbook([
            ['Product ID', 'Transfer Qty', 'Target Branch'],
            [str(self.p1_id), 10, 'MAIN'],
        ])
        prev = self.post_transfer('/api/warehouse/transfer/import/preview', book)
        token = prev.get_json()['preview_token']

        # Mutate warehouse stock behind the scenes before commit
        with self.app.app_context():
            w1 = self.m.db.session.get(self.m.WarehouseInventory, self.w1_id)
            w1.quantity = 25
            self.m.db.session.commit()

        comm = self.post_transfer('/api/warehouse/transfer/import/commit', book, token=token)
        self.assertEqual(comm.status_code, 409)
        self.assertIn('changed since preview', comm.get_json()['message'].lower())

    def test_accounting_fifo_layers_and_interbranch_journal(self):
        self.login_as('manager')
        with self.app.app_context():
            self.m.db.accounting.activate({
                'activation_date': '2026-01-15',
                'currency': 'MMK',
                'cash_opening': '0',
                'bank_opening': '0',
                'confirm': True,
                'stock_costs_reviewed': True,
            })
            self.m.db.session.commit()

        book = make_workbook([
            ['Warehouse ID', 'Transfer Qty', 'Target Branch', 'Notes'],
            [str(self.w1_id), 10, 'WEST', 'Accounting test'],
        ])
        prev = self.post_transfer('/api/warehouse/transfer/import/preview', book)
        self.assertEqual(prev.status_code, 200)
        pdata = prev.get_json()
        self.assertTrue(any('accounting is active' in w.lower() for w in pdata['warnings']))

        comm = self.post_transfer(
            '/api/warehouse/transfer/import/commit', book, token=pdata['preview_token'],
        )
        self.assertEqual(comm.status_code, 200, comm.get_data(as_text=True))

        with self.app.app_context():
            west_prod = self.m.Product.query.filter_by(branch_id=self.b2_id, catalog_id='cat-arabica').first()
            self.assertIsNotNone(west_prod)
            self.assertEqual(west_prod.stock, 10)
            # Verify destination FIFO layer was created for West branch
            west_loc = self.m.db.accounting.location(self.b2_id)
            layers = self.m.db.accounting.Layer.query.filter_by(
                location_id=west_loc.id, product_id=west_prod.id,
            ).all()
            self.assertEqual(sum(l.remaining for l in layers), 10)
            # Verify source warehouse FIFO layer matches WarehouseInventory remaining qty
            w1_after = self.m.db.session.get(self.m.WarehouseInventory, self.w1_id)
            self.assertEqual(w1_after.quantity, 20)
            w1_layers = self.m.db.accounting.Layer.query.filter_by(warehouse_id=self.w1_id).all()
            self.assertEqual(sum(l.remaining for l in w1_layers), 20)

    def test_duplicate_rows_same_new_product_to_same_branch_counted_once(self):
        self.login_as('manager')
        book = make_workbook([
            ['Warehouse ID', 'Transfer Qty', 'Target Branch'],
            [str(self.w1_id), 10, 'WEST'],
            [str(self.w2_id), 5, 'WEST'],
        ])
        prev = self.post_transfer('/api/warehouse/transfer/import/preview', book)
        self.assertEqual(prev.status_code, 200)
        pdata = prev.get_json()
        self.assertEqual(pdata['preview']['summary']['transfer'], 2)
        self.assertEqual(pdata['preview']['summary']['error'], 0)
        self.assertEqual(pdata['preview']['summary']['new_branch_products'], 1)

        comm = self.post_transfer('/api/warehouse/transfer/import/commit', book, token=pdata['preview_token'])
        self.assertEqual(comm.status_code, 200, comm.get_data(as_text=True))
        with self.app.app_context():
            west_prods = self.m.Product.query.filter_by(branch_id=self.b2_id, catalog_id='cat-arabica').all()
            self.assertEqual(len(west_prods), 1)
            self.assertEqual(west_prods[0].stock, 15)


if __name__ == '__main__':
    unittest.main()
