"""Professional PDF and Excel report builders for stock and purchasing.

The Warehouse and Purchase & Receiving tabs hand their current filters to the
export endpoints; these builders turn the very same rows the tabs render into a
branded, print-ready document (letterhead, KPI summary, striped table, totals
and page numbers) or a filterable workbook.

Presentation only: every builder takes plain dictionaries, so rendering stays
unit-testable without a database and both tabs share one imported look.
"""

from __future__ import annotations

import io
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence
from xml.sax.saxutils import escape

import xlsxwriter
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas as pdf_canvas
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


REPORT_FORMAT_PDF = "pdf"
REPORT_FORMAT_XLSX = "xlsx"
REPORT_FORMATS = (REPORT_FORMAT_PDF, REPORT_FORMAT_XLSX)
DEFAULT_REPORT_FORMAT = REPORT_FORMAT_PDF

PDF_CONTENT_TYPE = "application/pdf"
XLSX_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
)

# Low-stock threshold used by the warehouse APIs (quantity <= 5).
LOW_STOCK_THRESHOLD = 5
EMPTY_CELL = "—"

ACCENT = colors.HexColor("#0d6efd")
TABLE_HEADER_BG = colors.HexColor("#212529")
STRIPE_BG = colors.HexColor("#f2f4f7")
TOTAL_BG = colors.HexColor("#e9ecef")
BORDER = colors.HexColor("#c9cfd8")
MUTED = colors.HexColor("#5c636a")
KPI_BG = colors.HexColor("#f8f9fa")

CELL_FONT_SIZE = 7.5
HEADER_FONT_SIZE = 7.5
BODY_FONT = "Helvetica"
BOLD_FONT = "Helvetica-Bold"

PURCHASE_ORDER_STATUS_LABELS = {
    "draft": "Draft",
    "pending": "Pending approval",
    "approved": "Approved",
    "partially_received": "Partially received",
    "received": "Received",
    "invoiced": "Purchase Invoice",
    "cancelled": "Cancelled",
}


def normalize_report_format(value: Any) -> str:
    """Return a supported report format, defaulting to PDF."""
    normalized = str(value or "").strip().lower()
    return normalized if normalized in REPORT_FORMATS else DEFAULT_REPORT_FORMAT


def report_content_type(report_format: Any) -> str:
    return (
        PDF_CONTENT_TYPE
        if normalize_report_format(report_format) == REPORT_FORMAT_PDF
        else XLSX_CONTENT_TYPE
    )


def report_disposition(filename: str, report_format: Any) -> str:
    """PDFs open for review/printing; workbooks always download."""
    mode = (
        "inline"
        if normalize_report_format(report_format) == REPORT_FORMAT_PDF
        else "attachment"
    )
    return f"{mode}; filename={filename}"


def report_filename(stem: str, report_format: Any, generated_at: Any = None) -> str:
    stamp = (generated_at or datetime.now()).strftime("%Y-%m-%d")
    return f"{_slug(stem)}_{stamp}.{normalize_report_format(report_format)}"


def describe_filters(
    values: Mapping[str, Any],
    *,
    default: str = "No filters applied — all records",
) -> str:
    """Render the active tab filters as one human-readable line."""
    parts = [
        f"{label}: {str(value).strip()}"
        for label, value in values.items()
        if value is not None and str(value).strip() not in ("", "False", "None")
    ]
    return " · ".join(parts) if parts else default


def column(
    key: str,
    label: str,
    *,
    width: float,
    align: str = "left",
    kind: str = "text",
) -> dict[str, Any]:
    """Describe one report column: ``kind`` drives PDF/Excel number formats."""
    return {"key": key, "label": label, "width": width, "align": align, "kind": kind}


def purchase_order_status_label(status: Any) -> str:
    normalized = str(status or "").strip().lower()
    if normalized in PURCHASE_ORDER_STATUS_LABELS:
        return PURCHASE_ORDER_STATUS_LABELS[normalized]
    return str(status or "unknown").replace("_", " ").strip().title() or "Unknown"


ZERO_DECIMAL_CURRENCIES = {"MMK", "THB"}


def is_zero_decimal_currency(currency: Any) -> bool:
    return str(currency or "").strip().upper() in ZERO_DECIMAL_CURRENCIES


def format_money_number(value: Any, currency_suffix: str = "$") -> str:
    """Format a numeric money value; omit trailing .00 for MMK and THB."""
    amount = round(number_value(value), 2)
    if amount == 0:
        amount = 0.0
    if is_zero_decimal_currency(currency_suffix) and amount == int(amount):
        return f"{int(amount):,}"
    return f"{amount:,.2f}"


def format_report_cell(value: Any, kind: str = "text", currency_suffix: str = "$") -> str:
    """Format one cell for display (PDF) — never raises on odd money values."""
    if kind == "money":
        return f"{format_money_number(value, currency_suffix)} {currency_suffix}".strip()
    if kind in ("decimal", "money_fixed"):
        return f"{round(number_value(value), 2):,.2f}"
    if kind == "money_blank_zero":
        amount = round(number_value(value), 2)
        return "" if amount == 0 else f"{amount:,.2f}"
    if kind == "int":
        return f"{int(round(number_value(value))):,}"
    if kind == "percent":
        return f"{number_value(value):.0f}%"
    if kind == "date":
        text = str(value or "").strip()
        return text[:10] if text else EMPTY_CELL
    text = str(value or "").strip()
    return text or EMPTY_CELL


