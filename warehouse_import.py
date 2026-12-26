"""Bounded warehouse stock XLSX/CSV import, full-table sync, and mini version control.

Mirrors the Product Management Excel workflow for the Shared Warehouse tab:
- Download editable current warehouse stock (full or filtered) or a blank template.
- Upload .xlsx or UTF-8 .csv to add new batches, set quantities, apply +/- Qty
  Adjustments, edit cost/location/batch/expiry/notes, delete batches, or run
  full-table sync.
- Every write is previewed first with a signed state-hash token and committed
  atomically inside BEGIN IMMEDIATE.
- When double-entry accounting is enabled, quantity changes automatically add or
  consume FIFO layers and post balanced INVENTORY / INVENTORY_ADJUSTMENT lines.
- Every committed import or rollback is stored as a WarehouseCommit with diff
  inspection, past-version Excel export, and safe Undo / Restore rollbacks.
"""
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps
import hashlib
import io
import json
import posixpath
import re
import uuid

from flask import jsonify, request, send_file, session
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError
import xlsxwriter

from product_import import (
    _clean_number,
    _csv,
    _decimal_equal,
    _norm,
    _pack_json,
    _unpack_json,
    _xlsx,
)


MAX_UPLOAD = 15 * 1024 * 1024
MAX_ROWS = 2000
WAREHOUSE_COMMIT_RETENTION = 10
MIN_GUARANTEED_COMMITS = 3

ALIASES = {
    'warehouse_id': ('warehouse id', 'warehouse_id', 'batch id', 'batch_id', 'inventory id', 'id'),
    'action': ('action', 'import action'),
    'product_id': ('product id', 'product_id'),
    'branch_code': ('catalog branch', 'branch code', 'branch_code', 'branch'),
    'product_name': ('product name', 'product', 'name', 'item name', 'item description'),
    'barcode': ('barcode', 'barcode no', 'barcode no.', '2nd description', 'ean', 'upc'),
    'sku': ('sku',),
    'product_code': (
        'product code', 'product_code', 'prod code', 'prod. code', 'item code', 'item_code',
        'product number', 'product no', 'product no.', 'product_number', 'code',
    ),
    'quantity': ('warehouse qty', 'warehouse quantity', 'warehouse', 'quantity', 'qty', 'stock', 'units'),
    'qty_delta': ('qty adjustment', 'quantity adjustment', 'qty delta', 'delta', 'adjustment', 'change'),
    'unit_cost': ('unit cost', 'unit_cost', 'cost', 'cost price', 'purchase cost'),
    'location': ('location', 'shelf', 'bin', 'shelf / location', 'warehouse location'),
    'batch_number': ('batch number', 'batch_number', 'batch', 'batch no', 'batch no.', 'lot', 'lot number'),
    'received_date': ('received date', 'received_date', 'received', 'date received'),
    'expiry_date': ('expiry date', 'expiry_date', 'expiry', 'exp date', 'expiration date'),
    'notes': ('notes', 'note', 'remarks', 'comment', 'comments'),
}

ACTION_ALIASES = {
    '': '',
    'create': 'create',
    'add': 'create',
    'new': 'create',
    'receive': 'create',
    'update': 'update',
    'edit': 'update',
    'adjust': 'update',
    'delete': 'delete',
    'remove': 'delete',
    'del': 'delete',
    'skip': 'skip',
    'ignore': 'skip',
}


def _normalize_supplied_mapping(supplied):
    if not isinstance(supplied, dict):
        raise ValueError('mapping must be an object of canonical fields to column headers')
    normalized = {}
    for key, value in supplied.items():
        if not isinstance(value, str):
            raise ValueError('mapping must be an object of canonical fields to column headers')
        canonical = 'product_code' if key == 'product_number' else key
        if canonical not in ALIASES:
            raise ValueError('mapping must be an object of canonical fields to column headers')
        if canonical in normalized and normalized[canonical] and value and normalized[canonical] != value:
            raise ValueError('Conflicting product_code and product_number column mappings')
        if canonical not in normalized or value:
            normalized[canonical] = value
    return normalized


def _table(rows, supplied):
    """Locate the header row and map spreadsheet columns to warehouse fields."""
    candidates = rows[:25]
    wanted = {_norm(v) for v in supplied.values() if v}

    def score(row):
        labels = {_norm(c[0]) for c in row[1]}
        if wanted:
            return len(labels & wanted) * 10
        return sum(any(alias in labels for alias in aliases) for aliases in ALIASES.values())

    header = max(candidates, key=score)
    if score(header) == 0:
        header = next((r for r in rows if any(c[0].strip() for c in r[1])), rows[0])
    columns = [c[0].strip() for c in header[1]]
    while columns and not columns[-1]:
        columns.pop()
    nonblank = [c for c in columns if c]
    if len({_norm(c) for c in nonblank}) != len(nonblank):
        raise ValueError('Duplicate column headers are ambiguous; rename them before importing')

    mapping = {}
    for key, aliases in ALIASES.items():
        if key in supplied:
            if supplied[key] and supplied[key] not in columns:
                raise ValueError('Mapped column does not exist: ' + str(supplied[key]))
            if supplied[key]:
                mapping[key] = supplied[key]
        else:
            for alias in aliases:
                match = next((c for c in columns if _norm(c) == alias and c not in mapping.values()), None)
                if match:
                    mapping[key] = match
                    break
    if len(set(mapping.values())) != len(mapping):
        raise ValueError('A source column cannot be mapped to multiple warehouse fields')

    body = [(n, c) for n, c in rows if n > header[0] and any(x[0].strip() or x[1] for x in c)]
    # Drop footer TOTAL row from exported warehouse stock reports if re-uploaded.
    if body:
        _, last = body[-1]
        if last and (last[0][0] or '').strip().upper() == 'TOTAL' and not last[0][1]:
            body.pop()
    if len(body) > MAX_ROWS:
        raise ValueError(f'At most {MAX_ROWS} data rows are supported')
    return columns, mapping, body


def _parse_pos_int(value, label, *, allow_zero=False):
    try:
        cleaned = str(value).strip().replace(',', '')
        dec = Decimal(cleaned)
        min_val = 0 if allow_zero else 1
        if not dec.is_finite() or dec != dec.to_integral_value() or dec < min_val or dec > Decimal('2147483647'):
            raise ValueError()
        return int(dec)
    except (InvalidOperation, ValueError, OverflowError):
        bound = 'non-negative whole number' if allow_zero else 'positive whole number'
        raise ValueError(f'{label} must be a {bound}') from None


def _parse_signed_int(value, label):
    try:
        cleaned = str(value).strip().replace(',', '')
        dec = Decimal(cleaned)
        if not dec.is_finite() or dec != dec.to_integral_value() or abs(dec) > Decimal('2147483647'):
            raise ValueError()
        return int(dec)
    except (InvalidOperation, ValueError, OverflowError):
        raise ValueError(f'{label} must be a whole number (e.g. +20 or -5)') from None


def _parse_cost(value):
    try:
        cleaned = str(value).strip()
        if re.fullmatch(r'\d{1,3}(?:,\d{3})+(?:\.\d+)?', cleaned):
            cleaned = cleaned.replace(',', '')
        dec = Decimal(cleaned)
        if not dec.is_finite() or dec < 0 or dec > Decimal('999999999999.99'):
            raise ValueError()
        return float(dec)
    except (InvalidOperation, ValueError, OverflowError):
        raise ValueError('Unit Cost must be a finite non-negative number') from None


