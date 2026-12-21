"""Tests for Agent vs Q&A mode and updated POS AI agent resources/tools."""

import json
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import agent_orchestrator
import ai_tools
from agent_orchestrator import AGENT_MODE, QA_MODE, AgentOrchestrator, normalize_agent_mode
from ai_agent import ChatResponse, ToolCall
from app import (
    Branch,
    Category,
    Product,
    User,
    WarehouseTransfer,
    app,
    db,
    AI_MODELS,
    get_setting,
)


def _preflight_json(intent="tools", tools=None, missing=None, message=""):
    return ChatResponse(
        content=json.dumps({
            "intent": intent,
            "tools": tools or [],
            "missing": missing or [],
            "message": message,
        }),
        tool_calls=[],
        finish_reason="stop",
    )


class TestAgentModesAndResources(unittest.TestCase):
    def setUp(self):
        app.config["TESTING"] = True
        self.ctx = app.app_context()
        self.ctx.push()
        db.create_all()

        self.branch = Branch.query.filter_by(is_default=True).first()
        if self.branch is None:
            self.branch = Branch(name="Main Branch", code="MAIN", is_default=True, is_active=True)
            db.session.add(self.branch)
            db.session.commit()

        self.manager = User.query.filter_by(username="mode_test_manager").first()
        if self.manager is None:
            self.manager = User(
                username="mode_test_manager",
                password="x",
                role="manager",
                branch_id=self.branch.id,
            )
            db.session.add(self.manager)
            db.session.commit()

        self.orchestrator = AgentOrchestrator(db, AI_MODELS, get_setting, app)
        self.orchestrator.set_request_context({
            "branch_id": self.branch.id,
            "user_id": self.manager.id,
            "role": "manager",
        })

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    # --- Mode normalization & Q&A hard read-only enforcement ---

    def test_normalize_agent_mode(self):
        self.assertEqual(normalize_agent_mode(None), AGENT_MODE)
        self.assertEqual(normalize_agent_mode(""), AGENT_MODE)
        self.assertEqual(normalize_agent_mode("agent"), AGENT_MODE)
        self.assertEqual(normalize_agent_mode("qa"), QA_MODE)
        self.assertEqual(normalize_agent_mode("Q&A"), QA_MODE)
        self.assertEqual(normalize_agent_mode("readonly"), QA_MODE)
        self.assertEqual(normalize_agent_mode("unknown"), AGENT_MODE)

    def test_qa_mode_strips_all_mutating_tools_from_registry_and_filter(self):
        self.orchestrator._active_mode = AGENT_MODE
        agent_registry = self.orchestrator._get_tool_registry()
        self.assertTrue(any(meta["mutates"] for meta in agent_registry.values()))

        self.orchestrator._active_mode = QA_MODE
        try:
            qa_registry = self.orchestrator._get_tool_registry()
            self.assertGreater(len(qa_registry), 20)
            self.assertFalse(any(meta["mutates"] for meta in qa_registry.values()))
            self.assertIn("get_label_profiles", qa_registry)
            self.assertIn("get_accounting_vouchers", qa_registry)
            self.assertNotIn("update_product_price", qa_registry)
            self.assertNotIn("delete_product", qa_registry)

            filtered = self.orchestrator._filter_tools_for_query("change price of Cola to 2500")
            filtered_names = {t["function"]["name"] for t in filtered}
            self.assertFalse(any(ai_tools.TOOL_METADATA[n]["mutates"] for n in filtered_names))
        finally:
            self.orchestrator._active_mode = AGENT_MODE

    def test_qa_mode_rejects_mutating_tool_execution_defense_in_depth(self):
        self.orchestrator._active_mode = QA_MODE
        try:
            tc = ToolCall(
                id="call_mut_1",
                function_name="update_product_price",
                arguments={"product_id": 1, "price": 5000},
            )
            results = self.orchestrator._execute_tools_with_context([tc])
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0]["rejected"])
            self.assertIn("Q&A", results[0]["error"])
        finally:
            self.orchestrator._active_mode = AGENT_MODE

    def test_qa_mode_blocks_pending_delivery_delete_confirmation(self):
        self.orchestrator.session_context["delivery_delete_pending"] = {
            "delivery_id": 999,
            "reason": "duplicate",
            "scope": {
                "user_id": self.manager.id,
                "role": "manager",
                "branch_id": self.branch.id,
            },
        }
        result = self.orchestrator.process_command("yes", user_id=self.manager.id, mode=QA_MODE)
        self.assertTrue(result["success"])
        self.assertEqual(result["mode"], QA_MODE)
        self.assertIn("Q&A", result["message"])
        # Pending approval is preserved until user switches to Agent mode
        self.assertIn("delivery_delete_pending", self.orchestrator.session_context)

    def test_qa_mode_allows_read_only_live_data_and_reports_mode(self):
        with mock.patch.object(
            self.orchestrator,
            "_planner_chat",
            return_value=_preflight_json(intent="tools", tools=["get_label_profiles"]),
        ), mock.patch.object(
            self.orchestrator.agent,
            "chat",
            return_value=ChatResponse(
                content="",
                tool_calls=[ToolCall(id="c1", function_name="get_label_profiles", arguments={})],
                finish_reason="tool_calls",
            ),
        ):
            result = self.orchestrator.process_command(
                "Show my branch label printing profiles",
                user_id=self.manager.id,
                mode=QA_MODE,
            )
        self.assertTrue(result["success"])
        self.assertEqual(result["mode"], QA_MODE)
        self.assertIn("Label Printing Profiles", result["message"])

    def test_chat_endpoint_forwards_mode_parameter(self):
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = self.manager.id
            sess["role"] = "manager"
            sess["branch_id"] = self.branch.id

        fake_orch = mock.MagicMock()
        fake_orch.process_command.return_value = {
            "success": True,
            "mode": QA_MODE,
            "message": "Read-only answer",
            "plan": None,
            "step_results": [],
        }
        with mock.patch("app.get_ai_orchestrator", return_value=fake_orch):
            resp = client.post(
                "/api/agent/chat",
                json={"command": "How does Excel import work?", "mode": "qa"},
            )
        self.assertEqual(resp.status_code, 200)
        payload = resp.get_json()
        self.assertTrue(payload["success"])
        self.assertEqual(payload["mode"], QA_MODE)
        fake_orch.process_command.assert_called_once_with(
            "How does Excel import work?", self.manager.id, mode="qa"
        )

    # --- Upgraded & new POS tools ---

    def test_get_label_profiles_returns_branch_profiles(self):
        result = self.orchestrator.ai_tools.get_label_profiles()
        self.assertNotIn("error", result)
        self.assertEqual(result["branch_id"], self.branch.id)
        self.assertGreaterEqual(result["total_profiles"], 1)
        self.assertTrue(any(p["is_default"] for p in result["profiles"]))

    def test_get_accounting_vouchers_graceful_when_inactive(self):
        result = self.orchestrator.ai_tools.get_accounting_vouchers()
        # Either returns vouchers (if accounting is active) or a clean activation message
        self.assertTrue("vouchers" in result or "error" in result)

    def test_category_path_and_top_level_group_in_tools(self):
        root = Category(name="Beverages", branch_id=self.branch.id, is_active=True)
        db.session.add(root)
        db.session.flush()
        child = Category(name="Soda", parent_id=root.id, branch_id=self.branch.id, is_active=True)
        db.session.add(child)
        db.session.flush()
        prod = Product(
            name="GroupTest Cola",
            barcode="9990001112223",
            price=1500,
            cost=1000,
            stock=12,
            category="Beverages / Soda",
            category_id=child.id,
            branch_id=self.branch.id,
        )
        db.session.add(prod)
        db.session.commit()

        cat_summary = self.orchestrator.ai_tools.get_category_summary()
        soda_row = next(c for c in cat_summary["categories"] if c["id"] == child.id)
        self.assertEqual(soda_row["path"], "Beverages / Soda")
        self.assertEqual(soda_row["top_level_category"], "Beverages")

        search = self.orchestrator.ai_tools.search_products("GroupTest Cola")
        self.assertEqual(search["inventory"][0]["category_path"], "Beverages / Soda")
        self.assertEqual(search["inventory"][0]["top_level_category"], "Beverages")

        details = self.orchestrator.ai_tools.get_product_details(product_id=prod.id)
        self.assertEqual(details["category_path"], "Beverages / Soda")
        self.assertEqual(details["top_level_category"], "Beverages")

    def test_warehouse_transfer_history_reads_snapshots_and_filters(self):
        snap = {
            "product_name": "Historical Deleted Item",
            "sku": "HIST-001",
            "product_code": "P-HIST-1",
            "target_branch_name": self.branch.name,
            "performed_by": self.manager.username,
            "category": "Beverages / Soda",
            "unit": "pcs",
        }
        tr = WarehouseTransfer(
            product_id=None,
            branch_id=self.branch.id,
            quantity=15,
            batch_number="LOT-42",
            transfer_batch_id="BATCH-XYZ",
            history_snapshot=json.dumps(snap),
            performed_by=self.manager.id,
            created_at=datetime.utcnow(),
        )
        db.session.add(tr)
        db.session.commit()

        res = self.orchestrator.ai_tools.get_warehouse_transfer_history(query="HIST-001")
        self.assertEqual(res["total_transfers"], 1)
        row = res["transfers"][0]
        self.assertEqual(row["reference"], f"WT-{tr.id:08d}")
        self.assertEqual(row["transfer_batch_id"], "BATCH-XYZ")
        self.assertEqual(row["product_name"], "Historical Deleted Item")
        self.assertEqual(row["target_branch_name"], self.branch.name)

    def test_system_prompt_and_widget_cover_new_resources_and_modes(self):
        prompt = agent_orchestrator.SYSTEM_PROMPT.lower()
        for phrase in (
            "label printing",
            "voucher double entry",
            "top level category",
            "import excel",
            "transfer history",
            "wt-",
            "printable purchase invoices",
        ):
            self.assertIn(phrase, prompt, f"SYSTEM_PROMPT missing {phrase!r}")

        widget = (Path(__file__).resolve().parent / "templates" / "ai_agent_widget.html").read_text(encoding="utf-8")
        for token in (
            'id="loliModeAgent"',
            'id="loliModeQa"',
            'data-mode="agent"',
            'data-mode="qa"',
            "loli-assistant-mode-v1",
            "mode:currentMode",
        ):
            self.assertIn(token, widget)


if __name__ == "__main__":
    unittest.main()
