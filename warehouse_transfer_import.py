"""Bounded warehouse-to-branch transfer Excel/CSV template export & import.

Mirrors the Warehouse Import and Branch Stock Adjustment Excel workflows:
- Download current active warehouse stock as a ready-to-fill transfer template
  (honouring active search / low-stock filters and optional default target branch),
  or download a blank template.
- Upload .xlsx or UTF-8 .csv with Transfer Qty and Target Branch (per-row or modal default).
- Preview every row with cumulative stock availability checks, destination catalog
  identity checks, and a signed state-hash token.
- Commit all transfers atomically inside BEGIN IMMEDIATE, grouping WarehouseTransfer
  records by target branch into printable transfer batches and posting double-entry
  accounting FIFO transfers when accounting is active.
"""
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from functools import wraps
import hashlib
import io
import json
import re
import uuid

from flask import jsonify, request, send_file, session, url_for
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import func, text
from sqlalchemy.exc import IntegrityError, OperationalError
import xlsxwriter

from product_import import (
    _csv,
    _norm,
    _xlsx,
)


MAX_UPLOAD = 15 * 1024 * 1024
MAX_ROWS = 2000
MAX_BATCHES_PER_LINE = 500

ALIASES = {
    'warehouse_id': ('warehouse id', 'warehouse_id', 'batch id', 'batch_id', 'inventory id'),
    'product_id': ('product id', 'product_id'),
    'branch_code': ('catalog branch', 'source branch', 'catalog_branch', 'branch_code'),
    'product_name': ('product name', 'product', 'name', 'item name', 'item description'),
    'barcode': ('barcode', 'barcode no', 'barcode no.', '2nd description', 'ean', 'upc'),
    'sku': ('sku',),
    'product_code': (
        'product code', 'product_code', 'prod code', 'prod. code', 'item code', 'item_code',
        'product number', 'product no', 'product no.', 'product_number', 'code',
    ),
    'batch_number': ('batch number', 'batch_number', 'batch', 'batch no', 'batch no.', 'lot', 'lot number'),
    'quantity': (
        'transfer qty', 'transfer quantity', 'transfer_qty', 'transfer_quantity',
        'qty to transfer', 'quantity to transfer', 'send qty', 'qty', 'quantity', 'units',
    ),
    'target_branch': (
        'target branch', 'target_branch', 'destination branch', 'destination',
        'dest branch', 'to branch', 'branch',
    ),
    'notes': ('notes', 'note', 'remarks', 'comment', 'comments'),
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
    """Locate the header row and map spreadsheet columns to transfer fields."""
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
        raise ValueError('A source column cannot be mapped to multiple transfer fields')

    body = [(n, c) for n, c in rows if n > header[0] and any(x[0].strip() or x[1] for x in c)]
    if body:
        _, last = body[-1]
        if last and (last[0][0] or '').strip().upper() == 'TOTAL' and not last[0][1]:
            body.pop()
    if len(body) > MAX_ROWS:
        raise ValueError(f'At most {MAX_ROWS} data rows are supported')
    return columns, mapping, body


def _parse_int(value, label, *, allow_zero=False):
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


def _build_transfer_workbook(records, branches, default_branch_label='', include_items=True):
    """Build an editable XLSX workbook for warehouse-to-branch transfers."""
    output = io.BytesIO()
    book = xlsxwriter.Workbook(output, {'in_memory': True})
    sheet = book.add_worksheet('Warehouse Transfer')
    text_fmt = book.add_format({'num_format': '@'})
    header_fmt = book.add_format({'bold': True, 'bg_color': '#e8f4fd', 'border': 1})
    transfer_header_fmt = book.add_format({'bold': True, 'bg_color': '#d1e7dd', 'border': 1})

    active_branch_labels = [
        f'{b.code} ({b.name})' if b.code and b.name and b.code != b.name else (b.code or b.name or str(b.id))
        for b in branches if b.is_active
    ]
    branch_hint = ', '.join(active_branch_labels[:12])
    if len(active_branch_labels) > 12:
        branch_hint += f', ... ({len(active_branch_labels)} total)'

    if include_items:
        headers = [
            'Warehouse ID', 'Product ID', 'Catalog Branch', 'Product Name',
            'Barcode', 'SKU', 'Product Code', 'Batch Number',
            'Available Qty', 'Transfer Qty', 'Target Branch', 'Notes',
        ]
        for col_idx, name in enumerate(headers):
            fmt = transfer_header_fmt if name in ('Transfer Qty', 'Target Branch', 'Notes') else header_fmt
            sheet.write(0, col_idx, name, fmt)
        sheet.freeze_panes(1, 0)
        sheet.set_column(0, 1, 13, text_fmt)   # Warehouse ID, Product ID
        sheet.set_column(2, 2, 18)             # Catalog Branch
        sheet.set_column(3, 3, 30)             # Product Name
        sheet.set_column(4, 7, 18, text_fmt)   # Barcode, SKU, Product Code, Batch Number
        sheet.set_column(8, 9, 14)             # Available Qty, Transfer Qty
        sheet.set_column(10, 10, 20)           # Target Branch
        sheet.set_column(11, 11, 28)           # Notes

        sheet.write_comment('A1', 'Identifies the product and its Batch Number from the warehouse list. Clear Warehouse ID and Batch Number to transfer FIFO across all batches of this product.')
        sheet.write_comment('I1', 'Reference warehouse stock at download time (ignored on import).')
        sheet.write_comment('J1', 'Enter the whole number of units to transfer. Leave blank or 0 to skip this row.')
        sheet.write_comment('K1', f'Branch code or name to receive stock (or leave blank to use the default Target Branch selected in the modal). Active branches: {branch_hint or "None"}')
        sheet.write_comment('L1', 'Optional per-row transfer note (defaults to modal Notes if blank).')

        for row_idx, rec in enumerate(records, start=1):
            wid = rec.get('id')
            pid = rec.get('product_id')
            sheet.write_string(row_idx, 0, str(wid) if wid is not None else '', text_fmt)
            sheet.write_string(row_idx, 1, str(pid) if pid is not None else '', text_fmt)
            sheet.write_string(row_idx, 2, str(rec.get('branch_code') or rec.get('product_branch') or ''))
            sheet.write_string(row_idx, 3, str(rec.get('product_name') or ''))
            sheet.write_string(row_idx, 4, str(rec.get('barcode') or ''), text_fmt)
            sheet.write_string(row_idx, 5, str(rec.get('sku') or ''), text_fmt)
            code_val = rec.get('product_code') if rec.get('product_code') is not None else rec.get('product_number')
            sheet.write_string(row_idx, 6, str(code_val or ''), text_fmt)
            sheet.write_string(row_idx, 7, str(rec.get('batch_number') or ''), text_fmt)
            avail = rec.get('quantity')
            if avail is not None:
                sheet.write_number(row_idx, 8, int(avail))
            sheet.write_string(row_idx, 9, '')
            sheet.write_string(row_idx, 10, default_branch_label)
            sheet.write_string(row_idx, 11, '')
    else:
        headers = [
            'Product ID', 'Catalog Branch', 'Product Name', 'Barcode', 'SKU',
            'Product Code', 'Batch Number', 'Transfer Qty', 'Target Branch', 'Notes',
        ]
        for col_idx, name in enumerate(headers):
            fmt = transfer_header_fmt if name in ('Transfer Qty', 'Target Branch', 'Notes') else header_fmt
            sheet.write(0, col_idx, name, fmt)
        sheet.freeze_panes(1, 0)
        sheet.set_column(0, 0, 13, text_fmt)   # Product ID
        sheet.set_column(1, 1, 18)             # Catalog Branch
        sheet.set_column(2, 2, 30)             # Product Name
        sheet.set_column(3, 6, 18, text_fmt)   # Barcode, SKU, Product Code, Batch Number
        sheet.set_column(7, 7, 14)             # Transfer Qty
        sheet.set_column(8, 8, 20)             # Target Branch
        sheet.set_column(9, 9, 28)             # Notes

        sheet.write_comment('A1', 'Identify a product by Product ID, Barcode, SKU, Product Code, or Product Name.')
        sheet.write_comment('G1', 'Optional batch number. Leave blank to draw FIFO from oldest available warehouse batches.')
        sheet.write_comment('H1', 'Whole number of units to transfer. Leave blank or 0 to skip.')
        sheet.write_comment('I1', f'Target branch code or name (or leave blank to use modal default). Active branches: {branch_hint or "None"}')
        sheet.write_comment('J1', 'Optional per-row transfer notes.')

    book.close()
    output.seek(0)
    return output


def _plan(columns, mapping, rows, inventory_rows, products, branches,
          default_target_branch_id=None, default_notes='', accounting_active=False):
    inv_by_id = {item.id: item for item in inventory_rows}
    inv_by_product = defaultdict(list)
    for item in sorted(inventory_rows, key=lambda x: (x.received_date or datetime.min, x.id)):
        if item.quantity and item.quantity > 0:
            inv_by_product[item.product_id].append(item)

    remaining_qty = {item.id: int(item.quantity or 0) for item in inventory_rows}

    prod_by_id = {p.id: p for p in products}
    branch_by_id = {b.id: b for b in branches}
    active_branch_by_id = {b.id: b for b in branches if b.is_active}
    active_branch_by_label = {}
    all_branch_by_label = {}
    for b in branches:
        for label in (b.code, b.name):
            if label:
                all_branch_by_label[_norm(label)] = b
                if b.is_active:
                    active_branch_by_label[_norm(label)] = b

    prods_by_barcode = defaultdict(list)
    prods_by_sku = defaultdict(list)
    prods_by_code = defaultdict(list)
    prods_by_name = defaultdict(list)
    # Destination lookup tables per branch_id (mirrors api_warehouse_transfer identity rules).
    dest_by_catalog = {}
    dest_by_barcode = {}
    dest_by_sku = {}
    dest_by_pn = {}
    for p in products:
        if p.barcode:
            prods_by_barcode[p.barcode.strip()].append(p)
            dest_by_barcode[(p.branch_id, p.barcode)] = p
        if p.sku:
            prods_by_sku[p.sku.strip().casefold()].append(p)
            dest_by_sku[(p.branch_id, p.sku.strip().casefold())] = p
        if getattr(p, 'product_number', None):
            prods_by_code[p.product_number.strip().casefold()].append(p)
            dest_by_pn[(p.branch_id, p.product_number.strip().casefold())] = p
        if p.name:
            prods_by_name[_norm(p.name)].append(p)
        if p.catalog_id:
            dest_by_catalog[(p.branch_id, p.catalog_id)] = p

    # Track virtual destination products that will be auto-created by earlier rows in this file.
    planned_dest_by_source = {}
    virtual_seq = -1

    def resolve_product(values, errors):
        pid_text = values.get('product_id', '')
        if pid_text:
            try:
                pid = _parse_int(pid_text, 'Product ID')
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
            branch_obj = all_branch_by_label.get(_norm(branch_text))
            if branch_obj is None:
                errors.append(f'Unknown catalog branch: {branch_text}')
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
            errors.append('Identify a product using Warehouse ID, Product ID, Barcode, SKU, Product Code, or Product Name')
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
            # Prefer a product that actually has active warehouse stock if only one does.
            with_stock = [p for p in candidates if inv_by_product.get(p.id)]
            if len(with_stock) == 1:
                return with_stock[0]
            errors.append(f'Multiple products match {label}; specify Catalog Branch, Product ID, or Warehouse ID')
            return None
        return candidates[0]

    def resolve_target_branch(values, errors):
        raw = values.get('target_branch', '').strip()
        if raw:
            if raw.isdigit():
                branch_obj = active_branch_by_id.get(int(raw))
                if branch_obj is not None:
                    return branch_obj
            branch_obj = active_branch_by_label.get(_norm(raw))
            if branch_obj is not None:
                return branch_obj
            inactive = all_branch_by_label.get(_norm(raw))
            if inactive is not None and not inactive.is_active:
                errors.append(f'Target branch "{raw}" is inactive')
                return None
            errors.append(f'Unknown target branch: "{raw}"')
            return None
        if default_target_branch_id is not None:
            branch_obj = active_branch_by_id.get(default_target_branch_id)
            if branch_obj is not None:
                return branch_obj
            errors.append('Selected default target branch is inactive or not found')
            return None
        errors.append('Target Branch is required (fill in Excel or choose a default Target Branch)')
        return None

    def check_destination_identity(product, target_branch_id):
        """Mirror api_warehouse_transfer catalog reconciliation rules."""
        if (target_branch_id, product.id) in planned_dest_by_source:
            return None, False
        target_product = (
            dest_by_catalog.get((target_branch_id, product.catalog_id))
            if product.catalog_id else None
        )
        if target_product and product.barcode and target_product.barcode != product.barcode:
            return 'Destination catalog barcode differs. Reconcile product barcodes before transferring.', False
        if not target_product and product.barcode:
            target_product = dest_by_barcode.get((target_branch_id, product.barcode))
        if product.sku:
            sku_match = dest_by_sku.get((target_branch_id, product.sku.strip().casefold()))
            if sku_match and (not target_product or sku_match.id != target_product.id):
                return 'Destination SKU belongs to another catalog product. Reconcile SKU before transferring.', False
            if target_product and target_product.sku and product.sku.lower() != target_product.sku.lower():
                return 'Destination catalog SKU differs. Reconcile SKU before transferring.', False
        if getattr(product, 'product_number', None):
            pn_match = dest_by_pn.get((target_branch_id, product.product_number.strip().casefold()))
            if pn_match and (not target_product or pn_match.id != target_product.id):
                return 'Destination product code belongs to another catalog product. Reconcile product code before transferring.', False
            if target_product and target_product.product_number and product.product_number.lower() != target_product.product_number.lower():
                return 'Destination catalog product code differs. Reconcile product code before transferring.', False
        return None, (target_product is None)

    warnings = []
    if 'quantity' not in mapping:
        warnings.append('Map the Transfer Qty column to specify how many units to transfer.')
    unknown = [
        c for c in columns if c and c not in mapping.values()
        and _norm(c) not in ('available qty', 'available quantity', 'warehouse qty', 'warehouse stock', 'current stock', 'catalog stock', 'cost', 'unit cost', 'value')
    ]
    if unknown:
        warnings.append('Unmapped columns ignored: ' + ', '.join(unknown))
    if accounting_active:
        warnings.append(
            'Accounting is active: transfers will move FIFO inventory cost layers '
            'from Shared Warehouse to each target branch and post balanced Interbranch entries.'
        )

    result = []
    plans = []

    for number, cells in rows:
        values, errors = {}, []
        for key, source in mapping.items():
            idx = columns.index(source)
            raw_val, formula, numeric, fmt = cells[idx] if idx < len(cells) else ('', False, False, '')
            val = raw_val.strip()
            if formula:
                errors.append(f'Mapped formulas are not allowed ({source})')
            plain_format = re.sub(r'"[^\"]*"|\\.|\[[^\]]*\]', '', fmt)
            date_format = bool(re.search(r'[ymdhs]', plain_format, re.I))
            if fmt == '!unsupported-cell-type' or (numeric and date_format):
                errors.append(f'Unsupported boolean, error, or date cell in mapped column: {source}')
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

        # Check Transfer Qty first: blank or 0 skips the row cleanly (even if Target Branch is blank).
        qty_str = values.get('quantity', '')
        parsed_qty = None
        if qty_str == '':
            parsed_qty = 0
        else:
            try:
                parsed_qty = _parse_int(qty_str, 'Transfer Qty', allow_zero=True)
            except ValueError as exc:
                errors.append(str(exc))

        specific_inv = None
        wid = None
        if values.get('warehouse_id'):
            try:
                wid = _parse_int(values['warehouse_id'], 'Warehouse ID')
                specific_inv = inv_by_id.get(wid)
                if specific_inv is None and (parsed_qty is None or parsed_qty > 0):
                    errors.append(f'Warehouse ID not found: {wid}')
            except ValueError as exc:
                if parsed_qty is None or parsed_qty > 0:
                    errors.append(str(exc))

        product = None
        if specific_inv is not None:
            product = prod_by_id.get(specific_inv.product_id)
            if product is None and (parsed_qty is None or parsed_qty > 0):
                errors.append(f'Product for Warehouse ID {wid} not found')
            if values.get('product_id') and (parsed_qty is None or parsed_qty > 0):
                try:
                    supplied_pid = _parse_int(values['product_id'], 'Product ID')
                    if supplied_pid != specific_inv.product_id:
                        errors.append('Product ID does not match the referenced Warehouse ID')
                except ValueError as exc:
                    errors.append(str(exc))
        elif parsed_qty is None or parsed_qty > 0:
            product = resolve_product(values, errors)
        else:
            # For skipped rows, still try best-effort display info without raising errors.
            if values.get('product_id') and values['product_id'].isdigit():
                product = prod_by_id.get(int(values['product_id']))

        batch_number = values.get('batch_number', '')
        if len(batch_number) > 50:
            errors.append('Batch Number exceeds maximum length (50)')
        if specific_inv is not None and batch_number and (specific_inv.batch_number or '') != batch_number:
            if parsed_qty is None or parsed_qty > 0:
                errors.append(f'Batch Number "{batch_number}" does not match Warehouse ID #{specific_inv.id}')

        row_notes = (values.get('notes') or default_notes or '').strip()
        if len(row_notes) > 200:
            errors.append('Notes exceed maximum length (200)')

        if not errors and parsed_qty == 0:
            result.append({
                'row': number,
                'warehouse_id': specific_inv.id if specific_inv else wid,
                'product_id': product.id if product else None,
                'product_name': product.name if product else values.get('product_name', ''),
                'barcode': (product.barcode or '') if product else values.get('barcode', ''),
                'sku': (product.sku or '') if product else values.get('sku', ''),
                'product_code': (getattr(product, 'product_number', None) or '') if product else values.get('product_code', ''),
                'batch_number': batch_number or (specific_inv.batch_number or '' if specific_inv else ''),
                'quantity': 0,
                'target_branch_id': None,
                'target_branch_name': '',
                'action': 'skip',
                'message': 'No transfer quantity',
            })
            continue

        target_branch = resolve_target_branch(values, errors)

        effective_batch = (
            (specific_inv.batch_number or None) if specific_inv is not None
            else (batch_number or None)
        )

        # Simulate warehouse stock consumption and check destination catalog identity.
        will_create_dest = False
        available_before = 0
        if not errors and product is not None and target_branch is not None and parsed_qty and parsed_qty > 0:
            ident_error, will_create_dest = check_destination_identity(product, target_branch.id)
            if ident_error:
                errors.append(ident_error)
            else:
                # Mirror api_warehouse_transfer & accounting.post_transfer:
                # always consume FIFO across (product_id, effective_batch) so
                # WarehouseInventory and accounting FIFO layers never diverge.
                if effective_batch:
                    pool = [
                        item for item in inv_by_product.get(product.id, [])
                        if item.batch_number == effective_batch and remaining_qty.get(item.id, 0) > 0
                    ]
                else:
                    pool = [
                        item for item in inv_by_product.get(product.id, [])
                        if remaining_qty.get(item.id, 0) > 0
                    ]
                available_before = sum(remaining_qty.get(item.id, 0) for item in pool)
                if available_before < parsed_qty:
                    scope_label = f'batch "{effective_batch}"' if effective_batch else 'warehouse'
                    errors.append(f'Insufficient {scope_label} stock (available remaining: {available_before}, requested: {parsed_qty})')
                else:
                    # Simulate FIFO deduction so subsequent rows see updated remaining stock.
                    to_take = parsed_qty
                    touched = 0
                    allocations = []
                    for item in pool:
                        if to_take <= 0:
                            break
                        avail = remaining_qty[item.id]
                        if avail <= 0:
                            continue
                        touched += 1
                        if touched > MAX_BATCHES_PER_LINE:
                            errors.append(f'Transfer spans more than {MAX_BATCHES_PER_LINE} batches. Split into smaller rows.')
                            break
                        take = min(avail, to_take)
                        allocations.append((item.id, take))
                        to_take -= take
                    if not errors:
                        for inv_id, take in allocations:
                            remaining_qty[inv_id] -= take
                        if will_create_dest:
                            planned_dest_by_source[(target_branch.id, product.id)] = True
                            # Register virtual destination product so conflicting products in later rows are caught.
                            virtual = type('_VirtualProduct', (), {
                                'id': virtual_seq,
                                'catalog_id': product.catalog_id,
                                'barcode': product.barcode,
                                'sku': product.sku,
                                'product_number': getattr(product, 'product_number', None),
                            })()
                            virtual_seq -= 1
                            if product.catalog_id:
                                dest_by_catalog[(target_branch.id, product.catalog_id)] = virtual
                            if product.barcode:
                                dest_by_barcode[(target_branch.id, product.barcode)] = virtual
                            if product.sku:
                                dest_by_sku[(target_branch.id, product.sku.strip().casefold())] = virtual
                            if getattr(product, 'product_number', None):
                                dest_by_pn[(target_branch.id, product.product_number.strip().casefold())] = virtual

        row = {
            'row': number,
            'warehouse_id': specific_inv.id if specific_inv else wid,
            'product_id': product.id if product else None,
            'product_name': product.name if product else values.get('product_name', ''),
            'barcode': (product.barcode or '') if product else values.get('barcode', ''),
            'sku': (product.sku or '') if product else values.get('sku', ''),
            'product_code': (getattr(product, 'product_number', None) or '') if product else values.get('product_code', ''),
            'batch_number': effective_batch or '',
            'quantity': parsed_qty if parsed_qty is not None else 0,
            'available_before': available_before if not errors else None,
            'target_branch_id': target_branch.id if target_branch else None,
            'target_branch_name': target_branch.name if target_branch else values.get('target_branch', ''),
            'will_create_product': will_create_dest,
            'action': 'error' if errors else 'transfer',
            'message': '; '.join(dict.fromkeys(errors)) if errors else (
                f'Transfer {parsed_qty:,} unit(s) → {target_branch.name}'
                + (' (auto-creates product in branch)' if will_create_dest else '')
                + (f' · {row_notes}' if row_notes else '')
            ),
        }
        result.append(row)
        if not errors:
            plans.append({
                'row': number,
                'product': product,
                'batch_number': effective_batch,
                'quantity': parsed_qty,
                'target_branch': target_branch,
                'notes': row_notes or None,
            })

    target_branches_used = {p['target_branch'].id for p in plans}
    summary = {
        'transfer': sum(r['action'] == 'transfer' for r in result),
        'skip': sum(r['action'] == 'skip' for r in result),
        'error': sum(r['action'] == 'error' for r in result),
        'total_units': sum(p['quantity'] for p in plans),
        'branch_count': len(target_branches_used),
        'new_branch_products': sum(1 for r in result if r['action'] == 'transfer' and r.get('will_create_product')),
    }
    return {'rows': result, 'summary': summary}, list(dict.fromkeys(warnings)), plans


def register_warehouse_transfer_import(app, db, models):
    """Register manager-authorized warehouse transfer Excel export & import routes."""
    Product = models['Product']
    Category = models['Category']
    Branch = models['Branch']
    User = models['User']
    WarehouseInventory = models['WarehouseInventory']
    WarehouseTransfer = models['WarehouseTransfer']
    TransferRequest = models['TransferRequest']
    snapshot_warehouse_transfer = models['snapshot_warehouse_transfer']
    audit_local_datetime = models['audit_local_datetime']
    ORDER_LINE_LIMIT = models.get('ORDER_LINE_LIMIT', MAX_BATCHES_PER_LINE)

    signer = URLSafeTimedSerializer(app.config['SECRET_KEY'], salt='warehouse-transfer-import-v1')

    def authorized(handler):
        @wraps(handler)
        def wrapped(*args, **kwargs):
            if not session.get('user_id'):
                return jsonify(success=False, message='Sign in required'), 401
            if session.get('role') not in ('manager', 'boss'):
                return jsonify(success=False, message='Manager access required'), 403
            user = db.session.get(User, session['user_id'])
            if not user or user.role not in ('manager', 'boss'):
                return jsonify(success=False, message='Active manager access required'), 403
            return handler(*args, **kwargs)
        return wrapped

    def load_state():
        inventory_rows = WarehouseInventory.query.order_by(WarehouseInventory.id.asc()).all()
        products = Product.query.order_by(Product.id.asc()).all()
        branches = Branch.query.order_by(Branch.id.asc()).all()
        accounting = getattr(db, 'accounting', None)
        accounting_active = bool(accounting is not None and accounting.config())
        state_payload = [
            [(i.id, i.product_id, int(i.quantity or 0), i.batch_number or '') for i in inventory_rows if i.quantity and i.quantity > 0],
            [(p.id, p.branch_id, p.catalog_id or '', p.barcode or '', p.sku or '', getattr(p, 'product_number', None) or '') for p in products],
            [(b.id, b.code or '', b.name or '', bool(b.is_active)) for b in branches],
            {'accounting_active': accounting_active},
        ]
        state_hash = hashlib.sha256(json.dumps(state_payload, sort_keys=True).encode()).hexdigest()
        return inventory_rows, products, branches, accounting_active, state_hash

    @app.get('/api/warehouse/transfer/import/template')
    @authorized
    def warehouse_transfer_import_template():
        include_items = str(request.args.get('include_items') or '').strip().lower() in ('1', 'true', 'yes')
        branches = Branch.query.order_by(Branch.id.asc()).all()
        branch_by_id = {b.id: b for b in branches}

        default_branch_label = ''
        raw_target = (request.args.get('target_branch_id') or '').strip()
        if raw_target:
            if not raw_target.isdigit():
                return jsonify(success=False, message='Invalid target branch ID'), 400
            target_b = branch_by_id.get(int(raw_target))
            if not target_b or not target_b.is_active:
                return jsonify(success=False, message='Selected target branch is inactive or not found'), 404
            default_branch_label = target_b.code or target_b.name or ''

        if not include_items:
            output = _build_transfer_workbook([], branches, default_branch_label=default_branch_label, include_items=False)
            return send_file(
                output,
                as_attachment=True,
                download_name='warehouse_transfer_template.xlsx',
                mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            )

        search = (request.args.get('q') or request.args.get('search') or '').strip()
        low_stock = str(request.args.get('low_stock') or '').strip().lower() in ('1', 'true', 'yes')

        query = WarehouseInventory.query.join(Product, WarehouseInventory.product_id == Product.id)
        query = query.filter(WarehouseInventory.quantity > 0)
        if low_stock:
            query = query.filter(WarehouseInventory.quantity <= 5)
        if search:
            prefix = search.replace('!', '!!').replace('%', '!%').replace('_', '!_') + '%'
            query = query.filter(db.or_(
                Product.name.ilike(prefix, escape='!'),
                Product.barcode.ilike(prefix, escape='!'),
                Product.sku.ilike(prefix, escape='!'),
                Product.product_number.ilike(prefix, escape='!'),
            ))
        items = query.order_by(Product.name.asc(), WarehouseInventory.received_date.asc(), WarehouseInventory.id.asc()).all()
        if len(items) > MAX_ROWS:
            return jsonify(
                success=False,
                message=f'Warehouse has {len(items):,} active rows, exceeding the {MAX_ROWS:,}-row Excel limit. Narrow the search filter before exporting.',
            ), 400

        records = []
        for item in items:
            prod = item.product
            br = branch_by_id.get(prod.branch_id) if prod else None
            records.append({
                'id': item.id,
                'product_id': item.product_id,
                'branch_code': br.code if br else '',
                'product_branch': br.name if br else '',
                'product_name': prod.name if prod else 'Unknown',
                'barcode': prod.barcode if prod else '',
                'sku': prod.sku if prod else '',
                'product_code': getattr(prod, 'product_number', None) if prod else '',
                'batch_number': item.batch_number or '',
                'quantity': int(item.quantity or 0),
            })

        output = _build_transfer_workbook(
            records, branches, default_branch_label=default_branch_label, include_items=True,
        )
        today = audit_local_datetime(datetime.utcnow()).strftime('%Y-%m-%d')
        return send_file(
            output,
            as_attachment=True,
            download_name=f'warehouse_transfer_stock_{today}.xlsx',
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
            supplied = _normalize_supplied_mapping(json.loads(request.form.get('mapping') or '{}'))
            raw_default_branch = (request.form.get('target_branch_id') or '').strip()
            default_target_branch_id = None
            if raw_default_branch:
                default_target_branch_id = _parse_int(raw_default_branch, 'Default Target Branch')
            default_notes = (request.form.get('notes') or '').strip()
            if len(default_notes) > 200:
                raise ValueError('Default notes must be at most 200 characters')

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

            inventory_rows, products, branches, accounting_active, state_hash = load_state()
            context = {
                'user': session['user_id'],
                'role': session['role'],
                'file': hashlib.sha256(data).hexdigest(),
                'mapping': mapping,
                'target_branch_id': default_target_branch_id,
                'notes': default_notes,
                'state': state_hash,
            }
            if commit and signed != context:
                db.session.rollback()
                return jsonify(success=False, message='Warehouse stock or catalog changed since preview. Preview again.'), 409

            preview, warnings, plans = _plan(
                columns, mapping, rows, inventory_rows, products, branches,
                default_target_branch_id=default_target_branch_id,
                default_notes=default_notes,
                accounting_active=accounting_active,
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
                    message='Resolve every preview error before transferring.',
                    columns=columns,
                    mapping=mapping,
                    preview=preview,
                    warnings=warnings,
                ), 400
            if not plans:
                db.session.rollback()
                return jsonify(success=False, message='No rows have a transfer quantity to execute.'), 400

            batch_run_hex = uuid.uuid4().hex[:8]
            branch_batch_ids = {}
            branch_batch_stats = {}

            for seq, plan in enumerate(plans):
                product = db.session.get(Product, plan['product'].id)
                target_branch = plan['target_branch']
                target_branch_id = target_branch.id
                quantity = plan['quantity']
                batch_number = plan['batch_number']
                notes = plan['notes']

                transfer_batch_id = branch_batch_ids.get(target_branch_id)
                if not transfer_batch_id:
                    transfer_batch_id = f'wtx-{batch_run_hex}-b{target_branch_id}'
                    branch_batch_ids[target_branch_id] = transfer_batch_id

                # 1. Deduct warehouse inventory in FIFO order matching api_warehouse_transfer
                # and accounting.post_transfer (scoped by batch_number when specified).
                warehouse_query = WarehouseInventory.query.filter_by(product_id=product.id)
                if batch_number:
                    warehouse_query = warehouse_query.filter_by(batch_number=batch_number)
                warehouse_query = warehouse_query.filter(WarehouseInventory.quantity > 0)
                remaining = quantity
                processed = 0
                while remaining:
                    items = warehouse_query.order_by(WarehouseInventory.received_date, WarehouseInventory.id).limit(100).all()
                    if not items:
                        raise RuntimeError('Warehouse stock changed during transfer')
                    for item in items:
                        if not remaining:
                            break
                        processed += 1
                        if processed > ORDER_LINE_LIMIT:
                            raise ValueError(f'Transfer spans more than {ORDER_LINE_LIMIT} batches. Transfer a smaller quantity.')
                        take = min(item.quantity, remaining)
                        with db.accounting.stock_mutation():
                            changed = WarehouseInventory.query.filter(
                                WarehouseInventory.id == item.id,
                                WarehouseInventory.quantity >= take,
                            ).update({WarehouseInventory.quantity: WarehouseInventory.quantity - take}, synchronize_session=False)
                        if changed != 1:
                            raise RuntimeError('Warehouse stock changed during transfer')
                        remaining -= take
                    for item in items:
                        db.session.expire(item)

                # 2. Resolve or auto-create destination branch product (exact parity with api_warehouse_transfer).
                target_product = (
                    Product.query.filter_by(branch_id=target_branch_id, catalog_id=product.catalog_id).first()
                    if product.catalog_id else None
                )
                if not target_product and product.barcode:
                    target_product = Product.query.filter_by(branch_id=target_branch_id, barcode=product.barcode).first()
                if not target_product:
                    source_category = product.category_ref
                    category_name = source_category.name if source_category else product.category
                    category = None
                    if category_name:
                        category = Category.query.filter(
                            Category.branch_id == target_branch_id,
                            func.lower(Category.name) == category_name.lower(),
                        ).first()
                        if not category:
                            category = Category(
                                name=category_name,
                                branch_id=target_branch_id,
                                description=source_category.description if source_category else None,
                                color=source_category.color if source_category else '#6c757d',
                                is_active=True,
                                sort_order=source_category.sort_order if source_category else 0,
                            )
                            db.session.add(category)
                            db.session.flush()
                    if not product.catalog_id:
                        product.catalog_id = uuid.uuid4().hex
                    target_product = Product(
                        catalog_id=product.catalog_id,
                        barcode=product.barcode,
                        sku=product.sku,
                        product_number=product.product_number,
                        name=product.name,
                        price=product.price,
                        cost=product.cost,
                        stock=0,
                        category=category.name if category else None,
                        category_id=category.id if category else None,
                        unit_id=product.unit_id,
                        tax_rate=product.tax_rate,
                        photo_filename=product.photo_filename,
                        reorder_point=product.reorder_point,
                        reorder_quantity=product.reorder_quantity,
                        reorder_enabled=product.reorder_enabled,
                        branch_id=target_branch_id,
                    )
                    db.session.add(target_product)
                    db.session.flush()

                db.session.flush()
                Product.query.filter_by(id=target_product.id).update(
                    {Product.stock: func.coalesce(Product.stock, 0) + quantity},
                    synchronize_session=False,
                )
                db.session.refresh(target_product)

                key = f'excel-wtx:{batch_run_hex}:{seq}'
                fingerprint = hashlib.sha256(json.dumps(
                    [product.id, quantity, target_branch_id, batch_number, notes, session.get('user_id'), transfer_batch_id],
                    separators=(',', ':'),
                ).encode()).hexdigest()

                transfer = WarehouseTransfer(
                    product_id=product.id,
                    quantity=quantity,
                    from_warehouse=True,
                    batch_number=batch_number,
                    transfer_batch_id=transfer_batch_id,
                    performed_by=session.get('user_id'),
                    branch_id=target_branch_id,
                    notes=notes or f'Transferred from warehouse to {target_branch.name} (Excel)',
                    idempotency_key=key,
                    request_fingerprint=fingerprint,
                    target_product_id=target_product.id,
                    resulting_stock=target_product.stock,
                )
                db.session.add(transfer)
                snapshot_warehouse_transfer(transfer)
                db.session.flush()
                db.session.add(TransferRequest(
                    key=key,
                    fingerprint=fingerprint,
                    target_product_id=target_product.id,
                    resulting_stock=target_product.stock,
                    transfer_id=transfer.id,
                ))
                db.accounting.post_transfer(transfer)

                stat = branch_batch_stats.setdefault(target_branch_id, {
                    'branch_id': target_branch_id,
                    'branch_name': target_branch.name,
                    'transfer_batch_id': transfer_batch_id,
                    'items_count': 0,
                    'total_units': 0,
                    'first_transfer_id': transfer.id,
                    'print_url': url_for('print_warehouse_transfer', transfer_id=transfer.id),
                })
                stat['items_count'] += 1
                stat['total_units'] += quantity

            db.session.commit()
            batches = list(branch_batch_stats.values())
            return jsonify(
                success=True,
                summary=preview['summary'],
                warnings=warnings,
                transfers_count=len(plans),
                total_units=preview['summary']['total_units'],
                batches=batches,
                message=f'Transferred {preview["summary"]["total_units"]:,} units across {len(plans)} line(s) to {len(batches)} branch(es).',
            )
        except (ValueError, json.JSONDecodeError) as error:
            db.session.rollback()
            return jsonify(success=False, message=str(error)), 400
        except (IntegrityError, OperationalError, RuntimeError):
            db.session.rollback()
            return jsonify(success=False, message='Warehouse stock changed or is busy. Preview again.'), 409
        except Exception as error:
            db.session.rollback()
            if error.__class__.__name__ == 'AccountingError':
                return jsonify(success=False, message=getattr(error, 'message', str(error))), getattr(error, 'status', 409)
            raise

    @app.post('/api/warehouse/transfer/import/preview')
    @authorized
    def preview_warehouse_transfer_import():
        return handle(commit=False)

    @app.post('/api/warehouse/transfer/import/commit')
    @authorized
    def commit_warehouse_transfer_import():
        return handle(commit=True)