def number_value(value: Any, default: float = 0.0) -> float:
    """Coerce a value to a finite float (None/NaN/inf/unparseable → default)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number or number in (float("inf"), float("-inf")):
        return default
    return number


def round_money_value(value: Any) -> float:
    return round(number_value(value), 2)


def _slug(value: str) -> str:
    cleaned = "".join(
        character if character.isalnum() or character in "-_" else "_"
        for character in str(value or "report").strip().lower()
    )
    return cleaned.strip("_") or "report"


WAREHOUSE_STOCK_COLUMNS = (
    column("product_name", "Product Name", width=34),
    column("product_branch", "Catalog Branch", width=20),
    column("barcode", "Barcode", width=18),
    column("sku", "SKU", width=18),
    column("product_number", "Product Code", width=18),
    column("location", "Location", width=14),
    column("batch_number", "Batch", width=16),
    column("quantity", "Qty", width=9, align="right", kind="int"),
    column("unit_cost", "Unit cost", width=14, align="right", kind="money"),
    column("total_value", "Stock value", width=16, align="right", kind="money"),
    column("main_stock", "Shop stock", width=11, align="right", kind="int"),
    column("received_date", "Received", width=13, align="center", kind="date"),
    column("expiry_date", "Expiry", width=13, align="center", kind="date"),
)

PURCHASE_ORDER_COLUMNS = (
    column("po_number", "PO number", width=24),
    column("supplier_name", "Supplier", width=26),
    column("product_branch", "Product Branch", width=20),
    column("status_label", "Status", width=16, align="center"),
    column("supplier_invoice", "Supplier invoice", width=20),
    column("total_amount", "Amount", width=15, align="right", kind="money"),
    column("items_count", "Lines", width=8, align="right", kind="int"),
    column("total_ordered", "Ordered", width=10, align="right", kind="int"),
    column("total_received", "Received", width=10, align="right", kind="int"),
    column("expected_delivery_date", "Expected", width=13, align="center", kind="date"),
    column("created_at", "Created", width=14, align="center", kind="date"),
    column("created_by", "Created by", width=14),
    column("approved_by", "Approved by", width=14),
)

PURCHASE_ORDER_ITEM_COLUMNS = (
    column("po_number", "PO number", width=24),
    column("product_branch", "Product Branch", width=20),
    column("product_name", "Product Name", width=34),
    column("sku", "SKU", width=18),
    column("product_number", "Product Code", width=18),
    column("ordered_qty", "Ordered", width=10, align="right", kind="int"),
    column("received_qty", "Received", width=10, align="right", kind="int"),
    column("progress_percent", "Progress", width=12, align="right", kind="percent"),
    column("unit_cost", "Unit cost", width=14, align="right", kind="money"),
    column("line_total", "Line total", width=15, align="right", kind="money"),
)


def _common_report_fields(
    *,
    title: str,
    subtitle: str,
    sheet_name: str,
    file_stem: str,
    columns: Sequence[Mapping[str, Any]],
    rows: list[dict[str, Any]],
    totals: dict[str, Any] | None,
    summary: list[dict[str, str]],
    meta: list[dict[str, str]],
    notes: list[str],
    brand: Mapping[str, Any] | None,
    currency_suffix: str = "$",
) -> dict[str, Any]:
    return {
        "title": title,
        "subtitle": subtitle,
        "sheet_name": sheet_name,
        "file_stem": file_stem,
        "columns": [dict(entry) for entry in columns],
        "rows": rows,
        "totals": totals or {},
        "totals_label": "TOTAL",
        "summary": summary,
        "meta": meta,
        "notes": notes,
        "brand": _brand_block(brand),
        "currency_suffix": str(currency_suffix or "$"),
    }


def _report_meta(
    branch_name: str,
    generated_by: str,
    filters_text: str,
    generated_at: Any,
) -> list[dict[str, str]]:
    return [
        {"label": "Branch", "value": str(branch_name or "All branches")},
        {"label": "Generated", "value": _generated_label(generated_at)},
        {"label": "Prepared by", "value": str(generated_by or EMPTY_CELL)},
        {
            "label": "Filters",
            "value": filters_text or "No filters applied — all records",
        },
    ]


def _generated_label(generated_at: Any = None) -> str:
    moment = generated_at or datetime.now()
    if isinstance(moment, str):
        return moment
    return moment.strftime("%Y-%m-%d %H:%M")


def _brand_block(brand: Mapping[str, Any] | None) -> dict[str, Any]:
    """Normalize a brand block, tolerating both raw settings and report output.

    ``address`` arrives from the receipt identity settings while ``address_lines``
    is what the report dict already carries, so builders can be re-normalized
    without dropping the address.
    """
    brand = dict(brand or {})
    raw_address = str(brand.get("address") or "")
    if raw_address.strip():
        address_lines = [line.strip() for line in raw_address.splitlines() if line.strip()]
    else:
        address_lines = [
            str(line).strip() for line in brand.get("address_lines") or [] if str(line).strip()
        ]
    return {
        "name": str(brand.get("name") or "").strip(),
        "address_lines": address_lines,
        "phone": str(brand.get("phone") or "").strip(),
        "email": str(brand.get("email") or "").strip(),
    }

# Sales amounts are accumulated as decimal cents, never binary float sums.
def _sales_money(value: Any):
    from decimal import Decimal, ROUND_HALF_UP
    return Decimal(str(value or 0)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


SALES_MONEY_KEYS = ('total', 'tax', 'cash_received', 'change_given')
SALES_COLUMNS = (
    column('transaction_id', 'Transaction ID', width=38),
    column('date', 'Date / time', width=22),
    column('username', 'Cashier', width=20),
    column('branch_name', 'Branch', width=22),
    column('payment_method', 'Payment method', width=22),
    column('payment_breakdown', 'Payment breakdown', width=48),
    *(column(key, label, width=18, align='right', kind='money') for key, label in (
        ('total', 'Sales total'), ('tax', 'Tax'), ('cash_received', 'Cash received'),
        ('change_given', 'Change given'))),
)


def _sales_payment_label(method):
    return str(method or 'Unknown').replace('_', ' ').title()


def build_sales_report(records, *, brand=None, branch_name='', generated_by='',
                       filters_text='', currency_suffix='$', generated_at=None,
                       period_text='All dates', scope='current'):
    """Presentation-only sales register; checkout change is not a return."""
    # Receipt identity exposes brand_name; report builders use name.
    brand = dict(brand or {})
    brand['name'] = brand.get('name') or brand.get('brand_name') or ''
    rows = []
    for record in records:
        row = dict(record)
        for key in SALES_MONEY_KEYS:
            row[key] = _sales_money(record.get('refund_amount') if key == 'change_given'
                                    else record.get(key))
        method = record.get('payment_method') or 'unknown'
        breakdown = record.get('payment_breakdown')
        # Valid split payments store applied amounts, not cash tendered.
        parts = {str(k): _sales_money(v) for k, v in breakdown.items()} if (
            method == 'split_payment' and isinstance(breakdown, Mapping) and breakdown
        ) else {method: row['total']}
        row['_payment_parts'] = parts
        row['payment_method'] = _sales_payment_label(method)
        row['payment_breakdown'] = '; '.join(
            f'{_sales_payment_label(k)}: {format_money_number(v, currency_suffix)}' for k, v in parts.items()
        )
        date = record.get('date')
        row['date'] = date.strftime('%Y-%m-%d %H:%M:%S') if isinstance(date, datetime) else str(date or '')
        row['username'] = record.get('username') or 'Unknown'
        row['branch_name'] = record.get('branch_name') or 'Unknown'
        rows.append(row)
    totals = {key: sum((row[key] for row in rows), _sales_money(0)) for key in SALES_MONEY_KEYS}
    meta = _report_meta(branch_name, generated_by, filters_text, generated_at)
    identity = _brand_block(brand)
    meta.extend({'label': k, 'value': str(v)} for k, v in (
        ('Business', identity['name']),
        ('Address', ', '.join(identity['address_lines'])),
        ('Phone', identity['phone']), ('Email', identity['email']),
        ('Period', period_text), ('Scope', scope), ('Currency', currency_suffix)))
    return _common_report_fields(
        title='Sales Report', subtitle='Transaction register', sheet_name='Sales Register',
        file_stem='sales_report', columns=SALES_COLUMNS, rows=rows, totals=totals,
        summary=[{'label': 'Transactions', 'value': str(len(rows))}] + [
            {'label': label, 'value': f'{format_money_number(totals[key], currency_suffix)} {currency_suffix}'.strip()}
            for key, label in [('total', 'Sales total'), ('tax', 'Tax'),
                               ('cash_received', 'Cash received'), ('change_given', 'Change given')]],
        meta=meta, notes=[
            'Sales totals include tax. Tax is shown separately, not added again.',
            'Change given is checkout cash change (refund_amount), not actual returns.',
            'Returns and exchanges are reported separately. Payment amounts represent sales allocations, not cash tendered.',
            'Dates follow stored Asia/Yangon wall-clock time; the entire end day is included.',
        ], brand=brand, currency_suffix=currency_suffix)


def build_sales_daily_summary_sheet(report):
    groups = {}
    for row in report['rows']:
        day = row['date'][:10]
        group = groups.setdefault(day, {'date': day, 'transactions': 0,
                                       **{key: _sales_money(0) for key in SALES_MONEY_KEYS}})
        group['transactions'] += 1
        for key in SALES_MONEY_KEYS:
            group[key] += row[key]
    return {
        'name': 'Daily Summary', 'sheet_name': 'Daily Summary', 'title': 'Daily Sales Summary',
        'currency_suffix': report['currency_suffix'], 'meta': report['meta'],
        'columns': [column('date', 'Date', width=16),
                    column('transactions', 'Transactions', width=16, align='right', kind='int'),
                    *[dict(c) for c in SALES_COLUMNS if c['key'] in SALES_MONEY_KEYS]],
        'rows': [groups[key] for key in sorted(groups)],
        'totals': {**report['totals'], 'transactions': len(report['rows'])},
    }


def build_sales_payment_summary_sheet(report):
    groups = {}
    for row in report['rows']:
        for method, amount in row['_payment_parts'].items():
            group = groups.setdefault(method, {'method': _sales_payment_label(method),
                                               'transactions': 0, 'amount': _sales_money(0)})
            group['transactions'] += 1
            group['amount'] += amount
    return {
        'name': 'Payment Summary', 'sheet_name': 'Payment Summary', 'title': 'Payment Summary',
        'currency_suffix': report['currency_suffix'], 'meta': report['meta'],
        'columns': [column('method', 'Payment method', width=24),
                    column('transactions', 'Transactions', width=16, align='right', kind='int'),
                    column('amount', 'Allocated sales', width=20, align='right', kind='money')],
        'rows': [groups[key] for key in sorted(groups)],
        'totals': {'amount': sum((g['amount'] for g in groups.values()), _sales_money(0))},
    }


SALES_ITEM_COLUMNS = (
    column('date', 'Date', width=13),
    column('transaction_id', 'Doc No', width=18),
    column('item_code', 'Item Code', width=14),
    column('item_name', 'Item Description', width=32),
    column('company_name', 'Company Name', width=26),
    column('quantity', 'Qty', width=10, align='right', kind='decimal'),
    column('uom', 'UOM', width=9),
    column('selling_price', 'Unit Price', width=14, align='right', kind='money_fixed'),
    column('discount', 'Disc', width=12, align='right', kind='money_blank_zero'),
    column('total_amount', 'SubTotal', width=15, align='right', kind='money_fixed'),
    column('stock_group', 'Stock Group', width=24),
    column('description_2', 'Description 2', width=26),
)


def _format_sales_item_date(value: Any) -> str:
    """Format a sale date as DD-Mon-YY (e.g. 21-Dec-26) to match accounting exports."""
    if isinstance(value, datetime):
        return value.strftime('%d-%b-%y')
    text = str(value or '').strip()
    if not text:
        return ''
    candidate = text.replace('T', ' ')[:10]
    try:
        return datetime.strptime(candidate, '%Y-%m-%d').strftime('%d-%b-%y')
    except ValueError:
        return text


def build_sales_item_details_sheet(item_records, report):
    """Build an item-level sales breakdown sheet matching the client's 12-column format."""
    rows = []
    total_qty = 0
    total_discount = _sales_money(0)
    total_amount = _sales_money(0)
    for record in item_records or ():
        date_text = _format_sales_item_date(record.get('date'))
        branch_name = str(record.get('branch_name') or 'Unknown')
        company_name = str(record.get('company_name') or '').strip() or f'CASH SALES({branch_name})'
        qty = int(record.get('quantity') or 0)
        discount = _sales_money(record.get('discount'))
        selling_price = _sales_money(record.get('selling_price'))
        line_total = _sales_money(record.get('total_amount'))
        total_qty += qty
        total_discount += discount
        total_amount += line_total
        rows.append({
            'date': date_text,
            'transaction_id': str(record.get('transaction_id') or ''),
            'item_code': str(record.get('item_code') or ''),
            'item_name': str(record.get('item_name') or 'Unknown'),
            'company_name': company_name,
            'quantity': qty,
            'uom': str(record.get('uom') or 'Pcs'),
            'selling_price': selling_price,
            'discount': discount,
            'total_amount': line_total,
            'stock_group': str(record.get('stock_group') or ''),
            'description_2': str(record.get('description_2') or ''),
        })
    return {
        'name': 'Item Sales',
        'sheet_name': 'Item Sales',
        'title': 'Item Sales Breakdown',
        'sheet_style': 'flat_blue',
        'currency_suffix': report['currency_suffix'],
        'meta': report['meta'],
        'columns': list(SALES_ITEM_COLUMNS),
        'rows': rows,
        'totals': {
            'quantity': total_qty,
            'discount': total_discount,
            'total_amount': total_amount,
        },
    }


STOCK_REPORT_COLUMNS = (
    column('branch_name', 'Branch', width=20),
    column('product_name', 'Product Name', width=34),
    column('barcode', 'Barcode', width=18),
    column('sku', 'SKU', width=18),
    column('product_number', 'Product Code', width=18),
    column('category', 'Category', width=24),
    column('unit', 'Unit', width=10, align='center'),
    column('shop_stock', 'Shop Stock', width=13, align='right', kind='int'),
    column('warehouse_stock', 'Warehouse Stock', width=16, align='right', kind='int'),
    column('total_stock', 'Total Stock', width=13, align='right', kind='int'),
    column('sold_qty', 'Sold (Period)', width=14, align='right', kind='int'),
    column('reorder_point', 'Reorder Point', width=14, align='right', kind='int'),
    column('status', 'Status', width=14, align='center'),
    column('cost', 'Unit Cost', width=15, align='right', kind='money'),
    column('price', 'Selling Price', width=15, align='right', kind='money'),
    column('stock_value', 'Stock Value', width=18, align='right', kind='money'),
    column('retail_value', 'Retail Value', width=18, align='right', kind='money'),
)


