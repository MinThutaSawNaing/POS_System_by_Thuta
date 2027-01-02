"""
AI Tools Module for POS System
Defines all tools the AI Agent can use for inventory and procurement tasks

================================================================================
EXTENSIBILITY PATTERN ("trainable" backbone)
================================================================================
Every tool is registered exactly once in TOOL_METADATA. Adding a future
feature requires exactly TWO changes:

    1. Add ONE entry to TOOL_METADATA below (name, description, parameters,
       category, mutates, description_one_line, result_size_hint).
    2. Add ONE method with the same name on the AITools class.

There is no permission/approval layer: every registered tool is executable by
the agent for any account allowed to use the AI assistant. The ``mutates`` flag
is descriptive only (it tells the planner and the UI which steps write data).
Access to the AI assistant itself is restricted at the HTTP boundary
(``/api/agent/*`` is manager/boss only); see ``app.py``.

TOOL_SCHEMAS (the legacy format consumed by agent callers/tests) is DERIVED
from TOOL_METADATA, so old imports keep working unchanged. Read-only callers
get write tools filtered out automatically via the ``mutates`` flag
(see ``get_all_tools``).

Safety rails every WRITE tool (mutates=True) must follow:
    - Validate ALL inputs (types, ranges, referenced ids exist within the
      tool's policy: shared procurement/warehouse or branch-local sales data).
    - Return {"success": True, ...} or {"error": "..."} dicts.
    - Include audit-trail info: entity id + changed fields.
    - Serialize money as plain 2-decimal STRINGS (e.g. "12.34") using
      money_plain(); never return raw floats for money in NEW tools.
"""

import hashlib
import json
import re
import uuid
from contextlib import nullcontext
from datetime import datetime, timedelta
from typing import Dict, List, Any, Optional, Tuple
from decimal import Decimal, ROUND_HALF_UP

import pytz
from sqlalchemy import and_, or_, text
from sqlalchemy.exc import IntegrityError, OperationalError

from accounting import AccountingError

MONEY_QUANT = Decimal('0.01')

# Delivery stages mirror app.py's DELIVERY_STAGE_FLOW keys (app.py cannot be
# imported here without the Flask app context, so the valid set is mirrored).
DELIVERY_STAGES = {'to_deliver', 'packaged', 'delivering', 'delivered', 'cancelled'}
DELIVERY_STAGE_FLOW = {
    'to_deliver': ['packaged', 'cancelled'],
    'packaged': ['delivering', 'cancelled'],
    'delivering': ['delivered', 'cancelled'],
    'delivered': [],
    'cancelled': []
}

def money_dec(value):
    """Convert a value to a finite Decimal, defaulting to 0 for None/NaN/inf/unparseable input."""
    if value is None:
        return Decimal('0')
    text = str(value).replace(',', '').strip()
    try:
        result = Decimal(text)
    except (TypeError, ValueError, ArithmeticError):
        # Payloads sometimes carry the currency label ("2400000.00 MMK") or a
        # symbol ("$1,234.50"); keep the digits so the amount still survives.
        digits = ''.join(ch for ch in text if ch.isdigit() or ch in '.-')
        try:
            result = Decimal(digits) if digits not in ('', '.', '-', '-.') else Decimal('0')
        except (TypeError, ValueError, ArithmeticError):
            return Decimal('0')
    if not result.is_finite():
        return Decimal('0')
    return result

def money_str(value):
    """Format a money value as a quantized 2-decimal string (e.g. '1,234.50')."""
    return f"{money_dec(value).quantize(MONEY_QUANT):,.2f}"

def money_plain(value):
    """Format a money value as a plain 2-decimal string WITHOUT thousands separators (e.g. '1234.50').

    Used by NEW tools so downstream consumers can parse amounts numerically."""
    return f"{money_dec(value).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)}"


# Currency labels mirror app.py's CURRENCY_OPTIONS (the settings UI writes the
# same codes). Duplicated rather than imported: app.py builds the Flask app on
# import, so this module must not depend on it.
CURRENCY_LABELS = {
    'USD': '$',
    'MMK': 'MMK',
    'THB': 'THB',
}
PREFIXED_CURRENCY_LABELS = {'$', '€', '£', '¥'}


def currency_label(currency_code=None):
    """Display label for a store currency code ('$' for USD, 'MMK' for MMK)."""
    if not currency_code:
        return CURRENCY_LABELS['USD']
    code = str(currency_code).strip().upper()
    return CURRENCY_LABELS.get(code, code) or CURRENCY_LABELS['USD']


ZERO_DECIMAL_CURRENCIES = {'MMK', 'THB'}


def money_display(value, currency_code=None):
    """Money exactly as the POS shows it: '$1,234.50', '1,234 MMK', or '1,234.50 MMK'.

    Assistant answers used to hardcode '$' for every store, so a Myanmar shop
    was told its prices were in USD.
    """
    quantized = money_dec(value).quantize(MONEY_QUANT)
    label = currency_label(currency_code)
    code = str(currency_code or '').strip().upper()
    if (code in ZERO_DECIMAL_CURRENCIES or label in ZERO_DECIMAL_CURRENCIES) and quantized == quantized.to_integral_value():
        amount = f"{int(quantized):,}"
    else:
        amount = f"{quantized:,.2f}"
    return f"{label}{amount}" if label in PREFIXED_CURRENCY_LABELS else f"{amount} {label}"


# Words that carry no product identity in a search ("how many devices do we
# have" must not be sent to the database as a name filter).
PRODUCT_SEARCH_STOP_WORDS = {
    'the', 'a', 'an', 'of', 'in', 'on', 'at', 'for', 'to', 'with', 'from',
    'our', 'my', 'we', 'us', 'you', 'your', 'all', 'any', 'and', 'or', 'is',
    'are', 'was', 'were', 'do', 'does', 'did', 'have', 'has', 'had', 'how',
    'many', 'much', 'what', 'which', 'that', 'this', 'these', 'those',
    'product', 'products', 'item', 'items', 'device', 'devices', 'model',
    'models', 'stock', 'stocks', 'inventory', 'price', 'prices', 'selling',
    'sell', 'list', 'show', 'give', 'me', 'there', 'left', 'total', 'count',
}


def product_search_terms(query, min_length=2, limit=4):
    """Meaningful words from a product query, longest first.

    "how many IOS devices did we have" -> ['ios'] (filler words are dropped),
    "iphone 18 pro" -> ['iphone', '18', 'pro'].
    """
    words = []
    seen = set()
    for raw in str(query or '').lower().replace('-', ' ').replace('/', ' ').split():
        word = ''.join(ch for ch in raw if ch.isalnum())
        if len(word) < int(min_length) or word in PRODUCT_SEARCH_STOP_WORDS or word in seen:
            continue
        seen.add(word)
        words.append(word)
    words.sort(key=len, reverse=True)
    return words[:limit]

def round_money(value):
    """Quantize a money value to 2 decimals with ROUND_HALF_UP."""
    return money_dec(value).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

# Tool schema definitions for the AI (parameter schemas only; enriched into
# TOOL_METADATA right below -- do not add metadata fields here).
_BASE_TOOL_PARAMETER_SCHEMAS: Dict[str, Dict] = {
    "get_inventory_status": {
        "name": "get_inventory_status",
        "description": "Get the current inventory status for all products or a specific product. Returns stock levels, reorder points, and stock status.",
        "parameters": {
            "type": "object",
            "properties": {
                "product_id": {
                    "type": "integer",
                    "description": "Optional product ID to get status for a specific product. If not provided, returns all products."
                },
                "category": {
                    "type": "string",
                    "description": "Optional category filter to get products in a specific category."
                },
                "low_stock_only": {
                    "type": "boolean",
                    "description": "If true, only returns products with stock at or below reorder point."
                }
            }
        }
    },
    "get_low_stock_items": {
        "name": "get_low_stock_items",
        "description": "Get a list of all products that are low on stock (at or below reorder point) or out of stock. Includes suggested reorder quantities.",
        "parameters": {
            "type": "object",
            "properties": {}
        }
    },
    "search_products": {
        "name": "search_products",
        "description": "Search products in the active branch by exact case-insensitive SKU or product code first, then name, barcode or category. SKU and product code are distinct from barcode. Returns SKU, product code, stock level, price, cost and status for every matching product.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Exact SKU or product code (case insensitive, e.g. BP000001), product name, barcode or category. SKU and product code fragments are not searched."
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10}
            },
            "required": ["query"]
        }
    },
    "get_supplier_list": {
        "name": "get_supplier_list",
        "description": "Get a list of all suppliers with their details including contact info, ratings, and performance metrics.",
        "parameters": {
            "type": "object",
            "properties": {
                "active_only": {
                    "type": "boolean",
                    "description": "If true, only returns active suppliers."
                },
                "category": {
                    "type": "string",
                    "description": "Optional category filter for suppliers."
                }
            }
        }
    },
    "get_supplier_categories": {
        "name": "get_supplier_categories",
        "description": "Shared supplier category choices from every branch. Use category_id when names are ambiguous; category management remains branch-local.",
        "parameters": {"type": "object", "properties": {}}
    },
    "get_purchase_order_products": {
        "name": "get_purchase_order_products",
        "description": "Find shared purchase-order product choices across branches by exact case-insensitive SKU or product code first, then name. Same SKU or product code in multiple branches returns all choices with branch IDs; resolve ambiguity and use explicit product IDs for PO items. Normal product tools remain branch-local.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "Optional exact SKU, product code, or product name filter."},
            "limit": {"type": "integer", "description": "Maximum choices (1-100)."}}}
    },
    "get_supplier_details": {
        "name": "get_supplier_details",
        "description": "Get detailed information about a specific supplier including their price agreements and order history.",
        "parameters": {
            "type": "object",
            "properties": {
                "supplier_id": {
                    "type": "integer",
                    "description": "The ID of the supplier to get details for."
                }
            },
            "required": ["supplier_id"]
        }
    },
    "get_purchase_orders": {
        "name": "get_purchase_orders",
        "description": "Get a list of purchase orders with optional filtering by status, supplier, or date range.",
        "parameters": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "description": "Filter by status: draft, pending, approved, partially_received, received, cancelled"
                },
                "supplier_id": {
                    "type": "integer",
                    "description": "Filter by supplier ID."
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of orders to return. Default is 50."
                }
            }
        }
    },
    "create_purchase_order": {
        "name": "create_purchase_order",
        "description": "Create a shared purchase order using supplier and product IDs from any branch. Automatically calculates totals and generates PO number.",
        "parameters": {
            "type": "object",
            "properties": {
                "supplier_id": {
                    "type": "integer",
                    "description": "The ID of the supplier to order from."
                },
                "items": {
                    "type": "array",
                    "description": "List of items to order. Each item should have product_id, quantity, and optionally unit_cost.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "product_id": {"type": "integer"},
                            "quantity": {"type": "integer"},
                            "unit_cost": {"type": "number"}
                        },
                        "required": ["product_id", "quantity"]
                    }
                },
                "expected_delivery_date": {
                    "type": "string",
                    "description": "Expected delivery date in YYYY-MM-DD format."
                },
                "notes": {
                    "type": "string",
                    "description": "Optional notes for the purchase order."
                }
            },
            "required": ["supplier_id", "items"]
        }
    },
    "update_purchase_order": {
        "name": "update_purchase_order",
        "description": "Edit a shared purchase order's notes, delivery date, supplier or complete item list. After any receiving, only notes and delivery date may change. Cancelled PO lines cannot change. Never changes stock or received quantities.",
        "parameters": {
            "type": "object",
            "properties": {
                "po_id": {"type": "integer", "minimum": 1},
                "supplier_id": {"type": "integer", "minimum": 1},
                "notes": {"type": "string", "description": "Use an empty string to clear notes."},
                "expected_delivery_date": {"type": "string", "description": "YYYY-MM-DD, or an empty string to clear."},
                "items": {
                    "type": "array", "minItems": 1,
                    "description": "Complete replacement list, not a delta. Look up existing lines before editing.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "product_id": {"type": "integer", "minimum": 1},
                            "quantity": {"type": "integer", "minimum": 1},
                            "unit_cost": {"type": "number", "minimum": 0}
                        },
                        "required": ["product_id", "quantity", "unit_cost"],
                        "additionalProperties": False
                    }
                }
            },
            "required": ["po_id"]
        }
    },
    "delete_purchase_order": {
        "name": "delete_purchase_order",
        "description": "Permanently delete a shared PO history record and its lines. Does NOT reverse warehouse stock or payments. First call without confirm, explain the consequence, then set confirm=true only after the user explicitly agrees.",
        "parameters": {
            "type": "object",
            "properties": {
                "po_id": {"type": "integer", "minimum": 1},
                "confirm": {"type": "boolean", "description": "True only after explicit user confirmation of history-only deletion."}
            },
            "required": ["po_id"]
        }
    },
    "delete_sale_history": {
        "name": "delete_sale_history",
        "description": "Permanently delete a sale history record in the active branch. Does NOT restore stock or refund money; changes sales reports. Refuses linked financial workflows. First call without confirm, explain the consequence, then set confirm=true only after explicit user agreement.",
        "parameters": {
            "type": "object",
            "properties": {
                "transaction_id": {"type": "string", "description": "Exact sale transaction identifier; do not guess."},
                "confirm": {"type": "boolean", "description": "True only after explicit user confirmation of history-only deletion."}
            },
            "required": ["transaction_id"]
        }
    },
    "approve_purchase_order": {
        "name": "approve_purchase_order",
        "description": "Approve a pending purchase order. Changes status from 'pending' to 'approved'.",
        "parameters": {
            "type": "object",
            "properties": {
                "po_id": {
                    "type": "integer",
                    "description": "The ID of the purchase order to approve."
                }
            },
            "required": ["po_id"]
        }
    },
    "cancel_purchase_order": {
        "name": "cancel_purchase_order",
        "description": "Cancel a purchase order. Can only cancel orders in draft, pending, or approved status.",
        "parameters": {
            "type": "object",
            "properties": {
                "po_id": {
                    "type": "integer",
                    "description": "The ID of the purchase order to cancel."
                },
                "reason": {
                    "type": "string",
                    "description": "Reason for cancellation."
                }
            },
            "required": ["po_id", "reason"]
        }
    },
    "get_warehouse_inventory": {
        "name": "get_warehouse_inventory",
        "description": "Get the current warehouse inventory status. Shows products received but not yet transferred to main stock.",
        "parameters": {
            "type": "object",
            "properties": {
                "product_id": {
                    "type": "integer",
                    "description": "Optional product ID to filter by specific product."
                }
            }
        }
    },
    "create_warehouse_transfer": {
        "name": "create_warehouse_transfer",
        "description": "Transfer shared warehouse stock to a branch (defaults to the active branch). Source product IDs may belong to any branch; destination identity uses catalog ID or physical barcode, never name.",
        "parameters": {
            "type": "object",
            "properties": {
                "product_id": {
                    "type": "integer",
                    "description": "The ID of the product to transfer."
                },
                "quantity": {
                    "type": "integer",
                    "description": "The quantity to transfer from warehouse to main stock."
                },
                "notes": {
                    "type": "string",
                    "description": "Optional notes for the transfer."
                },
                "target_branch_id": {
                    "type": "integer",
                    "description": "Optional active destination branch ID; defaults to the trusted active branch."
                },
                "idempotency_key": {
                    "type": "string",
                    "description": "Required stable request key. Reuse it only to retry this exact transfer."
                }
            },
            "required": ["product_id", "quantity", "idempotency_key"]
        }
    },
    "get_sales_trends": {
        "name": "get_sales_trends",
        "description": "Rank identifiable active-branch best-selling products by gross units sold. Missing/deleted product sales are preserved separately in unknown_product_sales, never ranked or counted as a product. Use all_time=true for all-time/lifetime best sellers; otherwise defaults to the last 30 days. Revenue is gross line revenue before returns and tax.",
        "parameters": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "minimum": 1, "maximum": 3650, "default": 30,
                    "description": "Rolling days to analyze; ignored when all_time=true. Default 30."
                },
                "product_id": {
                    "type": "integer",
                    "description": "Optional product ID to get trends for a specific product."
                },
                "top_n": {
                    "type": "integer",
                    "minimum": 1, "maximum": 100, "default": 10,
                    "description": "Return top N best selling products. Default is 10."
                },
                "all_time": {"type": "boolean", "default": False,
                             "description": "Set true for all recorded sales in the active branch; overrides days."}
            }
        }
    },
    "get_product_details": {
        "name": "get_product_details",
        "description": "Get detailed information about a specific product including stock, pricing, and supplier information.",
        "parameters": {
            "type": "object",
            "properties": {
                "product_id": {
                    "type": "integer",
                    "description": "The ID of the product."
                },
                "barcode": {
                    "type": "string",
                    "description": "Alternative: the barcode of the product."
                },
                "sku": {"type": "string", "description": "Exact SKU (branch-local, case-insensitive)."},
                "product_code": {"type": "string", "description": "Exact product code (e.g. BP000001)."},
                "product_number": {"type": "string", "description": "Alias for product_code."}
            }
        }
    },
    "suggest_reorder_quantities": {
        "name": "suggest_reorder_quantities",
        "description": "Analyze inventory and sales trends to suggest optimal reorder quantities for low stock items.",
        "parameters": {
            "type": "object",
            "properties": {}
        }
    },
    "get_supplier_price_for_product": {
        "name": "get_supplier_price_for_product",
        "description": "Get the agreed price for a product from a specific supplier, if a price agreement exists.",
        "parameters": {
            "type": "object",
            "properties": {
                "product_id": {
                    "type": "integer",
                    "description": "The ID of the product."
                },
                "supplier_id": {
                    "type": "integer",
                    "description": "The ID of the supplier."
                }
            },
            "required": ["product_id", "supplier_id"]
        }
    },
    "get_current_branch_context": {
        "name": "get_current_branch_context",
        "description": "Get the active POS branch that scopes all assistant results.",
        "parameters": {"type": "object", "properties": {}}
    },
    "get_category_summary": {
        "name": "get_category_summary",
        "description": "List categories and their active-branch product and supplier counts.",
        "parameters": {"type": "object", "properties": {"active_only": {"type": "boolean", "description": "Only active categories when true."}}}
    },
    "get_promotion_summary": {
        "name": "get_promotion_summary",
        "description": "List active-branch promotions, optionally filtered to active, upcoming, or expired status.",
        "parameters": {"type": "object", "properties": {"status": {"type": "string", "description": "Optional: active, upcoming, expired, or all."}, "limit": {"type": "integer", "description": "Maximum results, 1 to 100."}}}
    },
    "get_customer_summary": {
        "name": "get_customer_summary",
        "description": "Find active-branch customers and their outstanding debt balances.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string", "description": "Optional customer name, phone, or email search."}, "limit": {"type": "integer", "description": "Maximum results, 1 to 100."}}}
    },
    "get_debt_summary": {
        "name": "get_debt_summary",
        "description": "Summarize active-branch customer debts, overdue balances, and aging status.",
        "parameters": {"type": "object", "properties": {"status": {"type": "string", "description": "Optional: pending, partial, overdue, paid, or all."}, "limit": {"type": "integer", "description": "Maximum debt records, 1 to 100."}}}
    },
    "get_delivery_summary": {
        "name": "get_delivery_summary",
        "description": "Summarize active-branch deliveries by stage and show open delivery work.",
        "parameters": {"type": "object", "properties": {"stage": {"type": "string", "description": "Optional delivery stage filter."}, "priority": {"type": "string", "description": "Optional priority filter."}, "limit": {"type": "integer", "description": "Maximum results, 1 to 100."}}}
    },
    "get_return_exchange_summary": {
        "name": "get_return_exchange_summary",
        "description": "List recent active-branch returns and exchanges with refund and collection totals.",
        "parameters": {"type": "object", "properties": {"mode": {"type": "string", "description": "Optional: return or exchange."}, "limit": {"type": "integer", "description": "Maximum results, 1 to 100."}}}
    },
    "get_warehouse_transfer_history": {
        "name": "get_warehouse_transfer_history",
        "description": "List recent warehouse-to-stock transfers with WT- refs, batch IDs, and historical snapshots.",
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Max rows (default 20)."},
                "branch_id": {"type": "integer", "minimum": 1, "description": "Destination branch ID."},
                "query": {"type": "string", "description": "Search WT- ref, batch, product, SKU, or code."},
                "days": {"type": "integer", "minimum": 1, "maximum": 365, "description": "Rolling UTC days."}
            },
            "required": []
        }
    },
    "get_sales_summary": {
        "name": "get_sales_summary",
        "description": "Summarize active-branch sales totals, transaction count, payment methods, and recent sales for a period.",
        "parameters": {"type": "object", "properties": {"days": {"type": "integer", "minimum": 1, "maximum": 365, "default": 30, "description": "Days to summarize; ignored when all_time=true."}, "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Maximum recent sales; does not limit totals."}, "all_time": {"type": "boolean", "default": False, "description": "True summarizes all recorded active-branch sales; overrides days."}}}
    },
    "upsert_product": {
        "name": "upsert_product",
        "description": "Create a product or update an existing product's price, cost, tax rate, stock, category, and reorder settings. Requires manager role.",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Product name (required)."},
                "price": {"type": "number", "description": "Selling price, >= 0 (required)."},
                "cost": {"type": "number", "description": "Unit cost, >= 0. Optional."},
                "tax_rate": {"type": "number", "description": "Tax rate percent between 0 and 100. Default 0."},
                "stock": {"type": "integer", "description": "Optional stock level, >= 0. Omission preserves stock on update and defaults to 0 on create."},
                "category": {"type": "string", "description": "Optional category name."},
                "reorder_point": {"type": "integer", "description": "Reorder point, >= 0. Default 10."},
                "reorder_quantity": {"type": "integer", "description": "Reorder quantity, >= 0. Default 50."},
                "barcode": {"type": "string", "description": "Optional barcode."},
                "sku": {"type": "string", "description": "Optional branch-unique SKU (max 100 chars; blank clears; omit keeps)."},
                "product_code": {"type": "string", "description": "Optional branch-unique product code (e.g. BP000001, max 100 chars; blank clears; omit keeps)."},
                "product_number": {"type": "string", "description": "Alias for product_code."},
                "product_id": {"type": "integer", "description": "Provide to update an existing product instead of creating one."}
            },
            "required": ["name", "price"]
        }
    },
    "adjust_product_stock": {
        "name": "adjust_product_stock",
        "description": "Apply a signed stock delta (positive or negative) to a product with a mandatory reason. Resulting stock must stay >= 0. Requires manager role.",
        "parameters": {
            "type": "object",
            "properties": {
                "product_id": {"type": "integer", "description": "The product to adjust."},
                "delta": {"type": "integer", "description": "Signed quantity change; must not be zero."},
                "reason": {"type": "string", "description": "Mandatory audit reason for the adjustment."}
            },
            "required": ["product_id", "delta", "reason"]
        }
    },
    "create_promotion": {
        "name": "create_promotion",
        "description": "Create a percent or fixed-amount discount promotion for a product over a date range. Requires manager role.",
        "parameters": {
            "type": "object",
            "properties": {
                "product_id": {"type": "integer", "description": "The product to promote."},
                "discount_type": {"type": "string", "description": "'percent' or 'fixed'."},
                "discount_value": {"type": "number", "description": "Percent (0 < v <= 100) for 'percent', positive amount for 'fixed'."},
                "start_date": {"type": "string", "description": "Start date YYYY-MM-DD."},
                "end_date": {"type": "string", "description": "End date YYYY-MM-DD, must be on or after start_date."}
            },
            "required": ["product_id", "discount_type", "discount_value", "start_date", "end_date"]
        }
    },
    "get_email_delivery_status": {
        "name": "get_email_delivery_status",
        "description": "Check whether report email delivery is configured (Resend SMTP), which reports can be sent, and which recipient choices exist.",
        "parameters": {"type": "object", "properties": {}}
    },
    "email_report": {
        "name": "email_report",
        "description": "Email a report right now as an Excel and/or PDF attachment. The file is generated from live data for the active branch.",
        "parameters": {
            "type": "object",
            "properties": {
                "report": {"type": "string", "enum": ["low_stock", "inventory", "sales_summary"],
                           "description": "Which report to send."},
                "recipient": {"type": "string", "enum": ["me", "managers", "boss", "staff", "everyone", "custom"],
                              "description": "'me' sends to the requester. Other choices need a manager role. Default 'me'."},
                "custom_recipients": {"type": "array", "items": {"type": "string"},
                                      "description": "Email addresses, only when recipient is 'custom'."},
                "delivery_format": {"type": "string", "enum": ["xlsx", "pdf", "both"],
                                    "description": "Attachment format. Default 'xlsx'."},
                "note": {"type": "string", "description": "Optional short message shown above the report in the email."},
                "params": {"type": "object", "description": "Report options, for example {\"days\": 7} for sales_summary."},
                "notify_when_empty": {"type": "boolean",
                                      "description": "Send anyway when the report has zero rows. Default true."}
            },
            "required": ["report"]
        }
    },
    "schedule_report": {
        "name": "schedule_report",
        "description": "Schedule a report email to be sent every day or every week at a chosen local time (store timezone Asia/Yangon).",
        "parameters": {
            "type": "object",
            "properties": {
                "report": {"type": "string", "enum": ["low_stock", "inventory", "sales_summary"],
                           "description": "Which report to send."},
                "send_time": {"type": "string", "description": "24-hour local time, for example '09:00'. Default 09:00."},
                "frequency": {"type": "string", "enum": ["daily", "weekly"], "description": "How often. Default daily."},
                "weekday": {"type": "string", "enum": ["monday", "tuesday", "wednesday", "thursday",
                                                       "friday", "saturday", "sunday"],
                            "description": "Required when frequency is weekly."},
                "recipient": {"type": "string", "enum": ["me", "managers", "boss", "staff", "everyone", "custom"],
                              "description": "'me' sends to the requester. Other choices need a manager role."},
                "custom_recipients": {"type": "array", "items": {"type": "string"},
                                      "description": "Email addresses, only when recipient is 'custom'."},
                "delivery_format": {"type": "string", "enum": ["xlsx", "pdf", "both"],
                                    "description": "Attachment format. Default 'xlsx'."},
                "note": {"type": "string", "description": "Optional short message shown above the report."},
                "params": {"type": "object", "description": "Report options, for example {\"days\": 7}."},
                "notify_when_empty": {"type": "boolean",
                                      "description": "Send anyway when the report has zero rows. Default true."}
            },
            "required": ["report"]
        }
    },
    "list_scheduled_reports": {
        "name": "list_scheduled_reports",
        "description": "List scheduled report emails with their schedule, next run time and last delivery status.",
        "parameters": {
            "type": "object",
            "properties": {
                "include_disabled": {"type": "boolean",
                                     "description": "Include cancelled/disabled schedules. Default false."}
            }
        }
    },
    "update_scheduled_report": {
        "name": "update_scheduled_report",
        "description": "Change an existing scheduled report: time, frequency, weekday, format, recipient, report or note.",
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer", "description": "The scheduled report id."},
                "send_time": {"type": "string", "description": "New 24-hour local time, for example '08:30'."},
                "frequency": {"type": "string", "enum": ["daily", "weekly"]},
                "weekday": {"type": "string", "enum": ["monday", "tuesday", "wednesday", "thursday",
                                                      "friday", "saturday", "sunday"]},
                "recipient": {"type": "string", "enum": ["me", "managers", "boss", "staff", "everyone", "custom"]},
                "custom_recipients": {"type": "array", "items": {"type": "string"}},
                "delivery_format": {"type": "string", "enum": ["xlsx", "pdf", "both"]},
                "report": {"type": "string", "enum": ["low_stock", "inventory", "sales_summary"]},
                "note": {"type": "string"},
                "notify_when_empty": {"type": "boolean"},
                "enabled": {"type": "boolean", "description": "Pause or resume the schedule."}
            },
            "required": ["task_id"]
        }
    },
    "cancel_scheduled_report": {
        "name": "cancel_scheduled_report",
        "description": "Stop a scheduled report email so it never sends again.",
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer", "description": "The scheduled report id."},
                "reason": {"type": "string", "description": "Optional reason for the audit trail."}
            },
            "required": ["task_id"]
        }
    },
    "send_test_email": {
        "name": "send_test_email",
        "description": "Send a one-off test email to an address so a manager can confirm delivery works before scheduling reports.",
        "parameters": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "The email address to send the test to."},
                "note": {"type": "string", "description": "Optional short line added to the test message."}
            },
            "required": ["to"]
        }
    },
    "update_product": {
        "name": "update_product",
        "description": "Rename or partially edit one existing product: name, barcode, SKU, product code, category, price, cost, tax rate or reorder settings. Only the fields you pass change; stock is untouched (use adjust_product_stock). Use get_product_details or search_products first to find product_id.",
        "parameters": {
            "type": "object",
            "properties": {
                "product_id": {"type": "integer", "description": "The product to edit (find it with search_products)."},
                "name": {"type": "string", "description": "New product name, for a rename."},
                "barcode": {"type": "string", "description": "New barcode value."},
                "sku": {"type": "string", "description": "New branch-unique SKU (max 100 chars; blank clears; omit keeps)."},
                "product_code": {"type": "string", "description": "New branch-unique product code (e.g. BP000001, max 100 chars; blank clears; omit keeps)."},
                "product_number": {"type": "string", "description": "Alias for product_code."},
                "category": {"type": "string", "description": "Category name to move the product into."},
                "price": {"type": "number", "description": "New selling price, >= 0."},
                "cost": {"type": "number", "description": "New unit cost, >= 0."},
                "tax_rate": {"type": "number", "description": "Tax rate percent between 0 and 100."},
                "reorder_point": {"type": "integer", "description": "New reorder point, >= 0."},
                "reorder_quantity": {"type": "integer", "description": "New reorder quantity, >= 0."},
                "reorder_enabled": {"type": "boolean", "description": "Turn low-stock tracking on or off."}
            },
            "required": ["product_id"]
        }
    },
    "register_customer": {
        "name": "register_customer",
        "description": "Register a new customer in the active branch with optional phone, email, and address.",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Customer name (required)."},
                "phone": {"type": "string", "description": "Optional phone number."},
                "email": {"type": "string", "description": "Optional email address."},
                "address": {"type": "string", "description": "Optional address."}
            },
            "required": ["name"]
        }
    },
    "record_debt_payment": {
        "name": "record_debt_payment",
        "description": "Record a payment against an active-branch customer debt. Uses exact decimal math; rejects amounts <= 0 or exceeding balance; marks debt paid at zero balance. Reuse the same idempotency key and payload after an uncertain result.",
        "parameters": {
            "type": "object",
            "properties": {
                "debt_id": {"type": "integer", "description": "The debt record to pay."},
                "amount": {"type": "number", "description": "Payment amount, > 0 and <= remaining balance."},
                "notes": {"type": "string", "description": "Optional payment notes, at most 500 characters."},
                "idempotency_key": {"type": "string", "description": "Optional 1–128 character request key. Reuse it only with the same debt, amount and notes; active-ledger retries replay without a second collection."}
            },
            "required": ["debt_id", "amount"]
        }
    },
    "update_delivery_stage": {
        "name": "update_delivery_stage",
        "description": "Move a delivery to its next valid stage: to_deliver -> packaged -> delivering -> delivered, with cancelled allowed until delivered.",
        "parameters": {
            "type": "object",
            "properties": {
                "delivery_id": {"type": "integer", "description": "The delivery to update."},
                "stage": {"type": "string", "description": "One of: to_deliver, packaged, delivering, delivered, cancelled."}
            },
            "required": ["delivery_id", "stage"]
        }
    },
    # --- additional write tools ---
    "create_supplier": {
        "name": "create_supplier",
        "description": "Create a shared supplier with optional contact details and a category from any branch. Refuses duplicate supplier names across branches.",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Supplier name (required, unique in the shared directory)."},
                "contact_person": {"type": "string", "description": "Optional contact person name."},
                "phone": {"type": "string", "description": "Optional phone number."},
                "email": {"type": "string", "description": "Optional email address."},
                "address": {"type": "string", "description": "Optional address."},
                "category": {"type": "string", "description": "Optional category name from any branch; ambiguous names require category_id."},
                "category_id": {"type": "integer", "description": "Explicit supplier category ID from any branch; use to disambiguate names."}
            },
            "required": ["name"]
        }
    },
    "update_supplier": {
        "name": "update_supplier",
        "description": "Partially update an existing shared supplier; only provided fields are changed.",
        "parameters": {
            "type": "object",
            "properties": {
                "supplier_id": {"type": "integer", "description": "The supplier to update."},
                "contact_person": {"type": "string", "description": "New contact person name."},
                "phone": {"type": "string", "description": "New phone number."},
                "email": {"type": "string", "description": "New email address."},
                "address": {"type": "string", "description": "New address."},
                "category": {"type": "string", "description": "New category name from any branch; ambiguous names require category_id. Empty string clears category."},
                "category_id": {"type": "integer", "description": "Explicit supplier category ID from any branch; use to disambiguate names."},
                "active": {"type": "boolean", "description": "Set the supplier active/inactive (is_active)."}
            },
            "required": ["supplier_id"]
        }
    },
    "update_customer": {
        "name": "update_customer",
        "description": "Partially update an existing customer in the active branch; only provided fields are changed.",
        "parameters": {
            "type": "object",
            "properties": {
                "customer_id": {"type": "integer", "description": "The customer to update."},
                "name": {"type": "string", "description": "New customer name."},
                "phone": {"type": "string", "description": "New phone number."},
                "email": {"type": "string", "description": "New email address."},
                "address": {"type": "string", "description": "New address."}
            },
            "required": ["customer_id"]
        }
    },
    "create_category": {
        "name": "create_category",
        "description": "Create a new product/supplier category in the active branch. Refuses duplicate category names. Pass parent to create a subcategory under an existing category (nesting can be any depth).",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Category name (required, unique per branch)."},
                "description": {"type": "string", "description": "Optional description."},
                "color": {"type": "string", "description": "Optional hex color for UI display (e.g. '#6c757d')."},
                "sort_order": {"type": "integer", "description": "Optional sort order for UI listing."},
                "parent": {"type": "string", "description": "Optional name of an existing category; creates this category as its subcategory (nesting can be any depth)."}
            },
            "required": ["name"]
        }
    },
    "delete_product": {
        "name": "delete_product",
        "description": "Permanently delete a product from the active branch. Sales and return/exchange history are always kept (those lines are only unlinked). A product that is still used in other tabs (warehouse stock or transfers, promotions, purchase order lines, supplier price agreements) is only removed with cascade=true, which deletes those records too.",
        "parameters": {
            "type": "object",
            "properties": {
                "product_id": {"type": "integer", "description": "The product to delete."},
                "confirm": {
                    "type": "boolean",
                    "description": "Set true only after the user explicitly confirmed deleting a product that has sales history. The sale records are kept."
                },
                "cascade": {
                    "type": "boolean",
                    "description": "Set true only after the user agreed to remove the product everywhere: also deletes its warehouse stock/transfers, promotions, purchase order lines and supplier price agreements."
                }
            },
            "required": ["product_id"]
        }
    },
    "delete_supplier": {
        "name": "delete_supplier",
        "description": "Permanently delete an unused shared supplier. Refuses if purchase orders, communications or price agreements reference it.",
        "parameters": {
            "type": "object",
            "properties": {
                "supplier_id": {"type": "integer", "description": "The supplier to delete."}
            },
            "required": ["supplier_id"]
        }
    },
    "delete_customer": {
        "name": "delete_customer",
        "description": "Permanently delete a customer from the active branch. Refuses if the customer still has debt with a positive balance.",
        "parameters": {
            "type": "object",
            "properties": {
                "customer_id": {"type": "integer", "description": "The customer to delete."}
            },
            "required": ["customer_id"]
        }
    },
    "update_product_price": {
        "name": "update_product_price",
        "description": "Update a product's selling price with exact decimal math and an optional audit reason.",
        "parameters": {
            "type": "object",
            "properties": {
                "product_id": {"type": "integer", "description": "The product to reprice."},
                "price": {"type": "number", "description": "New price, must be >= 0."},
                "reason": {"type": "string", "description": "Optional reason for the price change (audit trail)."}
            },
            "required": ["product_id", "price"]
        }
    },
    "write_off_debt": {
        "name": "write_off_debt",
        "description": "Write off a customer debt: zero the balance, mark it written-off, and append a timestamped audit note. Requires a mandatory reason.",
        "parameters": {
            "type": "object",
            "properties": {
                "debt_id": {"type": "integer", "description": "The debt to write off."},
                "reason": {"type": "string", "description": "Mandatory non-empty reason for the write-off."}
            },
            "required": ["debt_id", "reason"]
        }
    },
    "receive_purchase_order": {
        "name": "receive_purchase_order",
        "description": "Record received quantities against a purchase order. Goods go to warehouse stock; defaults to receiving everything still outstanding.",
        "parameters": {
            "type": "object",
            "properties": {
                "po_id": {"type": "integer", "description": "The purchase order to receive."},
                "idempotency_key": {
                    "type": "string",
                    "description": "Required stable request key. Reuse it only to retry this exact receipt."
                },
                "items": {
                    "type": "array",
                    "description": "Optional per-line received quantities. Omit to receive all remaining quantities.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "purchase_order_item_id": {"type": "integer", "description": "The PO line item."},
                            "received_qty": {"type": "integer", "description": "Quantity received on this line."}
                        },
                        "required": ["purchase_order_item_id", "received_qty"]
                    }
                }
            },
            "required": ["po_id", "idempotency_key"]
        }
    },
    "process_return_exchange": {
        "name": "process_return_exchange",
        "description": "Process a return (refund) or exchange against an original sale transaction. Returned items restock automatically; exchanges create an adjustment sale.",
        "parameters": {
            "type": "object",
            "properties": {
                "original_transaction_id": {"type": "string", "description": "Transaction ID of the original sale."},
                "return_items": {
                    "type": "array",
                    "description": "Items being returned from the original sale.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "sale_item_id": {"type": "integer", "description": "SaleItem id within the original sale."},
                            "quantity": {"type": "integer", "description": "Quantity being returned."}
                        },
                        "required": ["sale_item_id", "quantity"]
                    }
                },
                "exchange_items": {
                    "type": "array",
                    "description": "Optional replacement items leaving stock in exchange.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "product_id": {"type": "integer", "description": "Replacement product."},
                            "quantity": {"type": "integer", "description": "Quantity given to the customer."},
                            "price": {"type": "number", "description": "Optional unit price; defaults to the product's current price."}
                        },
                        "required": ["product_id", "quantity"]
                    }
                },
                "settlement_method": {"type": "string", "enum": ["cash", "credit_card", "debit_card", "mobile_payment"], "description": "How the difference settles. Default cash."},
                "notes": {"type": "string", "description": "Optional notes recorded on the workflow."},
                "idempotency_key": {"type": "string", "description": "Retry-safe operation key. Reuse the same key only when retrying this exact request."},
                "legacy_costs": {"type": "object", "description": "Reviewed recovery unit costs for pre-accounting sale items, keyed by original sale item ID. Required only when the ledger requests legacy cost review.", "additionalProperties": {"type": "string"}}
            },
            "required": ["original_transaction_id", "return_items"]
        }
    },
    "update_category": {
        "name": "update_category",
        "description": "Rename or edit a category in the active branch; propagates a renamed legacy category name to products and suppliers. Pass parent to nest the category under another category; moves that would loop are refused.",
        "parameters": {
            "type": "object",
            "properties": {
                "category_id": {"type": "integer", "description": "The category to update."},
                "name": {"type": "string", "description": "New unique category name."},
                "description": {"type": "string", "description": "Optional description."},
                "color": {"type": "string", "description": "Optional display color."},
                "sort_order": {"type": "integer", "description": "Optional display sort order."},
                "parent": {"type": "string", "description": "Optional name of an existing category that becomes this category's parent; refused when it would create a loop."}
            },
            "required": ["category_id", "name"]
        }
    },
    "delete_category": {
        "name": "delete_category",
        "description": "Delete a category. Refuses while any product or supplier still uses it.",
        "parameters": {
            "type": "object",
            "properties": {
                "category_id": {"type": "integer", "description": "The category to delete."}
            },
            "required": ["category_id"]
        }
    },
    "update_promotion": {
        "name": "update_promotion",
        "description": "Update a promotion's start/end dates, discount type, or discount value.",
        "parameters": {
            "type": "object",
            "properties": {
                "promo_id": {"type": "integer", "description": "The promotion to update."},
                "start_date": {"type": "string", "description": "ISO datetime when the promotion starts."},
                "end_date": {"type": "string", "description": "ISO datetime when the promotion ends (must be after start)."},
                "discount_type": {"type": "string", "description": "'percent' or 'fixed'."},
                "discount_value": {"type": "number", "description": "Discount amount."}
            },
            "required": ["promo_id"]
        }
    },
    "cancel_promotion": {
        "name": "cancel_promotion",
        "description": "Cancel (permanently delete) a promotion.",
        "parameters": {
            "type": "object",
            "properties": {
                "promo_id": {"type": "integer", "description": "The promotion to cancel."}
            },
            "required": ["promo_id"]
        }
    },
    "create_delivery": {
        "name": "create_delivery",
        "description": "Create a delivery record for an existing sale with recipient, address, and optional courier details.",
        "parameters": {
            "type": "object",
            "properties": {
                "sale_transaction_id": {"type": "string", "description": "Transaction ID of the sale to deliver."},
                "recipient_name": {"type": "string", "description": "Who receives the delivery."},
                "recipient_phone": {"type": "string", "description": "Recipient phone."},
                "delivery_address": {"type": "string", "description": "Delivery address."},
                "customer_id": {"type": "integer", "description": "Optional customer link."},
                "priority": {"type": "string", "description": "low, normal, high, or urgent."},
                "township": {"type": "string", "description": "Optional township."},
                "instructions": {"type": "string", "description": "Optional delivery instructions."},
                "courier_name": {"type": "string", "description": "Optional courier name."},
                "courier_phone": {"type": "string", "description": "Optional courier phone."},
                "tracking_code": {"type": "string", "description": "Optional tracking code."},
                "delivery_fee": {"type": "number", "description": "Optional delivery fee."},
                "scheduled_at": {"type": "string", "description": "Optional ISO datetime schedule."},
                "payment_status": {
                    "type": "string",
                    "enum": ["cash_on_delivery", "paid"],
                    "description": "cash_on_delivery when the driver collects at the door; paid when the bill is already settled. Defaults to cash_on_delivery."
                }
            },
            "required": ["sale_transaction_id", "recipient_name", "recipient_phone", "delivery_address"]
        }
    },
    "get_branch_list": {
        "name": "get_branch_list",
        "description": "List all branches with active/default status.",
        "parameters": {"type": "object", "properties": {}}
    },
    "get_cross_branch_overview": {
        "name": "get_cross_branch_overview",
        "description": "Compare all POS branches side-by-side in one call: product counts, total stock units, low/out-of-stock counts, inventory retail value, sales count & revenue for the period, customer counts, outstanding debt totals, and open shifts, plus company-wide totals.",
        "parameters": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 3650,
                    "default": 30,
                    "description": "Rolling days for sales metrics (default 30; ignored when all_time=true)."
                },
                "all_time": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, compute all-time sales totals per branch instead of rolling days."
                },
                "include_inactive": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include deactivated branches when true (default false)."
                }
            },
            "required": []
        }
    },
    "create_branch": {
        "name": "create_branch",
        "description": "Create a new branch with a unique code.",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Branch name."},
                "code": {"type": "string", "description": "Unique branch code."},
                "address": {"type": "string", "description": "Optional address."},
                "phone": {"type": "string", "description": "Optional phone."},
                "email": {"type": "string", "description": "Optional email."}
            },
            "required": ["name", "code"]
        }
    },
    "update_branch": {
        "name": "update_branch",
        "description": "Update a branch's name, code, contact details, or active status.",
        "parameters": {
            "type": "object",
            "properties": {
                "branch_id": {"type": "integer", "description": "The branch to update."},
                "name": {"type": "string", "description": "New name."},
                "code": {"type": "string", "description": "New unique code."},
                "address": {"type": "string", "description": "Address."},
                "phone": {"type": "string", "description": "Phone."},
                "email": {"type": "string", "description": "Email."},
                "is_active": {"type": "boolean", "description": "Active flag."}
            },
            "required": ["branch_id"]
        }
    },
    "set_default_branch": {
        "name": "set_default_branch",
        "description": "Make a branch the company-wide default branch.",
        "parameters": {
            "type": "object",
            "properties": {
                "branch_id": {"type": "integer", "description": "The branch to make default."}
            },
            "required": ["branch_id"]
        }
    },
    "deactivate_branch": {
        "name": "deactivate_branch",
        "description": "Deactivate a branch (soft delete when it has data); refuses the default branch.",
        "parameters": {
            "type": "object",
            "properties": {
                "branch_id": {"type": "integer", "description": "The branch to deactivate."}
            },
            "required": ["branch_id"]
        }
    },
    "get_shift_summary": {
        "name": "get_shift_summary",
        "description": "List cashier shifts in the active branch with open/closed counts, clock-in/clock-out times, shift duration, expected vs counted cash, cash variance/gap, sales, and refunds.",
        "parameters": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["all", "open", "closed"],
                    "description": "Filter by shift status (default: all)"
                },
                "start_date": {
                    "type": "string",
                    "description": "Optional start date filter in YYYY-MM-DD format"
                },
                "end_date": {
                    "type": "string",
                    "description": "Optional end date filter in YYYY-MM-DD format"
                },
                "search": {
                    "type": "string",
                    "description": "Optional filter by shift number, cashier username, or shift notes"
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Maximum shifts to return (default: 20)"
                }
            },
            "required": []
        }
    },
    "get_shift_details": {
        "name": "get_shift_details",
        "description": "Get detailed financials, shift duration, clock-in/clock-out times, cash received/change/refunds, payment breakdown, notes, and recent transactions for a specific cashier shift by ID or shift number.",
        "parameters": {
            "type": "object",
            "properties": {
                "shift_id": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Numeric shift ID"
                },
                "shift_number": {
                    "type": "string",
                    "description": "Shift number (e.g. SHF-20261209-001)"
                }
            },
            "required": []
        }
    },
    "get_employee_shift_kpi": {
        "name": "get_employee_shift_kpi",
        "description": "Calculate employee shift attendance, punctuality (on-time vs late clock-ins and early clock-outs), working hours, overtime/undertime, long-shift or unclosed-shift working-condition flags, sales productivity (sales per shift and per hour), and cash drawer accuracy KPIs in the active branch.",
        "parameters": {
            "type": "object",
            "properties": {
                "start_date": {
                    "type": "string",
                    "description": "Optional start date filter in YYYY-MM-DD format (Asia/Yangon)"
                },
                "end_date": {
                    "type": "string",
                    "description": "Optional end date filter in YYYY-MM-DD format (Asia/Yangon)"
                },
                "employee": {
                    "type": "string",
                    "description": "Optional employee/cashier username filter (case-insensitive substring match)"
                },
                "expected_start_time": {
                    "type": "string",
                    "description": "Optional scheduled shift start time in 24-hour HH:MM format (Asia/Yangon, e.g. '09:00') to score on-time vs late clock-ins"
                },
                "expected_end_time": {
                    "type": "string",
                    "description": "Optional scheduled shift end time in 24-hour HH:MM format (Asia/Yangon, e.g. '18:00') to detect early clock-outs"
                },
                "expected_shift_hours": {
                    "type": "number",
                    "minimum": 1,
                    "maximum": 24,
                    "description": "Standard expected shift duration in hours (default: 8) used to compute overtime, undertime, and long-shift flags"
                },
                "grace_minutes": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 120,
                    "description": "Grace window in minutes before a clock-in is marked late or clock-out marked early (default: 10)"
                }
            },
            "required": []
        }
    },
    "get_ledger_status": {
        "name": "get_ledger_status",
        "description": "Check whether accrual accounting is activated, its start date, locked-through date, currency, and counts of journals, payables, and fixed assets.",
        "parameters": {
            "type": "object",
            "properties": {},
            "required": []
        }
    },
    "get_financial_statement": {
        "name": "get_financial_statement",
        "description": "Read a live accrual accounting statement: profit-loss (Income Statement/P&L), balance-sheet, or trial-balance. Scoped to the active branch by default or company-wide when branch_only=false.",
        "parameters": {
            "type": "object",
            "properties": {
                "statement_type": {
                    "type": "string",
                    "enum": ["profit-loss", "balance-sheet", "trial-balance"],
                    "description": "Statement to generate: profit-loss, balance-sheet, or trial-balance"
                },
                "start_date": {
                    "type": "string",
                    "description": "Optional start date in YYYY-MM-DD format (used for profit-loss)"
                },
                "end_date": {
                    "type": "string",
                    "description": "Optional as-of/end date in YYYY-MM-DD format (default: today)"
                },
                "branch_only": {
                    "type": "boolean",
                    "description": "If true (default), filter to the active branch; if false, show company-wide totals"
                }
            },
            "required": ["statement_type"]
        }
    },
    "get_fifo_inventory_valuation": {
        "name": "get_fifo_inventory_valuation",
        "description": "Read live FIFO accounting inventory valuation (total quantity, total cost value, and per-product remaining FIFO layer values) when accrual accounting is active.",
        "parameters": {
            "type": "object",
            "properties": {
                "search": {
                    "type": "string",
                    "description": "Optional product name, barcode, SKU, product_code, or #product_id filter"
                },
                "branch_only": {
                    "type": "boolean",
                    "description": "If true (default), filter to the active branch; if false, include all locations"
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Maximum product rows to return (default: 25)"
                }
            },
            "required": []
        }
    },
    "get_inventory_reminders": {
        "name": "get_inventory_reminders",
        "description": "Get active-branch per-item MOQ low-stock reminders, out-of-stock summary, and daily reminder email status.",
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Maximum reminder items to return (default: 50)"
                }
            },
            "required": []
        }
    },
    "compare_branch_catalogs": {
        "name": "compare_branch_catalogs",
        "description": "Compare the active branch's product catalog against other active branches (Difference Monitor) to find missing products, duplicates, or barcode conflicts.",
        "parameters": {
            "type": "object",
            "properties": {
                "comparison_branch_ids": {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 1},
                    "description": "Optional branch IDs to compare against; defaults to all other active branches"
                },
                "filter_mode": {
                    "type": "string",
                    "enum": ["all", "missing_from_target", "missing_from_branch", "needs_review"],
                    "description": "Filter difference rows (default: all)"
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Maximum difference rows to return (default: 30)"
                }
            },
            "required": []
        }
    },
    "get_catalog_version_history": {
        "name": "get_catalog_version_history",
        "description": "List recent bulk catalog import and rollback version-control commits (mini version control) for the active branch or all branches.",
        "parameters": {
            "type": "object",
            "properties": {
                "scope": {
                    "type": "string",
                    "enum": ["current", "all"],
                    "description": "Optional commit scope filter: current (active branch) or all (all-branch bulk sync)"
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Maximum commits to return (default: 20)"
                }
            },
            "required": []
        }
    },
    "get_goods_receipts": {
        "name": "get_goods_receipts",
        "description": "List immutable Goods Receipt Notes (GRNs) recorded when receiving purchase orders into warehouse stock.",
        "parameters": {
            "type": "object",
            "properties": {
                "po_id": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Optional purchase order ID filter"
                },
                "po_number": {
                    "type": "string",
                    "description": "Optional purchase order number filter"
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Maximum GRNs to return (default: 20)"
                }
            },
            "required": []
        }
    },
    "get_purchase_invoices": {
        "name": "get_purchase_invoices",
        "description": "List recorded supplier purchase invoices matched to fully received purchase orders.",
        "parameters": {
            "type": "object",
            "properties": {
                "po_id": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Optional purchase order ID filter"
                },
                "supplier_id": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Optional supplier ID filter"
                },
                "search": {
                    "type": "string",
                    "description": "Optional filter on supplier invoice reference"
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Maximum purchase invoices to return (default: 20)"
                }
            },
            "required": []
        }
    },
    "get_receipt_profile": {
        "name": "get_receipt_profile",
        "description": "Read the active branch's (or a specified branch's) receipt customization profile: paper size, brand name, contact details, footer, tagline, tax ID, logo status, and override status.",
        "parameters": {
            "type": "object",
            "properties": {
                "branch_id": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Optional branch ID (defaults to active branch)"
                }
            },
            "required": []
        }
    },
    "get_label_profiles": {
        "name": "get_label_profiles",
        "description": "Read a branch's barcode label printing profiles (mm size, columns, gaps, offsets, printer ref, default).",
        "parameters": {
            "type": "object",
            "properties": {
                "branch_id": {"type": "integer", "minimum": 1, "description": "Branch ID (defaults to active)."}
            },
            "required": []
        }
    },
    "get_tax_and_rounding_settings": {
        "name": "get_tax_and_rounding_settings",
        "description": "Read the store's live currency and Currency & Tax Rounding configuration (increment, rounding rule nearest/up/down, target final total vs tax amount, payment scope all vs cash_only) plus a worked example.",
        "parameters": {
            "type": "object",
            "properties": {},
            "required": []
        }
    },
    "get_sale_calculation_details": {
        "name": "get_sale_calculation_details",
        "description": "Inspect one sale's full item-by-item tax breakdown, subtotal, coupon/delivery fee, rounding adjustment, final total, cash change, and the immutable historical rounding_details rule saved at checkout.",
        "parameters": {
            "type": "object",
            "properties": {
                "transaction_id": {
                    "type": "string",
                    "description": "Full sale transaction_id or last 8 characters shown on the receipt."
                }
            },
            "required": ["transaction_id"]
        }
    },
    "get_ledger_vouchers": {
        "name": "get_ledger_vouchers",
        "description": "Read recent double-entry accounting vouchers/journals with debit/credit lines.",
        "parameters": {
            "type": "object",
            "properties": {
                "source_type": {"type": "string", "description": "Filter type (sale, expense, manual, purchase-invoice, opening)."},
                "search": {"type": "string", "description": "Search memo or ref."},
                "start_date": {"type": "string", "description": "ISO YYYY-MM-DD."},
                "end_date": {"type": "string", "description": "ISO YYYY-MM-DD."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "description": "Max vouchers (default 20)."}
            },
            "required": []
        }
    },
    "query_pos_records": {
        "name": "query_pos_records",
        "description": "Flexible branch-scoped query, filter, sort, and summary aggregation across any POS table (products, categories, units, suppliers, purchase_orders, warehouse_inventory, warehouse_transfers, sales, customers, debts, deliveries, promotions, coupons, returns, shifts, stock_movements).",
        "parameters": {
            "type": "object",
            "properties": {
                "entity": {
                    "type": "string",
                    "enum": [
                        "products", "categories", "units", "suppliers", "purchase_orders",
                        "warehouse_inventory", "warehouse_transfers", "sales", "customers",
                        "debts", "deliveries", "promotions", "coupons", "returns",
                        "shifts", "stock_movements"
                    ],
                    "description": "Which POS record collection to query."
                },
                "search": {"type": "string", "description": "Optional text search across name, code, SKU, barcode, phone, email, or reference."},
                "status": {"type": "string", "description": "Optional status/stage/payment-method filter."},
                "category": {"type": "string", "description": "Optional category name filter (for products/suppliers)."},
                "min_value": {"type": "number", "description": "Optional minimum numeric value filter (price, total, balance, stock, etc.)."},
                "max_value": {"type": "number", "description": "Optional maximum numeric value filter."},
                "date_from": {"type": "string", "description": "Optional start date YYYY-MM-DD."},
                "date_to": {"type": "string", "description": "Optional end date YYYY-MM-DD."},
                "sort_by": {"type": "string", "description": "Optional field name to sort by (e.g. price, stock, total, name, created_at, balance)."},
                "sort_dir": {"type": "string", "enum": ["asc", "desc"], "description": "Sort direction (default desc)."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Maximum rows to return (default 30)."}
            },
            "required": ["entity"]
        }
    },
    "bulk_update_products": {
        "name": "bulk_update_products",
        "description": "Bulk update prices, costs, stock, MOQ, category, or unit across multiple active-branch products in one step. Target by product_ids, category, search term, or all_products=true.",
        "parameters": {
            "type": "object",
            "properties": {
                "product_ids": {"type": "array", "items": {"type": "integer", "minimum": 1}, "description": "Explicit list of product IDs to update."},
                "category": {"type": "string", "description": "Update products matching this category name."},
                "search": {"type": "string", "description": "Update products whose name/SKU/code contains this text."},
                "all_products": {"type": "boolean", "description": "Set true to target every product in the active branch."},
                "price_set": {"type": "number", "minimum": 0, "description": "Set selling price to this exact value."},
                "price_delta": {"type": "number", "description": "Add/subtract this fixed amount to each selling price (e.g. 500 or -200)."},
                "price_percent_change": {"type": "number", "minimum": -99, "maximum": 1000, "description": "Change selling price by percentage (e.g. 10 for +10%, -5 for -5%)."},
                "cost_set": {"type": "number", "minimum": 0, "description": "Set cost price to this exact value."},
                "cost_delta": {"type": "number", "description": "Add/subtract this fixed amount to each cost price."},
                "cost_percent_change": {"type": "number", "minimum": -99, "maximum": 1000, "description": "Change cost price by percentage."},
                "stock_set": {"type": "integer", "minimum": 0, "description": "Set stock quantity to this exact integer."},
                "stock_delta": {"type": "integer", "description": "Add/subtract this integer to each product's stock."},
                "reorder_point": {"type": "integer", "minimum": 0, "description": "Set MOQ / reorder point for matched products."},
                "reorder_enabled": {"type": "boolean", "description": "Enable or disable MOQ reminders for matched products."},
                "new_category": {"type": "string", "description": "Move matched products to this category name."},
                "new_unit": {"type": "string", "description": "Set unit label/symbol on matched products."},
                "reason": {"type": "string", "description": "Audit reason for bulk update."}
            },
            "required": []
        }
    },
    "set_product_moq": {
        "name": "set_product_moq",
        "description": "Set a product's MOQ (minimum stock threshold / reorder_point) and toggle MOQ low-stock reminder alerts.",
        "parameters": {
            "type": "object",
            "properties": {
                "reorder_point": {"type": "integer", "minimum": 0, "description": "Minimum stock level (MOQ)."},
                "product_id": {"type": "integer", "minimum": 1, "description": "Product ID (optional if sku, product_code, or product_name given)."},
                "sku": {"type": "string", "description": "Exact branch SKU."},
                "product_code": {"type": "string", "description": "Exact branch product code / number."},
                "product_name": {"type": "string", "description": "Product name to match in active branch."},
                "reorder_enabled": {"type": "boolean", "description": "Enable or disable MOQ alert (default true)."}
            },
            "required": ["reorder_point"]
        }
    },
    "get_coupon_summary": {
        "name": "get_coupon_summary",
        "description": "List active-branch coupons filtered by status (active, inactive, expired, all) and optional search text.",
        "parameters": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["active", "inactive", "expired", "all"], "description": "Filter status (default all)."},
                "search": {"type": "string", "description": "Optional coupon code or name search."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Max coupons to return (default 50)."}
            },
            "required": []
        }
    },
    "create_coupon": {
        "name": "create_coupon",
        "description": "Create a discount coupon code (percentage or fixed amount, time-based or usage-limited).",
        "parameters": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Unique coupon code (auto-uppercased)."},
                "discount_type": {"type": "string", "enum": ["percent", "fixed"], "description": "Discount type: percent or fixed."},
                "discount_value": {"type": "number", "minimum": 0.01, "description": "Discount percentage or fixed amount."},
                "name": {"type": "string", "description": "Optional display name."},
                "coupon_kind": {"type": "string", "enum": ["time_based", "usage_limited"], "description": "Coupon kind (default time_based)."},
                "start_date": {"type": "string", "description": "Optional start date YYYY-MM-DD."},
                "end_date": {"type": "string", "description": "Optional end date YYYY-MM-DD."},
                "usage_limit": {"type": "integer", "minimum": 1, "description": "Optional max redemptions."},
                "min_subtotal": {"type": "number", "minimum": 0, "description": "Minimum cart subtotal (default 0)."},
                "is_active": {"type": "boolean", "description": "Whether coupon is active (default true)."}
            },
            "required": ["code", "discount_type", "discount_value"]
        }
    },
    "update_coupon": {
        "name": "update_coupon",
        "description": "Update an existing coupon's discount, dates, usage limit, minimum subtotal, or active status.",
        "parameters": {
            "type": "object",
            "properties": {
                "coupon_id": {"type": "integer", "minimum": 1, "description": "Coupon ID (or provide code)."},
                "code": {"type": "string", "description": "Coupon code to find or rename."},
                "name": {"type": "string", "description": "Updated display name."},
                "discount_type": {"type": "string", "enum": ["percent", "fixed"], "description": "Updated discount type."},
                "discount_value": {"type": "number", "minimum": 0.01, "description": "Updated discount value."},
                "start_date": {"type": "string", "description": "Updated start date YYYY-MM-DD."},
                "end_date": {"type": "string", "description": "Updated end date YYYY-MM-DD."},
                "usage_limit": {"type": "integer", "minimum": 1, "description": "Updated max usage limit."},
                "min_subtotal": {"type": "number", "minimum": 0, "description": "Updated minimum cart subtotal."},
                "is_active": {"type": "boolean", "description": "Enable or disable coupon."}
            },
            "required": []
        }
    },
    "delete_coupon": {
        "name": "delete_coupon",
        "description": "Delete a coupon permanently by coupon_id or code.",
        "parameters": {
            "type": "object",
            "properties": {
                "coupon_id": {"type": "integer", "minimum": 1, "description": "Coupon ID."},
                "code": {"type": "string", "description": "Coupon code."}
            },
            "required": []
        }
    },
    "get_unit_list": {
        "name": "get_unit_list",
        "description": "List all configured measurement units with symbols, types, and conversion factors.",
        "parameters": {
            "type": "object",
            "properties": {
                "include_inactive": {"type": "boolean", "description": "Include inactive units (default false)."}
            },
            "required": []
        }
    },
    "create_unit": {
        "name": "create_unit",
        "description": "Create a new measurement unit (e.g. Box, Kilogram, Pack) with symbol and conversion factor.",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Unit name (e.g. Box, Kilogram)."},
                "symbol": {"type": "string", "description": "Short symbol (e.g. box, kg)."},
                "unit_type": {"type": "string", "enum": ["count", "weight", "volume", "length", "area"], "description": "Measurement group (default count)."},
                "base_unit_id": {"type": "integer", "minimum": 1, "description": "Optional base unit ID in the same group."},
                "factor_to_base": {"type": "number", "minimum": 0.0001, "description": "Multiplier to base unit (default 1.0)."},
                "is_active": {"type": "boolean", "description": "Active status (default true)."}
            },
            "required": ["name", "symbol"]
        }
    },
    "update_unit": {
        "name": "update_unit",
        "description": "Update an existing measurement unit's name, symbol, conversion factor, or active flag.",
        "parameters": {
            "type": "object",
            "properties": {
                "unit_id": {"type": "integer", "minimum": 1, "description": "Unit ID to update."},
                "name": {"type": "string", "description": "Updated unit name."},
                "symbol": {"type": "string", "description": "Updated unit symbol."},
                "factor_to_base": {"type": "number", "minimum": 0.0001, "description": "Updated multiplier to base unit."},
                "is_active": {"type": "boolean", "description": "Enable or disable unit."}
            },
            "required": ["unit_id"]
        }
    },
    "delete_unit": {
        "name": "delete_unit",
        "description": "Delete a measurement unit if not referenced as a base unit (or deactivate if referenced).",
        "parameters": {
            "type": "object",
            "properties": {
                "unit_id": {"type": "integer", "minimum": 1, "description": "Unit ID to delete."}
            },
            "required": ["unit_id"]
        }
    },
    "set_supplier_price_agreement": {
        "name": "set_supplier_price_agreement",
        "description": "Create or update a negotiated supplier price agreement for a product.",
        "parameters": {
            "type": "object",
            "properties": {
                "supplier_id": {"type": "integer", "minimum": 1, "description": "Supplier ID."},
                "product_id": {"type": "integer", "minimum": 1, "description": "Product ID."},
                "agreed_price": {"type": "number", "minimum": 0, "description": "Agreed supplier unit cost."},
                "valid_from": {"type": "string", "description": "Optional start date YYYY-MM-DD."},
                "valid_to": {"type": "string", "description": "Optional end date YYYY-MM-DD."},
                "notes": {"type": "string", "description": "Optional agreement notes."}
            },
            "required": ["supplier_id", "product_id", "agreed_price"]
        }
    },
    "log_supplier_communication": {
        "name": "log_supplier_communication",
        "description": "Log a call, email, meeting, or note with a supplier for procurement tracking.",
        "parameters": {
            "type": "object",
            "properties": {
                "supplier_id": {"type": "integer", "minimum": 1, "description": "Supplier ID."},
                "communication_type": {"type": "string", "enum": ["call", "email", "meeting", "other"], "description": "Interaction channel."},
                "subject": {"type": "string", "description": "Short subject line."},
                "content": {"type": "string", "description": "Detailed notes of the communication."}
            },
            "required": ["supplier_id", "communication_type", "subject", "content"]
        }
    },
    "record_ledger_expense": {
        "name": "record_ledger_expense",
        "description": "Record a balanced double-entry expense voucher in the accrual accounting ledger (RENT, UTILITIES, SALARIES, or GENERAL_EXPENSE paid from CASH or BANK).",
        "parameters": {
            "type": "object",
            "properties": {
                "account_code": {"type": "string", "enum": ["RENT", "UTILITIES", "SALARIES", "GENERAL_EXPENSE"], "description": "Expense account code."},
                "amount": {"type": "number", "minimum": 0.01, "description": "Expense amount."},
                "paid_from": {"type": "string", "enum": ["CASH", "BANK"], "description": "Payment source account (CASH or BANK)."},
                "payee": {"type": "string", "description": "Who was paid (vendor, landlord, staff)."},
                "description": {"type": "string", "description": "Expense description / memo."},
                "date": {"type": "string", "description": "Optional date YYYY-MM-DD (defaults to today)."},
                "job": {"type": "string", "description": "Optional accounting job / cost center tag."}
            },
            "required": ["account_code", "amount", "paid_from", "payee", "description"]
        }
    },
    "create_ledger_journal": {
        "name": "create_ledger_journal",
        "description": "Post a balanced double-entry manual journal voucher (JV) to the accrual accounting ledger using non-control accounts (CASH, BANK, TAX_PAYABLE, CAPITAL, SALES, SALES_RETURNS, OTHER_INCOME, RENT, UTILITIES, SALARIES, GENERAL_EXPENSE).",
        "parameters": {
            "type": "object",
            "properties": {
                "memo": {"type": "string", "description": "Journal voucher memo / explanation."},
                "lines": {
                    "type": "array",
                    "minItems": 2,
                    "items": {
                        "type": "object",
                        "properties": {
                            "account_code": {"type": "string", "description": "Non-control account code."},
                            "debit": {"type": "number", "minimum": 0, "description": "Debit amount (0 if credit line)."},
                            "credit": {"type": "number", "minimum": 0, "description": "Credit amount (0 if debit line)."},
                            "reference": {"type": "string", "description": "Optional line reference."}
                        },
                        "required": ["account_code"]
                    },
                    "description": "Balanced debit and credit lines (total debits must equal total credits)."
                },
                "date": {"type": "string", "description": "Optional date YYYY-MM-DD (defaults to today)."},
                "job": {"type": "string", "description": "Optional accounting job tag."}
            },
            "required": ["memo", "lines"]
        }
    }
}

# ==============================================================================
# TOOL_METADATA -- the single source of truth for every tool.
# Each entry: name, description, parameters, category
# (inventory|sales|purchasing|customers|debts|deliveries|promotions|system),
# mutates (bool), description_one_line (token-cheap planning prompts),
# result_size_hint ('small'|'medium'|'large').
# Adding a tool = ONE entry here + ONE method on AITools. See module docstring.
# ==============================================================================
_TOOL_META = {
    # --- read tools ---
    "get_inventory_status":            ("inventory",   False,     "Current stock levels and reorder status for all or one product.", "medium"),
    "get_low_stock_items":             ("inventory",   False,     "Products at or below reorder point with suggested reorder quantities.", "medium"),
    "search_products":                 ("inventory",   False,     "Search active-branch products by name; returns stock, price, cost.", "small"),
    "get_supplier_list":               ("purchasing",  False,     "List shared suppliers with contact info, ratings, and performance.", "medium"),
    "get_supplier_categories":         ("purchasing",  False, "Shared supplier category choices with explicit IDs and branches.", "medium"),
    "get_purchase_order_products":     ("purchasing",  False, "Shared purchase-order product choices with explicit IDs and branches.", "medium"),
    "get_supplier_details":            ("purchasing",  False,     "Detailed supplier info including price agreements and recent POs.", "large"),
    "get_purchase_orders":             ("purchasing",  False,     "List purchase orders filtered by status, supplier, or date.", "medium"),
    "get_warehouse_inventory":         ("inventory",   False,     "Warehouse stock received but not yet transferred to main stock.", "medium"),
    "get_sales_trends":                ("sales",       False,     "Sales trend analysis per product over a period for reorder decisions.", "large"),
    "get_product_details":             ("inventory",   False,     "Full product detail: stock, pricing, tax, supplier agreements.", "small"),
    "suggest_reorder_quantities":      ("inventory",   False,     "Suggested reorder quantities from 30-day sales velocity analysis.", "medium"),
    "get_supplier_price_for_product":  ("purchasing",  False,     "Agreed supplier price for a product, if an agreement exists.", "small"),
    "get_current_branch_context":      ("system",      False,     "Active POS branch for local tools; procurement and warehouse are shared.", "small"),
    "get_category_summary":            ("inventory",   False,     "Categories with active-branch product and supplier counts.", "small"),
    "get_promotion_summary":           ("promotions",  False,     "Active-branch promotions filtered by active/upcoming/expired.", "medium"),
    "get_customer_summary":            ("customers",   False,     "Find active-branch customers and outstanding debt balances.", "medium"),
    "get_debt_summary":                ("debts",       False,     "Summarize customer debts, overdue balances, and aging status.", "medium"),
    "get_delivery_summary":            ("deliveries",  False,     "Deliveries by stage plus open delivery work for the branch.", "medium"),
    "get_return_exchange_summary":     ("sales",       False,     "Recent returns/exchanges with refund and collection totals.", "medium"),
    "get_warehouse_transfer_history":  ("inventory",   False,     "Recent warehouse-to-stock transfers with WT- references, batch IDs, and historical snapshots.", "medium"),
    "get_sales_summary":               ("sales",       False,     "Sales totals, transaction count, payment methods for a period.", "medium"),
    # --- write tools ---
    "create_purchase_order":           ("purchasing",  True, "Create a draft purchase order for one or more products from a supplier.", "small"),
    "update_purchase_order":           ("purchasing",  True, "Edit PO notes/date; replace supplier and lines only before receiving. Stock unchanged.", "small"),
    "delete_purchase_order":           ("purchasing",  True, "Delete eligible PO history after explicit confirmation; orders with GRNs or invoices are protected.", "small"),
    "delete_sale_history":             ("sales",       True, "Delete an active-branch sale history record after confirmation; no restock or refund.", "small"),
    "approve_purchase_order":          ("purchasing",  True, "Approve a pending purchase order (pending -> approved).", "small"),
    "cancel_purchase_order":           ("purchasing",  True, "Cancel a draft/pending/approved purchase order with a reason.", "small"),
    "create_warehouse_transfer":       ("inventory",   True, "Move warehouse stock into main product stock (FIFO deduction).", "small"),
    "upsert_product":                  ("inventory",   True, "Create a product or update an existing one's price/cost/stock/reorder settings.", "small"),
    "adjust_product_stock":            ("inventory",   True, "Apply a signed stock delta to a product with a mandatory reason; result must stay >= 0.", "small"),
    "create_promotion":                ("promotions",  True, "Create a percent or fixed discount promotion for a product over a date range.", "small"),
    "register_customer":               ("customers",   True,   "Register a new customer in the active branch with optional contact details.", "small"),
    "record_debt_payment":             ("debts",       True,   "Record a payment against a customer debt using exact decimal math; marks paid at zero balance.", "small"),
    "update_delivery_stage":           ("deliveries",  True,   "Advance a delivery to its next valid stage (to_deliver -> packaged -> delivering -> delivered/cancelled).", "small"),
    # --- additional write tools ---
    "create_supplier":                 ("purchasing",  True, "Create a shared supplier with contact details and an unambiguous category.", "small"),
    "update_supplier":                 ("purchasing",  True, "Partially update a supplier's contact details, category, or active status.", "small"),
    "update_customer":                 ("customers",   True, "Partially update a customer's name/phone/email/address in the active branch.", "small"),
    "create_category":                 ("inventory",   True, "Create a new category with optional description/color/sort order.", "small"),
    "delete_product":                  ("inventory",   True, "Delete a product; sales and return history are kept, while other tabs (warehouse/promotions/PO lines/prices) need cascade=true.", "small"),
    "delete_supplier":                 ("purchasing",  True, "Delete an unused shared supplier; refuse linked procurement history.", "small"),
    "delete_customer":                 ("customers",   True, "Delete a customer; refuses when outstanding debt balances exist.", "small"),
    "update_product_price":            ("inventory",   True, "Update a product's price with exact decimal math and an optional audit reason.", "small"),
    "write_off_debt":                  ("debts",       True, "Write off a debt with a mandatory reason; zeroes balance and appends an audit note.", "small"),
    # --- full-feature coverage tools (all remaining tabs) ---
    "receive_purchase_order":          ("purchasing",  True, "Record received quantities against a purchase order into warehouse stock.", "small"),
    "process_return_exchange":         ("sales",       True, "Process a return/refund or exchange against an original sale transaction.", "small"),
    "update_category":                 ("inventory",   True, "Rename or edit a category; propagates renames to products/suppliers.", "small"),
    "delete_category":                 ("inventory",   True, "Delete an unused category; refuses when products or suppliers use it.", "small"),
    "update_promotion":                ("promotions",  True, "Update a promotion's dates, discount type, or value.", "small"),
    "cancel_promotion":                ("promotions",  True, "Cancel (delete) a promotion entirely.", "small"),
    "create_delivery":                 ("deliveries",  True, "Create a delivery record for a sale with recipient and courier details.", "small"),
    "get_branch_list":                 ("system",      False,      "List all branches with active/default status.", "small"),
    "get_cross_branch_overview":       ("system",      False,      "Compare KPIs across all branches side-by-side (stock, low stock, sales, customers, debts, open shifts).", "medium"),
    "create_branch":                   ("system",      True, "Create a new branch with a unique code.", "small"),
    "update_branch":                   ("system",      True, "Update a branch's details or active status.", "small"),
    "set_default_branch":              ("system",      True, "Make a branch the company-wide default.", "small"),
    "deactivate_branch":               ("system",      True, "Deactivate a branch; refuses the default branch.", "small"),
    # --- report delivery (email + schedules) ---
    "get_email_delivery_status":       ("reports",     False,      "Whether report email is configured, plus available reports and recipient choices.", "small"),
    "send_test_email":                 ("reports",     True,      "Send a one-off test email to verify delivery before scheduling reports.", "small"),
    "update_product":                  ("inventory",   True, "Rename or partially edit a product without touching its stock.", "small"),
    "email_report":                    ("reports",     True,      "Email a report now as Excel and/or PDF to a server-resolved recipient.", "small"),
    "schedule_report":                 ("reports",     True,      "Email a report every day or week at a chosen local time.", "small"),
    "list_scheduled_reports":          ("reports",     False,      "List scheduled report emails, their schedule and last delivery status.", "medium"),
    "update_scheduled_report":         ("reports",     True,      "Change a scheduled report's time, frequency, format, recipient or pauses it.", "small"),
    "cancel_scheduled_report":         ("reports",     True,      "Stop a scheduled report email permanently.", "small"),
    # --- shifts, accounting, MOQ reminders, catalog diff/versioning, GRNs/invoices, receipts ---
    "get_shift_summary":               ("shifts",      False,     "List active-branch cashier shifts with open/closed counts, durations, expected/counted cash, and variances.", "medium"),
    "get_shift_details":               ("shifts",      False,     "Detailed shift financials, duration, cash received/change/refunds, payment breakdown, and transactions.", "medium"),
    "get_employee_shift_kpi":          ("shifts",      False,     "Calculate employee shift KPIs: attendance, punctuality/on-time rate, hours, overtime, working conditions, sales/hour, and cash accuracy.", "medium"),
    "get_ledger_status":               ("accounting",  False,     "Check accrual accounting activation status, start date, lock date, currency, and ledger counts.", "small"),
    "get_financial_statement":         ("accounting",  False,     "Live accrual accounting Profit & Loss, Balance Sheet, or Trial Balance statement.", "medium"),
    "get_fifo_inventory_valuation":    ("accounting",  False,     "Live FIFO inventory valuation (quantity and cost value) from accrual accounting layers.", "medium"),
    "get_inventory_reminders":         ("inventory",   False,     "Active-branch per-item MOQ low-stock reminders and daily email reminder status.", "medium"),
    "compare_branch_catalogs":         ("inventory",   False,     "Compare active branch catalog against other branches to spot missing items or conflicts.", "medium"),
    "get_catalog_version_history":     ("inventory",   False,     "List recent bulk catalog import and rollback version-control commits.", "small"),
    "get_goods_receipts":              ("purchasing",  False,     "List immutable Goods Receipt Notes (GRNs) posted against purchase orders.", "medium"),
    "get_purchase_invoices":           ("purchasing",  False,     "List recorded supplier purchase invoices matched to received purchase orders.", "medium"),
    "get_receipt_profile":             ("system",      False,     "Read a branch's receipt customization profile, paper size, branding, and override status.", "small"),
    "get_label_profiles":              ("system",      False,     "Read a branch's barcode label printing profiles, dimensions, columns, and default profile.", "small"),
    "get_tax_and_rounding_settings":   ("system",      False,     "Read the store's live currency and tax/total rounding configuration with a worked example.", "small"),
    "get_sale_calculation_details":    ("sales",       False,     "Inspect one sale's item-level tax breakdown, rounding adjustment, and immutable calculation history.", "medium"),
    "get_ledger_vouchers":         ("accounting",  False,     "Read recent double-entry accounting vouchers/journals with debit and credit lines.", "medium"),
    # --- optimized bulk, universal query, coupons, units, MOQ, supplier & accounting writes ---
    "query_pos_records":           ("system",      False,     "Flexible branch-scoped search, filter, sort, and summary query across any POS collection.", "medium"),
    "bulk_update_products":        ("inventory",   True,      "Bulk update price, cost, stock, MOQ, category, or unit across multiple products in one step.", "medium"),
    "set_product_moq":             ("inventory",   True,      "Set MOQ (reorder_point) and toggle low-stock reminder alerts for a product.", "small"),
    "get_coupon_summary":          ("promotions",  False,     "List coupons filtered by status and search text.", "medium"),
    "create_coupon":               ("promotions",  True,      "Create a percentage or fixed discount coupon code.", "small"),
    "update_coupon":               ("promotions",  True,      "Update an existing coupon's discount, schedule, limit, or active flag.", "small"),
    "delete_coupon":               ("promotions",  True,      "Delete a coupon by ID or code.", "small"),
    "get_unit_list":               ("inventory",   False,     "List measurement units with symbols, types, and conversion factors.", "small"),
    "create_unit":                 ("inventory",   True,      "Create a new measurement unit with symbol and conversion factor.", "small"),
    "update_unit":                 ("inventory",   True,      "Update a measurement unit's name, symbol, factor, or active status.", "small"),
    "delete_unit":                 ("inventory",   True,      "Delete or deactivate a measurement unit.", "small"),
    "set_supplier_price_agreement": ("purchasing", True,      "Create or update a negotiated supplier unit price agreement for a product.", "small"),
    "log_supplier_communication":  ("purchasing",  True,      "Log a call, email, meeting, or note with a supplier.", "small"),
    "record_ledger_expense":       ("accounting",  True,      "Post a balanced double-entry expense voucher (EV) to the accrual ledger.", "small"),
    "create_ledger_journal":       ("accounting",  True,      "Post a balanced double-entry manual journal voucher (JV) to the accrual ledger.", "small"),
}

def trusted_tool_context(context=None):
    from flask import g, has_request_context, session
    if has_request_context():
        # HTTP session always wins over cached or partial caller context.
        # The orchestrator captures scope before app helpers can default a branch.
        return getattr(g, '_ai_authenticated_scope', None) or {
            'user_id': session.get('user_id'), 'role': session.get('role'),
            'branch_id': session.get('branch_id')}
    if context and ('role' in context or 'user_id' in context):
        return context
    return {}


_DELIVERY_TOOL_SPECS = {
    'get_delivery_details': (False, 'Read active-branch delivery carrier, proof metadata, history and COD ledger. No binary evidence; upload real photos/signatures through the secure delivery UI.', {}),
    'update_delivery_carrier': (True, 'Manually record carrier details only. Does not book, call, contact or live-track a carrier.', {
        'carrier_name': {'type': 'string'}, 'tracking_code': {'type': 'string'},
        'tracking_url': {'type': 'string'}, 'status': {'type': 'string'}, 'note': {'type': 'string'}}),
    'record_delivery_attempt': (True, 'Record an actual failed or delivered attempt. Never invent proof; proof_note is user-supplied text, not photo/signature evidence.', {
        'outcome': {'type': 'string', 'enum': ['failed', 'delivered']},
        'reason': {'type': 'string'}, 'proof_note': {'type': 'string'}}),
    'retry_delivery': (True, 'Requeue the latest failed delivery attempt; no carrier booking or call.', {
        'scheduled_at': {'type': 'string', 'description': 'ISO timestamp; empty clears schedule.'}, 'note': {'type': 'string'}}),
    'record_delivery_collection': (True, 'Record actual COD collection with exact amount and reference. Does not charge a customer or change sale accounting.', {
        'amount': {'type': 'number', 'minimum': 0.01}, 'reference': {'type': 'string'}}),
    'record_delivery_remittance': (True, 'Record actual COD remittance after collection. No bank transfer or sale accounting change.', {
        'amount': {'type': 'number', 'minimum': 0.01}, 'reference': {'type': 'string'}}),
    'delete_delivery_record': (True, 'Soft-delete terminal delivery history only, no refund or restock. Unsettled COD blocks deletion. Preview with confirm=false; require a later explicit approval for this exact ID and reason even in automatic mode.', {
        'confirm': {'type': 'boolean'}, 'reason': {'type': 'string'}}),
}
for _name, (_mutates, _description, _properties) in _DELIVERY_TOOL_SPECS.items():
    _required = ['delivery_id']
    if _name == 'record_delivery_attempt':
        _required.append('outcome')
    if _name in ('record_delivery_collection', 'record_delivery_remittance'):
        _required.extend(['amount', 'reference'])
    _BASE_TOOL_PARAMETER_SCHEMAS[_name] = {
        'name': _name, 'description': _description,
        'parameters': {'type': 'object', 'properties': {
            'delivery_id': {'type': 'integer', 'minimum': 1}, **_properties}, 'required': _required}}
    _TOOL_META[_name] = ('deliveries', _mutates, _description, 'medium' if not _mutates else 'small')

_CROSS_BRANCH_PARAMS: Dict[str, Dict[str, Any]] = {
    "branch_id": {
        "type": "integer",
        "minimum": 1,
        "description": "Target branch ID.",
    },
    "branch_name": {
        "type": "string",
        "description": "Target branch name or code.",
    },
    "all_branches": {
        "type": "boolean",
        "default": False,
        "description": "Query all branches.",
    },
}
_SINGLE_BRANCH_PARAMS: Dict[str, Dict[str, Any]] = {
    "branch_id": _CROSS_BRANCH_PARAMS["branch_id"],
    "branch_name": _CROSS_BRANCH_PARAMS["branch_name"],
}
_MULTI_BRANCH_READ_TOOLS = frozenset({
    "get_inventory_status",
    "get_low_stock_items",
    "search_products",
    "suggest_reorder_quantities",
    "get_sales_trends",
    "get_sales_summary",
    "get_category_summary",
    "get_promotion_summary",
    "get_customer_summary",
    "get_debt_summary",
    "get_delivery_summary",
    "get_return_exchange_summary",
    "get_shift_summary",
    "get_employee_shift_kpi",
    "get_inventory_reminders",
    "get_coupon_summary",
    "query_pos_records",
})
_SINGLE_BRANCH_READ_TOOLS = frozenset({
    "get_product_details",
    "get_delivery_details",
    "get_shift_details",
    "get_financial_statement",
    "get_fifo_inventory_valuation",
    "compare_branch_catalogs",
    "get_catalog_version_history",
    "get_receipt_profile",
    "get_label_profiles",
    "get_sale_calculation_details",
    "get_warehouse_transfer_history",
})
for _btool in _MULTI_BRANCH_READ_TOOLS:
    _bprops = _BASE_TOOL_PARAMETER_SCHEMAS[_btool]["parameters"].setdefault("properties", {})
    for _bpk, _bpv in _CROSS_BRANCH_PARAMS.items():
        _bprops.setdefault(_bpk, _bpv)
for _btool in _SINGLE_BRANCH_READ_TOOLS:
    _bprops = _BASE_TOOL_PARAMETER_SCHEMAS[_btool]["parameters"].setdefault("properties", {})
    for _bpk, _bpv in _SINGLE_BRANCH_PARAMS.items():
        _bprops.setdefault(_bpk, _bpv)

TOOL_METADATA: Dict[str, Dict[str, Any]] = {}
for _name, _schema in _BASE_TOOL_PARAMETER_SCHEMAS.items():
    _category, _mutates, _one_line, _size = _TOOL_META[_name]
    TOOL_METADATA[_name] = {
        **_schema,
        "category": _category,
        "mutates": _mutates,
        "description_one_line": _one_line,
        "result_size_hint": _size,
    }

for _name, _meta in TOOL_METADATA.items():
    if _meta['category'] == 'deliveries':
        _meta['requires_role'] = ['manager', 'boss']
        _meta['autonomy'] = 'approval' if _name == 'delete_delivery_record' else 'auto'
        _meta['refresh_sections'] = ['deliveries'] if _meta['mutates'] else []

# Backward-compatible legacy schema view, derived from the registry.
TOOL_SCHEMAS: Dict[str, Dict] = {
    name: {"name": meta["name"], "description": meta["description"], "parameters": meta["parameters"]}
    for name, meta in TOOL_METADATA.items()
}

# ==============================================================================
# TOOL_OUTPUT_HINTS -- result shapes for the tools a plan chains together.
#
# Plan steps pass earlier results forward with {"$from": "stepN.<path>"}, so the
# planner has to know the real key names a tool returns. Without these hints it
# guessed ("step1.products.0.id" for search_products, whose list is actually
# "inventory" and whose row id is "product_id") and the reference died during
# execution, taking the user's approved change with it. The planning catalog
# prints one line per tool here, and the plan validator checks references
# against it before anything runs.
#
# One short line per tool; keep in sync when a read tool's payload changes.
# ==============================================================================
TOOL_OUTPUT_HINTS: Dict[str, str] = {
    "search_products":
        "total_products, inventory[] {product_id, name, barcode, sku, product_code, product_number, category, current_stock, price, cost, status}",
    "get_inventory_status":
        "total_products, inventory[] {product_id, name, barcode, sku, product_code, product_number, current_stock, reorder_point, price, cost, status}",
    "get_product_details":
        "product_id, name, barcode, sku, product_code, product_number, category, price, cost, stock, tax_rate, supplier_prices[] {supplier_id, agreed_price}",
    "get_low_stock_items":
        "summary {low_stock_count, out_of_stock_count}, items[] {product_id, name, barcode, sku, product_code, product_number, current_stock, suggested_reorder_qty, unit_cost}",
    "get_supplier_list":
        "total_suppliers, suppliers[] {supplier_id, name, category, phone, quality_rating}",
    "get_supplier_details":
        "supplier_id, name, category, price_agreements[] {product_id, agreed_price}, recent_purchase_orders[] {po_id, po_number}",
    "get_supplier_price_for_product":
        "has_agreement, product_id, supplier_id, agreed_price, valid_from, valid_to",
    "get_purchase_orders":
        "total_orders, orders[] {po_id, po_number, supplier_id, status, total_amount, notes, items[] {purchase_order_item_id, product_id, ordered_qty, received_qty, unit_cost}}",
    "get_purchase_order_products":
        "total_products, products[] {product_id, name, sku, product_code, product_number, branch_id, cost}",
    "get_warehouse_inventory":
        "total_items, warehouse_items[] {warehouse_item_id, product_id, product_name, quantity, batch_number}",
    "get_warehouse_transfer_history":
        "total_transfers, transfers[] {id, reference, transfer_batch_id, target_branch_id, target_branch_name, product_name, quantity, batch_number, performed_by, created_at}",
    "get_sales_trends":
        "total_products_sold, top_selling_products[] {product_id, product_name, total_quantity, total_revenue, sale_count}",
    "get_category_summary":
        "total_categories, categories[] {id, name, path, top_level_category, depth, product_count}",
    "get_promotion_summary":
        "total_promotions, promotions[] {id, product_id, discount_type, status}",
    "get_customer_summary":
        "total_customers, customers[] {id, name, phone, outstanding_balance}",
    "get_debt_summary":
        "totals_by_status, debts[] {id, customer_name, balance, status, due_date}",
    "get_delivery_summary":
        "stage_counts, deliveries[] {id, delivery_number, stage, priority}",
    "get_return_exchange_summary":
        "total_workflows, workflows[] {workflow_id, mode, refund_amount}",
    "get_branch_list":
        "total_branches, branches[] {branch_id, name, code}",
    "get_cross_branch_overview":
        "total_branches, period, period_days, totals {product_count, total_stock_units, low_stock_count, out_of_stock_count, inventory_retail_value, sales_count, sales_revenue, customer_count, outstanding_debt_total, open_shifts_count}, branches[] {branch_id, name, code, product_count, total_stock_units, low_stock_count, out_of_stock_count, inventory_retail_value, sales_count, sales_revenue, customer_count, outstanding_debt_total, open_shifts_count}",
    "get_current_branch_context":
        "branch_id, name, code, is_default",
    "list_scheduled_reports":
        "count, tasks[] {task_id, report, format, send_time, frequency}",
    "get_shift_summary":
        "summary {open_count, closed_count, today_count, total_count}, shifts[] {shift_id, shift_number, username, user_role, status, opened_at_local, closed_at_local, duration_display, expected_cash, closing_cash, cash_variance, total_sales}",
    "get_shift_details":
        "shift_id, shift_number, username, user_role, status, opened_at_local, closed_at_local, duration_display, opening_cash, expected_cash, closing_cash, cash_variance, total_sales, cash_received_total, change_given_total, cash_refunds_total",
    "get_employee_shift_kpi":
        "summary {total_shifts, open_shifts, closed_shifts, employee_count, total_hours, total_hours_display, total_sales, net_cash_variance, gap_shifts, cash_accuracy_rate_pct}, schedule_criteria, employees[] {username, role, shift_count, days_worked, total_hours, total_hours_display, avg_shift_hours, avg_clock_in_time, avg_clock_out_time, on_time_count, late_count, punctuality_rate_pct, early_leave_count, overtime_shifts, total_overtime_hours, sales_count, total_sales, sales_per_hour, cash_accuracy_rate_pct, net_cash_variance, working_condition_notes}",
    "get_ledger_status":
        "activated, start_date, currency, locked_through, journal_count, open_payables_count, fixed_assets_count",
    "get_financial_statement":
        "statement_type, title, currency, start_date, end_date, totals, rows[] {section, code, label, amount}",
    "get_fifo_inventory_valuation":
        "total_quantity, total_value, items[] {product_id, product_name, sku, product_number, quantity, value}",
    "get_inventory_reminders":
        "summary {total_products, low_stock_count, out_of_stock_count}, email {enabled, ready}, items[] {product_id, name, current_stock, moq, suggested_qty}",
    "compare_branch_catalogs":
        "target_branch_id, counts, summary {missing_from_target, missing_from_comparisons, needs_review}, differences[] {name, barcode, sku, missing, conflict}",
    "get_catalog_version_history":
        "total_commits, commits[] {commit_id, commit_hash, kind, scope, message, author_username, created_at}",
    "get_goods_receipts":
        "total_receipts, receipts[] {grn_id, number, purchase_order_id, po_number, created_at, item_count}",
    "get_purchase_invoices":
        "total_invoices, invoices[] {purchase_order_id, po_number, supplier_id, supplier_name, supplier_reference, invoice_date, total_amount}",
    "get_receipt_profile":
        "branch_id, branch_name, paper_size, has_custom_override, receipt_customization",
    "get_label_profiles":
        "branch_id, branch_name, default_profile_id, total_profiles, profiles[] {id, name, printer_reference, enabled, is_default, width_mm, height_mm, columns}",
    "get_tax_and_rounding_settings":
        "currency_code, currency_suffix, rounding {enabled, increment, mode, target, apply_to, summary}, worked_example {subtotal, raw_tax, final_tax, rounding_adjustment, total}",
    "get_sale_calculation_details":
        "transaction_id, date, payment_method, subtotal, tax, delivery_fee, coupon_code, coupon_discount, rounding_adjustment, total, cash_received, change_given, rounding_details, items[] {name, quantity, unit_price, tax_rate, line_subtotal, line_tax}",
    "get_ledger_vouchers":
        "currency, total_vouchers, vouchers[] {journal_id, voucher_ref, date, source_type, memo, total_debit, total_credit, lines[] {account_code, account_name, side, amount}}",
    "query_pos_records":
        "entity, total_matched, shown, summary {count, total_value, min_value, max_value, avg_value}, records[] {id, name, ...}",
    "get_coupon_summary":
        "total_coupons, coupons[] {id, code, name, discount_type, discount_value, coupon_kind, is_active, used_count, usage_limit, min_subtotal, start_date, end_date}",
    "get_unit_list":
        "total_units, units[] {id, name, symbol, unit_type, base_unit_id, factor_to_base, is_active}",
}


class AITools:
    """Container for all AI tool functions with database access"""
    
    def __init__(self, db, models):
        self.db = db
        self.models = models
        self.context = {}

    def set_context(self, context: Optional[Dict[str, Any]] = None):
        """Set trusted request context; model-controlled tool arguments never choose branch scope."""
        self.context = dict(context or {})
        # Identity-to-role resolution is the trusted caller's responsibility.

    def _branch_id(self):
        scope = trusted_tool_context(self.context)
        return scope.get('branch_id') if scope else self.context.get('branch_id')

    def _branch_filter(self, query, model):
        branch_id = self._branch_id()
        return query.filter(model.branch_id == branch_id) if branch_id is not None else query

    def _branch_name_map(self) -> Dict[int, str]:
        """Return {branch_id: branch_name} for labeling cross-branch results."""
        Branch = self._get_model('Branch')
        if not Branch:
            return {}
        try:
            return {b.id: b.name for b in Branch.query.all()}
        except Exception:
            return {}

    def _resolve_read_branch(
        self,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
        all_branches: bool = False,
    ) -> Tuple[Optional[int], bool, Optional[str], Optional[Dict[str, Any]]]:
        """Resolve optional cross-branch read scope without weakening default active-branch isolation.

        Returns ``(target_branch_id, is_all_branches, resolved_branch_name, error_dict)``.
        """
        if all_branches:
            return None, True, None, None

        active_id = self._branch_id()
        if branch_id is None and not (branch_name and str(branch_name).strip()):
            return active_id, False, None, None

        Branch = self._get_model('Branch')
        if branch_id is not None:
            try:
                bid = int(branch_id)
            except (TypeError, ValueError):
                return None, False, None, {"error": f"Invalid branch_id: {branch_id}"}
            if bid < 1:
                return None, False, None, {"error": "branch_id must be a positive integer."}
            if Branch is not None:
                branch = self.db.session.get(Branch, bid) if self.db is not None else Branch.query.filter_by(id=bid).first()
                if not branch:
                    choices = [{"branch_id": b.id, "name": b.name, "code": b.code}
                               for b in Branch.query.order_by(Branch.id.asc()).all()]
                    return None, False, None, {
                        "error": f"Branch with ID {bid} not found.",
                        "available_branches": choices,
                    }
                return branch.id, False, branch.name, None
            return bid, False, None, None

        raw_name = str(branch_name or '').strip()
        if not raw_name:
            return active_id, False, None, None
        lower = raw_name.lower()
        if lower in ('all', 'all branches', 'every branch', 'company', 'company-wide', 'store-wide'):
            return None, True, None, None
        if Branch is None:
            if raw_name.isdigit():
                return int(raw_name), False, None, None
            return None, False, None, {"error": "Branch directory is unavailable in this environment."}

        all_rows = Branch.query.order_by(Branch.is_default.desc(), Branch.id.asc()).all()
        if raw_name.isdigit():
            bid = int(raw_name)
            match = next((b for b in all_rows if b.id == bid), None)
            if match:
                return match.id, False, match.name, None

        # 1. Exact case-insensitive match on code or name
        exact = [b for b in all_rows if (b.code or '').strip().lower() == lower or (b.name or '').strip().lower() == lower]
        if len(exact) == 1:
            return exact[0].id, False, exact[0].name, None

        # 2. Strip generic suffix "branch" / "store" and try exact match (e.g. "Mandalay branch" -> "Mandalay")
        stripped = re.sub(r'\b(?:branch|store|shop|location)\b', '', lower).strip()
        if stripped and stripped != lower:
            exact_stripped = [
                b for b in all_rows
                if (b.code or '').strip().lower() == stripped
                or (b.name or '').strip().lower() == stripped
                or re.sub(r'\b(?:branch|store|shop|location)\b', '', (b.name or '').strip().lower()).strip() == stripped
            ]
            if len(exact_stripped) == 1:
                return exact_stripped[0].id, False, exact_stripped[0].name, None

        # 3. Substring match on name or code
        needle = stripped or lower
        partial = [
            b for b in all_rows
            if needle in (b.name or '').lower() or needle in (b.code or '').lower()
        ]
        if len(partial) == 1:
            return partial[0].id, False, partial[0].name, None
        if len(partial) > 1:
            active_partial = [b for b in partial if getattr(b, 'is_active', True)]
            if len(active_partial) == 1:
                return active_partial[0].id, False, active_partial[0].name, None
            return None, False, None, {
                "error": f"Branch name '{raw_name}' matched multiple branches; specify branch_id or full branch_name.",
                "available_branches": [{"branch_id": b.id, "name": b.name, "code": b.code} for b in partial],
            }

        # 4. Convenience: "other branch" when the store has exactly 2 active branches
        if lower in ('other', 'other branch', 'another branch', 'second branch'):
            others = [b for b in all_rows if b.id != active_id and getattr(b, 'is_active', True)]
            if len(others) == 1:
                return others[0].id, False, others[0].name, None
            if len(others) > 1:
                return None, False, None, {
                    "error": "There are multiple other branches; specify branch_name, branch_id, or all_branches=true.",
                    "available_branches": [{"branch_id": b.id, "name": b.name, "code": b.code} for b in others],
                }

        return None, False, None, {
            "error": f"Branch '{raw_name}' not found.",
            "available_branches": [{"branch_id": b.id, "name": b.name, "code": b.code} for b in all_rows],
        }

    def _apply_read_branch_filter(self, query, model, target_branch_id: Optional[int], is_all: bool):
        """Filter a read query to active branch (via _branch_filter), target branch, or all branches."""
        if is_all:
            return query
        if target_branch_id == self._branch_id():
            return self._branch_filter(query, model)
        return query.filter(model.branch_id == target_branch_id) if target_branch_id is not None else query

    def _limit(self, limit, default=20):
        try:
            return max(1, min(int(limit or default), 100))
        except (TypeError, ValueError):
            return default

    def _scope(
        self,
        payload: Dict[str, Any],
        branch_id: Optional[int] = None,
        *,
        all_branches: bool = False,
        branch_name: Optional[str] = None,
        explicit_branch: bool = False,
    ) -> Dict[str, Any]:
        if all_branches:
            payload['branch_id'] = None
            payload['scope'] = 'all_branches'
            return payload
        if explicit_branch:
            payload['branch_id'] = branch_id
            if branch_name:
                payload['branch_name'] = branch_name
            return payload
        payload['branch_id'] = self._branch_id()
        return payload
        
    def _get_model(self, name):
        """Get a model class by name"""
        return self.models.get(name)

    def _validate_sku(self, sku, product_id=None):
        """Validate before touching an ORM object; omitted SKU leaves it alone."""
        if sku is None:
            return None, None
        if not isinstance(sku, str):
            return None, {"error": "sku must be a string"}
        sku = sku.strip() or None
        if sku and len(sku) > 100:
            return None, {"error": "sku must be at most 100 characters"}
        Product = self._get_model('Product')
        if sku:
            if not hasattr(Product, 'sku'):
                return None, {"error": "SKU support is unavailable until the backend is integrated"}
            duplicate = Product.query.filter(
                Product.branch_id == self._branch_id(),
                self.db.func.lower(Product.sku) == sku.lower())
            if product_id is not None:
                duplicate = duplicate.filter(Product.id != product_id)
            if duplicate.first():
                return None, {"error": "SKU already exists in the active branch"}
        return sku, None

    def _resolve_product_code_arg(self, product_code=None, product_number=None):
        """Resolve product_code (preferred) or legacy product_number without conflict."""
        if product_code is None and product_number is None:
            return None, None
        if product_code is not None and not isinstance(product_code, str):
            return None, {"error": "product_code must be a string"}
        if product_number is not None and not isinstance(product_number, str):
            return None, {"error": "product_code must be a string"}
        if product_code is not None and product_number is not None:
            c_clean = product_code.strip()
            n_clean = product_number.strip()
            if c_clean and n_clean and c_clean != n_clean:
                return None, {"error": "Conflicting product_code and product_number values"}
            return (product_code if c_clean else product_number), None
        return (product_code if product_code is not None else product_number), None

    def _validate_product_number(self, product_number, product_id=None):
        """Validate before touching an ORM object; omitted product_code leaves it alone."""
        if product_number is None:
            return None, None
        if not isinstance(product_number, str):
            return None, {"error": "product_code must be a string"}
        product_number = product_number.strip() or None
        if product_number and len(product_number) > 100:
            return None, {"error": "product_code must be at most 100 characters"}
        Product = self._get_model('Product')
        if product_number:
            if not hasattr(Product, 'product_number'):
                return None, {"error": "Product code support is unavailable until the backend is integrated"}
            duplicate = Product.query.filter(
                Product.branch_id == self._branch_id(),
                self.db.func.lower(Product.product_number) == product_number.lower())
            if product_id is not None:
                duplicate = duplicate.filter(Product.id != product_id)
            if duplicate.first():
                return None, {"error": "Product code already exists in the active branch"}
        return product_number, None

    def _supplier_category(self, category=None, category_id=None):
        """Shared supplier choices must never resolve ambiguous names with first()."""
        Category = self._get_model('Category')
        name = str(category).strip() if category is not None else ''
        if category_id is not None:
            if isinstance(category_id, bool) or not str(category_id).isdigit() or int(category_id) < 1:
                return None, {"error": "category_id must be a positive integer"}
            record = Category.query.filter_by(id=int(category_id)).first()
            if not record:
                return None, {"error": f"Category with ID {category_id} not found"}
            if category is not None and name.lower() != record.name.lower():
                return None, {"error": "category and category_id do not match"}
            return record, None
        if not name:
            return None, None
        records = Category.query.filter(self.db.func.lower(Category.name) == name.lower()).all()
        if not records:
            return None, {"error": f"Category '{category}' not found"}
        if len(records) > 1:
            return None, {"error": f"Category '{category}' is ambiguous; specify category_id",
                          "category_choices": [{"category_id": c.id, "name": c.name,
                                                "branch_id": c.branch_id} for c in records]}
        return records[0], None
        
    def get_inventory_status(
        self,
        product_id: int = None,
        category: str = None,
        low_stock_only: bool = False,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
        all_branches: bool = False,
    ) -> Dict[str, Any]:
        """Get current inventory status (active branch by default, or any/all branches)."""
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, all_branches)
        if berr:
            return berr
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        Product = self._get_model('Product')
        query = self._apply_read_branch_filter(Product.query, Product, target_bid, is_all)

        if product_id:
            query = query.filter_by(id=product_id)
        if category:
            query = query.filter_by(category=category)

        products = query.all()
        bmap = self._branch_name_map() if (is_all or explicit) else {}
        result = []

        for product in products:
            current_stock = int(product.stock or 0)
            reorder_point = max(int(product.reorder_point or 0), 0)
            reorder_enabled = bool(product.reorder_enabled)

            is_low = reorder_enabled and current_stock <= reorder_point
            is_out = current_stock <= 0

            if low_stock_only and not (is_low or is_out):
                continue

            p_bid = getattr(product, "branch_id", None)
            row = {
                "product_id": product.id,
                "name": product.name,
                "sku": getattr(product, "sku", None),
                "product_code": getattr(product, "product_number", None),
                "product_number": getattr(product, "product_number", None),
                "barcode": product.barcode,
                "category": product.category,
                "current_stock": current_stock,
                "reorder_point": reorder_point,
                "reorder_quantity": max(int(product.reorder_quantity or 0), 0),
                "reorder_enabled": reorder_enabled,
                "status": "out_of_stock" if is_out else ("low_stock" if is_low else "ok"),
                "price": money_str(product.price or 0),
                "cost": money_str(product.cost or 0)
            }
            if is_all or explicit:
                row["branch_id"] = p_bid
                if p_bid in bmap:
                    row["branch_name"] = bmap[p_bid]
            result.append(row)

        return self._scope({
            "total_products": len(result),
            "inventory": result
        }, target_bid, all_branches=is_all, branch_name=target_bname, explicit_branch=explicit)

    def get_low_stock_items(
        self,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
        all_branches: bool = False,
    ) -> Dict[str, Any]:
        """Get all low stock items with suggested reorder quantities (active, target, or all branches)."""
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, all_branches)
        if berr:
            return berr
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        Product = self._get_model('Product')
        products = self._apply_read_branch_filter(
            Product.query.filter_by(reorder_enabled=True), Product, target_bid, is_all
        ).all()
        bmap = self._branch_name_map() if (is_all or explicit) else {}

        low_stock_items = []
        out_of_stock_count = 0

        for product in products:
            current_stock = int(product.stock or 0)
            reorder_point = max(int(product.reorder_point or 0), 0)
            reorder_quantity = max(int(product.reorder_quantity or 0), 0)

            if current_stock <= 0:
                out_of_stock_count += 1

            if current_stock <= reorder_point:
                suggested_qty = reorder_quantity if reorder_quantity > 0 else max(reorder_point - current_stock, 1)
                p_bid = getattr(product, "branch_id", None)
                item = {
                    "product_id": product.id,
                    "name": product.name,
                    "sku": getattr(product, "sku", None),
                    "product_code": getattr(product, "product_number", None),
                    "product_number": getattr(product, "product_number", None),
                    "barcode": product.barcode,
                    "category": product.category,
                    "current_stock": current_stock,
                    "reorder_point": reorder_point,
                    "suggested_reorder_qty": suggested_qty,
                    "unit_cost": money_str(product.cost or 0),
                    "estimated_cost": money_str(suggested_qty * money_dec(product.cost or 0))
                }
                if is_all or explicit:
                    item["branch_id"] = p_bid
                    if p_bid in bmap:
                        item["branch_name"] = bmap[p_bid]
                low_stock_items.append(item)

        return self._scope({
            "summary": {
                "low_stock_count": len(low_stock_items),
                "out_of_stock_count": out_of_stock_count
            },
            "items": low_stock_items
        }, target_bid, all_branches=is_all, branch_name=target_bname, explicit_branch=explicit)
        
    def _category_path_and_group(self, product) -> tuple:
        """Resolve (category_path, top_level_category) for a Product row."""
        Category = self._get_model('Category')
        cat_id = getattr(product, 'category_id', None)
        if Category is not None and cat_id is not None:
            cat = self.db.session.get(Category, cat_id)
            if cat is not None:
                chain, node, seen = [], cat, set()
                while node is not None and node.id not in seen and len(chain) < 64:
                    seen.add(node.id)
                    chain.append(node.name)
                    node = getattr(node, 'parent', None)
                chain.reverse()
                if chain:
                    return ' / '.join(chain), chain[0]
        raw = (getattr(product, 'category', None) or '').strip()
        if raw:
            parts = [p.strip() for p in raw.split('/') if p.strip()]
            return raw, (parts[0] if parts else raw)
        return None, None

    def search_products(
        self,
        query: str,
        limit: int = 10,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
        all_branches: bool = False,
    ) -> Dict[str, Any]:
        """Search products in the active branch (or target/all branches) by SKU, code, name, barcode, or category."""
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, all_branches)
        if berr:
            return berr
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        Product = self._get_model('Product')
        query_text = (query or '').strip()
        if not Product or not query_text:
            return self._scope(
                {"total_products": 0, "inventory": [], "suggestions": []},
                target_bid, all_branches=is_all, branch_name=target_bname, explicit_branch=explicit,
            )
        base = self._apply_read_branch_filter(Product.query, Product, target_bid, is_all)
        sku_column = getattr(Product, 'sku', None)
        pn_column = getattr(Product, 'product_number', None)
        sku_identifier = bool(re.fullmatch(
            r'(?:(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9]+(?:[-_.:/][A-Za-z0-9]+)+|[A-Za-z]{1,6}\d{4,})', query_text))
        rows = (base.filter(self.db.func.lower(sku_column) == query_text.lower()).all()
                if sku_column is not None else [])
        matched_by = "sku" if rows else "name"
        if not rows and pn_column is not None:
            rows = base.filter(self.db.func.lower(pn_column) == query_text.lower()).all()
            if rows:
                matched_by = "product_number"
        if not rows and sku_identifier:
            rows = base.filter(Product.barcode == query_text).all()
            matched_by = "barcode" if rows else "sku"
        if not rows and not sku_identifier:
            rows = base.filter(Product.name.ilike(f"%{query_text}%")).all()
        if not rows and not sku_identifier:
            terms = product_search_terms(query_text)
            if terms:
                groups = []
                for term in terms:
                    like = f"%{term}%"
                    groups.append(or_(Product.name.ilike(like),
                                      Product.barcode.ilike(like),
                                      Product.category.ilike(like)))
                rows = base.filter(and_(*groups)).all()
                matched_by = "terms"
        bmap = self._branch_name_map() if (is_all or explicit) else {}
        result = []
        for product in rows[:self._limit(limit)]:
            current_stock = int(product.stock or 0)
            reorder_point = max(int(product.reorder_point or 0), 0)
            is_low = bool(product.reorder_enabled) and current_stock <= reorder_point
            cat_path, top_group = self._category_path_and_group(product)
            p_bid = getattr(product, "branch_id", None)
            item = {
                "product_id": product.id,
                "name": product.name,
                "sku": getattr(product, "sku", None),
                "product_code": getattr(product, "product_number", None),
                "product_number": getattr(product, "product_number", None),
                "branch_id": p_bid,
                "barcode": product.barcode,
                "category": product.category,
                "category_path": cat_path,
                "top_level_category": top_group,
                "current_stock": current_stock,
                "reorder_point": reorder_point,
                "reorder_enabled": bool(product.reorder_enabled),
                "status": "out_of_stock" if current_stock <= 0 else ("low_stock" if is_low else "ok"),
                "price": money_str(product.price or 0),
                "cost": money_str(product.cost or 0)
            }
            if p_bid in bmap:
                item["branch_name"] = bmap[p_bid]
            result.append(item)
        payload = {"total_products": len(rows), "inventory": result, "matched_by": matched_by}
        if sku_identifier:
            payload['identifier_query'] = True
        if not result:
            payload["query"] = query_text
            payload["branch_total"] = self._scope_count(base)
            payload["categories"] = self._scope_categories(base)
            payload["suggestions"] = self._scope_sample_names(base)
        return self._scope(payload, target_bid, all_branches=is_all, branch_name=target_bname, explicit_branch=explicit)

    @staticmethod
    def _scope_count(query) -> int:
        try:
            return int(query.count())
        except Exception:
            return 0

    def _scope_categories(self, query, limit: int = 8) -> List[str]:
        """Distinct category names in scope (the vocabulary a user might mean)."""
        categories = []
        try:
            rows = query.limit(500).all()
        except Exception:
            return categories
        for row in rows:
            category = getattr(row, "category", None)
            if category and category not in categories:
                categories.append(category)
            if len(categories) >= self._limit(limit):
                break
        return categories

    def _scope_sample_names(self, query, limit: int = 8) -> List[str]:
        """A spread of real product names from the same scope, for suggestions."""
        try:
            rows = query.limit(200).all()
        except Exception:
            return []
        names = [row.name for row in rows if getattr(row, "name", None)]
        if len(names) <= limit:
            return names
        step = len(names) / float(limit)
        return [names[int(index * step)] for index in range(limit)]
        
    def get_supplier_list(self, active_only: bool = True, category: str = None) -> Dict[str, Any]:
        """Get list of suppliers"""
        Supplier = self._get_model('Supplier')
        query = Supplier.query  # Shared supplier directory; authorization stays manager-only.
        
        if active_only:
            query = query.filter_by(is_active=True)
        if category:
            query = query.filter_by(category=category)
            
        suppliers = query.all()
        result = []
        
        for supplier in suppliers:
            result.append({
                "supplier_id": supplier.id,
                "name": supplier.name,
                "contact_person": supplier.contact_person,
                "phone": supplier.phone,
                "email": supplier.email,
                "category": supplier.category,
                "category_id": supplier.category_id,
                "payment_terms": supplier.payment_terms,
                "lead_time_days": supplier.lead_time_days,
                "quality_rating": float(supplier.quality_rating or 0),
                "delivery_rating": float(supplier.delivery_rating or 0),
                "total_orders": supplier.total_orders or 0,
                "is_active": supplier.is_active
            })
            
        return {
            "total_suppliers": len(result),
            "suppliers": result
        }

    def get_supplier_categories(self) -> Dict[str, Any]:
        Category = self._get_model('Category')
        rows = [{"category_id": c.id, "name": c.name, "branch_id": c.branch_id}
                for c in Category.query.order_by(Category.name, Category.id).all()]
        return {"categories": rows, "total_categories": len(rows)}

    def get_purchase_order_products(self, query: str = None, limit: int = 50) -> Dict[str, Any]:
        Product = self._get_model('Product')
        choices = Product.query
        if query:
            query = str(query).strip()
            sku_column = getattr(Product, 'sku', None)
            pn_column = getattr(Product, 'product_number', None)
            sku_matches = (choices.filter(self.db.func.lower(sku_column) == query.lower())
                           if sku_column is not None else None)
            pn_matches = (choices.filter(self.db.func.lower(pn_column) == query.lower())
                          if pn_column is not None else None)
            if sku_matches is not None and sku_matches.first():
                # Procurement is shared: return all branch choices, never pick one.
                choices = sku_matches
            elif pn_matches is not None and pn_matches.first():
                choices = pn_matches
            elif re.fullmatch(r'(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9]+(?:[-_.:/][A-Za-z0-9]+)+', query):
                choices = choices.filter(Product.barcode == query)
            else:
                choices = choices.filter(Product.name.ilike(f'%{query}%'))
        products = choices.order_by(Product.name, Product.id).limit(self._limit(limit, 50)).all()
        rows = [{"product_id": p.id, "name": p.name, "branch_id": p.branch_id,
                 "sku": getattr(p, "sku", None),
                 "product_code": getattr(p, "product_number", None),
                 "product_number": getattr(p, "product_number", None),
                 "cost": money_str(p.cost or 0)} for p in products]
        return {"products": rows, "total_products": len(rows)}
        
    def get_supplier_details(self, supplier_id: int) -> Dict[str, Any]:
        """Get detailed supplier information"""
        Supplier = self._get_model('Supplier')
        SupplierPriceAgreement = self._get_model('SupplierPriceAgreement')
        PurchaseOrder = self._get_model('PurchaseOrder')
        
        supplier = Supplier.query.filter_by(id=supplier_id).first()
        if not supplier:
            return {"error": f"Supplier with ID {supplier_id} not found"}
            
        # Get price agreements
        price_agreements = []
        for pa in supplier.price_agreements:
            price_agreements.append({
                "product_id": pa.product_id,
                "product_name": pa.product.name if pa.product else None,
                "sku": getattr(pa.product, "sku", None),
                "product_code": getattr(pa.product, "product_number", None),
                "product_number": getattr(pa.product, "product_number", None),
                "agreed_price": money_str(pa.agreed_price),
                "valid_from": pa.valid_from.isoformat() if pa.valid_from else None,
                "valid_to": pa.valid_to.isoformat() if pa.valid_to else None
            })
            
        # Get recent purchase orders
        recent_pos = []
        for po in supplier.purchase_orders[-10:]:  # Last 10 orders
            recent_pos.append({
                "po_id": po.id,
                "po_number": po.po_number,
                "status": po.status,
                "total_amount": money_str(po.total_amount or 0),
                "created_at": po.created_at.isoformat() if po.created_at else None
            })
            
        return {
            "supplier_id": supplier.id,
            "name": supplier.name,
            "contact_person": supplier.contact_person,
            "phone": supplier.phone,
            "email": supplier.email,
            "address": supplier.address,
            "category": supplier.category,
            "category_id": supplier.category_id,
            "payment_terms": supplier.payment_terms,
            "lead_time_days": supplier.lead_time_days,
            "bank_name": supplier.bank_name,
            "bank_account": supplier.bank_account,
            "quality_rating": float(supplier.quality_rating or 0),
            "delivery_rating": float(supplier.delivery_rating or 0),
            "total_orders": supplier.total_orders or 0,
            "on_time_deliveries": supplier.on_time_deliveries or 0,
            "price_agreements": price_agreements,
            "recent_purchase_orders": recent_pos
        }
        
    def get_purchase_orders(self, status: str = None, supplier_id: int = None, 
                           limit: int = 50) -> Dict[str, Any]:
        """Get purchase orders with optional filtering"""
        PurchaseOrder = self._get_model('PurchaseOrder')
        query = PurchaseOrder.query
        
        if status:
            query = query.filter_by(status=status)
        if supplier_id:
            query = query.filter_by(supplier_id=supplier_id)
            
        orders = query.order_by(PurchaseOrder.created_at.desc()).limit(self._limit(limit, 50)).all()
        result = []
        
        for po in orders:
            items = []
            for item in po.items:
                items.append({
                    "purchase_order_item_id": item.id,
                    "product_id": item.product_id,
                    "product_branch_id": item.product.branch_id if item.product else None,
                    "product_name": item.product.name if item.product else None,
                    "sku": getattr(item.product, "sku", None),
                    "product_code": getattr(item.product, "product_number", None),
                    "product_number": getattr(item.product, "product_number", None),
                    "ordered_qty": item.ordered_qty,
                    "received_qty": item.received_qty,
                    "unit_cost": money_str(item.unit_cost or 0)
                })

            result.append({
                "po_id": po.id,
                "po_number": po.po_number,
                "supplier_id": po.supplier_id,
                "supplier_name": po.supplier.name if po.supplier else None,
                "status": po.status,
                "total_amount": money_str(po.total_amount or 0),
                "expected_delivery_date": po.expected_delivery_date.isoformat() if po.expected_delivery_date else None,
                "notes": po.notes,
                "created_at": po.created_at.isoformat() if po.created_at else None,
                "items": items
            })
            
        return {
            "total_orders": len(result),
            "orders": result
        }
        
    def create_purchase_order(self, supplier_id: int, items: List[Dict], 
                             expected_delivery_date: str = None, notes: str = None) -> Dict[str, Any]:
        """Create a new purchase order"""
        from purchase_invoicing import parse_unit_cost
        Supplier = self._get_model('Supplier')
        Product = self._get_model('Product')
        PurchaseOrder = self._get_model('PurchaseOrder')
        PurchaseOrderItem = self._get_model('PurchaseOrderItem')
        
        # Procurement intentionally references suppliers/products from every branch.
        supplier = Supplier.query.filter_by(id=supplier_id).first()
        if not supplier:
            return {"error": f"Supplier with ID {supplier_id} not found"}

        if not isinstance(items, list) or not items:
            return {"error": "At least one order item is required"}
            
        # Generate PO number
        po_number = f"PO-{datetime.now().strftime('%Y%m%d')}-{self._generate_random_suffix()}"
        
        # Create PO
        po = PurchaseOrder(
            po_number=po_number,
            supplier_id=supplier_id,
            status='draft',
            notes=notes or '',
            expected_delivery_date=datetime.strptime(expected_delivery_date, '%Y-%m-%d') if expected_delivery_date else None,
            branch_id=self._branch_id(),
        )
        self.db.session.add(po)
        self.db.session.flush()  # Get PO ID
        
        total_amount = Decimal('0')
        created_items = []
        
        for item_data in items:
            product_id = item_data.get('product_id')
            quantity = int(item_data.get('quantity', 0) or 0)
            unit_cost = item_data.get('unit_cost')
            if quantity <= 0:
                self.db.session.rollback()
                return {"error": f"Quantity must be a positive whole number (got {quantity})"}
            
            product = Product.query.filter_by(id=product_id).first()
            if not product:
                self.db.session.rollback()
                return {"error": f"Product with ID {product_id} not found"}
                
            # Use product cost if unit_cost not provided
            if unit_cost is None:
                unit_cost = product.cost or 0
            try:
                unit_cost = parse_unit_cost(unit_cost)
            except ValueError as exc:
                self.db.session.rollback()
                return {"error": f"Invalid unit cost for product {product.name}: {exc}"}

            po_item = PurchaseOrderItem(
                purchase_order_id=po.id,
                product_id=product_id,
                ordered_qty=quantity,
                unit_cost=float(unit_cost)
            )
            self.db.session.add(po_item)
            total_amount += quantity * unit_cost
            
            created_items.append({
                "product_id": product_id,
                "product_name": product.name,
                "sku": getattr(product, "sku", None),
                "product_code": getattr(product, "product_number", None),
                "product_number": getattr(product, "product_number", None),
                "quantity": quantity,
                "unit_cost": money_str(unit_cost)
            })
            
        if total_amount > Decimal('999999999999.99'):
            self.db.session.rollback()
            return {"error": "Purchase order total is too large"}
        po.total_amount = float(total_amount.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP))
        try:
            self.db.session.commit()
        except Exception as exc:
            self.db.session.rollback()
            return {"error": f"Failed to create purchase order: {exc}"}
        
        return {
            "success": True,
            "po_id": po.id,
            "po_number": po_number,
            "supplier_name": supplier.name,
            "total_amount": money_str(total_amount),
            "status": "draft",
            "items_count": len(created_items),
            "items": created_items
        }
        
    def approve_purchase_order(self, po_id: int) -> Dict[str, Any]:
        """Approve a purchase order"""
        PurchaseOrder = self._get_model('PurchaseOrder')
        
        po = PurchaseOrder.query.filter_by(id=po_id).first()
        if not po:
            return {"error": f"Purchase order with ID {po_id} not found"}
            
        if po.status != 'pending':
            return {"error": f"Cannot approve purchase order with status '{po.status}'. Only 'pending' orders can be approved."}
            
        po.status = 'approved'
        po.approved_at = datetime.utcnow()
        self.db.session.commit()
        
        return {
            "success": True,
            "po_id": po.id,
            "po_number": po.po_number,
            "status": "approved",
            "message": f"Purchase order {po.po_number} has been approved."
        }
        
    def cancel_purchase_order(self, po_id: int, reason: str) -> Dict[str, Any]:
        """Cancel a purchase order"""
        from purchase_receiving import cancel_purchase_order
        result, status = cancel_purchase_order(self.db, self.models, po_id, reason)
        return result if status == 200 else {'error': result['message']}
        
    def get_warehouse_inventory(self, product_id: int = None) -> Dict[str, Any]:
        """Get warehouse inventory status"""
        WarehouseInventory = self._get_model('WarehouseInventory')
        query = WarehouseInventory.query
        
        if product_id:
            query = query.filter_by(product_id=product_id)
            
        items = query.all()
        result = []
        
        for item in items:
            if item.quantity > 0:  # Only show items with stock
                result.append({
                    "warehouse_item_id": item.id,
                    "product_id": item.product_id,
                    "product_branch_id": item.product.branch_id if item.product else None,
                    "product_name": item.product.name if item.product else None,
                    "barcode": item.product.barcode if item.product else None,
                    "sku": getattr(item.product, "sku", None),
                    "product_code": getattr(item.product, "product_number", None),
                    "product_number": getattr(item.product, "product_number", None),
                    "quantity": item.quantity,
                    "location": item.location,
                    "batch_number": item.batch_number,
                    "received_date": item.received_date.isoformat() if item.received_date else None,
                    "unit_cost": money_str(item.unit_cost or 0)
                })
                
        return {
            "total_items": len(result),
            "warehouse_items": result
        }
        
    def create_warehouse_transfer(self, product_id: int, quantity: int, notes: str = None,
                                  target_branch_id: int = None, *, idempotency_key: str) -> Dict[str, Any]:
        """Transfer shared warehouse stock using branch-local destination identity."""
        WarehouseInventory = self._get_model('WarehouseInventory')
        WarehouseTransfer = self._get_model('WarehouseTransfer')
        Product = self._get_model('Product')
        Branch = self._get_model('Branch')
        Category = self._get_model('Category')
        target_branch_id = self._branch_id() if target_branch_id is None else target_branch_id
        for value in (product_id, quantity, target_branch_id):
            if isinstance(value, bool) or not str(value).isdigit() or not 0 < int(value) <= 2147483647:
                return {"error": "Product, quantity and target branch must be positive integers"}
        product_id, quantity, target_branch_id = map(int, (product_id, quantity, target_branch_id))
        if notes is not None and not isinstance(notes, str):
            return {"error": "Transfer notes must be a string"}
        if not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key) > 128:
            return {"error": "Idempotency key must be a non-empty string of at most 128 characters"}
        notes = notes.strip() if notes else None
        actor_id = trusted_tool_context(self.context).get('user_id')
        fingerprint = hashlib.sha256(json.dumps(
            [product_id, quantity, target_branch_id, notes, actor_id],
            separators=(',', ':')).encode()).hexdigest()
        try:
            # Match the dashboard's SQLite writer transaction before reading
            # FIFO stock or destination identity, not merely before updating it.
            self.db.session.rollback()
            self.db.session.execute(text('BEGIN IMMEDIATE'))
            previous = self.db.session.get(self._get_model('TransferRequest'), idempotency_key)
            if previous is not None:
                if previous.fingerprint != fingerprint:
                    self.db.session.rollback()
                    return {"error": "Idempotency key already used for another transfer"}
                result = {"success": True, "replayed": True, "transfer_id": previous.transfer_id,
                    "target_product_id": previous.target_product_id, "quantity_transferred": quantity,
                    "new_stock_level": previous.resulting_stock, "message": "Transfer already completed"}
                self.db.session.rollback()
                return result
            product = Product.query.filter_by(id=product_id).first()
            branch = Branch.query.filter_by(id=target_branch_id, is_active=True).first()
            if not product or not branch:
                self.db.session.rollback()
                return {"error": "Product or target branch not found"}
            warehouse_items = WarehouseInventory.query.filter_by(product_id=product_id).filter(
                WarehouseInventory.quantity > 0).order_by(
                    WarehouseInventory.received_date, WarehouseInventory.id).all()
            total_available = sum(item.quantity for item in warehouse_items)
            if total_available < quantity:
                self.db.session.rollback()
                return {"error": f"Insufficient warehouse stock. Available: {total_available}, Requested: {quantity}"}
            remaining, transferred_from = quantity, []
            for item in warehouse_items:
                if remaining <= 0:
                    break
                deduct = min(item.quantity, remaining)
                accounting = getattr(self.db, 'accounting', None)
                with accounting.stock_mutation() if accounting is not None else nullcontext():
                    changed = WarehouseInventory.query.filter(
                        WarehouseInventory.id == item.id, WarehouseInventory.quantity >= deduct
                    ).update({WarehouseInventory.quantity: WarehouseInventory.quantity - deduct},
                             synchronize_session=False)
                if changed != 1:
                    raise RuntimeError('Warehouse stock changed; retry the transfer')
                remaining -= deduct
                transferred_from.append({"batch": item.batch_number, "deducted": deduct})

            target = Product.query.filter_by(branch_id=target_branch_id,
                catalog_id=product.catalog_id).first() if product.catalog_id else None
            if target and product.barcode and target.barcode != product.barcode:
                self.db.session.rollback()
                return {"error": "Destination catalog product barcode differs from the source physical barcode. Explicit barcode reconciliation is required before transfer."}
            if not target and product.barcode:
                target = Product.query.filter_by(branch_id=target_branch_id, barcode=product.barcode).first()
            if not target and product.branch_id == target_branch_id:
                target = product
            source_sku = getattr(product, "sku", None)
            if source_sku and hasattr(Product, "sku"):
                sku_match = Product.query.filter(
                    Product.branch_id == target_branch_id,
                    self.db.func.lower(Product.sku) == source_sku.lower()).first()
                if sku_match and (not target or sku_match.id != target.id):
                    self.db.session.rollback()
                    return {"error": "Destination SKU belongs to another catalog product. Reconcile SKU before transferring."}
                target_sku = getattr(target, "sku", None) if target else None
                if target and target_sku and target_sku.lower() != source_sku.lower():
                    self.db.session.rollback()
                    return {"error": "Destination catalog SKU differs. Reconcile SKU before transferring."}
            source_pn = getattr(product, "product_number", None)
            if source_pn and hasattr(Product, "product_number"):
                pn_match = Product.query.filter(
                    Product.branch_id == target_branch_id,
                    self.db.func.lower(Product.product_number) == source_pn.lower()).first()
                if pn_match and (not target or pn_match.id != target.id):
                    self.db.session.rollback()
                    return {"error": "Destination product number belongs to another catalog product. Reconcile product number before transferring."}
                target_pn = getattr(target, "product_number", None) if target else None
                if target and target_pn and target_pn.lower() != source_pn.lower():
                    self.db.session.rollback()
                    return {"error": "Destination catalog product number differs. Reconcile product number before transferring."}
            if not target:
                source_category = product.category_ref
                category_name = source_category.name if source_category else product.category
                category = None
                if category_name:
                    category = Category.query.filter(Category.branch_id == target_branch_id,
                        self.db.func.lower(Category.name) == category_name.lower()).first()
                    if not category:
                        category = Category(name=category_name, branch_id=target_branch_id,
                            description=source_category.description if source_category else None,
                            color=source_category.color if source_category else '#6c757d',
                            sort_order=source_category.sort_order if source_category else 0, is_active=True)
                        self.db.session.add(category)
                        self.db.session.flush()
                if not product.catalog_id:
                    product.catalog_id = uuid.uuid4().hex
                target_kwargs = dict(catalog_id=product.catalog_id, barcode=product.barcode,
                    name=product.name, price=product.price, cost=product.cost, stock=0,
                    category_id=category.id if category else None,
                    category=category.name if category else None, unit_id=product.unit_id,
                    tax_rate=product.tax_rate, photo_filename=product.photo_filename,
                    reorder_point=product.reorder_point, reorder_quantity=product.reorder_quantity,
                    reorder_enabled=product.reorder_enabled, branch_id=target_branch_id)
                if hasattr(Product, "sku"):
                    target_kwargs["sku"] = source_sku
                if hasattr(Product, "product_number"):
                    target_kwargs["product_number"] = source_pn
                target = Product(**target_kwargs)
                self.db.session.add(target)
            self.db.session.flush()
            Product.query.filter_by(id=target.id).update(
                {Product.stock: self.db.func.coalesce(Product.stock, 0) + quantity}, synchronize_session=False)
            self.db.session.refresh(target)
            transfer = WarehouseTransfer(product_id=product_id, quantity=quantity, from_warehouse=True,
                branch_id=target_branch_id, target_product_id=target.id, resulting_stock=target.stock,
                performed_by=actor_id, notes=notes or 'AI Agent transfer',
                idempotency_key=idempotency_key, request_fingerprint=fingerprint)
            self.db.session.add(transfer)
            self.db.session.flush()
            self.db.session.add(self._get_model('TransferRequest')(key=idempotency_key,
                fingerprint=fingerprint, target_product_id=target.id,
                resulting_stock=target.stock, transfer_id=transfer.id))
            accounting = getattr(self.db, 'accounting', None)
            if accounting is not None:
                accounting.post_transfer(transfer)
            self.db.session.commit()
            self.db.session.expire_all()
            return {"success": True, "transfer_id": transfer.id, "product_id": product_id,
                "sku": getattr(target, "sku", None),
                "source_sku": getattr(product, "sku", None),
                "product_code": getattr(target, "product_number", None),
                "product_number": getattr(target, "product_number", None),
                "source_product_code": getattr(product, "product_number", None),
                "source_product_number": getattr(product, "product_number", None),
                "target_product_id": target.id, "target_branch_id": target_branch_id,
                "product_name": target.name, "quantity_transferred": quantity,
                "new_stock_level": target.stock, "transferred_from": transferred_from}
        except Exception as exc:
            self.db.session.rollback()
            from accounting import AccountingError
            if isinstance(exc, AccountingError):
                return {"error": exc.message}
            return {"error": "Failed to transfer warehouse stock"}
        
    def get_sales_trends(
        self,
        days: int = 30,
        product_id: int = None,
        top_n: int = 10,
        all_time: bool = False,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
        all_branches: bool = False,
    ) -> Dict[str, Any]:
        """Gross product sales, scoped through Sale (active branch by default, or target/all branches)."""
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, all_branches)
        if berr:
            return berr
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        Sale = self._get_model('Sale')
        SaleItem = self._get_model('SaleItem')
        Product = self._get_model('Product')

        if not isinstance(all_time, bool):
            return {"error": "all_time must be a boolean"}
        if not all_time and (type(days) is not int or not 1 <= days <= 3650):
            return {"error": "days must be an integer from 1 to 3650"}
        if type(top_n) is not int or not 1 <= top_n <= 100:
            return {"error": "top_n must be an integer from 1 to 100"}
        if product_id is not None and (type(product_id) is not int or product_id < 1):
            return {"error": "product_id must be a positive integer"}

        from sqlalchemy import func
        quantity = func.sum(SaleItem.quantity)
        query = self.db.session.query(
            SaleItem.product_id, Product.name,
            quantity.label('total_quantity'),
            func.sum(SaleItem.price * SaleItem.quantity).label('total_revenue'),
            func.count(func.distinct(Sale.id)).label('sale_count'),
        ).select_from(SaleItem).join(Sale, SaleItem.sale_id == Sale.id).outerjoin(
            Product, SaleItem.product_id == Product.id)
        query = self._apply_read_branch_filter(query, Sale, target_bid, is_all)
        if not all_time:
            query = query.filter(Sale.date >= datetime.utcnow() - timedelta(days=days))
        if product_id is not None:
            query = query.filter(SaleItem.product_id == product_id)
        unknown = query.filter(Product.id.is_(None)).with_entities(
            quantity.label('total_quantity'),
            func.sum(SaleItem.price * SaleItem.quantity).label('total_revenue'),
            func.count(func.distinct(Sale.id)).label('sale_count'),
        ).one()
        ranked = query.filter(Product.id.isnot(None)).group_by(SaleItem.product_id, Product.name)
        total_products = ranked.count()
        rows = ranked.order_by(quantity.desc(), SaleItem.product_id.asc()).limit(top_n).all()
        sku_by_id = {}
        if hasattr(Product, "sku") and rows:
            sku_by_id = dict(self.db.session.query(Product.id, Product.sku).filter(
                Product.id.in_([row.product_id for row in rows])).all())
        pn_by_id = {}
        if hasattr(Product, "product_number") and rows:
            pn_by_id = dict(self.db.session.query(Product.id, Product.product_number).filter(
                Product.id.in_([row.product_id for row in rows])).all())
        branch_by_pid = {}
        bmap = self._branch_name_map() if (is_all or explicit) else {}
        if (is_all or explicit) and rows:
            branch_by_pid = dict(self.db.session.query(Product.id, Product.branch_id).filter(
                Product.id.in_([row.product_id for row in rows])).all())
        top_rows = []
        for row in rows:
            item = {
                "product_id": row.product_id, "product_name": row.name or "Unknown (deleted product)",
                "sku": sku_by_id.get(row.product_id),
                "product_code": pn_by_id.get(row.product_id),
                "product_number": pn_by_id.get(row.product_id),
                "total_quantity": row.total_quantity,
                "total_revenue": money_plain(row.total_revenue or 0),
                "sale_count": row.sale_count,
            }
            if is_all or explicit:
                p_bid = branch_by_pid.get(row.product_id)
                item["branch_id"] = p_bid
                if p_bid in bmap:
                    item["branch_name"] = bmap[p_bid]
            top_rows.append(item)
        return self._scope({
            "period": "all_time" if all_time else "rolling_days",
            "period_days": None if all_time else days,
            "ranking_basis": "gross_units_sold",
            "revenue_basis": "gross_line_revenue_before_returns_and_tax",
            "total_products_sold": total_products,
            "unknown_product_sales": {
                "total_quantity": unknown.total_quantity or 0,
                "total_revenue": money_plain(unknown.total_revenue or 0),
                "sale_count": unknown.sale_count,
            },
            "top_selling_products": top_rows,
        }, target_bid, all_branches=is_all, branch_name=target_bname, explicit_branch=explicit)

    def get_product_details(
        self,
        product_id: int = None,
        barcode: str = None,
        sku: str = None,
        product_number: str = None,
        product_code: str = None,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Get detailed product information (active branch by default, or any specified branch)."""
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, False)
        if berr:
            return berr
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        Product = self._get_model('Product')
        product_number, code_err = self._resolve_product_code_arg(product_code, product_number)
        if code_err:
            return code_err

        if sku is not None:
            if not isinstance(sku, str) or not sku.strip() or len(sku.strip()) > 100:
                return {"error": "sku must be a nonblank string of at most 100 characters"}
            sku_column = getattr(Product, 'sku', None)
            if sku_column is None:
                return {"error": "Product not found"}
            matches = self._apply_read_branch_filter(Product.query.filter(
                self.db.func.lower(sku_column) == sku.strip().lower()), Product, target_bid, is_all)
            if product_id is not None:
                matches = matches.filter_by(id=product_id)
            if barcode is not None:
                matches = matches.filter_by(barcode=barcode)
            if product_number is not None:
                if not isinstance(product_number, str) or not product_number.strip() or len(product_number.strip()) > 100:
                    return {"error": "product_number must be a nonblank string of at most 100 characters"}
                pn_column = getattr(Product, 'product_number', None)
                if pn_column is None:
                    return {"error": "Product not found"}
                matches = matches.filter(self.db.func.lower(pn_column) == product_number.strip().lower())
            matches = matches.all()
            if len(matches) > 1:
                return {"error": "SKU is ambiguous across branches; select an active branch or provide product_id"}
            product = matches[0] if matches else None
        elif product_number is not None:
            if not isinstance(product_number, str) or not product_number.strip() or len(product_number.strip()) > 100:
                return {"error": "product_number must be a nonblank string of at most 100 characters"}
            pn_column = getattr(Product, 'product_number', None)
            if pn_column is None:
                return {"error": "Product not found"}
            matches = self._apply_read_branch_filter(Product.query.filter(
                self.db.func.lower(pn_column) == product_number.strip().lower()), Product, target_bid, is_all)
            if product_id is not None:
                matches = matches.filter_by(id=product_id)
            if barcode is not None:
                matches = matches.filter_by(barcode=barcode)
            matches = matches.all()
            if len(matches) > 1:
                return {"error": "Product code is ambiguous across branches; select an active branch or provide product_id"}
            product = matches[0] if matches else None
        elif product_id:
            product = self._apply_read_branch_filter(Product.query.filter_by(id=product_id), Product, target_bid, is_all).first()
        elif barcode:
            product = self._apply_read_branch_filter(Product.query.filter_by(barcode=barcode), Product, target_bid, is_all).first()
        else:
            return {"error": "Either product_id, barcode, sku or product_code must be provided"}

        if not product:
            return {"error": "Product not found"}

        if trusted_tool_context(self.context).get('role') in ('cashier', 'staff'):
            return self._scope({
                'product_id': product.id, 'name': product.name,
                'barcode': product.barcode, 'sku': getattr(product, 'sku', None),
                'product_code': getattr(product, 'product_number', None),
                'product_number': getattr(product, 'product_number', None), 'category': product.category,
                'price': money_str(product.price or 0), 'stock': product.stock or 0,
                'tax_rate': float(product.tax_rate or 0),
            }, target_bid, branch_name=target_bname, explicit_branch=explicit)

        supplier_prices = []
        for sp in product.supplier_prices:
            supplier_prices.append({
                "supplier_id": sp.supplier_id,
                "supplier_name": sp.supplier.name if sp.supplier else None,
                "agreed_price": money_str(sp.agreed_price),
                "valid_to": sp.valid_to.isoformat() if sp.valid_to else None
            })

        cat_path, top_group = self._category_path_and_group(product)
        payload = {
            "product_id": product.id,
            "name": product.name,
            "sku": getattr(product, "sku", None),
            "product_code": getattr(product, "product_number", None),
            "product_number": getattr(product, "product_number", None),
            "barcode": product.barcode,
            "category": product.category,
            "category_path": cat_path,
            "top_level_category": top_group,
            "price": money_str(product.price or 0),
            "cost": money_str(product.cost or 0),
            "stock": product.stock or 0,
            "reorder_point": product.reorder_point or 0,
            "reorder_quantity": product.reorder_quantity or 0,
            "reorder_enabled": product.reorder_enabled,
            "tax_rate": float(product.tax_rate or 0),
            "supplier_prices": supplier_prices,
        }
        if explicit:
            payload["branch_id"] = getattr(product, "branch_id", target_bid)
            if target_bname:
                payload["branch_name"] = target_bname
        return payload

    def suggest_reorder_quantities(
        self,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
        all_branches: bool = False,
    ) -> Dict[str, Any]:
        """Analyze and suggest optimal reorder quantities based on sales trends."""
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, all_branches)
        if berr:
            return berr
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        Product = self._get_model('Product')
        SaleItem = self._get_model('SaleItem')
        Sale = self._get_model('Sale')

        low_stock = self.get_low_stock_items(branch_id=branch_id, branch_name=branch_name, all_branches=all_branches)
        if low_stock.get("error"):
            return low_stock

        suggestions = []
        from_date = datetime.utcnow() - timedelta(days=30)

        for item in low_stock.get('items', []):
            product_id = item['product_id']
            product = self._apply_read_branch_filter(Product.query.filter_by(id=product_id), Product, target_bid, is_all).first()
            if not product:
                continue
            item_bid = getattr(product, "branch_id", target_bid)
            sale_q = SaleItem.query.join(Sale).filter(
                SaleItem.product_id == product_id,
                Sale.date >= from_date,
            )
            if item_bid is not None:
                sale_q = sale_q.filter(Sale.branch_id == item_bid)
            sales = sale_q.all()

            total_sold = sum(s.quantity for s in sales)
            daily_velocity = total_sold / 30 if total_sold > 0 else 0.1
            reorder_point = product.reorder_point or 10
            suggested_qty = max(int(daily_velocity * 45), reorder_point * 2)
            suggested_qty = ((suggested_qty + 9) // 10) * 10

            row = {
                "product_id": product_id,
                "name": item['name'],
                "sku": item.get("sku"),
                "product_code": item.get("product_code") if item.get("product_code") is not None else item.get("product_number"),
                "product_number": item.get("product_number") if item.get("product_number") is not None else item.get("product_code"),
                "current_stock": item['current_stock'],
                "daily_sales_velocity": round(daily_velocity, 2),
                "suggested_reorder_qty": suggested_qty,
                "unit_cost": item['unit_cost'],
                "estimated_cost": money_str(suggested_qty * money_dec(item['unit_cost']))
            }
            if is_all or explicit:
                row["branch_id"] = item.get("branch_id", item_bid)
                if item.get("branch_name"):
                    row["branch_name"] = item["branch_name"]
            suggestions.append(row)

        out = {
            "analysis_period_days": 30,
            "suggestions": suggestions,
            "total_estimated_cost": money_str(sum((money_dec(s['estimated_cost']) for s in suggestions), Decimal('0')))
        }
        if is_all or explicit:
            return self._scope(out, target_bid, all_branches=is_all, branch_name=target_bname, explicit_branch=explicit)
        return out
        
    def get_supplier_price_for_product(self, product_id: int, supplier_id: int) -> Dict[str, Any]:
        """Get supplier price agreement for a product"""
        SupplierPriceAgreement = self._get_model('SupplierPriceAgreement')
        
        Product = self._get_model('Product')
        Supplier = self._get_model('Supplier')
        product = self._branch_filter(Product.query.filter_by(id=product_id), Product).first()
        supplier = Supplier.query.filter_by(id=supplier_id).first()
        if not product or not supplier:
            return {"has_agreement": False, "message": "Product was not found in the active branch or supplier was not found."}
        agreement = SupplierPriceAgreement.query.filter_by(product_id=product_id, supplier_id=supplier_id).first()
        
        if not agreement:
            return {
                "has_agreement": False,
                "message": "No price agreement found for this product and supplier combination."
            }
            
        return {
            "has_agreement": True,
            "product_id": product_id,
            "supplier_id": supplier_id,
            "agreed_price": money_str(agreement.agreed_price),
            "valid_from": agreement.valid_from.isoformat() if agreement.valid_from else None,
            "valid_to": agreement.valid_to.isoformat() if agreement.valid_to else None
        }

    def get_current_branch_context(self) -> Dict[str, Any]:
        """Return trusted active scope for branch-local tools (procurement/warehouse are shared)."""
        Branch = self._get_model('Branch')
        branch_id = self._branch_id()
        branch = Branch.query.filter_by(id=branch_id, is_active=True).first() if Branch and branch_id else None
        if not branch:
            return {"branch_id": branch_id, "message": "No active branch is available."}
        return {"branch_id": branch.id, "name": branch.name, "code": branch.code, "is_default": bool(branch.is_default)}

    def get_category_summary(
        self,
        active_only: bool = True,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
        all_branches: bool = False,
    ) -> Dict[str, Any]:
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, all_branches)
        if berr:
            return berr
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        Category, Product, Supplier = self._get_model('Category'), self._get_model('Product'), self._get_model('Supplier')
        query = self._apply_read_branch_filter(Category.query, Category, target_bid, is_all)
        if active_only:
            query = query.filter_by(is_active=True)
        categories = query.order_by(Category.sort_order.asc(), Category.name.asc()).all()
        bmap = self._branch_name_map() if (is_all or explicit) else {}
        rows = []
        for category in categories:
            chain, node, seen = [], category, set()
            while node is not None and node.id not in seen and len(chain) < 64:
                seen.add(node.id)
                chain.append(node.name)
                node = node.parent
            chain.reverse()
            c_bid = getattr(category, "branch_id", target_bid)
            prod_q = Product.query.filter_by(category_id=category.id)
            if c_bid is not None:
                prod_q = prod_q.filter(Product.branch_id == c_bid)
            row = {
                "id": category.id, "name": category.name,
                "parent_id": category.parent_id,
                "parent_name": category.parent.name if category.parent else None,
                "path": ' / '.join(chain) or category.name,
                "top_level_category": chain[0] if chain else category.name,
                "depth": max(len(chain) - 1, 0),
                "description": category.description,
                "is_active": bool(category.is_active),
                "product_count": prod_q.count(),
                "supplier_count": Supplier.query.filter_by(category_id=category.id).count(),
            }
            if is_all or explicit:
                row["branch_id"] = c_bid
                if c_bid in bmap:
                    row["branch_name"] = bmap[c_bid]
            rows.append(row)
        return self._scope(
            {"total_categories": len(rows), "categories": rows},
            target_bid, all_branches=is_all, branch_name=target_bname, explicit_branch=explicit,
        )

    def get_promotion_summary(
        self,
        status: str = "all",
        limit: int = 20,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
        all_branches: bool = False,
    ) -> Dict[str, Any]:
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, all_branches)
        if berr:
            return berr
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        Promotion, Product = self._get_model('Promotion'), self._get_model('Product')
        now = datetime.utcnow()
        promo_q = Promotion.query.join(Product)
        if not is_all and target_bid is not None:
            promo_q = promo_q.filter(Product.branch_id == target_bid)
        promotions = promo_q.order_by(Promotion.end_date.asc()).limit(self._limit(limit)).all()
        bmap = self._branch_name_map() if (is_all or explicit) else {}
        rows = []
        for promo in promotions:
            state = 'active' if promo.start_date <= now <= promo.end_date else ('upcoming' if promo.start_date > now else 'expired')
            if status and status.lower() not in ('all', state):
                continue
            p_bid = getattr(promo.product, "branch_id", None) if promo.product else None
            row = {
                "id": promo.id, "product_id": promo.product_id,
                "product_name": promo.product.name if promo.product else None,
                "sku": getattr(promo.product, "sku", None),
                "product_code": getattr(promo.product, "product_number", None),
                "product_number": getattr(promo.product, "product_number", None),
                "discount_type": promo.discount_type, "discount_value": money_str(promo.discount_value or 0),
                "status": state,
                "start_date": promo.start_date.isoformat() if promo.start_date else None,
                "end_date": promo.end_date.isoformat() if promo.end_date else None,
            }
            if is_all or explicit:
                row["branch_id"] = p_bid
                if p_bid in bmap:
                    row["branch_name"] = bmap[p_bid]
            rows.append(row)
        return self._scope(
            {"total_promotions": len(rows), "promotions": rows},
            target_bid, all_branches=is_all, branch_name=target_bname, explicit_branch=explicit,
        )

    def get_customer_summary(
        self,
        query: str = None,
        limit: int = 20,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
        all_branches: bool = False,
    ) -> Dict[str, Any]:
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, all_branches)
        if berr:
            return berr
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        Customer, Debt = self._get_model('Customer'), self._get_model('Debt')
        customers = self._apply_read_branch_filter(Customer.query, Customer, target_bid, is_all)
        if query:
            pattern = f"%{query.strip()}%"
            customers = customers.filter((Customer.name.ilike(pattern)) | (Customer.phone.ilike(pattern)) | (Customer.email.ilike(pattern)))
        bmap = self._branch_name_map() if (is_all or explicit) else {}
        rows = []
        for customer in customers.order_by(Customer.name.asc()).limit(self._limit(limit)).all():
            c_bid = getattr(customer, "branch_id", target_bid)
            debt_q = Debt.query.filter_by(customer_id=customer.id)
            if c_bid is not None:
                debt_q = debt_q.filter_by(branch_id=c_bid)
            balance = sum((money_dec(debt.balance or 0) for debt in debt_q.all()), Decimal('0'))
            row = {"id": customer.id, "name": customer.name, "phone": customer.phone, "email": customer.email, "outstanding_balance": money_str(balance)}
            if is_all or explicit:
                row["branch_id"] = c_bid
                if c_bid in bmap:
                    row["branch_name"] = bmap[c_bid]
            rows.append(row)
        return self._scope(
            {"total_customers": len(rows), "customers": rows},
            target_bid, all_branches=is_all, branch_name=target_bname, explicit_branch=explicit,
        )

    def get_debt_summary(
        self,
        status: str = "all",
        limit: int = 20,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
        all_branches: bool = False,
    ) -> Dict[str, Any]:
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, all_branches)
        if berr:
            return berr
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        Debt = self._get_model('Debt')
        debts = self._apply_read_branch_filter(Debt.query, Debt, target_bid, is_all).order_by(Debt.due_date.asc()).all()
        bmap = self._branch_name_map() if (is_all or explicit) else {}
        rows, totals = [], {"pending": Decimal('0'), "partial": Decimal('0'), "overdue": Decimal('0'), "paid": Decimal('0')}
        now = datetime.utcnow()
        for debt in debts:
            debt_balance = money_dec(debt.balance or 0)
            state = 'paid' if debt_balance <= 0 else ('overdue' if debt.due_date and debt.due_date < now else ('partial' if debt_balance < money_dec(debt.amount or 0) else 'pending'))
            totals[state] += debt_balance
            if status and status.lower() not in ('all', state):
                continue
            if len(rows) < self._limit(limit):
                d_bid = getattr(debt, "branch_id", None)
                row = {
                    "id": debt.id, "customer_name": debt.customer.name if debt.customer else 'Unknown',
                    "balance": money_str(debt_balance), "amount": money_str(debt.amount or 0),
                    "status": state, "due_date": debt.due_date.isoformat() if debt.due_date else None,
                }
                if is_all or explicit:
                    row["branch_id"] = d_bid
                    if d_bid in bmap:
                        row["branch_name"] = bmap[d_bid]
                rows.append(row)
        return self._scope(
            {"totals_by_status": {key: money_str(value) for key, value in totals.items()}, "debts": rows},
            target_bid, all_branches=is_all, branch_name=target_bname, explicit_branch=explicit,
        )

    def get_delivery_summary(
        self,
        stage: str = None,
        priority: str = None,
        limit: int = 20,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
        all_branches: bool = False,
    ) -> Dict[str, Any]:
        error = self._delivery_access_error()
        if error:
            return error
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, all_branches)
        if berr:
            return berr
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        Delivery = self._get_model('Delivery')
        base_deliveries = self._active_deliveries(target_branch_id=target_bid, all_branches=is_all)
        deliveries = base_deliveries
        if stage: deliveries = deliveries.filter_by(stage=stage)
        if priority: deliveries = deliveries.filter_by(priority=priority)
        items = deliveries.order_by(Delivery.created_at.desc()).limit(self._limit(limit)).all()
        stages = {}
        for delivery in base_deliveries.all(): stages[delivery.stage] = stages.get(delivery.stage, 0) + 1
        bmap = self._branch_name_map() if (is_all or explicit) else {}
        rows = []
        for d in items:
            d_bid = getattr(d, "branch_id", None)
            row = {
                "id": d.id, "delivery_number": d.delivery_number,
                "customer_name": d.customer.name if d.customer else None,
                "stage": d.stage, "priority": d.priority,
                "scheduled_at": d.scheduled_at.isoformat() if d.scheduled_at else None,
            }
            if is_all or explicit:
                row["branch_id"] = d_bid
                if d_bid in bmap:
                    row["branch_name"] = bmap[d_bid]
            rows.append(row)
        return self._scope(
            {"stage_counts": stages, "open_high_priority": sum(1 for d in items if d.priority in ('high', 'urgent') and d.stage not in ('delivered', 'cancelled')), "deliveries": rows},
            target_bid, all_branches=is_all, branch_name=target_bname, explicit_branch=explicit,
        )

    def _delivery_operations(self):
        if self.models.get('delivery_operations') is not None:
            return self.models['delivery_operations']
        from flask import current_app
        return current_app.extensions['delivery_operations']

    def _delivery_access_error(self):
        scope = trusted_tool_context(self.context)
        if scope.get('role') not in ('manager', 'boss') or not scope.get('user_id'):
            return {'success': False, 'error': 'Manager or boss access required'}
        if scope.get('branch_id') is None:
            return {'success': False, 'error': 'An active branch is required'}
        # Resolve persisted authorization as well as the trusted caller scope.
        User = self._get_model('User')
        if User is not None:
            actor = self.db.session.get(User, scope['user_id'])
            if not actor or actor.role not in ('manager', 'boss'):
                return {'success': False, 'error': 'Manager or boss access required'}
        return None

    def _active_deliveries(self, target_branch_id: Optional[int] = None, all_branches: bool = False):
        Delivery = self._get_model('Delivery')
        if all_branches:
            q = Delivery.query
        elif target_branch_id is not None and target_branch_id != self._branch_id():
            q = Delivery.query.filter(Delivery.branch_id == target_branch_id)
        else:
            q = self._branch_filter(Delivery.query, Delivery)
        return self._delivery_operations().active_query(q)

    def get_delivery_details(
        self,
        delivery_id: int,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        error = self._delivery_access_error()
        if error:
            return error
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, False)
        if berr:
            return berr
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        delivery = self._active_deliveries(target_branch_id=target_bid, all_branches=is_all).filter_by(id=delivery_id).first()
        if not delivery:
            return {'success': False, 'error': 'Delivery not found in the active branch' if not explicit else f'Delivery not found in branch {target_bname or target_bid}'}
        operations = self._delivery_operations()
        return self._scope({'delivery_id': delivery.id, 'delivery_number': delivery.delivery_number,
            'stage': delivery.stage, **operations.details(delivery),
            'recipient_name': delivery.recipient_name, 'recipient_phone': delivery.recipient_phone,
            'delivery_address': delivery.delivery_address, 'priority': delivery.priority,
            'courier_name': delivery.courier_name, 'courier_phone': delivery.courier_phone,
            'scheduled_at': delivery.scheduled_at.isoformat() if delivery.scheduled_at else None,
            'payment_status': delivery.payment_status,
            'history': [operations.history_item(e) for e in sorted(delivery.events, key=lambda e: e.id)],
            'integration_mode': 'manual_only',
            'proof_upload': 'Upload real photos/signatures through the secure delivery UI; this tool reads metadata only.'},
            target_bid, branch_name=target_bname, explicit_branch=explicit)

    def _delivery_action(self, delivery_id, action, data):
        error = self._delivery_access_error()
        if error:
            return error
        scope = trusted_tool_context(self.context)
        try:
            from sqlalchemy import text
            if self.db.engine.dialect.name == 'sqlite':
                connection = self.db.session.connection()
                if not connection.connection.driver_connection.in_transaction:
                    self.db.session.execute(text('BEGIN IMMEDIATE'))
            delivery = self._active_deliveries().filter_by(id=delivery_id).with_for_update().populate_existing().first()
            if not delivery:
                self.db.session.rollback()
                return {'success': False, 'error': 'Delivery not found in the active branch'}
            previous_stage = delivery.stage
            if action == 'delete' and data.get('confirm') is not True:
                self.db.session.rollback()
                return {'success': False, 'requires_confirmation': True,
                    'delivery_id': delivery_id, 'reason': data.get('reason', ''),
                    'error': 'Confirm delivery history deletion with a reason in a later reply. No refund, restock or sale deletion.'}
            if action == 'delete':
                approval = self.context.get('delivery_delete_approval') or {}
                if approval != {'delivery_id': delivery_id, 'reason': data.get('reason')}:
                    self.db.session.rollback()
                    return {'success': False, 'requires_confirmation': True, 'error': 'Explicit approval for this delivery ID and reason is required'}
            operations = self._delivery_operations()
            if action == 'delete':
                self.context.pop('delivery_delete_approval', None)
            operations.execute_operation(delivery, action, data,
                actor_id=scope['user_id'], branch_id=scope['branch_id'])
            self.db.session.commit()
            result = {'success': True, 'delivery_id': delivery_id, 'action': action,
                'refresh_sections': ['deliveries'], 'integration_mode': 'manual_only'}
            if action == 'stage':
                result.update(previous_stage=previous_stage, new_stage=delivery.stage)
            if action != 'delete':
                result.update(operations.details(delivery))
            return self._scope(result)
        except (ValueError, PermissionError) as error:
            self.db.session.rollback()
            return {'success': False, 'error': str(error)}
        except Exception:
            self.db.session.rollback()
            raise

    def update_delivery_carrier(self, delivery_id: int, carrier_name: str = None,
            tracking_code: str = None, tracking_url: str = None, status: str = None,
            note: str = None) -> Dict[str, Any]:
        return self._delivery_action(delivery_id, 'carrier', {key: value for key, value in
            locals().items() if key not in ('self', 'delivery_id') and value is not None})

    def record_delivery_attempt(self, delivery_id: int, outcome: str, reason: str = None,
            proof_note: str = None) -> Dict[str, Any]:
        return self._delivery_action(delivery_id, 'attempts', {'outcome': outcome,
            'reason': reason, 'proof_note': proof_note})

    def retry_delivery(self, delivery_id: int, scheduled_at: str = None, note: str = None) -> Dict[str, Any]:
        return self._delivery_action(delivery_id, 'retry', {'scheduled_at': scheduled_at, 'note': note})

    def record_delivery_collection(self, delivery_id: int, amount: float, reference: str) -> Dict[str, Any]:
        return self._delivery_action(delivery_id, 'collection', {'amount': amount, 'reference': reference})

    def record_delivery_remittance(self, delivery_id: int, amount: float, reference: str) -> Dict[str, Any]:
        return self._delivery_action(delivery_id, 'remittance', {'amount': amount, 'reference': reference})

    def delete_delivery_record(self, delivery_id: int, confirm: bool = False, reason: str = '') -> Dict[str, Any]:
        return self._delivery_action(delivery_id, 'delete', {'confirm': confirm, 'reason': reason})

    def get_return_exchange_summary(
        self,
        mode: str = None,
        limit: int = 20,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
        all_branches: bool = False,
    ) -> Dict[str, Any]:
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, all_branches)
        if berr:
            return berr
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        ReturnExchange, Sale = self._get_model('ReturnExchange'), self._get_model('Sale')
        query = ReturnExchange.query.join(Sale, ReturnExchange.original_sale_id == Sale.id)
        if not is_all and target_bid is not None:
            query = query.filter(Sale.branch_id == target_bid)
        if mode: query = query.filter(ReturnExchange.mode == mode)
        workflows = query.order_by(ReturnExchange.created_at.desc()).limit(self._limit(limit)).all()
        bmap = self._branch_name_map() if (is_all or explicit) else {}
        rows = []
        for w in workflows:
            w_bid = getattr(w, "branch_id", None)
            row = {
                "workflow_id": w.workflow_id, "mode": w.mode,
                "return_total": money_str(w.return_total or 0),
                "exchange_total": money_str(w.exchange_total or 0),
                "refund_amount": money_str(w.refund_amount or 0),
                "collected_amount": money_str(w.collected_amount or 0),
                "created_at": w.created_at.isoformat() if w.created_at else None,
            }
            if is_all or explicit:
                row["branch_id"] = w_bid
                if w_bid in bmap:
                    row["branch_name"] = bmap[w_bid]
            rows.append(row)
        return self._scope(
            {"total_workflows": len(rows), "workflows": rows},
            target_bid, all_branches=is_all, branch_name=target_bname, explicit_branch=explicit,
        )

    def get_warehouse_transfer_history(
        self,
        limit: int = 20,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
        query: Optional[str] = None,
        days: Optional[int] = None,
    ) -> Dict[str, Any]:
        Transfer = self._get_model('WarehouseTransfer')
        Branch = self._get_model('Branch')
        q = Transfer.query
        if branch_id is not None or (branch_name and str(branch_name).strip()):
            target_bid, is_all, _tbname, berr = self._resolve_read_branch(branch_id, branch_name, False)
            if berr:
                return berr
            if not is_all and target_bid is not None:
                q = q.filter(Transfer.branch_id == int(target_bid))
        if days is not None:
            try:
                day_count = max(1, min(int(days), 365))
                q = q.filter(Transfer.created_at >= datetime.utcnow() - timedelta(days=day_count))
            except (TypeError, ValueError):
                pass
        cap = self._limit(limit)
        search_text = (query or '').strip().lower()
        # Fetch more rows when filtering in-memory against JSON snapshot fields
        fetch_limit = min(500, cap * 5) if search_text else cap
        transfers = q.order_by(Transfer.created_at.desc(), Transfer.id.desc()).limit(fetch_limit).all()
        branch_cache: Dict[int, str] = {}
        rows = []
        for t in transfers:
            snap: Dict[str, Any] = {}
            raw_snap = getattr(t, 'history_snapshot', None)
            if raw_snap:
                try:
                    parsed = json.loads(raw_snap)
                    if isinstance(parsed, dict):
                        snap = parsed
                except (TypeError, ValueError):
                    snap = {}
            ref = f"WT-{t.id:08d}"
            product_name = snap.get('product_name') or (t.product.name if t.product else 'Unknown')
            sku = snap.get('sku') if 'sku' in snap else getattr(t.product, 'sku', None)
            product_code = snap.get('product_code') if 'product_code' in snap else getattr(t.product, 'product_number', None)
            barcode = snap.get('barcode') if 'barcode' in snap else getattr(t.product, 'barcode', None)
            target_branch_name = snap.get('target_branch_name')
            if not target_branch_name and t.branch_id is not None and Branch is not None:
                if t.branch_id not in branch_cache:
                    b = self.db.session.get(Branch, t.branch_id)
                    branch_cache[t.branch_id] = b.name if b else 'Unknown'
                target_branch_name = branch_cache[t.branch_id]
            performed_by = snap.get('performed_by') if 'performed_by' in snap else (t.performer.username if t.performer else None)
            batch_id = getattr(t, 'transfer_batch_id', None)
            if search_text:
                haystack = ' '.join(str(v or '') for v in (
                    ref, batch_id, t.batch_number, product_name, sku, product_code, barcode, target_branch_name
                )).lower()
                if search_text not in haystack:
                    continue
            rows.append({
                "id": t.id,
                "reference": ref,
                "transfer_batch_id": batch_id,
                "target_branch_id": t.branch_id,
                "target_branch_name": target_branch_name,
                "product_name": product_name,
                "sku": sku,
                "product_code": product_code,
                "product_number": product_code,
                "barcode": barcode,
                "category": snap.get('category') or None,
                "unit": snap.get('unit') or None,
                "quantity": t.quantity,
                "batch_number": t.batch_number,
                "performed_by": performed_by,
                "notes": getattr(t, 'notes', None),
                "created_at": t.created_at.isoformat() if t.created_at else None,
            })
            if len(rows) >= cap:
                break
        return {"total_transfers": len(rows), "transfers": rows}

    def get_sales_summary(
        self,
        days: int = 30,
        limit: int = 10,
        all_time: bool = False,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
        all_branches: bool = False,
    ) -> Dict[str, Any]:
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, all_branches)
        if berr:
            return berr
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        Sale = self._get_model('Sale')
        if not isinstance(all_time, bool):
            return {"error": "all_time must be a boolean"}
        try: days = max(1, min(int(days), 365))
        except (TypeError, ValueError): days = 30
        query = self._apply_read_branch_filter(Sale.query, Sale, target_bid, is_all)
        if not all_time:
            query = query.filter(Sale.date >= datetime.utcnow() - timedelta(days=days))
        sales = query.order_by(Sale.date.desc()).all()
        bmap = self._branch_name_map() if (is_all or explicit) else {}
        methods = {}
        by_branch: Dict[Any, Dict[str, Any]] = {}
        for sale in sales:
            breakdown = None
            try:
                breakdown = json.loads(sale.payment_breakdown) if sale.payment_breakdown else None
            except (TypeError, ValueError):
                breakdown = None
            if isinstance(breakdown, dict):
                for method, amount in breakdown.items():
                    methods[method] = methods.get(method, Decimal('0')) + money_dec(amount)
            else:
                method = sale.payment_method or 'unknown'
                methods[method] = methods.get(method, Decimal('0')) + money_dec(sale.total or 0)
            if is_all:
                s_bid = getattr(sale, "branch_id", None)
                entry = by_branch.setdefault(s_bid, {
                    "branch_id": s_bid,
                    "branch_name": bmap.get(s_bid, f"Branch #{s_bid}" if s_bid is not None else "Unassigned"),
                    "transaction_count": 0,
                    "total_sales": Decimal('0'),
                })
                entry["transaction_count"] += 1
                entry["total_sales"] += money_dec(sale.total or 0)
        recent = []
        for sale in sales[:self._limit(limit, 10)]:
            breakdown = None
            try:
                breakdown = json.loads(sale.payment_breakdown) if sale.payment_breakdown else None
            except (TypeError, ValueError):
                breakdown = None
            s_bid = getattr(sale, "branch_id", None)
            item = {
                "transaction_id": sale.transaction_id,
                "total": money_str(sale.total or 0),
                "tax": money_str(sale.tax or 0),
                "rounding_adjustment": money_str(getattr(sale, 'rounding_adjustment', 0) or 0),
                "payment_method": sale.payment_method,
                "payment_breakdown": breakdown if isinstance(breakdown, dict) else None,
                "date": sale.date.isoformat() if sale.date else None,
            }
            if is_all or explicit:
                item["branch_id"] = s_bid
                if s_bid in bmap:
                    item["branch_name"] = bmap[s_bid]
            recent.append(item)
        payload = {
            "period": "all_time" if all_time else "rolling_days",
            "period_days": None if all_time else days,
            "transaction_count": len(sales),
            "total_sales": money_str(sum((money_dec(s.total or 0) for s in sales), Decimal('0'))),
            "total_tax": money_str(sum((money_dec(s.tax or 0) for s in sales), Decimal('0'))),
            "total_rounding_adjustment": money_str(sum((money_dec(getattr(s, 'rounding_adjustment', 0) or 0) for s in sales), Decimal('0'))),
            "payment_method_totals": {key: money_str(value) for key, value in methods.items()},
            "recent_sales": recent,
        }
        if is_all:
            payload["by_branch"] = [
                {
                    "branch_id": v["branch_id"],
                    "branch_name": v["branch_name"],
                    "transaction_count": v["transaction_count"],
                    "total_sales": money_str(v["total_sales"]),
                }
                for v in sorted(by_branch.values(), key=lambda x: (-x["total_sales"], str(x["branch_name"])))
            ]
        return self._scope(payload, target_bid, all_branches=is_all, branch_name=target_bname, explicit_branch=explicit)
        
    # ==================================================================
    # WRITE TOOLS (mutates=True). Pattern: validate all inputs, scope
    # branch-local lookups via self._branch_filter (procurement is shared), return
    # {"success": True, ...} or {"error": ...} with audit info, and
    # serialize money as plain 2-decimal strings via money_plain().
    # ==================================================================

    # ------------------------------------------------------------------
    # Report delivery (email + schedules)
    # ------------------------------------------------------------------

    def _report_service(self):
        service = (self.models or {}).get('report_scheduler')
        if service is None:
            return None, {"error": "Report delivery is unavailable in this process."}
        return service, None

    def _report_scope(self):
        scope = trusted_tool_context(self.context)
        return {'user_id': scope.get('user_id'), 'role': scope.get('role'),
                'branch_id': scope.get('branch_id')}

    @staticmethod
    def _report_error(exc):
        return getattr(exc, 'message', None) or str(exc) or 'Report delivery failed.'

    def get_email_delivery_status(self) -> Dict[str, Any]:
        """Whether report email is configured, and what can be sent to whom."""
        service, error = self._report_service()
        if error:
            return error
        try:
            mail = service.mail_status()
            status = service.status(self._report_scope())
        except Exception as exc:
            return {"error": self._report_error(exc)}
        configured = bool(mail.get('configured'))
        return {
            "email_configured": configured,
            "sender": mail.get('sender') or '',
            "timezone": status.get('timezone'),
            "reports": service.kinds(),
            "recipients": list(service.recipients),
            "scheduled_reports": status.get('active', 0),
            "next_scheduled_run": status.get('next_run', ''),
            "message": ("Email delivery is ready. I can email a report now or schedule it."
                        if configured else
                        "Email is not configured yet. A manager must save the Resend SMTP "
                        "settings before I can send reports."),
        }

    def email_report(self, report: str, recipient: str = "me", custom_recipients=None,
                     delivery_format: str = "xlsx", note: str = "", params: Dict = None,
                     notify_when_empty: bool = True) -> Dict[str, Any]:
        """Generate a report and email it immediately."""
        service, error = self._report_service()
        if error:
            return error
        try:
            result = service.send_now(
                self._report_scope(), report, recipient=recipient,
                custom_recipients=custom_recipients, delivery_format=delivery_format,
                note=note, params=params, notify_when_empty=notify_when_empty)
        except Exception as exc:
            return {"error": self._report_error(exc)}
        if result.get('status') == 'sent':
            result['message'] = (
                f"Emailed the {result.get('title', report)} to "
                f"{', '.join(result.get('recipients') or [])} "
                f"({len(result.get('attachments') or [])} attachment(s), "
                f"{result.get('rows', 0)} row(s)).")
        return result

    def schedule_report(self, report: str, send_time: str = "09:00", frequency: str = "daily",
                        weekday: str = None, recipient: str = "me", custom_recipients=None,
                        delivery_format: str = "xlsx", note: str = "", params: Dict = None,
                        notify_when_empty: bool = True) -> Dict[str, Any]:
        """Save a recurring report email."""
        service, error = self._report_service()
        if error:
            return error
        try:
            return service.create(
                self._report_scope(), report, send_time=send_time, frequency=frequency,
                weekday=weekday, recipient=recipient, custom_recipients=custom_recipients,
                delivery_format=delivery_format, note=note, params=params,
                notify_when_empty=notify_when_empty)
        except Exception as exc:
            return {"error": self._report_error(exc)}

    def list_scheduled_reports(self, include_disabled: bool = False) -> Dict[str, Any]:
        """Scheduled report emails for this user (managers see their branch)."""
        service, error = self._report_service()
        if error:
            return error
        try:
            return service.list_tasks(self._report_scope(), include_disabled=include_disabled)
        except Exception as exc:
            return {"error": self._report_error(exc)}

    def update_scheduled_report(self, task_id: int, send_time: str = None,
                                frequency: str = None, weekday: str = None,
                                recipient: str = None, custom_recipients=None,
                                delivery_format: str = None, report: str = None,
                                note: str = None, notify_when_empty: bool = None,
                                enabled: bool = None) -> Dict[str, Any]:
        """Change an existing schedule."""
        service, error = self._report_service()
        if error:
            return error
        changes = {key: value for key, value in {
            'send_time': send_time, 'frequency': frequency, 'weekday': weekday,
            'recipient': recipient, 'custom_recipients': custom_recipients,
            'delivery_format': delivery_format, 'report_kind': report, 'note': note,
            'notify_when_empty': notify_when_empty, 'enabled': enabled,
        }.items() if value is not None}
        if not changes:
            return {"error": "Tell me what to change: time, frequency, weekday, format, "
                             "recipient, report or note."}
        try:
            return service.update(self._report_scope(), task_id, **changes)
        except Exception as exc:
            return {"error": self._report_error(exc)}

    def cancel_scheduled_report(self, task_id: int, reason: str = None) -> Dict[str, Any]:
        """Stop a schedule permanently."""
        service, error = self._report_service()
        if error:
            return error
        try:
            return service.cancel(self._report_scope(), task_id, reason=reason or '')
        except Exception as exc:
            return {"error": self._report_error(exc)}

    def send_test_email(self, to: str, note: str = "") -> Dict[str, Any]:
        """Send one test message so delivery can be checked end to end."""
        service, error = self._report_service()
        if error:
            return error
        try:
            return service.send_test(self._report_scope(), to, note=note)
        except Exception as exc:
            return {"error": self._report_error(exc)}

    def upsert_product(self, name: str, price, cost=None, tax_rate=0.0, stock: int = None,
                       category: str = None, reorder_point: int = 10,
                       reorder_quantity: int = 50, barcode: str = None,
                       product_id: int = None, sku: str = None,
                       product_number: str = None, product_code: str = None) -> Dict[str, Any]:
        """Create a product or update an existing one (manager only)."""
        Product = self._get_model('Product')
        Category = self._get_model('Category')
        product_number, code_err = self._resolve_product_code_arg(product_code, product_number)
        if code_err:
            return code_err
        normalized_sku, error = self._validate_sku(sku, product_id)
        if error:
            return error
        normalized_product_number, error = self._validate_product_number(product_number, product_id)
        if error:
            return error
        if not isinstance(name, str) or not name.strip():
            return {"error": "Product name is required"}
        name = name.strip()
        price_dec = money_dec(price)
        if price_dec < 0:
            return {"error": "Price must be >= 0"}
        cost_dec = money_dec(cost) if cost is not None else None
        if cost_dec is not None and cost_dec < 0:
            return {"error": "Cost must be >= 0"}
        try:
            tax_rate_val = float(tax_rate)
        except (TypeError, ValueError):
            return {"error": "tax_rate must be a number between 0 and 100"}
        if not (0 <= tax_rate_val <= 100):
            return {"error": "tax_rate must be between 0 and 100"}
        try:
            stock_val = int(stock) if stock is not None else None
            reorder_point_val = int(reorder_point)
            reorder_quantity_val = int(reorder_quantity)
        except (TypeError, ValueError):
            return {"error": "stock, reorder_point and reorder_quantity must be integers"}
        if ((stock_val is not None and stock_val < 0)
                or reorder_point_val < 0 or reorder_quantity_val < 0):
            return {"error": "stock, reorder_point and reorder_quantity must be >= 0"}

        if barcode is not None:
            if not isinstance(barcode, str):
                return {"error": "barcode must be a string"}
            barcode = barcode.strip() or None
            if barcode:
                duplicate_query = self._branch_filter(Product.query.filter_by(barcode=barcode), Product)
                if product_id is not None:
                    duplicate_query = duplicate_query.filter(Product.id != product_id)
                if duplicate_query.first():
                    return {"error": "Barcode already exists in the active branch"}

        category_record = None
        if category is not None and str(category).strip():
            category_record = self._branch_filter(Category.query.filter(
                self.db.func.lower(Category.name) == str(category).strip().lower()
            ), Category).first()
            if not category_record:
                return {"error": f"Category '{category}' not found in the active branch"}

        changed_fields = ["name", "price", "cost", "tax_rate", "category",
                          "reorder_point", "reorder_quantity", "barcode"]
        product = None
        if product_id is not None:
            product = self._branch_filter(Product.query.filter_by(id=product_id), Product).first()
            if not product:
                return {"error": f"Product with ID {product_id} not found in the active branch"}
        else:
            duplicate = self._branch_filter(Product.query.filter_by(name=name), Product).first()
            if duplicate:
                return {"error": f"A product named '{name}' already exists in the active branch (ID {duplicate.id})"}

        accounting = getattr(self.db, 'accounting', None)
        accounting_active = False
        if accounting is not None:
            try:
                accounting.write_lock()
                accounting_active = accounting.config() is not None
            except AccountingError as exc:
                self.db.session.rollback()
                return {"error": str(exc)}
            except OperationalError:
                self.db.session.rollback()
                return {"error": "Product changes are busy. Reload before retrying."}
        previous_stock = int(product.stock or 0) if product is not None else 0
        target_stock = stock_val if stock_val is not None else previous_stock
        if stock_val is not None:
            changed_fields.append("stock")

        if product is not None:
            product.name = name
            product.price = float(price_dec)
            product.cost = float(cost_dec) if cost_dec is not None else product.cost
            product.tax_rate = tax_rate_val
            if not accounting_active:
                product.stock = target_stock
            if category is not None:
                product.category_id = category_record.id if category_record else None
                product.category = category_record.name if category_record else None
            product.reorder_point = reorder_point_val
            product.reorder_quantity = reorder_quantity_val
            product.barcode = barcode if barcode is not None else product.barcode
            created = False
        else:
            product = Product(
                name=name,
                price=float(price_dec),
                cost=float(cost_dec) if cost_dec is not None else None,
                tax_rate=tax_rate_val,
                stock=0 if accounting_active else target_stock,
                category=category_record.name if category_record else None,
                category_id=category_record.id if category_record else None,
                reorder_point=reorder_point_val,
                reorder_quantity=reorder_quantity_val,
                barcode=barcode,
                branch_id=self._branch_id()
            )
            self.db.session.add(product)
            created = True
        if sku is not None:
            product.sku = normalized_sku
            changed_fields.append("sku")
        if product_number is not None:
            product.product_number = normalized_product_number
            changed_fields.append("product_number")
        try:
            self.db.session.flush()
            if accounting_active and target_stock != previous_stock:
                accounting.adjust_inventory({
                    'key': 'ai-product-upsert:' + uuid.uuid4().hex,
                    'location_id': accounting.location(product.branch_id).id,
                    'product_id': product.id,
                    'quantity': target_stock - previous_stock,
                    'unit_cost': str(product.cost) if target_stock > previous_stock else None,
                    'date': datetime.now(pytz.timezone('Asia/Yangon')).date().isoformat(),
                    'reason': 'AI product stock level update',
                })
            self.db.session.commit()
        except AccountingError as exc:
            self.db.session.rollback()
            return {"error": str(exc)}
        except IntegrityError:
            self.db.session.rollback()
            return {"error": "Failed to save product; check for a duplicate barcode, SKU or product number in the active branch"}
        except OperationalError:
            self.db.session.rollback()
            return {"error": "Product changes are busy. Reload before retrying."}
        except Exception as exc:
            self.db.session.rollback()
            return {"error": f"Failed to save product: {exc}"}
        return {
            "success": True,
            "created": created,
            "product_id": product.id,
            "product_name": product.name,
            "sku": getattr(product, "sku", None),
            "product_code": getattr(product, "product_number", None),
            "product_number": getattr(product, "product_number", None),
            "changed_fields": changed_fields,
            "price": money_plain(product.price),
            "cost": money_plain(product.cost or 0),
            "stock": int(product.stock or 0),
            "reorder_point": int(product.reorder_point or 0),
            "reorder_quantity": int(product.reorder_quantity or 0)
        }

    def update_product(self, product_id: int, name: str = None, barcode: str = None,
                       category: str = None, price=None, cost=None, tax_rate=None,
                       reorder_point: int = None, reorder_quantity: int = None,
                       reorder_enabled: bool = None, sku: str = None,
                       product_number: str = None, product_code: str = None) -> Dict[str, Any]:
        """Edit one product in place; every field you do not pass keeps its value."""
        Product = self._get_model('Product')
        Category = self._get_model('Category')
        if isinstance(product_id, bool) or not isinstance(product_id, int) or product_id <= 0:
            return {"error": "product_id must be a positive integer"}
        product = self._branch_filter(Product.query.filter_by(id=product_id), Product).first()
        if not product:
            return {"error": f"Product with ID {product_id} not found in the active branch"}
        product_number, code_err = self._resolve_product_code_arg(product_code, product_number)
        if code_err:
            return code_err
        normalized_sku, error = self._validate_sku(sku, product_id)
        if error:
            return error
        normalized_product_number, error = self._validate_product_number(product_number, product_id)
        if error:
            return error
        fields = {"name": name, "barcode": barcode, "sku": sku, "product_code": product_number,
                  "category": category, "price": price,
                  "cost": cost, "tax_rate": tax_rate, "reorder_point": reorder_point,
                  "reorder_quantity": reorder_quantity, "reorder_enabled": reorder_enabled}
        if all(value is None for value in fields.values()):
            return {"error": "Tell me which field to change: name, barcode, sku, product_code, category, price, "
                             "cost, tax_rate, reorder_point, reorder_quantity or reorder_enabled"}

        changed = []
        if name is not None:
            new_name = str(name).strip()
            if not new_name:
                return {"error": "Product name cannot be empty"}
            duplicate = self._branch_filter(Product.query.filter(
                self.db.func.lower(Product.name) == new_name.lower(),
                Product.id != product.id), Product).first()
            if duplicate:
                return {"error": f"Another product is already named '{new_name}' "
                                 f"(ID {duplicate.id})"}
            if new_name != product.name:
                product.name = new_name
                changed.append("name")

        if barcode is not None:
            new_code = str(barcode).strip() or None
            if new_code:
                clash = self._branch_filter(
                    Product.query.filter_by(barcode=new_code), Product).filter(
                    Product.id != product.id).first()
                if clash:
                    return {"error": f"Barcode '{new_code}' is already used by "
                                     f"product {clash.id}"}
            if new_code != product.barcode:
                product.barcode = new_code
                changed.append("barcode")

        if category is not None:
            label = str(category).strip()
            if label:
                record = self._branch_filter(Category.query.filter(
                    self.db.func.lower(Category.name) == label.lower()), Category).first()
                if not record:
                    return {"error": f"Category '{label}' not found in the active branch"}
                if product.category_id != record.id or product.category != record.name:
                    product.category_id = record.id
                    product.category = record.name
                    changed.append("category")
            elif product.category_id or product.category:
                product.category_id = None
                product.category = None
                changed.append("category")

        if price is not None:
            price_dec = money_dec(price)
            if price_dec < 0:
                return {"error": "price must be >= 0"}
            if money_dec(product.price or 0) != price_dec:
                product.price = float(price_dec)
                changed.append("price")

        if cost is not None:
            cost_dec = money_dec(cost)
            if cost_dec < 0:
                return {"error": "cost must be >= 0"}
            product.cost = float(cost_dec)
            changed.append("cost")

        if tax_rate is not None:
            try:
                rate = float(tax_rate)
            except (TypeError, ValueError):
                return {"error": "tax_rate must be a number between 0 and 100"}
            if not 0 <= rate <= 100:
                return {"error": "tax_rate must be between 0 and 100"}
            product.tax_rate = rate
            changed.append("tax_rate")

        for field in ("reorder_point", "reorder_quantity"):
            value = fields[field]
            if value is None:
                continue
            try:
                number = int(value)
            except (TypeError, ValueError):
                return {"error": f"{field} must be an integer"}
            if number < 0:
                return {"error": f"{field} must be >= 0"}
            setattr(product, field, number)
            changed.append(field)

        if reorder_enabled is not None:
            product.reorder_enabled = bool(reorder_enabled)
            changed.append("reorder_enabled")

        if sku is not None and normalized_sku != getattr(product, 'sku', None):
            product.sku = normalized_sku
            changed.append("sku")
        if product_number is not None and normalized_product_number != getattr(product, 'product_number', None):
            product.product_number = normalized_product_number
            changed.append("product_number")
        if not changed:
            return {"success": True, "product_id": product.id,
                    "product_name": product.name, "sku": getattr(product, 'sku', None),
                    "product_code": getattr(product, 'product_number', None),
                    "product_number": getattr(product, 'product_number', None), "changed": [],
                    "message": f"Nothing to change: '{product.name}' already matches."}
        try:
            self.db.session.commit()
        except Exception:
            self.db.session.rollback()
            return {"error": "Failed to save product; check for a duplicate barcode, SKU or product number in the active branch"}
        if changed == ["name"]:
            message = f"Renamed product {product.id} to '{product.name}'."
        else:
            message = f"Updated '{product.name}' ({', '.join(changed)})."
        return {"success": True, "product_id": product.id, "product_name": product.name,
                "sku": getattr(product, "sku", None),
                "product_code": getattr(product, "product_number", None),
                "product_number": getattr(product, "product_number", None),
                "barcode": product.barcode, "category": product.category,
                "price": money_plain(product.price or 0),
                "cost": money_plain(product.cost or 0),
                "stock": int(product.stock or 0),
                "changed": changed, "message": message}

    def adjust_product_stock(self, product_id: int, delta: int, reason: str) -> Dict[str, Any]:
        """Apply a signed stock delta with a mandatory audit reason (manager only)."""
        Product = self._get_model('Product')
        try:
            delta_val = int(delta)
        except (TypeError, ValueError):
            return {"error": "delta must be a non-zero integer"}
        if delta_val == 0:
            return {"error": "delta must be a non-zero integer"}
        if not isinstance(reason, str) or not reason.strip():
            return {"error": "A reason for the adjustment is required"}
        product = self._branch_filter(Product.query.filter_by(id=product_id), Product).first()
        if not product:
            return {"error": f"Product with ID {product_id} not found in the active branch"}
        accounting = getattr(self.db, 'accounting', None)
        accounting_active = False
        if accounting is not None:
            try:
                accounting.write_lock()
                accounting_active = accounting.config() is not None
            except AccountingError as exc:
                self.db.session.rollback()
                return {"error": str(exc)}
            except OperationalError:
                self.db.session.rollback()
                return {"error": "Product changes are busy. Reload before retrying."}
        old_stock = int(product.stock or 0)
        new_stock = old_stock + delta_val
        if new_stock < 0:
            return {"error": f"Adjustment would result in negative stock ({new_stock}). Current stock: {old_stock}, delta: {delta_val}"}
        try:
            if accounting_active:
                result = accounting.adjust_inventory({
                    'key': 'ai-stock-adjustment:' + uuid.uuid4().hex,
                    'location_id': accounting.location(product.branch_id).id,
                    'product_id': product.id,
                    'quantity': delta_val,
                    'unit_cost': str(product.cost) if delta_val > 0 else None,
                    'date': datetime.now(pytz.timezone('Asia/Yangon')).date().isoformat(),
                    'reason': reason.strip(),
                })
                new_stock = int(result['quantity'])
            else:
                product.stock = new_stock
            self.db.session.commit()
        except AccountingError as exc:
            self.db.session.rollback()
            return {"error": str(exc)}
        except OperationalError:
            self.db.session.rollback()
            return {"error": "Product changes are busy. Reload before retrying."}
        except Exception as exc:
            self.db.session.rollback()
            return {"error": f"Failed to adjust product stock: {exc}"}
        return {
            "success": True,
            "product_id": product.id,
            "product_name": product.name,
            "sku": getattr(product, "sku", None),
            "product_code": getattr(product, "product_number", None),
            "product_number": getattr(product, "product_number", None),
            "previous_stock": old_stock,
            "delta": delta_val,
            "new_stock": new_stock,
            "reason": reason.strip()
        }

    def create_promotion(self, product_id: int, discount_type: str, discount_value,
                         start_date: str, end_date: str) -> Dict[str, Any]:
        """Create a percent or fixed discount promotion (manager only)."""
        Promotion = self._get_model('Promotion')
        Product = self._get_model('Product')
        if discount_type not in ('percent', 'fixed'):
            return {"error": "discount_type must be 'percent' or 'fixed'"}
        value_dec = money_dec(discount_value)
        if value_dec <= 0:
            return {"error": "discount_value must be greater than 0"}
        if discount_type == 'percent' and value_dec > 100:
            return {"error": "percent discount_value must be between 0 and 100"}
        try:
            start_dt = datetime.strptime(str(start_date).strip(), '%Y-%m-%d')
            end_dt = datetime.strptime(str(end_date).strip(), '%Y-%m-%d')
        except (TypeError, ValueError):
            return {"error": "start_date and end_date must be in YYYY-MM-DD format"}
        if end_dt < start_dt:
            return {"error": "end_date must be on or after start_date"}
        product = self._branch_filter(Product.query.filter_by(id=product_id), Product).first()
        if not product:
            return {"error": f"Product with ID {product_id} not found in the active branch"}
        promotion = Promotion(
            product_id=product.id,
            discount_type=discount_type,
            discount_value=float(value_dec),
            start_date=start_dt,
            end_date=end_dt
        )
        self.db.session.add(promotion)
        self.db.session.commit()
        return {
            "success": True,
            "promotion_id": promotion.id,
            "product_id": product.id,
            "product_name": product.name,
            "sku": getattr(product, "sku", None),
            "product_code": getattr(product, "product_number", None),
            "product_number": getattr(product, "product_number", None),
            "discount_type": discount_type,
            "discount_value": money_plain(value_dec),
            "start_date": start_dt.date().isoformat(),
            "end_date": end_dt.date().isoformat()
        }

    def register_customer(self, name: str, phone: str = None, email: str = None,
                          address: str = None) -> Dict[str, Any]:
        """Register a new customer in the active branch."""
        Customer = self._get_model('Customer')
        if not isinstance(name, str) or not name.strip():
            return {"error": "Customer name is required"}
        name = name.strip()
        if email is not None:
            email = str(email).strip() or None
            if email and '@' not in email:
                return {"error": "email must be a valid email address"}
        customer = Customer(
            name=name,
            phone=str(phone).strip() if phone else None,
            email=email,
            address=str(address).strip() if address else None,
            branch_id=self._branch_id()
        )
        self.db.session.add(customer)
        self.db.session.commit()
        return {
            "success": True,
            "customer_id": customer.id,
            "customer_name": customer.name,
            "phone": customer.phone,
            "email": customer.email,
            "branch_id": self._branch_id()
        }

    def record_debt_payment(self, debt_id: int, amount, notes: str = None,
                            idempotency_key: str = None) -> Dict[str, Any]:
        """Collect an active-branch debt through the shared atomic transaction."""
        from debt_payments import record_debt_payment
        scope = trusted_tool_context(self.context)
        if not scope.get('user_id') or scope.get('branch_id') is None:
            return {"success": False, "error": "Authenticated user and active branch required"}
        payload, status = record_debt_payment(
            self.db, self.models, debt_id, amount, notes=notes,
            idempotency_key=idempotency_key, actor_id=scope['user_id'],
            branch_id=scope['branch_id'])
        if status != 200:
            return {"success": False, "error": payload['message'], "status_code": status}
        return payload

    def update_delivery_stage(self, delivery_id: int, stage: str) -> Dict[str, Any]:
        """Use the same authorized stage transition as the delivery UI."""
        return self._delivery_action(delivery_id, 'stage', {'stage': stage})
    # ------------------------------------------------------------------
    # Additional write tools (Phase A)
    # ------------------------------------------------------------------

    def create_supplier(self, name: str, contact_person: str = None, phone: str = None,
                        email: str = None, address: str = None,
                        category: str = None, category_id: int = None) -> Dict[str, Any]:
        """Create a shared supplier, retaining the active branch as provenance."""
        Supplier = self._get_model('Supplier')
        if not isinstance(name, str) or not name.strip():
            return {"error": "Supplier name is required"}
        name = name.strip()
        duplicate = Supplier.query.filter(self.db.func.lower(Supplier.name) == name.lower()).first()
        if duplicate:
            return {"error": f"A supplier named '{name}' already exists (ID {duplicate.id})"}
        if email is not None:
            email = str(email).strip() or None
            if email and '@' not in email:
                return {"error": "email must be a valid email address"}
        category_record, error = self._supplier_category(category, category_id)
        if error:
            return error
        supplier = Supplier(
            name=name,
            contact_person=str(contact_person).strip() if contact_person else None,
            phone=str(phone).strip() if phone else None,
            email=email,
            address=str(address).strip() if address else None,
            category=category_record.name if category_record else None,
            category_id=category_record.id if category_record else None,
            branch_id=self._branch_id()
        )
        self.db.session.add(supplier)
        self.db.session.commit()
        return {
            "success": True,
            "supplier_id": supplier.id,
            "supplier_name": supplier.name,
            "changed_fields": ["name", "contact_person", "phone", "email", "address", "category"],
            "branch_id": self._branch_id()
        }

    def update_supplier(self, supplier_id: int, contact_person: str = None, phone: str = None,
                        email: str = None, address: str = None, category: str = None,
                        active: bool = None, category_id: int = None) -> Dict[str, Any]:
        """Partially update a supplier; only provided fields change (manager only)."""
        Supplier = self._get_model('Supplier')
        supplier = Supplier.query.filter_by(id=supplier_id).first()
        if not supplier:
            return {"error": f"Supplier with ID {supplier_id} not found"}
        # Validate everything before changing ORM state: failed choices must not
        # be accidentally committed by a later tool in the same session.
        category_record = None
        if category is not None or category_id is not None:
            category_record, error = self._supplier_category(category, category_id)
            if error:
                return error
        if email is not None:
            email = str(email).strip() or None
            if email and '@' not in email:
                return {"error": "email must be a valid email address"}
        changed_fields = []
        if contact_person is not None:
            supplier.contact_person = str(contact_person).strip() or None
            changed_fields.append("contact_person")
        if phone is not None:
            supplier.phone = str(phone).strip() or None
            changed_fields.append("phone")
        if email is not None:
            email_val = str(email).strip() or None
            if email_val and '@' not in email_val:
                return {"error": "email must be a valid email address"}
            supplier.email = email_val
            changed_fields.append("email")
        if address is not None:
            supplier.address = str(address).strip() or None
            changed_fields.append("address")
        if category is not None or category_id is not None:
            supplier.category_id = category_record.id if category_record else None
            supplier.category = category_record.name if category_record else None
            changed_fields.append("category")
        if active is not None:
            supplier.is_active = bool(active)
            changed_fields.append("is_active")
        if not changed_fields:
            return {"error": "No fields provided to update"}
        self.db.session.commit()
        return {
            "success": True,
            "supplier_id": supplier.id,
            "supplier_name": supplier.name,
            "changed_fields": changed_fields
        }

    def update_customer(self, customer_id: int, name: str = None, phone: str = None,
                        email: str = None, address: str = None) -> Dict[str, Any]:
        """Partially update a customer; only provided fields change (manager only)."""
        Customer = self._get_model('Customer')
        customer = self._branch_filter(Customer.query.filter_by(id=customer_id), Customer).first()
        if not customer:
            return {"error": f"Customer with ID {customer_id} not found in the active branch"}
        changed_fields = []
        if name is not None:
            if not str(name).strip():
                return {"error": "Customer name cannot be empty"}
            customer.name = str(name).strip()
            changed_fields.append("name")
        if phone is not None:
            customer.phone = str(phone).strip() or None
            changed_fields.append("phone")
        if email is not None:
            email_val = str(email).strip() or None
            if email_val and '@' not in email_val:
                return {"error": "email must be a valid email address"}
            customer.email = email_val
            changed_fields.append("email")
        if address is not None:
            customer.address = str(address).strip() or None
            changed_fields.append("address")
        if not changed_fields:
            return {"error": "No fields provided to update"}
        self.db.session.commit()
        return {
            "success": True,
            "customer_id": customer.id,
            "customer_name": customer.name,
            "changed_fields": changed_fields
        }

    def create_category(self, name: str, description: str = None, color: str = None,
                        sort_order: int = 0, parent: str = None) -> Dict[str, Any]:
        """Create a new category in the active branch (manager only).

        Note: app.py's Category model has no type/kind column, so optional
        description/color/sort_order are supported instead. Passing the name of
        an existing category in ``parent`` nests this category under it; the
        hierarchy may be as deep as the shop needs (Electronics → iOS → iPhones).
        """
        Category = self._get_model('Category')
        if not isinstance(name, str) or not name.strip():
            return {"error": "Category name is required"}
        name = name.strip()
        duplicate = self._branch_filter(
            Category.query.filter(self.db.func.lower(Category.name) == name.lower()), Category
        ).first()
        if duplicate:
            return {"error": f"A category named '{name}' already exists in the active branch (ID {duplicate.id})"}
        try:
            sort_order_val = int(sort_order)
        except (TypeError, ValueError):
            return {"error": "sort_order must be an integer"}

        parent_category = None
        if parent not in (None, ''):
            parent_name = str(parent).strip()
            parent_category = self._branch_filter(
                Category.query.filter(self.db.func.lower(Category.name) == parent_name.lower()), Category
            ).first()
            if not parent_category:
                return {"error": f"Parent category '{parent_name}' not found in the active branch"}

        category = Category(
            name=name,
            description=str(description).strip() if description else None,
            color=color,
            sort_order=sort_order_val,
            parent_id=parent_category.id if parent_category else None,
            branch_id=self._branch_id()
        )
        self.db.session.add(category)
        self.db.session.commit()
        return {
            "success": True,
            "category_id": category.id,
            "category_name": category.name,
            "parent_id": category.parent_id,
            "parent_name": parent_category.name if parent_category else None,
            "changed_fields": ["name", "description", "color", "sort_order", "parent"],
            "branch_id": self._branch_id()
        }

    def delete_product(self, product_id: int, confirm: bool = False,
                       cascade: bool = False) -> Dict[str, Any]:
        """Delete a product, optionally wiping every catalog record wired to it.

        Manager only. Sales and return/exchange history are always kept (those
        rows are merely unlinked) so reports, receipts, refunds and
        already-returned quantities stay accurate. A product still used by
        other tabs (warehouse, promotions, purchase order lines, supplier
        prices) is only removed after the user confirmed, with cascade=true.
        """
        self.db.session.rollback()
        try:
            self.db.session.execute(text('BEGIN IMMEDIATE'))
        except OperationalError:
            self.db.session.rollback()
            return {"error": "Inventory is busy. Reload before retrying."}
        try:
            return self._delete_product_locked(product_id, confirm, cascade)
        finally:
            self.db.session.rollback()

    def _delete_product_locked(self, product_id, confirm, cascade):
        from purchase_receiving import locked_purchase_order_ids
        Product = self._get_model('Product')
        SaleItem = self._get_model('SaleItem')
        PurchaseOrderItem = self._get_model('PurchaseOrderItem')
        SupplierPriceAgreement = self._get_model('SupplierPriceAgreement')
        WarehouseInventory = self._get_model('WarehouseInventory')
        WarehouseTransfer = self._get_model('WarehouseTransfer')
        Promotion = self._get_model('Promotion')
        ReturnExchangeItem = self._get_model('ReturnExchangeItem')

        product = self._branch_filter(Product.query.filter_by(id=product_id), Product).first()
        if not product:
            return {"error": f"Product with ID {product_id} not found in the active branch"}

        if PurchaseOrderItem.query.filter(PurchaseOrderItem.product_id == product.id,
                PurchaseOrderItem.purchase_order_id.in_(locked_purchase_order_ids(self.models))).first():
            return {"error": "This product is linked to a purchase order with a goods receipt or invoice"}

        returns_count = ReturnExchangeItem.query.filter_by(product_id=product.id).count()

        usage = {
            "warehouse_inventory": WarehouseInventory.query.filter_by(product_id=product.id).count(),
            "warehouse_transfers": WarehouseTransfer.query.filter_by(product_id=product.id).count(),
            "purchase_order_items": PurchaseOrderItem.query.filter_by(product_id=product.id).count(),
            "promotions": Promotion.query.filter_by(product_id=product.id).count(),
            "supplier_price_agreements": SupplierPriceAgreement.query.filter_by(product_id=product.id).count(),
        }
        removable_usage = {key: count for key, count in usage.items() if count}
        sales_history_count = SaleItem.query.filter_by(product_id=product.id).count()

        if removable_usage and not cascade:
            listing = ", ".join(f"{key} x{count}" for key, count in removable_usage.items())
            return {
                "needs_confirmation": True,
                "requires_cascade": True,
                "product_id": product.id,
                "product_name": product.name,
                "sku": getattr(product, "sku", None),
                "product_code": getattr(product, "product_number", None),
                "product_number": getattr(product, "product_number", None),
                "usage": removable_usage,
                "sales_history_count": sales_history_count,
                "error": (
                    f"Product '{product.name}' (ID {product.id}) is still used in other tabs: "
                    f"{listing}. Tell the user exactly that and ask whether to delete the product "
                    "everywhere, then call delete_product again with cascade=true (add confirm=true "
                    "when it has sales history). The sale records are always kept."
                ),
            }

        if sales_history_count and not confirm:
            return {
                "needs_confirmation": True,
                "product_id": product.id,
                "product_name": product.name,
                "sku": getattr(product, "sku", None),
                "product_code": getattr(product, "product_number", None),
                "product_number": getattr(product, "product_number", None),
                "sales_history_count": sales_history_count,
                "error": (
                    f"Product '{product.name}' (ID {product.id}) has "
                    f"{sales_history_count} line(s) in sales history. Ask the user: "
                    "\"The product you selected have sale history. Are you sure you "
                    "want to delete it?\" Then call delete_product again with "
                    "confirm=true. The sale records are kept."
                ),
            }

        product_name = product.name
        product_sku = getattr(product, "sku", None)
        product_number = getattr(product, "product_number", None)
        removed = {}
        if removable_usage:
            # Mirrors remove_product_catalog_records() in app.py; the agent
            # cannot import app.py without a circular import.
            removed = self._purge_product_catalog_records(product)
        if sales_history_count:
            # Keep every sale row (quantity, price, tax and the sale total) so
            # sales history and reports stay accurate; only the link to the
            # catalog entry that is going away is cleared.
            SaleItem.query.filter_by(product_id=product.id).update(
                {"product_id": None}, synchronize_session=False
            )
        if returns_count:
            # Keep the refund/exchange rows as well: unlinking them preserves
            # the refund money and the already-returned quantities.
            ReturnExchangeItem.query.filter_by(product_id=product.id).update(
                {"product_id": None}, synchronize_session=False
            )
        self.db.session.delete(product)
        self.db.session.commit()
        result = {
            "success": True,
            "deleted_product_id": product_id,
            "deleted_product_name": product_name,
            "sku": product_sku,
            "product_code": product_number,
            "product_number": product_number,
            "changed_fields": ["deleted"]
        }
        if sales_history_count:
            result["sales_history_lines_kept"] = sales_history_count
        if returns_count:
            result["returns_exchanges_lines_kept"] = returns_count
        if removed:
            result["records_removed"] = removed
        return result

    def _purge_product_catalog_records(self, product) -> Dict[str, int]:
        """Remove the catalog records a deleted product was wired to."""
        WarehouseInventory = self._get_model('WarehouseInventory')
        WarehouseTransfer = self._get_model('WarehouseTransfer')
        Promotion = self._get_model('Promotion')
        SupplierPriceAgreement = self._get_model('SupplierPriceAgreement')
        PurchaseOrderItem = self._get_model('PurchaseOrderItem')
        PurchaseOrder = self._get_model('PurchaseOrder')

        removed = {
            "warehouse_inventory": WarehouseInventory.query.filter_by(
                product_id=product.id).delete(synchronize_session=False),
            "warehouse_transfers": WarehouseTransfer.query.filter_by(
                product_id=product.id).delete(synchronize_session=False),
            "promotions": Promotion.query.filter_by(
                product_id=product.id).delete(synchronize_session=False),
            "supplier_price_agreements": SupplierPriceAgreement.query.filter_by(
                product_id=product.id).delete(synchronize_session=False),
        }
        purchase_order_ids = [
            row[0] for row in self.db.session.query(PurchaseOrderItem.purchase_order_id)
            .filter(PurchaseOrderItem.product_id == product.id).distinct().all()
        ]
        removed["purchase_order_items"] = PurchaseOrderItem.query.filter_by(
            product_id=product.id).delete(synchronize_session=False)
        for purchase_order_id in purchase_order_ids:
            purchase_order = self.db.session.get(PurchaseOrder, purchase_order_id)
            if not purchase_order:
                continue
            remaining = self.db.session.query(
                PurchaseOrderItem.ordered_qty, PurchaseOrderItem.unit_cost
            ).filter(PurchaseOrderItem.purchase_order_id == purchase_order_id).all()
            purchase_order.total_amount = float(
                sum((quantity or 0) * (unit_cost or 0)
                    for quantity, unit_cost in remaining)
            )
        removed["purchase_orders_recalculated"] = len(purchase_order_ids)
        return removed

    def delete_supplier(self, supplier_id: int) -> Dict[str, Any]:
        """Delete an unused shared supplier; preserve all procurement history."""
        Supplier = self._get_model('Supplier')
        PurchaseOrder = self._get_model('PurchaseOrder')
        supplier = Supplier.query.filter_by(id=supplier_id).first()
        if not supplier:
            return {"error": f"Supplier with ID {supplier_id} not found"}
        for model in (PurchaseOrder, self._get_model('SupplierCommunication'),
                      self._get_model('SupplierPriceAgreement')):
            if model is not None and model.query.filter_by(supplier_id=supplier.id).first():
                return {"error": f"Supplier '{supplier.name}' has linked records and cannot be deleted"}
        supplier_name = supplier.name
        self.db.session.delete(supplier)
        self.db.session.commit()
        return {
            "success": True,
            "deleted_supplier_id": supplier_id,
            "deleted_supplier_name": supplier_name,
            "changed_fields": ["deleted"]
        }

    def delete_customer(self, customer_id: int) -> Dict[str, Any]:
        """Delete a customer while retaining posted financial history."""
        Customer = self._get_model('Customer')
        Debt = self._get_model('Debt')
        DebtPayment = self._get_model('DebtPayment')
        Sale = self._get_model('Sale')
        self.db.session.rollback()
        try:
            accounting = getattr(self.db, 'accounting', None)
            if accounting is not None:
                accounting.write_lock()
            else:
                self.db.session.execute(text('BEGIN IMMEDIATE'))
        except AccountingError as exc:
            self.db.session.rollback()
            return {"error": exc.message}
        except OperationalError:
            self.db.session.rollback()
            return {"error": "Customer changes are busy. Reload before retrying."}
        customer = self._branch_filter(Customer.query.filter_by(id=customer_id), Customer).first()
        if not customer:
            self.db.session.rollback()
            return {"error": f"Customer with ID {customer_id} not found in the active branch"}
        outstanding = Debt.query.filter(
            Debt.customer_id == customer.id,
            Debt.balance > 0
        ).count()
        if outstanding:
            self.db.session.rollback()
            return {"error": f"Cannot delete customer '{customer.name}' (ID {customer.id}): {outstanding} debt(s) with positive balance exist"}
        if (Debt.query.filter_by(customer_id=customer.id).first()
                or DebtPayment.query.filter_by(customer_id=customer.id).first()):
            self.db.session.rollback()
            return {"error": f"Cannot delete customer '{customer.name}' (ID {customer.id}): debt or payment history must be retained"}
        customer_name = customer.name
        try:
            Sale.query.filter_by(customer_id=customer.id).update(
                {'customer_id': None}, synchronize_session=False)
            self.db.session.delete(customer)
            self.db.session.commit()
        except Exception as exc:
            self.db.session.rollback()
            return {"error": f"Could not delete customer: {exc}"}
        return {
            "success": True,
            "deleted_customer_id": customer_id,
            "deleted_customer_name": customer_name,
            "changed_fields": ["deleted"]
        }

    def update_product_price(self, product_id: int, price, reason: str = None) -> Dict[str, Any]:
        """Update a product's selling price with exact decimal math (manager only)."""
        Product = self._get_model('Product')
        product = self._branch_filter(Product.query.filter_by(id=product_id), Product).first()
        if not product:
            return {"error": f"Product with ID {product_id} not found in the active branch"}
        price_dec = money_dec(price).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        if price_dec < 0:
            return {"error": "Price must be >= 0"}
        old_price = money_dec(product.price).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        product.price = float(price_dec)
        self.db.session.commit()
        result = {
            "success": True,
            "product_id": product.id,
            "product_name": product.name,
            "sku": getattr(product, "sku", None),
            "product_code": getattr(product, "product_number", None),
            "product_number": getattr(product, "product_number", None),
            "old_price": money_plain(old_price),
            "new_price": money_plain(price_dec),
            "changed_fields": ["price"]
        }
        if reason:
            result["reason"] = str(reason).strip()
        return result

    def write_off_debt(self, debt_id: int, reason: str) -> Dict[str, Any]:
        """Write off a debt: zero balance, mark written-off, audit note (manager only)."""
        Debt = self._get_model('Debt')
        if not isinstance(reason, str) or not reason.strip():
            return {"error": "A non-empty reason is required to write off a debt"}
        reason = reason.strip()
        self.db.session.rollback()
        self.db.session.execute(text('BEGIN IMMEDIATE'))
        debt = self._branch_filter(Debt.query.filter_by(id=debt_id), Debt).first()
        if not debt:
            return {"error": f"Debt with ID {debt_id} not found in the active branch"}
        current_balance = money_dec(debt.balance).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        if current_balance <= 0:
            return {"error": "This debt is already fully paid and cannot be written off"}

        written_off_amount = current_balance
        accounting = getattr(self.db, 'accounting', None)
        if accounting is not None and accounting.config():
            from accounting import AccountingError
            try:
                amount_minor = int(written_off_amount * 100)
                location = accounting.location(debt.branch_id)
                accounting.post('debt-write-off:' + uuid.uuid4().hex, 'bad-debt', accounting.today(),
                    'Written-off receivable: ' + reason, [
                        {'location_id': location.id, 'account_code': 'GENERAL_EXPENSE',
                         'amount_minor': amount_minor, 'reference': f'debt:{debt.id}'},
                        {'location_id': location.id, 'account_code': 'AR',
                         'amount_minor': -amount_minor, 'reference': f'debt:{debt.id}'}])
            except AccountingError as exc:
                self.db.session.rollback()
                return {"error": exc.message}
        debt.balance = 0.0
        debt.status = 'written_off'

        # Append a timestamped audit note like record_debt_payment does.
        timestamp = datetime.utcnow().strftime('%Y-%m-%d %H:%M')
        note = f"Debt written off {money_plain(written_off_amount)} (AI agent) - {reason}"
        existing_notes = debt.notes or ''
        debt.notes = (
            f"{existing_notes}\n[{timestamp}] {note}" if existing_notes
            else f"[{timestamp}] {note}"
        )
        self.db.session.commit()

        return {
            "success": True,
            "debt_id": debt.id,
            "customer_id": debt.customer_id,
            "written_off_amount": money_plain(written_off_amount),
            "remaining_balance": money_plain(debt.balance),
            "debt_status": debt.status,
            "changed_fields": ["balance", "status", "notes"]
        }


    def _generate_random_suffix(self) -> str:
        """Generate a random suffix for PO numbers"""
        return uuid.uuid4().hex[:6].upper()

    # ==================================================================
    # Full-feature coverage tools
    # ==================================================================

    def receive_purchase_order(self, po_id: int, items: List[Dict] = None, *,
                               idempotency_key: str) -> Dict[str, Any]:
        """Authorized shared receiving; use the same atomic service as the API."""
        from purchase_receiving import receive_purchase_order
        try:
            result, status = receive_purchase_order(
                self.db, self.models, po_id, items, receive_all=items is None,
                idempotency_key=idempotency_key,
                actor_id=trusted_tool_context(self.context).get('user_id'))
            if status != 200:
                return {"error": result['message']}
            return result
        except Exception as exc:
            self.db.session.rollback()
            return {"error": f"Failed to record receiving: {exc}"}

    def update_purchase_order(self, po_id: int, supplier_id: int = None,
                              notes: str = None, expected_delivery_date: str = None,
                              items: List[Dict] = None) -> Dict[str, Any]:
        """Edit through the same validated, authorized transaction as the UI."""
        from record_management import edit_purchase_order
        scope = trusted_tool_context(self.context)
        if scope.get('role') not in ('manager', 'boss') or not scope.get('user_id'):
            return {"success": False, "error": "Manager or boss access required"}
        data = {key: value for key, value in {
            'supplier_id': supplier_id, 'notes': notes,
            'expected_delivery_date': expected_delivery_date, 'items': items,
        }.items() if value is not None}
        try:
            result, status = edit_purchase_order(
                self.db, self.models, po_id, data, actor_id=scope['user_id'])
            if result.get('total_amount') is not None:
                result['total_amount'] = money_plain(result['total_amount'])
            return result
        except Exception:
            self.db.session.rollback()
            return {"success": False, "error": "Unable to update the purchase order"}

    def delete_purchase_order(self, po_id: int, confirm: bool = False) -> Dict[str, Any]:
        """Remove PO history, never stock; confirmation is enforced by service."""
        from record_management import delete_purchase_order
        scope = trusted_tool_context(self.context)
        if scope.get('role') not in ('manager', 'boss') or not scope.get('user_id'):
            return {"success": False, "error": "Manager or boss access required"}
        try:
            result, status = delete_purchase_order(
                self.db, self.models, po_id, confirm=confirm, actor_id=scope['user_id'])
            return result
        except Exception:
            self.db.session.rollback()
            return {"success": False, "error": "Unable to delete purchase order history"}

    def delete_sale_history(self, transaction_id: str, confirm: bool = False) -> Dict[str, Any]:
        """Branch-local history deletion; no stock restoration or refunds."""
        from record_management import delete_sale
        scope = trusted_tool_context(self.context)
        if scope.get('role') not in ('manager', 'boss') or not scope.get('user_id'):
            return {"success": False, "error": "Manager or boss access required"}
        if not scope.get('branch_id'):
            return {"success": False, "error": "An active branch is required"}
        try:
            result, status = delete_sale(
                self.db, self.models, transaction_id, branch_id=scope['branch_id'],
                confirm=confirm, actor_id=scope['user_id'])
            return result
        except Exception:
            self.db.session.rollback()
            return {"success": False, "error": "Unable to delete sale history"}

    def process_return_exchange(self, original_transaction_id: str, return_items: List[Dict],
                                exchange_items: List[Dict] = None,
                                settlement_method: str = 'cash',
                                notes: str = None,
                                idempotency_key: str = None,
                                legacy_costs: Dict[str, str] = None) -> Dict[str, Any]:
        """Process a return/refund or exchange through the shared transaction."""
        from return_operations import process_return_exchange

        scope = trusted_tool_context(self.context)
        result, status = process_return_exchange(
            self.db, self.models, {
                'original_transaction_id': original_transaction_id,
                'return_items': return_items,
                'exchange_items': exchange_items or [],
                'settlement_method': settlement_method,
                'notes': notes,
                **({'idempotency_key': idempotency_key} if idempotency_key is not None else {}),
                **({'legacy_costs': legacy_costs} if legacy_costs is not None else {}),
            }, actor_id=scope.get('user_id'), branch_id=scope.get('branch_id'), role=scope.get('role'))
        if not result.get('success'):
            result['error'] = result.get('error') or result.get('message')
        return result

    def update_category(self, category_id: int, name: str, description: str = None,
                        color: str = None, sort_order: int = None,
                        parent: str = None) -> Dict[str, Any]:
        """Rename or edit a category; propagates renames to products/suppliers.

        ``parent`` names an existing category in the active branch; the category
        then becomes that category's subcategory. The move is refused when it
        would create a loop (a category under its own descendant).
        """
        Category = self._get_model('Category')
        Product = self._get_model('Product')
        Supplier = self._get_model('Supplier')

        category = self._branch_filter(
            Category.query.filter_by(id=category_id), Category).first()
        if not category:
            return {"error": f"Category with ID {category_id} not found in the active branch"}

        name = str(name or '').strip()
        if not name:
            return {"error": "Category name is required"}

        existing = Category.query.filter(
            self.db.func.lower(Category.name) == name.lower(),
            Category.id != category_id,
            Category.branch_id == category.branch_id,
        ).first()
        if existing:
            return {"error": f"Category \"{name}\" already exists"}

        parent_category = None
        if parent not in (None, ''):
            parent_name = str(parent).strip()
            parent_category = self._branch_filter(
                Category.query.filter(self.db.func.lower(Category.name) == parent_name.lower()), Category
            ).first()
            if not parent_category:
                return {"error": f"Parent category '{parent_name}' not found in the active branch"}
            if parent_category.id == category.id:
                return {"error": "A category cannot be its own parent"}
            node, seen = parent_category, set()
            while node is not None and node.id not in seen:
                if node.id == category.id:
                    return {"error": "A category cannot be moved under its own subcategory"}
                seen.add(node.id)
                node = node.parent

        changed = ["name"]
        category.name = name
        if parent_category is not None:
            category.parent_id = parent_category.id
            changed.append("parent")
        if description is not None:
            category.description = str(description).strip()
            changed.append("description")
        if color is not None:
            category.color = color
            changed.append("color")
        if sort_order is not None:
            category.sort_order = sort_order
            changed.append("sort_order")

        # Keep the denormalized legacy category strings in sync with the
        # canonical category record (by foreign key).
        Product.query.filter_by(category_id=category.id, branch_id=category.branch_id).update({'category': name})
        Supplier.query.filter_by(category_id=category.id).update({'category': name})
        changed.append("product_supplier_names")
        self.db.session.commit()

        return {"success": True, "category_id": category.id, "name": category.name,
                "changed_fields": changed,
                "message": f"Category updated to '{category.name}'."}

    def delete_category(self, category_id: int) -> Dict[str, Any]:
        """Delete a category; refuses while products, suppliers or subcategories use it."""
        Category = self._get_model('Category')
        Product = self._get_model('Product')
        Supplier = self._get_model('Supplier')

        category = self._branch_filter(
            Category.query.filter_by(id=category_id), Category).first()
        if not category:
            return {"error": f"Category with ID {category_id} not found in the active branch"}

        # Any depth of nesting blocks the delete, not only direct children.
        children = Category.query.filter_by(parent_id=category_id).all()
        descendant_count = 0
        pending = [child.id for child in children]
        seen = {category_id}
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            descendant_count += 1
            pending.extend(row.id for row in Category.query.filter_by(parent_id=current).all())
        if descendant_count:
            return {"error": (f"Cannot delete category '{category.name}': {descendant_count} "
                              f"subcategor{'y' if descendant_count == 1 else 'ies'} still sit under it. "
                              "Delete or move them first.")}

        product_count = Product.query.filter_by(category_id=category_id).count()
        supplier_count = Supplier.query.filter_by(category_id=category_id).count()
        if product_count > 0 or supplier_count > 0:
            return {"error": (f"Cannot delete category '{category.name}'. It is used by "
                              f"{product_count} product(s) and {supplier_count} supplier(s).")}

        name = category.name
        self.db.session.delete(category)
        self.db.session.commit()
        return {"success": True, "deleted_category": name,
                "message": f"Category '{name}' deleted."}

    def update_promotion(self, promo_id: int, start_date: str = None, end_date: str = None,
                         discount_type: str = None, discount_value=None) -> Dict[str, Any]:
        """Update a promotion's dates, discount type, or value."""
        Promotion = self._get_model('Promotion')
        promo = Promotion.query.get(promo_id)
        if not promo:
            return {"error": f"Promotion with ID {promo_id} not found"}
        scope_error = self._promotion_branch_check(promo)
        if scope_error:
            return scope_error
        myanmar_tz = pytz.timezone('Asia/Yangon')
        changed = []
        try:
            if start_date is not None:
                promo.start_date = myanmar_tz.localize(datetime.fromisoformat(str(start_date)))
                changed.append("start_date")
            if end_date is not None:
                promo.end_date = myanmar_tz.localize(datetime.fromisoformat(str(end_date)))
                changed.append("end_date")
            if discount_type is not None:
                dtype = str(discount_type).strip().lower()
                if dtype not in ('percent', 'fixed'):
                    return {"error": "discount_type must be 'percent' or 'fixed'"}
                promo.discount_type = dtype
                changed.append("discount_type")
            if discount_value is not None:
                promo.discount_value = money_dec(discount_value)
                changed.append("discount_value")
            if promo.end_date <= promo.start_date:
                self.db.session.rollback()
                return {"error": "End date must be after start date"}
            self.db.session.commit()
        except ValueError as exc:
            self.db.session.rollback()
            return {"error": f"Invalid date format (use ISO 8601): {exc}"}

        return {"success": True, "promo_id": promo.id, "changed_fields": changed,
                "message": "Promotion updated."}

    def _promotion_branch_check(self, promo):
        """Promotions have no branch column; scope through the product."""
        branch_id = self._branch_id()
        if branch_id is not None:
            product_branch = getattr(promo.product, 'branch_id', None) if promo.product else None
            if product_branch not in (None, branch_id):
                return {"error": "This promotion belongs to a different branch"}
        return None

    def cancel_promotion(self, promo_id: int) -> Dict[str, Any]:
        """Cancel (permanently delete) a promotion."""
        Promotion = self._get_model('Promotion')
        promo = Promotion.query.get(promo_id)
        if not promo:
            return {"error": f"Promotion with ID {promo_id} not found"}
        scope_error = self._promotion_branch_check(promo)
        if scope_error:
            return scope_error
        product_name = promo.product.name if promo.product else f"product #{promo.product_id}"
        self.db.session.delete(promo)
        self.db.session.commit()
        return {"success": True, "cancelled_promotion_id": promo_id,
                "product": product_name,
                "message": f"Promotion on {product_name} cancelled."}

    def create_delivery(self, sale_transaction_id: str, recipient_name: str,
                        recipient_phone: str, delivery_address: str,
                        customer_id: int = None, priority: str = 'normal',
                        township: str = None, instructions: str = None,
                        courier_name: str = None, courier_phone: str = None,
                        tracking_code: str = None, delivery_fee=None,
                        scheduled_at: str = None,
                        payment_status: str = 'cash_on_delivery') -> Dict[str, Any]:
        """Create a delivery record for an existing sale."""
        error = self._delivery_access_error()
        if error:
            return error
        Sale = self._get_model('Sale')
        Delivery = self._get_model('Delivery')

        transaction_id = str(sale_transaction_id or '').strip()
        if not transaction_id:
            return {"error": "Sale transaction ID is required"}
        sale = Sale.query.filter_by(transaction_id=transaction_id).first()
        if not sale:
            return {"error": f"Sale '{transaction_id}' not found"}
        if self._branch_id() is not None and getattr(sale, 'branch_id', None) not in (None, self._branch_id()):
            return {"error": "This sale belongs to a different branch"}
        if getattr(sale, 'delivery', None):
            return {"error": "A delivery already exists for this sale"}

        recipient_name = str(recipient_name or '').strip()
        recipient_phone = str(recipient_phone or '').strip()
        delivery_address = str(delivery_address or '').strip()
        if not recipient_name or not recipient_phone or not delivery_address:
            return {"error": "Recipient name, phone and address are required"}

        prio = str(priority or 'normal').strip().lower()
        if prio not in ('low', 'normal', 'high', 'urgent'):
            prio = 'normal'

        payment_state = str(payment_status or 'cash_on_delivery').strip().lower().replace('-', '_').replace(' ', '_')
        if payment_state not in ('cash_on_delivery', 'paid'):
            payment_state = 'cash_on_delivery'

        scheduled = None
        if scheduled_at:
            try:
                scheduled = datetime.fromisoformat(str(scheduled_at))
            except ValueError:
                return {"error": "scheduled_at must be an ISO 8601 datetime"}

        delivery = Delivery(
            delivery_number=f"DLV-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:4].upper()}",
            sale_id=sale.id,
            customer_id=customer_id or None,
            stage='to_deliver',
            priority=prio,
            payment_status=payment_state,
            recipient_name=recipient_name,
            recipient_phone=recipient_phone,
            delivery_address=delivery_address,
            township=(township or '').strip() or None,
            instructions=(instructions or '').strip() or None,
            courier_name=(courier_name or '').strip() or None,
            courier_phone=(courier_phone or '').strip() or None,
            tracking_code=(tracking_code or '').strip() or None,
            delivery_fee=float(money_dec(delivery_fee).quantize(MONEY_QUANT)),
            scheduled_at=scheduled,
            created_by=self.context.get('user_id'),
            branch_id=self._branch_id(),
        )
        self.db.session.add(delivery)
        self.db.session.commit()
        return {"success": True, "delivery_id": delivery.id,
                "delivery_number": delivery.delivery_number,
                "sale_transaction_id": transaction_id,
                "stage": delivery.stage, "priority": delivery.priority,
                "payment_status": payment_state,
                "message": f"Delivery {delivery.delivery_number} created for sale {transaction_id}."}

    # --- Branch management (global scope, manager only) ---

    def get_branch_list(self) -> Dict[str, Any]:
        """List all branches with active/default status."""
        Branch = self._get_model('Branch')
        branches = Branch.query.order_by(Branch.is_default.desc(), Branch.name.asc()).all()
        return {"total_branches": len(branches), "branches": [{
            "branch_id": b.id, "name": b.name, "code": b.code,
            "is_default": bool(b.is_default), "is_active": bool(b.is_active),
            "address": b.address, "phone": b.phone,
        } for b in branches]}

    def get_cross_branch_overview(
        self,
        days: int = 30,
        all_time: bool = False,
        include_inactive: bool = False,
    ) -> Dict[str, Any]:
        """Compare live KPIs across all POS branches side-by-side plus company-wide totals."""
        Branch = self._get_model('Branch')
        if not Branch:
            return {"error": "Branch directory is unavailable in this environment."}
        if not isinstance(all_time, bool):
            return {"error": "all_time must be a boolean."}
        try:
            days_val = max(1, min(int(days or 30), 3650))
        except (TypeError, ValueError):
            days_val = 30

        Product = self._get_model('Product')
        Sale = self._get_model('Sale')
        Customer = self._get_model('Customer')
        Debt = self._get_model('Debt')
        CashierShift = self._get_model('CashierShift')

        bq = Branch.query
        if not include_inactive:
            bq = bq.filter(Branch.is_active.is_(True))
        branches = bq.order_by(Branch.is_default.desc(), Branch.id.asc()).all()
        active_bid = self._branch_id()
        since = None if all_time else (datetime.utcnow() - timedelta(days=days_val))

        totals = {
            "product_count": 0,
            "total_stock_units": 0,
            "low_stock_count": 0,
            "out_of_stock_count": 0,
            "inventory_retail_value": Decimal('0'),
            "sales_count": 0,
            "sales_revenue": Decimal('0'),
            "customer_count": 0,
            "outstanding_debt_total": Decimal('0'),
            "open_shifts_count": 0,
        }
        rows = []
        for br in branches:
            bid = br.id
            prod_count = stock_units = low_count = out_count = 0
            retail_val = Decimal('0')
            if Product is not None:
                for p in Product.query.filter_by(branch_id=bid).all():
                    prod_count += 1
                    st = int(p.stock or 0)
                    stock_units += max(st, 0)
                    if st <= 0:
                        out_count += 1
                    if bool(p.reorder_enabled) and st <= max(int(p.reorder_point or 0), 0):
                        low_count += 1
                    retail_val += money_dec(p.price or 0) * Decimal(max(st, 0))

            sales_count = 0
            sales_rev = Decimal('0')
            if Sale is not None:
                sq = Sale.query.filter_by(branch_id=bid)
                if since is not None:
                    sq = sq.filter(Sale.date >= since)
                for s in sq.all():
                    sales_count += 1
                    sales_rev += money_dec(s.total or 0)

            cust_count = Customer.query.filter_by(branch_id=bid).count() if Customer is not None else 0
            debt_total = Decimal('0')
            if Debt is not None:
                for d in Debt.query.filter_by(branch_id=bid).all():
                    bal = money_dec(d.balance or 0)
                    if bal > 0:
                        debt_total += bal

            open_shifts = (
                CashierShift.query.filter_by(branch_id=bid, status='open').count()
                if CashierShift is not None else 0
            )

            totals["product_count"] += prod_count
            totals["total_stock_units"] += stock_units
            totals["low_stock_count"] += low_count
            totals["out_of_stock_count"] += out_count
            totals["inventory_retail_value"] += retail_val
            totals["sales_count"] += sales_count
            totals["sales_revenue"] += sales_rev
            totals["customer_count"] += cust_count
            totals["outstanding_debt_total"] += debt_total
            totals["open_shifts_count"] += open_shifts

            rows.append({
                "branch_id": bid,
                "name": br.name,
                "code": br.code,
                "is_default": bool(br.is_default),
                "is_active": bool(br.is_active),
                "is_current_active": (bid == active_bid),
                "product_count": prod_count,
                "total_stock_units": stock_units,
                "low_stock_count": low_count,
                "out_of_stock_count": out_count,
                "inventory_retail_value": money_str(retail_val),
                "sales_count": sales_count,
                "sales_revenue": money_str(sales_rev),
                "customer_count": cust_count,
                "outstanding_debt_total": money_str(debt_total),
                "open_shifts_count": open_shifts,
            })

        return {
            "scope": "all_branches",
            "active_branch_id": active_bid,
            "period": "all_time" if all_time else "rolling_days",
            "period_days": None if all_time else days_val,
            "total_branches": len(rows),
            "totals": {
                "product_count": totals["product_count"],
                "total_stock_units": totals["total_stock_units"],
                "low_stock_count": totals["low_stock_count"],
                "out_of_stock_count": totals["out_of_stock_count"],
                "inventory_retail_value": money_str(totals["inventory_retail_value"]),
                "sales_count": totals["sales_count"],
                "sales_revenue": money_str(totals["sales_revenue"]),
                "customer_count": totals["customer_count"],
                "outstanding_debt_total": money_str(totals["outstanding_debt_total"]),
                "open_shifts_count": totals["open_shifts_count"],
            },
            "branches": rows,
        }

    def create_branch(self, name: str, code: str, address: str = None,
                      phone: str = None, email: str = None) -> Dict[str, Any]:
        """Create a new branch with a unique code."""
        Branch = self._get_model('Branch')
        name = str(name or '').strip()
        code = str(code or '').strip().upper()
        if not name:
            return {"error": "Branch name is required"}
        if not code:
            return {"error": "Branch code is required"}
        if Branch.query.filter_by(code=code).first():
            return {"error": f"Branch code '{code}' already exists"}

        branch = Branch(name=name, code=code,
                        address=(address or '').strip() or None,
                        phone=(phone or '').strip() or None,
                        email=(email or '').strip() or None,
                        is_default=False, is_active=True)
        self.db.session.add(branch)
        self.db.session.commit()
        return {"success": True, "branch_id": branch.id, "name": branch.name,
                "code": branch.code,
                "message": f"Branch '{branch.name}' ({branch.code}) created."}

    def update_branch(self, branch_id: int, name: str = None, code: str = None,
                      address: str = None, phone: str = None, email: str = None,
                      is_active: bool = None) -> Dict[str, Any]:
        """Update a branch's details or active status."""
        Branch = self._get_model('Branch')
        branch = Branch.query.get(branch_id)
        if not branch:
            return {"error": f"Branch with ID {branch_id} not found"}

        changed = []
        if name:
            branch.name = str(name).strip()
            changed.append("name")
        if code:
            new_code = str(code).strip().upper()
            existing = Branch.query.filter(Branch.code == new_code, Branch.id != branch_id).first()
            if existing:
                return {"error": f"Branch code '{new_code}' already exists"}
            branch.code = new_code
            changed.append("code")
        for field, value in (("address", address), ("phone", phone), ("email", email)):
            if value is not None:
                setattr(branch, field, str(value).strip() or None)
                changed.append(field)
        if is_active is not None:
            branch.is_active = bool(is_active)
            changed.append("is_active")

        self.db.session.commit()
        return {"success": True, "branch_id": branch.id, "changed_fields": changed,
                "message": f"Branch '{branch.name}' updated."}

    def set_default_branch(self, branch_id: int) -> Dict[str, Any]:
        """Make a branch the company-wide default."""
        Branch = self._get_model('Branch')
        branch = Branch.query.get(branch_id)
        if not branch:
            return {"error": f"Branch with ID {branch_id} not found"}
        if not branch.is_active:
            return {"error": "Cannot make an inactive branch the default"}

        Branch.query.update({'is_default': False})
        branch.is_default = True
        self.db.session.commit()
        return {"success": True, "branch_id": branch.id, "name": branch.name,
                "message": f"Branch '{branch.name}' is now the default branch."}

    def deactivate_branch(self, branch_id: int) -> Dict[str, Any]:
        """Deactivate a branch; hard-deletes only when it has no data."""
        Branch = self._get_model('Branch')
        Product = self._get_model('Product')
        Sale = self._get_model('Sale')
        user_model = self._get_model('User')
        self.db.session.rollback()
        try:
            accounting = getattr(self.db, 'accounting', None)
            if accounting is not None:
                accounting.write_lock()
            else:
                self.db.session.execute(text('BEGIN IMMEDIATE'))
        except AccountingError as exc:
            self.db.session.rollback()
            return {"error": exc.message}
        except OperationalError:
            self.db.session.rollback()
            return {"error": "Branch changes are busy. Reload before retrying."}
        branch = Branch.query.get(branch_id)
        if not branch:
            self.db.session.rollback()
            return {"error": f"Branch with ID {branch_id} not found"}
        if branch.is_default:
            self.db.session.rollback()
            return {"error": "Cannot deactivate the default branch. Set another branch as default first."}

        has_products = Product.query.filter_by(branch_id=branch_id).count() > 0
        has_sales = Sale.query.filter_by(branch_id=branch_id).count() > 0
        has_users = user_model.query.filter_by(branch_id=branch_id).count() > 0
        has_accounting_location = (accounting is not None and accounting.config() is not None
            and accounting.Location.query.filter_by(branch_id=branch_id).first() is not None)
        if has_products or has_sales or has_users or has_accounting_location:
            branch.is_active = False
            self.db.session.commit()
            return {"success": True, "branch_id": branch.id, "deactivated": True,
                    "message": f"Branch '{branch.name}' deactivated (it has associated data)."}

        name = branch.name
        try:
            self.db.session.delete(branch)
            self.db.session.commit()
        except Exception as exc:
            self.db.session.rollback()
            return {"error": f"Could not delete empty branch '{name}': {exc}"}
        return {"success": True, "deleted_branch": name,
                "message": f"Empty branch '{name}' deleted."}

    # =========================================================================
    # Shifts, Accrual Accounting & FIFO, MOQ Reminders, Catalog Diff/History,
    # Goods Receipts (GRNs), Purchase Invoices, and Branch Receipt Profile
    # =========================================================================

    @staticmethod
    def _format_shift_duration(seconds: Any) -> str:
        try:
            total_sec = max(0, int(seconds or 0))
        except (TypeError, ValueError):
            total_sec = 0
        hours, rem = divmod(total_sec, 3600)
        minutes = rem // 60
        if hours > 0:
            return f"{hours}h {minutes}m"
        return f"{minutes}m"

    @staticmethod
    def _parse_hhmm_minutes(raw_time: Optional[str], label: str) -> Optional[int]:
        if raw_time is None or not str(raw_time).strip():
            return None
        text = str(raw_time).strip()
        parts = text.split(':')
        if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
            raise ValueError(f"{label} must be in 24-hour HH:MM format (e.g. '09:00').")
        hh, mm = int(parts[0]), int(parts[1])
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError(f"{label} must be a valid 24-hour time between 00:00 and 23:59.")
        return hh * 60 + mm

    @staticmethod
    def _format_minutes_hhmm(avg_minutes: Optional[float]) -> Optional[str]:
        if avg_minutes is None:
            return None
        total = int(round(avg_minutes)) % (24 * 60)
        hh, mm = divmod(total, 60)
        return f"{hh:02d}:{mm:02d}"

    def get_shift_summary(
        self,
        status: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        search: Optional[str] = None,
        limit: int = 20,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
        all_branches: bool = False,
    ) -> Dict[str, Any]:
        """List cashier shifts (active branch by default, or any/all branches) with totals."""
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, all_branches)
        if berr:
            return berr
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        shift_ops = self._get_model('shift_operations')
        CashierShift = self._get_model('CashierShift')
        if not shift_ops or not CashierShift:
            return {"error": "Cashier shift tracking is unavailable in this environment."}

        scope = trusted_tool_context(self.context)
        actor_role = (scope.get('role') or self.context.get('role') or 'manager').strip().lower()
        actor_user_id = scope.get('user_id') or self.context.get('user_id')

        class _ShiftArgs(dict):
            def get(self, key, default=None, type=None):
                val = super().get(key, default)
                if val is None or type is None:
                    return val
                try:
                    return type(val)
                except (TypeError, ValueError):
                    return default

        status_clean = (status or '').strip().lower()
        if status_clean == 'all':
            status_clean = ''
        raw_args = _ShiftArgs({
            'page': 1,
            'per_page': self._limit(limit, default=20),
            'status': status_clean,
            'start': (start_date or '').strip(),
            'end': (end_date or '').strip(),
            'q': (search or '').strip(),
            'scope': 'all' if is_all else 'current',
        })
        try:
            data = shift_ops.list_shifts(
                self.db, self.models,
                actor_user_id=actor_user_id,
                actor_role=actor_role,
                branch_id=target_bid,
                args=raw_args,
            )
        except Exception as exc:
            return {"error": str(exc)}

        shifts = []
        for item in data.get('items', []):
            dur_sec = int(item.get("duration_seconds") or 0)
            srow = {
                "shift_id": item.get("id"),
                "shift_number": item.get("shift_number"),
                "username": item.get("username"),
                "user_role": item.get("user_role"),
                "status": item.get("status"),
                "opened_at_local": item.get("opened_at_local"),
                "closed_at_local": item.get("closed_at_local"),
                "duration_seconds": dur_sec,
                "duration_display": self._format_shift_duration(dur_sec),
                "opening_cash": money_str(item.get("opening_cash")),
                "expected_cash": money_str(item.get("expected_cash")) if item.get("expected_cash") is not None else None,
                "closing_cash": money_str(item.get("closing_cash")) if item.get("closing_cash") is not None else None,
                "cash_variance": money_str(item.get("cash_variance")) if item.get("cash_variance") is not None else None,
                "has_gap": bool(item.get("has_gap")),
                "sales_count": item.get("sales_count"),
                "returns_count": item.get("returns_count"),
                "total_sales": money_str(item.get("total_sales")) if item.get("total_sales") is not None else None,
                "cash_sales_total": money_str(item.get("cash_sales_total")) if item.get("cash_sales_total") is not None else None,
                "non_cash_sales_total": money_str(item.get("non_cash_sales_total")) if item.get("non_cash_sales_total") is not None else None,
                "cash_received_total": money_str(item.get("cash_received_total")) if item.get("cash_received_total") is not None else None,
                "change_given_total": money_str(item.get("change_given_total")) if item.get("change_given_total") is not None else None,
                "cash_refunds_total": money_str(item.get("cash_refunds_total")) if item.get("cash_refunds_total") is not None else None,
                "refunds_total": money_str(item.get("refunds_total")) if item.get("refunds_total") is not None else None,
                "opening_notes": item.get("opening_notes"),
                "closing_notes": item.get("closing_notes"),
            }
            if is_all or explicit:
                srow["branch_id"] = item.get("branch_id")
                srow["branch_name"] = item.get("branch_name")
            shifts.append(srow)
        return self._scope({
            "summary": data.get("summary", {}),
            "total_shifts": data.get("total", len(shifts)),
            "shifts": shifts,
        }, target_bid, all_branches=is_all, branch_name=target_bname, explicit_branch=explicit)

    def get_shift_details(
        self,
        shift_id: Optional[int] = None,
        shift_number: Optional[str] = None,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Get detailed financials and recent transactions for a specific cashier shift."""
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, False)
        if berr:
            return berr
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        shift_ops = self._get_model('shift_operations')
        CashierShift = self._get_model('CashierShift')
        if not shift_ops or not CashierShift:
            return {"error": "Cashier shift tracking is unavailable in this environment."}
        if shift_id is None and not (shift_number or '').strip():
            return {"error": "Provide shift_id or shift_number."}

        query = self._apply_read_branch_filter(CashierShift.query, CashierShift, target_bid, is_all)
        if shift_id is not None:
            shift = query.filter(CashierShift.id == int(shift_id)).first()
        else:
            shift = query.filter(CashierShift.shift_number.ilike(shift_number.strip())).first()
        if not shift:
            return {"error": "Shift not found in the active branch." if not explicit else f"Shift not found in branch {target_bname or target_bid}."}

        data = shift_ops.serialize_shift(
            self.db, self.models, shift,
            include_transactions=True,
            blind=False,
        )
        dur_sec = int(data.get("duration_seconds") or 0)
        return self._scope({
            "shift_id": data.get("id"),
            "shift_number": data.get("shift_number"),
            "username": data.get("username"),
            "user_role": data.get("user_role"),
            "branch_name": data.get("branch_name"),
            "status": data.get("status"),
            "opened_at_local": data.get("opened_at_local"),
            "closed_at_local": data.get("closed_at_local"),
            "closed_by_username": data.get("closed_by_username"),
            "duration_seconds": dur_sec,
            "duration_display": self._format_shift_duration(dur_sec),
            "opening_cash": money_str(data.get("opening_cash")),
            "expected_cash": money_str(data.get("expected_cash")) if data.get("expected_cash") is not None else None,
            "closing_cash": money_str(data.get("closing_cash")) if data.get("closing_cash") is not None else None,
            "cash_variance": money_str(data.get("cash_variance")) if data.get("cash_variance") is not None else None,
            "has_gap": bool(data.get("has_gap")),
            "sales_count": data.get("sales_count"),
            "returns_count": data.get("returns_count"),
            "total_sales": money_str(data.get("total_sales")) if data.get("total_sales") is not None else None,
            "cash_sales_total": money_str(data.get("cash_sales_total")) if data.get("cash_sales_total") is not None else None,
            "non_cash_sales_total": money_str(data.get("non_cash_sales_total")) if data.get("non_cash_sales_total") is not None else None,
            "cash_received_total": money_str(data.get("cash_received_total")) if data.get("cash_received_total") is not None else None,
            "change_given_total": money_str(data.get("change_given_total")) if data.get("change_given_total") is not None else None,
            "cash_refunds_total": money_str(data.get("cash_refunds_total")) if data.get("cash_refunds_total") is not None else None,
            "non_cash_refunds_total": money_str(data.get("non_cash_refunds_total")) if data.get("non_cash_refunds_total") is not None else None,
            "refunds_total": money_str(data.get("refunds_total")) if data.get("refunds_total") is not None else None,
            "payment_breakdown": {k: money_str(v) for k, v in (data.get("payment_breakdown") or {}).items()},
            "opening_notes": data.get("opening_notes"),
            "closing_notes": data.get("closing_notes"),
            "recent_sales_count": len(data.get("sales") or []),
            "recent_returns_count": len(data.get("returns") or []),
        }, target_bid, branch_name=target_bname, explicit_branch=explicit)

    def get_employee_shift_kpi(
        self,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        employee: Optional[str] = None,
        expected_start_time: Optional[str] = None,
        expected_end_time: Optional[str] = None,
        expected_shift_hours: float = 8.0,
        grace_minutes: int = 10,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
        all_branches: bool = False,
    ) -> Dict[str, Any]:
        """Calculate employee shift attendance, punctuality, working conditions, and KPIs."""
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, all_branches)
        if berr:
            return berr
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        shift_ops = self._get_model('shift_operations')
        CashierShift = self._get_model('CashierShift')
        if not shift_ops or not CashierShift:
            return {"error": "Cashier shift tracking is unavailable in this environment."}

        try:
            exp_start_min = self._parse_hhmm_minutes(expected_start_time, "expected_start_time")
            exp_end_min = self._parse_hhmm_minutes(expected_end_time, "expected_end_time")
        except ValueError as exc:
            return {"error": str(exc)}

        try:
            exp_hours = float(expected_shift_hours if expected_shift_hours is not None else 8.0)
        except (TypeError, ValueError):
            return {"error": "expected_shift_hours must be a valid number between 1 and 24."}
        if not (1.0 <= exp_hours <= 24.0):
            return {"error": "expected_shift_hours must be between 1 and 24."}

        try:
            grace = int(grace_minutes if grace_minutes is not None else 10)
        except (TypeError, ValueError):
            return {"error": "grace_minutes must be an integer between 0 and 120."}
        if not (0 <= grace <= 120):
            return {"error": "grace_minutes must be between 0 and 120."}

        scope = trusted_tool_context(self.context)
        actor_role = (scope.get('role') or self.context.get('role') or 'manager').strip().lower()
        actor_user_id = scope.get('user_id') or self.context.get('user_id')

        class _ShiftArgs(dict):
            def get(self, key, default=None, type=None):
                val = super().get(key, default)
                if val is None or type is None:
                    return val
                try:
                    return type(val)
                except (TypeError, ValueError):
                    return default

        # Collect up to 500 matching shifts across pages (100 per page max in list_shifts)
        emp_filter = (employee or '').strip().lower()
        all_items: List[Dict[str, Any]] = []
        for page_num in range(1, 6):
            raw_args = _ShiftArgs({
                'page': page_num,
                'per_page': 100,
                'status': '',
                'start': (start_date or '').strip(),
                'end': (end_date or '').strip(),
                'q': '',
                'scope': 'all' if is_all else 'current',
            })
            try:
                page_data = shift_ops.list_shifts(
                    self.db, self.models,
                    actor_user_id=actor_user_id,
                    actor_role=actor_role,
                    branch_id=target_bid,
                    args=raw_args,
                )
            except Exception as exc:
                return {"error": str(exc)}
            page_items = page_data.get('items', [])
            all_items.extend(page_items)
            if page_num >= int(page_data.get('total_pages') or 1) or not page_items:
                break

        if emp_filter:
            all_items = [
                it for it in all_items
                if emp_filter in (it.get('username') or '').lower()
            ]

        long_shift_threshold = max(exp_hours + 2.0, 10.0)
        grace_hours = grace / 60.0

        total_seconds = 0
        total_sales_dec = Decimal('0.00')
        total_sales_count = 0
        net_variance_dec = Decimal('0.00')
        open_shifts_total = 0
        closed_shifts_total = 0
        gap_shifts_total = 0

        emp_groups: Dict[str, Dict[str, Any]] = {}

        for item in all_items:
            username = item.get('username') or f"Staff #{item.get('user_id')}"
            role = item.get('user_role') or 'staff'
            status = (item.get('status') or '').strip().lower()
            dur_sec = max(0, int(item.get('duration_seconds') or 0))
            dur_hours = dur_sec / 3600.0
            unlocked = item.get('report_unlocked') is not False

            total_seconds += dur_sec
            if status == 'open':
                open_shifts_total += 1
            else:
                closed_shifts_total += 1

            grp = emp_groups.setdefault(username, {
                'username': username,
                'role': role,
                'shift_count': 0,
                'open_shifts': 0,
                'closed_shifts': 0,
                'days_set': set(),
                'total_seconds': 0,
                'durations_hours': [],
                'first_clock_in': None,
                'last_clock_out': None,
                'clock_in_minutes': [],
                'clock_out_minutes': [],
                'on_time_count': 0,
                'late_count': 0,
                'late_minutes_total': 0.0,
                'early_leave_count': 0,
                'overtime_shifts': 0,
                'undertime_shifts': 0,
                'total_overtime_hours': 0.0,
                'long_shift_count': 0,
                'unclosed_shift_count': 0,
                'sales_count': 0,
                'returns_count': 0,
                'total_sales': Decimal('0.00'),
                'net_variance': Decimal('0.00'),
                'total_shortage': Decimal('0.00'),
                'total_overage': Decimal('0.00'),
                'gap_shifts': 0,
            })

            grp['shift_count'] += 1
            grp['total_seconds'] += dur_sec
            grp['durations_hours'].append(dur_hours)
            if status == 'open':
                grp['open_shifts'] += 1
                if dur_hours > 12.0:
                    grp['unclosed_shift_count'] += 1
            else:
                grp['closed_shifts'] += 1

            opened_str = item.get('opened_at_local')
            closed_str = item.get('closed_at_local')
            opened_dt = None
            closed_dt = None
            if opened_str:
                if grp['first_clock_in'] is None or opened_str < grp['first_clock_in']:
                    grp['first_clock_in'] = opened_str
                try:
                    opened_dt = datetime.strptime(opened_str, '%Y-%m-%d %H:%M:%S')
                    grp['days_set'].add(opened_dt.strftime('%Y-%m-%d'))
                    in_min = opened_dt.hour * 60 + opened_dt.minute + opened_dt.second / 60.0
                    grp['clock_in_minutes'].append(in_min)
                    if exp_start_min is not None:
                        diff = in_min - exp_start_min
                        if diff <= grace:
                            grp['on_time_count'] += 1
                        else:
                            grp['late_count'] += 1
                            grp['late_minutes_total'] += diff
                except ValueError:
                    pass

            if closed_str:
                if grp['last_clock_out'] is None or closed_str > grp['last_clock_out']:
                    grp['last_clock_out'] = closed_str
                try:
                    closed_dt = datetime.strptime(closed_str, '%Y-%m-%d %H:%M:%S')
                    out_min = closed_dt.hour * 60 + closed_dt.minute + closed_dt.second / 60.0
                    grp['clock_out_minutes'].append(out_min)
                    if exp_end_min is not None and opened_dt is not None:
                        if closed_dt.date() == opened_dt.date():
                            early_diff = exp_end_min - out_min
                            if early_diff > grace:
                                grp['early_leave_count'] += 1
                except ValueError:
                    pass

            if dur_hours > exp_hours + grace_hours:
                grp['overtime_shifts'] += 1
                grp['total_overtime_hours'] += (dur_hours - exp_hours)
            elif status == 'closed' and dur_hours < max(0.0, exp_hours - grace_hours):
                grp['undertime_shifts'] += 1

            if dur_hours > long_shift_threshold:
                grp['long_shift_count'] += 1

            if unlocked:
                s_count = int(item.get('sales_count') or 0)
                r_count = int(item.get('returns_count') or 0)
                s_total = money_dec(item.get('total_sales') or 0)
                grp['sales_count'] += s_count
                grp['returns_count'] += r_count
                grp['total_sales'] += s_total
                total_sales_count += s_count
                total_sales_dec += s_total

                raw_var = item.get('cash_variance')
                if raw_var is not None:
                    var_dec = money_dec(raw_var)
                    grp['net_variance'] += var_dec
                    net_variance_dec += var_dec
                    if var_dec < Decimal('0.00'):
                        grp['total_shortage'] += abs(var_dec)
                    elif var_dec > Decimal('0.00'):
                        grp['total_overage'] += var_dec
                if item.get('has_gap'):
                    grp['gap_shifts'] += 1
                    gap_shifts_total += 1

        employees_out: List[Dict[str, Any]] = []
        for grp in sorted(emp_groups.values(), key=lambda g: (-g['shift_count'], g['username'].lower())):
            emp_hours = grp['total_seconds'] / 3600.0
            shift_count = grp['shift_count']
            closed_cnt = grp['closed_shifts']
            avg_hours = round(emp_hours / shift_count, 2) if shift_count > 0 else 0.0
            longest_h = round(max(grp['durations_hours']), 2) if grp['durations_hours'] else 0.0
            shortest_h = round(min(grp['durations_hours']), 2) if grp['durations_hours'] else 0.0

            avg_in = (
                self._format_minutes_hhmm(sum(grp['clock_in_minutes']) / len(grp['clock_in_minutes']))
                if grp['clock_in_minutes'] else None
            )
            avg_out = (
                self._format_minutes_hhmm(sum(grp['clock_out_minutes']) / len(grp['clock_out_minutes']))
                if grp['clock_out_minutes'] else None
            )

            checked_punct = grp['on_time_count'] + grp['late_count']
            punct_pct = (
                round((grp['on_time_count'] / checked_punct) * 100.0, 1)
                if exp_start_min is not None and checked_punct > 0 else None
            )
            avg_late_min = (
                round(grp['late_minutes_total'] / grp['late_count'], 1)
                if grp['late_count'] > 0 else 0.0
            )

            balanced_shifts = max(0, closed_cnt - grp['gap_shifts'])
            cash_acc_pct = (
                round((balanced_shifts / closed_cnt) * 100.0, 1)
                if closed_cnt > 0 else None
            )

            avg_sales_shift = (
                (grp['total_sales'] / Decimal(str(shift_count)))
                if shift_count > 0 else Decimal('0.00')
            )
            sales_per_hr = (
                (grp['total_sales'] / Decimal(str(round(emp_hours, 4))))
                if emp_hours > 0.001 else Decimal('0.00')
            )

            notes: List[str] = []
            if exp_start_min is not None and checked_punct > 0:
                if grp['late_count'] == 0:
                    notes.append(f"100% on-time clock-in ({grp['on_time_count']}/{checked_punct} shifts)")
                else:
                    notes.append(
                        f"{grp['late_count']} late clock-in(s) out of {checked_punct} "
                        f"(avg {avg_late_min}m late)"
                    )
            if exp_end_min is not None and grp['early_leave_count'] > 0:
                notes.append(f"{grp['early_leave_count']} early clock-out(s)")
            if grp['overtime_shifts'] > 0:
                notes.append(
                    f"{grp['overtime_shifts']} overtime shift(s) "
                    f"(+{round(grp['total_overtime_hours'], 2)}h above {exp_hours:g}h)"
                )
            if grp['undertime_shifts'] > 0:
                notes.append(f"{grp['undertime_shifts']} under-time closed shift(s)")
            if grp['long_shift_count'] > 0:
                notes.append(
                    f"{grp['long_shift_count']} long shift(s) exceeding {long_shift_threshold:g}h (fatigue check)"
                )
            if grp['unclosed_shift_count'] > 0:
                notes.append(f"{grp['unclosed_shift_count']} shift(s) still open > 12h (possible forgotten clock-out)")
            if closed_cnt > 0:
                if grp['gap_shifts'] == 0:
                    notes.append("100% cash drawer accuracy (0 gaps)")
                else:
                    notes.append(
                        f"{grp['gap_shifts']}/{closed_cnt} closed shift(s) with cash gap "
                        f"(net variance {money_str(grp['net_variance'])})"
                    )

            employees_out.append({
                'username': grp['username'],
                'role': grp['role'],
                'shift_count': shift_count,
                'open_shifts': grp['open_shifts'],
                'closed_shifts': closed_cnt,
                'days_worked': len(grp['days_set']),
                'total_hours': round(emp_hours, 2),
                'total_hours_display': self._format_shift_duration(grp['total_seconds']),
                'avg_shift_hours': avg_hours,
                'longest_shift_hours': longest_h,
                'shortest_shift_hours': shortest_h,
                'first_clock_in': grp['first_clock_in'],
                'last_clock_out': grp['last_clock_out'],
                'avg_clock_in_time': avg_in,
                'avg_clock_out_time': avg_out,
                'on_time_count': grp['on_time_count'] if exp_start_min is not None else None,
                'late_count': grp['late_count'] if exp_start_min is not None else None,
                'punctuality_rate_pct': punct_pct,
                'avg_late_minutes': avg_late_min if exp_start_min is not None else None,
                'early_leave_count': grp['early_leave_count'] if exp_end_min is not None else None,
                'overtime_shifts': grp['overtime_shifts'],
                'undertime_shifts': grp['undertime_shifts'],
                'total_overtime_hours': round(grp['total_overtime_hours'], 2),
                'long_shift_count': grp['long_shift_count'],
                'unclosed_shift_count': grp['unclosed_shift_count'],
                'sales_count': grp['sales_count'],
                'returns_count': grp['returns_count'],
                'total_sales': money_str(grp['total_sales']),
                'avg_sales_per_shift': money_str(avg_sales_shift),
                'sales_per_hour': money_str(sales_per_hr),
                'balanced_shifts': balanced_shifts,
                'gap_shifts': grp['gap_shifts'],
                'cash_accuracy_rate_pct': cash_acc_pct,
                'net_cash_variance': money_str(grp['net_variance']),
                'total_shortage': money_str(grp['total_shortage']),
                'total_overage': money_str(grp['total_overage']),
                'working_condition_notes': notes,
            })

        overall_balanced = max(0, closed_shifts_total - gap_shifts_total)
        overall_cash_acc = (
            round((overall_balanced / closed_shifts_total) * 100.0, 1)
            if closed_shifts_total > 0 else None
        )

        return self._scope({
            'timezone': 'Asia/Yangon',
            'filters': {
                'start_date': (start_date or '').strip() or None,
                'end_date': (end_date or '').strip() or None,
                'employee': (employee or '').strip() or None,
            },
            'schedule_criteria': {
                'expected_start_time': (expected_start_time or '').strip() or None,
                'expected_end_time': (expected_end_time or '').strip() or None,
                'expected_shift_hours': exp_hours,
                'grace_minutes': grace,
                'long_shift_threshold_hours': long_shift_threshold,
            },
            'summary': {
                'total_shifts': len(all_items),
                'open_shifts': open_shifts_total,
                'closed_shifts': closed_shifts_total,
                'employee_count': len(employees_out),
                'total_hours': round(total_seconds / 3600.0, 2),
                'total_hours_display': self._format_shift_duration(total_seconds),
                'total_sales_count': total_sales_count,
                'total_sales': money_str(total_sales_dec),
                'net_cash_variance': money_str(net_variance_dec),
                'gap_shifts': gap_shifts_total,
                'cash_accuracy_rate_pct': overall_cash_acc,
            },
            'employees': employees_out,
        }, target_bid, all_branches=is_all, branch_name=target_bname, explicit_branch=explicit)

    def get_ledger_status(self) -> Dict[str, Any]:
        """Check accrual accounting activation status, dates, currency, and ledger counts."""
        acct = self._get_model('accounting')
        if not acct:
            return {"error": "Accrual accounting service is unavailable in this environment."}
        config = acct.config()
        if config is None:
            return self._scope({
                "activated": False,
                "message": "Accrual accounting is not activated yet. Activate it in the Accounting tab with opening balances first.",
            })
        journal_count = acct.Journal.query.count()
        open_payables_count = acct.Payable.query.filter(acct.Payable.balance_minor > 0).count()
        fixed_assets_count = acct.Asset.query.filter(acct.Asset.status != 'disposed').count()
        return self._scope({
            "activated": True,
            "start_date": config.start_date.isoformat() if config.start_date else None,
            "currency": config.currency,
            "locked_through": config.locked_through.isoformat() if config.locked_through else None,
            "journal_count": journal_count,
            "open_payables_count": open_payables_count,
            "fixed_assets_count": fixed_assets_count,
        })

    def get_financial_statement(
        self,
        statement_type: str,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        branch_only: bool = True,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Generate Profit & Loss, Balance Sheet, or Trial Balance from accrual accounting."""
        acct = self._get_model('accounting')
        if not acct:
            return {"error": "Accrual accounting service is unavailable in this environment."}
        kind = (statement_type or '').strip().lower()
        if kind not in ('profit-loss', 'balance-sheet', 'trial-balance'):
            return {"error": "statement_type must be 'profit-loss', 'balance-sheet', or 'trial-balance'."}
        if acct.config() is None:
            return {"error": "Accrual accounting is not activated yet. Activate it in the Accounting tab first."}
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, False)
        if berr:
            return berr
        try:
            location_id = None
            if (explicit or branch_only) and not is_all and target_bid is not None:
                loc = acct.location(target_bid)
                if loc is not None:
                    location_id = loc.id
            stmt = acct.statement(kind, location_id=location_id, start=start_date, end=end_date)
        except Exception as exc:
            return {"error": str(exc)}
        return self._scope({
            "statement_type": stmt.get("kind"),
            "title": stmt.get("title"),
            "scope": "branch" if (explicit and location_id is not None) else ("active_branch" if location_id is not None else "company_wide"),
            "currency": stmt.get("currency"),
            "start_date": stmt.get("start"),
            "end_date": stmt.get("end"),
            "totals": stmt.get("totals", {}),
            "rows": stmt.get("rows", []),
        }, target_bid, all_branches=(location_id is None and not branch_only), branch_name=target_bname, explicit_branch=explicit)

    def get_fifo_inventory_valuation(
        self,
        search: Optional[str] = None,
        branch_only: bool = True,
        limit: int = 25,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Read FIFO inventory valuation totals and product layers from accrual accounting."""
        acct = self._get_model('accounting')
        if not acct:
            return {"error": "Accrual accounting service is unavailable in this environment."}
        if acct.config() is None:
            return {"error": "Accrual accounting is not activated yet. Activate it in the Accounting tab first."}
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, False)
        if berr:
            return berr
        try:
            location_id = None
            if (explicit or branch_only) and not is_all and target_bid is not None:
                loc = acct.location(target_bid)
                if loc is not None:
                    location_id = loc.id
            report = acct.inventory_report(
                location_id=location_id,
                per_page=self._limit(limit, default=25),
                search=(search or '').strip(),
            )
        except Exception as exc:
            return {"error": str(exc)}
        return self._scope({
            "scope": "branch" if (explicit and location_id is not None) else ("active_branch" if location_id is not None else "company_wide"),
            "total_quantity": report.get("total_quantity", 0),
            "total_value": report.get("total_value", "0.00"),
            "returned_items": len(report.get("items", [])),
            "has_more": bool(report.get("has_more")),
            "items": report.get("items", []),
        }, target_bid, all_branches=(location_id is None and not branch_only), branch_name=target_bname, explicit_branch=explicit)

    def get_inventory_reminders(
        self,
        limit: int = 50,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
        all_branches: bool = False,
    ) -> Dict[str, Any]:
        """Get per-item MOQ low-stock reminders (active branch by default, or any/all branches)."""
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, all_branches)
        if berr:
            return berr
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        reminders = self._get_model('inventory_reminders')
        if not reminders:
            return {"error": "Inventory MOQ reminder service is unavailable in this environment."}
        data = reminders.payload(None if is_all else target_bid)
        items = data.get('items', [])[:self._limit(limit, default=50)]
        return self._scope({
            "summary": data.get("summary", {}),
            "email": data.get("email", {}),
            "returned_items": len(items),
            "items": items,
        }, target_bid, all_branches=is_all, branch_name=target_bname, explicit_branch=explicit)

    def compare_branch_catalogs(
        self,
        comparison_branch_ids: Optional[List[int]] = None,
        filter_mode: str = "all",
        limit: int = 30,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Compare a target branch's catalog (active by default, or specified) against other branches."""
        import catalog_differences
        Branch = self._get_model('Branch')
        Product = self._get_model('Product')
        if not Branch or not Product:
            return {"error": "Branch or Product models are unavailable."}
        target_id, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, False)
        if berr:
            return berr
        if is_all:
            target_id = self._branch_id()
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        if target_id is None:
            return {"error": "No active branch selected for catalog comparison."}
        target_branch = self.db.session.get(Branch, target_id)
        if not target_branch:
            return {"error": "Target branch not found."}

        if comparison_branch_ids:
            comp_ids = [int(bid) for bid in comparison_branch_ids if int(bid) != target_id]
            comp_branches = Branch.query.filter(
                Branch.id.in_(comp_ids), Branch.is_active.is_(True)
            ).order_by(Branch.id.asc()).all() if comp_ids else []
        else:
            comp_branches = Branch.query.filter(
                Branch.id != target_id, Branch.is_active.is_(True)
            ).order_by(Branch.id.asc()).all()

        if not comp_branches:
            return self._scope({
                "target_branch_id": target_id,
                "target_branch_name": target_branch.name,
                "compared_branches": [],
                "message": "No other active branches found to compare against.",
                "counts": {},
                "summary": {"missing_from_target": 0, "missing_from_comparisons": 0, "needs_review": 0},
                "differences": [],
            }, target_id, branch_name=target_branch.name, explicit_branch=explicit)

        branch_ids = [target_id] + [b.id for b in comp_branches]
        branch_names = {target_id: target_branch.name, **{b.id: b.name for b in comp_branches}}
        rows = Product.query.filter(Product.branch_id.in_(branch_ids)).all()
        comparison = catalog_differences.compare_catalogs(rows, branch_ids)

        mode = (filter_mode or 'all').strip().lower()
        if mode not in catalog_differences.DIFFERENCE_FILTERS:
            mode = 'all'
        filtered = catalog_differences.filter_differences(comparison['differences'], target_id, mode=mode)
        capped = filtered[:self._limit(limit, default=30)]
        formatted_diffs = []
        for item in capped:
            formatted_diffs.append({
                "name": item.get("name"),
                "barcode": item.get("barcode"),
                "sku": item.get("sku"),
                "product_code": item.get("product_code") if item.get("product_code") is not None else item.get("product_number"),
                "product_number": item.get("product_number") if item.get("product_number") is not None else item.get("product_code"),
                "result": catalog_differences.difference_result_label(item, target_id),
                "present_branches": [branch_names.get(bid, str(bid)) for bid in item.get("present", [])],
                "missing_branches": [branch_names.get(bid, str(bid)) for bid in item.get("missing", [])],
                "conflict": bool(item.get("conflict")),
                "duplicates": [branch_names.get(bid, str(bid)) for bid in item.get("duplicates", [])],
                "unverified": bool(item.get("unverified")),
            })
        return self._scope({
            "target_branch_id": target_id,
            "target_branch_name": target_branch.name,
            "compared_branches": [{"branch_id": b.id, "name": b.name, "code": b.code} for b in comp_branches],
            "counts": {branch_names.get(bid, str(bid)): count for bid, count in comparison.get("counts", {}).items()},
            "summary": comparison.get("summary", {}),
            "filter_mode": mode,
            "total_matching_differences": len(filtered),
            "differences": formatted_diffs,
        }, target_id, branch_name=target_branch.name, explicit_branch=explicit)

    def get_catalog_version_history(
        self,
        scope: Optional[str] = None,
        limit: int = 20,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """List recent bulk catalog import and rollback version-control commits."""
        CatalogCommit = self._get_model('CatalogCommit')
        if not CatalogCommit:
            return {"error": "Catalog version history is unavailable in this environment."}
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, False)
        if berr:
            return berr
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        query = CatalogCommit.query
        scope_clean = (scope or '').strip().lower()
        if scope_clean in ('current', 'all'):
            query = query.filter(CatalogCommit.scope == scope_clean)
            if scope_clean == 'current' and not is_all and target_bid is not None:
                query = query.filter(CatalogCommit.branch_id == target_bid)
        elif not is_all and target_bid is not None:
            query = query.filter(
                or_(CatalogCommit.branch_id == target_bid, CatalogCommit.scope == 'all')
            )
        rows = query.order_by(CatalogCommit.id.desc()).limit(self._limit(limit, default=20)).all()
        commits = []
        for row in rows:
            try:
                summary = json.loads(row.summary_json) if row.summary_json else {}
            except (TypeError, ValueError):
                summary = {}
            commits.append({
                "commit_id": row.id,
                "commit_hash": row.commit_hash,
                "kind": row.kind,
                "scope": row.scope,
                "branch_id": row.branch_id,
                "message": row.message,
                "author_username": row.author_username,
                "source_filename": row.source_filename,
                "summary": summary,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            })
        return self._scope({
            "total_commits": len(commits),
            "commits": commits,
        }, target_bid, all_branches=is_all, branch_name=target_bname, explicit_branch=explicit)

    def get_goods_receipts(self, po_id: Optional[int] = None,
                           po_number: Optional[str] = None,
                           limit: int = 20) -> Dict[str, Any]:
        """List immutable Goods Receipt Notes (GRNs) recorded for purchase orders."""
        GoodsReceipt = self._get_model('GoodsReceipt')
        PurchaseOrder = self._get_model('PurchaseOrder')
        if not GoodsReceipt:
            return {"error": "GoodsReceipt model is unavailable."}
        query = GoodsReceipt.query
        if po_id is not None:
            query = query.filter(GoodsReceipt.purchase_order_id == int(po_id))
        elif (po_number or '').strip() and PurchaseOrder:
            po = PurchaseOrder.query.filter(PurchaseOrder.po_number.ilike(po_number.strip())).first()
            if not po:
                return {"total_receipts": 0, "receipts": [], "message": f"No purchase order found matching '{po_number}'."}
            query = query.filter(GoodsReceipt.purchase_order_id == po.id)
        rows = query.order_by(GoodsReceipt.created_at.desc(), GoodsReceipt.id.desc()).limit(
            self._limit(limit, default=20)
        ).all()
        receipts = []
        for row in rows:
            snap = row.snapshot if isinstance(row.snapshot, dict) else {}
            items = snap.get('items') if isinstance(snap.get('items'), list) else []
            receipts.append({
                "grn_id": row.id,
                "number": row.number,
                "purchase_order_id": row.purchase_order_id,
                "po_number": snap.get("po_number"),
                "supplier_name": snap.get("supplier_name"),
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "item_count": len(items),
                "items": items[:20],
            })
        return {
            "total_receipts": len(receipts),
            "receipts": receipts,
        }

    def get_purchase_invoices(self, po_id: Optional[int] = None,
                              supplier_id: Optional[int] = None,
                              search: Optional[str] = None,
                              limit: int = 20) -> Dict[str, Any]:
        """List recorded supplier purchase invoices matched to received purchase orders."""
        PurchaseInvoice = self._get_model('PurchaseInvoice')
        if not PurchaseInvoice:
            return {"error": "PurchaseInvoice model is unavailable."}
        query = PurchaseInvoice.query
        if po_id is not None:
            query = query.filter(PurchaseInvoice.purchase_order_id == int(po_id))
        if supplier_id is not None:
            query = query.filter(PurchaseInvoice.supplier_id == int(supplier_id))
        if (search or '').strip():
            query = query.filter(PurchaseInvoice.supplier_reference.ilike(f"%{search.strip()}%"))
        rows = query.order_by(PurchaseInvoice.invoice_date.desc(), PurchaseInvoice.created_at.desc()).limit(
            self._limit(limit, default=20)
        ).all()
        invoices = []
        for row in rows:
            snap = row.snapshot if isinstance(row.snapshot, dict) else {}
            invoices.append({
                "purchase_order_id": row.purchase_order_id,
                "po_number": snap.get("po_number"),
                "supplier_id": row.supplier_id,
                "supplier_name": snap.get("supplier_name"),
                "supplier_reference": row.supplier_reference,
                "invoice_date": row.invoice_date.isoformat() if row.invoice_date else None,
                "total_amount": money_str(Decimal(row.total_minor) / Decimal(100)),
                "currency": row.currency,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            })
        return {
            "total_invoices": len(invoices),
            "invoices": invoices,
        }

    def get_receipt_profile(
        self,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Read a branch's receipt customization profile and paper size."""
        Branch = self._get_model('Branch')
        profile_fn = self._get_model('get_branch_receipt_profile')
        if not Branch or not callable(profile_fn):
            return {"error": "Receipt profile lookup is unavailable in this environment."}
        target_id, is_all, _tbname, berr = self._resolve_read_branch(branch_id, branch_name, False)
        if berr:
            return berr
        if is_all:
            target_id = self._branch_id()
        if target_id is None:
            return {"error": "No branch specified or active."}
        branch = self.db.session.get(Branch, target_id)
        if not branch:
            return {"error": f"Branch {target_id} not found."}
        profile = profile_fn(branch)
        return {
            "branch_id": profile.get("branch_id"),
            "branch_name": profile.get("branch_name"),
            "branch_code": profile.get("branch_code"),
            "paper_size": profile.get("paper_size"),
            "has_custom_override": bool(profile.get("has_custom_override")),
            "updated_at": profile.get("updated_at"),
            "receipt_customization": profile.get("receipt_customization", {}),
        }

    def get_tax_and_rounding_settings(self) -> Dict[str, Any]:
        """Read live store currency and Currency & Tax Rounding settings with a worked example."""
        from rounding_utils import (
            DEFAULT_ROUNDING_SETTINGS,
            compute_sale_rounding,
            normalize_rounding_settings,
        )
        rounding_fn = self._get_model('get_rounding_settings')
        currency_fn = self._get_model('get_currency_code')
        suffix_fn = self._get_model('get_currency_suffix')
        cfg = normalize_rounding_settings(
            rounding_fn() if callable(rounding_fn) else DEFAULT_ROUNDING_SETTINGS,
            strict=False,
        )
        code = str(currency_fn() if callable(currency_fn) else 'MMK').upper()
        suffix = str(suffix_fn() if callable(suffix_fn) else currency_label(code))

        mode_labels = {
            'nearest': 'Nearest (Half Up)',
            'up': 'Always Round Up',
            'down': 'Always Round Down',
        }
        target_labels = {
            'total': 'Final Sale Total (keeps exact tax, records Rounding adjustment)',
            'tax': 'Tax Amount (rounds tax directly; Subtotal + Tax = Total)',
        }
        scope_labels = {
            'all': 'All payment methods (Cash, Card, MMQR, Split, Credit)',
            'cash_only': 'Cash payments only',
        }
        enabled = cfg['increment'] > 0
        summary = (
            'Off (keep exact 2-decimal amounts)'
            if not enabled
            else f"{mode_labels[cfg['mode']]} to {cfg['increment']} {suffix} · {target_labels[cfg['target']]} · {scope_labels[cfg['apply_to']]}"
        )
        # Worked example using 166,470 subtotal + 5% tax = 8,323.50 raw tax
        sample = compute_sale_rounding(
            subtotal=Decimal('166470.00'),
            raw_tax=Decimal('8323.50'),
            payment_method='cash',
            settings=cfg,
        )
        return {
            'currency_code': code,
            'currency_suffix': suffix,
            'rounding': {
                'enabled': enabled,
                'increment': cfg['increment'],
                'mode': cfg['mode'],
                'mode_label': mode_labels[cfg['mode']],
                'target': cfg['target'],
                'target_label': target_labels[cfg['target']],
                'apply_to': cfg['apply_to'],
                'apply_to_label': scope_labels[cfg['apply_to']],
                'summary': summary,
            },
            'worked_example': {
                'description': 'Subtotal 166,470 with 5% tax (exact raw tax 8,323.50) paid in cash',
                'subtotal': money_display(Decimal('166470.00'), code),
                'raw_tax': money_display(sample['raw_tax'], code),
                'final_tax': money_display(sample['tax'], code),
                'unrounded_total': money_display(sample['unrounded_total'], code),
                'rounding_adjustment': money_display(sample['rounding_adjustment'], code),
                'total': money_display(sample['total'], code),
            },
        }

    def get_sale_calculation_details(
        self,
        transaction_id: str,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Inspect one sale's tax breakdown, rounding adjustment, and immutable calculation history."""
        Sale = self._get_model('Sale')
        SaleItem = self._get_model('SaleItem')
        Product = self._get_model('Product')
        if not Sale or not SaleItem:
            return {'error': 'Sale models are unavailable.'}
        cleaned = str(transaction_id or '').strip()
        if not cleaned:
            return {'error': 'transaction_id is required.'}
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, False)
        if berr:
            return berr
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        query = self._apply_read_branch_filter(Sale.query, Sale, target_bid, is_all)
        sale = query.filter(Sale.transaction_id == cleaned).first()
        if sale is None and len(cleaned) >= 6:
            # Support receipt number (last 8 chars of transaction_id, case-insensitive)
            matches = query.filter(Sale.transaction_id.ilike(f'%{cleaned}')).order_by(Sale.date.desc()).limit(2).all()
            if len(matches) == 1:
                sale = matches[0]
            elif len(matches) > 1:
                return {'error': f"Multiple sales match '{cleaned}'. Provide the full transaction_id."}
        if sale is None:
            return {'error': f"Sale '{cleaned}' not found in the selected branch."}

        currency_fn = self._get_model('get_currency_code')
        code = str(currency_fn() if callable(currency_fn) else 'MMK').upper()

        snapshot = None
        if getattr(sale, 'receipt_snapshot', None):
            try:
                parsed = json.loads(sale.receipt_snapshot)
                if isinstance(parsed, dict):
                    snapshot = parsed
            except (TypeError, ValueError):
                snapshot = None

        sale_items = SaleItem.query.filter_by(sale_id=sale.id).order_by(SaleItem.id.asc()).all()
        items_out = []
        subtotal_dec = Decimal('0.00')
        for si in sale_items:
            prod = self.db.session.get(Product, si.product_id) if (Product and si.product_id) else None
            unit_price = money_dec(si.price or 0)
            qty = int(si.quantity or 0)
            line_sub = (unit_price * qty).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            line_tax = money_dec(si.tax or 0)
            subtotal_dec += line_sub
            tax_rate = float(prod.tax_rate or 0) if prod else (
                float((line_tax / line_sub * Decimal('100')).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP))
                if line_sub > 0 else 0.0
            )
            items_out.append({
                'name': prod.name if prod else f'Deleted product #{si.product_id}',
                'quantity': qty,
                'unit_price': money_display(unit_price, code),
                'tax_rate': tax_rate,
                'line_subtotal': money_display(line_sub, code),
                'line_tax': money_display(line_tax, code),
            })

        rounding_details = None
        raw_rd = snapshot.get('rounding_details') if isinstance(snapshot, dict) else None
        if isinstance(raw_rd, dict):
            rounding_details = {
                'applied': bool(raw_rd.get('applied')),
                'increment': int(raw_rd.get('increment') or 0),
                'mode': str(raw_rd.get('mode') or 'nearest'),
                'target': str(raw_rd.get('target') or 'total'),
                'apply_to': str(raw_rd.get('apply_to') or 'all'),
                'payment_method': str(raw_rd.get('payment_method') or sale.payment_method or 'cash'),
                'raw_tax': money_display(money_dec(raw_rd.get('raw_tax') or 0), code),
                'final_tax': money_display(money_dec(raw_rd.get('final_tax') or 0), code),
                'tax_rounding_delta': money_display(money_dec(raw_rd.get('tax_rounding_delta') or 0), code),
                'unrounded_total': money_display(money_dec(raw_rd.get('unrounded_total') or 0), code),
                'rounding_adjustment': money_display(money_dec(raw_rd.get('rounding_adjustment') or 0), code),
                'final_total': money_display(money_dec(raw_rd.get('final_total') or 0), code),
            }

        delivery_fee_dec = money_dec(snapshot.get('delivery_fee') or 0) if isinstance(snapshot, dict) else Decimal('0.00')
        coupon_disc_dec = money_dec(getattr(sale, 'coupon_discount', 0) or 0)
        rounding_adj_dec = money_dec(getattr(sale, 'rounding_adjustment', 0) or 0)

        payload = {
            'transaction_id': sale.transaction_id,
            'date': sale.date.isoformat() if sale.date else None,
            'payment_method': sale.payment_method,
            'subtotal': money_display(subtotal_dec, code),
            'tax': money_display(money_dec(sale.tax or 0), code),
            'delivery_fee': money_display(delivery_fee_dec, code),
            'coupon_code': getattr(sale, 'coupon_code', None),
            'coupon_discount': money_display(coupon_disc_dec, code),
            'rounding_adjustment': money_display(rounding_adj_dec, code),
            'total': money_display(money_dec(sale.total or 0), code),
            'cash_received': money_display(money_dec(sale.cash_received), code) if sale.cash_received is not None else None,
            'change_given': money_display(money_dec(sale.refund_amount or 0), code),
            'rounding_details': rounding_details,
            'items': items_out,
        }
        return self._scope(payload, target_bid, all_branches=False, branch_name=target_bname, explicit_branch=explicit)

    def get_label_profiles(
        self,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Read a branch's barcode label printing profiles and default layout."""
        Branch = self._get_model('Branch')
        snapshot_fn = self._get_model('get_label_profiles_snapshot')
        if not Branch or not callable(snapshot_fn):
            return {"error": "Label profile lookup is unavailable in this environment."}
        target_id, is_all, _tbname, berr = self._resolve_read_branch(branch_id, branch_name, False)
        if berr:
            return berr
        if is_all:
            target_id = self._branch_id()
        if target_id is None:
            return {"error": "No branch specified or active."}
        branch = self.db.session.get(Branch, target_id)
        if not branch:
            return {"error": f"Branch {target_id} not found."}
        document, _revision = snapshot_fn(branch)
        default_id = document.get("default_profile_id")
        profiles = []
        for p in document.get("profiles", []):
            profiles.append({
                "id": p.get("id"),
                "name": p.get("name"),
                "printer_reference": p.get("printer_reference") or None,
                "enabled": bool(p.get("enabled", True)),
                "is_default": p.get("id") == default_id,
                "width_mm": p.get("width_mm"),
                "height_mm": p.get("height_mm"),
                "columns": p.get("columns"),
                "horizontal_gap_mm": p.get("horizontal_gap_mm"),
                "vertical_gap_mm": p.get("vertical_gap_mm"),
                "offset_x_mm": p.get("offset_x_mm"),
                "offset_y_mm": p.get("offset_y_mm"),
            })
        return {
            "branch_id": branch.id,
            "branch_name": branch.name,
            "branch_code": branch.code,
            "default_profile_id": default_id,
            "total_profiles": len(profiles),
            "profiles": profiles,
        }

    def get_ledger_vouchers(
        self,
        source_type: Optional[str] = None,
        search: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        limit: int = 20,
    ) -> Dict[str, Any]:
        """Read recent double-entry accounting vouchers/journals with debit & credit lines."""
        acct = self._get_model('accounting')
        if not acct:
            return {"error": "Accrual accounting service is unavailable in this environment."}
        config = acct.config()
        if config is None:
            return {"error": "Accrual accounting is not activated yet. Activate it in the Accounting tab first."}
        q = acct.Journal.query
        if source_type and str(source_type).strip():
            q = q.filter(acct.Journal.source_type == str(source_type).strip())
        if start_date and str(start_date).strip():
            try:
                q = q.filter(acct.Journal.date >= datetime.fromisoformat(str(start_date).strip()).date())
            except ValueError:
                return {"error": "start_date must be YYYY-MM-DD."}
        if end_date and str(end_date).strip():
            try:
                q = q.filter(acct.Journal.date <= datetime.fromisoformat(str(end_date).strip()).date())
            except ValueError:
                return {"error": "end_date must be YYYY-MM-DD."}
        if search and str(search).strip():
            term = f"%{str(search).strip()}%"
            q = q.filter(or_(acct.Journal.memo.ilike(term), acct.Journal.source_key.ilike(term)))
        cap = max(1, min(int(limit or 20), 50))
        journals = q.order_by(acct.Journal.date.desc(), acct.Journal.id.desc()).limit(cap).all()
        prefixes = {
            'sale': 'SV', 'return': 'RV', 'expense': 'EV', 'manual': 'JV',
            'purchase-invoice': 'PV', 'payable-payment': 'PP', 'debt-payment': 'DP',
            'opening': 'OB', 'activation-correction': 'AC',
        }
        account_names: Dict[str, str] = {}
        AccountModel = getattr(acct, 'Account', None)
        if AccountModel is not None:
            for acc in AccountModel.query.all():
                account_names[acc.code] = acc.name
        vouchers = []
        for j in journals:
            prefix = prefixes.get(j.source_type, 'JV')
            lines = []
            debit_minor = 0
            credit_minor = 0
            for ln in (j.lines or []):
                amt = int(ln.amount_minor or 0)
                if amt > 0:
                    debit_minor += amt
                else:
                    credit_minor += abs(amt)
                lines.append({
                    "account_code": ln.account_code,
                    "account_name": account_names.get(ln.account_code),
                    "side": "debit" if amt > 0 else "credit",
                    "amount": money_str(Decimal(abs(amt)) / Decimal(100)),
                    "reference": ln.reference,
                })
            vouchers.append({
                "journal_id": j.id,
                "voucher_ref": f"{prefix}-{j.id:06d}",
                "date": j.date.isoformat() if j.date else None,
                "source_type": j.source_type,
                "memo": j.memo,
                "currency": j.currency,
                "is_reversal": bool(j.reversal_of),
                "total_debit": money_str(Decimal(debit_minor) / Decimal(100)),
                "total_credit": money_str(Decimal(credit_minor) / Decimal(100)),
                "lines": lines,
            })
        return self._scope({
            "currency": config.currency,
            "total_vouchers": len(vouchers),
            "vouchers": vouchers,
        })

    # =========================================================================
    # OPTIMIZED DATABASE TOOLS: UNIVERSAL QUERY, BULK UPDATES, COUPONS, UNITS,
    # MOQ, SUPPLIER AGREEMENTS/COMMS, AND ACCOUNTING VOUCHER WRITES
    # =========================================================================

    def query_pos_records(
        self,
        entity: str,
        search: Optional[str] = None,
        status: Optional[str] = None,
        category: Optional[str] = None,
        min_value: Optional[float] = None,
        max_value: Optional[float] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        sort_by: Optional[str] = None,
        sort_dir: str = "desc",
        limit: int = 30,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
        all_branches: bool = False,
    ) -> Dict[str, Any]:
        """Flexible search, filter, sort, and summary across POS entities (active, target, or all branches)."""
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, all_branches)
        if berr:
            return berr
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        bmap = self._branch_name_map() if (is_all or explicit) else {}
        ent = str(entity or "").strip().lower()
        cap = max(1, min(int(limit or 30), 100))
        term = str(search or "").strip().lower()
        status_filter = str(status or "").strip().lower()
        cat_filter = str(category or "").strip().lower()
        reverse = str(sort_dir or "desc").strip().lower() != "asc"

        def _attach_branch(row: Dict[str, Any], obj: Any) -> Dict[str, Any]:
            if is_all or explicit:
                obid = getattr(obj, "branch_id", None)
                if obid is not None:
                    row["branch_id"] = obid
                    if obid in bmap:
                        row["branch_name"] = bmap[obid]
            return row

        start_dt = end_dt = None
        if date_from and str(date_from).strip():
            try:
                start_dt = datetime.fromisoformat(str(date_from).strip())
            except ValueError:
                return {"error": "date_from must be YYYY-MM-DD."}
        if date_to and str(date_to).strip():
            try:
                end_dt = datetime.fromisoformat(str(date_to).strip())
                if len(str(date_to).strip()) == 10:
                    end_dt = end_dt.replace(hour=23, minute=59, second=59)
            except ValueError:
                return {"error": "date_to must be YYYY-MM-DD."}

        rows_out: List[Dict[str, Any]] = []
        value_key = "value"

        def _date_in_range(dt_val):
            if dt_val is None:
                return start_dt is None and end_dt is None
            if hasattr(dt_val, "tzinfo") and dt_val.tzinfo is not None:
                dt_cmp = dt_val.replace(tzinfo=None)
            elif hasattr(dt_val, "year") and not hasattr(dt_val, "hour"):
                dt_cmp = datetime(dt_val.year, dt_val.month, dt_val.day)
            else:
                dt_cmp = dt_val
            if start_dt and dt_cmp < start_dt:
                return False
            if end_dt and dt_cmp > end_dt:
                return False
            return True

        if ent == "products":
            Model = self._get_model("Product")
            if not Model:
                return {"error": "Product model unavailable."}
            items = self._apply_read_branch_filter(Model.query, Model, target_bid, is_all).all()
            value_key = "price"
            for p in items:
                p_status = "out_of_stock" if (p.stock or 0) <= 0 else ("low_stock" if p.reorder_enabled and (p.stock or 0) <= (p.reorder_point or 0) else "ok")
                hay = f"{p.name or ''} {p.sku or ''} {p.product_number or ''} {p.barcode or ''} {p.category or ''}".lower()
                if term and term not in hay:
                    continue
                if status_filter and status_filter != p_status:
                    continue
                if cat_filter and cat_filter not in str(p.category or "").lower():
                    continue
                rows_out.append(_attach_branch({
                    "id": p.id, "product_id": p.id, "name": p.name, "sku": p.sku,
                    "product_number": p.product_number, "barcode": p.barcode,
                    "category": p.category, "unit": getattr(p, "unit", None),
                    "stock": int(p.stock or 0), "price": float(p.price or 0),
                    "cost": float(p.cost or 0), "reorder_point": int(p.reorder_point or 0),
                    "reorder_enabled": bool(p.reorder_enabled), "status": p_status,
                }, p))
        elif ent == "categories":
            Model = self._get_model("Category")
            if not Model:
                return {"error": "Category model unavailable."}
            items = self._apply_read_branch_filter(Model.query, Model, target_bid, is_all).all()
            value_key = "id"
            for c in items:
                if term and term not in f"{c.name or ''} {getattr(c, 'description', '') or ''}".lower():
                    continue
                rows_out.append(_attach_branch({"id": c.id, "name": c.name, "parent_id": getattr(c, "parent_id", None)}, c))
        elif ent == "units":
            Model = self._get_model("Unit")
            if not Model:
                return {"error": "Unit model unavailable."}
            value_key = "factor_to_base"
            for u in Model.query.all():
                u_status = "active" if u.is_active else "inactive"
                if term and term not in f"{u.name or ''} {u.symbol or ''} {u.unit_type or ''}".lower():
                    continue
                if status_filter and status_filter != u_status:
                    continue
                rows_out.append({
                    "id": u.id, "name": u.name, "symbol": u.symbol,
                    "unit_type": u.unit_type, "factor_to_base": float(u.factor_to_base or 1.0),
                    "is_active": bool(u.is_active), "status": u_status,
                })
        elif ent == "suppliers":
            Model = self._get_model("Supplier")
            if not Model:
                return {"error": "Supplier model unavailable."}
            value_key = "quality_rating"
            for s in Model.query.all():
                hay = f"{s.name or ''} {s.contact_person or ''} {s.phone or ''} {s.email or ''} {s.category or ''}".lower()
                if term and term not in hay:
                    continue
                if cat_filter and cat_filter not in str(s.category or "").lower():
                    continue
                rows_out.append({
                    "id": s.id, "supplier_id": s.id, "name": s.name,
                    "contact_person": s.contact_person, "phone": s.phone, "email": s.email,
                    "category": s.category, "quality_rating": float(getattr(s, "quality_rating", 0) or 0),
                })
        elif ent == "purchase_orders":
            Model = self._get_model("PurchaseOrder")
            if not Model:
                return {"error": "PurchaseOrder model unavailable."}
            value_key = "total"
            for po in Model.query.all():
                if not _date_in_range(po.order_date):
                    continue
                if status_filter and status_filter != str(po.status or "").lower():
                    continue
                hay = f"{po.po_number or ''} {po.notes or ''} {po.status or ''}".lower()
                if term and term not in hay:
                    continue
                rows_out.append({
                    "id": po.id, "po_id": po.id, "po_number": po.po_number,
                    "supplier_id": po.supplier_id, "status": po.status,
                    "total": float(po.total or 0),
                    "created_at": po.order_date.isoformat() if po.order_date else None,
                })
        elif ent == "warehouse_inventory":
            Model = self._get_model("WarehouseInventory")
            Product = self._get_model("Product")
            if not Model:
                return {"error": "WarehouseInventory model unavailable."}
            value_key = "quantity"
            prod_map = {p.id: p.name for p in Product.query.all()} if Product else {}
            for w in Model.query.all():
                pname = prod_map.get(w.product_id, f"Product #{w.product_id}")
                if term and term not in f"{pname} {w.batch_number or ''} {w.notes or ''}".lower():
                    continue
                rows_out.append({
                    "id": w.id, "product_id": w.product_id, "product_name": pname,
                    "quantity": int(w.quantity or 0), "batch_number": w.batch_number,
                    "unit_cost": float(getattr(w, "unit_cost", 0) or 0),
                    "created_at": w.received_date.isoformat() if getattr(w, "received_date", None) else None,
                })
        elif ent == "warehouse_transfers":
            Model = self._get_model("WarehouseTransfer")
            if not Model:
                return {"error": "WarehouseTransfer model unavailable."}
            value_key = "quantity"
            for t in Model.query.all():
                if not _date_in_range(t.created_at):
                    continue
                hay = f"{getattr(t, 'reference', '') or ''} {getattr(t, 'notes', '') or ''} {getattr(t, 'batch_number', '') or ''}".lower()
                if term and term not in hay:
                    continue
                rows_out.append({
                    "id": t.id, "product_id": t.product_id, "quantity": int(t.quantity or 0),
                    "target_branch_id": getattr(t, "target_branch_id", None),
                    "notes": getattr(t, "notes", None),
                    "created_at": t.created_at.isoformat() if t.created_at else None,
                })
        elif ent == "sales":
            Model = self._get_model("Sale")
            if not Model:
                return {"error": "Sale model unavailable."}
            value_key = "total"
            for s in self._apply_read_branch_filter(Model.query, Model, target_bid, is_all).all():
                if not _date_in_range(s.date):
                    continue
                pm = str(getattr(s, "payment_method", "") or "").lower()
                if status_filter and status_filter not in pm:
                    continue
                hay = f"{s.transaction_id or ''} {pm}".lower()
                if term and term not in hay:
                    continue
                rows_out.append(_attach_branch({
                    "id": s.id, "transaction_id": s.transaction_id, "total": float(s.total or 0),
                    "subtotal": float(getattr(s, "subtotal", 0) or 0),
                    "discount": float(getattr(s, "discount", 0) or 0),
                    "payment_method": getattr(s, "payment_method", None),
                    "created_at": s.date.isoformat() if s.date else None,
                }, s))
        elif ent == "customers":
            Model = self._get_model("Customer")
            if not Model:
                return {"error": "Customer model unavailable."}
            value_key = "id"
            for c in self._apply_read_branch_filter(Model.query, Model, target_bid, is_all).all():
                hay = f"{c.name or ''} {c.phone or ''} {c.email or ''} {c.address or ''}".lower()
                if term and term not in hay:
                    continue
                rows_out.append(_attach_branch({
                    "id": c.id, "name": c.name, "phone": c.phone,
                    "email": c.email, "address": c.address,
                    "created_at": c.created_at.isoformat() if getattr(c, "created_at", None) else None,
                }, c))
        elif ent == "debts":
            Model = self._get_model("Debt")
            if not Model:
                return {"error": "Debt model unavailable."}
            value_key = "balance"
            for d in self._apply_read_branch_filter(Model.query, Model, target_bid, is_all).all():
                if not _date_in_range(getattr(d, "date", None)):
                    continue
                if status_filter and status_filter != str(d.status or "").lower():
                    continue
                cname = d.customer.name if getattr(d, "customer", None) else ""
                if term and term not in f"{cname} {d.notes or ''}".lower():
                    continue
                rows_out.append(_attach_branch({
                    "id": d.id, "customer_id": d.customer_id, "customer_name": cname,
                    "amount": float(d.amount or 0), "balance": float(d.balance or 0),
                    "status": d.status, "due_date": d.due_date.isoformat() if getattr(d, "due_date", None) else None,
                    "created_at": d.date.isoformat() if getattr(d, "date", None) else None,
                }, d))
        elif ent == "deliveries":
            Model = self._get_model("Delivery")
            if not Model:
                return {"error": "Delivery model unavailable."}
            value_key = "delivery_fee"
            for d in self._apply_read_branch_filter(Model.query, Model, target_bid, is_all).all():
                if not _date_in_range(getattr(d, "created_at", None)):
                    continue
                if status_filter and status_filter != str(d.stage or "").lower():
                    continue
                hay = f"{d.delivery_number or ''} {d.recipient_name or ''} {d.recipient_phone or ''} {d.stage or ''}".lower()
                if term and term not in hay:
                    continue
                rows_out.append(_attach_branch({
                    "id": d.id, "delivery_number": d.delivery_number,
                    "recipient_name": d.recipient_name, "stage": d.stage,
                    "priority": getattr(d, "priority", None),
                    "delivery_fee": float(getattr(d, "delivery_fee", 0) or 0),
                    "created_at": d.created_at.isoformat() if getattr(d, "created_at", None) else None,
                }, d))
        elif ent == "promotions":
            Model = self._get_model("Promotion")
            Product = self._get_model("Product")
            if not Model:
                return {"error": "Promotion model unavailable."}
            value_key = "discount_value"
            branch_prods = {p.id: p for p in self._apply_read_branch_filter(Product.query, Product, target_bid, is_all).all()} if Product else {}
            for pr in Model.query.all():
                if Product and pr.product_id not in branch_prods:
                    continue
                prod_obj = branch_prods.get(pr.product_id)
                pname = prod_obj.name if prod_obj else f"Product #{pr.product_id}"
                if term and term not in f"{pname} {pr.discount_type or ''}".lower():
                    continue
                rows_out.append(_attach_branch({
                    "id": pr.id, "product_id": pr.product_id, "product_name": pname,
                    "discount_type": pr.discount_type, "discount_value": float(pr.discount_value or 0),
                    "start_date": pr.start_date.isoformat() if pr.start_date else None,
                    "end_date": pr.end_date.isoformat() if pr.end_date else None,
                }, prod_obj or pr))
        elif ent == "coupons":
            Model = self._get_model("Coupon")
            if not Model:
                return {"error": "Coupon model unavailable."}
            value_key = "discount_value"
            q = Model.query
            if not is_all and target_bid is not None:
                q = q.filter(or_(Model.branch_id == target_bid, Model.branch_id.is_(None)))
            for cp in q.all():
                c_status = "active" if cp.is_active else "inactive"
                if status_filter and status_filter != c_status:
                    continue
                if term and term not in f"{cp.code or ''} {cp.name or ''}".lower():
                    continue
                rows_out.append(_attach_branch({
                    "id": cp.id, "code": cp.code, "name": cp.name,
                    "discount_type": cp.discount_type, "discount_value": float(cp.discount_value or 0),
                    "used_count": int(cp.used_count or 0), "usage_limit": cp.usage_limit,
                    "is_active": bool(cp.is_active), "status": c_status,
                    "created_at": cp.created_at.isoformat() if cp.created_at else None,
                }, cp))
        elif ent == "returns":
            Model = self._get_model("ReturnExchange")
            if not Model:
                return {"error": "ReturnExchange model unavailable."}
            value_key = "refund_amount"
            for r in self._apply_read_branch_filter(Model.query, Model, target_bid, is_all).all():
                if not _date_in_range(getattr(r, "created_at", None)):
                    continue
                if status_filter and status_filter != str(getattr(r, "mode", "") or "").lower():
                    continue
                if term and term not in f"{getattr(r, 'workflow_id', '') or ''} {getattr(r, 'reason', '') or ''}".lower():
                    continue
                rows_out.append(_attach_branch({
                    "id": r.id, "workflow_id": getattr(r, "workflow_id", None),
                    "mode": getattr(r, "mode", None), "refund_amount": float(getattr(r, "refund_amount", 0) or 0),
                    "reason": getattr(r, "reason", None),
                    "created_at": r.created_at.isoformat() if getattr(r, "created_at", None) else None,
                }, r))
        elif ent == "shifts":
            Model = self._get_model("CashierShift")
            if not Model:
                return {"error": "CashierShift model unavailable."}
            value_key = "opening_cash"
            for sh in self._apply_read_branch_filter(Model.query, Model, target_bid, is_all).all():
                if not _date_in_range(getattr(sh, "opened_at", None)):
                    continue
                if status_filter and status_filter != str(sh.status or "").lower():
                    continue
                if term and term not in f"{sh.shift_number or ''} {sh.notes or ''}".lower():
                    continue
                rows_out.append(_attach_branch({
                    "id": sh.id, "shift_number": sh.shift_number, "status": sh.status,
                    "user_id": sh.user_id, "opening_cash": float(getattr(sh, "opening_cash", 0) or 0),
                    "closing_cash": float(sh.closing_cash) if getattr(sh, "closing_cash", None) is not None else None,
                    "created_at": sh.opened_at.isoformat() if getattr(sh, "opened_at", None) else None,
                }, sh))
        elif ent == "stock_movements":
            Model = self._get_model("StockMovement")
            if not Model:
                return {"error": "StockMovement model unavailable."}
            value_key = "quantity_change"
            for sm in self._apply_read_branch_filter(Model.query, Model, target_bid, is_all).all():
                if not _date_in_range(getattr(sm, "created_at", None)):
                    continue
                if status_filter and status_filter != str(getattr(sm, "movement_type", "") or "").lower():
                    continue
                if term and term not in f"{getattr(sm, 'movement_type', '') or ''} {getattr(sm, 'notes', '') or ''}".lower():
                    continue
                rows_out.append(_attach_branch({
                    "id": sm.id, "product_id": sm.product_id,
                    "movement_type": getattr(sm, "movement_type", None),
                    "quantity_change": int(getattr(sm, "quantity_change", 0) or 0),
                    "notes": getattr(sm, "notes", None),
                    "created_at": sm.created_at.isoformat() if getattr(sm, "created_at", None) else None,
                }, sm))
        else:
            return {"error": f"Unsupported entity '{entity}'."}

        # Apply numeric min/max value filters.
        if min_value is not None or max_value is not None:
            filtered = []
            for row in rows_out:
                val = row.get(value_key)
                if val is None:
                    continue
                try:
                    num = float(val)
                except (TypeError, ValueError):
                    continue
                if min_value is not None and num < float(min_value):
                    continue
                if max_value is not None and num > float(max_value):
                    continue
                filtered.append(row)
            rows_out = filtered

        # Sort cleanly.
        effective_sort = str(sort_by or "").strip()
        if effective_sort and rows_out and effective_sort in rows_out[0]:
            rows_out.sort(
                key=lambda r: (r.get(effective_sort) is None, r.get(effective_sort) if not isinstance(r.get(effective_sort), str) else r.get(effective_sort).lower()),
                reverse=reverse,
            )
        elif rows_out and "created_at" in rows_out[0]:
            rows_out.sort(key=lambda r: r.get("created_at") or "", reverse=reverse)
        else:
            rows_out.sort(key=lambda r: r.get("id", 0), reverse=reverse)

        nums = [float(r[value_key]) for r in rows_out if isinstance(r.get(value_key), (int, float))]
        summary = {
            "count": len(rows_out),
            "metric": value_key,
            "total_value": money_plain(sum(nums)) if nums else "0.00",
            "min_value": money_plain(min(nums)) if nums else None,
            "max_value": money_plain(max(nums)) if nums else None,
            "avg_value": money_plain(sum(nums) / len(nums)) if nums else None,
        }
        return self._scope({
            "entity": ent,
            "total_matched": len(rows_out),
            "shown": min(len(rows_out), cap),
            "summary": summary,
            "records": rows_out[:cap],
        }, target_bid, all_branches=is_all, branch_name=target_bname, explicit_branch=explicit)

    def bulk_update_products(
        self,
        product_ids: Optional[List[int]] = None,
        category: Optional[str] = None,
        search: Optional[str] = None,
        all_products: bool = False,
        price_set: Optional[float] = None,
        price_delta: Optional[float] = None,
        price_percent_change: Optional[float] = None,
        cost_set: Optional[float] = None,
        cost_delta: Optional[float] = None,
        cost_percent_change: Optional[float] = None,
        stock_set: Optional[int] = None,
        stock_delta: Optional[int] = None,
        reorder_point: Optional[int] = None,
        reorder_enabled: Optional[bool] = None,
        new_category: Optional[str] = None,
        new_unit: Optional[str] = None,
        reason: str = "Bulk update by AI assistant",
    ) -> Dict[str, Any]:
        """Bulk update prices, costs, stock, MOQ, category, or unit across matched branch products."""
        Product = self._get_model("Product")
        if not Product:
            return {"error": "Product model unavailable."}
        has_target = bool(product_ids or (category and str(category).strip()) or (search and str(search).strip()) or all_products)
        if not has_target:
            return {"error": "Specify product_ids, category, search, or all_products=true."}
        has_change = any(v is not None for v in (
            price_set, price_delta, price_percent_change,
            cost_set, cost_delta, cost_percent_change,
            stock_set, stock_delta, reorder_point, reorder_enabled,
            new_category, new_unit,
        ))
        if not has_change:
            return {"error": "Specify at least one field to update (price, cost, stock, MOQ, category, or unit)."}

        q = self._branch_filter(Product.query, Product)
        if product_ids:
            q = q.filter(Product.id.in_([int(pid) for pid in product_ids]))
        candidates = q.all()
        if category and str(category).strip():
            cat_l = str(category).strip().lower()
            candidates = [p for p in candidates if cat_l in str(p.category or "").lower()]
        if search and str(search).strip():
            s_l = str(search).strip().lower()
            candidates = [
                p for p in candidates
                if s_l in f"{p.name or ''} {p.sku or ''} {p.product_number or ''} {p.barcode or ''}".lower()
            ]
        if not candidates:
            return {"error": "No matching products found in the active branch."}

        stock_changes_requested = stock_set is not None or stock_delta is not None
        accounting = getattr(self.db, "accounting", None)
        accounting_active = False
        if stock_changes_requested and accounting is not None:
            try:
                accounting.write_lock()
                accounting_active = accounting.config() is not None
            except AccountingError as exc:
                self.db.session.rollback()
                return {"error": str(exc)}
            except OperationalError:
                self.db.session.rollback()
                return {"error": "Product changes are busy. Reload before retrying."}

        updated_rows = []
        changed_fields_set = set()
        today_iso = datetime.now(pytz.timezone("Asia/Yangon")).date().isoformat()
        try:
            for p in candidates:
                old_price = money_dec(p.price or 0)
                old_cost = money_dec(p.cost or 0)
                old_stock = int(p.stock or 0)

                if price_set is not None:
                    new_p = money_dec(price_set)
                    if new_p < 0:
                        raise ValueError("Selling price cannot be negative.")
                    p.price = float(new_p)
                    changed_fields_set.add("price")
                elif price_delta is not None:
                    new_p = old_price + money_dec(price_delta)
                    if new_p < 0:
                        raise ValueError(f"Price delta would make '{p.name}' negative.")
                    p.price = float(new_p.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP))
                    changed_fields_set.add("price")
                elif price_percent_change is not None:
                    mult = Decimal("1") + (money_dec(price_percent_change) / Decimal("100"))
                    new_p = (old_price * mult).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                    if new_p < 0:
                        raise ValueError(f"Percent change would make '{p.name}' negative.")
                    p.price = float(new_p)
                    changed_fields_set.add("price")

                if cost_set is not None:
                    new_c = money_dec(cost_set)
                    if new_c < 0:
                        raise ValueError("Cost cannot be negative.")
                    p.cost = float(new_c)
                    changed_fields_set.add("cost")
                elif cost_delta is not None:
                    new_c = old_cost + money_dec(cost_delta)
                    if new_c < 0:
                        raise ValueError(f"Cost delta would make '{p.name}' negative.")
                    p.cost = float(new_c.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP))
                    changed_fields_set.add("cost")
                elif cost_percent_change is not None:
                    mult = Decimal("1") + (money_dec(cost_percent_change) / Decimal("100"))
                    new_c = (old_cost * mult).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                    if new_c < 0:
                        raise ValueError(f"Cost percent change would make '{p.name}' negative.")
                    p.cost = float(new_c)
                    changed_fields_set.add("cost")

                if stock_changes_requested:
                    target_stock = int(stock_set) if stock_set is not None else (old_stock + int(stock_delta))
                    if target_stock < 0:
                        raise ValueError(f"Stock change would make '{p.name}' negative ({target_stock}).")
                    delta_val = target_stock - old_stock
                    if delta_val != 0:
                        if accounting_active:
                            accounting.adjust_inventory({
                                "key": "ai-bulk-stock:" + uuid.uuid4().hex,
                                "location_id": accounting.location(p.branch_id).id,
                                "product_id": p.id,
                                "quantity": delta_val,
                                "unit_cost": str(p.cost) if delta_val > 0 else None,
                                "date": today_iso,
                                "reason": str(reason or "Bulk update by AI assistant")[:200],
                            })
                        else:
                            p.stock = target_stock
                        changed_fields_set.add("stock")

                if reorder_point is not None:
                    if int(reorder_point) < 0:
                        raise ValueError("reorder_point must be >= 0.")
                    p.reorder_point = int(reorder_point)
                    changed_fields_set.add("reorder_point")
                if reorder_enabled is not None:
                    p.reorder_enabled = bool(reorder_enabled)
                    changed_fields_set.add("reorder_enabled")
                if new_category is not None and str(new_category).strip():
                    p.category = str(new_category).strip()[:100]
                    changed_fields_set.add("category")
                if new_unit is not None and hasattr(p, "unit"):
                    p.unit = str(new_unit).strip()[:30] or None
                    changed_fields_set.add("unit")

                updated_rows.append({
                    "product_id": p.id,
                    "name": p.name,
                    "previous_price": money_plain(old_price),
                    "new_price": money_plain(p.price or 0),
                    "previous_stock": old_stock,
                    "new_stock": int(p.stock or 0),
                })

            self.db.session.commit()
        except (ValueError, AccountingError) as exc:
            self.db.session.rollback()
            return {"error": str(exc)}
        except Exception as exc:
            self.db.session.rollback()
            return {"error": f"Bulk update failed: {exc}"}

        return self._scope({
            "success": True,
            "updated_count": len(updated_rows),
            "changed_fields": sorted(changed_fields_set),
            "updated_products": updated_rows[:30],
            "message": f"Updated {len(updated_rows)} product(s) ({', '.join(sorted(changed_fields_set))}).",
        })

    def set_product_moq(
        self,
        reorder_point: int,
        product_id: Optional[int] = None,
        sku: Optional[str] = None,
        product_code: Optional[str] = None,
        product_name: Optional[str] = None,
        reorder_enabled: bool = True,
    ) -> Dict[str, Any]:
        """Set a product's MOQ (reorder_point) and toggle low-stock reminder alerts."""
        Product = self._get_model("Product")
        if not Product:
            return {"error": "Product model unavailable."}
        try:
            moq = int(reorder_point)
        except (TypeError, ValueError):
            return {"error": "reorder_point must be a non-negative integer."}
        if moq < 0:
            return {"error": "reorder_point must be at least 0."}

        q = self._branch_filter(Product.query, Product)
        product = None
        if product_id is not None:
            product = q.filter_by(id=int(product_id)).first()
        elif sku and str(sku).strip():
            product = q.filter(Product.sku.ilike(str(sku).strip())).first()
        elif product_code and str(product_code).strip():
            product = q.filter(Product.product_number.ilike(str(product_code).strip())).first()
        elif product_name and str(product_name).strip():
            matches = q.filter(Product.name.ilike(f"%{str(product_name).strip()}%")).all()
            if len(matches) == 1:
                product = matches[0]
            elif len(matches) > 1:
                exact = [m for m in matches if m.name.lower() == str(product_name).strip().lower()]
                if len(exact) == 1:
                    product = exact[0]
                else:
                    return {"error": f"Multiple products matched '{product_name}'. Specify product_id or SKU."}
        else:
            return {"error": "Provide product_id, sku, product_code, or product_name."}

        if not product:
            return {"error": "Product not found in the active branch."}
        try:
            old_moq = int(product.reorder_point or 0)
            product.reorder_point = moq
            product.reorder_enabled = bool(reorder_enabled)
            self.db.session.commit()
        except Exception as exc:
            self.db.session.rollback()
            return {"error": f"Failed to update MOQ: {exc}"}
        return self._scope({
            "success": True,
            "product_id": product.id,
            "product_name": product.name,
            "previous_moq": old_moq,
            "reorder_point": moq,
            "reorder_enabled": bool(product.reorder_enabled),
            "current_stock": int(product.stock or 0),
        })

    def get_coupon_summary(
        self,
        status: str = "all",
        search: Optional[str] = None,
        limit: int = 50,
        branch_id: Optional[int] = None,
        branch_name: Optional[str] = None,
        all_branches: bool = False,
    ) -> Dict[str, Any]:
        """List coupons filtered by status and search (active, target, or all branches)."""
        target_bid, is_all, target_bname, berr = self._resolve_read_branch(branch_id, branch_name, all_branches)
        if berr:
            return berr
        explicit = branch_id is not None or bool(branch_name and str(branch_name).strip())
        Coupon = self._get_model("Coupon")
        if not Coupon:
            return {"error": "Coupon management is unavailable in this environment."}
        q = Coupon.query
        if not is_all and target_bid is not None:
            q = q.filter(or_(Coupon.branch_id == target_bid, Coupon.branch_id.is_(None)))
        now = datetime.now(pytz.timezone("Asia/Yangon")).replace(tzinfo=None)
        st = str(status or "all").strip().lower()
        term = str(search or "").strip().lower()
        cap = max(1, min(int(limit or 50), 100))
        bmap = self._branch_name_map() if (is_all or explicit) else {}
        out = []
        for c in q.order_by(Coupon.id.desc()).all():
            is_expired = bool(c.end_date and c.end_date < now)
            limit_hit = bool(c.usage_limit is not None and (c.used_count or 0) >= c.usage_limit)
            c_state = "expired" if (is_expired or limit_hit) else ("active" if c.is_active else "inactive")
            if st != "all" and st != c_state:
                continue
            if term and term not in f"{c.code or ''} {c.name or ''}".lower():
                continue
            row = {
                "id": c.id,
                "code": c.code,
                "name": c.name,
                "discount_type": c.discount_type,
                "discount_value": money_plain(c.discount_value or 0),
                "coupon_kind": c.coupon_kind,
                "is_active": bool(c.is_active),
                "status": c_state,
                "used_count": int(c.used_count or 0),
                "usage_limit": c.usage_limit,
                "min_subtotal": money_plain(c.min_subtotal or 0),
                "start_date": c.start_date.isoformat() if c.start_date else None,
                "end_date": c.end_date.isoformat() if c.end_date else None,
            }
            if is_all or explicit:
                cbid = getattr(c, "branch_id", None)
                row["branch_id"] = cbid
                row["branch_name"] = bmap.get(cbid, "All Branches") if cbid is not None else "All Branches"
            out.append(row)
        return self._scope(
            {"total_coupons": len(out), "coupons": out[:cap]},
            target_bid, all_branches=is_all, branch_name=target_bname, explicit_branch=explicit,
        )

    def create_coupon(
        self,
        code: str,
        discount_type: str,
        discount_value: float,
        name: Optional[str] = None,
        coupon_kind: str = "time_based",
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        usage_limit: Optional[int] = None,
        min_subtotal: float = 0.0,
        is_active: bool = True,
    ) -> Dict[str, Any]:
        """Create a new coupon code."""
        Coupon = self._get_model("Coupon")
        if not Coupon:
            return {"error": "Coupon management is unavailable in this environment."}
        clean_code = str(code or "").strip().upper()[:40]
        if not clean_code:
            return {"error": "Coupon code is required."}
        if Coupon.query.filter(Coupon.code.ilike(clean_code)).first():
            return {"error": f"Coupon code '{clean_code}' already exists."}
        dtype = str(discount_type or "").strip().lower()
        if dtype not in ("percent", "fixed"):
            return {"error": "discount_type must be 'percent' or 'fixed'."}
        dval = money_dec(discount_value)
        if dval <= 0 or (dtype == "percent" and dval > 100):
            return {"error": "discount_value must be positive (and <= 100 for percent)."}
        ckind = str(coupon_kind or "time_based").strip().lower()
        if ckind not in ("time_based", "usage_limited"):
            return {"error": "coupon_kind must be 'time_based' or 'usage_limited'."}
        s_dt = e_dt = None
        try:
            if start_date and str(start_date).strip():
                s_dt = datetime.fromisoformat(str(start_date).strip())
            if end_date and str(end_date).strip():
                e_dt = datetime.fromisoformat(str(end_date).strip())
                if len(str(end_date).strip()) == 10:
                    e_dt = e_dt.replace(hour=23, minute=59, second=59)
        except ValueError:
            return {"error": "start_date and end_date must be ISO YYYY-MM-DD."}
        if s_dt and e_dt and e_dt < s_dt:
            return {"error": "end_date cannot be before start_date."}
        try:
            coupon = Coupon(
                code=clean_code,
                name=str(name).strip()[:120] if name else clean_code,
                discount_type=dtype,
                discount_value=float(dval),
                coupon_kind=ckind,
                start_date=s_dt,
                end_date=e_dt,
                usage_limit=int(usage_limit) if usage_limit is not None else None,
                min_subtotal=float(money_dec(min_subtotal or 0)),
                is_active=bool(is_active),
                branch_id=self._branch_id(),
            )
            self.db.session.add(coupon)
            self.db.session.commit()
        except Exception as exc:
            self.db.session.rollback()
            return {"error": f"Failed to create coupon: {exc}"}
        return self._scope({
            "success": True,
            "coupon_id": coupon.id,
            "code": coupon.code,
            "discount_type": coupon.discount_type,
            "discount_value": money_plain(coupon.discount_value),
            "is_active": bool(coupon.is_active),
        })

    def update_coupon(
        self,
        coupon_id: Optional[int] = None,
        code: Optional[str] = None,
        name: Optional[str] = None,
        discount_type: Optional[str] = None,
        discount_value: Optional[float] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        usage_limit: Optional[int] = None,
        min_subtotal: Optional[float] = None,
        is_active: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Update an existing coupon by ID or code."""
        Coupon = self._get_model("Coupon")
        if not Coupon:
            return {"error": "Coupon management is unavailable in this environment."}
        coupon = None
        if coupon_id is not None:
            coupon = self.db.session.get(Coupon, int(coupon_id))
        elif code and str(code).strip():
            coupon = Coupon.query.filter(Coupon.code.ilike(str(code).strip())).first()
        else:
            return {"error": "Provide coupon_id or code."}
        if not coupon:
            return {"error": "Coupon not found."}
        changed = []
        try:
            if name is not None:
                coupon.name = str(name).strip()[:120]
                changed.append("name")
            if discount_type is not None:
                dt = str(discount_type).strip().lower()
                if dt not in ("percent", "fixed"):
                    return {"error": "discount_type must be 'percent' or 'fixed'."}
                coupon.discount_type = dt
                changed.append("discount_type")
            if discount_value is not None:
                dv = money_dec(discount_value)
                if dv <= 0 or (coupon.discount_type == "percent" and dv > 100):
                    return {"error": "discount_value must be positive (and <= 100 for percent)."}
                coupon.discount_value = float(dv)
                changed.append("discount_value")
            if start_date is not None:
                coupon.start_date = datetime.fromisoformat(str(start_date).strip()) if str(start_date).strip() else None
                changed.append("start_date")
            if end_date is not None:
                if str(end_date).strip():
                    e_dt = datetime.fromisoformat(str(end_date).strip())
                    if len(str(end_date).strip()) == 10:
                        e_dt = e_dt.replace(hour=23, minute=59, second=59)
                    coupon.end_date = e_dt
                else:
                    coupon.end_date = None
                changed.append("end_date")
            if usage_limit is not None:
                coupon.usage_limit = int(usage_limit)
                changed.append("usage_limit")
            if min_subtotal is not None:
                coupon.min_subtotal = float(money_dec(min_subtotal))
                changed.append("min_subtotal")
            if is_active is not None:
                coupon.is_active = bool(is_active)
                changed.append("is_active")
            self.db.session.commit()
        except ValueError:
            self.db.session.rollback()
            return {"error": "Invalid date or numeric format."}
        except Exception as exc:
            self.db.session.rollback()
            return {"error": f"Failed to update coupon: {exc}"}
        return self._scope({
            "success": True,
            "coupon_id": coupon.id,
            "code": coupon.code,
            "changed_fields": changed,
            "is_active": bool(coupon.is_active),
        })

    def delete_coupon(self, coupon_id: Optional[int] = None, code: Optional[str] = None) -> Dict[str, Any]:
        """Delete a coupon by ID or code."""
        Coupon = self._get_model("Coupon")
        if not Coupon:
            return {"error": "Coupon management is unavailable in this environment."}
        coupon = None
        if coupon_id is not None:
            coupon = self.db.session.get(Coupon, int(coupon_id))
        elif code and str(code).strip():
            coupon = Coupon.query.filter(Coupon.code.ilike(str(code).strip())).first()
        else:
            return {"error": "Provide coupon_id or code."}
        if not coupon:
            return {"error": "Coupon not found."}
        deleted_code, deleted_id = coupon.code, coupon.id
        try:
            self.db.session.delete(coupon)
            self.db.session.commit()
        except Exception as exc:
            self.db.session.rollback()
            return {"error": f"Failed to delete coupon: {exc}"}
        return self._scope({"success": True, "coupon_id": deleted_id, "code": deleted_code, "message": f"Deleted coupon '{deleted_code}'."})

    def get_unit_list(self, include_inactive: bool = False) -> Dict[str, Any]:
        """List configured measurement units."""
        Unit = self._get_model("Unit")
        if not Unit:
            return {"error": "Unit management is unavailable in this environment."}
        q = Unit.query
        if not include_inactive:
            q = q.filter_by(is_active=True)
        rows = q.order_by(Unit.unit_type.asc(), Unit.sort_order.asc(), Unit.id.asc()).all()
        units = [{
            "id": u.id, "name": u.name, "symbol": u.symbol,
            "unit_type": u.unit_type, "base_unit_id": u.base_unit_id,
            "factor_to_base": float(u.factor_to_base or 1.0),
            "is_active": bool(u.is_active),
        } for u in rows]
        return {"total_units": len(units), "units": units}

    def create_unit(
        self,
        name: str,
        symbol: str,
        unit_type: str = "count",
        base_unit_id: Optional[int] = None,
        factor_to_base: float = 1.0,
        is_active: bool = True,
    ) -> Dict[str, Any]:
        """Create a new measurement unit."""
        Unit = self._get_model("Unit")
        if not Unit:
            return {"error": "Unit management is unavailable in this environment."}
        clean_name = str(name or "").strip()[:50]
        clean_sym = str(symbol or "").strip()[:15]
        utype = str(unit_type or "count").strip().lower()
        if not clean_name or not clean_sym:
            return {"error": "Unit name and symbol are required."}
        if Unit.query.filter(or_(Unit.name.ilike(clean_name), Unit.symbol.ilike(clean_sym))).first():
            return {"error": f"Unit '{clean_name}' or symbol '{clean_sym}' already exists."}
        if base_unit_id is not None and not self.db.session.get(Unit, int(base_unit_id)):
            return {"error": f"Base unit {base_unit_id} not found."}
        try:
            unit = Unit(
                name=clean_name,
                symbol=clean_sym,
                unit_type=utype,
                base_unit_id=int(base_unit_id) if base_unit_id is not None else None,
                factor_to_base=float(factor_to_base or 1.0),
                is_active=bool(is_active),
            )
            self.db.session.add(unit)
            self.db.session.commit()
        except Exception as exc:
            self.db.session.rollback()
            return {"error": f"Failed to create unit: {exc}"}
        return {"success": True, "unit_id": unit.id, "name": unit.name, "symbol": unit.symbol, "unit_type": unit.unit_type}

    def update_unit(
        self,
        unit_id: int,
        name: Optional[str] = None,
        symbol: Optional[str] = None,
        factor_to_base: Optional[float] = None,
        is_active: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Update an existing measurement unit."""
        Unit = self._get_model("Unit")
        if not Unit:
            return {"error": "Unit management is unavailable in this environment."}
        unit = self.db.session.get(Unit, int(unit_id))
        if not unit:
            return {"error": f"Unit {unit_id} not found."}
        changed = []
        try:
            if name is not None and str(name).strip():
                unit.name = str(name).strip()[:50]
                changed.append("name")
            if symbol is not None and str(symbol).strip():
                unit.symbol = str(symbol).strip()[:15]
                changed.append("symbol")
            if factor_to_base is not None:
                unit.factor_to_base = float(factor_to_base)
                changed.append("factor_to_base")
            if is_active is not None:
                unit.is_active = bool(is_active)
                changed.append("is_active")
            self.db.session.commit()
        except Exception as exc:
            self.db.session.rollback()
            return {"error": f"Failed to update unit: {exc}"}
        return {"success": True, "unit_id": unit.id, "name": unit.name, "symbol": unit.symbol, "changed_fields": changed}

    def delete_unit(self, unit_id: int) -> Dict[str, Any]:
        """Delete a measurement unit (or deactivate if referenced by child units)."""
        Unit = self._get_model("Unit")
        if not Unit:
            return {"error": "Unit management is unavailable in this environment."}
        unit = self.db.session.get(Unit, int(unit_id))
        if not unit:
            return {"error": f"Unit {unit_id} not found."}
        has_children = Unit.query.filter_by(base_unit_id=unit.id).first() is not None
        try:
            if has_children:
                unit.is_active = False
                self.db.session.commit()
                return {"success": True, "unit_id": unit.id, "deactivated": True, "message": f"Unit '{unit.name}' has dependent units, so it was deactivated."}
            uname = unit.name
            self.db.session.delete(unit)
            self.db.session.commit()
            return {"success": True, "unit_id": int(unit_id), "deleted": True, "message": f"Deleted unit '{uname}'."}
        except Exception as exc:
            self.db.session.rollback()
            return {"error": f"Failed to delete unit: {exc}"}

    def set_supplier_price_agreement(
        self,
        supplier_id: int,
        product_id: int,
        agreed_price: float,
        valid_from: Optional[str] = None,
        valid_to: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create or update a negotiated supplier unit price agreement."""
        Supplier = self._get_model("Supplier")
        Product = self._get_model("Product")
        Agreement = self._get_model("SupplierPriceAgreement")
        if not (Supplier and Product and Agreement):
            return {"error": "Supplier price agreements are unavailable."}
        supplier = self.db.session.get(Supplier, int(supplier_id))
        product = self.db.session.get(Product, int(product_id))
        if not supplier:
            return {"error": f"Supplier {supplier_id} not found."}
        if not product:
            return {"error": f"Product {product_id} not found."}
        price_val = money_dec(agreed_price)
        if price_val < 0:
            return {"error": "agreed_price must be non-negative."}
        vf = vt = None
        try:
            if valid_from and str(valid_from).strip():
                vf = datetime.fromisoformat(str(valid_from).strip())
            if valid_to and str(valid_to).strip():
                vt = datetime.fromisoformat(str(valid_to).strip())
        except ValueError:
            return {"error": "valid_from and valid_to must be YYYY-MM-DD."}
        try:
            existing = Agreement.query.filter_by(supplier_id=supplier.id, product_id=product.id).first()
            if existing:
                existing.agreed_price = float(price_val)
                if vf is not None:
                    existing.valid_from = vf
                if vt is not None:
                    existing.valid_to = vt
                if notes is not None:
                    existing.notes = str(notes).strip()[:200]
                agreement = existing
                action = "updated"
            else:
                agreement = Agreement(
                    supplier_id=supplier.id,
                    product_id=product.id,
                    agreed_price=float(price_val),
                    valid_from=vf or datetime.utcnow(),
                    valid_to=vt,
                    notes=str(notes).strip()[:200] if notes else None,
                )
                self.db.session.add(agreement)
                action = "created"
            self.db.session.commit()
        except Exception as exc:
            self.db.session.rollback()
            return {"error": f"Failed to save supplier price agreement: {exc}"}
        return {
            "success": True,
            "action": action,
            "agreement_id": agreement.id,
            "supplier_id": supplier.id,
            "supplier_name": supplier.name,
            "product_id": product.id,
            "product_name": product.name,
            "agreed_price": money_plain(price_val),
        }

    def log_supplier_communication(
        self,
        supplier_id: int,
        communication_type: str,
        subject: str,
        content: str,
    ) -> Dict[str, Any]:
        """Log a communication entry (call/email/meeting/other) for a supplier."""
        Supplier = self._get_model("Supplier")
        Comm = self._get_model("SupplierCommunication")
        if not (Supplier and Comm):
            return {"error": "Supplier communication log is unavailable."}
        supplier = self.db.session.get(Supplier, int(supplier_id))
        if not supplier:
            return {"error": f"Supplier {supplier_id} not found."}
        ctype = str(communication_type or "other").strip().lower()
        if ctype not in ("call", "email", "meeting", "other"):
            return {"error": "communication_type must be call, email, meeting, or other."}
        try:
            entry = Comm(
                supplier_id=supplier.id,
                communication_type=ctype,
                subject=str(subject or "").strip()[:200],
                content=str(content or "").strip(),
                created_by=self.context.get("user_id"),
            )
            self.db.session.add(entry)
            self.db.session.commit()
        except Exception as exc:
            self.db.session.rollback()
            return {"error": f"Failed to log communication: {exc}"}
        return {
            "success": True,
            "communication_id": entry.id,
            "supplier_id": supplier.id,
            "supplier_name": supplier.name,
            "communication_type": ctype,
            "subject": entry.subject,
        }

    def record_ledger_expense(
        self,
        account_code: str,
        amount: float,
        paid_from: str,
        payee: str,
        description: str,
        date: Optional[str] = None,
        job: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Record a balanced double-entry expense voucher (EV) via the accrual ledger."""
        acct = self._get_model("accounting")
        if not acct:
            return {"error": "Accrual accounting service is unavailable."}
        code = str(account_code or "").strip().upper()
        cash = str(paid_from or "").strip().upper()
        if code not in ("RENT", "UTILITIES", "SALARIES", "GENERAL_EXPENSE"):
            return {"error": "account_code must be RENT, UTILITIES, SALARIES, or GENERAL_EXPENSE."}
        if cash not in ("CASH", "BANK"):
            return {"error": "paid_from must be CASH or BANK."}
        amt_dec = money_dec(amount)
        if amt_dec <= 0:
            return {"error": "amount must be positive."}
        minor = int((amt_dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        post_date = str(date).strip() if (date and str(date).strip()) else datetime.now(pytz.timezone("Asia/Yangon")).date().isoformat()
        payee_clean = str(payee or "").strip()[:160]
        desc_clean = str(description or "").strip()[:600]
        if not payee_clean or not desc_clean:
            return {"error": "payee and description are required."}
        try:
            acct.write_lock()
            config = acct.config()
            if config is None:
                self.db.session.rollback()
                return {"error": "Accrual accounting is not activated yet. Activate opening balances in the Accounting tab first."}
            loc = acct.location(self._branch_id())
            journal = acct.post(
                "expense:ai-" + uuid.uuid4().hex,
                "expense",
                post_date,
                f"{payee_clean}: {desc_clean}",
                [
                    {"location_id": loc.id, "account_code": code, "amount_minor": minor, "reference": payee_clean},
                    {"location_id": loc.id, "account_code": cash, "amount_minor": -minor, "reference": payee_clean},
                ],
                actor_id=self.context.get("user_id"),
                job=str(job).strip()[:200] if job else None,
            )
            self.db.session.commit()
        except AccountingError as exc:
            self.db.session.rollback()
            return {"error": str(exc)}
        except Exception as exc:
            self.db.session.rollback()
            return {"error": f"Failed to record accounting expense: {exc}"}
        return self._scope({
            "success": True,
            "journal_id": journal.id,
            "voucher_ref": f"EV-{journal.id:06d}",
            "date": journal.date.isoformat() if journal.date else post_date,
            "account_code": code,
            "paid_from": cash,
            "amount": money_plain(amt_dec),
            "payee": payee_clean,
            "memo": journal.memo,
        })

    def create_ledger_journal(
        self,
        memo: str,
        lines: List[Dict[str, Any]],
        date: Optional[str] = None,
        job: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Post a balanced double-entry manual journal voucher (JV) via the accrual ledger."""
        acct = self._get_model("accounting")
        if not acct:
            return {"error": "Accrual accounting service is unavailable."}
        from accounting import ACCOUNTS
        if not isinstance(lines, list) or len(lines) < 2:
            return {"error": "A manual journal requires at least 2 balanced lines."}
        post_date = str(date).strip() if (date and str(date).strip()) else datetime.now(pytz.timezone("Asia/Yangon")).date().isoformat()
        clean_memo = str(memo or "").strip()[:1000]
        if not clean_memo:
            return {"error": "memo is required."}
        try:
            acct.write_lock()
            config = acct.config()
            if config is None:
                self.db.session.rollback()
                return {"error": "Accrual accounting is not activated yet. Activate opening balances in the Accounting tab first."}
            loc = acct.location(self._branch_id())
            posted_lines = []
            total_minor = 0
            for idx, row in enumerate(lines, start=1):
                code = str(row.get("account_code") or "").strip().upper()
                if code not in ACCOUNTS or ACCOUNTS[code]["control"]:
                    raise AccountingError(f"Line {idx}: '{code}' is not an allowed non-control account.")
                debit = money_dec(row.get("debit") or 0)
                credit = money_dec(row.get("credit") or 0)
                if debit < 0 or credit < 0 or (debit > 0 and credit > 0) or (debit == 0 and credit == 0):
                    raise AccountingError(f"Line {idx}: specify either a positive debit OR a positive credit.")
                minor = int(((debit - credit) * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
                total_minor += minor
                posted_lines.append({
                    "location_id": loc.id,
                    "account_code": code,
                    "amount_minor": minor,
                    "reference": str(row.get("reference") or "").strip()[:200] or None,
                })
            if total_minor != 0:
                raise AccountingError("Journal lines do not balance (total debits must equal total credits).")
            journal = acct.post(
                "manual:ai-" + uuid.uuid4().hex,
                "manual",
                post_date,
                clean_memo,
                posted_lines,
                actor_id=self.context.get("user_id"),
                job=str(job).strip()[:200] if job else None,
            )
            self.db.session.commit()
        except AccountingError as exc:
            self.db.session.rollback()
            return {"error": str(exc)}
        except Exception as exc:
            self.db.session.rollback()
            return {"error": f"Failed to post manual journal: {exc}"}
        return self._scope({
            "success": True,
            "journal_id": journal.id,
            "voucher_ref": f"JV-{journal.id:06d}",
            "date": journal.date.isoformat() if journal.date else post_date,
            "memo": journal.memo,
            "line_count": len(posted_lines),
        })





def get_all_tools(read_only: bool = False) -> Dict[str, Dict]:
    """Get tool schemas; agent callers receive only safe read-only tools.

    The legacy TOOL_SCHEMAS format is derived from TOOL_METADATA; write tools
    are filtered out via their ``mutates`` flag when ``read_only`` is set."""
    if not read_only:
        return TOOL_SCHEMAS
    return {
        name: schema for name, schema in TOOL_SCHEMAS.items()
        if not TOOL_METADATA[name]['mutates']
    }


def create_tools_instance(db, models: Dict) -> AITools:
    """Factory function to create an AITools instance"""
    return AITools(db, models)
