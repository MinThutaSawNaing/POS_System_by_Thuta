"""Regression and compliance tests for the DeepSeek Official Platform integration.

Covers official DeepSeek API specifications (`https://api-docs.deepseek.com/`):
  * Default base URL (`https://api.deepseek.com`), model (`deepseek-flash`),
    `DEEPSEEK_API_KEY` auth, and zero OpenRouter / Gemma 4 remnants.
  * Native DeepSeek V4 Thinking Mode (`thinking: {"type": "enabled" | "disabled"}`,
    `reasoning_effort: "none" | "low" | "high" | "max"`, compatibility mapping
    `"medium"` -> `"high"`), omitting unsupported `temperature` in thinking mode.
  * Multi-turn `reasoning_content` preservation and replay when `tools` + Thinking
    Mode are active, omitting it when `tools` is absent, and HTTP 400 recovery if
    an older history turn lacked `reasoning_content`.
  * DeepSeek `tool_choice` + Thinking Mode rule: `force_tool_call=True` disables
    Thinking Mode so `"required"` / named function `tool_choice` succeeds without
    HTTP 400, while `force_tool_call=False` keeps Thinking Mode active with `"auto"`.
  * DeepSeek HTTP status codes: 401 (auth), 402 (insufficient balance / top-up),
    429 (rate limit retry + clear message), 500/503 (server error / overloaded
    retry + HTML cleanup), and 400/422 parameter fallbacks.
  * Assistant responses with `content: null` alongside `tool_calls`, inline
    `<think>...</think>` stripping, text-leaked `<tool_call>` recovery, compact
    preflight catalog, planner recovery, and bilingual English + Burmese behavior.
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
    normalize_reasoning_effort,
    normalize_tool_calls,
    strip_thinking_tags,
)
from agent_orchestrator import AgentOrchestrator
from test_agent_plan_execute import _FakeBody, api_response, plan_response


def _http_error_response(status_code, text="error", headers=None):
    resp = mock.Mock(status_code=status_code, text=text, headers=headers or {})
    resp.raise_for_status.side_effect = ai_agent.requests.exceptions.HTTPError(response=resp)
    return resp


class DeepSeekParsingHelpersTests(unittest.TestCase):
    def test_zero_openrouter_or_gemma4_symbols_remain(self):
        self.assertEqual(ai_agent.DEEPSEEK_BASE_URL, "https://api.deepseek.com")
        self.assertEqual(ai_agent.DEFAULT_MODEL, "deepseek-flash")
        for removed in (
            "OPENROUTER_BASE_URL",
            "DEFAULT_FREE_FALLBACK_MODELS",
            "is_openrouter_endpoint",
            "is_gemma4_model",
        ):
            self.assertFalse(hasattr(ai_agent, removed), f"Legacy symbol {removed} should be removed")

    def test_normalize_reasoning_effort_matches_deepseek_v4_spec(self):
        self.assertEqual(normalize_reasoning_effort("none"), "none")
        self.assertEqual(normalize_reasoning_effort("minimal"), "low")
        self.assertEqual(normalize_reasoning_effort("low"), "low")
        self.assertEqual(normalize_reasoning_effort("medium"), "high")
        self.assertEqual(normalize_reasoning_effort("high"), "high")
        self.assertEqual(normalize_reasoning_effort("xhigh"), "high")
        self.assertEqual(normalize_reasoning_effort("max"), "max")
        self.assertIsNone(normalize_reasoning_effort("invalid"))
        self.assertIsNone(normalize_reasoning_effort(None))

    def test_strip_thinking_tags_removes_think_blocks_and_handles_none(self):
        self.assertEqual(strip_thinking_tags(None), "")
        self.assertEqual(
            strip_thinking_tags("<think>step 1\nstep 2</think>\nFinal answer."),
            "Final answer.",
        )
        self.assertEqual(
            strip_thinking_tags('<THINKING>secret</THINKING>  {"intent":"chat"} '),
            '{"intent":"chat"}',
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

    def test_normalize_tool_calls_handles_provider_variations(self):
        raw = [
            {"function": {"name": "search_products", "arguments": {"query": "Cola"}}},
            {"id": "c2", "type": "function",
             "function": {"name": "get_inventory_status", "arguments": '"{}"'}},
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


class DeepSeekClientComplianceTests(unittest.TestCase):
    def test_headers_use_clean_bearer_auth_without_openrouter_headers(self):
        agent = AIAgent(api_key="sk-deepseek-test")
        headers = agent._build_headers()
        self.assertEqual(headers["Authorization"], "Bearer sk-deepseek-test")
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertNotIn("X-Title", headers)
        self.assertNotIn("HTTP-Referer", headers)

    def test_thinking_mode_payload_and_reasoning_content_multi_turn_passback(self):
        agent = AIAgent(api_key="sk-deepseek-test")
        agent.register_tool(
            "get_inventory_status",
            "Get inventory",
            {"type": "object", "properties": {}},
            lambda: {"total_products": 1},
        )
        captured_payloads = []
        captured_urls = []

        first_reply = {
            "model": "deepseek-flash",
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": None,
                    "reasoning_content": "Let me inspect current branch stock via get_inventory_status.",
                    "tool_calls": [{
                        "id": "call_ds_1",
                        "type": "function",
                        "function": {"name": "get_inventory_status", "arguments": "{}"},
                    }],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": {},
        }
        second_reply = {
            "model": "deepseek-flash",
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "You currently have 1 product in stock.",
                    "reasoning_content": "The tool returned total_products=1.",
                },
                "finish_reason": "stop",
            }],
            "usage": {},
        }

        def fake_post(url, headers=None, json=None, timeout=None):
            captured_urls.append(url)
            captured_payloads.append(dict(json))
            return _FakeBody(first_reply if len(captured_payloads) == 1 else second_reply)

        with mock.patch("ai_agent.requests.post", side_effect=fake_post):
            resp1 = agent.chat("Check stock")
            agent.execute_tool_calls(resp1.tool_calls)
            resp2 = agent.chat(message=None)

        self.assertIsNone(resp1.error)
        self.assertIsNone(resp2.error)
        self.assertEqual(captured_urls[0], "https://api.deepseek.com/chat/completions")
        # 1st call enables DeepSeek Thinking Mode and omits unsupported temperature
        self.assertEqual(captured_payloads[0]["thinking"], {"type": "enabled"})
        self.assertEqual(captured_payloads[0]["reasoning_effort"], "high")
        self.assertNotIn("temperature", captured_payloads[0])
        self.assertNotIn("plugins", captured_payloads[0])
        self.assertNotIn("models", captured_payloads[0])
        self.assertEqual(captured_payloads[0]["tool_choice"], "auto")
        # Response stored reasoning_content on both ChatResponse and Message
        self.assertIn("get_inventory_status", resp1.reasoning_content)

        # 2nd call (with tools + thinking) MUST echo reasoning_content verbatim on assistant turn
        assistant_msgs = [m for m in captured_payloads[1]["messages"] if m["role"] == "assistant"]
        self.assertEqual(len(assistant_msgs), 1)
        self.assertEqual(
            assistant_msgs[0]["reasoning_content"],
            "Let me inspect current branch stock via get_inventory_status.",
        )
        self.assertEqual(assistant_msgs[0]["content"], "")

        # When tools are NOT sent (tools_override=[]), reasoning_content is omitted to save tokens
        with mock.patch("ai_agent.requests.post", return_value=_FakeBody(second_reply)) as post_mock:
            agent.chat("Thanks!", tools_override=[])
        sent_messages = post_mock.call_args.kwargs["json"]["messages"]
        for m in sent_messages:
            self.assertNotIn("reasoning_content", m)

    def test_forced_tool_choice_disables_thinking_for_deepseek_compatibility(self):
        agent = AIAgent(api_key="sk-deepseek-test")
        plan_tool = [agent_orchestrator.PLAN_TOOL_SCHEMA]
        payloads = []

        def fake_post(url, headers=None, json=None, timeout=None):
            payloads.append(dict(json))
            return _FakeBody(plan_response("ok", [{"step": 1, "tool": "get_inventory_status", "args": {}}]))

        with mock.patch("ai_agent.requests.post", side_effect=fake_post):
            resp = agent.complete_stateless(
                messages=[{"role": "user", "content": "plan"}],
                tools=plan_tool,
                force_tool_call=True,
                reasoning_effort="high",
            )

        self.assertIsNone(resp.error)
        self.assertEqual(
            payloads[0]["tool_choice"],
            {"type": "function", "function": {"name": "propose_plan"}},
        )
        # Forced tool_choice automatically disables Thinking Mode on DeepSeek to avoid HTTP 400
        self.assertEqual(payloads[0]["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", payloads[0])
        self.assertIn("temperature", payloads[0])

    def test_deepseek_400_missing_reasoning_content_recovers_automatically(self):
        agent = AIAgent(api_key="sk-deepseek-test")
        agent.add_user_message("First question")
        agent.add_assistant_message("Programmatic answer without reasoning_content")
        payloads = []

        def fake_post(url, headers=None, json=None, timeout=None):
            payloads.append(dict(json))
            if len(payloads) == 1:
                return _http_error_response(
                    400,
                    '{"error":{"message":"Missing reasoning_content field in the assistant message"}}',
                )
            return _FakeBody(api_response(content="Recovered cleanly!"))

        with mock.patch("ai_agent.requests.post", side_effect=fake_post):
            resp = agent.chat("Follow up")

        self.assertIsNone(resp.error)
        self.assertEqual(resp.content, "Recovered cleanly!")
        self.assertEqual(len(payloads), 2)
        assistant_msg = next(m for m in payloads[1]["messages"] if m["role"] == "assistant")
        self.assertEqual(assistant_msg["reasoning_content"], "")

    def test_deepseek_400_downgrades_tool_choice_and_thinking_and_response_format(self):
        agent = AIAgent(api_key="sk-deepseek-test")
        plan_tool = [agent_orchestrator.PLAN_TOOL_SCHEMA]
        payloads = []

        def fake_post(url, headers=None, json=None, timeout=None):
            payloads.append(dict(json))
            if len(payloads) <= 2:
                return _http_error_response(400, "unsupported tool_choice")
            return _FakeBody(plan_response("ok", [{"step": 1, "tool": "get_inventory_status", "args": {}}]))

        with mock.patch("ai_agent.requests.post", side_effect=fake_post):
            resp = agent.complete_stateless(
                messages=[{"role": "user", "content": "plan"}],
                tools=plan_tool,
                force_tool_call=True,
            )

        self.assertIsNone(resp.error)
        self.assertEqual(
            payloads[0]["tool_choice"],
            {"type": "function", "function": {"name": "propose_plan"}},
        )
        self.assertEqual(payloads[1]["tool_choice"], "required")
        self.assertEqual(payloads[2]["tool_choice"], "auto")

    def test_deepseek_json_object_has_no_openrouter_plugins_and_falls_back_on_400(self):
        agent = AIAgent(api_key="sk-deepseek-test")
        payloads = []

        def fake_post(url, headers=None, json=None, timeout=None):
            payloads.append(dict(json))
            if len(payloads) == 1:
                return _http_error_response(400, "response_format rejected")
            return _FakeBody(api_response(content='{"intent": "chat", "message": "Hi!"}'))

        with mock.patch("ai_agent.requests.post", side_effect=fake_post):
            resp = agent.complete_stateless(
                messages=[{"role": "user", "content": "Reply in JSON"}],
                response_format={"type": "json_object"},
                reasoning_effort="none",
            )

        self.assertIsNone(resp.error)
        self.assertNotIn("plugins", payloads[0])
        self.assertEqual(payloads[0]["response_format"], {"type": "json_object"})
        self.assertNotIn("response_format", payloads[1])

    def test_deepseek_http_error_codes_401_402_429_500_503(self):
        agent = AIAgent(api_key="sk-deepseek-test")

        # 401 Invalid API key
        with mock.patch("ai_agent.requests.post", return_value=_http_error_response(401, "Unauthorized")):
            resp401 = agent.chat("hi", max_retries=0)
        self.assertIn("401", resp401.error)
        self.assertIn("deepseek", resp401.error.lower())

        # 402 Insufficient Balance (prepaid DeepSeek credits exhausted)
        with mock.patch("ai_agent.requests.post", return_value=_http_error_response(402, "Insufficient Balance")):
            resp402 = agent.chat("hi", max_retries=0)
        self.assertIn("402", resp402.error)
        self.assertIn("insufficient balance", resp402.error.lower())
        self.assertIn("platform.deepseek.com", resp402.error.lower())

        # 429 Rate Limit (exhausted)
        with mock.patch("ai_agent.requests.post", return_value=_http_error_response(429, '{"error":"limit"}')):
            resp429 = agent.chat("hi", max_retries=0)
        self.assertIn("429", resp429.error)
        self.assertIn("deepseek", resp429.error.lower())
        self.assertIn("rate limit", resp429.error.lower())
        self.assertEqual(agent.last_error, resp429.error)

        # 500 Server Error & 503 Server Overloaded retry automatically
        responses = [
            _http_error_response(500, '{"error":{"message":"Internal server error"}}'),
            _http_error_response(503, "Service overloaded"),
            _FakeBody(api_response(content="Recovered after 500/503!")),
        ]
        with mock.patch("ai_agent.requests.post", side_effect=responses), \
             mock.patch("ai_agent.time.sleep") as sleeper:
            resp_ok = agent.complete_stateless(
                messages=[{"role": "user", "content": "hi"}],
                max_retries=2,
            )
        self.assertIsNone(resp_ok.error)
        self.assertEqual(resp_ok.content, "Recovered after 500/503!")
        self.assertEqual(sleeper.call_count, 2)

    def test_null_content_with_tool_calls_never_crashes_single_shot(self):
        agent_orchestrator.reset_orchestrator()
        orch = AgentOrchestrator(None, {})
        orch.set_request_context({"branch_id": 1, "user_id": 1, "role": "manager"})
        decision = json.dumps({"intent": "tools", "tools": ["get_inventory_status"]})
        null_content_tool_reply = {
            "model": "deepseek-flash",
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": None,
                    "reasoning_content": "Need live stock.",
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
        for msg in orch.agent.conversation_history:
            self.assertIsInstance(msg.content, str)

    def test_text_leaked_tool_call_is_recovered_in_chat(self):
        agent = AIAgent(api_key="sk-deepseek-test")
        agent.register_tool(
            "search_products",
            "Search",
            {"type": "object", "properties": {"query": {"type": "string"}}},
            lambda **kw: {},
        )
        leaked = '<think>need search</think><tool_call>{"name": "search_products", "arguments": {"query": "Cola"}}</tool_call>'
        with mock.patch("ai_agent.requests.post", return_value=_FakeBody(api_response(content=leaked))):
            resp = agent.chat("find Cola")

        self.assertIsNone(resp.error)
        self.assertEqual(len(resp.tool_calls), 1)
        self.assertEqual(resp.tool_calls[0].function_name, "search_products")
        self.assertEqual(resp.tool_calls[0].arguments, {"query": "Cola"})

    def test_preflight_surfaces_provider_error_while_failing_closed(self):
        agent_orchestrator.reset_orchestrator()
        orch = AgentOrchestrator(None, {})
        orch.set_request_context({"branch_id": 1, "user_id": 1, "role": "manager"})
        with mock.patch.object(orch, "_planner_chat", return_value=ChatResponse(
            content="", error="HTTP Error 402: DeepSeek account has insufficient balance."
        )), mock.patch.object(orch.agent, "chat") as chat:
            result = orch.process_command("show inventory status", user_id=1)
        chat.assert_not_called()
        self.assertEqual(result["tool_results"], [])
        self.assertIn("402", result["message"])
        self.assertIn("no tools were run", result["message"])


class DeepSeekOrchestratorSmartsTests(unittest.TestCase):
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

    def test_preflight_accepts_json_quirks_and_retries_once_on_garbage(self):
        with mock.patch.object(self.orch, "_planner_chat", return_value=ChatResponse(
            content='<think>greeting</think>\n{"intent": "chat", "message": "Hello!"}'
        )):
            decision = self.orch._verify_tool_intent("hi")
        self.assertEqual(decision["intent"], "chat")
        self.assertEqual(decision["message"], "Hello!")

        with mock.patch.object(self.orch, "_planner_chat", return_value=ChatResponse(
            content='{"intent": "tool", "tools": "search_products", "message": null}'
        )):
            decision = self.orch._verify_tool_intent("find Cola")
        self.assertEqual(decision["intent"], "tools")
        self.assertEqual(decision["tools"], ["search_products"])

        replies = [
            ChatResponse(content="Sure, let me check!"),
            ChatResponse(content='{"intent": "tools", "tools": ["get_inventory_status"], "missing": [], "message": ""}'),
        ]
        with mock.patch.object(self.orch, "_planner_chat", side_effect=replies) as call:
            decision = self.orch._verify_tool_intent("check inventory")
        self.assertEqual(call.call_count, 2)
        self.assertEqual(decision["intent"], "tools")
        self.assertEqual(decision["tools"], ["get_inventory_status"])

    def test_planner_uses_thinking_on_attempt_0_and_forces_tool_call_on_retry(self):
        self.orch._verified_tool_names = {"search_products", "update_product_price"}
        calls = []

        def fake_planner(message, **kwargs):
            calls.append((message, kwargs))
            if len(calls) == 1:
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
        self.assertEqual(len(calls), 2)
        # Attempt 0: DeepSeek Thinking Mode ("high") + auto tool_choice (force_tool_call=False)
        self.assertFalse(calls[0][1]["force_tool_call"])
        self.assertEqual(calls[0][1]["reasoning_effort"], "high")
        # Attempt 1 retry: forces propose_plan explicitly with thinking disabled
        self.assertTrue(calls[1][1]["force_tool_call"])
        self.assertEqual(calls[1][1]["reasoning_effort"], "none")
        self.assertIn("Available tools:", calls[1][0])
        self.assertIn("update_product_price", calls[1][0])
        self.assertIn("no propose_plan tool call was made", calls[1][0])

    def test_planner_recovers_json_plan_in_content_and_direct_tool_call(self):
        self.orch._verified_tool_names = {"upsert_product"}

        text_plan = json.dumps({
            "description": "Add Cola",
            "needs_clarification": None,
            "steps": [{"step": 1, "tool": "upsert_product", "arguments": '{"name": "Cola", "price": 2500}'}],
        })
        with mock.patch.object(self.orch, "_planner_chat", return_value=ChatResponse(content=text_plan)):
            plan = self.orch._plan_command("Create product Cola at price 2500")
        self.assertIsNotNone(plan)
        self.assertEqual(plan["steps"][0]["tool"], "upsert_product")
        self.assertEqual(plan["steps"][0]["args"], {"name": "Cola", "price": 2500})

        direct_call = ChatResponse(
            content="",
            tool_calls=[ai_agent.ToolCall("c1", "upsert_product", {"name": "Sprite", "price": 1500})],
        )
        with mock.patch.object(self.orch, "_planner_chat", return_value=direct_call):
            plan = self.orch._plan_command("Create product Sprite at price 1500")
        self.assertIsNotNone(plan)
        self.assertEqual(plan["steps"][0]["tool"], "upsert_product")
        self.assertEqual(plan["steps"][0]["args"], {"name": "Sprite", "price": 1500})

    def test_oversized_tool_result_is_compacted_in_history_but_full_in_return(self):
        huge_rows = [{"product_id": i, "name": f"Product {i}", "note": "x" * 150} for i in range(60)]
        inv_mock = mock.Mock(return_value={"total_products": 60, "inventory": huge_rows})
        self.orch._verified_tool_names = {"get_inventory_status"}
        with mock.patch.dict(self.orch.agent.tool_functions, {"get_inventory_status": inv_mock}):
            results = self.orch._execute_tools_with_context([
                ai_agent.ToolCall("t1", "get_inventory_status", {}),
            ])
        self.assertEqual(len(results[0]["result"]["inventory"]), 60)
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

        self.assertIsNone(self.orch._price_extreme("အရင်းဈေး အကြီးဆုံး ပစ္စည်း"))

    def test_burmese_price_edit_is_authorized_while_unmentioned_field_stays_blocked(self):
        plan_ok = {"original_query": "Cola ဈေးကို 2500 ပြောင်းပေးပါ", "steps": []}
        self.assertIsNone(
            self.orch._plan_step_safety_error(
                plan_ok, "update_product_price", {"product_id": 7, "price": 2500}, {}
            )
        )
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