def _parse_date(value, numeric, fmt):
    text_val = str(value or '').strip()
    if not text_val:
        return None
    if numeric:
        try:
            serial = float(Decimal(text_val))
            if 1 <= serial <= 2958465:
                dt = datetime(1899, 12, 30) + timedelta(days=serial)
                return dt.replace(hour=0, minute=0, second=0, microsecond=0)
        except (InvalidOperation, ValueError, OverflowError):
            pass
    for pattern in ('%Y-%m-%d', '%Y/%m/%d', '%d/%m/%Y', '%m/%d/%Y', '%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S'):
        try:
            return datetime.strptime(text_val[:19], pattern).replace(hour=0, minute=0, second=0, microsecond=0)
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(text_val.replace('Z', '+00:00'))
        return parsed.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
    except ValueError:
        raise ValueError(f'Invalid date "{text_val}"; use YYYY-MM-DD') from None


def _iso_date(dt):
    if dt is None:
        return ''
    if isinstance(dt, str):
        return dt[:10]
    return dt.strftime('%Y-%m-%d')


def _build_warehouse_workbook(records):
    """Build an editable XLSX workbook for warehouse stock management."""
    output = io.BytesIO()
    book = xlsxwriter.Workbook(output, {'in_memory': True})
    sheet = book.add_worksheet('Warehouse')
    text_fmt = book.add_format({'num_format': '@'})
    header_fmt = book.add_format({'bold': True, 'bg_color': '#eef4ed', 'border': 1})
    headers = [
        'Warehouse ID', 'Action', 'Product ID', 'Catalog Branch', 'Product Name',
        'Barcode', 'SKU', 'Product Code', 'Warehouse Qty', 'Qty Adjustment',
        'Unit Cost', 'Location', 'Batch Number', 'Received Date', 'Expiry Date', 'Notes',
    ]
    sheet.write_row(0, 0, headers, header_fmt)
    sheet.freeze_panes(1, 0)

    sheet.set_column(0, 0, 14, text_fmt)   # Warehouse ID
    sheet.set_column(1, 1, 12)             # Action
    sheet.set_column(2, 2, 12, text_fmt)   # Product ID
    sheet.set_column(3, 3, 18)             # Catalog Branch
    sheet.set_column(4, 4, 30)             # Product Name
    sheet.set_column(5, 7, 18, text_fmt)   # Barcode, SKU, Product Code
    sheet.set_column(8, 9, 14)             # Warehouse Qty, Qty Adjustment
    sheet.set_column(10, 10, 14)           # Unit Cost
    sheet.set_column(11, 12, 18, text_fmt) # Location, Batch Number
    sheet.set_column(13, 14, 14, text_fmt) # Received Date, Expiry Date
    sheet.set_column(15, 15, 28)           # Notes

    sheet.write_comment('A1', 'System ID for existing warehouse batches (do not change). Leave blank to add a new batch.')
    sheet.write_comment('B1', 'Leave blank to auto-update changed rows or add new batches. Type "delete" to remove a batch, or "skip" to ignore.')
    sheet.write_comment('I1', 'Target warehouse quantity (whole number). Edit this directly OR leave as-is and enter a +/- delta in Qty Adjustment.')
    sheet.write_comment('J1', 'Optional signed adjustment, e.g. +50 or -10. Applied on top of current batch quantity.')
    sheet.write_comment('N1', 'Format: YYYY-MM-DD. Defaults to today when adding a new batch.')
    sheet.write_comment('O1', 'Optional expiry date in YYYY-MM-DD format.')

    for row_idx, rec in enumerate(records, start=1):
        wid = rec.get('id')
        pid = rec.get('product_id')
        sheet.write_string(row_idx, 0, str(wid) if wid is not None else '', text_fmt)
        sheet.write_string(row_idx, 1, '')
        sheet.write_string(row_idx, 2, str(pid) if pid is not None else '', text_fmt)
        sheet.write_string(row_idx, 3, str(rec.get('branch_code') or rec.get('product_branch') or ''))
        sheet.write_string(row_idx, 4, str(rec.get('product_name') or ''))
        sheet.write_string(row_idx, 5, str(rec.get('barcode') or ''), text_fmt)
        sheet.write_string(row_idx, 6, str(rec.get('sku') or ''), text_fmt)
        code_val = rec.get('product_code') if rec.get('product_code') is not None else rec.get('product_number')
        sheet.write_string(row_idx, 7, str(code_val or ''), text_fmt)
        qty = rec.get('quantity')
        if qty is not None:
            sheet.write_number(row_idx, 8, int(qty))
        sheet.write_string(row_idx, 9, '')
        cost = _clean_number(rec.get('unit_cost'))
        if cost is not None:
            sheet.write_number(row_idx, 10, cost)
        sheet.write_string(row_idx, 11, str(rec.get('location') or ''), text_fmt)
        sheet.write_string(row_idx, 12, str(rec.get('batch_number') or ''), text_fmt)
        sheet.write_string(row_idx, 13, _iso_date(rec.get('received_date')), text_fmt)
        sheet.write_string(row_idx, 14, _iso_date(rec.get('expiry_date')), text_fmt)
        sheet.write_string(row_idx, 15, str(rec.get('notes') or ''))

    book.close()
    output.seek(0)
    return output


def _build_blank_template():
    output = io.BytesIO()
    book = xlsxwriter.Workbook(output, {'in_memory': True})
    sheet = book.add_worksheet('Warehouse')
    text_fmt = book.add_format({'num_format': '@'})
    header_fmt = book.add_format({'bold': True, 'bg_color': '#eef4ed', 'border': 1})
    headers = [
        'Product ID', 'Catalog Branch', 'Product Name', 'Barcode', 'SKU', 'Product Code',
        'Warehouse Qty', 'Qty Adjustment', 'Unit Cost', 'Location', 'Batch Number',
        'Received Date', 'Expiry Date', 'Notes',
    ]
    sheet.write_row(0, 0, headers, header_fmt)
    sheet.freeze_panes(1, 0)
    sheet.set_column(0, 0, 12, text_fmt)
    sheet.set_column(1, 1, 18)
    sheet.set_column(2, 2, 30)
    sheet.set_column(3, 5, 18, text_fmt)
    sheet.set_column(6, 8, 14)
    sheet.set_column(9, 10, 18, text_fmt)
    sheet.set_column(11, 12, 14, text_fmt)
    sheet.set_column(13, 13, 28)
    sheet.write_comment('A1', 'Match an existing product by Product ID, Barcode, SKU, Product Code, or Product Name.')
    sheet.write_comment('G1', 'Quantity to receive or set (whole number).')
    sheet.write_comment('H1', 'Optional +/- adjustment for an existing batch (e.g. +20 or -5).')
    sheet.write_comment('I1', 'Optional unit cost. Defaults to the product catalog cost if blank.')
    sheet.write_comment('L1', 'Format: YYYY-MM-DD (defaults to today).')
    book.close()
    output.seek(0)
    return output


