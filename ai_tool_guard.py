"""Deterministic guards for model-produced tool calls.

The model only learns tool names from the schemas and prompt text we send it,
so nothing stops it from inventing a plausible API (for example
``get_sales_forecast``) or from filling arguments that no tool accepts. Both
failures used to end the turn with a raw error string, or worse, with a
plausible-sounding answer the database never produced.

This module validates a tool call against the functions that are actually
executable for the current turn *before* any database code runs. A rejection is
phrased as an instruction the model can act on in one bounded retry: the real
tool names, a close-match suggestion, and the exact reason the call failed.
"""

from __future__ import annotations

import difflib
import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterable, Mapping, Optional, Sequence, Tuple

# Keep rejection text small enough to travel inside a tool-result message.
MAX_LISTED_TOOLS = 25


def delivery_tool_policy_error(name, arguments, context):
    """Delivery-only policy; model arguments cannot grant identity or approval."""
    from ai_tools import TOOL_METADATA, trusted_tool_context
    meta = TOOL_METADATA.get(name, {})
    if meta.get('category') != 'deliveries':
        return None
    scope = trusted_tool_context(context)
    if scope.get('role') not in ('manager', 'boss') or not scope.get('user_id'):
        return 'Manager or boss access required'
    if scope.get('branch_id') is None:
        return 'An active branch is required'
    if name == 'delete_delivery_record' and arguments.get('confirm') is True:
        return 'Explicit approval required: preview deletion with confirm=false and a reason, then obtain a later user confirmation.'
    return None

# Currency words, percent signs and symbols a model copies from a tool result
# along with an amount ("5,350,000 MMK", "10%"). They are stripped before a
# numeric string is accepted for a number parameter.
_CURRENCY_NOISE = ('mmk', 'usd', 'thb', 'kyat', 'ks', '$', '\u20ac', '\u00a3', '\u00a5', '%')

# Identifier/text fields where LLMs frequently pass a bare JSON integer
# (e.g. barcode: 885123456, phone: 9591234567, sku: 1001).
_INT_TO_STR_FIELDS = frozenset({
    'barcode', 'sku', 'product_number', 'product_code', 'code', 'phone',
    'po_number', 'delivery_number', 'transaction_id', 'supplier_reference',
    'query', 'search', 'reference', 'tracking_code', 'payee', 'branch_name',
})

# Harmless parameter-name synonyms models frequently produce. Mapped ONLY when
# the synonym is absent from the tool's declared properties AND the canonical
# target IS declared and not already provided.
_PARAM_ALIASES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ('product_code', ('product_number',)),
    ('product_number', ('product_code',)),
    ('qty', ('quantity',)),
    ('selling_price', ('price',)),
    ('buying_price', ('cost',)),
    ('cost_price', ('cost',)),
    ('moq', ('reorder_point',)),
    ('min_stock', ('reorder_point',)),
    ('coupon_code', ('code',)),
    ('search_query', ('query', 'search')),
    ('branch', ('branch_name',)),
    ('branch_code', ('branch_name',)),
    ('store_name', ('branch_name',)),
    ('location', ('branch_name',)),
)


def coerce_number(value: Any) -> Optional[Any]:
    """Return an int/float for a clean numeric string, else None.

    Models copy amounts straight out of tool results, so ``"5350000"``,
    ``"5,350,000"`` and ``"5,350,000 MMK"`` all mean the same number and are
    accepted for a parameter the schema declares as numeric. Only a clean
    numeric literal is converted: text containing arithmetic
    (``"5300000 + 50000"``) is left alone so the caller's bounded repair can fix
    it instead of this guard guessing a value.
    """
    if isinstance(value, bool) or not isinstance(value, str):
        return None
    text = value.strip().lower()
    if not text:
        return None
    for noise in _CURRENCY_NOISE:
        text = text.replace(noise, '')
    text = text.replace(',', '').replace('_', '').replace(' ', '')
    if not text:
        return None
    try:
        number = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite():
        return None
    return int(number) if number == number.to_integral_value() else float(number)


def _describe_received(value: Any) -> str:
    """Short human description of a rejected argument value."""
    if isinstance(value, str):
        text = value.strip()
        if len(text) > 40:
            text = text[:37] + "..."
        return f" (received the text '{text}')"
    if value is None:
        return " (received null)"
    if isinstance(value, bool):
        return f" (received {'true' if value else 'false'})"
    return f" (received {type(value).__name__})"


@dataclass(frozen=True)
class GuardedToolCall:
    """One validated tool call: cleaned arguments, or a model-facing error."""

    name: str
    arguments: Dict[str, Any]
    error: Optional[str] = None
    dropped_arguments: Tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.error is None


