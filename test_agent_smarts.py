"""Contract tests for the agent reliability improvements ("make Loli smarter").

Contracts under test:
  * SYSTEM_PROMPT contains an explicit tool-use policy section.
  * Category keyword filtering can never hide the core lookup tools, and
    mutating tools are still stripped from the single-shot tool list.
  * Data-query chat turns decode at low temperature (deterministic tool
    selection); pure chat keeps the default temperature.
  * The planner router sends multi-category and comparison requests through
    plan-then-execute while simple single-category questions stay single-shot.
  * AIAgent defaults to Google Gemma 4 31B IT (`google/gemma-4-31b-it:free`) on OpenRouter and honours the AI_MODEL override.

No real API calls and no database access: chat is stubbed at the
agent.chat boundary (style of test_ai_no_mock_data.py).
"""

import unittest
from unittest import mock

import ai_agent
import agent_orchestrator
from agent_orchestrator import AgentOrchestrator, CORE_TOOL_NAMES, SYSTEM_PROMPT
from ai_agent import AIAgent, ChatResponse


class SmartsTestBase(unittest.TestCase):
    def setUp(self):
        agent_orchestrator.reset_orchestrator()
        self.orchestrator = AgentOrchestrator(None, {})
        self.orchestrator.set_request_context({"branch_id": 1, "user_id": 1, "role": "manager"})
        # These tests isolate downstream routing/formatting, not the semantic
        # preflight (covered without this stub in test_agent_intent_preflight).
        self.intent_patch = mock.patch.object(
            self.orchestrator, '_verify_tool_intent', return_value={
                'intent': 'tools', 'tools': list(self.orchestrator.agent.tool_functions),
                'missing': [], 'message': ''})
        self.intent_patch.start()
        self.addCleanup(self.intent_patch.stop)

    def tearDown(self):
        agent_orchestrator.reset_orchestrator()


class SystemPromptPolicyTests(SmartsTestBase):
    def test_system_prompt_teaches_tool_usage(self):
        self.assertIn("Tool use policy", SYSTEM_PROMPT)
        # The policy must demand a tool call for live-data questions...
        self.assertIn("never from memory", SYSTEM_PROMPT)
        # ...and teach chaining plus honest failure handling.
        self.assertIn("Chain tools", SYSTEM_PROMPT)
        self.assertIn("Never substitute invented numbers", SYSTEM_PROMPT)

    def test_applied_system_prompt_keeps_policy(self):
        applied = next(
            m.content for m in self.orchestrator.agent.conversation_history
            if m.role == "system"
        )
        self.assertIn("Tool use policy", applied)
        self.assertIn("Current Date:", applied)


class ToolExposureTests(SmartsTestBase):
    def test_shared_procurement_lookups_survive_narrow_manager_filter(self):
        for query, tool in (("show supplier categories", "get_supplier_categories"),
                            ("show purchase order products", "get_purchase_order_products")):
            names = {schema['function']['name'] for schema in
                     self.orchestrator._filter_tools_for_query(query)}
            self.assertIn(tool, names)

    def test_core_tools_survive_narrow_category_filter(self):
        # "cancel purchase order" matches only the purchase_order category,
        # which alone would hide every inventory/product lookup tool.
        schemas = self.orchestrator._filter_tools_for_query("cancel purchase order")
        names = {s["function"]["name"] for s in schemas}
        for core in CORE_TOOL_NAMES:
            self.assertIn(core, names)

    def test_filtering_keeps_write_tools_for_the_model(self):
        """No read-only stripping: the model must be able to plan writes."""
        for command in ("cancel purchase order",
                        "how much Cola stock do we have",
                        "show me suppliers with overdue debts"):
            schemas = self.orchestrator._filter_tools_for_query(command)
            names = {s["function"]["name"] for s in schemas}
            self.assertIn("search_products", names, msg=command)
        names = {s["function"]["name"] for s in
                 self.orchestrator._filter_tools_for_query("cancel purchase order")}
        self.assertIn("create_purchase_order", names)
        self.assertIn("cancel_purchase_order", names)

    def test_debt_and_supplier_query_sees_both_domains(self):
        schemas = self.orchestrator._filter_tools_for_query(
            "how much do I owe supplier Acme")
        names = {s["function"]["name"] for s in schemas}
        self.assertIn("get_supplier_list", names)
        self.assertIn("get_debt_summary", names)


