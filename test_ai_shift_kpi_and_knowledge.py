"""Tests for Loli's employee shift KPI tool and refreshed POS software knowledge.

Run via: pytest test_ai_shift_kpi_and_knowledge.py
"""

import importlib.util
import shutil
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytz
from flask import Flask

import agent_orchestrator
import ai_tools
from agent_orchestrator import AGENT_MODE, QA_MODE, AgentOrchestrator

try:
    import pandas  # noqa: F401
except ValueError:
    sys.modules['pandas'] = types.ModuleType('pandas')

YANGON = pytz.timezone('Asia/Yangon')


def _yangon_to_utc_naive(year, month, day, hour, minute):
    local_dt = YANGON.localize(datetime(year, month, day, hour, minute, 0))
    return local_dt.astimezone(pytz.utc).replace(tzinfo=None)


class TestAIShiftKpiAndKnowledge(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix='pos-ai-shift-kpi-')
        root = Path(cls.temporary.name)
        shutil.copytree(Path(__file__).parent / 'templates', root / 'templates')
        original = Flask.__init__

        def isolated_init(application, *args, **kwargs):
            kwargs.update(root_path=str(root), instance_path=str(root / 'instance'))
            original(application, *args, **kwargs)

        spec = importlib.util.spec_from_file_location('_ai_shift_kpi_test_app', Path(__file__).with_name('app.py'))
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
        sys.modules.pop('_ai_shift_kpi_test_app', None)
        cls.temporary.cleanup()

    def setUp(self):
        self.app = self.m.app
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.m.db.drop_all()
        self.m.db.create_all()

        self.branch = self.m.Branch(code='MAIN', name='Main Branch', is_active=True, is_default=True)
        self.m.db.session.add(self.branch)
        self.m.db.session.flush()

        self.manager = self.m.User(username='mgr', password='x', role='manager', branch_id=self.branch.id)
        self.alice = self.m.User(username='alice', password='x', role='cashier', branch_id=self.branch.id)
        self.bob = self.m.User(username='bob', password='x', role='cashier', branch_id=self.branch.id)
        self.m.db.session.add_all([self.manager, self.alice, self.bob])
        self.m.db.session.commit()

        self.orchestrator = AgentOrchestrator(self.m.db, self.m.AI_MODELS, self.m.get_setting, self.app)
        self.orchestrator.set_request_context({
            'branch_id': self.branch.id,
            'user_id': self.manager.id,
            'role': 'manager',
        })
        self.tools = self.orchestrator.ai_tools

    def tearDown(self):
        self.m.db.session.remove()
        self.ctx.pop()

    def test_contract_routing_and_qa_mode_access(self):
        self.assertIn('get_employee_shift_kpi', ai_tools.TOOL_METADATA)
        self.assertIn('get_employee_shift_kpi', ai_tools.TOOL_SCHEMAS)
        self.assertIn('get_employee_shift_kpi', ai_tools.TOOL_OUTPUT_HINTS)
        self.assertFalse(ai_tools.TOOL_METADATA['get_employee_shift_kpi']['mutates'])
        self.assertIn('get_employee_shift_kpi', agent_orchestrator.TOOL_CATEGORIES['shifts']['tools'])

        for query in (
            'Calculate employee shift KPI for this week',
            'Was Alice on time for her shift or late?',
            'Check staff working conditions and overtime hours',
            'ဝန်ထမ်း အလုပ်ချိန် နောက်ကျမှု စွမ်းဆောင်ရည် ပြပေးပါ',
        ):
            for mode in (AGENT_MODE, QA_MODE):
                self.orchestrator._active_mode = mode
                try:
                    filtered = self.orchestrator._filter_tools_for_query(query)
                    names = {t['function']['name'] for t in filtered}
                    self.assertIn('get_employee_shift_kpi', names, f'{query!r} in mode={mode}')
                finally:
                    self.orchestrator._active_mode = AGENT_MODE

    def test_system_prompt_has_updated_pos_and_shift_kpi_knowledge(self):
        prompt = agent_orchestrator.SYSTEM_PROMPT.lower()
        for phrase in (
            'get_employee_shift_kpi',
            'working conditions',
            'punctuality',
            'myanmar mmk bill counter',
            '/shifts/print',
            'branch stock adjustment',
            'stock report',
            'item sales',
            'item stock-in / sales history',
            'job tracking',
            'pos-style category filter chips',
            'without `.00`',
        ):
            self.assertIn(phrase, prompt, f'SYSTEM_PROMPT missing updated knowledge: {phrase!r}')

    def test_get_employee_shift_kpi_calculates_punctuality_hours_and_conditions(self):
        CashierShift = self.m.CashierShift

        # Alice Shift 1: 09:05 -> 17:05 (8h, on time for 09:00 with 10m grace, balanced cash)
        s1 = CashierShift(
            shift_number='SHF-20261220-0001',
            user_id=self.alice.id,
            branch_id=self.branch.id,
            status='closed',
            opened_at=_yangon_to_utc_naive(2026, 12, 20, 9, 5),
            closed_at=_yangon_to_utc_naive(2026, 12, 20, 17, 5),
            opening_cash=10000.0,
            expected_cash=60000.0,
            closing_cash=60000.0,
            cash_variance=0.0,
            sales_count=5,
            total_sales=50000.0,
            cash_sales_total=50000.0,
            non_cash_sales_total=0.0,
            refunds_total=0.0,
        )
        # Alice Shift 2: 09:00 -> 20:30 (11.5h, on time, overtime + long shift > 10h, balanced cash)
        s2 = CashierShift(
            shift_number='SHF-20261221-0001',
            user_id=self.alice.id,
            branch_id=self.branch.id,
            status='closed',
            opened_at=_yangon_to_utc_naive(2026, 12, 21, 9, 0),
            closed_at=_yangon_to_utc_naive(2026, 12, 21, 20, 30),
            opening_cash=10000.0,
            expected_cash=75000.0,
            closing_cash=75000.0,
            cash_variance=0.0,
            sales_count=7,
            total_sales=65000.0,
            cash_sales_total=65000.0,
            non_cash_sales_total=0.0,
            refunds_total=0.0,
        )
        # Bob Shift 1: 09:30 -> 15:30 (6h, 30m late, early leave vs 17:00, undertime vs 8h, -2000 shortage)
        s3 = CashierShift(
            shift_number='SHF-20261220-0002',
            user_id=self.bob.id,
            branch_id=self.branch.id,
            status='closed',
            opened_at=_yangon_to_utc_naive(2026, 12, 20, 9, 30),
            closed_at=_yangon_to_utc_naive(2026, 12, 20, 15, 30),
            opening_cash=10000.0,
            expected_cash=30000.0,
            closing_cash=28000.0,
            cash_variance=-2000.0,
            sales_count=2,
            total_sales=20000.0,
            cash_sales_total=20000.0,
            non_cash_sales_total=0.0,
            refunds_total=0.0,
        )
        # Bob Shift 2: still open for 14h (unclosed shift flag)
        s4 = CashierShift(
            shift_number='SHF-20261225-0001',
            user_id=self.bob.id,
            branch_id=self.branch.id,
            status='open',
            opened_at=datetime.utcnow() - timedelta(hours=14),
            opening_cash=10000.0,
        )
        self.m.db.session.add_all([s1, s2, s3, s4])
        self.m.db.session.commit()

        result = self.tools.get_employee_shift_kpi(
            expected_start_time='09:00',
            expected_end_time='17:00',
            expected_shift_hours=8.0,
            grace_minutes=10,
        )
        self.assertNotIn('error', result)
        self.assertEqual(result['summary']['total_shifts'], 4)
        self.assertEqual(result['summary']['open_shifts'], 1)
        self.assertEqual(result['summary']['closed_shifts'], 3)
        self.assertEqual(result['summary']['employee_count'], 2)
        self.assertEqual(result['summary']['gap_shifts'], 1)
        self.assertEqual(result['summary']['cash_accuracy_rate_pct'], 66.7)

        by_user = {e['username']: e for e in result['employees']}
        alice_kpi = by_user['alice']
        self.assertEqual(alice_kpi['shift_count'], 2)
        self.assertEqual(alice_kpi['days_worked'], 2)
        self.assertEqual(alice_kpi['total_hours'], 19.5)
        self.assertEqual(alice_kpi['total_hours_display'], '19h 30m')
        self.assertEqual(alice_kpi['on_time_count'], 2)
        self.assertEqual(alice_kpi['late_count'], 0)
        self.assertEqual(alice_kpi['punctuality_rate_pct'], 100.0)
        self.assertEqual(alice_kpi['early_leave_count'], 0)
        self.assertEqual(alice_kpi['overtime_shifts'], 1)
        self.assertEqual(alice_kpi['total_overtime_hours'], 3.5)
        self.assertEqual(alice_kpi['long_shift_count'], 1)
        self.assertEqual(alice_kpi['cash_accuracy_rate_pct'], 100.0)
        self.assertTrue(any('100% on-time' in n for n in alice_kpi['working_condition_notes']))
        self.assertTrue(any('long shift' in n for n in alice_kpi['working_condition_notes']))

        bob_kpi = by_user['bob']
        self.assertEqual(bob_kpi['shift_count'], 2)
        self.assertEqual(bob_kpi['open_shifts'], 1)
        self.assertEqual(bob_kpi['closed_shifts'], 1)
        self.assertEqual(bob_kpi['early_leave_count'], 1)
        self.assertEqual(bob_kpi['undertime_shifts'], 1)
        self.assertEqual(bob_kpi['unclosed_shift_count'], 1)
        self.assertEqual(bob_kpi['gap_shifts'], 1)
        self.assertEqual(bob_kpi['cash_accuracy_rate_pct'], 0.0)
        self.assertTrue(any('early clock-out' in n for n in bob_kpi['working_condition_notes']))
        self.assertTrue(any('open > 12h' in n for n in bob_kpi['working_condition_notes']))

        # Employee filter
        only_alice = self.tools.get_employee_shift_kpi(employee='alice', expected_start_time='09:00')
        self.assertEqual(only_alice['summary']['employee_count'], 1)
        self.assertEqual(only_alice['employees'][0]['username'], 'alice')

        # Invalid time validation
        bad = self.tools.get_employee_shift_kpi(expected_start_time='25:99')
        self.assertIn('error', bad)

        # Shift summary & details include duration_display and user_role
        summary = self.tools.get_shift_summary(search='SHF-20261220-0001')
        self.assertEqual(summary['shifts'][0]['duration_display'], '8h 0m')
        self.assertEqual(summary['shifts'][0]['user_role'], 'cashier')

        details = self.tools.get_shift_details(shift_number='SHF-20261220-0001')
        self.assertEqual(details['duration_display'], '8h 0m')
        self.assertEqual(details['user_role'], 'cashier')

        # Formatting check
        formatted = self.orchestrator._format_tool_results_for_user(
            [{'function_name': 'get_employee_shift_kpi', 'result': result, 'error': None}],
            'show employee shift kpi',
        )
        self.assertIn('Employee Shift & KPI Report', formatted)
        self.assertIn('alice', formatted)
        self.assertIn('On-time: 100.0%', formatted)
        self.assertNotIn('{"', formatted)


if __name__ == '__main__':
    unittest.main()
