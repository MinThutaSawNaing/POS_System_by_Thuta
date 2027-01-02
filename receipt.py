"""Receipt snapshot, formatting, and thermal paper helpers."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Iterable, Mapping


RECEIPT_PAPER_58MM = "THERMAL_58MM"
RECEIPT_PAPER_80MM = "THERMAL_80MM"
RECEIPT_PAPER_OPTIONS = {RECEIPT_PAPER_58MM, RECEIPT_PAPER_80MM}
DEFAULT_RECEIPT_PAPER_SIZE = RECEIPT_PAPER_80MM
RECEIPT_SNAPSHOT_VERSION = 2
DEFAULT_RECEIPT_BRAND_NAME = "Parrot POS"
DEFAULT_RECEIPT_FOOTER = "Thank you for your purchase.\nPlease keep your receipt."
RECEIPT_IDENTITY_LIMITS = {
    "brand_name": 100,
    "email": 100,
    "phone": 30,
    "address": 300,
    "footer_message": 200,
    "tagline": 160,
    "tax_id": 60,
    "website": 120,
}


def parse_receipt_bool(value: Any, default: bool = True) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default

PAPER_PROFILES = {
    RECEIPT_PAPER_58MM: {
        "width_mm": 58,
        "content_width_mm": 52,
        "label": "55/58 mm thermal",
    },
    RECEIPT_PAPER_80MM: {
        "width_mm": 80,
        "content_width_mm": 72,
        "label": "80 mm thermal",
    },
}

# Delivery payment states: the driver either collects the money at the door or
# the customer already settled the bill at the counter.
DELIVERY_PAYMENT_COD = "cash_on_delivery"
DELIVERY_PAYMENT_PAID = "paid"
DELIVERY_PAYMENT_STATUSES = {DELIVERY_PAYMENT_COD, DELIVERY_PAYMENT_PAID}
DELIVERY_PAYMENT_LABELS = {
    DELIVERY_PAYMENT_COD: "Cash on Delivery",
    DELIVERY_PAYMENT_PAID: "Already Paid",
}
DEFAULT_DELIVERY_PAYMENT_STATUS = DELIVERY_PAYMENT_COD


def normalize_delivery_payment_status(
    value: Any,
    default: str | None = DEFAULT_DELIVERY_PAYMENT_STATUS,
) -> str | None:
    """Normalize a delivery payment state, falling back to ``default``.

    Callers that must reject unknown input pass ``default=None`` and check for
    ``None``; the print views use the cash-on-delivery default so legacy rows
    keep printing a collect total.
    """
    normalized = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if normalized in DELIVERY_PAYMENT_STATUSES:
        return normalized
    return default


def normalize_receipt_paper_size(value: Any) -> str:
    normalized = str(value or "").strip().upper()
    return normalized if normalized in RECEIPT_PAPER_OPTIONS else DEFAULT_RECEIPT_PAPER_SIZE


def get_paper_profile(value: Any) -> dict[str, Any]:
    return dict(PAPER_PROFILES[normalize_receipt_paper_size(value)])


def detect_receipt_logo_extension(header: bytes) -> str | None:
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if header.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return "webp"
    return None


def normalize_receipt_identity(
    values: Mapping[str, Any] | None,
    branch: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Validate receipt identity and resolve blank contact overrides from a branch."""
    values = values or {}
    branch = branch or {}
    normalized: dict[str, Any] = {
        "brand_name": str(values.get("brand_name") or DEFAULT_RECEIPT_BRAND_NAME).strip(),
        "logo_filename": str(values.get("logo_filename") or "").strip(),
        "email": str(values.get("email") or "").strip() or str(branch.get("email") or "").strip(),
        "phone": str(values.get("phone") or "").strip() or str(branch.get("phone") or "").strip(),
        "address": str(values.get("address") or "").strip() or str(branch.get("address") or "").strip(),
        "tagline": str(values.get("tagline") or "").strip(),
        "tax_id": str(values.get("tax_id") or "").strip(),
        "website": str(values.get("website") or "").strip(),
        "show_branch_name": parse_receipt_bool(values.get("show_branch_name"), default=True),
        "footer_message": str(
            values.get("footer_message")
            if "footer_message" in values
            else DEFAULT_RECEIPT_FOOTER
        ).strip(),
    }

    if not normalized["brand_name"]:
        raise ValueError("Receipt brand name is required")
    for field, limit in RECEIPT_IDENTITY_LIMITS.items():
        if len(normalized[field]) > limit:
            label = field.replace("_", " ").capitalize()
            raise ValueError(f"{label} must be {limit} characters or fewer")

    email = normalized["email"]
    if email and ("@" not in email or email.startswith("@") or email.endswith("@") or "." not in email.rsplit("@", 1)[-1]):
        raise ValueError("Invalid receipt email address")

    return normalized