# === PART 2 ===

class TemperatureContractTests(SmartsTestBase):
    def _run_command(self, command, scripted):
        temperatures = []

        def fake_chat(message=None, tools_override=None, force_tool_call=False, **kwargs):
            temperatures.append(kwargs.get("temperature"))
            if message:
                self.orchestrator.agent.add_user_message(message)
            response = scripted.pop(0)
            self.orchestrator.agent.add_assistant_message(response.content, None)
            return response

        with mock.patch.object(self.orchestrator.agent, "chat", side_effect=fake_chat), \
             mock.patch.object(self.orchestrator, "_fallback_intent_detection", return_value=None):
            result = self.orchestrator.process_command(command, user_id=1)
        return result, temperatures

    def test_data_query_decodes_at_low_temperature(self):
        no_tool_call = ChatResponse(content="", tool_calls=[], finish_reason="stop")
        with mock.patch.object(self.orchestrator, '_verify_tool_intent', return_value={
                'intent': 'tools', 'tools': ['get_inventory_status'],
                'missing': [], 'message': ''}):
            result, temperatures = self._run_command(
                "how much Cola stock do we have", [no_tool_call, no_tool_call])
        self.assertTrue(result["success"])
        # First call AND forced retry both run deterministically cold.
        self.assertEqual(temperatures[0], 0.2)
        self.assertEqual(temperatures[1], 0.2)

    def test_pure_chat_keeps_default_temperature(self):
        with mock.patch.object(self.orchestrator, '_verify_tool_intent', return_value={
                'intent': 'chat', 'tools': [], 'missing': [], 'message': 'I am Loli.'}):
            result, temperatures = self._run_command('who created you?', [])
        self.assertTrue(result["success"])
        self.assertEqual(temperatures, [])  # preflight already answered; no tool-bearing chat


class RouterTests(SmartsTestBase):
    def test_multi_category_request_routes_to_planning(self):
        # supplier + debt categories in one request -> plan-then-execute.
        self.assertTrue(self.orchestrator._should_plan(
            "which supplier do we owe the most"))

    def test_comparison_word_routes_to_planning(self):
        self.assertTrue(self.orchestrator._should_plan(
            "compare cola stock with fanta stock"))

    def test_single_category_question_stays_single_shot(self):
        self.assertFalse(self.orchestrator._should_plan(
            "how much Cola stock do we have"))

    def test_pure_chat_never_plans(self):
        self.assertFalse(self.orchestrator._should_plan("who created you?"))
        self.assertFalse(self.orchestrator._should_plan(""))
        self.assertFalse(self.orchestrator._should_plan("   "))


class WriteIntentRoutingTests(SmartsTestBase):
    """Action verbs ANYWHERE in the sentence must route to plan-then-execute,
    because single-shot chat strips every write-tool schema."""

    def test_polite_action_phrasing_routes_to_planning(self):
        for command in ("Can you add a new product?",
                        "please register a customer for me",
                        "can you cancel order PO-123",
                        "I want to write off debt 4",
                        "could you adjust stock for cola?"):
            self.assertTrue(self.orchestrator._should_plan(command), msg=command)

    def test_conservative_keywords_do_not_trap_questions(self):
        # Bare "new"/"return"/"change" are deliberately NOT write-intent
        # keywords: they appear mostly in lookup questions. Past-tense verbs
        # ("created") must not match either.
        for command in ("any new products lately?",
                        "what did we sell today?",
                        "who created you?",
                        "which orders were created yesterday?"):
            self.assertFalse(self.orchestrator._should_plan(command), msg=command)