def build_stock_report_sheet(stock_records, report):
    """Build a stock summary sheet for the Reporting tab Excel workbook."""
    rows = []
    total_shop = 0
    total_warehouse = 0
    total_stock = 0
    total_sold = 0
    total_stock_value = _sales_money(0)
    total_retail_value = _sales_money(0)
    for record in stock_records or ():
        shop_stock = int(round(number_value(record.get('shop_stock'))))
        warehouse_stock = int(round(number_value(record.get('warehouse_stock'))))
        combined_stock = (
            int(round(number_value(record.get('total_stock'))))
            if record.get('total_stock') is not None
            else shop_stock + warehouse_stock
        )
        sold_qty = int(round(number_value(record.get('sold_qty'))))
        reorder_raw = record.get('reorder_point')
        reorder_point = (
            int(round(number_value(reorder_raw)))
            if reorder_raw is not None and str(reorder_raw).strip() != ''
            else ''
        )
        cost = _sales_money(record.get('cost'))
        price = _sales_money(record.get('price'))
        stock_value = (
            _sales_money(record.get('stock_value'))
            if record.get('stock_value') is not None
            else _sales_money(combined_stock * cost)
        )
        retail_value = (
            _sales_money(record.get('retail_value'))
            if record.get('retail_value') is not None
            else _sales_money(combined_stock * price)
        )
        status = str(record.get('status') or '').strip()
        if not status:
            if shop_stock <= 0:
                status = 'Out of Stock'
            elif (
                isinstance(reorder_point, int) and shop_stock <= reorder_point
            ) or shop_stock <= LOW_STOCK_THRESHOLD:
                status = 'Low Stock'
            else:
                status = 'In Stock'
        total_shop += shop_stock
        total_warehouse += warehouse_stock
        total_stock += combined_stock
        total_sold += sold_qty
        total_stock_value += stock_value
        total_retail_value += retail_value
        rows.append({
            'branch_name': str(record.get('branch_name') or 'Unknown'),
            'product_name': str(record.get('product_name') or 'Unknown'),
            'barcode': str(record.get('barcode') or ''),
            'sku': str(record.get('sku') or ''),
            'product_number': str(
                record.get('product_code')
                if record.get('product_code') is not None
                else (record.get('product_number') or '')
            ),
            'category': category_display(record),
            'unit': str(record.get('unit') or ''),
            'shop_stock': shop_stock,
            'warehouse_stock': warehouse_stock,
            'total_stock': combined_stock,
            'sold_qty': sold_qty,
            'reorder_point': reorder_point,
            'status': status,
            'cost': cost,
            'price': price,
            'stock_value': stock_value,
            'retail_value': retail_value,
        })
    return {
        'name': 'Stock Report',
        'sheet_name': 'Stock Report',
        'title': 'Stock Report',
        'currency_suffix': report['currency_suffix'],
        'meta': report['meta'],
        'columns': list(STOCK_REPORT_COLUMNS),
        'rows': rows,
        'totals': {
            'shop_stock': total_shop,
            'warehouse_stock': total_warehouse,
            'total_stock': total_stock,
            'sold_qty': total_sold,
            'stock_value': total_stock_value,
            'retail_value': total_retail_value,
        },
    }


ITEM_HISTORY_COLUMNS = (
    column('date_time', 'Date / time', width=22),
    column('direction_label', 'In / Out', width=12),
    column('movement_label', 'Type', width=22),
    column('shop', 'Shop / Location', width=22),
    column('voucher', 'Voucher / Ref', width=32),
    column('qty_in', 'Qty In', width=12, align='right', kind='int'),
    column('qty_out', 'Qty Out', width=12, align='right', kind='int'),
    column('unit_price', 'Unit price', width=16, align='right', kind='money'),
    column('total_amount', 'Amount', width=18, align='right', kind='money'),
    column('notes', 'Notes', width=36),
)


def build_item_history_report(
    movements,
    *,
    product_info=None,
    brand=None,
    branch_name='',
    generated_by='',
    filters_text='',
    currency_suffix='$',
    generated_at=None,
):
    """Build per-item stock-in and sales history report for Excel/PDF export."""
    product_info = dict(product_info or {})
    brand = dict(brand or {})
    brand['name'] = brand.get('name') or brand.get('brand_name') or ''
    rows = []
    total_in = 0
    total_out = 0
    total_amount = _sales_money(0)
    for m in movements or ():
        is_in = m.get('direction') == 'in'
        qty = int(m.get('quantity') or 0)
        qty_in = qty if is_in else 0
        qty_out = qty if not is_in else 0
        total_in += qty_in
        total_out += qty_out
        amt = _sales_money(m.get('total_amount')) if m.get('total_amount') is not None else None
        if amt is not None:
            total_amount += amt
        rows.append({
            'date_time': str(m.get('date_time') or ''),
            'direction_label': 'IN' if is_in else 'OUT',
            'movement_label': str(m.get('movement_label') or m.get('movement_type') or ''),
            'shop': str(m.get('shop') or 'Unknown'),
            'voucher': str(m.get('voucher') or ''),
            'qty_in': qty_in,
            'qty_out': qty_out,
            'unit_price': _sales_money(m.get('unit_price')) if m.get('unit_price') is not None else '',
            'total_amount': amt if amt is not None else '',
            'notes': str(m.get('notes') or ''),
        })
    item_label = product_info.get('name') or 'Item'
    meta = _report_meta(branch_name, generated_by, filters_text, generated_at)
    meta.extend({'label': k, 'value': str(v)} for k, v in (
        ('Item', item_label),
        ('Barcode', product_info.get('barcode') or '—'),
        ('SKU', product_info.get('sku') or '—'),
        ('Product Code', product_info.get('product_number') or '—'),
        ('Currency', currency_suffix),
    ))
    return _common_report_fields(
        title=f'Item History — {item_label}',
        subtitle='Stock-in and sales movements by shop and voucher',
        sheet_name='Item History',
        file_stem=f"item_history_{product_info.get('id') or 'item'}",
        columns=ITEM_HISTORY_COLUMNS,
        rows=rows,
        totals={'qty_in': total_in, 'qty_out': total_out, 'total_amount': total_amount},
        summary=[
            {'label': 'Events', 'value': str(len(rows))},
            {'label': 'Total In', 'value': str(total_in)},
            {'label': 'Total Out / Sold', 'value': str(total_out)},
            {'label': 'Sales Amount', 'value': f'{format_money_number(total_amount, currency_suffix)} {currency_suffix}'.strip()},
        ],
        meta=meta,
        notes=['All dates and times are shown in Asia/Yangon local time.'],
        brand=brand,
        currency_suffix=currency_suffix,
    )




def build_warehouse_stock_report(
    records: Iterable[Mapping[str, Any]],
    *,
    brand: Mapping[str, Any] | None = None,
    branch_name: str = "",
    generated_by: str = "",
    filters_text: str = "",
    currency_suffix: str = "$",
    generated_at: Any = None,
) -> dict[str, Any]:
    """Stock list for the Warehouse tab: quantity, cost and value per line."""
    rows: list[dict[str, Any]] = []
    product_ids: set[Any] = set()
    total_units = 0
    total_value = 0.0
    low_stock_lines = 0

    for record in records:
        quantity = int(round(number_value(record.get("quantity"))))
        unit_cost = round_money_value(record.get("unit_cost"))
        supplied_value = record.get("total_value")
        value = (
            round_money_value(supplied_value)
            if supplied_value is not None
            else round_money_value(quantity * unit_cost)
        )
        total_units += quantity
        total_value = round_money_value(total_value + value)
        if quantity <= LOW_STOCK_THRESHOLD:
            low_stock_lines += 1
        product_id = record.get("product_id")
        if product_id is not None:
            product_ids.add(product_id)

        rows.append({
            "product_name": str(record.get("product_name") or "Unknown"),
            "product_branch": str(record.get("product_branch") or ""),
            "barcode": record.get("barcode"),
            "sku": record.get("sku") or record.get("product_sku"),
            "product_number": record.get("product_code") if record.get("product_code") is not None else record.get("product_number"),
            "location": record.get("location"),
            "batch_number": record.get("batch_number"),
            "quantity": quantity,
            "unit_cost": unit_cost,
            "total_value": value,
            "main_stock": int(round(number_value(record.get("main_stock")))),
            "received_date": record.get("received_date"),
            "expiry_date": record.get("expiry_date"),
        })

    summary = [
        {"label": "Products in stock", "value": f"{len(product_ids):,}"},
        {"label": "Stock lines", "value": f"{len(rows):,}"},
        {"label": "Units in warehouse", "value": f"{total_units:,}"},
        {
            "label": "Stock value",
            "value": format_report_cell(total_value, "money", currency_suffix),
        },
        {
            "label": f"Low stock lines (≤ {LOW_STOCK_THRESHOLD})",
            "value": f"{low_stock_lines:,}",
        },
    ]
    return _common_report_fields(
        title="Warehouse Stock List",
        subtitle="Stock held in the warehouse before restocking the shop floor",
        sheet_name="Stock List",
        file_stem="warehouse_stock_list",
        columns=WAREHOUSE_STOCK_COLUMNS,
        rows=rows,
        totals={"quantity": total_units, "total_value": total_value},
        summary=summary,
        meta=_report_meta(branch_name, generated_by, filters_text, generated_at),
        notes=[
            f"Low stock lines hold {LOW_STOCK_THRESHOLD} units or fewer.",
            "Stock value is warehouse quantity × unit cost.",
        ],
        brand=brand,
        currency_suffix=currency_suffix,
    )


def category_display(record: Mapping[str, Any]) -> str:
    """Report-only category label, including compatibility with split inputs."""
    path = str(record.get("category_path") or "").strip()
    if path:
        return path
    category = str(record.get("category") or "").strip()
    if not category:
        return "Uncategorized"
    parent = str(record.get("parent_category") or "").strip()
    # Some callers already supply the full path in the legacy category field.
    parts = [part.strip() for part in category.split("/")]
    parents = [part.strip() for part in parent.split("/")] if parent else []
    if parents and parts[:len(parents)] != parents:
        return f"{parent} / {category}"
    return category


def top_level_category_display(record: Mapping[str, Any]) -> str:
    """Top-level category (root group) label for reports and exports."""
    explicit = str(record.get("top_level_category") or "").strip()
    if explicit:
        return explicit
    full = category_display(record)
    if full == "Uncategorized":
        return "Uncategorized"
    parts = [part.strip() for part in full.split("/") if part.strip()]
    return parts[0] if parts else full


