"""Contract tests for the PLAN-THEN-EXECUTE AgentOrchestrator.

Contract under test (see docs/AGENT_EXTENSION.md):
  * process_command returns {"success", "message", "plan", "step_results"};
    each step_result has {step, tool, status in {"ok", "failed", "skipped"},
    result|error}.
  * Plans are capped at 5 steps; invalid plans retry once. A write request never
    falls back to unvalidated single-shot execution.
  * "$from": "stepN.path" argument references are resolved between steps.
  * Execution fails fast: after a failed step every later step is "skipped".
  * There is no permission/approval layer: mutating tools execute in the same
    deterministic loop as reads.
  * The final summary chat call receives truncated (compacted) results and
    must report an incomplete task when any step failed.

No real API calls and no real database writes: ai_agent.requests.post is
mocked with scripted fake responses (style of test_ai_no_mock_data.py) and
tool execution is stubbed at the orchestrator/ai_tools boundary.
"""

import json
import unittest
from unittest import mock

import ai_agent
import ai_tools
import agent_orchestrator
from agent_orchestrator import AgentOrchestrator

# The plan loop has shipped; these tests run against the real implementation.
RESOLVER_NAME = next(
    (n for n in dir(AgentOrchestrator)
     if "resolve" in n.lower() and ("from" in n.lower() or "ref" in n.lower())),
    None,
)


class _FakeBody:
    """Minimal requests.Response stand-in for scripted API bodies."""

    status_code = 200

    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


def api_response(content="", tool_calls=None, finish_reason=None):
    """Build a fake OpenAI-style /chat/completions JSON body."""
    message = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = [{
            "id": tc["id"],
            "type": "function",
            "function": {
                "name": tc["name"],
                "arguments": (
                    tc["arguments"]
                    if isinstance(tc["arguments"], str)
                    else json.dumps(tc["arguments"])
                ),
            },
        } for tc in tool_calls]
        finish_reason = finish_reason or "tool_calls"
    return {
        "choices": [{"message": message, "finish_reason": finish_reason or "stop"}],
        "usage": {},
    }


def plan_response(description, steps, call_id="c1"):
    """A scripted propose_plan tool-call response."""
    return api_response(tool_calls=[{
        "id": call_id,
        "name": "propose_plan",
        "arguments": {"description": description, "steps": steps},
    }])


class PlanExecuteTestBase(unittest.TestCase):
    def setUp(self):
        agent_orchestrator.reset_orchestrator()
        self.orchestrator = AgentOrchestrator(None, {})
        self.orchestrator.set_request_context(
            {"branch_id": 1, "user_id": 1, "role": "manager"}
        )
        self.chat_payloads = []
        self.intent_patch = mock.patch.object(
            self.orchestrator, '_verify_tool_intent', return_value={
                'intent': 'tools', 'tools': list(self.orchestrator.agent.tool_functions),
                'missing': [], 'message': ''})
        self.intent_patch.start()
        self.addCleanup(self.intent_patch.stop)

    def tearDown(self):
        agent_orchestrator.reset_orchestrator()

    def script(self, *responses):
        """Patch ai_agent.requests.post with a scripted sequence of bodies."""
        queue = list(responses)

        def fake_post(url, headers=None, json=None, timeout=None, **kwargs):
            self.chat_payloads.append(json)
            return _FakeBody(queue.pop(0))

        return mock.patch.object(ai_agent.requests, "post", side_effect=fake_post)

    def fake_execute_ok(self, tool_calls):
        tc = tool_calls[0]
        return [{
            "tool_call_id": tc.id,
            "function_name": tc.function_name,
            "result": {"ok": True},
            "error": None,
        }]


