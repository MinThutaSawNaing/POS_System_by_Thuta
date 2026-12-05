"""Bounded keyset pagination and search primitives for Accounting APIs.

No application import or database side effects. All list endpoints serve at most
ACCOUNTING_PAGE_SIZE (120) rows per page using signed, scope-bound opaque
cursors with zero OFFSET and zero full-table COUNT(*) scans.
"""

import base64
from datetime import date as Date
import hashlib
import hmac
import json
import re

from flask import current_app, request, session


ACCOUNTING_PAGE_SIZE = 120
_IDENTITY_FIELDS = frozenset({'pos_user_id', 'pos_role', 'pos_branch_id'})


def bounded_page_size(error_cls, default=ACCOUNTING_PAGE_SIZE, maximum=ACCOUNTING_PAGE_SIZE):
    raw = request.args.get('per_page')
    if raw is None or raw == '':
        return default
    if not re.fullmatch(r'[1-9][0-9]{0,8}', raw):
        raise error_cls('Invalid per_page')
    return min(int(raw), maximum)


def prefix_pattern(value):
    """Treat user wildcards literally; leading wildcards defeat B-tree search."""
    return value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'


def search_query(error_cls, maximum=120):
    raw = request.args.get('q')
    if raw is None:
        return ''
    if not isinstance(raw, str) or len(raw) > maximum or any(not ch.isprintable() for ch in raw):
        raise error_cls(f'Search must be printable text of at most {maximum} characters')
    return raw.strip()


def _cursor_scope():
    filters = sorted(
        (key, value)
        for key, value in request.args.items(multi=True)
        if key not in ('cursor', 'page') and key not in _IDENTITY_FIELDS
    )
    payload = [request.path, session.get('user_id'), session.get('branch_id'), filters]
    return hashlib.sha256(
        json.dumps(payload, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    ).hexdigest()


def _cursor_signature(data):
    secret = str(current_app.secret_key or '').encode('utf-8')
    return hmac.new(secret, data, hashlib.sha256).hexdigest()


def encode_cursor(values):
    encoded_values = [v.isoformat() if isinstance(v, Date) else v for v in values]
    data = json.dumps([encoded_values, _cursor_scope()], separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    return base64.urlsafe_b64encode(data).decode('ascii').rstrip('=') + '.' + _cursor_signature(data)


def decode_cursor(schema, error_cls):
    """Verify and decode a signed cursor matching `schema` (tuple of 'int'|'date'|'str')."""
    raw = request.args.get('cursor')
    if not raw:
        return None
    if len(raw) > 1024:
        raise error_cls('Invalid cursor')
    try:
        encoded, signature = raw.split('.', 1)
        data = base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4))
        if not hmac.compare_digest(signature, _cursor_signature(data)):
            raise ValueError()
        values, scope = json.loads(data.decode('utf-8'))
        if scope != _cursor_scope() or not isinstance(values, list) or len(values) != len(schema):
            raise ValueError()
        parsed = []
        for value, kind in zip(values, schema):
            if kind == 'int':
                if type(value) is not int or value < 0:
                    raise ValueError()
                parsed.append(value)
            elif kind == 'date':
                if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
                    raise ValueError()
                parsed.append(Date.fromisoformat(value))
            elif kind == 'str':
                if not isinstance(value, str) or len(value) > 256:
                    raise ValueError()
                parsed.append(value)
            else:
                raise ValueError()
        return tuple(parsed)
    except (ValueError, TypeError, UnicodeError):
        raise error_cls('Invalid cursor or changed filters; restart from the first page') from None


def seek_desc_id(query, id_col, size, cursor_id=None):
    if cursor_id is not None:
        query = query.filter(id_col < cursor_id)
    rows = query.order_by(None).order_by(id_col.desc()).limit(size + 1).all()
    more = len(rows) > size
    return rows[:size], more


