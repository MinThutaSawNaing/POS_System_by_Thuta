"""Tests for blind cash count on shift close and printable shift attendance/KPI report.

Run via: python run_tests.py test_shifts_blind_and_print.py
"""
import sys
import types
import unittest
from pathlib import Path

try:
    import pandas  # noqa: F401
except ValueError:
    sys.modules['pandas'] = types.ModuleType('pandas')

import app as pos_app


class ShiftsBlindAndPrintTestCase(unittest.TestCase):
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

            mgr = pos_app.User(username='mgr', password='unused', role='manager', branch_id=branch.id)
            cash1 = pos_app.User(username='alice', password='unused', role='cashier', branch_id=branch.id)
            cash2 = pos_app.User(username='bob', password='unused', role='cashier', branch_id=branch.id)
            pos_app.db.session.add_all([mgr, cash1, cash2])
            pos_app.db.session.flush()
            self.mgr_id = mgr.id
            self.cash1_id = cash1.id
            self.cash2_id = cash2.id
            pos_app.db.session.commit()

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

        # Record a cash sale of 50,000 in this shift
        with self.app.app_context():
            sale = pos_app.Sale(
                transaction_id='TX-BLIND-1', tax=0, total=50000,
                payment_method='cash', cash_received=50000, refund_amount=0,
                branch_id=self.branch_id, shift_id=shift_id,
            )
            pos_app.db.session.add(sale)
            pos_app.db.session.commit()

        # While open, /shifts/print MUST NOT leak expected cash (150,000) to cashier
        resp_open = self.client.get('/shifts/print')
        self.assertEqual(resp_open.status_code, 200)
        html_open = resp_open.get_data(as_text=True)
        self.assertIn('Hidden', html_open)
        self.assertNotIn('150,000', html_open)

        # Cashier submits physical cash count (148,000 -> -2,000 short) -> unlocks expected cash
        closed = self.client.post(f'/api/shifts/{shift_id}/close', json={
            'closing_cash': 148000,
            'closing_notes': 'Drawer short 2000',
        }).get_json()
        self.assertTrue(closed['success'], closed)
        self.assertEqual(closed['shift']['expected_cash'], 150000.0)
        self.assertEqual(closed['shift']['closing_cash'], 148000.0)
        self.assertEqual(closed['shift']['cash_variance'], -2000.0)

        # Now /shifts/print shows expected cash, counted cash, variance, and KPI summary
        resp_closed = self.client.get('/shifts/print')
        self.assertEqual(resp_closed.status_code, 200)
        html_closed = resp_closed.get_data(as_text=True)
        self.assertIn('150,000', html_closed)
        self.assertIn('148,000', html_closed)
        self.assertIn('2,000', html_closed)
        self.assertIn('Employee Attendance', html_closed)

        # Single shift print also works
        single = self.client.get(f'/shifts/print?shift_id={shift_id}')
        self.assertEqual(single.status_code, 200)
        self.assertIn(closed['shift']['shift_number'], single.get_data(as_text=True))

    def test_manager_print_report_includes_employee_kpi_and_filters(self):
        # Open & close shift for alice
        self.login_as(self.cash1_id, 'alice', 'cashier')
        s1 = self.client.post('/api/shifts/open', json={'opening_cash': 50000}).get_json()['shift']['id']
        self.client.post(f'/api/shifts/{s1}/close', json={'closing_cash': 50000})

        # Open shift for bob
        self.login_as(self.cash2_id, 'bob', 'cashier')
        self.client.post('/api/shifts/open', json={'opening_cash': 30000})

        # Manager prints all shifts -> sees both alice and bob in KPI summary
        self.login_as(self.mgr_id, 'mgr', 'manager')
        all_html = self.client.get('/shifts/print').get_data(as_text=True)
        self.assertIn('alice', all_html)
        self.assertIn('bob', all_html)

        # Filtered by status=closed -> sees alice only
        closed_html = self.client.get('/shifts/print?status=closed').get_data(as_text=True)
        self.assertIn('alice', closed_html)
        self.assertNotIn('bob', closed_html)

    def test_dashboard_close_shift_modal_always_blind_and_has_print_buttons(self):
        template = Path(__file__).with_name('templates').joinpath('dashboard.html').read_text(encoding='utf-8')
        self.assertIn('id="shifts-print-btn"', template)
        self.assertIn('id="shift-details-print-btn"', template)
        self.assertIn('Blind Cash Count', template)
        self.assertIn('Bill Denomination Counter', template)
        self.assertIn('CASH_BILL_DENOMINATIONS', template)
        # Ensure we no longer pre-fill expected_cash into the close-shift input
        self.assertNotIn('cashInput.value = Number(shift.expected_cash || 0).toFixed(2)', template)


if __name__ == '__main__':
    unittest.main()
