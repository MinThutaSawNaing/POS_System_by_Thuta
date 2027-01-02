"""
AI Agent Module for POS System
Handles communication with OpenRouter (`google/gemma-4-31b-it:free` by default;
override with the AI_MODEL and AI_BASE_URL environment variables)
"""

import os
import re
import json
import time
import requests
from typing import List, Dict, Any, Optional, Callable, Tuple
from dataclasses import dataclass, field

from ai_tool_guard import guard_tool_call, schema_parameters


OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_MODEL = "google/gemma-4-31b-it:free"
# OpenRouter server-side fallback chain (max 3 models) used only when running
# the default free Gemma 4 model on OpenRouter. If Google's free 31B endpoint
# is rate-limited (429) or congested, OpenRouter fails over immediately to the
# sibling Gemma 4 26B MoE free endpoint, then the OpenRouter Free Models Router.
DEFAULT_FREE_FALLBACK_MODELS = (
    "google/gemma-4-31b-it:free",
    "google/gemma-4-26b-a4b-it:free",
    "openrouter/free",
)

# Reasoning models on OpenRouter (including Gemma 4's <|channel>thought blocks
# and <think>/<thought> tags) may emit internal chain-of-thought inside content.
_GEMMA4_THOUGHT_RE = re.compile(r"<\|channel>thought.*?<channel\|>", re.IGNORECASE | re.DOTALL)
_THINK_BLOCK_RE = re.compile(r"<(?:think|thinking|thought)>.*?</(?:think|thinking|thought)>", re.IGNORECASE | re.DOTALL)
_GEMMA4_TOOL_CALL_RE = re.compile(r"<\|(?:tool_)?call>\s*(.*?)\s*<(?:tool_)?call\|>", re.IGNORECASE | re.DOTALL)
_GEMMA4_CALL_EXPR_RE = re.compile(r"^(?:call:)?([A-Za-z_][A-Za-z0-9_.-]*)\s*(\{.*\})$", re.DOTALL)
_UNQUOTED_KEY_RE = re.compile(r'([{\[,]\s*)([A-Za-z_][A-Za-z0-9_]*)(\s*:)')
_TOOL_CALL_BLOCK_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.IGNORECASE | re.DOTALL)
_FUNC_TAG_RE = re.compile(r"<function=([A-Za-z0-9_.-]+)>\s*(.*?)\s*</function>", re.IGNORECASE | re.DOTALL)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*\n?(.*?)\s*```", re.IGNORECASE | re.DOTALL)
_TRANSIENT_HTTP_CODES = frozenset({429, 502, 503, 504})
_PARAM_REJECT_HTTP_CODES = frozenset({400, 404, 422})
_VALID_REASONING_EFFORTS = frozenset({"none", "low", "medium", "high"})
DEFAULT_REASONING_EFFORT = "high"
DEFAULT_REQUEST_TIMEOUT = 90


def is_openrouter_endpoint(base_url: str) -> bool:
    """True when the configured base URL targets OpenRouter."""
    return "openrouter.ai" in (base_url or "").lower()


def is_gemma4_model(model: str) -> bool:
    """True when the configured model targets Google's Gemma 4 family."""
    return "gemma-4" in (model or "").lower()


def strip_thinking_tags(text: Any) -> str:
    """Remove closed thought/thinking blocks (including Gemma 4 channels) and coerce None to ''."""
    if not isinstance(text, str):
        return ""
    cleaned = _GEMMA4_THOUGHT_RE.sub("", text)
    cleaned = _THINK_BLOCK_RE.sub("", cleaned)
    return cleaned.strip()


def _parse_gemma4_call_expr(expr: str) -> Optional[Dict[str, Any]]:
    """Parse Gemma 4's native ``call:fn_name{key:<|"|>val<|"|>}`` tool syntax."""
    text = (expr or "").strip()
    if not text:
        return None
    obj = extract_json_object(text)
    if obj and (obj.get("name") or obj.get("tool")):
        return obj
    match = _GEMMA4_CALL_EXPR_RE.match(text)
    if not match:
        return None
    fn_name = match.group(1).strip()
    raw_body = match.group(2).strip()
    # Replace Gemma 4's string delimiter <|"|> with JSON quotes and quote bare keys.
    json_candidate = raw_body.replace('<|"|>', '"')
    json_candidate = _UNQUOTED_KEY_RE.sub(r'\1"\2"\3', json_candidate)
    try:
        parsed_args = json.loads(json_candidate)
        if isinstance(parsed_args, dict):
            return {"name": fn_name, "arguments": parsed_args}
    except (TypeError, ValueError):
        pass
    return None


def extract_json_object(text: Any) -> Optional[Dict[str, Any]]:
    """Extract a single JSON object from model text (raw, fenced, or embedded).

    Returns a dict when valid JSON is found, otherwise None. Thinking tags are
    stripped first so reasoning models do not break JSON parsing.
    """
    cleaned = strip_thinking_tags(text)
    if not cleaned:
        return None
    # 1. Exact JSON object
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except (TypeError, ValueError):
        pass

    # 2. Markdown code fence(s)
    for match in _JSON_FENCE_RE.finditer(cleaned):
        candidate = match.group(1).strip()
        if not candidate:
            continue
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except (TypeError, ValueError):
            continue

    # 3. Embedded JSON object via raw_decode (handles brief preambles/suffixes)
    decoder = json.JSONDecoder()
    idx = 0
    found: List[Dict[str, Any]] = []
    while idx < len(cleaned):
        brace = cleaned.find("{", idx)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(cleaned, brace)
            if isinstance(obj, dict):
                found.append(obj)
                idx = end
                continue
        except (TypeError, ValueError):
            pass
        idx = brace + 1
    if len(found) == 1:
        return found[0]
    return None


def _parse_tool_arguments(raw_arguments: Any) -> Tuple[Dict[str, Any], str, Optional[str]]:
    """Parse tool arguments from OpenRouter/OpenAI providers into (dict, json_str, error)."""
    if raw_arguments is None:
        return {}, "{}", None
    if isinstance(raw_arguments, dict):
        return dict(raw_arguments), json.dumps(raw_arguments, default=str), None
    if isinstance(raw_arguments, str):
        stripped = raw_arguments.strip()
        if not stripped:
            return {}, "{}", None
        try:
            parsed = json.loads(stripped)
            # Some smaller open models double-encode the arguments string.
            if isinstance(parsed, str):
                inner = json.loads(parsed)
                if isinstance(inner, dict):
                    return inner, json.dumps(inner, default=str), None
            if isinstance(parsed, dict):
                return parsed, stripped, None
            return {}, stripped, f"Expected JSON object, got {type(parsed).__name__}"
        except (TypeError, ValueError) as exc:
            return {}, raw_arguments, str(exc)
    return {}, "{}", f"Unsupported arguments type: {type(raw_arguments).__name__}"


def normalize_tool_calls(raw_tool_calls: Any) -> Tuple[List["ToolCall"], List[Dict[str, Any]]]:
    """Parse provider tool calls into (ToolCall list, OpenAI-normalized raw list).

    OpenRouter's diverse free-tier providers occasionally omit ``type``, pass
    ``arguments`` as a dict or empty string, or omit ``id``. Normalizing here
    prevents malformed history entries from causing HTTP 400 on the next turn.
    """
    if not isinstance(raw_tool_calls, list):
        return [], []
    parsed_calls: List[ToolCall] = []
    normalized_raw: List[Dict[str, Any]] = []
    for idx, tc in enumerate(raw_tool_calls):
        if not isinstance(tc, dict):
            continue
        tc_type = tc.get("type")
        if tc_type not in (None, "", "function"):
            continue
        func = tc.get("function")
        if not isinstance(func, dict):
            continue
        name = func.get("name") or ""
        call_id = tc.get("id") or f"call_{idx + 1}"
        args, raw_str, parse_error = _parse_tool_arguments(func.get("arguments", "{}"))
        if parse_error:
            print(f"[AI Agent API] Unparseable arguments for {name}: {parse_error}")
        parsed_calls.append(ToolCall(
            id=str(call_id),
            function_name=str(name),
            arguments=args,
            parse_error=parse_error,
        ))
        normalized_raw.append({
            "id": str(call_id),
            "type": "function",
            "function": {
                "name": str(name),
                "arguments": raw_str,
            },
        })
    return parsed_calls, normalized_raw


def extract_text_tool_calls(
    content: str,
    offered_tools: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List["ToolCall"], List[Dict[str, Any]]]:
    """Recover explicit tool-call markup leaked into text by free/open models.

    Only accepts tool names that were explicitly offered in this request, so
    ordinary conversational text or hallucinated prose is never treated as a
    tool call.
    """
    if not content or not offered_tools:
        return [], []
    offered_names = {
        s.get("function", {}).get("name")
        for s in offered_tools
        if isinstance(s, dict) and isinstance(s.get("function"), dict)
    }
    offered_names.discard(None)
    if not offered_names:
        return [], []

    candidates: List[Dict[str, Any]] = []
    cleaned = strip_thinking_tags(content)

    # 1. Explicit Gemma 4 <|tool_call>...<tool_call|> or <|call>...<call|> tags
    for match in _GEMMA4_TOOL_CALL_RE.finditer(cleaned):
        parsed = _parse_gemma4_call_expr(match.group(1))
        if parsed:
            candidates.append(parsed)

    # 2. Explicit <tool_call>{...}</tool_call> tags (Qwen / Llama / DeepSeek)
    if not candidates:
        for match in _TOOL_CALL_BLOCK_RE.finditer(cleaned):
            obj = extract_json_object(match.group(1))
            if obj:
                candidates.append(obj)

    # 2. Explicit <function=name>{...}</function> tags
    if not candidates:
        for match in _FUNC_TAG_RE.finditer(cleaned):
            fn_name = match.group(1).strip()
            fn_args = extract_json_object(match.group(2)) or {}
            candidates.append({"name": fn_name, "arguments": fn_args})

    # 3. Standalone / fenced JSON object naming an offered tool
    if not candidates:
        obj = extract_json_object(cleaned)
        if isinstance(obj, dict):
            tool_name = obj.get("name") or obj.get("tool")
            if isinstance(tool_name, str) and tool_name in offered_names:
                has_args = any(k in obj for k in ("arguments", "args", "parameters"))
                if has_args:
                    candidates.append(obj)

    raw_list: List[Dict[str, Any]] = []
    for idx, item in enumerate(candidates):
        tool_name = item.get("name") or item.get("tool")
        if not isinstance(tool_name, str) or tool_name not in offered_names:
            continue
        raw_args = item.get("arguments")
        if raw_args is None:
            raw_args = item.get("args")
        if raw_args is None:
            raw_args = item.get("parameters")
        if raw_args is None:
            raw_args = {}
        raw_list.append({
            "id": f"text_call_{idx + 1}",
            "type": "function",
            "function": {
                "name": tool_name,
                "arguments": raw_args,
            },
        })
    if not raw_list:
        return [], []
    return normalize_tool_calls(raw_list)


def _retry_delay(retry_count: int, response: Any = None, base_multiplier: int = 1) -> float:
    """Bounded backoff delay, honouring a numeric Retry-After header when present."""
    headers = getattr(response, "headers", None)
    if headers is not None and hasattr(headers, "get"):
        try:
            raw = headers.get("Retry-After")
            if raw is not None and isinstance(raw, (int, float, str)):
                parsed = float(str(raw).strip())
                if parsed > 0:
                    return min(8.0, max(0.5, parsed))
        except (TypeError, ValueError):
            pass
    return min(8.0, float((2 ** retry_count) * base_multiplier + 1))


@dataclass
class Message:
    role: str  # 'system', 'user', 'assistant'
    content: str
    tool_calls: Optional[List[Dict]] = None
    tool_call_id: Optional[str] = None


@dataclass
class ToolCall:
    id: str
    function_name: str
    arguments: Dict[str, Any]
    # Set when the provider sent arguments that were not valid JSON. The guard
    # rejects such a call instead of silently running it with empty arguments.
    parse_error: Optional[str] = None


@dataclass
class ChatResponse:
    content: str
    tool_calls: List[ToolCall] = field(default_factory=list)
    finish_reason: str = ""
    usage: Dict = field(default_factory=dict)
    error: Optional[str] = None


class AIAgent:
    """Core AI Agent for handling chat completions with tool calling"""
    
    def __init__(self, api_key: Optional[str] = None, model: Optional[str] = None, db_get_setting=None):
        self.api_key = (
            api_key
            or os.environ.get("OPENROUTER_API_KEY", "")
            or os.environ.get("APIFREE_API_KEY", "")
        )
        # If no API key from env, try to get from database via callback
        if not self.api_key and db_get_setting:
            try:
                db_key = db_get_setting('ai_api_key', '')
                if db_key:
                    self.api_key = db_key
                    print(f"[AI Agent] Loaded API key from database")
            except Exception as e:
                print(f"[AI Agent] Error loading API key from database: {e}")
        if self.api_key:
            # Mask and print first/last few chars for debugging
            masked = f"{self.api_key[:8]}...{self.api_key[-4:]}" if len(self.api_key) > 12 else "configured"
            print(f"[AI Agent] API key is configured: {masked}")
        else:
            print(f"[AI Agent] WARNING: No API key configured")
        self.model = model or os.environ.get("AI_MODEL") or DEFAULT_MODEL
        self.base_url = (os.environ.get("AI_BASE_URL") or OPENROUTER_BASE_URL).rstrip("/")
        self.conversation_history: List[Message] = []
        self.tools: List[Dict] = []
        self.tool_functions: Dict[str, Callable] = {}
        self.request_context = {}
        self.last_routed_model: Optional[str] = None
        self.last_error: Optional[str] = None

    def set_request_context(self, context=None):
        """Set authenticated scope supplied by the server, never the model."""
        self.request_context = dict(context or {})

    def trim_history(self, max_messages: int = 40):
        """Bound retained chat data while preserving the system prompt.

        Tool results can contain large inventory and report payloads, so keeping an
        unlimited process-lifetime history causes steady memory growth. Trimming is
        performed after a complete request to avoid separating a tool call from its
        result while that request is in progress.
        """
        if max_messages < 1:
            self.clear_history()
            return

        system_messages = [m for m in self.conversation_history if m.role == "system"][:1]
        conversation = [m for m in self.conversation_history if m.role != "system"]
        if len(conversation) <= max_messages:
            return

        def valid_exchange(messages):
            pending = set()
            for message in messages:
                if message.role == "tool":
                    if (not pending or not isinstance(message.tool_call_id, str)
                            or message.tool_call_id not in pending):
                        return False
                    pending.remove(message.tool_call_id)
                    continue
                if pending:
                    return False
                if message.tool_calls:
                    if not isinstance(message.tool_calls, list):
                        return False
                    call_ids = []
                    for call in message.tool_calls:
                        if (not isinstance(call, dict)
                                or not isinstance(call.get("id"), str)
                                or not call["id"]):
                            return False
                        call_ids.append(call["id"])
                    if len(call_ids) != len(set(call_ids)):
                        return False
                    pending = set(call_ids)
            return not pending

        retained = []
        first = max(0, len(conversation) - max_messages)
        for start in range(first, len(conversation)):
            candidate = conversation[start:]
            if valid_exchange(candidate):
                retained = candidate
                break
        self.conversation_history = system_messages + retained
        
    def register_tool(self, name: str, description: str, parameters: Dict, function: Callable):
        """Register a tool that the AI can call"""
        tool_schema = {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": parameters
            }
        }
        self.tools.append(tool_schema)
        self.tool_functions[name] = function
        
    def set_system_prompt(self, prompt: str):
        """Set the system prompt for the AI"""
        # Remove any existing system message
        self.conversation_history = [m for m in self.conversation_history if m.role != "system"]
        # Add new system message at the beginning
        sku_guidance = (
            "\nSKU and product_code (alias product_number) are optional branch-unique IDs distinct from the physical barcode. "
            "Use get_product_details(sku=...) or get_product_details(product_code=...) for exact lookup; never retry a missing code as name words. "
            "Resolve branch ambiguity before writes. Omit to preserve, blank clears, max 100 chars."
        )
        self.conversation_history.insert(0, Message(role="system", content=prompt + sku_guidance))
        
    def add_user_message(self, content: str):
        """Add a user message to the conversation"""
        self.conversation_history.append(Message(role="user", content=content))
        
    def add_assistant_message(self, content: Optional[str], tool_calls: Optional[List[Dict]] = None):
        """Add an assistant message to the conversation"""
        self.conversation_history.append(Message(
            role="assistant", 
            content=content if isinstance(content, str) else "",
            tool_calls=tool_calls
        ))
        
    def add_tool_result(self, tool_call_id: str, content: str):
        """Add a tool result message to the conversation"""
        self.conversation_history.append(Message(
            role="tool",
            content=content if isinstance(content, str) else str(content or ""),
            tool_call_id=tool_call_id
        ))
        
    def _build_messages_payload(self) -> List[Dict]:
        """Build the messages payload for the API request"""
        payload = []
        for msg in self.conversation_history:
            message_dict = {
                "role": msg.role,
                "content": msg.content if isinstance(msg.content, str) else "",
            }
            if msg.tool_calls:
                message_dict["tool_calls"] = msg.tool_calls
            if msg.tool_call_id:
                message_dict["tool_call_id"] = msg.tool_call_id
            payload.append(message_dict)
        return payload

    def _build_headers(self) -> Dict[str, str]:
        """Standard OpenAI/OpenRouter request headers."""
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
            "X-Title": "Parrot POS - Loli",
        }
        site_url = os.environ.get("OPENROUTER_SITE_URL", "").strip()
        if site_url:
            headers["HTTP-Referer"] = site_url
        return headers

    def _request_completion(
        self,
        payload: Dict[str, Any],
        tools_for_recovery: Optional[List[Dict]] = None,
        retry_count: int = 0,
        max_retries: int = 3,
        allow_plugins: bool = True,
        allow_reasoning: bool = True,
        allow_fallbacks: bool = True,
    ) -> Tuple[ChatResponse, List[Dict[str, Any]]]:
        """Send a chat completion request with OpenRouter compatibility and retries.

        Returns ``(ChatResponse, normalized_raw_tool_calls)``. Handles:
        - ``content: null`` responses (standard OpenRouter format with tool calls)
        - ``<think>...</think>`` stripping from reasoning models
        - HTTP 400/404/422 graceful fallback when a routed free model rejects
          ``tool_choice="required"``, OpenRouter ``plugins``, or ``response_format``
        - Transient HTTP 429/502/503/504, in-band OpenRouter transient errors,
          empty ``choices``, and Timeout/ConnectionError retries
        - Text-leaked ``<tool_call>`` recovery when offered tools are present
        """
        headers = self._build_headers()
        req_payload = dict(payload)
        if not allow_reasoning:
            req_payload.pop("reasoning", None)
        if (allow_fallbacks
                and is_openrouter_endpoint(self.base_url)
                and self.model == DEFAULT_MODEL
                and "models" not in req_payload):
            req_payload["models"] = list(DEFAULT_FREE_FALLBACK_MODELS)

        # OpenRouter's free Response Healing plugin fixes malformed JSON syntax
        # (trailing commas, unclosed braces, code fences) from fluctuating free models.
        if (allow_plugins
                and is_openrouter_endpoint(self.base_url)
                and req_payload.get("response_format")
                and "plugins" not in req_payload):
            req_payload["plugins"] = [{"id": "response-healing"}]

        try:
            response = requests.post(
                f"{self.base_url}/chat/completions",
                headers=headers,
                json=req_payload,
                timeout=self._request_timeout()
            )
            response.raise_for_status()
            data = response.json()

            # Check for in-band API errors (OpenRouter can return HTTP 200 with {"error": ...})
            if isinstance(data, dict) and "error" in data:
                err_obj = data["error"]
                err_code = err_obj.get("code") if isinstance(err_obj, dict) else None
                err_msg = err_obj.get("message", "Unknown error") if isinstance(err_obj, dict) else str(err_obj)
                if err_code in _TRANSIENT_HTTP_CODES and retry_count < max_retries:
                    wait_time = _retry_delay(retry_count, response, base_multiplier=2)
                    print(f"[AI Agent API] Upstream error {err_code}, retrying in {wait_time:.1f}s... (attempt {retry_count + 1}/{max_retries})")
                    time.sleep(wait_time)
                    return self._request_completion(
                        payload, tools_for_recovery=tools_for_recovery,
                        retry_count=retry_count + 1, max_retries=max_retries,
                        allow_plugins=allow_plugins, allow_reasoning=allow_reasoning,
                        allow_fallbacks=allow_fallbacks,
                    )
                self.last_error = f"API Error: {err_msg}"
                return ChatResponse(content="", error=self.last_error), []

            choices = data.get("choices") if isinstance(data, dict) else None
            if not isinstance(choices, list) or not choices:
                if retry_count < max_retries:
                    wait_time = _retry_delay(retry_count, response, base_multiplier=1)
                    print(f"[AI Agent API] Empty choices returned, retrying in {wait_time:.1f}s... (attempt {retry_count + 1}/{max_retries})")
                    time.sleep(wait_time)
                    return self._request_completion(
                        payload, tools_for_recovery=tools_for_recovery,
                        retry_count=retry_count + 1, max_retries=max_retries,
                        allow_plugins=allow_plugins, allow_reasoning=allow_reasoning,
                        allow_fallbacks=allow_fallbacks,
                    )
                self.last_error = "API Error: Empty response from AI provider."
                return ChatResponse(content="", error=self.last_error), []

            choice = choices[0] or {}
            message_data = choice.get("message") or {}
            raw_content = message_data.get("content")
            content = strip_thinking_tags(raw_content) if isinstance(raw_content, str) else ""
            finish_reason = choice.get("finish_reason") or ""
            routed_model = data.get("model") or self.model
            self.last_routed_model = routed_model
            self.last_error = None

            # Debug: log the response structure
            print(f"[AI Agent API] Model: {routed_model} | Finish reason: {finish_reason}")
            print(f"[AI Agent API] Message keys: {list(message_data.keys())}")

            # Parse and normalize tool calls
            tool_calls, normalized_raw = normalize_tool_calls(message_data.get("tool_calls"))
            print(f"[AI Agent API] Raw tool calls count: {len(tool_calls)}")

            # Recover explicit <tool_call> markup if a free model leaked it into text
            if not tool_calls and tools_for_recovery and content:
                recovered_calls, recovered_raw = extract_text_tool_calls(content, tools_for_recovery)
                if recovered_calls:
                    print(f"[AI Agent API] Recovered {len(recovered_calls)} tool call(s) from text markup")
                    tool_calls = recovered_calls
                    normalized_raw = recovered_raw
                    content = ""

            return ChatResponse(
                content=content,
                tool_calls=tool_calls,
                finish_reason=finish_reason,
                usage=data.get("usage") or {},
            ), normalized_raw

        except requests.exceptions.Timeout:
            if retry_count < max_retries:
                wait_time = _retry_delay(retry_count, base_multiplier=1)
                print(f"[AI Agent API] Timeout, retrying in {wait_time:.1f}s... (attempt {retry_count + 1}/{max_retries})")
                time.sleep(wait_time)
                return self._request_completion(
                    payload, tools_for_recovery=tools_for_recovery,
                    retry_count=retry_count + 1, max_retries=max_retries,
                    allow_plugins=allow_plugins, allow_reasoning=allow_reasoning,
                )
            return ChatResponse(content="", error="Request timed out. Please try again."), []
        except requests.exceptions.ConnectionError:
            if retry_count < max_retries:
                wait_time = _retry_delay(retry_count, base_multiplier=1)
                print(f"[AI Agent API] Connection error, retrying in {wait_time:.1f}s... (attempt {retry_count + 1}/{max_retries})")
                time.sleep(wait_time)
                return self._request_completion(
                    payload, tools_for_recovery=tools_for_recovery,
                    retry_count=retry_count + 1, max_retries=max_retries,
                    allow_plugins=allow_plugins, allow_reasoning=allow_reasoning,
                )
            return ChatResponse(content="", error="Connection error. Please check your internet connection."), []
        except requests.exceptions.HTTPError as e:
            status = getattr(e.response, "status_code", 0)
            error_text = e.response.text if hasattr(e.response, 'text') else str(e)
            # OpenRouter returns 400, 404 ("No endpoints found that can handle the
            # requested parameters"), or 422 when an endpoint rejects specific
            # tool_choice, reasoning, response-healing plugins, or json_object mode.
            if status in _PARAM_REJECT_HTTP_CODES:
                if isinstance(req_payload.get("tool_choice"), dict):
                    print(f"[AI Agent API] Provider rejected specific tool_choice (HTTP {status}), retrying with tool_choice=required")
                    fallback_payload = dict(payload)
                    fallback_payload["tool_choice"] = "required"
                    return self._request_completion(
                        fallback_payload, tools_for_recovery=tools_for_recovery,
                        retry_count=retry_count, max_retries=max_retries,
                        allow_plugins=allow_plugins, allow_reasoning=allow_reasoning,
                    )
                if req_payload.get("tool_choice") == "required":
                    print(f"[AI Agent API] Provider rejected forced tool calling (HTTP {status}), retrying with tool_choice=auto")
                    fallback_payload = dict(payload)
                    fallback_payload["tool_choice"] = "auto"
                    return self._request_completion(
                        fallback_payload, tools_for_recovery=tools_for_recovery,
                        retry_count=retry_count, max_retries=max_retries,
                        allow_plugins=allow_plugins, allow_reasoning=allow_reasoning,
                    )
                if "reasoning" in req_payload:
                    print(f"[AI Agent API] Provider rejected reasoning config (HTTP {status}), retrying without reasoning")
                    fallback_payload = dict(payload)
                    fallback_payload.pop("reasoning", None)
                    return self._request_completion(
                        fallback_payload, tools_for_recovery=tools_for_recovery,
                        retry_count=retry_count, max_retries=max_retries,
                        allow_plugins=allow_plugins, allow_reasoning=False,
                        allow_fallbacks=allow_fallbacks,
                    )
                if "plugins" in req_payload:
                    print(f"[AI Agent API] Provider rejected plugins (HTTP {status}), retrying without plugins")
                    fallback_payload = dict(payload)
                    fallback_payload.pop("plugins", None)
                    return self._request_completion(
                        fallback_payload, tools_for_recovery=tools_for_recovery,
                        retry_count=retry_count, max_retries=max_retries,
                        allow_plugins=False, allow_reasoning=allow_reasoning,
                        allow_fallbacks=allow_fallbacks,
                    )
                if "response_format" in req_payload:
                    print(f"[AI Agent API] Provider rejected response_format (HTTP {status}), retrying without response_format")
                    fallback_payload = dict(payload)
                    fallback_payload.pop("response_format", None)
                    return self._request_completion(
                        fallback_payload, tools_for_recovery=tools_for_recovery,
                        retry_count=retry_count, max_retries=max_retries,
                        allow_plugins=False, allow_reasoning=allow_reasoning,
                        allow_fallbacks=allow_fallbacks,
                    )
                if "models" in req_payload:
                    print(f"[AI Agent API] Provider rejected models fallback list (HTTP {status}), retrying with primary model only")
                    fallback_payload = dict(payload)
                    fallback_payload.pop("models", None)
                    return self._request_completion(
                        fallback_payload, tools_for_recovery=tools_for_recovery,
                        retry_count=retry_count, max_retries=max_retries,
                        allow_plugins=allow_plugins, allow_reasoning=allow_reasoning,
                        allow_fallbacks=False,
                    )
            # Retry transient upstream gateway / rate-limit errors
            if status in _TRANSIENT_HTTP_CODES:
                if retry_count < max_retries:
                    wait_time = _retry_delay(retry_count, e.response, base_multiplier=2)
                    print(f"[AI Agent API] HTTP {status}, retrying in {wait_time:.1f}s... (attempt {retry_count + 1}/{max_retries})")
                    time.sleep(wait_time)
                    return self._request_completion(
                        payload, tools_for_recovery=tools_for_recovery,
                        retry_count=retry_count + 1, max_retries=max_retries,
                        allow_plugins=allow_plugins, allow_reasoning=allow_reasoning,
                        allow_fallbacks=allow_fallbacks,
                    )
            cleaned_error = error_text.strip()
            if cleaned_error.lower().startswith(("<!doctype", "<html")):
                cleaned_error = "AI provider service is temporarily unavailable. Please try again shortly."
            elif status == 429:
                cleaned_error = "OpenRouter free-tier rate limit reached. Please wait a moment and try again."
            self.last_error = f"HTTP Error {status}: {cleaned_error}"
            return ChatResponse(content="", error=self.last_error), []
        except Exception as e:
            self.last_error = f"Unexpected error: {str(e)}"
            return ChatResponse(content="", error=self.last_error), []

    @staticmethod
    def _default_reasoning_effort() -> str:
        """Default thinking effort for OpenRouter reasoning models (env overridable)."""
        raw = str(os.environ.get("AI_REASONING_EFFORT") or DEFAULT_REASONING_EFFORT).strip().lower()
        return raw if raw in _VALID_REASONING_EFFORTS else DEFAULT_REASONING_EFFORT

    @staticmethod
    def _request_timeout() -> int:
        """HTTP timeout in seconds (higher default accommodates deeper thinking)."""
        try:
            val = int(str(os.environ.get("AI_REQUEST_TIMEOUT") or DEFAULT_REQUEST_TIMEOUT).strip())
            return max(15, min(val, 240))
        except (TypeError, ValueError):
            return DEFAULT_REQUEST_TIMEOUT

    def _default_top_p(self) -> float:
        """Gemma 4 is officially tuned for top_p=0.95; other models keep 1."""
        return 0.95 if is_gemma4_model(self.model) else 1

    def _apply_gemma4_reasoning(self, payload: Dict[str, Any], effort: Optional[str]) -> None:
        """Attach OpenRouter reasoning config for deeper thinking (auto-falls back if unsupported)."""
        if (effort
                and effort != "none"
                and is_openrouter_endpoint(self.base_url)):
            payload["reasoning"] = {"effort": effort, "exclude": True}

    def complete_stateless(
        self,
        messages: List[Dict[str, Any]],
        temperature: float = 0.2,
        max_tokens: int = 1024,
        tools: Optional[List[Dict]] = None,
        force_tool_call: bool = False,
        response_format: Optional[Dict] = None,
        max_retries: int = 2,
        reasoning_effort: Optional[str] = None,
    ) -> ChatResponse:
        """Send a stateless chat completion (does not modify conversation_history)."""
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
            "top_p": self._default_top_p(),
        }
        if response_format is not None:
            payload["response_format"] = response_format
        if tools:
            payload["tools"] = tools
            if force_tool_call:
                # Gemma 4 supports specific function forcing when a single tool
                # (e.g. propose_plan or supply_step_arguments) is required.
                single_name = (
                    tools[0].get("function", {}).get("name")
                    if len(tools) == 1 and isinstance(tools[0], dict)
                    else None
                )
                if single_name and is_gemma4_model(self.model):
                    payload["tool_choice"] = {
                        "type": "function",
                        "function": {"name": single_name},
                    }
                else:
                    payload["tool_choice"] = "required"
            else:
                payload["tool_choice"] = "auto"
        self._apply_gemma4_reasoning(payload, reasoning_effort)
        chat_response, _ = self._request_completion(
            payload, tools_for_recovery=tools, max_retries=max_retries,
        )
        return chat_response
        
    def chat(self, message: Optional[str] = None, temperature: float = 0.7, 
             max_tokens: int = 4096, stream: bool = False, 
             tools_override: Optional[List[Dict]] = None,
             force_tool_call: bool = False,
             retry_count: int = 0, max_retries: int = 3,
             reasoning_effort: Optional[str] = None) -> ChatResponse:
        """
        Send a chat completion request to OpenRouter (or configured AI_BASE_URL)
        
        Args:
            message: Optional user message to add before sending
            temperature: Controls randomness (0-2)
            max_tokens: Maximum tokens to generate
            stream: Whether to stream the response
            tools_override: Optional list of tools to use instead of all registered tools
            force_tool_call: When True and tools are provided, sends tool_choice="required"
                so the model must call a real tool. Use this for data questions so every
                answer is built from live database results instead of model guesses.
            retry_count: Current retry attempt (for internal use)
            max_retries: Maximum number of retries on failure
            reasoning_effort: Optional OpenRouter reasoning effort for Gemma 4
                ('none', 'low', 'medium', 'high'). Defaults to 'low' for tool
                turns on Gemma 4.
            
        Returns:
            ChatResponse object containing the AI's response
        """
        if not self.api_key:
            # Don't hard-fail here: let the request go out (with an empty
            # Bearer token) so the upstream auth failure surfaces through the
            # normal response.error path, and offline/test harnesses that stub
            # requests.post keep working.
            print("[AI Agent] WARNING: API key not configured; "
                  "request will likely fail authentication.")
            
        if message:
            self.add_user_message(message)
            
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": self._build_messages_payload(),
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": stream,
            "top_p": self._default_top_p(),
        }
        
        # Add tools if registered (use override if provided)
        tools_to_send = tools_override if tools_override is not None else self.tools
        if tools_to_send:
            payload["tools"] = tools_to_send
            # "auto" lets the model answer conversationally without calling a tool;
            # "required" forces a real tool call so replies come from live data.
            payload["tool_choice"] = "required" if force_tool_call else "auto"
            print(f"[AI Agent API] Sending {len(tools_to_send)} tools with request (tool_choice={payload['tool_choice']})")

        effective_effort = reasoning_effort if reasoning_effort is not None else self._default_reasoning_effort()
        self._apply_gemma4_reasoning(payload, effective_effort)

        chat_response, normalized_raw = self._request_completion(
            payload,
            tools_for_recovery=tools_to_send,
            retry_count=retry_count,
            max_retries=max_retries,
        )
        if not chat_response.error:
            self.add_assistant_message(
                chat_response.content,
                normalized_raw if normalized_raw else None,
            )
        return chat_response
            
    def execute_tool_calls(self, tool_calls: List[ToolCall]) -> List[Dict]:
        """
        Execute the tool calls and return results
        
        Returns:
            List of dicts with 'tool_call_id', 'function_name', 'result', 'error'
        """
        results = []
        # Validate every call against the functions that actually exist. A model
        # that invents a tool name gets a corrective tool result instead of a
        # dangling tool call (which used to corrupt the next request).
        executable = list(self.tool_functions)
        parameters = schema_parameters(self.tools)

        for tc in tool_calls:
            guarded = guard_tool_call(tc.function_name, tc.arguments, executable, parameters,
                                      getattr(tc, "parse_error", None))
            if not guarded.ok:
                results.append({
                    "tool_call_id": tc.id,
                    "function_name": tc.function_name,
                    "result": None,
                    "error": guarded.error,
                    "rejected": True,
                })
                self.add_tool_result(tc.id, json.dumps({"error": guarded.error}))
                continue

            try:
                from ai_tool_guard import delivery_tool_policy_error
                policy_error = delivery_tool_policy_error(guarded.name, guarded.arguments, self.request_context)
                if policy_error:
                    raise PermissionError(policy_error)
                func = self.tool_functions[guarded.name]
                result = func(**guarded.arguments)
                results.append({
                    "tool_call_id": tc.id,
                    "function_name": tc.function_name,
                    "result": result,
                    "error": None
                })
                # Add to conversation history
                self.add_tool_result(tc.id, json.dumps(result, default=str) if result else "")
            except Exception as e:
                results.append({
                    "tool_call_id": tc.id,
                    "function_name": tc.function_name,
                    "result": None,
                    "error": str(e)
                })
                self.add_tool_result(tc.id, json.dumps({"error": str(e)}))
                
        return results
        
    def clear_history(self):
        """Clear conversation history except system prompt"""
        system_messages = [m for m in self.conversation_history if m.role == "system"]
        self.conversation_history = system_messages
        
    def get_conversation_summary(self) -> str:
        """Get a summary of the conversation"""
        summary = []
        for msg in self.conversation_history:
            text = msg.content if isinstance(msg.content, str) else ""
            if msg.role == "system":
                summary.append("System: [System Prompt]")
            elif msg.role == "user":
                summary.append(f"User: {text[:100]}...")
            elif msg.role == "assistant":
                summary.append(f"AI: {text[:100]}...")
            elif msg.role == "tool":
                summary.append(f"Tool Result: {text[:100]}...")
        return "\n".join(summary)


# Backwards-compatible singleton for callers outside the web orchestrator. The web
# application creates one AIAgent per bounded user session instead.
_agent_instance: Optional[AIAgent] = None
_db_get_setting = None


def get_agent(db_get_setting=None) -> AIAgent:
    """Get or create the singleton AI agent instance"""
    global _agent_instance, _db_get_setting
    if db_get_setting:
        _db_get_setting = db_get_setting
    if _agent_instance is None:
        _agent_instance = AIAgent(db_get_setting=_db_get_setting)
    return _agent_instance


def reset_agent():
    """Reset the singleton agent instance"""
    global _agent_instance
    _agent_instance = None
