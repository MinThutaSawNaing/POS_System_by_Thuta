"""Regression tests for OpenRouter (`google/gemma-4-31b-it:free`) compatibility and optimization.

Covers real-world OpenRouter free-router failure modes:
  * Assistant responses with `content: null` alongside `tool_calls` (must never
    crash with TypeError or store None in conversation history).
  * Reasoning models emitting `<think>...</think>` blocks in JSON preflight or
    final analytical/summary replies.
  * Smaller/free models omitting empty preflight keys, wrapping JSON in prose,
    or using singular `intent: "tool"` (while staying fail-closed on unsafe
    decisions).
  * Compact preflight catalog (~68% smaller than the full JSON schema catalog)
    so free models keep instruction focus.
  * OpenRouter HTTP 400/404/422 fallbacks for `tool_choice="required"`,
    `response-healing` plugins, and `response_format`.
  * Transient retries in `_planner_chat` (HTTP 429, in-band 429 error, empty
    choices) and single preflight retry on garbled/empty output.
  * Text-leaked `<tool_call>` recovery, planner JSON/direct-tool-call recovery,
    and full tool-catalog retention on stateless planner retries.
"""

import json
import unittest
from unittest import mock

import ai_agent
import agent_orchestrator
from ai_agent import (
    AIAgent,
    ChatResponse,
    extract_json_object,
    extract_text_tool_calls,
    normalize_tool_calls,
    strip_thinking_tags,
)
from agent_orchestrator import AgentOrchestrator
from test_agent_plan_execute import _FakeBody, api_response, plan_response


def _http_error_response(status_code, text="error", headers=None):
    resp = mock.Mock(status_code=status_code, text=text, headers=headers or {})
    resp.raise_for_status.side_effect = ai_agent.requests.exceptions.HTTPError(response=resp)
    return resp


class OpenRouterParsingHelpersTests(unittest.TestCase):
    def test_strip_thinking_tags_removes_think_blocks_and_handles_none(self):
        self.assertEqual(strip_thinking_tags(None), "")
        self.assertEqual(
            strip_thinking_tags("<think>step 1\nstep 2</think>\nFinal answer."),
            "Final answer.",
        )
        self.assertEqual(
            strip_thinking_tags("<THINKING>secret</THINKING>  {\"intent\":\"chat\"} "),
            '{"intent":"chat"}',
        )
        self.assertEqual(
            strip_thinking_tags("<|channel>thought\nEvaluate stock query.\n<channel|>\n{\"intent\":\"tools\"}"),
            '{"intent":"tools"}',
        )
        self.assertEqual(
            strip_thinking_tags("<thought>internal</thought>Clean reply."),
            "Clean reply.",
        )

    def test_extract_json_object_handles_think_fences_and_preamble(self):
        self.assertEqual(
            extract_json_object('<think>hmm</think>\n{"intent": "chat", "message": "Hi"}'),
            {"intent": "chat", "message": "Hi"},
        )
        self.assertEqual(
            extract_json_object('Here is the JSON:\n```json\n{"a": 1}\n```'),
            {"a": 1},
        )
        self.assertEqual(
            extract_json_object('Result: {"intent": "tools", "tools": ["search_products"]}'),
            {"intent": "tools", "tools": ["search_products"]},
        )
        self.assertIsNone(extract_json_object("not json at all"))

    def test_normalize_tool_calls_handles_openrouter_provider_variations(self):
        raw = [
            # Missing type, dict arguments, missing id
            {"function": {"name": "search_products", "arguments": {"query": "Cola"}}},
            # Double-encoded JSON string arguments
            {"id": "c2", "type": "function",
             "function": {"name": "get_inventory_status", "arguments": '"{}"'}},
            # Empty string arguments
            {"id": "c3", "type": "function",
             "function": {"name": "get_supplier_list", "arguments": ""}},
        ]
        calls, normalized = normalize_tool_calls(raw)
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0].function_name, "search_products")
        self.assertEqual(calls[0].arguments, {"query": "Cola"})
        self.assertTrue(calls[0].id)
        self.assertIsNone(calls[0].parse_error)
        self.assertEqual(calls[1].arguments, {})
        self.assertIsNone(calls[1].parse_error)
        self.assertEqual(calls[2].arguments, {})
        # Normalized raw entries always carry OpenAI-valid id, type, and JSON string arguments
        for item in normalized:
            self.assertEqual(item["type"], "function")
            self.assertIsInstance(item["id"], str)
            self.assertIsInstance(item["function"]["arguments"], str)

    def test_extract_text_tool_calls_only_recovers_offered_tools(self):
        offered = [{"type": "function", "function": {"name": "search_products", "parameters": {}}}]
        calls, _ = extract_text_tool_calls(
            '<tool_call>{"name": "search_products", "arguments": {"query": "Cola"}}</tool_call>',
            offered,
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].function_name, "search_products")
        self.assertEqual(calls[0].arguments, {"query": "Cola"})

        # Gemma 4 native <|tool_call>call:fn{...}<tool_call|> syntax
        gemma_calls, _ = extract_text_tool_calls(
            '<|channel>thought\nLook up Cola.\n<channel|>'
            '<|tool_call>call:search_products{query:<|"|>Cola<|"|>}<tool_call|>',
            offered,
        )
        self.assertEqual(len(gemma_calls), 1)
        self.assertEqual(gemma_calls[0].function_name, "search_products")
        self.assertEqual(gemma_calls[0].arguments, {"query": "Cola"})

        # Unoffered tools and plain prose must never be extracted
        self.assertEqual(
            extract_text_tool_calls(
                '<tool_call>{"name": "delete_product", "arguments": {"product_id": 1}}</tool_call>',
                offered,
            )[0],
            [],
        )
        self.assertEqual(
            extract_text_tool_calls("You have 42 units of Cola in stock.", offered)[0],
            [],
        )


