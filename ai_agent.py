"""
AI Agent Module for POS System
Handles communication with OpenRouter (Free Models Router `openrouter/free` by default;
override with the AI_MODEL and AI_BASE_URL environment variables)
"""

import os
import json
import requests
from typing import List, Dict, Any, Optional, Callable
from dataclasses import dataclass, field

from ai_tool_guard import guard_tool_call, schema_parameters


OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_MODEL = "openrouter/free"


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
            "\nSKU and product_number are optional branch-scoped product identifiers, distinct from the physical barcode and from each other. "
            "Use get_product_details(sku=...) or get_product_details(product_number=...) for exact case-insensitive lookup; never substitute a "
            "similar SKU/product_number or retry a missing SKU/product_number as unrelated name tokens. Resolve branch/product "
            "ambiguity before writes. Each is unique only within a branch. Omit sku or product_number to preserve it "
            "on edits, or pass a blank string to clear it; maximum trimmed length is 100."
        )
        self.conversation_history.insert(0, Message(role="system", content=prompt + sku_guidance))
        
    def add_user_message(self, content: str):
        """Add a user message to the conversation"""
        self.conversation_history.append(Message(role="user", content=content))
        
    def add_assistant_message(self, content: str, tool_calls: Optional[List[Dict]] = None):
        """Add an assistant message to the conversation"""
        self.conversation_history.append(Message(
            role="assistant", 
            content=content,
            tool_calls=tool_calls
        ))
        
    def add_tool_result(self, tool_call_id: str, content: str):
        """Add a tool result message to the conversation"""
        self.conversation_history.append(Message(
            role="tool",
            content=content,
            tool_call_id=tool_call_id
        ))
        
    def _build_messages_payload(self) -> List[Dict]:
        """Build the messages payload for the API request"""
        payload = []
        for msg in self.conversation_history:
            message_dict = {"role": msg.role, "content": msg.content}
            if msg.tool_calls:
                message_dict["tool_calls"] = msg.tool_calls
            if msg.tool_call_id:
                message_dict["tool_call_id"] = msg.tool_call_id
            payload.append(message_dict)
        return payload
        
    def chat(self, message: Optional[str] = None, temperature: float = 0.7, 
             max_tokens: int = 2048, stream: bool = False, 
             tools_override: Optional[List[Dict]] = None,
             force_tool_call: bool = False,
             retry_count: int = 0, max_retries: int = 3) -> ChatResponse:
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
            
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
            "X-Title": "Parrot POS - Loli",
        }
        
        payload = {
            "model": self.model,
            "messages": self._build_messages_payload(),
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": stream,
            "top_p": 1
        }
        
        # Add tools if registered (use override if provided)
        tools_to_send = tools_override if tools_override is not None else self.tools
        if tools_to_send:
            payload["tools"] = tools_to_send
            # "auto" lets the model answer conversationally without calling a tool;
            # "required" forces a real tool call so replies come from live data.
            payload["tool_choice"] = "required" if force_tool_call else "auto"
            print(f"[AI Agent API] Sending {len(tools_to_send)} tools with request (tool_choice={payload['tool_choice']})")
            
        try:
            response = requests.post(
                f"{self.base_url}/chat/completions",
                headers=headers,
                json=payload,
                timeout=60
            )
            response.raise_for_status()
            data = response.json()
            
            # Check for API errors
            if "error" in data:
                err_obj = data["error"]
                err_msg = err_obj.get("message", "Unknown error") if isinstance(err_obj, dict) else str(err_obj)
                return ChatResponse(
                    content="",
                    error=f"API Error: {err_msg}"
                )
                
            # Parse the response
            choice = data.get("choices", [{}])[0]
            message_data = choice.get("message", {})
            content = message_data.get("content", "")
            finish_reason = choice.get("finish_reason", "")
            
            # Debug: log the response structure
            print(f"[AI Agent API] Finish reason: {finish_reason}")
            print(f"[AI Agent API] Message keys: {list(message_data.keys())}")
            
            # Parse tool calls
            tool_calls = []
            raw_tool_calls = message_data.get("tool_calls", [])
            print(f"[AI Agent API] Raw tool calls count: {len(raw_tool_calls)}")
            
            for tc in raw_tool_calls:
                if tc.get("type") == "function":
                    func = tc.get("function", {})
                    raw_arguments = func.get("arguments", "{}")
                    parse_error = None
                    try:
                        args = json.loads(raw_arguments)
                    except (TypeError, ValueError) as exc:
                        # Keep the failure on the call so the guard can reject it
                        # with a correction instead of running with {} silently.
                        args = {}
                        parse_error = str(exc)
                        print(f"[AI Agent API] Unparseable arguments for "
                              f"{func.get('name', '')}: {exc}")
                        
                    tool_calls.append(ToolCall(
                        id=tc.get("id", ""),
                        function_name=func.get("name", ""),
                        arguments=args,
                        parse_error=parse_error,
                    ))
                    
            # Add assistant message to history
            self.add_assistant_message(content, raw_tool_calls if raw_tool_calls else None)
            
            return ChatResponse(
                content=content,
                tool_calls=tool_calls,
                finish_reason=finish_reason,
                usage=data.get("usage", {})
            )
            
        except requests.exceptions.Timeout:
            if retry_count < max_retries:
                import time
                wait_time = (2 ** retry_count) + 1  # Exponential backoff: 1, 3, 7 seconds
                print(f"[AI Agent API] Timeout, retrying in {wait_time}s... (attempt {retry_count + 1}/{max_retries})")
                time.sleep(wait_time)
                return self.chat(message=None, temperature=temperature, max_tokens=max_tokens, 
                               stream=stream, tools_override=tools_override,
                               force_tool_call=force_tool_call,
                               retry_count=retry_count + 1, max_retries=max_retries)
            return ChatResponse(content="", error="Request timed out. Please try again.")
        except requests.exceptions.ConnectionError:
            if retry_count < max_retries:
                import time
                wait_time = (2 ** retry_count) + 1
                print(f"[AI Agent API] Connection error, retrying in {wait_time}s... (attempt {retry_count + 1}/{max_retries})")
                time.sleep(wait_time)
                return self.chat(message=None, temperature=temperature, max_tokens=max_tokens,
                               stream=stream, tools_override=tools_override,
                               force_tool_call=force_tool_call,
                               retry_count=retry_count + 1, max_retries=max_retries)
            return ChatResponse(content="", error="Connection error. Please check your internet connection.")
        except requests.exceptions.HTTPError as e:
            error_text = e.response.text if hasattr(e.response, 'text') else str(e)
            # Some compatible providers reject "required" tool_choice; retry once
            # with "auto" so forced-tool requests never break chat.
            if e.response.status_code == 400 and force_tool_call:
                print("[AI Agent API] Provider rejected forced tool calling, retrying with tool_choice=auto")
                return self.chat(message=None, temperature=temperature, max_tokens=max_tokens,
                               stream=stream, tools_override=tools_override,
                               force_tool_call=False, retry_count=retry_count, max_retries=max_retries)
            # Retry transient upstream gateway / rate-limit errors
            if e.response.status_code in (429, 502, 503, 504):
                if retry_count < max_retries:
                    import time
                    wait_time = (2 ** retry_count) * 2 + 1  # Backoff: 3, 7, 15 seconds
                    print(f"[AI Agent API] HTTP {e.response.status_code}, retrying in {wait_time}s... (attempt {retry_count + 1}/{max_retries})")
                    time.sleep(wait_time)
                    return self.chat(message=None, temperature=temperature, max_tokens=max_tokens,
                                   stream=stream, tools_override=tools_override,
                                   force_tool_call=force_tool_call,
                                   retry_count=retry_count + 1, max_retries=max_retries)
            cleaned_error = error_text.strip()
            if cleaned_error.lower().startswith(("<!doctype", "<html")):
                cleaned_error = "AI provider service is temporarily unavailable. Please try again shortly."
            return ChatResponse(content="", error=f"HTTP Error {e.response.status_code}: {cleaned_error}")
        except Exception as e:
            return ChatResponse(content="", error=f"Unexpected error: {str(e)}")
            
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
                self.add_tool_result(tc.id, json.dumps(result) if result else "")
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
            if msg.role == "system":
                summary.append("System: [System Prompt]")
            elif msg.role == "user":
                summary.append(f"User: {msg.content[:100]}...")
            elif msg.role == "assistant":
                summary.append(f"AI: {msg.content[:100]}...")
            elif msg.role == "tool":
                summary.append(f"Tool Result: {msg.content[:100]}...")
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