def build_product_catalog_report(
    records: Iterable[Mapping[str, Any]],
    *,
    brand: Mapping[str, Any] | None = None,
    branch_name: str = "",
    generated_by: str = "",
    filters_text: str = "",
    currency_suffix: str = "$",
    generated_at: Any = None,
    include_branch: bool = False,
    include_cost: bool = False,
) -> dict[str, Any]:
    """Build a simple catalog list for checking products outside the dashboard."""
    rows = []
    for record in records:
        category_absent = not (str(record.get("category_path") or "").strip()
                               or str(record.get("category") or "").strip())
        row = {
            "branch": record.get("branch"),
            "branch_code": record.get("branch_code"),
            "barcode": record.get("barcode"),
            "sku": record.get("sku"),
            "product_number": record.get("product_code") if record.get("product_code") is not None else record.get("product_number"),
            "product_name": str(record.get("product_name") or ""),
            "top_level_category": top_level_category_display(record),
            "parent_category": record.get("parent_category"),
            "category": category_display(record),
            "_category_absent": category_absent,
            "price": round_money_value(record.get("price")),
            "stock": int(round(number_value(record.get("stock")))),
            "unit": record.get("unit"),
            "tax_rate": number_value(record.get("tax_rate")),
        }
        if include_cost:
            raw_cost = record.get("cost")
            row["cost"] = round_money_value(raw_cost) if raw_cost is not None else None
        rows.append(row)
    return _common_report_fields(
        title="Product List",
        subtitle="Product catalog for reference",
        sheet_name="Products",
        file_stem="product_list",
        columns=(
            *((column("branch_code", "Branch Code", width=14), column("branch", "Branch", width=18))
              if include_branch else ()),
            column("barcode", "Barcode", width=18),
            column("sku", "SKU", width=18),
            column("product_number", "Product Code", width=18),
            column("product_name", "Product Name", width=32),
            column("top_level_category", "Top Level Category (Group)", width=24),
            column("category", "Category", width=32),
            column("price", "Selling Price", width=14, align="right", kind="money"),
            *((column("cost", "Cost", width=13, align="right", kind="money"),)
              if include_cost else ()),
            column("stock", "Stock", width=10, align="right", kind="int"),
            column("unit", "Unit", width=10, align="center"),
            column("tax_rate", "Tax rate", width=10, align="right", kind="percent"),
        ),
        rows=rows,
        totals={"stock": sum(row["stock"] for row in rows)},
        summary=[
            {"label": "Products", "value": f"{len(rows):,}"},
            {"label": "Total stock", "value": f"{sum(row['stock'] for row in rows):,}"},
        ],
        meta=_report_meta(branch_name, generated_by, filters_text, generated_at),
        notes=[],
        brand=brand,
        currency_suffix=currency_suffix,
    )


def build_catalog_differences_report(
    records: Iterable[Mapping[str, Any]],
    *,
    brand: Mapping[str, Any] | None = None,
    branch_name: str = "",
    generated_by: str = "",
    filters_text: str = "",
    summary_counts: Mapping[str, int] | None = None,
    generated_at: Any = None,
) -> dict[str, Any]:
    """Branch catalogue gaps: what is missing where, plus the rows to review."""
    rows = [{
        "product_name": str(record.get("product_name") or ""),
        "barcode": record.get("barcode"),
        "sku": record.get("sku"),
        "product_number": record.get("product_code") if record.get("product_code") is not None else record.get("product_number"),
        "present_in": str(record.get("present_in") or ""),
        "missing_from": str(record.get("missing_from") or ""),
        "result": str(record.get("result") or ""),
        "details": str(record.get("details") or ""),
    } for record in records]
    counts = dict(summary_counts or {})
    summary = [
        {"label": "Differences listed", "value": f"{len(rows):,}"},
        {"label": "Missing from target", "value": f"{int(counts.get('missing_from_target', 0)):,}"},
        {"label": "Missing from comparison branches",
         "value": f"{int(counts.get('missing_from_comparisons', 0)):,}"},
        {"label": "Needs review", "value": f"{int(counts.get('needs_review', 0)):,}"},
    ]
    return _common_report_fields(
        title="Catalog Differences",
        subtitle="Products one branch carries and another is missing",
        sheet_name="Differences",
        file_stem="catalog_differences",
        columns=(
            column("product_name", "Product", width=32),
            column("barcode", "Barcode", width=18),
            column("sku", "SKU", width=18),
            column("product_number", "Product Code", width=18),
            column("present_in", "Present in", width=26),
            column("missing_from", "Missing from", width=26),
            column("result", "Result", width=16),
            column("details", "Details", width=34),
        ),
        rows=rows,
        totals=None,
        summary=summary,
        meta=_report_meta(branch_name, generated_by, filters_text, generated_at),
        notes=[
            "Products are matched by catalog ID or barcode, then by SKU when both "
            "records have no barcode. Products without any identifier are matched by "
            "name and flagged for manual review.",
            "Only products that differ between the selected branches are listed; "
            "identical products are hidden.",
        ],
        brand=brand,
    )


LOW_STOCK_COLUMNS = (
    column("product_name", "Product Name", width=34),
    column("barcode", "Barcode", width=18),
    column("sku", "SKU", width=18),
    column("product_number", "Product Code", width=18),
    column("top_level_category", "Top Level Category (Group)", width=22),
    column("category", "Category", width=18),
    column("current_stock", "On hand", width=10, align="right", kind="int"),
    column("reorder_point", "Reorder at", width=11, align="right", kind="int"),
    column("suggested_qty", "Suggested qty", width=13, align="right", kind="int"),
    column("unit_cost", "Unit cost", width=14, align="right", kind="money"),
    column("estimated_cost", "Estimated cost", width=16, align="right", kind="money"),
)


def build_low_stock_report(
    records: Iterable[Mapping[str, Any]],
    *,
    brand: Mapping[str, Any] | None = None,
    branch_name: str = "",
    generated_by: str = "",
    filters_text: str = "",
    currency_suffix: str = "$",
    generated_at: Any = None,
) -> dict[str, Any]:
    """Reorder worksheet: what is at or below its reorder point and how much to buy."""
    rows: list[dict[str, Any]] = []
    out_of_stock = 0
    for record in records:
        current = int(round(number_value(record.get("current_stock"))))
        suggested = int(round(number_value(record.get("suggested_reorder_qty"))))
        unit_cost = round_money_value(record.get("unit_cost"))
        supplied = record.get("estimated_cost")
        estimated = (round_money_value(supplied) if supplied is not None
                     else round_money_value(suggested * unit_cost))
        if current <= 0:
            out_of_stock += 1
        rows.append({
            "product_name": str(record.get("name") or record.get("product_name") or "Unknown"),
            "barcode": record.get("barcode"),
            "sku": record.get("sku"),
            "product_number": record.get("product_code") if record.get("product_code") is not None else record.get("product_number"),
            "top_level_category": top_level_category_display(record),
            "category": category_display(record),
            "_category_absent": not (str(record.get("category_path") or "").strip()
                                     or str(record.get("category") or "").strip()),
            "current_stock": current,
            "reorder_point": int(round(number_value(record.get("reorder_point")))),
            "suggested_qty": suggested,
            "unit_cost": unit_cost,
            "estimated_cost": estimated,
        })

    units = sum(row["suggested_qty"] for row in rows)
    estimate = round_money_value(sum(row["estimated_cost"] for row in rows))
    return _common_report_fields(
        title="Low Stock Report",
        subtitle="Products at or below their reorder point with suggested purchase quantities",
        sheet_name="Low Stock",
        file_stem="low_stock_report",
        columns=LOW_STOCK_COLUMNS,
        rows=rows,
        totals={"suggested_qty": units, "estimated_cost": estimate},
        summary=[
            {"label": "Products to reorder", "value": f"{len(rows):,}"},
            {"label": "Out of stock", "value": f"{out_of_stock:,}"},
            {"label": "Units to order", "value": f"{units:,}"},
            {
                "label": "Estimated cost",
                "value": format_report_cell(estimate, "money", currency_suffix),
            },
        ],
        meta=_report_meta(branch_name, generated_by, filters_text, generated_at),
        notes=[
            "A product is listed when its stock is at or below its reorder point.",
            "Estimated cost uses the current unit cost and the suggested quantity.",
        ],
        brand=brand,
        currency_suffix=currency_suffix,
    )


def build_purchase_order_report(
    records: Iterable[Mapping[str, Any]],
    *,
    brand: Mapping[str, Any] | None = None,
    branch_name: str = "",
    generated_by: str = "",
    filters_text: str = "",
    currency_suffix: str = "$",
    generated_at: Any = None,
) -> dict[str, Any]:
    """Purchase order register for the Purchase & Receiving tab."""
    rows: list[dict[str, Any]] = []
    status_counts: dict[str, int] = {}
    total_amount = 0.0
    total_ordered = 0
    total_received = 0

    for record in records:
        status = str(record.get("status") or "unknown").strip().lower()
        status_counts[status] = status_counts.get(status, 0) + 1
        amount = round_money_value(record.get("total_amount"))
        ordered = int(round(number_value(record.get("total_ordered"))))
        received = int(round(number_value(record.get("total_received"))))
        total_amount = round_money_value(total_amount + amount)
        total_ordered += ordered
        total_received += received

        rows.append({
            "po_number": str(record.get("po_number") or EMPTY_CELL),
            "supplier_name": str(record.get("supplier_name") or "Unknown supplier"),
            "product_branch": str(record.get("product_branch") or ""),
            "status": status,
            "status_label": purchase_order_status_label('invoiced' if record.get('invoice') else status),
            "supplier_invoice": (record.get('invoice') or {}).get('supplier_reference'),
            "total_amount": amount,
            "items_count": int(round(number_value(record.get("items_count")))),
            "total_ordered": ordered,
            "total_received": received,
            "expected_delivery_date": record.get("expected_delivery_date"),
            "created_at": record.get("created_at"),
            "created_by": record.get("created_by"),
            "approved_by": record.get("approved_by"),
        })

    summary = [
        {"label": "Purchase orders", "value": f"{len(rows):,}"},
        {"label": "Pending approval", "value": f"{status_counts.get('pending', 0):,}"},
        {"label": "Approved", "value": f"{status_counts.get('approved', 0):,}"},
        {
            "label": "Partially received",
            "value": f"{status_counts.get('partially_received', 0):,}",
        },
        {"label": "Received", "value": f"{status_counts.get('received', 0):,}"},
        {"label": "Invoiced", "value": f"{sum(bool(row['supplier_invoice']) for row in rows):,}"},
        {"label": "Cancelled", "value": f"{status_counts.get('cancelled', 0):,}"},
        {"label": "Ordered units", "value": f"{total_ordered:,}"},
        {
            "label": "Order value",
            "value": format_report_cell(total_amount, "money", currency_suffix),
        },
    ]
    return _common_report_fields(
        title="Purchase Order Report",
        subtitle="Purchase orders with approval and receiving progress",
        sheet_name="Purchase Orders",
        file_stem="purchase_orders",
        columns=PURCHASE_ORDER_COLUMNS,
        rows=rows,
        totals={
            "total_amount": total_amount,
            "items_count": sum(row["items_count"] for row in rows),
            "total_ordered": total_ordered,
            "total_received": total_received,
        },
        summary=summary,
        meta=_report_meta(branch_name, generated_by, filters_text, generated_at),
        notes=[
            "Ordered and received quantities are summed across every line item.",
            "Order value is the sum of the purchase order totals on this report.",
        ],
        brand=brand,
        currency_suffix=currency_suffix,
    )


