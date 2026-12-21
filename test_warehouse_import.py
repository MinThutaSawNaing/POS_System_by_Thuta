"""Warehouse Excel import, full-table sync, accounting FIFO reconciliation, and version control tests.

Run via: python run_tests.py test_warehouse_import.py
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
    sheet = book.add_worksheet('Warehouse')
    for idx, row in enumerate(rows):
        sheet.write_row(idx, 0, row)
    book.close()
    return output.getvalue()


class WarehouseImportTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix='pos-wh-import-')
        root = Path(cls.temporary.name)
        shutil.copytree(Path(__file__).parent / 'templates', root / 'templates')
        original = Flask.__init__

        def isolated_init(application, *args, **kwargs):
            kwargs.update(root_path=str(root), instance_path=str(root / 'instance'))
            original(application, *args, **kwargs)

        spec = importlib.util.spec_from_file_location('_warehouse_import_test_app', Path(__file__).with_name('app.py'))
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
        sys.modules.pop('_warehouse_import_test_app', None)
        cls.temporary.cleanup()

    def setUp(self):
        self.app = self.m.app
        self.client = self.app.test_client()
        with self.app.app_context():
            self.m.db.drop_all()
            self.m.db.create_all()
            branch = self.m.Branch(code='MAIN', name='Main Branch', is_active=True)
            self.m.db.session.add(branch)
            self.m.db.session.flush()
            self.branch_id = branch.id

            manager = self.m.User(username='mgr', password='unused', role='manager', branch_id=branch.id)
            cashier = self.m.User(username='cash1', password='unused', role='cashier', branch_id=branch.id)
            self.m.db.session.add_all([manager, cashier])

            p1 = self.m.Product(
                name='Arabica Beans', barcode='100001', sku='SKU-ARB', product_number='CF000001',
                price=15000, cost=9000, stock=5, branch_id=branch.id,
            )
            p2 = self.m.Product(
                name='Oat Milk', barcode='100002', sku='SKU-OAT', product_number='DR000001',
                price=6000, cost=3500, stock=10, branch_id=branch.id,
            )
            self.m.db.session.add_all([p1, p2])
            self.m.db.session.flush()
            self.p1_id = p1.id
            self.p2_id = p2.id

            w1 = self.m.WarehouseInventory(
                product_id=p1.id, quantity=50, unit_cost=9000, location='A1',
                batch_number='PO-001', received_date=datetime(2026, 1, 10),
                notes='Initial stock', branch_id=branch.id,
            )
            self.m.db.session.add(w1)
            self.m.db.session.commit()
            self.w1_id = w1.id
            self.manager_id = manager.id
            self.cashier_id = cashier.id

    def login_as(self, role='manager'):
        with self.client.session_transaction() as sess:
            sess['user_id'] = self.manager_id if role == 'manager' else self.cashier_id
            sess['username'] = 'mgr' if role == 'manager' else 'cash1'
            sess['role'] = role
            sess['branch_id'] = self.branch_id

    def post_import(self, path, content, filename='warehouse.xlsx', mode='update', token=None, note=''):
        data = {
            'file': (io.BytesIO(content), filename),
            'duplicate_mode': mode,
            'mapping': json.dumps({}),
        }
        if token is not None:
            data['preview_token'] = token
        if note:
            data['commit_message'] = note
        return self.client.post(path, data=data, content_type='multipart/form-data')

    def test_authorization_and_template_downloads(self):
        self.assertEqual(self.client.get('/api/warehouse/import/template').status_code, 401)
        self.login_as('cashier')
        self.assertEqual(self.client.get('/api/warehouse/import/template').status_code, 403)

        self.login_as('manager')
        blank = self.client.get('/api/warehouse/import/template')
        self.assertEqual(blank.status_code, 200)
        rows, _ = _xlsx(blank.data)
        headers = [c[0] for c in rows[0][1]]
        self.assertIn('Product Name', headers)
        self.assertIn('Warehouse Qty', headers)
        self.assertIn('Qty Adjustment', headers)

        prefilled = self.client.get('/api/warehouse/import/template?include_items=1')
        self.assertEqual(prefilled.status_code, 200)
        p_rows, _ = _xlsx(prefilled.data)
        self.assertEqual(len(p_rows), 2)
        self.assertEqual(p_rows[1][1][0][0], str(self.w1_id))
        self.assertEqual(p_rows[1][1][4][0], 'Arabica Beans')

    def test_create_update_delta_and_full_sync(self):
        self.login_as('manager')
        sheet = make_workbook([
            ['Warehouse ID', 'Action', 'Barcode', 'Warehouse Qty', 'Qty Adjustment', 'Unit Cost', 'Location', 'Batch Number', 'Notes'],
            [str(self.w1_id), '', '100001', '', '+25', '', 'B2', 'PO-001', 'Recounted'],
            ['', '', '100002', 40, '', 3600, 'C1', 'PO-002', 'New arrival'],
        ])
        prev = self.post_import('/api/warehouse/import/preview', sheet, mode='update').get_json()
        self.assertTrue(prev['success'], prev)
        self.assertEqual(prev['preview']['summary'], {'create': 1, 'update': 1, 'skip': 0, 'error': 0, 'delete': 0})

        comm = self.post_import('/api/warehouse/import/commit', sheet, mode='update',
                                token=prev['preview_token'], note='Morning stock update').get_json()
        self.assertTrue(comm['success'], comm)
        self.assertIn('commit', comm)

        with self.app.app_context():
            w1 = self.m.db.session.get(self.m.WarehouseInventory, self.w1_id)
            self.assertEqual(w1.quantity, 75)
            self.assertEqual(w1.location, 'B2')
            w2 = self.m.WarehouseInventory.query.filter_by(product_id=self.p2_id).first()
            self.assertIsNotNone(w2)
            self.assertEqual(w2.quantity, 40)
            self.assertEqual(w2.unit_cost, 3600.0)
            w2_id = w2.id

        sync_sheet = make_workbook([
            ['Warehouse ID', 'Action', 'Barcode', 'Warehouse Qty', 'Location'],
            [str(w2_id), '', '100002', 35, 'C1'],
        ])
        prev2 = self.post_import('/api/warehouse/import/preview', sync_sheet, mode='sync').get_json()
        self.assertTrue(prev2['success'], prev2)
        self.assertEqual(prev2['preview']['summary']['delete'], 1)
        self.assertEqual(prev2['preview']['summary']['update'], 1)

        comm2 = self.post_import('/api/warehouse/import/commit', sync_sheet, mode='sync',
                                 token=prev2['preview_token'], note='Sync warehouse').get_json()
        self.assertTrue(comm2['success'], comm2)

        with self.app.app_context():
            self.assertIsNone(self.m.db.session.get(self.m.WarehouseInventory, self.w1_id))
            w2 = self.m.db.session.get(self.m.WarehouseInventory, w2_id)
            self.assertEqual(w2.quantity, 35)

    def test_stale_token_and_validation_errors(self):
        self.login_as('manager')
        sheet = make_workbook([
            ['Warehouse ID', 'Warehouse Qty'],
            [str(self.w1_id), 60],
        ])
        prev = self.post_import('/api/warehouse/import/preview', sheet, mode='update').get_json()
        self.assertTrue(prev['success'])

        with self.app.app_context():
            w1 = self.m.db.session.get(self.m.WarehouseInventory, self.w1_id)
            w1.quantity = 55
            self.m.db.session.commit()
        stale = self.post_import('/api/warehouse/import/commit', sheet, mode='update', token=prev['preview_token'])
        self.assertEqual(stale.status_code, 409)

        bad_sheet = make_workbook([
            ['Warehouse ID', 'Qty Adjustment'],
            [str(self.w1_id), -999],
            [str(self.w1_id), 5],
        ])
        bad_prev = self.post_import('/api/warehouse/import/preview', bad_sheet, mode='update').get_json()
        self.assertTrue(bad_prev['success'])
        self.assertEqual(bad_prev['preview']['summary']['error'], 2)

    def test_version_history_diff_export_and_undo_restore(self):
        self.login_as('manager')
        sheet = make_workbook([
            ['Warehouse ID', 'Barcode', 'Warehouse Qty', 'Location'],
            [str(self.w1_id), '100001', 90, 'Z9'],
        ])
        prev = self.post_import('/api/warehouse/import/preview', sheet, mode='update').get_json()
        comm = self.post_import('/api/warehouse/import/commit', sheet, mode='update',
                                token=prev['preview_token'], note='Change to 90').get_json()
        commit_id = comm['commit']['id']

        listing = self.client.get('/api/warehouse/import/commits').get_json()
        self.assertTrue(listing['success'])
        self.assertEqual(len(listing['commits']), 1)

        detail = self.client.get(f'/api/warehouse/import/commits/{commit_id}').get_json()
        self.assertTrue(detail['success'])
        self.assertEqual(detail['commit']['diff'][0]['diffs']['quantity'], {'before': 50, 'after': 90})

        exported = self.client.get(f'/api/warehouse/import/commits/{commit_id}/export?target=after')
        self.assertEqual(exported.status_code, 200)
        ex_rows, _ = _xlsx(exported.data)
        self.assertEqual(ex_rows[1][1][8][0], '90')

        r_prev = self.client.post(
            f'/api/warehouse/import/commits/{commit_id}/restore/preview',
            json={'target': 'before'},
        ).get_json()
        self.assertTrue(r_prev['success'], r_prev)
        self.assertEqual(r_prev['preview']['summary']['update'], 1)

        r_comm = self.client.post(
            f'/api/warehouse/import/commits/{commit_id}/restore/commit',
            json={'target': 'before', 'restore_token': r_prev['restore_token']},
        ).get_json()
        self.assertTrue(r_comm['success'], r_comm)
        self.assertEqual(r_comm['commit']['kind'], 'rollback')

        with self.app.app_context():
            w1 = self.m.db.session.get(self.m.WarehouseInventory, self.w1_id)
            self.assertEqual(w1.quantity, 50)
            self.assertEqual(w1.location, 'A1')

    def test_accounting_fifo_reconciliation(self):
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

        sheet = make_workbook([
            ['Warehouse ID', 'Action', 'Barcode', 'Warehouse Qty', 'Qty Adjustment', 'Unit Cost', 'Location', 'Batch Number'],
            [str(self.w1_id), '', '100001', '', '+10', '', 'A2', 'PO-001'],
            ['', '', '100002', 20, '', 3500, 'B1', 'ACC-001'],
        ])
        prev = self.post_import('/api/warehouse/import/preview', sheet, mode='update').get_json()
        self.assertTrue(prev['success'], prev)
        self.assertEqual(prev['preview']['summary']['error'], 0)
        comm = self.post_import('/api/warehouse/import/commit', sheet, mode='update',
                                token=prev['preview_token'], note='Accounting-safe adjustment').get_json()
        self.assertTrue(comm['success'], comm)

        with self.app.app_context():
            w1 = self.m.db.session.get(self.m.WarehouseInventory, self.w1_id)
            self.assertEqual(w1.quantity, 60)
            self.assertEqual(w1.location, 'A2')
            layers_w1 = self.m.db.accounting.Layer.query.filter_by(warehouse_id=self.w1_id).all()
            self.assertEqual(sum(l.remaining for l in layers_w1), 60)

            w2 = self.m.WarehouseInventory.query.filter_by(product_id=self.p2_id).first()
            self.assertEqual(w2.quantity, 20)
            layers_w2 = self.m.db.accounting.Layer.query.filter_by(warehouse_id=w2.id).all()
            self.assertEqual(sum(l.remaining for l in layers_w2), 20)

            del_sheet = make_workbook([
                ['Warehouse ID', 'Action'],
                [str(w2.id), 'delete'],
            ])
            d_prev = self.post_import('/api/warehouse/import/preview', del_sheet, mode='update').get_json()
            self.assertTrue(d_prev['success'], d_prev)
            d_comm = self.post_import('/api/warehouse/import/commit', del_sheet, mode='update',
                                      token=d_prev['preview_token'], note='Zero out batch').get_json()
            self.assertTrue(d_comm['success'], d_comm)

            w2_after = self.m.db.session.get(self.m.WarehouseInventory, w2.id)
            self.assertIsNotNone(w2_after)
            self.assertEqual(w2_after.quantity, 0)
            layers_w2_after = self.m.db.accounting.Layer.query.filter_by(warehouse_id=w2.id).all()
            self.assertEqual(sum(l.remaining for l in layers_w2_after), 0)


if __name__ == '__main__':
    unittest.main()