def _plan(columns, mapping, rows, inventory_rows, products, branches, mode,
          accounting_active=False, recorded_warehouse_ids=None):
    recorded_warehouse_ids = set(recorded_warehouse_ids or ())
    inv_by_id = {item.id: item for item in inventory_rows}
    inv_by_prod_batch = defaultdict(list)
    for item in inventory_rows:
        if item.quantity and item.quantity > 0 and item.batch_number:
            inv_by_prod_batch[(item.product_id, item.batch_number.strip().casefold())].append(item)

    prod_by_id = {p.id: p for p in products}
    branch_by_id = {b.id: b for b in branches}
    branch_by_label = {}
    for b in branches:
        if b.code:
            branch_by_label[_norm(b.code)] = b
        if b.name:
            branch_by_label[_norm(b.name)] = b

    prods_by_barcode = defaultdict(list)
    prods_by_sku = defaultdict(list)
    prods_by_code = defaultdict(list)
    prods_by_name = defaultdict(list)
    for p in products:
        if p.barcode:
            prods_by_barcode[p.barcode.strip()].append(p)
        if p.sku:
            prods_by_sku[p.sku.strip().casefold()].append(p)
        if getattr(p, 'product_number', None):
            prods_by_code[p.product_number.strip().casefold()].append(p)
        if p.name:
            prods_by_name[_norm(p.name)].append(p)

    def resolve_product(values, errors):
        pid_text = values.get('product_id', '')
        if pid_text:
            try:
                pid = _parse_pos_int(pid_text, 'Product ID')
                prod = prod_by_id.get(pid)
                if prod is None:
                    errors.append(f'Product ID not found: {pid}')
                return prod
            except ValueError as exc:
                errors.append(str(exc))
                return None

        branch_filter = None
        branch_text = values.get('branch_code', '')
        if branch_text:
            branch_obj = branch_by_label.get(_norm(branch_text))
            if branch_obj is None:
                errors.append(f'Unknown branch: {branch_text}')
                return None
            branch_filter = branch_obj.id

        def narrow(matches):
            if branch_filter is not None:
                return [p for p in matches if p.branch_id == branch_filter]
            return matches

        barcode = values.get('barcode', '')
        sku = values.get('sku', '')
        code = values.get('product_code', '')
        pname = values.get('product_name', '')

        lookups = []
        if barcode:
            lookups.append((f'barcode "{barcode}"', narrow(prods_by_barcode.get(barcode, []))))
        if sku:
            lookups.append((f'SKU "{sku}"', narrow(prods_by_sku.get(sku.casefold(), []))))
        if code:
            lookups.append((f'product code "{code}"', narrow(prods_by_code.get(code.casefold(), []))))
        if pname:
            lookups.append((f'product name "{pname}"', narrow(prods_by_name.get(_norm(pname), []))))

        if not lookups:
            errors.append('Identify a product using Product ID, Barcode, SKU, Product Code, or Product Name')
            return None

        label, candidates = lookups[0]
        for cand_label, cand_list in lookups:
            if cand_list:
                label, candidates = cand_label, cand_list
                break

        if not candidates:
            errors.append(f'No matching product found for {label}')
            return None
        if len(candidates) > 1:
            errors.append(f'Multiple products match {label}; specify Catalog Branch or Product ID')
            return None
        return candidates[0]

    warnings = []
    unknown = [c for c in columns if c and c not in mapping.values()
               and _norm(c) not in ('catalog stock', 'value', 'total value', 'branch stock')]
    if unknown:
        warnings.append('Unmapped columns ignored: ' + ', '.join(unknown))
    if accounting_active:
        warnings.append(
            'Accounting is active: warehouse quantity changes will automatically update FIFO layers '
            'and post balanced Inventory Adjustment entries.'
        )

    result = []
    plans = []
    seen_warehouse_ids = defaultdict(list)
    matched_existing_ids = set()

    for number, cells in rows:
        values, meta, errors = {}, {}, []
        for key, source in mapping.items():
            index = columns.index(source)
            raw_val, formula, numeric, fmt = cells[index] if index < len(cells) else ('', False, False, '')
            val = raw_val.strip()
            if formula:
                errors.append(f'Mapped formulas are not allowed ({source})')
            plain_format = re.sub(r'"[^\"]*"|\\.|\[[^\]]*\]', '', fmt)
            date_format = bool(re.search(r'[ymdhs]', plain_format, re.I))
            if fmt == '!unsupported-cell-type':
                errors.append(f'Unsupported boolean or error cell in mapped column: {source}')
            if numeric and date_format and key not in ('received_date', 'expiry_date'):
                errors.append(f'Date cell not allowed in mapped column: {source}')
            if key in ('barcode', 'sku', 'product_code', 'batch_number') and val and numeric:
                try:
                    digits = Decimal(val)
                    if not digits.is_finite() or digits < 0 or digits != digits.to_integral_value() or digits >= Decimal('1e15'):
                        raise ValueError()
                    val = str(int(digits))
                    if re.fullmatch('0+', fmt):
                        val = val.zfill(len(fmt))
                except (InvalidOperation, ValueError, OverflowError):
                    errors.append(f'Ambiguous numeric {key}; format as text')
            values[key] = val
            meta[key] = (numeric, fmt)

        raw_action = values.get('action', '')
        explicit_action = ACTION_ALIASES.get(_norm(raw_action))
        if explicit_action is None:
            errors.append(f'Invalid action "{raw_action}"; use create, update, delete, skip, or leave blank')
            explicit_action = ''

        existing = None
        wid = None
        if values.get('warehouse_id'):
            try:
                wid = _parse_pos_int(values['warehouse_id'], 'Warehouse ID')
                existing = inv_by_id.get(wid)
                if existing is None:
                    errors.append(f'Warehouse ID not found: {wid}')
            except ValueError as exc:
                errors.append(str(exc))

        product = None
        if existing is not None:
            product = prod_by_id.get(existing.product_id)
            if values.get('product_id'):
                try:
                    supplied_pid = _parse_pos_int(values['product_id'], 'Product ID')
                    if supplied_pid != existing.product_id:
                        errors.append('Product ID does not match the referenced Warehouse ID')
                except ValueError as exc:
                    errors.append(str(exc))
        elif explicit_action != 'skip':
            product = resolve_product(values, errors)

        batch_number = values.get('batch_number', '')
        if existing is None and product is not None and batch_number and explicit_action != 'create':
            matches = inv_by_prod_batch.get((product.id, batch_number.casefold()), [])
            if len(matches) == 1:
                existing = matches[0]
            elif len(matches) > 1:
                errors.append(f'Multiple active batches match product + batch "{batch_number}"; include Warehouse ID')

        branch_name = ''
        if product is not None and product.branch_id in branch_by_id:
            branch_name = branch_by_id[product.branch_id].name

        row = {
            'row': number,
            'warehouse_id': existing.id if existing else wid,
            'product_id': product.id if product else None,
            'product_name': (product.name if product else values.get('product_name', '')),
            'branch': branch_name,
            'barcode': (product.barcode or '') if product else values.get('barcode', ''),
            'sku': (product.sku or '') if product else values.get('sku', ''),
            'product_code': (getattr(product, 'product_number', None) or '') if product else values.get('product_code', ''),
            'batch_number': batch_number or (existing.batch_number or '' if existing else ''),
            'action': 'error',
            'message': '',
        }

        if existing is not None:
            seen_warehouse_ids[existing.id].append(row)
            matched_existing_ids.add(existing.id)

        if explicit_action == 'skip':
            action = 'skip'
        elif explicit_action == 'delete':
            action = 'delete'
            if existing is None:
                errors.append('Cannot delete: no matching warehouse batch found (match by Warehouse ID or Product + Batch Number)')
        elif explicit_action == 'create':
            action = 'create'
            if existing is not None:
                errors.append('Cannot create: warehouse batch already exists')
        elif explicit_action == 'update':
            action = 'update'
            if existing is None:
                errors.append('Cannot update: no matching warehouse batch found')
        else:
            if existing is not None:
                action = 'skip' if mode == 'skip' else 'update'
            else:
                action = 'create'

        if action == 'skip':
            row['action'] = 'skip'
            row['message'] = 'Explicitly skipped' if explicit_action == 'skip' else 'Existing batch skipped'
            result.append(row)
            continue

        if action == 'delete':
            if errors:
                row['message'] = '; '.join(dict.fromkeys(errors))
            else:
                row['action'] = 'delete'
                if accounting_active and existing.id in recorded_warehouse_ids:
                    row['message'] = f'Zero out batch ({existing.quantity} → 0; retains accounting FIFO history)'
                else:
                    row['message'] = f'Remove warehouse batch ({existing.quantity} units)'
                plans.append((number, 'delete', existing, product, {}, {}))
            result.append(row)
            continue

        # Parse quantity & delta
        target_qty = None
        qty_str = values.get('quantity', '')
        delta_str = values.get('qty_delta', '')
        parsed_qty = None
        parsed_delta = None
        if qty_str:
            try:
                parsed_qty = _parse_pos_int(qty_str, 'Warehouse Qty', allow_zero=(action == 'update'))
            except ValueError as exc:
                errors.append(str(exc))
        if delta_str:
            try:
                parsed_delta = _parse_signed_int(delta_str, 'Qty Adjustment')
            except ValueError as exc:
                errors.append(str(exc))

        if action == 'create':
            if parsed_qty is not None:
                target_qty = parsed_qty
            elif parsed_delta is not None:
                if parsed_delta < 1:
                    errors.append('New warehouse batch quantity must be at least 1')
                else:
                    target_qty = parsed_delta
            else:
                errors.append('Warehouse Qty is required for new batches')
            if target_qty is not None and target_qty < 1:
                errors.append('New warehouse batch quantity must be at least 1')
        else:
            # Update existing batch
            base_qty = int(existing.quantity or 0) if existing is not None else 0
            if parsed_delta is not None:
                if parsed_qty is not None and parsed_qty != base_qty:
                    errors.append('Provide either Warehouse Qty or Qty Adjustment, not conflicting values for both')
                else:
                    computed = base_qty + parsed_delta
                    if computed < 0:
                        errors.append(f'Qty Adjustment ({parsed_delta}) would make stock negative (current: {base_qty})')
                    else:
                        target_qty = computed
            elif parsed_qty is not None:
                target_qty = parsed_qty

        unit_cost = None
        if values.get('unit_cost'):
            try:
                unit_cost = _parse_cost(values['unit_cost'])
            except ValueError as exc:
                errors.append(str(exc))

        location = values.get('location', '')
        if len(location) > 50:
            errors.append('Location exceeds maximum length (50)')
        if len(batch_number) > 50:
            errors.append('Batch Number exceeds maximum length (50)')
        notes = values.get('notes', '')
        if len(notes) > 200:
            errors.append('Notes exceed maximum length (200)')

        received_dt = None
        if values.get('received_date'):
            try:
                received_dt = _parse_date(values['received_date'], *meta['received_date'])
            except ValueError as exc:
                errors.append(str(exc))
        expiry_dt = None
        if values.get('expiry_date'):
            try:
                expiry_dt = _parse_date(values['expiry_date'], *meta['expiry_date'])
            except ValueError as exc:
                errors.append(str(exc))

        changes = {}
        field_diffs = {}
        if not errors and action == 'create':
            effective_cost = unit_cost if unit_cost is not None else (_clean_number(product.cost) if product else 0.0)
            if effective_cost is None:
                effective_cost = 0.0
            changes = {
                'quantity': target_qty,
                'unit_cost': effective_cost,
                'location': location or None,
                'batch_number': batch_number or None,
                'received_date': received_dt or datetime.utcnow(),
                'expiry_date': expiry_dt,
                'notes': notes or None,
            }
            row['action'] = 'create'
            row['message'] = f'Add warehouse batch (+{target_qty} units)'
            row['changes'] = {
                'quantity': target_qty,
                'unit_cost': effective_cost,
                **({'location': location} if location else {}),
                **({'batch_number': batch_number} if batch_number else {}),
                **({'expiry_date': _iso_date(expiry_dt)} if expiry_dt else {}),
            }
            plans.append((number, 'create', None, product, changes, {}))
        elif not errors and action == 'update' and existing is not None:
            is_recorded = accounting_active and existing.id in recorded_warehouse_ids
            if target_qty is not None and target_qty != int(existing.quantity or 0):
                changes['quantity'] = target_qty
                field_diffs['quantity'] = {'before': int(existing.quantity or 0), 'after': target_qty}
            if unit_cost is not None and not _decimal_equal(_clean_number(existing.unit_cost), unit_cost):
                if is_recorded:
                    errors.append('Cannot edit Unit Cost on an accounting-recorded batch; add a new batch instead')
                else:
                    changes['unit_cost'] = unit_cost
                    field_diffs['unit_cost'] = {'before': _clean_number(existing.unit_cost), 'after': unit_cost}
            if location and location != (existing.location or ''):
                changes['location'] = location
                field_diffs['location'] = {'before': existing.location or '', 'after': location}
            if batch_number and batch_number != (existing.batch_number or ''):
                if is_recorded:
                    errors.append('Cannot edit Batch Number on an accounting-recorded batch')
                else:
                    changes['batch_number'] = batch_number
                    field_diffs['batch_number'] = {'before': existing.batch_number or '', 'after': batch_number}
            if received_dt is not None and _iso_date(received_dt) != _iso_date(existing.received_date):
                if is_recorded:
                    errors.append('Cannot edit Received Date on an accounting-recorded batch')
                else:
                    changes['received_date'] = received_dt
                    field_diffs['received_date'] = {'before': _iso_date(existing.received_date), 'after': _iso_date(received_dt)}
            if expiry_dt is not None and _iso_date(expiry_dt) != _iso_date(existing.expiry_date):
                changes['expiry_date'] = expiry_dt
                field_diffs['expiry_date'] = {'before': _iso_date(existing.expiry_date), 'after': _iso_date(expiry_dt)}
            if notes and notes != (existing.notes or ''):
                changes['notes'] = notes
                field_diffs['notes'] = {'before': existing.notes or '', 'after': notes}

            if not errors:
                if not changes:
                    row['action'] = 'skip'
                    row['unchanged'] = True
                    row['message'] = 'No warehouse changes'
                else:
                    row['action'] = 'update'
                    row['message'] = 'Update warehouse batch'
                    row['field_diffs'] = field_diffs
                    plans.append((number, 'update', existing, product, changes, field_diffs))

        if errors:
            row['action'] = 'error'
            row['message'] = '; '.join(dict.fromkeys(errors))
        result.append(row)

    # Full table sync: active batches not in the spreadsheet are planned for deletion/zero-out.
    if mode == 'sync':
        missing_count = 0
        for item in inventory_rows:
            if not item.quantity or item.quantity <= 0 or item.id in matched_existing_ids:
                continue
            prod = prod_by_id.get(item.product_id)
            branch_name = branch_by_id[prod.branch_id].name if (prod and prod.branch_id in branch_by_id) else ''
            msg = (f'Not in spreadsheet — zero out batch ({item.quantity} → 0; retains accounting FIFO history)'
                   if (accounting_active and item.id in recorded_warehouse_ids)
                   else f'Not in spreadsheet — remove batch ({item.quantity} units)')
            result.append({
                'row': '—',
                'warehouse_id': item.id,
                'product_id': item.product_id,
                'product_name': prod.name if prod else 'Unknown',
                'branch': branch_name,
                'barcode': (prod.barcode or '') if prod else '',
                'sku': (prod.sku or '') if prod else '',
                'product_code': (getattr(prod, 'product_number', None) or '') if prod else '',
                'batch_number': item.batch_number or '',
                'action': 'delete',
                'message': msg,
                'sync_missing': True,
            })
            plans.append((None, 'delete', item, prod, {}, {}))
            missing_count += 1
        if missing_count:
            warnings.append(
                f'Full table sync will remove/zero {missing_count} active warehouse batch(es) not listed in this spreadsheet.'
            )

    # Reject duplicate references to the same warehouse batch in one file.
    repeated = {wid for wid, rlist in seen_warehouse_ids.items() if len(rlist) > 1}
    for wid in repeated:
        for r in seen_warehouse_ids[wid]:
            r['action'] = 'error'
            r['message'] = (r['message'] + '; Repeated warehouse batch in file').strip('; ')
            r.pop('changes', None)
            r.pop('field_diffs', None)
    plans = [p for p in plans if p[2] is None or p[2].id not in repeated]

    summary = {act: sum(r['action'] == act for r in result) for act in ('create', 'update', 'skip', 'error')}
    delete_count = sum(r['action'] == 'delete' for r in result)
    if delete_count or mode == 'sync' or 'action' in mapping:
        summary['delete'] = delete_count
    return {'rows': result, 'summary': summary}, list(dict.fromkeys(warnings)), plans