class PlanValidationTests(PlanExecuteTestBase):
    """Invalid plans must not escape into unvalidated tool execution."""

    def test_plan_with_more_than_five_steps_is_rejected(self):
        steps = [{"step": f"s{i}", "tool": "get_inventory_status", "args": {}}
                 for i in range(6)]
        with self.script(plan_response("big plan", steps)), \
             mock.patch.object(self.orchestrator, "_execute_tools_with_context",
                               side_effect=self.fake_execute_ok) as execute:
            result = self.orchestrator.process_command("do six things", user_id=1)

        self.assertFalse(result["success"])
        self.assertIn("no changes were made", result["message"].lower())
        execute.assert_not_called()
        self.assertEqual(len(self.chat_payloads), 1)

    def test_unknown_tool_name_in_plan_is_rejected(self):
        steps = [{"step": "s1", "tool": "delete_everything", "args": {}}]
        with self.script(plan_response("bad tool", steps)), \
             mock.patch.object(self.orchestrator, "_execute_tools_with_context",
                               side_effect=self.fake_execute_ok) as execute:
            result = self.orchestrator.process_command("use a fake tool", user_id=1)

        self.assertFalse(result["success"])
        execute.assert_not_called()
        self.assertEqual(result["step_results"], [])

    def test_malformed_plan_json_retries_once_without_running_tools(self):
        malformed = api_response(tool_calls=[{
            "id": "c1", "name": "propose_plan", "arguments": "{not valid json",
        }])
        retry = plan_response("still broken", "not-a-list", call_id="c2")

        with self.script(malformed, retry), \
             mock.patch.object(self.orchestrator, "_execute_tools_with_context",
                               side_effect=self.fake_execute_ok) as execute:
            result = self.orchestrator.process_command(
                "garbage plan please", user_id=1)

        self.assertFalse(result["success"])
        execute.assert_not_called()
        self.assertEqual(len(self.chat_payloads), 2)
        retry_prompt = self.chat_payloads[1]["messages"][-1]["content"]
        self.assertIn("not valid JSON", retry_prompt)

    def test_truncated_plan_never_falls_back_to_writes(self):
        truncated = api_response(tool_calls=[{
            "id": "c1", "name": "propose_plan",
            "arguments": {"steps": [{"tool": "create_purchase_order", "args": {
                "supplier_id": 1, "items": [{"product_id": 5, "quantity": 10}]}}]},
        }], finish_reason="length")
        with self.script(truncated), \
             mock.patch.object(self.orchestrator, "_execute_tools_with_context",
                               side_effect=self.fake_execute_ok) as execute:
            result = self.orchestrator.process_command("order 10 cola", user_id=1)

        self.assertFalse(result["success"])
        execute.assert_not_called()
        self.assertEqual(len(self.chat_payloads), 1)
        self.assertGreater(self.chat_payloads[0]["max_tokens"], 900)

    def test_clarification_plan_asks_without_running_tools(self):
        clarification = api_response(tool_calls=[{
            "id": "c1", "name": "propose_plan",
            "arguments": {"description": "Supplier is required", "steps": [],
                          "needs_clarification": True,
                          "question": "Which supplier should I order from?"},
        }])
        with self.script(clarification), \
             mock.patch.object(self.orchestrator, "_execute_tools_with_context",
                               side_effect=self.fake_execute_ok) as execute:
            result = self.orchestrator.process_command(
                "Create a purchase order for cola", user_id=1)

        self.assertTrue(result["success"])
        self.assertEqual(result["message"], "Which supplier should I order from?")
        self.assertTrue(result["plan"]["needs_clarification"])
        self.assertEqual(result["step_results"], [])
        execute.assert_not_called()