def build_purchase_order_item_rows(
    records: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Flatten purchase order line items for the workbook's detail sheet."""
    rows: list[dict[str, Any]] = []
    for record in records:
        po_number = str(record.get("po_number") or EMPTY_CELL)
        for item in record.get("items") or []:
            ordered = int(round(number_value(item.get("ordered_qty"))))
            received = int(round(number_value(item.get("received_qty"))))
            unit_cost = round_money_value(item.get("unit_cost"))
            supplied_total = item.get("line_total")
            line_total = (
                round_money_value(supplied_total)
                if supplied_total is not None
                else round_money_value(ordered * unit_cost)
            )
            rows.append({
                "po_number": po_number,
                "product_branch": str(record.get("product_branch") or ""),
                "product_name": str(item.get("product_name") or "Unknown product"),
                "sku": item.get("sku") or item.get("product_sku"),
                "product_number": item.get("product_code") if item.get("product_code") is not None else item.get("product_number"),
                "ordered_qty": ordered,
                "received_qty": received,
                "progress_percent": round(received / ordered * 100) if ordered else 0,
                "unit_cost": unit_cost,
                "line_total": line_total,
            })
    return rows


def build_purchase_order_item_sheet(
    records: Iterable[Mapping[str, Any]],
    *,
    currency_suffix: str = "$",
) -> dict[str, Any]:
    """Extra workbook sheet: one row per purchase order line item."""
    rows = build_purchase_order_item_rows(records)
    return {
        "name": "PO Line Items",
        "title": "Purchase Order Line Items",
        "columns": [dict(entry) for entry in PURCHASE_ORDER_ITEM_COLUMNS],
        "rows": rows,
        "totals": {
            "ordered_qty": sum(row["ordered_qty"] for row in rows),
            "received_qty": sum(row["received_qty"] for row in rows),
            "line_total": round_money_value(sum(row["line_total"] for row in rows)),
        },
        "currency_suffix": currency_suffix,
    }



# ---------------------------------------------------------------------------
# PDF rendering
# ---------------------------------------------------------------------------

def build_report_pdf(report: Mapping[str, Any], *, page_size=A4, compress: bool = True) -> bytes:
    """Render a report dict as a branded, print-ready PDF."""
    brand = _brand_block(report.get("brand"))
    styles = _pdf_styles()
    buffer = io.BytesIO()
    document = SimpleDocTemplate(
        buffer,
        pagesize=page_size,
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=13 * mm,
        bottomMargin=20 * mm,
        title=str(report.get("title") or "Report"),
        author=brand["name"] or "Parrot POS",
        subject=str(report.get("subtitle") or ""),
        pageCompression=1 if compress else 0,
    )

    story: list[Any] = []
    story.extend(_pdf_letterhead(brand, styles, document.width))
    story.append(Spacer(1, 4 * mm))
    story.append(_pdf_heading_band(report, styles, document.width))
    subtitle = str(report.get("subtitle") or "").strip()
    if subtitle:
        story.append(Spacer(1, 1.6 * mm))
        story.append(Paragraph(escape(subtitle), styles["subtitle"]))
    story.append(Spacer(1, 3 * mm))
    story.append(_pdf_meta_table(report, styles, document.width))
    if report.get("summary"):
        story.append(Spacer(1, 4 * mm))
        story.append(_pdf_kpi_table(report["summary"], styles, document.width))
    story.append(Spacer(1, 5 * mm))
    story.append(_pdf_data_table(report, styles, document.width))

    notes = [str(note).strip() for note in report.get("notes") or [] if str(note).strip()]
    if notes:
        story.append(Spacer(1, 4 * mm))
        story.append(_pdf_notes(notes, styles))

    footer_left = " · ".join(
        part for part in [
            brand["name"] or "Parrot POS",
            str(report.get("title") or "").strip(),
        ] if part
    )
    document.build(
        story,
        canvasmaker=lambda *args, **kwargs: _ReportCanvas(
            *args, footer_left=footer_left, **kwargs
        ),
    )
    return buffer.getvalue()


class _ReportCanvas(pdf_canvas.Canvas):
    """Two-pass canvas that stamps the footer (page numbers) on every page."""

    def __init__(self, *args, footer_left: str = "", **kwargs):
        super().__init__(*args, **kwargs)
        self._footer_left = footer_left
        self._page_states: list[dict[str, Any]] = []

    def showPage(self):
        self._page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        page_count = len(self._page_states)
        for state in self._page_states:
            self.__dict__.update(state)
            self._draw_footer(page_count)
            super().showPage()
        super().save()

    def _draw_footer(self, page_count: int) -> None:
        width, _ = self._pagesize
        self.saveState()
        self.setStrokeColor(BORDER)
        self.setLineWidth(0.4)
        self.line(14 * mm, 13.5 * mm, width - 14 * mm, 13.5 * mm)
        self.setFont(BODY_FONT, 7)
        self.setFillColor(MUTED)
        self.drawString(14 * mm, 10 * mm, self._footer_left)
        self.drawRightString(
            width - 14 * mm,
            10 * mm,
            f"Page {self._pageNumber} of {page_count}",
        )
        self.restoreState()



def _pdf_styles() -> dict[str, ParagraphStyle]:
    base = getSampleStyleSheet()
    styles: dict[str, ParagraphStyle] = {
        "brand": ParagraphStyle(
            "ReportBrand", parent=base["Normal"], fontName=BOLD_FONT,
            fontSize=15, leading=18, textColor=colors.HexColor("#111111"),
        ),
        "brand_contact": ParagraphStyle(
            "ReportBrandContact", parent=base["Normal"], fontName=BODY_FONT,
            fontSize=8, leading=10.5, textColor=MUTED,
        ),
        "title": ParagraphStyle(
            "ReportTitle", parent=base["Normal"], fontName=BOLD_FONT,
            fontSize=12.5, leading=15, textColor=colors.white,
        ),
        "subtitle": ParagraphStyle(
            "ReportSubtitle", parent=base["Normal"], fontName=BODY_FONT,
            fontSize=8.5, leading=11, textColor=MUTED,
        ),
        "meta_label": ParagraphStyle(
            "ReportMetaLabel", parent=base["Normal"], fontName=BOLD_FONT,
            fontSize=7.5, leading=10, textColor=MUTED, alignment=TA_RIGHT,
        ),
        "meta_value": ParagraphStyle(
            "ReportMetaValue", parent=base["Normal"], fontName=BODY_FONT,
            fontSize=7.5, leading=10, textColor=colors.HexColor("#212529"),
        ),
        "kpi_label": ParagraphStyle(
            "ReportKpiLabel", parent=base["Normal"], fontName=BODY_FONT,
            fontSize=6.8, leading=8.5, textColor=MUTED,
        ),
        "kpi_value": ParagraphStyle(
            "ReportKpiValue", parent=base["Normal"], fontName=BOLD_FONT,
            fontSize=10.5, leading=13, textColor=colors.HexColor("#111111"),
        ),
        "empty": ParagraphStyle(
            "ReportEmpty", parent=base["Normal"], fontName=BODY_FONT,
            fontSize=8.5, leading=11, textColor=MUTED,
        ),
        "note": ParagraphStyle(
            "ReportNote", parent=base["Normal"], fontName=BODY_FONT,
            fontSize=7, leading=9.5, textColor=MUTED,
        ),
    }
    for align, alignment in (
        ("left", TA_LEFT), ("center", TA_CENTER), ("right", TA_RIGHT),
    ):
        styles[f"header_{align}"] = ParagraphStyle(
            f"ReportHeader{align.title()}", parent=base["Normal"],
            fontName=BOLD_FONT, fontSize=HEADER_FONT_SIZE, leading=9.5,
            textColor=colors.white, alignment=alignment,
        )
        styles[f"cell_{align}"] = ParagraphStyle(
            f"ReportCell{align.title()}", parent=base["Normal"],
            fontName=BODY_FONT, fontSize=CELL_FONT_SIZE, leading=9.5,
            textColor=colors.HexColor("#212529"), alignment=alignment,
        )
        styles[f"total_{align}"] = ParagraphStyle(
            f"ReportTotal{align.title()}", parent=base["Normal"],
            fontName=BOLD_FONT, fontSize=CELL_FONT_SIZE, leading=9.5,
            textColor=colors.HexColor("#111111"), alignment=alignment,
        )
    return styles


def _pdf_letterhead(
    brand: Mapping[str, Any],
    styles: Mapping[str, ParagraphStyle],
    width: float,
) -> list[Any]:
    """Branded letterhead: business name, contact details, accent rule."""
    block: list[Any] = [
        Paragraph(escape(brand["name"] or "Parrot POS"), styles["brand"]),
    ]
    contact = list(brand["address_lines"])
    if brand["phone"]:
        contact.append(f"Tel {brand['phone']}")
    if brand["email"]:
        contact.append(str(brand["email"]))
    for line in contact:
        block.append(Paragraph(escape(line), styles["brand_contact"]))

    table = Table([[block]], colWidths=[width])
    table.setStyle(TableStyle([
        ("LINEBELOW", (0, 0), (-1, -1), 1.1, ACCENT),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    return [table]


def _pdf_heading_band(
    report: Mapping[str, Any],
    styles: Mapping[str, ParagraphStyle],
    width: float,
) -> Table:
    band = Table(
        [[Paragraph(escape(str(report.get("title") or "Report")), styles["title"])]],
        colWidths=[width],
    )
    band.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), TABLE_HEADER_BG),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    return band


def _pdf_meta_table(
    report: Mapping[str, Any],
    styles: Mapping[str, ParagraphStyle],
    width: float,
) -> Table:
    entries = [dict(entry) for entry in report.get("meta") or []]
    rows: list[list[Any]] = []
    for index in range(0, len(entries), 2):
        row: list[Any] = []
        for entry in entries[index:index + 2]:
            row.append(Paragraph(escape(str(entry.get("label") or "")), styles["meta_label"]))
            row.append(Paragraph(escape(str(entry.get("value") or "")), styles["meta_value"]))
        while len(row) < 4:
            row.append("")
        rows.append(row)
    table = Table(
        rows or [[""]],
        colWidths=[width * 0.13, width * 0.37, width * 0.13, width * 0.37],
    )
    table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 1.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
    ]))
    return table



def _pdf_kpi_table(
    summary: Sequence[Mapping[str, Any]],
    styles: Mapping[str, ParagraphStyle],
    width: float,
    per_row: int = 3,
) -> Table:
    """Summary metrics as a row of boxed KPI cards."""
    entries = [dict(entry) for entry in summary]
    rows: list[list[Any]] = []
    for index in range(0, len(entries), per_row):
        row: list[Any] = []
        for entry in entries[index:index + per_row]:
            row.append([
                Paragraph(escape(str(entry.get("label") or "")), styles["kpi_label"]),
                Paragraph(escape(str(entry.get("value") or "")), styles["kpi_value"]),
            ])
        while len(row) < per_row:
            row.append("")
        rows.append(row)
    table = Table(rows or [[""]], colWidths=[width / per_row] * per_row)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), KPI_BG),
        ("BOX", (0, 0), (-1, -1), 0.5, BORDER),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.white),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    return table


