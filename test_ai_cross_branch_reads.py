"""Tests for AI Agent cross-branch read visibility, branch resolution, and overview KPIs.

Verifies that when a user selects Main Branch (or any branch) as active:
  * Default calls without branch args still scope strictly to the active branch.
  * Passing ``branch_name`` (full name, partial name, branch code, or "other branch")
    or ``branch_id`` reads another branch's live inventory, sales, customers, debts,
    categories, promotions, coupons, shifts, and universal POS records.
  * Passing ``all_branches=True`` queries across all branches with per-branch labels
    and breakdowns.
  * ``get_cross_branch_overview`` returns side-by-side KPIs and company-wide totals.
  * ``AgentOrchestrator`` injects the live branch directory into prompts and answers
    cross-branch questions cleanly while keeping branch-local writes safely scoped.
"""

import json
import unittest
import uuid
from datetime import datetime
from unittest import mock

import agent_orchestrator
from agent_orchestrator import AgentOrchestrator, SYSTEM_PROMPT
from ai_tool_guard import guard_tool_call
from ai_tools import AITools, TOOL_METADATA
from app import (
    AI_MODELS, app, db, Branch, Category, Coupon, Customer, Debt, Product, Sale, SaleItem, User,
)
from test_agent_plan_execute import _FakeBody, api_response


class CrossBranchReadsTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True)
        self._ctx = app.app_context()
        self._ctx.push()
        try:
            self.admin = User.query.filter_by(username="admin").first()
            suffix = uuid.uuid4().hex[:6].upper()
            self.main_branch = Branch(
                name=f"Yangon Main {suffix}", code=f"YGN{suffix}", is_default=False, is_active=True
            )
            self.other_branch = Branch(
                name=f"Mandalay Hub {suffix}", code=f"MDY{suffix}", is_default=False, is_active=True
            )
            db.session.add_all([self.main_branch, self.other_branch])
            db.session.commit()
            self.suffix = suffix

            # Seed distinct products, sales, customers, debts, categories, coupons in each branch
            self.cat_main = Category(name=f"Drinks {suffix}", branch_id=self.main_branch.id, is_active=True)
            self.cat_other = Category(name=f"Snacks {suffix}", branch_id=self.other_branch.id, is_active=True)
            db.session.add_all([self.cat_main, self.cat_other])
            db.session.flush()

            self.prod_main = Product(
                name=f"Cola Classic {suffix}", sku=f"COLA-M-{suffix}", product_number=f"PM-{suffix}",
                barcode=f"BM{suffix}", category=self.cat_main.name, category_id=self.cat_main.id,
                price=1500.0, cost=900.0, stock=40, reorder_point=10, reorder_enabled=True,
                branch_id=self.main_branch.id,
            )
            self.prod_other = Product(
                name=f"Cola Classic {suffix}", sku=f"COLA-O-{suffix}", product_number=f"PO-{suffix}",
                barcode=f"BO{suffix}", category=self.cat_other.name, category_id=self.cat_other.id,
                price=1800.0, cost=1000.0, stock=4, reorder_point=10, reorder_enabled=True,
                branch_id=self.other_branch.id,
            )
            self.prod_other_only = Product(
                name=f"Mandalay Tea {suffix}", sku=f"TEA-O-{suffix}", product_number=f"PTO-{suffix}",
                barcode=f"BTO{suffix}", category=self.cat_other.name, category_id=self.cat_other.id,
                price=3500.0, cost=2000.0, stock=25, reorder_point=5, reorder_enabled=True,
                branch_id=self.other_branch.id,
            )
            db.session.add_all([self.prod_main, self.prod_other, self.prod_other_only])

            self.cust_other = Customer(
                name=f"U Ba {suffix}", phone="099990001", branch_id=self.other_branch.id
            )
            db.session.add(self.cust_other)
            db.session.flush()

            self.debt_other = Debt(
                customer_id=self.cust_other.id, amount=50000.0, balance=20000.0,
                status="partial", branch_id=self.other_branch.id,
            )
            self.sale_main = Sale(
                transaction_id=f"TX-M-{suffix}", tax=0.0,
                total=3000.0, payment_method="cash", date=datetime.utcnow(),
                branch_id=self.main_branch.id, user_id=self.admin.id,
            )
            self.sale_other = Sale(
                transaction_id=f"TX-O-{suffix}", tax=0.0,
                total=7200.0, payment_method="cash", date=datetime.utcnow(),
                branch_id=self.other_branch.id, user_id=self.admin.id,
            )
            db.session.add_all([self.debt_other, self.sale_main, self.sale_other])
            db.session.flush()

            db.session.add_all([
                SaleItem(sale_id=self.sale_main.id, product_id=self.prod_main.id, quantity=2, price=1500.0, tax=0.0),
                SaleItem(sale_id=self.sale_other.id, product_id=self.prod_other.id, quantity=4, price=1800.0, tax=0.0),
            ])
            self.coupon_other = Coupon(
                code=f"MDY{suffix}", name="Mandalay Promo", discount_type="percent",
                discount_value=10.0, is_active=True, branch_id=self.other_branch.id,
            )
            db.session.add(self.coupon_other)
            db.session.commit()
        except Exception:
            db.session.rollback()
            self._ctx.pop()
            raise

        # Active branch is MAIN branch
        self.tools = AITools(db, AI_MODELS)
        self.tools.set_context({
            "branch_id": self.main_branch.id,
            "user_id": self.admin.id,
            "role": "manager",
        })

    def tearDown(self):
        try:
            for bid in (self.main_branch.id, self.other_branch.id):
                sale_ids = [s.id for s in Sale.query.filter_by(branch_id=bid).all()]
                if sale_ids:
                    SaleItem.query.filter(SaleItem.sale_id.in_(sale_ids)).delete(synchronize_session=False)
                Sale.query.filter_by(branch_id=bid).delete(synchronize_session=False)
                Debt.query.filter_by(branch_id=bid).delete(synchronize_session=False)
                Customer.query.filter_by(branch_id=bid).delete(synchronize_session=False)
                Coupon.query.filter_by(branch_id=bid).delete(synchronize_session=False)
                Product.query.filter_by(branch_id=bid).delete(synchronize_session=False)
                Category.query.filter_by(branch_id=bid).delete(synchronize_session=False)
                br = db.session.get(Branch, bid)
                if br:
                    db.session.delete(br)
            db.session.commit()
        except Exception:
            db.session.rollback()
        finally:
            self._ctx.pop()

    def test_default_calls_stay_active_branch_while_branch_name_and_id_read_other_branch(self):
        # Default (no branch arg): strictly Main Branch
        default_inv = self.tools.get_inventory_status()
        self.assertEqual(default_inv["branch_id"], self.main_branch.id)
        self.assertEqual([r["product_id"] for r in default_inv["inventory"]], [self.prod_main.id])

        # Target other branch by partial name ("Mandalay Hub <suffix>")
        other_inv = self.tools.get_inventory_status(branch_name=f"Mandalay Hub {self.suffix}")
        self.assertEqual(other_inv["branch_id"], self.other_branch.id)
        self.assertEqual(other_inv["branch_name"], self.other_branch.name)
        self.assertEqual({r["product_id"] for r in other_inv["inventory"]},
                         {self.prod_other.id, self.prod_other_only.id})

        # Target other branch by branch code
        other_search = self.tools.search_products(f"Mandalay Tea {self.suffix}", branch_name=self.other_branch.code)
        self.assertEqual(other_search["total_products"], 1)
        self.assertEqual(other_search["inventory"][0]["current_stock"], 25)
        self.assertEqual(other_search["inventory"][0]["branch_name"], self.other_branch.name)

        # Target other branch product details by branch_id
        details = self.tools.get_product_details(product_id=self.prod_other_only.id, branch_id=self.other_branch.id)
        self.assertEqual(details["name"], self.prod_other_only.name)
        self.assertEqual(details["branch_id"], self.other_branch.id)
        self.assertEqual(details["branch_name"], self.other_branch.name)

        # Low stock, sales, sales trends, customers, debts, categories, coupons in other branch
        low = self.tools.get_low_stock_items(branch_id=self.other_branch.id)
        self.assertEqual(low["summary"]["low_stock_count"], 1)
        self.assertEqual(low["items"][0]["product_id"], self.prod_other.id)

        sales = self.tools.get_sales_summary(days=30, branch_name=self.other_branch.code)
        self.assertEqual(sales["transaction_count"], 1)
        self.assertEqual(sales["total_sales"], "7,200.00")
        self.assertEqual(sales["branch_name"], self.other_branch.name)

        trends = self.tools.get_sales_trends(days=30, branch_id=self.other_branch.id)
        self.assertEqual(trends["top_selling_products"][0]["product_id"], self.prod_other.id)
        self.assertEqual(trends["top_selling_products"][0]["total_quantity"], 4)

        custs = self.tools.get_customer_summary(branch_id=self.other_branch.id)
        self.assertEqual(custs["total_customers"], 1)
        self.assertEqual(custs["customers"][0]["name"], self.cust_other.name)

        debts = self.tools.get_debt_summary(branch_id=self.other_branch.id)
        self.assertEqual(debts["debts"][0]["balance"], "20,000.00")

        cats = self.tools.get_category_summary(branch_id=self.other_branch.id)
        self.assertEqual(cats["categories"][0]["name"], self.cat_other.name)

        coupons = self.tools.get_coupon_summary(search=self.coupon_other.code, branch_id=self.other_branch.id)
        self.assertEqual(coupons["total_coupons"], 1)

        # Universal query_pos_records on other branch
        qres = self.tools.query_pos_records(entity="products", branch_name=self.other_branch.code)
        self.assertEqual(qres["total_matched"], 2)
        self.assertEqual(qres["branch_id"], self.other_branch.id)

    def test_all_branches_flag_and_cross_branch_overview(self):
        # Search across all branches finds Cola in BOTH Main and Mandalay
        all_cola = self.tools.search_products(f"Cola Classic {self.suffix}", all_branches=True)
        self.assertEqual(all_cola["scope"], "all_branches")
        self.assertEqual(all_cola["total_products"], 2)
        found_branches = {row["branch_name"]: row["current_stock"] for row in all_cola["inventory"]}
        self.assertEqual(found_branches[self.main_branch.name], 40)
        self.assertEqual(found_branches[self.other_branch.name], 4)

        # Sales summary across all branches includes by_branch breakdown
        all_sales = self.tools.get_sales_summary(days=30, all_branches=True)
        self.assertEqual(all_sales["scope"], "all_branches")
        by_bid = {b["branch_id"]: b["total_sales"] for b in all_sales["by_branch"]}
        self.assertEqual(by_bid[self.main_branch.id], "3,000.00")
        self.assertEqual(by_bid[self.other_branch.id], "7,200.00")

        # Dedicated side-by-side overview tool
        overview = self.tools.get_cross_branch_overview(days=30)
        self.assertEqual(overview["scope"], "all_branches")
        by_id = {b["branch_id"]: b for b in overview["branches"]}
        self.assertIn(self.main_branch.id, by_id)
        self.assertIn(self.other_branch.id, by_id)
        self.assertTrue(by_id[self.main_branch.id]["is_current_active"])
        self.assertFalse(by_id[self.other_branch.id]["is_current_active"])
        self.assertEqual(by_id[self.main_branch.id]["total_stock_units"], 40)
        self.assertEqual(by_id[self.other_branch.id]["total_stock_units"], 29)
        self.assertEqual(by_id[self.other_branch.id]["low_stock_count"], 1)
        self.assertEqual(by_id[self.other_branch.id]["sales_revenue"], "7,200.00")
        self.assertEqual(by_id[self.other_branch.id]["outstanding_debt_total"], "20,000.00")

    def test_guard_maps_branch_alias_and_orchestrator_injects_branch_directory(self):
        # Guard maps `branch` alias -> `branch_name`
        guarded = guard_tool_call(
            "search_products",
            {"query": "Cola", "branch": self.other_branch.code},
            ["search_products"],
            {"search_products": TOOL_METADATA["search_products"]["parameters"]},
        )
        self.assertTrue(guarded.ok, guarded.error)
        self.assertEqual(guarded.arguments["branch_name"], self.other_branch.code)

        # Orchestrator injects live branch directory & answers cross-branch question from Main Branch
        agent_orchestrator.reset_orchestrator()
        orch = AgentOrchestrator(db, AI_MODELS, app=app)
        orch.set_request_context({
            "branch_id": self.main_branch.id,
            "user_id": self.admin.id,
            "role": "manager",
        })
        branch_dir = orch._describe_branches_context()
        self.assertIn(self.main_branch.name, branch_dir)
        self.assertIn(self.other_branch.name, branch_dir)
        self.assertIn("ACTIVE", branch_dir)
        self.assertIn("branch_name", SYSTEM_PROMPT)
        self.assertIn("get_cross_branch_overview", SYSTEM_PROMPT)

        decision = json.dumps({"intent": "tools", "tools": ["search_products"]})
        tool_reply = api_response(tool_calls=[{
            "id": "call_cb_1",
            "name": "search_products",
            "arguments": {"query": f"Mandalay Tea {self.suffix}", "branch_name": self.other_branch.code},
        }])
        with mock.patch("ai_agent.requests.post", side_effect=[
            _FakeBody(api_response(content=decision)),
            _FakeBody(tool_reply),
        ]):
            result = orch.process_command(
                f"How much Mandalay Tea {self.suffix} is in {self.other_branch.name}?",
                user_id=self.admin.id,
            )

        self.assertTrue(result["success"], result)
        self.assertIn(self.other_branch.name, result["message"])
        self.assertIn("25 units", result["message"])


if __name__ == "__main__":
    unittest.main()