def schema_parameters(
    schemas: Optional[Iterable[Mapping[str, Any]]]
) -> Dict[str, Dict[str, Any]]:
    """Map tool name -> JSON parameter schema from OpenAI-style tool schemas."""
    parameters: Dict[str, Dict[str, Any]] = {}
    for schema in schemas or ():
        if not isinstance(schema, Mapping):
            continue
        function = schema.get("function")
        if not isinstance(function, Mapping):
            function = schema
        name = function.get("name")
        if not isinstance(name, str) or not name:
            continue
        params = function.get("parameters")
        parameters[name] = dict(params) if isinstance(params, Mapping) else {}
    return parameters


def tool_names_from_schemas(
    schemas: Optional[Iterable[Mapping[str, Any]]]
) -> frozenset:
    """Names of the tools that were offered to the model for this turn."""
    return frozenset(schema_parameters(schemas))


def suggest_tool_name(name: str, available: Iterable[str]) -> str:
    """Return the closest registered tool name, or an empty string."""
    matches = difflib.get_close_matches(str(name or ""), list(available), n=1, cutoff=0.6)
    return matches[0] if matches else ""


def _tool_list(available: Sequence[str]) -> str:
    ordered = sorted(name for name in available if name)
    if not ordered:
        return "none"
    shown = ordered[:MAX_LISTED_TOOLS]
    suffix = ", ..." if len(ordered) > len(shown) else ""
    return ", ".join(shown) + suffix


def _validate_value(value: Any, spec: Mapping[str, Any], path: str) -> tuple:
    """Validate and clean one value against the JSON schema subset tools use."""
    kind = spec.get('type')
    types = kind if isinstance(kind, list) else [kind]
    if isinstance(value, str) and ('number' in types or 'integer' in types):
        coerced = coerce_number(value)
        if coerced is not None and ('number' in types or isinstance(coerced, int)):
            value = coerced
    # Accept whole-number JSON floats (e.g. 10.0) when an integer is expected.
    if isinstance(value, float) and 'integer' in types and 'number' not in types and value.is_integer():
        value = int(value)
    # Accept bare integers for known identifier/code string fields (e.g. barcode: 885001).
    leaf = path.rsplit('.', 1)[-1].split('[', 1)[0]
    if type(value) is int and 'string' in types and leaf in _INT_TO_STR_FIELDS:
        value = str(value)
    # Trim and case-normalize string enums before checking membership.
    if isinstance(value, str) and 'enum' in spec and value not in spec['enum']:
        stripped = value.strip()
        lowered = stripped.lower()
        for option in spec['enum']:
            if isinstance(option, str) and option.lower() == lowered:
                value = option
                break
    matches = {
        'integer': type(value) is int,
        'number': type(value) in (int, float),
        'boolean': type(value) is bool,
        'string': isinstance(value, str),
        'object': isinstance(value, Mapping),
        'array': isinstance(value, list),
        'null': value is None,
    }
    if kind and not any(matches.get(item, True) for item in types):
        return None, f"{path} must have JSON type {kind}{_describe_received(value)}"
    if 'enum' in spec and value not in spec['enum']:
        return None, f"{path} must be one of {spec['enum']}"
    if type(value) in (int, float):
        if 'minimum' in spec and value < spec['minimum']:
            return None, f"{path} must be at least {spec['minimum']}"
        if 'maximum' in spec and value > spec['maximum']:
            return None, f"{path} must be at most {spec['maximum']}"

    if isinstance(value, Mapping):
        properties = spec.get('properties')
        additional = spec.get('additionalProperties')
        if isinstance(properties, Mapping):
            allowed = set(properties)
            required_set = set(spec.get('required', ()))
            # Strip null values on optional nested fields (common with LLMs).
            raw_map = {k: v for k, v in value.items() if not (v is None and k in allowed and k not in required_set)}
            missing = [key for key in spec.get('required', ())
                       if key not in raw_map or raw_map[key] is None
                       or (isinstance(raw_map[key], str) and not raw_map[key].strip())]
            if missing:
                return None, f"{path} is missing required field(s): {', '.join(missing)}"
            unknown = sorted(str(key) for key in raw_map if key not in allowed)
            if unknown and additional is not True and not isinstance(additional, Mapping):
                return None, (f"{path} has undocumented field(s): {', '.join(unknown)}. "
                              f"Allowed fields: {', '.join(sorted(allowed)) or 'none'}")
            cleaned = {}
            for key, item in raw_map.items():
                if key in properties:
                    result, error = _validate_value(item, properties[key], f"{path}.{key}")
                elif isinstance(additional, Mapping):
                    result, error = _validate_value(item, additional, f"{path}.{key}")
                else:
                    result, error = item, None
                if error:
                    return None, error
                cleaned[key] = result
            return cleaned, None
        if isinstance(additional, Mapping):
            cleaned = {}
            for key, item in value.items():
                result, error = _validate_value(item, additional, f"{path}.{key}")
                if error:
                    return None, error
                cleaned[key] = result
            return cleaned, None
        return dict(value), None

    if isinstance(value, list):
        if 'minItems' in spec and len(value) < spec['minItems']:
            return None, f"{path} must contain at least {spec['minItems']} item(s)"
        if 'maxItems' in spec and len(value) > spec['maxItems']:
            return None, f"{path} must contain at most {spec['maxItems']} item(s)"
        item_spec = spec.get('items')
        if isinstance(item_spec, Mapping):
            cleaned = []
            for index, item in enumerate(value):
                result, error = _validate_value(item, item_spec, f"{path}[{index}]")
                if error:
                    return None, error
                cleaned.append(result)
            return cleaned, None
    return value, None