class OpenRouterClientResilienceTests(unittest.TestCase):
    def test_null_content_with_tool_calls_never_crashes_single_shot(self):
        agent_orchestrator.reset_orchestrator()
        orch = AgentOrchestrator(None, {})
        orch.set_request_context({"branch_id": 1, "user_id": 1, "role": "manager"})
        decision = json.dumps({"intent": "tools", "tools": ["get_inventory_status"]})
        null_content_tool_reply = {
            "model": "google/gemma-4-31b-it:free",
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_inventory_status", "arguments": "{}"},
                    }],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": {},
        }
        inv_mock = mock.Mock(return_value={
            "total_products": 1,
            "inventory": [{"product_id": 1, "name": "Cola", "current_stock": 12, "status": "ok"}],
        })
        with mock.patch("ai_agent.requests.post", side_effect=[
            _FakeBody(api_response(content=decision)),
            _FakeBody(null_content_tool_reply),
        ]), mock.patch.dict(orch.agent.tool_functions, {"get_inventory_status": inv_mock}):
            result = orch.process_command("show inventory status", user_id=1)

        self.assertTrue(result["success"], result)
        self.assertIn("Cola", result["message"])
        # Conversation history must never retain None content (OpenRouter providers reject it)
        for msg in orch.agent.conversation_history:
            self.assertIsInstance(msg.content, str)

    def test_openrouter_404_fallback_for_required_tool_choice(self):
        agent = AIAgent(api_key="test-key")
        agent.register_tool("get_inventory_status", "Get inventory", {"type": "object", "properties": {}}, lambda: {})
        payloads = []

        def fake_post(url, headers=None, json=None, timeout=None):
            payloads.append(dict(json))
            if len(payloads) == 1:
                return _http_error_response(404, '{"error":{"message":"No endpoints found that can handle the requested parameters"}}')
            return _FakeBody(api_response(tool_calls=[{"id": "c1", "name": "get_inventory_status", "arguments": {}}]))

        with mock.patch("ai_agent.requests.post", side_effect=fake_post):
            resp = agent.chat("show stock", force_tool_call=True)

        self.assertIsNone(resp.error)
        self.assertEqual(len(resp.tool_calls), 1)
        self.assertEqual(payloads[0]["tool_choice"], "required")
        self.assertEqual(payloads[1]["tool_choice"], "auto")

    def test_openrouter_response_healing_plugin_and_response_format_fallback(self):
        agent = AIAgent(api_key="test-key")
        payloads = []

        def fake_post(url, headers=None, json=None, timeout=None):
            payloads.append(dict(json))
            if len(payloads) <= 2:
                return _http_error_response(404, "No endpoints support requested parameters")
            return _FakeBody(api_response(content='{"intent": "chat", "message": "Hi!"}'))

        with mock.patch("ai_agent.requests.post", side_effect=fake_post):
            resp = agent.complete_stateless(
                messages=[{"role": "user", "content": "hi"}],
                response_format={"type": "json_object"},
            )

        self.assertIsNone(resp.error)
        # 1st attempt includes OpenRouter's free response-healing plugin + response_format
        self.assertEqual(payloads[0]["plugins"], [{"id": "response-healing"}])
        self.assertEqual(payloads[0]["response_format"], {"type": "json_object"})
        # 2nd attempt drops plugins, keeps response_format
        self.assertNotIn("plugins", payloads[1])
        self.assertEqual(payloads[1]["response_format"], {"type": "json_object"})
        # 3rd attempt drops response_format and succeeds
        self.assertNotIn("plugins", payloads[2])
        self.assertNotIn("response_format", payloads[2])

    def test_stateless_completion_retries_transient_429_and_inband_errors(self):
        agent = AIAgent(api_key="test-key")
        responses = [
            _http_error_response(429, "Rate limit exceeded", headers={"Retry-After": "1"}),
            _FakeBody({"error": {"code": 503, "message": "Provider overloaded"}}),
            _FakeBody(api_response(content='{"intent": "chat", "message": "Hello!"}')),
        ]
        with mock.patch("ai_agent.requests.post", side_effect=responses), \
             mock.patch("ai_agent.time.sleep") as sleeper:
            resp = agent.complete_stateless(
                messages=[{"role": "user", "content": "hi"}],
                max_retries=2,
            )

        self.assertIsNone(resp.error)
        self.assertIn("Hello!", resp.content)
        self.assertEqual(sleeper.call_count, 2)

    def test_text_leaked_tool_call_is_recovered_in_chat(self):
        agent = AIAgent(api_key="test-key")
        agent.register_tool("search_products", "Search", {"type": "object", "properties": {"query": {"type": "string"}}}, lambda **kw: {})
        leaked = '<think>need search</think><tool_call>{"name": "search_products", "arguments": {"query": "Cola"}}</tool_call>'
        with mock.patch("ai_agent.requests.post", return_value=_FakeBody(api_response(content=leaked))):
            resp = agent.chat("find Cola")

        self.assertIsNone(resp.error)
        self.assertEqual(len(resp.tool_calls), 1)
        self.assertEqual(resp.tool_calls[0].function_name, "search_products")
        self.assertEqual(resp.tool_calls[0].arguments, {"query": "Cola"})

    def test_gemma4_sampling_reasoning_and_specific_tool_choice_downgrade(self):
        agent = AIAgent(api_key="test-key", model="google/gemma-4-31b-it:free")
        plan_tool = [agent_orchestrator.PLAN_TOOL_SCHEMA]
        payloads = []

        def fake_post(url, headers=None, json=None, timeout=None):
            payloads.append(dict(json))
            # 1st: reject specific dict tool_choice -> downgrade to "required"
            if len(payloads) == 1:
                return _http_error_response(400, "specific tool_choice unsupported")
            # 2nd: reject "required" -> downgrade to "auto"
            if len(payloads) == 2:
                return _http_error_response(404, "required tool_choice unsupported")
            # 3rd: reject reasoning -> strip reasoning
            if len(payloads) == 3:
                return _http_error_response(400, "reasoning unsupported")
            return _FakeBody(plan_response("ok", [{"step": 1, "tool": "get_inventory_status", "args": {}}]))

        with mock.patch("ai_agent.requests.post", side_effect=fake_post):
            resp = agent.complete_stateless(
                messages=[{"role": "user", "content": "plan"}],
                tools=plan_tool,
                force_tool_call=True,
                reasoning_effort="medium",
            )

        self.assertIsNone(resp.error)
        self.assertEqual(payloads[0]["top_p"], 0.95)
        self.assertEqual(payloads[0]["reasoning"], {"effort": "medium", "exclude": True})
        self.assertEqual(
            payloads[0]["tool_choice"],
            {"type": "function", "function": {"name": "propose_plan"}},
        )
        self.assertEqual(payloads[1]["tool_choice"], "required")
        self.assertEqual(payloads[2]["tool_choice"], "auto")
        self.assertIn("reasoning", payloads[2])
        self.assertNotIn("reasoning", payloads[3])

    def test_exhausted_429_returns_clear_rate_limit_message(self):
        agent = AIAgent(api_key="test-key", model="google/gemma-4-31b-it:free")
        with mock.patch("ai_agent.requests.post", return_value=_http_error_response(429, '{"error":"limit"}')):
            resp = agent.chat("hello", max_retries=0)
        self.assertIsNotNone(resp.error)
        self.assertIn("429", resp.error)
        self.assertIn("rate limit", resp.error.lower())
        self.assertEqual(agent.last_error, resp.error)

    def test_default_gemma4_model_sends_openrouter_free_fallback_chain(self):
        agent = AIAgent(api_key="test-key")
        captured = {}

        def fake_post(url, headers=None, json=None, timeout=None):
            captured.update(json)
            body = api_response(content="Hello!")
            body["model"] = "google/gemma-4-26b-a4b-it:free"
            return _FakeBody(body)

        with mock.patch("ai_agent.requests.post", side_effect=fake_post):
            resp = agent.chat("hi")

        self.assertIsNone(resp.error)
        self.assertEqual(captured["models"], list(ai_agent.DEFAULT_FREE_FALLBACK_MODELS))
        self.assertEqual(agent.last_routed_model, "google/gemma-4-26b-a4b-it:free")
        self.assertIsNone(agent.last_error)

    def test_preflight_surfaces_provider_error_while_failing_closed(self):
        agent_orchestrator.reset_orchestrator()
        orch = AgentOrchestrator(None, {})
        orch.set_request_context({"branch_id": 1, "user_id": 1, "role": "manager"})
        with mock.patch.object(orch, "_planner_chat", return_value=ChatResponse(
            content="", error="HTTP Error 429: OpenRouter free-tier rate limit reached."
        )), mock.patch.object(orch.agent, "chat") as chat:
            result = orch.process_command("show inventory status", user_id=1)
        chat.assert_not_called()
        self.assertEqual(result["tool_results"], [])
        self.assertIn("429", result["message"])
        self.assertIn("no tools were run", result["message"])