def seek_asc_id(query, id_col, size, cursor_id=None):
    if cursor_id is not None:
        query = query.filter(id_col > cursor_id)
    rows = query.order_by(None).order_by(id_col.asc()).limit(size + 1).all()
    more = len(rows) > size
    return rows[:size], more


def seek_desc_pair(make_query, primary_col, secondary_col, size, cursor_pair=None,
                   *, min_primary=None, max_primary=None):
    """Two-step exact B-tree seek for (primary DESC, secondary DESC).

    Avoids SQLite scanning an entire day's rows on row-value comparisons when
    the secondary column is an INTEGER PRIMARY KEY (rowid alias).
    """
    if cursor_pair is None:
        query = make_query()
        if min_primary is not None:
            query = query.filter(primary_col >= min_primary)
        if max_primary is not None:
            query = query.filter(primary_col <= max_primary)
        rows = query.order_by(primary_col.desc(), secondary_col.desc()).limit(size + 1).all()
    else:
        p_val, s_val = cursor_pair
        rows = []
        if (min_primary is None or p_val >= min_primary) and (max_primary is None or p_val <= max_primary):
            rows = (
                make_query()
                .filter(primary_col == p_val, secondary_col < s_val)
                .order_by(primary_col.desc(), secondary_col.desc())
                .limit(size + 1)
                .all()
            )
        if len(rows) < size + 1:
            remaining = (size + 1) - len(rows)
            q2 = make_query().filter(primary_col < p_val)
            if min_primary is not None:
                q2 = q2.filter(primary_col >= min_primary)
            if max_primary is not None:
                q2 = q2.filter(primary_col <= max_primary)
            rows.extend(q2.order_by(primary_col.desc(), secondary_col.desc()).limit(remaining).all())
    more = len(rows) > size
    return rows[:size], more


def seek_asc_pair(make_query, primary_col, secondary_col, size, cursor_pair=None):
    """Two-step exact B-tree seek for (primary ASC, secondary ASC)."""
    if cursor_pair is None:
        rows = make_query().order_by(primary_col.asc(), secondary_col.asc()).limit(size + 1).all()
    else:
        p_val, s_val = cursor_pair
        rows = (
            make_query()
            .filter(primary_col == p_val, secondary_col > s_val)
            .order_by(primary_col.asc(), secondary_col.asc())
            .limit(size + 1)
            .all()
        )
        if len(rows) < size + 1:
            remaining = (size + 1) - len(rows)
            rows.extend(
                make_query()
                .filter(primary_col > p_val)
                .order_by(primary_col.asc(), secondary_col.asc())
                .limit(remaining)
                .all()
            )
    more = len(rows) > size
    return rows[:size], more


def seek_prefix_asc(make_query, text_col, id_col, pattern, size, cursor_pair=None):
    """Exact covering-index seek for COLLATE NOCASE prefix searches (zero temp B-tree)."""
    collated = text_col.collate('NOCASE')
    if cursor_pair is None:
        rows = (
            make_query()
            .filter(text_col.like(pattern, escape='\\'))
            .order_by(collated.asc(), id_col.asc())
            .limit(size + 1)
            .all()
        )
    else:
        last_text, last_id = cursor_pair
        rows = (
            make_query()
            .filter(text_col.like(pattern, escape='\\'), collated == last_text, id_col > last_id)
            .order_by(collated.asc(), id_col.asc())
            .limit(size + 1)
            .all()
        )
        if len(rows) < size + 1:
            remaining = (size + 1) - len(rows)
            rows.extend(
                make_query()
                .filter(text_col.like(pattern, escape='\\'), collated > last_text)
                .order_by(collated.asc(), id_col.asc())
                .limit(remaining)
                .all()
            )
    more = len(rows) > size
    return rows[:size], more


def page_response(items, per_page, has_more, next_cursor_values, **extra):
    payload = {
        'items': items,
        'per_page': per_page,
        'has_more': bool(has_more),
        'next_cursor': encode_cursor(next_cursor_values) if has_more and next_cursor_values is not None else None,
    }
    payload.update(extra)
    return payload