class AddProductEndToEndTests(SmartsTestBase):
    """The exact user report: 'Can you add a new product?' must produce a real
    upsert_product write via plan-then-execute, not a dead-end message."""

    def test_add_product_question_yields_upsert_write(self):
        import json as _json

        plan = {"description": "Add product Sprite",
                "steps": [{"step": "s1", "tool": "upsert_product",
                           "args": {"name": "Sprite", "price": 1500},
                           "reason": "user asked to add a new product"}]}
        bodies = [
            # 1st call: the planner proposes the write.
            {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": [
                {"id": "p1", "type": "function",
                 "function": {"name": "propose_plan",
                              "arguments": _json.dumps(plan)}}]},
                "finish_reason": "tool_calls"}], "usage": {}},
            # 2nd call: the summary turn reports the applied change.
            {"choices": [{"message": {"role": "assistant", "content":
                "Added Sprite with price 1,500."},
                "finish_reason": "stop"}], "usage": {}},
        ]

        class FakeBody:
            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return bodies.pop(0)

        written = []

        def fake_execute(tool_calls):
            written.extend(dict(tc.arguments) for tc in tool_calls)
            return [{"tool_call_id": tc.id, "function_name": tc.function_name,
                     "result": {"success": True}, "error": None}
                    for tc in tool_calls]

        with mock.patch("ai_agent.requests.post",
                        side_effect=lambda *a, **k: FakeBody()), \
             mock.patch.object(self.orchestrator, "_execute_tools_with_context",
                               side_effect=fake_execute):
            result = self.orchestrator.process_command(
                "Can you add a new product?", user_id=1)

        self.assertTrue(result["success"], msg=result.get("message"))
        applied = [sr for sr in result.get("step_results", [])
                   if sr.get("status") == "ok"]
        self.assertEqual(len(applied), 1)
        self.assertEqual(applied[0]["tool"], "upsert_product")
        self.assertEqual(written[0]["name"], "Sprite")
        self.assertNotIn("pending_approvals", result)


class ModelConfigTests(unittest.TestCase):
    def test_default_model_and_provider_is_openrouter_gemma4_31b_free(self):
        self.assertEqual(ai_agent.OPENROUTER_BASE_URL, "https://openrouter.ai/api/v1")
        self.assertEqual(ai_agent.DEFAULT_MODEL, "google/gemma-4-31b-it:free")
        with mock.patch.dict("os.environ", {"AI_MODEL": "", "AI_BASE_URL": ""}):
            agent = AIAgent(api_key="test-key")
        self.assertEqual(agent.model, "google/gemma-4-31b-it:free")
        self.assertEqual(agent.base_url, "https://openrouter.ai/api/v1")

    def test_ai_model_and_base_url_env_vars_override_defaults(self):
        with mock.patch.dict("os.environ", {
            "AI_MODEL": "google/gemini-2.5-flash-lite",
            "AI_BASE_URL": "https://example.invalid/v1/",
            "OPENROUTER_API_KEY": "sk-or-test-key",
        }):
            agent = AIAgent()
        self.assertEqual(agent.model, "google/gemini-2.5-flash-lite")
        self.assertEqual(agent.base_url, "https://example.invalid/v1")
        self.assertEqual(agent.api_key, "sk-or-test-key")

    def test_explicit_model_argument_wins(self):
        agent = AIAgent(api_key="test-key", model="vendor/custom-model")
        self.assertEqual(agent.model, "vendor/custom-model")

    def test_html_503_error_is_cleaned_for_user(self):
        agent = AIAgent(api_key="test-key")
        fake_response = mock.Mock(
            status_code=503,
            text="<html><head><title>503 Service Temporarily Unavailable</title></head></html>",
        )
        http_err = ai_agent.requests.exceptions.HTTPError(response=fake_response)
        fake_response.raise_for_status.side_effect = http_err
        with mock.patch("ai_agent.requests.post", return_value=fake_response):
            result = agent.chat("hello", max_retries=0)
        self.assertIsNotNone(result.error)
        self.assertIn("503", result.error)
        self.assertNotIn("<html", result.error.lower())


if __name__ == "__main__":
    unittest.main()