def _pdf_data_table(
    report: Mapping[str, Any],
    styles: Mapping[str, ParagraphStyle],
    width: float,
) -> Any:
    """Striped data table with a repeating header and a bold totals row."""
    columns = [dict(entry) for entry in report.get("columns") or []]
    rows = list(report.get("rows") or [])
    currency_suffix = str(report.get("currency_suffix") or "$")
    if not columns:
        return Spacer(1, 0)
    if not rows:
        return Paragraph("No records match the selected filters.", styles["empty"])

    data: list[list[Any]] = [[
        Paragraph(escape(str(entry.get("label") or "")), styles[f"header_{entry['align']}"])
        for entry in columns
    ]]
    for row in rows:
        data.append([
            Paragraph(
                escape(format_report_cell(row.get(entry["key"]), entry["kind"], currency_suffix)),
                styles[f"cell_{entry['align']}"],
            )
            for entry in columns
        ])

    totals = dict(report.get("totals") or {})
    has_totals = any(entry["key"] in totals for entry in columns)
    if has_totals:
        total_row: list[Any] = []
        for index, entry in enumerate(columns):
            if index == 0:
                total_row.append(Paragraph(
                    escape(str(report.get("totals_label") or "TOTAL")),
                    styles["total_left"],
                ))
            elif entry["key"] in totals:
                total_row.append(Paragraph(
                    escape(format_report_cell(
                        totals.get(entry["key"]), entry["kind"], currency_suffix
                    )),
                    styles[f"total_{entry['align']}"],
                ))
            else:
                total_row.append(Paragraph("", styles["cell_left"]))
        data.append(total_row)

    table = Table(data, colWidths=_pdf_column_widths(columns, width), repeatRows=1)
    style: list[tuple[Any, ...]] = [
        ("BACKGROUND", (0, 0), (-1, 0), TABLE_HEADER_BG),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("GRID", (0, 0), (-1, -1), 0.4, BORDER),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 3.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
    ]
    for index in range(1, len(data)):
        if index % 2 == 0:
            style.append(("BACKGROUND", (0, index), (-1, index), STRIPE_BG))
    if has_totals:
        last = len(data) - 1
        style.extend([
            ("BACKGROUND", (0, last), (-1, last), TOTAL_BG),
            ("LINEABOVE", (0, last), (-1, last), 0.9, TABLE_HEADER_BG),
        ])
    table.setStyle(TableStyle(style))
    return table


def _pdf_notes(notes: Sequence[str], styles: Mapping[str, ParagraphStyle]) -> Table:
    block = [Paragraph(f"• {escape(note)}", styles["note"]) for note in notes]
    table = Table([[block]], colWidths=[None])
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), KPI_BG),
        ("BOX", (0, 0), (-1, -1), 0.4, BORDER),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    return table


def _pdf_column_widths(
    columns: Sequence[Mapping[str, Any]],
    available_width: float,
) -> list[float]:
    declared = [float(entry.get("width") or 1) for entry in columns]
    total = sum(declared) or 1.0
    return [available_width * value / total for value in declared]



# ---------------------------------------------------------------------------
# Excel rendering
# ---------------------------------------------------------------------------

_XLSX_FORMATS = {
    "text": None,
    "int": "#,##0",
    "decimal": "#,##0.00",
    "money": "#,##0.00",
    "money_int": "#,##0",
    "money_fixed": "#,##0.00",
    "money_blank_zero": "#,##0.00",
    "percent": '0"%"',
    "date": None,
}


def build_report_xlsx(
    report: Mapping[str, Any],
    *,
    extra_sheets: Sequence[Mapping[str, Any]] | None = None,
) -> bytes:
    """Render a report dict as a filterable workbook with a Report Info sheet."""
    output = io.BytesIO()
    # Names, barcodes and filter text are untrusted data, never spreadsheet
    # formulas or automatic hyperlinks. Numeric columns still use write_number.
    workbook = xlsxwriter.Workbook(output, {
        "in_memory": True,
        "strings_to_formulas": False,
        "strings_to_urls": False,
    })
    try:
        _write_worksheet(workbook, str(report.get("sheet_name") or "Report"), report)
        for sheet in extra_sheets or []:
            _write_worksheet(workbook, str(sheet.get("name") or "Details"), sheet)
        _write_info_sheet(workbook, report)
        workbook.close()
    except Exception:
        workbook.close()
        raise
    return output.getvalue()


def escape_xlsx_footer(value: str) -> str:
    """Excel headers/footers use & as a control character."""
    return str(value).replace("&", "&&")



def _write_worksheet(
    workbook: Any,
    name: str,
    report: Mapping[str, Any],
) -> None:
    """One workbook sheet: heading block, frozen header row, data, totals."""
    columns = [dict(entry) for entry in report.get("columns") or []]
    rows = list(report.get("rows") or [])
    totals = dict(report.get("totals") or {})
    currency_suffix = str(report.get("currency_suffix") or "$")
    if not columns:
        return

    is_flat_blue = report.get("sheet_style") == "flat_blue"

    worksheet = workbook.add_worksheet(name[:31])
    worksheet.set_landscape()
    worksheet.set_paper(9)  # A4
    worksheet.set_margins(0.5, 0.5, 0.6, 0.6)
    worksheet.fit_to_pages(1, 0)
    worksheet.hide_gridlines(0 if is_flat_blue else 2)

    title_format = workbook.add_format({"bold": True, "font_size": 13, "font_color": "#111111"})
    subtitle_format = workbook.add_format({"font_size": 9, "font_color": "#5c636a"})
    if is_flat_blue:
        header_format = workbook.add_format({
            "bold": False, "font_name": "Calibri", "font_size": 10,
            "font_color": "#1f4e78", "bg_color": "#bdd7ee",
            "border": 1, "border_color": "#8ea9db", "align": "center", "valign": "vcenter",
            "text_wrap": True,
        })
    else:
        header_format = workbook.add_format({
            "bold": True, "font_size": 9, "font_color": "#ffffff", "bg_color": "#212529",
            "border": 1, "border_color": "#212529", "align": "center", "valign": "vcenter",
            "text_wrap": True,
        })
    number_formats = {}
    total_formats = {}
    for align in ("left", "center", "right"):
        for kind, number_format in _XLSX_FORMATS.items():
            if is_flat_blue:
                body = {
                    "font_name": "Calibri", "font_size": 10, "font_color": "#000000",
                    "bg_color": "#eef5fb", "valign": "top", "align": align,
                    "border": 1, "border_color": "#9bc2e6",
                    "text_wrap": align == "left",
                }
            else:
                body = {
                    "font_size": 9, "valign": "vcenter", "align": align,
                    "border": 1, "border_color": "#dee2e6",
                }
            if number_format:
                body["num_format"] = number_format
            number_formats[(align, kind)] = workbook.add_format(body)
            if is_flat_blue:
                total_formats[(align, kind)] = workbook.add_format({
                    **body, "bold": True, "bg_color": "#bdd7ee", "font_color": "#1f4e78",
                    "border_color": "#8ea9db", "top": 2, "top_color": "#5b9bd5",
                })
            else:
                total_formats[(align, kind)] = workbook.add_format({
                    **body, "bold": True, "bg_color": "#e9ecef",
                    "border_color": "#adb5bd", "top": 2, "top_color": "#212529",
                })

    if is_flat_blue:
        header_row = 0
        worksheet.set_row(header_row, 20)
    else:
        # Heading block keeps the sheet readable on its own (exports get emailed).
        worksheet.write(0, 0, str(report.get("title") or "Report"), title_format)
        meta_line = " · ".join(
            f"{entry.get('label')}: {entry.get('value')}" for entry in report.get("meta") or []
        )
        subtitle = " · ".join(
            part for part in [str(report.get("subtitle") or "").strip(), meta_line] if part
        )
        if subtitle:
            worksheet.write(1, 0, subtitle, subtitle_format)
        header_row = 3

    for index, entry in enumerate(columns):
        worksheet.write(header_row, index, str(entry.get("label") or ""), header_format)

    for offset, row in enumerate(rows):
        excel_row = header_row + 1 + offset
        for index, entry in enumerate(columns):
            kind = str(entry.get("kind") or "text")
            align = str(entry.get("align") or "left")
            cell_format = number_formats[(align, kind)]
            value = row.get(entry.get("key"))
            if entry.get("key") in ("category", "top_level_category") and row.get("_category_absent"):
                # Editable exports retain absence; a real category named
                # Uncategorized must never be mistaken for a placeholder.
                worksheet.write_string(excel_row, index, "", cell_format)
            elif entry.get("key") in ("sku", "product_number", "product_code"):
                # Optional SKU and Product Code must round-trip as blank, not a display placeholder.
                # Write identifiers as text to retain leading zeros and avoid formulas.
                worksheet.write_string(excel_row, index, str(value) if value is not None else "", cell_format)
            elif kind in ("money", "money_fixed", "money_blank_zero", "int", "decimal", "percent"):
                if kind == "int":
                    worksheet.write_number(excel_row, index, int(round(number_value(value))), cell_format)
                elif kind == "money_blank_zero":
                    num = number_value(value)
                    if round(num, 2) == 0:
                        worksheet.write_blank(excel_row, index, None, cell_format)
                    else:
                        worksheet.write_number(excel_row, index, num, cell_format)
                else:
                    num = number_value(value)
                    fmt = cell_format
                    if kind == "money" and is_zero_decimal_currency(currency_suffix):
                        rounded = round(num, 2)
                        if rounded == int(rounded):
                            fmt = number_formats[(align, "money_int")]
                    worksheet.write_number(excel_row, index, num, fmt)
            elif is_flat_blue:
                worksheet.write_string(
                    excel_row, index,
                    str(value).strip() if value is not None else "", cell_format,
                )
            else:
                worksheet.write_string(
                    excel_row, index,
                    format_report_cell(value, kind, currency_suffix), cell_format,
                )

    first_data_row = header_row + 1
    last_data_row = header_row + len(rows)
    if rows:
        worksheet.autofilter(header_row, 0, last_data_row, len(columns) - 1)
    worksheet.freeze_panes(first_data_row, 0)
    worksheet.repeat_rows(header_row, header_row)

    if rows and any(entry["key"] in totals for entry in columns):
        # A zero-total row under an empty table would be noise: KPIs live on the
        # cover sheet, so an empty report simply has no totals row.
        totals_row = last_data_row + 1
        for index, entry in enumerate(columns):
            key = entry["key"]
            align = str(entry.get("align") or "left")
            kind = str(entry.get("kind") or "text")
            if index == 0:
                worksheet.write(totals_row, index,
                                str(report.get("totals_label") or "TOTAL"),
                                total_formats[(align, "text")])
            elif key in totals:
                if kind in ("money", "money_fixed", "money_blank_zero", "int", "decimal", "percent"):
                    num = number_value(totals.get(key))
                    if kind == "money_blank_zero" and round(num, 2) == 0:
                        worksheet.write_blank(totals_row, index, None, total_formats[(align, kind)])
                    else:
                        fmt = total_formats[(align, kind)]
                        if kind == "money" and is_zero_decimal_currency(currency_suffix):
                            rounded = round(num, 2)
                            if rounded == int(rounded):
                                fmt = total_formats[(align, "money_int")]
                        worksheet.write_number(
                            totals_row, index, num,
                            fmt,
                        )
                else:
                    worksheet.write_string(
                        totals_row, index, str(totals.get(key)),
                        total_formats[(align, kind)],
                    )
            else:
                worksheet.write_blank(totals_row, index, None,
                                      total_formats[(align, "text")])

    for index, entry in enumerate(columns):
        worksheet.set_column(index, index, float(entry.get("width") or 12))

    footer_parts = [
        part for part in [
            (report.get("brand") or {}).get("name") or "Parrot POS",
            str(report.get("title") or ""),
        ] if part
    ]
    worksheet.set_footer(
        f"&L{' · '.join(escape_xlsx_footer(part) for part in footer_parts)}"
        "&RPage &P of &N"
    )



