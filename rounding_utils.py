"""Currency and tax rounding rules shared across checkout, returns, receipts, and accounting.

All monetary calculations use exact Decimal / integer-cent arithmetic so Python
and the browser POS frontend always agree to the exact minor unit (0.01),
including for offline checkout sync and MyanMyanPay payment verification.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Mapping, Sequence


MONEY_QUANT = Decimal('0.01')

ROUNDING_INCREMENTS = (0, 1, 5, 10, 50, 100, 500, 1000)
ROUNDING_MODES = ('nearest', 'up', 'down')
ROUNDING_TARGETS = ('total', 'tax')
ROUNDING_APPLY_TO = ('all', 'cash_only')

DEFAULT_ROUNDING_SETTINGS: dict[str, Any] = {
    'increment': 0,
    'mode': 'nearest',
    'target': 'total',
    'apply_to': 'all',
}


def _to_money(value: Any) -> Decimal:
    if value is None or value == '':
        return Decimal('0.00')
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal('0.00')
    if not dec.is_finite():
        return Decimal('0.00')
    return dec.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def _to_cents(value: Any) -> int:
    return int((_to_money(value) * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def _from_cents(cents: int) -> Decimal:
    return (Decimal(int(cents)) / Decimal('100')).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def normalize_rounding_settings(
    raw: Mapping[str, Any] | None,
    *,
    strict: bool = True,
) -> dict[str, Any]:
    """Validate and normalize a rounding settings mapping.

    When ``strict=True`` (used by ``PUT /api/settings``), unknown or invalid
    fields raise ``ValueError``. When ``strict=False`` (read paths / legacy
    storage), invalid values fall back cleanly to defaults.
    """
    if raw is None:
        return dict(DEFAULT_ROUNDING_SETTINGS)
    if not isinstance(raw, Mapping):
        if strict:
            raise ValueError('Invalid rounding settings')
        return dict(DEFAULT_ROUNDING_SETTINGS)

    raw_inc = raw.get('increment', DEFAULT_ROUNDING_SETTINGS['increment'])
    if isinstance(raw_inc, bool):
        if strict:
            raise ValueError('Invalid rounding increment')
        increment = DEFAULT_ROUNDING_SETTINGS['increment']
    else:
        try:
            inc_dec = Decimal(str(raw_inc).strip())
            if not inc_dec.is_finite() or inc_dec != inc_dec.to_integral_value():
                raise ValueError()
            increment = int(inc_dec)
        except (InvalidOperation, ValueError, TypeError):
            if strict:
                raise ValueError('Invalid rounding increment') from None
            increment = DEFAULT_ROUNDING_SETTINGS['increment']
    if increment not in ROUNDING_INCREMENTS:
        if strict:
            allowed = ', '.join(str(x) for x in ROUNDING_INCREMENTS)
            raise ValueError(f'Rounding increment must be one of: {allowed}')
        increment = DEFAULT_ROUNDING_SETTINGS['increment']

    mode = str(raw.get('mode', DEFAULT_ROUNDING_SETTINGS['mode']) or '').strip().lower()
    if mode not in ROUNDING_MODES:
        if strict:
            raise ValueError('Rounding rule must be nearest, up, or down')
        mode = DEFAULT_ROUNDING_SETTINGS['mode']

    target = str(raw.get('target', DEFAULT_ROUNDING_SETTINGS['target']) or '').strip().lower()
    if target not in ROUNDING_TARGETS:
        if strict:
            raise ValueError('Rounding target must be total or tax')
        target = DEFAULT_ROUNDING_SETTINGS['target']

    apply_to = str(raw.get('apply_to', DEFAULT_ROUNDING_SETTINGS['apply_to']) or '').strip().lower()
    if apply_to not in ROUNDING_APPLY_TO:
        if strict:
            raise ValueError('Rounding payment scope must be all or cash_only')
        apply_to = DEFAULT_ROUNDING_SETTINGS['apply_to']

    return {
        'increment': increment,
        'mode': mode,
        'target': target,
        'apply_to': apply_to,
    }


def should_apply_rounding(
    settings: Mapping[str, Any] | None,
    payment_method: str | None = 'cash',
) -> bool:
    """Return True if rounding is enabled and applies to ``payment_method``."""
    cfg = normalize_rounding_settings(settings, strict=False)
    if cfg['increment'] <= 0:
        return False
    if cfg['apply_to'] == 'cash_only':
        return str(payment_method or '').strip().lower() == 'cash'
    return True


def round_cents_to_increment(cents: int, increment: int, mode: str = 'nearest') -> int:
    """Round an integer-cent value to a whole-currency ``increment``.

    Matches the JavaScript frontend implementation bit-for-bit:
    - ``nearest``: half-up (away from zero on exact midpoints, e.g. 25 -> 50)
    - ``up``: always round away from zero to the next multiple
    - ``down``: always truncate toward zero to the previous multiple
    """
    step = int(increment or 0)
    if step <= 0 or cents == 0:
        return int(cents)
    step_cents = step * 100
    sign = -1 if cents < 0 else 1
    mag = abs(int(cents))
    rem = mag % step_cents
    if rem == 0:
        return sign * mag
    if mode == 'up':
        return sign * (mag + (step_cents - rem))
    if mode == 'down':
        return sign * (mag - rem)
    # Default: nearest (half-up)
    if rem * 2 >= step_cents:
        return sign * (mag + (step_cents - rem))
    return sign * (mag - rem)


def round_to_increment(amount: Any, increment: int, mode: str = 'nearest') -> Decimal:
    """Round a monetary value to ``increment`` whole currency units."""
    cents = _to_cents(amount)
    return _from_cents(round_cents_to_increment(cents, increment, mode))


def allocate_rounded_tax(
    rounded_tax: Any,
    raw_item_taxes: Sequence[Any],
) -> list[Decimal]:
    """Allocate a rounded sale-level tax across taxed line items.

    Tax-exempt items (raw tax <= 0) stay 0.00. Remaining cents are distributed
    by largest remainder in line order so ``sum(allocated) == rounded_tax``.
    """
    target_cents = max(_to_cents(rounded_tax), 0)
    weights = [max(_to_cents(t), 0) for t in raw_item_taxes]
    weight_sum = sum(weights)
    if not weights:
        return []
    if target_cents == 0 or weight_sum == 0:
        return [Decimal('0.00')] * len(weights)

    parts = [target_cents * w // weight_sum for w in weights]
    remainder = target_cents - sum(parts)
    if remainder > 0:
        order = sorted(
            (i for i, w in enumerate(weights) if w > 0),
            key=lambda i: (-(target_cents * weights[i] % weight_sum), i),
        )
        for idx in order[:remainder]:
            parts[idx] += 1
    return [_from_cents(c) for c in parts]


def compute_sale_rounding(
    *,
    subtotal: Any,
    raw_tax: Any,
    delivery_fee: Any = Decimal('0.00'),
    coupon_discount: Any = Decimal('0.00'),
    payment_method: str | None = 'cash',
    settings: Mapping[str, Any] | None = None,
    item_taxes: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Compute final sale tax, rounding adjustment, and collectible total.

    Invariant guaranteed in all modes:
        subtotal + tax + delivery_fee - coupon_discount + rounding_adjustment == total
    (when ``subtotal + tax + delivery_fee >= coupon_discount``; coupon is clamped
    to the pre-coupon total so totals are never negative).
    """
    cfg = normalize_rounding_settings(settings, strict=False)
    subtotal_dec = _to_money(subtotal)
    raw_tax_dec = _to_money(raw_tax)
    delivery_dec = _to_money(delivery_fee)
    coupon_dec = _to_money(coupon_discount)
    quantized_items = [_to_money(t) for t in item_taxes] if item_taxes is not None else None

    active = should_apply_rounding(cfg, payment_method)

    if active and cfg['target'] == 'tax':
        raw_pre_coupon = (subtotal_dec + raw_tax_dec + delivery_dec).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        raw_unrounded_total = max((raw_pre_coupon - min(coupon_dec, raw_pre_coupon)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP), Decimal('0.00'))
        tax_dec = round_to_increment(raw_tax_dec, cfg['increment'], cfg['mode'])
        if quantized_items is not None:
            allocated_items = allocate_rounded_tax(tax_dec, quantized_items)
        else:
            allocated_items = None
        pre_coupon = (subtotal_dec + tax_dec + delivery_dec).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        effective_coupon = min(coupon_dec, pre_coupon)
        total_dec = max((pre_coupon - effective_coupon).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP), Decimal('0.00'))
        return {
            'applied': True,
            'target': 'tax',
            'raw_tax': raw_tax_dec,
            'tax': tax_dec,
            'item_taxes': allocated_items,
            'coupon_discount': effective_coupon,
            'unrounded_total': raw_unrounded_total,
            'total': total_dec,
            'rounding_adjustment': Decimal('0.00'),
        }

    tax_dec = raw_tax_dec
    pre_coupon = (subtotal_dec + tax_dec + delivery_dec).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    effective_coupon = min(coupon_dec, pre_coupon)
    unrounded_total = max((pre_coupon - effective_coupon).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP), Decimal('0.00'))

    if active and cfg['target'] == 'total':
        total_dec = round_to_increment(unrounded_total, cfg['increment'], cfg['mode'])
        rounding_adj = (total_dec - unrounded_total).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    else:
        total_dec = unrounded_total
        rounding_adj = Decimal('0.00')

    return {
        'applied': active,
        'target': cfg['target'],
        'raw_tax': raw_tax_dec,
        'tax': tax_dec,
        'item_taxes': quantized_items,
        'coupon_discount': effective_coupon,
        'unrounded_total': unrounded_total,
        'total': total_dec,
        'rounding_adjustment': rounding_adj,
    }