class ComplexRequestRoutingTests(PlanExecuteTestBase):
    def test_low_stock_order_request_reaches_the_validated_planner(self):
        steps = [
            {"step": "check stock", "tool": "get_low_stock_items", "args": {}},
            {"step": "create order", "tool": "create_purchase_order", "args": {
                "supplier_id": 1,
                "items": [{"product_id": 5, "quantity": 10}]}},
        ]
        low_stock = mock.Mock(return_value={"items": [{"product_id": 5}]})
        create_order = mock.Mock(return_value={"success": True, "po_number": "PO-1"})
        with self.script(plan_response("check and order", steps)), \
             mock.patch.dict(self.orchestrator.agent.tool_functions, {
                 "get_low_stock_items": low_stock,
                 "create_purchase_order": create_order,
             }):
            result = self.orchestrator.process_command(
                "Check low stock and create purchase orders for them", user_id=1)

        self.assertTrue(result["success"], result)
        self.assertEqual([step["tool"] for step in result["plan"]["steps"]],
                         ["get_low_stock_items", "create_purchase_order"])
        low_stock.assert_called_once()
        create_order.assert_called_once()
        self.assertEqual(result["step_results"][-1]["status"], "ok")


class PlanHistoryTests(PlanExecuteTestBase):
    def test_single_step_plan_leaves_no_orphan_tool_history(self):
        steps = [{"step": "inventory", "tool": "get_inventory_status", "args": {}}]
        inventory = mock.Mock(return_value={"total_products": 0, "inventory": []})
        with self.script(plan_response("read inventory", steps),
                         api_response(content="Ready for the next question.")), \
             mock.patch.dict(self.orchestrator.agent.tool_functions,
                             {"get_inventory_status": inventory}):
            result = self.orchestrator.process_command("show inventory report", user_id=1)
            self.assertTrue(result["success"], result)
            self.orchestrator.agent.chat(message="What next?")

        roles = [message["role"] for message in self.chat_payloads[-1]["messages"]]
        self.assertNotIn("tool", roles)
        self.assertEqual(roles[-1], "user")


class FromReferenceResolutionTests(PlanExecuteTestBase):
    """$from references must be resolved between plan steps."""

    def test_resolver_direct_unit_test(self):
        resolver = getattr(self.orchestrator, RESOLVER_NAME)
        step_outputs = {
            1: {"supplier": {"supplier_id": 7}, "items": [{"product_id": 3}]},
        }
        args = {
            "supplier_id": {"$from": "step1.supplier.supplier_id"},
            "note": "static value stays",
        }
        try:
            resolved = resolver(args, step_outputs)
        except TypeError:
            resolved = resolver(args)
        self.assertEqual(resolved["supplier_id"], 7)
        self.assertEqual(resolved["note"], "static value stays")

    def test_step2_arg_referencing_step1_output_via_scripted_plan(self):
        steps = [
            {"step": "find supplier", "tool": "get_supplier_list", "args": {}},
            {"step": "supplier details", "tool": "get_supplier_details",
             "args": {"supplier_id": {"$from": "step1.suppliers.0.supplier_id"}}},
        ]
        summary = api_response(content="Supplier details retrieved.")
        executed = []

        def fake_execute(tool_calls):
            tc = tool_calls[0]
            executed.append((tc.function_name, dict(tc.arguments)))
            if tc.function_name == "get_supplier_list":
                tc_result = {"suppliers": [{"supplier_id": 42, "name": "Acme"}]}
            else:
                tc_result = {"supplier_id": 42}
            return [{
                "tool_call_id": tc.id,
                "function_name": tc.function_name,
                "result": tc_result,
                "error": None,
            }]

        with self.script(plan_response("lookup then detail", steps), summary), \
             mock.patch.object(self.orchestrator, "_execute_tools_with_context",
                               side_effect=fake_execute):
            result = self.orchestrator.process_command(
                "show details for the first supplier", user_id=1)

        self.assertTrue(result["success"])
        detail_calls = [c for c in executed if c[0] == "get_supplier_details"]
        self.assertTrue(detail_calls)
        # The literal $from marker must never reach the tool layer.
        self.assertEqual(detail_calls[0][1].get("supplier_id"), 42)
        self.assertNotIn("$from", json.dumps(executed))


