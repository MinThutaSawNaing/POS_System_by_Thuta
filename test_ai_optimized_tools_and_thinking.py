"""Tests for relaxed management tool guards, optimized database tools, and deeper thinking."""

import os
import unittest
import uuid
from unittest import mock

import ai_agent
import agent_orchestrator
from ai_agent import AIAgent, ChatResponse
from ai_tool_guard import coerce_number, guard_tool_call
from ai_tools import AITools, TOOL_METADATA
from agent_orchestrator import AgentOrchestrator
from app import (
    AI_MODELS, app, db, Branch, Coupon, Product, Supplier, Unit, User,
    SupplierCommunication, SupplierPriceAgreement,
)
from test_agent_plan_execute import _FakeBody, api_response


class RelaxedGuardTests(unittest.TestCase):
    def test_optional_nulls_whole_floats_percent_enums_and_aliases_pass_cleanly(self):
        params = {
            "update_product": {
                "properties": {
                    "product_id": {"type": "integer", "minimum": 1},
                    "price": {"type": "number", "minimum": 0},
                    "barcode": {"type": "string"},
                    "reorder_point": {"type": "integer", "minimum": 0},
                    "reason": {"type": "string"},
                },
                "required": ["product_id"],
            },
            "create_coupon": {
                "properties": {
                    "code": {"type": "string"},
                    "discount_type": {"type": "string", "enum": ["percent", "fixed"]},
                    "discount_value": {"type": "number", "minimum": 0.01},
                },
                "required": ["code", "discount_type", "discount_value"],
            },
        }
        # Whole-number float ID, int barcode, alias selling_price/moq, and optional None reason.
        res = guard_tool_call(
            "update_product",
            {
                "product_id": 7.0,
                "selling_price": "2,500 MMK",
                "barcode": 885001234,
                "moq": 15.0,
                "reason": None,
            },
            ["update_product"],
            params,
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.arguments["product_id"], 7)
        self.assertEqual(res.arguments["price"], 2500)
        self.assertEqual(res.arguments["barcode"], "885001234")
        self.assertEqual(res.arguments["reorder_point"], 15)
        self.assertNotIn("reason", res.arguments)

        # Case-insensitive enum & percentage string coercion.
        self.assertEqual(coerce_number("15%"), 15)
        res_cp = guard_tool_call(
            "create_coupon",
            {"code": "VIP15", "discount_type": " PERCENT ", "discount_value": "15%"},
            ["create_coupon"],
            params,
        )
        self.assertTrue(res_cp.ok, res_cp.error)
        self.assertEqual(res_cp.arguments["discount_type"], "percent")
        self.assertEqual(res_cp.arguments["discount_value"], 15)


class DeepThinkingReasoningTests(unittest.TestCase):
    def test_chat_uses_deepseek_high_thinking_and_larger_token_budget_by_default(self):
        agent = AIAgent(api_key="test-key")
        captured = {}

        def fake_post(url, headers=None, json=None, timeout=None):
            captured["url"] = url
            captured["json"] = dict(json)
            captured["timeout"] = timeout
            return _FakeBody(api_response(content="Thoughtful answer."))

        with mock.patch("ai_agent.requests.post", side_effect=fake_post):
            resp = agent.chat("Analyze branch margins")

        self.assertIsNone(resp.error)
        self.assertEqual(captured["url"], "https://api.deepseek.com/chat/completions")
        self.assertEqual(captured["json"]["thinking"], {"type": "enabled"})
        self.assertEqual(captured["json"]["reasoning_effort"], "high")
        self.assertNotIn("temperature", captured["json"])
        self.assertEqual(captured["json"]["max_tokens"], 8192)
        self.assertGreaterEqual(captured["timeout"], 120)

    def test_reasoning_effort_env_override_and_orchestrator_levels(self):
        with mock.patch.dict(os.environ, {"AI_REASONING_EFFORT": "max"}):
            self.assertEqual(AIAgent._default_reasoning_effort(), "max")
        with mock.patch.dict(os.environ, {"AI_REASONING_EFFORT": "low"}):
            self.assertEqual(AIAgent._default_reasoning_effort(), "low")

        agent_orchestrator.reset_orchestrator()
        orch = AgentOrchestrator(None, {})
        orch.set_request_context({"branch_id": 1, "user_id": 1, "role": "manager"})
        with mock.patch.object(
            orch, "_planner_chat",
            return_value=ChatResponse(content='{"intent":"chat","tools":[],"missing":[],"message":"Hi"}'),
        ) as planner:
            orch._verify_tool_intent("Hello")
        self.assertEqual(planner.call_args.kwargs["reasoning_effort"], "high")
        self.assertGreaterEqual(planner.call_args.kwargs["max_tokens"], 4096)


class OptimizedDatabaseToolsTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True)
        self._ctx = app.app_context()
        self._ctx.push()
        self.admin_id = User.query.filter_by(username="admin").first().id
        suffix = uuid.uuid4().hex[:6]
        self.branch = Branch(
            name=f"AI Opt {suffix}", code=f"AIO{suffix}", is_default=False, is_active=True
        )
        db.session.add(self.branch)
        db.session.commit()
        self.branch_id = self.branch.id
        self.tools = AITools(db, AI_MODELS)
        self.tools.set_context({"branch_id": self.branch_id, "user_id": self.admin_id, "role": "manager"})
        self._created_coupon_ids = []
        self._created_unit_ids = []
        self._created_supplier_ids = []

    def tearDown(self):
        try:
            for cid in self._created_coupon_ids:
                row = db.session.get(Coupon, cid)
                if row:
                    db.session.delete(row)
            for uid in self._created_unit_ids:
                row = db.session.get(Unit, uid)
                if row:
                    db.session.delete(row)
            for sid in self._created_supplier_ids:
                SupplierPriceAgreement.query.filter_by(supplier_id=sid).delete(synchronize_session=False)
                SupplierCommunication.query.filter_by(supplier_id=sid).delete(synchronize_session=False)
                row = db.session.get(Supplier, sid)
                if row:
                    db.session.delete(row)
            Product.query.filter_by(branch_id=self.branch_id).delete(synchronize_session=False)
            br = db.session.get(Branch, self.branch_id)
            if br:
                db.session.delete(br)
            db.session.commit()
        except Exception:
            db.session.rollback()
        finally:
            self._ctx.pop()

    def test_bulk_update_moq_and_universal_query(self):
        p1 = Product(name="Iced Tea", category="Drinks", price=1000.0, cost=600.0, stock=10,
                     reorder_point=2, reorder_enabled=False, branch_id=self.branch_id)
        p2 = Product(name="Lemon Soda", category="Drinks", price=2000.0, cost=1200.0, stock=5,
                     reorder_point=2, reorder_enabled=False, branch_id=self.branch_id)
        db.session.add_all([p1, p2])
        db.session.commit()

        # Bulk +10% price increase and MOQ update across category "Drinks" in ONE step.
        bulk = self.tools.bulk_update_products(
            category="Drinks", price_percent_change=10, reorder_point=8, reorder_enabled=True
        )
        self.assertTrue(bulk.get("success"), bulk)
        self.assertEqual(bulk["updated_count"], 2)
        db.session.expire_all()
        self.assertAlmostEqual(db.session.get(Product, p1.id).price, 1100.0)
        self.assertAlmostEqual(db.session.get(Product, p2.id).price, 2200.0)
        self.assertEqual(db.session.get(Product, p1.id).reorder_point, 8)
        self.assertTrue(db.session.get(Product, p1.id).reorder_enabled)

        # Single-item MOQ update by name.
        moq_res = self.tools.set_product_moq(reorder_point=12, product_name="Iced Tea", reorder_enabled=True)
        self.assertTrue(moq_res.get("success"), moq_res)
        self.assertEqual(moq_res["reorder_point"], 12)

        # Universal query tool across products with min_value filter & sort.
        q_res = self.tools.query_pos_records(
            entity="products", category="Drinks", min_value=1500, sort_by="price", sort_dir="desc"
        )
        self.assertEqual(q_res["total_matched"], 1)
        self.assertEqual(q_res["records"][0]["name"], "Lemon Soda")

    def test_coupon_unit_and_supplier_agreement_tools(self):
        code = f"SAVE{uuid.uuid4().hex[:5].upper()}"
        created_cp = self.tools.create_coupon(code=code, discount_type="percent", discount_value=15, name="VIP 15%")
        self.assertTrue(created_cp.get("success"), created_cp)
        self._created_coupon_ids.append(created_cp["coupon_id"])

        listed_cp = self.tools.get_coupon_summary(status="active", search=code)
        self.assertEqual(listed_cp["total_coupons"], 1)

        updated_cp = self.tools.update_coupon(code=code, discount_value=20, is_active=False)
        self.assertTrue(updated_cp.get("success"), updated_cp)
        self.assertFalse(updated_cp["is_active"])

        deleted_cp = self.tools.delete_coupon(code=code)
        self.assertTrue(deleted_cp.get("success"), deleted_cp)

        # Units CRUD.
        uname = f"Crate-{uuid.uuid4().hex[:4]}"
        usym = f"cr{uuid.uuid4().hex[:3]}"
        created_u = self.tools.create_unit(name=uname, symbol=usym, unit_type="count", factor_to_base=12.0)
        self.assertTrue(created_u.get("success"), created_u)
        self._created_unit_ids.append(created_u["unit_id"])
        self.assertTrue(any(u["id"] == created_u["unit_id"] for u in self.tools.get_unit_list()["units"]))
        self.assertTrue(self.tools.update_unit(unit_id=created_u["unit_id"], factor_to_base=24.0)["success"])
        self.assertTrue(self.tools.delete_unit(unit_id=created_u["unit_id"])["success"])

        # Supplier agreement & communication.
        sup = Supplier(name=f"Sup {uuid.uuid4().hex[:4]}", branch_id=self.branch_id)
        prod = Product(name="Coffee Beans", price=15000.0, cost=9000.0, stock=4, branch_id=self.branch_id)
        db.session.add_all([sup, prod])
        db.session.commit()
        self._created_supplier_ids.append(sup.id)

        agr = self.tools.set_supplier_price_agreement(supplier_id=sup.id, product_id=prod.id, agreed_price=8500.0, notes="Bulk Q1")
        self.assertTrue(agr.get("success"), agr)
        self.assertEqual(agr["agreed_price"], "8500.00")

        comm = self.tools.log_supplier_communication(
            supplier_id=sup.id, communication_type="call", subject="Restock ETA", content="Arriving Friday"
        )
        self.assertTrue(comm.get("success"), comm)

    def test_all_new_tools_are_registered_in_metadata(self):
        expected = {
            "query_pos_records", "bulk_update_products", "set_product_moq",
            "get_coupon_summary", "create_coupon", "update_coupon", "delete_coupon",
            "get_unit_list", "create_unit", "update_unit", "delete_unit",
            "set_supplier_price_agreement", "log_supplier_communication",
            "record_ledger_expense", "create_ledger_journal",
        }
        self.assertTrue(expected.issubset(set(TOOL_METADATA)))


if __name__ == "__main__":
    unittest.main()