class OpenRouterOrchestratorSmartsTests(unittest.TestCase):
    def setUp(self):
        agent_orchestrator.reset_orchestrator()
        self.orch = AgentOrchestrator(None, {})
        self.orch.set_request_context({"branch_id": 1, "user_id": 1, "role": "manager"})

    def tearDown(self):
        agent_orchestrator.reset_orchestrator()

    def test_compact_intent_catalog_is_dramatically_smaller_and_complete(self):
        registry = self.orch._get_tool_registry()
        full_cat = self.orch._build_planning_catalog(registry)
        intent_cat = self.orch._build_intent_catalog(registry)
        self.assertLess(len(intent_cat), len(full_cat) * 0.5)
        for name in registry:
            self.assertIn(f"- {name}", intent_cat)

    def test_preflight_accepts_free_model_json_quirks_and_retries_once_on_garbage(self):
        # 1. Chat decision omitting empty tools/missing + wrapped in <think>
        with mock.patch.object(self.orch, "_planner_chat", return_value=ChatResponse(
            content='<think>greeting</think>\n{"intent": "chat", "message": "Hello!"}'
        )):
            decision = self.orch._verify_tool_intent("hi")
        self.assertEqual(decision["intent"], "chat")
        self.assertEqual(decision["message"], "Hello!")

        # 2. Tools decision with singular intent="tool", string tools, null message
        with mock.patch.object(self.orch, "_planner_chat", return_value=ChatResponse(
            content='{"intent": "tool", "tools": "search_products", "message": null}'
        )):
            decision = self.orch._verify_tool_intent("find Cola")
        self.assertEqual(decision["intent"], "tools")
        self.assertEqual(decision["tools"], ["search_products"])

        # 3. Attempt 1 returns garbage; attempt 2 recovers with valid JSON
        replies = [
            ChatResponse(content="Sure, let me check!"),
            ChatResponse(content='{"intent": "tools", "tools": ["get_inventory_status"], "missing": [], "message": ""}'),
        ]
        with mock.patch.object(self.orch, "_planner_chat", side_effect=replies) as call:
            decision = self.orch._verify_tool_intent("check inventory")
        self.assertEqual(call.call_count, 2)
        self.assertEqual(decision["intent"], "tools")
        self.assertEqual(decision["tools"], ["get_inventory_status"])

    def test_planner_recovers_json_plan_in_content_and_direct_tool_call(self):
        self.orch._verified_tool_names = {"upsert_product"}

        # Case A: free model writes propose_plan JSON as text instead of tool call
        text_plan = json.dumps({
            "description": "Add Cola",
            "needs_clarification": None,
            "steps": [{"step": 1, "tool": "upsert_product", "arguments": '{"name": "Cola", "price": 2500}'}],
        })
        with mock.patch.object(self.orch, "_planner_chat", return_value=ChatResponse(content=text_plan)) as planner:
            plan = self.orch._plan_command("Create product Cola at price 2500")
        self.assertIsNotNone(plan)
        self.assertTrue(planner.call_args.kwargs["force_tool_call"])
        self.assertEqual(plan["steps"][0]["tool"], "upsert_product")
        self.assertEqual(plan["steps"][0]["args"], {"name": "Cola", "price": 2500})

        # Case B: free model calls upsert_product directly instead of wrapping in propose_plan
        direct_call = ChatResponse(
            content="",
            tool_calls=[ai_agent.ToolCall("c1", "upsert_product", {"name": "Sprite", "price": 1500})],
        )
        with mock.patch.object(self.orch, "_planner_chat", return_value=direct_call):
            plan = self.orch._plan_command("Create product Sprite at price 1500")
        self.assertIsNotNone(plan)
        self.assertEqual(plan["steps"][0]["tool"], "upsert_product")
        self.assertEqual(plan["steps"][0]["args"], {"name": "Sprite", "price": 1500})

    def test_planner_stateless_retry_retains_full_tool_catalog(self):
        self.orch._verified_tool_names = {"search_products", "update_product_price"}
        prompts = []

        def fake_planner(message, **kwargs):
            prompts.append(message)
            if len(prompts) == 1:
                return ChatResponse(content="I will update Cola.")
            return ChatResponse(
                content="",
                tool_calls=[ai_agent.ToolCall("c2", "propose_plan", {
                    "description": "Find and update Cola",
                    "steps": [
                        {"step": 1, "tool": "search_products", "args": {"query": "Cola"}},
                        {"step": 2, "tool": "update_product_price",
                         "args": {"product_id": {"$from": "step1.inventory.0.product_id"}, "price": 2500}},
                    ],
                })],
            )

        with mock.patch.object(self.orch, "_planner_chat", side_effect=fake_planner):
            plan = self.orch._plan_command("Change Cola price to 2500")

        self.assertIsNotNone(plan)
        self.assertEqual(len(prompts), 2)
        self.assertIn("Available tools:", prompts[1])
        self.assertIn("update_product_price", prompts[1])
        self.assertIn("no propose_plan tool call was made", prompts[1])

    def test_oversized_tool_result_is_compacted_in_history_but_full_in_return(self):
        huge_rows = [{"product_id": i, "name": f"Product {i}", "note": "x" * 150} for i in range(60)]
        inv_mock = mock.Mock(return_value={"total_products": 60, "inventory": huge_rows})
        self.orch._verified_tool_names = {"get_inventory_status"}
        with mock.patch.dict(self.orch.agent.tool_functions, {"get_inventory_status": inv_mock}):
            results = self.orch._execute_tools_with_context([
                ai_agent.ToolCall("t1", "get_inventory_status", {}),
            ])
        # Caller still receives every single row for exact price-extreme/analytical work
        self.assertEqual(len(results[0]["result"]["inventory"]), 60)
        # Conversation history stores a compact summary to protect small context windows
        tool_msg = next(m for m in self.orch.agent.conversation_history if m.role == "tool")
        self.assertLess(len(tool_msg.content), 4000)