class FailStopTests(PlanExecuteTestBase):
    def test_step_failure_stops_later_steps_and_marks_skipped(self):
        steps = [
            {"step": "one", "tool": "get_inventory_status", "args": {}},
            {"step": "two", "tool": "get_supplier_list", "args": {}},
            {"step": "three", "tool": "search_products", "args": {"query": "cola"}},
        ]
        incomplete_summary = api_response(
            content="The task could not be completed: step two failed.")
        calls = {"n": 0}

        def fake_execute(tool_calls):
            calls["n"] += 1
            tc = tool_calls[0]
            if calls["n"] == 2:
                raise RuntimeError("boom on step two")
            return [{
                "tool_call_id": tc.id,
                "function_name": tc.function_name,
                "result": {"ok": True},
                "error": None,
            }]

        with self.script(plan_response("three steps", steps),
                         incomplete_summary), \
             mock.patch.object(self.orchestrator, "_execute_tools_with_context",
                               side_effect=fake_execute):
            result = self.orchestrator.process_command("run three steps", user_id=1)

        step_results = result["step_results"]
        self.assertEqual(len(step_results), 3)
        self.assertEqual(step_results[0]["status"], "ok")
        self.assertEqual(step_results[1]["status"], "failed")
        self.assertIn("boom on step two", step_results[1].get("error", ""))
        self.assertEqual(step_results[2]["status"], "skipped")
        self.assertEqual(calls["n"], 2)  # step three never executed


