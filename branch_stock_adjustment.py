"""Branch physical stock count & adjustment via Excel/CSV with version control.

Keeps regular Product Catalog Excel imports 100% stock-safe while giving managers
a dedicated workflow to reconcile on-ground branch stock counts in bulk:
- Download current branch stock as an editable .xlsx (or a blank template).
- Enter exact `Counted Stock` or a signed `Qty Adjustment` (+/-) and `Reason`.
- Preview every variance with signed state-hash token before atomic commit.
- When double-entry accounting is enabled, uses `db.accounting.adjust_inventory`
  so FIFO layers and INVENTORY / INVENTORY_ADJUSTMENT accounts stay balanced.
- Saves every committed adjustment or rollback as a `BranchStockCommit` with
  diff inspection, past-version Excel export, and safe Undo / Restore.
"""
from collections import defaultdict
from datetime import datetime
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
    _norm,
    _pack_json,
    _unpack_json,
    _xlsx,
)


MAX_UPLOAD = 15 * 1024 * 1024
MAX_ROWS = 2000
COMMIT_RETENTION = 10
MIN_GUARANTEED_COMMITS = 3

ALIASES = {
    'product_id': ('product id', 'product_id', 'id'),
    'product_name': ('product name', 'product', 'name', 'item name', 'item description'),
    'barcode': ('barcode', 'barcode no', 'barcode no.', '2nd description', 'ean', 'upc'),
    'sku': ('sku',),
    'product_code': (
        'product code', 'product_code', 'prod code', 'prod. code', 'item code',
        'product number', 'product no', 'product no.', 'product_number', 'code',
    ),
    'counted_stock': ('counted stock', 'counted qty', 'physical stock', 'physical count', 'new stock', 'target stock', 'counted'),
    'qty_delta': ('qty adjustment', 'quantity adjustment', 'stock adjustment', 'qty delta', 'adjustment', 'delta', 'variance'),
    'unit_cost': ('unit cost', 'unit_cost', 'cost', 'cost price'),
    'reason': ('reason', 'notes', 'note', 'remarks'),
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
        if canonical not in normalized or value:
            normalized[canonical] = value
    return normalized


def _table(rows, supplied):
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
        raise ValueError('A source column cannot be mapped to multiple stock adjustment fields')

    body = [(n, c) for n, c in rows if n > header[0] and any(x[0].strip() or x[1] for x in c)]
    if body:
        _, last = body[-1]
        if last and (last[0][0] or '').strip().upper() == 'TOTAL' and not last[0][1]:
            body.pop()
    if len(body) > MAX_ROWS:
        raise ValueError(f'At most {MAX_ROWS} data rows are supported')
    return columns, mapping, body


def _parse_int(value, label, *, signed=False):
    try:
        cleaned = str(value).strip().replace(',', '')
        dec = Decimal(cleaned)
        if not dec.is_finite() or dec != dec.to_integral_value() or abs(dec) > Decimal('2147483647'):
            raise ValueError()
        if not signed and dec < 0:
            raise ValueError()
        return int(dec)
    except (InvalidOperation, ValueError, OverflowError):
        kind = 'whole number (e.g. +10 or -5)' if signed else 'non-negative whole number'
        raise ValueError(f'{label} must be a {kind}') from None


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


def _build_adjustment_workbook(records, branch_name=''):
    output = io.BytesIO()
    book = xlsxwriter.Workbook(output, {'in_memory': True})
    sheet = book.add_worksheet('Branch Stock')
    text_fmt = book.add_format({'num_format': '@'})
    header_fmt = book.add_format({'bold': True, 'bg_color': '#fff3cd', 'border': 1})
    headers = [
        'Product ID', 'Product Name', 'Barcode', 'SKU', 'Product Code',
        'Current Stock', 'Counted Stock', 'Qty Adjustment', 'Unit Cost', 'Reason',
    ]
    sheet.write_row(0, 0, headers, header_fmt)
    sheet.freeze_panes(1, 0)

    sheet.set_column(0, 0, 12, text_fmt)   # Product ID
    sheet.set_column(1, 1, 30)             # Product Name
    sheet.set_column(2, 4, 18, text_fmt)   # Barcode, SKU, Product Code
    sheet.set_column(5, 8, 15)             # Current Stock, Counted Stock, Qty Adjustment, Unit Cost
    sheet.set_column(9, 9, 30)             # Reason

    sheet.write_comment('F1', f'Reference system stock in {branch_name or "this branch"} at download time (ignored on import).')
    sheet.write_comment('G1', 'Enter the exact physical counted stock on-ground, OR leave blank and use Qty Adjustment.')
    sheet.write_comment('H1', 'Optional signed change, e.g. -3 for damaged/missing or +5 for found stock.')
    sheet.write_comment('I1', 'Optional unit cost for positive stock increases when Accounting is enabled (defaults to catalog cost).')
    sheet.write_comment('J1', 'Optional per-row adjustment reason (e.g. Damaged, Physical count variance).')

    for row_idx, rec in enumerate(records, start=1):
        pid = rec.get('id')
        sheet.write_string(row_idx, 0, str(pid) if pid is not None else '', text_fmt)
        sheet.write_string(row_idx, 1, str(rec.get('name') or ''))
        sheet.write_string(row_idx, 2, str(rec.get('barcode') or ''), text_fmt)
        sheet.write_string(row_idx, 3, str(rec.get('sku') or ''), text_fmt)
        code_val = rec.get('product_code') if rec.get('product_code') is not None else rec.get('product_number')
        sheet.write_string(row_idx, 4, str(code_val or ''), text_fmt)
        stock = rec.get('stock')
        if stock is not None:
            sheet.write_number(row_idx, 5, int(stock))
        sheet.write_string(row_idx, 6, '')
        sheet.write_string(row_idx, 7, '')
        cost = _clean_number(rec.get('cost'))
        if cost is not None:
            sheet.write_number(row_idx, 8, cost)
        sheet.write_string(row_idx, 9, '')

    book.close()
    output.seek(0)
    return output


def _plan(columns, mapping, rows, products, default_reason='', accounting_active=False):
    prod_by_id = {p.id: p for p in products}
    by_barcode = {p.barcode.strip(): p for p in products if p.barcode}
    by_sku = defaultdict(list)
    by_code = defaultdict(list)
    by_name = defaultdict(list)
    for p in products:
        if p.sku:
            by_sku[p.sku.strip().casefold()].append(p)
        if getattr(p, 'product_number', None):
            by_code[p.product_number.strip().casefold()].append(p)
        if p.name:
            by_name[_norm(p.name)].append(p)

    warnings = []
    if 'counted_stock' not in mapping and 'qty_delta' not in mapping:
        warnings.append('Map either Counted Stock or Qty Adjustment to apply branch stock changes.')
    if accounting_active:
        warnings.append(
            'Accounting is active: stock increases add FIFO layers (using Unit Cost or catalog cost) '
            'and decreases consume FIFO layers with balanced Inventory Adjustment journal entries.'
        )

    result = []
    plans = []
    seen_product_ids = defaultdict(list)

    for number, cells in rows:
        values, errors = {}, []
        for key, source in mapping.items():
            idx = columns.index(source)
            raw_val, formula, numeric, fmt = cells[idx] if idx < len(cells) else ('', False, False, '')
            val = raw_val.strip()
            if formula:
                errors.append(f'Mapped formulas are not allowed ({source})')
            if fmt == '!unsupported-cell-type':
                errors.append(f'Unsupported cell value in mapped column: {source}')
            if key in ('barcode', 'sku', 'product_code') and val and numeric:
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

        product = None
        if values.get('product_id'):
            try:
                pid = _parse_int(values['product_id'], 'Product ID')
                product = prod_by_id.get(pid)
                if product is None:
                    errors.append(f'Product ID {pid} not found in this branch')
            except ValueError as exc:
                errors.append(str(exc))
        else:
            lookups = []
            if values.get('barcode'):
                hit = by_barcode.get(values['barcode'])
                lookups.append(('barcode', values['barcode'], [hit] if hit is not None else []))
            if values.get('sku'):
                lookups.append(('SKU', values['sku'], by_sku.get(values['sku'].casefold(), [])))
            if values.get('product_code'):
                lookups.append(('product code', values['product_code'], by_code.get(values['product_code'].casefold(), [])))
            if values.get('product_name'):
                lookups.append(('name', values['product_name'], by_name.get(_norm(values['product_name']), [])))
            if not lookups:
                errors.append('Identify a product using Product ID, Barcode, SKU, Product Code, or Product Name')
            else:
                kind, raw_val, hits = lookups[0]
                for cand_kind, cand_val, cand_hits in lookups:
                    if cand_hits:
                        kind, raw_val, hits = cand_kind, cand_val, cand_hits
                        break
                if len(hits) == 1:
                    product = hits[0]
                elif not hits:
                    errors.append(f'No product in this branch matches {kind} "{raw_val}"')
                elif kind == 'name':
                    errors.append(f'Multiple products share name "{raw_val}"; use Product ID or Barcode')
                else:
                    errors.append(f'Ambiguous {kind} "{raw_val}"')

        current_stock = int(product.stock or 0) if product is not None else 0
        counted = None
        delta = None
        if values.get('counted_stock'):
            try:
                counted = _parse_int(values['counted_stock'], 'Counted Stock', signed=False)
            except ValueError as exc:
                errors.append(str(exc))
        if values.get('qty_delta'):
            try:
                delta = _parse_int(values['qty_delta'], 'Qty Adjustment', signed=True)
            except ValueError as exc:
                errors.append(str(exc))

        target_stock = current_stock
        effective_delta = 0
        if counted is not None and delta is not None:
            if current_stock + delta != counted:
                errors.append(f'Counted Stock ({counted}) conflicts with Qty Adjustment ({delta:+d}) from current stock ({current_stock})')
            else:
                target_stock = counted
                effective_delta = delta
        elif counted is not None:
            target_stock = counted
            effective_delta = counted - current_stock
        elif delta is not None:
            computed = current_stock + delta
            if computed < 0:
                errors.append(f'Qty Adjustment ({delta:+d}) would make stock negative (current: {current_stock})')
            else:
                target_stock = computed
                effective_delta = delta

        unit_cost = None
        if values.get('unit_cost'):
            try:
                unit_cost = _parse_cost(values['unit_cost'])
            except ValueError as exc:
                errors.append(str(exc))
        elif product is not None and product.cost is not None:
            unit_cost = _clean_number(product.cost)

        if accounting_active and effective_delta > 0 and unit_cost is None:
            errors.append('Unit Cost is required for positive stock adjustments when Accounting is active')

        row_reason = (values.get('reason') or default_reason or 'Branch on-ground stock adjustment').strip()
        if len(row_reason) < 3:
            row_reason = 'Branch stock adjustment'
        row_reason = row_reason[:300]

        row = {
            'row': number,
            'product_id': product.id if product else None,
            'name': product.name if product else values.get('product_name', ''),
            'barcode': (product.barcode or '') if product else values.get('barcode', ''),
            'sku': (product.sku or '') if product else values.get('sku', ''),
            'product_code': (getattr(product, 'product_number', None) or '') if product else values.get('product_code', ''),
            'before_stock': current_stock if product else None,
            'after_stock': target_stock if product else None,
            'delta': effective_delta,
            'unit_cost': unit_cost,
            'reason': row_reason,
            'action': 'error',
            'message': '',
        }

        if product is not None:
            seen_product_ids[product.id].append(row)

        if errors:
            row['message'] = '; '.join(dict.fromkeys(errors))
        elif effective_delta == 0:
            row['action'] = 'skip'
            row['message'] = 'No stock change'
        else:
            row['action'] = 'increase' if effective_delta > 0 else 'decrease'
            row['message'] = f'{current_stock} → {target_stock} ({effective_delta:+d}) · {row_reason}'
            plans.append((number, product, current_stock, target_stock, effective_delta, unit_cost, row_reason))

        result.append(row)

    repeated = {pid for pid, rlist in seen_product_ids.items() if len(rlist) > 1}
    for pid in repeated:
        for r in seen_product_ids[pid]:
            r['action'] = 'error'
            r['message'] = (r['message'] + '; Repeated product in file').strip('; ')
    plans = [p for p in plans if p[1].id not in repeated]

    summary = {
        'increase': sum(r['action'] == 'increase' for r in result),
        'decrease': sum(r['action'] == 'decrease' for r in result),
        'skip': sum(r['action'] == 'skip' for r in result),
        'error': sum(r['action'] == 'error' for r in result),
        'net_delta': sum(r['delta'] for r in result if r['action'] in ('increase', 'decrease')),
    }
    return {'rows': result, 'summary': summary}, list(dict.fromkeys(warnings)), plans


def register_branch_stock_adjustment(app, db, models):
    """Register manager-authorized branch stock adjustment Excel routes."""
    Product = models['Product']
    Branch = models['Branch']
    User = models['User']
    BranchStockCommit = models['BranchStockCommit']
    record_stock_movement = models.get('record_stock_movement')

    signer = URLSafeTimedSerializer(app.config['SECRET_KEY'], salt='branch-stock-adj-v1')

    def authorized(handler):
        @wraps(handler)
        def wrapped(*args, **kwargs):
            if not session.get('user_id'):
                return jsonify(success=False, message='Sign in required'), 401
            if session.get('role') not in ('manager', 'boss'):
                return jsonify(success=False, message='Manager access required'), 403
            user = db.session.get(User, session['user_id'])
            branch_id = models['get_current_branch_id']()
            branch = db.session.get(Branch, branch_id) if branch_id else None
            if not user or user.role not in ('manager', 'boss') or not branch or not branch.is_active:
                return jsonify(success=False, message='Active manager and branch required'), 403
            return handler(branch, *args, **kwargs)
        return wrapped

    def load_branch_state(branch_id):
        products = Product.query.filter_by(branch_id=branch_id).order_by(Product.id).all()
        accounting = getattr(db, 'accounting', None)
        accounting_active = bool(accounting is not None and accounting.config())
        state_payload = [
            [(p.id, int(p.stock or 0), str(p.cost)) for p in products],
            {'accounting_active': accounting_active, 'branch_id': branch_id},
        ]
        state_hash = hashlib.sha256(json.dumps(state_payload, sort_keys=True).encode()).hexdigest()
        return products, accounting_active, state_hash

    def serialize_commit(row):
        try:
            summary = json.loads(row.summary_json or '{}')
        except (TypeError, ValueError):
            summary = {}
        local_dt = models['audit_local_datetime'](row.created_at)
        return {
            'id': row.id,
            'commit_hash': row.commit_hash,
            'branch_id': row.branch_id,
            'message': row.message,
            'author_username': row.author_username,
            'source_filename': row.source_filename,
            'summary': summary,
            'created_at': row.created_at.isoformat() if row.created_at else None,
            'created_at_local': local_dt.strftime('%Y-%m-%d %H:%M:%S') if local_dt else '',
        }

    @app.get('/api/products/stock-adjustment/template')
    @authorized
    def branch_stock_adjustment_template(branch):
        include_products = str(request.args.get('include_products') or '').strip().lower() in ('1', 'true', 'yes')
        if not include_products:
            output = _build_adjustment_workbook([], branch_name=branch.name)
            return send_file(
                output,
                as_attachment=True,
                download_name='branch_stock_adjustment_template.xlsx',
                mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            )
        products = Product.query.filter_by(branch_id=branch.id).order_by(Product.name.asc(), Product.id.asc()).all()
        if len(products) > MAX_ROWS:
            return jsonify(
                success=False,
                message=f'Branch has {len(products):,} products, exceeding the {MAX_ROWS:,}-row Excel limit. Split into smaller spreadsheets.',
            ), 400
        records = [{
            'id': p.id,
            'name': p.name,
            'barcode': p.barcode,
            'sku': p.sku,
            'product_code': getattr(p, 'product_number', None),
            'stock': int(p.stock or 0),
            'cost': p.cost,
        } for p in products]
        output = _build_adjustment_workbook(records, branch_name=branch.name)
        today = models['audit_local_datetime'](datetime.utcnow()).strftime('%Y-%m-%d')
        slug = re.sub(r'[^A-Za-z0-9_-]+', '_', (branch.code or 'branch')).strip('_') or 'branch'
        return send_file(
            output,
            as_attachment=True,
            download_name=f'branch_stock_count_{slug}_{today}.xlsx',
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

    def handle(branch, commit=False):
        try:
            upload = request.files.get('file')
            if not upload or not upload.filename or not upload.filename.lower().endswith(('.xlsx', '.csv')):
                raise ValueError('Upload an .xlsx workbook or UTF-8 .csv file')
            data = upload.stream.read(MAX_UPLOAD + 1)
            if len(data) > MAX_UPLOAD:
                raise ValueError('Workbook upload must be at most 15 MB')
            supplied = _normalize_supplied_mapping(json.loads(request.form.get('mapping') or '{}'))
            default_reason = (request.form.get('reason') or '').strip()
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

            products, accounting_active, state_hash = load_branch_state(branch.id)
            context = {
                'branch': branch.id,
                'user': session['user_id'],
                'role': session['role'],
                'file': hashlib.sha256(data).hexdigest(),
                'mapping': mapping,
                'reason': default_reason,
                'state': state_hash,
            }
            if commit and signed != context:
                db.session.rollback()
                return jsonify(success=False, message='Branch stock changed since preview. Preview again.'), 409

            preview, warnings, plans = _plan(
                columns, mapping, rows, products,
                default_reason=default_reason,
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
                    message='Resolve every preview error before applying adjustments.',
                    columns=columns,
                    mapping=mapping,
                    preview=preview,
                    warnings=warnings,
                ), 400
            if not plans:
                db.session.rollback()
                return jsonify(success=False, message='No branch stock changes to apply.'), 400

            accounting = getattr(db, 'accounting', None)
            today_iso = models['audit_local_datetime'](datetime.utcnow()).date().isoformat()
            commit_hash = uuid.uuid4().hex[:8]
            while BranchStockCommit.query.filter_by(commit_hash=commit_hash).first() is not None:
                commit_hash = uuid.uuid4().hex[:8]

            diff_items = []
            for seq, (_, product, before_stock, after_stock, delta, unit_cost, row_reason) in enumerate(plans):
                if accounting_active:
                    accounting.adjust_inventory({
                        'key': f'branch-adj:{commit_hash}:{product.id}:{seq}',
                        'location_id': accounting.location(branch.id).id,
                        'product_id': product.id,
                        'quantity': delta,
                        'unit_cost': str(unit_cost if unit_cost is not None else 0),
                        'date': today_iso,
                        'reason': row_reason,
                    })
                else:
                    product.stock = after_stock
                if record_stock_movement is not None and delta:
                    record_stock_movement(
                        product,
                        'in' if delta > 0 else 'out',
                        'branch_stock_import',
                        abs(delta),
                        branch_id=branch.id,
                        voucher=f'ADJ-{commit_hash}',
                        notes=row_reason or f'Excel stock adjustment ({before_stock} -> {after_stock})',
                    )
                diff_items.append({
                    'product_id': product.id,
                    'name': product.name,
                    'barcode': product.barcode or '',
                    'sku': product.sku or '',
                    'product_code': getattr(product, 'product_number', None) or '',
                    'before_stock': before_stock,
                    'after_stock': after_stock,
                    'delta': delta,
                    'reason': row_reason,
                })

            user = db.session.get(User, session['user_id'])
            note = default_reason[:200] if default_reason else (
                f'Branch stock adjustment (+{preview["summary"]["increase"]} up, -{preview["summary"]["decrease"]} down)'
            )
            commit_row = BranchStockCommit(
                commit_hash=commit_hash,
                branch_id=branch.id,
                message=note,
                author_user_id=user.id if user else session.get('user_id'),
                author_username=(user.username if user else session.get('username')) or 'System',
                source_filename=posixpath.basename(upload.filename.replace('\\', '/'))[:200],
                summary_json=json.dumps(preview['summary']),
                diff_blob=_pack_json(diff_items),
                created_at=datetime.utcnow(),
            )
            db.session.add(commit_row)
            db.session.flush()
            stale = (BranchStockCommit.query
                     .filter_by(branch_id=branch.id)
                     .order_by(BranchStockCommit.id.desc())
                     .offset(COMMIT_RETENTION)
                     .all())
            for item in stale:
                db.session.delete(item)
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
            return jsonify(success=False, message='Branch stock changed or is busy. Preview again.'), 409
        except Exception as error:
            db.session.rollback()
            if error.__class__.__name__ == 'AccountingError':
                return jsonify(success=False, message=getattr(error, 'message', str(error))), getattr(error, 'status', 409)
            raise

    @app.post('/api/products/stock-adjustment/preview')
    @authorized
    def preview_branch_stock_adjustment(branch):
        return handle(branch, commit=False)

    @app.post('/api/products/stock-adjustment/commit')
    @authorized
    def commit_branch_stock_adjustment(branch):
        return handle(branch, commit=True)

    @app.get('/api/products/stock-adjustment/commits')
    @authorized
    def list_branch_stock_commits(branch):
        commits = (BranchStockCommit.query
                   .filter_by(branch_id=branch.id)
                   .order_by(BranchStockCommit.id.desc())
                   .limit(COMMIT_RETENTION)
                   .all())
        return jsonify(success=True, commits=[serialize_commit(c) for c in commits])

    @app.get('/api/products/stock-adjustment/commits/<int:commit_id>')
    @authorized
    def get_branch_stock_commit(branch, commit_id):
        row = db.session.get(BranchStockCommit, commit_id)
        if row is None or row.branch_id != branch.id:
            return jsonify(success=False, message='Adjustment commit not found in this branch'), 404
        payload = serialize_commit(row)
        payload['diff'] = _unpack_json(row.diff_blob, default=[]) or []
        return jsonify(success=True, commit=payload)