class BilingualBurmeseEnglishTests(unittest.TestCase):
    def setUp(self):
        agent_orchestrator.reset_orchestrator()
        self.orch = AgentOrchestrator(
            None, {},
            get_setting_func=lambda key, default=None: "MMK" if key == "currency_code" else default,
        )
        self.orch.set_request_context({"branch_id": 1, "user_id": 1, "role": "manager"})

    def tearDown(self):
        agent_orchestrator.reset_orchestrator()

    def test_burmese_price_extreme_computes_exact_ties_and_ignores_cost_queries(self):
        rows = [
            {"name": "Tea", "price": "500.00", "current_stock": 5},
            {"name": "Glacier", "price": "5,300,000.00", "current_stock": 10},
            {"name": "Purple", "price": "5,300,000.00", "current_stock": 10},
        ]
        tool_results = [{"function_name": "get_inventory_status", "error": None,
                         "result": {"total_products": 3, "inventory": rows}}]
        max_answer = self.orch._answer_tool_results(tool_results, "အဈေးအကြီးဆုံး ပစ္စည်းက ဘာလဲ?")
        self.assertIn("ရောင်းဈေး အကြီးဆုံး ပစ္စည်း", max_answer)
        self.assertIn("Glacier", max_answer)
        self.assertIn("Purple", max_answer)
        self.assertIn("2 ခု", max_answer)

        min_answer = self.orch._answer_tool_results(tool_results, "အဈေးအသက်သာဆုံး ပစ္စည်းက ဘာလဲ?")
        self.assertIn("ရောင်းဈေး အသက်သာဆုံး ပစ္စည်း", min_answer)
        self.assertIn("Tea", min_answer)

        # Cost query must not collapse into selling price extreme
        self.assertIsNone(self.orch._price_extreme("အရင်းဈေး အကြီးဆုံး ပစ္စည်း"))

    def test_burmese_price_edit_is_authorized_while_unmentioned_field_stays_blocked(self):
        plan_ok = {"original_query": "Cola ဈေးကို 2500 ပြောင်းပေးပါ", "steps": []}
        self.assertIsNone(
            self.orch._plan_step_safety_error(
                plan_ok, "update_product_price", {"product_id": 7, "price": 2500}, {}
            )
        )
        # Unmentioned barcode change must still be blocked
        err = self.orch._plan_step_safety_error(
            plan_ok, "update_product", {"product_id": 7, "price": 2500, "barcode": "999"}, {}
        )
        self.assertIsNotNone(err)
        self.assertIn("barcode", err)

    def test_burmese_category_detection_and_bilingual_prompt_guidance(self):
        self.assertIn("inventory", self.orch._detect_relevant_categories("Cola လက်ကျန် ဘယ်လောက်ရှိလဲ"))
        self.assertIn("sales", self.orch._detect_relevant_categories("ဒီနေ့ ရောင်းအား ဘယ်လောက်လဲ"))
        self.assertIn("supplier", self.orch._detect_relevant_categories("ပေးသွင်းသူ စာရင်းပြပါ"))
        self.assertIn("debt", self.orch._detect_relevant_categories("အကြွေး စာရင်းပြပါ"))
        self.assertIn("ကျွန်မ", agent_orchestrator.SYSTEM_PROMPT)
        self.assertIn("English + Burmese", agent_orchestrator.SYSTEM_PROMPT)


if __name__ == "__main__":
    unittest.main()
