"""Bounded catalog-only XLSX import, full-table sync, and mini version control.

No spreadsheet code is executed, relationships are never fetched, and uploads
are never extracted to disk. Stock belongs to the warehouse receiving workflow.
Product pictures pasted into the workbook are imported from the workbook's own
media parts; nothing outside the uploaded file is ever read.
"""
from datetime import datetime
import hashlib
import csv
import io
import json
import os
import posixpath
import re
import uuid
import zlib
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from functools import wraps
from zipfile import ZipFile, BadZipFile, ZIP_STORED, ZIP_DEFLATED
from xml.etree import ElementTree as ET

from flask import jsonify, request, session, send_file
from itsdangerous import URLSafeTimedSerializer, BadData
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError
from werkzeug.datastructures import FileStorage
import xlsxwriter


MAX_UPLOAD = 15 * 1024 * 1024
MAX_EXPANDED = 60 * 1024 * 1024
MAX_MEMBER = 10 * 1024 * 1024
MAX_MEMBERS = 2000
MAX_ROWS = 2000
# Mirrors save_product_image() in app.py: one product photo may not exceed 2 MB.
MAX_PHOTO = 2 * 1024 * 1024
PHOTO_EXTENSIONS = ('png', 'jpg', 'jpeg', 'gif', 'webp')
# Retain up to 10 commits per scope/branch (guarantees at least 3 commits).
CATALOG_COMMIT_RETENTION = 10
MIN_GUARANTEED_COMMITS = 3
NS = {'s': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
REL = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id'
EMBED = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed'
DRAWING = {'xdr': 'http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing',
           'a': 'http://schemas.openxmlformats.org/drawingml/2006/main'}
ALIASES = {
    'product_id': ('product id', 'product_id'),
    'action': ('action', 'import action'),
    'name': ('name', 'product name', 'item name', 'item description', 'product description'),
    'barcode': ('barcode', 'barcode no', 'barcode no.', '2nd description', 'ean', 'upc'),
    'sku': ('sku',),
    'product_code': (
        'product code', 'product_code', 'prod code', 'prod. code', 'item code', 'item_code',
        'product number', 'product no', 'product no.', 'prod no', 'prod no.', 'product_number',
        'product #', 'item number', 'item no', 'item no.', 'part number', 'part no',
        'code', 'item',
    ),
    'price': ('price', 'selling price', 'ref. price', 'ref price', 'unit price', 'retail price'),
    'cost': ('cost', 'cost price', 'ref. cost', 'ref cost', 'unit cost', 'purchase cost'),
    'top_level_category': (
        'top level category (group)', 'top level category', 'top-level category (group)',
        'top-level category', 'top_level_category', 'category group', 'group / parent category',
    ),
    'category': ('category', 'group', 'item group', 'product group'),
    'unit': ('unit', 'uom', 'unit of measure'),
    'tax_rate': ('tax rate', 'tax rate (%)', 'tax %'),
    'photo': ('photo', 'image', 'picture', 'product photo', 'photo file', 'image file'),
}
ACTION_ALIASES = {
    '': '',
    'create': 'create',
    'add': 'create',
    'new': 'create',
    'update': 'update',
    'edit': 'update',
    'delete': 'delete',
    'remove': 'delete',
    'del': 'delete',
    'skip': 'skip',
    'ignore': 'skip',
}
COUNT_UNIT_ALIASES = frozenset({'pcs', 'pc', 'piece', 'pieces', 'ea', 'each', 'unit', 'units'})


def _norm(value):
    return ' '.join(str(value or '').strip().casefold().split())


def _derive_code_prefix(category_name=None):
    """Mirror app.derive_product_code_prefix so bulk auto-codes match UI suggestions."""
    if category_name:
        leaf = str(category_name).split('/')[-1].strip()
        words = re.findall(r'[A-Za-z]+', leaf)
        if len(words) >= 2:
            return ''.join(word[0].upper() for word in words[:3])
        if len(words) == 1:
            word = words[0].upper()
            return word[:2] if len(word) >= 2 else word
    return 'PR'


def _allocate_next_code(category_name, reserved_codes):
    """Allocate the next sequential code like BP000001 and add it to reserved_codes."""
    prefix = _derive_code_prefix(category_name)
    pattern = re.compile(r'^' + re.escape(prefix) + r'(\d+)$', re.IGNORECASE)
    max_seq = 0
    for existing in reserved_codes:
        match = pattern.match(existing)
        if match:
            seq = int(match.group(1))
            if seq > max_seq:
                max_seq = seq
    candidate = f'{prefix}{max_seq + 1:06d}'
    reserved_codes.add(candidate)
    return candidate


def _normalize_supplied_mapping(supplied):
    """Accept legacy 'product_number' mapping key as an alias for 'product_code'."""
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


def _pack_json(payload):
    raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    compressed = zlib.compress(raw, level=9)
    return (b'Z' + compressed) if len(compressed) < len(raw) else (b'J' + raw)


def _unpack_json(blob, default=None):
    if not blob:
        return default
    payload = bytes(blob)
    if payload[:1] == b'Z':
        raw = zlib.decompress(payload[1:])
    elif payload[:1] == b'J':
        raw = payload[1:]
    else:
        raise ValueError('Unknown catalog snapshot encoding')
    return json.loads(raw.decode('utf-8'))


def _clean_number(value):
    if value is None:
        return None
    try:
        dec = Decimal(str(value))
        if not dec.is_finite():
            return None
        return float(dec)
    except (InvalidOperation, ValueError, TypeError):
        return None


def _decimal_equal(left, right):
    if left is None and right is None:
        return True
    if left is None or right is None:
        return False
    try:
        return Decimal(str(left)) == Decimal(str(right))
    except (InvalidOperation, ValueError, TypeError):
        return left == right


def _category_path_map(categories):
    by_id = {cat.id: cat for cat in categories}
    paths = {}
    for cat in categories:
        chain = []
        current = cat
        seen = set()
        while current is not None and current.id not in seen and len(chain) < 64:
            seen.add(current.id)
            chain.append(current.name)
            current = by_id.get(current.parent_id) if current.parent_id else None
        chain.reverse()
        paths[cat.id] = ' / '.join(chain)
    return paths


def _xlsx(data):
    """Return bounded rows of (text, formula, numeric, format) cells, plus the
    pictures anchored in those rows as {(row, column): (media path, byte size)}."""
    try:
        archive = ZipFile(io.BytesIO(data))
        with archive:
            members = archive.infolist()
            if (len(members) > MAX_MEMBERS or len({m.filename for m in members}) != len(members)
                    or sum(m.file_size for m in members) > MAX_EXPANDED
                    or any(m.file_size > MAX_MEMBER or m.flag_bits & 1
                           or m.compress_type not in (ZIP_STORED, ZIP_DEFLATED) for m in members)):
                raise ValueError('Workbook exceeds safe ZIP limits')

            def xml(path):
                raw = archive.read(path)
                if re.search(br'<!\s*(DOCTYPE|ENTITY)', raw, re.I) or b'\x00' in raw:
                    raise ValueError('DTD, entities and non-UTF8 XML are not supported')
                return ET.fromstring(raw)

            def related(path):
                """Resolve the internal relationships of one workbook part."""
                rels = posixpath.join(posixpath.dirname(path), '_rels',
                                      posixpath.basename(path) + '.rels')
                if rels not in names:
                    return {}
                base = posixpath.dirname(path)
                # ZIP member names have no leading slash. Some writers use
                # package-root targets (/xl/...), while others use ../ paths.
                # Resolve both before checking the drawing/media boundaries.
                return {e.get('Id'): posixpath.normpath(
                            e.get('Target', '').lstrip('/') if e.get('Target', '').startswith('/')
                            else posixpath.join(base, e.get('Target', '')))
                        for e in xml(rels) if e.get('TargetMode') != 'External'}

            def pictures(sheet_path):
                """Pictures are anchored to a cell, so the anchor gives the row."""
                found = {}
                for drawing in related(sheet_path).values():
                    if not drawing.startswith('xl/drawings/') or not drawing.endswith('.xml'):
                        continue
                    if drawing not in names:
                        raise ValueError('Unsupported drawing relationship')
                    media = related(drawing)
                    for anchor in xml(drawing):
                        row, column = (anchor.find('xdr:from/xdr:row', DRAWING),
                                       anchor.find('xdr:from/xdr:col', DRAWING))
                        blip = anchor.find('.//a:blip', DRAWING)
                        path = media.get(blip.get(EMBED)) if blip is not None else None
                        if row is None or column is None or not path:
                            continue
                        if not path.startswith('xl/media/') or path not in names:
                            raise ValueError('Unsupported picture relationship')
                        # One picture per cell; a taller picture spans to-cells only.
                        found.setdefault((int(row.text) + 1, int(column.text)),
                                         (path, archive.getinfo(path).file_size))
                return found

            names = set(archive.namelist())
            strings = []
            if 'xl/sharedStrings.xml' in archive.namelist():
                # Only text runs, not phonetic properties/formatting, form values.
                strings = [''.join(t.text or '' for t in si.findall('.//s:t', NS))
                           for si in xml('xl/sharedStrings.xml')]
            formats = []
            if 'xl/styles.xml' in archive.namelist():
                styles = xml('xl/styles.xml')
                custom = {e.get('numFmtId'): e.get('formatCode', '')
                          for e in styles.findall('s:numFmts/s:numFmt', NS)}
                builtins = {9: '0%', 10: '0.00%'}
                builtins.update({i: 'yyyy-mm-dd' for i in (*range(14, 23), *range(27, 37), *range(45, 48), *range(50, 59))})
                formats = [custom.get(e.get('numFmtId'), builtins.get(int(e.get('numFmtId', 0)), ''))
                           for e in styles.findall('s:cellXfs/s:xf', NS)]
            relations = {e.get('Id'): e for e in xml('xl/_rels/workbook.xml.rels')}
            sheets = xml('xl/workbook.xml').findall('s:sheets/s:sheet', NS)
            fallback = None
            for sheet in sheets:
                if sheet.get('state', 'visible') != 'visible':
                    continue
                relation = relations.get(sheet.get(REL))
                if relation is None or relation.get('TargetMode') == 'External':
                    continue
                target = relation.get('Target', '')
                path = posixpath.normpath(target.lstrip('/') if target.startswith('/') else 'xl/' + target)
                if not path.startswith('xl/worksheets/') or not path.endswith('.xml'):
                    raise ValueError('Unsupported worksheet relationship')
                rows = []
                for row in xml(path).findall('s:sheetData/s:row', NS):
                    number = int(row.get('r', len(rows) + 1))
                    if number > MAX_ROWS + 25 or len(rows) >= MAX_ROWS + 25:
                        raise ValueError('At most 2000 data rows and 25 header rows are supported')
                    cells = {}
                    for cell in row.findall('s:c', NS):
                        match = re.fullmatch(r'([A-Z]+)([1-9][0-9]*)', cell.get('r', ''))
                        if not match:
                            raise ValueError('Invalid cell address')
                        column = 0
                        for char in match[1]:
                            column = column * 26 + ord(char) - 64
                        if column > 50:
                            raise ValueError('At most 50 columns are supported')
                        if column in cells:
                            raise ValueError('Duplicate cell address')
                        kind = cell.get('t', 'n')
                        value = cell.findtext('s:v', '', NS)
                        if kind == 's':
                            value = strings[int(value)]
                        elif kind == 'inlineStr':
                            value = ''.join(t.text or '' for t in cell.findall('s:is//s:t', NS))
                        style = int(cell.get('s', 0))
                        fmt = formats[style] if 0 <= style < len(formats) else ''
                        if kind not in ('n', 's', 'inlineStr', 'str'):
                            fmt = '!unsupported-cell-type'
                        cells[column] = (value, cell.find('s:f', NS) is not None, kind == 'n', fmt)
                    if cells:
                        rows.append((number, [cells.get(i, ('', False, False, ''))
                                              for i in range(1, max(cells) + 1)]))
                if any(any(c[0] for c in cells) for _, cells in rows):
                    if fallback is None:
                        fallback = (rows, pictures(path))
                    if any(sum(any(_norm(c[0]) in aliases for c in cells)
                               for aliases in ALIASES.values()) >= 2 for _, cells in rows[:25]):
                        return rows, pictures(path)
            if fallback is not None:
                return fallback
    except (BadZipFile, ET.ParseError, KeyError, IndexError, TypeError, OverflowError, RuntimeError, zlib.error) as error:
        raise ValueError('Invalid or unsupported XLSX workbook') from error
    raise ValueError('Workbook has no visible data worksheet')


def _in_cell_pictures(data):
    """Excel "Place in Cell" photos are stored as rich data, not as anchors."""
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            return 'xl/richData/richValueRel.xml' in archive.namelist()
    except (BadZipFile, OSError):
        return False


def _csv(data):
    try:
        reader = csv.reader(io.StringIO(data.decode('utf-8-sig')), strict=True)
        rows = []
        for index, values in enumerate(reader, 1):
            if index > MAX_ROWS + 25 or len(values) > 50:
                raise ValueError('At most 2000 data rows, 25 header rows and 50 columns are supported')
            # Formula-looking CSV text has no cached formula/result distinction;
            # reject it only when mapped, rather than ever evaluating it.
            rows.append((index, [(v, v.lstrip().startswith('='), False, '') for v in values]))
        if not rows:
            raise ValueError('File is empty')
        return rows
    except (UnicodeDecodeError, csv.Error) as error:
        raise ValueError('CSV must contain valid UTF-8 comma-separated text') from error


def _table(rows, supplied):
    """Find headers in report metadata, or use first nonblank unknown header."""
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
    if 'name' not in mapping and 'name' not in supplied:
        norm_cols = {_norm(c): c for c in columns if c}
        erp_signals = {'2nd description', 'ref. price', 'ref price', 'ref. cost', 'ref cost', 'uom'}
        if 'description' in norm_cols and norm_cols['description'] not in mapping.values() and (
            any(sig in norm_cols for sig in erp_signals) or ({'item', 'group'} <= set(norm_cols))
        ):
            mapping['name'] = norm_cols['description']
    if len(set(mapping.values())) != len(mapping):
        raise ValueError('A source column cannot be mapped to multiple catalog fields')
    body = [(n, c) for n, c in rows if n > header[0] and any(x[0].strip() or x[1] for x in c)]
    # Our own report has a fixed heading, column layout and a stock-only TOTAL
    # footer. Never interpret a client product merely named "Total" as a footer.
    report_tails = (
        ['Product Name', 'Category', 'Price', 'Stock', 'Unit', 'Tax rate'],
        ['Product Name', 'Category', 'Selling Price', 'Stock', 'Unit', 'Tax rate'],
        ['Product Name', 'Category', 'Selling Price', 'Cost', 'Stock', 'Unit', 'Tax rate'],
        ['Product Name', 'Top Level Category (Group)', 'Category', 'Selling Price', 'Stock', 'Unit', 'Tax rate'],
        ['Product Name', 'Top Level Category (Group)', 'Category', 'Selling Price', 'Cost', 'Stock', 'Unit', 'Tax rate'],
        ['Product Name', 'Group / Parent Category', 'Category', 'Selling Price', 'Stock', 'Unit', 'Tax rate'],
        ['Product Name', 'Group / Parent Category', 'Category', 'Selling Price', 'Cost', 'Stock', 'Unit', 'Tax rate'],
    )
    report_prefixes = (
        ['Barcode'],
        ['Barcode', 'SKU'],
        ['Barcode', 'SKU', 'Product Code'],
        ['Barcode', 'SKU', 'Product Number'],
        ['Branch Code', 'Branch', 'Barcode', 'SKU'],
        ['Branch Code', 'Branch', 'Barcode', 'SKU', 'Product Code'],
        ['Branch Code', 'Branch', 'Barcode', 'SKU', 'Product Number'],
    )
    own_report_layouts = {tuple(prefix + tail) for prefix in report_prefixes for tail in report_tails}
    own_report = (header[0] == 4 and rows[0][1][0][0] == 'Product List'
                  and tuple(columns) in own_report_layouts)
    if own_report:
        if body:
            _, last = body[-1]
            if (last[0][0] == 'TOTAL' and not last[0][1]
                    and all(not cell[0] and not cell[1] for i, cell in enumerate(last)
                            if i not in (0, columns.index('Stock')))):
                body.pop()
        cleaned = []
        optional_columns = {
            columns.index(c)
            for c in ('Barcode', 'SKU', 'Product Code', 'Product Number',
                      'Top Level Category (Group)', 'Group / Parent Category', 'Category', 'Cost', 'Unit')
            if c in columns
        }
        for n, cells in body:
            cleaned.append((n, [('', *cell[1:]) if i in optional_columns and cell[0] == '—' else cell
                                for i, cell in enumerate(cells)]))
        body = cleaned
    if len(body) > MAX_ROWS:
        raise ValueError('At most 2000 data rows are supported')
    return columns, mapping, body


def _number(value, field):
    try:
        cleaned = value.strip()
        if re.fullmatch(r'\d{1,3}(?:,\d{3})+(?:\.\d+)?', cleaned):
            cleaned = cleaned.replace(',', '')
        number = Decimal(cleaned)
        limit = Decimal(100) if field == 'tax_rate' else Decimal('999999999999.99')
        if not number.is_finite() or number < 0 or number > limit:
            raise ValueError()
        return float(number)
    except (InvalidOperation, ValueError, OverflowError):
        raise ValueError(field + ' must be a finite nonnegative number' + (' between 0 and 100' if field == 'tax_rate' else '')) from None


def _parse_product_id(value):
    try:
        digits = Decimal(value)
        if not digits.is_finite() or digits != digits.to_integral_value() or digits < 1 or digits > Decimal('2147483647'):
            raise ValueError()
        return int(digits)
    except (InvalidOperation, ValueError, OverflowError):
        raise ValueError('Product ID must be a positive whole number') from None


def _category_parts(value):
    """Slash-delimited paths use the same 64-level bound as category displays."""
    parts = [part.strip() for part in value.split('/')]
    if any(not part for part in parts):
        raise ValueError('Category path contains an empty level (remove "//", leading "/", or trailing "/")')
    if any(len(part) > 50 for part in parts):
        raise ValueError('Category name is too long (maximum 50 characters per level)')
    if len(parts) > 64:
        raise ValueError('Category path must not exceed 64 levels')
    return parts


def _check_category_syntax(raw_value, resolved_path=''):
    """Inspect Excel category path syntax and return human-readable warnings.

    Does not block valid imports: it warns when spaces around "/" are missing or
    uneven (e.g. ``Drinks/Soda`` vs ``Drinks / Soda``), when a non-slash
    separator like ``\\``, ``>``, ``→``, or ``|`` is used, or when double spaces
    appear inside a level name.
    """
    raw = str(raw_value or '').strip()
    if not raw:
        return []
    notices = []
    if '/' in raw:
        parts = [part.strip() for part in raw.split('/')]
        if all(parts):
            canonical = ' / '.join(parts)
            if raw != canonical:
                notices.append(
                    f'Category syntax check: "{raw}" has missing or uneven spaces around "/" — '
                    f'auto-formatted as "{resolved_path or canonical}" '
                    f'(recommended format: one space before and after "/", e.g. "Drinks / Cold Drinks").'
                )
            if any('  ' in part for part in parts):
                notices.append(
                    f'Category syntax check: "{raw}" contains double spaces inside a category name — '
                    'check spacing in Excel to avoid creating duplicate categories.'
                )
    else:
        for sep in ('\\', '>', '→', '|'):
            if sep in raw:
                suggested = ' / '.join(part.strip() for part in raw.split(sep) if part.strip())
                notices.append(
                    f'Category syntax check: "{raw}" uses "{sep}" instead of "/". '
                    f'Only "/" creates nested groups (e.g. "{suggested or "Group / Category"}").'
                )
                break
        if '  ' in raw:
            notices.append(
                f'Category syntax check: "{raw}" contains double spaces — '
                'check spacing in Excel to avoid creating duplicate categories.'
            )
    return notices


def _resolve_category(value, cats, children, create_categories):
    # Categories created before path imports may contain literal slashes.
    # An exact legacy label keeps its identity rather than silently moving products.
    literal = cats.get(_norm(value), [])
    if '/' in value and literal:
        if len(literal) > 1:
            raise ValueError('Category name is ambiguous: ' + value)
        if not literal[0].is_active:
            raise ValueError('Category is inactive: ' + value)
        return literal[0], literal[0].name
    parts = _category_parts(value)
    category, parent_id = None, None
    missing = False
    resolved = []
    for part in parts:
        # Keep legacy name-only imports working when the name is unambiguous.
        if len(parts) == 1:
            matches = cats.get(_norm(part), [])
        else:
            matches = children.get((parent_id, _norm(part)), []) if not missing else []
        if len(matches) > 1:
            raise ValueError('Category name is ambiguous; use a full category path: ' + value)
        category = matches[0] if matches else None
        if category is not None:
            if not category.is_active:
                raise ValueError('Category is inactive: ' + ' / '.join(resolved + [category.name]))
            parent_id = category.id
            resolved.append(category.name)
        else:
            if not create_categories:
                raise ValueError('Unknown category: ' + value + '; enable create missing categories to import')
            missing = True
            resolved.append(part)
    return category, ' / '.join(resolved)


def _format_delete_note(summary):
    if not summary:
        return ''
    notes = []
    if summary.get('removable_count'):
        removable = [f"{g['count']} {g['label'].lower()}" for g in summary.get('groups', []) if g['action'] == 'delete']
        if removable:
            notes.append('clears ' + ', '.join(removable))
    if summary.get('has_sales_history'):
        notes.append(f"keeps {summary['sales_history_count']} sales line(s) unlinked")
    if summary.get('returns_exchanges_count'):
        notes.append(f"keeps {summary['returns_exchanges_count']} return/exchange line(s) unlinked")
    return '; '.join(notes)


def _delete_eligibility(product, db, models):
    """Mirror api_single_product DELETE safety policy without mutating anything."""
    SaleItem = models['SaleItem']
    ReturnExchangeItem = models['ReturnExchangeItem']
    accounting = getattr(db, 'accounting', None)
    if (accounting is not None and accounting.config() and (
            accounting.Layer.query.filter_by(product_id=product.id).first()
            or SaleItem.query.filter_by(product_id=product.id).first()
            or ReturnExchangeItem.query.filter_by(product_id=product.id).first())):
        return {
            'blocked': True,
            'reason': 'Linked to accounting or retained financial history and cannot be deleted',
            'summary': None,
        }
    summary = models['get_product_dependency_summary'](product)
    if summary['blocked_by']:
        reason = ('Linked to a purchase order with a goods receipt or invoice'
                  if 'purchase_order_items' in summary['blocked_by']
                  else 'Transfer remaining stock out of the shared warehouse before deleting')
        return {'blocked': True, 'reason': reason, 'summary': summary}
    return {'blocked': False, 'reason': '', 'summary': summary}


def _execute_product_delete(product, db, models):
    """Delete one product atomically inside BEGIN IMMEDIATE, returning its photo name."""
    check = _delete_eligibility(product, db, models)
    if check['blocked']:
        raise RuntimeError(check['reason'])
    summary = check['summary']
    photo_filename = product.photo_filename
    if summary and summary.get('removable_count'):
        models['remove_product_catalog_records'](product)
    if summary and summary.get('has_sales_history'):
        models['SaleItem'].query.filter_by(product_id=product.id).update(
            {'product_id': None}, synchronize_session=False
        )
    if summary and summary.get('returns_exchanges_count'):
        models['ReturnExchangeItem'].query.filter_by(product_id=product.id).update(
            {'product_id': None}, synchronize_session=False
        )
    db.session.delete(product)
    return photo_filename


def _plan(columns, mapping, rows, products, categories, units, mode, create_categories,
          pictures=None, delete_checker=None, auto_generate_codes=False):
    pictures = pictures or {}
    by_id = {p.id: p for p in products}
    barcodes = {p.barcode: p for p in products if p.barcode}
    skus = defaultdict(list)
    product_numbers = defaultdict(list)
    names, cats, measures = defaultdict(list), defaultdict(list), defaultdict(list)
    for product in products:
        names[_norm(product.name)].append(product)
        if product.sku:
            skus[product.sku.strip().casefold()].append(product)
        if getattr(product, 'product_number', None):
            product_numbers[product.product_number.strip().casefold()].append(product)
    children = defaultdict(list)
    for category in categories:
        cats[_norm(category.name)].append(category)
        children[(category.parent_id, _norm(category.name))].append(category)
    cat_paths = _category_path_map(categories)
    unit_by_id = {u.id: u for u in units}
    for unit in units:
        for label in {_norm(unit.name), _norm(unit.symbol)}:
            measures[label].append(unit)
    warnings = []
    if any(_norm(c) in ('stock', 'quantity', 'qty', 'current stock') for c in columns):
        warnings.append('Stock is ignored. New products start at zero stock; use warehouse receiving to add stock.')
    unknown = [c for c in columns if c and c not in mapping.values()
               and _norm(c) not in ('stock', 'quantity', 'qty', 'branch code', 'branch')]
    if unknown:
        warnings.append('Unmapped columns ignored: ' + ', '.join(unknown))
    if pictures and 'photo' not in mapping:
        warnings.append('Pictures found in the workbook. Map an image column (for example Photo) to import them.')
    prepared = []
    identities = defaultdict(list)
    # Track which existing DB products will relinquish their current barcode/SKU/product number
    # (either deleted or explicitly reassigned via Product ID) so clean swaps work.
    relinquished_barcodes = set()
    relinquished_skus = set()
    relinquished_product_numbers = set()
    for number, cells in rows:
        values, errors = {}, []
        for key, source in mapping.items():
            index = columns.index(source)
            value, formula, numeric, fmt = cells[index] if index < len(cells) else ('', False, False, '')
            value = value.strip()
            if formula:
                errors.append('Mapped formulas are not allowed (' + source + ')')
            plain_format = re.sub(r'"[^\"]*"|\\.|\[[^\]]*\]', '', fmt)
            date_format = bool(re.search(r'[ymdhs]', plain_format, re.I))
            if fmt == '!unsupported-cell-type' or (numeric and date_format):
                errors.append('Unsupported boolean, error or date cell in mapped column: ' + source)
            if numeric and value and '%' in plain_format and key in ('price', 'cost', 'tax_rate'):
                if key == 'tax_rate':
                    try:
                        value = str(Decimal(value) * 100)
                    except InvalidOperation:
                        errors.append('Invalid percentage tax rate')
                else:
                    errors.append('Percentage format is not allowed for price or cost')
            if key in ('barcode', 'sku', 'product_code', 'product_number') and value and numeric:
                try:
                    digits = Decimal(value)
                    if not digits.is_finite() or digits < 0 or digits != digits.to_integral_value() or digits >= Decimal('1e15'):
                        raise ValueError()
                    value = str(int(digits))
                    if re.fullmatch('0+', fmt):
                        value = value.zfill(len(fmt))
                except (InvalidOperation, ValueError, OverflowError):
                    label = 'product code' if key in ('product_code', 'product_number') else key
                    errors.append('Ambiguous numeric ' + label + '; format it as text (maximum 15 numeric digits)')
            if key == 'product_id' and value:
                try:
                    value = str(_parse_product_id(value))
                except ValueError as error:
                    errors.append(str(error))
            values[key] = value
        raw_action = values.get('action', '')
        action_key = _norm(raw_action)
        explicit_action = ACTION_ALIASES.get(action_key)
        if explicit_action is None:
            errors.append(f'Invalid action "{raw_action}"; use create, update, delete, skip, or leave blank')
            explicit_action = ''
        pid_text = values.get('product_id', '')
        pid = int(pid_text) if pid_text.isdigit() else None
        name, barcode = values.get('name', ''), values.get('barcode', '')
        sku = values.get('sku', '')
        product_number = values.get('product_code') or values.get('product_number') or ''
        row = {'row': number, 'name': name, 'barcode': barcode, 'sku': sku,
               'product_code': product_number, 'product_number': product_number,
               'action': 'error', 'message': ''}
        if pid is not None:
            row['product_id'] = pid
        prepared.append((row, values, errors, pid, explicit_action))
        if pid is not None:
            identities[('product_id', pid)].append(errors)
            existing_pid = by_id.get(pid)
            if existing_pid is not None:
                if explicit_action == 'delete' or (barcode and existing_pid.barcode and barcode != existing_pid.barcode):
                    if existing_pid.barcode:
                        relinquished_barcodes.add(existing_pid.id)
                if explicit_action == 'delete' or (sku and existing_pid.sku and sku.casefold() != existing_pid.sku.strip().casefold()):
                    if existing_pid.sku:
                        relinquished_skus.add(existing_pid.id)
                existing_pn = getattr(existing_pid, 'product_number', None)
                if explicit_action == 'delete' or (product_number and existing_pn and product_number.casefold() != existing_pn.strip().casefold()):
                    if existing_pn:
                        relinquished_product_numbers.add(existing_pid.id)
        if explicit_action != 'delete':
            if barcode:
                identities[('barcode', barcode)].append(errors)
            if sku:
                identities[('sku', sku.casefold())].append(errors)
            if product_number:
                identities[('product_number', product_number.casefold())].append(errors)
            if name and pid is None:
                identities[('name', _norm(name))].append(errors)
        else:
            # Even without Product ID, deleting a barcode/SKU/product-number-matched product frees its code.
            target = barcodes.get(barcode) if barcode else None
            if target is None and sku:
                sku_hits = skus.get(sku.casefold(), [])
                if len(sku_hits) == 1:
                    target = sku_hits[0]
            if target is None and product_number:
                pn_hits = product_numbers.get(product_number.casefold(), [])
                if len(pn_hits) == 1:
                    target = pn_hits[0]
            if target is not None:
                if target.barcode:
                    relinquished_barcodes.add(target.id)
                if target.sku:
                    relinquished_skus.add(target.id)
                if getattr(target, 'product_number', None):
                    relinquished_product_numbers.add(target.id)
    for repeated in identities.values():
        if len(repeated) > 1:
            for errors in repeated:
                errors.append('Repeated file identity (product ID, name, barcode, SKU or product code)')

    reserved_codes = {
        p.product_number.strip()
        for p in products
        if getattr(p, 'product_number', None) and p.product_number.strip()
    }
    for row, _, _, _, explicit_action in prepared:
        if explicit_action != 'delete' and row['product_code']:
            reserved_codes.add(row['product_code'])

    # Also account for sync-mode deletes relinquishing barcodes/SKUs? No, sync-missing
    # products are never matched by any row; keep collision safety strict against active DB.
    plans, result, matched_catalogs = [], [], {}
    resolved_rows = defaultdict(list)
    matched_existing_ids = set()

    for row, values, errors, pid, explicit_action in prepared:
        name, barcode, sku = row['name'], row['barcode'], row['sku']
        product_number = row['product_number']
        existing = None
        if pid is not None:
            existing = by_id.get(pid)
            if existing is None:
                errors.append(f'Product ID not found in this branch: {pid}')
            else:
                if barcode and explicit_action != 'delete':
                    owner = barcodes.get(barcode)
                    if owner is not None and owner is not existing and owner.id not in relinquished_barcodes:
                        errors.append('Barcode collision with a different existing product')
                if sku and explicit_action != 'delete':
                    sku_matches = skus.get(sku.casefold(), [])
                    if any(other is not existing and other.id not in relinquished_skus for other in sku_matches):
                        errors.append('SKU collision with a different existing product')
                if product_number and explicit_action != 'delete':
                    pn_matches = product_numbers.get(product_number.casefold(), [])
                    if any(other is not existing and other.id not in relinquished_product_numbers for other in pn_matches):
                        errors.append('Product code collision with a different existing product')
        else:
            existing = barcodes.get(barcode) if barcode else None
            if existing is not None and explicit_action != 'delete' and existing.id in relinquished_barcodes:
                # Another row in the same file is deleting or reassigning this barcode.
                existing = None
            sku_matches = skus.get(sku.casefold(), []) if sku else []
            if len(sku_matches) > 1:
                errors.append('Ambiguous existing SKU')
            elif sku_matches:
                sku_product = sku_matches[0]
                if explicit_action != 'delete' and sku_product.id in relinquished_skus:
                    sku_product = None
                if sku_product is not None:
                    if ((existing is not None and existing is not sku_product)
                            or (barcode and sku_product.barcode and sku_product.barcode != barcode)):
                        errors.append('Barcode/SKU collision with a different existing product')
                    elif existing is None:
                        existing = sku_product
            pn_matches = product_numbers.get(product_number.casefold(), []) if product_number else []
            if len(pn_matches) > 1:
                errors.append('Ambiguous existing product code')
            elif pn_matches:
                pn_product = pn_matches[0]
                if explicit_action != 'delete' and pn_product.id in relinquished_product_numbers:
                    pn_product = None
                if pn_product is not None:
                    if ((existing is not None and existing is not pn_product)
                            or (barcode and pn_product.barcode and pn_product.barcode != barcode)
                            or (sku and pn_product.sku and pn_product.sku.strip().casefold() != sku.casefold())):
                        errors.append('Product code collision with a different existing product')
                    elif existing is None:
                        existing = pn_product
            same_names = names.get(_norm(name), []) if name else []
            if len(same_names) > 1 and explicit_action != 'delete':
                errors.append('Ambiguous existing product name')
            # Smart name-match: if no identifier matched yet, and exactly one existing
            # product shares this name with NO conflicting barcode/SKU/product code,
            # treat this row as updating that product (filling in its missing codes).
            if (
                existing is None
                and len(same_names) == 1
                and explicit_action != 'delete'
                and (barcode or sku or product_number)
            ):
                candidate = same_names[0]
                cand_pn = (getattr(candidate, 'product_number', None) or '').strip()
                cand_sku = (candidate.sku or '').strip()
                barcode_ok = (not barcode) or (not candidate.barcode) or (candidate.barcode == barcode) or (candidate.id in relinquished_barcodes)
                sku_ok = (not sku) or (not cand_sku) or (cand_sku.casefold() == sku.casefold()) or (candidate.id in relinquished_skus)
                pn_ok = (not product_number) or (not cand_pn) or (cand_pn.casefold() == product_number.casefold()) or (candidate.id in relinquished_product_numbers)
                if barcode_ok and sku_ok and pn_ok:
                    existing = candidate
            if barcode and same_names and explicit_action != 'delete' and any(
                    p is not existing and p.barcode != barcode and p.id not in relinquished_barcodes for p in same_names):
                errors.append('Barcode/name collision with a different existing product')
            if sku and same_names and explicit_action != 'delete' and any(
                    p is not existing and p.id not in relinquished_skus for p in same_names):
                errors.append('SKU/name collision with a different existing product')
            if product_number and same_names and explicit_action != 'delete' and any(
                    p is not existing and p.id not in relinquished_product_numbers for p in same_names):
                errors.append('Product code/name collision with a different existing product')

        if existing is not None:
            resolved_rows[existing.id].append(row)
            matched_existing_ids.add(existing.id)
            row['product_id'] = existing.id

        same_names = names.get(_norm(name), []) if (name and pid is None) else []
        if len(name) > 200 or len(barcode) > 255:
            errors.append('Name or barcode exceeds maximum length (200/255)')
        if len(sku) > 100:
            errors.append('SKU exceeds maximum length (100)')
        if len(product_number) > 100:
            errors.append('Product code exceeds maximum length (100)')

        if explicit_action == 'skip':
            action = 'skip'
        elif explicit_action == 'delete':
            action = 'delete'
            if existing is None:
                errors.append('Cannot delete: no matching existing product found (match by Product ID, Barcode, SKU, or Product Code)')
        elif explicit_action == 'create':
            action = 'create'
            if existing is not None:
                errors.append('Cannot create: product already exists in this branch')
        elif explicit_action == 'update':
            action = 'update'
            if existing is None:
                errors.append('Cannot update: no matching existing product found (match by Product ID, Barcode, SKU, or Product Code)')
        else:
            if existing is not None:
                action = 'skip' if mode == 'skip' else 'update'
            else:
                action = 'skip' if (not barcode and not sku and not product_number and len(same_names) == 1) else 'create'

        if action == 'delete':
            if existing is not None:
                if not row['name']:
                    row['name'] = existing.name
                if not row['barcode']:
                    row['barcode'] = existing.barcode or ''
                if not row['sku']:
                    row['sku'] = existing.sku or ''
                if not row['product_number']:
                    existing_code = getattr(existing, 'product_number', None) or ''
                    row['product_code'] = existing_code
                    row['product_number'] = existing_code
                if not errors and delete_checker is not None:
                    check = delete_checker(existing)
                    if check['blocked']:
                        errors.append(f"Cannot delete '{existing.name}': {check['reason']}")
                    else:
                        delete_note = _format_delete_note(check['summary'])
                        row['delete_note'] = delete_note
            if errors:
                row['message'] = '; '.join(dict.fromkeys(errors))
            else:
                row['action'] = 'delete'
                note = row.pop('delete_note', '')
                row['message'] = 'Delete product' + (f' ({note})' if note else '')
                plans.append((row['row'], 'delete', existing, existing.barcode or '', {}, None, None, {}))
            result.append(row)
            continue

        if not name and existing is None and action != 'skip':
            errors.append('Name is required for new products; map a name column')

        changes = {}
        if barcode and existing is not None and (pid is not None or not existing.barcode):
            changes['barcode'] = barcode
        if sku:
            changes['sku'] = sku
        if product_number:
            changes['product_number'] = product_number
        if name:
            changes['name'] = name
        for key in ('price', 'cost', 'tax_rate'):
            if values.get(key):
                try:
                    changes[key] = _number(values[key], key)
                except ValueError as error:
                    errors.append(str(error))
        if action == 'create' and 'price' not in changes:
            errors.append('Price is required for new products; map a price column')
        top_level_name = values.get('top_level_category', '')
        category_name = values.get('category', '')
        if top_level_name and not category_name:
            category_name = top_level_name
        elif top_level_name and category_name:
            top_parts = [part.strip() for part in top_level_name.split('/') if part.strip()]
            cat_parts = [part.strip() for part in category_name.split('/') if part.strip()]
            if top_parts and cat_parts and _norm(cat_parts[0]) != _norm(top_parts[0]):
                category_name = ' / '.join(top_parts + cat_parts)
        raw_category_name = category_name
        category = None
        category_syntax_warnings = []
        if category_name:
            # Keep untouched legacy (category_id=None) or inactive categories on
            # existing products when the manager downloads and edits other rows.
            existing_cat_unchanged = False
            if existing is not None and action == 'update':
                existing_cat_path = (
                    cat_paths.get(existing.category_id, existing.category or '')
                    if existing.category_id else (existing.category or '')
                )
                if existing_cat_path and _norm(category_name) == _norm(existing_cat_path):
                    existing_cat_unchanged = True
            if not existing_cat_unchanged:
                try:
                    category, category_name = _resolve_category(category_name, cats, children, create_categories)
                    category_syntax_warnings = _check_category_syntax(raw_category_name, category_name)
                except ValueError as error:
                    errors.append(str(error))
                changes['category'] = category_name
        unit_name = values.get('unit', '')
        if unit_name:
            existing_unit_unchanged = False
            if existing is not None and action == 'update' and existing.unit_id:
                existing_unit = unit_by_id.get(existing.unit_id)
                if existing_unit is not None and _norm(unit_name) in {
                    _norm(existing_unit.name), _norm(existing_unit.symbol)
                }:
                    existing_unit_unchanged = True
            if not existing_unit_unchanged:
                norm_unit = _norm(unit_name)
                matches = measures.get(norm_unit, [])
                if not matches and norm_unit in COUNT_UNIT_ALIASES:
                    for fallback_key in ('pcs', 'pc', 'piece', 'pieces', 'unit', 'units'):
                        candidates = [u for u in measures.get(fallback_key, []) if u.is_active]
                        if len(candidates) == 1:
                            matches = candidates
                            break
                if len(matches) != 1 or not matches[0].is_active:
                    errors.append('Unknown, inactive or ambiguous unit: ' + unit_name)
                else:
                    changes['unit_id'] = matches[0].id
        # The picture in the mapped cell belongs to this row, not to the cell text.
        picture, photo = '', None
        if mapping.get('photo'):
            anchored = pictures.get((row['row'], columns.index(mapping['photo'])))
            if anchored:
                path, size = anchored
                picture = posixpath.basename(path)
                if path.rsplit('.', 1)[-1].lower() not in PHOTO_EXTENSIONS:
                    errors.append('Unsupported photo type ' + picture + '; use png, jpg, gif or webp')
                elif size > MAX_PHOTO:
                    errors.append('Photo must be 2 MB or smaller: ' + picture)
                else:
                    photo = path

        effective_changes = changes
        field_diffs = {}
        if not errors and action == 'update' and existing is not None:
            effective_changes = {}
            for key, new_val in changes.items():
                if key == 'name':
                    if new_val != existing.name:
                        effective_changes['name'] = new_val
                        field_diffs['name'] = {'before': existing.name, 'after': new_val}
                elif key == 'barcode':
                    if new_val != (existing.barcode or ''):
                        effective_changes['barcode'] = new_val
                        field_diffs['barcode'] = {'before': existing.barcode or '', 'after': new_val}
                elif key == 'sku':
                    if new_val != (existing.sku or ''):
                        effective_changes['sku'] = new_val
                        field_diffs['sku'] = {'before': existing.sku or '', 'after': new_val}
                elif key == 'product_number':
                    old_pn = getattr(existing, 'product_number', None) or ''
                    if new_val != old_pn:
                        effective_changes['product_number'] = new_val
                        field_diffs['product_number'] = {'before': old_pn, 'after': new_val}
                elif key in ('price', 'cost', 'tax_rate'):
                    old_val = _clean_number(getattr(existing, key))
                    if not _decimal_equal(old_val, new_val):
                        effective_changes[key] = new_val
                        field_diffs[key] = {'before': old_val, 'after': new_val}
                elif key == 'category':
                    old_path = cat_paths.get(existing.category_id, existing.category or '') if existing.category_id else (existing.category or '')
                    if category is None:
                        effective_changes['category'] = new_val
                        field_diffs['category'] = {'before': old_path, 'after': new_val}
                    elif category.id != existing.category_id or category.name != existing.category:
                        effective_changes['category'] = new_val
                        new_path = cat_paths.get(category.id, category.name)
                        field_diffs['category'] = {'before': old_path, 'after': new_path}
                elif key == 'unit_id':
                    if new_val != existing.unit_id:
                        effective_changes['unit_id'] = new_val
                        old_unit = unit_by_id.get(existing.unit_id)
                        new_unit = unit_by_id.get(new_val)
                        field_diffs['unit'] = {
                            'before': (old_unit.symbol or old_unit.name) if old_unit else '',
                            'after': (new_unit.symbol or new_unit.name) if new_unit else '',
                        }
            if photo:
                field_diffs['photo'] = {'before': existing.photo_filename or '', 'after': picture}
            if not effective_changes and not photo:
                action = 'skip'
                row['unchanged'] = True

        if errors:
            row['message'] = '; '.join(dict.fromkeys(errors))
        else:
            if auto_generate_codes and action == 'create' and not product_number:
                generated_code = _allocate_next_code(category.name if category is not None else category_name, reserved_codes)
                product_number = generated_code
                row['product_code'] = generated_code
                row['product_number'] = generated_code
                row['code_auto_generated'] = True
                effective_changes['product_number'] = generated_code
            row['action'] = action
            if existing is not None and existing.catalog_id:
                matched_catalogs[row['row']] = existing.catalog_id
            if row.get('unchanged'):
                row['message'] = 'No catalog changes'
            elif explicit_action == 'skip':
                row['message'] = 'Explicitly skipped'
            else:
                row['message'] = {'create': 'Create product (stock zero)',
                                  'update': 'Update supplied nonblank catalog fields',
                                  'skip': 'Existing product skipped'}[action]
            if row.get('code_auto_generated'):
                row['message'] += '; auto-generated code: ' + product_number
            if not barcode and not sku and not product_number and pid is None and action == 'skip' and explicit_action != 'skip':
                row['message'] = 'Existing name matched; name-only rows are never updated'
            if category_name and category is None and action != 'skip' and 'category' in effective_changes:
                row['message'] += '; create active category: ' + category_name
                warnings.append('Will create active category: ' + category_name)
            if category_syntax_warnings and action != 'skip':
                for syntax_notice in category_syntax_warnings:
                    warnings.append(syntax_notice)
                row['message'] += '; ' + '; '.join(category_syntax_warnings)
            if action != 'skip':
                row['changes'] = effective_changes.copy()
                if field_diffs:
                    row['field_diffs'] = field_diffs
                if photo:
                    row['photo'] = picture
                plans.append((row['row'], action, existing, barcode, effective_changes,
                              category if 'category' in effective_changes else None, photo, field_diffs))
        result.append(row)

    # Full table sync: any existing product in this branch not present in the
    # spreadsheet is planned for deletion (with full production safety checks).
    if mode == 'sync':
        missing_delete_count = 0
        for existing in products:
            if existing.id in matched_existing_ids:
                continue
            sync_row = {
                'row': '—',
                'product_id': existing.id,
                'name': existing.name,
                'barcode': existing.barcode or '',
                'sku': existing.sku or '',
                'product_code': getattr(existing, 'product_number', None) or '',
                'product_number': getattr(existing, 'product_number', None) or '',
                'action': 'delete',
                'message': 'Not in spreadsheet — delete product (full table sync)',
                'sync_missing': True,
            }
            if delete_checker is not None:
                check = delete_checker(existing)
                if check['blocked']:
                    sync_row['action'] = 'error'
                    sync_row['message'] = f"Cannot delete '{existing.name}' (missing from sheet): {check['reason']}"
                else:
                    note = _format_delete_note(check['summary'])
                    if note:
                        sync_row['message'] += f' ({note})'
            if sync_row['action'] == 'delete':
                missing_delete_count += 1
                plans.append((None, 'delete', existing, existing.barcode or '', {}, None, None, {}))
            result.append(sync_row)
        if missing_delete_count:
            warnings.append(
                f'Full table sync will delete {missing_delete_count} existing product(s) not listed in this spreadsheet.'
            )

    # Distinct supplied identifiers can still refer to the same stored product.
    # Reject every such row instead of silently applying the last update twice.
    repeated_targets = {identifier for identifier, rows in resolved_rows.items() if len(rows) > 1}
    for identifier in repeated_targets:
        for row in resolved_rows[identifier]:
            row['action'] = 'error'
            row['message'] = (row['message'] + '; Repeated file target product').strip('; ')
            row.pop('changes', None)
            row.pop('field_diffs', None)
    plans = [plan for plan in plans if plan[2] is None or plan[2].id not in repeated_targets]
    summary = {action: sum(r['action'] == action for r in result) for action in ('create', 'update', 'skip', 'error')}
    delete_count = sum(r['action'] == 'delete' for r in result)
    if delete_count or mode == 'sync' or 'action' in mapping:
        summary['delete'] = delete_count
    return {'rows': result, 'summary': summary}, list(dict.fromkeys(warnings)), plans, matched_catalogs


def _build_catalog_workbook(records, include_branch=False):
    """Build an editable XLSX catalog ready for daily price/cost/delete/add workflows."""
    output = io.BytesIO()
    book = xlsxwriter.Workbook(output, {'in_memory': True})
    sheet = book.add_worksheet('Products')
    text_fmt = book.add_format({'num_format': '@'})
    header_fmt = book.add_format({'bold': True, 'bg_color': '#eef4ed', 'border': 1})
    headers = (['Branch Code'] if include_branch else []) + [
        'Product ID', 'Action', 'Name', 'Barcode', 'SKU', 'Product Code',
        'Price', 'Cost', 'Top Level Category (Group)', 'Category', 'Unit', 'Tax Rate', 'Photo',
    ]
    sheet.write_row(0, 0, headers, header_fmt)
    sheet.freeze_panes(1, 0)

    col_offset = 1 if include_branch else 0
    if include_branch:
        sheet.set_column(0, 0, 14, text_fmt)
    sheet.set_column(col_offset, col_offset, 12, text_fmt)          # Product ID
    sheet.set_column(col_offset + 1, col_offset + 1, 12)            # Action
    sheet.set_column(col_offset + 2, col_offset + 2, 30)            # Name
    sheet.set_column(col_offset + 3, col_offset + 5, 20, text_fmt)  # Barcode, SKU, Product Code
    sheet.set_column(col_offset + 6, col_offset + 7, 14)            # Price, Cost
    sheet.set_column(col_offset + 8, col_offset + 8, 24)            # Top Level Category (Group)
    sheet.set_column(col_offset + 9, col_offset + 9, 28)            # Category
    sheet.set_column(col_offset + 10, col_offset + 11, 12)          # Unit, Tax Rate
    sheet.set_column(col_offset + 12, col_offset + 12, 20)          # Photo

    def col_letter(idx):
        return chr(65 + idx)

    sheet.write_comment(
        f'{col_letter(col_offset)}1',
        'System ID for existing products (do not change). Leave blank when adding brand-new products.'
    )
    sheet.write_comment(
        f'{col_letter(col_offset + 1)}1',
        'Leave blank to auto-update changed rows or create new rows. Type "delete" to remove a product, or "skip" to ignore a row.'
    )
    sheet.write_comment(
        f'{col_letter(col_offset + 8)}1',
        'Top-level category (Group). Automatically shown from the root of Category; if Category has only a subcategory name, this Group is prepended on import.'
    )
    sheet.write_comment(
        f'{col_letter(col_offset + 9)}1',
        'Use / for nested categories, e.g. Shirt / Man / Tshirt. Enable Create missing categories to create new paths.'
    )
    sheet.write_comment(
        f'{col_letter(col_offset + 12)}1',
        'Leave blank to keep the existing photo. Paste a floating picture in this row to add or replace it.'
    )

    for row_idx, rec in enumerate(records, start=1):
        c = 0
        if include_branch:
            sheet.write_string(row_idx, c, str(rec.get('branch_code') or ''), text_fmt)
            c += 1
        pid = rec.get('id')
        sheet.write_string(row_idx, c, str(pid) if pid is not None else '', text_fmt)
        sheet.write_string(row_idx, c + 1, '')
        sheet.write_string(row_idx, c + 2, str(rec.get('name') or ''))
        sheet.write_string(row_idx, c + 3, str(rec.get('barcode') or ''), text_fmt)
        sheet.write_string(row_idx, c + 4, str(rec.get('sku') or ''), text_fmt)
        code_val = rec.get('product_code') if rec.get('product_code') is not None else rec.get('product_number')
        sheet.write_string(row_idx, c + 5, str(code_val or ''), text_fmt)
        price = _clean_number(rec.get('price'))
        if price is not None:
            sheet.write_number(row_idx, c + 6, price)
        cost = _clean_number(rec.get('cost'))
        if cost is not None:
            sheet.write_number(row_idx, c + 7, cost)
        full_cat = str(rec.get('category_path') or rec.get('category') or '').strip()
        top_cat = str(rec.get('top_level_category') or '').strip() or (full_cat.split('/')[0].strip() if full_cat else '')
        sheet.write_string(row_idx, c + 8, top_cat)
        sheet.write_string(row_idx, c + 9, full_cat)
        sheet.write_string(row_idx, c + 10, str(rec.get('unit_symbol') or ''))
        tax_rate = _clean_number(rec.get('tax_rate'))
        if tax_rate is not None:
            sheet.write_number(row_idx, c + 11, tax_rate)
        sheet.write_string(row_idx, c + 12, '')

    book.close()
    output.seek(0)
    return output


def _capture_snapshot(targets, products_by_branch, categories_by_branch, units):
    """Capture a complete, restorable catalog snapshot for every target branch."""
    unit_by_id = {u.id: u for u in units}
    branches_payload = {}
    for branch in targets:
        cat_paths = _category_path_map(categories_by_branch[branch.id])
        entries = []
        for p in products_by_branch[branch.id]:
            unit = unit_by_id.get(p.unit_id) if p.unit_id else None
            cat_path = cat_paths.get(p.category_id, p.category or '') if p.category_id else (p.category or '')
            entries.append({
                'id': p.id,
                'catalog_id': p.catalog_id,
                'branch_id': p.branch_id,
                'name': p.name,
                'barcode': p.barcode,
                'sku': p.sku,
                'product_code': getattr(p, 'product_number', None),
                'product_number': getattr(p, 'product_number', None),
                'price': _clean_number(p.price),
                'cost': _clean_number(p.cost),
                'category_id': p.category_id,
                'category': p.category,
                'category_path': cat_path,
                'unit_id': p.unit_id,
                'unit_symbol': (unit.symbol or unit.name) if unit else None,
                'tax_rate': _clean_number(p.tax_rate) if p.tax_rate is not None else 0.0,
                'photo_filename': p.photo_filename,
                'reorder_point': p.reorder_point,
                'reorder_quantity': p.reorder_quantity,
                'reorder_enabled': bool(p.reorder_enabled) if p.reorder_enabled is not None else True,
            })
        branches_payload[str(branch.id)] = {
            'id': branch.id,
            'code': branch.code,
            'name': branch.name,
            'products': entries,
        }
    return {'version': 1, 'branches': branches_payload}


def _plan_restore(target_snapshot, targets, products_by_branch, categories_by_branch,
                  units, upload_folder, delete_checker):
    """Compare live catalog against a version snapshot and plan a safe rollback."""
    unit_by_id = {u.id: u for u in units}
    unit_by_label = defaultdict(list)
    for u in units:
        if u.is_active:
            for label in {_norm(u.symbol), _norm(u.name)}:
                if label:
                    unit_by_label[label].append(u)

    rows = []
    warnings = []
    plans = []
    missing_photos = 0
    protected_count = 0

    branches_map = target_snapshot.get('branches') or {}
    for branch in targets:
        branch_snap = branches_map.get(str(branch.id))
        if branch_snap is None:
            continue
        snap_products = branch_snap.get('products') or []
        live_products = products_by_branch[branch.id]
        categories = categories_by_branch[branch.id]
        cat_paths = _category_path_map(categories)
        cat_by_id = {c.id: c for c in categories}
        cats_by_name = defaultdict(list)
        cat_children = defaultdict(list)
        for cat in categories:
            cats_by_name[_norm(cat.name)].append(cat)
            cat_children[(cat.parent_id, _norm(cat.name))].append(cat)

        live_by_id = {p.id: p for p in live_products}
        live_by_catalog = {p.catalog_id: p for p in live_products if p.catalog_id}
        live_by_barcode = {p.barcode: p for p in live_products if p.barcode}
        live_by_sku = defaultdict(list)
        live_by_pn = defaultdict(list)
        for p in live_products:
            if p.sku:
                live_by_sku[p.sku.strip().casefold()].append(p)
            if getattr(p, 'product_number', None):
                live_by_pn[p.product_number.strip().casefold()].append(p)

        matched_live_ids = set()
        planned_for_branch = []

        def photo_available(filename):
            if not filename or not upload_folder:
                return False
            return os.path.isfile(os.path.join(upload_folder, filename))

        def resolve_unit_for_snap(snap):
            uid = snap.get('unit_id')
            if uid is not None and uid in unit_by_id:
                return uid, (unit_by_id[uid].symbol or unit_by_id[uid].name)
            symbol = snap.get('unit_symbol')
            if symbol:
                hits = unit_by_label.get(_norm(symbol), [])
                if len(hits) == 1:
                    return hits[0].id, (hits[0].symbol or hits[0].name)
            return None, ''

        def resolve_category_for_snap(snap):
            cid = snap.get('category_id')
            path = (snap.get('category_path') or snap.get('category') or '').strip()
            if cid is not None and cid in cat_by_id:
                cat = cat_by_id[cid]
                return cat, cat_paths.get(cat.id, cat.name)
            if not path:
                return None, ''
            try:
                cat, resolved_path = _resolve_category(path, cats_by_name, cat_children, create_categories=True)
                return cat, resolved_path
            except ValueError:
                return None, ''

        # Pass 1: match snapshot products against live products.
        # Match by durable catalog_id first because SQLite may reuse integer
        # primary keys after a product is deleted and another is inserted.
        for snap in snap_products:
            existing = None
            snap_cid = snap.get('catalog_id')
            if snap_cid:
                cand = live_by_catalog.get(snap_cid)
                if cand is not None and cand.id not in matched_live_ids:
                    existing = cand
            sid = snap.get('id')
            if existing is None and sid is not None and sid in live_by_id and sid not in matched_live_ids:
                cand = live_by_id[sid]
                if not snap_cid or not cand.catalog_id or cand.catalog_id == snap_cid:
                    existing = cand
            if existing is None and snap.get('barcode'):
                cand = live_by_barcode.get(snap['barcode'])
                if cand is not None and cand.id not in matched_live_ids:
                    if not snap_cid or not cand.catalog_id or cand.catalog_id == snap_cid:
                        existing = cand
            if existing is None and snap.get('sku'):
                hits = [p for p in live_by_sku.get(snap['sku'].strip().casefold(), [])
                        if p.id not in matched_live_ids
                        and (not snap_cid or not p.catalog_id or p.catalog_id == snap_cid)]
                if len(hits) == 1:
                    existing = hits[0]
            snap_code = snap.get('product_code') if snap.get('product_code') is not None else snap.get('product_number')
            if existing is None and snap_code:
                hits = [p for p in live_by_pn.get(snap_code.strip().casefold(), [])
                        if p.id not in matched_live_ids
                        and (not snap_cid or not p.catalog_id or p.catalog_id == snap_cid)]
                if len(hits) == 1:
                    existing = hits[0]

            target_cat, target_cat_path = resolve_category_for_snap(snap)
            target_unit_id, target_unit_label = resolve_unit_for_snap(snap)
            snap_photo = snap.get('photo_filename')
            target_photo = snap_photo if photo_available(snap_photo) else None
            if snap_photo and target_photo is None:
                missing_photos += 1

            if existing is not None:
                matched_live_ids.add(existing.id)
                changes = {}
                field_diffs = {}
                if snap['name'] != existing.name:
                    changes['name'] = snap['name']
                    field_diffs['name'] = {'before': existing.name, 'after': snap['name']}
                if (snap.get('barcode') or None) != (existing.barcode or None):
                    changes['barcode'] = snap.get('barcode') or None
                    field_diffs['barcode'] = {'before': existing.barcode or '', 'after': snap.get('barcode') or ''}
                if (snap.get('sku') or None) != (existing.sku or None):
                    changes['sku'] = snap.get('sku') or None
                    field_diffs['sku'] = {'before': existing.sku or '', 'after': snap.get('sku') or ''}
                if (snap_code or None) != (getattr(existing, 'product_number', None) or None):
                    changes['product_number'] = snap_code or None
                    field_diffs['product_number'] = {
                        'before': getattr(existing, 'product_number', None) or '',
                        'after': snap_code or '',
                    }
                if not _decimal_equal(_clean_number(existing.price), snap.get('price')):
                    changes['price'] = snap['price']
                    field_diffs['price'] = {'before': _clean_number(existing.price), 'after': snap['price']}
                if not _decimal_equal(_clean_number(existing.cost), snap.get('cost')):
                    changes['cost'] = snap.get('cost')
                    field_diffs['cost'] = {'before': _clean_number(existing.cost), 'after': snap.get('cost')}
                snap_tax = snap.get('tax_rate') if snap.get('tax_rate') is not None else 0.0
                if not _decimal_equal(_clean_number(existing.tax_rate) or 0.0, snap_tax):
                    changes['tax_rate'] = snap_tax
                    field_diffs['tax_rate'] = {'before': _clean_number(existing.tax_rate) or 0.0, 'after': snap_tax}
                old_cat_path = cat_paths.get(existing.category_id, existing.category or '') if existing.category_id else (existing.category or '')
                if target_cat_path != old_cat_path or (target_cat is not None and target_cat.id != existing.category_id):
                    changes['category'] = target_cat_path or None
                    field_diffs['category'] = {'before': old_cat_path, 'after': target_cat_path}
                if target_unit_id != existing.unit_id:
                    changes['unit_id'] = target_unit_id
                    old_unit = unit_by_id.get(existing.unit_id)
                    field_diffs['unit'] = {
                        'before': (old_unit.symbol or old_unit.name) if old_unit else '',
                        'after': target_unit_label,
                    }
                for rk in ('reorder_point', 'reorder_quantity', 'reorder_enabled'):
                    if rk in snap and snap[rk] != getattr(existing, rk):
                        changes[rk] = snap[rk]
                if target_photo != existing.photo_filename and (target_photo is not None or snap_photo is None):
                    changes['photo_filename'] = target_photo
                    field_diffs['photo'] = {'before': existing.photo_filename or '', 'after': target_photo or ''}

                if changes:
                    row = {
                        'branch': branch.name,
                        'product_id': existing.id,
                        'name': snap['name'],
                        'barcode': snap.get('barcode') or '',
                        'sku': snap.get('sku') or '',
                        'product_code': snap_code or '',
                        'product_number': snap_code or '',
                        'action': 'update',
                        'message': 'Restore catalog fields (stock preserved)',
                        'changes': changes,
                        'field_diffs': field_diffs,
                    }
                    rows.append(row)
                    planned_for_branch.append(('update', existing, snap, changes, target_cat, field_diffs, row))
                else:
                    rows.append({
                        'branch': branch.name,
                        'product_id': existing.id,
                        'name': existing.name,
                        'barcode': existing.barcode or '',
                        'sku': existing.sku or '',
                        'product_code': getattr(existing, 'product_number', None) or '',
                        'product_number': getattr(existing, 'product_number', None) or '',
                        'action': 'skip',
                        'unchanged': True,
                        'message': 'Already matches this version',
                    })
            else:
                changes = {
                    'name': snap['name'],
                    'barcode': snap.get('barcode') or None,
                    'sku': snap.get('sku') or None,
                    'product_number': snap_code or None,
                    'catalog_id': snap.get('catalog_id') or uuid.uuid4().hex,
                    'price': snap['price'],
                    'cost': snap.get('cost'),
                    'category': target_cat_path or None,
                    'unit_id': target_unit_id,
                    'tax_rate': snap.get('tax_rate') if snap.get('tax_rate') is not None else 0.0,
                    'photo_filename': target_photo,
                    'reorder_point': snap.get('reorder_point', 10),
                    'reorder_quantity': snap.get('reorder_quantity', 50),
                    'reorder_enabled': snap.get('reorder_enabled', True),
                }
                row = {
                    'branch': branch.name,
                    'product_id': snap.get('id'),
                    'name': snap['name'],
                    'barcode': snap.get('barcode') or '',
                    'sku': snap.get('sku') or '',
                    'product_code': snap_code or '',
                    'product_number': snap_code or '',
                    'action': 'create',
                    'message': 'Recreate deleted product (stock starts at zero)',
                    'changes': changes,
                }
                rows.append(row)
                planned_for_branch.append(('create', None, snap, changes, target_cat, {}, row))

        # Pass 2: live products absent from the target snapshot.
        kept_protected = []
        for live in live_products:
            if live.id in matched_live_ids:
                continue
            check = delete_checker(live)
            if check['blocked']:
                protected_count += 1
                kept_protected.append(live)
                rows.append({
                    'branch': branch.name,
                    'product_id': live.id,
                    'name': live.name,
                    'barcode': live.barcode or '',
                    'sku': live.sku or '',
                    'product_code': getattr(live, 'product_number', None) or '',
                    'product_number': getattr(live, 'product_number', None) or '',
                    'action': 'protected',
                    'message': f"Kept (protected): {check['reason']}",
                })
            else:
                note = _format_delete_note(check['summary'])
                row = {
                    'branch': branch.name,
                    'product_id': live.id,
                    'name': live.name,
                    'barcode': live.barcode or '',
                    'sku': live.sku or '',
                    'product_code': getattr(live, 'product_number', None) or '',
                    'product_number': getattr(live, 'product_number', None) or '',
                    'action': 'delete',
                    'message': 'Remove product added after this version' + (f' ({note})' if note else ''),
                }
                rows.append(row)
                planned_for_branch.append(('delete', live, None, {}, None, {}, row))

        # Pass 3: verify no kept-protected live product collides with recreated/updated identities.
        if kept_protected:
            prot_barcodes = {p.barcode: p for p in kept_protected if p.barcode}
            prot_skus = {p.sku.strip().casefold(): p for p in kept_protected if p.sku}
            prot_pns = {p.product_number.strip().casefold(): p for p in kept_protected if getattr(p, 'product_number', None)}
            prot_catalogs = {p.catalog_id: p for p in kept_protected if p.catalog_id}
            for kind, existing, snap, changes, target_cat, field_diffs, row in planned_for_branch:
                if kind == 'delete':
                    continue
                target_barcode = changes.get('barcode') if 'barcode' in changes else (existing.barcode if existing else None)
                target_sku = changes.get('sku') if 'sku' in changes else (existing.sku if existing else None)
                target_pn = changes.get('product_number') if 'product_number' in changes else (getattr(existing, 'product_number', None) if existing else None)
                target_cat_id = changes.get('catalog_id') if kind == 'create' else (existing.catalog_id if existing else None)
                if target_barcode and target_barcode in prot_barcodes:
                    row['action'] = 'error'
                    row['message'] = f"Barcode '{target_barcode}' collides with protected product '{prot_barcodes[target_barcode].name}'"
                elif target_sku and target_sku.strip().casefold() in prot_skus:
                    row['action'] = 'error'
                    row['message'] = f"SKU '{target_sku}' collides with protected product '{prot_skus[target_sku.strip().casefold()].name}'"
                elif target_pn and target_pn.strip().casefold() in prot_pns:
                    row['action'] = 'error'
                    row['message'] = f"Product code '{target_pn}' collides with protected product '{prot_pns[target_pn.strip().casefold()].name}'"
                elif kind == 'create' and target_cat_id and target_cat_id in prot_catalogs:
                    # Generate a fresh catalog_id if a protected row reused the old one.
                    changes['catalog_id'] = uuid.uuid4().hex

        for item in planned_for_branch:
            if item[6]['action'] != 'error':
                plans.append((branch.id, *item[:6]))

    if protected_count:
        warnings.append(
            f'{protected_count} product(s) added after this version have live warehouse stock, locked POs, or '
            'accounting history and will be kept instead of deleted. All other catalog fields will still be restored.'
        )
    if missing_photos:
        warnings.append(
            f'{missing_photos} replaced photo file(s) from this version are no longer on disk and cannot be restored.'
        )
    summary = {
        action: sum(r['action'] == action for r in rows)
        for action in ('create', 'update', 'delete', 'skip', 'protected', 'error')
    }
    return {'rows': rows, 'summary': summary}, warnings, plans


def register_product_import(app, db, models):
    """Register explicitly authorized routes using the application's models/helpers."""
    Product, Category, Unit = (models[k] for k in ('Product', 'Category', 'Unit'))
    Branch, User = models['Branch'], models['User']
    CatalogCommit = models['CatalogCommit']
    signer = URLSafeTimedSerializer(app.config['SECRET_KEY'], salt='product-import-v1')
    restore_signer = URLSafeTimedSerializer(app.config['SECRET_KEY'], salt='product-import-restore-v1')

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
                return jsonify(success=False, message='Active user and branch required'), 403
            return handler(branch_id, *args, **kwargs)
        return wrapped

    def drop_photo_if_unused(name):
        # Cleanup must never turn a finished import into a failure: an
        # orphaned old file on disk is better than a broken catalog write.
        if not name:
            return
        try:
            if Product.query.filter_by(photo_filename=name).first() is None:
                models['delete_product_image'](name)
        except Exception:
            pass

    def serialize_commit(commit_row, branch_name_map=None):
        try:
            target_ids = json.loads(commit_row.target_branch_ids_json or '[]')
        except (TypeError, ValueError):
            target_ids = []
        try:
            summary = json.loads(commit_row.summary_json or '{}')
        except (TypeError, ValueError):
            summary = {}
        if branch_name_map is None:
            branch_name_map = {
                row.id: row.name
                for row in db.session.query(Branch.id, Branch.name).filter(Branch.id.in_(target_ids)).all()
            } if target_ids else {}
        local_dt = models['audit_local_datetime'](commit_row.created_at)
        return {
            'id': commit_row.id,
            'commit_hash': commit_row.commit_hash,
            'parent_commit_id': commit_row.parent_commit_id,
            'kind': commit_row.kind,
            'scope': commit_row.scope,
            'branch_id': commit_row.branch_id,
            'target_branch_ids': target_ids,
            'branch_names': [branch_name_map.get(bid, f'Branch #{bid}') for bid in target_ids],
            'message': commit_row.message,
            'author_user_id': commit_row.author_user_id,
            'author_username': commit_row.author_username,
            'source_filename': commit_row.source_filename,
            'summary': summary,
            'created_at': commit_row.created_at.isoformat() if commit_row.created_at else None,
            'created_at_local': local_dt.strftime('%Y-%m-%d %H:%M:%S') if local_dt else '',
        }

    def record_catalog_commit(scope, commit_branch_id, target_ids, kind, message,
                              source_filename, summary, diff_items, before_snap, after_snap):
        parent = (CatalogCommit.query
                  .filter_by(scope=scope, branch_id=commit_branch_id)
                  .order_by(CatalogCommit.id.desc())
                  .first())
        commit_hash = uuid.uuid4().hex[:8]
        while CatalogCommit.query.filter_by(commit_hash=commit_hash).first() is not None:
            commit_hash = uuid.uuid4().hex[:8]
        user = db.session.get(User, session['user_id'])
        row = CatalogCommit(
            commit_hash=commit_hash,
            parent_commit_id=parent.id if parent else None,
            kind=kind,
            scope=scope,
            branch_id=commit_branch_id,
            target_branch_ids_json=json.dumps(target_ids),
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
        stale = (CatalogCommit.query
                 .filter_by(scope=scope, branch_id=commit_branch_id)
                 .order_by(CatalogCommit.id.desc())
                 .offset(CATALOG_COMMIT_RETENTION)
                 .all())
        if stale:
            stale_ids = [item.id for item in stale]
            CatalogCommit.query.filter(
                CatalogCommit.parent_commit_id.in_(stale_ids)
            ).update({'parent_commit_id': None}, synchronize_session=False)
            for item in stale:
                db.session.delete(item)
        return row

    def load_scope_state(targets):
        products_by_branch, categories_by_branch = defaultdict(list), defaultdict(list)
        target_ids = [branch.id for branch in targets]
        for model, grouped in ((Product, products_by_branch), (Category, categories_by_branch)):
            for record in model.query.filter(model.branch_id.in_(target_ids)).order_by(model.id):
                grouped[record.branch_id].append(record)
        units = Unit.query.order_by(Unit.id).all()
        product_ids = [p.id for rows in products_by_branch.values() for p in rows]
        protection_state = []
        if product_ids:
            WarehouseInventory = models.get('WarehouseInventory')
            if WarehouseInventory is not None:
                wh_rows = (db.session.query(WarehouseInventory.product_id, db.func.sum(WarehouseInventory.quantity))
                           .filter(WarehouseInventory.product_id.in_(product_ids), WarehouseInventory.quantity > 0)
                           .group_by(WarehouseInventory.product_id)
                           .order_by(WarehouseInventory.product_id)
                           .all())
                protection_state.append(['wh', [[pid, int(qty or 0)] for pid, qty in wh_rows]])
            accounting = getattr(db, 'accounting', None)
            if accounting is not None and accounting.config():
                protection_state.append(['acc', True])
            try:
                from purchase_receiving import locked_purchase_order_ids
                PurchaseOrderItem = models.get('PurchaseOrderItem')
                if PurchaseOrderItem is not None:
                    locked_ids = sorted(locked_purchase_order_ids(models))
                    if locked_ids:
                        po_rows = (db.session.query(PurchaseOrderItem.product_id)
                                   .filter(PurchaseOrderItem.product_id.in_(product_ids),
                                           PurchaseOrderItem.purchase_order_id.in_(locked_ids))
                                   .distinct()
                                   .order_by(PurchaseOrderItem.product_id)
                                   .all())
                        protection_state.append(['po', [row[0] for row in po_rows]])
            except Exception:
                pass
        snapshot = [[{c.name: str(getattr(obj, c.name)) for c in obj.__table__.columns}
                     for obj in objects] for objects in (targets, *products_by_branch.values(),
                                                        *categories_by_branch.values(), units)]
        snapshot.append(protection_state)
        state_hash = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
        return target_ids, products_by_branch, categories_by_branch, units, state_hash

    def ensure_category_path(target_id, path_text, existing_category, category_children):
        if existing_category is not None:
            return existing_category
        parent_id = None
        category = None
        for part in _category_parts(path_text):
            key = (target_id, parent_id, _norm(part))
            category = category_children.get(key)
            if category is None:
                category = Category(name=part, branch_id=target_id,
                                    parent_id=parent_id, is_active=True)
                db.session.add(category)
                db.session.flush()
                category_children[key] = category
            parent_id = category.id
        return category

    def clear_colliding_unique_fields(update_items):
        """Avoid spurious UNIQUE constraint failures when rows swap or shift barcodes/SKUs/product numbers."""
        by_branch = defaultdict(list)
        for target_id, existing, changes in update_items:
            by_branch[target_id].append((existing, changes))
        need_flush = False
        for items in by_branch.values():
            old_barcodes = {existing.barcode: existing for existing, _ in items if existing.barcode}
            old_skus = {existing.sku.strip().casefold(): existing for existing, _ in items if existing.sku}
            old_pns = {existing.product_number.strip().casefold(): existing
                       for existing, _ in items if getattr(existing, 'product_number', None)}
            for existing, changes in items:
                if 'barcode' in changes and changes['barcode']:
                    owner = old_barcodes.get(changes['barcode'])
                    if owner is not None and owner.id != existing.id and owner.barcode is not None:
                        owner.barcode = None
                        need_flush = True
                if 'sku' in changes and changes['sku']:
                    owner = old_skus.get(changes['sku'].strip().casefold())
                    if owner is not None and owner.id != existing.id and owner.sku is not None:
                        owner.sku = None
                        need_flush = True
                if 'product_number' in changes and changes['product_number']:
                    owner = old_pns.get(changes['product_number'].strip().casefold())
                    if owner is not None and owner.id != existing.id and owner.product_number is not None:
                        owner.product_number = None
                        need_flush = True
        if need_flush:
            db.session.flush()

    @app.get('/api/products/import/template')
    @authorized
    def product_import_template(branch_id):
        include_products = str(request.args.get('include_products') or '').strip().lower() in ('1', 'true', 'yes')
        if not include_products:
            output = io.BytesIO()
            book = xlsxwriter.Workbook(output, {'in_memory': True})
            sheet = book.add_worksheet('Products')
            sheet.write_row(0, 0, ['Name', 'Barcode', 'SKU', 'Product Code', 'Price', 'Cost', 'Top Level Category (Group)', 'Category', 'Unit', 'Tax Rate', 'Photo'])
            sheet.freeze_panes(1, 0)
            sheet.set_column('A:A', 28)
            sheet.set_column('B:D', 22, book.add_format({'num_format': '@'}))
            sheet.set_column('E:F', 16)
            sheet.set_column('G:H', 24)
            sheet.set_column('I:J', 16)
            sheet.write_comment('D1', 'Optional branch-unique product code, e.g. BP000001. '
                                'Formatted as text to preserve leading zeros.')
            sheet.write_comment('G1', 'Optional Top Level Category (Group), e.g. Shirt. '
                                'If Category only has a subcategory (e.g. Man / Tshirt), this Group is prepended automatically.')
            sheet.write_comment('H1', 'Use / for nested categories, for example '
                                'Shirt/Man/Streets/Tshirt/Green. Enable Create missing categories '
                                'in the import window to create missing levels. Each level: maximum 50 characters.')
            # Paste or insert each product picture into its row's Photo column.
            sheet.set_column('K:K', 24)
            book.close()
            output.seek(0)
            return send_file(output, as_attachment=True, download_name='product_import_template.xlsx',
                             mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

        scope = request.args.get('catalog_scope', 'current')
        if scope not in ('current', 'all'):
            return jsonify(success=False, message='Invalid catalog scope'), 400
        targets = Branch.query.filter_by(is_active=True)
        if scope == 'current':
            targets = targets.filter_by(id=branch_id)
        targets = targets.order_by(Branch.id).all()
        if branch_id not in {b.id for b in targets}:
            return jsonify(success=False, message='No active branch assigned'), 403
        _, products_by_branch, categories_by_branch, units, _ = load_scope_state(targets)
        total_products = sum(len(rows) for rows in products_by_branch.values())
        if total_products > MAX_ROWS:
            return jsonify(
                success=False,
                message=(f'Catalog has {total_products:,} products, which exceeds the {MAX_ROWS:,}-row '
                         'spreadsheet import limit. Split updates into smaller spreadsheets.'),
            ), 400
        unit_by_id = {u.id: u for u in units}
        records = []
        for branch in targets:
            cat_paths = _category_path_map(categories_by_branch[branch.id])
            ordered = sorted(products_by_branch[branch.id], key=lambda p: ((p.name or '').casefold(), p.id))
            for p in ordered:
                unit = unit_by_id.get(p.unit_id) if p.unit_id else None
                records.append({
                    'branch_code': branch.code,
                    'id': p.id,
                    'name': p.name,
                    'barcode': p.barcode,
                    'sku': p.sku,
                    'product_code': getattr(p, 'product_number', None),
                    'product_number': getattr(p, 'product_number', None),
                    'price': p.price,
                    'cost': p.cost,
                    'category_path': cat_paths.get(p.category_id, p.category or '') if p.category_id else (p.category or ''),
                    'unit_symbol': (unit.symbol or unit.name) if unit else '',
                    'tax_rate': p.tax_rate,
                })
        output = _build_catalog_workbook(records, include_branch=(scope == 'all'))
        today = models['audit_local_datetime'](datetime.utcnow()).strftime('%Y-%m-%d')
        if scope == 'all':
            download_name = f'product_catalog_all_branches_{today}.xlsx'
        else:
            branch_slug = re.sub(r'[^A-Za-z0-9_-]+', '_', (targets[0].code or 'branch')).strip('_') or 'branch'
            download_name = f'product_catalog_{branch_slug}_{today}.xlsx'
        return send_file(output, as_attachment=True, download_name=download_name,
                         mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

    def handle(branch_id, commit=False):
        stored = {}
        replaced = []

        def discard_photos():
            """A failed import must not leave orphaned image files behind."""
            for name in dict.fromkeys(stored.values()):
                try:
                    models['delete_product_image'](name)
                except Exception:
                    pass

        try:
            upload = request.files.get('file')
            if not upload or not upload.filename or not upload.filename.lower().endswith(('.xlsx', '.csv')):
                raise ValueError('Upload an .xlsx workbook or UTF-8 .csv file')
            data = upload.stream.read(MAX_UPLOAD + 1)
            if len(data) > MAX_UPLOAD:
                raise ValueError('Workbook upload must be at most 15 MB')
            mode = request.form.get('duplicate_mode', 'skip')
            if mode not in ('skip', 'update', 'sync'):
                raise ValueError('duplicate_mode must be skip, update, or sync')
            supplied = _normalize_supplied_mapping(json.loads(request.form.get('mapping') or '{}'))
            create_categories = request.form.get('create_categories', 'false').lower() == 'true'
            auto_generate_codes = request.form.get('auto_generate_codes', 'false').lower() == 'true'
            if upload.filename.lower().endswith('.csv'):
                rows, pictures = _csv(data), {}
            else:
                rows, pictures = _xlsx(data)
            columns, mapping, rows = _table(rows, supplied)
            scope = request.form.get('catalog_scope', 'current')
            if scope not in ('current', 'all'):
                raise ValueError('Invalid catalog scope')
            if commit:
                try:
                    signed = signer.loads(request.form.get('preview_token', ''), max_age=900)
                except BadData:
                    return jsonify(success=False, message='Preview expired or invalid. Preview the file again.'), 409
                # Drop authorization reads before acquiring the SQLite writer lock.
                db.session.rollback()
                db.session.execute(text('BEGIN IMMEDIATE'))
            targets = Branch.query.filter_by(is_active=True)
            if scope == 'current':
                targets = targets.filter_by(id=branch_id)
            targets = targets.order_by(Branch.id).all()
            if branch_id not in {branch.id for branch in targets}:
                raise ValueError('No active branch assigned')
            branch_codes = {branch.code.strip().casefold(): branch.id for branch in targets}
            branch_column = next((i for i, name in enumerate(columns) if _norm(name) == 'branch code'), None)
            if scope == 'all' and branch_column is None and mapping.get('product_id'):
                pid_idx = columns.index(mapping['product_id'])
                if any(pid_idx < len(cells) and cells[pid_idx][0].strip() for _, cells in rows):
                    raise ValueError(
                        'Product ID cannot be applied across all branches without a Branch Code column. '
                        'Download the All Branches editable spreadsheet or clear Product ID.'
                    )
            assigned = defaultdict(list)
            if branch_column is not None:
                for number, cells in rows:
                    value, formula, *_ = cells[branch_column] if branch_column < len(cells) else ('', False)
                    target = branch_codes.get(value.strip().casefold())
                    if formula or target is None:
                        raise ValueError(f'Row {number}: Branch Code must identify a branch in the selected catalog scope.')
                    assigned[target].append((number, cells))
            elif len(rows) * len(targets) > 20000:
                raise ValueError('This import would apply more than 20,000 branch rows. Split the spreadsheet into smaller files.')

            target_ids, products_by_branch, categories_by_branch, units, state_hash = load_scope_state(targets)
            context = {'branch': branch_id, 'scope': scope, 'user': session['user_id'], 'role': session['role'],
                       'file': hashlib.sha256(data).hexdigest(), 'mapping': mapping, 'mode': mode,
                       'create_categories': create_categories,
                       'auto_generate_codes': auto_generate_codes,
                       'state': state_hash}
            if commit and signed != context:
                db.session.rollback()
                return jsonify(success=False, message='Preview is stale or does not match this request. Preview again.'), 409

            preview = {'summary': dict.fromkeys(('create', 'update', 'skip', 'error'), 0), 'rows': []}
            warnings, plans = [], []
            matched_catalogs = defaultdict(set)
            delete_checker = lambda product: _delete_eligibility(product, db, models)
            skipped_sync_branches = []

            for branch in targets:
                branch_rows = rows if branch_column is None else assigned[branch.id]
                if not branch_rows:
                    if mode == 'sync' and branch_column is not None:
                        skipped_sync_branches.append(branch.name)
                    continue
                result, notices, changes, matches = _plan(
                    columns, mapping, branch_rows, products_by_branch[branch.id],
                    categories_by_branch[branch.id], units, mode, create_categories,
                    pictures, delete_checker=delete_checker,
                    auto_generate_codes=auto_generate_codes,
                )
                for number, catalog_id in matches.items():
                    matched_catalogs[number].add(catalog_id)
                for action, count in result['summary'].items():
                    preview['summary'][action] = preview['summary'].get(action, 0) + count
                if scope == 'all':
                    for row in result['rows']:
                        row['branch'] = branch.name
                preview['rows'].extend(result['rows'])
                warnings.extend(notices)
                plans.extend((branch.id, *change) for change in changes)

            if skipped_sync_branches:
                warnings.append('Full table sync skipped branches with no rows in this file: '
                                + ', '.join(skipped_sync_branches))
            if mode == 'sync' or 'action' in mapping:
                preview['summary'].setdefault('delete', 0)
            warnings = list(dict.fromkeys(warnings))
            if scope == 'all' and len(preview['rows']) > 500:
                priority = {'error': 0, 'delete': 1, 'update': 2, 'create': 3, 'skip': 4}
                preview['rows'].sort(key=lambda row: priority.get(row['action'], 5))
                preview['rows'] = preview['rows'][:500]
                warnings.insert(0, 'Showing the first 500 actions, with errors and changes first. Counts include every branch action.')
            if not pictures and data[:2] == b'PK' and _in_cell_pictures(data):
                warnings.append('Pictures placed inside cells are not supported. Paste each one as a '
                                'floating picture in its row, inside the mapped photo column.')
            if not commit:
                return jsonify(success=True, columns=columns, mapping=mapping, preview=preview,
                               warnings=warnings, preview_token=signer.dumps(context))
            if preview['summary']['error'] or not rows:
                db.session.rollback()
                return jsonify(success=False, message='Resolve every preview error before importing.',
                               columns=columns, mapping=mapping, preview=preview, warnings=warnings), 400
            if (preview['summary']['create'] + preview['summary']['update'] + preview['summary'].get('delete', 0)) == 0:
                db.session.rollback()
                return jsonify(success=False, message='No catalog changes to apply.'), 400

            before_snapshot = _capture_snapshot(targets, products_by_branch, categories_by_branch, units)
            branch_names = {b.id: b.name for b in targets}
            category_children = {(c.branch_id, c.parent_id, _norm(c.name)): c
                                 for categories in categories_by_branch.values() for c in categories}
            existing_catalogs = {b: {p.catalog_id for p in prods} for b, prods in products_by_branch.items()}
            new_catalogs = {}
            diff_items = []

            delete_plans = [p for p in plans if p[2] == 'delete']
            update_plans = [p for p in plans if p[2] == 'update']
            create_plans = [p for p in plans if p[2] == 'create']

            # 1. Execute deletes first so freed barcodes/SKUs are released cleanly.
            for target_id, number, action, existing, barcode, changes, category, photo, field_diffs in delete_plans:
                diff_items.append({
                    'action': 'delete',
                    'branch': branch_names.get(target_id, ''),
                    'product_id': existing.id,
                    'name': existing.name,
                    'barcode': existing.barcode or '',
                    'sku': existing.sku or '',
                    'product_code': getattr(existing, 'product_number', None) or '',
                    'product_number': getattr(existing, 'product_number', None) or '',
                    'price': _clean_number(existing.price),
                    'cost': _clean_number(existing.cost),
                })
                old_photo = _execute_product_delete(existing, db, models)
                if old_photo:
                    replaced.append(old_photo)
            if delete_plans:
                db.session.flush()

            # 2. Execute updates (handling cyclic barcode/SKU swaps safely).
            clear_colliding_unique_fields([
                (target_id, existing, changes)
                for target_id, number, action, existing, barcode, changes, category, photo, field_diffs in update_plans
            ])
            for target_id, number, action, existing, barcode, changes, category, photo, field_diffs in update_plans:
                if changes.get('category'):
                    cat_obj = ensure_category_path(target_id, changes['category'], category, category_children)
                    changes['category_id'] = cat_obj.id
                    changes['category'] = cat_obj.name
                if photo:
                    if photo not in stored:
                        with ZipFile(io.BytesIO(data)) as archive:
                            blob = archive.read(photo)
                        stored[photo] = models['save_product_image'](
                            FileStorage(io.BytesIO(blob), filename=posixpath.basename(photo)))
                    if existing.photo_filename:
                        replaced.append(existing.photo_filename)
                    changes['photo_filename'] = stored[photo]
                for key, value in changes.items():
                    setattr(existing, key, value)
                diff_items.append({
                    'action': 'update',
                    'branch': branch_names.get(target_id, ''),
                    'product_id': existing.id,
                    'name': existing.name,
                    'barcode': existing.barcode or '',
                    'sku': existing.sku or '',
                    'product_code': getattr(existing, 'product_number', None) or '',
                    'product_number': getattr(existing, 'product_number', None) or '',
                    'diffs': field_diffs,
                })
            if update_plans:
                db.session.flush()

            # 3. Execute creates.
            created_records = []
            for target_id, number, action, existing, barcode, changes, category, photo, field_diffs in create_plans:
                if changes.get('category'):
                    cat_obj = ensure_category_path(target_id, changes['category'], category, category_children)
                    changes['category_id'] = cat_obj.id
                    changes['category'] = cat_obj.name
                if photo:
                    if photo not in stored:
                        with ZipFile(io.BytesIO(data)) as archive:
                            blob = archive.read(photo)
                        stored[photo] = models['save_product_image'](
                            FileStorage(io.BytesIO(blob), filename=posixpath.basename(photo)))
                    changes['photo_filename'] = stored[photo]
                if scope == 'all' and branch_column is None:
                    # Warehouse transfers use the durable ID for barcode-less copies.
                    # Reuse a single unambiguous existing identity; never edit old IDs.
                    matches = matched_catalogs[number]
                    catalog_id = new_catalogs.get(number)
                    if catalog_id is None:
                        catalog_id = new_catalogs[number] = next(iter(matches)) if len(matches) == 1 else uuid.uuid4().hex
                    if catalog_id not in existing_catalogs.get(target_id, ()):
                        changes['catalog_id'] = catalog_id
                        existing_catalogs.setdefault(target_id, set()).add(catalog_id)
                product_obj = Product(branch_id=target_id, barcode=barcode or None, stock=0, **changes)
                db.session.add(product_obj)
                created_records.append((target_id, product_obj))
            if created_records:
                db.session.flush()
                for target_id, product_obj in created_records:
                    diff_items.append({
                        'action': 'create',
                        'branch': branch_names.get(target_id, ''),
                        'product_id': product_obj.id,
                        'name': product_obj.name,
                        'barcode': product_obj.barcode or '',
                        'sku': product_obj.sku or '',
                        'product_code': getattr(product_obj, 'product_number', None) or '',
                        'product_number': getattr(product_obj, 'product_number', None) or '',
                        'price': _clean_number(product_obj.price),
                        'cost': _clean_number(product_obj.cost),
                    })

            # 4. Record atomic version-control commit with before/after snapshots.
            _, after_products, after_categories, after_units, _ = load_scope_state(targets)
            after_snapshot = _capture_snapshot(targets, after_products, after_categories, after_units)
            commit_summary = {
                'create': preview['summary'].get('create', 0),
                'update': preview['summary'].get('update', 0),
                'delete': preview['summary'].get('delete', 0),
                'skip': preview['summary'].get('skip', 0),
            }
            raw_note = (request.form.get('commit_message') or '').strip()
            parts = []
            if commit_summary['create']:
                parts.append(f"+{commit_summary['create']} new")
            if commit_summary['update']:
                parts.append(f"~{commit_summary['update']} updated")
            if commit_summary['delete']:
                parts.append(f"-{commit_summary['delete']} deleted")
            default_note = 'Catalog import (' + (', '.join(parts) or 'no changes') + ')'
            commit_row = record_catalog_commit(
                scope=scope,
                commit_branch_id=(branch_id if scope == 'current' else None),
                target_ids=target_ids,
                kind='import',
                message=(raw_note[:200] if raw_note else default_note),
                source_filename=posixpath.basename(upload.filename.replace('\\', '/')),
                summary=commit_summary,
                diff_items=diff_items,
                before_snap=before_snapshot,
                after_snap=after_snapshot,
            )

            db.session.commit()
            for name in dict.fromkeys(replaced):
                drop_photo_if_unused(name)
            return jsonify(
                success=True,
                summary=preview['summary'],
                warnings=warnings,
                commit=serialize_commit(commit_row, branch_names),
            )
        except RuntimeError as error:
            db.session.rollback()
            discard_photos()
            return jsonify(success=False, message=f'Catalog changed or a product became protected ({error}). Preview again.'), 409
        except (ValueError, json.JSONDecodeError) as error:
            db.session.rollback()
            discard_photos()
            return jsonify(success=False, message=str(error)), 400
        except (IntegrityError, OperationalError):
            db.session.rollback()
            discard_photos()
            return jsonify(success=False, message='Catalog changed or is busy. Preview again.'), 409
        except Exception:
            db.session.rollback()
            discard_photos()
            raise

    @app.post('/api/products/import/preview')
    @authorized
    def product_import_preview(branch_id):
        return handle(branch_id)

    @app.post('/api/products/import/commit')
    @authorized
    def product_import_commit(branch_id):
        return handle(branch_id, commit=True)

    # ==================== Mini Version Control Endpoints ====================

    def _load_accessible_commit(commit_id, branch_id):
        commit_row = db.session.get(CatalogCommit, commit_id)
        if commit_row is None:
            return None, None, (jsonify(success=False, message='Catalog commit not found'), 404)
        try:
            target_ids = json.loads(commit_row.target_branch_ids_json or '[]')
        except (TypeError, ValueError):
            target_ids = []
        if commit_row.scope == 'current' and commit_row.branch_id != branch_id:
            return None, None, (jsonify(success=False, message='Switch to this commit\'s branch to view or restore it.'), 403)
        if commit_row.scope == 'all' and branch_id not in target_ids:
            # Active manager/boss can still inspect all-branch commits when working in all-branches scope,
            # provided every target branch still exists.
            pass
        return commit_row, target_ids, None

    @app.get('/api/products/import/commits')
    @authorized
    def list_catalog_commits(branch_id):
        scope = request.args.get('catalog_scope', 'current')
        if scope not in ('current', 'all'):
            return jsonify(success=False, message='Invalid catalog scope'), 400
        if scope == 'all':
            commits = CatalogCommit.query.order_by(CatalogCommit.id.desc()).limit(CATALOG_COMMIT_RETENTION * 2).all()
        else:
            candidates = (CatalogCommit.query
                          .filter(db.or_(
                              db.and_(CatalogCommit.scope == 'current', CatalogCommit.branch_id == branch_id),
                              CatalogCommit.scope == 'all',
                          ))
                          .order_by(CatalogCommit.id.desc())
                          .limit(CATALOG_COMMIT_RETENTION * 2)
                          .all())
            commits = []
            for item in candidates:
                if item.scope == 'current':
                    commits.append(item)
                else:
                    try:
                        ids = json.loads(item.target_branch_ids_json or '[]')
                    except (TypeError, ValueError):
                        ids = []
                    if branch_id in ids:
                        commits.append(item)
                if len(commits) >= CATALOG_COMMIT_RETENTION:
                    break
        all_branch_ids = set()
        for item in commits:
            try:
                all_branch_ids.update(json.loads(item.target_branch_ids_json or '[]'))
            except (TypeError, ValueError):
                pass
        branch_names = {
            row.id: row.name
            for row in db.session.query(Branch.id, Branch.name).filter(Branch.id.in_(all_branch_ids)).all()
        } if all_branch_ids else {}
        return jsonify(
            success=True,
            commits=[serialize_commit(item, branch_names) for item in commits],
            retention_limit=CATALOG_COMMIT_RETENTION,
            min_guaranteed_commits=MIN_GUARANTEED_COMMITS,
        )

    @app.get('/api/products/import/commits/<int:commit_id>')
    @authorized
    def get_catalog_commit(branch_id, commit_id):
        commit_row, target_ids, error = _load_accessible_commit(commit_id, branch_id)
        if error:
            return error
        diff_items = _unpack_json(commit_row.diff_blob, default=[]) or []
        before_snap = _unpack_json(commit_row.before_snapshot_blob, default={}) or {}
        after_snap = _unpack_json(commit_row.after_snapshot_blob, default={}) or {}
        before_count = sum(len(b.get('products') or []) for b in (before_snap.get('branches') or {}).values())
        after_count = sum(len(b.get('products') or []) for b in (after_snap.get('branches') or {}).values())
        payload = serialize_commit(commit_row)
        payload['diff'] = diff_items
        payload['before_count'] = before_count
        payload['after_count'] = after_count
        return jsonify(success=True, commit=payload)

    @app.get('/api/products/import/commits/<int:commit_id>/export')
    @authorized
    def export_catalog_commit_excel(branch_id, commit_id):
        commit_row, target_ids, error = _load_accessible_commit(commit_id, branch_id)
        if error:
            return error
        target = request.args.get('target', 'after')
        if target not in ('after', 'before'):
            return jsonify(success=False, message='target must be after or before'), 400
        blob = commit_row.after_snapshot_blob if target == 'after' else commit_row.before_snapshot_blob
        snap = _unpack_json(blob, default={}) or {}
        branches_map = snap.get('branches') or {}
        include_branch = commit_row.scope == 'all' or len(branches_map) > 1
        records = []
        for branch_key in sorted(branches_map, key=lambda k: int(k) if str(k).isdigit() else 0):
            branch_data = branches_map[branch_key]
            b_code = branch_data.get('code') or ''
            products = sorted(branch_data.get('products') or [], key=lambda p: ((p.get('name') or '').casefold(), p.get('id') or 0))
            for item in products:
                rec = dict(item)
                rec['branch_code'] = b_code
                records.append(rec)
        output = _build_catalog_workbook(records, include_branch=include_branch)
        download_name = f'catalog_commit_{commit_row.commit_hash}_{target}.xlsx'
        return send_file(output, as_attachment=True, download_name=download_name,
                         mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

    def handle_restore(branch_id, commit_id, commit=False):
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

            commit_row, target_ids, error = _load_accessible_commit(commit_id, branch_id)
            if error:
                if commit:
                    db.session.rollback()
                return error

            targets = Branch.query.filter(Branch.id.in_(target_ids), Branch.is_active.is_(True)).order_by(Branch.id).all()
            if len(targets) != len(set(target_ids)):
                if commit:
                    db.session.rollback()
                return jsonify(success=False, message='One or more branches in this commit are no longer active.'), 409

            _, products_by_branch, categories_by_branch, units, state_hash = load_scope_state(targets)
            context = {
                'commit_id': commit_row.id,
                'commit_hash': commit_row.commit_hash,
                'target': target,
                'branch': branch_id,
                'user': session['user_id'],
                'role': session['role'],
                'state': state_hash,
            }
            if commit and signed != context:
                db.session.rollback()
                return jsonify(success=False, message='Catalog changed since restore preview. Preview restore again.'), 409

            snap_blob = commit_row.after_snapshot_blob if target == 'after' else commit_row.before_snapshot_blob
            target_snapshot = _unpack_json(snap_blob, default={}) or {}
            delete_checker = lambda product: _delete_eligibility(product, db, models)
            preview, warnings, restore_plans = _plan_restore(
                target_snapshot, targets, products_by_branch, categories_by_branch,
                units, app.config.get('UPLOAD_FOLDER'), delete_checker,
            )
            branch_names = {b.id: b.name for b in targets}
            if not commit:
                return jsonify(
                    success=True,
                    commit=serialize_commit(commit_row, branch_names),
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
                return jsonify(success=False, message='Catalog already matches this version.'), 400

            before_snapshot = _capture_snapshot(targets, products_by_branch, categories_by_branch, units)
            category_children = {(c.branch_id, c.parent_id, _norm(c.name)): c
                                 for categories in categories_by_branch.values() for c in categories}
            diff_items = []
            deleted_photos = []

            delete_plans = [p for p in restore_plans if p[1] == 'delete']
            update_plans = [p for p in restore_plans if p[1] == 'update']
            create_plans = [p for p in restore_plans if p[1] == 'create']

            # 1. Remove products created after the target version (re-verifying safety inside write lock).
            for target_id, action, existing, snap, changes, target_cat, field_diffs in delete_plans:
                diff_items.append({
                    'action': 'delete',
                    'branch': branch_names.get(target_id, ''),
                    'product_id': existing.id,
                    'name': existing.name,
                    'barcode': existing.barcode or '',
                    'sku': existing.sku or '',
                    'product_code': getattr(existing, 'product_number', None) or '',
                    'product_number': getattr(existing, 'product_number', None) or '',
                    'price': _clean_number(existing.price),
                    'cost': _clean_number(existing.cost),
                })
                old_photo = _execute_product_delete(existing, db, models)
                if old_photo:
                    deleted_photos.append(old_photo)
            if delete_plans:
                db.session.flush()

            # 2. Restore catalog fields on existing products (live stock preserved!).
            clear_colliding_unique_fields([
                (target_id, existing, changes)
                for target_id, action, existing, snap, changes, target_cat, field_diffs in update_plans
            ])
            for target_id, action, existing, snap, changes, target_cat, field_diffs in update_plans:
                if 'category' in changes:
                    if changes['category']:
                        cat_obj = ensure_category_path(target_id, changes['category'], target_cat, category_children)
                        changes['category_id'] = cat_obj.id
                        changes['category'] = cat_obj.name
                    else:
                        changes['category_id'] = None
                        changes['category'] = None
                for key, value in changes.items():
                    setattr(existing, key, value)
                diff_items.append({
                    'action': 'update',
                    'branch': branch_names.get(target_id, ''),
                    'product_id': existing.id,
                    'name': existing.name,
                    'barcode': existing.barcode or '',
                    'sku': existing.sku or '',
                    'product_code': getattr(existing, 'product_number', None) or '',
                    'product_number': getattr(existing, 'product_number', None) or '',
                    'diffs': field_diffs,
                })
            if update_plans:
                db.session.flush()

            # 3. Recreate deleted products from snapshot (stock starts at zero).
            recreated = []
            for target_id, action, existing, snap, changes, target_cat, field_diffs in create_plans:
                if changes.get('category'):
                    cat_obj = ensure_category_path(target_id, changes['category'], target_cat, category_children)
                    changes['category_id'] = cat_obj.id
                    changes['category'] = cat_obj.name
                else:
                    changes['category_id'] = None
                    changes['category'] = None
                product_obj = Product(branch_id=target_id, stock=0, **changes)
                db.session.add(product_obj)
                recreated.append((target_id, product_obj))
            if recreated:
                db.session.flush()
                for target_id, product_obj in recreated:
                    diff_items.append({
                        'action': 'create',
                        'branch': branch_names.get(target_id, ''),
                        'product_id': product_obj.id,
                        'name': product_obj.name,
                        'barcode': product_obj.barcode or '',
                        'sku': product_obj.sku or '',
                        'product_code': getattr(product_obj, 'product_number', None) or '',
                        'product_number': getattr(product_obj, 'product_number', None) or '',
                        'price': _clean_number(product_obj.price),
                        'cost': _clean_number(product_obj.cost),
                    })

            _, after_products, after_categories, after_units, _ = load_scope_state(targets)
            after_snapshot = _capture_snapshot(targets, after_products, after_categories, after_units)
            rollback_summary = {
                'create': preview['summary']['create'],
                'update': preview['summary']['update'],
                'delete': preview['summary']['delete'],
                'skip': preview['summary']['skip'],
                'protected': preview['summary']['protected'],
            }
            raw_note = str(body.get('commit_message') or '').strip()
            action_verb = 'Undo' if target == 'before' else 'Rollback to'
            default_note = f'{action_verb} #{commit_row.commit_hash} ({commit_row.message})'
            new_commit = record_catalog_commit(
                scope=commit_row.scope,
                commit_branch_id=commit_row.branch_id,
                target_ids=target_ids,
                kind='rollback',
                message=(raw_note[:200] if raw_note else default_note[:200]),
                source_filename=f'rollback:{commit_row.commit_hash}:{target}',
                summary=rollback_summary,
                diff_items=diff_items,
                before_snap=before_snapshot,
                after_snap=after_snapshot,
            )
            db.session.commit()
            for name in dict.fromkeys(deleted_photos):
                drop_photo_if_unused(name)
            return jsonify(
                success=True,
                summary=rollback_summary,
                warnings=warnings,
                commit=serialize_commit(new_commit, branch_names),
            )
        except RuntimeError as error:
            db.session.rollback()
            return jsonify(success=False, message=f'A product became protected during restore ({error}). Preview again.'), 409
        except ValueError as error:
            db.session.rollback()
            return jsonify(success=False, message=str(error)), 400
        except (IntegrityError, OperationalError):
            db.session.rollback()
            return jsonify(success=False, message='Catalog changed or is busy during restore. Preview again.'), 409
        except Exception:
            db.session.rollback()
            raise

    @app.post('/api/products/import/commits/<int:commit_id>/restore/preview')
    @authorized
    def preview_catalog_commit_restore(branch_id, commit_id):
        return handle_restore(branch_id, commit_id, commit=False)

    @app.post('/api/products/import/commits/<int:commit_id>/restore/commit')
    @authorized
    def commit_catalog_commit_restore(branch_id, commit_id):
        return handle_restore(branch_id, commit_id, commit=True)
