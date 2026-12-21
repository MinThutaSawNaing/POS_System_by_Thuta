"""Tests for blind cash count on shift close and printable shift attendance/KPI report.

Run via: python run_tests.py test_shifts_blind_and_print.py
"""
import importlib.util
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask

try:
    import pandas  # noqa: F401
except ValueError:
    sys.modules['pandas'] = types.ModuleType('pandas')


class ShiftsBlindAndPrintTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix='pos-shifts-print-')
        root = Path(cls.temporary.name)
        shutil.copytree(Path(__file__).parent / 'templates', root / 'templates')
        original = Flask.__init__

        def isolated_init(application, *args, **kwargs):
            kwargs.update(root_path=str(root), instance_path=str(root / 'instance'))
            original(application, *args, **kwargs)

        spec = importlib.util.spec_from_file_location('_shifts_print_test_app', Path(__file__).with_name('app.py'))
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
        sys.modules.pop('_shifts_print_test_app', None)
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

            mgr = self.m.User(username='mgr', password='unused', role='manager', branch_id=branch.id)
            cash1 = self.m.User(username='alice', password='unused', role='cashier', branch_id=branch.id)
            cash2 = self.m.User(username='bob', password='unused', role='cashier', branch_id=branch.id)
            self.m.db.session.add_all([mgr, cash1, cash2])
            self.m.db.session.flush()
            self.mgr_id = mgr.id
            self.cash1_id = cash1.id
            self.cash2_id = cash2.id
            self.m.db.session.commit()

    def login_as(self, user_id, username, role):
        with self.client.session_transaction() as sess:
            sess['user_id'] = user_id
            sess['username'] = username
            sess['role'] = role
            sess['branch_id'] = self.branch_id

    def test_cashier_blind_open_shift_and_print_hides_expected_cash_until_closed(self):
        self.login_as(self.cash1_id, 'alice', 'cashier')
        opened = self.client.post('/api/shifts/open', json={'opening_cash': 100000}).get_json()
        self.assertTrue(opened['success'], opened)
        shift_id = opened['shift']['id']
        self.assertIsNone(opened['shift']['expected_cash'])
        self.assertFalse(opened['shift']['report_unlocked'])

        with self.app.app_context():
            sale = self.m.Sale(
                transaction_id='TX-BLIND-1', tax=0, total=50000,
                payment_method='cash', cash_received=50000, refund_amount=0,
                branch_id=self.branch_id, shift_id=shift_id,
            )
            self.m.db.session.add(sale)
            self.m.db.session.commit()

        resp_open = self.client.get('/shifts/print')
        self.assertEqual(resp_open.status_code, 200)
        html_open = resp_open.get_data(as_text=True)
        self.assertIn('Hidden', html_open)
        self.assertNotIn('150,000', html_open)

        closed = self.client.post(f'/api/shifts/{shift_id}/close', json={
            'closing_cash': 148000,
            'closing_notes': 'Drawer short 2000',
        }).get_json()
        self.assertTrue(closed['success'], closed)
        self.assertEqual(closed['shift']['expected_cash'], 150000.0)
        self.assertEqual(closed['shift']['closing_cash'], 148000.0)
        self.assertEqual(closed['shift']['cash_variance'], -2000.0)

        resp_closed = self.client.get('/shifts/print')
        self.assertEqual(resp_closed.status_code, 200)
        html_closed = resp_closed.get_data(as_text=True)
        self.assertIn('150,000', html_closed)
        self.assertIn('148,000', html_closed)
        self.assertIn('2,000', html_closed)
        self.assertIn('Employee Attendance', html_closed)

        single = self.client.get(f'/shifts/print?shift_id={shift_id}')
        self.assertEqual(single.status_code, 200)
        self.assertIn(closed['shift']['shift_number'], single.get_data(as_text=True))

    def test_manager_print_report_includes_employee_kpi_and_filters(self):
        self.login_as(self.cash1_id, 'alice', 'cashier')
        s1 = self.client.post('/api/shifts/open', json={'opening_cash': 50000}).get_json()['shift']['id']
        self.client.post(f'/api/shifts/{s1}/close', json={'closing_cash': 50000})

        self.login_as(self.cash2_id, 'bob', 'cashier')
        self.client.post('/api/shifts/open', json={'opening_cash': 30000})

        self.login_as(self.mgr_id, 'mgr', 'manager')
        all_html = self.client.get('/shifts/print').get_data(as_text=True)
        self.assertIn('alice', all_html)
        self.assertIn('bob', all_html)

        closed_html = self.client.get('/shifts/print?status=closed').get_data(as_text=True)
        self.assertIn('alice', closed_html)
        self.assertNotIn('bob', closed_html)

    def test_dashboard_close_shift_modal_always_blind_and_has_print_buttons(self):
        template = Path(__file__).with_name('templates').joinpath('dashboard.html').read_text(encoding='utf-8')
        self.assertIn('id="shifts-print-btn"', template)
        self.assertIn('id="shift-details-print-btn"', template)
        self.assertIn('Blind Cash Count', template)
        self.assertIn('Bill Denomination Counter', template)
        self.assertIn('const CASH_BILL_DENOMINATIONS = [10000, 5000, 1000, 500, 200, 100, 50];', template)
        self.assertIn('MMQR / Card Payments', template)
        self.assertNotIn('Coins / Other', template)
        self.assertNotIn('cashInput.value = Number(shift.expected_cash || 0).toFixed(2)', template)
        banner_fn = template.split('function renderActiveShiftBanner(shift)', 1)[1].split('async function loadCurrentShiftStatus()', 1)[0]
        self.assertNotIn('Expected Drawer', banner_fn)
        self.assertNotIn('Cash Sales', banner_fn)
        self.assertNotIn('Non-Cash Sales', banner_fn)
        self.assertNotIn('POS Change / Returns', banner_fn)
        self.assertIn('const isBlind = shift.report_unlocked === false || isOpen;', template)
        self.assertIn('if (s.report_unlocked === false || s.status === "open")', template)


if __name__ == '__main__':
    unittest.main()