def guard_tool_call(
    name: Any,
    arguments: Any,
    available: Iterable[str],
    parameters: Optional[Mapping[str, Mapping[str, Any]]] = None,
    parse_error: Optional[str] = None,
) -> GuardedToolCall:
    """Validate one tool call against the executable tool names.

    * An unknown tool name is rejected with the real catalog and a close-match
      suggestion, never executed.
    * Unknown arguments are rejected, never silently removed: removing a scope
      parameter could turn an all-time request into a default 30-day query.
    * Required arguments, JSON types, enums and declared numeric bounds are
      checked before either executor can invoke the database tool.
    """
    names = [str(item) for item in available or () if item]
    if not isinstance(name, str) or not name.strip():
        return GuardedToolCall("", {}, (
            "The tool call had no name, so nothing was executed. Call one of the "
            f"registered tools: {_tool_list(names)}."))
    name = name.strip()
    if name not in names:
        suggestion = suggest_tool_name(name, names)
        hint = f" Did you mean '{suggestion}'?" if suggestion else ""
        return GuardedToolCall(name, {}, (
            f"Unknown tool '{name}'.{hint} This POS system has no such API, so the "
            f"call was not executed. Registered tools: {_tool_list(names)}. Call one "
            "of them with its documented arguments, or answer in plain text without "
            "a tool call."))

    if parse_error:
        return GuardedToolCall(name, {}, (
            f"Arguments for '{name}' were not valid JSON ({parse_error}), so the call "
            f"was not executed. Call '{name}' again with a JSON object that matches its "
            "documented parameters."))

    if arguments is None:
        arguments = {}
    if isinstance(arguments, (str, bytes, bytearray)):
        try:
            arguments = json.loads(arguments or "{}")
        except (TypeError, ValueError):
            return GuardedToolCall(name, {}, (
                f"Arguments for '{name}' were not valid JSON. Call '{name}' again "
                "with a JSON object that matches its parameters."))
    if not isinstance(arguments, Mapping):
        return GuardedToolCall(name, {}, (
            f"Arguments for '{name}' must be a JSON object, received "
            f"{type(arguments).__name__}."))

    cleaned = dict(arguments)
    dropped: Tuple[str, ...] = ()
    schema = (parameters or {}).get(name)
    if isinstance(schema, Mapping):
        properties = schema.get("properties")
        if isinstance(properties, Mapping):
            allowed = set(properties)
            required_set = set(schema.get('required', ()))
            # Normalize well-known harmless parameter synonyms so management
            # commands don't fail on minor naming differences (e.g. qty -> quantity).
            for alias, targets in _PARAM_ALIASES:
                if alias in cleaned and alias not in allowed:
                    for target in targets:
                        if target in allowed and target not in cleaned:
                            cleaned[target] = cleaned.pop(alias)
                            break
            # Drop optional null values LLMs frequently emit for omitted params.
            for key in list(cleaned):
                if cleaned[key] is None and key in allowed and key not in required_set:
                    cleaned.pop(key, None)
            dropped = tuple(sorted(str(key) for key in cleaned if key not in allowed))
            if dropped:
                return GuardedToolCall(name, {}, (
                    f"Undocumented arguments for '{name}': {', '.join(dropped)}. "
                    f"Allowed arguments: {', '.join(sorted(allowed)) or 'none'}. "
                    "Nothing was executed; retry with documented arguments."))
            missing = [key for key in schema.get('required', ())
                       if key not in cleaned or cleaned[key] is None
                       or (isinstance(cleaned[key], str) and not cleaned[key].strip())]
            if missing:
                return GuardedToolCall(name, {}, (
                    f"Missing required arguments for '{name}': {', '.join(missing)}. "
                    "Nothing was executed."))
            for key, value in cleaned.items():
                cleaned_value, error = _validate_value(value, properties[key], key)
                if error:
                    return GuardedToolCall(name, {}, (
                        f"Invalid argument '{key}' for '{name}': {error}. "
                        "Nothing was executed; retry with documented arguments."))
                cleaned[key] = cleaned_value
    return GuardedToolCall(name, cleaned, None, dropped)