def calculate_thermal_page_height_mm(content_height_px: Any, safety_mm: int = 3) -> int:
    """Convert browser CSS pixels to a cutter-safe whole millimetre height."""
    try:
        height_px = float(content_height_px)
    except (TypeError, ValueError):
        height_px = 0
    if height_px < 0 or height_px != height_px or height_px == float("inf"):
        height_px = 0
    return max(20, int(((height_px / 96) * 25.4) + safety_mm + 0.999999))


def _money(value: Any) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _iso(value: Any) -> str:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value or "")


def build_receipt_snapshot(
    *,
    transaction_id: str,
    sale_date: Any,
    pos_name: str,
    currency_code: str,
    currency_suffix: str,
    branch: Mapping[str, Any] | None,
    cashier_name: str,
    payment_method: str,
    cash_received: Any,
    change_given: Any,
    payment_breakdown: Mapping[str, Any] | None = None,
    items: Iterable[Mapping[str, Any]],
    subtotal: Any,
    tax: Any,
    total: Any,
    delivery_fee: Any = 0,
    coupon_code: Any = None,
    coupon_discount: Any = 0,
    rounding_adjustment: Any = 0,
    rounding_details: Mapping[str, Any] | None = None,
    receipt_identity: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    snapshot_items = []
    for item in items:
        quantity = int(item.get("quantity") or 0)
        unit_price = _money(item.get("unit_price"))
        tax_amount = _money(item.get("tax_amount"))
        line_subtotal = _money(unit_price * quantity)
        line_total = _money(line_subtotal + tax_amount)
        snapshot_items.append({
            "product_id": item.get("product_id"),
            "name": str(item.get("name") or "Unavailable item"),
            "quantity": quantity,
            "unit_price": unit_price,
            "tax_rate": _money(item.get("tax_rate")),
            "tax_amount": tax_amount,
            "line_subtotal": line_subtotal,
            "line_total": line_total,
        })

    branch = branch or {}
    identity = normalize_receipt_identity(
        receipt_identity or {"brand_name": pos_name},
        branch,
    )
    snapshot_rounding_details = None
    if isinstance(rounding_details, Mapping):
        snapshot_rounding_details = {
            "applied": bool(rounding_details.get("applied")),
            "increment": int(rounding_details.get("increment") or 0),
            "mode": str(rounding_details.get("mode") or "nearest"),
            "target": str(rounding_details.get("target") or "total"),
            "apply_to": str(rounding_details.get("apply_to") or "all"),
            "payment_method": str(rounding_details.get("payment_method") or payment_method or "cash"),
            "raw_tax": _money(rounding_details.get("raw_tax")),
            "final_tax": _money(rounding_details.get("final_tax")),
            "tax_rounding_delta": _money(rounding_details.get("tax_rounding_delta")),
            "unrounded_total": _money(rounding_details.get("unrounded_total")),
            "rounding_adjustment": _money(rounding_details.get("rounding_adjustment")),
            "final_total": _money(rounding_details.get("final_total")),
        }

    return {
        "version": RECEIPT_SNAPSHOT_VERSION,
        "transaction_id": str(transaction_id),
        "sale_datetime": _iso(sale_date),
        "pos_name": str(pos_name or "Parrot POS"),
        "receipt_identity": identity,
        "currency_code": str(currency_code or "USD"),
        "currency_suffix": str(currency_suffix or "$"),
        "branch": {
            "name": str(branch.get("name") or ""),
            "code": str(branch.get("code") or ""),
            "address": str(branch.get("address") or ""),
            "phone": str(branch.get("phone") or ""),
            "email": str(branch.get("email") or ""),
        },
        "cashier": {"name": str(cashier_name or "Unknown")},
        "payment": {
            "method": str(payment_method or "unknown"),
            "cash_received": None if cash_received is None else _money(cash_received),
            "change_given": _money(change_given),
            "breakdown": {
                str(method): _money(amount)
                for method, amount in (payment_breakdown or {}).items()
            },
        },
        "items": snapshot_items,
        "subtotal": _money(subtotal),
        "tax": _money(tax),
        "delivery_fee": _money(delivery_fee),
        "coupon_code": str(coupon_code) if coupon_code else None,
        "coupon_discount": _money(coupon_discount),
        "rounding_adjustment": _money(rounding_adjustment),
        **({"rounding_details": snapshot_rounding_details} if snapshot_rounding_details is not None else {}),
        "total": _money(total),
    }


def format_receipt_money(value: Any, suffix: str) -> str:
    amount = _money(value)
    if str(suffix or "").strip().upper() in ("MMK", "THB") and amount == amount.to_integral_value():
        return f"{int(amount):,} {suffix}".strip()
    return f"{amount:,.2f} {suffix}".strip()


def build_delivery_slip_view(slip: Mapping[str, Any], paper_size: Any) -> dict[str, Any]:
    """Build the print view for a driver's delivery slip from plain data.

    ``slip`` is a plain mapping assembled by the caller (delivery fields,
    packing items and money totals). Money values are quantized with the same
    helper used for sale receipts so both documents stay consistent.
    """
    slip = slip or {}
    profile = get_paper_profile(paper_size)
    suffix = str(slip.get("currency_suffix") or "$")
    branch = dict(slip.get("branch") or {})
    stored_identity = slip.get("receipt_identity")
    if stored_identity:
        identity = normalize_receipt_identity(dict(stored_identity), branch)
    else:
        identity = normalize_receipt_identity(
            {"brand_name": slip.get("brand_name") or DEFAULT_RECEIPT_BRAND_NAME},
            branch,
        )

    items = []
    for raw_item in slip.get("items") or []:
        item = dict(raw_item)
        try:
            quantity = int(item.get("quantity") or 0)
        except (TypeError, ValueError):
            quantity = 0
        items.append({
            "name": str(item.get("name") or "Item"),
            "quantity": quantity,
        })

    order_total = _money(slip.get("order_total"))
    delivery_fee = _money(slip.get("delivery_fee"))
    fee_included_in_sale = bool(slip.get("fee_included_in_sale"))
    bill_total = _money(order_total + delivery_fee)
    payment_status = normalize_delivery_payment_status(slip.get("payment_status")) or DEFAULT_DELIVERY_PAYMENT_STATUS
    is_prepaid = payment_status == DELIVERY_PAYMENT_PAID
    if slip.get("collect_total") is not None:
        collect_total = _money(slip.get("collect_total"))
    elif is_prepaid:
        # Already paid: the whole bill was settled, the driver collects nothing.
        collect_total = Decimal("0.00")
    elif fee_included_in_sale:
        # The fee was charged with the sale, so only the goods are collected.
        collect_total = order_total
    else:
        collect_total = bill_total
    paid_amount = _money(bill_total - collect_total)
    if is_prepaid:
        collect_note = "No cash collection - already paid"
    elif fee_included_in_sale and delivery_fee:
        collect_note = "Delivery fee already paid - collect the order total only"
    else:
        collect_note = "Collect cash on delivery"

    created_at = str(slip.get("created_at") or "")
    try:
        created_at = datetime.fromisoformat(created_at).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        pass

    delivery_address = str(slip.get("delivery_address") or "")

    return {
        "paper_size": normalize_receipt_paper_size(paper_size),
        "paper": profile,
        "is_narrow": profile["width_mm"] == 58,
        "brand_name": identity["brand_name"],
        "logo_filename": identity["logo_filename"],
        "tagline": identity["tagline"],
        "tax_id": identity["tax_id"],
        "website": identity["website"],
        "show_branch_name": identity["show_branch_name"],
        "email": identity["email"],
        "phone": identity["phone"],
        "address_lines": identity["address"].splitlines() if identity["address"] else [],
        "branch": branch,
        "delivery_number": str(slip.get("delivery_number") or ""),
        "stage_label": str(slip.get("stage_label") or slip.get("stage") or ""),
        "priority": str(slip.get("priority") or "normal").capitalize(),
        "created_at": created_at,
        "sale_transaction_id": str(slip.get("sale_transaction_id") or ""),
        "payment_method": str(slip.get("payment_method") or "").replace("_", " ").title(),
        "payment_status": payment_status,
        "payment_status_label": DELIVERY_PAYMENT_LABELS[payment_status],
        "is_cod": payment_status == DELIVERY_PAYMENT_COD,
        "is_prepaid": is_prepaid,
        "fee_included_in_sale": fee_included_in_sale,
        "collect_note": collect_note,
        "recipient_name": str(slip.get("recipient_name") or ""),
        "recipient_phone": str(slip.get("recipient_phone") or ""),
        "delivery_address_lines": delivery_address.splitlines() if delivery_address else [],
        "township": str(slip.get("township") or ""),
        "instructions": str(slip.get("instructions") or ""),
        "courier_name": str(slip.get("courier_name") or ""),
        "courier_phone": str(slip.get("courier_phone") or ""),
        "tracking_code": str(slip.get("tracking_code") or ""),
        "items": items,
        "order_total": order_total,
        "order_total_display": format_receipt_money(order_total, suffix),
        "delivery_fee": delivery_fee,
        "delivery_fee_display": format_receipt_money(delivery_fee, suffix),
        "bill_total": bill_total,
        "bill_total_display": format_receipt_money(bill_total, suffix),
        "paid_amount": paid_amount,
        "paid_amount_display": format_receipt_money(paid_amount, suffix),
        "collect_total": collect_total,
        "collect_total_display": format_receipt_money(collect_total, suffix),
    }


def build_receipt_view(snapshot: Mapping[str, Any], paper_size: Any) -> dict[str, Any]:
    profile = get_paper_profile(paper_size)
    suffix = str(snapshot.get("currency_suffix") or "$")
    transaction_id = str(snapshot.get("transaction_id") or "")
    payment = dict(snapshot.get("payment") or {})
    payment_breakdown = dict(payment.get("breakdown") or {})
    branch = dict(snapshot.get("branch") or {})
    cashier = dict(snapshot.get("cashier") or {})
    stored_identity = snapshot.get("receipt_identity")
    if stored_identity:
        identity = normalize_receipt_identity(dict(stored_identity))
    else:
        # Version-1 snapshots stored the title and contact details separately.
        identity = normalize_receipt_identity(
            {"brand_name": snapshot.get("pos_name") or DEFAULT_RECEIPT_BRAND_NAME},
            branch,
        )

    raw_date = snapshot.get("sale_datetime")
    display_date = str(raw_date or "")
    try:
        display_date = datetime.fromisoformat(display_date).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        pass

    items = []
    for raw_item in snapshot.get("items") or []:
        item = dict(raw_item)
        items.append({
            **item,
            "unit_price_display": format_receipt_money(item.get("unit_price"), suffix),
            "line_subtotal_display": format_receipt_money(item.get("line_subtotal"), suffix),
            "tax_amount_display": format_receipt_money(item.get("tax_amount"), suffix),
            "line_total_display": format_receipt_money(item.get("line_total"), suffix),
            "tax_rate_display": f"{_money(item.get('tax_rate')):g}%",
        })

    return {
        "paper_size": normalize_receipt_paper_size(paper_size),
        "paper": profile,
        "is_narrow": profile["width_mm"] == 58,
        "transaction_id": transaction_id,
        "receipt_number": transaction_id[-8:].upper() if transaction_id else "UNKNOWN",
        "date": display_date,
        "pos_name": identity["brand_name"],
        "brand_name": identity["brand_name"],
        "logo_filename": identity["logo_filename"],
        "tagline": identity["tagline"],
        "tax_id": identity["tax_id"],
        "website": identity["website"],
        "show_branch_name": identity["show_branch_name"],
        "email": identity["email"],
        "phone": identity["phone"],
        "address_lines": identity["address"].splitlines() if identity["address"] else [],
        "footer_lines": identity["footer_message"].splitlines() if identity["footer_message"] else [],
        "branch": branch,
        "cashier_name": str(cashier.get("name") or "Unknown"),
        "payment_method": str(payment.get("method") or "unknown").replace("_", " ").title(),
        "is_cash": str(payment.get("method") or "").lower() == "cash",
        "is_split": str(payment.get("method") or "").lower() == "split_payment",
        "payment_breakdown": [
            {
                "method": str(method).replace("_", " ").title(),
                "amount_display": format_receipt_money(amount, suffix),
            }
            for method, amount in payment_breakdown.items()
        ],
        "items": items,
        "subtotal_display": format_receipt_money(snapshot.get("subtotal"), suffix),
        "tax_display": format_receipt_money(snapshot.get("tax"), suffix),
        "delivery_fee": _money(snapshot.get("delivery_fee")),
        "delivery_fee_display": format_receipt_money(snapshot.get("delivery_fee"), suffix),
        "has_delivery_fee": _money(snapshot.get("delivery_fee")) > 0,
        "coupon_code": snapshot.get("coupon_code"),
        "coupon_discount": _money(snapshot.get("coupon_discount")),
        "coupon_discount_display": format_receipt_money(snapshot.get("coupon_discount"), suffix),
        "has_coupon_discount": _money(snapshot.get("coupon_discount")) > 0,
        "rounding_adjustment": _money(snapshot.get("rounding_adjustment")),
        "rounding_display": (
            f"+{format_receipt_money(_money(snapshot.get('rounding_adjustment')), suffix)}"
            if _money(snapshot.get("rounding_adjustment")) > 0
            else (
                f"-{format_receipt_money(-_money(snapshot.get('rounding_adjustment')), suffix)}"
                if _money(snapshot.get("rounding_adjustment")) < 0
                else format_receipt_money(Decimal("0.00"), suffix)
            )
        ),
        "has_rounding_adjustment": _money(snapshot.get("rounding_adjustment")) != Decimal("0.00"),
        "total_display": format_receipt_money(snapshot.get("total"), suffix),
        "cash_received_display": format_receipt_money(payment.get("cash_received"), suffix),
        "change_display": format_receipt_money(payment.get("change_given"), suffix),
    }


def build_return_exchange_view(record: Mapping[str, Any], paper_size: Any) -> dict[str, Any]:
    """Build the thermal print view for a return/exchange workflow.

    ``record`` is a plain mapping assembled by the caller (workflow metadata,
    returned lines, exchanged lines and money totals). Money values are
    quantized with the same helper used for sale receipts so every document
    stays consistent. Like :func:`build_delivery_slip_view` this is built on the
    fly (no stored snapshot), so a reprint always reflects current catalog names
    and the current branch identity.
    """
    record = record or {}
    profile = get_paper_profile(paper_size)
    suffix = str(record.get("currency_suffix") or "$")
    branch = dict(record.get("branch") or {})
    stored_identity = record.get("receipt_identity")
    if stored_identity:
        identity = normalize_receipt_identity(dict(stored_identity), branch)
    else:
        identity = normalize_receipt_identity(
            {"brand_name": record.get("brand_name") or DEFAULT_RECEIPT_BRAND_NAME},
            branch,
        )

    def _lines(raw_lines: Any) -> list[dict[str, Any]]:
        lines = []
        for raw_line in raw_lines or []:
            line = dict(raw_line)
            try:
                quantity = int(line.get("quantity") or 0)
            except (TypeError, ValueError):
                quantity = 0
            unit_price = _money(line.get("unit_price"))
            tax_amount = _money(line.get("line_tax"))
            line_subtotal = _money(line.get("line_total"))
            tax_rate = _money(line.get("tax_rate"))
            lines.append({
                "name": str(line.get("name") or "Item"),
                "quantity": quantity,
                "unit_price_display": format_receipt_money(unit_price, suffix),
                "line_subtotal_display": format_receipt_money(line_subtotal, suffix),
                "tax_amount": tax_amount,
                "tax_amount_display": format_receipt_money(tax_amount, suffix),
                "tax_rate_display": f"{tax_rate:g}%",
                "line_total_display": format_receipt_money(line_subtotal + tax_amount, suffix),
            })
        return lines

    return_items = _lines(record.get("return_items"))
    exchange_items = _lines(record.get("exchange_items"))
    if return_items and exchange_items:
        document_title = "RETURN & EXCHANGE"
    elif exchange_items:
        document_title = "EXCHANGE"
    else:
        document_title = "RETURN"

    net_total = _money(record.get("net_total"))
    refund_amount = _money(record.get("refund_amount"))
    collected_amount = _money(record.get("collected_amount"))
    exchange_rounding = _money(record.get("exchange_rounding_adjustment"))
    exchange_rounding_display = (
        f"+{format_receipt_money(exchange_rounding, suffix)}"
        if exchange_rounding > 0
        else (
            f"-{format_receipt_money(-exchange_rounding, suffix)}"
            if exchange_rounding < 0
            else format_receipt_money(Decimal("0.00"), suffix)
        )
    )

    settlement = str(record.get("settlement_method") or "").strip().replace("_", " ")
    settlement_label = settlement.title() if settlement else ""

    workflow_id = str(record.get("workflow_id") or "")
    created_at = str(record.get("created_at") or "")
    try:
        created_at = datetime.fromisoformat(created_at).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        pass

    return {
        "paper_size": normalize_receipt_paper_size(paper_size),
        "paper": profile,
        "is_narrow": profile["width_mm"] == 58,
        "brand_name": identity["brand_name"],
        "logo_filename": identity["logo_filename"],
        "tagline": identity["tagline"],
        "tax_id": identity["tax_id"],
        "website": identity["website"],
        "show_branch_name": identity["show_branch_name"],
        "email": identity["email"],
        "phone": identity["phone"],
        "address_lines": identity["address"].splitlines() if identity["address"] else [],
        "footer_lines": identity["footer_message"].splitlines() if identity["footer_message"] else [],
        "branch": branch,
        "document_title": document_title,
        "workflow_number": workflow_id[-8:].upper() if workflow_id else "UNKNOWN",
        "mode": str(record.get("mode") or "").strip().lower(),
        "original_transaction_id": str(record.get("original_transaction_id") or ""),
        "adjustment_transaction_id": str(record.get("adjustment_transaction_id") or ""),
        "created_at": created_at,
        "processed_by": str(record.get("processed_by") or "Unknown"),
        "notes": str(record.get("notes") or ""),
        "settlement_label": settlement_label,
        "return_items": return_items,
        "exchange_items": exchange_items,
        "return_total_display": format_receipt_money(record.get("return_total"), suffix),
        "exchange_total_display": format_receipt_money(record.get("exchange_total"), suffix),
        "has_exchange_rounding": exchange_rounding != Decimal("0.00"),
        "exchange_rounding_display": exchange_rounding_display,
        "net_total": net_total,
        "net_total_display": format_receipt_money(net_total, suffix),
        "refund_amount": refund_amount,
        "refund_amount_display": format_receipt_money(refund_amount, suffix),
        "collected_amount": collected_amount,
        "collected_amount_display": format_receipt_money(collected_amount, suffix),
        "has_return": bool(return_items),
        "has_exchange": bool(exchange_items),
        "is_refund": refund_amount > 0,
        "is_collect": collected_amount > 0,
    }