class PlanStepLimitTests(unittest.TestCase):
    """The plan-step cap is an admin setting, clamped to a safe range."""

    def _orchestrator(self, value):
        orch = AgentOrchestrator(
            None, {}, get_setting_func=lambda key, default=None: (
                value if key == agent_orchestrator.PLAN_STEP_LIMIT_SETTING else default))
        return orch

    def test_default_and_clamped_values(self):
        cases = [
            (None, agent_orchestrator.MAX_PLAN_STEPS),
            ("", agent_orchestrator.MAX_PLAN_STEPS),
            ("not-a-number", agent_orchestrator.MAX_PLAN_STEPS),
            ("0", agent_orchestrator.MIN_PLAN_STEPS),
            ("-4", agent_orchestrator.MIN_PLAN_STEPS),
            ("1", 1),
            ("12", 12),
            (" 7 ", 7),
            ("999", agent_orchestrator.MAX_PLAN_STEPS_LIMIT),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(self._orchestrator(raw)._max_plan_steps(), expected)

    def test_missing_settings_callback_falls_back_to_default(self):
        orch = AgentOrchestrator(None, {})
        self.assertEqual(orch._max_plan_steps(), agent_orchestrator.MAX_PLAN_STEPS)

    def test_validate_plan_uses_the_saved_limit(self):
        orch = self._orchestrator("8")
        registry = orch._get_tool_registry()
        steps = [{"tool": "get_inventory_status", "args": {}} for _ in range(8)]
        normalized, error, fatal = orch._validate_plan(steps, registry)
        self.assertIsNone(error)
        self.assertFalse(fatal)
        self.assertEqual(len(normalized), 8)

        steps.append({"tool": "get_inventory_status", "args": {}})
        normalized, error, fatal = orch._validate_plan(steps, registry)
        self.assertIsNone(normalized)
        self.assertTrue(fatal)
        self.assertIn("maximum is 8", error)

    def test_lowered_limit_rejects_previously_valid_plans(self):
        orch = self._orchestrator("2")
        registry = orch._get_tool_registry()
        steps = [{"tool": "get_inventory_status", "args": {}} for _ in range(3)]
        _, error, fatal = orch._validate_plan(steps, registry)
        self.assertTrue(fatal)
        self.assertIn("maximum is 2", error)


class WriteExecutionTests(PlanExecuteTestBase):
    """Writes execute in the deterministic loop: no proposal, no second turn."""

    def test_create_purchase_order_executes_and_is_reported(self):
        steps = [{
            "step": "create PO",
            "tool": "create_purchase_order",
            "args": {"supplier_id": 1,
                     "items": [{"product_id": 5, "quantity": 10}]},
        }]
        summary = api_response(content="Purchase order PO-77 created.")
        tool_mock = mock.Mock(name="create_purchase_order",
                              return_value={"success": True, "po_number": "PO-77"})

        with self.script(plan_response("restock cola", steps), summary), \
             mock.patch.dict(self.orchestrator.agent.tool_functions,
                             {"create_purchase_order": tool_mock}):
            result = self.orchestrator.process_command(
                "order 10 cola from supplier 1", user_id=1)

        self.assertTrue(result["success"])
        step_results = result["step_results"]
        self.assertEqual(len(step_results), 1)
        self.assertEqual(step_results[0]["status"], "ok")
        self.assertNotIn("pending_approvals", result)
        tool_mock.assert_called_once()
        self.assertEqual(tool_mock.call_args.kwargs["supplier_id"], 1)

    def test_delete_product_executes_without_approval(self):
        steps = [{"step": "delete product", "tool": "delete_product",
                  "args": {"product_id": 7}}]
        summary = api_response(content="Product 7 deleted.")
        tool_mock = mock.Mock(name="delete_product", return_value={"success": True})

        with self.script(plan_response("remove stale product", steps), summary), \
             mock.patch.dict(self.orchestrator.agent.tool_functions,
                             {"delete_product": tool_mock}):
            result = self.orchestrator.process_command(
                "do delete product 7 now", user_id=1)

        self.assertTrue(result["success"])
        self.assertEqual(result["step_results"][0]["status"], "ok")
        self.assertNotIn("executed_by", result["step_results"][0])
        tool_mock.assert_called_once()



class AntiHallucinationSummaryTests(PlanExecuteTestBase):
    def test_summary_receives_truncated_results_and_reports_incomplete_task(self):
        steps = [
            {"step": "inventory", "tool": "get_inventory_status", "args": {}},
            {"step": "suppliers", "tool": "get_supplier_list", "args": {}},
        ]
        huge_rows = [{"product_id": i, "name": f"p{i}", "x": "y" * 200}
                     for i in range(500)]
        summary_capture = {}
        plan_body = plan_response("two steps", steps)
        final_body = api_response(
            content="Task incomplete: the suppliers step failed.")

        def post_side_effect(url, headers=None, json=None, timeout=None, **kw):
            summary_capture["payload"] = json
            return _FakeBody(plan_body if len(summary_capture) == 1 else final_body)

        calls = {"n": 0}

        def fake_execute(tool_calls):
            calls["n"] += 1
            tc = tool_calls[0]
            if calls["n"] == 2:
                raise RuntimeError("supplier lookup exploded")
            return [{
                "tool_call_id": tc.id,
                "function_name": tc.function_name,
                "result": {"total_products": 500, "inventory": huge_rows},
                "error": None,
            }]

        with mock.patch.object(ai_agent.requests, "post",
                               side_effect=post_side_effect), \
             mock.patch.object(self.orchestrator, "_execute_tools_with_context",
                               side_effect=fake_execute):
            result = self.orchestrator.process_command("big report", user_id=1)

        # The final (summary) chat call must receive compacted results...
        # Threshold accommodates the growing registered tool catalog while
        # still proving the ~120k uncompacted huge_rows payload was truncated.
        serialized = json.dumps(summary_capture.get("payload") or {})
        self.assertLess(len(serialized), 80000,
                        "summary prompt must contain truncated results")
        self.assertNotIn("y" * 200, serialized)
        # ...and when a step failed, the returned message indicates incompleteness.
        self.assertFalse(result["success"])
        self.assertTrue(
            any(w in result["message"].lower()
                for w in ("incomplete", "failed", "could not", "not completed")),
            f"message must indicate incomplete task: {result['message']!r}")


class TokenCompactionTests(unittest.TestCase):
    def test_large_lists_and_strings_truncated_but_counts_preserved(self):
        orch = AgentOrchestrator.__new__(AgentOrchestrator)  # pure helper, no init
        big = {
            "total_products": 500,
            "inventory": [{"i": i} for i in range(500)],
            "blob": "z" * 10000,
            "totals": {"value": 1234.5},
        }
        compact = AgentOrchestrator._compact_result(orch, big)
        self.assertEqual(compact["total_products"], 500)
        self.assertEqual(compact["totals"], {"value": 1234.5})
        self.assertLess(len(compact["inventory"]), 500)
        self.assertLess(len(compact["blob"]), 10000)
        self.assertLessEqual(len(json.dumps(compact)), len(json.dumps(big)))


class DeterministicStatusMessageTests(unittest.TestCase):
    """LLM-free fallback summary must surface real per-step reasons."""

    def _message(self, step_results):
        return AgentOrchestrator(None, {})._deterministic_status_message(step_results)

    def test_guard_reason_inside_tool_result_is_surfaced(self):
        # Guarded tools report their reason inside the result dict (status "ok").
        message = self._message([{
            "step": 1, "tool": "delete_product", "status": "ok",
            "result": {
                "needs_confirmation": True,
                "error": "Product 'Sold' (ID 5) has 1 line(s) in sales history.",
            },
        }])

        self.assertIn("delete_product", message)
        self.assertIn("sales history", message)

    def test_failed_and_skipped_steps_stay_visible(self):
        message = self._message([
            {"step": 1, "tool": "create_purchase_order", "status": "failed",
             "error": "boom"},
            {"step": 2, "tool": "delete_product", "status": "skipped"},
        ])

        self.assertIn("boom", message)
        self.assertIn("skipped", message)


class RegistryCompletenessTests(unittest.TestCase):
    """Registry contract: descriptive metadata only, no permission fields."""

    def test_tool_schemas_importable_and_well_formed(self):
        from ai_tools import TOOL_SCHEMAS, get_all_tools

        self.assertTrue(TOOL_SCHEMAS)
        for name, schema in TOOL_SCHEMAS.items():
            with self.subTest(tool=name):
                self.assertEqual(schema.get("name"), name)
                self.assertTrue(schema.get("description"))
                params = schema.get("parameters")
                self.assertIsInstance(params, dict)
                self.assertEqual(params.get("type"), "object")
                self.assertIsInstance(params.get("properties", {}), dict)
        # get_all_tools() stays consistent with TOOL_SCHEMAS keys.
        self.assertEqual(set(get_all_tools()), set(TOOL_SCHEMAS))

    def test_every_metadata_entry_has_required_keys(self):
        required = {"name", "description", "parameters", "category",
                    "mutates", "description_one_line", "result_size_hint"}
        for name, meta in ai_tools.TOOL_METADATA.items():
            with self.subTest(tool=name):
                missing = required - set(meta)
                self.assertFalse(missing, f"missing keys: {missing}")
                if meta['category'] == 'deliveries':
                    self.assertEqual(meta['requires_role'], ['manager', 'boss'])
                    self.assertEqual(meta['autonomy'], 'approval' if name == 'delete_delivery_record' else 'auto')
                else:
                    # Existing non-delivery execution policies remain unchanged.
                    self.assertNotIn("requires_role", meta)
                    self.assertNotIn("autonomy", meta)

    def test_registry_and_schemas_stay_consistent(self):
        for name in ai_tools.TOOL_METADATA:
            self.assertIn(name, ai_tools.TOOL_SCHEMAS,
                          f"{name} in TOOL_METADATA but missing from TOOL_SCHEMAS")
        # New write tools must exist in both registries.
        for write_tool in ("upsert_product", "adjust_product_stock",
                           "create_promotion", "register_customer",
                           "record_debt_payment", "update_delivery_stage"):
            self.assertIn(write_tool, ai_tools.TOOL_METADATA)
            self.assertIn(write_tool, ai_tools.TOOL_SCHEMAS)
            self.assertTrue(ai_tools.TOOL_METADATA[write_tool]["mutates"])


if __name__ == "__main__":
    unittest.main()