def _write_info_sheet(workbook: Any, report: Mapping[str, Any]) -> None:
    """Cover sheet: run details, KPI summary and the notes behind the report."""
    worksheet = workbook.add_worksheet("Report Info")
    worksheet.set_column(0, 0, 26)
    worksheet.set_column(1, 1, 62)

    title_format = workbook.add_format({"bold": True, "font_size": 13})
    subtitle_format = workbook.add_format({"font_size": 9, "text_wrap": True})
    label_format = workbook.add_format({"bold": True, "font_size": 9, "font_color": "#5c636a"})
    value_format = workbook.add_format({"font_size": 9, "text_wrap": True})
    section_format = workbook.add_format({
        "bold": True, "font_size": 10, "font_color": "#ffffff", "bg_color": "#212529",
    })
    metric_format = workbook.add_format({
        "bold": True, "font_size": 10, "bg_color": "#f8f9fa",
        "border": 1, "border_color": "#dee2e6",
    })

    worksheet.write(0, 0, str(report.get("title") or "Report"), title_format)
    worksheet.write(1, 0, str(report.get("subtitle") or ""), subtitle_format)

    row = 3
    worksheet.write(row, 0, "Report details", section_format)
    worksheet.write(row, 1, "", section_format)
    row += 1
    for entry in report.get("meta") or []:
        worksheet.write(row, 0, str(entry.get("label") or ""), label_format)
        worksheet.write(row, 1, str(entry.get("value") or ""), value_format)
        row += 1

    summary = report.get("summary") or []
    if summary:
        row += 1
        worksheet.write(row, 0, "Key figures", section_format)
        worksheet.write(row, 1, "", section_format)
        row += 1
        for entry in summary:
            worksheet.write(row, 0, str(entry.get("label") or ""), label_format)
            worksheet.write(row, 1, str(entry.get("value") or ""), metric_format)
            row += 1

    notes = [str(note).strip() for note in report.get("notes") or [] if str(note).strip()]
    if notes:
        row += 1
        worksheet.write(row, 0, "Notes", section_format)
        worksheet.write(row, 1, "", section_format)
        row += 1
        for note in notes:
            worksheet.write(row, 0, "•", label_format)
            worksheet.write(row, 1, note, value_format)
            row += 1



# ==================== Delivery performance ====================
#
# Fulfilment tracking for the Deliveries tab: how fast goods reach customers
# and which open deliveries need attention. Same presentation-only contract as
# the other builders — plain dicts in, report dict out, no database access.

DELIVERY_OVERDUE_HOURS = 24.0
DELIVERY_ON_TIME_HOURS = 24.0
UNASSIGNED_COURIER = "Unassigned"

DELIVERY_REGISTER_COLUMNS = (
    column("delivery_number", "Delivery #", width=17),
    column("recipient_name", "Recipient", width=16),
    column("township", "Township", width=13),
    column("stage_label", "Stage", width=11, align="center"),
    column("priority", "Priority", width=9, align="center"),
    column("payment_status_label", "Payment", width=14, align="center"),
    column("courier_name", "Courier", width=13),
    column("created_at", "Created", width=12, align="center", kind="date"),
    column("delivered_at", "Delivered", width=12, align="center", kind="date"),
    column("fulfillment_hours_display", "Hours to deliver", width=10, align="right"),
    column("age_hours_display", "Open age (h)", width=9, align="right"),
    column("timing_flag", "Timing", width=10, align="center"),
    column("delivery_fee", "Fee", width=11, align="right", kind="money"),
    column("collect_total", "To collect", width=12, align="right", kind="money"),
)


def parse_report_datetime(value: Any) -> datetime | None:
    """Parse a datetime or ISO string into a naive-UTC datetime (None if bad)."""
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment


def delivery_duration_hours(start: Any, end: Any) -> float | None:
    """Whole hours (one decimal) between two stamps; None when either is missing."""
    start_at = parse_report_datetime(start)
    end_at = parse_report_datetime(end)
    if start_at is None or end_at is None:
        return None
    hours = (end_at - start_at).total_seconds() / 3600.0
    if hours != hours or hours in (float("inf"), float("-inf")):
        return None
    return round(max(hours, 0.0), 1)


def format_report_hours(value: Any) -> str:
    return EMPTY_CELL if value is None else f"{number_value(value):,.1f}"


def build_delivery_performance_rows(
    records: Iterable[Mapping[str, Any]],
    now: Any = None,
) -> list[dict[str, Any]]:
    """Timing metrics per delivery from plain serialized delivery dicts."""
    now_at = parse_report_datetime(now) or datetime.utcnow()
    rows: list[dict[str, Any]] = []
    for record in records or []:
        record = dict(record)
        stage = str(record.get("stage") or "").strip().lower()
        created_at = record.get("created_at")
        delivered_at = record.get("delivered_at") if stage == "delivered" else None
        packing_hours = delivery_duration_hours(created_at, record.get("packaged_at"))
        dispatch_hours = delivery_duration_hours(record.get("packaged_at"), record.get("out_for_delivery_at"))
        final_leg_hours = delivery_duration_hours(record.get("out_for_delivery_at"), delivered_at)
        fulfillment_hours = delivery_duration_hours(created_at, delivered_at)
        age_hours = (
            delivery_duration_hours(created_at, now_at)
            if stage not in ("delivered", "cancelled")
            else None
        )

        if stage == "delivered":
            timing_flag = "Delivered"
        elif stage == "cancelled":
            timing_flag = "Cancelled"
        elif age_hours is not None and age_hours > DELIVERY_OVERDUE_HOURS:
            timing_flag = "Overdue"
        else:
            timing_flag = "On track"

        rows.append({
            "id": record.get("id"),
            "delivery_number": str(record.get("delivery_number") or ""),
            "sale_transaction_id": str(record.get("sale_transaction_id") or ""),
            "recipient_name": str(record.get("recipient_name") or "Unknown"),
            "recipient_phone": record.get("recipient_phone"),
            "township": record.get("township"),
            "stage": stage,
            "stage_label": str(record.get("stage_label") or stage.replace("_", " ").title()),
            "priority": str(record.get("priority") or "normal").capitalize(),
            "payment_status": record.get("payment_status") or "cash_on_delivery",
            "payment_status_label": record.get("payment_status_label") or "Cash on Delivery",
            "is_prepaid": bool(record.get("is_prepaid")),
            "collect_total": round_money_value(record.get("collect_total")),
            "courier_name": str(record.get("courier_name") or "").strip() or UNASSIGNED_COURIER,
            "tracking_code": record.get("tracking_code"),
            "delivery_fee": record.get("delivery_fee"),
            "created_at": created_at,
            "packaged_at": record.get("packaged_at"),
            "out_for_delivery_at": record.get("out_for_delivery_at"),
            "delivered_at": delivered_at,
            "packing_hours": packing_hours,
            "dispatch_hours": dispatch_hours,
            "final_leg_hours": final_leg_hours,
            "fulfillment_hours": fulfillment_hours,
            "age_hours": age_hours,
            "timing_flag": timing_flag,
            "fulfillment_hours_display": format_report_hours(fulfillment_hours),
            "age_hours_display": format_report_hours(age_hours),
        })
    return rows



def _average_hours(values: Iterable[Any]) -> float | None:
    numbers = [number_value(value) for value in values if value is not None]
    return round(sum(numbers) / len(numbers), 1) if numbers else None