def build_rounding_details(
    rounding_result: Mapping[str, Any],
    settings: Mapping[str, Any] | None,
    payment_method: str | None = 'cash',
) -> dict[str, Any]:
    """Build an immutable historical audit record of how rounding was calculated.

    Stored inside ``Sale.receipt_snapshot`` so managers and owners can review
    the exact rule and before/after figures even if store settings change later.
    """
    cfg = normalize_rounding_settings(settings, strict=False)
    raw_tax = _to_money(rounding_result.get('raw_tax'))
    final_tax = _to_money(rounding_result.get('tax'))
    tax_delta = (final_tax - raw_tax).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    unrounded_total = _to_money(rounding_result.get('unrounded_total'))
    final_total = _to_money(rounding_result.get('total'))
    rounding_adj = _to_money(rounding_result.get('rounding_adjustment'))
    return {
        'applied': bool(rounding_result.get('applied')),
        'increment': cfg['increment'],
        'mode': cfg['mode'],
        'target': cfg['target'],
        'apply_to': cfg['apply_to'],
        'payment_method': str(payment_method or 'cash').strip().lower(),
        'raw_tax': raw_tax,
        'final_tax': final_tax,
        'tax_rounding_delta': tax_delta,
        'unrounded_total': unrounded_total,
        'rounding_adjustment': rounding_adj,
        'final_total': final_total,
    }
