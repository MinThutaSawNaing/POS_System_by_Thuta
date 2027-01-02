"""
AI Agent Module for POS System
Handles communication with the DeepSeek Official Platform
(`https://api.deepseek.com`, defaulting to `deepseek-flash`; override with
the `AI_MODEL`, `AI_BASE_URL`, `DEEPSEEK_API_KEY`, and `AI_REASONING_EFFORT`
environment variables).
"""

import os
import re
import json
import time
import requests
from typing import List, Dict, Any, Optional, Callable, Tuple
from dataclasses import dataclass, field

from ai_tool_guard import guard_tool_call, schema_parameters


DEEPSEEK_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"

# Guard against reasoning models or proxies that emit inline think blocks inside
# content instead of (or in addition to) the structured `reasoning_content` field.
_THINK_BLOCK_RE = re.compile(
    r"<(?:think|thinking|thought)>.*?</(?:think|thinking|thought)>",
    re.IGNORECASE | re.DOTALL,
)
_TOOL_CALL_BLOCK_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.IGNORECASE | re.DOTALL)
_FUNC_TAG_RE = re.compile(r"<function=([A-Za-z0-9_.-]+)>\s*(.*?)\s*</function>", re.IGNORECASE | re.DOTALL)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*\n?(.*?)\s*```", re.IGNORECASE | re.DOTALL)

# DeepSeek Official API error codes: 429 (Rate Limit), 500 (Server Error),
# 503 (Server Overloaded), plus standard gateway codes 502/504 are retryable.
_TRANSIENT_HTTP_CODES = frozenset({429, 500, 502, 503, 504})
# DeepSeek Official API client parameter errors: 400 (Invalid Format), 422 (Invalid Parameters).
_PARAM_REJECT_HTTP_CODES = frozenset({400, 422})

# Official DeepSeek V4 reasoning_effort values ("none", "low", "high", "max"),
# plus documented compatibility aliases ("minimal" -> "low", "medium"/"xhigh" -> "high").
_VALID_REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})
_DEEPSEEK_EFFORT_MAP = {
    "none": "none",
    "minimal": "low",
    "low": "low",
    "medium": "high",
    "high": "high",
    "xhigh": "high",
    "max": "max",
}
DEFAULT_REASONING_EFFORT = "high"
DEFAULT_REQUEST_TIMEOUT = 120


def is_deepseek_endpoint(base_url: str) -> bool:
    """True when the configured base URL targets the official DeepSeek API."""
    return "deepseek.com" in (base_url or "").lower()


def normalize_reasoning_effort(effort: Optional[str]) -> Optional[str]:
    """Normalize a reasoning effort label to official DeepSeek V4 values."""
    if effort is None:
        return None
    raw = str(effort).strip().lower()
    if not raw:
        return None
    return _DEEPSEEK_EFFORT_MAP.get(raw)


def strip_thinking_tags(text: Any) -> str:
    """Remove closed inline thought/thinking tags and coerce None to ''."""
    if not isinstance(text, str):
        return ""
    cleaned = _THINK_BLOCK_RE.sub("", text)
    return cleaned.strip()


def extract_json_object(text: Any) -> Optional[Dict[str, Any]]:
    """Extract a single JSON object from model text (raw, fenced, or embedded).

    Returns a dict when valid JSON is found, otherwise None. Inline thinking tags
    are stripped first so reasoning output does not break JSON parsing.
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
    """Parse tool arguments from DeepSeek/OpenAI responses into (dict, json_str, error)."""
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
            # Handle double-encoded JSON strings defensively.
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

    Normalizes ``id``, ``type``, and JSON-encoded ``arguments`` so subsequent
    multi-turn messages always conform to the DeepSeek / OpenAI schema.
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
    """Recover explicit tool-call markup leaked into text content.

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

    # 1. Explicit <tool_call>{...}</tool_call> tags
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


def _extract_error_detail(raw_text: str) -> str:
    """Extract a concise human-readable error message from a DeepSeek JSON error body."""
    cleaned = (raw_text or "").strip()
    if not cleaned:
        return ""
    if cleaned.lower().startswith(("<!doctype", "<html")):
        return ""
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict) and err.get("message"):
                return str(err["message"]).strip()
            if isinstance(err, str) and err.strip():
                return err.strip()
            if parsed.get("message"):
                return str(parsed["message"]).strip()
    except (TypeError, ValueError):
        pass
    return cleaned


@dataclass
class Message:
    role: str  # 'system', 'user', 'assistant', 'tool'
    content: str
    tool_calls: Optional[List[Dict]] = None
    tool_call_id: Optional[str] = None
    reasoning_content: Optional[str] = None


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
    reasoning_content: Optional[str] = None


class AIAgent:
    """Core AI Agent for handling DeepSeek chat completions with thinking & tool calling."""

    def __init__(self, api_key: Optional[str] = None, model: Optional[str] = None, db_get_setting=None):
        self.api_key = api_key or os.environ.get("DEEPSEEK_API_KEY", "")
        # If no API key from env, try to load from encrypted database settings
        if not self.api_key and db_get_setting:
            try:
                db_key = db_get_setting('ai_api_key', '')
                if db_key:
                    self.api_key = db_key
                    print("[AI Agent] Loaded DeepSeek API key from database")
            except Exception as e:
                print(f"[AI Agent] Error loading API key from database: {e}")
        if self.api_key:
            masked = f"{self.api_key[:8]}...{self.api_key[-4:]}" if len(self.api_key) > 12 else "configured"
            print(f"[AI Agent] DeepSeek API key is configured: {masked}")
        else:
            print("[AI Agent] WARNING: No DeepSeek API key configured")
        self.model = model or os.environ.get("AI_MODEL") or DEFAULT_MODEL
        self.base_url = (os.environ.get("AI_BASE_URL") or DEEPSEEK_BASE_URL).rstrip("/")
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
        """Register a tool that the AI can call."""
        tool_schema = {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": parameters,
            },
        }
        self.tools.append(tool_schema)
        self.tool_functions[name] = function

    def set_system_prompt(self, prompt: str):
        """Set the system prompt for the AI."""
        self.conversation_history = [m for m in self.conversation_history if m.role != "system"]
        sku_guidance = (
            "\nSKU and product_code (alias product_number) are optional branch-unique IDs distinct from the physical barcode. "
            "Use get_product_details(sku=...) or get_product_details(product_code=...) for exact lookup; never retry a missing code as name words. "
            "Resolve branch ambiguity before writes. Omit to preserve, blank clears, max 100 chars."
        )
        self.conversation_history.insert(0, Message(role="system", content=prompt + sku_guidance))

    def add_user_message(self, content: str):
        """Add a user message to the conversation."""
        self.conversation_history.append(Message(role="user", content=content))

    def add_assistant_message(
        self,
        content: Optional[str],
        tool_calls: Optional[List[Dict]] = None,
        reasoning_content: Optional[str] = None,
    ):
        """Add an assistant message to the conversation, preserving DeepSeek reasoning_content."""
        self.conversation_history.append(Message(
            role="assistant",
            content=content if isinstance(content, str) else "",
            tool_calls=tool_calls,
            reasoning_content=reasoning_content if isinstance(reasoning_content, str) else None,
        ))

    def add_tool_result(self, tool_call_id: str, content: str):
        """Add a tool result message to the conversation."""
        self.conversation_history.append(Message(
            role="tool",
            content=content if isinstance(content, str) else str(content or ""),
            tool_call_id=tool_call_id,
        ))

    def _build_messages_payload(self, include_reasoning: bool = False) -> List[Dict]:
        """Build the messages payload for DeepSeek / OpenAI chat completions.

        Per official DeepSeek API docs (`api-docs.deepseek.com`), when Thinking Mode
        is active and ``tools`` are sent, ``reasoning_content`` from assistant turns
        must be passed back verbatim; otherwise omitting it saves input tokens.
        """
        payload = []
        for msg in self.conversation_history:
            message_dict: Dict[str, Any] = {
                "role": msg.role,
                "content": msg.content if isinstance(msg.content, str) else "",
            }
            if msg.tool_calls:
                message_dict["tool_calls"] = msg.tool_calls
            if msg.tool_call_id:
                message_dict["tool_call_id"] = msg.tool_call_id
            if include_reasoning and msg.role == "assistant":
                if msg.reasoning_content is not None:
                    message_dict["reasoning_content"] = msg.reasoning_content
                elif msg.tool_calls:
                    message_dict["reasoning_content"] = ""
            payload.append(message_dict)
        return payload

    def _build_headers(self) -> Dict[str, str]:
        """Standard DeepSeek / OpenAI bearer authorization headers."""
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }

    def _request_completion(
        self,
        payload: Dict[str, Any],
        tools_for_recovery: Optional[List[Dict]] = None,
        retry_count: int = 0,
        max_retries: int = 3,
        allow_thinking: bool = True,
        reasoning_backfilled: bool = False,
    ) -> Tuple[ChatResponse, List[Dict[str, Any]]]:
        """Send a chat completion request to DeepSeek Official Platform with resilient retries.

        Returns ``(ChatResponse, normalized_raw_tool_calls)``. Handles:
        - DeepSeek ``reasoning_content`` extraction & multi-turn passback safety
        - ``content: null`` responses alongside ``tool_calls``
        - Inline ``<think>...</think>`` stripping as a secondary safeguard
        - HTTP 400/422 graceful fallback for ``tool_choice``, ``thinking`` /
          ``reasoning_effort``, ``reasoning_content`` history recovery, and ``response_format``
        - DeepSeek transient retries for HTTP 429, 500, 502, 503, 504, empty ``choices``,
          and Timeout/ConnectionError
        - Clear user-facing errors for HTTP 401 (Invalid Key) and 402 (Insufficient Balance)
        """
        headers = self._build_headers()
        req_payload = dict(payload)
        if not allow_thinking:
            req_payload.pop("reasoning_effort", None)

        try:
            response = requests.post(
                f"{self.base_url}/chat/completions",
                headers=headers,
                json=req_payload,
                timeout=self._request_timeout(),
            )
            response.raise_for_status()
            data = response.json()

            # Check for in-band API errors (defensive handling for HTTP 200 error payloads)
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
                        allow_thinking=allow_thinking,
                        reasoning_backfilled=reasoning_backfilled,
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
                        allow_thinking=allow_thinking,
                        reasoning_backfilled=reasoning_backfilled,
                    )
                self.last_error = "API Error: Empty response from DeepSeek API."
                return ChatResponse(content="", error=self.last_error), []

            choice = choices[0] or {}
            message_data = choice.get("message") or {}
            raw_content = message_data.get("content")
            raw_reasoning = message_data.get("reasoning_content")
            reasoning_content = raw_reasoning if isinstance(raw_reasoning, str) else None
            content = strip_thinking_tags(raw_content) if isinstance(raw_content, str) else ""
            finish_reason = choice.get("finish_reason") or ""
            routed_model = data.get("model") or self.model
            self.last_routed_model = routed_model
            self.last_error = None

            print(f"[AI Agent API] Model: {routed_model} | Finish reason: {finish_reason}")
            print(f"[AI Agent API] Message keys: {list(message_data.keys())}")

            tool_calls, normalized_raw = normalize_tool_calls(message_data.get("tool_calls"))
            print(f"[AI Agent API] Raw tool calls count: {len(tool_calls)}")

            # Recover explicit <tool_call> markup if a model leaked it into text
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
                reasoning_content=reasoning_content,
            ), normalized_raw

        except requests.exceptions.Timeout:
            if retry_count < max_retries:
                wait_time = _retry_delay(retry_count, base_multiplier=1)
                print(f"[AI Agent API] Timeout, retrying in {wait_time:.1f}s... (attempt {retry_count + 1}/{max_retries})")
                time.sleep(wait_time)
                return self._request_completion(
                    payload, tools_for_recovery=tools_for_recovery,
                    retry_count=retry_count + 1, max_retries=max_retries,
                    allow_thinking=allow_thinking,
                    reasoning_backfilled=reasoning_backfilled,
                )
            self.last_error = "Request timed out while waiting for DeepSeek. Please try again."
            return ChatResponse(content="", error=self.last_error), []
        except requests.exceptions.ConnectionError:
            if retry_count < max_retries:
                wait_time = _retry_delay(retry_count, base_multiplier=1)
                print(f"[AI Agent API] Connection error, retrying in {wait_time:.1f}s... (attempt {retry_count + 1}/{max_retries})")
                time.sleep(wait_time)
                return self._request_completion(
                    payload, tools_for_recovery=tools_for_recovery,
                    retry_count=retry_count + 1, max_retries=max_retries,
                    allow_thinking=allow_thinking,
                    reasoning_backfilled=reasoning_backfilled,
                )
            self.last_error = "Connection error. Please check your internet connection."
            return ChatResponse(content="", error=self.last_error), []
        except requests.exceptions.HTTPError as e:
            status = getattr(e.response, "status_code", 0)
            error_text = e.response.text if hasattr(e.response, "text") else str(e)
            error_lower = (error_text or "").lower()

            if status in _PARAM_REJECT_HTTP_CODES:
                # 1. Recover if DeepSeek reports missing reasoning_content on an assistant message
                if (not reasoning_backfilled
                        and "reasoning_content" in error_lower
                        and isinstance(req_payload.get("messages"), list)):
                    patched_messages = []
                    changed = False
                    for msg in req_payload["messages"]:
                        m = dict(msg)
                        if m.get("role") == "assistant" and "reasoning_content" not in m:
                            m["reasoning_content"] = ""
                            changed = True
                        patched_messages.append(m)
                    if changed:
                        print(f"[AI Agent API] Backfilling missing reasoning_content after HTTP {status} and retrying")
                        fallback_payload = dict(payload)
                        fallback_payload["messages"] = patched_messages
                        return self._request_completion(
                            fallback_payload, tools_for_recovery=tools_for_recovery,
                            retry_count=retry_count, max_retries=max_retries,
                            allow_thinking=allow_thinking,
                            reasoning_backfilled=True,
                        )
                # 2. Downgrade specific named function tool_choice -> "required"
                if isinstance(req_payload.get("tool_choice"), dict):
                    print(f"[AI Agent API] Provider rejected specific tool_choice (HTTP {status}), retrying with tool_choice=required")
                    fallback_payload = dict(payload)
                    fallback_payload["tool_choice"] = "required"
                    if is_deepseek_endpoint(self.base_url):
                        fallback_payload.pop("reasoning_effort", None)
                        fallback_payload["thinking"] = {"type": "disabled"}
                    return self._request_completion(
                        fallback_payload, tools_for_recovery=tools_for_recovery,
                        retry_count=retry_count, max_retries=max_retries,
                        allow_thinking=False if is_deepseek_endpoint(self.base_url) else allow_thinking,
                        reasoning_backfilled=reasoning_backfilled,
                    )
                # 3. Downgrade tool_choice="required" -> "auto"
                if req_payload.get("tool_choice") == "required":
                    print(f"[AI Agent API] Provider rejected forced tool calling (HTTP {status}), retrying with tool_choice=auto")
                    fallback_payload = dict(payload)
                    fallback_payload["tool_choice"] = "auto"
                    return self._request_completion(
                        fallback_payload, tools_for_recovery=tools_for_recovery,
                        retry_count=retry_count, max_retries=max_retries,
                        allow_thinking=allow_thinking,
                        reasoning_backfilled=reasoning_backfilled,
                    )
                # 4. Disable Thinking Mode if active thinking / reasoning_effort is rejected
                thinking_cfg = req_payload.get("thinking")
                thinking_enabled = isinstance(thinking_cfg, dict) and thinking_cfg.get("type") == "enabled"
                if allow_thinking and (thinking_enabled or "reasoning_effort" in req_payload):
                    print(f"[AI Agent API] Provider rejected thinking config (HTTP {status}), retrying with thinking disabled")
                    fallback_payload = dict(payload)
                    fallback_payload.pop("reasoning_effort", None)
                    if is_deepseek_endpoint(self.base_url):
                        fallback_payload["thinking"] = {"type": "disabled"}
                    else:
                        fallback_payload.pop("thinking", None)
                    return self._request_completion(
                        fallback_payload, tools_for_recovery=tools_for_recovery,
                        retry_count=retry_count, max_retries=max_retries,
                        allow_thinking=False,
                        reasoning_backfilled=reasoning_backfilled,
                    )
                # 5. Strip response_format if rejected
                if "response_format" in req_payload:
                    print(f"[AI Agent API] Provider rejected response_format (HTTP {status}), retrying without response_format")
                    fallback_payload = dict(payload)
                    fallback_payload.pop("response_format", None)
                    return self._request_completion(
                        fallback_payload, tools_for_recovery=tools_for_recovery,
                        retry_count=retry_count, max_retries=max_retries,
                        allow_thinking=allow_thinking,
                        reasoning_backfilled=reasoning_backfilled,
                    )
                # 6. Strip explicit thinking object completely if an endpoint does not recognize it
                if "thinking" in req_payload:
                    print(f"[AI Agent API] Provider rejected thinking parameter (HTTP {status}), retrying without thinking")
                    fallback_payload = dict(payload)
                    fallback_payload.pop("thinking", None)
                    fallback_payload.pop("reasoning_effort", None)
                    return self._request_completion(
                        fallback_payload, tools_for_recovery=tools_for_recovery,
                        retry_count=retry_count, max_retries=max_retries,
                        allow_thinking=False,
                        reasoning_backfilled=reasoning_backfilled,
                    )

            # Retry DeepSeek transient rate-limit / server errors (429, 500, 502, 503, 504)
            if status in _TRANSIENT_HTTP_CODES and retry_count < max_retries:
                wait_time = _retry_delay(retry_count, e.response, base_multiplier=2)
                print(f"[AI Agent API] HTTP {status}, retrying in {wait_time:.1f}s... (attempt {retry_count + 1}/{max_retries})")
                time.sleep(wait_time)
                return self._request_completion(
                    payload, tools_for_recovery=tools_for_recovery,
                    retry_count=retry_count + 1, max_retries=max_retries,
                    allow_thinking=allow_thinking,
                    reasoning_backfilled=reasoning_backfilled,
                )

            detail = _extract_error_detail(error_text)
            if status == 401:
                cleaned_error = (
                    "DeepSeek API authentication failed. Please check your DeepSeek API key "
                    "in Settings -> AI Agent."
                )
            elif status == 402:
                cleaned_error = (
                    "DeepSeek account has insufficient balance. Please top up your balance "
                    "at platform.deepseek.com."
                )
            elif status == 429:
                cleaned_error = "DeepSeek API rate limit reached. Please wait a moment and try again."
            elif not detail:
                cleaned_error = (
                    "DeepSeek API service is temporarily unavailable. Please try again shortly."
                )
            else:
                cleaned_error = detail

            self.last_error = f"HTTP Error {status}: {cleaned_error}"
            return ChatResponse(content="", error=self.last_error), []
        except Exception as e:
            self.last_error = f"Unexpected error: {str(e)}"
            return ChatResponse(content="", error=self.last_error), []

    @staticmethod
    def _default_reasoning_effort() -> str:
        """Default DeepSeek V4 thinking effort (env overridable via AI_REASONING_EFFORT)."""
        raw = str(os.environ.get("AI_REASONING_EFFORT") or DEFAULT_REASONING_EFFORT).strip().lower()
        normalized = normalize_reasoning_effort(raw) if raw in _VALID_REASONING_EFFORTS else None
        return normalized or DEFAULT_REASONING_EFFORT

    @staticmethod
    def _request_timeout() -> int:
        """HTTP timeout in seconds (higher default accommodates deep DeepSeek thinking)."""
        try:
            val = int(str(os.environ.get("AI_REQUEST_TIMEOUT") or DEFAULT_REQUEST_TIMEOUT).strip())
            return max(15, min(val, 300))
        except (TypeError, ValueError):
            return DEFAULT_REQUEST_TIMEOUT

    def _apply_deepseek_thinking(self, payload: Dict[str, Any], effort: Optional[str]) -> bool:
        """Configure official DeepSeek V4 Thinking Mode on ``payload``.

        Per ``api-docs.deepseek.com``:
        - Thinking Mode is controlled via ``thinking: {"type": "enabled" | "disabled"}``
          and ``reasoning_effort: "none" | "low" | "high" | "max"``.
        - Forced ``tool_choice`` (``"required"`` or a named function) is NOT supported
          while Thinking Mode is active (triggers HTTP 400), so thinking is explicitly
          disabled whenever ``tool_choice`` forces a tool call.
        - ``temperature``, ``top_p``, ``presence_penalty``, and ``frequency_penalty`` are
          omitted in Thinking Mode so DeepSeek's optimal thinking defaults apply cleanly.

        Returns True when Thinking Mode is enabled on the payload, False otherwise.
        """
        if not is_deepseek_endpoint(self.base_url):
            return False

        tool_choice = payload.get("tool_choice")
        forced_tool_choice = tool_choice == "required" or isinstance(tool_choice, dict)
        normalized = normalize_reasoning_effort(effort)

        if forced_tool_choice or not normalized or normalized == "none":
            payload["thinking"] = {"type": "disabled"}
            payload.pop("reasoning_effort", None)
            return False

        payload["thinking"] = {"type": "enabled"}
        payload["reasoning_effort"] = normalized
        # DeepSeek Thinking Mode ignores/disallows sampling & penalty knobs.
        payload.pop("temperature", None)
        payload.pop("top_p", None)
        payload.pop("presence_penalty", None)
        payload.pop("frequency_penalty", None)
        return True

    def complete_stateless(
        self,
        messages: List[Dict[str, Any]],
        temperature: float = 0.2,
        max_tokens: int = 2048,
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
        }
        if response_format is not None:
            payload["response_format"] = response_format
        if tools:
            payload["tools"] = tools
            if force_tool_call:
                single_name = (
                    tools[0].get("function", {}).get("name")
                    if len(tools) == 1 and isinstance(tools[0], dict)
                    else None
                )
                if single_name:
                    payload["tool_choice"] = {
                        "type": "function",
                        "function": {"name": single_name},
                    }
                else:
                    payload["tool_choice"] = "required"
            else:
                payload["tool_choice"] = "auto"

        self._apply_deepseek_thinking(payload, reasoning_effort)
        chat_response, _ = self._request_completion(
            payload, tools_for_recovery=tools, max_retries=max_retries,
        )
        return chat_response

    def chat(
        self,
        message: Optional[str] = None,
        temperature: float = 0.7,
        max_tokens: int = 8192,
        stream: bool = False,
        tools_override: Optional[List[Dict]] = None,
        force_tool_call: bool = False,
        retry_count: int = 0,
        max_retries: int = 3,
        reasoning_effort: Optional[str] = None,
    ) -> ChatResponse:
        """Send a chat completion request to DeepSeek Official Platform (or AI_BASE_URL).

        Args:
            message: Optional user message to add before sending
            temperature: Sampling temperature (applied when Thinking Mode is disabled)
            max_tokens: Maximum tokens to generate (includes thinking tokens on DeepSeek)
            stream: Whether to stream the response
            tools_override: Optional list of tools to use instead of all registered tools
            force_tool_call: When True and tools are provided, sends tool_choice="required"
                (automatically disabling Thinking Mode on DeepSeek per API rules) so the
                model must call a live database tool
            retry_count: Current retry attempt (for internal use)
            max_retries: Maximum number of retries on transient failure
            reasoning_effort: DeepSeek V4 reasoning effort ('none', 'low', 'high', 'max';
                defaults to AI_REASONING_EFFORT or 'high')

        Returns:
            ChatResponse object containing the AI's response
        """
        if not self.api_key:
            # Let the request go out so upstream auth failure surfaces cleanly and
            # offline unit tests that mock requests.post keep working.
            print("[AI Agent] WARNING: DeepSeek API key not configured; "
                  "request will likely fail authentication.")

        if message:
            self.add_user_message(message)

        tools_to_send = tools_override if tools_override is not None else self.tools
        payload: Dict[str, Any] = {
            "model": self.model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": stream,
        }
        if tools_to_send:
            payload["tools"] = tools_to_send
            payload["tool_choice"] = "required" if force_tool_call else "auto"
            print(f"[AI Agent API] Sending {len(tools_to_send)} tools with request (tool_choice={payload['tool_choice']})")

        effective_effort = (
            reasoning_effort if reasoning_effort is not None else self._default_reasoning_effort()
        )
        thinking_active = self._apply_deepseek_thinking(payload, effective_effort)
        # Per DeepSeek docs: pass back assistant reasoning_content when tools + thinking are active.
        payload["messages"] = self._build_messages_payload(
            include_reasoning=bool(tools_to_send and thinking_active)
        )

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
                reasoning_content=chat_response.reasoning_content,
            )
        return chat_response

    def execute_tool_calls(self, tool_calls: List[ToolCall]) -> List[Dict]:
        """Execute the tool calls and return results."""
        results = []
        executable = list(self.tool_functions)
        parameters = schema_parameters(self.tools)

        for tc in tool_calls:
            guarded = guard_tool_call(
                tc.function_name,
                tc.arguments,
                executable,
                parameters,
                getattr(tc, "parse_error", None),
            )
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
                policy_error = delivery_tool_policy_error(
                    guarded.name, guarded.arguments, self.request_context
                )
                if policy_error:
                    raise PermissionError(policy_error)
                func = self.tool_functions[guarded.name]
                result = func(**guarded.arguments)
                results.append({
                    "tool_call_id": tc.id,
                    "function_name": tc.function_name,
                    "result": result,
                    "error": None,
                })
                self.add_tool_result(tc.id, json.dumps(result, default=str) if result else "")
            except Exception as e:
                results.append({
                    "tool_call_id": tc.id,
                    "function_name": tc.function_name,
                    "result": None,
                    "error": str(e),
                })
                self.add_tool_result(tc.id, json.dumps({"error": str(e)}))

        return results

    def clear_history(self):
        """Clear conversation history except system prompt."""
        system_messages = [m for m in self.conversation_history if m.role == "system"]
        self.conversation_history = system_messages

    def get_conversation_summary(self) -> str:
        """Get a summary of the conversation."""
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
    """Get or create the singleton AI agent instance."""
    global _agent_instance, _db_get_setting
    if db_get_setting:
        _db_get_setting = db_get_setting
    if _agent_instance is None:
        _agent_instance = AIAgent(db_get_setting=_db_get_setting)
    return _agent_instance


def reset_agent():
    """Reset the singleton agent instance."""
    global _agent_instance
    _agent_instance = None