def _capture_snapshot(inventory_rows, products_by_id, branches_by_id):
    entries = []
    for item in inventory_rows:
        if not item.quantity or item.quantity <= 0:
            continue
        prod = products_by_id.get(item.product_id)
        branch = branches_by_id.get(prod.branch_id) if prod else None
        entries.append({
            'id': item.id,
            'product_id': item.product_id,
            'product_name': prod.name if prod else 'Unknown',
            'branch_code': branch.code if branch else '',
            'product_branch': branch.name if branch else '',
            'barcode': prod.barcode if prod else None,
            'sku': prod.sku if prod else None,
            'product_code': getattr(prod, 'product_number', None) if prod else None,
            'quantity': int(item.quantity or 0),
            'unit_cost': _clean_number(item.unit_cost),
            'location': item.location,
            'batch_number': item.batch_number,
            'received_date': _iso_date(item.received_date) or None,
            'expiry_date': _iso_date(item.expiry_date) or None,
            'notes': item.notes,
            'branch_id': item.branch_id,
        })
    return {'version': 1, 'items': entries}


def _plan_restore(target_snapshot, live_rows, products_by_id, branches_by_id,
                  accounting_active=False, recorded_warehouse_ids=None):
    recorded_warehouse_ids = set(recorded_warehouse_ids or ())
    live_by_id = {item.id: item for item in live_rows}
    snap_items = target_snapshot.get('items') or []
    rows = []
    warnings = []
    plans = []
    matched_live_ids = set()

    for snap in snap_items:
        sid = snap.get('id')
        pid = snap.get('product_id')
        prod = products_by_id.get(pid)
        branch_name = branches_by_id[prod.branch_id].name if (prod and prod.branch_id in branches_by_id) else (snap.get('product_branch') or '')
        existing = live_by_id.get(sid) if sid is not None else None
        if existing is not None and existing.product_id != pid:
            existing = None

        if existing is not None:
            matched_live_ids.add(existing.id)
            is_recorded = accounting_active and existing.id in recorded_warehouse_ids
            changes, diffs, errs = {}, {}, []
            if int(snap['quantity']) != int(existing.quantity or 0):
                changes['quantity'] = int(snap['quantity'])
                diffs['quantity'] = {'before': int(existing.quantity or 0), 'after': int(snap['quantity'])}
            if not _decimal_equal(_clean_number(existing.unit_cost), snap.get('unit_cost')):
                if not is_recorded:
                    changes['unit_cost'] = snap.get('unit_cost')
                    diffs['unit_cost'] = {'before': _clean_number(existing.unit_cost), 'after': snap.get('unit_cost')}
            if (snap.get('location') or None) != (existing.location or None):
                changes['location'] = snap.get('location') or None
                diffs['location'] = {'before': existing.location or '', 'after': snap.get('location') or ''}
            if (snap.get('batch_number') or None) != (existing.batch_number or None):
                if not is_recorded:
                    changes['batch_number'] = snap.get('batch_number') or None
                    diffs['batch_number'] = {'before': existing.batch_number or '', 'after': snap.get('batch_number') or ''}
            if (snap.get('expiry_date') or '') != _iso_date(existing.expiry_date):
                changes['expiry_date'] = _parse_date(snap['expiry_date'], False, '') if snap.get('expiry_date') else None
                diffs['expiry_date'] = {'before': _iso_date(existing.expiry_date), 'after': snap.get('expiry_date') or ''}
            if (snap.get('notes') or None) != (existing.notes or None):
                changes['notes'] = snap.get('notes') or None
                diffs['notes'] = {'before': existing.notes or '', 'after': snap.get('notes') or ''}

            if changes:
                row = {
                    'warehouse_id': existing.id,
                    'product_id': pid,
                    'product_name': prod.name if prod else snap.get('product_name', ''),
                    'branch': branch_name,
                    'barcode': (prod.barcode or '') if prod else (snap.get('barcode') or ''),
                    'sku': (prod.sku or '') if prod else (snap.get('sku') or ''),
                    'product_code': (getattr(prod, 'product_number', None) or '') if prod else (snap.get('product_code') or ''),
                    'batch_number': snap.get('batch_number') or '',
                    'action': 'update',
                    'message': 'Restore warehouse batch',
                    'field_diffs': diffs,
                }
                rows.append(row)
                plans.append(('update', existing, prod, changes, diffs))
            else:
                rows.append({
                    'warehouse_id': existing.id,
                    'product_id': pid,
                    'product_name': prod.name if prod else snap.get('product_name', ''),
                    'branch': branch_name,
                    'barcode': (prod.barcode or '') if prod else (snap.get('barcode') or ''),
                    'sku': (prod.sku or '') if prod else (snap.get('sku') or ''),
                    'product_code': (getattr(prod, 'product_number', None) or '') if prod else (snap.get('product_code') or ''),
                    'batch_number': existing.batch_number or '',
                    'action': 'skip',
                    'unchanged': True,
                    'message': 'Already matches this version',
                })
        else:
            if prod is None:
                rows.append({
                    'warehouse_id': sid,
                    'product_id': pid,
                    'product_name': snap.get('product_name', 'Unknown'),
                    'branch': branch_name,
                    'barcode': snap.get('barcode') or '',
                    'sku': snap.get('sku') or '',
                    'product_code': snap.get('product_code') or '',
                    'batch_number': snap.get('batch_number') or '',
                    'action': 'error',
                    'message': f'Product #{pid} no longer exists in the catalog',
                })
                continue
            changes = {
                'quantity': int(snap['quantity']),
                'unit_cost': snap.get('unit_cost') if snap.get('unit_cost') is not None else (_clean_number(prod.cost) or 0.0),
                'location': snap.get('location') or None,
                'batch_number': snap.get('batch_number') or None,
                'received_date': _parse_date(snap['received_date'], False, '') if snap.get('received_date') else datetime.utcnow(),
                'expiry_date': _parse_date(snap['expiry_date'], False, '') if snap.get('expiry_date') else None,
                'notes': snap.get('notes') or None,
                'branch_id': snap.get('branch_id') or prod.branch_id,
            }
            rows.append({
                'warehouse_id': sid,
                'product_id': pid,
                'product_name': prod.name,
                'branch': branch_name,
                'barcode': prod.barcode or '',
                'sku': prod.sku or '',
                'product_code': getattr(prod, 'product_number', None) or '',
                'batch_number': snap.get('batch_number') or '',
                'action': 'create',
                'message': f'Recreate warehouse batch (+{snap["quantity"]} units)',
                'changes': {'quantity': int(snap['quantity']), 'unit_cost': changes['unit_cost']},
            })
            plans.append(('create', None, prod, changes, {}))

    for live in live_rows:
        if live.id in matched_live_ids or not live.quantity or live.quantity <= 0:
            continue
        prod = products_by_id.get(live.product_id)
        branch_name = branches_by_id[prod.branch_id].name if (prod and prod.branch_id in branches_by_id) else ''
        msg = (f'Zero out batch added after this version ({live.quantity} → 0)'
               if (accounting_active and live.id in recorded_warehouse_ids)
               else f'Remove batch added after this version ({live.quantity} units)')
        rows.append({
            'warehouse_id': live.id,
            'product_id': live.product_id,
            'product_name': prod.name if prod else 'Unknown',
            'branch': branch_name,
            'barcode': (prod.barcode or '') if prod else '',
            'sku': (prod.sku or '') if prod else '',
            'product_code': (getattr(prod, 'product_number', None) or '') if prod else '',
            'batch_number': live.batch_number or '',
            'action': 'delete',
            'message': msg,
        })
        plans.append(('delete', live, prod, {}, {}))

    if accounting_active:
        warnings.append(
            'Accounting is active: restoring this version will post balanced Inventory Adjustment '
            'entries and update FIFO layers for every quantity change.'
        )

    summary = {act: sum(r['action'] == act for r in rows) for act in ('create', 'update', 'delete', 'skip', 'error')}
    return {'rows': rows, 'summary': summary}, warnings, plans


