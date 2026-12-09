"""Cashier shift management and cash-drawer reconciliation service.

Provides atomic shift open/close operations, live and closed financial metric
calculation using exact Decimal arithmetic, and role-scoped shift queries.
"""

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import pytz
from sqlalchemy import or_, text
from sqlalchemy.exc import IntegrityError, OperationalError


CENT = Decimal('0.01')
MAX_MONEY = Decimal('999999999999.99')
SHIFT_TIMEZONE = pytz.timezone('Asia/Yangon')


class ShiftError(Exception):
    def __init__(self, message, status=400, code=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


def _to_money(value, label, *, allow_none=False):
    if value is None or value == '':
        if allow_none:
            return None
        return Decimal('0.00')
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise ShiftError(f'{label} must be a valid non-negative number', 400)
    if isinstance(value, str) and len(value.strip()) > 64:
        raise ShiftError(f'{label} is too large', 400)
    try:
        dec = Decimal(str(value).strip() if isinstance(value, str) else str(value))
    except (InvalidOperation, ValueError):
        raise ShiftError(f'{label} must be a valid non-negative number', 400) from None
    if not dec.is_finite():
        raise ShiftError(f'{label} must be a finite number', 400)
    if dec < Decimal('0.00') or dec > MAX_MONEY:
        raise ShiftError(f'{label} must be between 0 and {MAX_MONEY}', 400)
    return dec.quantize(CENT, rounding=ROUND_HALF_UP)


def _dec(value):
    if value is None:
        return Decimal('0.00')
    try:
        d = Decimal(str(value))
        if not d.is_finite():
            return Decimal('0.00')
        return d.quantize(CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return Decimal('0.00')


def _clean_notes(value, label):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ShiftError(f'{label} must be text', 400)
    cleaned = value.strip()
    if len(cleaned) > 300:
        raise ShiftError(f'{label} must be 300 characters or fewer', 400)
    return cleaned or None


def _local_dt(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = pytz.utc.localize(dt)
    return dt.astimezone(SHIFT_TIMEZONE)


def _day_utc_bounds(raw_date):
    if not raw_date:
        return None
    try:
        day = datetime.strptime(raw_date.strip(), '%Y-%m-%d')
    except ValueError:
        raise ShiftError('Invalid date format; expected YYYY-MM-DD', 400) from None
    local_start = SHIFT_TIMEZONE.localize(day)
    local_end = SHIFT_TIMEZONE.localize(day + timedelta(days=1))
    start_utc = local_start.astimezone(pytz.utc).replace(tzinfo=None)
    end_utc = local_end.astimezone(pytz.utc).replace(tzinfo=None)
    return start_utc, end_utc


def generate_shift_number(db, CashierShift):
    """Generate a readable, unique shift number like SHF-20261208-0001."""
    today = datetime.now(SHIFT_TIMEZONE).strftime('%Y%m%d')
    prefix = f'SHF-{today}-'
    latest = (
        db.session.query(CashierShift.shift_number)
        .filter(CashierShift.shift_number.like(f'{prefix}%'))
        .order_by(CashierShift.id.desc())
        .first()
    )
    seq = 1
    if latest and latest[0]:
        tail = latest[0][len(prefix):]
        if tail.isdigit():
            seq = int(tail) + 1
    while True:
        candidate = f'{prefix}{seq:04d}'
        exists = db.session.query(CashierShift.id).filter_by(shift_number=candidate).first()
        if not exists:
            return candidate
        seq += 1


def get_active_shift(db, CashierShift, user_id, branch_id=None):
    """Return the user's currently open shift, optionally scoped to branch_id."""
    if not user_id:
        return None
    query = db.session.query(CashierShift).filter_by(user_id=user_id, status='open')
    if branch_id is not None:
        query = query.filter_by(branch_id=branch_id)
    return query.order_by(CashierShift.opened_at.desc(), CashierShift.id.desc()).first()


def _parse_breakdown(raw):
    if not raw:
        return None
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except (TypeError, ValueError):
        return None


def _cash_sale_change(sale_total, cash_received, refund_amount):
    """Return exact cash change given for a cash sale, falling back to cash_received - total."""
    recorded = _dec(refund_amount)
    if recorded > Decimal('0.00'):
        return recorded
    if cash_received is not None:
        cash_in = _dec(cash_received)
        total = _dec(sale_total)
        if cash_in > total:
            return (cash_in - total).quantize(CENT, rounding=ROUND_HALF_UP)
    return Decimal('0.00')


def compute_shift_metrics(db, models, shift):
    """Compute exact financial totals for a shift from linked sales and returns."""
    Sale = models['Sale']
    ReturnExchange = models['ReturnExchange']

    sales = (
        db.session.query(Sale)
        .filter(Sale.shift_id == shift.id)
        .order_by(Sale.date.desc(), Sale.id.desc())
        .all()
    )
    workflows = (
        db.session.query(ReturnExchange)
        .filter(ReturnExchange.shift_id == shift.id)
        .order_by(ReturnExchange.created_at.desc(), ReturnExchange.id.desc())
        .all()
    )

    payment_totals = {
        'cash': Decimal('0.00'),
        'credit_card': Decimal('0.00'),
        'debit_card': Decimal('0.00'),
        'mobile_payment': Decimal('0.00'),
        'debt': Decimal('0.00'),
        'other': Decimal('0.00'),
    }

    sales_count = 0
    total_sales = Decimal('0.00')
    cash_sales = Decimal('0.00')
    non_cash_sales = Decimal('0.00')
    cash_received_total = Decimal('0.00')
    change_given_total = Decimal('0.00')

    for sale in sales:
        method = (sale.payment_method or 'cash').strip().lower()
        # Exchange adjustment sales are settled via ReturnExchange collected/refund amounts.
        if method == 'exchange':
            continue
        sales_count += 1
        sale_total = _dec(sale.total)
        total_sales += sale_total

        if method == 'split_payment':
            breakdown = _parse_breakdown(sale.payment_breakdown)
            if breakdown:
                for sub_method, sub_amount in breakdown.items():
                    key = str(sub_method or '').strip().lower()
                    amt = _dec(sub_amount)
                    if key == 'cash':
                        cash_sales += amt
                        cash_received_total += amt
                        payment_totals['cash'] += amt
                    elif key in payment_totals:
                        non_cash_sales += amt
                        payment_totals[key] += amt
                    else:
                        non_cash_sales += amt
                        payment_totals['other'] += amt
            else:
                non_cash_sales += sale_total
                payment_totals['other'] += sale_total
        elif method == 'cash':
            cash_sales += sale_total
            sale_cash_in = _dec(sale.cash_received) if sale.cash_received is not None else sale_total
            sale_change = _cash_sale_change(sale_total, sale.cash_received, sale.refund_amount)
            cash_received_total += sale_cash_in
            change_given_total += sale_change
            payment_totals['cash'] += sale_total
        elif method in ('credit_card', 'card'):
            non_cash_sales += sale_total
            payment_totals['credit_card'] += sale_total
        elif method == 'debit_card':
            non_cash_sales += sale_total
            payment_totals['debit_card'] += sale_total
        elif method in ('mobile_payment', 'mobile', 'mmqr'):
            non_cash_sales += sale_total
            payment_totals['mobile_payment'] += sale_total
        elif method == 'debt':
            non_cash_sales += sale_total
            payment_totals['debt'] += sale_total
        else:
            non_cash_sales += sale_total
            payment_totals['other'] += sale_total

    returns_count = len(workflows)
    cash_refunds = Decimal('0.00')
    non_cash_refunds = Decimal('0.00')
    cash_collected = Decimal('0.00')
    non_cash_collected = Decimal('0.00')

    for wf in workflows:
        settlement = (wf.settlement_method or 'cash').strip().lower()
        refund = _dec(wf.refund_amount)
        collected = _dec(wf.collected_amount)
        if settlement == 'cash':
            cash_refunds += refund
            cash_collected += collected
        else:
            non_cash_refunds += refund
            non_cash_collected += collected

    opening_cash = _dec(shift.opening_cash)
    total_refunds = cash_refunds + non_cash_refunds
    total_collected = cash_collected + non_cash_collected
    expected_cash = (opening_cash + cash_sales + cash_collected - cash_refunds).quantize(
        CENT, rounding=ROUND_HALF_UP
    )
    closing_cash = _dec(shift.closing_cash) if shift.closing_cash is not None else None
    cash_variance = (
        (closing_cash - expected_cash).quantize(CENT, rounding=ROUND_HALF_UP)
        if closing_cash is not None else None
    )

    return {
        'sales': sales,
        'workflows': workflows,
        'sales_count': sales_count,
        'returns_count': returns_count,
        'opening_cash': opening_cash,
        'total_sales': total_sales,
        'cash_sales_total': cash_sales,
        'non_cash_sales_total': non_cash_sales,
        'cash_received_total': cash_received_total,
        'change_given_total': change_given_total,
        'cash_refunds_total': cash_refunds,
        'non_cash_refunds_total': non_cash_refunds,
        'refunds_total': total_refunds,
        'cash_collected_total': cash_collected,
        'non_cash_collected_total': non_cash_collected,
        'collected_total': total_collected,
        'expected_cash': expected_cash,
        'closing_cash': closing_cash,
        'cash_variance': cash_variance,
        'payment_breakdown': {k: float(v) for k, v in payment_totals.items()},
    }


def serialize_shift(db, models, shift, *, include_transactions=False,
                    user_map=None, branch_map=None, blind=False,
                    workflow_totals_map=None, sale_cash_map=None):
    """Serialize a CashierShift with live or finalized financial metrics.

    When ``blind=True`` (used for a cashier's own open shift before physical
    cash submission), all sales totals, expected drawer cash, payment
    breakdowns, and transaction lists are withheld server-side so the cashier
    must count real-life physical cash before seeing the shift report.
    """
    User = models['User']
    Branch = models['Branch']

    if user_map is not None:
        owner = user_map.get(shift.user_id)
        closer = user_map.get(shift.closed_by_user_id) if shift.closed_by_user_id else None
    else:
        owner = db.session.get(User, shift.user_id) if shift.user_id else None
        closer = db.session.get(User, shift.closed_by_user_id) if shift.closed_by_user_id else None

    if branch_map is not None:
        branch = branch_map.get(shift.branch_id)
    else:
        branch = db.session.get(Branch, shift.branch_id) if shift.branch_id else None

    opened_local = _local_dt(shift.opened_at)
    closed_local = _local_dt(shift.closed_at)
    end_ref = shift.closed_at or datetime.utcnow()
    duration_seconds = max(0, int((end_ref - shift.opened_at).total_seconds())) if shift.opened_at else 0

    is_closed = shift.status == 'closed'
    is_blind = bool(blind and not is_closed)

    if is_blind:
        return {
            'id': shift.id,
            'shift_number': shift.shift_number,
            'user_id': shift.user_id,
            'username': owner.username if owner else 'Unknown',
            'user_role': owner.role if owner else None,
            'branch_id': shift.branch_id,
            'branch_name': branch.name if branch else None,
            'status': shift.status,
            'report_unlocked': False,
            'opened_at': shift.opened_at.isoformat() if shift.opened_at else None,
            'opened_at_local': opened_local.strftime('%Y-%m-%d %H:%M:%S') if opened_local else None,
            'closed_at': None,
            'closed_at_local': None,
            'closed_by_user_id': None,
            'closed_by_username': None,
            'duration_seconds': duration_seconds,
            'opening_cash': float(_dec(shift.opening_cash)),
            'expected_cash': None,
            'closing_cash': None,
            'cash_variance': None,
            'has_gap': False,
            'sales_count': None,
            'returns_count': None,
            'total_sales': None,
            'cash_sales_total': None,
            'non_cash_sales_total': None,
            'cash_received_total': None,
            'change_given_total': None,
            'cash_refunds_total': None,
            'non_cash_refunds_total': None,
            'refunds_total': None,
            'cash_collected_total': None,
            'non_cash_collected_total': None,
            'collected_total': None,
            'payment_breakdown': None,
            'opening_notes': shift.opening_notes,
            'closing_notes': shift.closing_notes,
        }

    if is_closed and not include_transactions:
        opening_cash = float(_dec(shift.opening_cash))
        expected_cash = float(_dec(shift.expected_cash)) if shift.expected_cash is not None else opening_cash
        closing_cash = float(_dec(shift.closing_cash)) if shift.closing_cash is not None else None
        cash_variance = float(_dec(shift.cash_variance)) if shift.cash_variance is not None else None
        has_gap = bool(cash_variance is not None and abs(cash_variance) >= 0.005)
        total_refunds = float(_dec(shift.refunds_total))
        wf_stats = workflow_totals_map.get(shift.id) if workflow_totals_map is not None else None
        if wf_stats is not None:
            returns_count = wf_stats['returns_count']
            cash_refunds_total = float(wf_stats['cash_refunds'])
            non_cash_refunds_total = float(wf_stats['non_cash_refunds'])
            cash_collected_total = float(wf_stats['cash_collected'])
            non_cash_collected_total = float(wf_stats['non_cash_collected'])
            collected_total = float(wf_stats['cash_collected'] + wf_stats['non_cash_collected'])
        else:
            returns_count = 0
            cash_refunds_total = total_refunds
            non_cash_refunds_total = 0.0
            cash_collected_total = 0.0
            non_cash_collected_total = 0.0
            collected_total = 0.0
        sale_cash_stats = sale_cash_map.get(shift.id) if sale_cash_map is not None else None
        cash_received_total = float(sale_cash_stats['cash_received']) if sale_cash_stats is not None else float(_dec(shift.cash_sales_total))
        change_given_total = float(sale_cash_stats['change_given']) if sale_cash_stats is not None else 0.0
        return {
            'id': shift.id,
            'shift_number': shift.shift_number,
            'user_id': shift.user_id,
            'username': owner.username if owner else 'Unknown',
            'user_role': owner.role if owner else None,
            'branch_id': shift.branch_id,
            'branch_name': branch.name if branch else None,
            'status': shift.status,
            'report_unlocked': True,
            'opened_at': shift.opened_at.isoformat() if shift.opened_at else None,
            'opened_at_local': opened_local.strftime('%Y-%m-%d %H:%M:%S') if opened_local else None,
            'closed_at': shift.closed_at.isoformat() if shift.closed_at else None,
            'closed_at_local': closed_local.strftime('%Y-%m-%d %H:%M:%S') if closed_local else None,
            'closed_by_user_id': shift.closed_by_user_id,
            'closed_by_username': closer.username if closer else None,
            'duration_seconds': duration_seconds,
            'opening_cash': opening_cash,
            'expected_cash': expected_cash,
            'closing_cash': closing_cash,
            'cash_variance': cash_variance,
            'has_gap': has_gap,
            'sales_count': int(shift.sales_count or 0),
            'returns_count': returns_count,
            'total_sales': float(_dec(shift.total_sales)),
            'cash_sales_total': float(_dec(shift.cash_sales_total)),
            'non_cash_sales_total': float(_dec(shift.non_cash_sales_total)),
            'cash_received_total': cash_received_total,
            'change_given_total': change_given_total,
            'cash_refunds_total': cash_refunds_total,
            'non_cash_refunds_total': non_cash_refunds_total,
            'refunds_total': total_refunds,
            'cash_collected_total': cash_collected_total,
            'non_cash_collected_total': non_cash_collected_total,
            'collected_total': collected_total,
            'payment_breakdown': None,
            'opening_notes': shift.opening_notes,
            'closing_notes': shift.closing_notes,
        }

    metrics = compute_shift_metrics(db, models, shift)

    expected_cash = (
        float(_dec(shift.expected_cash))
        if is_closed and shift.expected_cash is not None
        else float(metrics['expected_cash'])
    )
    closing_cash = float(_dec(shift.closing_cash)) if shift.closing_cash is not None else None
    cash_variance = (
        float(_dec(shift.cash_variance))
        if is_closed and shift.cash_variance is not None
        else (float(metrics['cash_variance']) if metrics['cash_variance'] is not None else None)
    )
    has_gap = bool(is_closed and cash_variance is not None and abs(cash_variance) >= 0.005)
    sales_count = int(shift.sales_count) if is_closed and shift.sales_count is not None else metrics['sales_count']
    total_sales = float(_dec(shift.total_sales)) if is_closed and shift.total_sales is not None else float(metrics['total_sales'])
    cash_sales_total = float(_dec(shift.cash_sales_total)) if is_closed and shift.cash_sales_total is not None else float(metrics['cash_sales_total'])
    non_cash_sales_total = float(_dec(shift.non_cash_sales_total)) if is_closed and shift.non_cash_sales_total is not None else float(metrics['non_cash_sales_total'])
    refunds_total = float(_dec(shift.refunds_total)) if is_closed and shift.refunds_total is not None else float(metrics['refunds_total'])

    payload = {
        'id': shift.id,
        'shift_number': shift.shift_number,
        'user_id': shift.user_id,
        'username': owner.username if owner else 'Unknown',
        'user_role': owner.role if owner else None,
        'branch_id': shift.branch_id,
        'branch_name': branch.name if branch else None,
        'status': shift.status,
        'report_unlocked': True,
        'opened_at': shift.opened_at.isoformat() if shift.opened_at else None,
        'opened_at_local': opened_local.strftime('%Y-%m-%d %H:%M:%S') if opened_local else None,
        'closed_at': shift.closed_at.isoformat() if shift.closed_at else None,
        'closed_at_local': closed_local.strftime('%Y-%m-%d %H:%M:%S') if closed_local else None,
        'closed_by_user_id': shift.closed_by_user_id,
        'closed_by_username': closer.username if closer else None,
        'duration_seconds': duration_seconds,
        'opening_cash': float(metrics['opening_cash']),
        'expected_cash': expected_cash,
        'closing_cash': closing_cash,
        'cash_variance': cash_variance,
        'has_gap': has_gap,
        'sales_count': sales_count,
        'returns_count': metrics['returns_count'],
        'total_sales': total_sales,
        'cash_sales_total': cash_sales_total,
        'non_cash_sales_total': non_cash_sales_total,
        'cash_received_total': float(metrics['cash_received_total']),
        'change_given_total': float(metrics['change_given_total']),
        'cash_refunds_total': float(metrics['cash_refunds_total']),
        'non_cash_refunds_total': float(metrics['non_cash_refunds_total']),
        'refunds_total': refunds_total,
        'cash_collected_total': float(metrics['cash_collected_total']),
        'non_cash_collected_total': float(metrics['non_cash_collected_total']),
        'collected_total': float(metrics['collected_total']),
        'payment_breakdown': metrics['payment_breakdown'],
        'opening_notes': shift.opening_notes,
        'closing_notes': shift.closing_notes,
    }

    if include_transactions:
        payload['sales'] = [
            {
                'transaction_id': s.transaction_id,
                'date': s.date.isoformat() if s.date else None,
                'date_local': s.date.strftime('%Y-%m-%d %H:%M:%S') if s.date else None,
                'total': float(_dec(s.total)),
                'tax': float(_dec(s.tax)),
                'cash_received': float(_dec(s.cash_received)) if s.cash_received is not None else None,
                'change_given': float(
                    _cash_sale_change(s.total, s.cash_received, s.refund_amount)
                    if (s.payment_method or 'cash').strip().lower() == 'cash'
                    else _dec(s.refund_amount)
                ),
                'payment_method': s.payment_method,
                'payment_breakdown': _parse_breakdown(s.payment_breakdown),
            }
            for s in metrics['sales']
            if (s.payment_method or '').strip().lower() != 'exchange'
        ]
        payload['returns'] = [
            {
                'workflow_id': wf.workflow_id,
                'mode': wf.mode,
                'created_at': wf.created_at.isoformat() if wf.created_at else None,
                'created_at_local': _local_dt(wf.created_at).strftime('%Y-%m-%d %H:%M:%S') if wf.created_at else None,
                'return_total': float(_dec(wf.return_total)),
                'exchange_total': float(_dec(wf.exchange_total)),
                'refund_amount': float(_dec(wf.refund_amount)),
                'collected_amount': float(_dec(wf.collected_amount)),
                'settlement_method': wf.settlement_method,
            }
            for wf in metrics['workflows']
        ]

    return payload


def open_shift(db, models, *, user_id, branch_id, data, actor_role=None):
    """Open a new cashier shift for the user in the active branch."""
    CashierShift = models['CashierShift']
    User = models['User']
    Branch = models['Branch']

    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ShiftError('Request body must be a JSON object', 400)

    opening_cash = _to_money(data.get('opening_cash', 0), 'Opening cash')
    opening_notes = _clean_notes(data.get('opening_notes'), 'Opening notes')

    try:
        if db.engine.dialect.name == 'sqlite':
            db.session.rollback()
            db.session.execute(text('BEGIN IMMEDIATE'))

        user = db.session.get(User, user_id)
        if not user:
            raise ShiftError('User not found', 401)
        branch = db.session.get(Branch, branch_id) if branch_id else None
        if not branch or not branch.is_active:
            raise ShiftError('An active branch is required to start a shift', 403)

        existing = get_active_shift(db, CashierShift, user_id)
        if existing is not None:
            if existing.branch_id != branch.id:
                other_branch = db.session.get(Branch, existing.branch_id)
                branch_label = other_branch.name if other_branch else f'Branch #{existing.branch_id}'
                raise ShiftError(
                    f'You already have an open shift ({existing.shift_number}) in {branch_label}. '
                    f'Switch to {branch_label} and close it before starting a new shift.',
                    409,
                    code='shift_already_open',
                )
            raise ShiftError(
                f'You already have an open shift ({existing.shift_number}). Close it before starting a new one.',
                409,
                code='shift_already_open',
            )

        shift = CashierShift(
            shift_number=generate_shift_number(db, CashierShift),
            user_id=user.id,
            branch_id=branch.id,
            status='open',
            opened_at=datetime.utcnow(),
            opening_cash=float(opening_cash),
            opening_notes=opening_notes,
        )
        db.session.add(shift)
        db.session.flush()
        db.session.commit()
        effective_role = actor_role or user.role
        return serialize_shift(
            db, models, shift,
            include_transactions=(effective_role != 'cashier'),
            blind=(effective_role == 'cashier'),
        )
    except ShiftError:
        db.session.rollback()
        raise
    except IntegrityError:
        db.session.rollback()
        raise ShiftError(
            'You already have an open shift. Close it before starting a new one.',
            409,
            code='shift_already_open',
        ) from None
    except OperationalError:
        db.session.rollback()
        raise ShiftError('Database is busy; please try starting your shift again.', 503) from None


def close_shift(db, models, *, shift_id, actor_user_id, actor_role, branch_id, data):
    """Close an open shift with counted closing cash and frozen reconciliation."""
    CashierShift = models['CashierShift']

    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ShiftError('Request body must be a JSON object', 400)

    if 'closing_cash' not in data or data.get('closing_cash') in (None, ''):
        raise ShiftError('Counted closing cash is required to end a shift', 400)

    closing_cash = _to_money(data.get('closing_cash'), 'Closing cash')
    closing_notes = _clean_notes(data.get('closing_notes'), 'Closing notes')

    try:
        if db.engine.dialect.name == 'sqlite':
            db.session.rollback()
            db.session.execute(text('BEGIN IMMEDIATE'))

        shift = db.session.get(CashierShift, shift_id)
        if not shift:
            raise ShiftError('Shift not found', 404)

        is_admin = actor_role in ('manager', 'boss')
        if not is_admin:
            if shift.user_id != actor_user_id or shift.branch_id != branch_id:
                raise ShiftError('Shift not found', 404)
        else:
            if branch_id and shift.branch_id != branch_id and actor_role != 'boss':
                raise ShiftError('Shift not found in current branch', 404)

        if shift.status != 'open':
            raise ShiftError('This shift is already closed', 409, code='shift_already_closed')

        metrics = compute_shift_metrics(db, models, shift)
        expected_cash = metrics['expected_cash']
        variance = (closing_cash - expected_cash).quantize(CENT, rounding=ROUND_HALF_UP)

        shift.status = 'closed'
        shift.closed_at = datetime.utcnow()
        shift.closed_by_user_id = actor_user_id
        shift.expected_cash = float(expected_cash)
        shift.closing_cash = float(closing_cash)
        shift.cash_variance = float(variance)
        shift.sales_count = metrics['sales_count']
        shift.total_sales = float(metrics['total_sales'])
        shift.cash_sales_total = float(metrics['cash_sales_total'])
        shift.non_cash_sales_total = float(metrics['non_cash_sales_total'])
        shift.refunds_total = float(metrics['refunds_total'])
        shift.closing_notes = closing_notes

        db.session.commit()
        return serialize_shift(db, models, shift, include_transactions=True)
    except ShiftError:
        db.session.rollback()
        raise
    except OperationalError:
        db.session.rollback()
        raise ShiftError('Database is busy; please try ending the shift again.', 503) from None


def list_shifts(db, models, *, actor_user_id, actor_role, branch_id, args):
    """List paginated shifts with role-appropriate visibility and summary counts."""
    CashierShift = models['CashierShift']
    User = models['User']
    Branch = models['Branch']

    page = max(args.get('page', 1, type=int) or 1, 1)
    per_page = max(1, min(args.get('per_page', 20, type=int) or 20, 100))
    status = (args.get('status') or '').strip().lower()
    q = (args.get('q') or '').strip()
    raw_start = (args.get('start') or '').strip()
    raw_end = (args.get('end') or '').strip()
    scope = (args.get('scope') or 'current').strip().lower()

    if status and status not in ('open', 'closed'):
        raise ShiftError('Invalid status filter; expected open or closed', 400)

    is_admin = actor_role in ('manager', 'boss')
    query = db.session.query(CashierShift)

    if not is_admin:
        query = query.filter(
            CashierShift.user_id == actor_user_id,
            CashierShift.branch_id == branch_id,
        )
    else:
        if scope != 'all' and branch_id is not None:
            query = query.filter(CashierShift.branch_id == branch_id)
        raw_user_id = (args.get('user_id') or '').strip()
        if raw_user_id:
            if not raw_user_id.isdigit():
                raise ShiftError('Invalid user filter', 400)
            query = query.filter(CashierShift.user_id == int(raw_user_id))

    base_scope_query = query

    if status:
        query = query.filter(CashierShift.status == status)

    start_utc = None
    end_utc = None
    if raw_start:
        start_utc, _ = _day_utc_bounds(raw_start)
    if raw_end:
        _, end_utc = _day_utc_bounds(raw_end)
    if start_utc and end_utc and start_utc >= end_utc:
        raise ShiftError('Start date must not be after end date', 400)
    if start_utc:
        query = query.filter(CashierShift.opened_at >= start_utc)
    if end_utc:
        query = query.filter(CashierShift.opened_at < end_utc)

    if q:
        like_q = f'%{q}%'
        query = query.outerjoin(User, User.id == CashierShift.user_id).filter(
            or_(
                CashierShift.shift_number.ilike(like_q),
                User.username.ilike(like_q),
                CashierShift.opening_notes.ilike(like_q),
                CashierShift.closing_notes.ilike(like_q),
            )
        )

    total = query.count()
    total_pages = max(1, (total + per_page - 1) // per_page)
    rows = (
        query.order_by(
            # Show open shifts first, then most recently opened
            (CashierShift.status == 'open').desc(),
            CashierShift.opened_at.desc(),
            CashierShift.id.desc(),
        )
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    user_ids = {r.user_id for r in rows if r.user_id} | {
        r.closed_by_user_id for r in rows if r.closed_by_user_id
    }
    branch_ids = {r.branch_id for r in rows if r.branch_id}
    user_map = {
        u.id: u for u in db.session.query(User).filter(User.id.in_(user_ids)).all()
    } if user_ids else {}
    branch_map = {
        b.id: b for b in db.session.query(Branch).filter(Branch.id.in_(branch_ids)).all()
    } if branch_ids else {}

    open_count = base_scope_query.filter(CashierShift.status == 'open').count()
    closed_count = base_scope_query.filter(CashierShift.status == 'closed').count()
    today_str = datetime.now(SHIFT_TIMEZONE).strftime('%Y-%m-%d')
    today_start, today_end = _day_utc_bounds(today_str)
    today_count = base_scope_query.filter(
        CashierShift.opened_at >= today_start,
        CashierShift.opened_at < today_end,
    ).count()

    closed_ids = [r.id for r in rows if r.status == 'closed']
    workflow_totals_map = {}
    sale_cash_map = {}
    if closed_ids:
        ReturnExchange = models['ReturnExchange']
        Sale = models['Sale']
        for sid in closed_ids:
            workflow_totals_map[sid] = {
                'returns_count': 0,
                'cash_refunds': Decimal('0.00'),
                'non_cash_refunds': Decimal('0.00'),
                'cash_collected': Decimal('0.00'),
                'non_cash_collected': Decimal('0.00'),
            }
            sale_cash_map[sid] = {
                'cash_received': Decimal('0.00'),
                'change_given': Decimal('0.00'),
            }
        wf_rows = (
            db.session.query(
                ReturnExchange.shift_id,
                ReturnExchange.settlement_method,
                ReturnExchange.refund_amount,
                ReturnExchange.collected_amount,
            )
            .filter(ReturnExchange.shift_id.in_(closed_ids))
            .all()
        )
        for sid, settlement, refund, collected in wf_rows:
            bucket = workflow_totals_map[sid]
            bucket['returns_count'] += 1
            if (settlement or 'cash').strip().lower() == 'cash':
                bucket['cash_refunds'] += _dec(refund)
                bucket['cash_collected'] += _dec(collected)
            else:
                bucket['non_cash_refunds'] += _dec(refund)
                bucket['non_cash_collected'] += _dec(collected)
        sale_rows = (
            db.session.query(
                Sale.shift_id,
                Sale.payment_method,
                Sale.total,
                Sale.cash_received,
                Sale.refund_amount,
                Sale.payment_breakdown,
            )
            .filter(Sale.shift_id.in_(closed_ids))
            .all()
        )
        for sid, method, total_val, cash_in, change_val, breakdown_raw in sale_rows:
            m_norm = (method or 'cash').strip().lower()
            bucket = sale_cash_map[sid]
            if m_norm == 'cash':
                bucket['cash_received'] += _dec(cash_in) if cash_in is not None else _dec(total_val)
                bucket['change_given'] += _cash_sale_change(total_val, cash_in, change_val)
            elif m_norm == 'split_payment':
                bd = _parse_breakdown(breakdown_raw) or {}
                if 'cash' in bd:
                    bucket['cash_received'] += _dec(bd['cash'])

    return {
        'items': [
            serialize_shift(
                db, models, row,
                user_map=user_map,
                branch_map=branch_map,
                blind=(actor_role == 'cashier' and row.status == 'open'),
                workflow_totals_map=workflow_totals_map,
                sale_cash_map=sale_cash_map,
            )
            for row in rows
        ],
        'page': page,
        'per_page': per_page,
        'total': total,
        'total_pages': total_pages,
        'summary': {
            'open_count': open_count,
            'closed_count': closed_count,
            'today_count': today_count,
            'total_count': open_count + closed_count,
        },
    }


def update_shift_note(db, models, *, shift_id, actor_user_id, actor_role, branch_id, data):
    """Allow the shift owner (or a manager/boss) to save a review/gap note on a closed shift."""
    CashierShift = models['CashierShift']

    if data is None or not isinstance(data, dict):
        raise ShiftError('Request body must be a JSON object', 400)

    raw_note = data.get('closing_notes') if 'closing_notes' in data else data.get('note')
    cleaned_note = _clean_notes(raw_note, 'Review note')

    try:
        if db.engine.dialect.name == 'sqlite':
            db.session.rollback()
            db.session.execute(text('BEGIN IMMEDIATE'))

        shift = db.session.get(CashierShift, shift_id)
        if not shift:
            raise ShiftError('Shift not found', 404)

        is_admin = actor_role in ('manager', 'boss')
        if not is_admin:
            if shift.user_id != actor_user_id or shift.branch_id != branch_id:
                raise ShiftError('Shift not found', 404)
        else:
            if branch_id and shift.branch_id != branch_id and actor_role != 'boss':
                raise ShiftError('Shift not found in current branch', 404)

        if shift.status != 'closed':
            raise ShiftError(
                'Submit your counted physical cash to close the shift before saving a gap review note',
                409,
                code='shift_still_open',
            )

        shift.closing_notes = cleaned_note
        db.session.commit()
        return serialize_shift(db, models, shift, include_transactions=True, blind=False)
    except ShiftError:
        db.session.rollback()
        raise
    except OperationalError:
        db.session.rollback()
        raise ShiftError('Database is busy; please try saving the note again.', 503) from None


def get_today_cashier_report(db, models, *, user_id, role, branch_id):
    """Return today's shift report payload for a cashier (blind until physical cash is counted)."""
    CashierShift = models['CashierShift']
    User = models['User']
    Branch = models['Branch']

    now_local = datetime.now(SHIFT_TIMEZONE)
    today_str = now_local.strftime('%Y-%m-%d')
    today_label = now_local.strftime('%A, %d %B %Y')
    today_start, today_end = _day_utc_bounds(today_str)

    user = db.session.get(User, user_id)
    branch = db.session.get(Branch, branch_id) if branch_id else None
    user_map = {user.id: user} if user else {}
    branch_map = {branch.id: branch} if branch else {}

    active_shift = get_active_shift(db, CashierShift, user_id, branch_id)

    closed_today_rows = (
        db.session.query(CashierShift)
        .filter(
            CashierShift.user_id == user_id,
            CashierShift.branch_id == branch_id,
            CashierShift.status == 'closed',
            or_(
                (CashierShift.opened_at >= today_start) & (CashierShift.opened_at < today_end),
                (CashierShift.closed_at >= today_start) & (CashierShift.closed_at < today_end),
            ),
        )
        .order_by(CashierShift.closed_at.desc(), CashierShift.id.desc())
        .all()
    )

    closer_ids = {r.closed_by_user_id for r in closed_today_rows if r.closed_by_user_id and r.closed_by_user_id not in user_map}
    if closer_ids:
        for u in db.session.query(User).filter(User.id.in_(closer_ids)).all():
            user_map[u.id] = u

    blind_active = (role == 'cashier')
    serialized_active = (
        serialize_shift(
            db, models, active_shift,
            include_transactions=not blind_active,
            user_map=user_map,
            branch_map=branch_map,
            blind=blind_active,
        )
        if active_shift is not None else None
    )

    closed_reports = [
        serialize_shift(
            db, models, row,
            include_transactions=True,
            user_map=user_map,
            branch_map=branch_map,
            blind=False,
        )
        for row in closed_today_rows
    ]

    return {
        'success': True,
        'today_date': today_str,
        'today_label': today_label,
        'timezone': 'Asia/Yangon',
        'cashier_username': user.username if user else 'Unknown',
        'branch_id': branch_id,
        'branch_name': branch.name if branch else None,
        'active_shift': serialized_active,
        'closed_shifts_today': closed_reports,
        'latest_closed_shift': closed_reports[0] if closed_reports else None,
        'report_hidden': bool(serialized_active is not None and not serialized_active.get('report_unlocked')),
    }


def _to_yangon_naive(dt):
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(SHIFT_TIMEZONE).replace(tzinfo=None)
    return dt


def backfill_unlinked_shift_records(db, models):
    """Link existing unlinked sales and returns that occurred during a shift window.

    Idempotent startup migration: only touches rows with ``shift_id IS NULL``
    whose timestamp falls inside a matching shift's active window.
    """
    CashierShift = models['CashierShift']
    Sale = models['Sale']
    ReturnExchange = models['ReturnExchange']

    shifts = (
        db.session.query(CashierShift)
        .order_by(CashierShift.opened_at.asc(), CashierShift.id.asc())
        .all()
    )
    if not shifts:
        return {'sales_linked': 0, 'returns_linked': 0, 'closed_shifts_updated': 0}

    earliest_utc = min(s.opened_at for s in shifts if s.opened_at is not None)
    earliest_local = _local_dt(earliest_utc).replace(tzinfo=None)

    shift_windows = []
    shift_by_id = {}
    for s in shifts:
        if s.opened_at is None:
            continue
        opened_local = _local_dt(s.opened_at).replace(tzinfo=None)
        closed_local = _local_dt(s.closed_at).replace(tzinfo=None) if s.closed_at else None
        shift_windows.append((s, opened_local, closed_local))
        shift_by_id[s.id] = s

    touched_closed_ids = set()
    sales_linked = 0
    returns_linked = 0

    unlinked_sales = (
        db.session.query(Sale)
        .filter(Sale.shift_id.is_(None), Sale.date >= earliest_local)
        .all()
    )
    for sale in unlinked_sales:
        sale_local = _to_yangon_naive(sale.date)
        if sale_local is None:
            continue
        for s, opened_local, closed_local in shift_windows:
            if s.user_id != sale.user_id or s.branch_id != sale.branch_id:
                continue
            if sale_local >= opened_local and (closed_local is None or sale_local <= closed_local):
                sale.shift_id = s.id
                sales_linked += 1
                if s.status == 'closed':
                    touched_closed_ids.add(s.id)
                break

    if sales_linked:
        db.session.flush()

    unlinked_returns = (
        db.session.query(ReturnExchange)
        .filter(ReturnExchange.shift_id.is_(None), ReturnExchange.created_at >= earliest_utc)
        .all()
    )
    for wf in unlinked_returns:
        wf_utc = wf.created_at
        if wf_utc is None:
            continue
        if wf_utc.tzinfo is not None:
            wf_utc = wf_utc.astimezone(pytz.utc).replace(tzinfo=None)
        orig_sale = db.session.get(Sale, wf.original_sale_id) if wf.original_sale_id else None
        wf_branch_id = orig_sale.branch_id if orig_sale else None

        matched = None
        for s, _, _ in shift_windows:
            if wf_branch_id is not None and s.branch_id != wf_branch_id:
                continue
            if s.user_id == wf.user_id and wf_utc >= s.opened_at and (s.closed_at is None or wf_utc <= s.closed_at):
                matched = s
                break

        if matched is None and orig_sale and orig_sale.shift_id:
            sale_shift = shift_by_id.get(orig_sale.shift_id)
            if (
                sale_shift is not None
                and wf_utc >= sale_shift.opened_at
                and (sale_shift.closed_at is None or wf_utc <= sale_shift.closed_at)
            ):
                matched = sale_shift

        if matched is not None:
            wf.shift_id = matched.id
            returns_linked += 1
            if wf.adjustment_sale_id:
                adj = db.session.get(Sale, wf.adjustment_sale_id)
                if adj is not None and adj.shift_id is None:
                    adj.shift_id = matched.id
            if matched.status == 'closed':
                touched_closed_ids.add(matched.id)

    if touched_closed_ids:
        db.session.flush()
        for sid in touched_closed_ids:
            s = shift_by_id[sid]
            metrics = compute_shift_metrics(db, models, s)
            s.sales_count = metrics['sales_count']
            s.total_sales = float(metrics['total_sales'])
            s.cash_sales_total = float(metrics['cash_sales_total'])
            s.non_cash_sales_total = float(metrics['non_cash_sales_total'])
            s.refunds_total = float(metrics['refunds_total'])
            s.expected_cash = float(metrics['expected_cash'])
            if s.closing_cash is not None:
                closing_dec = _dec(s.closing_cash)
                s.cash_variance = float((closing_dec - metrics['expected_cash']).quantize(CENT, rounding=ROUND_HALF_UP))

    if sales_linked or returns_linked:
        db.session.commit()

    return {
        'sales_linked': sales_linked,
        'returns_linked': returns_linked,
        'closed_shifts_updated': len(touched_closed_ids),
    }