def summarize_delivery_performance(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Headline KPIs: counts, completion/on-time rates and average leg times."""
    rows = [dict(row) for row in rows or []]
    delivered = [row for row in rows if row.get("stage") == "delivered"]
    cancelled = [row for row in rows if row.get("stage") == "cancelled"]
    open_rows = [row for row in rows if row.get("stage") not in ("delivered", "cancelled")]
    overdue = [row for row in open_rows if row.get("timing_flag") == "Overdue"]
    on_time = [
        row for row in delivered
        if row.get("fulfillment_hours") is not None
        and number_value(row["fulfillment_hours"]) <= DELIVERY_ON_TIME_HOURS
    ]
    fulfillment_values = [
        number_value(row["fulfillment_hours"])
        for row in delivered
        if row.get("fulfillment_hours") is not None
    ]
    expected = len(delivered) + len(open_rows)
    return {
        "total": len(rows),
        "delivered": len(delivered),
        "cancelled": len(cancelled),
        "open": len(open_rows),
        "overdue": len(overdue),
        "on_time_delivered": len(on_time),
        "on_time_rate": round(len(on_time) / len(delivered) * 100, 1) if delivered else None,
        "completion_rate": round(len(delivered) / expected * 100, 1) if expected else None,
        "avg_fulfillment_hours": _average_hours(fulfillment_values),
        "fastest_fulfillment_hours": round(min(fulfillment_values), 1) if fulfillment_values else None,
        "slowest_fulfillment_hours": round(max(fulfillment_values), 1) if fulfillment_values else None,
        "avg_packing_hours": _average_hours([row.get("packing_hours") for row in rows]),
        "avg_dispatch_hours": _average_hours([row.get("dispatch_hours") for row in rows]),
        "avg_final_leg_hours": _average_hours([row.get("final_leg_hours") for row in rows]),
        "avg_open_age_hours": _average_hours([row.get("age_hours") for row in open_rows]),
    }


def delivery_courier_performance(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Per-courier workload, completions, overdue count and average speed."""
    grouped: dict[str, dict[str, Any]] = {}
    for row in rows or []:
        row = dict(row)
        courier = str(row.get("courier_name") or "").strip() or UNASSIGNED_COURIER
        stats = grouped.setdefault(courier, {
            "courier_name": courier,
            "assigned": 0,
            "delivered": 0,
            "open": 0,
            "overdue": 0,
            "cancelled": 0,
            "_fulfillment": [],
        })
        stats["assigned"] += 1
        stage = str(row.get("stage") or "")
        if stage == "delivered":
            stats["delivered"] += 1
            if row.get("fulfillment_hours") is not None:
                stats["_fulfillment"].append(row["fulfillment_hours"])
        elif stage == "cancelled":
            stats["cancelled"] += 1
        else:
            stats["open"] += 1
            if row.get("timing_flag") == "Overdue":
                stats["overdue"] += 1

    result = []
    for stats in grouped.values():
        result.append({
            "courier_name": stats["courier_name"],
            "assigned": stats["assigned"],
            "delivered": stats["delivered"],
            "open": stats["open"],
            "overdue": stats["overdue"],
            "cancelled": stats["cancelled"],
            "avg_fulfillment_hours": _average_hours(stats["_fulfillment"]),
        })
    result.sort(key=lambda entry: (-entry["assigned"], entry["courier_name"]))
    return result



def build_delivery_performance_report(
    rows: Iterable[Mapping[str, Any]],
    *,
    brand: Mapping[str, Any] | None = None,
    branch_name: str = "",
    generated_by: str = "",
    filters_text: str = "",
    currency_suffix: str = "$",
    generated_at: Any = None,
) -> dict[str, Any]:
    """Delivery register with timing KPIs for the Deliveries tab exports."""
    rows = [dict(row) for row in rows or []]
    kpis = summarize_delivery_performance(rows)

    register: list[dict[str, Any]] = []
    total_fees = 0.0
    total_collect = 0.0
    cash_on_delivery_count = 0
    prepaid_count = 0
    for row in rows:
        fee = round_money_value(row.get("delivery_fee"))
        total_fees = round_money_value(total_fees + fee)
        collect_total = round_money_value(row.get("collect_total"))
        # Cancelled deliveries never reach the customer, so they collect nothing.
        if row.get("stage") != "cancelled":
            total_collect = round_money_value(total_collect + collect_total)
        if row.get("is_prepaid"):
            prepaid_count += 1
        else:
            cash_on_delivery_count += 1
        register.append({
            "delivery_number": row.get("delivery_number"),
            "recipient_name": row.get("recipient_name"),
            "township": row.get("township"),
            "stage_label": row.get("stage_label"),
            "priority": row.get("priority"),
            "payment_status_label": row.get("payment_status_label") or "Cash on Delivery",
            "courier_name": row.get("courier_name"),
            "created_at": row.get("created_at"),
            "delivered_at": row.get("delivered_at"),
            "fulfillment_hours_display": row.get("fulfillment_hours_display") or EMPTY_CELL,
            "age_hours_display": row.get("age_hours_display") or EMPTY_CELL,
            "timing_flag": row.get("timing_flag"),
            "delivery_fee": fee,
            "collect_total": collect_total,
        })

    def rate_label(value: Any) -> str:
        return EMPTY_CELL if value is None else f"{number_value(value):.0f}%"

    def hours_label(value: Any) -> str:
        return EMPTY_CELL if value is None else f"{number_value(value):,.1f} h"

    summary = [
        {"label": "Deliveries", "value": f"{kpis['total']:,}"},
        {"label": "Delivered", "value": f"{kpis['delivered']:,}"},
        {"label": "Still open", "value": f"{kpis['open']:,}"},
        {"label": f"Overdue (> {DELIVERY_OVERDUE_HOURS:g} h open)", "value": f"{kpis['overdue']:,}"},
        {"label": "Cancelled", "value": f"{kpis['cancelled']:,}"},
        {"label": "Completion rate", "value": rate_label(kpis["completion_rate"])},
        {"label": f"On-time rate (≤ {DELIVERY_ON_TIME_HOURS:g} h)", "value": rate_label(kpis["on_time_rate"])},
        {"label": "Avg time to deliver", "value": hours_label(kpis["avg_fulfillment_hours"])},
        {"label": "Avg packing time", "value": hours_label(kpis["avg_packing_hours"])},
        {"label": "Avg dispatch time", "value": hours_label(kpis["avg_dispatch_hours"])},
        {
            "label": "Delivery fees",
            "value": format_report_cell(total_fees, "money", currency_suffix),
        },
        {"label": "Cash on delivery", "value": f"{cash_on_delivery_count:,}"},
        {"label": "Already paid", "value": f"{prepaid_count:,}"},
        {
            "label": "Cash to collect",
            "value": format_report_cell(total_collect, "money", currency_suffix),
        },
    ]
    return _common_report_fields(
        title="Delivery Performance Report",
        subtitle="Fulfilment speed and tracking for customer deliveries",
        sheet_name="Delivery Register",
        file_stem="delivery_performance",
        columns=DELIVERY_REGISTER_COLUMNS,
        rows=register,
        totals={"delivery_fee": total_fees, "collect_total": total_collect},
        summary=summary,
        meta=_report_meta(branch_name, generated_by, filters_text, generated_at),
        notes=[
            f"Open deliveries older than {DELIVERY_OVERDUE_HOURS:g} hours are flagged Overdue.",
            f"On-time deliveries reach the customer within {DELIVERY_ON_TIME_HOURS:g} hours of creation.",
            "Hours to deliver is measured from delivery creation to the delivered stamp.",
            "Open age counts hours since creation for deliveries that are not yet final.",
            "Cash to collect counts cash-on-delivery bills; already-paid bills collect nothing.",
        ],
        brand=brand,
        currency_suffix=currency_suffix,
    )


RETURN_EXCHANGE_COLUMNS = (
    column("created_at", "Date", width=13, align="center", kind="date"),
    column("workflow_id", "Workflow #", width=15),
    column("mode_label", "Type", width=10, align="center"),
    column("original_transaction_id", "Original txn", width=20),
    column("adjustment_transaction_id", "New txn", width=20),
    column("return_total", "Returned", width=12, align="right", kind="money"),
    column("exchange_total", "Exchanged", width=12, align="right", kind="money"),
    column("net_total", "Net", width=12, align="right", kind="money"),
    column("refund_amount", "Refund", width=11, align="right", kind="money"),
    column("collected_amount", "Collected", width=11, align="right", kind="money"),
    column("settlement_method", "Settlement", width=12, align="center"),
    column("processed_by", "By", width=14),
)


def build_return_exchange_rows(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Normalize serialized return/exchange records into printable report rows."""
    rows = []
    for record in records or []:
        record = dict(record)
        rows.append({
            "created_at": record.get("created_at") or "",
            "workflow_id": record.get("workflow_id") or EMPTY_CELL,
            "mode": str(record.get("mode") or "").strip().lower(),
            "mode_label": str(record.get("mode") or "").replace("_", " ").strip().title() or EMPTY_CELL,
            "original_transaction_id": record.get("original_transaction_id") or EMPTY_CELL,
            "adjustment_transaction_id": record.get("adjustment_transaction_id") or EMPTY_CELL,
            "return_total": round_money_value(record.get("return_total")),
            "exchange_total": round_money_value(record.get("exchange_total")),
            "net_total": round_money_value(record.get("net_total")),
            "refund_amount": round_money_value(record.get("refund_amount")),
            "collected_amount": round_money_value(record.get("collected_amount")),
            "settlement_method": str(record.get("settlement_method") or "").replace("_", " ").strip().title() or EMPTY_CELL,
            "processed_by": record.get("processed_by") or EMPTY_CELL,
        })
    return rows


def build_return_exchange_report(
    rows: Iterable[Mapping[str, Any]],
    *,
    brand: Mapping[str, Any] | None = None,
    branch_name: str = "",
    generated_by: str = "",
    filters_text: str = "",
    currency_suffix: str = "$",
    generated_at: Any = None,
) -> dict[str, Any]:
    """Returns & exchanges register with refund/settlement KPIs for the exports."""
    rows = [dict(row) for row in rows or []]
    totals = {
        "return_total": 0.0,
        "exchange_total": 0.0,
        "net_total": 0.0,
        "refund_amount": 0.0,
        "collected_amount": 0.0,
    }
    returns = exchanges = 0
    for row in rows:
        for key in totals:
            totals[key] = round_money_value(totals[key] + round_money_value(row.get(key)))
        if str(row.get("mode") or "").strip().lower() == "exchange":
            exchanges += 1
        else:
            returns += 1

    summary = [
        {"label": "Workflows", "value": f"{len(rows):,}"},
        {"label": "Returns", "value": f"{returns:,}"},
        {"label": "Exchanges", "value": f"{exchanges:,}"},
        {"label": "Returned value", "value": format_report_cell(totals["return_total"], "money", currency_suffix)},
        {"label": "Exchanged value", "value": format_report_cell(totals["exchange_total"], "money", currency_suffix)},
        {"label": "Net", "value": format_report_cell(totals["net_total"], "money", currency_suffix)},
        {"label": "Refunds paid", "value": format_report_cell(totals["refund_amount"], "money", currency_suffix)},
        {"label": "Amounts collected", "value": format_report_cell(totals["collected_amount"], "money", currency_suffix)},
    ]
    return _common_report_fields(
        title="Returns & Exchanges Report",
        subtitle="Refunds and exchange settlements for the selected period",
        sheet_name="Returns & Exchanges",
        file_stem="returns_exchanges",
        columns=RETURN_EXCHANGE_COLUMNS,
        rows=rows,
        totals=totals,
        summary=summary,
        meta=_report_meta(branch_name, generated_by, filters_text, generated_at),
        notes=[
            "Returned value is the value of goods taken back; Exchanged value is the new goods given out.",
            "Net is Exchanged minus Returned. A positive Net was collected from the customer; a negative Net was refunded.",
            "Amounts include tax where the original or exchanged product is taxed.",
            "Sales and return/exchange records are kept forever; a deleted product only loses its catalog link.",
        ],
        brand=brand,
        currency_suffix=currency_suffix,
    )