def register_warehouse_import(app, db, models):
    """Register manager-authorized warehouse Excel import, sync, and version history routes."""
    Product = models['Product']
    Branch = models['Branch']
    User = models['User']
    WarehouseInventory = models['WarehouseInventory']
    WarehouseCommit = models['WarehouseCommit']
    record_stock_movement = models.get('record_stock_movement')

    signer = URLSafeTimedSerializer(app.config['SECRET_KEY'], salt='warehouse-import-v1')
    restore_signer = URLSafeTimedSerializer(app.config['SECRET_KEY'], salt='warehouse-import-restore-v1')

    def authorized(handler):
        @wraps(handler)
        def wrapped(*args, **kwargs):
            if not session.get('user_id'):
                return jsonify(success=False, message='Sign in required'), 401
            if session.get('role') not in ('manager', 'boss'):
                return jsonify(success=False, message='Manager access required'), 403
            user = db.session.get(User, session['user_id'])
            if not user or user.role not in ('manager', 'boss'):
                return jsonify(success=False, message='Active manager account required'), 403
            return handler(*args, **kwargs)
        return wrapped

    def load_warehouse_state():
        inventory_rows = WarehouseInventory.query.order_by(WarehouseInventory.id).all()
        products = Product.query.order_by(Product.id).all()
        branches = Branch.query.order_by(Branch.id).all()
        accounting = getattr(db, 'accounting', None)
        accounting_active = bool(accounting is not None and accounting.config())
        recorded_ids = set()
        if accounting_active and inventory_rows:
            inv_ids = [item.id for item in inventory_rows]
            recorded_ids = {
                row[0]
                for row in db.session.query(accounting.Layer.warehouse_id)
                .filter(accounting.Layer.warehouse_id.in_(inv_ids))
                .distinct()
                .all()
            }
        snapshot_hash_input = [
            [{c.name: str(getattr(obj, c.name)) for c in obj.__table__.columns} for obj in inventory_rows],
            {'accounting_active': accounting_active, 'recorded': sorted(recorded_ids)},
        ]
        state_hash = hashlib.sha256(json.dumps(snapshot_hash_input, sort_keys=True).encode()).hexdigest()
        return inventory_rows, products, branches, accounting_active, recorded_ids, state_hash

    def serialize_commit(commit_row):
        try:
            summary = json.loads(commit_row.summary_json or '{}')
        except (TypeError, ValueError):
            summary = {}
        local_dt = models['audit_local_datetime'](commit_row.created_at)
        return {
            'id': commit_row.id,
            'commit_hash': commit_row.commit_hash,
            'parent_commit_id': commit_row.parent_commit_id,
            'kind': commit_row.kind,
            'message': commit_row.message,
            'author_user_id': commit_row.author_user_id,
            'author_username': commit_row.author_username,
            'source_filename': commit_row.source_filename,
            'summary': summary,
            'created_at': commit_row.created_at.isoformat() if commit_row.created_at else None,
            'created_at_local': local_dt.strftime('%Y-%m-%d %H:%M:%S') if local_dt else '',
        }

    def record_warehouse_commit(kind, message, source_filename, summary, diff_items, before_snap, after_snap):
        parent = WarehouseCommit.query.order_by(WarehouseCommit.id.desc()).first()
        commit_hash = uuid.uuid4().hex[:8]
        while WarehouseCommit.query.filter_by(commit_hash=commit_hash).first() is not None:
            commit_hash = uuid.uuid4().hex[:8]
        user = db.session.get(User, session['user_id'])
        row = WarehouseCommit(
            commit_hash=commit_hash,
            parent_commit_id=parent.id if parent else None,
            kind=kind,
            message=message[:200],
            author_user_id=user.id if user else session.get('user_id'),
            author_username=(user.username if user else session.get('username')) or 'System',
            source_filename=source_filename[:200] if source_filename else None,
            summary_json=json.dumps(summary),
            diff_blob=_pack_json(diff_items),
            before_snapshot_blob=_pack_json(before_snap),
            after_snapshot_blob=_pack_json(after_snap),
            created_at=datetime.utcnow(),
        )
        db.session.add(row)
        db.session.flush()
        stale = (WarehouseCommit.query
                 .order_by(WarehouseCommit.id.desc())
                 .offset(WAREHOUSE_COMMIT_RETENTION)
                 .all())
        if stale:
            stale_ids = [item.id for item in stale]
            WarehouseCommit.query.filter(
                WarehouseCommit.parent_commit_id.in_(stale_ids)
            ).update({'parent_commit_id': None}, synchronize_session=False)
            for item in stale:
                db.session.delete(item)
        return row

    def apply_warehouse_plans(plans, accounting_active, recorded_ids, commit_key, reason_note):
        accounting = getattr(db, 'accounting', None)
        diff_items = []

        # 1. Deletes / zero-outs first
        for seq, item in enumerate(p for p in plans if p[0] == 'delete'):
            _, existing, prod, _, _ = item
            old_qty = int(existing.quantity or 0)
            diff_items.append({
                'action': 'delete',
                'warehouse_id': existing.id,
                'product_id': existing.product_id,
                'product_name': prod.name if prod else 'Unknown',
                'barcode': (prod.barcode or '') if prod else '',
                'sku': (prod.sku or '') if prod else '',
                'product_code': (getattr(prod, 'product_number', None) or '') if prod else '',
                'batch_number': existing.batch_number or '',
                'quantity': old_qty,
                'unit_cost': _clean_number(existing.unit_cost),
            })
            if accounting_active and existing.id in recorded_ids:
                if old_qty > 0:
                    accounting.post_warehouse_adjustment(
                        existing, -old_qty, existing.unit_cost,
                        reason_note, f'wh-excel:{commit_key}:del:{existing.id}:{seq}',
                    )
            else:
                db.session.delete(existing)
        db.session.flush()

        # 2. Updates
        for seq, item in enumerate(p for p in plans if p[0] == 'update'):
            _, existing, prod, changes, field_diffs = item
            old_qty = int(existing.quantity or 0)
            new_qty = changes.get('quantity', old_qty)
            delta_qty = new_qty - old_qty
            is_recorded = accounting_active and existing.id in recorded_ids

            if accounting_active and delta_qty != 0:
                accounting.post_warehouse_adjustment(
                    existing, delta_qty, changes.get('unit_cost', existing.unit_cost),
                    reason_note, f'wh-excel:{commit_key}:upd:{existing.id}:{seq}',
                )
            elif not accounting_active and 'quantity' in changes:
                existing.quantity = new_qty

            non_qty_keys = [k for k in changes if k != 'quantity']
            if non_qty_keys:
                if is_recorded:
                    accounting.mark_warehouse_change(existing)
                for key in non_qty_keys:
                    setattr(existing, key, changes[key])

            diff_items.append({
                'action': 'update',
                'warehouse_id': existing.id,
                'product_id': existing.product_id,
                'product_name': prod.name if prod else 'Unknown',
                'barcode': (prod.barcode or '') if prod else '',
                'sku': (prod.sku or '') if prod else '',
                'product_code': (getattr(prod, 'product_number', None) or '') if prod else '',
                'batch_number': existing.batch_number or '',
                'diffs': field_diffs,
            })
        db.session.flush()

        # 3. Creates
        for seq, item in enumerate(p for p in plans if p[0] == 'create'):
            _, _, prod, changes, _ = item
            target_qty = int(changes['quantity'])
            batch = WarehouseInventory(
                product_id=prod.id,
                quantity=(0 if accounting_active else target_qty),
                unit_cost=changes.get('unit_cost'),
                location=changes.get('location'),
                batch_number=changes.get('batch_number'),
                received_date=changes.get('received_date') or datetime.utcnow(),
                expiry_date=changes.get('expiry_date'),
                notes=changes.get('notes'),
                branch_id=changes.get('branch_id') or prod.branch_id,
            )
            db.session.add(batch)
            db.session.flush()
            if accounting_active and target_qty > 0:
                accounting.post_warehouse_adjustment(
                    batch, target_qty, batch.unit_cost,
                    reason_note, f'wh-excel:{commit_key}:new:{batch.id}:{seq}',
                )
            if record_stock_movement is not None and target_qty > 0:
                record_stock_movement(
                    prod, 'in', 'warehouse_import', target_qty,
                    branch_id=None,
                    voucher=batch.batch_number or f'WH-IMPORT-{commit_key}',
                    notes=batch.notes or reason_note,
                    occurred_at=batch.received_date or datetime.utcnow(),
                )
            diff_items.append({
                'action': 'create',
                'warehouse_id': batch.id,
                'product_id': prod.id,
                'product_name': prod.name,
                'barcode': prod.barcode or '',
                'sku': prod.sku or '',
                'product_code': getattr(prod, 'product_number', None) or '',
                'batch_number': batch.batch_number or '',
                'quantity': target_qty,
                'unit_cost': _clean_number(batch.unit_cost),
            })
        db.session.flush()
        return diff_items

    @app.get('/api/warehouse/import/template')
    @authorized
    def warehouse_import_template():
        include_items = str(request.args.get('include_items') or '').strip().lower() in ('1', 'true', 'yes')
        if not include_items:
            output = _build_blank_template()
            return send_file(
                output,
                as_attachment=True,
                download_name='warehouse_import_template.xlsx',
                mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            )

        search_query = (request.args.get('q') or '').strip()
        low_stock = request.args.get('low_stock', '').strip().lower() == 'true'
        query = models['warehouse_inventory_query'](search_query, low_stock)
        items = query.order_by(WarehouseInventory.id.desc()).all()
        if len(items) > MAX_ROWS:
            return jsonify(
                success=False,
                message=(f'Warehouse has {len(items):,} matching batches, which exceeds the {MAX_ROWS:,}-row '
                         'spreadsheet import limit. Filter the warehouse view before downloading.'),
            ), 400
        branches_by_id = {b.id: b for b in Branch.query.all()}
        records = []
        for item in items:
            prod = item.product
            branch = branches_by_id.get(prod.branch_id) if prod else None
            records.append({
                'id': item.id,
                'product_id': item.product_id,
                'branch_code': branch.code if branch else '',
                'product_branch': branch.name if branch else '',
                'product_name': prod.name if prod else 'Unknown',
                'barcode': prod.barcode if prod else '',
                'sku': prod.sku if prod else '',
                'product_code': getattr(prod, 'product_number', None) if prod else '',
                'quantity': item.quantity,
                'unit_cost': item.unit_cost,
                'location': item.location,
                'batch_number': item.batch_number,
                'received_date': item.received_date,
                'expiry_date': item.expiry_date,
                'notes': item.notes,
            })
        output = _build_warehouse_workbook(records)
        today = models['audit_local_datetime'](datetime.utcnow()).strftime('%Y-%m-%d')
        return send_file(
            output,
            as_attachment=True,
            download_name=f'warehouse_stock_editable_{today}.xlsx',
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

    def handle(commit=False):
        try:
            upload = request.files.get('file')
            if not upload or not upload.filename or not upload.filename.lower().endswith(('.xlsx', '.csv')):
                raise ValueError('Upload an .xlsx workbook or UTF-8 .csv file')
            data = upload.stream.read(MAX_UPLOAD + 1)
            if len(data) > MAX_UPLOAD:
                raise ValueError('Workbook upload must be at most 15 MB')
            mode = request.form.get('duplicate_mode', 'update')
            if mode not in ('skip', 'update', 'sync'):
                raise ValueError('duplicate_mode must be skip, update, or sync')
            supplied = _normalize_supplied_mapping(json.loads(request.form.get('mapping') or '{}'))
            if upload.filename.lower().endswith('.csv'):
                rows = _csv(data)
            else:
                rows, _ = _xlsx(data)
            columns, mapping, rows = _table(rows, supplied)

            if commit:
                try:
                    signed = signer.loads(request.form.get('preview_token', ''), max_age=900)
                except BadData:
                    return jsonify(success=False, message='Preview expired or invalid. Preview the file again.'), 409
                db.session.rollback()
                db.session.execute(text('BEGIN IMMEDIATE'))

            inventory_rows, products, branches, accounting_active, recorded_ids, state_hash = load_warehouse_state()
            context = {
                'user': session['user_id'],
                'role': session['role'],
                'file': hashlib.sha256(data).hexdigest(),
                'mapping': mapping,
                'mode': mode,
                'state': state_hash,
            }
            if commit and signed != context:
                db.session.rollback()
                return jsonify(success=False, message='Warehouse changed since preview. Preview again.'), 409

            preview, warnings, plans = _plan(
                columns, mapping, rows, inventory_rows, products, branches, mode,
                accounting_active=accounting_active, recorded_warehouse_ids=recorded_ids,
            )
            if not commit:
                return jsonify(
                    success=True,
                    columns=columns,
                    mapping=mapping,
                    preview=preview,
                    warnings=warnings,
                    preview_token=signer.dumps(context),
                )

            if preview['summary']['error'] or not rows:
                db.session.rollback()
                return jsonify(
                    success=False,
                    message='Resolve every preview error before importing.',
                    columns=columns,
                    mapping=mapping,
                    preview=preview,
                    warnings=warnings,
                ), 400
            if (preview['summary']['create'] + preview['summary']['update'] + preview['summary'].get('delete', 0)) == 0:
                db.session.rollback()
                return jsonify(success=False, message='No warehouse changes to apply.'), 400

            products_by_id = {p.id: p for p in products}
            branches_by_id = {b.id: b for b in branches}
            before_snapshot = _capture_snapshot(inventory_rows, products_by_id, branches_by_id)

            raw_note = (request.form.get('commit_message') or '').strip()
            parts = []
            if preview['summary'].get('create'):
                parts.append(f"+{preview['summary']['create']} new")
            if preview['summary'].get('update'):
                parts.append(f"~{preview['summary']['update']} updated")
            if preview['summary'].get('delete'):
                parts.append(f"-{preview['summary']['delete']} removed")
            default_note = 'Warehouse import (' + (', '.join(parts) or 'no changes') + ')'
            commit_note = raw_note[:200] if raw_note else default_note

            commit_key = uuid.uuid4().hex[:12]
            normalized_plans = [(act, existing, prod, changes, diffs) for _, act, existing, prod, changes, diffs in plans]
            diff_items = apply_warehouse_plans(
                normalized_plans, accounting_active, recorded_ids, commit_key, commit_note,
            )

            after_inventory = WarehouseInventory.query.order_by(WarehouseInventory.id).all()
            after_snapshot = _capture_snapshot(after_inventory, products_by_id, branches_by_id)
            commit_summary = {
                'create': preview['summary'].get('create', 0),
                'update': preview['summary'].get('update', 0),
                'delete': preview['summary'].get('delete', 0),
                'skip': preview['summary'].get('skip', 0),
            }
            commit_row = record_warehouse_commit(
                kind='import',
                message=commit_note,
                source_filename=posixpath.basename(upload.filename.replace('\\', '/')),
                summary=commit_summary,
                diff_items=diff_items,
                before_snap=before_snapshot,
                after_snap=after_snapshot,
            )
            db.session.commit()
            return jsonify(
                success=True,
                summary=preview['summary'],
                warnings=warnings,
                commit=serialize_commit(commit_row),
            )
        except (ValueError, json.JSONDecodeError) as error:
            db.session.rollback()
            return jsonify(success=False, message=str(error)), 400
        except (IntegrityError, OperationalError):
            db.session.rollback()
            return jsonify(success=False, message='Warehouse changed or is busy. Preview again.'), 409
        except Exception as error:
            db.session.rollback()
            if error.__class__.__name__ == 'AccountingError':
                return jsonify(success=False, message=getattr(error, 'message', str(error))), getattr(error, 'status', 409)
            raise

    @app.post('/api/warehouse/import/preview')
    @authorized
    def warehouse_import_preview():
        return handle(commit=False)

    @app.post('/api/warehouse/import/commit')
    @authorized
    def warehouse_import_commit():
        return handle(commit=True)

    # ==================== Mini Version Control Endpoints ====================

    @app.get('/api/warehouse/import/commits')
    @authorized
    def list_warehouse_commits():
        commits = (WarehouseCommit.query
                   .order_by(WarehouseCommit.id.desc())
                   .limit(WAREHOUSE_COMMIT_RETENTION)
                   .all())
        return jsonify(
            success=True,
            commits=[serialize_commit(item) for item in commits],
            retention_limit=WAREHOUSE_COMMIT_RETENTION,
            min_guaranteed_commits=MIN_GUARANTEED_COMMITS,
        )

    @app.get('/api/warehouse/import/commits/<int:commit_id>')
    @authorized
    def get_warehouse_commit(commit_id):
        commit_row = db.session.get(WarehouseCommit, commit_id)
        if commit_row is None:
            return jsonify(success=False, message='Warehouse commit not found'), 404
        diff_items = _unpack_json(commit_row.diff_blob, default=[]) or []
        before_snap = _unpack_json(commit_row.before_snapshot_blob, default={}) or {}
        after_snap = _unpack_json(commit_row.after_snapshot_blob, default={}) or {}
        payload = serialize_commit(commit_row)
        payload['diff'] = diff_items
        payload['before_count'] = len(before_snap.get('items') or [])
        payload['after_count'] = len(after_snap.get('items') or [])
        return jsonify(success=True, commit=payload)

    @app.get('/api/warehouse/import/commits/<int:commit_id>/export')
    @authorized
    def export_warehouse_commit_excel(commit_id):
        commit_row = db.session.get(WarehouseCommit, commit_id)
        if commit_row is None:
            return jsonify(success=False, message='Warehouse commit not found'), 404
        target = request.args.get('target', 'after')
        if target not in ('after', 'before'):
            return jsonify(success=False, message='target must be after or before'), 400
        blob = commit_row.after_snapshot_blob if target == 'after' else commit_row.before_snapshot_blob
        snap = _unpack_json(blob, default={}) or {}
        output = _build_warehouse_workbook(snap.get('items') or [])
        return send_file(
            output,
            as_attachment=True,
            download_name=f'warehouse_commit_{commit_row.commit_hash}_{target}.xlsx',
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

    def handle_restore(commit_id, commit=False):
        try:
            body = request.get_json(silent=True)
            if not isinstance(body, dict):
                body = request.form
            target = str(body.get('target') or 'after').strip().lower()
            if target not in ('after', 'before'):
                raise ValueError('target must be after or before')

            if commit:
                try:
                    signed = restore_signer.loads(str(body.get('restore_token') or ''), max_age=900)
                except BadData:
                    return jsonify(success=False, message='Restore preview expired or invalid. Preview restore again.'), 409
                db.session.rollback()
                db.session.execute(text('BEGIN IMMEDIATE'))

            commit_row = db.session.get(WarehouseCommit, commit_id)
            if commit_row is None:
                if commit:
                    db.session.rollback()
                return jsonify(success=False, message='Warehouse commit not found'), 404

            inventory_rows, products, branches, accounting_active, recorded_ids, state_hash = load_warehouse_state()
            context = {
                'commit_id': commit_row.id,
                'commit_hash': commit_row.commit_hash,
                'target': target,
                'user': session['user_id'],
                'role': session['role'],
                'state': state_hash,
            }
            if commit and signed != context:
                db.session.rollback()
                return jsonify(success=False, message='Warehouse changed since restore preview. Preview restore again.'), 409

            snap_blob = commit_row.after_snapshot_blob if target == 'after' else commit_row.before_snapshot_blob
            target_snapshot = _unpack_json(snap_blob, default={}) or {}
            products_by_id = {p.id: p for p in products}
            branches_by_id = {b.id: b for b in branches}

            preview, warnings, restore_plans = _plan_restore(
                target_snapshot, inventory_rows, products_by_id, branches_by_id,
                accounting_active=accounting_active, recorded_warehouse_ids=recorded_ids,
            )
            if not commit:
                return jsonify(
                    success=True,
                    commit=serialize_commit(commit_row),
                    target=target,
                    preview=preview,
                    warnings=warnings,
                    restore_token=restore_signer.dumps(context),
                )

            if preview['summary']['error']:
                db.session.rollback()
                return jsonify(
                    success=False,
                    message='Resolve restore conflicts before applying this version.',
                    preview=preview,
                    warnings=warnings,
                ), 400
            if (preview['summary']['create'] + preview['summary']['update'] + preview['summary']['delete']) == 0:
                db.session.rollback()
                return jsonify(success=False, message='Warehouse already matches this version.'), 400

            before_snapshot = _capture_snapshot(inventory_rows, products_by_id, branches_by_id)
            raw_note = (body.get('commit_message') or '').strip()
            verb = 'Undo' if target == 'before' else 'Restore to'
            default_note = f'{verb} warehouse commit #{commit_row.commit_hash}'
            commit_note = raw_note[:200] if raw_note else default_note

            commit_key = uuid.uuid4().hex[:12]
            diff_items = apply_warehouse_plans(
                restore_plans, accounting_active, recorded_ids, commit_key, commit_note,
            )
            after_inventory = WarehouseInventory.query.order_by(WarehouseInventory.id).all()
            after_snapshot = _capture_snapshot(after_inventory, products_by_id, branches_by_id)
            commit_summary = {
                'create': preview['summary'].get('create', 0),
                'update': preview['summary'].get('update', 0),
                'delete': preview['summary'].get('delete', 0),
                'skip': preview['summary'].get('skip', 0),
            }
            new_commit = record_warehouse_commit(
                kind='rollback',
                message=commit_note,
                source_filename=f'rollback:{commit_row.commit_hash}:{target}',
                summary=commit_summary,
                diff_items=diff_items,
                before_snap=before_snapshot,
                after_snap=after_snapshot,
            )
            db.session.commit()
            return jsonify(
                success=True,
                summary=preview['summary'],
                warnings=warnings,
                commit=serialize_commit(new_commit),
            )
        except ValueError as error:
            db.session.rollback()
            return jsonify(success=False, message=str(error)), 400
        except (IntegrityError, OperationalError):
            db.session.rollback()
            return jsonify(success=False, message='Warehouse changed or is busy. Preview restore again.'), 409
        except Exception as error:
            db.session.rollback()
            if error.__class__.__name__ == 'AccountingError':
                return jsonify(success=False, message=getattr(error, 'message', str(error))), getattr(error, 'status', 409)
            raise

    @app.post('/api/warehouse/import/commits/<int:commit_id>/restore/preview')
    @authorized
    def preview_warehouse_restore(commit_id):
        return handle_restore(commit_id, commit=False)

    @app.post('/api/warehouse/import/commits/<int:commit_id>/restore/commit')
    @authorized
    def commit_warehouse_restore(commit_id):
        return handle_restore(commit_id, commit=True)
