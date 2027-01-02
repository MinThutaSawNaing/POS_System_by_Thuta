from flask import Flask, render_template, request, jsonify, session, redirect, url_for, make_response, send_from_directory, send_file, has_request_context, Response, stream_with_context
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from datetime import datetime, timedelta
import os
import re
import uuid
import io
import copy
import json
import time
import struct
import hmac
import html
import math
import random
import threading
from sqlalchemy import inspect, text, func, event, or_, and_, case, select, union_all
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session as SQLAlchemySession, aliased, defer, joinedload, selectinload
from checkout_recovery import (
    CheckoutValidationError, validate_checkout, checkout_fingerprint, finite_amount,
)
from inventory_paging import (
    InventoryQueryError, bounded_integer, prefix_pattern, cursor_rows,
    export_rows, bounded_search_ids, EXPORT_ROW_LIMIT, ORDER_LINE_LIMIT,
)
from catalog_differences import (
    DIFFERENCE_FILTERS, compare_catalogs, difference_result_label,
    filter_differences, missing_counts,
)
import shift_operations
from shift_operations import ShiftError
from rounding_utils import (
    DEFAULT_ROUNDING_SETTINGS,
    ROUNDING_APPLY_TO,
    ROUNDING_INCREMENTS,
    ROUNDING_MODES,
    ROUNDING_TARGETS,
    build_rounding_details,
    compute_sale_rounding,
    normalize_rounding_settings,
)
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.lib import colors
import pandas as pd
from reportlab.graphics.barcode import createBarcodeDrawing
from receipt import (
    DEFAULT_DELIVERY_PAYMENT_STATUS,
    DEFAULT_RECEIPT_BRAND_NAME,
    DEFAULT_RECEIPT_FOOTER,
    DEFAULT_RECEIPT_PAPER_SIZE,
    DELIVERY_PAYMENT_LABELS,
    DELIVERY_PAYMENT_PAID,
    RECEIPT_PAPER_OPTIONS,
    build_delivery_slip_view,
    build_receipt_snapshot,
    build_receipt_view,
    build_return_exchange_view,
    detect_receipt_logo_extension,
    normalize_delivery_payment_status,
    normalize_receipt_identity,
    normalize_receipt_paper_size,
    parse_receipt_bool,
)
from po_template import (
    PO_MAX_ELEMENTS,
    PO_TEMPLATE_LOGO_SETTING,
    PO_TEMPLATE_SETTING,
    PO_TEMPLATE_TOKENS,
    PurchaseOrderTemplateHeader,
    draw_po_continuation,
    draw_po_template_footer,
    draw_po_template_logo,
    normalize_po_template,
    po_template_page_size,
    purchase_invoice_body,
    purchase_order_body,
    stock_verification_body,
)
from reports import (
    LOW_STOCK_THRESHOLD,
    build_catalog_differences_report,
    build_delivery_performance_report,
    build_delivery_performance_rows,
    build_product_catalog_report,
    build_purchase_order_item_sheet,
    build_purchase_order_report,
    build_report_pdf,
    build_report_xlsx,
    build_return_exchange_report,
    build_return_exchange_rows,
    build_warehouse_stock_report,
    build_sales_report,
    build_sales_daily_summary_sheet,
    build_sales_item_details_sheet,
    build_sales_payment_summary_sheet,
    build_stock_report_sheet,
    build_item_history_report,
    delivery_courier_performance,
    describe_filters,
    normalize_report_format,
    purchase_order_status_label,
    report_content_type,
    report_disposition,
    report_filename,
    summarize_delivery_performance,
)
from reportlab.graphics import renderPDF
from reportlab.graphics import renderSVG
from reportlab.graphics.shapes import Drawing
import pytz
from functools import wraps
from reportlab.graphics.barcode import createBarcodeDrawing
import base64
import hashlib
import zlib
import sqlite3
from contextlib import closing
from urllib.parse import urlsplit
from label_profiles import (complete_geometry, resolve_profile, validate_profiles,
                            profiles_revision, bounded_label_selection)
from cryptography.fernet import Fernet, InvalidToken

# Import AI Agent modules
from agent_orchestrator import get_orchestrator
from agent_orchestrator import (MAX_PLAN_STEPS, MAX_PLAN_STEPS_LIMIT,
                                MIN_PLAN_STEPS, PLAN_STEP_LIMIT_SETTING)


def _load_local_env(path=None):
    """Populate os.environ from a local .env file without overriding real vars.

    Deployment secrets (such as the account-creation barrier) are provisioned in
    an untracked ``.env`` file so they never enter version control. Compose reads
    that file on its own, but bare-metal launches did not, which left ``.env``
    secrets unavailable outside Docker. Loading it here keeps a single source of
    truth for every launch. Values already present in the real environment win.
    """
    env_path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env')
    try:
        with open(env_path, 'r', encoding='utf-8') as handle:
            lines = handle.readlines()
    except OSError:
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, _, value = line.partition('=')
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


_load_local_env()


app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'your_super_secret_key_here')
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///pos.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['UPLOAD_FOLDER'] = os.path.join(app.root_path, 'uploads', 'products')
app.config['RECEIPT_LOGO_FOLDER'] = os.path.join(app.root_path, 'uploads', 'receipts')
app.config['MMQR_FOLDER'] = os.path.join(app.root_path, 'uploads', 'mmqr')
app.config['PO_LOGO_FOLDER'] = os.path.join(app.root_path, 'uploads', 'po_logos')
app.config['MAX_CONTENT_LENGTH'] = 20 * 1024 * 1024  # 20 MB per request; product imports carry product photos
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=365)
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = os.environ.get('SESSION_COOKIE_SECURE', '').lower() in ('1', 'true', 'yes')
db = SQLAlchemy(app)


@app.errorhandler(InventoryQueryError)
def inventory_query_error(error):
    return jsonify(success=False, message=str(error)), error.status

os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
os.makedirs(app.config['RECEIPT_LOGO_FOLDER'], exist_ok=True)
os.makedirs(app.config['MMQR_FOLDER'], exist_ok=True)
os.makedirs(app.config['PO_LOGO_FOLDER'], exist_ok=True)

MONEY_QUANT = Decimal('0.01')
ALLOWED_IMAGE_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}
CURRENCY_OPTIONS = {
    'USD': '$',
    'MMK': 'MMK',
    'THB': 'THB'
}
UNIT_TYPES = {'weight', 'volume', 'count', 'length', 'custom'}
UNIT_TYPE_LABELS = {
    'weight': 'Weight',
    'volume': 'Volume',
    'count': 'Count',
    'length': 'Length',
    'custom': 'Custom'
}
DELIVERY_STAGE_FLOW = {
    'to_deliver': ['packaged', 'cancelled'],
    'packaged': ['delivering', 'cancelled'],
    'delivering': ['delivered', 'cancelled'],
    'delivered': [],
    'cancelled': []
}
DELIVERY_STAGE_LABELS = {
    'to_deliver': 'To Deliver',
    'packaged': 'Packaged',
    'delivering': 'Delivering',
    'delivered': 'Delivered',
    'cancelled': 'Cancelled'
}
DELIVERY_PRIORITIES = {'low', 'normal', 'high', 'urgent'}

def parse_delivery_payment_status(data, default=DEFAULT_DELIVERY_PAYMENT_STATUS):
    """Return ``(status, error)``; only the two driver-facing states are valid."""
    raw = data.get('payment_status')
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default, None
    value = normalize_delivery_payment_status(raw, default=None)
    if value is None:
        return None, "Payment status must be 'cash_on_delivery' or 'paid'"
    return value, None

def parse_delivery_fee(payload):
    """Return ``(fee, error)`` for an operator-supplied delivery fee."""
    raw = payload.get('delivery_fee')
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return Decimal('0.00'), None
    try:
        fee = round_money(to_decimal(raw))
    except (TypeError, ValueError, ArithmeticError):
        return None, 'Delivery fee must be a number'
    if not fee.is_finite() or fee < 0:
        return None, 'Delivery fee cannot be negative'
    return fee, None

def delivery_amounts(delivery):
    """Money split for a delivery, aware of fees already charged with the sale.

    A checkout delivery that was marked "already paid" has its fee baked into
    ``sale.total`` (``fee_included_in_sale``). Everything downstream must use
    these helpers so the fee is never counted twice or collected twice.
    """
    sale_total = round_money(safe_to_decimal(delivery.sale.total) if delivery.sale else 0)
    fee = round_money(safe_to_decimal(delivery.delivery_fee))
    status = normalize_delivery_payment_status(getattr(delivery, 'payment_status', None))
    fee_included = bool(getattr(delivery, 'fee_included_in_sale', False)) and fee > 0
    goods_total = round_money(sale_total - fee) if fee_included and sale_total >= fee else sale_total
    bill_total = round_money(goods_total + fee)
    if status == DELIVERY_PAYMENT_PAID:
        collect_total = Decimal('0.00')
    else:
        # A fee already taken at the counter must not be collected again.
        collect_total = goods_total if fee_included else bill_total
    return {
        'order_total': goods_total,
        'bill_total': bill_total,
        'collect_total': collect_total,
        'paid_total': round_money(bill_total - collect_total),
        'fee_included_in_sale': fee_included,
    }


def to_decimal(value):
    return Decimal(str(value))

def safe_to_decimal(value, default=Decimal('0')):
    """Convert a value to Decimal, returning ``default`` for None/NaN/inf/unparseable input."""
    if value is None:
        return default
    try:
        result = Decimal(str(value))
    except (TypeError, ValueError, ArithmeticError):
        return default
    if not result.is_finite():
        return default
    return result


def round_money(value):
    """Round to 2 decimals with ROUND_HALF_UP, staying in Decimal space.

    Intermediate money math stays on Decimal so totals match the JS frontend's
    integer-cent arithmetic (Math.round per-item). Only final persistence/
    display boundaries (Float columns, JSON output) convert to float via
    money_float() or json_default().
    """
    return to_decimal(value).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def money_float(value):
    """Convert a rounded monetary value to a JSON-safe float.

    Some legitimate monetary fields, such as ``Sale.cash_received`` for debt
    or exchange sales, are nullable. At display/export boundaries, represent a
    missing amount as 0.00 instead of letting Decimal(None) crash the response.
    """
    return float(round_money(0 if value is None else value))


def json_default(o):
    """json.dumps default handler: serialize Decimal as float (display boundary)."""
    if isinstance(o, Decimal):
        return float(o)
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")

def get_sale_payment_breakdown(sale):
    if not sale.payment_breakdown:
        return None
    try:
        value = json.loads(sale.payment_breakdown)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None

def normalize_payment_breakdown(raw_breakdown, total):
    if not isinstance(raw_breakdown, dict):
        raise ValueError('Payment breakdown is required for split payment')
    normalized = {}
    for raw_method, raw_amount in raw_breakdown.items():
        method = str(raw_method or '').strip().lower()
        if method in normalized:
            raise ValueError('Split payment methods must be different')
        if method not in {'cash', 'credit_card', 'debit_card', 'mobile_payment'}:
            raise ValueError('Invalid split payment method')
        amount = round_money(to_decimal(raw_amount))
        if amount <= 0:
            raise ValueError('Split payment amounts must be greater than zero')
        normalized[method] = amount
    if len(normalized) != 2 or sum(normalized.values(), Decimal('0.00')) != total:
        raise ValueError('Split payment amounts must equal the sale total')
    return normalized

# Settings whose values are credentials are encrypted at rest with a key derived
# from SECRET_KEY, so secrets are never stored in plaintext in the database.
_SECRET_SETTING_KEYS = {'ai_api_key', 'mmpay_publishable_key', 'mmpay_secret_key',
                        'resend_api_key', 'email_from'}


def _fernet():
    """Build a Fernet cipher derived from the application SECRET_KEY."""
    secret = os.environ.get('SECRET_KEY') or app.secret_key or 'your_super_secret_key_here'
    key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode('utf-8')).digest())
    return Fernet(key)


def encrypt_secret(plain_value):
    """Encrypt a credential value for storage at rest. Empty values stay empty."""
    if not plain_value:
        return plain_value
    return _fernet().encrypt(plain_value.encode('utf-8')).decode('utf-8')


def decrypt_secret(stored_value):
    """Decrypt a credential value read from storage.

    Legacy plaintext values (pre-encryption) are returned unchanged so existing
    installs keep working until the startup migration re-encrypts them. Ciphertext
    that cannot be decrypted (for example after a SECRET_KEY change) is treated as
    unset so a stale secret is never used.
    """
    if not stored_value:
        return stored_value
    try:
        return _fernet().decrypt(stored_value.encode('utf-8')).decode('utf-8')
    except (InvalidToken, ValueError, UnicodeDecodeError):
        if stored_value.startswith('gAAAA'):
            app.logger.warning('A stored credential could not be decrypted; SECRET_KEY may have changed.')
            return ''
        return stored_value


def migrate_legacy_secrets():
    """Re-encrypt any legacy plaintext AI API key so it is not stored in the clear."""
    stored_api_key = AppSetting.query.filter_by(key='ai_api_key').first()
    if stored_api_key and stored_api_key.value and decrypt_secret(stored_api_key.value) == stored_api_key.value:
        stored_api_key.value = encrypt_secret(stored_api_key.value)
        db.session.commit()


def get_setting(key, default=None):
    setting = AppSetting.query.filter_by(key=key).first()
    value = setting.value if setting else default
    if key in _SECRET_SETTING_KEYS and value:
        value = decrypt_secret(value)
    return value

def set_setting(key, value, *, commit=True, connection=None):
    if key in _SECRET_SETTING_KEYS:
        value = encrypt_secret(value)
    if connection is not None:
        # Security flows may already own an atomic SQLite transaction.
        result = connection.execute(text('UPDATE app_setting SET value=:value WHERE key=:key'),
                                    {'key': key, 'value': value})
        if result.rowcount == 0:
            connection.execute(text('INSERT INTO app_setting (key,value) VALUES (:key,:value)'),
                               {'key': key, 'value': value})
        return
    setting = AppSetting.query.filter_by(key=key).first()
    if setting:
        setting.value = value
    else:
        setting = AppSetting(key=key, value=value)
        db.session.add(setting)
    if commit:
        db.session.commit()


# ---------------------------------------------------------------------------
# MyanMyanPay provider configuration (Settings -> Payments)
# ---------------------------------------------------------------------------
# One merchant account serves every branch, so these values are deliberately
# global (never branch-scoped). A manager can enter them from Settings instead of
# editing server files; the two keys are encrypted at rest with the SECRET_KEY
# derived cipher. Stored values override the deployment environment, while the
# environment stays the bootstrap and fallback so container installs provisioned
# from .env keep working unchanged.
PAYMENT_FIELDS = {
    'app_id': 'MMPAY_APP_ID',
    'publishable_key': 'MMPAY_PUBLISHABLE_KEY',
    'secret_key': 'MMPAY_SECRET_KEY',
    'api_base_url': 'MMPAY_API_BASE_URL',
    'callback_url': 'MMPAY_CALLBACK_URL',
}
PAYMENT_SETTING_ENV = {f'mmpay_{field}': name for field, name in PAYMENT_FIELDS.items()}
PAYMENT_ENABLED_SETTING = 'mmpay_enabled'
PAYMENT_CALLBACK_PATH = '/webhooks/myanmyanpay'
# AppSetting.value is a 255-character column; Fernet adds ~76 base64 characters.
PAYMENT_FIELD_LIMITS = {'app_id': 120, 'publishable_key': 90,
                        'secret_key': 90, 'api_base_url': 240,
                        'callback_url': 240}
_payment_env_lock = threading.RLock()
_payment_env_baseline = None


def _payment_env_names():
    return tuple(PAYMENT_SETTING_ENV.values()) + ('MMPAY_ENABLED',)


def _payment_env_baseline_snapshot():
    """Capture deployment values once, before any stored value overlays them."""
    global _payment_env_baseline
    with _payment_env_lock:
        if _payment_env_baseline is None:
            _payment_env_baseline = {
                name: os.environ[name]
                for name in _payment_env_names() if name in os.environ
            }
        return dict(_payment_env_baseline)


def _payment_environment_values():
    """Effective provider values, including the callback URL the adapter omits."""
    from myanmyanpay import configuration_values
    values = configuration_values()
    values['MMPAY_CALLBACK_URL'] = os.environ.get('MMPAY_CALLBACK_URL', '')
    return values


def payment_setting_values():
    """Stored Settings values, decrypted. '' means "not stored in Settings"."""
    return {key: (get_setting(key, '') or '') for key in PAYMENT_SETTING_ENV}


def payment_switch_enabled():
    """Same fail-closed switch rule the checkout boundary uses."""
    value = os.environ.get('MMPAY_ENABLED', '').strip().lower()
    return value not in ('', '0', 'false', 'no', 'off')


def apply_payment_settings():
    """Make stored Settings values effective for this process and every branch.

    Recomputed from the deployment baseline on every call, so clearing a stored
    credential falls back to the .env value instead of keeping a stale one.
    """
    with _payment_env_lock:
        effective = _payment_env_baseline_snapshot()
        stored = payment_setting_values()
        for key, env_name in PAYMENT_SETTING_ENV.items():
            value = (stored.get(key) or '').strip()
            if value:
                effective[env_name] = value
        switch = (get_setting(PAYMENT_ENABLED_SETTING, '') or '').strip().lower()
        if switch in ('true', 'false'):
            effective['MMPAY_ENABLED'] = switch
        for name in _payment_env_names():
            if name in effective:
                os.environ[name] = effective[name]
            else:
                os.environ.pop(name, None)


def _validate_payment_callback_url(value):
    parsed = urlsplit(value)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment
            or parsed.path != PAYMENT_CALLBACK_PATH):
        raise ValueError(
            'Callback URL must be a public HTTPS address ending in '
            f'{PAYMENT_CALLBACK_PATH}.')
    return value


def validated_payment_environment(changes):
    """Merge submitted Settings fields over the effective config and validate.

    Blank credential fields mean "keep the stored key", so the browser never has
    to resend a secret it cannot read. Validation reuses the provider adapter's
    own rules so there is exactly one definition of a usable configuration.
    """
    from myanmyanpay import MyanMyanPayClient

    merged = dict(_payment_environment_values())
    for field, env_name in PAYMENT_FIELDS.items():
        if field not in changes or changes[field] is None:
            continue
        value = changes[field]
        if not isinstance(value, str):
            raise ValueError(f'{field.replace("_", " ").capitalize()} must be text.')
        if field in ('publishable_key', 'secret_key') and not value.strip():
            continue  # blank secret field: keep the stored value
        merged[env_name] = value.strip()
    for field, limit in PAYMENT_FIELD_LIMITS.items():
        if len(merged[PAYMENT_FIELDS[field]]) > limit:
            raise ValueError(
                f'{field.replace("_", " ").capitalize()} is too long '
                f'(maximum {limit} characters).')
    MyanMyanPayClient.from_values(merged, enabled=True)
    _validate_payment_callback_url(merged['MMPAY_CALLBACK_URL'])
    return merged


def payment_settings_status():
    """Non-secret view of the effective provider configuration (all branches)."""
    from myanmyanpay import MyanMyanPayClient, PaymentConfigurationError

    effective = _payment_environment_values()
    stored = payment_setting_values()
    sources = {}
    for field, env_name in PAYMENT_FIELDS.items():
        sources[field] = ('settings' if (stored.get(f'mmpay_{field}') or '').strip()
                          else 'environment' if effective.get(env_name) else 'unset')
    switch = (get_setting(PAYMENT_ENABLED_SETTING, '') or '').strip().lower()
    enabled = payment_switch_enabled()
    configured = False
    sandbox = None
    problem = None
    if enabled:
        try:
            client = MyanMyanPayClient.from_values(effective, enabled=True)
            _validate_payment_callback_url(effective['MMPAY_CALLBACK_URL'])
            sandbox = client.sandbox
            configured = True
        except (PaymentConfigurationError, ValueError) as error:
            problem = str(error)
    currency = get_currency_code()
    return {
        'enabled': enabled,
        'configured': configured,
        'sandbox': sandbox,
        'app_id': effective['MMPAY_APP_ID'],
        'api_base_url': effective['MMPAY_API_BASE_URL'],
        'callback_url': effective['MMPAY_CALLBACK_URL'],
        'fields': {field: bool(effective[env_name])
                   for field, env_name in PAYMENT_FIELDS.items()},
        'sources': sources,
        'saved_in_settings': switch in ('true', 'false') or any(
            (value or '').strip() for value in stored.values()),
        'currency': currency,
        'currency_supported': currency == 'MMK',
        'message': problem,
    }


def branch_setting_key(branch_id, key):
    return f'branch_{branch_id}_{key}'


def get_branch_setting(key, default=None, branch_id=None):
    """Use a branch override, falling back to existing installation settings."""
    if branch_id is None and has_request_context() and session.get('user_id'):
        branch_id = get_current_branch_id()
    if branch_id is not None:
        setting = AppSetting.query.filter_by(key=branch_setting_key(branch_id, key)).first()
        if setting is not None:
            return setting.value
    return get_setting(key, default)


def set_branch_setting(key, value, branch_id):
    set_setting(branch_setting_key(branch_id, key), value)


def get_automated_offline_fetch():
    """Read the store-wide automated offline fetch setting across all branches.

    If an older database only has legacy branch-scoped rows, preserve an
    enabled state so upgrades never silently turn automated fetch off.
    """
    setting = AppSetting.query.filter_by(key='automated_offline_fetch').first()
    if setting is not None:
        return setting.value == 'on'
    legacy_enabled = AppSetting.query.filter(
        AppSetting.key.like('branch_%_automated_offline_fetch'),
        AppSetting.value == 'on',
    ).first()
    return legacy_enabled is not None


def get_mmqr_filename(branch_id=None):
    """Read the store-wide MMQR payment image filename across all branches.

    Falls back to legacy branch-scoped MMQR rows until saved globally.
    """
    setting = AppSetting.query.filter_by(key='mmqr_filename').first()
    if setting is not None:
        return setting.value or ''
    if branch_id is not None:
        legacy = AppSetting.query.filter_by(
            key=branch_setting_key(branch_id, 'mmqr_filename')
        ).first()
        if legacy and legacy.value:
            return legacy.value
    default_branch_id = get_default_branch_id()
    if default_branch_id is not None and default_branch_id != branch_id:
        legacy = AppSetting.query.filter_by(
            key=branch_setting_key(default_branch_id, 'mmqr_filename')
        ).first()
        if legacy and legacy.value:
            return legacy.value
    any_legacy = AppSetting.query.filter(
        AppSetting.key.like('branch_%_mmqr_filename'),
        AppSetting.value != '',
    ).order_by(AppSetting.id.asc()).first()
    return any_legacy.value if any_legacy else ''


# ---------------------------------------------------------------------------
# Account-creation barrier
#
# The product ships with a vendor-only master credential that gates the ability
# to create additional user accounts, so a customer cannot mint their own users.
# The plaintext credential is never committed: it is provisioned at deploy time
# through POS_ACCOUNT_BARRIER_USERNAME / POS_ACCOUNT_BARRIER_PASSWORD (see .env)
# and only the salted password hash is persisted in the database. A numeric
# captcha and a per-client rate limiter guard the unlock endpoint.
# ---------------------------------------------------------------------------
ACCOUNT_BARRIER_USERNAME_SETTING = 'account_barrier_username'
ACCOUNT_BARRIER_PASSWORD_SETTING = 'account_barrier_password_hash'

# After _BARRIER_MAX_ATTEMPTS failed unlocks inside the rolling window the caller
# is throttled until the oldest failure ages out.
_BARRIER_MAX_ATTEMPTS = 5
_BARRIER_ATTEMPT_WINDOW = 15 * 60  # seconds
# The master-password unlock is a Users-tab session, not a permanent capability.
# It lapses after this much inactivity; the dashboard additionally locks it on
# leaving the Users tab. Keep within the documented 5-15 minute range.
_BARRIER_UNLOCK_TTL = 10 * 60      # seconds of inactivity before re-unlock
_BARRIER_CAPTCHA_TTL = 5 * 60      # seconds a numeric captcha stays valid
_BARRIER_MAX_CAPTCHAS = 512        # cap on live challenges kept in memory

_barrier_lock = threading.Lock()
_barrier_failures = {}   # client key -> list of failure timestamps
_barrier_captchas = {}   # captcha token -> {'answer': int, 'expires': float}


def _barrier_client_key():
    """Rate-limit key for the barrier.

    Prefers the signed-in account so the throttle follows the manager's identity
    rather than the network address. That matters behind a reverse proxy, where
    every request shares the proxy's address and an IP-only key would let one
    caller lock out (or be masked by) everyone else. The address is only a
    fallback for the unauthenticated case.
    """
    user_id = session.get('user_id')
    if user_id is not None:
        return f'user:{user_id}'
    return 'ip:' + ((request.remote_addr or 'unknown').strip() or 'unknown')


def _barrier_retry_after(client_key):
    """Seconds the caller must wait before trying again (0 when allowed)."""
    now = time.time()
    with _barrier_lock:
        recent = [t for t in _barrier_failures.get(client_key, [])
                  if now - t < _BARRIER_ATTEMPT_WINDOW]
        if recent:
            _barrier_failures[client_key] = recent
        else:
            _barrier_failures.pop(client_key, None)
        if len(recent) < _BARRIER_MAX_ATTEMPTS:
            return 0
        return max(int(math.ceil(recent[0] + _BARRIER_ATTEMPT_WINDOW - now)), 1)


def _barrier_record_failure(client_key):
    now = time.time()
    with _barrier_lock:
        recent = [t for t in _barrier_failures.get(client_key, [])
                  if now - t < _BARRIER_ATTEMPT_WINDOW]
        recent.append(now)
        _barrier_failures[client_key] = recent[-_BARRIER_MAX_ATTEMPTS:]


def _barrier_clear_failures(client_key):
    with _barrier_lock:
        _barrier_failures.pop(client_key, None)


def _barrier_issue_captcha():
    """Create a fresh numeric captcha; return (token, human-readable question)."""
    code = random.randint(1000, 9999)
    token = uuid.uuid4().hex
    now = time.time()
    with _barrier_lock:
        for stale in [t for t, entry in _barrier_captchas.items()
                      if entry['expires'] < now]:
            _barrier_captchas.pop(stale, None)
        # Bound memory even under a burst of challenge requests.
        while len(_barrier_captchas) >= _BARRIER_MAX_CAPTCHAS:
            _barrier_captchas.pop(next(iter(_barrier_captchas)))
        _barrier_captchas[token] = {'answer': code,
                                    'expires': now + _BARRIER_CAPTCHA_TTL}
    return token, str(code)


def _barrier_consume_captcha(token, answer):
    """Validate a captcha once; it is destroyed whether or not it matches."""
    if not token:
        return False
    now = time.time()
    with _barrier_lock:
        entry = _barrier_captchas.pop(token, None)
    if not entry or entry['expires'] < now:
        return False
    try:
        return int(str(answer).strip()) == entry['answer']
    except (TypeError, ValueError):
        return False


def _account_barrier_configured():
    """True once a master credential has been provisioned for this deployment."""
    return bool(get_setting(ACCOUNT_BARRIER_PASSWORD_SETTING, '')
                and get_setting(ACCOUNT_BARRIER_USERNAME_SETTING, ''))


def verify_password_hash(stored_hash, password):
    """Verify a stored hash, treating malformed legacy values as a mismatch.

    A truncated or unknown-method hash must reject the sign-in cleanly (and be
    reset by a manager) instead of raising a 500 that hides the real problem.
    """
    if not isinstance(stored_hash, str) or not stored_hash or not isinstance(password, str):
        return False
    try:
        return check_password_hash(stored_hash, password)
    except (TypeError, ValueError):
        return False


def _verify_account_barrier(username, password):
    """Constant-time username check plus a salted-hash password check."""
    stored_user = get_setting(ACCOUNT_BARRIER_USERNAME_SETTING, '') or ''
    stored_hash = get_setting(ACCOUNT_BARRIER_PASSWORD_SETTING, '') or ''
    if not stored_user or not stored_hash or not username or not password:
        return False
    if not hmac.compare_digest(str(stored_user), str(username)):
        return False
    return verify_password_hash(stored_hash, password)


def _clear_account_barrier_session():
    """Drop the master-password unlock (and any half-finished challenge)."""
    session.pop('account_barrier_unlocked', None)
    session.pop('account_barrier_unlocked_at', None)
    session.pop('account_barrier_captcha_token', None)


def account_barrier_seconds_left():
    """Seconds of inactivity remaining before the unlock lapses (0 = locked).

    A flag without a timestamp cannot be trusted: an old or partially written
    session must not keep user administration unlocked indefinitely. The manager
    simply unlocks again, which writes both values.
    """
    if not session.get('account_barrier_unlocked'):
        return 0
    unlocked_at = session.get('account_barrier_unlocked_at')
    if unlocked_at is None:
        _clear_account_barrier_session()
        return 0
    try:
        elapsed = time.time() - float(unlocked_at)
    except (TypeError, ValueError):
        _clear_account_barrier_session()
        return 0
    remaining = _BARRIER_UNLOCK_TTL - elapsed
    if remaining <= 0:
        _clear_account_barrier_session()
        return 0
    return max(1, int(math.ceil(remaining)))


def _account_barrier_is_unlocked():
    """Whether this session may create users right now."""
    return account_barrier_seconds_left() > 0


def unlock_account_barrier_session():
    session['account_barrier_unlocked'] = True
    session['account_barrier_unlocked_at'] = time.time()


def touch_account_barrier_session():
    """Slide the inactivity window after genuine Users-tab activity."""
    if not _account_barrier_is_unlocked():
        return False
    session['account_barrier_unlocked_at'] = time.time()
    return True


def seed_account_barrier_credential():
    """Provision the vendor master credential from the deployment environment.

    Only the salted password hash is written to the database; the plaintext is
    read from POS_ACCOUNT_BARRIER_PASSWORD and never stored in source control.
    Re-running is a no-op while the configured credential already matches, so a
    restart neither rewrites the hash nor floods the audit log.
    """
    password = (os.environ.get('POS_ACCOUNT_BARRIER_PASSWORD') or '').strip()
    username = (os.environ.get('POS_ACCOUNT_BARRIER_USERNAME') or '').strip()
    if not password or not username:
        if not _account_barrier_configured():
            app.logger.warning(
                'Account-creation barrier is not provisioned. Set '
                'POS_ACCOUNT_BARRIER_USERNAME and POS_ACCOUNT_BARRIER_PASSWORD '
                '(for example in .env) so a vendor can unlock user creation.')
        return
    stored_user = get_setting(ACCOUNT_BARRIER_USERNAME_SETTING, '') or ''
    stored_hash = get_setting(ACCOUNT_BARRIER_PASSWORD_SETTING, '') or ''
    if stored_user == username and stored_hash and verify_password_hash(stored_hash, password):
        return
    set_setting(ACCOUNT_BARRIER_USERNAME_SETTING, username)
    set_setting(ACCOUNT_BARRIER_PASSWORD_SETTING, generate_password_hash(password))


def get_currency_code():
    code = get_setting('currency_code', 'USD')
    return code if code in CURRENCY_OPTIONS else 'USD'

def get_currency_suffix(currency_code=None):
    code = currency_code or get_currency_code()
    return CURRENCY_OPTIONS.get(code, '$')


def get_rounding_settings():
    return normalize_rounding_settings({
        'increment': get_setting('rounding_increment', DEFAULT_ROUNDING_SETTINGS['increment']),
        'mode': get_setting('rounding_mode', DEFAULT_ROUNDING_SETTINGS['mode']),
        'target': get_setting('rounding_target', DEFAULT_ROUNDING_SETTINGS['target']),
        'apply_to': get_setting('rounding_apply_to', DEFAULT_ROUNDING_SETTINGS['apply_to']),
    }, strict=False)

RECEIPT_SETTING_KEYS = (
    'receipt_brand_name',
    'receipt_logo_filename',
    'receipt_email',
    'receipt_phone',
    'receipt_address',
    'receipt_footer_message',
    'receipt_tagline',
    'receipt_tax_id',
    'receipt_website',
    'receipt_show_branch_name',
    'receipt_paper_size',
    'receipt_updated_at',
)

RECEIPT_BULK_COPY_FIELD_MAP = {
    'brand_name': ('receipt_brand_name', DEFAULT_RECEIPT_BRAND_NAME),
    'logo': ('receipt_logo_filename', ''),
    'tagline': ('receipt_tagline', ''),
    'tax_id': ('receipt_tax_id', ''),
    'website': ('receipt_website', ''),
    'show_branch_name': ('receipt_show_branch_name', '1'),
    'footer_message': ('receipt_footer_message', DEFAULT_RECEIPT_FOOTER),
    'paper_size': ('receipt_paper_size', DEFAULT_RECEIPT_PAPER_SIZE),
    'email': ('receipt_email', ''),
    'phone': ('receipt_phone', ''),
    'address': ('receipt_address', ''),
}


def _receipt_settings_lookup(branch_ids):
    """Fetch global and branch-specific receipt settings in a single query."""
    keys = set(RECEIPT_SETTING_KEYS)
    for bid in branch_ids:
        for field in RECEIPT_SETTING_KEYS:
            keys.add(branch_setting_key(bid, field))
    if not keys:
        return {}
    rows = AppSetting.query.filter(AppSetting.key.in_(keys)).all()
    return {row.key: row.value for row in rows}


def _resolve_setting_from_map(settings_map, branch_id, key, default=''):
    if branch_id is not None:
        bkey = branch_setting_key(branch_id, key)
        if bkey in settings_map:
            return settings_map[bkey]
    if key in settings_map:
        return settings_map[key]
    return default


def get_receipt_paper_size(branch=None):
    branch_id = branch.id if branch else None
    return normalize_receipt_paper_size(
        get_branch_setting('receipt_paper_size', DEFAULT_RECEIPT_PAPER_SIZE, branch_id)
    )

def get_receipt_identity(branch=None):
    branch_id = branch.id if branch else None
    return normalize_receipt_identity({
        'brand_name': get_branch_setting('receipt_brand_name', DEFAULT_RECEIPT_BRAND_NAME, branch_id),
        'logo_filename': get_branch_setting('receipt_logo_filename', '', branch_id),
        'email': get_branch_setting('receipt_email', '', branch_id),
        'phone': get_branch_setting('receipt_phone', '', branch_id),
        'address': get_branch_setting('receipt_address', '', branch_id),
        'tagline': get_branch_setting('receipt_tagline', '', branch_id),
        'tax_id': get_branch_setting('receipt_tax_id', '', branch_id),
        'website': get_branch_setting('receipt_website', '', branch_id),
        'show_branch_name': parse_receipt_bool(
            get_branch_setting('receipt_show_branch_name', '1', branch_id), default=True
        ),
        'footer_message': get_branch_setting('receipt_footer_message', DEFAULT_RECEIPT_FOOTER, branch_id),
    }, {
        'email': branch.email if branch else '',
        'phone': branch.phone if branch else '',
        'address': branch.address if branch else '',
    })

def get_receipt_customization_settings(branch=None, settings_map=None):
    branch_id = branch.id if branch else None
    if settings_map is None:
        brand_name = get_branch_setting('receipt_brand_name', DEFAULT_RECEIPT_BRAND_NAME, branch_id)
        logo_filename = get_branch_setting('receipt_logo_filename', '', branch_id)
        email = get_branch_setting('receipt_email', '', branch_id)
        phone = get_branch_setting('receipt_phone', '', branch_id)
        address = get_branch_setting('receipt_address', '', branch_id)
        tagline = get_branch_setting('receipt_tagline', '', branch_id)
        tax_id = get_branch_setting('receipt_tax_id', '', branch_id)
        website = get_branch_setting('receipt_website', '', branch_id)
        show_branch_name = parse_receipt_bool(
            get_branch_setting('receipt_show_branch_name', '1', branch_id), default=True
        )
        footer_message = get_branch_setting('receipt_footer_message', DEFAULT_RECEIPT_FOOTER, branch_id)
    else:
        brand_name = _resolve_setting_from_map(settings_map, branch_id, 'receipt_brand_name', DEFAULT_RECEIPT_BRAND_NAME)
        logo_filename = _resolve_setting_from_map(settings_map, branch_id, 'receipt_logo_filename', '')
        email = _resolve_setting_from_map(settings_map, branch_id, 'receipt_email', '')
        phone = _resolve_setting_from_map(settings_map, branch_id, 'receipt_phone', '')
        address = _resolve_setting_from_map(settings_map, branch_id, 'receipt_address', '')
        tagline = _resolve_setting_from_map(settings_map, branch_id, 'receipt_tagline', '')
        tax_id = _resolve_setting_from_map(settings_map, branch_id, 'receipt_tax_id', '')
        website = _resolve_setting_from_map(settings_map, branch_id, 'receipt_website', '')
        show_branch_name = parse_receipt_bool(
            _resolve_setting_from_map(settings_map, branch_id, 'receipt_show_branch_name', '1'), default=True
        )
        footer_message = _resolve_setting_from_map(settings_map, branch_id, 'receipt_footer_message', DEFAULT_RECEIPT_FOOTER)

    identity = normalize_receipt_identity({
        'brand_name': brand_name,
        'logo_filename': logo_filename,
        'email': email,
        'phone': phone,
        'address': address,
        'tagline': tagline,
        'tax_id': tax_id,
        'website': website,
        'show_branch_name': show_branch_name,
        'footer_message': footer_message,
    }, {
        'email': branch.email if branch else '',
        'phone': branch.phone if branch else '',
        'address': branch.address if branch else '',
    })
    return {
        'brand_name': brand_name,
        'logo_filename': logo_filename,
        'logo_url': receipt_logo_url(logo_filename),
        'email': email,
        'phone': phone,
        'address': address,
        'tagline': tagline,
        'tax_id': tax_id,
        'website': website,
        'show_branch_name': show_branch_name,
        'footer_message': footer_message,
        'effective_email': identity['email'],
        'effective_phone': identity['phone'],
        'effective_address': identity['address'],
    }


def get_branch_receipt_profile(branch, settings_map=None):
    """Serialize a branch's full receipt management profile."""
    if settings_map is None:
        settings_map = _receipt_settings_lookup([branch.id])
    customization = get_receipt_customization_settings(branch, settings_map=settings_map)
    paper_size = normalize_receipt_paper_size(
        _resolve_setting_from_map(settings_map, branch.id, 'receipt_paper_size', DEFAULT_RECEIPT_PAPER_SIZE)
    )
    override_keys = (
        'receipt_brand_name', 'receipt_logo_filename', 'receipt_email',
        'receipt_phone', 'receipt_address', 'receipt_footer_message',
        'receipt_tagline', 'receipt_tax_id', 'receipt_website',
        'receipt_show_branch_name', 'receipt_paper_size',
    )
    has_custom_override = any(
        branch_setting_key(branch.id, field) in settings_map
        for field in override_keys
    )
    updated_at = settings_map.get(branch_setting_key(branch.id, 'receipt_updated_at')) or None
    return {
        'branch_id': branch.id,
        'branch_name': branch.name,
        'branch_code': branch.code,
        'is_active': bool(branch.is_active),
        'is_default': bool(branch.is_default),
        'branch_defaults': {
            'address': branch.address or '',
            'phone': branch.phone or '',
            'email': branch.email or '',
        },
        'paper_size': paper_size,
        'receipt_customization': customization,
        'has_custom_override': has_custom_override,
        'updated_at': updated_at,
    }


def _build_receipt_setting_updates(branch_id, customization, paper_size=None):
    """Validate and build AppSetting key-value updates for a branch receipt profile."""
    updates = {}
    if paper_size is not None:
        normalized_paper = str(paper_size).strip().upper()
        if normalized_paper not in RECEIPT_PAPER_OPTIONS:
            raise ValueError('Invalid receipt paper size')
        updates[branch_setting_key(branch_id, 'receipt_paper_size')] = normalized_paper

    if customization is not None:
        if not isinstance(customization, dict):
            raise ValueError('Invalid receipt customization')
        if not str(customization.get('brand_name') or '').strip():
            raise ValueError('Receipt brand name is required')
        normalized_identity = normalize_receipt_identity({
            'brand_name': customization.get('brand_name'),
            'logo_filename': get_branch_setting('receipt_logo_filename', '', branch_id),
            'email': customization.get('email'),
            'phone': customization.get('phone'),
            'address': customization.get('address'),
            'tagline': customization.get('tagline'),
            'tax_id': customization.get('tax_id'),
            'website': customization.get('website'),
            'show_branch_name': customization.get('show_branch_name', True),
            'footer_message': customization.get('footer_message'),
        })
        updates.update({
            branch_setting_key(branch_id, 'receipt_brand_name'): normalized_identity['brand_name'],
            branch_setting_key(branch_id, 'receipt_email'): str(customization.get('email') or '').strip(),
            branch_setting_key(branch_id, 'receipt_phone'): str(customization.get('phone') or '').strip(),
            branch_setting_key(branch_id, 'receipt_address'): str(customization.get('address') or '').strip(),
            branch_setting_key(branch_id, 'receipt_tagline'): normalized_identity['tagline'],
            branch_setting_key(branch_id, 'receipt_tax_id'): normalized_identity['tax_id'],
            branch_setting_key(branch_id, 'receipt_website'): normalized_identity['website'],
            branch_setting_key(branch_id, 'receipt_show_branch_name'): '1' if normalized_identity['show_branch_name'] else '0',
            branch_setting_key(branch_id, 'receipt_footer_message'): normalized_identity['footer_message'],
        })

    if updates:
        updates[branch_setting_key(branch_id, 'receipt_updated_at')] = datetime.utcnow().isoformat() + 'Z'
    return updates


def _upsert_app_settings(updates):
    if not updates:
        return
    existing = {
        row.key: row
        for row in AppSetting.query.filter(AppSetting.key.in_(list(updates.keys()))).all()
    }
    for key, value in updates.items():
        row = existing.get(key)
        if row:
            row.value = value
        else:
            db.session.add(AppSetting(key=key, value=value))

def receipt_logo_url(filename):
    return url_for('receipt_logo', filename=filename) if filename else None

def mmqr_url(filename):
    return url_for('mmqr_image', filename=filename) if filename else None

def po_template_logo_url(filename):
    return url_for('po_template_logo', filename=filename) if filename else None

def get_po_template(branch=None):
    """The active branch's purchase-order letterhead, always fully normalized."""
    branch_id = branch.id if branch else None
    raw = get_branch_setting(PO_TEMPLATE_SETTING, '', branch_id)
    payload = None
    if raw:
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            payload = None
    return normalize_po_template(payload)

def get_po_template_settings(branch=None):
    """Fixed letterhead settings plus logo URL and preview samples."""
    branch_id = branch.id if branch else None
    template = get_po_template(branch)
    logo_filename = get_branch_setting(PO_TEMPLATE_LOGO_SETTING, '', branch_id)
    return {
        **template,
        'logo_filename': logo_filename,
        'logo_url': po_template_logo_url(logo_filename),
        'tokens': [dict(token) for token in PO_TEMPLATE_TOKENS],
        'page': dict(zip(('width_mm', 'height_mm'), po_template_page_size(template))),
    }

def is_embeddable_pdf_image(file_path):
    """Reject files ReportLab cannot draw, so a saved logo never breaks printing."""
    try:
        from reportlab.lib.utils import ImageReader
        with open(file_path, 'rb') as image_file:
            reader = ImageReader(io.BytesIO(image_file.read()))
        reader.getSize()
        return True
    except Exception:
        return False

def delete_po_template_logo(filename):
    """Delete a PO logo only after no branch setting refers to it."""
    if not filename or os.path.basename(filename) != filename:
        return
    if AppSetting.query.filter_by(value=filename).first():
        return
    file_path = os.path.join(app.config['PO_LOGO_FOLDER'], filename)
    try:
        if os.path.exists(file_path):
            os.remove(file_path)
    except OSError:
        # Windows can keep an uploaded image locked for a moment; the stale file
        # is unreferenced and harmless, so never fail the settings save over it.
        app.logger.warning('Could not delete purchase order logo %s', filename)

def is_valid_mmqr_image(file_path, extension):
    """Reject truncated files that merely start with an image signature."""
    with open(file_path, 'rb') as image_file:
        content = image_file.read(2 * 1024 * 1024 + 1)
    if extension == 'png':
        if len(content) < 33 or not content.startswith(b'\x89PNG\r\n\x1a\n'):
            return False
        if content[12:16] != b'IHDR' or content[-8:-4] != b'IEND':
            return False
        width, height = struct.unpack('>II', content[16:24])
        return 0 < width <= 4096 and 0 < height <= 4096
    if extension == 'jpg':
        return len(content) >= 4 and content.startswith(b'\xff\xd8\xff') and content.endswith(b'\xff\xd9')
    return False

def delete_mmqr_file(filename):
    """Delete an MMQR only after no branch or legacy setting refers to it."""
    if not filename or os.path.basename(filename) != filename:
        return
    if AppSetting.query.filter_by(value=filename).first():
        return
    file_path = os.path.join(app.config['MMQR_FOLDER'], filename)
    if os.path.exists(file_path):
        os.remove(file_path)

def is_zero_decimal_currency(currency_code=None):
    code = str(currency_code or get_currency_code() or '').strip().upper()
    return code in ('MMK', 'THB')


def format_money_number(value, currency_code=None):
    amount = round(float(value or 0), 2)
    if amount == 0:
        amount = 0.0
    if is_zero_decimal_currency(currency_code) and amount == int(amount):
        return f"{int(amount):,}"
    return f"{amount:,.2f}"


def format_currency(value, currency_code=None):
    symbol = get_currency_suffix(currency_code)
    return f"{format_money_number(value, currency_code or symbol)} {symbol}"

def to_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0

    normalized = str(value).strip().lower()
    if normalized in {'1', 'true', 'yes', 'y', 'on'}:
        return True
    if normalized in {'0', 'false', 'no', 'n', 'off', ''}:
        return False
    return default

def build_inventory_alert_payload(branch_id=None):
    """Low-stock rows shared by alerts, suggested POs and the MOQ reminders."""
    data = inventory_reminders.payload(branch_id)
    items = data.get('items') or []
    low_stock_items = [{
        'product_id': item['product_id'],
        'name': item['name'],
        'barcode': item['barcode'],
        'sku': item['sku'],
        'product_code': item.get('product_code') if item.get('product_code') is not None else item.get('product_number'),
        'product_number': item.get('product_number') if item.get('product_number') is not None else item.get('product_code'),
        'category': item['category'],
        'current_stock': item['current_stock'],
        'reorder_point': item['reorder_point'],
        'reorder_quantity': item['reorder_quantity'],
        'suggested_qty': item['suggested_qty'],
    } for item in items]
    summary = data.get('summary') or {}
    return {
        'summary': {
            'total_products': summary.get('total_products', 0),
            'low_stock_count': summary.get('low_stock_count', len(low_stock_items)),
            'out_of_stock_count': summary.get('out_of_stock_count', 0),
        },
        'low_stock_items': low_stock_items,
        'suggested_purchase_order': {
            'items': [{
                'product_id': item['product_id'],
                'suggested_qty': item['suggested_qty']
            } for item in low_stock_items]
        }
    }

def resolve_database_file_path():
    uri = app.config.get('SQLALCHEMY_DATABASE_URI', '')
    sqlite_prefix = 'sqlite:///'

    if not uri.startswith(sqlite_prefix):
        return None

    raw_path = uri[len(sqlite_prefix):]
    if not raw_path or raw_path == ':memory:':
        return None

    # For relative SQLite paths (e.g. sqlite:///pos.db), Flask stores the file under app.instance_path.
    candidate_path = raw_path if os.path.isabs(raw_path) else os.path.join(app.instance_path, raw_path)
    if os.path.exists(candidate_path):
        return candidate_path

    # Fallback for projects that keep the SQLite file under the app root.
    fallback_path = os.path.join(app.root_path, raw_path)
    return fallback_path if os.path.exists(fallback_path) else None

def allowed_image_file(filename):
    if not filename or '.' not in filename:
        return False
    return filename.rsplit('.', 1)[1].lower() in ALLOWED_IMAGE_EXTENSIONS

class ProductImageTooLargeError(ValueError):
    """Raised when a product photo exceeds the 2 MB per-image size limit."""


def save_product_image(file_storage):
    if not file_storage or not file_storage.filename:
        return None
    # Extension validation runs before any path/name operations.
    if not allowed_image_file(file_storage.filename):
        raise ValueError('Only image files are allowed (png, jpg, jpeg, gif, webp)')

    original = secure_filename(file_storage.filename)
    extension = original.rsplit('.', 1)[1].lower()
    unique_name = f"{uuid.uuid4().hex}.{extension}"
    file_path = os.path.join(app.config['UPLOAD_FOLDER'], unique_name)
    file_storage.save(file_path)
    # Enforce a per-image size limit after save (mirrors the receipt logo check).
    if os.path.getsize(file_path) > 2 * 1024 * 1024:
        if os.path.exists(file_path):
            os.remove(file_path)
        raise ProductImageTooLargeError('Image must be 2 MB or smaller')
    return unique_name

def delete_product_image(filename):
    if not filename or os.path.basename(filename) != filename:
        return
    # Warehouse clones intentionally share the same immutable image file.
    # Never remove a file still referenced by any branch's product.
    if Product.query.filter_by(photo_filename=filename).first():
        return
    file_path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
    if os.path.exists(file_path):
        os.remove(file_path)

def product_photo_url(filename):
    return url_for('product_image', filename=filename) if filename else None

def validated_product_sku(value, branch_id, product_id=None):
    """Keep stock codes textual, optional and unambiguous within a branch."""
    if value is not None and not isinstance(value, str):
        raise ValueError('SKU must be text')
    sku = (value.strip() or None) if value is not None else None
    if sku and len(sku) > 100:
        raise ValueError('SKU must be 100 characters or fewer')
    if sku:
        query = Product.query.filter(Product.branch_id == branch_id, Product.sku == sku)
        if product_id is not None:
            query = query.filter(Product.id != product_id)
        if query.first():
            raise ValueError('SKU already in use in this branch')
    return sku

PRODUCT_CODE_DEFAULT_PREFIX = 'PR'
PRODUCT_CODE_SEQ_WIDTH = 6

def derive_product_code_prefix(category_name=None, explicit_prefix=None):
    """Derive an uppercase prefix like 'BP' for 'BABY PRODUCT' (or fallback 'PR')."""
    if explicit_prefix is not None:
        cleaned = re.sub(r'[^A-Za-z0-9]', '', str(explicit_prefix)).upper()[:12]
        if cleaned and not cleaned.isdigit():
            return cleaned
    if category_name:
        leaf = str(category_name).split('/')[-1].strip()
        words = re.findall(r'[A-Za-z]+', leaf)
        if len(words) >= 2:
            return ''.join(word[0].upper() for word in words[:3])
        if len(words) == 1:
            word = words[0].upper()
            return word[:2] if len(word) >= 2 else word
    return PRODUCT_CODE_DEFAULT_PREFIX

def next_product_code(branch_id, prefix=None, category_id=None, category_name=None, reserved=None):
    """Return the next branch-unique sequential code (e.g. 'BP000001') and its prefix."""
    resolved_category_name = category_name
    if category_id and not resolved_category_name:
        cat = category_for_branch(category_id, branch_id)
        if cat:
            resolved_category_name = cat.name
    resolved_prefix = derive_product_code_prefix(resolved_category_name, prefix)
    pattern = re.compile(r'^' + re.escape(resolved_prefix) + r'(\d+)$', re.IGNORECASE)
    max_seq = 0
    prefix_like = resolved_prefix.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
    existing_rows = (
        db.session.query(Product.product_number)
        .filter(
            Product.branch_id == branch_id,
            Product.product_number.isnot(None),
            Product.product_number.ilike(prefix_like, escape='\\'),
        )
        .all()
    )
    for (code,) in existing_rows:
        match = pattern.match((code or '').strip())
        if match:
            seq = int(match.group(1))
            if seq > max_seq:
                max_seq = seq
    for code in (reserved or ()):
        match = pattern.match((code or '').strip())
        if match:
            seq = int(match.group(1))
            if seq > max_seq:
                max_seq = seq
    return f'{resolved_prefix}{max_seq + 1:0{PRODUCT_CODE_SEQ_WIDTH}d}', resolved_prefix

def extract_product_code_input(data):
    """Read optional product_code (preferred) or legacy product_number without conflict."""
    has_code = 'product_code' in data
    has_number = 'product_number' in data
    if not has_code and not has_number:
        return False, None
    code_val = data.get('product_code') if has_code else None
    num_val = data.get('product_number') if has_number else None
    if has_code and code_val is not None and not isinstance(code_val, str):
        raise ValueError('Product code must be text')
    if has_number and num_val is not None and not isinstance(num_val, str):
        raise ValueError('Product code must be text')
    code_clean = (code_val.strip() or None) if code_val is not None else None
    num_clean = (num_val.strip() or None) if num_val is not None else None
    if has_code and has_number and code_clean and num_clean and code_clean != num_clean:
        raise ValueError('Conflicting product_code and product_number values')
    if has_code and code_clean is not None:
        return True, code_val
    if has_number and num_clean is not None:
        return True, num_val
    return True, (code_val if has_code else num_val)

def validated_product_code(value, branch_id, product_id=None):
    """Keep client product codes textual, optional and unambiguous within a branch."""
    if value is not None and not isinstance(value, str):
        raise ValueError('Product code must be text')
    product_code = (value.strip() or None) if value is not None else None
    if product_code and len(product_code) > 100:
        raise ValueError('Product code must be 100 characters or fewer')
    if product_code:
        query = Product.query.filter(Product.branch_id == branch_id, Product.product_number == product_code)
        if product_id is not None:
            query = query.filter(Product.id != product_id)
        if query.first():
            raise ValueError('Product code already in use in this branch')
    return product_code

validated_product_number = validated_product_code

def category_paths_for_products(products):
    """Build {category_id: (full_path, parent_path)} for a batch of products in bounded queries."""
    pending_ids = {p.category_id for p in products if getattr(p, 'category_id', None)}
    if not pending_ids:
        return {}
    names, parents = {}, {}
    seen = set()
    hops = 0
    while pending_ids and hops < 64:
        hops += 1
        batch = pending_ids - seen
        if not batch:
            break
        seen.update(batch)
        rows = db.session.query(Category.id, Category.name, Category.parent_id).filter(
            Category.id.in_(batch)).all()
        next_ids = set()
        for cid, cname, pid in rows:
            names[cid] = cname
            parents[cid] = pid
            if pid and pid not in seen:
                next_ids.add(pid)
        pending_ids = next_ids
    result = {}
    for cid in names:
        parts, visited, node = [], set(), cid
        while node and node not in visited and len(parts) < 64:
            visited.add(node)
            if names.get(node):
                parts.append(names[node])
            node = parents.get(node)
        parts.reverse()
        full_path = ' / '.join(parts) if parts else names.get(cid)
        parent_path = ' / '.join(parts[:-1]) if len(parts) > 1 else None
        result[cid] = (full_path, parent_path)
    return result


def _top_level_from_path(path_value):
    text_value = str(path_value or '').strip()
    if not text_value:
        return None
    parts = [part.strip() for part in text_value.split('/') if part.strip()]
    return parts[0] if parts else text_value


def serialize_product(product, category_path_map=None):
    category_path = None
    parent_category = None
    if product.category_id:
        if category_path_map is not None and product.category_id in category_path_map:
            category_path, parent_category = category_path_map[product.category_id]
        elif product.category_ref is not None:
            chain = category_chain(product.category_ref)
            if chain:
                category_path = ' / '.join(node.name for node in chain)
                parent_category = ' / '.join(node.name for node in chain[:-1]) if len(chain) > 1 else None
    elif product.category:
        category_path = product.category

    top_level_category = _top_level_from_path(category_path)

    data = {
        'id': product.id,
        'sku': product.sku,
        'product_code': product.product_number,
        'product_number': product.product_number,
        'barcode': product.barcode,
        'name': product.name,
        'price': product.price,
        'cost': product.cost,
        'stock': product.stock,
        'category': product.category_ref.name if product.category_ref else product.category,
        'top_level_category': top_level_category,
        'parent_category': parent_category,
        'category_path': category_path,
        'category_id': product.category_id,
        'unit_id': product.unit_id,
        'unit_name': product.unit_ref.name if product.unit_ref else None,
        'unit_symbol': product.unit_ref.symbol if product.unit_ref else None,
        'tax_rate': product.tax_rate,
        'reorder_point': product.reorder_point,
        'reorder_quantity': product.reorder_quantity,
        'reorder_enabled': bool(product.reorder_enabled),
        'photo_filename': product.photo_filename,
        'photo_url': product_photo_url(product.photo_filename),
        'created_at': product.created_at.isoformat() if getattr(product, 'created_at', None) else None,
        'created_at_local': audit_local_datetime(product.created_at).strftime('%Y-%m-%d %H:%M') if getattr(product, 'created_at', None) else None,
    }
    if has_request_context() and session.get('role') not in ADMIN_ROLES:
        data.pop('cost', None)
        for key in ('reorder_point', 'reorder_quantity', 'reorder_enabled'):
            data.pop(key, None)
    return data


def serialize_offline_product(product, category_path_map=None):
    data = serialize_product(product, category_path_map=category_path_map)
    data['promotions'] = [{
        'id': promotion.id,
        'discount_type': promotion.discount_type,
        'discount_value': promotion.discount_value,
        'start_date': promotion.start_date.isoformat(),
        'end_date': promotion.end_date.isoformat(),
    } for promotion in sorted(product.promotions, key=lambda item: item.id)]
    return data

# --- Unit system helpers ---

def unit_factor_to_root(unit):
    """Walk the base chain and return (root_unit, effective factor to root).

    Chains are normally one hop (validation rejects linking to a non-root and
    rejects demoting a base that has children), but the walk multiplies every
    factor and guards against cycles so legacy or hand-edited data can never
    make the conversion math silently wrong. Returns (None, None) when the
    chain is broken.
    """
    factor = Decimal('1')
    current = unit
    seen = set()
    while current is not None and current.base_unit_id and current.id not in seen:
        seen.add(current.id)
        step = safe_to_decimal(current.factor_to_base, default=None)
        if step is None or step <= 0:
            return None, None
        factor *= step
        current = db.session.get(Unit, current.base_unit_id)
    if current is None:
        return None, None
    return current, factor

def unit_root(unit):
    """Return the group base unit a unit converts through (None if broken)."""
    root, _ = unit_factor_to_root(unit)
    return root

def convert_unit_quantity(from_unit, to_unit, quantity):
    """Convert a quantity between two units; None when they are unrelated.

    Units only convert inside the same root group (weight -> weight, never
    weight -> count). The math goes through the group base unit, multiplying
    the full chain of factors on each side.
    """
    if from_unit is None or to_unit is None:
        return None
    from_root, from_factor = unit_factor_to_root(from_unit)
    to_root, to_factor = unit_factor_to_root(to_unit)
    if from_root is None or to_root is None or from_root.id != to_root.id:
        return None
    if to_factor <= 0:
        return None
    quantity_decimal = safe_to_decimal(quantity, default=None)
    if quantity_decimal is None:
        return None
    converted = quantity_decimal * from_factor / to_factor
    try:
        return converted.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP).normalize()
    except InvalidOperation:
        return None

def resolve_product_unit_id(value, allow_inactive_id=None):
    """Validate an incoming product unit_id; returns (unit_id, error_message).

    ``allow_inactive_id`` lets a product keep the unit it already has when
    that unit was deactivated after the assignment (editing the price of such
    a product must not silently wipe its unit).
    """
    if value in (None, '', 'null'):
        return None, None
    try:
        unit_id = int(value)
    except (TypeError, ValueError):
        return None, 'Invalid unit'
    unit = db.session.get(Unit, unit_id)
    if unit is None:
        return None, 'Unit not found'
    if not unit.is_active and unit.id != allow_inactive_id:
        return None, f'Unit "{unit.name}" is inactive'
    return unit_id, None

def validate_unit_payload(data, existing=None):
    """Validate a unit create/update payload; returns (values, error_message)."""
    name = str(data.get('name') or '').strip()
    symbol = str(data.get('symbol') or '').strip()
    unit_type = str(data.get('unit_type') or 'count').strip().lower()

    if not name or len(name) > 50:
        return None, 'Unit name is required (max 50 characters)'
    if not symbol or len(symbol) > 15:
        return None, 'Unit symbol is required (max 15 characters)'
    if unit_type not in UNIT_TYPES:
        return None, 'Invalid unit type'

    symbol_conflict = Unit.query.filter(func.lower(Unit.symbol) == symbol.lower()).first()
    if symbol_conflict and (existing is None or symbol_conflict.id != existing.id):
        return None, f'Symbol "{symbol}" is already used by {symbol_conflict.name}'
    name_conflict = Unit.query.filter(func.lower(Unit.name) == name.lower()).first()
    if name_conflict and (existing is None or name_conflict.id != existing.id):
        return None, f'A unit named "{name}" already exists'

    base_unit = None
    base_unit_id = data.get('base_unit_id')
    if base_unit_id not in (None, '', 0, '0'):
        try:
            base_unit_id = int(base_unit_id)
        except (TypeError, ValueError):
            return None, 'Invalid base unit'
        base_unit = db.session.get(Unit, base_unit_id)
        if base_unit is None:
            return None, 'Base unit not found'
        if existing is not None and base_unit.id == existing.id:
            return None, 'A unit cannot be its own base unit'
        if base_unit.unit_type != unit_type:
            return None, 'Base unit must be of the same unit type'
        if base_unit.base_unit_id is not None:
            return None, 'Base unit must itself be a base unit of its type'
        if existing is not None and existing.child_units:
            # Demoting a base other units convert from would silently change
            # what their stored factors mean (two-hop chains).
            return None, (
                f'Cannot make {existing.symbol} convert from another unit: '
                'other units convert from it. Reassign their base unit first.'
            )

    factor_decimal = safe_to_decimal(data.get('factor_to_base', 1.0), default=None)
    if factor_decimal is None or factor_decimal <= 0:
        return None, 'Conversion factor must be a positive number'
    if base_unit is None and factor_decimal != Decimal('1'):
        return None, 'A base unit must have a conversion factor of 1'
    factor = float(factor_decimal)

    try:
        sort_order = max(int(data.get('sort_order', 0) or 0), 0)
    except (TypeError, ValueError):
        return None, 'Invalid sort order'

    is_active = to_bool(data.get('is_active', True), True)

    return {
        'name': name,
        'symbol': symbol,
        'unit_type': unit_type,
        'base_unit_id': base_unit.id if base_unit else None,
        'factor_to_base': factor,
        'is_active': is_active,
        'sort_order': sort_order
    }, None

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            return jsonify({'error': 'Unauthorized'}), 401
        return f(*args, **kwargs)
    return decorated_function

VALID_USER_ROLES = frozenset({'cashier', 'manager', 'boss', 'accounting'})
ADMIN_ROLES = frozenset({'manager', 'boss'})
ACCOUNTING_ROLES = frozenset({'manager', 'boss', 'accounting'})


def manager_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session or session.get('role') not in ADMIN_ROLES:
            return jsonify({'error': 'Manager access required'}), 403
        return f(*args, **kwargs)
    return decorated_function

def manager_or_boss_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session or session.get('role') not in ADMIN_ROLES:
            return jsonify({'error': 'Manager access required'}), 403
        return f(*args, **kwargs)
    return decorated_function


def accounting_access_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session or session.get('role') not in ACCOUNTING_ROLES:
            return jsonify({'error': 'Manager, boss, or accounting access required'}), 403
        return f(*args, **kwargs)
    return decorated_function


def agent_required(f):
    """The AI assistant is a manager/owner capability.

    Cashier and accounting accounts are denied outright: the assistant can
    change operational records in the active branch, which neither role is
    allowed to do.
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            return jsonify({'success': False, 'error': 'Unauthorized'}), 401
        role = session.get('role')
        if role not in ADMIN_ROLES:
            role_label = role if role in ('cashier', 'accounting') else 'this'
            return jsonify({
                'success': False,
                'message': f'The AI assistant is not available for {role_label} accounts',
            }), 403
        return f(*args, **kwargs)
    return decorated_function


# Deny by default: a newly added API must not silently become accounting-accessible.
ACCOUNTING_API_METHODS = {
    'api_auth_email': {'GET'}, 'api_user_email_start': {'POST'},
    'api_user_email_verify': {'POST'}, 'api_user_email_resend': {'POST'},
    'api_settings': {'GET'}, 'api_branches': {'GET'}, 'api_current_branch': {'GET'},
    # Restricted inside api_suppliers to ?view=lookup for Accounting supplier pickers.
    'api_suppliers': {'GET'},
    'api_sales': {'GET'}, 'api_single_sale': {'GET'}, 'print_receipt': {'GET'},
    'api_report_sales': {'GET'}, 'api_report_stock': {'GET'}, 'export_sales_report': {'GET'},
    'api_returns_exchanges': {'GET'}, 'api_single_return_exchange': {'GET'},
    'print_return_exchange_receipt': {'GET'}, 'export_returns_exchanges': {'GET'},
    'api_product_history': {'GET'}, 'export_product_history': {'GET'},
}


# Deny by default: a newly added API must not silently become cashier-accessible.
CASHIER_API_METHODS = {
    'api_auth_email': {'GET'}, 'api_user_email_start': {'POST'},
    'api_user_email_verify': {'POST'}, 'api_user_email_resend': {'POST'},
    'api_settings': {'GET'}, 'api_receipt_profiles': {'GET'}, 'api_current_branch': {'GET'},
    'api_categories': {'GET'}, 'api_single_category': {'GET'},
    'api_units': {'GET'}, 'api_units_convert': {'GET'},
    'api_products': {'GET'}, 'export_product_catalog': {'GET'},
    'api_product_summary': {'GET'},
    'api_branch_inventory': {'GET'},
    'api_single_product': {'GET'}, 'api_search_products': {'GET'},
    'api_product_history': {'GET'}, 'export_product_history': {'GET'},
    'api_create_sale': {'POST'}, 'api_sales': {'GET'}, 'api_single_sale': {'GET'},
    # Coupons are managed by managers, but cashiers must be able to validate one
    # at checkout (the sale itself re-validates and consumes the use atomically).
    'api_validate_coupon': {'POST'},
    'print_receipt': {'GET'}, 'api_report_sales': {'GET'}, 'api_report_stock': {'GET'},
    'api_returns_exchanges': {'GET', 'POST'}, 'api_single_return_exchange': {'GET'},
    'print_return_exchange_receipt': {'GET'}, 'export_returns_exchanges': {'GET'},
    'api_deliveries': {'GET'}, 'api_single_delivery': {'GET'},
    'api_delivery_history': {'GET'}, 'api_delivery_stats': {'GET'}, 'print_delivery_slip': {'GET'},
    'api_delivery_proof': {'GET'},
    'api_delivery_report': {'GET'}, 'api_pos_customers': {'GET'},
    'api_current_shift': {'GET'}, 'api_open_shift': {'POST'},
    'api_close_shift': {'POST'}, 'api_shifts': {'GET'}, 'api_single_shift': {'GET'},
    'api_cashier_shift_report': {'GET'}, 'api_update_shift_note': {'PUT'},
    'mmpay_config': {'GET'}, 'mmpay_intents': {'GET', 'POST'},
    'mmpay_intent': {'GET'}, 'mmpay_refresh': {'POST'},
    'mmpay_complete': {'POST'}, 'mmpay_cancel': {'POST'}, 'mmpay_qr': {'GET'},
}


@app.before_request
def enforce_dashboard_session_identity():
    """Rendered tabs may not act using a different account's current cookie.

    Headers/query parameters are consistency checks, never authentication.
    Identity-less clients remain supported. Every supplied pair must match;
    matching headers cannot mask stale navigation parameters (or vice versa).
    """
    if request.path in ('/', '/delivery-report'):
        from flask import after_this_request

        @after_this_request
        def prevent_identity_page_storage(response):
            response.headers['Cache-Control'] = 'private, no-store, max-age=0'
            return response

    if not (request.path.startswith('/api/') or request.path == '/delivery-report'
            or request.endpoint == 'print_warehouse_transfer'):
        return None
    pairs = []
    for values, user_key, role_key in (
            (request.headers, 'X-POS-User-ID', 'X-POS-Role'),
            (request.args, 'pos_user_id', 'pos_role')):
        if user_key in values or role_key in values:
            pairs.append((values.get(user_key), values.get(role_key)))
    if not pairs:
        return None
    if any(session.get('user_id') is None or user != str(session.get('user_id'))
           or role != session.get('role') for user, role in pairs):
        response = jsonify(success=False, code='stale_session',
                           message='This screen belongs to a different sign-in. Reload or sign in again. Offline sales have been kept on this device.')
        response.status_code = 409
        response.headers['X-POS-Session-Mismatch'] = '1'
        response.headers['Cache-Control'] = 'no-store'
        return response


@app.before_request
def enforce_dashboard_branch_identity():
    """Reject requests from an open dashboard tab after another tab switches branch."""
    if not (request.path.startswith('/api/') or request.endpoint == 'print_warehouse_transfer') or 'user_id' not in session:
        return None
    if get_current_branch_id() is None:
        return jsonify(success=False, message='Your branch is inactive or unavailable. Sign in again.'), 403
    expected_branch = request.headers.get('X-POS-Branch-ID') or request.args.get('pos_branch_id')
    if expected_branch and str(expected_branch) != str(get_current_branch_id()):
        response = jsonify(success=False, code='stale_branch',
                           message='Active branch changed. Reload the dashboard.')
        response.status_code = 409
        response.headers['X-POS-Branch-Mismatch'] = '1'
        response.headers['Cache-Control'] = 'no-store'
        return response


@app.after_request
def prevent_api_response_storage(response):
    if (request.path.startswith('/api/') or request.path == '/login'
            or request.path.startswith('/login/') or request.endpoint == 'print_warehouse_transfer'):
        # Keep stronger route-specific directives used by receipts/audit exports.
        if 'no-store' not in response.headers.get('Cache-Control', '').lower():
            response.headers['Cache-Control'] = 'no-store'
    return response


@app.before_request
def enforce_cashier_api_permissions():
    """Enforce role API allowlists before handlers, including mixed-method routes."""
    if not request.path.startswith('/api/') or not request.endpoint:
        return None
    role = session.get('role')
    if 'user_id' not in session or role in ADMIN_ROLES:
        return None
    if role == 'accounting':
        if request.path.startswith('/api/agent/'):
            return jsonify({'success': False,
                            'message': 'The AI assistant is not available for accounting accounts'}), 403
        is_accounting_blueprint = request.endpoint.startswith('accounting.')
        if not is_accounting_blueprint and request.method not in ACCOUNTING_API_METHODS.get(request.endpoint, set()):
            return jsonify({'success': False, 'message': 'Manager access required'}), 403
        branch_id = session.get('branch_id')
        branch = db.session.get(Branch, branch_id) if branch_id else None
        if not branch or not branch.is_active:
            return jsonify({'success': False, 'message': 'No active branch assigned. Ask a manager to sign you in to an active branch.'}), 403
        return None
    if role != 'cashier':
        return jsonify({'success': False, 'message': 'Account role is not authorized'}), 403
    if request.path.startswith('/api/agent/'):
        # The AI assistant can change any record in the branch, so cashier
        # accounts have no access to it or to its memory store.
        return jsonify({'success': False,
                        'message': 'The AI assistant is not available for cashier accounts'}), 403
    if request.method not in CASHIER_API_METHODS.get(request.endpoint, set()):
        return jsonify({'success': False, 'message': 'Manager access required'}), 403
    # Never allow a missing/inactive scope to widen a query to all branches.
    branch_id = session.get('branch_id')
    branch = db.session.get(Branch, branch_id) if branch_id else None
    if not branch or not branch.is_active:
        return jsonify({'success': False, 'message': 'No active branch assigned. Ask a manager to sign you in to an active branch.'}), 403
    payload = request.get_json(silent=True) if request.is_json else None
    for raw in (request.args.get('branch_id'), (payload or {}).get('branch_id') if isinstance(payload, dict) else None):
        if raw not in (None, '', 'current') and str(raw) != str(branch_id):
            return jsonify({'success': False, 'message': 'Access is limited to your current branch'}), 403


def cashier_can_access_sale(sale):
    """Object-level rule shared by receipts, workflows and idempotent replay."""
    return bool(sale) and (session.get('role') != 'cashier' or (
        sale.branch_id == session.get('branch_id') and sale.user_id == session.get('user_id')
    ))


def operational_delivery_query():
    if session.get('role') == 'cashier':
        query = Delivery.query.join(Sale, Delivery.sale_id == Sale.id).filter(
            Delivery.branch_id == session.get('branch_id'),
            Sale.branch_id == session.get('branch_id'), Sale.user_id == session.get('user_id'))
    else:
        query = Delivery.query.filter_by(branch_id=get_current_branch_id())
    return delivery_operations.active_query(query)

def resolve_report_scope():
    """Resolve report scope and branch filtering based on role and query params."""
    role = session.get('role')
    scope = (request.args.get('scope') or 'current').strip().lower()
    report_branch_id = request.args.get('report_branch_id')

    if role not in ACCOUNTING_ROLES:
        return 'current', get_current_branch_id()

    if scope == 'all':
        return 'all', None

    if scope == 'branch':
        if report_branch_id:
            try:
                branch_id = int(report_branch_id)
            except (TypeError, ValueError):
                return 'branch', get_current_branch_id()

            branch = Branch.query.filter_by(id=branch_id, is_active=True).first()
            if branch:
                return 'branch', branch_id
        return 'branch', get_current_branch_id()

    return 'current', get_current_branch_id()

def generate_po_number():
    return f"PO-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:4].upper()}"

def generate_delivery_number():
    return f"DLV-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:4].upper()}"

def normalize_delivery_stage(stage):
    value = (stage or '').strip().lower()
    return value if value in DELIVERY_STAGE_FLOW else None

def normalize_delivery_priority(priority):
    value = (priority or 'normal').strip().lower()
    return value if value in DELIVERY_PRIORITIES else 'normal'

def parse_iso_datetime(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except Exception:
        return None

def can_transition_delivery_stage(current_stage, next_stage):
    return next_stage in DELIVERY_STAGE_FLOW.get(current_stage, [])

def apply_delivery_stage_timestamp(delivery, stage):
    now = datetime.utcnow()
    if stage == 'packaged' and not delivery.packaged_at:
        delivery.packaged_at = now
    elif stage == 'delivering' and not delivery.out_for_delivery_at:
        delivery.out_for_delivery_at = now
    elif stage == 'delivered':
        delivery.delivered_at = now

# Debt status and aging helpers
DEBT_AGING_THRESHOLDS = {
    'current': 0,      # 0-30 days
    'due_soon': 30,    # 30-60 days
    'overdue': 60,     # 60-90 days
    'critical': 90     # 90+ days
}

def calculate_debt_aging_days(debt_date):
    """Calculate how many days a debt has been outstanding"""
    if not debt_date:
        return 0
    now = datetime.utcnow()
    if debt_date.tzinfo:
        debt_date = debt_date.replace(tzinfo=None)
    delta = now - debt_date
    return delta.days

def get_debt_aging_status(days_outstanding):
    """Get aging category based on days outstanding"""
    if days_outstanding < 30:
        return 'current'
    elif days_outstanding < 60:
        return 'due_soon'
    elif days_outstanding < 90:
        return 'overdue'
    else:
        return 'critical'

def get_debt_aging_color(days_outstanding):
    """Get color for aging indicator"""
    if days_outstanding < 30:
        return 'success'      # Green - current
    elif days_outstanding < 60:
        return 'warning'      # Yellow - due soon
    elif days_outstanding < 90:
        return 'orange'       # Orange - overdue
    else:
        return 'danger'       # Red - critical

def calculate_debt_status(debt):
    """Calculate debt status based on balance and due date"""
    if debt.balance <= 0:
        return 'paid'
    if debt.due_date:
        due_date = debt.due_date
        if due_date.tzinfo:
            # due_date may be parsed as timezone-aware (e.g. 'Z' -> +00:00); compare in naive UTC
            due_date = due_date.replace(tzinfo=None)
        if datetime.utcnow() > due_date:
            return 'overdue'
    if debt.balance < debt.amount:
        return 'partial'
    return 'pending'

# Branch helper functions
def get_current_branch_id():
    """Get the current branch ID from session, or return the default branch"""
    branch_id = session.get('branch_id')
    if branch_id:
        # Verify the branch still exists and is active
        branch = Branch.query.get(branch_id)
        if branch and branch.is_active:
            return branch_id
        # An invalid assignment must never silently become another store.
        if session.get('user_id'):
            return None
        # Branch no longer valid, clear from session
        session.pop('branch_id', None)
    
    if session.get('user_id'):
        # Login establishes the selected branch explicitly. A missing session
        # identity is not permission to silently select a store for an API call.
        return None

    # Get default branch
    default_branch = Branch.query.filter_by(is_default=True, is_active=True).first()
    if default_branch:
        session['branch_id'] = default_branch.id
        return default_branch.id
    
    # Fallback to first active branch
    first_branch = Branch.query.filter_by(is_active=True).first()
    if first_branch:
        session['branch_id'] = first_branch.id
        return first_branch.id
    
    return None

def get_current_branch():
    """Get the current branch object"""
    branch_id = get_current_branch_id()
    if branch_id:
        return Branch.query.get(branch_id)
    return None

def get_default_branch_id():
    """Get the default active branch ID for operational modules."""
    default_branch = Branch.query.filter_by(is_default=True, is_active=True).first()
    if default_branch:
        return default_branch.id

    first_branch = Branch.query.filter_by(is_active=True).first()
    return first_branch.id if first_branch else None

def get_requested_branch_id(default_to_current=False):
    """Resolve an optional branch_id from query string or JSON payload."""
    raw_branch_id = request.args.get('branch_id')
    if raw_branch_id in (None, '') and request.is_json:
        payload = request.get_json(silent=True) or {}
        raw_branch_id = payload.get('branch_id')

    if raw_branch_id in (None, '', 'all'):
        return get_current_branch_id() if default_to_current else None

    if str(raw_branch_id).lower() == 'current':
        return get_current_branch_id()

    try:
        return int(raw_branch_id)
    except (TypeError, ValueError):
        return get_current_branch_id() if default_to_current else None

def serialize_debt(debt):
    """Serialize debt record with all computed fields"""
    days_outstanding = calculate_debt_aging_days(debt.date)
    computed_status = calculate_debt_status(debt)
    aging_status = get_debt_aging_status(days_outstanding)
    aging_color = get_debt_aging_color(days_outstanding)
    
    # Get payment history
    payment_history = []
    total_paid = 0
    if hasattr(debt, 'payments') and debt.payments:
        for p in debt.payments:
            payment_history.append({
                'id': p.id,
                'amount': p.amount,
                'date': p.payment_date.isoformat() if p.payment_date else None,
                'notes': p.notes,
                'processed_by': p.processor.username if p.processor else None
            })
            total_paid += p.amount
    
    # Calculate paid amount from balance difference if no payment records exist
    if total_paid == 0:
        total_paid = debt.amount - debt.balance
    
    return {
        'id': debt.id,
        'customer_id': debt.customer_id,
        'customer_name': debt.customer.name if debt.customer else 'Unknown',
        'customer_phone': debt.customer.phone if debt.customer else None,
        'customer_email': debt.customer.email if debt.customer else None,
        'sale_id': debt.sale_id,
        'sale_transaction_id': debt.sale.transaction_id if debt.sale else None,
        'amount': debt.amount,
        'balance': debt.balance,
        'paid_amount': total_paid,
        'date': debt.date.isoformat() if debt.date else None,
        'due_date': debt.due_date.isoformat() if debt.due_date else None,
        'status': debt.status or computed_status,
        'computed_status': computed_status,
        'days_outstanding': days_outstanding,
        'aging_status': aging_status,
        'aging_color': aging_color,
        'notes': debt.notes,
        'communication_notes': debt.communication_notes,
        'last_contacted_at': debt.last_contacted_at.isoformat() if debt.last_contacted_at else None,
        'created_by': debt.created_by,
        'created_by_name': debt.creator.username if debt.creator else None,
        'created_at': debt.created_at.isoformat() if debt.created_at else None,
        'updated_at': debt.updated_at.isoformat() if debt.updated_at else None,
        'payment_history': payment_history
    }

def calculate_sale_item_unit_tax(sale_item):
    qty = int(sale_item.quantity or 0)
    if qty <= 0:
        return Decimal('0.00')
    return (to_decimal(sale_item.tax or 0) / Decimal(qty)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

def get_returned_quantity_map_for_sale(sale_id):
    rows = (
        db.session.query(
            ReturnExchangeItem.original_sale_item_id,
            func.sum(ReturnExchangeItem.quantity)
        )
        .join(ReturnExchange, ReturnExchange.id == ReturnExchangeItem.return_exchange_id)
        .filter(
            ReturnExchange.original_sale_id == sale_id,
            ReturnExchangeItem.movement == 'return',
            ReturnExchangeItem.original_sale_item_id.isnot(None)
        )
        .group_by(ReturnExchangeItem.original_sale_item_id)
        .all()
    )
    return {sale_item_id: int(qty or 0) for sale_item_id, qty in rows}

# Database Models
class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    # Werkzeug's default scrypt hash is ~162 characters. The historical 120
    # limit only "worked" because SQLite ignores VARCHAR lengths; any stricter
    # backend would store a truncated hash that can never be verified.
    password = db.Column(db.String(255), nullable=False)
    email = db.Column(db.String(254), nullable=True)
    email_auth_version = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    role = db.Column(db.String(20), default='cashier')
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=False, index=True)

class AppSetting(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(100), unique=True, nullable=False)
    value = db.Column(db.Text, nullable=False)

class Branch(db.Model):
    """Multi-branch support for POS system"""
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    code = db.Column(db.String(20), unique=True, nullable=False)
    address = db.Column(db.String(300))
    phone = db.Column(db.String(30))
    email = db.Column(db.String(100))
    is_active = db.Column(db.Boolean, default=True)
    is_default = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'code': self.code,
            'address': self.address,
            'phone': self.phone,
            'email': self.email,
            'is_active': self.is_active,
            'is_default': self.is_default,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None
        }


class MemoryRegistry(db.Model):
    """Local, queryable registry of records accepted by the memory backend.

    The memory content remains owned by the configured embedded backend.  This
    table intentionally stores only a short, validated display summary plus
    self-improvement scoring metadata so the management API can enforce
    ownership, rank memories by feedback & recency, and prune failing lessons.
    """
    __tablename__ = 'memory_registry'

    id = db.Column(db.Integer, primary_key=True)
    memory_id = db.Column(db.String(191), unique=True, nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=False, index=True)
    scope = db.Column(db.String(20), nullable=False, default='private')
    summary = db.Column(db.String(500), nullable=False)
    source = db.Column(db.String(50), nullable=False, default='manual')
    # Always-on memories (saved with "#remember") are injected into every turn,
    # not only when retrieval finds them relevant.
    pinned = db.Column(db.Boolean, nullable=False, default=False)
    # Self-improvement cognitive tier & feedback telemetry.
    memory_type = db.Column(db.String(30), nullable=False, default='semantic')
    confidence = db.Column(db.Float, nullable=False, default=0.7)
    positive_count = db.Column(db.Integer, nullable=False, default=0)
    negative_count = db.Column(db.Integer, nullable=False, default=0)
    use_count = db.Column(db.Integer, nullable=False, default=0)
    last_used_at = db.Column(db.DateTime, nullable=True)
    status = db.Column(db.String(20), nullable=False, default='active')
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        db.CheckConstraint("scope IN ('private', 'branch_shared')", name='ck_memory_registry_scope'),
        db.Index('idx_memory_registry_owner', 'user_id', 'branch_id', 'scope'),
    )

    def to_dict(self):
        return {
            'id': self.memory_id,
            'scope': self.scope,
            'summary': self.summary,
            'source': self.source,
            'pinned': bool(self.pinned),
            'memory_type': self.memory_type or 'semantic',
            'confidence': round(float(self.confidence if self.confidence is not None else 0.7), 3),
            'positive_count': int(self.positive_count or 0),
            'negative_count': int(self.negative_count or 0),
            'use_count': int(self.use_count or 0),
            'last_used_at': self.last_used_at.isoformat() if self.last_used_at else None,
            'status': self.status or 'active',
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
        }


class MemoryAudit(db.Model):
    """Append-only local audit trail; never persist raw submitted memory text."""
    __tablename__ = 'memory_audit'

    id = db.Column(db.Integer, primary_key=True)
    actor_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    memory_id = db.Column(db.String(191), nullable=True, index=True)
    action = db.Column(db.String(30), nullable=False)
    scope = db.Column(db.String(20), nullable=True)
    details = db.Column(db.String(500), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    __table_args__ = (
        db.Index('idx_memory_audit_actor_branch', 'actor_user_id', 'branch_id', 'created_at'),
    )


class ChatFeedback(db.Model):
    """Per-message thumbs up/down feedback driving Loli's self-improvement loop."""
    __tablename__ = 'chat_feedback'

    id = db.Column(db.Integer, primary_key=True)
    message_key = db.Column(db.String(120), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=False, index=True)
    rating = db.Column(db.Integer, nullable=False)  # 1 = thumbs up, -1 = thumbs down
    reason = db.Column(db.String(60), nullable=True)
    comment = db.Column(db.String(500), nullable=True)
    user_prompt = db.Column(db.String(500), nullable=True)
    assistant_reply = db.Column(db.String(1000), nullable=True)
    mode = db.Column(db.String(20), nullable=True)
    recalled_memory_ids = db.Column(db.Text, nullable=True)
    tools_used = db.Column(db.Text, nullable=True)
    learned_memory_id = db.Column(db.String(191), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        db.CheckConstraint("rating IN (-1, 1)", name='ck_chat_feedback_rating'),
        db.Index('idx_chat_feedback_owner_msg', 'user_id', 'branch_id', 'message_key'),
        db.Index('idx_chat_feedback_owner_created', 'user_id', 'branch_id', 'created_at'),
    )

    def to_dict(self):
        try:
            recalled = json.loads(self.recalled_memory_ids) if self.recalled_memory_ids else []
        except Exception:
            recalled = []
        try:
            tools = json.loads(self.tools_used) if self.tools_used else []
        except Exception:
            tools = []
        return {
            'id': self.id,
            'message_key': self.message_key,
            'rating': int(self.rating),
            'reason': self.reason,
            'comment': self.comment,
            'user_prompt': self.user_prompt,
            'assistant_reply': self.assistant_reply,
            'mode': self.mode or 'agent',
            'recalled_memory_ids': recalled,
            'tools_used': tools,
            'learned_memory_id': self.learned_memory_id,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
        }

def category_chain(category, limit=64):
    """Return ``category``'s ancestors from the root down to the category itself.

    The walk stops after ``limit`` hops (or if a loop somehow exists in the
    data) so a corrupt parent link can never hang a request.
    """
    chain = []
    seen = set()
    node = category
    while node is not None and node.id not in seen and len(chain) < limit:
        seen.add(node.id)
        chain.append(node)
        node = node.parent
    chain.reverse()
    return chain


def category_descendant_ids(category_id, branch_id):
    """Every category below ``category_id`` in the branch, at any depth."""
    rows = db.session.query(Category.id, Category.parent_id).filter(
        Category.branch_id == branch_id).all()
    children = {}
    for row_id, row_parent in rows:
        children.setdefault(row_parent, []).append(row_id)

    descendants = []
    seen = {category_id}
    pending = list(children.get(category_id, []))
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        descendants.append(current)
        pending.extend(children.get(current, []))
    return descendants


def category_paths(categories):
    """Map ``id → (path, depth)`` using only the rows passed in.

    List endpoints already have every category in memory, so this keeps the
    path/depth enrichment free of lazy parent queries per row.
    """
    names = {category.id: category.name for category in categories}
    parents = {category.id: category.parent_id for category in categories}
    paths = {}
    for category_id in names:
        parts, seen, node = [], set(), category_id
        while node and node not in seen and len(parts) < 64:
            seen.add(node)
            if names.get(node):
                parts.append(names[node])
            node = parents.get(node)
        parts.reverse()
        paths[category_id] = (' / '.join(parts) or names.get(category_id, ''),
                              max(len(parts) - 1, 0))
    return paths


def order_categories_by_tree(categories):
    """Order rows so every subcategory sits directly under its parent.

    Siblings keep the incoming order (``sort_order`` then name), which is what
    the category table and the POS shelf buttons both want.
    """
    by_parent = {}
    for category in categories:
        by_parent.setdefault(category.parent_id, []).append(category)

    ordered = []
    placed = set()

    def walk(category):
        if category.id in placed:
            return
        placed.add(category.id)
        ordered.append(category)
        for child in by_parent.get(category.id, []):
            walk(child)

    for category in by_parent.get(None, []):
        walk(category)
    # A subcategory whose parent is filtered out (inactive) or missing still
    # needs a home at the end of the list instead of disappearing.
    for category in categories:
        if category.id not in placed:
            walk(category)
    return ordered


class Category(db.Model):
    """Categories belong to one branch and may share names across branches."""
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), nullable=False)
    description = db.Column(db.String(200))
    color = db.Column(db.String(7), default='#6c757d')  # Hex color for UI display
    is_active = db.Column(db.Boolean, default=True)
    sort_order = db.Column(db.Integer, default=0)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'))
    parent_id = db.Column(db.Integer, db.ForeignKey('category.id'))
    # Only one category per shelf (branch + parent). The same leaf name may
    # repeat under different parents -- ``256GB`` exists for more than one
    # phone model -- and the API asks for confirmation before allowing it.
    # Top-level names stay unique per branch through that API check because
    # SQLite treats NULL parent ids as distinct inside a composite UNIQUE.
    __table_args__ = (db.UniqueConstraint('branch_id', 'parent_id', 'name',
                                          name='uq_category_branch_parent_name'),)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    # Relationships
    products = db.relationship('Product', backref='category_ref', lazy=True, foreign_keys='Product.category_id')
    suppliers = db.relationship('Supplier', backref='category_ref', lazy=True, foreign_keys='Supplier.category_id')
    branch = db.relationship('Branch', backref='categories')
    parent = db.relationship('Category', remote_side=[id], backref=db.backref('children', lazy=True))
    
    def to_dict(self, include_counts=True):
        chain = category_chain(self)
        return {
            'id': self.id,
            'name': self.name,
            'description': self.description,
            'color': self.color,
            'is_active': self.is_active,
            'sort_order': self.sort_order,
            'branch_id': self.branch_id,
            'parent_id': self.parent_id,
            'parent_name': self.parent.name if self.parent else None,
            'parent_path': ' / '.join(node.name for node in chain[:-1]) if len(chain) > 1 else None,
            'top_level_category': chain[0].name if chain else self.name,
            # Full shelf path and nesting depth, so the dashboard can indent
            # trees and the POS can explain a deep subcategory on hover.
            'path': ' / '.join(node.name for node in chain) if chain else self.name,
            'depth': max(len(chain) - 1, 0),
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
            'product_count': Product.query.filter_by(category_id=self.id).count() if include_counts else 0,
            'supplier_count': Supplier.query.filter_by(category_id=self.id).count() if include_counts else 0
        }

class Unit(db.Model):
    """A measurement unit (gram, pound, liter, piece...) with conversion links.

    Units are grouped by ``unit_type``. Exactly one unit per group is the base
    (``base_unit_id`` is NULL and its factor is 1.0); every other unit points
    directly at its group base with a multiplicative ``factor_to_base``, so any
    two units of the same group convert through the base:

        quantity_in_base = quantity * from_unit.factor_to_base
        quantity_in_to   = quantity_in_base / to_unit.factor_to_base

    One-hop links to a root keep the conversion graph cycle-free by design.
    The whole list is editable by managers in Settings -> Units of Measurement.
    """
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), nullable=False)
    symbol = db.Column(db.String(15), nullable=False)
    unit_type = db.Column(db.String(20), nullable=False, default='count')
    base_unit_id = db.Column(db.Integer, db.ForeignKey('unit.id'))
    factor_to_base = db.Column(db.Float, nullable=False, default=1.0)
    is_active = db.Column(db.Boolean, default=True)
    sort_order = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    base_unit = db.relationship('Unit', remote_side=[id], backref='child_units')

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'symbol': self.symbol,
            'unit_type': self.unit_type,
            'unit_type_label': UNIT_TYPE_LABELS.get(self.unit_type, self.unit_type),
            'base_unit_id': self.base_unit_id,
            'base_unit_name': self.base_unit.name if self.base_unit else None,
            'base_unit_symbol': self.base_unit.symbol if self.base_unit else None,
            'factor_to_base': self.factor_to_base,
            'is_active': bool(self.is_active),
            'sort_order': self.sort_order
        }

class Product(db.Model):
    __table_args__ = (db.UniqueConstraint('branch_id', 'barcode', name='uq_product_branch_barcode'),
                      db.UniqueConstraint('branch_id', 'sku', name='uq_product_branch_sku'),
                      db.UniqueConstraint('branch_id', 'product_number', name='uq_product_branch_product_number'),
                      db.UniqueConstraint('branch_id', 'catalog_id', name='uq_product_branch_catalog'))
    id = db.Column(db.Integer, primary_key=True)
    barcode = db.Column(db.String(255))  # Physical scan value (supports slash-separated multi-barcodes); unique inside a branch.
    sku = db.Column(db.String(100, collation='NOCASE'))  # Optional internal stock code, not a barcode.
    product_number = db.Column(db.String(100, collation='NOCASE'))  # Optional client product code, branch-unique.
    product_code = db.synonym('product_number')
    catalog_id = db.Column(db.String(64), default=lambda: uuid.uuid4().hex)
    name = db.Column(db.String(200), nullable=False)
    price = db.Column(db.Float, nullable=False)
    cost = db.Column(db.Float)
    stock = db.Column(db.Integer, default=0)
    category = db.Column(db.String(50))  # Legacy field, kept for backward compatibility
    category_id = db.Column(db.Integer, db.ForeignKey('category.id'))  # New foreign key
    unit_id = db.Column(db.Integer, db.ForeignKey('unit.id'))  # How quantities of this product are counted
    tax_rate = db.Column(db.Float, default=0.0)
    photo_filename = db.Column(db.String(255))
    reorder_point = db.Column(db.Integer, default=10)
    reorder_quantity = db.Column(db.Integer, default=50)
    reorder_enabled = db.Column(db.Boolean, default=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    unit_ref = db.relationship('Unit', backref='products')

class Supplier(db.Model):
    """Shared supplier; branch_id records where it was first created."""
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    contact_person = db.Column(db.String(100))
    phone = db.Column(db.String(20))
    email = db.Column(db.String(120))
    address = db.Column(db.String(250))
    payment_terms = db.Column(db.String(120))
    lead_time_days = db.Column(db.Integer)
    is_active = db.Column(db.Boolean, default=True)
    notes = db.Column(db.String(300))
    # Enhanced fields
    category = db.Column(db.String(50))  # Legacy field, kept for backward compatibility
    category_id = db.Column(db.Integer, db.ForeignKey('category.id'))  # New foreign key
    tax_id = db.Column(db.String(50))
    website = db.Column(db.String(200))
    bank_name = db.Column(db.String(100))
    bank_account = db.Column(db.String(50))
    quality_rating = db.Column(db.Float, default=0.0)
    delivery_rating = db.Column(db.Float, default=0.0)
    total_orders = db.Column(db.Integer, default=0)
    on_time_deliveries = db.Column(db.Integer, default=0)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

class PurchaseOrder(db.Model):
    """Shared purchase register; items retain their catalog product branches."""
    id = db.Column(db.Integer, primary_key=True)
    po_number = db.Column(db.String(40), unique=True, nullable=False)
    supplier_id = db.Column(db.Integer, db.ForeignKey('supplier.id'), nullable=False)
    status = db.Column(db.String(25), default='draft')  # draft, pending, approved, partially_received, received, cancelled
    total_amount = db.Column(db.Float, default=0.0)
    expected_delivery_date = db.Column(db.DateTime)
    notes = db.Column(db.String(300))
    created_by = db.Column(db.Integer, db.ForeignKey('user.id'))
    approved_by = db.Column(db.Integer, db.ForeignKey('user.id'))
    approved_at = db.Column(db.DateTime)
    cancelled_at = db.Column(db.DateTime)
    cancelled_reason = db.Column(db.String(300))
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    supplier = db.relationship('Supplier', backref='purchase_orders')
    creator = db.relationship('User', foreign_keys=[created_by], backref='created_purchase_orders')
    approver = db.relationship('User', foreign_keys=[approved_by], backref='approved_purchase_orders')

class PurchaseOrderItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    purchase_order_id = db.Column(db.Integer, db.ForeignKey('purchase_order.id'), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey('product.id'), nullable=False)
    ordered_qty = db.Column(db.Integer, nullable=False)
    received_qty = db.Column(db.Integer, default=0)
    unit_cost = db.Column(db.Float, default=0.0)

    purchase_order = db.relationship('PurchaseOrder', backref='items')
    product = db.relationship('Product', backref='purchase_order_items')


class ReceiptRequest(db.Model):
    """Independent durable receipt retry ledger, retained after history deletion."""
    key = db.Column(db.String(128), primary_key=True)
    fingerprint = db.Column(db.String(64), nullable=False)
    response_json = db.Column(db.Text, nullable=False)


class GoodsReceipt(db.Model):
    """Immutable record of one verified stock posting (including partial receipts)."""
    id = db.Column(db.Integer, primary_key=True)
    number = db.Column(db.String(40), unique=True, nullable=False)
    purchase_order_id = db.Column(db.Integer, db.ForeignKey('purchase_order.id'), nullable=False, index=True)
    actor_id = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False)
    snapshot = db.Column(db.JSON, nullable=False)


class PurchaseInvoice(db.Model):
    """One supplier invoice for the fully received PO, independent of stock."""
    purchase_order_id = db.Column(db.Integer, db.ForeignKey('purchase_order.id'), primary_key=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey('supplier.id'), nullable=False)
    supplier_reference = db.Column(db.String(120, collation='NOCASE'), nullable=False)
    invoice_date = db.Column(db.Date, nullable=False)
    total_minor = db.Column(db.BigInteger, nullable=False)
    currency = db.Column(db.String(12), nullable=False)
    actor_id = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False)
    snapshot = db.Column(db.JSON, nullable=False)
    __table_args__ = (db.UniqueConstraint('supplier_id', 'supplier_reference'),)

class SupplierCommunication(db.Model):
    """Track supplier communications and interactions"""
    id = db.Column(db.Integer, primary_key=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey('supplier.id'), nullable=False)
    communication_type = db.Column(db.String(20), nullable=False)  # call, email, meeting, other
    subject = db.Column(db.String(200))
    content = db.Column(db.Text)
    created_by = db.Column(db.Integer, db.ForeignKey('user.id'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    supplier = db.relationship('Supplier', backref='communications')
    creator = db.relationship('User', backref='supplier_communications')

class SupplierPriceAgreement(db.Model):
    """Supplier-specific product pricing agreements"""
    id = db.Column(db.Integer, primary_key=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey('supplier.id'), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey('product.id'), nullable=False)
    agreed_price = db.Column(db.Float, nullable=False)
    valid_from = db.Column(db.DateTime, default=datetime.utcnow)
    valid_to = db.Column(db.DateTime)
    notes = db.Column(db.String(200))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    supplier = db.relationship('Supplier', backref='price_agreements')
    product = db.relationship('Product', backref='supplier_prices')

# Warehouse Management Models
class WarehouseInventory(db.Model):
    """Shared warehouse stock; branch_id records the purchase order's origin."""
    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey('product.id'), nullable=False)
    quantity = db.Column(db.Integer, default=0)
    location = db.Column(db.String(50))  # e.g., "Shelf A1", "Bin B2"
    batch_number = db.Column(db.String(50))  # Track by PO number
    received_date = db.Column(db.DateTime, default=datetime.utcnow)
    expiry_date = db.Column(db.DateTime)  # Optional for perishables
    unit_cost = db.Column(db.Float)  # Cost at time of receiving
    notes = db.Column(db.String(200))
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    product = db.relationship('Product', backref='warehouse_items')

class TransferRequest(db.Model):
    """Durable retry result, independent of deletable catalog/history rows.

    Historical identifiers intentionally have no foreign keys. Never cascade or
    prune these tombstones when products or warehouse transfer history is purged.
    """
    key = db.Column(db.String(128), primary_key=True)
    fingerprint = db.Column(db.String(64), nullable=False)
    target_product_id = db.Column(db.Integer)
    resulting_stock = db.Column(db.Integer)
    transfer_id = db.Column(db.Integer)


class WarehouseTransfer(db.Model):
    """Records transfers from the shared warehouse into a target branch's stock."""
    id = db.Column(db.Integer, primary_key=True)
    idempotency_key = db.Column(db.String(128), unique=True)
    request_fingerprint = db.Column(db.String(64))
    target_product_id = db.Column(db.Integer)  # Historical destination (may later be deleted).
    resulting_stock = db.Column(db.Integer)
    product_id = db.Column(db.Integer, db.ForeignKey('product.id'), nullable=True)
    transfer_batch_id = db.Column(db.String(64), index=True)
    history_snapshot = db.Column(db.Text)  # Immutable display/identifier evidence, not live catalog data.
    quantity = db.Column(db.Integer, nullable=False)
    from_warehouse = db.Column(db.Boolean, default=True)  # True = warehouse to stock
    batch_number = db.Column(db.String(50))  # Reference to warehouse batch
    performed_by = db.Column(db.Integer, db.ForeignKey('user.id'))
    notes = db.Column(db.String(200))
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    product = db.relationship('Product', backref='transfers')
    performer = db.relationship('User', backref='warehouse_transfers')


class StockMovement(db.Model):
    """Durable per-item stock-in / stock-out log for manual and bulk stock changes."""
    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey('product.id'), nullable=True, index=True)
    catalog_id = db.Column(db.String(32), index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True, index=True)
    direction = db.Column(db.String(8), nullable=False, index=True)  # 'in' or 'out'
    movement_type = db.Column(db.String(40), nullable=False, index=True)
    quantity = db.Column(db.Integer, nullable=False)
    voucher = db.Column(db.String(128))
    notes = db.Column(db.String(300))
    actor_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    occurred_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)


_UNSET_BRANCH = object()


def record_stock_movement(
    product,
    direction,
    movement_type,
    quantity,
    *,
    branch_id=_UNSET_BRANCH,
    voucher=None,
    notes=None,
    actor_id=None,
    occurred_at=None,
):
    """Record a durable stock-in/out event for a product (caller commits)."""
    qty = int(quantity or 0)
    if qty <= 0 or product is None:
        return None
    resolved_actor = actor_id
    if resolved_actor is None:
        try:
            resolved_actor = session.get('user_id')
        except RuntimeError:
            resolved_actor = None
    resolved_branch = product.branch_id if branch_id is _UNSET_BRANCH else branch_id
    movement = StockMovement(
        product_id=product.id,
        catalog_id=product.catalog_id,
        branch_id=resolved_branch,
        direction='in' if direction == 'in' else 'out',
        movement_type=str(movement_type or 'manual_adjustment'),
        quantity=qty,
        voucher=str(voucher or '')[:128] or None,
        notes=str(notes or '')[:300] or None,
        actor_id=resolved_actor,
        occurred_at=occurred_at or datetime.utcnow(),
    )
    db.session.add(movement)
    return movement


def snapshot_warehouse_transfer(transfer):
    """Capture once, including empty values; later catalog edits must not leak in."""
    if transfer.history_snapshot:
        return json.loads(transfer.history_snapshot)
    product = transfer.product or (db.session.get(Product, transfer.product_id) if transfer.product_id else None)
    branch = db.session.get(Branch, transfer.branch_id) if transfer.branch_id else None
    performer = transfer.performer or (db.session.get(User, transfer.performed_by) if transfer.performed_by else None)
    data = {
        'product_id': transfer.product_id,
        'product_name': product.name if product else 'Unknown',
        'barcode': product.barcode if product else None,
        'sku': product.sku if product else None,
        'product_code': product.product_number if product else None,
        'category': category_paths_for_products([product]).get(product.category_id, (product.category or '', None))[0] if product else '',
        'unit': product.unit_ref.symbol if product and product.unit_ref else 'unit',
        'target_branch_name': branch.name if branch else 'Unknown',
        'performed_by': performer.username if performer else None,
        'source_warehouse': 'Shared warehouse',
    }
    transfer.history_snapshot = json.dumps(data, ensure_ascii=False)
    return data


def serialize_warehouse_transfer(transfer):
    data = dict(snapshot_warehouse_transfer(transfer))
    data.update(id=transfer.id, reference=f'WT-{transfer.id:08d}',
        transfer_batch_id=transfer.transfer_batch_id,
        product_number=data.get('product_code'), target_product_id=transfer.target_product_id,
        target_branch_id=transfer.branch_id, quantity=transfer.quantity,
        from_warehouse=transfer.from_warehouse, batch_number=transfer.batch_number,
        notes=transfer.notes, created_at=transfer.created_at.isoformat() if transfer.created_at else None,
        print_url=url_for('print_warehouse_transfer', transfer_id=transfer.id))
    return data


def _format_transfer_utc(iso_value):
    if not iso_value:
        return 'Unknown timestamp'
    try:
        parsed = datetime.fromisoformat(str(iso_value).replace('Z', '+00:00'))
        return parsed.strftime('%Y-%m-%d %H:%M UTC')
    except ValueError:
        return f'{iso_value} (UTC)'


def serialize_warehouse_transfer_batch(transfers):
    """Serialize one or more WarehouseTransfer rows as a single batch record."""
    ordered = sorted(transfers, key=lambda row: row.id)
    lines = [serialize_warehouse_transfer(row) for row in ordered]
    primary = ordered[0]
    first = lines[0]
    last = lines[-1]
    item_count = len(lines)
    total_quantity = sum(int(line.get('quantity') or 0) for line in lines)
    distinct_notes = []
    for line in lines:
        note_text = (line.get('notes') or '').strip()
        if note_text and note_text not in distinct_notes:
            distinct_notes.append(note_text)
    shared_notes = distinct_notes[0] if len(distinct_notes) == 1 else (' | '.join(distinct_notes) if distinct_notes else None)
    distinct_batches = []
    for line in lines:
        b = (line.get('batch_number') or '').strip()
        if b and b not in distinct_batches:
            distinct_batches.append(b)
    units = {line.get('unit') or 'unit' for line in lines}
    common_unit = next(iter(units)) if len(units) == 1 else 'units'
    summary_name = (
        first['product_name'] if item_count == 1
        else f"{first['product_name']} (+{item_count - 1} more)"
    )
    return {
        'id': primary.id,
        'reference': f'WT-{primary.id:08d}',
        'transfer_batch_id': primary.transfer_batch_id,
        'is_batch': bool(primary.transfer_batch_id) or item_count > 1,
        'item_count': item_count,
        'total_quantity': total_quantity,
        'quantity': total_quantity,
        'unit': common_unit,
        'product_id': first.get('product_id') if item_count == 1 else None,
        'product_name': summary_name,
        'barcode': first.get('barcode') if item_count == 1 else None,
        'sku': first.get('sku') if item_count == 1 else None,
        'product_code': first.get('product_code') if item_count == 1 else None,
        'product_number': first.get('product_code') if item_count == 1 else None,
        'category': first.get('category') if item_count == 1 else '',
        'batch_number': distinct_batches[0] if len(distinct_batches) == 1 else (f'{len(distinct_batches)} lots' if distinct_batches else None),
        'target_product_id': first.get('target_product_id') if item_count == 1 else None,
        'target_branch_id': primary.branch_id,
        'target_branch_name': first.get('target_branch_name') or 'Unknown',
        'source_warehouse': first.get('source_warehouse') or 'Shared warehouse',
        'performed_by': first.get('performed_by'),
        'from_warehouse': primary.from_warehouse,
        'notes': shared_notes,
        'has_distinct_notes': len(distinct_notes) > 1,
        'created_at': first.get('created_at'),
        'completed_at': last.get('created_at'),
        'created_at_display': _format_transfer_utc(first.get('created_at')),
        'print_url': url_for('print_warehouse_transfer', transfer_id=primary.id),
        'items': lines,
    }

class DeletedSaleRequest(db.Model):
    """Independent offline-retry tombstone; never replay a deleted sale into stock."""
    transaction_id = db.Column(db.String(128), primary_key=True)
    branch_id = db.Column(db.Integer, nullable=False)
    deleted_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class CheckoutRequest(db.Model):
    """Immutable acceptance evidence, independent of deletable sales/catalogue.

    Historical IDs deliberately have no cascading foreign keys. Never prune this
    ledger: a browser can retry long after a receipt or product is deleted.
    """
    transaction_id = db.Column(db.String(128), primary_key=True)
    fingerprint = db.Column(db.String(64), nullable=False)
    user_id = db.Column(db.Integer, nullable=False)
    branch_id = db.Column(db.Integer, nullable=False)
    device_id = db.Column(db.String(128))
    occurred_at = db.Column(db.String(64))
    offline = db.Column(db.Boolean, nullable=False, default=False)
    accepted_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    response_json = db.Column(db.Text, nullable=False)


class CashierShift(db.Model):
    """Cashier shift lifecycle and cash drawer reconciliation."""
    __tablename__ = 'cashier_shift'

    id = db.Column(db.Integer, primary_key=True)
    shift_number = db.Column(db.String(40), unique=True, nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=False, index=True)
    status = db.Column(db.String(20), nullable=False, default='open', index=True)
    opened_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    closed_at = db.Column(db.DateTime, nullable=True, index=True)
    closed_by_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    opening_cash = db.Column(db.Float, nullable=False, default=0.0)
    expected_cash = db.Column(db.Float, nullable=True)
    closing_cash = db.Column(db.Float, nullable=True)
    cash_variance = db.Column(db.Float, nullable=True)
    sales_count = db.Column(db.Integer, nullable=False, default=0)
    total_sales = db.Column(db.Float, nullable=False, default=0.0)
    cash_sales_total = db.Column(db.Float, nullable=False, default=0.0)
    non_cash_sales_total = db.Column(db.Float, nullable=False, default=0.0)
    refunds_total = db.Column(db.Float, nullable=False, default=0.0)
    opening_notes = db.Column(db.String(300), nullable=True)
    closing_notes = db.Column(db.String(300), nullable=True)

    user = db.relationship('User', foreign_keys=[user_id], backref='cashier_shifts')
    closed_by = db.relationship('User', foreign_keys=[closed_by_user_id])
    branch = db.relationship('Branch', backref='cashier_shifts')


class Sale(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    transaction_id = db.Column(db.String(128), unique=True)
    date = db.Column(db.DateTime, default=datetime.utcnow)
    total = db.Column(db.Float, nullable=False)
    tax = db.Column(db.Float, nullable=False)
    cash_received = db.Column(db.Float)
    refund_amount = db.Column(db.Float, default=0.0)
    payment_method = db.Column(db.String(20))
    payment_breakdown = db.Column(db.Text)
    receipt_snapshot = db.Column(db.Text)
    # The customer the cashier selected at checkout. Credit and delivery sales
    # are also linked through debt/delivery rows, but this keeps every sale the
    # customer made (cash included) in their purchase history.
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'))
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'))
    shift_id = db.Column(db.Integer, db.ForeignKey('cashier_shift.id'), nullable=True, index=True)
    coupon_code = db.Column(db.String(40))
    coupon_discount = db.Column(db.Float, default=0.0)
    rounding_adjustment = db.Column(db.Float, default=0.0)
    user = db.relationship('User', backref='sales')
    shift = db.relationship('CashierShift', backref='sales')

# Database Model for Promotions
class Promotion(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey('product.id'), nullable=False)
    discount_type = db.Column(db.String(10), nullable=False)  # 'percent' or 'fixed'
    discount_value = db.Column(db.Float, nullable=False)     # e.g., 10 for 10%, or $2 off
    start_date = db.Column(db.DateTime, nullable=False)
    end_date = db.Column(db.DateTime, nullable=False)
    product = db.relationship('Product', backref='promotions')

# Database Model for Coupons (managed in the Promotions tab)
class Coupon(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(40), nullable=False, unique=True, index=True)
    name = db.Column(db.String(120))
    discount_type = db.Column(db.String(10), nullable=False, default='percent')
    discount_value = db.Column(db.Float, nullable=False, default=0.0)
    coupon_kind = db.Column(db.String(20), nullable=False, default='time_based')
    start_date = db.Column(db.DateTime)
    end_date = db.Column(db.DateTime)
    usage_limit = db.Column(db.Integer)
    used_count = db.Column(db.Integer, nullable=False, default=0)
    min_subtotal = db.Column(db.Float, default=0.0)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


def active_promotion_prices(product, now=None):
    """Return the discounted prices implied by currently-active promotions for a product.

    Only promotions whose [start_date, end_date] window contains ``now``
    (Asia/Yangon, matching how promotions are stored) are considered.
    Returns a list of rounded Decimal prices; an empty list means no active
    promotion applies, i.e. only the normal price is valid.
    """
    if not product:
        return []
    myanmar_tz = pytz.timezone('Asia/Yangon')
    now = now or datetime.now(myanmar_tz)
    normal_price = to_decimal(product.price or 0)
    prices = []
    for promo in (product.promotions or []):
        start = promo.start_date
        end = promo.end_date
        if start.tzinfo is None:
            start = myanmar_tz.localize(start)
        if end.tzinfo is None:
            end = myanmar_tz.localize(end)
        if not (start <= now <= end):
            continue
        try:
            discount_value = to_decimal(promo.discount_value or 0)
        except Exception:
            continue
        if promo.discount_type == 'percent':
            candidate = normal_price - normal_price * discount_value / Decimal('100')
        elif promo.discount_type == 'fixed':
            candidate = normal_price - discount_value
        else:
            continue
        prices.append(round_money(max(candidate, Decimal('0'))))
    return prices


class SaleItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    sale_id = db.Column(db.Integer, db.ForeignKey('sale.id'))
    product_id = db.Column(db.Integer, db.ForeignKey('product.id'))
    quantity = db.Column(db.Integer, nullable=False)
    price = db.Column(db.Float, nullable=False)
    original_price = db.Column(db.Float)
    discount_amount = db.Column(db.Float, default=0.0)
    tax = db.Column(db.Float, nullable=False)

class ReturnExchange(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    workflow_id = db.Column(db.String(36), unique=True, nullable=False)
    mode = db.Column(db.String(20), nullable=False)  # return or exchange
    original_sale_id = db.Column(db.Integer, db.ForeignKey('sale.id'), nullable=False)
    adjustment_sale_id = db.Column(db.Integer, db.ForeignKey('sale.id'))
    return_total = db.Column(db.Float, default=0.0)
    exchange_total = db.Column(db.Float, default=0.0)
    net_total = db.Column(db.Float, default=0.0)
    refund_amount = db.Column(db.Float, default=0.0)
    collected_amount = db.Column(db.Float, default=0.0)
    settlement_method = db.Column(db.String(30))
    notes = db.Column(db.String(300))
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    shift_id = db.Column(db.Integer, db.ForeignKey('cashier_shift.id'), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    original_sale = db.relationship('Sale', foreign_keys=[original_sale_id], backref='return_exchange_records')
    adjustment_sale = db.relationship('Sale', foreign_keys=[adjustment_sale_id], backref='adjustment_for_returns')
    user = db.relationship('User', backref='processed_return_exchanges')
    shift = db.relationship('CashierShift', backref='return_exchanges')

class ReturnExchangeItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    return_exchange_id = db.Column(db.Integer, db.ForeignKey('return_exchange.id'), nullable=False)
    original_sale_item_id = db.Column(db.Integer, db.ForeignKey('sale_item.id'))
    # Nullable: a deleted product keeps its return/exchange history rows and is
    # only unlinked from them, so refunds and returned quantities stay intact.
    product_id = db.Column(db.Integer, db.ForeignKey('product.id'))
    movement = db.Column(db.String(20), nullable=False)  # return or exchange
    quantity = db.Column(db.Integer, nullable=False)
    unit_price = db.Column(db.Float, nullable=False)
    tax_rate = db.Column(db.Float, default=0.0)
    line_total = db.Column(db.Float, nullable=False)
    line_tax = db.Column(db.Float, nullable=False)

    return_exchange = db.relationship('ReturnExchange', backref='items')
    original_sale_item = db.relationship('SaleItem', backref='return_exchange_items')
    product = db.relationship('Product', backref='return_exchange_items')

# New Models for Customer Debt/Credit Feature
class Customer(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    phone = db.Column(db.String(20))
    email = db.Column(db.String(100))
    address = db.Column(db.String(200))
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    # Relationship with debts
    debts = db.relationship('Debt', backref='customer', lazy=True)

class Debt(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=False)
    sale_id = db.Column(db.Integer, db.ForeignKey('sale.id'), nullable=True)
    amount = db.Column(db.Float, nullable=False)
    balance = db.Column(db.Float, nullable=False)  # Remaining balance
    date = db.Column(db.DateTime, default=datetime.utcnow)
    due_date = db.Column(db.DateTime, nullable=True)  # Expected payment date
    status = db.Column(db.String(20), default='pending')  # 'pending', 'partial', 'paid', 'overdue'
    notes = db.Column(db.String(500))
    communication_notes = db.Column(db.Text)  # Track customer communications
    last_contacted_at = db.Column(db.DateTime)  # Last communication date
    created_by = db.Column(db.Integer, db.ForeignKey('user.id'))
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    # Relationship with sale
    sale = db.relationship('Sale', backref='debt', lazy=True)
    creator = db.relationship('User', backref='created_debts')
    
    # Relationship with payments
    payments = db.relationship('DebtPayment', backref='debt', lazy=True, order_by='desc(DebtPayment.payment_date)')

class DebtPayment(db.Model):
    """Track individual payments made towards debts"""
    id = db.Column(db.Integer, primary_key=True)
    debt_id = db.Column(db.Integer, db.ForeignKey('debt.id'), nullable=False)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=False)
    amount = db.Column(db.Float, nullable=False)
    payment_date = db.Column(db.DateTime, default=datetime.utcnow)
    notes = db.Column(db.String(500))
    processed_by = db.Column(db.Integer, db.ForeignKey('user.id'))
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    # Relationships
    customer = db.relationship('Customer', backref='debt_payments')
    processor = db.relationship('User', backref='processed_debt_payments')

class Delivery(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    delivery_number = db.Column(db.String(40), unique=True, nullable=False)
    sale_id = db.Column(db.Integer, db.ForeignKey('sale.id'), nullable=False, unique=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'))
    stage = db.Column(db.String(20), default='to_deliver', nullable=False)
    priority = db.Column(db.String(20), default='normal', nullable=False)
    # Driver-facing money state: 'cash_on_delivery' collects at the door,
    # 'paid' means the bill was already settled at the counter.
    payment_status = db.Column(db.String(20), default=DEFAULT_DELIVERY_PAYMENT_STATUS,
                               server_default=DEFAULT_DELIVERY_PAYMENT_STATUS, nullable=False)
    # True when the delivery fee was charged with the sale total at checkout
    # (an "already paid" delivery), so it must never be collected twice.
    fee_included_in_sale = db.Column(db.Boolean, default=False, nullable=False, server_default='0')
    recipient_name = db.Column(db.String(120))
    recipient_phone = db.Column(db.String(30))
    delivery_address = db.Column(db.String(300))
    township = db.Column(db.String(120))
    instructions = db.Column(db.String(400))
    courier_name = db.Column(db.String(120))
    courier_phone = db.Column(db.String(30))
    tracking_code = db.Column(db.String(120))
    delivery_fee = db.Column(db.Float, default=0.0)
    scheduled_at = db.Column(db.DateTime)
    packaged_at = db.Column(db.DateTime)
    out_for_delivery_at = db.Column(db.DateTime)
    delivered_at = db.Column(db.DateTime)
    cancelled_at = db.Column(db.DateTime)
    proof_note = db.Column(db.String(300))
    created_by = db.Column(db.Integer, db.ForeignKey('user.id'))
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    sale = db.relationship('Sale', backref=db.backref('delivery', uselist=False))
    customer = db.relationship('Customer', backref='deliveries')
    creator = db.relationship('User', backref='created_deliveries')


from delivery_operations import DeliveryOperations, utc_naive
delivery_operations = DeliveryOperations(globals())
DeliveryEvent = delivery_operations.Event
app.extensions['delivery_operations'] = delivery_operations


class AuditLog(db.Model):
    """Immutable history of committed business-data changes."""
    __tablename__ = 'audit_log'

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    actor_user_id = db.Column(db.Integer, nullable=True)
    actor_username = db.Column(db.String(80), nullable=False, default='System')
    actor_role = db.Column(db.String(20), nullable=True)
    branch_id = db.Column(db.Integer, nullable=True)
    branch_name = db.Column(db.String(100), nullable=True)
    category = db.Column(db.String(40), nullable=False)
    action = db.Column(db.String(20), nullable=False)
    entity_type = db.Column(db.String(80), nullable=False)
    entity_id = db.Column(db.String(128), nullable=True)
    entity_label = db.Column(db.String(200), nullable=True)
    summary = db.Column(db.String(300), nullable=False)
    # New records keep details in compact zlib-compressed UTF-8 JSON. The old
    # text column remains temporarily readable for rolling upgrades/backups.
    changes_blob = db.Column(db.LargeBinary, nullable=True)
    changes_json = db.Column(db.Text, nullable=True)
    request_method = db.Column(db.String(10), nullable=True)
    request_path = db.Column(db.String(300), nullable=True)
    ip_address = db.Column(db.String(64), nullable=True)
    user_agent = db.Column(db.String(300), nullable=True)

    __table_args__ = (
        db.Index('idx_audit_log_branch_created', 'branch_id', 'created_at'),
        db.Index('idx_audit_log_category_created', 'category', 'created_at'),
        db.Index('idx_audit_log_action_created', 'action', 'created_at'),
    )


class CatalogCommit(db.Model):
    """Mini version-control commit for bulk product catalog imports and rollbacks."""
    __tablename__ = 'catalog_commit'

    id = db.Column(db.Integer, primary_key=True)
    commit_hash = db.Column(db.String(16), unique=True, nullable=False, index=True)
    parent_commit_id = db.Column(db.Integer, db.ForeignKey('catalog_commit.id'), nullable=True)
    kind = db.Column(db.String(20), nullable=False, default='import')  # 'import' or 'rollback'
    scope = db.Column(db.String(20), nullable=False, default='current')  # 'current' or 'all'
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True)
    target_branch_ids_json = db.Column(db.Text, nullable=False)
    message = db.Column(db.String(200), nullable=False)
    author_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    author_username = db.Column(db.String(80), nullable=False, default='System')
    source_filename = db.Column(db.String(200), nullable=True)
    summary_json = db.Column(db.Text, nullable=False)
    diff_blob = db.Column(db.LargeBinary, nullable=True)
    before_snapshot_blob = db.Column(db.LargeBinary, nullable=False)
    after_snapshot_blob = db.Column(db.LargeBinary, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    __table_args__ = (
        db.Index('idx_catalog_commit_scope_branch_id', 'scope', 'branch_id', 'id'),
    )


class WarehouseCommit(db.Model):
    """Mini version-control commit for bulk warehouse Excel imports and rollbacks."""
    __tablename__ = 'warehouse_commit'

    id = db.Column(db.Integer, primary_key=True)
    commit_hash = db.Column(db.String(16), unique=True, nullable=False, index=True)
    parent_commit_id = db.Column(db.Integer, db.ForeignKey('warehouse_commit.id'), nullable=True)
    kind = db.Column(db.String(20), nullable=False, default='import')  # 'import' or 'rollback'
    message = db.Column(db.String(200), nullable=False)
    author_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    author_username = db.Column(db.String(80), nullable=False, default='System')
    source_filename = db.Column(db.String(200), nullable=True)
    summary_json = db.Column(db.Text, nullable=False)
    diff_blob = db.Column(db.LargeBinary, nullable=True)
    before_snapshot_blob = db.Column(db.LargeBinary, nullable=False)
    after_snapshot_blob = db.Column(db.LargeBinary, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)


class BranchStockCommit(db.Model):
    """Audit/version record for bulk branch physical stock adjustments."""
    __tablename__ = 'branch_stock_commit'

    id = db.Column(db.Integer, primary_key=True)
    commit_hash = db.Column(db.String(16), unique=True, nullable=False, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=False, index=True)
    message = db.Column(db.String(200), nullable=False)
    author_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    author_username = db.Column(db.String(80), nullable=False, default='System')
    source_filename = db.Column(db.String(200), nullable=True)
    summary_json = db.Column(db.Text, nullable=False)
    diff_blob = db.Column(db.LargeBinary, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)


AUDIT_CATEGORY_BY_ENTITY = {
    'Sale': 'Sales', 'SaleItem': 'Sales',
    'ReturnExchange': 'Returns & Exchanges',
    'ReturnExchangeItem': 'Returns & Exchanges',
    'Product': 'Products', 'Category': 'Products', 'Unit': 'Products',
    'CatalogCommit': 'Products', 'BranchStockCommit': 'Inventory',
    'WarehouseInventory': 'Inventory', 'WarehouseTransfer': 'Inventory',
    'WarehouseCommit': 'Inventory',
    'PurchaseOrder': 'Purchasing', 'PurchaseOrderItem': 'Purchasing',
    'GoodsReceipt': 'Purchasing', 'PurchaseInvoice': 'Purchasing',
    'Supplier': 'Purchasing', 'SupplierCommunication': 'Purchasing',
    'SupplierPriceAgreement': 'Purchasing',
    'Customer': 'Customers', 'Debt': 'Customers', 'DebtPayment': 'Customers',
    'Delivery': 'Deliveries', 'DeliveryEvent': 'Deliveries',
    'DeliveryProfile': 'Deliveries', 'DeliveryProof': 'Deliveries',
    'Promotion': 'Promotions',
    'CashierShift': 'Shifts',
    'User': 'Users', 'Branch': 'Settings', 'AppSetting': 'Settings',
    'AccountingLedger': 'Accounting',
    'MemoryRegistry': 'AI Assistant', 'MemoryAudit': 'AI Assistant', 'ChatFeedback': 'AI Assistant',
}
AUDIT_SENSITIVE_FIELDS = {
    'password', 'value', 'receipt_snapshot', 'snapshot', 'command', 'details',
    'bank_account', 'tax_id',
    'payment_breakdown', 'phone', 'email', 'address', 'delivery_address',
    'recipient_phone', 'courier_phone', 'notes', 'communication_notes',
    'instructions', 'blob', 'signer_name', 'tracking_url', 'carrier_note', 'delete_reason',
    'diff_blob', 'before_snapshot_blob', 'after_snapshot_blob',
    'comment', 'user_prompt', 'assistant_reply',
}
AUDIT_LABEL_FIELDS = (
    'transaction_id', 'workflow_id', 'po_number', 'delivery_number', 'shift_number', 'commit_hash', 'name',
    'username', 'key', 'sku', 'product_code', 'product_number', 'barcode', 'memory_id', 'batch_number', 'id',
)
AUDIT_TIMEZONE = pytz.timezone('Asia/Yangon')
AUDIT_PAGE_SIZE = 30
# Upper bound on a single TXT download. Larger ranges must be narrowed so one
# export cannot monopolise a Waitress worker thread.
AUDIT_EXPORT_LIMIT = 10000


def encode_audit_changes(changes):
    """Return the smaller of compact JSON and zlib, tagged for decoding."""
    if changes is None or changes == {}:
        return None
    raw = json.dumps(
        changes, ensure_ascii=False, separators=(',', ':'), default=json_default
    ).encode('utf-8')
    compressed = zlib.compress(raw, level=9)
    return (b'Z' + compressed) if len(compressed) < len(raw) else (b'J' + raw)


def decode_audit_changes(row):
    """Read compressed details, falling back to pre-migration JSON text."""
    try:
        if row.changes_blob:
            payload = bytes(row.changes_blob)
            if payload[:1] == b'Z':
                raw = zlib.decompress(payload[1:])
            elif payload[:1] == b'J':
                raw = payload[1:]
            else:
                raise ValueError('Unknown audit detail encoding')
            return json.loads(raw.decode('utf-8'))
        if row.changes_json is not None:
            return json.loads(row.changes_json)
    except (TypeError, ValueError, UnicodeDecodeError, zlib.error, json.JSONDecodeError):
        app.logger.warning('Could not decode audit detail for log %s', getattr(row, 'id', '?'))
        # During rolling migration, a valid legacy copy may still be available.
        if row.changes_json is not None:
            try:
                return json.loads(row.changes_json)
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
    return {}


def migrate_audit_detail_storage(batch_size=500):
    """Add/backfill compact details safely in bounded, restartable batches."""
    inspector = inspect(db.engine)
    if not inspector.has_table('audit_log'):
        return
    audit_columns = {col['name'] for col in inspector.get_columns('audit_log')}
    if 'changes_blob' not in audit_columns:
        try:
            db.session.execute(text('ALTER TABLE audit_log ADD COLUMN changes_blob BLOB'))
            db.session.commit()
        except OperationalError as error:
            db.session.rollback()
            # Another startup may have completed the additive DDL while this
            # process waited for SQLite's writer lock. Re-inspect before failing.
            refreshed = {col['name'] for col in inspect(db.engine).get_columns('audit_log')}
            if 'changes_blob' not in refreshed:
                raise error

    last_id = 0
    while True:
        legacy_rows = db.session.execute(text(
            "SELECT id, changes_json FROM audit_log "
            "WHERE id > :last_id AND changes_json IS NOT NULL "
            "AND changes_blob IS NULL ORDER BY id LIMIT :batch_size"
        ), {'last_id': last_id, 'batch_size': batch_size}).all()
        if not legacy_rows:
            break
        for log_id, raw_details in legacy_rows:
            last_id = log_id
            try:
                parsed = json.loads(raw_details)
                packed = encode_audit_changes(parsed)
                # Empty objects intentionally have no payload; clearing '{}' is
                # still lossless because decode returns the same empty object.
                if packed is None and parsed != {}:
                    continue
            except (TypeError, ValueError, json.JSONDecodeError):
                # Never truncate or discard malformed historical evidence.
                app.logger.warning('Leaving malformed legacy audit detail in row %s', log_id)
                continue
            db.session.execute(text(
                'UPDATE audit_log SET changes_blob = :packed, changes_json = NULL '
                'WHERE id = :id AND changes_blob IS NULL AND changes_json = :original'
            ), {'packed': packed, 'id': log_id, 'original': raw_details})
        db.session.commit()

    # Reconcile interrupted/rolling deployments that temporarily wrote both.
    last_id = 0
    while True:
        duplicate_rows = db.session.execute(text(
            "SELECT id, changes_blob, changes_json FROM audit_log "
            "WHERE id > :last_id AND changes_blob IS NOT NULL "
            "AND changes_json IS NOT NULL ORDER BY id LIMIT :batch_size"
        ), {'last_id': last_id, 'batch_size': batch_size}).all()
        if not duplicate_rows:
            break
        for log_id, blob, raw_details in duplicate_rows:
            last_id = log_id
            try:
                holder = type('AuditDetail', (), {
                    'id': log_id, 'changes_blob': blob, 'changes_json': None
                })()
                if decode_audit_changes(holder) != json.loads(raw_details):
                    continue
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            db.session.execute(text(
                'UPDATE audit_log SET changes_json = NULL '
                'WHERE id = :id AND changes_blob = :blob AND changes_json = :original'
            ), {'id': log_id, 'blob': blob, 'original': raw_details})
        db.session.commit()


def audit_local_datetime(moment):
    """Convert a stored UTC audit timestamp to the business timezone."""
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = pytz.utc.localize(moment)
    else:
        moment = moment.astimezone(pytz.utc)
    return moment.astimezone(AUDIT_TIMEZONE)


def audit_day_utc_bounds(raw_date):
    """Return [start, end) UTC-naive bounds for one Asia/Yangon date."""
    try:
        local_start = AUDIT_TIMEZONE.localize(
            datetime.strptime(str(raw_date).strip(), '%Y-%m-%d'))
    except (TypeError, ValueError):
        return None
    local_end = local_start + timedelta(days=1)
    return (
        local_start.astimezone(pytz.utc).replace(tzinfo=None),
        local_end.astimezone(pytz.utc).replace(tzinfo=None),
    )


def _audit_json_value(value):
    """Return a bounded, JSON-safe audit value without leaking large payloads."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        if isinstance(value, str) and len(value) > 1000:
            return value[:1000] + '…'
        return value
    return str(value)[:1000]


def _audit_column_value(obj, column_name):
    lowered = column_name.lower()
    if lowered in AUDIT_SENSITIVE_FIELDS or any(
            token in lowered for token in ('password', 'secret', 'token', 'api_key')):
        return '[REDACTED]'
    return _audit_json_value(getattr(obj, column_name, None))


def _audit_snapshot(obj):
    return {
        column.key: _audit_column_value(obj, column.key)
        for column in inspect(obj).mapper.column_attrs
        if getattr(obj, column.key, None) is not None
    }


def _audit_entity_label(obj):
    for field in AUDIT_LABEL_FIELDS:
        value = getattr(obj, field, None)
        if value not in (None, ''):
            return str(value)[:200]
    return None


def _audit_branch_id(obj):
    value = getattr(obj, 'branch_id', None)
    if value is not None:
        return value
    if isinstance(obj, Branch):
        return obj.id
    return session.get('branch_id') if has_request_context() else None


def _audit_request_context(allow_get=False):
    if not has_request_context() or (not allow_get and request.method in ('GET', 'HEAD', 'OPTIONS')):
        return None
    # request.remote_addr is authoritative unless ProxyFix is deliberately
    # configured for a trusted reverse proxy. Never trust client-supplied XFF.
    ip_address = request.remote_addr
    context = {
        'actor_user_id': session.get('user_id'),
        'actor_username': session.get('username') or 'System',
        'actor_role': session.get('role'),
        'session_branch_id': session.get('branch_id'),
        'request_method': request.method,
        'request_path': request.path[:300],
        'ip_address': (ip_address or '')[:64] or None,
        'user_agent': str(request.user_agent)[:300] or None,
    }
    override = db.session.info.get('_audit_actor_override')
    if override:
        context.update(
            actor_user_id=override.get('user_id'),
            actor_username=override.get('username') or 'System',
            actor_role=override.get('role'),
            session_branch_id=override.get('branch_id'),
        )
    return context


def _audit_summary(action, entity_type, label, changed_fields):
    readable = re.sub(r'(?<!^)(?=[A-Z])', ' ', entity_type).lower()
    target = f' “{label}”' if label else ''
    if action == 'create':
        return f'Created {readable}{target}'[:300]
    if action == 'delete':
        return f'Deleted {readable}{target}'[:300]
    fields = ', '.join(field.replace('_', ' ') for field in changed_fields[:8])
    suffix = f' ({fields})' if fields else ''
    return f'Updated {readable}{target}{suffix}'[:300]


def record_audit_event(category, action, entity_type, entity_id=None,
                       entity_label=None, changes=None, branch_id=None,
                       summary=None, actor=None, allow_get=False):
    """Record a change made through SQL that bypasses normal ORM history.

    Callers add the event before their normal commit. It therefore shares the
    business transaction and is discarded automatically on rollback.
    """
    context = _audit_request_context(allow_get=allow_get)
    if not context:
        return None
    if actor:
        context.update(
            actor_user_id=actor.get('user_id'),
            actor_username=actor.get('username') or 'System',
            actor_role=actor.get('role'),
            session_branch_id=actor.get('branch_id'),
        )
    row = AuditLog(
        actor_user_id=context['actor_user_id'],
        actor_username=context['actor_username'],
        actor_role=context['actor_role'],
        branch_id=branch_id or context['session_branch_id'],
        category=category,
        action=action,
        entity_type=entity_type,
        entity_id=str(entity_id) if entity_id is not None else None,
        entity_label=str(entity_label)[:200] if entity_label is not None else None,
        summary=(summary or _audit_summary(action, entity_type, entity_label,
                                           list((changes or {}).keys())))[:300],
        changes_blob=encode_audit_changes(changes),
        request_method=context['request_method'],
        request_path=context['request_path'],
        ip_address=context['ip_address'],
        # User agent is not shown in the audit UI and can be hundreds of bytes;
        # omit it from new rows to keep the append-only table lean.
        user_agent=None,
    )
    db.session.add(row)
    return row


@event.listens_for(SQLAlchemySession, 'before_flush')
def _collect_audit_changes(db_session, flush_context, instances):
    """Capture ORM changes so their logs commit or roll back atomically."""
    if any(isinstance(obj, AuditLog) for obj in db_session.dirty) or any(
            isinstance(obj, AuditLog) for obj in db_session.deleted):
        raise ValueError('System audit logs are append-only')

    context = _audit_request_context()
    if not context or db_session.info.get('_audit_collecting'):
        return

    pending = []
    for obj in list(db_session.new):
        if isinstance(obj, db.Model) and not isinstance(obj, AuditLog):
            pending.append({'object': obj, 'action': 'create',
                            'changed_fields': []})

    for obj in list(db_session.dirty):
        if not isinstance(obj, db.Model) or isinstance(obj, AuditLog):
            continue
        state = inspect(obj)
        changes = {}
        for attribute in state.mapper.column_attrs:
            history = state.attrs[attribute.key].history
            if not history.has_changes():
                continue
            old_value = history.deleted[0] if history.deleted else None
            new_value = getattr(obj, attribute.key, None)
            lowered = attribute.key.lower()
            if lowered in AUDIT_SENSITIVE_FIELDS or any(
                    token in lowered for token in ('password', 'secret', 'token', 'api_key')):
                old_value = new_value = '[REDACTED]'
            changes[attribute.key] = {
                'before': _audit_json_value(old_value),
                'after': _audit_json_value(new_value),
            }
        if changes:
            pending.append({'object': obj, 'action': 'update',
                            'changes': changes,
                            'changed_fields': list(changes)})

    for obj in list(db_session.deleted):
        if isinstance(obj, db.Model) and not isinstance(obj, AuditLog):
            pending.append({'object': obj, 'action': 'delete',
                            'before': _audit_snapshot(obj), 'changed_fields': []})

    if pending:
        existing_context, existing = db_session.info.get(
            '_audit_pending', (context, []))
        db_session.info['_audit_pending'] = (existing_context, existing + pending)


@event.listens_for(SQLAlchemySession, 'do_orm_execute', retval=True)
def _audit_bulk_orm_write(execute_state):
    """Leave evidence for Query.update/delete paths that bypass object history."""
    if not (execute_state.is_update or execute_state.is_delete) or execute_state.bind_mapper is None:
        return execute_state.invoke_statement()
    context = _audit_request_context()
    entity_type = execute_state.bind_mapper.class_.__name__
    if entity_type == 'AuditLog':
        if not execute_state.session.info.get('_allow_audit_log_maintenance'):
            raise ValueError('System audit logs are append-only')
        return execute_state.invoke_statement()
    result = execute_state.invoke_statement()
    if not context:
        return result
    action = 'update' if execute_state.is_update else 'delete'
    count = max(int(getattr(result, 'rowcount', 0) or 0), 0)
    execute_state.session.add(AuditLog(
        actor_user_id=context['actor_user_id'],
        actor_username=context['actor_username'],
        actor_role=context['actor_role'],
        branch_id=context['session_branch_id'],
        category=AUDIT_CATEGORY_BY_ENTITY.get(entity_type, 'System'),
        action=action,
        entity_type=entity_type,
        summary=f'Bulk {action} affected {count} {entity_type} record(s)'[:300],
        changes_blob=encode_audit_changes({'affected_records': count}),
        request_method=context['request_method'], request_path=context['request_path'],
        ip_address=context['ip_address'], user_agent=None,
    ))
    return result


@event.listens_for(SQLAlchemySession, 'after_flush_postexec')
def _write_audit_changes(db_session, flush_context):
    queued = db_session.info.pop('_audit_pending', None)
    if not queued:
        return
    context, pending = queued
    db_session.info['_audit_collecting'] = True
    try:
        for entry in pending:
            obj = entry['object']
            action = entry['action']
            entity_type = type(obj).__name__
            label = _audit_entity_label(obj)
            if action == 'create':
                changes = {'after': _audit_snapshot(obj)}
            elif action == 'delete':
                changes = {'before': entry['before']}
            else:
                changes = entry['changes']
            branch_id = _audit_branch_id(obj) or context['session_branch_id']
            db_session.add(AuditLog(
                actor_user_id=context['actor_user_id'],
                actor_username=context['actor_username'],
                actor_role=context['actor_role'],
                branch_id=branch_id,
                branch_name=obj.name if isinstance(obj, Branch) else None,
                category=AUDIT_CATEGORY_BY_ENTITY.get(entity_type, 'System'),
                action=action,
                entity_type=entity_type,
                entity_id=str(getattr(obj, 'id', '') or '') or None,
                entity_label=label,
                summary=_audit_summary(action, entity_type, label,
                                       entry['changed_fields']),
                changes_blob=encode_audit_changes(changes),
                request_method=context['request_method'],
                request_path=context['request_path'],
                ip_address=context['ip_address'],
                user_agent=None,
            ))
    finally:
        db_session.info.pop('_audit_collecting', None)


@event.listens_for(SQLAlchemySession, 'after_rollback')
def _discard_rolled_back_audit_changes(db_session):
    """A reused scoped session must not carry failed events into its next commit."""
    db_session.info.pop('_audit_pending', None)
    db_session.info.pop('_audit_collecting', None)
    db_session.info.pop('_audit_actor_override', None)

def serialize_delivery(delivery):
    payment_status = normalize_delivery_payment_status(getattr(delivery, 'payment_status', None))
    amounts = delivery_amounts(delivery)
    return {
        'id': delivery.id,
        'delivery_number': delivery.delivery_number,
        'sale_id': delivery.sale_id,
        'sale_transaction_id': delivery.sale.transaction_id if delivery.sale else None,
        'sale_total': delivery.sale.total if delivery.sale else 0,
        'customer_id': delivery.customer_id,
        'customer_name': delivery.customer.name if delivery.customer else None,
        'stage': delivery.stage,
        'stage_label': DELIVERY_STAGE_LABELS.get(delivery.stage, delivery.stage),
        'priority': delivery.priority,
        'payment_status': payment_status,
        'payment_status_label': DELIVERY_PAYMENT_LABELS[payment_status],
        'is_prepaid': payment_status == DELIVERY_PAYMENT_PAID,
        'fee_included_in_sale': bool(getattr(delivery, 'fee_included_in_sale', False)),
        'order_total': float(amounts['order_total']),
        'bill_total': float(amounts['bill_total']),
        'collect_total': float(amounts['collect_total']),
        'paid_total': float(amounts['paid_total']),
        'recipient_name': delivery.recipient_name,
        'recipient_phone': delivery.recipient_phone,
        'delivery_address': delivery.delivery_address,
        'township': delivery.township,
        'instructions': delivery.instructions,
        'courier_name': delivery.courier_name,
        'courier_phone': delivery.courier_phone,
        'tracking_code': delivery.tracking_code,
        'delivery_fee': delivery.delivery_fee or 0,
        'scheduled_at': delivery.scheduled_at.isoformat() if delivery.scheduled_at else None,
        'packaged_at': delivery.packaged_at.isoformat() if delivery.packaged_at else None,
        'out_for_delivery_at': delivery.out_for_delivery_at.isoformat() if delivery.out_for_delivery_at else None,
        'delivered_at': delivery.delivered_at.isoformat() if delivery.delivered_at else None,
        'cancelled_at': delivery.cancelled_at.isoformat() if delivery.cancelled_at else None,
        'proof_note': delivery.proof_note,
        'created_by': delivery.created_by,
        'created_by_name': delivery.creator.username if delivery.creator else None,
        'created_at': delivery.created_at.isoformat() if delivery.created_at else None,
        'updated_at': delivery.updated_at.isoformat() if delivery.updated_at else None,
        **delivery_operations.details(delivery),
        'can_transition_to': DELIVERY_STAGE_FLOW.get(delivery.stage, [])
    }

def _branch_upgrade_backup():
    """Take a WAL-aware, consistent pre-upgrade snapshot, never a live file copy."""
    path = db.engine.url.database
    if not path or path == ':memory:' or not os.path.isfile(path):
        return
    with closing(sqlite3.connect(path)) as source:
        tables = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'product' not in tables:
            return
        if 'schema_migration' in tables and source.execute(
                "SELECT 1 FROM schema_migration WHERE version='branch_stabilization_v2'").fetchone():
            return
        backup_path = path + '.pre-branch-v2.bak'
        if os.path.exists(backup_path):
            # An interrupted/previous deployment's snapshot is not evidence
            # that today's database has been backed up.
            backup_path = path + '.pre-branch-v2.' + uuid.uuid4().hex + '.bak'
        temporary = backup_path + '.' + uuid.uuid4().hex + '.tmp'
        try:
            # Restrict financial/credential data from the first byte written;
            # chmod after sqlite creates a file would leave an exposure window.
            descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(descriptor)
            with closing(sqlite3.connect(temporary)) as destination:
                source.backup(destination)
                if destination.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise RuntimeError('Pre-upgrade backup failed integrity check')
            os.replace(temporary, backup_path)
        finally:
            if os.path.exists(temporary):
                os.remove(temporary)


def _migrate_transfer_history():
    """SQLite nullable-link upgrade, preserving unknown columns, indexes and triggers.

    The original FK is retained; only NOT NULL is removed. Rebuild and snapshot
    backfill are transactional, with enforcement restored even on failure.
    """
    db.session.commit()
    with db.engine.connect() as connection:
        enabled = connection.exec_driver_sql('PRAGMA foreign_keys').scalar()
        connection.commit()
        connection.exec_driver_sql('PRAGMA foreign_keys=OFF')
        connection.commit()
        try:
            connection.exec_driver_sql('BEGIN IMMEDIATE')
            old_errors = set(connection.exec_driver_sql('PRAGMA foreign_key_check').fetchall())
            columns = connection.exec_driver_sql('PRAGMA table_info(warehouse_transfer)').fetchall()
            if any(c[1] == 'product_id' and c[3] for c in columns):
                schema = connection.exec_driver_sql("SELECT sql FROM sqlite_master WHERE type='table' AND name='warehouse_transfer'").scalar()
                schema, count = re.subn(r'(\bproduct_id\s+INTEGER)\s+NOT\s+NULL\b', r'\1', schema, count=1, flags=re.I)
                if count != 1:
                    raise RuntimeError('Unsupported warehouse_transfer schema; nullable history link migration needs manual review')
                saved = connection.exec_driver_sql("SELECT sql FROM sqlite_master WHERE tbl_name='warehouse_transfer' AND type IN ('index','trigger') AND sql IS NOT NULL").fetchall()
                schema = re.sub(r'^CREATE TABLE\s+(?:"warehouse_transfer"|warehouse_transfer)', 'CREATE TABLE warehouse_transfer_history_new', schema, count=1, flags=re.I)
                connection.exec_driver_sql(schema)
                connection.exec_driver_sql('INSERT INTO warehouse_transfer_history_new SELECT * FROM warehouse_transfer')
                connection.exec_driver_sql('DROP TABLE warehouse_transfer')
                connection.exec_driver_sql('ALTER TABLE warehouse_transfer_history_new RENAME TO warehouse_transfer')
                for (sql,) in saved:
                    connection.exec_driver_sql(sql)
            if 'history_snapshot' not in {c[1] for c in columns}:
                connection.exec_driver_sql('ALTER TABLE warehouse_transfer ADD COLUMN history_snapshot TEXT')
            if 'transfer_batch_id' not in {c[1] for c in columns}:
                connection.exec_driver_sql('ALTER TABLE warehouse_transfer ADD COLUMN transfer_batch_id VARCHAR(64)')
            connection.exec_driver_sql('CREATE INDEX IF NOT EXISTS idx_transfer_history_date ON warehouse_transfer (created_at DESC, id DESC)')
            connection.exec_driver_sql('CREATE INDEX IF NOT EXISTS idx_transfer_history_branch_date ON warehouse_transfer (branch_id, created_at DESC, id DESC)')
            connection.exec_driver_sql('CREATE INDEX IF NOT EXISTS idx_transfer_history_batch ON warehouse_transfer (transfer_batch_id)')
            if set(connection.exec_driver_sql('PRAGMA foreign_key_check').fetchall()) - old_errors:
                raise RuntimeError('Transfer history migration introduced broken references')
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.exec_driver_sql(f'PRAGMA foreign_keys={int(enabled)}')
            connection.commit()
    # Capture the best available legacy evidence once, never refresh on restart.
    # Pages avoid loading an unbounded history into memory.
    while True:
        transfers = WarehouseTransfer.query.filter(WarehouseTransfer.history_snapshot.is_(None)).limit(250).all()
        if not transfers:
            break
        with db.session.no_autoflush:
            for transfer in transfers:
                snapshot_warehouse_transfer(transfer)
        db.session.commit()
        db.session.expire_all()


def _migrate_branch_unique(table, column):
    """Replace only legacy global uniqueness, preserving all columns/indexes/triggers.

    DDL is explicitly transactional (pysqlite otherwise autocommits CREATE).
    Foreign-key enforcement is restored even when rebuilding fails.
    """
    db.session.commit()
    with db.engine.connect() as connection:
        indexes = connection.exec_driver_sql(f'PRAGMA index_list("{table}")').fetchall()
        global_indexes = [index for index in indexes if index[2] and [row[2] for row in
            connection.exec_driver_sql(f'PRAGMA index_info("{index[1]}")')] == [column]]
        if not global_indexes:
            return
        enabled = connection.exec_driver_sql('PRAGMA foreign_keys').scalar()
        connection.commit()
        connection.exec_driver_sql('PRAGMA foreign_keys=OFF')
        connection.commit()
        try:
            connection.exec_driver_sql('BEGIN IMMEDIATE')
            old_fk_errors = set(connection.exec_driver_sql('PRAGMA foreign_key_check').fetchall())
            if any(index[3] == 'u' for index in global_indexes):
                schema = connection.exec_driver_sql(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).scalar()
                sequence = None
                if re.search(r'\bAUTOINCREMENT\b', schema, flags=re.I):
                    sequence = connection.exec_driver_sql(
                        'SELECT seq FROM sqlite_sequence WHERE name=?', (table,)).scalar()
                # SQLAlchemy's historical schema uses a table-level UNIQUE.
                schema, count = re.subn(
                    rf',\s*(?:CONSTRAINT\s+\S+\s+)?UNIQUE\s*\(\s*["`\[]?{column}["`\]]?\s*\)',
                    '', schema, flags=re.I)
                if not count:
                    schema, count = re.subn(
                        rf'(\b{column}\s+[^,\n]*?)\s+UNIQUE\b',
                        r'\1', schema, count=1, flags=re.I)
                if not count:
                    raise RuntimeError(f'Unsupported legacy {table} uniqueness; restore backup and migrate manually')
                saved = connection.exec_driver_sql(
                    "SELECT type, name, sql FROM sqlite_master WHERE tbl_name=? AND type IN ('index','trigger') AND sql IS NOT NULL",
                    (table,)).fetchall()
                schema = re.sub(r'^CREATE TABLE\s+(?:"[^"]+"|\w+)',
                                f'CREATE TABLE "{table}_branch_new"', schema, count=1, flags=re.I)
                connection.exec_driver_sql(schema)
                connection.exec_driver_sql(f'INSERT INTO "{table}_branch_new" SELECT * FROM "{table}"')
                connection.exec_driver_sql(f'DROP TABLE "{table}"')
                connection.exec_driver_sql(f'ALTER TABLE "{table}_branch_new" RENAME TO "{table}"')
                if sequence is not None:
                    connection.exec_driver_sql(
                        'UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name=?', (sequence, table))
                    if not connection.exec_driver_sql(
                            'SELECT 1 FROM sqlite_sequence WHERE name=?', (table,)).first():
                        connection.exec_driver_sql(
                            'INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)', (table, sequence))
                for kind, name, sql in saved:
                    if name not in {index[1] for index in global_indexes}:
                        connection.exec_driver_sql(sql)
            else:
                for index in global_indexes:
                    connection.exec_driver_sql(f'DROP INDEX "{index[1]}"')
            connection.exec_driver_sql(
                f'CREATE UNIQUE INDEX IF NOT EXISTS "uq_{table}_branch_{column}" ON "{table}" (branch_id, "{column}")')
            if set(connection.exec_driver_sql('PRAGMA foreign_key_check').fetchall()) - old_fk_errors:
                raise RuntimeError(f'{table} migration introduced broken foreign-key references')
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.exec_driver_sql(f'PRAGMA foreign_keys={int(enabled)}')
            connection.commit()


def _migrate_category_branch_unique():
    """Let one subcategory name repeat under different parents.

    ``256GB`` legitimately sits under both an iPhone series and a Huawei model,
    so the legacy branch-wide ``UNIQUE (branch_id, name)`` must become
    ``UNIQUE (branch_id, parent_id, name)``. The old rule is either a named
    index (dropped in place) or SQLAlchemy's table-level constraint (rebuilt
    transactionally like the other legacy uniqueness migrations). Top-level
    names stay unique per branch through the category API, because SQLite
    treats NULL parent ids as distinct inside a composite UNIQUE.
    """
    db.session.commit()
    with db.engine.connect() as connection:
        indexes = connection.exec_driver_sql('PRAGMA index_list("category")').fetchall()
        columns = {
            index[1]: [row[2] for row in
                       connection.exec_driver_sql(f'PRAGMA index_info("{index[1]}")')]
            for index in indexes
        }
        legacy = [index for index in indexes
                  if index[2] and columns[index[1]] == ['branch_id', 'name']]
        if not legacy:
            # A fresh schema already carries the parent-aware UNIQUE. A legacy
            # table with no branch-wide rule only needs the extra guard, and
            # only while its rows do not already share a shelf name.
            if ['branch_id', 'parent_id', 'name'] in columns.values():
                return
            clash = connection.exec_driver_sql(
                'SELECT 1 FROM "category" GROUP BY branch_id, parent_id, name '
                'HAVING COUNT(*) > 1 LIMIT 1').first()
            if clash is None:
                connection.exec_driver_sql(
                    'CREATE UNIQUE INDEX IF NOT EXISTS uq_category_branch_parent_name '
                    'ON "category" (branch_id, parent_id, name)')
            connection.commit()
            return
        enabled = connection.exec_driver_sql('PRAGMA foreign_keys').scalar()
        connection.commit()
        connection.exec_driver_sql('PRAGMA foreign_keys=OFF')
        connection.commit()
        try:
            connection.exec_driver_sql('BEGIN IMMEDIATE')
            old_fk_errors = set(connection.exec_driver_sql('PRAGMA foreign_key_check').fetchall())
            table_level = [index for index in legacy if index[3] == 'u']
            if table_level:
                schema = connection.exec_driver_sql(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='category'").scalar()
                sequence = None
                if re.search(r'\bAUTOINCREMENT\b', schema, flags=re.I):
                    sequence = connection.exec_driver_sql(
                        'SELECT seq FROM sqlite_sequence WHERE name=?', ('category',)).scalar()
                schema, count = re.subn(
                    r',\s*(?:CONSTRAINT\s+\S+\s+)?UNIQUE\s*\(\s*["`\[]?branch_id["`\]]?\s*,'
                    r'\s*["`\[]?name["`\]]?\s*\)',
                    '', schema, flags=re.I)
                if not count:
                    raise RuntimeError(
                        'Unsupported legacy category uniqueness; restore backup and migrate manually')
                saved = connection.exec_driver_sql(
                    "SELECT type, name, sql FROM sqlite_master WHERE tbl_name='category' "
                    "AND type IN ('index','trigger') AND sql IS NOT NULL").fetchall()
                schema = re.sub(r'^CREATE TABLE\s+(?:"[^"]+"|\w+)',
                                'CREATE TABLE "category_unique_new"', schema, count=1, flags=re.I)
                connection.exec_driver_sql(schema)
                connection.exec_driver_sql('INSERT INTO "category_unique_new" SELECT * FROM "category"')
                connection.exec_driver_sql('DROP TABLE "category"')
                connection.exec_driver_sql('ALTER TABLE "category_unique_new" RENAME TO "category"')
                if sequence is not None:
                    connection.exec_driver_sql(
                        'UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name=?',
                        (sequence, 'category'))
                    if not connection.exec_driver_sql(
                            'SELECT 1 FROM sqlite_sequence WHERE name=?', ('category',)).first():
                        connection.exec_driver_sql(
                            'INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)',
                            ('category', sequence))
                for kind, name, sql in saved:
                    if name not in {index[1] for index in legacy}:
                        connection.exec_driver_sql(sql)
            else:
                for index in legacy:
                    connection.exec_driver_sql(f'DROP INDEX "{index[1]}"')
            connection.exec_driver_sql(
                'CREATE UNIQUE INDEX IF NOT EXISTS uq_category_branch_parent_name '
                'ON "category" (branch_id, parent_id, name)')
            if set(connection.exec_driver_sql('PRAGMA foreign_key_check').fetchall()) - old_fk_errors:
                raise RuntimeError('category migration introduced broken foreign-key references')
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.exec_driver_sql(f'PRAGMA foreign_keys={int(enabled)}')
            connection.commit()


# Payment models are registered before create_all; existing databases gain only
# new tables. Provider credentials remain in the server environment.
from payment_routes import register_payment_routes
PaymentIntent, PaymentWebhookEvent = register_payment_routes(app, db, globals())

# Register the small email-auth boundary (including its tables) before create_all.
from email_auth import register_email_auth, EmailAuthError, normalize_email
email_auth = register_email_auth(app, db, globals())
EmailChallenge = email_auth.Challenge
EmailSendEvent = email_auth.SendEvent

# Register report delivery (email + schedules). Its tables are new, so
# create_all below provisions them without an ALTER-TABLE migration.
from report_scheduler import register_report_scheduler
report_scheduler = register_report_scheduler(app, db, globals())

# Per-item MOQ reminders (dashboard payload + once-a-day email). Its table is
# new, so create_all below provisions it without an ALTER-TABLE migration.
from inventory_reminders import register_inventory_reminders, ReminderError
inventory_reminders = register_inventory_reminders(app, db, globals())

# Accounting and return retry tables are additive and registered before create_all.
# Activation remains an explicit manager-reviewed operation, never a startup side effect.
from return_operations import register_return_operations
register_return_operations(db)

from accounting import register_accounting, AccountingError
accounting = register_accounting(app, db, globals())

# Create database tables and admin user
with app.app_context():
    # Harden SQLite for concurrent POS writes: WAL journaling plus a busy timeout
    # on every pooled connection so concurrent sales retry instead of failing fast.
    @event.listens_for(db.engine, 'connect')
    def _set_sqlite_busy_timeout(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute('PRAGMA busy_timeout=5000')
        cursor.close()

    _branch_upgrade_backup()
    db.session.execute(text('PRAGMA journal_mode=WAL'))
    db.session.execute(text('PRAGMA busy_timeout=5000'))
    db.create_all()
    inspector = inspect(db.engine)
    # Must precede *every* ORM User query: create_all does not alter old tables.
    for column_name, column_sql in (
        ('email', 'email VARCHAR(254)'),
        ('email_auth_version', 'email_auth_version INTEGER NOT NULL DEFAULT 0'),
    ):
        if column_name in {column['name'] for column in inspect(db.engine).get_columns('user')}:
            continue
        try:
            db.session.execute(text(f'ALTER TABLE "user" ADD COLUMN {column_sql}'))
            db.session.commit()
        except OperationalError:
            db.session.rollback()
            # Another worker may have completed the same startup migration.
            # Any other failure must stop startup, not silently weaken auth.
            if column_name not in {column['name'] for column in inspect(db.engine).get_columns('user')}:
                raise

    def schema_migration_applied(version):
        """True when a completed startup migration has already been recorded."""
        if not inspector.has_table('schema_migration'):
            return False
        return db.session.execute(
            text('SELECT 1 FROM schema_migration WHERE version = :version'),
            {'version': version},
        ).fetchone() is not None

    # Legacy NULL branch/category backfills below are one-time upgrade work.
    # Re-running them on every boot scans every product/order/warehouse row and
    # is the difference between a fast restart and minutes of full-table writes
    # on a million-row catalogue. The marker is written only after every startup
    # migration succeeds, so an interrupted upgrade still repeats safely.
    branch_v2_applied = schema_migration_applied('branch_stabilization_v2')

    # Audit-detail storage migration: compact existing JSON into a BLOB in bounded,
    # restartable batches and stop duplicating it in the legacy text column.
    if inspector.has_table('audit_log'):
        migrate_audit_detail_storage()

        # Early builds created one index per filtered column. Composite indexes
        # cover the actual date-ordered queries with fewer index pages/writes.
        for obsolete_index in (
            'ix_audit_log_actor_user_id', 'ix_audit_log_branch_id',
            'ix_audit_log_category', 'ix_audit_log_action',
            'ix_audit_log_entity_type', 'ix_audit_log_entity_id',
            'idx_audit_log_actor_created',
        ):
            db.session.execute(text(f'DROP INDEX IF EXISTS {obsolete_index}'))
        db.session.execute(text(
            'CREATE INDEX IF NOT EXISTS idx_audit_log_action_created '
            'ON audit_log (action, created_at)'
        ))
        db.session.commit()

    # Persist immutable financial and display data for reliable receipt reprints.
    if inspector.has_table('sale'):
        sale_columns = [col['name'] for col in inspector.get_columns('sale')]
        if 'receipt_snapshot' not in sale_columns:
            db.session.execute(text('ALTER TABLE sale ADD COLUMN receipt_snapshot TEXT'))
            db.session.commit()
        # Customer purchase history reads this column; older databases get it
        # added in place, and the index keeps a customer's timeline cheap.
        if 'customer_id' not in sale_columns:
            db.session.execute(text('ALTER TABLE sale ADD COLUMN customer_id INTEGER REFERENCES customer (id)'))
            db.session.commit()
        # Coupon usage tracking (added with Coupons feature).
        if 'coupon_code' not in sale_columns:
            db.session.execute(text('ALTER TABLE sale ADD COLUMN coupon_code VARCHAR(40)'))
            db.session.commit()
        if 'coupon_discount' not in sale_columns:
            db.session.execute(text('ALTER TABLE sale ADD COLUMN coupon_discount FLOAT DEFAULT 0.0'))
            db.session.commit()
        if 'rounding_adjustment' not in sale_columns:
            db.session.execute(text('ALTER TABLE sale ADD COLUMN rounding_adjustment FLOAT DEFAULT 0.0'))
            db.session.commit()
        db.session.execute(text(
            'CREATE INDEX IF NOT EXISTS idx_sale_customer_date ON sale (customer_id, date)'
        ))
        db.session.commit()

    if inspector.has_table('sale_item'):
        sale_item_columns = [col['name'] for col in inspector.get_columns('sale_item')]
        if 'original_price' not in sale_item_columns:
            db.session.execute(text('ALTER TABLE sale_item ADD COLUMN original_price FLOAT'))
            db.session.commit()
        if 'discount_amount' not in sale_item_columns:
            db.session.execute(text('ALTER TABLE sale_item ADD COLUMN discount_amount FLOAT DEFAULT 0.0'))
            db.session.commit()
    
    # Branch table migration for multi-branch support
    if not inspector.has_table('branch'):
        db.session.execute(text('''
            CREATE TABLE branch (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name VARCHAR(100) NOT NULL,
                code VARCHAR(20) NOT NULL UNIQUE,
                address VARCHAR(300),
                phone VARCHAR(30),
                email VARCHAR(100),
                is_active BOOLEAN DEFAULT 1,
                is_default BOOLEAN DEFAULT 0,
                created_at DATETIME,
                updated_at DATETIME
            )
        '''))
        db.session.commit()
    
    # Create default branch if none exists
    if inspector.has_table('branch'):
        branch_count = db.session.execute(text('SELECT COUNT(*) FROM branch')).scalar()
        if branch_count == 0:
            db.session.execute(text('''
                INSERT INTO branch (name, code, address, is_active, is_default, created_at, updated_at)
                VALUES ('Main Branch', 'MAIN', 'Main Location', 1, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            '''))
            db.session.commit()
    
    # Add branch_id columns to existing tables
    tables_to_migrate = [
        ('user', 'branch_id', 'ALTER TABLE user ADD COLUMN branch_id INTEGER REFERENCES branch (id)'),
        ('category', 'branch_id', 'ALTER TABLE category ADD COLUMN branch_id INTEGER REFERENCES branch (id)'),
        ('product', 'branch_id', 'ALTER TABLE product ADD COLUMN branch_id INTEGER REFERENCES branch (id)'),
        ('supplier', 'branch_id', 'ALTER TABLE supplier ADD COLUMN branch_id INTEGER REFERENCES branch (id)'),
        ('purchase_order', 'branch_id', 'ALTER TABLE purchase_order ADD COLUMN branch_id INTEGER REFERENCES branch (id)'),
        ('sale', 'branch_id', 'ALTER TABLE sale ADD COLUMN branch_id INTEGER REFERENCES branch (id)'),
        ('customer', 'branch_id', 'ALTER TABLE customer ADD COLUMN branch_id INTEGER REFERENCES branch (id)'),
        ('debt', 'branch_id', 'ALTER TABLE debt ADD COLUMN branch_id INTEGER REFERENCES branch (id)'),
        ('debt_payment', 'branch_id', 'ALTER TABLE debt_payment ADD COLUMN branch_id INTEGER REFERENCES branch (id)'),
        ('delivery', 'branch_id', 'ALTER TABLE delivery ADD COLUMN branch_id INTEGER REFERENCES branch (id)'),
        ('warehouse_inventory', 'branch_id', 'ALTER TABLE warehouse_inventory ADD COLUMN branch_id INTEGER REFERENCES branch (id)'),
        ('warehouse_transfer', 'branch_id', 'ALTER TABLE warehouse_transfer ADD COLUMN branch_id INTEGER REFERENCES branch (id)')
    ]
    
    for table_name, column_name, migration_sql in tables_to_migrate:
        if inspector.has_table(table_name):
            columns = [col['name'] for col in inspector.get_columns(table_name)]
            if column_name not in columns:
                try:
                    db.session.execute(text(migration_sql))
                    db.session.commit()
                except Exception as e:
                    app.logger.warning(f"Could not add {column_name} to {table_name}: {str(e)}")
    
    # Set existing records to default branch
    default_branch = db.session.execute(text(
        'SELECT id FROM branch WHERE is_active = 1 ORDER BY is_default DESC, id ASC LIMIT 1'
    )).scalar()
    if default_branch and not branch_v2_applied:
        for table_name, _, _ in tables_to_migrate:
            if inspector.has_table(table_name):
                try:
                    db.session.execute(text(f'UPDATE {table_name} SET branch_id = :branch_id WHERE branch_id IS NULL'), {'branch_id': default_branch})
                    db.session.commit()
                except Exception as e:
                    db.session.rollback()
                    app.logger.warning(f"Could not update branch_id in {table_name}: {str(e)}")
    
    # Category table migration
    if not inspector.has_table('category'):
        db.session.execute(text('''
            CREATE TABLE category (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name VARCHAR(50) NOT NULL,
                description VARCHAR(200),
                color VARCHAR(7) DEFAULT '#6c757d',
                is_active BOOLEAN DEFAULT 1,
                sort_order INTEGER DEFAULT 0,
                branch_id INTEGER REFERENCES branch (id),
                created_at DATETIME,
                updated_at DATETIME,
                UNIQUE (branch_id, name)
            )
        '''))
        db.session.commit()

    _migrate_branch_unique('category', 'name')
    db.session.commit()

    if default_branch and not branch_v2_applied:
        db.session.execute(text('UPDATE category SET branch_id = :branch_id WHERE branch_id IS NULL'),
                           {'branch_id': default_branch})
        db.session.commit()

    # Ensure all existing categories have a default color value
    if inspector.has_table('category') and not branch_v2_applied:
        db.session.execute(text("""
            UPDATE category 
            SET color = '#6c757d' 
            WHERE color IS NULL OR color = ''
        """))
        db.session.commit()
    
    # Existing categories remain top-level when upgrading an existing database.
    if inspector.has_table('category'):
        category_columns = [col['name'] for col in inspector.get_columns('category')]
        if 'parent_id' not in category_columns:
            db.session.execute(text('ALTER TABLE category ADD COLUMN parent_id INTEGER REFERENCES category (id)'))
            db.session.commit()
        db.session.execute(text('CREATE INDEX IF NOT EXISTS idx_category_parent ON category (parent_id)'))
        db.session.commit()
        # Subcategory names are only unique inside their parent, so ``256GB``
        # can live under two different phone models.
        _migrate_category_branch_unique()

    # Add category_id columns to product and supplier tables
    if inspector.has_table('product'):
        product_columns = [col['name'] for col in inspector.get_columns('product')]
        if 'category_id' not in product_columns:
            db.session.execute(text('ALTER TABLE product ADD COLUMN category_id INTEGER REFERENCES category (id)'))
            db.session.commit()
    
    if inspector.has_table('supplier'):
        supplier_cols = [col['name'] for col in inspector.get_columns('supplier')]
        if 'category_id' not in supplier_cols:
            db.session.execute(text('ALTER TABLE supplier ADD COLUMN category_id INTEGER REFERENCES category (id)'))
            db.session.commit()
    
    # Attach legacy category names and cross-branch references to a category in
    # the item's own branch. Existing IDs remain intact when already correct.
    # Legacy-only: skipped once the branch migration marker is complete.
    for item_table in (() if branch_v2_applied else ('product', 'supplier')):
        if not inspector.has_table(item_table):
            continue
        rows = db.session.execute(text(f'''
            SELECT item.id, item.branch_id, item.category, category.name,
                   category.description, category.color, category.is_active, category.sort_order
            FROM {item_table} AS item
            LEFT JOIN category ON category.id = item.category_id
            WHERE item.branch_id IS NOT NULL AND (
                (item.category_id IS NULL AND TRIM(COALESCE(item.category, '')) != '') OR
                (item.category_id IS NOT NULL AND
                    (category.id IS NULL OR category.branch_id != item.branch_id))
            )
        ''')).fetchall()
        for item_id, item_branch_id, legacy_name, linked_name, description, color, is_active, sort_order in rows:
            category_name = linked_name or legacy_name
            if not category_name:
                db.session.execute(text(f'UPDATE {item_table} SET category_id = NULL WHERE id = :id'),
                                   {'id': item_id})
                continue
            existing = db.session.execute(text('''
                SELECT id, name FROM category WHERE branch_id = :branch_id AND LOWER(name) = LOWER(:name)
            '''), {'branch_id': item_branch_id, 'name': category_name}).fetchone()
            if existing:
                category_id, category_name = existing
            else:
                category_id = db.session.execute(text('''
                    INSERT INTO category
                        (name, description, color, is_active, sort_order, branch_id, created_at, updated_at)
                    VALUES (:name, :description, :color, :is_active, :sort_order,
                            :branch_id, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                '''), {'name': category_name, 'description': description,
                       'color': color or '#6c757d', 'is_active': is_active if is_active is not None else 1,
                       'sort_order': sort_order or 0, 'branch_id': item_branch_id}).lastrowid
            db.session.execute(text(f'''
                UPDATE {item_table} SET category_id = :category_id, category = :name WHERE id = :id
            '''), {'category_id': category_id, 'name': category_name, 'id': item_id})
        db.session.commit()
    
    product_columns = [col['name'] for col in inspector.get_columns('product')]
    if 'photo_filename' not in product_columns:
        db.session.execute(text('ALTER TABLE product ADD COLUMN photo_filename VARCHAR(255)'))
        db.session.commit()
    product_migrations = [
        ('sku', 'ALTER TABLE product ADD COLUMN sku VARCHAR(100) COLLATE NOCASE'),
        ('product_number', 'ALTER TABLE product ADD COLUMN product_number VARCHAR(100) COLLATE NOCASE'),
        ('reorder_point', 'ALTER TABLE product ADD COLUMN reorder_point INTEGER DEFAULT 10'),
        ('reorder_quantity', 'ALTER TABLE product ADD COLUMN reorder_quantity INTEGER DEFAULT 50'),
        ('reorder_enabled', 'ALTER TABLE product ADD COLUMN reorder_enabled BOOLEAN DEFAULT 1'),
        ('unit_id', 'ALTER TABLE product ADD COLUMN unit_id INTEGER REFERENCES unit (id)'),
        ('created_at', 'ALTER TABLE product ADD COLUMN created_at DATETIME')
    ]
    for column_name, migration_sql in product_migrations:
        if column_name not in product_columns:
            try:
                db.session.execute(text(migration_sql))
                db.session.commit()
            except OperationalError:
                db.session.rollback()
                if column_name not in {col['name'] for col in inspect(db.engine).get_columns('product')}:
                    raise

    # Legacy defaults for rows created before these columns existed. New rows
    # always receive model defaults, so this full-table work is upgrade-only.
    if not branch_v2_applied:
        db.session.execute(text('UPDATE product SET reorder_point = 10 WHERE reorder_point IS NULL'))
        db.session.execute(text('UPDATE product SET reorder_quantity = 50 WHERE reorder_quantity IS NULL'))
        db.session.execute(text('UPDATE product SET reorder_enabled = 1 WHERE reorder_enabled IS NULL'))
        db.session.commit()

    # Preserve scan values and every legacy column/reference; fail closed on
    # duplicate branch barcodes rather than silently merging unrelated products.
    _migrate_branch_unique('product', 'barcode')
    product_columns = {col['name'] for col in inspect(db.engine).get_columns('product')}
    if 'catalog_id' not in product_columns:
        db.session.execute(text('ALTER TABLE product ADD COLUMN catalog_id VARCHAR(64)'))
    if not branch_v2_applied:
        db.session.execute(text("UPDATE product SET barcode = NULL WHERE barcode = ''"))
        db.session.execute(text("UPDATE product SET catalog_id = 'legacy-' || id WHERE catalog_id IS NULL"))
    db.session.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS uq_product_branch_barcode ON product (branch_id, barcode)'))
    db.session.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS uq_product_branch_sku ON product (branch_id, sku COLLATE NOCASE)'))
    db.session.execute(text('CREATE INDEX IF NOT EXISTS idx_product_sku_nocase ON product (sku COLLATE NOCASE, id DESC)'))
    db.session.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS uq_product_branch_product_number ON product (branch_id, product_number COLLATE NOCASE)'))
    db.session.execute(text('CREATE INDEX IF NOT EXISTS idx_product_number_nocase ON product (product_number COLLATE NOCASE, id DESC)'))
    db.session.execute(text('CREATE INDEX IF NOT EXISTS idx_product_branch_number_nocase ON product (branch_id, product_number COLLATE NOCASE, id DESC)'))
    db.session.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS uq_product_branch_catalog ON product (branch_id, catalog_id)'))
    db.session.execute(text('CREATE INDEX IF NOT EXISTS idx_product_branch_id ON product (branch_id, id DESC)'))
    transfer_columns = {col['name'] for col in inspect(db.engine).get_columns('warehouse_transfer')}
    for column, definition in (('idempotency_key', 'VARCHAR(128)'),
                               ('request_fingerprint', 'VARCHAR(64)'),
                               ('target_product_id', 'INTEGER'), ('resulting_stock', 'INTEGER')):
        if column not in transfer_columns:
            db.session.execute(text(f'ALTER TABLE warehouse_transfer ADD COLUMN {column} {definition}'))
    db.session.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS uq_transfer_idempotency ON warehouse_transfer (idempotency_key)'))
    # create_all created the independent retry ledger before legacy columns were
    # upgraded. Backfill once; never overwrite a durable result on later starts.
    if not branch_v2_applied:
        db.session.execute(text('''
            INSERT OR IGNORE INTO transfer_request
                (key, fingerprint, target_product_id, resulting_stock, transfer_id)
            SELECT idempotency_key, request_fingerprint, target_product_id, resulting_stock, id
            FROM warehouse_transfer
            WHERE idempotency_key IS NOT NULL AND request_fingerprint IS NOT NULL
        '''))
    db.session.execute(text('CREATE TABLE IF NOT EXISTS schema_migration (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)'))
    db.session.commit()

    _migrate_transfer_history()

    supplier_columns = [col['name'] for col in inspector.get_columns('supplier')]
    supplier_migrations = [
        ('payment_terms', 'ALTER TABLE supplier ADD COLUMN payment_terms VARCHAR(120)'),
        ('lead_time_days', 'ALTER TABLE supplier ADD COLUMN lead_time_days INTEGER'),
        ('is_active', 'ALTER TABLE supplier ADD COLUMN is_active BOOLEAN DEFAULT 1'),
        ('notes', 'ALTER TABLE supplier ADD COLUMN notes VARCHAR(300)'),
        ('updated_at', 'ALTER TABLE supplier ADD COLUMN updated_at DATETIME')
    ]
    for column_name, migration_sql in supplier_migrations:
        if column_name not in supplier_columns:
            db.session.execute(text(migration_sql))
            if column_name == 'updated_at':
                db.session.execute(text('UPDATE supplier SET updated_at = CURRENT_TIMESTAMP WHERE updated_at IS NULL'))
            db.session.commit()

    sale_columns = [col['name'] for col in inspector.get_columns('sale')]
    sale_migrations = [
        ('cash_received', 'ALTER TABLE sale ADD COLUMN cash_received FLOAT'),
        ('refund_amount', 'ALTER TABLE sale ADD COLUMN refund_amount FLOAT DEFAULT 0'),
        ('payment_breakdown', 'ALTER TABLE sale ADD COLUMN payment_breakdown TEXT'),
        ('shift_id', 'ALTER TABLE sale ADD COLUMN shift_id INTEGER REFERENCES cashier_shift (id)'),
    ]
    for column_name, migration_sql in sale_migrations:
        if column_name not in sale_columns:
            db.session.execute(text(migration_sql))
            db.session.commit()

    if inspector.has_table('return_exchange'):
        return_columns = [col['name'] for col in inspector.get_columns('return_exchange')]
        if 'shift_id' not in return_columns:
            db.session.execute(text('ALTER TABLE return_exchange ADD COLUMN shift_id INTEGER REFERENCES cashier_shift (id)'))
            db.session.commit()

    if inspector.has_table('delivery'):
        delivery_columns = [col['name'] for col in inspector.get_columns('delivery')]
        delivery_migrations = [
            ('priority', "ALTER TABLE delivery ADD COLUMN priority VARCHAR(20) DEFAULT 'normal'"),
            ('payment_status', "ALTER TABLE delivery ADD COLUMN payment_status VARCHAR(20) DEFAULT 'cash_on_delivery'"),
            ('fee_included_in_sale', 'ALTER TABLE delivery ADD COLUMN fee_included_in_sale BOOLEAN DEFAULT 0'),
            ('township', 'ALTER TABLE delivery ADD COLUMN township VARCHAR(120)'),
            ('instructions', 'ALTER TABLE delivery ADD COLUMN instructions VARCHAR(400)'),
            ('delivery_fee', 'ALTER TABLE delivery ADD COLUMN delivery_fee FLOAT DEFAULT 0'),
            ('scheduled_at', 'ALTER TABLE delivery ADD COLUMN scheduled_at DATETIME'),
            ('packaged_at', 'ALTER TABLE delivery ADD COLUMN packaged_at DATETIME'),
            ('out_for_delivery_at', 'ALTER TABLE delivery ADD COLUMN out_for_delivery_at DATETIME'),
            ('delivered_at', 'ALTER TABLE delivery ADD COLUMN delivered_at DATETIME'),
            ('cancelled_at', 'ALTER TABLE delivery ADD COLUMN cancelled_at DATETIME'),
            ('proof_note', 'ALTER TABLE delivery ADD COLUMN proof_note VARCHAR(300)'),
            ('updated_at', 'ALTER TABLE delivery ADD COLUMN updated_at DATETIME')
        ]
        for column_name, migration_sql in delivery_migrations:
            if column_name not in delivery_columns:
                db.session.execute(text(migration_sql))
                if column_name == 'updated_at':
                    db.session.execute(text('UPDATE delivery SET updated_at = CURRENT_TIMESTAMP WHERE updated_at IS NULL'))
                if column_name == 'payment_status':
                    db.session.execute(text(
                        "UPDATE delivery SET payment_status = 'cash_on_delivery' "
                        "WHERE payment_status IS NULL OR TRIM(payment_status) = ''"
                    ))
                db.session.commit()

    # Debt table migrations for enhanced debt management
    if inspector.has_table('debt'):
        debt_columns = [col['name'] for col in inspector.get_columns('debt')]
        debt_migrations = [
            ('due_date', 'ALTER TABLE debt ADD COLUMN due_date DATETIME'),
            ('status', "ALTER TABLE debt ADD COLUMN status VARCHAR(20) DEFAULT 'pending'"),
            ('communication_notes', 'ALTER TABLE debt ADD COLUMN communication_notes TEXT'),
            ('last_contacted_at', 'ALTER TABLE debt ADD COLUMN last_contacted_at DATETIME'),
            ('created_by', 'ALTER TABLE debt ADD COLUMN created_by INTEGER'),
            ('created_at', 'ALTER TABLE debt ADD COLUMN created_at DATETIME'),
            ('updated_at', 'ALTER TABLE debt ADD COLUMN updated_at DATETIME')
        ]
        for column_name, migration_sql in debt_migrations:
            if column_name not in debt_columns:
                db.session.execute(text(migration_sql))
                if column_name == 'created_at':
                    db.session.execute(text('UPDATE debt SET created_at = date WHERE created_at IS NULL'))
                if column_name == 'updated_at':
                    db.session.execute(text('UPDATE debt SET updated_at = CURRENT_TIMESTAMP WHERE updated_at IS NULL'))
                if column_name == 'status':
                    # Update existing debts with proper status based on balance
                    db.session.execute(text("UPDATE debt SET status = CASE WHEN balance > 0 THEN 'pending' WHEN balance <= 0 THEN 'paid' ELSE 'pending' END WHERE status IS NULL OR status = 'pending'"))
                db.session.commit()

    # Create debt_payment table for tracking payments
    if not inspector.has_table('debt_payment'):
        db.session.execute(text('''
            CREATE TABLE debt_payment (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                debt_id INTEGER NOT NULL,
                customer_id INTEGER NOT NULL,
                amount REAL NOT NULL,
                payment_date DATETIME,
                notes VARCHAR(500),
                processed_by INTEGER,
                created_at DATETIME,
                FOREIGN KEY (debt_id) REFERENCES debt (id),
                FOREIGN KEY (customer_id) REFERENCES customer (id),
                FOREIGN KEY (processed_by) REFERENCES user (id)
            )
        '''))
        db.session.commit()

    # Migrate old payment records to DebtPayment table and clean up
    if inspector.has_table('debt') and inspector.has_table('debt_payment'):
        # Check if there are old payment records (legacy schema had debt.type='payment')
        # Only run this migration when the legacy column actually exists.
        try:
            debt_columns = [col['name'] for col in inspector.get_columns('debt')]
            if 'type' in debt_columns:
                old_payments = db.session.execute(text("SELECT id, customer_id, amount, date, notes FROM debt WHERE type = 'payment'"))
                old_payments = old_payments.fetchall()
                if old_payments:
                    db.session.execute(text("DELETE FROM debt WHERE type = 'payment'"))
                    db.session.commit()
                    app.logger.info(f"Migrated {len(old_payments)} old payment records removed")
        except Exception as e:
            app.logger.warning(f"Could not migrate old payment records: {str(e)}")

    # Supplier table migrations for enhanced fields
    if inspector.has_table('supplier'):
        supplier_columns = [col['name'] for col in inspector.get_columns('supplier')]
        supplier_migrations = [
            ('category', 'ALTER TABLE supplier ADD COLUMN category VARCHAR(50)'),
            ('tax_id', 'ALTER TABLE supplier ADD COLUMN tax_id VARCHAR(50)'),
            ('website', 'ALTER TABLE supplier ADD COLUMN website VARCHAR(200)'),
            ('bank_name', 'ALTER TABLE supplier ADD COLUMN bank_name VARCHAR(100)'),
            ('bank_account', 'ALTER TABLE supplier ADD COLUMN bank_account VARCHAR(50)'),
            ('quality_rating', 'ALTER TABLE supplier ADD COLUMN quality_rating REAL DEFAULT 0.0'),
            ('delivery_rating', 'ALTER TABLE supplier ADD COLUMN delivery_rating REAL DEFAULT 0.0'),
            ('total_orders', 'ALTER TABLE supplier ADD COLUMN total_orders INTEGER DEFAULT 0'),
            ('on_time_deliveries', 'ALTER TABLE supplier ADD COLUMN on_time_deliveries INTEGER DEFAULT 0'),
        ]
        for column_name, migration_sql in supplier_migrations:
            if column_name not in supplier_columns:
                db.session.execute(text(migration_sql))
                db.session.commit()

    # PurchaseOrder table migrations for enhanced fields
    if inspector.has_table('purchase_order'):
        po_columns = [col['name'] for col in inspector.get_columns('purchase_order')]
        po_migrations = [
            ('total_amount', 'ALTER TABLE purchase_order ADD COLUMN total_amount REAL DEFAULT 0.0'),
            ('expected_delivery_date', 'ALTER TABLE purchase_order ADD COLUMN expected_delivery_date DATETIME'),
            ('approved_by', 'ALTER TABLE purchase_order ADD COLUMN approved_by INTEGER REFERENCES user (id)'),
            ('approved_at', 'ALTER TABLE purchase_order ADD COLUMN approved_at DATETIME'),
            ('cancelled_at', 'ALTER TABLE purchase_order ADD COLUMN cancelled_at DATETIME'),
            ('cancelled_reason', 'ALTER TABLE purchase_order ADD COLUMN cancelled_reason VARCHAR(300)'),
        ]
        for column_name, migration_sql in po_migrations:
            if column_name not in po_columns:
                db.session.execute(text(migration_sql))
                db.session.commit()
        
        # Update status column length if needed (for longer status values)
        # SQLite doesn't support ALTER COLUMN, but the data will still work

    # Create supplier_communication table
    if not inspector.has_table('supplier_communication'):
        db.session.execute(text('''
            CREATE TABLE supplier_communication (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                supplier_id INTEGER NOT NULL,
                communication_type VARCHAR(20) NOT NULL,
                subject VARCHAR(200),
                content TEXT,
                created_by INTEGER,
                created_at DATETIME,
                FOREIGN KEY (supplier_id) REFERENCES supplier (id),
                FOREIGN KEY (created_by) REFERENCES user (id)
            )
        '''))
        db.session.commit()

    # Create supplier_price_agreement table
    if not inspector.has_table('supplier_price_agreement'):
        db.session.execute(text('''
            CREATE TABLE supplier_price_agreement (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                supplier_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                agreed_price REAL NOT NULL,
                valid_from DATETIME,
                valid_to DATETIME,
                notes VARCHAR(200),
                created_at DATETIME,
                FOREIGN KEY (supplier_id) REFERENCES supplier (id),
                FOREIGN KEY (product_id) REFERENCES product (id)
            )
        '''))
        db.session.commit()

    # Create warehouse_inventory table
    if not inspector.has_table('warehouse_inventory'):
        db.session.execute(text('''
            CREATE TABLE warehouse_inventory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                quantity INTEGER DEFAULT 0,
                location VARCHAR(50),
                batch_number VARCHAR(50),
                received_date DATETIME,
                expiry_date DATETIME,
                unit_cost REAL,
                notes VARCHAR(200),
                created_at DATETIME,
                updated_at DATETIME,
                FOREIGN KEY (product_id) REFERENCES product (id)
            )
        '''))
        db.session.commit()

    # Create warehouse_transfer table
    if not inspector.has_table('warehouse_transfer'):
        db.session.execute(text('''
            CREATE TABLE warehouse_transfer (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                quantity INTEGER NOT NULL,
                from_warehouse INTEGER DEFAULT 1,
                batch_number VARCHAR(50),
                performed_by INTEGER,
                notes VARCHAR(200),
                created_at DATETIME,
                FOREIGN KEY (product_id) REFERENCES product (id),
                FOREIGN KEY (performed_by) REFERENCES user (id)
            )
        '''))
        db.session.commit()

    # Create Promotion table
    if not hasattr(Product, 'promotions'):
        db.create_all()
    if not User.query.filter_by(username='admin').first():
        admin_user = User(
            username='admin',
            password=generate_password_hash('admin123'),
            role='manager',
            branch_id=default_branch
        )
        db.session.add(admin_user)
        db.session.commit()

    # Provision the vendor-only account-creation barrier from the deployment
    # environment (POS_ACCOUNT_BARRIER_*). Only the password hash is stored.
    seed_account_barrier_credential()

    if not AppSetting.query.filter_by(key='currency_code').first():
        db.session.add(AppSetting(key='currency_code', value='USD'))
        db.session.commit()

    if not AppSetting.query.filter_by(key='receipt_paper_size').first():
        db.session.add(AppSetting(key='receipt_paper_size', value=DEFAULT_RECEIPT_PAPER_SIZE))
        db.session.commit()

    # Seed the default unit system: one base unit per type plus common
    # conversions (1 kg = 1000 g, 1 lb = 453.59237 g, ...). Managers can
    # rename, adjust or extend everything in Settings -> Units of Measurement.
    # The units_seeded flag makes this a true first-startup seed: a manager
    # who later deletes every unit does not get the defaults resurrected.
    if not AppSetting.query.filter_by(key='units_seeded').first():
        if db.session.execute(text('SELECT COUNT(*) FROM unit')).scalar() == 0:
            default_units = [
                # (name, symbol, unit_type, base symbol, factor_to_base, sort_order)
                ('Unit', 'unit', 'count', None, 1.0, 1),
                ('Pair', 'pr', 'count', 'unit', 2.0, 2),
                ('Dozen', 'dz', 'count', 'unit', 12.0, 3),
                ('Gram', 'g', 'weight', None, 1.0, 10),
                ('Kilogram', 'kg', 'weight', 'g', 1000.0, 11),
                ('Pound', 'lb', 'weight', 'g', 453.59237, 12),
                ('Ounce', 'oz', 'weight', 'g', 28.349523125, 13),
                ('Milliliter', 'ml', 'volume', None, 1.0, 20),
                ('Liter', 'l', 'volume', 'ml', 1000.0, 21),
                ('Meter', 'm', 'length', None, 1.0, 30),
                ('Centimeter', 'cm', 'length', 'm', 0.01, 31),
                ('Foot', 'ft', 'length', 'm', 0.3048, 32),
                ('Inch', 'in', 'length', 'm', 0.0254, 33),
            ]
            seeded_units = {}
            for name, symbol, unit_type, base_symbol, factor, sort_order in default_units:
                unit = Unit(
                    name=name, symbol=symbol, unit_type=unit_type,
                    factor_to_base=factor, sort_order=sort_order
                )
                db.session.add(unit)
                db.session.flush()
                seeded_units[symbol] = unit
            for name, symbol, unit_type, base_symbol, factor, sort_order in default_units:
                if base_symbol:
                    seeded_units[symbol].base_unit_id = seeded_units[base_symbol].id
            db.session.commit()
        db.session.add(AppSetting(key='units_seeded', value='true'))
        db.session.commit()
        db.session.execute(text(
            'CREATE INDEX IF NOT EXISTS idx_product_unit ON product (unit_id)'
        ))
        db.session.commit()

    # Encrypt any legacy plaintext AI API key so it is never stored in the clear.
    migrate_legacy_secrets()

    # MyanMyanPay credentials saved in Settings override the deployment
    # environment for every branch and must return after a restart.
    apply_payment_settings()

    # Deleting a product keeps its history rows and only unlinks them, so
    # return/exchange lines must accept a NULL product_id. Legacy SQLite tables
    # declare product_id NOT NULL, which ALTER TABLE cannot drop, so the table
    # is rebuilt with the standard SQLite migration pattern.
    if inspector.has_table('return_exchange_item'):
        product_column = {
            col['name']: col for col in inspector.get_columns('return_exchange_item')
        }.get('product_id')
        if product_column is not None and not product_column.get('nullable', True):
            app.logger.warning(
                "Rebuilding return_exchange_item so product_id can be NULL after "
                "a product is deleted"
            )
            db.session.execute(text('PRAGMA foreign_keys=OFF'))
            db.session.execute(text('''
                CREATE TABLE return_exchange_item_new (
                    id INTEGER NOT NULL PRIMARY KEY,
                    return_exchange_id INTEGER NOT NULL REFERENCES return_exchange (id),
                    original_sale_item_id INTEGER REFERENCES sale_item (id),
                    product_id INTEGER REFERENCES product (id),
                    movement VARCHAR(20) NOT NULL,
                    quantity INTEGER NOT NULL,
                    unit_price FLOAT NOT NULL,
                    tax_rate FLOAT DEFAULT 0.0,
                    line_total FLOAT NOT NULL,
                    line_tax FLOAT NOT NULL
                )
            '''))
            db.session.execute(text('''
                INSERT INTO return_exchange_item_new (id, return_exchange_id,
                                                      original_sale_item_id, product_id,
                                                      movement, quantity, unit_price,
                                                      tax_rate, line_total, line_tax)
                SELECT id, return_exchange_id, original_sale_item_id, product_id,
                       movement, quantity, unit_price, tax_rate, line_total, line_tax
                FROM return_exchange_item
            '''))
            db.session.execute(text('DROP TABLE return_exchange_item'))
            db.session.execute(text(
                'ALTER TABLE return_exchange_item_new RENAME TO return_exchange_item'
            ))
            db.session.execute(text(
                'CREATE INDEX IF NOT EXISTS idx_return_exchange_item_product '
                'ON return_exchange_item (product_id)'
            ))
            db.session.commit()

    # Performance indexes (safe for repeated startup)
    performance_indexes = [
        'CREATE INDEX IF NOT EXISTS idx_product_name ON product(name)',
        'CREATE INDEX IF NOT EXISTS idx_product_category ON product(category)',
        'CREATE INDEX IF NOT EXISTS idx_product_branch_id ON product(branch_id, id DESC)',
        'CREATE INDEX IF NOT EXISTS idx_user_branch_id ON user(branch_id, id)',
        'CREATE INDEX IF NOT EXISTS idx_sale_date ON sale(date)',
        'CREATE INDEX IF NOT EXISTS idx_sale_user_date ON sale(user_id, date)',
        'CREATE INDEX IF NOT EXISTS idx_sale_item_sale_id ON sale_item(sale_id)',
        'CREATE INDEX IF NOT EXISTS idx_sale_item_product_id ON sale_item(product_id)',
        'CREATE INDEX IF NOT EXISTS idx_debt_customer_balance ON debt(customer_id, balance)',
        'CREATE INDEX IF NOT EXISTS idx_debt_status_date ON debt(status, date)',
        'CREATE INDEX IF NOT EXISTS idx_purchase_order_status_created ON purchase_order(status, created_at)',
        'CREATE INDEX IF NOT EXISTS idx_delivery_stage_priority ON delivery(stage, priority)',
        'CREATE INDEX IF NOT EXISTS idx_delivery_created_at ON delivery(created_at)',
        'CREATE INDEX IF NOT EXISTS idx_warehouse_product_qty ON warehouse_inventory(product_id, quantity)',
        'CREATE INDEX IF NOT EXISTS idx_product_unit ON product(unit_id)',
        'CREATE INDEX IF NOT EXISTS idx_product_branch_name_nocase ON product(branch_id, name COLLATE NOCASE, id DESC)',
        'CREATE INDEX IF NOT EXISTS idx_product_branch_barcode_nocase ON product(branch_id, barcode COLLATE NOCASE, id DESC)',
        'CREATE INDEX IF NOT EXISTS idx_product_branch_category_nocase ON product(branch_id, category COLLATE NOCASE, id DESC)',
        'CREATE INDEX IF NOT EXISTS idx_product_category_id ON product(category_id, id)',
        'CREATE INDEX IF NOT EXISTS idx_supplier_category_id ON supplier(category_id, id)',
        'CREATE INDEX IF NOT EXISTS idx_product_name_nocase ON product(name COLLATE NOCASE, id DESC)',
        'CREATE INDEX IF NOT EXISTS idx_product_barcode_nocase ON product(barcode COLLATE NOCASE, id DESC)',
        'CREATE INDEX IF NOT EXISTS idx_supplier_name_nocase ON supplier(name COLLATE NOCASE, id)',
        'CREATE INDEX IF NOT EXISTS idx_po_item_order ON purchase_order_item(purchase_order_id, id)',
        'CREATE INDEX IF NOT EXISTS idx_po_item_product ON purchase_order_item(product_id)',
        'CREATE INDEX IF NOT EXISTS idx_po_status_id ON purchase_order(status, id DESC)',
        'CREATE INDEX IF NOT EXISTS idx_po_supplier_id ON purchase_order(supplier_id, id DESC)',
        'CREATE INDEX IF NOT EXISTS idx_po_created_id ON purchase_order(created_at, id DESC)',
        'CREATE INDEX IF NOT EXISTS idx_po_number_nocase ON purchase_order(po_number COLLATE NOCASE, id DESC)',
        'CREATE INDEX IF NOT EXISTS idx_warehouse_active_id ON warehouse_inventory(id DESC) WHERE quantity > 0',
        'CREATE INDEX IF NOT EXISTS idx_warehouse_low_id ON warehouse_inventory(id DESC) WHERE quantity > 0 AND quantity <= 5',
        'CREATE INDEX IF NOT EXISTS idx_warehouse_fifo ON warehouse_inventory(product_id, received_date, id) WHERE quantity > 0',
        'CREATE INDEX IF NOT EXISTS idx_warehouse_batch_fifo ON warehouse_inventory(product_id, batch_number, received_date, id) WHERE quantity > 0',
        'CREATE INDEX IF NOT EXISTS idx_transfer_created ON warehouse_transfer(created_at, id)',
        # Keep these explicit for databases created before the memory models
        # existed.  IF NOT EXISTS makes startup safe and idempotent on SQLite.
        'CREATE INDEX IF NOT EXISTS idx_memory_registry_owner ON memory_registry(user_id, branch_id, scope)',
        'CREATE INDEX IF NOT EXISTS idx_memory_audit_actor_branch ON memory_audit(actor_user_id, branch_id, created_at)',
        'CREATE INDEX IF NOT EXISTS idx_chat_feedback_owner_msg ON chat_feedback(user_id, branch_id, message_key)',
        'CREATE INDEX IF NOT EXISTS idx_chat_feedback_owner_created ON chat_feedback(user_id, branch_id, created_at)',
        # Accounting million-row scale indexes (covering, partial, and keyset-aligned).
        'CREATE INDEX IF NOT EXISTS idx_acc_journal_date_id ON accounting_journal(date, id)',
        'CREATE INDEX IF NOT EXISTS idx_acc_journal_type_date_id ON accounting_journal(source_type, date, id)',
        'CREATE INDEX IF NOT EXISTS idx_acc_journal_memo_nocase ON accounting_journal(memo COLLATE NOCASE, id)',
        'CREATE INDEX IF NOT EXISTS idx_acc_line_journal_loc ON accounting_line(journal_id, location_id, id)',
        'CREATE INDEX IF NOT EXISTS idx_acc_line_account_ref ON accounting_line(account_code, reference, amount_minor)',
        'CREATE INDEX IF NOT EXISTS idx_acc_asset_loc_id ON accounting_asset(location_id, id)',
        'CREATE INDEX IF NOT EXISTS idx_acc_asset_status_id ON accounting_asset(status, id)',
        'CREATE INDEX IF NOT EXISTS idx_acc_asset_loc_status_id ON accounting_asset(location_id, status, id)',
        'CREATE INDEX IF NOT EXISTS idx_acc_asset_name_nocase ON accounting_asset(name COLLATE NOCASE, id)',
        'CREATE INDEX IF NOT EXISTS idx_acc_payable_loc_id ON accounting_payable(location_id, id)',
        'CREATE INDEX IF NOT EXISTS idx_acc_payable_open_id ON accounting_payable(id) WHERE balance_minor > 0',
        'CREATE INDEX IF NOT EXISTS idx_acc_payable_loc_open_id ON accounting_payable(location_id, id) WHERE balance_minor > 0',
        'CREATE INDEX IF NOT EXISTS idx_acc_payable_ref_nocase ON accounting_payable(reference COLLATE NOCASE, id)',
        'CREATE INDEX IF NOT EXISTS idx_acc_doc_date_id ON accounting_document(date, id)',
        'CREATE INDEX IF NOT EXISTS idx_acc_doc_kind_date_id ON accounting_document(kind, date, id)',
        'CREATE INDEX IF NOT EXISTS idx_acc_doc_loc_date_id ON accounting_document(location_id, date, id)',
        'CREATE INDEX IF NOT EXISTS idx_acc_doc_loc_kind_date_id ON accounting_document(location_id, kind, date, id)',
        'CREATE INDEX IF NOT EXISTS idx_acc_doc_number_nocase ON accounting_document(number COLLATE NOCASE, id)',
        'CREATE INDEX IF NOT EXISTS idx_acc_layer_active_loc_prod ON accounting_layer(location_id, product_id, remaining, remaining_minor) WHERE remaining > 0',
        'CREATE INDEX IF NOT EXISTS idx_acc_layer_fifo ON accounting_layer(location_id, product_id, received_at, id) WHERE remaining > 0',
        'CREATE INDEX IF NOT EXISTS idx_acc_layer_wh_active ON accounting_layer(warehouse_id, remaining) WHERE remaining > 0',
        'CREATE INDEX IF NOT EXISTS idx_acc_daily_loc_date ON accounting_daily_balance(location_id, date, account_code, net_minor)',
        'CREATE INDEX IF NOT EXISTS idx_acc_daily_date_acc ON accounting_daily_balance(date, account_code, net_minor)',
        'CREATE INDEX IF NOT EXISTS idx_acc_jloc_loc_date_id ON accounting_journal_location(location_id, date, journal_id)',
        'CREATE INDEX IF NOT EXISTS idx_acc_jloc_loc_type_date_id ON accounting_journal_location(location_id, source_type, date, journal_id)',
        'CREATE INDEX IF NOT EXISTS idx_debt_active_id ON debt(id) WHERE balance > 0',
        'CREATE INDEX IF NOT EXISTS idx_debt_branch_active_id ON debt(branch_id, id) WHERE balance > 0',
        'CREATE INDEX IF NOT EXISTS idx_customer_name_nocase ON customer(name COLLATE NOCASE, id)',
        'CREATE INDEX IF NOT EXISTS idx_payment_intent_blocker ON payment_intent(created_at, id) WHERE status = \'SUCCESS\' AND sale_transaction_id IS NULL',
        'CREATE UNIQUE INDEX IF NOT EXISTS idx_cashier_shift_one_open_per_user ON cashier_shift(user_id) WHERE status = \'open\'',
        'CREATE INDEX IF NOT EXISTS idx_cashier_shift_branch_status_opened ON cashier_shift(branch_id, status, opened_at)',
        'CREATE INDEX IF NOT EXISTS idx_sale_shift_id ON sale(shift_id)',
        'CREATE INDEX IF NOT EXISTS idx_return_exchange_shift_id ON return_exchange(shift_id)',
        'CREATE INDEX IF NOT EXISTS idx_catalog_commit_scope_branch_id ON catalog_commit(scope, branch_id, id)',
    ]
    for index_sql in performance_indexes:
        try:
            db.session.execute(text(index_sql))
        except Exception as e:
            app.logger.warning(f'Failed to create index: {e}')
    db.session.commit()

    # Always-on and self-improvement AI memory columns (added after
    # memory_registry shipped). Existing databases get missing columns here;
    # db.create_all() never adds columns to existing tables.
    memory_inspector = inspect(db.engine)
    if memory_inspector.has_table('memory_registry'):
        memory_columns = [column['name'] for column in
                          memory_inspector.get_columns('memory_registry')]
        memory_column_alters = (
            ('pinned', 'ALTER TABLE memory_registry ADD COLUMN pinned BOOLEAN NOT NULL DEFAULT 0'),
            ('memory_type', "ALTER TABLE memory_registry ADD COLUMN memory_type VARCHAR(30) NOT NULL DEFAULT 'semantic'"),
            ('confidence', 'ALTER TABLE memory_registry ADD COLUMN confidence FLOAT NOT NULL DEFAULT 0.7'),
            ('positive_count', 'ALTER TABLE memory_registry ADD COLUMN positive_count INTEGER NOT NULL DEFAULT 0'),
            ('negative_count', 'ALTER TABLE memory_registry ADD COLUMN negative_count INTEGER NOT NULL DEFAULT 0'),
            ('use_count', 'ALTER TABLE memory_registry ADD COLUMN use_count INTEGER NOT NULL DEFAULT 0'),
            ('last_used_at', 'ALTER TABLE memory_registry ADD COLUMN last_used_at DATETIME'),
            ('status', "ALTER TABLE memory_registry ADD COLUMN status VARCHAR(20) NOT NULL DEFAULT 'active'"),
        )
        for col_name, alter_sql in memory_column_alters:
            if col_name not in memory_columns:
                try:
                    db.session.execute(text(alter_sql))
                    db.session.commit()
                except Exception as e:
                    db.session.rollback()
                    app.logger.warning(f'Could not add {col_name} to memory_registry: {e}')

    try:
        shift_operations.backfill_unlinked_shift_records(
            db,
            {
                'CashierShift': CashierShift,
                'Sale': Sale,
                'ReturnExchange': ReturnExchange,
                'User': User,
                'Branch': Branch,
            },
        )
    except Exception as e:
        db.session.rollback()
        app.logger.warning(f'Could not backfill unlinked shift records: {e}')

    # Mark complete only after every startup migration has succeeded.
    db.session.execute(text("INSERT OR IGNORE INTO schema_migration VALUES ('branch_stabilization_v2', CURRENT_TIMESTAMP)"))
    db.session.commit()

# Authentication routes
def finalize_login(user_id, remember=False, expected_branch=None, expected_fingerprint=None):
    """Establish identity only after all enabled authentication factors succeed."""
    db.session.expire_all()
    user = db.session.get(User, user_id)
    if not user or (expected_fingerprint and not email_auth.matches_fingerprint(user, expected_fingerprint)):
        session.clear()
        return render_template('login.html', error='Account changed. Please sign in again.'), 403
    assigned_branch = db.session.get(Branch, user.branch_id) if user.branch_id else None
    if user.branch_id and (not assigned_branch or not assigned_branch.is_active):
        session.clear()
        return render_template('login.html', error='Your assigned branch is inactive. Contact a manager.'), 403
    if not assigned_branch:
        branch_id = get_default_branch_id()
        assigned_branch = db.session.get(Branch, branch_id) if branch_id else None
    if not assigned_branch or (expected_branch is not None and assigned_branch.id != expected_branch):
        session.clear()
        return render_template('login.html', error='No active branch is available. Contact a manager.'), 403
    if not user.branch_id:
        user.branch_id = assigned_branch.id
        db.session.commit()
    session.clear()
    session.permanent = remember
    session.update(user_id=user.id, username=user.username, role=user.role, branch_id=assigned_branch.id)
    session['email_auth_fingerprint'] = email_auth.user_fingerprint(user)
    try:
        active_shift = shift_operations.get_active_shift(db, CashierShift, user.id, assigned_branch.id)
        role_label = (user.role or 'user').capitalize()
        record_audit_event(
            category='Authentication',
            action='login',
            entity_type='UserSession',
            entity_id=user.id,
            entity_label=user.username,
            branch_id=assigned_branch.id,
            summary=f'{role_label} “{user.username}” logged in',
            changes={
                'event': 'login',
                'username': user.username,
                'role': user.role,
                'branch_id': assigned_branch.id,
                'branch_name': assigned_branch.name,
                'active_shift_number': active_shift.shift_number if active_shift else None,
            },
            actor={
                'user_id': user.id,
                'username': user.username,
                'role': user.role,
                'branch_id': assigned_branch.id,
            },
            allow_get=True,
        )
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        app.logger.warning(f'Could not record login audit event: {exc}')
    return redirect(url_for('dashboard'))


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        email_auth.cancel_pending()
        username = request.form.get('username', '')
        password = request.form.get('password', '')
        user = User.query.filter_by(username=username).first()
        if user and verify_password_hash(user.password, password):
            assigned_branch = db.session.get(Branch, user.branch_id) if user.branch_id else None
            if user.branch_id and (not assigned_branch or not assigned_branch.is_active):
                session.clear()
                return render_template('login.html', error='Your assigned branch is inactive. Contact a manager.')
            if not assigned_branch and get_default_branch_id() is None:
                session.clear()
                return render_template('login.html', error='No active branch is available. Contact a manager.')
            if user.email:
                try:
                    return email_auth.begin_login(user, password, request.form.get('remember') == 'on')
                except EmailAuthError as error:
                    return render_template('login.html', error=error.message), error.status
            return finalize_login(user.id, request.form.get('remember') == 'on',
                                  expected_fingerprint=email_auth.user_fingerprint(user))
        session.clear()
        return render_template('login.html', error='Invalid credentials')
    if session.get('email_login'):
        return email_auth.render_pending()
    return render_template('login.html')

@app.route('/logout')
def logout():
    user_id = session.get('user_id')
    if user_id is not None:
        username = session.get('username') or 'Unknown'
        role = session.get('role')
        branch_id = session.get('branch_id')
        try:
            branch = db.session.get(Branch, branch_id) if branch_id else None
            active_shift = shift_operations.get_active_shift(db, CashierShift, user_id, branch_id)
            role_label = (role or 'user').capitalize()
            record_audit_event(
                category='Authentication',
                action='logout',
                entity_type='UserSession',
                entity_id=user_id,
                entity_label=username,
                branch_id=branch_id,
                summary=f'{role_label} “{username}” logged out',
                changes={
                    'event': 'logout',
                    'username': username,
                    'role': role,
                    'branch_id': branch_id,
                    'branch_name': branch.name if branch else None,
                    'active_shift_number': active_shift.shift_number if active_shift else None,
                },
                actor={
                    'user_id': user_id,
                    'username': username,
                    'role': role,
                    'branch_id': branch_id,
                },
                allow_get=True,
            )
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            app.logger.warning(f'Could not record logout audit event: {exc}')
    email_auth.cancel_pending()
    session.clear()
    return redirect(url_for('login'))

# Customer-facing display. Deliberately public and data-free: the page only
# renders what the cashier tab pushes over BroadcastChannel in the same browser,
# so it needs no session and makes no API calls of its own.
@app.route('/display')
def customer_display():
    response = make_response(render_template(
        'customer_display.html',
        pos_name='Parrot POS',
    ))
    response.headers['Cache-Control'] = 'no-store'
    return response

# Dashboard route
@app.route('/')
def dashboard():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    return render_template(
        'dashboard.html',
        pos_name='Parrot POS',
        currency_code=get_currency_code(),
        currency_suffix=get_currency_suffix(),
        rounding_settings=get_rounding_settings()
    )

@app.route('/api/settings', methods=['GET', 'PUT'])
def api_settings():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    branch_id = get_current_branch_id()
    branch = db.session.get(Branch, branch_id) if branch_id else None

    if request.method == 'GET':
        # Check if AI API key is configured (don't return the actual key)
        ai_api_key = get_setting('ai_api_key', '') or os.environ.get('DEEPSEEK_API_KEY', '').strip()
        label_document, label_revision = get_label_profiles_snapshot(branch)
        return jsonify({
            'pos_name': 'Parrot POS',
            'branch_id': branch_id,
            'currency_code': get_currency_code(),
            'currency_suffix': get_currency_suffix(),
            'rounding': get_rounding_settings(),
            'automated_offline_fetch': get_automated_offline_fetch(),
            'receipt_paper_size': get_receipt_paper_size(branch),
            'label_geometry': resolve_profile(label_document)['geometry'],
            'label_profiles': label_document,
            'label_profiles_revision': label_revision,
            'receipt_customization': get_receipt_customization_settings(branch),
            'po_template': get_po_template_settings(branch),
            'mmqr_url': mmqr_url(get_mmqr_filename(branch_id)),
            'ai_api_key_configured': bool(ai_api_key and len(ai_api_key) > 10)
        })

    if session.get('role') not in ADMIN_ROLES:
        return jsonify({'success': False, 'message': 'Manager access required'}), 403

    data = request.get_json() or {}
    if not isinstance(data, dict):
        return jsonify(success=False, message='Invalid settings document'), 400
    if not branch or (data.get('branch_id') is not None and str(data['branch_id']) != str(branch_id)):
        return jsonify({'success': False, 'message': 'Active branch changed. Reload settings and try again'}), 409
    
    updated_settings = {}

    if 'automated_offline_fetch' in data:
        if type(data['automated_offline_fetch']) is not bool:
            return jsonify({'success': False, 'message': 'Invalid automated offline fetch mode'}), 400
        updated_settings['automated_offline_fetch'] = (
            'on' if data['automated_offline_fetch'] else 'off'
        )

    # Handle currency code update
    currency_code = data.get('currency_code')
    if currency_code is not None:
        if currency_code not in CURRENCY_OPTIONS:
            return jsonify({'success': False, 'message': 'Invalid currency code'}), 400
        updated_settings['currency_code'] = currency_code

    if 'rounding' in data:
        try:
            normalized_rounding = normalize_rounding_settings(data.get('rounding'), strict=True)
        except ValueError as error:
            return jsonify({'success': False, 'message': str(error)}), 400
        updated_settings['rounding_increment'] = str(normalized_rounding['increment'])
        updated_settings['rounding_mode'] = normalized_rounding['mode']
        updated_settings['rounding_target'] = normalized_rounding['target']
        updated_settings['rounding_apply_to'] = normalized_rounding['apply_to']

    receipt_paper_size = data.get('receipt_paper_size')
    if receipt_paper_size is not None:
        normalized_paper_size = str(receipt_paper_size).strip().upper()
        if normalized_paper_size not in RECEIPT_PAPER_OPTIONS:
            return jsonify({'success': False, 'message': 'Invalid receipt paper size'}), 400
        updated_settings[branch_setting_key(branch_id, 'receipt_paper_size')] = normalized_paper_size

    label_geometry = data.get('label_geometry')
    if label_geometry is not None:
        if not isinstance(label_geometry, dict):
            return jsonify({'success': False, 'message': 'Invalid label geometry'}), 400
        for key, value in label_geometry.items():
            if key not in LABEL_SETTING_LIMITS:
                continue  # ignore unknown keys so older clients cannot break saves
            normalized = normalize_label_setting(key, value)
            low, high = LABEL_SETTING_LIMITS[key]
            if normalized is None:
                label = key.replace('label_', '').replace('_', ' ').replace('mm', '(mm)').strip()
                return jsonify({
                    'success': False,
                    'message': f'Invalid label {label}: use a number between {low:g} and {high:g}'
                }), 400
            updated_settings[branch_setting_key(branch_id, key)] = str(normalized)

    profile_key = branch_setting_key(branch_id, 'label_profiles')
    profile_raw = None
    if 'label_profiles' in data:
        try:
            profiles = validate_profiles(data['label_profiles'])
        except ValueError as error:
            return jsonify({'success': False, 'message': str(error)}), 400
        stored = AppSetting.query.filter_by(key=profile_key).first()
        profile_raw = stored.value if stored else None
        revision = profiles_revision(branch_id, profile_raw,
                                     get_label_profiles(branch) if stored is None else None)
        if data.get('label_profiles_revision') != revision:
            return label_profiles_conflict()
        updated_settings[profile_key] = json.dumps(profiles)
    elif label_geometry is not None:
        stored = AppSetting.query.filter_by(key=profile_key).first()
        if stored:
            return label_profiles_conflict()

    customization = data.get('receipt_customization')
    if customization is not None:
        try:
            updated_settings.update(_build_receipt_setting_updates(branch_id, customization))
        except ValueError as error:
            return jsonify({'success': False, 'message': str(error)}), 400

    if updated_settings:
        try:
            # CAS happens before any other write, in the same transaction.
            if 'label_profiles' in data:
                value = updated_settings[profile_key]
                if profile_raw is None:
                    Branch.query.filter_by(id=branch_id).update(
                        {'id': branch_id}, synchronize_session=False)
                    db.session.add(AppSetting(key=profile_key, value=value))
                    db.session.flush()  # unique key arbitrates first-save races
                    # The insert now holds the write lock. Re-read legacy
                    # geometry so a legacy save racing our preflight cannot
                    # turn a stale first-save token into a successful overwrite.
                    db.session.expire_all()
                    if data.get('label_profiles_revision') != profiles_revision(
                            branch_id, None, get_legacy_label_profiles(branch)):
                        return label_profiles_conflict()
                else:
                    changed = AppSetting.query.filter_by(key=profile_key, value=profile_raw).update(
                        {'value': value}, synchronize_session=False)
                    if changed != 1:
                        return label_profiles_conflict()
            elif label_geometry is not None:
                # Serialize legacy writes with the first profile insert. Once
                # this lock is held, re-check existence rather than allowing a
                # preflight missing-row result to bypass profile protection.
                Branch.query.filter_by(id=branch_id).update(
                    {'id': branch_id}, synchronize_session=False)
                if AppSetting.query.filter_by(key=profile_key).first() is not None:
                    return label_profiles_conflict()
            for key, value in updated_settings.items():
                if key == profile_key:
                    continue
                setting = AppSetting.query.filter_by(key=key).first()
                if setting:
                    setting.value = value
                else:
                    db.session.add(AppSetting(key=key, value=value))
            if 'automated_offline_fetch' in updated_settings:
                AppSetting.query.filter(
                    AppSetting.key.like('branch_%_automated_offline_fetch')
                ).delete(synchronize_session=False)
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            if 'label_profiles' in data:
                return label_profiles_conflict()
            raise
        except OperationalError:
            db.session.rollback()
            if 'label_profiles' in data:
                return label_profiles_conflict()
            raise
        except Exception:
            db.session.rollback()
            raise
        db.session.expire_all()
        effective_currency = updated_settings.get('currency_code', get_currency_code())
        if 'label_profiles' in data:
            # A successful save acknowledges this write, not a later writer
            # which may already have committed before response construction.
            label_document = profiles
            label_revision = profiles_revision(branch_id, updated_settings[profile_key])
        else:
            label_document, label_revision = get_label_profiles_snapshot(branch)
        return jsonify({
            'success': True,
            'message': 'Settings updated',
            'branch_id': branch_id,
            'currency_code': effective_currency,
            'currency_suffix': get_currency_suffix(effective_currency),
            'rounding': get_rounding_settings(),
            'automated_offline_fetch': get_automated_offline_fetch(),
            'receipt_paper_size': get_receipt_paper_size(branch),
            'label_geometry': resolve_profile(label_document)['geometry'],
            'label_profiles': label_document,
            'label_profiles_revision': label_revision,
            'receipt_customization': get_receipt_customization_settings(branch),
        })
    
    # Handle AI API key update
    ai_api_key = data.get('ai_api_key')
    if ai_api_key is not None:
        if ai_api_key == "":
            # Clear the API key
            set_setting('ai_api_key', '')
            # Also update environment variable for current session
            os.environ.pop('DEEPSEEK_API_KEY', None)
            # Reset AI agent to pick up the change
            from agent_orchestrator import reset_orchestrator
            from ai_agent import reset_agent
            reset_orchestrator()
            reset_agent()
            return jsonify({
                'success': True,
                'message': 'API key cleared',
                'label_profiles_revision': get_label_profiles_revision(branch),
                'ai_api_key_configured': False
            })
        else:
            # Validate API key format (basic check)
            if len(ai_api_key) < 10:
                return jsonify({'success': False, 'message': 'Invalid API key format'}), 400
            
            # Save the API key
            set_setting('ai_api_key', ai_api_key)
            # Update environment variable for current session
            os.environ['DEEPSEEK_API_KEY'] = ai_api_key
            # Reset AI agent to pick up the new key
            from agent_orchestrator import reset_orchestrator
            from ai_agent import reset_agent
            reset_orchestrator()
            reset_agent()
            return jsonify({
                'success': True,
                'message': 'API key saved',
                'label_profiles_revision': get_label_profiles_revision(branch),
                'ai_api_key_configured': True
            })
    
    return jsonify({'success': False, 'message': 'No valid settings provided'}), 400

@app.route('/api/settings/inventory-reminders', methods=['GET', 'PUT'])
@manager_or_boss_required
def api_inventory_reminder_settings():
    """Read or switch the daily MOQ reminder email for the whole store."""
    if request.method == 'GET':
        status = inventory_reminders.mail_status()
        user = db.session.get(User, session['user_id'])
        return jsonify(success=True, enabled=status['enabled'],
                       mail_ready=status['ready'],
                       send_time=inventory_reminders.send_time(),
                       timezone=inventory_reminders.timezone,
                       account_email=(user.email or '') if user else '')
    data = request.get_json(silent=True) or {}
    enabled = to_bool(data.get('enabled'), None)
    if enabled is None:
        return jsonify(success=False,
                       message='Choose whether reminder emails are sent'), 400
    send_time_supplied = 'send_time' in data
    if send_time_supplied:
        try:
            send_time = inventory_reminders.normalize_send_time(data['send_time'])
        except ReminderError as failure:
            return jsonify(success=False, message=failure.message), failure.status
    else:
        send_time = inventory_reminders.send_time()
    set_setting(inventory_reminders.setting_key, '1' if enabled else '0', commit=False)
    if send_time_supplied:
        set_setting(inventory_reminders.send_time_setting, send_time, commit=False)
    db.session.commit()
    status = inventory_reminders.mail_status()
    return jsonify(success=True, enabled=status['enabled'],
                   mail_ready=status['ready'], send_time=send_time,
                   timezone=inventory_reminders.timezone,
                   message='Reminder settings saved')

@app.route('/api/settings/inventory-reminders/test', methods=['POST'])
@manager_or_boss_required
def api_inventory_reminder_test():
    """Email the real MOQ reminder template to one address for verification."""
    branch_id = get_current_branch_id()
    if branch_id is None:
        return jsonify(success=False, message='No active branch selected'), 409
    data = request.get_json(silent=True) or {}
    try:
        recipient = normalize_email(data.get('email'))
    except ValueError:
        return jsonify(success=False, message='Enter a valid email address'), 400
    try:
        result = inventory_reminders.send_test(branch_id, recipient)
    except ReminderError as failure:
        return jsonify(success=False, message=failure.message), failure.status
    return jsonify(success=True,
                   message=f"Test reminder for {result['items']} low item(s) sent to "
                           f"{result['recipient']}",
                   items=result['items'], recipient=result['recipient'])

MOQ_MAX = 1_000_000
MOQ_SELECTION_LIMIT = 500
MOQ_LOOKBACK_DEFAULT = 30
MOQ_COVER_DEFAULT = 7


def _moq_integer(value, low, high):
    """Parse a bounded whole number from JSON, rejecting booleans/fractions."""
    if value is None or value == '' or isinstance(value, bool):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if low <= number <= high else None


def _moq_sold_quantities(product_ids, branch_id, lookback_days):
    """Units sold per product inside the lookback window for one branch."""
    if not product_ids:
        return {}
    cutoff = datetime.utcnow() - timedelta(days=lookback_days)
    rows = (db.session.query(SaleItem.product_id,
                             func.coalesce(func.sum(SaleItem.quantity), 0))
            .join(Sale, Sale.id == SaleItem.sale_id)
            .filter(SaleItem.product_id.in_(product_ids),
                    Sale.branch_id == branch_id,
                    Sale.date >= cutoff)
            .group_by(SaleItem.product_id).all())
    return {int(product_id): int(quantity or 0) for product_id, quantity in rows}


def _suggested_moq(sold, lookback_days, cover_days):
    """Sales rate × days of cover, rounded up; None when nothing sold."""
    if sold <= 0:
        return None
    return max(1, math.ceil(sold * cover_days / float(lookback_days)))


@app.route('/api/settings/moq/products', methods=['GET'])
@manager_or_boss_required
def api_moq_products():
    """Paged MOQ editor rows with recent-sales suggestions."""
    branch_id = get_current_branch_id()
    if branch_id is None:
        return jsonify(success=False, message='No active branch selected'), 409
    page = bounded_integer('page', 1, 100)
    per_page = bounded_integer('per_page', 25, 100)
    cover_days = bounded_integer('cover_days', MOQ_COVER_DEFAULT, 90)
    lookback_days = max(bounded_integer('lookback_days', MOQ_LOOKBACK_DEFAULT, 180), 7)
    status_filter = (request.args.get('filter') or 'all').strip()
    if status_filter not in ('all', 'low', 'unset', 'disabled'):
        return jsonify(success=False, message='Invalid MOQ filter'), 400

    stock = func.coalesce(Product.stock, 0)
    moq = func.coalesce(Product.reorder_point, 0)
    query = Product.query.filter(Product.branch_id == branch_id)
    query = filter_product_category(query, branch_id)
    if status_filter == 'low':
        query = query.filter(Product.reorder_enabled.is_(True), stock <= moq)
    elif status_filter == 'unset':
        query = query.filter(moq <= 0)
    elif status_filter == 'disabled':
        query = query.filter(Product.reorder_enabled.is_not(True))

    product_id = request.args.get('product_id', type=int)
    q = (request.args.get('q') or '').strip()
    if product_id is not None:
        if product_id < 1:
            return jsonify(success=False, message='Invalid product'), 400
        query = query.filter(Product.id == product_id)
    elif q:
        query = query.filter(Product.id.in_(
            product_prefix_ids(q, branch_id, page_bound=False)))

    if product_id is not None:
        rows = query.order_by(Product.id).limit(1).all()
        total = len(rows)
        total_pages = 1 if rows else 0
    else:
        paging = query.order_by(Product.name.collate('NOCASE'), Product.id).paginate(
            page=page, per_page=per_page, error_out=False)
        rows = paging.items
        total = paging.total
        total_pages = paging.pages

    sold = _moq_sold_quantities([row.id for row in rows], branch_id, lookback_days)
    items = [{
        'id': row.id,
        'name': row.name,
        'sku': row.sku,
        'product_code': row.product_number,
        'product_number': row.product_number,
        'barcode': row.barcode,
        'stock': int(row.stock or 0),
        'moq': max(int(row.reorder_point or 0), 0),
        'reorder_quantity': max(int(row.reorder_quantity or 0), 0),
        'reminders_enabled': bool(row.reorder_enabled),
        'sold': sold.get(row.id, 0),
        'suggested_moq': _suggested_moq(sold.get(row.id, 0), lookback_days, cover_days),
    } for row in rows]

    return jsonify(
        success=True, items=items, page=page, per_page=per_page, total=total,
        total_pages=total_pages, branch_id=branch_id,
        summary={
            'total_products': Product.query.filter_by(branch_id=branch_id).count(),
            'low_count': Product.query.filter(
                Product.branch_id == branch_id, Product.reorder_enabled.is_(True),
                stock <= moq).count(),
            'unset_count': Product.query.filter(
                Product.branch_id == branch_id, moq <= 0).count(),
            'lookback_days': lookback_days,
            'cover_days': cover_days,
        })


@app.route('/api/settings/moq', methods=['POST'])
@manager_or_boss_required
def api_moq_update():
    """Set MOQ for selected products, the whole branch, or by smart suggestion."""
    branch_id = get_current_branch_id()
    if branch_id is None:
        return jsonify(success=False, message='No active branch selected'), 409
    data = request.get_json(silent=True) or {}
    if data.get('branch_id') is not None and str(data['branch_id']) != str(branch_id):
        return jsonify(success=False,
                       message='Active branch changed. Reload settings and try again'), 409
    scope = data.get('scope')
    if scope not in ('ids', 'all'):
        return jsonify(success=False, message='Choose products or the whole branch'), 400
    mode = data.get('mode', 'manual')
    if mode not in ('manual', 'suggestions'):
        return jsonify(success=False, message='Invalid MOQ mode'), 400

    cover_days = _moq_integer(data.get('cover_days', MOQ_COVER_DEFAULT), 1, 90)
    if cover_days is None:
        cover_days = MOQ_COVER_DEFAULT
    lookback_days = _moq_integer(data.get('lookback_days', MOQ_LOOKBACK_DEFAULT), 7, 180)
    if lookback_days is None:
        lookback_days = MOQ_LOOKBACK_DEFAULT

    moq_value = None
    if mode == 'manual':
        moq_value = _moq_integer(data.get('moq'), 0, MOQ_MAX)
        if moq_value is None:
            return jsonify(success=False,
                           message=f'Enter an MOQ between 0 and {MOQ_MAX:,}'), 400
    order_qty = None
    if data.get('reorder_quantity') not in (None, ''):
        order_qty = _moq_integer(data.get('reorder_quantity'), 0, MOQ_MAX)
        if order_qty is None:
            return jsonify(success=False,
                           message=f'Enter an order quantity between 0 and {MOQ_MAX:,}'), 400
    reminders = None
    if data.get('reminders_enabled') not in (None, ''):
        reminders = to_bool(data.get('reminders_enabled'), None)
        if reminders is None:
            return jsonify(success=False, message='Invalid reminder choice'), 400

    target = Product.query.filter(Product.branch_id == branch_id)
    if scope == 'ids':
        raw_ids = data.get('product_ids')
        if not isinstance(raw_ids, list) or not raw_ids:
            return jsonify(success=False, message='Select at least one product'), 400
        try:
            product_ids = sorted({int(value) for value in raw_ids
                                  if not isinstance(value, bool)})
        except (TypeError, ValueError):
            return jsonify(success=False, message='Invalid product selection'), 400
        if (not product_ids or len(product_ids) > MOQ_SELECTION_LIMIT
                or any(value < 1 for value in product_ids)):
            return jsonify(
                success=False,
                message=f'Select between 1 and {MOQ_SELECTION_LIMIT} products'), 400
        target = target.filter(Product.id.in_(product_ids))
    elif to_bool(data.get('only_unset'), False):
        target = target.filter(func.coalesce(Product.reorder_point, 0) <= 0)

    if mode == 'manual':
        changes = {'reorder_point': moq_value}
        if order_qty is not None:
            changes['reorder_quantity'] = order_qty
        if reminders is not None:
            changes['reorder_enabled'] = reminders
        updated = target.update(changes, synchronize_session=False)
        db.session.commit()
        db.session.expire_all()
        return jsonify(success=True, updated=updated, skipped=0, scope=scope,
                       message=f'MOQ set to {moq_value} for {updated} product(s).')

    product_ids = [row[0] for row in
                   target.with_entities(Product.id).order_by(Product.id).all()]
    if not product_ids:
        return jsonify(success=True, updated=0, skipped=0, scope=scope,
                       message='No products matched.')
    sold = _moq_sold_quantities(product_ids, branch_id, lookback_days)
    buckets = {}
    skipped = 0
    for product_id in product_ids:
        suggestion = _suggested_moq(sold.get(product_id, 0), lookback_days, cover_days)
        if suggestion is None:
            skipped += 1
            continue
        buckets.setdefault(suggestion, []).append(product_id)
    updated = 0
    for suggestion, ids in buckets.items():
        changes = {'reorder_point': suggestion}
        if order_qty is not None:
            changes['reorder_quantity'] = order_qty
        if reminders is not None:
            changes['reorder_enabled'] = reminders
        updated += Product.query.filter(
            Product.branch_id == branch_id, Product.id.in_(ids)).update(
                changes, synchronize_session=False)
    db.session.commit()
    db.session.expire_all()
    note = (f' {skipped} item(s) had no sales in the last {lookback_days} days '
            'and were left unchanged.') if skipped else ''
    return jsonify(success=True, updated=updated, skipped=skipped, scope=scope,
                   message=f'Smart MOQ applied to {updated} product(s).{note}',
                   formula={'lookback_days': lookback_days, 'cover_days': cover_days})

@app.route('/api/settings/myanmyanpay', methods=['GET', 'PUT'])
@manager_or_boss_required
def api_payment_settings():
    """Global MyanMyanPay credentials entered by a manager; applies to all branches.

    GET never returns a stored credential: only booleans, the source of each
    value, and the non-secret App ID / URLs. PUT accepts JSON only, so a
    cross-site form post cannot silently replace payment credentials.
    """
    if request.method == 'GET':
        return jsonify(success=True, **payment_settings_status())

    from myanmyanpay import PaymentConfigurationError

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(success=False, message='Send a JSON object'), 400

    if data.get('clear') is True:
        for key in (*PAYMENT_SETTING_ENV, PAYMENT_ENABLED_SETTING):
            row = AppSetting.query.filter_by(key=key).first()
            if row:
                db.session.delete(row)
        record_audit_event('settings', 'delete', 'payment_settings',
                           entity_id='myanmyanpay', entity_label='MyanMyanPay',
                           changes={'saved_credentials': 'cleared'})
        db.session.commit()
        apply_payment_settings()
        payload = payment_settings_status()
        payload.update(
            success=True,
            message='Saved payment credentials cleared; deployment environment values apply.')
        return jsonify(payload)

    enabled = data.get('enabled')
    if enabled is not None:
        if isinstance(enabled, str) and enabled.strip().lower() in ('true', 'false'):
            enabled = enabled.strip().lower() == 'true'
        elif not isinstance(enabled, bool):
            return jsonify(success=False, message='enabled must be true or false'), 400

    try:
        merged = validated_payment_environment(
            {field: data[field] for field in PAYMENT_FIELDS if field in data})
    except (PaymentConfigurationError, ValueError) as error:
        return jsonify(success=False, message=str(error)), 400

    # Compliance: MMQR may only display MMK, and the provider does no conversion.
    if enabled and get_currency_code() != 'MMK':
        return jsonify(
            success=False,
            message='Set the store currency to MMK before enabling MyanMyanPay. '
                    'Foreign currencies cannot be displayed on an MMQR checkout.'), 400

    changed = {}
    for field, env_name in PAYMENT_FIELDS.items():
        key = f'mmpay_{field}'
        value = merged[env_name]
        stored_value = encrypt_secret(value) if key in _SECRET_SETTING_KEYS else value
        row = AppSetting.query.filter_by(key=key).first()
        if row:
            row.value = stored_value
        else:
            db.session.add(AppSetting(key=key, value=stored_value))
        changed[field] = 'set'
    if enabled is not None:
        switch_value = 'true' if enabled else 'false'
        row = AppSetting.query.filter_by(key=PAYMENT_ENABLED_SETTING).first()
        if row:
            row.value = switch_value
        else:
            db.session.add(AppSetting(key=PAYMENT_ENABLED_SETTING, value=switch_value))
        changed['enabled'] = switch_value

    record_audit_event('settings', 'update', 'payment_settings',
                       entity_id='myanmyanpay', entity_label='MyanMyanPay',
                       changes=changed)
    db.session.commit()
    apply_payment_settings()
    payload = payment_settings_status()
    payload.update(success=True,
                   message='Payment settings saved for all branches.')
    return jsonify(payload)


@app.route('/api/settings/database_backup', methods=['GET'])
@manager_required
def api_settings_database_backup():
    db_file_path = resolve_database_file_path()
    if not db_file_path:
        return jsonify({'success': False, 'message': 'Database file not found'}), 404

    backup_filename = f"pos_backup_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.db"
    return send_file(
        db_file_path,
        mimetype='application/octet-stream',
        as_attachment=True,
        download_name=backup_filename,
        conditional=True
    )

@app.route('/api/settings/database_restore', methods=['POST'])
@manager_required
def api_settings_database_restore():
    """Restore database from a backup file."""
    if 'database' not in request.files:
        return jsonify({'success': False, 'message': 'No database file provided'}), 400
    
    file = request.files['database']
    if file.filename == '':
        return jsonify({'success': False, 'message': 'No file selected'}), 400
    
    # Check file extension
    if not file.filename.lower().endswith('.db'):
        return jsonify({'success': False, 'message': 'Invalid file type. Please select a .db file'}), 400
    
    # Get current database path
    db_file_path = resolve_database_file_path()
    if not db_file_path:
        return jsonify({'success': False, 'message': 'Current database file not found'}), 404
    
    try:
        # Read the uploaded file
        uploaded_data = file.read()
        
        # Validate it's a valid SQLite database by checking the header
        # SQLite databases start with "SQLite format 3\x00"
        if not uploaded_data.startswith(b'SQLite format 3\x00'):
            return jsonify({'success': False, 'message': 'Invalid database file. The file is not a valid SQLite database.'}), 400
        
        # Create a backup of the current database before replacing
        backup_path = db_file_path + '.pre_restore_backup'
        if os.path.exists(db_file_path):
            import shutil
            shutil.copy2(db_file_path, backup_path)
        
        # Close all database connections
        db.session.remove()
        db.engine.dispose()
        
        # Write the new database
        with open(db_file_path, 'wb') as f:
            f.write(uploaded_data)
        
        # Re-initialize the database connection
        db.session.configure(bind=db.engine)
        
        # Verify the restored database by trying to query it
        try:
            db.session.execute(text('SELECT 1'))
            db.session.commit()
            # Old backups lack event, carrier/profile and private proof tables.
            # Initialize only additive tables; never infer historical payments.
            for table in delivery_operations.tables():
                table.create(bind=db.engine, checkfirst=True)
        except Exception as verify_error:
            # Restore failed, revert to the backup
            db.session.remove()
            db.engine.dispose()
            if os.path.exists(backup_path):
                shutil.copy2(backup_path, db_file_path)
            return jsonify({'success': False, 'message': f'Restored database is corrupted. Rolled back to previous state. Error: {str(verify_error)}'}), 500
        
        # Clean up the pre-restore backup
        if os.path.exists(backup_path):
            os.remove(backup_path)
        
        return jsonify({
            'success': True,
            'message': 'Database restored successfully. Please refresh the page to see the changes.'
        })
        
    except Exception as e:
        app.logger.error(f"Error restoring database: {str(e)}")
        return jsonify({'success': False, 'message': f'Failed to restore database: {str(e)}'}), 500

# Branch Management API Endpoints
@app.route('/api/branches', methods=['GET', 'POST'])
def api_branches():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    
    if request.method == 'GET':
        # List all branches
        branches = Branch.query.order_by(Branch.is_default.desc(), Branch.name.asc()).all()
        return jsonify([branch.to_dict() for branch in branches])
    
    # POST - Create new branch (manager or boss only)
    if session.get('role') not in ADMIN_ROLES:
        return jsonify({'success': False, 'message': 'Manager access required'}), 403
    
    data = request.get_json() or {}
    name = (data.get('name') or '').strip()
    code = (data.get('code') or '').strip().upper()
    address = (data.get('address') or '').strip()
    phone = (data.get('phone') or '').strip()
    email = (data.get('email') or '').strip()
    is_default = data.get('is_default', False)
    
    if not name:
        return jsonify({'success': False, 'message': 'Branch name is required'}), 400
    if not code:
        return jsonify({'success': False, 'message': 'Branch code is required'}), 400
    
    # Check for duplicate code
    existing = Branch.query.filter_by(code=code).first()
    if existing:
        return jsonify({'success': False, 'message': 'Branch code already exists'}), 400
    
    try:
        # If this is set as default, unset other defaults
        if is_default:
            Branch.query.update({'is_default': False})
        
        branch = Branch(
            name=name,
            code=code,
            address=address or None,
            phone=phone or None,
            email=email or None,
            is_default=is_default,
            is_active=True
        )
        db.session.add(branch)
        db.session.commit()
        return jsonify({'success': True, 'branch': branch.to_dict()})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/api/branches/<int:branch_id>', methods=['GET', 'PUT', 'DELETE'])
def api_branch(branch_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    
    branch = db.session.get(Branch, branch_id)
    if not branch:
        return jsonify({'success': False, 'message': 'Branch not found'}), 404
    
    if request.method == 'GET':
        return jsonify(branch.to_dict())
    
    # PUT and DELETE require manager or boss access
    if session.get('role') not in ADMIN_ROLES:
        return jsonify({'success': False, 'message': 'Manager access required'}), 403
    
    if request.method == 'PUT':
        data = request.get_json() or {}
        name = (data.get('name') or '').strip()
        code = (data.get('code') or '').strip().upper()
        address = (data.get('address') or '').strip()
        phone = (data.get('phone') or '').strip()
        email = (data.get('email') or '').strip()
        is_active = data.get('is_active', branch.is_active)
        is_default = data.get('is_default', False)
        
        if name:
            branch.name = name
        if code:
            # Check for duplicate code
            existing = Branch.query.filter(Branch.code == code, Branch.id != branch_id).first()
            if existing:
                return jsonify({'success': False, 'message': 'Branch code already exists'}), 400
            branch.code = code
        branch.address = address or None
        branch.phone = phone or None
        branch.email = email or None
        branch.is_active = is_active
        
        # Handle default branch
        if is_default and not branch.is_default:
            Branch.query.update({'is_default': False})
            branch.is_default = True
        
        db.session.commit()
        return jsonify({'success': True, 'branch': branch.to_dict()})
    
    # DELETE - Deactivate branch (soft delete)
    db.session.rollback()
    accounting = getattr(db, 'accounting', None)
    try:
        if accounting is not None:
            accounting.write_lock()
        else:
            db.session.execute(text('BEGIN IMMEDIATE'))
    except OperationalError:
        db.session.rollback()
        return jsonify(success=False, message='Branch changes are busy. Reload before retrying.'), 409
    accounting_active = accounting is not None and accounting.config() is not None
    branch = db.session.get(Branch, branch_id)
    if not branch:
        db.session.rollback()
        return jsonify({'success': False, 'message': 'Branch not found'}), 404
    if branch.is_default:
        db.session.rollback()
        return jsonify({'success': False, 'message': 'Cannot delete the default branch'}), 400

    has_products = Product.query.filter_by(branch_id=branch_id).count() > 0
    has_sales = Sale.query.filter_by(branch_id=branch_id).count() > 0
    has_users = User.query.filter_by(branch_id=branch_id).count() > 0
    has_accounting_location = accounting_active and accounting.Location.query.filter_by(branch_id=branch_id).first() is not None

    if has_products or has_sales or has_users or has_accounting_location:
        branch.is_active = False
        db.session.commit()
        return jsonify({'success': True, 'message': 'Branch deactivated (has associated data)'})

    db.session.delete(branch)
    db.session.commit()
    return jsonify({'success': True, 'message': 'Branch deleted'})

@app.route('/api/branches/switch/<int:branch_id>', methods=['POST'])
def api_switch_branch(branch_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    if session.get('role') not in ADMIN_ROLES:
        return jsonify({'success': False, 'message': 'Manager access required'}), 403
    
    branch = db.session.get(Branch, branch_id)
    if not branch:
        return jsonify({'success': False, 'message': 'Branch not found'}), 404
    
    if not branch.is_active:
        return jsonify({'success': False, 'message': 'Cannot switch to inactive branch'}), 400
    
    session['branch_id'] = branch_id
    return jsonify({
        'success': True,
        'branch': branch.to_dict(),
        'message': f'Switched to {branch.name}'
    })

@app.route('/api/branches/current', methods=['GET'])
def api_current_branch():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    
    branch = get_current_branch()
    if branch:
        return jsonify(branch.to_dict())
    return jsonify({'error': 'No active branch found'}), 404

@app.route('/api/branches/<int:branch_id>/set_default', methods=['POST'])
def api_set_default_branch(branch_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    
    if session.get('role') not in ADMIN_ROLES:
        return jsonify({'success': False, 'message': 'Manager access required'}), 403
    
    branch = db.session.get(Branch, branch_id)
    if not branch:
        return jsonify({'success': False, 'message': 'Branch not found'}), 404
    
    if not branch.is_active:
        return jsonify({'success': False, 'message': 'Cannot set inactive branch as default'}), 400
    
    # Unset all defaults
    Branch.query.update({'is_default': False})
    branch.is_default = True
    db.session.commit()
    
    return jsonify({'success': True, 'branch': branch.to_dict()})

@app.route('/api/inventory/alerts', methods=['GET'])
@manager_required
def api_inventory_alerts():
    return jsonify(build_inventory_alert_payload(get_current_branch_id()))

@app.route('/api/inventory/reminders', methods=['GET'])
@manager_or_boss_required
def api_inventory_reminders():
    """Live MOQ reminder list; the same rows feed the daily email."""
    branch_id = get_current_branch_id()
    if branch_id is None:
        return jsonify({'error': 'No active branch selected'}), 409
    return jsonify(inventory_reminders.payload(branch_id))

@app.route('/api/inventory/suggested_purchase_order', methods=['POST'])
@manager_required
def api_inventory_suggested_purchase_order():
    data = request.get_json() or {}
    branch_id = get_current_branch_id()
    supplier_id = data.get('supplier_id')
    if not supplier_id:
        return jsonify({'success': False, 'message': 'Supplier is required'}), 400

    supplier = db.session.get(Supplier, supplier_id)
    if not supplier:
        return jsonify({'success': False, 'message': 'Supplier not found'}), 404

    payload = build_inventory_alert_payload(branch_id)
    suggested_items = payload.get('suggested_purchase_order', {}).get('items', [])
    if not suggested_items:
        return jsonify({'success': False, 'message': 'No low-stock items to generate purchase order'}), 400

    try:
        po = PurchaseOrder(
            po_number=generate_po_number(),
            supplier_id=supplier.id,
            status='draft',
            notes=(data.get('notes') or '').strip() or 'System generated from inventory alerts',
            created_by=session.get('user_id'),
            branch_id=branch_id
        )
        db.session.add(po)
        db.session.flush()

        total_amount = 0.0
        for item in suggested_items:
            product = Product.query.filter_by(id=item['product_id'], branch_id=branch_id).first()
            if not product:
                continue
            ordered_qty = max(int(item.get('suggested_qty') or 0), 1)
            unit_cost = float(round_money(product.cost or 0))
            db.session.add(PurchaseOrderItem(
                purchase_order_id=po.id,
                product_id=product.id,
                ordered_qty=ordered_qty,
                received_qty=0,
                unit_cost=unit_cost
            ))
            total_amount += ordered_qty * unit_cost

        po.total_amount = total_amount
        db.session.commit()
        return jsonify({
            'success': True,
            'message': 'Suggested purchase order created',
            'purchase_order_id': po.id,
            'po_number': po.po_number,
            'items_count': len(suggested_items)
        }), 201
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error creating suggested purchase order: {str(e)}")
        return jsonify({'success': False, 'message': 'Failed to create suggested purchase order'}), 500

@app.route('/uploads/products/<path:filename>')
def product_image(filename):
    return send_from_directory(app.config['UPLOAD_FOLDER'], filename)

@app.route('/uploads/receipts/<path:filename>')
@login_required
def receipt_logo(filename):
    response = make_response(send_from_directory(app.config['RECEIPT_LOGO_FOLDER'], filename))
    response.headers['Cache-Control'] = 'private, max-age=86400'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

@app.route('/uploads/mmqr/<path:filename>')
@login_required
def mmqr_image(filename):
    response = make_response(send_from_directory(app.config['MMQR_FOLDER'], filename))
    response.headers['Cache-Control'] = 'private, max-age=86400'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

def _handle_branch_receipt_logo_upload(branch_id):
    if request.method == 'DELETE':
        _upsert_app_settings({
            branch_setting_key(branch_id, 'receipt_logo_filename'): '',
            branch_setting_key(branch_id, 'receipt_updated_at'): datetime.utcnow().isoformat() + 'Z',
        })
        db.session.commit()
        return jsonify({'success': True, 'branch_id': branch_id, 'message': 'Receipt logo removed', 'logo_filename': '', 'logo_url': None})

    logo = request.files.get('logo')
    if not logo or not logo.filename:
        return jsonify({'success': False, 'message': 'Select a logo image'}), 400
    if request.content_length and request.content_length > 600 * 1024:
        return jsonify({'success': False, 'message': 'Receipt logo must be 512 KB or smaller'}), 413
    header = logo.stream.read(16)
    logo.stream.seek(0)
    extension = detect_receipt_logo_extension(header)
    if extension not in {'png', 'jpg', 'webp'}:
        return jsonify({'success': False, 'message': 'Use a valid PNG, JPG, or WebP logo'}), 400

    filename = f"{uuid.uuid4().hex}.{extension}"
    destination = os.path.join(app.config['RECEIPT_LOGO_FOLDER'], filename)
    logo.save(destination)
    if os.path.getsize(destination) > 512 * 1024:
        os.remove(destination)
        return jsonify({'success': False, 'message': 'Receipt logo must be 512 KB or smaller'}), 413
    _upsert_app_settings({
        branch_setting_key(branch_id, 'receipt_logo_filename'): filename,
        branch_setting_key(branch_id, 'receipt_updated_at'): datetime.utcnow().isoformat() + 'Z',
    })
    db.session.commit()
    return jsonify({
        'success': True,
        'branch_id': branch_id,
        'message': 'Receipt logo updated',
        'logo_filename': filename,
        'logo_url': receipt_logo_url(filename)
    })


@app.route('/api/settings/receipt-logo', methods=['POST', 'DELETE'])
@manager_required
def api_receipt_logo():
    branch_id = get_current_branch_id()
    expected_branch = request.values.get('branch_id')
    if not branch_id or (expected_branch and str(expected_branch) != str(branch_id)):
        return jsonify({'success': False, 'message': 'Active branch changed. Reload settings and try again'}), 409
    return _handle_branch_receipt_logo_upload(branch_id)


@app.route('/api/settings/receipt-profiles', methods=['GET'])
@login_required
def api_receipt_profiles():
    """Return receipt profiles for all branches (managers/bosses) or current branch (staff)."""
    active_branch_id = get_current_branch_id()
    if session.get('role') in ADMIN_ROLES:
        branches = Branch.query.order_by(Branch.is_default.desc(), Branch.name.asc(), Branch.id.asc()).all()
    else:
        branch = db.session.get(Branch, active_branch_id) if active_branch_id else None
        branches = [branch] if branch else []

    settings_map = _receipt_settings_lookup([b.id for b in branches])
    profiles = [get_branch_receipt_profile(b, settings_map=settings_map) for b in branches]
    return jsonify({
        'success': True,
        'active_branch_id': active_branch_id,
        'profiles': profiles,
    })


@app.route('/api/settings/receipt-profiles/<int:branch_id>', methods=['GET', 'PUT'])
@login_required
def api_branch_receipt_profile(branch_id):
    """Get or update receipt settings for a specific branch without switching active branch."""
    branch = db.session.get(Branch, branch_id)
    if not branch:
        return jsonify({'success': False, 'message': 'Branch not found'}), 404

    if request.method == 'GET':
        if session.get('role') not in ADMIN_ROLES and branch_id != get_current_branch_id():
            return jsonify({'success': False, 'message': 'Manager access required'}), 403
        return jsonify({'success': True, 'profile': get_branch_receipt_profile(branch)})

    if session.get('role') not in ADMIN_ROLES:
        return jsonify({'success': False, 'message': 'Manager access required'}), 403

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': 'Invalid JSON payload'}), 400

    customization = data.get('receipt_customization')
    if customization is None and any(k in data for k in ('brand_name', 'email', 'phone', 'address', 'footer_message', 'tagline', 'tax_id', 'website', 'show_branch_name')):
        customization = data
    paper_size = data.get('paper_size') if 'paper_size' in data else data.get('receipt_paper_size')

    try:
        updates = _build_receipt_setting_updates(branch_id, customization, paper_size=paper_size)
    except ValueError as error:
        return jsonify({'success': False, 'message': str(error)}), 400

    copy_logo_filename = data.get('copy_logo_from_filename')
    if copy_logo_filename is not None:
        cleaned_logo = str(copy_logo_filename or '').strip()
        if cleaned_logo == '':
            updates[branch_setting_key(branch_id, 'receipt_logo_filename')] = ''
            updates[branch_setting_key(branch_id, 'receipt_updated_at')] = datetime.utcnow().isoformat() + 'Z'
        elif re.fullmatch(r'[a-f0-9]+\.(png|jpg|webp)', cleaned_logo) and os.path.isfile(
            os.path.join(app.config['RECEIPT_LOGO_FOLDER'], cleaned_logo)
        ):
            updates[branch_setting_key(branch_id, 'receipt_logo_filename')] = cleaned_logo
            updates[branch_setting_key(branch_id, 'receipt_updated_at')] = datetime.utcnow().isoformat() + 'Z'
        else:
            return jsonify({'success': False, 'message': 'Invalid receipt logo reference'}), 400

    if not updates:
        return jsonify({'success': False, 'message': 'No receipt settings provided'}), 400

    _upsert_app_settings(updates)
    db.session.commit()
    return jsonify({
        'success': True,
        'message': f'Receipt settings saved for {branch.name}',
        'branch_id': branch.id,
        'profile': get_branch_receipt_profile(branch),
    })


@app.route('/api/settings/receipt-profiles/<int:branch_id>/logo', methods=['POST', 'DELETE'])
@manager_required
def api_branch_receipt_profile_logo(branch_id):
    branch = db.session.get(Branch, branch_id)
    if not branch:
        return jsonify({'success': False, 'message': 'Branch not found'}), 404
    resp = _handle_branch_receipt_logo_upload(branch_id)
    if isinstance(resp, tuple):
        return resp
    payload = resp.get_json()
    if payload and payload.get('success'):
        payload['profile'] = get_branch_receipt_profile(branch)
        return jsonify(payload)
    return resp


@app.route('/api/settings/receipt-profiles/bulk-apply', methods=['POST'])
@manager_required
def api_bulk_apply_receipt_profiles():
    """Copy selected receipt fields from one branch to many branches at once."""
    data = request.get_json(silent=True) or {}
    source_branch_id = data.get('source_branch_id')
    try:
        source_branch_id = int(source_branch_id)
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': 'Select a source branch'}), 400

    source_branch = db.session.get(Branch, source_branch_id)
    if not source_branch:
        return jsonify({'success': False, 'message': 'Source branch not found'}), 404

    requested_fields = data.get('fields')
    if not isinstance(requested_fields, list) or not requested_fields:
        return jsonify({'success': False, 'message': 'Select at least one field to copy'}), 400
    fields = [str(f).strip() for f in requested_fields if str(f).strip() in RECEIPT_BULK_COPY_FIELD_MAP]
    if not fields:
        return jsonify({'success': False, 'message': 'No valid receipt fields selected'}), 400

    raw_targets = data.get('target_branch_ids')
    if raw_targets == 'all':
        target_branches = Branch.query.filter(
            Branch.id != source_branch_id,
            Branch.is_active.is_(True),
        ).order_by(Branch.is_default.desc(), Branch.name.asc(), Branch.id.asc()).all()
    elif isinstance(raw_targets, list) and raw_targets:
        clean_ids = []
        for raw_id in raw_targets:
            try:
                bid = int(raw_id)
            except (TypeError, ValueError):
                continue
            if bid != source_branch_id and bid not in clean_ids:
                clean_ids.append(bid)
        if not clean_ids:
            return jsonify({'success': False, 'message': 'Select at least one other target branch'}), 400
        target_branches = Branch.query.filter(Branch.id.in_(clean_ids)).all()
    else:
        return jsonify({'success': False, 'message': 'Select target branches to update'}), 400

    if not target_branches:
        return jsonify({'success': False, 'message': 'No matching target branches found'}), 400

    all_ids = [source_branch_id] + [b.id for b in target_branches]
    settings_map = _receipt_settings_lookup(all_ids)

    source_values = {}
    for field in fields:
        setting_key, default_val = RECEIPT_BULK_COPY_FIELD_MAP[field]
        source_values[setting_key] = _resolve_setting_from_map(settings_map, source_branch_id, setting_key, default_val)

    now_iso = datetime.utcnow().isoformat() + 'Z'
    updates = {}
    for target in target_branches:
        for setting_key, val in source_values.items():
            updates[branch_setting_key(target.id, setting_key)] = val
        updates[branch_setting_key(target.id, 'receipt_updated_at')] = now_iso

    _upsert_app_settings(updates)
    db.session.commit()

    all_branches = Branch.query.order_by(Branch.is_default.desc(), Branch.name.asc(), Branch.id.asc()).all()
    refreshed_map = _receipt_settings_lookup([b.id for b in all_branches])
    return jsonify({
        'success': True,
        'message': f'Applied {len(fields)} receipt setting(s) from {source_branch.name} to {len(target_branches)} branch(es)',
        'updated_count': len(target_branches),
        'updated_branch_ids': [b.id for b in target_branches],
        'profiles': [get_branch_receipt_profile(b, settings_map=refreshed_map) for b in all_branches],
    })

@app.route('/uploads/po-logos/<path:filename>')
@login_required
def po_template_logo(filename):
    """Private client logo used by the purchase-order letterhead."""
    response = make_response(send_from_directory(app.config['PO_LOGO_FOLDER'], filename))
    response.headers['Cache-Control'] = 'private, max-age=86400'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

@app.route('/api/settings/po-template', methods=['PUT'])
@manager_required
def api_po_template():
    """Save the active branch's purchase-order letterhead layout."""
    branch_id = get_current_branch_id()
    branch = db.session.get(Branch, branch_id) if branch_id else None
    data = request.get_json(silent=True) or {}
    if not branch or (data.get('branch_id') is not None and str(data['branch_id']) != str(branch_id)):
        return jsonify({'success': False, 'message': 'Active branch changed. Reload settings and try again'}), 409

    payload = data.get('template')
    if not isinstance(payload, dict):
        return jsonify({'success': False, 'message': 'A purchase order template layout is required'}), 400
    elements = payload.get('elements')
    if isinstance(elements, list) and len(elements) > PO_MAX_ELEMENTS:
        return jsonify({
            'success': False,
            'message': f'A purchase order template may hold at most {PO_MAX_ELEMENTS} blocks'
        }), 400

    template = normalize_po_template(payload)
    set_branch_setting(PO_TEMPLATE_SETTING, json.dumps(template, ensure_ascii=False, sort_keys=True), branch_id)
    return jsonify({
        'success': True,
        'message': 'Purchase order template saved',
        'branch_id': branch_id,
        'po_template': get_po_template_settings(branch),
    })

@app.route('/api/settings/po-template-logo', methods=['POST', 'DELETE'])
@manager_required
def api_po_template_logo():
    """Upload or clear the client logo printed on purchase orders."""
    branch_id = get_current_branch_id()
    expected_branch = request.values.get('branch_id')
    if not branch_id or (expected_branch and str(expected_branch) != str(branch_id)):
        return jsonify({'success': False, 'message': 'Active branch changed. Reload settings and try again'}), 409

    if request.method == 'DELETE':
        previous = get_branch_setting(PO_TEMPLATE_LOGO_SETTING, '', branch_id)
        set_branch_setting(PO_TEMPLATE_LOGO_SETTING, '', branch_id)
        delete_po_template_logo(previous)
        return jsonify({'success': True, 'branch_id': branch_id,
                        'message': 'Purchase order logo removed', 'logo_url': None})

    logo = request.files.get('logo')
    if not logo or not logo.filename:
        return jsonify({'success': False, 'message': 'Select a logo image'}), 400
    if request.content_length and request.content_length > 1024 * 1024:
        return jsonify({'success': False, 'message': 'Purchase order logo must be 1 MB or smaller'}), 413
    header = logo.stream.read(16)
    logo.stream.seek(0)
    extension = detect_receipt_logo_extension(header)
    if extension not in {'png', 'jpg'}:
        return jsonify({'success': False, 'message': 'Use a valid PNG or JPG logo'}), 400

    filename = f"{uuid.uuid4().hex}.{extension}"
    destination = os.path.join(app.config['PO_LOGO_FOLDER'], filename)
    logo.save(destination)
    if os.path.getsize(destination) > 1024 * 1024:
        os.remove(destination)
        return jsonify({'success': False, 'message': 'Purchase order logo must be 1 MB or smaller'}), 413
    if not is_embeddable_pdf_image(destination):
        os.remove(destination)
        return jsonify({'success': False, 'message': 'The uploaded logo is not a readable PNG or JPG image'}), 400

    previous = get_branch_setting(PO_TEMPLATE_LOGO_SETTING, '', branch_id)
    set_branch_setting(PO_TEMPLATE_LOGO_SETTING, filename, branch_id)
    delete_po_template_logo(previous)
    return jsonify({
        'success': True,
        'branch_id': branch_id,
        'message': 'Purchase order logo updated',
        'logo_filename': filename,
        'logo_url': po_template_logo_url(filename),
    })

@app.route('/api/settings/mmqr', methods=['POST', 'DELETE'])
@manager_required
def api_mmqr():
    branch_id = get_current_branch_id()
    expected_branch = request.values.get('branch_id')
    if not branch_id or (expected_branch and str(expected_branch) != str(branch_id)):
        return jsonify({'success': False, 'message': 'Active branch changed. Reload settings and try again'}), 409

    def _collect_previous_mmqr_filenames():
        names = set()
        current = get_mmqr_filename(branch_id)
        if current:
            names.add(current)
        for row in AppSetting.query.filter(AppSetting.key.like('branch_%_mmqr_filename')).all():
            if row.value:
                names.add(row.value)
        return names

    if request.method == 'DELETE':
        previous_files = _collect_previous_mmqr_filenames()
        set_setting('mmqr_filename', '', commit=False)
        AppSetting.query.filter(
            AppSetting.key.like('branch_%_mmqr_filename')
        ).delete(synchronize_session=False)
        db.session.commit()
        for old_file in previous_files:
            delete_mmqr_file(old_file)
        return jsonify({'success': True, 'branch_id': branch_id, 'message': 'MMQR removed', 'mmqr_url': None})

    image = request.files.get('mmqr')
    if not image or not image.filename:
        return jsonify({'success': False, 'message': 'Select an MMQR image'}), 400
    if request.content_length and request.content_length > 2 * 1024 * 1024:
        return jsonify({'success': False, 'message': 'MMQR image must be 2 MB or smaller'}), 413

    header = image.stream.read(16)
    image.stream.seek(0)
    extension = detect_receipt_logo_extension(header)
    if extension not in {'png', 'jpg'}:
        return jsonify({'success': False, 'message': 'Use a valid PNG or JPG MMQR image'}), 400

    filename = f"{uuid.uuid4().hex}.{extension}"
    destination = os.path.join(app.config['MMQR_FOLDER'], filename)
    image.save(destination)
    if os.path.getsize(destination) > 2 * 1024 * 1024:
        os.remove(destination)
        return jsonify({'success': False, 'message': 'MMQR image must be 2 MB or smaller'}), 413
    if not is_valid_mmqr_image(destination, extension):
        os.remove(destination)
        return jsonify({'success': False, 'message': 'The uploaded MMQR image is invalid or incomplete'}), 400

    previous_files = _collect_previous_mmqr_filenames()
    set_setting('mmqr_filename', filename, commit=False)
    AppSetting.query.filter(
        AppSetting.key.like('branch_%_mmqr_filename')
    ).delete(synchronize_session=False)
    db.session.commit()
    for old_file in previous_files:
        if old_file != filename:
            delete_mmqr_file(old_file)
    return jsonify({
        'success': True,
        'branch_id': branch_id,
        'message': 'MMQR updated',
        'mmqr_filename': filename,
        'mmqr_url': mmqr_url(filename)
    })

@app.route('/public/<path:filename>')
def public_file(filename):
    return send_from_directory(os.path.join(app.root_path, 'public'), filename)


@app.route('/sw.js')
def service_worker_js():
    """Serve the offline Service Worker at root scope so it can control '/'.

    A Service Worker only runs in secure contexts (HTTPS or localhost); on a
    plain-HTTP LAN the browser ignores it and the localStorage data caches in
    dashboard.html still provide offline POS data. The 'no-cache' header forces
    the browser to re-check the worker script on each visit after a deploy.
    """
    response = make_response(send_from_directory(os.path.join(app.root_path, 'public'), 'sw.js'))
    response.headers['Content-Type'] = 'application/javascript'
    response.headers['Service-Worker-Allowed'] = '/'
    response.headers['Cache-Control'] = 'no-cache'
    return response

# Category API Endpoints
def category_name_conflicts(name, branch_id, exclude_id=None):
    """Same-name categories in one branch, ignoring the edited shelf itself."""
    query = Category.query.filter(
        db.func.lower(Category.name) == name.lower(),
        Category.branch_id == branch_id,
    )
    if exclude_id is not None:
        query = query.filter(Category.id != exclude_id)
    return query.options(joinedload(Category.parent)).order_by(Category.id).all()


def category_conflict_row(category):
    """Describe an already-saved category so the UI can name its shelf path."""
    chain = category_chain(category)
    return {
        'id': category.id,
        'name': category.name,
        'parent_id': category.parent_id,
        'parent_name': category.parent.name if category.parent else None,
        'path': ' / '.join(node.name for node in chain) if chain else category.name,
    }


def confirm_duplicate_requested(data):
    """Read the ``confirm_duplicate`` flag sent after the duplicate prompt."""
    value = data.get('confirm_duplicate', False) if isinstance(data, dict) else False
    return value is True or str(value).strip().lower() in ('1', 'true', 'yes', 'on')


def duplicate_category_response(name, branch_id, parent_id, confirm_duplicate, exclude_id=None):
    """Refuse exact duplicates and ask before reusing a name from another shelf.

    Top-level categories stay unique per branch. A subcategory may share its
    name with a subcategory that lives under a different parent -- ``256GB``
    for two phone brands -- but only after the caller re-sends the request with
    ``confirm_duplicate``. Returns ``None`` when the name is safe to save.
    """
    conflicts = category_name_conflicts(name, branch_id, exclude_id)
    if not conflicts:
        return None

    same_parent = [row for row in conflicts if row.parent_id == parent_id]
    if parent_id is None or same_parent:
        clash = (same_parent or conflicts)[0]
        parent_name = clash.parent.name if clash.parent else None
        where = f' under "{parent_name}"' if parent_name else ''
        return jsonify({
            'success': False,
            'duplicate': False,
            'message': f'Category "{name}" already exists{where} in this branch',
            'conflicts': [category_conflict_row(row) for row in (same_parent or conflicts)],
        }), 400

    rows = [category_conflict_row(row) for row in conflicts]
    if confirm_duplicate:
        return None

    shelf_labels = []
    for row in conflicts:
        if row.parent is None:
            shelf_labels.append('(top level)')
            continue
        parent_chain = category_chain(row.parent)
        shelf_labels.append(f'({" / ".join(node.name for node in parent_chain)})')
    paths = ', '.join(shelf_labels[:3])
    more = f' and {len(shelf_labels) - 3} more' if len(shelf_labels) > 3 else ''
    return jsonify({
        'success': False,
        'duplicate': True,
        'message': (f'Subcategory "{name}" already exists under {paths}{more}. '
                    'Are you willing to save it?'),
        'conflicts': rows,
    }), 409


def validate_category_parent(parent_id, branch_id, category=None):
    """Resolve the requested parent, rejecting cross-branch links and cycles.

    Categories may nest as deep as a shop needs (Electronics → iOS → iPhones →
    iPhone 17 Pro Max), so the only structural rule is that a category can
    never be moved underneath itself or one of its own descendants.
    """
    if parent_id in (None, ''):
        return None, None
    try:
        parent_id = int(parent_id)
    except (TypeError, ValueError):
        return None, 'Invalid parent category'
    parent = Category.query.filter_by(id=parent_id, branch_id=branch_id).first()
    if not parent:
        return None, 'Parent category not found in this branch'
    if category is not None:
        if parent.id == category.id:
            return None, 'A category cannot be its own parent'
        # Walk up from the requested parent: if this category appears anywhere
        # in that chain, the move would create a loop.
        node = parent
        seen = set()
        while node is not None and node.id not in seen:
            if node.id == category.id:
                return None, 'A category cannot be moved under its own subcategory'
            seen.add(node.id)
            node = node.parent
    return parent, None


@app.route('/api/categories', methods=['GET', 'POST'])
def api_categories():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    branch_id = get_current_branch_id()

    if request.method == 'GET':
        # Allow managers/admins to read another active branch's categories (e.g. PO branch filter)
        if session.get('role') in ADMIN_ROLES:
            raw_branch_id = (request.args.get('branch_id') or '').strip()
            if raw_branch_id and raw_branch_id.lower() not in ('all', 'current'):
                requested_branch_id = bounded_integer('branch_id', 1, 2147483647)
                if not Branch.query.filter_by(id=requested_branch_id, is_active=True).first():
                    raise InventoryQueryError('Branch filter is stale or inactive')
                branch_id = requested_branch_id
        # Get all categories with optional filtering
        active_only = request.args.get('active_only', 'false').lower() == 'true'
        query = Category.query.filter_by(branch_id=branch_id)
        if active_only:
            query = query.filter_by(is_active=True)
        categories = (query.options(joinedload(Category.parent))
                      .order_by(Category.sort_order, Category.name).all())
        # Parents first so the table and POS buttons read as a tree, while the
        # counts below stay direct counts (totals never double-count children).
        categories = order_categories_by_tree(categories)
        rows = [c.to_dict(include_counts=False) for c in categories]
        # Enrich path/depth from the rows already in memory (no per-row queries).
        paths = category_paths(categories)
        for row in rows:
            path, depth = paths.get(row['id'], (row['name'], 0))
            row['path'], row['depth'] = path, depth
            row['parent_path'] = path.rsplit(' / ', 1)[0] if depth > 0 and ' / ' in path else None
            row['top_level_category'] = _top_level_from_path(path) or row['name']
        if request.args.get('counts', 'true').lower() != 'false':
            category_ids = [c.id for c in categories]
            product_counts = dict(db.session.query(Product.category_id, func.count(Product.id))
                .filter(Product.category_id.in_(category_ids)).group_by(Product.category_id).all())
            supplier_counts = dict(db.session.query(Supplier.category_id, func.count(Supplier.id))
                .filter(Supplier.category_id.in_(category_ids)).group_by(Supplier.category_id).all())
            for row in rows:
                row['product_count'] = product_counts.get(row['id'], 0)
                row['supplier_count'] = supplier_counts.get(row['id'], 0)
        if session.get('role') not in ADMIN_ROLES:
            for row in rows:
                row.pop('supplier_count', None)
        return jsonify(rows)

    elif request.method == 'POST':
        if session.get('role') not in ADMIN_ROLES:
            return jsonify({'success': False, 'message': 'Manager access required'}), 403
        # Create new category
        data = request.get_json() or {}
        name = (data.get('name') or '').strip()
        
        if not name:
            return jsonify({'success': False, 'message': 'Category name is required'}), 400

        parent, error = validate_category_parent(data.get('parent_id'), branch_id)
        if error:
            return jsonify({'success': False, 'message': error}), 400

        # Top-level names stay unique in the branch. A subcategory may reuse a
        # leaf name from another brand's shelf after the manager confirms.
        duplicate_response = duplicate_category_response(
            name, branch_id, parent.id if parent else None,
            confirm_duplicate=confirm_duplicate_requested(data))
        if duplicate_response is not None:
            return duplicate_response

        category = Category(
            name=name,
            description=(data.get('description') or '').strip(),
            color=data.get('color', '#6c757d'),
            is_active=data.get('is_active', True),
            sort_order=data.get('sort_order', 0),
            parent_id=parent.id if parent else None,
            branch_id=branch_id
        )
        db.session.add(category)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return jsonify({'success': False, 'message': f'Category "{name}" already exists under this parent'}), 400
        return jsonify({'success': True, 'message': 'Category created', 'category': category.to_dict()}), 201

@app.route('/api/categories/<int:category_id>', methods=['GET', 'PUT', 'DELETE'])
def api_single_category(category_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    branch_id = get_current_branch_id()
    category = Category.query.filter_by(id=category_id, branch_id=branch_id).first()
    if not category:
        return jsonify({'success': False, 'message': 'Category not found'}), 404

    if request.method == 'GET':
        data = category.to_dict()
        if session.get('role') not in ADMIN_ROLES:
            data.pop('supplier_count', None)
        return jsonify(data)

    if session.get('role') not in ADMIN_ROLES:
        return jsonify({'success': False, 'message': 'Manager access required'}), 403

    if request.method == 'PUT':
        data = request.get_json() or {}
        name = (data.get('name') or '').strip()
        
        if not name:
            return jsonify({'success': False, 'message': 'Category name is required'}), 400
        
        # Check for duplicate names, asking first when another shelf already
        # uses this leaf name (excluding the current category).
        parent, error = validate_category_parent(data.get('parent_id', category.parent_id), branch_id, category)
        if error:
            return jsonify({'success': False, 'message': error}), 400

        duplicate_response = duplicate_category_response(
            name, branch_id, parent.id if parent else None,
            confirm_duplicate=confirm_duplicate_requested(data),
            exclude_id=category_id)
        if duplicate_response is not None:
            return duplicate_response

        old_name = category.name
        category.name = name
        category.parent_id = parent.id if parent else None
        category.description = (data.get('description') or '').strip()
        category.color = data.get('color', category.color)
        category.is_active = data.get('is_active', category.is_active)
        category.sort_order = data.get('sort_order', category.sort_order)
        
        # Update legacy category field in products and suppliers
        if old_name and old_name != name:
            Product.query.filter_by(category_id=category_id, branch_id=branch_id).update({'category': name})
            Supplier.query.filter_by(category_id=category_id).update({'category': name})
        
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return jsonify({'success': False, 'message': f'Category "{name}" already exists under this parent'}), 400
        return jsonify({'success': True, 'message': 'Category updated', 'category': category.to_dict()})

    elif request.method == 'DELETE':
        # Check if category is in use
        descendants = category_descendant_ids(category_id, branch_id)
        if descendants:
            return jsonify({
                'success': False,
                'message': (f'Cannot delete this category: {len(descendants)} subcategor'
                            f'{"y" if len(descendants) == 1 else "ies"} still sit under it. '
                            'Delete or move them first.'),
                'subcategory_count': len(descendants),
            }), 400
        product_count = Product.query.filter_by(category_id=category_id).count()
        supplier_count = Supplier.query.filter_by(category_id=category_id).count()
        
        if product_count > 0 or supplier_count > 0:
            return jsonify({
                'success': False, 
                'message': f'Cannot delete category. It is used by {product_count} product(s) and {supplier_count} supplier(s).',
                'product_count': product_count,
                'supplier_count': supplier_count
            }), 400
        
        db.session.delete(category)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Category deleted'})

@app.route('/api/categories/bulk-update', methods=['POST'])
def api_categories_bulk_update():
    """Bulk update category assignments for products or suppliers"""
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    if session.get('role') not in ADMIN_ROLES:
        return jsonify({'success': False, 'message': 'Manager access required'}), 403
    
    data = request.get_json() or {}
    action = data.get('action')
    item_type = data.get('item_type')  # 'product' or 'supplier'
    item_ids = data.get('item_ids', [])
    category_id = data.get('category_id')
    branch_id = get_current_branch_id()
    
    if not item_ids:
        return jsonify({'success': False, 'message': 'No items selected'}), 400
    
    if category_id:
        try:
            category_id = int(category_id)
        except (TypeError, ValueError):
            return jsonify({'success': False, 'message': 'Invalid category ID'}), 400
        category = Category.query.filter_by(id=category_id, branch_id=branch_id).first()
        if not category:
            return jsonify({'success': False, 'message': 'Category not found in this branch'}), 404

    if item_type == 'product':
        if category_id:
            Product.query.filter(Product.id.in_(item_ids), Product.branch_id == branch_id).update(
                {'category_id': category_id, 'category': category.name},
                synchronize_session=False
            )
        else:
            Product.query.filter(Product.id.in_(item_ids), Product.branch_id == branch_id).update(
                {'category_id': None, 'category': None},
                synchronize_session=False
            )
    elif item_type == 'supplier':
        if category_id:
            Supplier.query.filter(Supplier.id.in_(item_ids)).update(
                {'category_id': category_id, 'category': category.name},
                synchronize_session=False
            )
        else:
            Supplier.query.filter(Supplier.id.in_(item_ids)).update(
                {'category_id': None, 'category': None},
                synchronize_session=False
            )
    else:
        return jsonify({'success': False, 'message': 'Invalid item type'}), 400
    
    db.session.commit()
    return jsonify({'success': True, 'message': f'Updated {len(item_ids)} item(s)'})


def category_for_branch(category_id, branch_id):
    """Resolve a category ID only within the branch owning the item."""
    try:
        return Category.query.filter_by(id=int(category_id), branch_id=branch_id).first()
    except (TypeError, ValueError):
        return None

# Unit API Endpoints
@app.route('/api/units', methods=['GET', 'POST'])
def api_units():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    if request.method == 'GET':
        active_only = to_bool(request.args.get('active_only'), False)
        query = Unit.query
        if active_only:
            query = query.filter_by(is_active=True)
        units = query.order_by(Unit.unit_type, Unit.sort_order, Unit.id).all()
        product_counts = dict(
            db.session.query(Product.unit_id, func.count(Product.id))
            .filter(Product.unit_id.isnot(None))
            .group_by(Product.unit_id)
            .all()
        )
        items = []
        for unit in units:
            item = unit.to_dict()
            item['product_count'] = product_counts.get(unit.id, 0)
            items.append(item)
        return jsonify({'items': items, 'unit_types': sorted(UNIT_TYPES)})

    # Creating units is a manager/boss action, like every other settings change.
    if session.get('role') not in ADMIN_ROLES:
        return jsonify({'success': False, 'message': 'Manager access required'}), 403

    data = request.get_json() or {}
    values, error = validate_unit_payload(data)
    if error:
        return jsonify({'success': False, 'message': error}), 400
    unit = Unit(**values)
    db.session.add(unit)
    db.session.commit()
    return jsonify({'success': True, 'message': 'Unit added', 'unit': unit.to_dict()}), 201

@app.route('/api/units/<int:unit_id>', methods=['PUT', 'DELETE'])
def api_single_unit(unit_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    if session.get('role') not in ADMIN_ROLES:
        return jsonify({'success': False, 'message': 'Manager access required'}), 403

    unit = db.session.get(Unit, unit_id)
    if not unit:
        return jsonify({'success': False, 'message': 'Unit not found'}), 404

    if request.method == 'PUT':
        data = request.get_json() or {}
        if not data:
            return jsonify({'success': False, 'message': 'No data provided'}), 400
        merged = {
            'name': data.get('name', unit.name),
            'symbol': data.get('symbol', unit.symbol),
            'unit_type': data.get('unit_type', unit.unit_type),
            'base_unit_id': data.get('base_unit_id', unit.base_unit_id),
            'factor_to_base': data.get('factor_to_base', unit.factor_to_base),
            'sort_order': data.get('sort_order', unit.sort_order),
            'is_active': data.get('is_active', unit.is_active),
        }
        values, error = validate_unit_payload(merged, existing=unit)
        if error:
            return jsonify({'success': False, 'message': error}), 400
        if values['unit_type'] != unit.unit_type and unit.child_units:
            return jsonify({
                'success': False,
                'message': (
                    f'Cannot change the type of {unit.symbol}: other units '
                    'convert from it. Reassign their base unit first.'
                )
            }), 400
        for key, value in values.items():
            setattr(unit, key, value)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Unit updated', 'unit': unit.to_dict()})

    # DELETE: a unit that products count in, or that other units convert
    # from, is never removed silently - the references would become nonsense.
    product_count = Product.query.filter_by(unit_id=unit.id).count()
    if product_count:
        return jsonify({
            'success': False,
            'message': (
                f'Cannot delete "{unit.name}": {product_count} product(s) still '
                'use it. Change their unit first, or deactivate the unit instead.'
            )
        }), 409
    child_units = [child for child in unit.child_units]
    if child_units:
        symbols = ', '.join(sorted(child.symbol for child in child_units))
        return jsonify({
            'success': False,
            'message': (
                f'Cannot delete "{unit.name}": {symbols} convert from it. '
                'Reassign their base unit first.'
            )
        }), 409
    db.session.delete(unit)
    db.session.commit()
    return jsonify({'success': True, 'message': 'Unit deleted'})

@app.route('/api/units/convert', methods=['GET'])
def api_units_convert():
    """Convert a quantity between two related units (same type group)."""
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    try:
        from_unit = db.session.get(Unit, int(request.args.get('from_id')))
        to_unit = db.session.get(Unit, int(request.args.get('to_id')))
        quantity = safe_to_decimal(request.args.get('quantity', '1'), default=None)
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': 'Invalid conversion request'}), 400
    if from_unit is None or to_unit is None or quantity is None or quantity < 0:
        return jsonify({'success': False, 'message': 'Invalid conversion request'}), 400
    if quantity > Decimal('1000000000000'):
        return jsonify({'success': False, 'message': 'Quantity is too large to convert'}), 400
    converted = convert_unit_quantity(from_unit, to_unit, quantity)
    if converted is None:
        return jsonify({
            'success': False,
            'message': f'{from_unit.symbol} and {to_unit.symbol} are not related units'
        }), 400
    return jsonify({
        'success': True,
        'from_symbol': from_unit.symbol,
        'to_symbol': to_unit.symbol,
        'quantity': float(quantity.normalize()),
        'converted': float(converted)
    })

# Product API Endpoints
def product_prefix_ids(search, branch_id=None, include_category=False, page_bound=False, *, base=None):
    """Separate indexed prefix probes avoid an OR forcing a catalog-wide scan."""
    pattern = prefix_pattern(search)
    base = db.session.query(Product.id) if base is None else base.with_entities(Product.id)
    if branch_id is not None:
        base = base.filter(Product.branch_id == branch_id)
    probes = [base.filter(column.like(pattern, escape='\\'))
              for column in (Product.name, Product.barcode, Product.sku, Product.product_number)]
    if include_category:
        # The free-text `product.category` column has no usable prefix index, so
        # probing it forces a catalogue scan on the bounded path. Category names
        # are canonical in the indexed category table, reached through
        # idx_product_category_id; the legacy text probe remains on the
        # unbounded/export path where a full filtered set is expected anyway.
        if not page_bound:
            probes.append(base.filter(Product.category.like(pattern, escape='\\')))
        categories = db.session.query(Category.id).filter(Category.name.like(pattern, escape='\\'))
        if branch_id is not None:
            categories = categories.filter(Category.branch_id == branch_id)
        probes.append(base.filter(Product.category_id.in_(categories)))
    return bounded_search_ids(probes, Product.id) if page_bound else probes[0].union(*probes[1:])


def product_lookup_candidates(search, branch_id=None):
    """Bound alphabetical remote choices inside each indexed prefix probe."""
    size = bounded_integer('limit', 30, 50)
    base = db.session.query(Product.id)
    if branch_id is not None:
        base = base.filter(Product.branch_id == branch_id)
    pattern = prefix_pattern(search)
    candidates = []
    for column in (Product.name, Product.barcode, Product.sku, Product.product_number):
        probe = base.filter(column.like(pattern, escape='\\')).order_by(
            Product.name.collate('NOCASE'), Product.id).limit(size).subquery()
        candidates.append(select(probe.c.id))
    return union_all(*candidates)


@app.route('/api/products/summary', methods=['GET'])
def api_product_summary():
    if 'user_id' not in session:
        return jsonify(error='Unauthorized'), 401
    query = db.session.query(func.count(Product.id), func.coalesce(func.sum(
        case((Product.stock < LOW_STOCK_THRESHOLD, 1), else_=0)), 0)
    )
    if request.args.get('catalog_scope') == 'all':
        if session.get('role') not in ('manager', 'boss'):
            return jsonify(message='Manager access required'), 403
        query = query.join(Branch, Product.branch_id == Branch.id).filter(Branch.is_active.is_(True))
    else:
        query = query.filter(Product.branch_id == get_current_branch_id())
    total, low_stock = query.one()
    return jsonify(total_products=total, low_stock=low_stock)


def verification_pdf(branch, title, reference, details, columns, rows, note, header_context=None):
    """Use the same saved branch letterhead, logo, footer and page size as the PO."""
    template = copy.deepcopy(get_po_template(branch))
    for element in template['elements']:
        if element.get('id') == 'title':
            element['text'] = title.upper()
        elif element.get('id') == 'reference':
            element['text'] = reference
    context = {'brand_name': (get_branch_setting('receipt_brand_name', '', branch.id) or '').strip() or branch.name,
               'branch_name': branch.name, 'branch_address': branch.address or '',
               'branch_phone': branch.phone or '', 'branch_email': branch.email or ''}
    if header_context:
        context.update(header_context)
    filename = get_branch_setting(PO_TEMPLATE_LOGO_SETTING, '', branch.id)
    logo = os.path.join(app.config['PO_LOGO_FOLDER'], filename) if filename else None
    width, height = (size * mm for size in po_template_page_size(template))
    margin = template['page_inset_mm'] * mm
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=(width, height), title=f'{title} {reference}',
                            leftMargin=margin, rightMargin=margin, topMargin=margin, bottomMargin=20 * mm)
    story = [PurchaseOrderTemplateHeader(template, context), Spacer(1, 8)]
    story.extend(stock_verification_body(doc.width - 12, details=details, columns=columns,
                                         rows=rows, note=note))

    def first_page(canvas, document):
        draw_po_template_footer(canvas, document, template, context)

    def later_page(canvas, document):
        draw_po_continuation(canvas, document, reference, label=title.upper())
        first_page(canvas, document)

    doc.afterPage = lambda: draw_po_template_logo(doc.canv, doc, template, logo)
    doc.build(story, onFirstPage=first_page, onLaterPages=later_page)
    response = make_response(buffer.getvalue())
    response.headers['Content-Type'] = 'application/pdf'
    response.headers['Content-Disposition'] = f'inline; filename="{title.replace(" ", "_")}.pdf"'
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@app.route('/api/branch_inventory/print', methods=['GET'])
def api_print_branch_inventory():
    if 'user_id' not in session:
        return jsonify(error='Unauthorized'), 401
    # Reuse the scoped, filtered inventory API rather than duplicating its permissions.
    result = api_branch_inventory()
    if not hasattr(result, 'get_json'):
        return result
    payload = result.get_json()
    if result.status_code != 200:
        return result
    # cursor_rows is paginated: walk the same scoped query using bounded pages.
    location = db.session.get(Branch, payload['location_id'])
    stock = func.coalesce(Product.stock, 0)
    query = db.session.query(Product.id, Product.name, Product.sku, Product.product_number, Product.barcode,
        stock.label('stock'), Unit.symbol.label('unit_symbol')).outerjoin(Unit, Product.unit_id == Unit.id)
    query = query.filter(Product.branch_id == location.id)
    status = request.args.get('stock', 'all')
    if status == 'in_stock': query = query.filter(stock > 0)
    elif status == 'low': query = query.filter(stock > 0, stock < LOW_STOCK_THRESHOLD)
    elif status == 'out': query = query.filter(stock <= 0)
    search = (request.args.get('q') or '').strip()
    if search:
        query = query.filter(Product.id.in_(product_prefix_ids(search, page_bound=False, base=query)))
    items = query.order_by(Product.id).limit(EXPORT_ROW_LIMIT + 1).all()
    if len(items) > EXPORT_ROW_LIMIT:
        raise InventoryQueryError('Too many products to print. Narrow your filters.', 413)
    now = datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')
    return verification_pdf(location, 'Branch Inventory', f'{location.name}  |  {now}',
        [('Branch', location.name), ('Snapshot', now), ('Stock filter', status),
         ('Search', search or 'All products'), ('Products', len(items))],
        ('#', 'Product', 'SKU / Product Code / Barcode', 'System qty', 'Unit', 'Physical count'),
        [(index, item.name, f'{item.sku or "-"} / {item.product_number or "-"} / {item.barcode or "-"}',
          item.stock, item.unit_symbol or '-', '________') for index, item in enumerate(items, 1)],
        'PHYSICAL STOCK VERIFICATION  |  Write the counted quantity in the last column')


@app.route('/api/branch_inventory', methods=['GET'])
def api_branch_inventory():
    """Read sellable stock directly from the branch product, never warehouse batches."""
    if 'user_id' not in session:
        return jsonify(error='Unauthorized'), 401
    current_id = get_current_branch_id()
    can_view_other_branches = session.get('role') in ('manager', 'boss')
    active = Branch.query.filter_by(is_active=True)
    location_id = request.args.get('location_id', str(current_id))
    if not location_id.isascii() or not location_id.isdecimal() or len(location_id) > 10:
        raise InventoryQueryError('Invalid branch location')
    location_id = int(location_id)
    if location_id != current_id and not can_view_other_branches:
        return jsonify(message='You can only view your assigned branch'), 403
    location = active.filter_by(id=location_id).first()
    if not location:
        return jsonify(message='Branch not found'), 404

    stock = func.coalesce(Product.stock, 0)
    query = db.session.query(Product.id, Product.name, Product.sku, Product.product_number, Product.barcode,
        stock.label('stock'), Unit.symbol.label('unit_symbol')).outerjoin(Unit, Product.unit_id == Unit.id)
    query = query.filter(Product.branch_id == location_id)
    status = request.args.get('stock', 'all')
    if status == 'in_stock':
        query = query.filter(stock > 0)
    elif status == 'low':
        query = query.filter(stock > 0, stock < LOW_STOCK_THRESHOLD)
    elif status == 'out':
        query = query.filter(stock <= 0)
    elif status != 'all':
        raise InventoryQueryError('Invalid stock filter')
    q = (request.args.get('q') or '').strip()
    if q:
        query = query.filter(Product.id.in_(product_prefix_ids(q, page_bound=True, base=query)))
    rows, paging = cursor_rows(query, Product.id)
    branches = (active.order_by(Branch.name, Branch.id).all() if can_view_other_branches else [location])
    return jsonify(items=[dict(row._mapping, product_code=row.product_number) for row in rows], **paging,
        location_id=location.id, locations=[{'id': b.id, 'name': b.name} for b in branches],
        low_stock_threshold=LOW_STOCK_THRESHOLD)


def begin_product_accounting_write():
    accounting = getattr(db, 'accounting', None)
    if accounting is None:
        return False
    accounting.write_lock()
    return accounting.config() is not None


def filter_product_category(query, branch_id, all_branches=False):
    """Validate branch-local filter IDs before applying a whole subtree."""
    raw = (request.args.get('category_id') or '').strip()
    if not raw:
        return query
    if all_branches:
        raise InventoryQueryError('Category filtering requires a single branch')
    if raw == 'uncategorized':
        return query.filter(Product.category_id.is_(None))
    try:
        category_id = int(raw)
    except ValueError:
        raise InventoryQueryError('Invalid category filter')
    if not 1 <= category_id <= 2147483647:
        raise InventoryQueryError('Invalid category filter')
    category = Category.query.filter_by(id=category_id, branch_id=branch_id).first()
    if category is None:
        raise InventoryQueryError('Category filter is stale or belongs to another branch')
    return query.filter(Product.category_id.in_(
        [category_id] + category_descendant_ids(category_id, branch_id)))


@app.route('/api/products', methods=['GET', 'POST'])
def api_products():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    if request.method == 'GET':
        q = (request.args.get('q') or '').strip()
        page = request.args.get('page', type=int)
        per_page = request.args.get('per_page', type=int)
        branch_id = get_current_branch_id()
        if get_requested_branch_id(default_to_current=True) != branch_id:
            return jsonify({'success': False, 'message': 'Active branch changed. Reload the page'}), 409

        if request.args.get('view') == 'offline-version':
            # Hash the actual catalog, including bulk SQL/import changes. Stream
            # rows rather than instantiate the entire ORM graph in memory.
            digest = hashlib.sha256()
            # Stock moves on every sale and must not force a full catalog
            # download. The offline snapshot remains available; live POS reads
            # refresh stock as products are browsed.
            catalog_columns = [column for column in Product.__table__.columns
                               if column.name != 'stock']
            rows = db.session.query(
                *catalog_columns, Unit.symbol, Unit.name, Category.name,
            ).outerjoin(Unit, Product.unit_id == Unit.id).outerjoin(
                Category, Product.category_id == Category.id
            ).filter(Product.branch_id == branch_id).order_by(Product.id).yield_per(500)
            count = 0
            for row in rows:
                digest.update(json.dumps(list(row), default=str, ensure_ascii=False,
                                         separators=(',', ':')).encode('utf-8'))
                digest.update(b'\n')
                count += 1
            promotions = db.session.query(*Promotion.__table__.columns).join(
                Product, Promotion.product_id == Product.id
            ).filter(Product.branch_id == branch_id).order_by(Promotion.id).yield_per(500)
            for row in promotions:
                digest.update(json.dumps(list(row), default=str, ensure_ascii=False,
                                         separators=(',', ':')).encode('utf-8'))
                digest.update(b'\n')
            response = jsonify(version=digest.hexdigest(), count=count, branch_id=branch_id)
            response.headers['Cache-Control'] = 'no-store'
            return response

        if request.args.get('view') == 'offline':
            query = Product.query.options(joinedload(Product.category_ref), joinedload(Product.unit_ref), selectinload(Product.promotions)).filter_by(branch_id=branch_id)
            rows, paging = cursor_rows(query, Product.id)
            path_map = category_paths_for_products(rows)
            response = jsonify(items=[serialize_offline_product(row, category_path_map=path_map) for row in rows], **paging)
            response.headers['Cache-Control'] = 'no-store'
            return response

        # The POS grid only needs a small card payload and appends successive
        # pages. Cursor pagination avoids an increasingly expensive OFFSET and
        # COUNT(*) as a branch catalog grows.
        if request.args.get('view') == 'pos':
            safe_per_page = max(1, min(per_page or 50, 100))
            cursor = request.args.get('cursor', type=int)
            if request.args.get('cursor') and (cursor is None or cursor < 1):
                return jsonify({'success': False, 'message': 'Invalid cursor'}), 400

            # Cashiers narrow the grid with the category buttons. The filter is
            # validated up front: a stale chip (the category was deleted in
            # another tab) must fail loudly instead of silently showing every
            # product in the branch.
            category_id = request.args.get('category_id', type=int)
            if request.args.get('category_id') and (category_id is None or category_id < 1):
                return jsonify({'success': False, 'message': 'Invalid category'}), 400

            pos_query = db.session.query(
                Product.id, Product.barcode, Product.sku, Product.product_number, Product.name, Product.price,
                Product.stock, Product.tax_rate, Product.photo_filename,
                Product.unit_id, Product.category_id,
            ).filter(Product.branch_id == branch_id)
            if category_id:
                # Selecting a shelf includes everything filed under it at any
                # depth, so "Electronics" also finds iOS → iPhones → iPhone 17.
                category_ids = [category_id] + category_descendant_ids(category_id, branch_id)
                pos_query = pos_query.filter(Product.category_id.in_(category_ids))
            if cursor:
                pos_query = pos_query.filter(Product.id < cursor)
            rows = pos_query.order_by(Product.id.desc()).limit(safe_per_page + 1).all()
            has_more = len(rows) > safe_per_page
            rows = rows[:safe_per_page]
            unit_ids = {row.unit_id for row in rows if row.unit_id}
            unit_symbols = dict(
                db.session.query(Unit.id, Unit.symbol)
                .filter(Unit.id.in_(unit_ids)).all()
            ) if unit_ids else {}
            items = [{
                'id': row.id,
                'barcode': row.barcode,
                'sku': row.sku,
                'product_code': row.product_number,
                'product_number': row.product_number,
                'name': row.name,
                'price': row.price,
                'stock': row.stock,
                'tax_rate': row.tax_rate,
                'unit_symbol': unit_symbols.get(row.unit_id),
                'category_id': row.category_id,
                'photo_url': product_photo_url(row.photo_filename),
            } for row in rows]
            return jsonify({
                'items': items,
                'has_more': has_more,
                'next_cursor': rows[-1].id if has_more else None,
            })

        query = Product.query.options(joinedload(Product.category_ref), joinedload(Product.unit_ref)).filter_by(branch_id=branch_id)
        if request.args.get('view') == 'lookup':
            if request.args.get('id'):
                query = query.filter(Product.id == bounded_integer('id', 1, 2147483647))
            elif q:
                query = query.filter(Product.id.in_(product_lookup_candidates(q, branch_id)))
            rows = query.order_by(Product.name.collate('NOCASE'), Product.id).limit(
                bounded_integer('limit', 30, 50)).all()
            path_map = category_paths_for_products(rows)
            return jsonify([serialize_product(row, category_path_map=path_map) for row in rows])
        if request.args.get('view') == 'management':
            if request.args.get('catalog_scope') == 'all':
                if session.get('role') not in ('manager', 'boss'):
                    return jsonify(message='Manager access required'), 403
                shared = Product.query.join(Branch, Product.branch_id == Branch.id).filter(Branch.is_active.is_(True))
                shared = filter_product_category(shared, branch_id, all_branches=True)
                if q:
                    shared = shared.filter(Product.id.in_(product_prefix_ids(q, include_category=True,
                        page_bound=True, base=shared)))
                rows, paging = cursor_rows(shared.add_columns(Branch.name.label('branch_name'), Product.id)
                    .options(joinedload(Product.category_ref), joinedload(Product.unit_ref)), Product.id)
                path_map = category_paths_for_products([product for product, _, _ in rows])
                return jsonify(items=[dict(serialize_product(product, category_path_map=path_map), branch_name=branch_name)
                                      for product, branch_name, _ in rows], **paging)
            query = filter_product_category(query, branch_id)
            if q:
                query = query.filter(Product.id.in_(product_prefix_ids(q, branch_id, include_category=True, page_bound=True)))
            rows, paging = cursor_rows(query, Product.id)
            path_map = category_paths_for_products(rows)
            return jsonify(items=[serialize_product(row, category_path_map=path_map) for row in rows], **paging)
        query = filter_product_category(query, branch_id)
        if q:
            like_q = f'%{q}%'
            query = query.filter(
                (Product.name.ilike(like_q)) |
                (Product.barcode.ilike(like_q)) |
                (Product.sku.ilike(like_q)) |
                (Product.product_number.ilike(like_q)) |
                (Product.category.ilike(like_q))
            )

        query = query.order_by(Product.id.desc())

        if page and per_page:
            if page < 1 or page > 100:
                raise InventoryQueryError('Deep numbered pages are disabled; use cursor pagination')
            safe_per_page = max(1, min(per_page, 100))
            pagination = query.paginate(page=page, per_page=safe_per_page, error_out=False)
            path_map = category_paths_for_products(pagination.items)
            return jsonify({
                'items': [serialize_product(p, category_path_map=path_map) for p in pagination.items],
                'page': pagination.page,
                'per_page': safe_per_page,
                'total': pagination.total,
                'total_pages': pagination.pages
            })

        products = query.limit(100).all()
        path_map = category_paths_for_products(products)
        return jsonify([serialize_product(p, category_path_map=path_map) for p in products])

    elif request.method == 'POST':
        is_multipart = request.content_type and 'multipart/form-data' in request.content_type.lower()
        data = request.form if is_multipart else (request.get_json() or {})

        name = (data.get('name') or '').strip()
        price = data.get('price')
        stock = data.get('stock')

        if not name or price is None or stock is None:
            return jsonify({'success': False, 'message': 'Missing required fields'}), 400

        try:
            price = safe_to_decimal(price, default=None)
            stock = int(stock)
            cost = safe_to_decimal(data.get('cost', 0) or 0)
            tax_rate = safe_to_decimal(data.get('tax_rate', 0) or 0)
            reorder_point = max(int(data.get('reorder_point', 10) or 0), 0)
            reorder_quantity = max(int(data.get('reorder_quantity', 50) or 0), 0)
        except (ValueError, TypeError):
            return jsonify({'success': False, 'message': 'Invalid numeric values'}), 400

        if price is None or price.is_nan() or price < 0:
            return jsonify({'success': False, 'message': 'Price cannot be negative'}), 400
        if cost < 0 or tax_rate < 0:
            return jsonify({'success': False, 'message': 'Cost cannot be negative'}), 400
        if stock < 0:
            return jsonify({'success': False, 'message': 'Stock cannot be negative'}), 400

        reorder_enabled = to_bool(data.get('reorder_enabled'), True)
        
        branch_id = get_current_branch_id()
        category_id = data.get('category_id')
        category = category_for_branch(category_id, branch_id) if category_id else None
        if category_id and not category:
            return jsonify({'success': False, 'message': 'Category not found in this branch'}), 400
        if not category_id and data.get('category'):
            category_name = str(data['category']).strip()
            category = Category.query.filter(
                Category.branch_id == branch_id,
                db.func.lower(Category.name) == category_name.lower()
            ).first()
            if not category:
                return jsonify({'success': False, 'message': 'Category not found in this branch'}), 400

        # Check for duplicate barcode within same branch
        try:
            sku = validated_product_sku(data.get('sku'), branch_id)
            code_supplied, raw_code = extract_product_code_input(data)
            product_number = validated_product_code(raw_code, branch_id) if code_supplied else None
            if not product_number and to_bool(data.get('auto_generate_product_code'), False):
                product_number, _ = next_product_code(
                    branch_id,
                    prefix=(data.get('product_code_prefix') or None),
                    category_id=category.id if category else None,
                    category_name=category.name if category else None,
                )
        except ValueError as error:
            return jsonify(success=False, message=str(error)), 400
        barcode = data.get('barcode') or None
        if barcode:
            existing = Product.query.filter_by(barcode=barcode, branch_id=branch_id).first()
            if existing:
                return jsonify({'success': False, 'message': 'Barcode already in use in this branch'}), 400

        photo_filename = None
        photo_file = request.files.get('photo') if is_multipart else None
        if photo_file and photo_file.filename:
            try:
                photo_filename = save_product_image(photo_file)
            except ProductImageTooLargeError as e:
                return jsonify({'success': False, 'message': str(e)}), 413
            except ValueError as e:
                return jsonify({'success': False, 'message': str(e)}), 400

        unit_id, unit_error = resolve_product_unit_id(data.get('unit_id'))
        if unit_error:
            return jsonify({'success': False, 'message': unit_error}), 400

        try:
            accounting_active = begin_product_accounting_write()
        except AccountingError as error:
            db.session.rollback()
            if photo_filename:
                delete_product_image(photo_filename)
            return jsonify(success=False, message=error.message), error.status
        except OperationalError:
            db.session.rollback()
            if photo_filename:
                delete_product_image(photo_filename)
            return jsonify(success=False, message='Product changes are busy. Reload before retrying.'), 409

        product = Product(
            barcode=barcode,
            sku=sku,
            product_number=product_number,
            name=name,
            price=price,
            cost=cost,
            stock=0 if accounting_active else stock,
            category_id=category.id if category else None,
            unit_id=unit_id,
            tax_rate=tax_rate,
            reorder_point=reorder_point,
            reorder_quantity=reorder_quantity,
            reorder_enabled=reorder_enabled,
            photo_filename=photo_filename,
            branch_id=branch_id
        )
        # Set legacy category field for backward compatibility
        if category:
            product.category = category.name
        db.session.add(product)
        try:
            db.session.flush()
            if accounting_active and stock:
                db.accounting.adjust_inventory({
                    'key': 'product-create:' + uuid.uuid4().hex,
                    'location_id': db.accounting.location(branch_id).id,
                    'product_id': product.id,
                    'quantity': stock,
                    'unit_cost': str(cost),
                    'date': datetime.now(AUDIT_TIMEZONE).date().isoformat(),
                    'reason': 'Initial stock from product creation',
                })
            if stock and int(stock) > 0:
                record_stock_movement(
                    product,
                    'in',
                    'initial_stock',
                    int(stock),
                    branch_id=branch_id,
                    voucher='INITIAL-STOCK',
                    notes='Initial stock on product creation',
                )
            db.session.commit()
        except AccountingError as error:
            db.session.rollback()
            if photo_filename:
                delete_product_image(photo_filename)
            return jsonify(success=False, message=error.message), error.status
        except IntegrityError:
            db.session.rollback()
            if photo_filename:
                delete_product_image(photo_filename)
            return jsonify(success=False, message='Barcode, SKU, or Product Code already in use in this branch'), 409
        except OperationalError:
            db.session.rollback()
            if photo_filename:
                delete_product_image(photo_filename)
            return jsonify(success=False, message='Product changes are busy. Reload before retrying.'), 409
        return jsonify({
            'success': True,
            'message': 'Product added',
            'product_id': product.id,
            'product_code': product.product_number,
            'product_number': product.product_number,
        }), 201


@app.route('/api/products/next-code', methods=['GET'])
def api_next_product_code():
    """Suggest the next sequential branch-unique Product Code (e.g. BP000001)."""
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    if session.get('role') not in ('manager', 'boss', 'cashier'):
        return jsonify({'success': False, 'message': 'Forbidden'}), 403
    branch_id = get_current_branch_id()
    if get_requested_branch_id(default_to_current=True) != branch_id:
        return jsonify({'success': False, 'message': 'Active branch changed. Reload the page'}), 409
    category_id = request.args.get('category_id', type=int)
    category_name = (request.args.get('category') or '').strip() or None
    prefix = (request.args.get('prefix') or '').strip() or None
    if category_id and not category_for_branch(category_id, branch_id):
        category_id = None
    code, resolved_prefix = next_product_code(
        branch_id,
        prefix=prefix,
        category_id=category_id,
        category_name=category_name,
    )
    return jsonify(success=True, product_code=code, product_number=code, prefix=resolved_prefix)

def parse_compared_branch(value, names):
    """Accept only a plain id of an active branch, never arbitrary text."""
    if value and value.isascii() and value.isdecimal() and len(value) <= 10 and int(value) in names:
        return int(value)
    return None


def resolve_catalog_comparison(names, baseline, target, comparisons, *, require_selection=False):
    """Validate the monitor's branch selection and return (target, target_ids)."""
    if require_selection or target is not None or comparisons:
        target_id = parse_compared_branch(target, names) if target is not None else baseline
        chosen = list(dict.fromkeys(parse_compared_branch(value, names) for value in comparisons))
        if target_id is None or not chosen or None in chosen or target_id in chosen:
            raise ValueError('Choose an active target branch and at least one different '
                             'active comparison branch.')
        return target_id, [target_id, *chosen]
    # Keep the original API behavior for dashboards already open during deployment.
    return baseline, [branch_id for branch_id in names if branch_id != baseline]


def difference_filter_arguments(target_ids):
    """Read the Difference Monitor filter from the query string; 400 on bad input."""
    mode = (request.args.get('filter') or 'all').strip()
    if mode not in DIFFERENCE_FILTERS:
        raise ValueError('Unknown difference filter. Use all, missing_from_target, '
                         'missing_from_branch or needs_review.')
    filter_branch = None
    if mode == 'missing_from_branch':
        raw = (request.args.get('filter_branch') or '').strip()
        if not raw.isascii() or not raw.isdecimal() or len(raw) > 10 or int(raw) not in target_ids:
            raise ValueError('Choose one of the compared branches for the missing-items filter.')
        filter_branch = int(raw)
    return mode, filter_branch


def compare_branch_catalogs(target_ids):
    """Load only the identifiers the comparison needs, then group them."""
    rows = (db.session.query(Product.id, Product.branch_id, Product.catalog_id, Product.barcode,
                             Product.sku, Product.product_number, Product.name)
            .filter(Product.branch_id.in_(target_ids)).order_by(Product.id).all())
    return compare_catalogs(rows, target_ids)


@app.get('/api/products/differences')
def api_product_differences():
    if not session.get('user_id') or session.get('role') not in ('manager', 'boss'):
        return jsonify(message='Manager access required'), 403
    branches = Branch.query.filter_by(is_active=True).order_by(Branch.name, Branch.id).all()
    names = {branch.id: branch.name for branch in branches}
    baseline = get_current_branch_id()
    if baseline not in names:
        return jsonify(message='No active branch assigned'), 403
    if request.args.get('options') == '1':
        return jsonify(current_branch=baseline, branches=[
            {'id': branch.id, 'name': branch.name, 'code': branch.code} for branch in branches])

    target_arg = request.args.get('target_branch')
    comparisons = request.args.getlist('compare_branch')
    try:
        target, target_ids = resolve_catalog_comparison(
            names, baseline, target_arg, comparisons)
        mode, filter_branch = difference_filter_arguments(target_ids)
    except ValueError as error:
        return jsonify(message=str(error)), 400
    result = compare_branch_catalogs(target_ids)
    differences = filter_differences(result['differences'], target, mode, filter_branch)
    total = len(differences)
    page = min(bounded_integer('page', 1, 1000000), max(1, (total + 49) // 50))
    start = (page - 1) * 50
    # ``total``/``items`` follow the chosen filter, while ``summary``,
    # ``overall_total`` and ``missing_counts`` always describe every difference
    # so the toolbar can say how much the filter is hiding.
    return jsonify(baseline=target,
                   branches=({i: names[i] for i in target_ids}
                             if target_arg is not None or comparisons else names),
                   counts=result['counts'], summary=result['summary'],
                   total=total, overall_total=len(result['differences']),
                   filter=dict(mode=mode, branch=filter_branch),
                   missing_counts=missing_counts(result['differences'], target_ids),
                   page=page, items=differences[start:start + 50])


@app.get('/api/products/differences/export')
def export_product_differences():
    """Download the Difference Monitor view as a PDF or Excel report."""
    if not session.get('user_id') or session.get('role') not in ('manager', 'boss'):
        return jsonify(message='Manager access required'), 403

    names = {branch.id: branch.name for branch in
             Branch.query.filter_by(is_active=True).order_by(Branch.name, Branch.id).all()}
    baseline = get_current_branch_id()
    if baseline not in names:
        return jsonify(message='No active branch assigned'), 403
    try:
        target, target_ids = resolve_catalog_comparison(
            names, baseline, request.args.get('target_branch'),
            request.args.getlist('compare_branch'), require_selection=True)
        mode, filter_branch = difference_filter_arguments(target_ids)
    except ValueError as error:
        return jsonify(success=False, message=str(error)), 400

    result = compare_branch_catalogs(target_ids)
    differences = filter_differences(result['differences'], target, mode, filter_branch)
    if len(differences) > EXPORT_ROW_LIMIT:
        return jsonify(success=False, message=(
            f'Export exceeds {EXPORT_ROW_LIMIT:,} differences. '
            'Choose fewer comparison branches or a narrower filter.')), 413

    def branch_list(ids):
        return ', '.join(names[branch_id] for branch_id in ids) or '—'

    records = []
    for item in differences:
        details = []
        if item['conflict']:
            details.append('Conflicting barcodes')
        if item['duplicates']:
            details.append(f"Multiple records in {branch_list(item['duplicates'])}")
        if item['unverified']:
            details.append('Matched by name only; check manually')
        records.append(dict(
            product_name=item['name'],
            barcode=item['barcode'],
            sku=item['sku'],
            product_code=item.get('product_code') or item.get('product_number', ''),
            product_number=item.get('product_number') or item.get('product_code', ''),
            present_in=branch_list(item['present']),
            missing_from=branch_list(item['missing']),
            result=difference_result_label(item, target),
            details='; '.join(details),
        ))

    filter_labels = {
        'all': '',
        'missing_from_target': f'Missing from {names[target]}',
        'missing_from_branch': f'Missing from {names[filter_branch]}' if filter_branch else '',
        'needs_review': 'Needs review only',
    }
    report_format = normalize_report_format(request.args.get('format'))
    report = build_catalog_differences_report(
        records,
        brand=get_receipt_identity(db.session.get(Branch, target)),
        branch_name=names[target],
        generated_by=session.get('username') or '',
        filters_text=describe_filters({
            'Target': names[target],
            'Compared with': ', '.join(names[i] for i in target_ids[1:]),
            'Filter': filter_labels[mode],
        }),
        summary_counts=result['summary'],
    )
    payload = build_report_pdf(report) if report_format == 'pdf' else build_report_xlsx(report)
    filename = report_filename(report['file_stem'], report_format)
    response = make_response(payload)
    response.headers['Content-Type'] = report_content_type(report_format)
    response.headers['Content-Disposition'] = report_disposition(filename, report_format)
    return response


@app.route('/api/products/export', methods=['GET'])
def export_product_catalog():
    """Download the requested product catalog scope as PDF or Excel."""
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    branch_id = get_current_branch_id()
    branch = db.session.get(Branch, branch_id) if branch_id else None
    if not branch or not branch.is_active:
        return jsonify({'success': False, 'message': 'No active branch assigned'}), 403

    search = (request.args.get('q') or '').strip()
    all_branches = request.args.get('catalog_scope') == 'all'
    if all_branches and session.get('role') not in ('manager', 'boss'):
        return jsonify(success=False, message='Manager access required'), 403
    branch_names = {branch_id: (branch.name, branch.code)}
    if all_branches:
        branch_names = {row.id: (row.name, row.code) for row in db.session.query(Branch.id, Branch.name, Branch.code)
                        .filter(Branch.is_active.is_(True))}
    query = Product.query.filter(Product.branch_id.in_(branch_names))
    if get_requested_branch_id(default_to_current=True) != branch_id:
        return jsonify(success=False, message='Active branch changed. Reload the page'), 409
    query = filter_product_category(query, branch_id, all_branches=all_branches)
    # The Products tab can export a multi-selection: only those ids are included.
    selected_ids = []
    raw_ids = (request.args.get('ids') or '').strip()
    if raw_ids:
        try:
            requested_ids = {int(part) for part in raw_ids.split(',') if part.strip()}
        except ValueError:
            return jsonify({'success': False, 'message': 'Invalid product selection'}), 400
        selected_ids = sorted(product_id for product_id in requested_ids if product_id > 0)
        if not selected_ids:
            return jsonify({'success': False, 'message': 'Invalid product selection'}), 400
        if len(selected_ids) > 500:
            return jsonify({
                'success': False,
                'message': 'Export at most 500 selected products at a time',
            }), 400
        query = query.filter(Product.id.in_(selected_ids))
    if search and request.args.get('search_mode') == 'prefix':
        query = query.filter(Product.id.in_(product_prefix_ids(search, branch_id if not all_branches else None,
                                                               include_category=True, base=query)))
    elif search:
        like_search = f'%{search}%'
        query = query.filter(or_(
            Product.name.ilike(like_search),
            Product.barcode.ilike(like_search),
            Product.sku.ilike(like_search),
            Product.product_number.ilike(like_search),
            Product.category.ilike(like_search),
            Product.category_id.in_(
                db.session.query(Category.id).filter(Category.name.ilike(like_search))
            ),
        ))

    products = export_rows(query, Product.id).options(
        joinedload(Product.category_ref), joinedload(Product.unit_ref)
    ).order_by(Product.name.asc(), Product.id.asc()).all()
    path_map = category_paths_for_products(products)
    include_cost = session.get('role') in ADMIN_ROLES
    records = [{
        'branch': branch_names[product.branch_id][0],
        'branch_code': branch_names[product.branch_id][1],
        'barcode': product.barcode,
        'sku': product.sku,
        'product_code': product.product_number,
        'product_number': product.product_number,
        'product_name': product.name,
        'top_level_category': _top_level_from_path(path_map.get(product.category_id, (None, None))[0] if product.category_id else product.category),
        'parent_category': path_map.get(product.category_id, (None, None))[1] if product.category_id else None,
        'category_path': path_map.get(product.category_id, (None, None))[0] if product.category_id else None,
        'category': product.category_ref.name if product.category_ref else product.category,
        'price': product.price,
        'cost': product.cost if include_cost else None,
        'stock': product.stock,
        'unit': product.unit_ref.symbol if product.unit_ref else None,
        'tax_rate': product.tax_rate,
    } for product in products]
    report_format = normalize_report_format(request.args.get('format'))
    report = build_product_catalog_report(
        records,
        brand=get_receipt_identity(branch),
        branch_name='All active branches' if all_branches else branch.name,
        include_branch=all_branches,
        include_cost=include_cost,
        generated_by=session.get('username') or '',
        filters_text=describe_filters({
            'Search': search,
            'Category': ('Uncategorized' if request.args.get('category_id', '').strip() == 'uncategorized'
                         else ' / '.join(row.name for row in category_chain(
                             db.session.get(Category, int(request.args['category_id']))))
                         if request.args.get('category_id', '').strip() else ''),
            'Selected': f'{len(selected_ids)} product(s)' if selected_ids else '',
        }),
        currency_suffix=get_currency_suffix(),
    )
    payload = build_report_pdf(report) if report_format == 'pdf' else build_report_xlsx(report)
    filename = report_filename(report['file_stem'], report_format)
    response = make_response(payload)
    response.headers['Content-Type'] = report_content_type(report_format)
    response.headers['Content-Disposition'] = report_disposition(filename, report_format)
    return response


# --- Single Product Endpoint (GET, PUT, DELETE) ---
# --- Product deletion helpers ---
# Shown wherever a sale/return line points at a product that was deleted.
DELETED_PRODUCT_LABEL = 'Deleted product'


def get_product_dependency_summary(product):
    """List every tab/record type a product is wired to, with its delete policy.

    Groups are tagged with the action the cleanup window will take:
      * 'delete' — catalog records owned by this product; removed on confirm.
      * 'keep'   — history that stays readable: sale lines, deliveries and
                   return/exchange lines are kept and only unlinked from the
                   deleted product, so reports, receipts, refunds and
                   already-returned quantities all stay accurate.
      * 'block'  — current warehouse stock or protected procurement records.
    """
    warehouse_items = WarehouseInventory.query.filter_by(product_id=product.id).all()
    warehouse_quantity = sum(int(item.quantity or 0) for item in warehouse_items)
    transfers = WarehouseTransfer.query.filter_by(product_id=product.id).count()
    promotions = Promotion.query.filter_by(product_id=product.id).count()
    agreements = SupplierPriceAgreement.query.filter_by(product_id=product.id).count()
    purchase_order_items = PurchaseOrderItem.query.filter_by(product_id=product.id).all()
    purchase_order_count = len({item.purchase_order_id for item in purchase_order_items})
    sales_lines = SaleItem.query.filter_by(product_id=product.id).count()
    returns = ReturnExchangeItem.query.filter_by(product_id=product.id).count()
    deliveries = (
        db.session.query(db.func.count(db.distinct(Delivery.id)))
        .select_from(Delivery)
        .join(Sale, Sale.id == Delivery.sale_id)
        .join(SaleItem, SaleItem.sale_id == Sale.id)
        .filter(SaleItem.product_id == product.id)
        .scalar()
    ) or 0

    groups = []

    def add_group(key, label, count, action, detail=None, **extra):
        if not count:
            return
        group = {'key': key, 'label': label, 'count': int(count), 'action': action}
        if detail:
            group['detail'] = detail
        group.update(extra)
        groups.append(group)

    add_group('warehouse_inventory', 'Warehouse stock', len(warehouse_items),
              'block' if warehouse_quantity > 0 else 'delete',
              (f'Transfer the remaining {warehouse_quantity} unit(s) from the shared warehouse first'
               if warehouse_quantity > 0 else 'Empty warehouse batches will be removed'),
              quantity=warehouse_quantity)
    add_group('warehouse_transfers', 'Warehouse transfers', transfers, 'keep',
              'kept as historical snapshots; only the live product link is removed')
    add_group('promotions', 'Promotions', promotions, 'delete',
              'promotion records for this product will be removed')
    add_group('supplier_price_agreements', 'Supplier price agreements', agreements,
              'delete', 'agreed supplier prices for this product will be removed')
    from purchase_receiving import locked_purchase_order_ids
    protected = PurchaseOrderItem.query.filter(PurchaseOrderItem.product_id == product.id,
        PurchaseOrderItem.purchase_order_id.in_(locked_purchase_order_ids(globals()))).count()
    add_group('purchase_order_items', 'Purchase order lines', len(purchase_order_items),
              'block' if protected else 'delete',
              'Linked purchase orders have a goods receipt or invoice' if protected else
              f'lines removed from {purchase_order_count} purchase order(s); their totals are recalculated',
              purchase_order_count=purchase_order_count)
    add_group('sales_history', 'Sales history lines', sales_lines, 'keep',
              'kept for reports and receipts; the lines are only unlinked from the product')
    add_group('deliveries', 'Deliveries on those sales', deliveries, 'keep',
              'delivery records belong to the sales and are kept')
    add_group('returns_exchanges', 'Return / exchange lines', returns, 'keep',
              'kept for refund history; the lines are only unlinked from the product')

    return {
        'groups': groups,
        'removable_count': sum(g['count'] for g in groups if g['action'] == 'delete'),
        'blocked_by': [g['key'] for g in groups if g['action'] == 'block'],
        'has_sales_history': sales_lines > 0,
        'sales_history_count': sales_lines,
        'returns_exchanges_count': returns,
    }


def remove_product_catalog_records(product):
    """Remove the catalog records wired to a product that is being deleted.

    Sales and return rows are never touched here: sale lines are only unlinked
    by the caller and return/exchange records block the delete entirely.
    Purchase orders stay, but the totals of the orders that lost a line are
    recalculated from their remaining lines exactly like order creation does.
    """
    for transfer in WarehouseTransfer.query.filter_by(product_id=product.id).all():
        snapshot_warehouse_transfer(transfer)
        transfer.product = None
    StockMovement.query.filter_by(product_id=product.id).update(
        {'product_id': None}, synchronize_session=False
    )
    removed = {
        'warehouse_inventory': WarehouseInventory.query.filter_by(
            product_id=product.id).delete(synchronize_session=False),
        'warehouse_transfers': 0,  # Durable history is detached, never cascaded.
        'promotions': Promotion.query.filter_by(
            product_id=product.id).delete(synchronize_session=False),
        'supplier_price_agreements': SupplierPriceAgreement.query.filter_by(
            product_id=product.id).delete(synchronize_session=False),
    }

    purchase_order_ids = [
        row[0] for row in db.session.query(PurchaseOrderItem.purchase_order_id)
        .filter(PurchaseOrderItem.product_id == product.id).distinct().all()
    ]
    removed['purchase_order_items'] = PurchaseOrderItem.query.filter_by(
        product_id=product.id).delete(synchronize_session=False)

    for purchase_order_id in purchase_order_ids:
        purchase_order = db.session.get(PurchaseOrder, purchase_order_id)
        if not purchase_order:
            continue
        remaining = db.session.query(
            PurchaseOrderItem.ordered_qty, PurchaseOrderItem.unit_cost
        ).filter(PurchaseOrderItem.purchase_order_id == purchase_order_id).all()
        purchase_order.total_amount = float(
            sum((quantity or 0) * (unit_cost or 0) for quantity, unit_cost in remaining)
        )
    removed['purchase_orders_recalculated'] = len(purchase_order_ids)
    return removed


def _to_yangon_timestamp(value, *, already_local=False):
    """Normalize a UTC or Yangon datetime into naive Asia/Yangon wall-clock datetime."""
    if value is None:
        return None
    yangon = pytz.timezone('Asia/Yangon')
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            return None
    if value.tzinfo is not None:
        return value.astimezone(yangon).replace(tzinfo=None)
    if already_local:
        return value
    return pytz.utc.localize(value).astimezone(yangon).replace(tzinfo=None)


MOVEMENT_LABELS = {
    'sale': 'Sale',
    'return': 'Customer Return',
    'exchange': 'Exchange Out',
    'po_receive': 'PO Received (Warehouse)',
    'warehouse_transfer': 'Transfer In (Warehouse -> Shop)',
    'initial_stock': 'Initial Stock',
    'manual_adjustment': 'Manual Adjustment',
    'warehouse_import': 'Warehouse Import',
    'branch_stock_import': 'Branch Stock Import',
}


def build_item_history_payload(
    product,
    *,
    allow_all_branches=True,
    current_branch_id=None,
    branch_filter=None,
    direction_filter=None,
    start_date=None,
    end_date=None,
    search_q='',
):
    """Collect per-item stock-in and sales movements across shops and vouchers."""
    if product.catalog_id and allow_all_branches:
        peer_products = Product.query.filter_by(catalog_id=product.catalog_id).all()
    else:
        peer_products = [product]
    if not allow_all_branches and current_branch_id is not None:
        peer_products = [p for p in peer_products if p.branch_id == current_branch_id]
    product_ids = {p.id for p in peer_products}
    branches = {b.id: b.name for b in Branch.query.all()}

    movements = []

    # 1. Sales (stock out by shop and voucher, with Yangon wall-clock date & time)
    if product_ids:
        sale_rows = (
            db.session.query(SaleItem, Sale, User.username)
            .join(Sale, Sale.id == SaleItem.sale_id)
            .outerjoin(User, User.id == Sale.user_id)
            .filter(SaleItem.product_id.in_(product_ids))
            .all()
        )
        for si, sale, username in sale_rows:
            if not allow_all_branches and current_branch_id is not None and sale.branch_id != current_branch_id:
                continue
            dt = _to_yangon_timestamp(sale.date, already_local=True)
            qty = int(si.quantity or 0)
            unit_price = money_float(si.price)
            line_total = money_float(to_decimal(si.price or 0) * qty + to_decimal(si.tax or 0))
            movements.append({
                '_dt': dt,
                'date_time': dt.strftime('%Y-%m-%d %H:%M:%S') if dt else '',
                'date': dt.strftime('%Y-%m-%d') if dt else '',
                'time': dt.strftime('%H:%M:%S') if dt else '',
                'direction': 'out',
                'movement_type': 'sale',
                'movement_label': MOVEMENT_LABELS['sale'],
                'quantity': qty,
                'branch_id': sale.branch_id,
                'shop': branches.get(sale.branch_id, 'Unknown'),
                'voucher': sale.transaction_id or '',
                'unit_price': unit_price,
                'total_amount': line_total,
                'notes': f"Cashier: {username or 'Unknown'}" + (f" · {sale.payment_method}" if sale.payment_method else ''),
            })

        # 2. Returns (in) and Exchanges (out)
        rx_rows = (
            db.session.query(ReturnExchangeItem, ReturnExchange)
            .join(ReturnExchange, ReturnExchange.id == ReturnExchangeItem.return_exchange_id)
            .filter(ReturnExchangeItem.product_id.in_(product_ids))
            .all()
        )
        rx_sale_ids = {
            sid for _, rx in rx_rows
            for sid in (rx.original_sale_id, rx.adjustment_sale_id) if sid is not None
        }
        rx_sales = (
            {s.id: s for s in Sale.query.filter(Sale.id.in_(rx_sale_ids)).all()}
            if rx_sale_ids else {}
        )
        for rxi, rx in rx_rows:
            orig_sale = rx_sales.get(rx.original_sale_id)
            adj_sale = rx_sales.get(rx.adjustment_sale_id)
            rx_branch_id = orig_sale.branch_id if orig_sale else None
            if not allow_all_branches and current_branch_id is not None and rx_branch_id != current_branch_id:
                continue
            dt = _to_yangon_timestamp(rx.created_at, already_local=False)
            is_return = rxi.movement == 'return'
            voucher_ref = (
                (orig_sale.transaction_id if orig_sale else rx.workflow_id)
                if is_return else
                (adj_sale.transaction_id if adj_sale else (orig_sale.transaction_id if orig_sale else rx.workflow_id))
            )
            qty = int(rxi.quantity or 0)
            unit_price = money_float(rxi.unit_price) if rxi.unit_price is not None else None
            movements.append({
                '_dt': dt,
                'date_time': dt.strftime('%Y-%m-%d %H:%M:%S') if dt else '',
                'date': dt.strftime('%Y-%m-%d') if dt else '',
                'time': dt.strftime('%H:%M:%S') if dt else '',
                'direction': 'in' if is_return else 'out',
                'movement_type': 'return' if is_return else 'exchange',
                'movement_label': MOVEMENT_LABELS['return' if is_return else 'exchange'],
                'quantity': qty,
                'branch_id': rx_branch_id,
                'shop': branches.get(rx_branch_id, 'Unknown'),
                'voucher': voucher_ref or '',
                'unit_price': unit_price,
                'total_amount': money_float(rxi.line_total) if rxi.line_total is not None else None,
                'notes': rx.reason or rx.workflow_id or '',
            })

        # 3. PO Goods Receipts into Warehouse (stock in)
        if allow_all_branches:
            for gr in GoodsReceipt.query.order_by(GoodsReceipt.created_at.desc()).all():
                snap = gr.snapshot if isinstance(gr.snapshot, dict) else {}
                po_num = snap.get('po_number') or ''
                supplier_name = snap.get('supplier_name') or ''
                for line in (snap.get('items') or []):
                    if line.get('product_id') not in product_ids:
                        continue
                    qty = int(line.get('received_qty') or 0)
                    if qty <= 0:
                        continue
                    dt = _to_yangon_timestamp(gr.created_at, already_local=False)
                    unit_cost = None
                    if line.get('unit_cost') not in (None, ''):
                        try:
                            unit_cost = money_float(line.get('unit_cost'))
                        except Exception:
                            unit_cost = None
                    voucher_text = f"{gr.number} ({po_num})" if po_num else gr.number
                    movements.append({
                        '_dt': dt,
                        'date_time': dt.strftime('%Y-%m-%d %H:%M:%S') if dt else '',
                        'date': dt.strftime('%Y-%m-%d') if dt else '',
                        'time': dt.strftime('%H:%M:%S') if dt else '',
                        'direction': 'in',
                        'movement_type': 'po_receive',
                        'movement_label': MOVEMENT_LABELS['po_receive'],
                        'quantity': qty,
                        'branch_id': None,
                        'shop': 'Warehouse',
                        'voucher': voucher_text,
                        'unit_price': unit_cost,
                        'total_amount': money_float(to_decimal(unit_cost) * qty) if unit_cost is not None else None,
                        'notes': f"Supplier: {supplier_name}" if supplier_name else (f"PO {po_num}" if po_num else ''),
                    })

        # 4. Warehouse -> Shop Transfers (stock in to destination shop)
        wt_rows = (
            WarehouseTransfer.query
            .filter(
                WarehouseTransfer.product_id.in_(product_ids) |
                WarehouseTransfer.target_product_id.in_(product_ids)
            )
            .all()
        )
        for wt in wt_rows:
            if not allow_all_branches and current_branch_id is not None and wt.branch_id != current_branch_id:
                continue
            dt = _to_yangon_timestamp(wt.created_at, already_local=False)
            note_parts = []
            if wt.batch_number:
                note_parts.append(f"Batch: {wt.batch_number}")
            if wt.notes:
                note_parts.append(wt.notes)
            movements.append({
                '_dt': dt,
                'date_time': dt.strftime('%Y-%m-%d %H:%M:%S') if dt else '',
                'date': dt.strftime('%Y-%m-%d') if dt else '',
                'time': dt.strftime('%H:%M:%S') if dt else '',
                'direction': 'in',
                'movement_type': 'warehouse_transfer',
                'movement_label': MOVEMENT_LABELS['warehouse_transfer'],
                'quantity': int(wt.quantity or 0),
                'branch_id': wt.branch_id,
                'shop': branches.get(wt.branch_id, 'Unknown'),
                'voucher': f"WT-{wt.id:08d}",
                'unit_price': None,
                'total_amount': None,
                'notes': ' · '.join(note_parts),
            })

    # 5. Durable StockMovement rows (initial stock, manual edits, imports)
    sm_filters = []
    if product_ids:
        sm_filters.append(StockMovement.product_id.in_(product_ids))
    if product.catalog_id:
        sm_filters.append(StockMovement.catalog_id == product.catalog_id)
    if sm_filters:
        sm_query = StockMovement.query.filter(db.or_(*sm_filters))
        if not allow_all_branches and current_branch_id is not None:
            sm_query = sm_query.filter(StockMovement.branch_id == current_branch_id)
        for sm in sm_query.all():
            dt = _to_yangon_timestamp(sm.occurred_at, already_local=False)
            movements.append({
                '_dt': dt,
                'date_time': dt.strftime('%Y-%m-%d %H:%M:%S') if dt else '',
                'date': dt.strftime('%Y-%m-%d') if dt else '',
                'time': dt.strftime('%H:%M:%S') if dt else '',
                'direction': sm.direction,
                'movement_type': sm.movement_type,
                'movement_label': MOVEMENT_LABELS.get(sm.movement_type, sm.movement_type.replace('_', ' ').title()),
                'quantity': int(sm.quantity or 0),
                'branch_id': sm.branch_id,
                'shop': 'Warehouse' if sm.branch_id is None else branches.get(sm.branch_id, 'Unknown'),
                'voucher': sm.voucher or '',
                'unit_price': None,
                'total_amount': None,
                'notes': sm.notes or '',
            })

    # Apply filters
    filtered = []
    q_lower = (search_q or '').strip().lower()
    for m in movements:
        if branch_filter == 'warehouse':
            if m['branch_id'] is not None:
                continue
        elif isinstance(branch_filter, int):
            if m['branch_id'] != branch_filter:
                continue
        if direction_filter in ('in', 'out') and m['direction'] != direction_filter:
            continue
        dt = m['_dt']
        if start_date and (dt is None or dt.date() < start_date):
            continue
        if end_date and (dt is None or dt.date() > end_date):
            continue
        if q_lower:
            haystack = ' '.join(str(m.get(k) or '') for k in ('voucher', 'shop', 'movement_label', 'notes')).lower()
            if q_lower not in haystack:
                continue
        filtered.append(m)

    filtered.sort(key=lambda m: m['_dt'] or datetime.min, reverse=True)
    for m in filtered:
        m.pop('_dt', None)

    total_in = sum(m['quantity'] for m in filtered if m['direction'] == 'in')
    total_sold = sum(m['quantity'] for m in filtered if m['movement_type'] == 'sale')
    total_out = sum(m['quantity'] for m in filtered if m['direction'] == 'out')
    sales_amount = sum(
        (to_decimal(m['total_amount']) for m in filtered if m['movement_type'] == 'sale' and m['total_amount'] is not None),
        Decimal('0.00'),
    )
    branch_stocks = [
        {
            'branch_id': p.branch_id,
            'shop': branches.get(p.branch_id, 'Unknown'),
            'product_id': p.id,
            'stock': int(p.stock or 0),
        }
        for p in sorted(peer_products, key=lambda x: branches.get(x.branch_id, ''))
    ]
    return {
        'product': {
            'id': product.id,
            'name': product.name,
            'barcode': product.barcode,
            'sku': product.sku,
            'product_number': product.product_number,
            'catalog_id': product.catalog_id,
            'current_stock': sum(int(p.stock or 0) for p in peer_products),
        },
        'branches': branch_stocks,
        'summary': {
            'total_in': total_in,
            'total_sold': total_sold,
            'total_out': total_out,
            'net_movement': total_in - total_out,
            'event_count': len(filtered),
            'sales_amount': money_float(sales_amount),
        },
        'movements': filtered,
    }


def _parse_item_history_filters(allow_all_branches):
    branch_raw = (request.args.get('branch_id') or '').strip().lower()
    branch_filter = None
    if allow_all_branches and branch_raw and branch_raw != 'all':
        if branch_raw == 'warehouse':
            branch_filter = 'warehouse'
        elif branch_raw.isdigit():
            branch_filter = int(branch_raw)
        else:
            raise ValueError('Invalid branch filter.')
    direction_raw = (request.args.get('direction') or 'all').strip().lower()
    if direction_raw not in ('all', 'in', 'out'):
        raise ValueError('Invalid direction filter.')
    direction_filter = None if direction_raw == 'all' else direction_raw
    dates = []
    for key in ('start', 'end'):
        raw = (request.args.get(key) or '').strip()
        if not raw:
            dates.append(None)
            continue
        try:
            parsed = datetime.strptime(raw, '%Y-%m-%d').date()
            if parsed.isoformat() != raw:
                raise ValueError()
        except ValueError:
            raise ValueError('Invalid date format. Use YYYY-MM-DD.') from None
        dates.append(parsed)
    start_date, end_date = dates
    if start_date and end_date and start_date > end_date:
        raise ValueError('Start date must not be after end date.')
    search_q = (request.args.get('q') or request.args.get('voucher') or '').strip()
    return branch_filter, direction_filter, start_date, end_date, search_q


@app.route('/api/products/<int:product_id>/history', methods=['GET'])
def api_product_history(product_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    role = session.get('role')
    allow_all = role in ('manager', 'boss', 'accounting')
    current_branch_id = get_current_branch_id()
    product = db.session.get(Product, product_id)
    if not product or (not allow_all and product.branch_id != current_branch_id):
        return jsonify({'success': False, 'message': 'Product not found'}), 404
    try:
        branch_filter, direction_filter, start_date, end_date, search_q = _parse_item_history_filters(allow_all)
    except ValueError as error:
        return jsonify({'success': False, 'message': str(error)}), 400
    payload = build_item_history_payload(
        product,
        allow_all_branches=allow_all,
        current_branch_id=current_branch_id,
        branch_filter=branch_filter,
        direction_filter=direction_filter,
        start_date=start_date,
        end_date=end_date,
        search_q=search_q,
    )
    return jsonify({'success': True, **payload})


@app.route('/api/products/<int:product_id>/history/export', methods=['GET'])
def export_product_history(product_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    role = session.get('role')
    allow_all = role in ('manager', 'boss', 'accounting')
    current_branch_id = get_current_branch_id()
    product = db.session.get(Product, product_id)
    if not product or (not allow_all and product.branch_id != current_branch_id):
        return jsonify({'success': False, 'message': 'Product not found'}), 404
    try:
        branch_filter, direction_filter, start_date, end_date, search_q = _parse_item_history_filters(allow_all)
    except ValueError as error:
        return jsonify({'success': False, 'message': str(error)}), 400
    payload = build_item_history_payload(
        product,
        allow_all_branches=allow_all,
        current_branch_id=current_branch_id,
        branch_filter=branch_filter,
        direction_filter=direction_filter,
        start_date=start_date,
        end_date=end_date,
        search_q=search_q,
    )
    branch = db.session.get(Branch, current_branch_id) if current_branch_id else None
    report = build_item_history_report(
        payload['movements'],
        product_info=payload['product'],
        brand=get_receipt_identity(branch),
        branch_name='All shops' if allow_all else (branch.name if branch else ''),
        generated_by=session.get('username') or '',
        filters_text=describe_filters({
            'Shop': request.args.get('branch_id') or 'All',
            'Type': request.args.get('direction') or 'All',
            'From': request.args.get('start'),
            'To': request.args.get('end'),
            'Search': search_q or None,
        }),
        currency_suffix=get_currency_suffix(),
    )
    fmt = normalize_report_format(request.args.get('format') or 'xlsx')
    content = build_report_pdf(report) if fmt == 'pdf' else build_report_xlsx(report)
    response = make_response(content)
    response.headers['Content-Type'] = report_content_type(fmt)
    response.headers['Content-Disposition'] = report_disposition(
        report_filename(report['file_stem'], fmt), fmt
    )
    return response


@app.route('/api/products/<int:product_id>', methods=['GET', 'PUT', 'DELETE'])
def api_single_product(product_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    branch_id = get_current_branch_id()
    if get_requested_branch_id(default_to_current=True) != branch_id:
        return jsonify({'success': False, 'message': 'Active branch changed. Reload the page'}), 409
    product = Product.query.filter_by(id=product_id, branch_id=branch_id).first()
    if not product:
        return jsonify({'success': False, 'message': 'Product not found'}), 404

    if request.method == 'GET':
        data = serialize_product(product)
        data['promotions'] = [{
                'id': p.id,
                'discount_type': p.discount_type,
                'discount_value': p.discount_value,
                'start_date': p.start_date.isoformat(),
                'end_date': p.end_date.isoformat()
            } for p in product.promotions]
        return jsonify(data)

    elif request.method == 'PUT':
        is_multipart = request.content_type and 'multipart/form-data' in request.content_type.lower()
        data = request.form if is_multipart else (request.get_json() or {})
        if not data:
            return jsonify({'success': False, 'message': 'No data provided'}), 400

        try:
            accounting_active = begin_product_accounting_write()
        except AccountingError as error:
            db.session.rollback()
            return jsonify(success=False, message=error.message), error.status
        except OperationalError:
            db.session.rollback()
            return jsonify(success=False, message='Product changes are busy. Reload before retrying.'), 409

        if 'sku' in data:
            try:
                product.sku = validated_product_sku(data.get('sku'), branch_id, product_id)
            except ValueError as error:
                return jsonify(success=False, message=str(error)), 400
        if 'product_code' in data or 'product_number' in data:
            try:
                _, raw_code = extract_product_code_input(data)
                product.product_number = validated_product_code(raw_code, branch_id, product_id)
            except ValueError as error:
                return jsonify(success=False, message=str(error)), 400

        # Check for duplicate barcode within same branch
        if 'barcode' in data and data['barcode']:
            existing = Product.query.filter(
                Product.barcode == data['barcode'], 
                Product.id != product_id,
                Product.branch_id == branch_id
            ).first()
            if existing:
                return jsonify({'success': False, 'message': 'Barcode already in use'}), 400
            product.barcode = data['barcode']
        elif 'barcode' in data:
            product.barcode = None

        if 'name' in data:
            product.name = data.get('name', product.name)
        if 'price' in data:
            try:
                new_price = safe_to_decimal(data.get('price'), default=None)
            except (ValueError, TypeError):
                return jsonify({'success': False, 'message': 'Invalid price value'}), 400
            if new_price is None or new_price < 0:
                return jsonify({'success': False, 'message': 'Price cannot be negative'}), 400
            product.price = new_price
        if 'cost' in data:
            try:
                new_cost = safe_to_decimal(data.get('cost') or 0, default=Decimal('-1'))
            except (ValueError, TypeError):
                return jsonify({'success': False, 'message': 'Invalid cost value'}), 400
            if new_cost < 0:
                return jsonify({'success': False, 'message': 'Cost cannot be negative'}), 400
            product.cost = new_cost
        new_stock = None
        previous_stock_for_movement = int(product.stock or 0)
        if 'stock' in data:
            try:
                new_stock = int(data.get('stock'))
            except (ValueError, TypeError):
                return jsonify({'success': False, 'message': 'Invalid stock value'}), 400
            if new_stock < 0:
                return jsonify({'success': False, 'message': 'Stock cannot be negative'}), 400
            if not accounting_active:
                product.stock = new_stock

        if 'category_id' in data:
            category_id = data.get('category_id')
            if category_id:
                category = category_for_branch(category_id, branch_id)
                if not category:
                    return jsonify({'success': False, 'message': 'Category not found in this branch'}), 400
                product.category_id = category.id
                product.category = category.name
            else:
                product.category_id = None
                product.category = None
        elif 'category' in data:
            category_name = str(data.get('category') or '').strip()
            category = Category.query.filter(
                Category.branch_id == branch_id,
                db.func.lower(Category.name) == category_name.lower()
            ).first() if category_name else None
            if category_name and not category:
                return jsonify({'success': False, 'message': 'Category not found in this branch'}), 400
            product.category_id = category.id if category else None
            product.category = category.name if category else None
        if 'unit_id' in data:
            unit_id, unit_error = resolve_product_unit_id(
                data.get('unit_id'), allow_inactive_id=product.unit_id
            )
            if unit_error:
                return jsonify({'success': False, 'message': unit_error}), 400
            product.unit_id = unit_id
        if 'tax_rate' in data:
            try:
                new_tax_rate = safe_to_decimal(data.get('tax_rate') or 0, default=Decimal('-1'))
            except (ValueError, TypeError):
                return jsonify({'success': False, 'message': 'Invalid tax rate value'}), 400
            if new_tax_rate < 0:
                return jsonify({'success': False, 'message': 'Invalid tax rate value'}), 400
            product.tax_rate = new_tax_rate
        if 'reorder_point' in data:
            try:
                product.reorder_point = max(int(data.get('reorder_point') or 0), 0)
            except (ValueError, TypeError):
                return jsonify({'success': False, 'message': 'Invalid reorder point value'}), 400
        if 'reorder_quantity' in data:
            try:
                product.reorder_quantity = max(int(data.get('reorder_quantity') or 0), 0)
            except (ValueError, TypeError):
                return jsonify({'success': False, 'message': 'Invalid reorder quantity value'}), 400
        if 'reorder_enabled' in data:
            product.reorder_enabled = to_bool(data.get('reorder_enabled'), True)

        previous_photo = product.photo_filename
        new_photo = None
        remove_photo = str(data.get('remove_photo', '')).lower() in ('1', 'true', 'yes', 'on')
        if remove_photo and product.photo_filename:
            product.photo_filename = None

        photo_file = request.files.get('photo') if is_multipart else None
        if photo_file and photo_file.filename:
            try:
                new_photo = save_product_image(photo_file)
                product.photo_filename = new_photo
            except ProductImageTooLargeError as e:
                return jsonify({'success': False, 'message': str(e)}), 413
            except ValueError as e:
                return jsonify({'success': False, 'message': str(e)}), 400

        try:
            db.session.flush()
            if accounting_active and new_stock is not None and new_stock != product.stock:
                db.accounting.adjust_inventory({
                    'key': 'product-edit:' + uuid.uuid4().hex,
                    'location_id': db.accounting.location(branch_id).id,
                    'product_id': product.id,
                    'quantity': new_stock - product.stock,
                    'unit_cost': str(product.cost) if new_stock > product.stock else None,
                    'date': datetime.now(AUDIT_TIMEZONE).date().isoformat(),
                    'reason': 'Stock level updated through product edit',
                })
            if new_stock is not None and new_stock != previous_stock_for_movement:
                delta = new_stock - previous_stock_for_movement
                record_stock_movement(
                    product,
                    'in' if delta > 0 else 'out',
                    'manual_adjustment',
                    abs(delta),
                    branch_id=branch_id,
                    voucher='MANUAL-ADJUST',
                    notes=f'Manual stock edit ({previous_stock_for_movement} -> {new_stock})',
                )
            db.session.commit()
        except AccountingError as error:
            db.session.rollback()
            if new_photo:
                delete_product_image(new_photo)
            return jsonify(success=False, message=error.message), error.status
        except IntegrityError:
            db.session.rollback()
            if new_photo:
                delete_product_image(new_photo)
            return jsonify(success=False, message='Barcode, SKU, or Product Code already in use in this branch'), 409
        except OperationalError:
            db.session.rollback()
            if new_photo:
                delete_product_image(new_photo)
            return jsonify(success=False, message='Product changes are busy. Reload before retrying.'), 409
        if previous_photo and previous_photo != product.photo_filename:
            delete_product_image(previous_photo)
        return jsonify({'success': True, 'message': 'Product updated'})

    elif request.method == 'DELETE':
        # Deleting products is a manager (or owner) action: cashiers keep
        # selling and editing, but they can never remove catalog entries.
        if session.get('role') not in ('manager', 'boss'):
            return jsonify({
                'success': False,
                'message': 'Only a manager can delete products.'
            }), 403

        # A product that was already sold is only removed after the user
        # confirms the cleanup window, which retries with force=1 (keep the
        # sales history) and cascade=1 (also clear the other tabs it is used
        # in, for example warehouse, promotions and purchase order lines).
        force = to_bool(request.args.get('force'), False)
        cascade = to_bool(request.args.get('cascade'), False)
        if not (force and cascade):
            body = request.get_json(silent=True)
            if isinstance(body, dict):
                force = force or to_bool(body.get('force'), False)
                cascade = cascade or to_bool(body.get('cascade'), False)

        # Check confirmed procurement evidence under the same writer lock as receiving/invoicing.
        db.session.rollback()
        try:
            db.session.execute(text('BEGIN IMMEDIATE'))
        except OperationalError:
            db.session.rollback()
            return jsonify(success=False, message='Inventory is busy. Reload before retrying.'), 409
        product = Product.query.filter_by(id=product_id, branch_id=branch_id).first()
        if not product:
            return jsonify(success=False, message='Product not found'), 404
        accounting = getattr(db, 'accounting', None)
        if (accounting is not None and accounting.config() and (
                accounting.Layer.query.filter_by(product_id=product.id).first()
                or SaleItem.query.filter_by(product_id=product.id).first()
                or ReturnExchangeItem.query.filter_by(product_id=product.id).first())):
            db.session.rollback()
            return jsonify(success=False, message=(
                'This product is linked to accounting or retained financial history and cannot be deleted. '
                'Deactivate it or retain it for audit history.')), 409
        summary = get_product_dependency_summary(product)

        if summary['blocked_by']:
            return jsonify({
                'success': False,
                'requires_cascade': True,
                'blocked_by': summary['blocked_by'],
                'dependency_groups': summary['groups'],
                'product_name': product.name,
                'message': ('This product is linked to a purchase order with a goods receipt or invoice'
                            if 'purchase_order_items' in summary['blocked_by'] else
                            'Transfer this product out of the shared warehouse before deleting it'),
            }), 409

        if summary['removable_count'] and not cascade:
            return jsonify({
                'success': False,
                'requires_cascade': True,
                'has_sales_history': summary['has_sales_history'],
                'sales_history_count': summary['sales_history_count'],
                'dependency_groups': summary['groups'],
                'dependencies': {
                    group['key']: group['count'] for group in summary['groups']
                },
                'message': (
                    f"Cannot delete product '{product.name}': it is still used in other "
                    "tabs. Confirm deleting it everywhere."
                )
            }), 400

        if summary['has_sales_history'] and not force:
            return jsonify({
                'success': False,
                'has_sales_history': True,
                'requires_confirmation': True,
                'sales_history_count': summary['sales_history_count'],
                'message': f"Cannot delete product '{product.name}': it has sales history."
            }), 400

        photo_filename = product.photo_filename
        cleaned_up = {}
        history_kept = {}
        try:
            if cascade:
                cleaned_up = remove_product_catalog_records(product)
            if summary['has_sales_history']:
                # Keep every sale row (quantity, price, tax and the sale total)
                # so sales history and reports stay accurate; only the link to
                # the catalog entry that is going away is cleared.
                SaleItem.query.filter_by(product_id=product.id).update(
                    {'product_id': None}, synchronize_session=False
                )
                history_kept['sales_history_lines'] = summary['sales_history_count']
            if summary['returns_exchanges_count']:
                # Keep the refund/exchange rows too: unlinking them leaves the
                # refund money, the settlement and the already-returned
                # quantities exactly as they were.
                ReturnExchangeItem.query.filter_by(product_id=product.id).update(
                    {'product_id': None}, synchronize_session=False
                )
                history_kept['returns_exchanges_lines'] = summary[
                    'returns_exchanges_count']
            db.session.delete(product)
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return jsonify({
                'success': False,
                'message': 'Cannot delete product because it is referenced by existing records.'
            }), 400

        if photo_filename:
            delete_product_image(photo_filename)
        return jsonify({
            'success': True,
            'message': 'Product deleted',
            'cleaned_up': cleaned_up,
            'history_kept': history_kept
        })

@app.route('/api/products/<int:product_id>/dependencies', methods=['GET'])
def api_product_dependencies(product_id):
    """Report every tab a product is wired to before the manager deletes it."""
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    if session.get('role') not in ('manager', 'boss'):
        return jsonify({
            'success': False,
            'message': 'Only a manager can delete products.'
        }), 403

    branch_id = get_current_branch_id()
    if get_requested_branch_id(default_to_current=True) != branch_id:
        return jsonify({'success': False, 'message': 'Active branch changed. Reload the page'}), 409
    product = Product.query.filter_by(id=product_id, branch_id=branch_id).first()
    if not product:
        return jsonify({'success': False, 'message': 'Product not found'}), 404

    summary = get_product_dependency_summary(product)
    return jsonify({
        'success': True,
        'product_id': product.id,
        'product_name': product.name,
        'can_delete': not summary['blocked_by'],
        **summary
    })


@app.route('/api/products/search', methods=['GET'])
def api_search_products():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    query = request.args.get('q', '')
    if not query:
        return jsonify([])
    branch_id = get_current_branch_id()
    if get_requested_branch_id(default_to_current=True) != branch_id:
        return jsonify({'success': False, 'message': 'Active branch changed. Reload the page'}), 409

    products = Product.query.filter(
        (Product.name.ilike(f'%{query}%')) | 
        (Product.barcode.ilike(f'%{query}%')) |
        (Product.sku.ilike(f'%{query}%')) |
        (Product.product_number.ilike(f'%{query}%')) |
        (Product.category.ilike(f'%{query}%'))
    ).filter(Product.branch_id == branch_id).limit(10).all()
    return jsonify([{
        'id': p.id,
        'barcode': p.barcode,
        'sku': p.sku,
        'product_code': p.product_number,
        'product_number': p.product_number,
        'name': p.name,
        'price': p.price,
        'stock': p.stock,
        'tax_rate': p.tax_rate,
        'unit_symbol': p.unit_ref.symbol if p.unit_ref else None,
        'category_id': p.category_id,
        'photo_url': product_photo_url(p.photo_filename)
    } for p in products])

# ==================== Barcode Label Printing (thermal 3-up roll) ====================
# Physical label geometry in millimetres for the shop's sticker roll:
# 32 x 19 mm labels, 3 columns, 3 mm gaps. One printed browser page is one
# row (page height = label height + gap = the roll pitch) so the feeder gap
# sensor lines up with every row, matching how the receipt/slip windows print.
LABEL_COLUMNS = 3
LABEL_WIDTH_MM = 32.0
LABEL_HEIGHT_MM = 19.0
LABEL_GAP_MM = 3.0
LABEL_MAX_PER_PRODUCT = 500
MM_TO_PT = 2.83465

# Settings-adjustable label geometry with sane physical bounds so a typo in
# Settings can never produce an unprintable sheet.
LABEL_DEFAULTS = {
    'label_width_mm': LABEL_WIDTH_MM,
    'label_height_mm': LABEL_HEIGHT_MM,
    'label_gap_mm': LABEL_GAP_MM,
    'label_columns': LABEL_COLUMNS,
}
LABEL_SETTING_LIMITS = {
    'label_width_mm': (10.0, 200.0),
    'label_height_mm': (5.0, 100.0),
    'label_gap_mm': (0.0, 20.0),
    'label_columns': (1, 10),
}


def normalize_label_setting(key, value):
    """Validate one label geometry value; return None when unusable."""
    if key not in LABEL_SETTING_LIMITS:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if number != number or number in (float('inf'), float('-inf')):
        return None
    low, high = LABEL_SETTING_LIMITS[key]
    if number < low or number > high:
        return None
    return int(number) if key == 'label_columns' else round(number, 1)


def get_legacy_label_geometry(branch=None):
    """Effective label sheet geometry (stored settings with safe fallbacks)."""
    branch_id = branch.id if branch else None
    geometry = {}
    for key, fallback in LABEL_DEFAULTS.items():
        normalized = normalize_label_setting(key, get_branch_setting(key, fallback, branch_id))
        geometry[key] = fallback if normalized is None else normalized
    return complete_geometry(geometry)


def get_label_profiles(branch=None):
    """Branch-only saved profiles, or a non-destructive legacy default.

    Do not use installation-wide fallback for the profile document: a profile
    ID from another branch must never select stock in the current branch.
    """
    branch_id = branch.id if branch else get_current_branch_id() if has_request_context() else None
    setting = (AppSetting.query.filter_by(key=branch_setting_key(branch_id, 'label_profiles')).first()
               if branch_id is not None else None)
    if setting:
        try:
            return validate_profiles(json.loads(setting.value))
        except (ValueError, TypeError):
            # Invalid stored profiles must not silently print different stock.
            raise ValueError('Saved label profiles are invalid. Contact your administrator.') from None
    return get_legacy_label_profiles(branch)


def get_legacy_label_profiles(branch=None):
    geometry = get_legacy_label_geometry(branch)
    return {'default_profile_id': 'default', 'profiles': [
        {'id': 'default', 'name': 'Default label profile', 'printer_name': '',
         'enabled': True, 'geometry': {key: geometry[key] for key in (
             *LABEL_DEFAULTS, 'label_vertical_gap_mm', 'label_offset_x_mm', 'label_offset_y_mm')}}
    ]}


def get_label_geometry(branch=None, profile_id=None):
    return resolve_profile(get_label_profiles(branch), profile_id)['geometry']


def get_label_profiles_revision(branch=None):
    return get_label_profiles_snapshot(branch)[1]


def get_label_profiles_snapshot(branch=None):
    """Capture payload and token together; never pair an old layout/new token."""
    branch_id = branch.id if branch else get_current_branch_id() if has_request_context() else None
    stored = AppSetting.query.filter_by(key=branch_setting_key(branch_id, 'label_profiles')).first()
    raw = stored.value if stored else None
    document = validate_profiles(json.loads(raw)) if raw is not None else get_legacy_label_profiles(branch)
    return document, profiles_revision(branch_id, raw, document)


def label_profiles_conflict():
    db.session.rollback()
    message = 'Label profiles changed. Reload settings and use label profiles to save your changes.'
    return jsonify(success=False, code='label_profiles_conflict', message=message, error=message), 409


def build_label_barcode_svg(value, max_width_mm=29.0, height_mm=8.0):
    """Render a Code128 barcode as inline SVG sized to fit the label.

    The old PDF path used a fixed bar width, so longer barcodes overflowed the
    32 mm label. Here the natural width is measured at barWidth=1.0 and the
    bars are scaled down to fit. The SVG root is stamped with physical mm
    dimensions (reportlab emits unit-less point values, which browsers would
    otherwise read as px and print 25% too small); the viewBox keeps the
    drawing crisp at that size.
    """
    text = str(value or '').strip() or '0'
    max_width_pt = max_width_mm * MM_TO_PT
    bar_height_pt = height_mm * MM_TO_PT
    bar_width = 1.0
    drawing = createBarcodeDrawing(
        'Code128', value=text, barHeight=bar_height_pt, barWidth=bar_width,
    )
    # reportlab rounds each bar to whole render units, so one proportional
    # step can still overshoot; shrink against the measured width until the
    # barcode fits the label (a couple of iterations in practice).
    for _ in range(8):
        actual_width = float(drawing.width or 0)
        if actual_width <= 0 or actual_width <= max_width_pt:
            break
        bar_width = max(0.05, bar_width * (max_width_pt / actual_width) * 0.98)
        drawing = createBarcodeDrawing(
            'Code128', value=text, barHeight=bar_height_pt, barWidth=bar_width,
        )
    svg = renderSVG.drawToString(drawing)
    if isinstance(svg, bytes):
        svg = svg.decode('utf-8')
    start = svg.find('<svg')
    if start == -1:
        return ''
    svg = svg[start:]
    width_mm = float(drawing.width or 0) / MM_TO_PT
    height_mm_actual = float(drawing.height or 0) / MM_TO_PT
    svg = re.sub(r'(<svg[^>]*?)width="[^"]*"', rf'\1width="{width_mm:.2f}mm"', svg, count=1)
    svg = re.sub(r'(<svg[^>]*?)height="[^"]*"', rf'\1height="{height_mm_actual:.2f}mm"', svg, count=1)
    return svg


@app.route('/api/products/barcode_labels/print', methods=['POST'])
def print_barcode_labels():
    """Print-ready thermal rows using the job's branch-scoped label profile."""
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    if session.get('role') not in ADMIN_ROLES:
        return jsonify({'success': False, 'message': 'Manager access required'}), 403

    try:
        label_document, label_revision = get_label_profiles_snapshot()
    except (ValueError, TypeError):
        return jsonify(success=False, message='Saved label profiles are invalid. Contact your administrator.'), 400
    supplied_revision = request.form.get('label_profiles_revision')
    if supplied_revision is not None and supplied_revision != label_revision:
        return label_profiles_conflict()
    try:
        product_ids = [int(chunk.strip()) for chunk in
                       str(request.form.get('product_ids') or '').split(',')]
    except ValueError:
        return jsonify(success=False, message='Invalid product selection'), 400

    try:
        quantities = json.loads(request.form.get('quantities') or '{}')
        if not isinstance(quantities, dict):
            quantities = {}
    except (TypeError, ValueError, json.JSONDecodeError):
        quantities = {}

    try:
        product_ids, quantities = bounded_label_selection(product_ids, quantities)
    except ValueError as error:
        return jsonify(success=False, message=str(error)), 400

    products = Product.query.filter(
        Product.id.in_(product_ids), Product.branch_id == get_current_branch_id()
    ).all()
    if not products:
        return jsonify({'success': False, 'message': 'No products found'}), 404
    products_by_id = {product.id: product for product in products}

    labels = []
    try:
        profile = resolve_profile(label_document, request.form.get('profile_id'))
    except ValueError as error:
        return jsonify({'success': False, 'message': str(error)}), 400
    geometry = profile['geometry']
    # Barcode footprint scales with the configured label so content always fits.
    svg_max_width = max(5.0, geometry['label_width_mm'] - 3.0)
    svg_height = max(4.0, min(12.0, geometry['label_height_mm'] * 0.45))
    for product_id in product_ids:  # keep the order the user selected
        product = products_by_id.get(product_id)
        if not product:
            continue
        try:
            qty = int(quantities.get(str(product_id), 1))
        except (TypeError, ValueError):
            qty = 1
        qty = max(1, min(qty, LABEL_MAX_PER_PRODUCT))
        label = {
            'svg': build_label_barcode_svg(
                product.barcode or str(product.id),
                max_width_mm=svg_max_width,
                height_mm=svg_height,
            ),
            'name': product.name or f'Product #{product.id}',
            'price_display': format_currency(product.price),
        }
        for _ in range(qty):
            labels.append(label)

    columns = geometry['label_columns']
    rows = []
    for index in range(0, len(labels), columns):
        chunk = labels[index:index + columns]
        rows.append({'labels': chunk, 'fillers': range(columns - len(chunk))})

    response = make_response(render_template(
        'barcode_labels.html',
        rows=rows,
        geometry=geometry,
        profile=profile,
        label_count=len(labels),
        auto_print=request.args.get('autoprint') == '1',
    ))
    response.headers['Cache-Control'] = 'private, no-store, max-age=0'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@app.route('/api/products/barcode_labels', methods=['POST'])
def generate_barcode_labels():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    if session.get('role') not in ADMIN_ROLES:
        return jsonify({'success': False, 'message': 'Manager access required'}), 403

    data = request.get_json()
    if not isinstance(data, dict) or 'product_ids' not in data:
        return jsonify({'success': False, 'message': 'Missing product IDs'}), 400
    if (not isinstance(data['product_ids'], list)
            or any(type(value) is not int for value in data['product_ids'])
            or not isinstance(data.get('quantities', {}), dict)):
        return jsonify({'success': False, 'message': 'Invalid product IDs or label quantities'}), 400

    try:
        label_document, label_revision = get_label_profiles_snapshot()
    except (ValueError, TypeError):
        return jsonify(success=False, message='Saved label profiles are invalid. Contact your administrator.'), 400
    if ('label_profiles_revision' in data
            and data['label_profiles_revision'] != label_revision):
        return label_profiles_conflict()
    try:
        product_ids, quantities = bounded_label_selection(data['product_ids'], data.get('quantities', {}))
    except ValueError as error:
        return jsonify(success=False, message=str(error)), 400

    try:

        products = Product.query.filter(
            Product.id.in_(product_ids), Product.branch_id == get_current_branch_id()
        ).all()
        if not products:
            return jsonify({'success': False, 'message': 'No products found'}), 404

        try:
            profile = resolve_profile(label_document, data.get('profile_id'))
        except ValueError as error:
            return jsonify({'success': False, 'message': str(error)}), 400
        geometry = profile['geometry']
        columns = geometry['label_columns']
        label_width = geometry['label_width_mm'] * MM_TO_PT
        label_height = geometry['label_height_mm'] * MM_TO_PT
        horizontal_gap = geometry['label_gap_mm'] * MM_TO_PT
        page_width = geometry['page_width_mm'] * MM_TO_PT
        page_height = geometry['row_pitch_mm'] * MM_TO_PT
        offset_x = geometry['label_offset_x_mm'] * MM_TO_PT
        offset_y = geometry['label_offset_y_mm'] * MM_TO_PT
        buffer = io.BytesIO()
        from reportlab.pdfgen.canvas import Canvas
        from xml.sax.saxutils import escape
        canvas = Canvas(buffer, pagesize=(page_width, page_height))
        canvas.setTitle(f"Barcode labels - {profile['name']}")
        normal_style = getSampleStyleSheet()['Normal']
        normal_style.fontSize = 6
        normal_style.leading = 7
        normal_style.alignment = 1
        labels = []
        products_by_id = {product.id: product for product in products}
        for product_id in product_ids:
            product = products_by_id.get(product_id)
            if product is None:
                continue
            try:
                qty = int(quantities.get(str(product.id), 1))
            except (TypeError, ValueError):
                qty = 1
            labels.extend([product] * max(1, min(qty, LABEL_MAX_PER_PRODUCT)))
        for index in range(0, len(labels), columns):
            for column, product in enumerate(labels[index:index + columns]):
                x = column * (label_width + horizontal_gap)
                bottom = page_height - label_height
                canvas.saveState()
                clip = canvas.beginPath()
                clip.rect(x, bottom, label_width, label_height)
                canvas.clipPath(clip, stroke=0, fill=0)
                inset = 0.8 * MM_TO_PT
                content_width = max(1, label_width - 2 * inset - offset_x)
                drawing = createBarcodeDrawing(
                    'Code128', value=product.barcode or str(product.id),
                    barHeight=max(4, min(12, geometry['label_height_mm'] * .45)) * MM_TO_PT,
                    barWidth=1.0,
                )
                scale = min(1, content_width / drawing.width)
                available_height = max(1, label_height - 2 * inset - offset_y)
                text_height = min(21, available_height * .5)
                barcode_height = min(drawing.height, max(1, available_height - text_height - 3))
                top = page_height - inset - offset_y
                canvas.saveState()
                canvas.translate(x + inset + offset_x + (content_width - drawing.width * scale) / 2,
                                 top - barcode_height)
                canvas.scale(scale, barcode_height / drawing.height)
                renderPDF.draw(drawing, canvas, 0, 0)
                canvas.restoreState()
                name_text = (product.name or f'Product #{product.id}')[:160]
                name = Paragraph(escape(name_text), normal_style)
                _, height = name.wrap(content_width, label_height)
                max_name_height = max(1, text_height - 7)
                # Match HTML's bounded product name and always reserve the price.
                while height > max_name_height and len(name_text) > 1:
                    name_text = name_text[:-1]
                    name = Paragraph(escape(name_text) + '…', normal_style)
                    _, height = name.wrap(content_width, label_height)
                name_top = top - barcode_height - 1
                name.drawOn(canvas, x + inset + offset_x, name_top - height)
                price = Paragraph(escape(format_currency(product.price)), normal_style)
                _, height_price = price.wrap(content_width, label_height)
                price.drawOn(canvas, x + inset + offset_x, name_top - height - height_price - 1)
                canvas.restoreState()
            canvas.showPage()
        canvas.save()
        buffer.seek(0)

        response = make_response(buffer.getvalue())
        response.headers['Content-Type'] = 'application/pdf'
        response.headers['Content-Disposition'] = 'inline; filename=barcode_labels.pdf'
        response.headers['Cache-Control'] = 'private, no-store, max-age=0'
        return response

    except Exception as e:
        app.logger.error(f"Error generating barcode labels: {str(e)}")
        return jsonify({'success': False, 'message': f'Error generating labels: {str(e)}'}), 500

@app.route('/api/sales/<string:transaction_id>', methods=['DELETE'])
@manager_or_boss_required
def api_delete_sale_history(transaction_id):
    from record_management import delete_sale
    data = request.get_json(silent=True)
    result, status = delete_sale(db, globals(), transaction_id,
        branch_id=get_current_branch_id(),
        confirm=data.get('confirm', False) if isinstance(data, dict) else False,
        restock=data.get('restock', False) if isinstance(data, dict) else False,
        actor_id=session.get('user_id'))
    return jsonify(result), status


@app.route('/api/sales', methods=['POST'])
def api_create_sale():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    if session.get('role') not in ('manager', 'boss', 'cashier'):
        return jsonify({'success': False, 'message': 'POS checkout is not available for this account role'}), 403

    data = request.get_json(silent=True)
    try:
        validate_checkout(data)
    except CheckoutValidationError as error:
        return jsonify(success=False, code='invalid_checkout', message=str(error)), 400

    # SQLite can raise "database is locked" under concurrent POS writes; retry the
    # whole transaction (stock checks + guarded decrements) up to 3 times before failing.
    max_attempts = 3
    for attempt in range(max_attempts):
        try:
            return _create_sale_transaction(data)
        except OperationalError as exc:
            db.session.rollback()
            if 'database is locked' in str(exc).lower() and attempt < max_attempts - 1:
                time.sleep(0.2 * (attempt + 1))
                app.logger.warning(f"Sale transaction hit DB lock (attempt {attempt + 1}); retrying...")
                continue
            app.logger.error(f"Error creating sale: {str(exc)}")
            return jsonify(success=False, code='retry_later',
                           message='Checkout is temporarily unavailable. Retry the same transaction ID.'), 503
        except IntegrityError:
            # Two concurrent requests raced on the same client transaction_id:
            # both passed the "does it exist" check, then one hit the UNIQUE
            # constraint on insert. The winner may not have committed yet, so
            # re-run the whole transaction — the pre-check will find the sale
            # and reply as an idempotent replay instead of an error.
            db.session.rollback()
            client_txn_id = str(data.get('transaction_id') or '').strip()
            if not client_txn_id:
                app.logger.error("IntegrityError creating sale")
                return jsonify({'success': False, 'message': 'Error creating sale'}), 500
            replay = _checkout_replay(data, get_current_branch_id())
            if replay is not None:
                return replay
            if attempt < max_attempts - 1:
                time.sleep(0.2)
                continue
            app.logger.error("IntegrityError creating sale; replay not found after retries")
            return jsonify({'success': False, 'message': 'Error creating sale'}), 500

    return jsonify({'success': False, 'message': 'Error creating sale'}), 500


def _sale_replay_response(existing):
    """Idempotent replay response for a sale that already exists."""
    if not cashier_can_access_sale(existing):
        return jsonify({'success': False, 'message': 'Sale not found'}), 404
    response = {
        'success': True,
        'message': 'Sale already synced',
        'transaction_id': existing.transaction_id,
        'total': money_float(existing.total),
        'refund_amount': money_float(existing.refund_amount),
        'payment_method': existing.payment_method,
        'payment_breakdown': get_sale_payment_breakdown(existing),
        'duplicate': True,
    }
    existing_date = getattr(existing, 'date', None)
    if existing_date is not None:
        response['created_at'] = existing_date.isoformat()
    return jsonify(response), 200


def _checkout_replay(data, branch_id):
    """Resolve a retry before consulting mutable customers, stock or pricing."""
    key = data.get('transaction_id')
    if not key:
        return None
    ledger = db.session.get(CheckoutRequest, key)
    if ledger:
        if ledger.branch_id != branch_id or ledger.user_id != session.get('user_id'):
            if session.get('role') == 'cashier':
                return jsonify(success=False, message='Sale not found'), 404
            return jsonify(success=False, code='idempotency_conflict',
                           message='Transaction ID is not available for this account and branch.'), 409
        if ledger.fingerprint != checkout_fingerprint(data):
            return jsonify(success=False, code='idempotency_conflict',
                           message='Transaction ID was already used with a different checkout. Keep the original payload for reconciliation.'), 409
        if db.session.get(DeletedSaleRequest, key):
            return jsonify(success=False, code='checkout_conflict',
                           message='This transaction was processed and its history deleted. It cannot be synced again.'), 409
        response = json.loads(ledger.response_json)
        response.update(duplicate=True, message='Sale already synced')
        return jsonify(response), 200
    if db.session.get(DeletedSaleRequest, key):
        return jsonify(success=False, code='checkout_conflict',
                       message='This transaction was processed and its history deleted. It cannot be synced again.'), 409
    existing = Sale.query.filter_by(transaction_id=key).first()
    if existing:
        if existing.branch_id != branch_id or not cashier_can_access_sale(existing):
            return jsonify(success=False, message='Sale not found'), 404
        # Pre-upgrade sales have no immutable request fingerprint. Do not guess
        # one from mutable/deletable sale items and report an unsafe success.
        return jsonify(success=False, code='legacy_checkout_review',
                       message='This transaction predates retry verification. A manager must reconcile its original receipt; it has not been recreated.'), 409
    return None


def _create_sale_transaction(data, quote_only=False, verified_payment_id=None,
                             recovery_audit=None):
    """Run a single sale transaction. Raises OperationalError on DB lock so the caller can retry."""
    try:
        # Provider quote/completion also calls this helper directly. Apply the
        # same finite-number and item-shape checks at that boundary.
        validate_checkout(data)
        if not quote_only and db.engine.dialect.name == 'sqlite':
            # Serialize checkout with history deletion BEFORE reading either
            # idempotency guard. SELECT alone need not start a real transaction
            # in sqlite3 legacy mode, allowing deletion between guard reads and
            # INSERT otherwise. Both callers enter with read-only sessions:
            # ordinary checkout and payment completion (intent already durable).
            db.session.rollback()
            db.session.execute(text('BEGIN IMMEDIATE'))
            # Validation/replay early returns are released by request teardown;
            # payment completion also explicitly rolls back after this call.
        if recovery_audit:
            # SQLite's BEGIN IMMEDIATE transition above deliberately rolls back
            # the prior read transaction. Install the persisted manager actor
            # only after that boundary so every business write is audited to it.
            db.session.info['_audit_actor_override'] = recovery_audit['actor']
        branch_id = get_current_branch_id()
        context = data.get('checkout_context') or {}
        if context and (str(context['branch_id']) != str(branch_id)
                        or str(context['user_id']) != str(session.get('user_id'))):
            return jsonify(success=False, code='checkout_conflict',
                           message='Checkout belongs to a different account or branch.'), 409
        if not quote_only:
            replay = _checkout_replay(data, branch_id)
            if replay is not None:
                return replay
        customer_id = data.get('customer_id')
        payment_method = str(data.get('payment_method') or 'cash').strip().lower()
        if payment_method == 'split_payment' and customer_id:
            return jsonify({'success': False, 'message': 'Split payment cannot be charged to a customer account'}), 400
        if customer_id:
            customer = Customer.query.filter_by(id=customer_id, branch_id=branch_id).first()
            if not customer:
                return jsonify({'success': False, 'message': 'Customer not found in current branch'}), 404
        if session.get('role') == 'cashier' and payment_method == 'debt':
            return jsonify({'success': False, 'message': 'Manager access required for credit sales'}), 403
        if payment_method == 'debt' and not customer_id:
            return jsonify(success=False, message='A customer is required for credit sales; the debt cannot be omitted.'), 400
        # Idempotency guard for offline sales: if the client already sent this
        # transaction_id (e.g. a retried sync after a lost response), return the
        # original sale instead of creating a duplicate.
        client_txn_id = str(data.get('transaction_id') or '').strip()
        if client_txn_id and not quote_only and verified_payment_id is None:
            reserved_payment = PaymentIntent.query.filter_by(transaction_id=client_txn_id).first()
            if reserved_payment:
                return jsonify(success=False, message='This checkout belongs to a saved payment. Resume it from MyanMyanPay.'), 409

        # Delivery is validated before the totals: an "already paid" delivery fee
        # is charged with this sale, so it must be part of the cart total that
        # the cashier, the receipt and the sales history all see.
        delivery_payload = data.get('delivery') or {}
        delivery_request = None
        delivery_fee_amount = Decimal('0.00')
        delivery_payment_status = DEFAULT_DELIVERY_PAYMENT_STATUS
        delivery_fee_included = False
        if delivery_payload.get('enabled'):
            delivery_recipient_name = (delivery_payload.get('recipient_name') or '').strip()
            delivery_recipient_phone = (delivery_payload.get('recipient_phone') or '').strip()
            delivery_address = (delivery_payload.get('delivery_address') or '').strip()
            if not delivery_recipient_name or not delivery_recipient_phone or not delivery_address:
                return jsonify({'success': False, 'message': 'Recipient name, phone and address are required for delivery'}), 400
            delivery_payment_status, payment_error = parse_delivery_payment_status(delivery_payload)
            if payment_error:
                return jsonify({'success': False, 'message': payment_error}), 400
            delivery_fee_amount, fee_error = parse_delivery_fee(delivery_payload)
            if fee_error:
                return jsonify({'success': False, 'message': fee_error}), 400
            if delivery_payment_status == DELIVERY_PAYMENT_PAID and delivery_fee_amount > 0:
                if payment_method == 'debt':
                    return jsonify({'success': False, 'message': 'A credit sale cannot be marked as already paid for delivery'}), 400
                delivery_fee_included = True
            delivery_request = {
                'recipient_name': delivery_recipient_name,
                'recipient_phone': delivery_recipient_phone,
                'delivery_address': delivery_address,
                'township': (delivery_payload.get('township') or '').strip() or None,
                'instructions': (delivery_payload.get('instructions') or '').strip() or None,
                'courier_name': (delivery_payload.get('courier_name') or '').strip() or None,
                'courier_phone': (delivery_payload.get('courier_phone') or '').strip() or None,
                'tracking_code': (delivery_payload.get('tracking_code') or '').strip() or None,
                'priority': normalize_delivery_priority(delivery_payload.get('priority')),
                'scheduled_at': parse_iso_datetime(delivery_payload.get('scheduled_at')),
            }

        # Calculate totals
        subtotal = Decimal('0.00')
        tax_total = Decimal('0.00')
        items = []

        for item in data['items']:
            product = Product.query.filter_by(id=item['product_id'], branch_id=branch_id).first()
            if not product:
                return jsonify({'success': False, 'message': f'Product {item["product_id"]} not found'}), 404

            quantity = int(item.get('quantity', 0))
            if quantity <= 0:
                return jsonify({'success': False, 'message': 'Quantity must be greater than 0'}), 400

            if quantity > product.stock:
                return jsonify({'success': False, 'message': f'Insufficient stock for {product.name}. Available: {product.stock}'}), 400

            price = to_decimal(item.get('price', 0))
            if price < 0:
                return jsonify({'success': False, 'message': 'Price cannot be negative'}), 400

            # Server-side promotion validation: a new checkout price below the
            # product's normal price is only accepted when it matches a currently
            # active promotion. A verified payment is different: its immutable
            # checkout was validated before the provider order was created, and
            # completion below still requires the captured amount to exactly match
            # that saved checkout. Honor that frozen price so a later promotion
            # expiry or catalogue price edit cannot strand already-captured money.
            normal_price = to_decimal(product.price or 0)
            if context.get('offline'):
                if ('tax_rate' not in item or to_decimal(item['tax_rate']) != to_decimal(product.tax_rate or 0)):
                    return jsonify(success=False, code='checkout_conflict',
                                   message='Tax changed since offline checkout. Manager review required.'), 409
                if price != normal_price and not any(
                        price == promo_price for promo_price in active_promotion_prices(product)):
                    return jsonify(success=False, code='checkout_conflict',
                                   message='Price changed since offline checkout. Manager review required.'), 409
            if price < normal_price and verified_payment_id is None:
                promo_prices = active_promotion_prices(product)
                if not any(abs(price - promo_price) <= Decimal('0.01') for promo_price in promo_prices):
                    return jsonify({'success': False, 'message': 'Invalid price or expired promotion'}), 400

            item_total = price * quantity
            item_tax = (item_total * to_decimal(product.tax_rate or 0) / Decimal('100')).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            
            subtotal += item_total
            tax_total += item_tax
            
            item_discount = round_money(max(normal_price - price, Decimal('0')) * quantity)
            items.append({
                'product': product,
                'price': round_money(price),
                'original_price': round_money(normal_price),
                'discount_amount': item_discount,
                'quantity': quantity,
                'tax': item_tax
            })

        coupon_code = str(data.get('coupon_code') or '').strip().upper()
        coupon_discount = Decimal('0.00')
        applied_coupon = None
        if coupon_code:
            applied_coupon = Coupon.query.filter_by(code=coupon_code, branch_id=branch_id).first()
            if not applied_coupon:
                return jsonify({'success': False, 'message': 'Invalid coupon code'}), 400
            myanmar_tz2 = pytz.timezone('Asia/Yangon')
            now2 = datetime.now(myanmar_tz2)
            if not applied_coupon.is_active:
                return jsonify({'success': False, 'message': 'Coupon is inactive'}), 400
            if applied_coupon.start_date:
                sd = applied_coupon.start_date if applied_coupon.start_date.tzinfo else myanmar_tz2.localize(applied_coupon.start_date)
                if now2 < sd:
                    return jsonify({'success': False, 'message': 'Coupon not yet valid'}), 400
            if applied_coupon.end_date:
                ed = applied_coupon.end_date if applied_coupon.end_date.tzinfo else myanmar_tz2.localize(applied_coupon.end_date)
                if now2 > ed:
                    return jsonify({'success': False, 'message': 'Coupon expired'}), 400
            if applied_coupon.usage_limit is not None and (applied_coupon.used_count or 0) >= applied_coupon.usage_limit:
                return jsonify({'success': False, 'message': 'Coupon usage limit reached'}), 400
            if applied_coupon.min_subtotal and subtotal < to_decimal(applied_coupon.min_subtotal):
                return jsonify({'success': False, 'message': 'Minimum subtotal not met'}), 400
            if applied_coupon.discount_type == 'percent':
                coupon_discount = (subtotal * to_decimal(applied_coupon.discount_value or 0) / Decimal('100')).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            else:
                coupon_discount = to_decimal(applied_coupon.discount_value or 0).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

        rounding_settings = get_rounding_settings()
        rounding_result = compute_sale_rounding(
            subtotal=subtotal,
            raw_tax=tax_total,
            delivery_fee=delivery_fee_amount if delivery_fee_included else Decimal('0.00'),
            coupon_discount=coupon_discount,
            payment_method=payment_method,
            settings=rounding_settings,
            item_taxes=[item['tax'] for item in items],
        )
        rounding_details = build_rounding_details(rounding_result, rounding_settings, payment_method)
        tax_total = rounding_result['tax']
        if rounding_result['item_taxes'] is not None:
            for item, allocated_tax in zip(items, rounding_result['item_taxes']):
                item['tax'] = allocated_tax
        coupon_discount = rounding_result['coupon_discount']
        rounding_adjustment = rounding_result['rounding_adjustment']
        total = rounding_result['total']
        total_rounded = round_money(total)
        if context and finite_amount(context['expected_total'], 'Expected total') != total_rounded:
            return jsonify(success=False, code='checkout_conflict',
                           message='Checkout total changed. Original cash and receipt were not altered; manager review required.'), 409

        allowed_payment_methods = {'cash', 'credit_card', 'debit_card', 'mobile_payment', 'debt', 'split_payment'}
        if payment_method not in allowed_payment_methods:
            return jsonify({'success': False, 'message': 'Invalid payment method'}), 400
        payment_breakdown = None
        cash_received_raw = data.get('cash_received')
        cash_received = None
        refund_amount = 0.0

        if payment_method == 'split_payment':
            if data.get('customer_id'):
                return jsonify({'success': False, 'message': 'Split payment cannot be charged to a customer account'}), 400
            try:
                payment_breakdown = normalize_payment_breakdown(data.get('payment_breakdown'), total_rounded)
            except (TypeError, ValueError, ArithmeticError) as error:
                return jsonify({'success': False, 'message': str(error)}), 400
            cash_amount = payment_breakdown.get('cash', Decimal('0.00'))
            if cash_amount:
                cash_received = cash_amount
            payment_breakdown = {method: float(amount) for method, amount in payment_breakdown.items()}
        elif payment_method == 'cash':
            if cash_received_raw in (None, ''):
                return jsonify({'success': False, 'message': 'Cash received is required for cash payment'}), 400
            try:
                cash_received_decimal = to_decimal(cash_received_raw)
            except Exception:
                return jsonify({'success': False, 'message': 'Invalid cash received amount'}), 400

            if cash_received_decimal < 0:
                return jsonify({'success': False, 'message': 'Cash received cannot be negative'}), 400

            cash_received = round_money(cash_received_decimal)
            refund_decimal = (cash_received_decimal - to_decimal(total_rounded)).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            if refund_decimal < 0:
                return jsonify({'success': False, 'message': 'Cash received is less than total amount'}), 400
            refund_amount = round_money(refund_decimal)
        
        mobile_amount = (payment_breakdown or {}).get('mobile_payment', 0) if payment_method == 'split_payment' else (total_rounded if payment_method == 'mobile_payment' else 0)
        if quote_only:
            return {'total': str(total_rounded), 'mobile_amount': str(mobile_amount)}
        from payment_routes import manual_payment_allowed
        if mobile_amount and (not manual_payment_allowed() or verified_payment_id is not None):
            if verified_payment_id is None:
                return jsonify(success=False, message='Verified MyanMyanPay payment is required. Use the payment checkout.'), 409
            intent = db.session.get(PaymentIntent, verified_payment_id)
            if (not intent or intent.status != 'SUCCESS'
                    or intent.branch_id != branch_id or intent.user_id != session['user_id']
                    or intent.transaction_id != client_txn_id
                    or to_decimal(intent.amount) != to_decimal(mobile_amount)
                    or intent.currency != get_currency_code()):
                return jsonify(success=False, message='Payment does not match this checkout.'), 409
            # Claim within the SAME transaction as sale/stock changes. Concurrent
            # completions cannot spend one payment twice; rollback releases claim.
            claimed = PaymentIntent.query.filter_by(
                id=intent.id, status='SUCCESS', sale_transaction_id=None).update(
                    {'sale_transaction_id': client_txn_id}, synchronize_session=False)
            if claimed != 1:
                db.session.rollback()
                return jsonify(success=False, message='Payment was already used.'), 409

        myanmar_tz = pytz.timezone('Asia/Yangon')
        sale_time = datetime.now(myanmar_tz)
        sale_branch_id = get_current_branch_id()
        active_shift = shift_operations.get_active_shift(
            db, CashierShift, session['user_id'], sale_branch_id
        )

        # Create sale record
        sale = Sale(
            transaction_id=client_txn_id or str(uuid.uuid4()),
            date=sale_time,
            total=total_rounded,
            tax=round_money(tax_total),
            cash_received=cash_received,
            refund_amount=refund_amount,
            payment_method=payment_method,
            payment_breakdown=json.dumps(payment_breakdown, ensure_ascii=False) if payment_breakdown else None,
            customer_id=customer.id if customer_id else None,
            user_id=session['user_id'],
            branch_id=sale_branch_id,
            shift_id=active_shift.id if active_shift else None,
            coupon_code=applied_coupon.code if applied_coupon else None,
            coupon_discount=round_money(coupon_discount),
            rounding_adjustment=round_money(rounding_adjustment)
        )
        db.session.add(sale)
        db.session.flush()  # To get the sale.id before commit
        if applied_coupon is not None:
            if applied_coupon.usage_limit is not None:
                # Atomic claim: only one checkout can consume the last remaining
                # use, even when several requests pass the pre-check concurrently.
                claimed = Coupon.query.filter(
                    Coupon.id == applied_coupon.id,
                    Coupon.used_count < applied_coupon.usage_limit
                ).update({Coupon.used_count: Coupon.used_count + 1},
                         synchronize_session=False)
                if claimed != 1:
                    db.session.rollback()
                    return jsonify({'success': False, 'message': 'Coupon usage limit reached'}), 400
            else:
                applied_coupon.used_count = (applied_coupon.used_count or 0) + 1

        # Create sale items
        for item in items:
            sale_item = SaleItem(
                sale_id=sale.id,
                product_id=item['product'].id,
                quantity=item['quantity'],
                price=item['price'],
                original_price=item['original_price'],
                discount_amount=item['discount_amount'],
                tax=round_money(item['tax'])
            )
            db.session.add(sale_item)
            # Update product stock atomically: only decrement when sufficient stock remains.
            # This prevents overselling when two concurrent sales race past the app-level check.
            stock_result = db.session.execute(
                text('UPDATE product SET stock = stock - :qty WHERE id = :pid AND stock >= :qty'),
                {'qty': item['quantity'], 'pid': item['product'].id}
            )
            if stock_result.rowcount == 0:
                db.session.rollback()
                return jsonify({'success': False, 'message': f'Insufficient stock for {item["product"].name}. Available: {item["product"].stock}'}), 400
            # The ORM instance can be stale after our raw guarded UPDATE,
            # especially when this basket contains the same product twice.
            # Audit the actual transition under this transaction's writer lock.
            current_stock = db.session.execute(
                text('SELECT stock FROM product WHERE id = :pid'),
                {'pid': item['product'].id},
            ).scalar_one()
            previous_stock = int(current_stock) + item['quantity']
            record_audit_event(
                category='Inventory', action='update', entity_type='Product',
                entity_id=item['product'].id, entity_label=item['product'].name,
                branch_id=sale.branch_id,
                changes={'stock': {
                    'before': previous_stock,
                    'after': previous_stock - item['quantity'],
                }},
                summary=f"Sale {sale.transaction_id}: reduced {item['product'].name} stock by {item['quantity']}",
            )

        # Handle debt transactions if customer_id is provided
        if payment_method == 'debt' and data.get('customer_id'):
            customer_id = data['customer_id']
            customer = Customer.query.filter_by(id=customer_id, branch_id=sale.branch_id).first()
            if not customer:
                return jsonify({'success': False, 'message': 'Customer not found'}), 404
            
            # Create a debt record for this sale
            debt = Debt(
                customer_id=customer_id,
                sale_id=sale.id,
                amount=round_money(total),
                balance=round_money(total),
                notes=f'Sale transaction {sale.transaction_id}',
                branch_id=sale.branch_id
            )
            db.session.add(debt)
            
            # Update sale payment method to indicate debt
            sale.payment_method = 'debt'

        if delivery_request:
            delivery = Delivery(
                delivery_number=generate_delivery_number(),
                sale_id=sale.id,
                customer_id=data.get('customer_id'),
                stage='to_deliver',
                priority=delivery_request['priority'],
                payment_status=delivery_payment_status,
                fee_included_in_sale=delivery_fee_included,
                recipient_name=delivery_request['recipient_name'],
                recipient_phone=delivery_request['recipient_phone'],
                delivery_address=delivery_request['delivery_address'],
                township=delivery_request['township'],
                instructions=delivery_request['instructions'],
                courier_name=delivery_request['courier_name'],
                courier_phone=delivery_request['courier_phone'],
                tracking_code=delivery_request['tracking_code'],
                delivery_fee=float(delivery_fee_amount),
                scheduled_at=delivery_request['scheduled_at'],
                created_by=session.get('user_id'),
                branch_id=sale.branch_id
            )
            db.session.add(delivery)

        receipt_branch = db.session.get(Branch, sale.branch_id) if sale.branch_id else None
        sale.receipt_snapshot = json.dumps(
            build_receipt_snapshot(
                transaction_id=sale.transaction_id,
                sale_date=sale.date,
                pos_name='Parrot POS',
                currency_code=get_currency_code(),
                currency_suffix=get_currency_suffix(),
                branch={
                    'name': receipt_branch.name if receipt_branch else '',
                    'code': receipt_branch.code if receipt_branch else '',
                    'address': receipt_branch.address if receipt_branch else '',
                    'phone': receipt_branch.phone if receipt_branch else '',
                    'email': receipt_branch.email if receipt_branch else ''
                },
                cashier_name=session.get('username', 'Unknown'),
                payment_method=sale.payment_method,
                cash_received=sale.cash_received,
                change_given=sale.refund_amount,
                payment_breakdown=get_sale_payment_breakdown(sale),
                items=[{
                    'product_id': item['product'].id,
                    'name': item['product'].name,
                    'quantity': item['quantity'],
                    'unit_price': item['price'],
                    'tax_rate': item['product'].tax_rate or 0,
                    'tax_amount': item['tax']
                } for item in items],
                subtotal=subtotal,
                tax=tax_total,
                total=total_rounded,
                delivery_fee=delivery_fee_amount if delivery_fee_included else Decimal('0.00'),
                coupon_code=applied_coupon.code if applied_coupon else None,
                coupon_discount=coupon_discount,
                rounding_adjustment=rounding_adjustment,
                rounding_details=rounding_details,
                receipt_identity=get_receipt_identity(receipt_branch)
            ),
            ensure_ascii=False,
            default=json_default
        )

        response = {
            'success': True,
            'message': 'Sale completed',
            'transaction_id': sale.transaction_id,
            # SQLite persists the existing sale.date column without tzinfo.
            # Match that representation on initial acceptance and every replay.
            'created_at': sale.date.replace(tzinfo=None).isoformat(),
            'total': money_float(sale.total),
            'tax': money_float(sale.tax),
            'rounding_adjustment': money_float(sale.rounding_adjustment or 0),
            'refund_amount': money_float(sale.refund_amount),
            'payment_method': sale.payment_method,
            'payment_breakdown': get_sale_payment_breakdown(sale),
            'shift_id': sale.shift_id,
            'shift_number': active_shift.shift_number if active_shift else None,
            'delivery_number': sale.delivery.delivery_number if getattr(sale, 'delivery', None) else None
        }
        if client_txn_id:
            db.session.add(CheckoutRequest(
                transaction_id=client_txn_id, fingerprint=checkout_fingerprint(data),
                user_id=session['user_id'], branch_id=branch_id,
                device_id=context.get('device_id'), occurred_at=context.get('occurred_at'),
                offline=bool(context.get('offline')), response_json=json.dumps(response),
            ))
            record_audit_event(
                category='Sales', action='checkout_accepted', entity_type='CheckoutRequest',
                entity_id=client_txn_id, branch_id=branch_id,
                summary=f"Checkout {client_txn_id} accepted ({'offline upload' if context.get('offline') else 'online'}).",
                changes={'device_id': {'before': None, 'after': context.get('device_id')},
                         'occurred_at': {'before': None, 'after': context.get('occurred_at')}},
            )
        if recovery_audit:
            record_audit_event(
                category='Sales', action='complete', entity_type='PaymentIntent',
                entity_id=recovery_audit['payment_id'], branch_id=branch_id,
                summary=(f"Manager completed captured payment {recovery_audit['order_id']} "
                         f"as sale {sale.transaction_id}."),
                changes={
                    'original_cashier_id': {
                        'before': None, 'after': recovery_audit['cashier_id']},
                    'sale_transaction_id': {
                        'before': None, 'after': sale.transaction_id},
                },
                actor=recovery_audit['actor'],
            )
        db.accounting.post_sale(sale)
        db.session.commit()
        return jsonify(response), 201

    except CheckoutValidationError as error:
        db.session.rollback()
        return jsonify(success=False, code='invalid_checkout', message=str(error)), 400
    except AccountingError as error:
        db.session.rollback()
        return jsonify(success=False, message=error.message), error.status
    except OperationalError:
        db.session.rollback()
        raise
    except IntegrityError:
        # Let api_create_sale handle the concurrent-replay race (idempotent
        # replay lookup + retry) instead of turning it into a generic 500.
        db.session.rollback()
        raise
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error creating sale: {str(e)}")
        return jsonify({'success': False, 'message': f'Error creating sale: {str(e)}'}), 500

# --- Get Sales History (GET /api/sales) ---
@app.route('/api/sales', methods=['GET'])
def api_sales():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    # Sales list honors the same scope rule as /api/reports/sales (resolve_report_scope):
    # managers/bosses with scope=all see every branch; everyone else stays on their branch.
    scope, branch_id = resolve_report_scope()

    # Get query parameters
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 20, type=int)
    q = (request.args.get('q') or '').strip()
    start_date = request.args.get('start')
    end_date = request.args.get('end')

    # Base query filtered by branch (None branch_id = all branches for manager scope=all)
    query = Sale.query
    if branch_id:
        query = query.filter_by(branch_id=branch_id)
    
    # Apply date filters
    if start_date:
        try:
            start_dt = datetime.strptime(start_date, '%Y-%m-%d')
            query = query.filter(Sale.date >= start_dt)
        except ValueError:
            pass
    
    if end_date:
        try:
            end_dt = datetime.strptime(end_date, '%Y-%m-%d')
            query = query.filter(Sale.date <= end_dt.replace(hour=23, minute=59, second=59))
        except ValueError:
            pass
    
    # Apply search filter
    if q:
        like_q = f'%{q}%'
        query = query.outerjoin(User, User.id == Sale.user_id).filter(
            (Sale.transaction_id.ilike(like_q)) |
            (Sale.payment_method.ilike(like_q)) |
            (User.username.ilike(like_q))
        )
    
    # Cashiers can only see their own sales
    if session.get('role') == 'cashier':
        query = query.filter(Sale.user_id == session['user_id'])
    
    # Order by date descending
    query = query.order_by(Sale.date.desc())
    
    # Paginate results
    safe_per_page = max(1, min(per_page, 100))
    pagination = query.paginate(page=page, per_page=safe_per_page, error_out=False)
    
    return jsonify({
        'items': [{
            'transaction_id': s.transaction_id,
            'date': s.date.isoformat() if s.date else None,
            'total': s.total,
            'tax': s.tax,
            'rounding_adjustment': money_float(getattr(s, 'rounding_adjustment', 0) or 0),
            'payment_method': s.payment_method,
            'payment_breakdown': get_sale_payment_breakdown(s),
            'user_id': s.user_id,
            'username': s.user.username if s.user else 'Unknown',
            'branch_id': s.branch_id,
            'shift_id': s.shift_id,
        } for s in pagination.items],
        'page': pagination.page,
        'per_page': safe_per_page,
        'total': pagination.total,
        'total_pages': pagination.pages
    })

def _extract_sale_rounding_details(sale):
    """Return immutable historical rounding calculation details for a sale."""
    raw_details = None
    if getattr(sale, 'receipt_snapshot', None):
        try:
            snap = json.loads(sale.receipt_snapshot)
            if isinstance(snap, dict) and isinstance(snap.get('rounding_details'), dict):
                raw_details = snap['rounding_details']
        except (TypeError, ValueError):
            raw_details = None
    if raw_details is not None:
        return {
            'applied': bool(raw_details.get('applied')),
            'increment': int(raw_details.get('increment') or 0),
            'mode': str(raw_details.get('mode') or 'nearest'),
            'target': str(raw_details.get('target') or 'total'),
            'apply_to': str(raw_details.get('apply_to') or 'all'),
            'payment_method': str(raw_details.get('payment_method') or sale.payment_method or 'cash'),
            'raw_tax': money_float(raw_details.get('raw_tax')),
            'final_tax': money_float(raw_details.get('final_tax')),
            'tax_rounding_delta': money_float(raw_details.get('tax_rounding_delta')),
            'unrounded_total': money_float(raw_details.get('unrounded_total')),
            'rounding_adjustment': money_float(raw_details.get('rounding_adjustment')),
            'final_total': money_float(raw_details.get('final_total')),
        }
    adj = safe_to_decimal(getattr(sale, 'rounding_adjustment', 0) or 0)
    if adj != Decimal('0'):
        total_dec = safe_to_decimal(sale.total)
        tax_dec = safe_to_decimal(sale.tax)
        return {
            'applied': True,
            'increment': 0,
            'mode': 'nearest',
            'target': 'total',
            'apply_to': 'all',
            'payment_method': str(sale.payment_method or 'cash'),
            'raw_tax': money_float(tax_dec),
            'final_tax': money_float(tax_dec),
            'tax_rounding_delta': 0.0,
            'unrounded_total': money_float(total_dec - adj),
            'rounding_adjustment': money_float(adj),
            'final_total': money_float(total_dec),
        }
    return None


# --- Get Single Sale with Items ---
@app.route('/api/sales/<string:transaction_id>', methods=['GET'])
def api_single_sale(transaction_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    branch_id = get_current_branch_id()
    sale = Sale.query.filter_by(transaction_id=transaction_id, branch_id=branch_id).first()
    if not cashier_can_access_sale(sale):
        return jsonify({'success': False, 'message': 'Sale not found'}), 404

    items = SaleItem.query.filter_by(sale_id=sale.id).all()
    returned_qty_map = get_returned_quantity_map_for_sale(sale.id)
    return_exchange_history = ReturnExchange.query.filter_by(original_sale_id=sale.id).order_by(ReturnExchange.created_at.desc()).all()
    sale_data = {
        'transaction_id': sale.transaction_id,
        'date': sale.date.isoformat(),
        'total': sale.total,
        'tax': sale.tax,
        'coupon_code': sale.coupon_code,
        'coupon_discount': money_float(getattr(sale, 'coupon_discount', 0) or 0),
        'rounding_adjustment': money_float(getattr(sale, 'rounding_adjustment', 0) or 0),
        'rounding_details': _extract_sale_rounding_details(sale),
        'cash_received': sale.cash_received,
        'refund_amount': sale.refund_amount or 0,
        'payment_method': sale.payment_method,
        'payment_breakdown': get_sale_payment_breakdown(sale),
        'user_id' : sale.user_id,
        'username' : sale.user.username if sale.user else 'Unknown',
        'delivery': (serialize_delivery(sale.delivery) if getattr(sale, 'delivery', None)
                     and not (sale.delivery.profile and sale.delivery.profile.deleted_at) else None),
        'items': [],
        'return_exchange_history': [{
            'workflow_id': r.workflow_id,
            'mode': r.mode,
            'created_at': r.created_at.isoformat() if r.created_at else None,
            'return_total': r.return_total,
            'exchange_total': r.exchange_total,
            'net_total': r.net_total,
            'refund_amount': r.refund_amount,
            'collected_amount': r.collected_amount,
            'settlement_method': r.settlement_method
        } for r in return_exchange_history]
    }
    for item in items:
        product = db.session.get(Product, item.product_id) if item.product_id else None
        already_returned = returned_qty_map.get(item.id, 0)
        available_to_return = max(item.quantity - already_returned, 0)
        if product is None:
            # A sold product may be deleted while its sales history is kept;
            # the line keeps its money values but can no longer be returned
            # because there is no catalog entry left to restock.
            available_to_return = 0
        sale_data['items'].append({
            'sale_item_id': item.id,
            'product_id': item.product_id,
            'name': product.name if product else DELETED_PRODUCT_LABEL,
            'sku': product.sku if product else None,
            'product_code': product.product_number if product else None,
            'product_number': product.product_number if product else None,
            'price': item.price,
            'quantity': item.quantity,
            'tax': item.tax,
            'tax_rate': product.tax_rate if product else 0.0,
            'already_returned_quantity': already_returned,
            'available_return_quantity': available_to_return
        })
    return jsonify(sale_data)

def return_exchange_query(args):
    """Branch-scoped, filterable query shared by the list, KPIs and exports.

    Mirrors resolve_report_scope() so managers/bosses can widen to all branches
    while everyone else stays on their own branch, exactly like the sales report.
    """
    scope, branch_id = resolve_report_scope()
    adjustment = aliased(Sale)
    query = ReturnExchange.query.join(Sale, ReturnExchange.original_sale_id == Sale.id)
    if session.get('role') == 'cashier':
        query = query.filter(Sale.user_id == session.get('user_id'))
    query = query.outerjoin(adjustment, ReturnExchange.adjustment_sale_id == adjustment.id)
    if branch_id:
        query = query.filter(Sale.branch_id == branch_id)

    mode = (args.get('mode') or '').strip().lower()
    if mode in ('return', 'exchange'):
        query = query.filter(ReturnExchange.mode == mode)

    # created_at is stored as naive UTC (like the audit log), so a business-day
    # filter is compared against the Asia/Yangon day converted to UTC bounds.
    start_bounds = audit_day_utc_bounds(args.get('start'))
    if start_bounds:
        query = query.filter(ReturnExchange.created_at >= start_bounds[0])
    end_bounds = audit_day_utc_bounds(args.get('end'))
    if end_bounds:
        query = query.filter(ReturnExchange.created_at < end_bounds[1])

    search = (args.get('q') or '').strip()
    if search:
        like_search = f'%{search}%'
        query = query.outerjoin(User, User.id == ReturnExchange.user_id).filter(or_(
            ReturnExchange.workflow_id.ilike(like_search),
            Sale.transaction_id.ilike(like_search),
            adjustment.transaction_id.ilike(like_search),
            User.username.ilike(like_search),
        ))
    return query


def serialize_return_exchange(record):
    """One workflow as JSON, matching the shape the Sales tab already consumed.

    ``created_at`` is stored as naive UTC, so it is converted to the business
    timezone (Asia/Yangon) before it leaves the API - the same rule the audit
    log uses - so the tab, the exports and the receipt all show the local time
    that the date filter actually selected.
    """
    local_created = audit_local_datetime(record.created_at)
    return {
        'workflow_id': record.workflow_id,
        'mode': record.mode,
        'original_transaction_id': record.original_sale.transaction_id if record.original_sale else None,
        'adjustment_transaction_id': record.adjustment_sale.transaction_id if record.adjustment_sale else None,
        'return_total': money_float(record.return_total),
        'exchange_total': money_float(record.exchange_total),
        'net_total': money_float(record.net_total),
        'refund_amount': money_float(record.refund_amount),
        'collected_amount': money_float(record.collected_amount),
        'settlement_method': record.settlement_method,
        'created_at': local_created.isoformat() if local_created else None,
        'processed_by': record.user.username if record.user else 'Unknown',
    }


def summarize_return_exchanges(records):
    """KPI totals for a filtered set of return/exchange workflows."""
    return_total = exchange_total = net_total = Decimal('0.00')
    refund_total = collected_total = Decimal('0.00')
    returns = exchanges = 0
    for record in records:
        return_total += safe_to_decimal(record.return_total)
        exchange_total += safe_to_decimal(record.exchange_total)
        net_total += safe_to_decimal(record.net_total)
        refund_total += safe_to_decimal(record.refund_amount)
        collected_total += safe_to_decimal(record.collected_amount)
        if (record.mode or '').strip().lower() == 'exchange':
            exchanges += 1
        else:
            returns += 1
    return {
        'workflows': len(records),
        'returns': returns,
        'exchanges': exchanges,
        'return_total': money_float(return_total),
        'exchange_total': money_float(exchange_total),
        'net_total': money_float(net_total),
        'refund_amount': money_float(refund_total),
        'collected_amount': money_float(collected_total),
    }


@app.route('/api/returns_exchanges', methods=['GET', 'POST'])
def api_returns_exchanges():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    if request.method == 'GET':
        sale_transaction_id = (request.args.get('sale_transaction_id') or '').strip()
        if sale_transaction_id:
            # Sale-scoped history (used by the sale details modal): unpaginated.
            sale = Sale.query.filter_by(transaction_id=sale_transaction_id, branch_id=get_current_branch_id()).first()
            if not cashier_can_access_sale(sale):
                return jsonify([])
            records = (ReturnExchange.query
                       .filter_by(original_sale_id=sale.id)
                       .order_by(ReturnExchange.created_at.desc())
                       .all())
            return jsonify([serialize_return_exchange(record) for record in records])

        query = return_exchange_query(request.args).order_by(ReturnExchange.created_at.desc())
        page = request.args.get('page', type=int)
        per_page = request.args.get('per_page', type=int)
        if 'page' in request.args or 'per_page' in request.args:
            records = query.all()
            page = max(page or 1, 1)
            per_page = max(1, min(per_page or 20, 100))
            total = len(records)
            start_index = (page - 1) * per_page
            return jsonify({
                'items': [serialize_return_exchange(r) for r in records[start_index:start_index + per_page]],
                'page': page,
                'per_page': per_page,
                'total': total,
                'total_pages': max(1, math.ceil(total / per_page)),
                'summary': summarize_return_exchanges(records),
            })

        records = query.all()
        return jsonify([serialize_return_exchange(record) for record in records])

    if session.get('role') not in ('manager', 'boss', 'cashier'):
        return jsonify({'success': False, 'message': 'Creating returns or exchanges is not available for this account role'}), 403

    from return_operations import process_return_exchange
    result, status = process_return_exchange(
        db, globals(), request.get_json(silent=True),
        actor_id=session['user_id'], branch_id=get_current_branch_id(), role=session.get('role'))
    return jsonify(result), status

@app.route('/api/returns_exchanges/<string:workflow_id>', methods=['GET'])
def api_single_return_exchange(workflow_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    workflow = (ReturnExchange.query
                .join(Sale, ReturnExchange.original_sale_id == Sale.id)
                .filter(ReturnExchange.workflow_id == workflow_id,
                        Sale.branch_id == get_current_branch_id())
                .first())
    if not workflow or not cashier_can_access_sale(workflow.original_sale):
        return jsonify({'success': False, 'message': 'Return/exchange workflow not found'}), 404

    return jsonify({
        'workflow_id': workflow.workflow_id,
        'mode': workflow.mode,
        'original_transaction_id': workflow.original_sale.transaction_id if workflow.original_sale else None,
        'adjustment_transaction_id': workflow.adjustment_sale.transaction_id if workflow.adjustment_sale else None,
        'return_total': workflow.return_total,
        'exchange_total': workflow.exchange_total,
        'exchange_rounding_adjustment': (
            getattr(workflow.adjustment_sale, 'rounding_adjustment', 0) or 0
            if workflow.adjustment_sale else 0
        ),
        'net_total': workflow.net_total,
        'refund_amount': workflow.refund_amount,
        'collected_amount': workflow.collected_amount,
        'settlement_method': workflow.settlement_method,
        'notes': workflow.notes,
        'created_at': workflow.created_at.isoformat() if workflow.created_at else None,
        'processed_by': workflow.user.username if workflow.user else 'Unknown',
        'items': [{
            'id': item.id,
            'movement': item.movement,
            'product_id': item.product_id,
            'product_name': item.product.name if item.product else DELETED_PRODUCT_LABEL,
            'sku': item.product.sku if item.product else None,
            'product_code': item.product.product_number if item.product else None,
            'product_number': item.product.product_number if item.product else None,
            'quantity': item.quantity,
            'unit_price': item.unit_price,
            'tax_rate': item.tax_rate,
            'line_total': item.line_total,
            'line_tax': item.line_tax,
            'original_sale_item_id': item.original_sale_item_id
        } for item in workflow.items]
    })


@app.route('/api/returns_exchanges/export', methods=['GET'])
def export_returns_exchanges():
    """Download the returns & exchanges register as a professional PDF or Excel report."""
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    report_format = normalize_report_format(request.args.get('format'))
    scope, branch_id = resolve_report_scope()
    branch = db.session.get(Branch, branch_id) if branch_id else None

    records = return_exchange_query(request.args).order_by(ReturnExchange.created_at.desc()).all()
    rows = build_return_exchange_rows([serialize_return_exchange(record) for record in records])
    report = build_return_exchange_report(
        rows,
        brand=get_receipt_identity(branch),
        branch_name=branch.name if branch else 'All branches',
        generated_by=session.get('username') or '',
        filters_text=describe_filters({
            'From': request.args.get('start'),
            'To': request.args.get('end'),
            'Type': request.args.get('mode'),
            'Search': request.args.get('q'),
        }),
        currency_suffix=get_currency_suffix(),
    )

    payload = build_report_pdf(report) if report_format == 'pdf' else build_report_xlsx(report)
    filename = report_filename(report['file_stem'], report_format)
    response = make_response(payload)
    response.headers['Content-Type'] = report_content_type(report_format)
    response.headers['Content-Disposition'] = report_disposition(filename, report_format)
    return response


@app.route('/api/returns_exchanges/<string:workflow_id>/print', methods=['GET'])
def print_return_exchange_receipt(workflow_id):
    """Thermal receipt for one return/exchange workflow (both returns and exchanges)."""
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    # Branch-scoped like the sales receipt: a workflow may only be printed when
    # its original sale belongs to the caller's current branch.
    branch_id = get_current_branch_id()
    workflow = (ReturnExchange.query
                .join(Sale, ReturnExchange.original_sale_id == Sale.id)
                .filter(ReturnExchange.workflow_id == workflow_id,
                        Sale.branch_id == branch_id)
                .first())
    if not workflow or not cashier_can_access_sale(workflow.original_sale):
        return jsonify({'success': False, 'message': 'Return/exchange workflow not found'}), 404

    original_sale = workflow.original_sale
    branch = db.session.get(Branch, original_sale.branch_id) if original_sale and original_sale.branch_id else None

    def movement_lines(movement):
        lines = []
        for item in workflow.items:
            if item.movement != movement:
                continue
            product = item.product
            lines.append({
                'name': product.name if product else DELETED_PRODUCT_LABEL,
                'quantity': item.quantity,
                'unit_price': item.unit_price,
                'tax_rate': item.tax_rate,
                'line_total': item.line_total,
                'line_tax': item.line_tax,
            })
        return lines

    view = build_return_exchange_view({
        'currency_suffix': get_currency_suffix(),
        'branch': {
            'name': branch.name if branch else '',
            'code': branch.code if branch else '',
            'address': branch.address if branch else '',
            'phone': branch.phone if branch else '',
            'email': branch.email if branch else '',
        },
        'receipt_identity': get_receipt_identity(branch),
        'workflow_id': workflow.workflow_id,
        'mode': workflow.mode,
        'original_transaction_id': original_sale.transaction_id if original_sale else '',
        'adjustment_transaction_id': workflow.adjustment_sale.transaction_id if workflow.adjustment_sale else '',
        'created_at': (audit_local_datetime(workflow.created_at).isoformat()
                       if workflow.created_at else ''),
        'processed_by': workflow.user.username if workflow.user else 'Unknown',
        'notes': workflow.notes or '',
        'settlement_method': workflow.settlement_method or '',
        'return_items': movement_lines('return'),
        'exchange_items': movement_lines('exchange'),
        'return_total': workflow.return_total,
        'exchange_total': workflow.exchange_total,
        'exchange_rounding_adjustment': (
            getattr(workflow.adjustment_sale, 'rounding_adjustment', 0) or 0
            if workflow.adjustment_sale else 0
        ),
        'net_total': workflow.net_total,
        'refund_amount': workflow.refund_amount,
        'collected_amount': workflow.collected_amount,
    }, get_receipt_paper_size(branch))
    view['logo_url'] = receipt_logo_url(view.get('logo_filename'))

    response = make_response(render_template('exchange_receipt.html', exchange=view))
    response.headers['Cache-Control'] = 'private, no-store, max-age=0'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

@app.route('/api/deliveries', methods=['GET', 'POST'])
def api_deliveries():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    branch_id = get_current_branch_id()

    if request.method == 'GET':
        query = operational_delivery_query()
        stage = normalize_delivery_stage(request.args.get('stage'))
        priority = normalize_delivery_priority(request.args.get('priority') or 'normal') if request.args.get('priority') else None
        payment_status = normalize_delivery_payment_status(request.args.get('payment_status'), default=None)
        q = (request.args.get('q') or '').strip().lower()

        if stage:
            query = query.filter(Delivery.stage == stage)
        if priority:
            query = query.filter(Delivery.priority == priority)
        if payment_status:
            query = query.filter(Delivery.payment_status == payment_status)

        from sqlalchemy import or_, and_, func, select
        from sqlalchemy.orm import selectinload
        if q:
            pattern = '%' + q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
            query = query.filter(or_(
                Delivery.delivery_number.ilike(pattern, escape='\\'),
                Delivery.sale.has(Sale.transaction_id.ilike(pattern, escape='\\')),
                *[getattr(Delivery, field).ilike(pattern, escape='\\') for field in
                  ('recipient_name', 'recipient_phone', 'delivery_address', 'tracking_code')]))
        courier = (request.args.get('courier') or '').strip().lower()
        if courier:
            query = query.filter(func.instr(func.lower(func.coalesce(Delivery.courier_name, '')), courier) > 0)
        attention = request.args.get('attention')
        if attention:
            if attention not in ('overdue', 'unassigned', 'failed'):
                return jsonify(success=False, message='Invalid attention filter'), 400
            query = query.filter(Delivery.stage.notin_(['delivered', 'cancelled']))
            if attention == 'overdue':
                now = datetime.utcnow()
                query = query.filter(or_(Delivery.scheduled_at < now,
                    and_(Delivery.scheduled_at.is_(None), Delivery.created_at < now - timedelta(hours=48))))
            elif attention == 'unassigned':
                query = query.filter(func.trim(func.coalesce(Delivery.courier_name, '')) == '')
            else:
                latest = select(func.max(DeliveryEvent.id)).where(
                    DeliveryEvent.delivery_id == Delivery.id,
                    DeliveryEvent.action.in_(['attempt', 'retry'])).correlate(Delivery).scalar_subquery()
                query = query.filter(DeliveryEvent.query.filter(
                    DeliveryEvent.id == latest, DeliveryEvent.action == 'attempt',
                    DeliveryEvent.outcome == 'failed').exists())
        query = query.options(selectinload(Delivery.events), selectinload(Delivery.sale),
                              selectinload(Delivery.customer), selectinload(Delivery.creator),
                              selectinload(Delivery.profile), selectinload(Delivery.proofs))
        query = query.order_by(Delivery.created_at.desc(), Delivery.id.desc())
        if 'page' in request.args:
            try:
                page = int(request.args['page'])
                per_page = int(request.args.get('per_page', 25))
                if page < 1 or not 1 <= per_page <= 100:
                    raise ValueError()
            except ValueError:
                return jsonify(success=False, message='Invalid page or per_page'), 400
            total = query.count()
            deliveries = query.offset((page-1)*per_page).limit(per_page).all()
            return jsonify(items=[serialize_delivery(d) for d in deliveries],
                           total=total, page=page, pages=(total+per_page-1)//per_page, per_page=per_page)
        return jsonify([serialize_delivery(d) for d in query.all()])

    if session.get('role') not in ('manager', 'boss'):
        return jsonify({'success': False, 'message': 'Manager access required'}), 403

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(success=False, message='A JSON object is required'), 400
    for key in ('sale_transaction_id', 'recipient_name', 'recipient_phone', 'delivery_address', 'township', 'instructions', 'courier_name', 'courier_phone', 'tracking_code', 'priority', 'payment_status'):
        if key in data and data[key] is not None and not isinstance(data[key], str):
            return jsonify(success=False, message=f'Invalid {key}'), 400
    if 'scheduled_at' in data and data['scheduled_at'] not in (None, ''):
        try:
            data['scheduled_at'] = utc_naive(data['scheduled_at']).isoformat()
        except (ValueError, TypeError, AttributeError):
            return jsonify(success=False, message='Invalid scheduled_at'), 400
    sale_transaction_id = (data.get('sale_transaction_id') or '').strip()
    if not sale_transaction_id:
        return jsonify({'success': False, 'message': 'Sale transaction ID is required'}), 400

    sale = Sale.query.filter_by(transaction_id=sale_transaction_id, branch_id=branch_id).first()
    if not sale:
        return jsonify({'success': False, 'message': 'Sale not found'}), 404
    if getattr(sale, 'delivery', None):
        return jsonify({'success': False, 'message': 'Delivery already exists for this sale'}), 400
    customer_id = data.get('customer_id')
    if customer_id and not Customer.query.filter_by(id=customer_id, branch_id=branch_id).first():
        return jsonify({'success': False, 'message': 'Customer not found in this branch'}), 404

    recipient_name = (data.get('recipient_name') or '').strip()
    recipient_phone = (data.get('recipient_phone') or '').strip()
    delivery_address = (data.get('delivery_address') or '').strip()
    if not recipient_name or not recipient_phone or not delivery_address:
        return jsonify({'success': False, 'message': 'Recipient name, phone and address are required'}), 400

    payment_status, payment_error = parse_delivery_payment_status(data)
    if payment_error:
        return jsonify({'success': False, 'message': payment_error}), 400

    new_delivery_fee, fee_error = parse_delivery_fee(data)
    if fee_error:
        return jsonify({'success': False, 'message': fee_error}), 400

    delivery = Delivery(
        delivery_number=generate_delivery_number(),
        sale_id=sale.id,
        customer_id=customer_id or None,
        stage='to_deliver',
        priority=normalize_delivery_priority(data.get('priority')),
        payment_status=payment_status,
        recipient_name=recipient_name,
        recipient_phone=recipient_phone,
        delivery_address=delivery_address,
        township=(data.get('township') or '').strip() or None,
        instructions=(data.get('instructions') or '').strip() or None,
        courier_name=(data.get('courier_name') or '').strip() or None,
        courier_phone=(data.get('courier_phone') or '').strip() or None,
        tracking_code=(data.get('tracking_code') or '').strip() or None,
        delivery_fee=float(new_delivery_fee),
        scheduled_at=parse_iso_datetime(data.get('scheduled_at')),
        created_by=session.get('user_id'),
        branch_id=branch_id
    )
    db.session.add(delivery)
    db.session.commit()
    return jsonify({'success': True, 'message': 'Delivery created', 'delivery': serialize_delivery(delivery)}), 201

@app.route('/api/deliveries/<int:delivery_id>', methods=['GET', 'PUT'])
def api_single_delivery(delivery_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    if request.method == 'PUT' and db.engine.dialect.name == 'sqlite':
        db.session.execute(text('BEGIN IMMEDIATE'))
    delivery = operational_delivery_query().filter(Delivery.id == delivery_id).with_for_update().first()
    if not delivery:
        return jsonify({'success': False, 'message': 'Delivery not found'}), 404

    if request.method == 'GET':
        return jsonify(serialize_delivery(delivery))

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(success=False, message='A JSON object is required'), 400
    if session.get('role') not in ('manager', 'boss'):
        return jsonify(success=False, message='Manager access required'), 403
    if delivery_operations.details(delivery)['cod']['status'] in ('collected', 'remitted'):
        try:
            financial_change = ('delivery_fee' in data and Decimal(str(data['delivery_fee'])) != Decimal(str(delivery.delivery_fee or 0))) or ('payment_status' in data and data['payment_status'] != delivery.payment_status)
        except (ValueError, ArithmeticError):
            return jsonify(success=False, message='Invalid delivery fee'), 400
        if financial_change or data.get('stage') == 'cancelled':
            return jsonify(success=False, message='Collected COD financial fields are immutable'), 400
    if 'scheduled_at' in data and data['scheduled_at'] not in (None, ''):
        try:
            data['scheduled_at'] = utc_naive(data['scheduled_at']).isoformat()
        except (ValueError, TypeError, AttributeError):
            return jsonify(success=False, message='Invalid scheduled_at'), 400
    if 'stage' in data and not isinstance(data['stage'], str):
        return jsonify(success=False, message='Invalid stage'), 400
    if 'stage' in data and not normalize_delivery_stage(data['stage']):
        return jsonify(success=False, message='Invalid stage'), 400
    for key in ('recipient_name', 'recipient_phone', 'delivery_address', 'township', 'instructions', 'courier_name', 'courier_phone', 'tracking_code', 'proof_note', 'priority', 'payment_status'):
        if key in data and data[key] is not None and not isinstance(data[key], str):
            return jsonify(success=False, message=f'Invalid {key}'), 400

    next_stage = normalize_delivery_stage(data.get('stage')) if 'stage' in data else None
    if next_stage and next_stage != delivery.stage:
        if not can_transition_delivery_stage(delivery.stage, next_stage):
            return jsonify({'success': False, 'message': f'Invalid stage transition: {delivery.stage} -> {next_stage}'}), 400
        delivery.stage = next_stage
        apply_delivery_stage_timestamp(delivery, next_stage)
        if next_stage == 'cancelled':
            delivery.cancelled_at = datetime.utcnow()

    if 'priority' in data:
        delivery.priority = normalize_delivery_priority(data.get('priority'))

    if 'payment_status' in data:
        payment_status, payment_error = parse_delivery_payment_status(
            data, default=delivery.payment_status or DEFAULT_DELIVERY_PAYMENT_STATUS
        )
        if payment_error:
            return jsonify({'success': False, 'message': payment_error}), 400
        if delivery.fee_included_in_sale and payment_status != DELIVERY_PAYMENT_PAID:
            return jsonify({
                'success': False,
                'message': 'This delivery fee was already charged with the sale, so the delivery cannot go back to cash on delivery.',
            }), 400
        delivery.payment_status = payment_status

    editable_fields = [
        'recipient_name', 'recipient_phone', 'delivery_address', 'township', 'instructions',
        'courier_name', 'courier_phone', 'tracking_code', 'proof_note'
    ]
    for field in editable_fields:
        if field in data:
            setattr(delivery, field, (data.get(field) or '').strip() or None)

    if 'delivery_fee' in data:
        new_fee, fee_error = parse_delivery_fee(data)
        if fee_error:
            return jsonify({'success': False, 'message': fee_error}), 400
        if delivery.fee_included_in_sale and new_fee != round_money(delivery.delivery_fee):
            return jsonify({
                'success': False,
                'message': 'This delivery fee was already charged with the sale and cannot be edited.',
            }), 400
        delivery.delivery_fee = new_fee
    if 'scheduled_at' in data:
        delivery.scheduled_at = parse_iso_datetime(data.get('scheduled_at'))

    db.session.commit()
    return jsonify({'success': True, 'message': 'Delivery updated', 'delivery': serialize_delivery(delivery)})

@app.route('/api/deliveries/stats', methods=['GET'])
def api_delivery_stats():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    from sqlalchemy.orm import selectinload
    deliveries = operational_delivery_query().options(selectinload(Delivery.events), selectinload(Delivery.sale),
                                                     selectinload(Delivery.profile), selectinload(Delivery.proofs)).all()
    stage_counts = {key: 0 for key in DELIVERY_STAGE_FLOW.keys()}
    for d in deliveries:
        if d.stage in stage_counts:
            stage_counts[d.stage] += 1

    return jsonify({
        'total': len(deliveries),
        'by_stage': stage_counts,
        'high_priority_open': sum(1 for d in deliveries if d.priority in ('high', 'urgent') and d.stage not in ('delivered', 'cancelled')),
        'overdue_open': sum(delivery_operations.details(d)['is_overdue'] for d in deliveries),
        'unassigned_open': sum(d.stage not in ('delivered', 'cancelled') and not (d.courier_name or '').strip() for d in deliveries),
        'failed_open': sum(delivery_operations.details(d)['has_failed_attempt'] for d in deliveries),
        'cod_outstanding': format(sum((Decimal(delivery_operations.details(d)['cod']['expected_amount']) - Decimal(delivery_operations.details(d)['cod']['remitted_amount']) for d in deliveries if d.stage != 'cancelled'), Decimal('0')), '.2f'),
        'ready_dispatch': stage_counts.get('packaged', 0)
    })

delivery_operations.register()

# --- Delivery Slip (driver copy) ---
@app.route('/api/deliveries/<int:delivery_id>/print', methods=['GET'])
def print_delivery_slip(delivery_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    delivery = operational_delivery_query().filter(Delivery.id == delivery_id).first()
    if not delivery:
        return jsonify({'success': False, 'message': 'Delivery not found'}), 404

    sale = delivery.sale
    packing_items = []
    sale_transaction_id = ''
    payment_method = ''
    if sale:
        sale_transaction_id = sale.transaction_id or ''
        payment_method = sale.payment_method or ''
        for sale_item in SaleItem.query.filter_by(sale_id=sale.id).all():
            # Skip malformed rows so bad legacy data can never break the slip.
            quantity = int(sale_item.quantity or 0)
            if quantity <= 0:
                continue
            product = db.session.get(Product, sale_item.product_id)
            packing_items.append({
                'name': product.name if product else f'Unavailable item #{sale_item.product_id}',
                'quantity': quantity,
            })

    delivery_fee = safe_to_decimal(delivery.delivery_fee)
    delivery_money = delivery_amounts(delivery)
    branch = db.session.get(Branch, delivery.branch_id) if delivery.branch_id else None

    slip_view = build_delivery_slip_view({
        'currency_suffix': get_currency_suffix(),
        'branch': {
            'name': branch.name if branch else '',
            'code': branch.code if branch else '',
            'address': branch.address if branch else '',
            'phone': branch.phone if branch else '',
            'email': branch.email if branch else ''
        },
        'receipt_identity': get_receipt_identity(branch),
        'delivery_number': delivery.delivery_number,
        'stage_label': DELIVERY_STAGE_LABELS.get(delivery.stage, delivery.stage),
        'priority': delivery.priority,
        'created_at': delivery.created_at.isoformat() if delivery.created_at else '',
        'sale_transaction_id': sale_transaction_id,
        'payment_method': payment_method,
        'payment_status': delivery.payment_status,
        'recipient_name': delivery.recipient_name,
        'recipient_phone': delivery.recipient_phone,
        'delivery_address': delivery.delivery_address,
        'township': delivery.township,
        'instructions': delivery.instructions,
        'courier_name': delivery.courier_name,
        'courier_phone': delivery.courier_phone,
        'tracking_code': delivery.tracking_code,
        'items': packing_items,
        'order_total': delivery_money['order_total'],
        'delivery_fee': delivery_fee,
        'fee_included_in_sale': delivery_money['fee_included_in_sale'],
        'collect_total': delivery_money['collect_total'],
    }, get_receipt_paper_size(branch))
    slip_view['logo_url'] = receipt_logo_url(slip_view.get('logo_filename'))

    response = make_response(render_template('delivery_slip.html', slip=slip_view))
    response.headers['Cache-Control'] = 'private, no-store, max-age=0'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

# --- Delivery Performance Reporting ---
@app.route('/delivery-report')
def delivery_report_page():
    """Standalone window page for delivery performance reporting.

    Opened from the Deliveries tab's Reporting button; data is fetched
    client-side from /api/deliveries/report. Exports stay manager/boss only,
    mirroring the /api/deliveries/export guard.
    """
    if 'user_id' not in session:
        return redirect(url_for('login'))
    if session.get('role') not in ('manager', 'boss', 'cashier'):
        return jsonify({'success': False, 'message': 'Delivery reporting is not available for this account role'}), 403
    response = make_response(render_template(
        'delivery_report.html',
        can_export=session.get('role') in ADMIN_ROLES,
    ))
    response.headers['Cache-Control'] = 'private, no-store, max-age=0'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


def parse_delivery_report_date(value, end_of_day=False):
    """Parse a YYYY-MM-DD filter into a UTC datetime bound (None when blank/bad).

    ``end_of_day`` shifts to the following midnight so an inclusive date picked
    in the UI becomes an exclusive upper bound for the query.
    """
    text = str(value or '').strip()
    if not text:
        return None
    try:
        day = datetime.strptime(text, '%Y-%m-%d')
    except ValueError:
        return None
    return day + timedelta(days=1) if end_of_day else day


def delivery_report_records(date_from=None, date_to=None, branch_id=None):
    """Serialized deliveries for the performance report and its exports.

    Shared by /api/deliveries/report and /api/deliveries/export so a downloaded
    report always matches the on-screen analysis (same contract as the
    Warehouse and Purchase tabs).
    """
    if branch_id is None:
        branch_id = get_current_branch_id()
    query = operational_delivery_query() if session.get('role') == 'cashier' else Delivery.query.filter_by(branch_id=branch_id)
    query = delivery_operations.active_query(query)
    start = parse_delivery_report_date(date_from)
    end = parse_delivery_report_date(date_to, end_of_day=True)
    if start:
        query = query.filter(Delivery.created_at >= start)
    if end:
        query = query.filter(Delivery.created_at < end)
    deliveries = query.order_by(Delivery.created_at.desc()).all()
    return [serialize_delivery(delivery) for delivery in deliveries]


@app.route('/api/deliveries/report', methods=['GET'])
def api_delivery_report():
    """Delivery performance KPIs, courier stats and the open-delivery watchlist."""
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    date_from = (request.args.get('date_from') or '').strip()
    date_to = (request.args.get('date_to') or '').strip()
    if (date_from and parse_delivery_report_date(date_from) is None) or \
            (date_to and parse_delivery_report_date(date_to) is None):
        return jsonify({'success': False, 'message': 'Invalid date filter; use YYYY-MM-DD'}), 400

    records = delivery_report_records(date_from, date_to)
    rows = build_delivery_performance_rows(records)

    by_stage = {key: 0 for key in DELIVERY_STAGE_FLOW.keys()}
    for row in rows:
        if row['stage'] in by_stage:
            by_stage[row['stage']] += 1

    open_rows = sorted(
        (row for row in rows if row['stage'] not in ('delivered', 'cancelled')),
        key=lambda row: row['age_hours'] or 0,
        reverse=True,
    )[:50]
    attention = [{
        'id': row['id'],
        'delivery_number': row['delivery_number'],
        'recipient_name': row['recipient_name'],
        'recipient_phone': row['recipient_phone'],
        'township': row['township'],
        'stage': row['stage'],
        'stage_label': row['stage_label'],
        'priority': row['priority'],
        'courier_name': row['courier_name'],
        'age_hours': row['age_hours'],
        'timing_flag': row['timing_flag'],
    } for row in open_rows]

    return jsonify({
        'total': len(rows),
        'kpis': summarize_delivery_performance(rows),
        'by_stage': by_stage,
        'courier_performance': delivery_courier_performance(rows),
        'attention': attention,
    })


@app.route('/api/deliveries/export', methods=['GET'])
@manager_or_boss_required
def export_deliveries():
    """Download the delivery register as a professional PDF or Excel report."""
    date_from = (request.args.get('date_from') or '').strip()
    date_to = (request.args.get('date_to') or '').strip()
    report_format = normalize_report_format(request.args.get('format'))
    branch_id = get_current_branch_id()
    branch = db.session.get(Branch, branch_id) if branch_id else None

    records = delivery_report_records(date_from, date_to, branch_id)
    rows = build_delivery_performance_rows(records)
    report = build_delivery_performance_report(
        rows,
        brand=get_receipt_identity(branch),
        branch_name=branch.name if branch else '',
        generated_by=session.get('username') or '',
        filters_text=describe_filters({'From': date_from, 'To': date_to}),
        currency_suffix=get_currency_suffix(),
    )

    payload = build_report_pdf(report) if report_format == 'pdf' else build_report_xlsx(report)
    filename = report_filename(report['file_stem'], report_format)
    response = make_response(payload)
    response.headers['Content-Type'] = report_content_type(report_format)
    response.headers['Content-Disposition'] = report_disposition(filename, report_format)
    return response

# --- Thermal Receipt ---
@app.route('/api/sales/<string:transaction_id>/print', methods=['GET'])
def print_receipt(transaction_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    branch_id = get_current_branch_id()
    sale = Sale.query.filter_by(transaction_id=transaction_id, branch_id=branch_id).first()
    if not cashier_can_access_sale(sale):
        return jsonify({'success': False, 'message': 'Sale not found'}), 404
    branch = db.session.get(Branch, sale.branch_id) if sale.branch_id else None

    snapshot = None
    if sale.receipt_snapshot:
        try:
            snapshot = json.loads(sale.receipt_snapshot)
        except (TypeError, ValueError, json.JSONDecodeError):
            app.logger.warning('Invalid receipt snapshot for sale %s; using legacy data', sale.id)

    if not snapshot:
        sale_items = SaleItem.query.filter_by(sale_id=sale.id).all()
        legacy_items = []
        subtotal = Decimal('0.00')
        for sale_item in sale_items:
            product = db.session.get(Product, sale_item.product_id)
            unit_price = safe_to_decimal(sale_item.price)
            quantity = safe_to_decimal(sale_item.quantity)
            line_subtotal = unit_price * quantity
            # Skip rows with missing/zero/negative price or quantity so malformed
            # legacy data can never poison the receipt or divide by zero.
            if line_subtotal <= 0:
                continue
            subtotal += line_subtotal
            tax_amount = safe_to_decimal(sale_item.tax)
            tax_rate = (tax_amount / line_subtotal * Decimal('100')) if line_subtotal else Decimal('0')
            legacy_items.append({
                'product_id': sale_item.product_id,
                'name': product.name if product else f'Unavailable item #{sale_item.product_id}',
                'quantity': int(sale_item.quantity or 0),
                'unit_price': float(unit_price),
                'tax_rate': tax_rate,
                'tax_amount': float(tax_amount)
            })

        snapshot = build_receipt_snapshot(
            transaction_id=sale.transaction_id,
            sale_date=sale.date,
            pos_name='Parrot POS',
            currency_code=get_currency_code(),
            currency_suffix=get_currency_suffix(),
            branch={
                'name': branch.name if branch else '',
                'code': branch.code if branch else '',
                'address': branch.address if branch else '',
                'phone': branch.phone if branch else '',
                'email': branch.email if branch else ''
            },
            cashier_name=sale.user.username if sale.user else 'Unknown',
            payment_method=sale.payment_method,
            cash_received=sale.cash_received,
            change_given=sale.refund_amount,
            payment_breakdown=get_sale_payment_breakdown(sale),
            items=legacy_items,
            subtotal=subtotal,
            tax=sale.tax,
            total=sale.total,
            coupon_code=sale.coupon_code,
            coupon_discount=getattr(sale, 'coupon_discount', 0) or 0,
            rounding_adjustment=getattr(sale, 'rounding_adjustment', 0) or 0,
            receipt_identity=get_receipt_identity(branch)
        )

    receipt_view = build_receipt_view(snapshot, get_receipt_paper_size(branch))
    receipt_view['logo_url'] = receipt_logo_url(receipt_view.get('logo_filename'))
    response = make_response(render_template('receipt.html', receipt=receipt_view))
    response.headers['Cache-Control'] = 'private, no-store, max-age=0'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

def _parse_report_date_bounds():
    """Parse strict YYYY-MM-DD start/end query params for reporting endpoints."""
    dates = []
    for key in ('start', 'end'):
        raw = request.args.get(key)
        if raw is None or raw == '':
            dates.append(None)
            continue
        try:
            parsed = datetime.strptime(raw, '%Y-%m-%d')
            if parsed.date().isoformat() != raw:
                raise ValueError()
        except ValueError:
            raise ValueError('Invalid date format. Use YYYY-MM-DD.') from None
        dates.append(parsed)
    start, end = dates
    if start and end and start > end:
        raise ValueError('Start date must not be after end date.')
    return start, end


def sales_report_query(branch_id):
    """Shared strict date/search filters for stored Yangon wall-clock sales."""
    start, end = _parse_report_date_bounds()
    query = Sale.query
    if branch_id:
        query = query.filter_by(branch_id=branch_id)
    if start:
        query = query.filter(Sale.date >= start)
    if end:
        # Avoid overflow at date.max while retaining all subsecond precision.
        if end.date() == datetime.max.date():
            query = query.filter(Sale.date <= datetime.max)
        else:
            query = query.filter(Sale.date < end + timedelta(days=1))
    q = (request.args.get('q') or '').strip()
    if q:
        like_q = f'%{q}%'
        item_match = (
            db.session.query(SaleItem.sale_id)
            .join(Product, Product.id == SaleItem.product_id)
            .filter(
                Product.name.ilike(like_q)
                | Product.product_number.ilike(like_q)
                | Product.sku.ilike(like_q)
                | Product.barcode.ilike(like_q)
            )
        )
        query = query.outerjoin(User, User.id == Sale.user_id).filter(
            Sale.transaction_id.ilike(like_q)
            | Sale.payment_method.ilike(like_q)
            | User.username.ilike(like_q)
            | Sale.id.in_(item_match)
        )
    return query


def build_stock_report_rows(
    branch_id,
    *,
    start=None,
    end=None,
    search='',
    stock_status='all',
    include_cost=True,
):
    """Build stock report rows and summary for the Reporting tab and Excel export."""
    active_branches = Branch.query.filter_by(is_active=True).order_by(Branch.name.asc()).all()
    branch_names = {b.id: b.name for b in Branch.query.all()}
    query = Product.query.options(
        joinedload(Product.category_ref),
        joinedload(Product.unit_ref),
    )
    if branch_id:
        query = query.filter(Product.branch_id == branch_id)
    else:
        active_ids = [b.id for b in active_branches]
        if active_ids:
            query = query.filter(Product.branch_id.in_(active_ids))
        else:
            query = query.filter(False)

    clean_search = (search or '').strip()
    if clean_search:
        like_q = f'%{clean_search}%'
        query = query.filter(or_(
            Product.name.ilike(like_q),
            Product.barcode.ilike(like_q),
            Product.sku.ilike(like_q),
            Product.product_number.ilike(like_q),
            Product.category.ilike(like_q),
            Product.category_id.in_(
                db.session.query(Category.id).filter(Category.name.ilike(like_q))
            ),
        ))

    products = query.order_by(Product.branch_id.asc(), Product.name.asc(), Product.id.asc()).all()
    if not products:
        return [], {
            'total_products': 0,
            'total_shop_stock': 0,
            'total_warehouse_stock': 0,
            'total_stock': 0,
            'total_sold_qty': 0,
            'in_stock_count': 0,
            'low_stock_count': 0,
            'out_of_stock_count': 0,
            'total_stock_value': 0.0 if include_cost else None,
            'total_retail_value': 0.0,
        }

    product_ids = [p.id for p in products]
    path_map = category_paths_for_products(products)

    wh_rows = (
        db.session.query(
            WarehouseInventory.product_id,
            func.coalesce(func.sum(WarehouseInventory.quantity), 0).label('qty'),
            func.coalesce(
                func.sum(WarehouseInventory.quantity * func.coalesce(WarehouseInventory.unit_cost, 0)),
                0,
            ).label('val'),
        )
        .filter(WarehouseInventory.product_id.in_(product_ids), WarehouseInventory.quantity > 0)
        .group_by(WarehouseInventory.product_id)
        .all()
    )
    wh_by_product = {
        row.product_id: (int(row.qty or 0), to_decimal(row.val or 0))
        for row in wh_rows
    }

    sold_query = (
        db.session.query(
            SaleItem.product_id,
            func.coalesce(func.sum(SaleItem.quantity), 0).label('sold_qty'),
        )
        .join(Sale, Sale.id == SaleItem.sale_id)
        .filter(SaleItem.product_id.in_(product_ids))
    )
    if branch_id:
        sold_query = sold_query.filter(Sale.branch_id == branch_id)
    if start:
        sold_query = sold_query.filter(Sale.date >= start)
    if end:
        if end.date() == datetime.max.date():
            sold_query = sold_query.filter(Sale.date <= datetime.max)
        else:
            sold_query = sold_query.filter(Sale.date < end + timedelta(days=1))
    sold_by_product = {
        row.product_id: int(row.sold_qty or 0)
        for row in sold_query.group_by(SaleItem.product_id).all()
    }

    normalized_status = (stock_status or 'all').strip().lower()
    rows = []
    total_shop = 0
    total_warehouse = 0
    total_stock = 0
    total_sold = 0
    in_stock_count = 0
    low_stock_count = 0
    out_of_stock_count = 0
    total_stock_value = Decimal('0.00')
    total_retail_value = Decimal('0.00')

    for product in products:
        shop_stock = int(product.stock or 0)
        wh_qty, wh_val = wh_by_product.get(product.id, (0, Decimal('0.00')))
        combined_stock = shop_stock + wh_qty
        sold_qty = sold_by_product.get(product.id, 0)
        reorder_point = int(product.reorder_point) if product.reorder_point is not None else None
        if shop_stock <= 0:
            status = 'Out of Stock'
            status_key = 'out_of_stock'
        elif (
            (product.reorder_enabled and reorder_point is not None and shop_stock <= reorder_point)
            or shop_stock <= LOW_STOCK_THRESHOLD
        ):
            status = 'Low Stock'
            status_key = 'low_stock'
        else:
            status = 'In Stock'
            status_key = 'in_stock'

        if normalized_status in ('in_stock', 'low_stock', 'out_of_stock') and status_key != normalized_status:
            continue

        unit_cost = to_decimal(product.cost or 0)
        unit_price = to_decimal(product.price or 0)
        wh_cost_total = wh_val if wh_val > 0 else (Decimal(wh_qty) * unit_cost)
        stock_val = round_money((Decimal(shop_stock) * unit_cost) + wh_cost_total)
        retail_val = round_money(Decimal(combined_stock) * unit_price)

        total_shop += shop_stock
        total_warehouse += wh_qty
        total_stock += combined_stock
        total_sold += sold_qty
        if status_key == 'out_of_stock':
            out_of_stock_count += 1
        elif status_key == 'low_stock':
            low_stock_count += 1
        else:
            in_stock_count += 1
        total_stock_value += stock_val
        total_retail_value += retail_val

        cat_path = path_map.get(product.category_id, (None, None))[0] if product.category_id else None
        cat_label = cat_path or (product.category_ref.name if product.category_ref else (product.category or 'Uncategorized'))
        rows.append({
            'product_id': product.id,
            'branch_id': product.branch_id,
            'branch_name': branch_names.get(product.branch_id, 'Unknown'),
            'product_name': product.name,
            'barcode': product.barcode or '',
            'sku': product.sku or '',
            'product_number': product.product_number or '',
            'category': cat_label,
            'unit': product.unit_ref.symbol if product.unit_ref else '',
            'shop_stock': shop_stock,
            'warehouse_stock': wh_qty,
            'total_stock': combined_stock,
            'sold_qty': sold_qty,
            'reorder_point': reorder_point,
            'status': status,
            'status_key': status_key,
            'cost': money_float(unit_cost) if include_cost else None,
            'price': money_float(unit_price),
            'stock_value': money_float(stock_val) if include_cost else None,
            'retail_value': money_float(retail_val),
        })

    summary = {
        'total_products': len(rows),
        'total_shop_stock': total_shop,
        'total_warehouse_stock': total_warehouse,
        'total_stock': total_stock,
        'total_sold_qty': total_sold,
        'in_stock_count': in_stock_count,
        'low_stock_count': low_stock_count,
        'out_of_stock_count': out_of_stock_count,
        'total_stock_value': money_float(total_stock_value) if include_cost else None,
        'total_retail_value': money_float(total_retail_value),
    }
    return rows, summary


def _sale_coupon_discount_decimal(sale):
    """Return sale-level coupon discount, falling back to receipt_snapshot for legacy sales."""
    if getattr(sale, 'coupon_discount', None):
        return to_decimal(sale.coupon_discount)
    if sale.receipt_snapshot:
        try:
            snap = json.loads(sale.receipt_snapshot)
            raw = snap.get('coupon_discount')
            if raw:
                return to_decimal(raw)
        except Exception:
            pass
    return Decimal('0.00')


def _allocate_cents_proportionally(total_cents, weights):
    """Allocate integer cents across weights using largest-remainder method."""
    if total_cents <= 0 or not weights:
        return [0] * len(weights)
    weight_sum = sum(weights)
    if weight_sum <= 0:
        alloc = [0] * len(weights)
        alloc[0] = total_cents
        return alloc
    exact = [(total_cents * w) / weight_sum for w in weights]
    floors = [int(v) for v in exact]
    remainder = total_cents - sum(floors)
    order = sorted(range(len(weights)), key=lambda i: (exact[i] - floors[i], weights[i]), reverse=True)
    for idx in order[:remainder]:
        floors[idx] += 1
    return floors


def build_sale_item_report_rows(sales, branches):
    """Build per-sale item lists and a flat item-level list for sales reports."""
    if not sales:
        return {}, []
    sale_ids = [s.id for s in sales]
    all_items = (
        SaleItem.query
        .filter(SaleItem.sale_id.in_(sale_ids))
        .order_by(SaleItem.sale_id.asc(), SaleItem.id.asc())
        .all()
    )
    product_ids = {si.product_id for si in all_items if si.product_id is not None}
    products_by_id = (
        {
            p.id: p
            for p in Product.query.options(
                joinedload(Product.category_ref),
                joinedload(Product.unit_ref),
            ).filter(Product.id.in_(product_ids)).all()
        }
        if product_ids else {}
    )
    path_map = category_paths_for_products(products_by_id.values()) if products_by_id else {}
    customer_ids = {s.customer_id for s in sales if getattr(s, 'customer_id', None) is not None}
    customers_by_id = (
        {c.id: c.name for c in Customer.query.filter(Customer.id.in_(customer_ids)).all()}
        if customer_ids else {}
    )
    items_by_sale = {}
    for si in all_items:
        items_by_sale.setdefault(si.sale_id, []).append(si)

    per_sale = {}
    flat_rows = []
    for s in sales:
        sale_items = items_by_sale.get(s.id, [])
        branch_name = branches.get(s.branch_id, 'Unknown')
        customer_name = customers_by_id.get(getattr(s, 'customer_id', None))
        company_name = customer_name if customer_name else f'CASH SALES({branch_name})'
        snap_names = {}
        if s.receipt_snapshot:
            try:
                snap = json.loads(s.receipt_snapshot)
                for snap_item in (snap.get('items') or []):
                    pid = snap_item.get('product_id')
                    if pid is not None and snap_item.get('name'):
                        snap_names[pid] = snap_item['name']
            except Exception:
                pass
        coupon_disc = _sale_coupon_discount_decimal(s)
        coupon_cents = int((coupon_disc * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
        line_gross_weights = [
            int(((to_decimal(si.price or 0) * int(si.quantity or 0) + to_decimal(si.tax or 0)) * 100)
                .quantize(Decimal('1'), rounding=ROUND_HALF_UP))
            for si in sale_items
        ]
        allocated_coupon_cents = _allocate_cents_proportionally(coupon_cents, line_gross_weights)

        serialized_items = []
        for idx, si in enumerate(sale_items):
            prod = products_by_id.get(si.product_id)
            item_name = (
                prod.name if prod else snap_names.get(si.product_id) or DELETED_PRODUCT_LABEL
            )
            item_code = ''
            uom = 'Pcs'
            stock_group = ''
            description_2 = ''
            if prod:
                item_code = (prod.product_number or prod.sku or '').strip()
                if prod.unit_ref:
                    uom = (prod.unit_ref.symbol or prod.unit_ref.name or 'Pcs').strip() or 'Pcs'
                cat_path = path_map.get(prod.category_id, (None, None))[0] if prod.category_id else None
                if cat_path:
                    stock_group = cat_path.split(' / ')[0].strip()
                elif prod.category_ref and prod.category_ref.name:
                    stock_group = prod.category_ref.name.strip()
                elif prod.category:
                    stock_group = prod.category.split('/')[0].strip()
                barcode_val = (prod.barcode or '').strip()
                sku_val = (prod.sku or '').strip()
                if barcode_val:
                    description_2 = barcode_val
                elif sku_val and sku_val != item_code:
                    description_2 = sku_val
            qty = int(si.quantity or 0)
            selling_price = to_decimal(si.price or 0)
            orig_price = to_decimal(si.original_price) if si.original_price is not None else selling_price
            item_promo_disc = (
                to_decimal(si.discount_amount)
                if si.discount_amount is not None
                else max(orig_price - selling_price, Decimal('0')) * qty
            )
            alloc_coupon = Decimal(allocated_coupon_cents[idx]) / Decimal('100')
            total_line_discount = round_money(item_promo_disc + alloc_coupon)
            line_tax = to_decimal(si.tax or 0)
            line_total = round_money(max((selling_price * qty) + line_tax - alloc_coupon, Decimal('0')))
            row = {
                'date': s.date.isoformat() if isinstance(s.date, datetime) else str(s.date or ''),
                'transaction_id': s.transaction_id,
                'branch_id': s.branch_id,
                'branch_name': branch_name,
                'company_name': company_name,
                'product_id': si.product_id,
                'item_code': item_code,
                'item_name': item_name,
                'quantity': qty,
                'uom': uom,
                'original_price': money_float(orig_price),
                'selling_price': money_float(selling_price),
                'discount': money_float(total_line_discount),
                'tax': money_float(line_tax),
                'total_amount': money_float(line_total),
                'stock_group': stock_group,
                'description_2': description_2,
            }
            serialized_items.append(row)
            flat_rows.append(row)
        per_sale[s.id] = serialized_items
    return per_sale, flat_rows


# --- Excel Export ---
@app.route('/api/reports/sales/export', methods=['GET'])
@accounting_access_required
def export_sales_report():
    scope, branch_id = resolve_report_scope()
    try:
        start, end = _parse_report_date_bounds()
        query = sales_report_query(branch_id)
    except ValueError as error:
        return jsonify({'success': False, 'message': str(error)}), 400
    branch = db.session.get(Branch, branch_id) if branch_id else None
    branches = {b.id: b.name for b in Branch.query.all()}
    sales_list = query.order_by(Sale.date, Sale.id).all()
    rows = [{
        'transaction_id': s.transaction_id, 'date': s.date, 'total': s.total,
        'tax': s.tax, 'cash_received': s.cash_received, 'refund_amount': s.refund_amount,
        'payment_method': s.payment_method, 'payment_breakdown': get_sale_payment_breakdown(s),
        'username': s.user.username if s.user else 'Unknown',
        'branch_name': branches.get(s.branch_id, 'Unknown'),
    } for s in sales_list]
    _, item_rows = build_sale_item_report_rows(sales_list, branches)
    stock_rows, _ = build_stock_report_rows(
        branch_id, start=start, end=end, include_cost=True,
    )
    report = build_sales_report(
        rows, brand=get_receipt_identity(branch),
        branch_name=branch.name if branch else 'All branches',
        generated_by=session.get('username') or '', scope=scope,
        period_text=f"{request.args.get('start') or 'Beginning'} to {request.args.get('end') or 'Present'}",
        filters_text=describe_filters({'From': request.args.get('start'),
                                      'To': request.args.get('end'), 'Search': request.args.get('q')}),
        currency_suffix=get_currency_suffix())
    response = make_response(build_report_xlsx(report, extra_sheets=[
        build_sales_item_details_sheet(item_rows, report),
        build_stock_report_sheet(stock_rows, report),
        build_sales_daily_summary_sheet(report),
        build_sales_payment_summary_sheet(report)]))
    response.headers['Content-Type'] = report_content_type('xlsx')
    response.headers['Content-Disposition'] = report_disposition(
        report_filename(report['file_stem'], 'xlsx'), 'xlsx')
    return response


@app.route('/api/reports/stock', methods=['GET'])
def api_report_stock():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    scope, branch_id = resolve_report_scope()
    try:
        start, end = _parse_report_date_bounds()
    except ValueError as error:
        return jsonify({'success': False, 'message': str(error)}), 400

    branch = db.session.get(Branch, branch_id) if branch_id else None
    include_cost = session.get('role') in ACCOUNTING_ROLES
    rows, summary = build_stock_report_rows(
        branch_id,
        start=start,
        end=end,
        search=request.args.get('q') or '',
        stock_status=request.args.get('status') or 'all',
        include_cost=include_cost,
    )
    return jsonify({
        'scope': scope,
        'branch_id': branch_id,
        'branch_name': branch.name if branch else 'All branches',
        'include_cost': include_cost,
        'summary': summary,
        'items': rows,
    })

@app.route('/api/reports/sales', methods=['GET'])
def api_report_sales():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401

    scope, branch_id = resolve_report_scope()
    page = request.args.get('page', type=int)
    per_page = request.args.get('per_page', type=int)

    try:
        query = sales_report_query(branch_id)
        # Cashiers can only see their own sales
        if session.get('role') == 'cashier':
            query = query.filter(Sale.user_id == session['user_id'])

        query = query.order_by(Sale.date.desc())
        branches = {b.id: b.name for b in Branch.query.all()}

        def serialize_sales_batch(sales_batch):
            per_sale_items, _ = build_sale_item_report_rows(sales_batch, branches)
            result = []
            for s in sales_batch:
                sale_items = per_sale_items.get(s.id, [])
                coupon_disc = _sale_coupon_discount_decimal(s)
                discount_total = sum((to_decimal(it['discount']) for it in sale_items), Decimal('0.00'))
                if not sale_items and coupon_disc:
                    discount_total = coupon_disc
                result.append({
                    'id': s.id,
                    'transaction_id': s.transaction_id,
                    'date': s.date.isoformat(),
                    'total': money_float(s.total),
                    'tax': money_float(s.tax),
                    'rounding_adjustment': money_float(getattr(s, 'rounding_adjustment', 0) or 0),
                    'cash_received': money_float(s.cash_received),
                    'refund_amount': money_float(s.refund_amount or 0),
                    'coupon_code': s.coupon_code,
                    'coupon_discount': money_float(coupon_disc),
                    'discount_total': money_float(discount_total),
                    'payment_method': s.payment_method,
                    'payment_breakdown': get_sale_payment_breakdown(s),
                    'user_id': s.user_id,
                    'username': s.user.username if s.user else 'Unknown',
                    'has_delivery': hasattr(s, 'delivery') and s.delivery is not None,
                    'branch_id': s.branch_id,
                    'branch_name': branches.get(s.branch_id, 'Unknown'),
                    'report_scope': scope,
                    'items': sale_items,
                })
            return result

        if page and per_page:
            safe_per_page = max(1, min(per_page, 100))
            pagination = query.paginate(page=page, per_page=safe_per_page, error_out=False)
            return jsonify({
                'items': serialize_sales_batch(pagination.items),
                'page': pagination.page,
                'per_page': safe_per_page,
                'total': pagination.total,
                'total_pages': pagination.pages
            })

        sales = query.all()
        return jsonify(serialize_sales_batch(sales))

    except ValueError as e:
        app.logger.error(f"Date parsing error: {str(e)}")
        return jsonify({'success': False, 'message': str(e)}), 400

@app.route('/api/dashboard/sales_data')
def api_dashboard_sales_data():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    if session.get('role') not in ADMIN_ROLES:
        return jsonify({'success': False, 'message': 'Manager access required'}), 403

    branch_id = get_current_branch_id()

    # Get sales for the last 7 days
    end_date = datetime.now(pytz.timezone('Asia/Yangon'))
    start_date = end_date - timedelta(days=7)
    
    sales = Sale.query.filter(
        Sale.branch_id == branch_id,
        Sale.date >= start_date,
        Sale.date <= end_date
    ).order_by(Sale.date).all()

    # Group sales by day
    sales_by_day = {}
    for sale in sales:
        sale_date = sale.date.strftime('%Y-%m-%d')
        if sale_date not in sales_by_day:
            sales_by_day[sale_date] = Decimal('0')
        sales_by_day[sale_date] += safe_to_decimal(sale.total)

    # Fill in missing days with 0
    result = []
    current_date = start_date
    while current_date <= end_date:
        date_str = current_date.strftime('%Y-%m-%d')
        result.append({
            'date': date_str,
            'total': money_float(sales_by_day.get(date_str, Decimal('0')))
        })
        current_date += timedelta(days=1)

    return jsonify(result)

@app.route('/api/dashboard/top_products', methods=['GET'])
def api_dashboard_top_products():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    if session.get('role') not in ADMIN_ROLES:
        return jsonify({'success': False, 'message': 'Manager access required'}), 403

    branch_id = get_current_branch_id()

    rows = (
        db.session.query(
            Product.id,
            Product.name,
            Product.price,
            Product.stock,
            func.sum(SaleItem.quantity).label('units_sold'),
            func.sum(SaleItem.price * SaleItem.quantity).label('sales_amount')
        )
        .join(SaleItem, SaleItem.product_id == Product.id)
        .join(Sale, Sale.id == SaleItem.sale_id)
        .filter(Sale.branch_id == branch_id)
        .group_by(Product.id)
        .order_by(func.sum(SaleItem.quantity).desc())
        .limit(5)
        .all()
    )

    return jsonify([
        {
            'id': row.id,
            'name': row.name,
            'price': row.price,
            'stock': row.stock,
            'units_sold': int(row.units_sold or 0),
            'sales_amount': money_float(row.sales_amount or 0)
        }
        for row in rows
    ])

# Account-creation barrier API: unlocks the ability to add users for this
# session after the vendor master credential, a numeric captcha and the rate
# limiter all pass.
@app.route('/api/account_barrier/status', methods=['GET'])
@manager_required
def api_account_barrier_status():
    seconds_left = account_barrier_seconds_left()
    return jsonify({
        'success': True,
        'configured': _account_barrier_configured(),
        'unlocked': seconds_left > 0,
        'expires_in': seconds_left,
        'ttl': _BARRIER_UNLOCK_TTL,
        'retry_after': _barrier_retry_after(_barrier_client_key()),
        'max_attempts': _BARRIER_MAX_ATTEMPTS,
    })


@app.route('/api/account_barrier/touch', methods=['POST'])
@manager_required
def api_account_barrier_touch():
    """Slide the inactivity window while the manager works in the Users tab."""
    unlocked = touch_account_barrier_session()
    return jsonify({
        'success': True,
        'unlocked': unlocked,
        'expires_in': account_barrier_seconds_left(),
        'ttl': _BARRIER_UNLOCK_TTL,
    })


@app.route('/api/account_barrier/lock', methods=['POST'])
@manager_required
def api_account_barrier_lock():
    """Lock immediately, for example when leaving the Users tab."""
    _clear_account_barrier_session()
    return jsonify({'success': True, 'unlocked': False, 'expires_in': 0})


@app.route('/api/account_barrier/challenge', methods=['GET'])
@manager_required
def api_account_barrier_challenge():
    if not _account_barrier_configured():
        return jsonify({
            'success': False,
            'configured': False,
            'message': 'Account creation is not available on this deployment.',
        }), 403
    retry_after = _barrier_retry_after(_barrier_client_key())
    if retry_after:
        return jsonify({
            'success': False,
            'retry_after': retry_after,
            'message': f'Too many attempts. Try again in {retry_after} seconds.',
        }), 429
    token, question = _barrier_issue_captcha()
    session['account_barrier_captcha_token'] = token
    return jsonify({
        'success': True,
        'configured': True,
        'unlocked': _account_barrier_is_unlocked(),
        'expires_in': account_barrier_seconds_left(),
        'ttl': _BARRIER_UNLOCK_TTL,
        'question': question,
    })


@app.route('/api/account_barrier/unlock', methods=['POST'])
@manager_required
def api_account_barrier_unlock():
    if not _account_barrier_configured():
        return jsonify({
            'success': False,
            'configured': False,
            'message': 'Account creation is not available on this deployment.',
        }), 403

    client_key = _barrier_client_key()
    retry_after = _barrier_retry_after(client_key)
    if retry_after:
        return jsonify({
            'success': False,
            'retry_after': retry_after,
            'message': f'Too many attempts. Try again in {retry_after} seconds.',
        }), 429

    data = request.get_json(silent=True) or {}
    username = (data.get('username') or '').strip()
    password = data.get('password') or ''
    captcha_answer = data.get('captcha_answer')
    captcha_token = session.pop('account_barrier_captcha_token', None)

    # The captcha is single-use and checked first, so a guessed credential cannot
    # be replayed and every attempt costs a fresh human-solvable sum.
    if not _barrier_consume_captcha(captcha_token, captcha_answer):
        _barrier_record_failure(client_key)
        return jsonify({
            'success': False,
            'refresh_captcha': True,
            'message': 'Incorrect captcha answer. Please solve the new sum.',
        }), 400

    if not _verify_account_barrier(username, password):
        _barrier_record_failure(client_key)
        return jsonify({
            'success': False,
            'refresh_captcha': True,
            'message': 'Incorrect master username or password.',
        }), 400

    _barrier_clear_failures(client_key)
    unlock_account_barrier_session()
    record_audit_event(
        category='System', action='update', entity_type='User',
        entity_label='Account creation barrier',
        summary='Account-creation barrier unlocked for the current session.',
    )
    db.session.commit()
    return jsonify({
        'success': True,
        'unlocked': True,
        'expires_in': account_barrier_seconds_left(),
        'ttl': _BARRIER_UNLOCK_TTL,
        'message': 'Unlocked. You can now add users.',
    })


# User API Endpoints
def hash_user_password(password):
    """Hash a new account password exactly once and prove the hash verifies.

    Hashing the same value twice (or storing a hash produced by an
    incompatible/truncating scheme) is indistinguishable from a wrong password
    at sign-in. Every write path goes through this helper, and the caller
    re-checks the persisted value before committing.
    """
    if not isinstance(password, str) or not password:
        raise ValueError('Password is required')
    password_hash = generate_password_hash(password)
    if not check_password_hash(password_hash, password):
        raise RuntimeError('The generated password hash could not be verified')
    return password_hash


def persisted_password_matches(user, password):
    """Read the stored hash back and verify it (catches truncation/double hash)."""
    try:
        db.session.flush()
        db.session.expire(user, ['password'])
        stored = user.password
        return verify_password_hash(stored, password)
    except Exception:
        return False


def _serialize_user_row(u, branch_map=None):
    branch = branch_map.get(u.branch_id) if branch_map is not None else (
        db.session.get(Branch, u.branch_id) if u.branch_id else None
    )
    return {
        'id': u.id,
        'username': u.username,
        'role': u.role,
        'branch_id': u.branch_id,
        'branch_name': branch.name if branch else None,
        'branch_code': branch.code if branch else None,
        'email': u.email,
        'two_factor_enabled': bool(u.email)
    }


def _resolve_active_user_branch(raw_branch_id, fallback_branch_id=None):
    if raw_branch_id in (None, ''):
        target_branch_id = fallback_branch_id
    else:
        if isinstance(raw_branch_id, bool):
            return None, 'Invalid branch selected'
        try:
            target_branch_id = int(raw_branch_id)
        except (TypeError, ValueError):
            return None, 'Invalid branch selected'
        if target_branch_id < 1:
            return None, 'Invalid branch selected'
    branch = db.session.get(Branch, target_branch_id) if target_branch_id else None
    if not branch or not branch.is_active:
        return None, 'No active branch selected' if raw_branch_id in (None, '') else 'Selected branch is invalid or inactive'
    return branch, None


@app.route('/api/users', methods=['GET'])
@manager_required
def api_users():
    q = (request.args.get('q') or '').strip()
    page = request.args.get('page', type=int)
    per_page = request.args.get('per_page', type=int)
    raw_branch_filter = (request.args.get('branch_id') or '').strip()

    query = User.query.outerjoin(Branch, User.branch_id == Branch.id)
    if raw_branch_filter and raw_branch_filter.lower() != 'all':
        try:
            branch_filter_id = int(raw_branch_filter)
            if branch_filter_id < 1:
                raise ValueError()
        except ValueError:
            return jsonify({'success': False, 'message': 'Invalid branch filter'}), 400
        query = query.filter(User.branch_id == branch_filter_id)

    if q:
        like_q = f'%{q}%'
        filters = [
            User.username.ilike(like_q),
            User.role.ilike(like_q),
            Branch.name.ilike(like_q),
            Branch.code.ilike(like_q),
        ]
        if q.isdigit():
            filters.append(User.id == int(q))
        query = query.filter(or_(*filters))

    query = query.order_by(User.id.asc())

    def _branch_map_for(rows):
        branch_ids = {u.branch_id for u in rows if u.branch_id}
        if not branch_ids:
            return {}
        return {b.id: b for b in Branch.query.filter(Branch.id.in_(branch_ids)).all()}

    if page and per_page:
        safe_per_page = max(1, min(per_page, 100))
        pagination = query.paginate(page=page, per_page=safe_per_page, error_out=False)
        branch_map = _branch_map_for(pagination.items)
        return jsonify({
            'items': [_serialize_user_row(u, branch_map) for u in pagination.items],
            'page': pagination.page,
            'per_page': safe_per_page,
            'total': pagination.total,
            'total_pages': pagination.pages
        })

    users = query.all()
    branch_map = _branch_map_for(users)
    return jsonify([_serialize_user_row(u, branch_map) for u in users])

@app.route('/api/users', methods=['POST'])
@manager_required
def api_create_user():
    # Creating accounts stays locked until the vendor master credential unlocks
    # it for this session, so a customer cannot mint their own users.
    if not _account_barrier_is_unlocked():
        return jsonify({
            'success': False,
            'code': 'account_barrier_locked',
            'message': 'Adding users is locked. Unlock the account-creation '
                       'barrier with the master credential first.',
        }), 403

    data = request.get_json()
    if not data or not all(k in data for k in ['username', 'password', 'role']):
        return jsonify({'success': False, 'message': 'Missing required fields'}), 400

    fallback_branch_id = get_current_branch_id() or get_default_branch_id()
    branch, branch_error = _resolve_active_user_branch(data.get('branch_id'), fallback_branch_id)
    if branch_error:
        return jsonify({'success': False, 'message': branch_error}), 400

    if data['role'] not in VALID_USER_ROLES:
        return jsonify({'success': False, 'message': 'Invalid user role'}), 400
        
    if User.query.filter_by(username=data['username']).first():
        return jsonify({'success': False, 'message': 'Username already exists'}), 400

    try:
        password_hash = hash_user_password(data['password'])
    except ValueError as error:
        return jsonify({'success': False, 'message': str(error)}), 400
    except RuntimeError:
        return jsonify({'success': False,
                        'message': 'The password could not be stored safely. Please try again.'}), 500

    user = User(
        username=data['username'],
        password=password_hash,
        role=data['role'],
        branch_id=branch.id
    )
    db.session.add(user)
    if not persisted_password_matches(user, data['password']):
        db.session.rollback()
        return jsonify({'success': False,
                        'message': 'The password could not be stored safely. Please try again.'}), 500
    db.session.commit()
    touch_account_barrier_session()
    return jsonify({
        'success': True,
        'message': 'User created',
        'branch_id': branch.id,
        'branch_name': branch.name,
    }), 201

@app.route('/api/users/<int:user_id>', methods=['GET', 'PUT', 'DELETE'])
@manager_required
def api_single_user(user_id):
    user = db.session.get(User, user_id)
    if not user:
        return jsonify({'success': False, 'message': 'User not found'}), 404
        
    if request.method == 'GET':
        return jsonify(_serialize_user_row(user))
        
    elif request.method == 'PUT':
        data = request.get_json()
        if not data:
            return jsonify({'success': False, 'message': 'No data provided'}), 400

        if 'email' in data or 'two_factor_enabled' in data:
            return jsonify(success=False, message='Use the verified email link/unlink flow.'), 400

        requested_role = data.get('role', user.role)
        if requested_role not in VALID_USER_ROLES:
            return jsonify({'success': False, 'message': 'Invalid user role'}), 400

        # Changing an existing account's role can grant (or remove) manager
        # access. Treat it with the same vendor-only barrier used for creating
        # accounts; this is enforced here so neither the dashboard nor another
        # client (including the AI agent) can bypass it.
        if requested_role != user.role and not _account_barrier_is_unlocked():
            return jsonify({
                'success': False,
                'code': 'account_barrier_locked',
                'message': 'Changing user roles is locked. Unlock the account-'
                           'creation barrier with the master credential first.',
            }), 403

        target_branch_id = user.branch_id
        branch_changed = False
        if 'branch_id' in data and data['branch_id'] not in (None, ''):
            target_branch, branch_error = _resolve_active_user_branch(data['branch_id'])
            if branch_error:
                return jsonify({'success': False, 'message': branch_error}), 400
            target_branch_id = target_branch.id
            branch_changed = target_branch_id != user.branch_id
            
        # Check if username already exists (excluding current user)
        if 'username' in data and data['username'] != user.username:
            existing_user = User.query.filter_by(username=data['username']).first()
            if existing_user and existing_user.id != user.id:
                return jsonify({'success': False, 'message': 'Username already exists'}), 400

        new_password = data.get('password')
        password_changed = bool(new_password)
        password_hash = None
        if password_changed:
            try:
                password_hash = hash_user_password(new_password)
            except ValueError as error:
                return jsonify({'success': False, 'message': str(error)}), 400
            except RuntimeError:
                return jsonify({'success': False,
                                'message': 'The password could not be stored safely. Please try again.'}), 500

        security_changed = requested_role != user.role or password_changed or branch_changed
        user.username = data.get('username', user.username)
        user.role = requested_role
        user.branch_id = target_branch_id
        if password_changed:
            user.password = password_hash

        # Prove the password round-trips before committing. A truncated or
        # double-hashed value would otherwise leave the user permanently unable
        # to sign in while the API still reports success.
        if password_changed and not persisted_password_matches(user, new_password):
            db.session.rollback()
            return jsonify({'success': False,
                            'message': 'The password could not be stored safely. Please try again.'}), 500

        if security_changed:
            # Legacy rows can predate the NOT NULL default; never let a NULL
            # version turn every future fingerprint comparison into a TypeError.
            user.email_auth_version = int(user.email_auth_version or 0) + 1
            email_auth.invalidate(user.id)

        db.session.commit()
        touch_account_barrier_session()
        return jsonify({'success': True, 'message': 'User updated'})
        
    elif request.method == 'DELETE':
        # Prevent deleting yourself
        if user.id == session['user_id']:
            return jsonify({'success': False, 'message': 'Cannot delete your own account'}), 400
        if CashierShift.query.filter_by(user_id=user.id, status='open').first():
            return jsonify({'success': False, 'message': 'Close this user\'s open shift before deleting the account'}), 409
            
        email_auth.invalidate(user.id)
        db.session.delete(user)
        db.session.commit()
        return jsonify({'success': True, 'message': 'User deleted'})


def filtered_audit_log_query(args):
    """Build the one filter contract shared by the list and TXT export."""
    query = AuditLog.query

    raw_branch_id = (args.get('branch_id') or '').strip()
    branch_id = args.get('branch_id', type=int)
    if raw_branch_id and branch_id is None:
        raise ValueError('Invalid branch filter')
    if branch_id:
        query = query.filter(AuditLog.branch_id == branch_id)

    category = (args.get('category') or '').strip()
    if category:
        query = query.filter(AuditLog.category == category)

    action = (args.get('action') or '').strip().lower()
    valid_actions = ('create', 'update', 'delete', 'login', 'logout')
    if action and action not in valid_actions:
        raise ValueError('Invalid action filter')
    if action in valid_actions:
        query = query.filter(AuditLog.action == action)

    actor = (args.get('actor') or '').strip()
    if actor:
        query = query.filter(AuditLog.actor_username.ilike(f'%{actor}%'))

    search = (args.get('q') or '').strip()
    if search:
        like_search = f'%{search}%'
        query = query.filter(or_(
            AuditLog.summary.ilike(like_search),
            AuditLog.entity_type.ilike(like_search),
            AuditLog.entity_id.ilike(like_search),
            AuditLog.entity_label.ilike(like_search),
            AuditLog.request_path.ilike(like_search),
        ))

    raw_start = (args.get('start') or '').strip()
    raw_end = (args.get('end') or '').strip()
    start_bounds = audit_day_utc_bounds(raw_start)
    if raw_start and not start_bounds:
        raise ValueError('Invalid start date; expected YYYY-MM-DD')
    if start_bounds:
        query = query.filter(AuditLog.created_at >= start_bounds[0])
    end_bounds = audit_day_utc_bounds(raw_end)
    if raw_end and not end_bounds:
        raise ValueError('Invalid end date; expected YYYY-MM-DD')
    if start_bounds and end_bounds and start_bounds[0] >= end_bounds[1]:
        raise ValueError('Start date must not be after end date')
    if end_bounds:
        query = query.filter(AuditLog.created_at < end_bounds[1])
    return query


def serialize_audit_log(row, branch_names=None):
    changes = decode_audit_changes(row)
    local_time = audit_local_datetime(row.created_at)
    branch_names = branch_names or {}
    return {
        'id': row.id,
        'created_at': row.created_at.isoformat() if row.created_at else None,
        'local_created_at': local_time.isoformat() if local_time else None,
        'local_date': local_time.strftime('%Y-%m-%d') if local_time else None,
        'local_date_label': local_time.strftime('%A, %d %B %Y') if local_time else 'Unknown date',
        'local_time': local_time.strftime('%H:%M:%S') if local_time else None,
        'timezone': 'Asia/Yangon',
        'actor_user_id': row.actor_user_id,
        'actor_username': row.actor_username,
        'actor_role': row.actor_role,
        'branch_id': row.branch_id,
        'branch_name': row.branch_name or branch_names.get(row.branch_id),
        'category': row.category,
        'action': row.action,
        'entity_type': row.entity_type,
        'entity_id': row.entity_id,
        'entity_label': row.entity_label,
        'summary': row.summary,
        'changes': changes,
        'request_method': row.request_method,
        'request_path': row.request_path,
        'ip_address': row.ip_address,
    }


@app.route('/api/logs', methods=['GET'])
@manager_or_boss_required
def api_audit_logs():
    """Return the immutable audit trail with server-side filters/pagination."""
    page = max(request.args.get('page', 1, type=int) or 1, 1)
    # Fixed small pages keep response memory and DOM work predictable. Remaining
    # rows stay write-only in SQLite until the operator chooses another page.
    per_page = AUDIT_PAGE_SIZE
    try:
        query = filtered_audit_log_query(request.args)
    except ValueError as error:
        return jsonify({'success': False, 'message': str(error)}), 400

    today_bounds = audit_day_utc_bounds(datetime.now(AUDIT_TIMEZONE).strftime('%Y-%m-%d'))
    filtered_total = query.count()
    filtered_today = query.filter(
        AuditLog.created_at >= today_bounds[0],
        AuditLog.created_at < today_bounds[1],
    ).count()
    pagination = query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).paginate(
        page=page, per_page=per_page, error_out=False)

    branch_ids = {row.branch_id for row in pagination.items if row.branch_id}
    branch_names = {
        branch.id: branch.name
        for branch in Branch.query.filter(Branch.id.in_(branch_ids)).all()
    } if branch_ids else {}

    response = jsonify({
        'items': [serialize_audit_log(row, branch_names) for row in pagination.items],
        'page': pagination.page,
        'per_page': per_page,
        'total': pagination.total,
        'total_pages': pagination.pages,
        'summary': {
            'matching': filtered_total,
            'today': filtered_today,
            'actors': query.with_entities(AuditLog.actor_username).distinct().count(),
        },
        'categories': sorted(set(AUDIT_CATEGORY_BY_ENTITY.values()) | {'System', 'Authentication'}),
    })
    response.headers['Cache-Control'] = 'private, no-store, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Vary'] = 'Cookie'
    return response


def audit_text_line(label, value):
    value = value if value not in (None, '') else '—'
    return f'{label}: {audit_text_value(value)}\n'


def audit_text_value(value):
    """Keep one logical value on one line so text cannot forge event headings."""
    return ''.join(
        character if character >= ' ' and character != '\x7f' else ' '
        for character in str(value).replace('\r', ' ').replace('\n', ' ')
    ).strip()


@app.route('/api/logs/export.txt', methods=['GET'])
@manager_or_boss_required
def export_audit_logs_text():
    """Download every filtered audit event, grouped by Asia/Yangon day."""
    try:
        query = filtered_audit_log_query(request.args)
    except ValueError as error:
        return jsonify({'success': False, 'message': str(error)}), 400
    export_limit = AUDIT_EXPORT_LIMIT
    matching_count = query.count()
    if matching_count > export_limit:
        return jsonify({
            'success': False,
            'message': f'{matching_count} events match. Narrow the date or other filters to {export_limit} events or fewer.'
        }), 413
    query = query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
    branch_names = {branch.id: branch.name for branch in Branch.query.all()}
    generated_at = datetime.now(AUDIT_TIMEZONE)

    def generate():
        # UTF-8 BOM makes Myanmar text open correctly in Windows Notepad/Excel.
        yield '\ufeffPARROT POS — SYSTEM AUDIT LOGS\n'
        yield f'Generated: {generated_at.strftime("%Y-%m-%d %H:%M:%S")} Asia/Yangon\n'
        yield 'Filters: ' + ', '.join(
            f'{audit_text_value(key)}={audit_text_value(value)}' for key, value in request.args.items()
            if key in {'q', 'category', 'action', 'actor', 'branch_id', 'start', 'end'}
        ) + '\n'
        yield '=' * 78 + '\n'
        current_date = None
        found = False
        for row in query.yield_per(500):
            found = True
            item = serialize_audit_log(row, branch_names)
            if item['local_date'] != current_date:
                current_date = item['local_date']
                yield f'\n## {audit_text_value(item["local_date_label"])} ({audit_text_value(current_date)})\n'
                yield '-' * 78 + '\n'
            yield f'\n[{audit_text_value(item["local_time"])}] {audit_text_value(item["action"].upper())} · {audit_text_value(item["category"])}\n'
            yield audit_text_line('Event', item['summary'])
            yield audit_text_line('Performed by', f'{item["actor_username"]} ({item["actor_role"] or "system"})')
            yield audit_text_line('Branch', item['branch_name'] or (f'Branch #{item["branch_id"]}' if item['branch_id'] else 'System-wide'))
            record = item['entity_type'] + (f' #{item["entity_id"]}' if item['entity_id'] else '')
            yield audit_text_line('Record', record)
            yield audit_text_line('Request', f'{item["request_method"] or "—"} {item["request_path"] or "—"}')
            yield audit_text_line('IP address', item['ip_address'])
            yield 'Changes:\n' + json.dumps(item['changes'], ensure_ascii=False, indent=2) + '\n'
        if not found:
            yield '\nNo audit events matched the selected filters.\n'

    filename = f'parrot_pos_logs_{generated_at.strftime("%Y%m%d_%H%M%S")}.txt'
    return Response(
        stream_with_context(generate()),
        content_type='text/plain; charset=utf-8',
        headers={
            'Content-Disposition': f'attachment; filename="{filename}"',
            'Cache-Control': 'private, no-store, max-age=0',
            'Pragma': 'no-cache',
            'Vary': 'Cookie',
        },
    )

# --- PROMOTIONS API ---
@app.route('/api/promotions', methods=['GET', 'POST'])
@manager_required
def api_promotions():
    myanmar_tz = pytz.timezone('Asia/Yangon')
    branch_id = get_current_branch_id()
    
    if request.method == 'GET':
        promotions = Promotion.query.join(Product).filter(Product.branch_id == branch_id).all()
        now = datetime.now(myanmar_tz)

        return jsonify([{
            'id': p.id,
            'product_id': p.product_id,
            'product_name': p.product.name,
            'sku': p.product.sku,
            'product_code': p.product.product_number,
            'product_number': p.product.product_number,
            'discount_type': p.discount_type,
            'discount_value': p.discount_value,
            'start_date': p.start_date.astimezone(myanmar_tz).isoformat() if p.start_date.tzinfo else myanmar_tz.localize(p.start_date).isoformat(),
            'end_date': p.end_date.astimezone(myanmar_tz).isoformat() if p.end_date.tzinfo else myanmar_tz.localize(p.end_date).isoformat(),
            'is_active': (myanmar_tz.localize(p.start_date) <= now <= myanmar_tz.localize(p.end_date))
        } for p in promotions])

    elif request.method == 'POST':
        data = request.get_json()
        required = ['product_id', 'discount_type', 'discount_value', 'start_date', 'end_date']
        if not data or not all(k in data for k in required):
            return jsonify({'success': False, 'message': 'Missing required fields'}), 400
        if not Product.query.filter_by(id=data['product_id'], branch_id=branch_id).first():
            return jsonify({'success': False, 'message': 'Product not found in this branch'}), 404

        try:
            # Convert to Myanmar timezone
            start_date = datetime.fromisoformat(data['start_date'].replace('Z', '+00:00'))
            end_date = datetime.fromisoformat(data['end_date'].replace('Z', '+00:00'))
            
            start_date = start_date.astimezone(myanmar_tz)
            end_date = end_date.astimezone(myanmar_tz)

            if end_date <= start_date:
                return jsonify({'success': False, 'message': 'End date must be after start date'}), 400

            promotion = Promotion(
                product_id=data['product_id'],
                discount_type=data['discount_type'],
                discount_value=data['discount_value'],
                start_date=start_date,
                end_date=end_date
            )
            db.session.add(promotion)
            db.session.commit()

            return jsonify({'success': True, 'message': 'Promotion created!'}), 201
        except Exception as e:
            db.session.rollback()
            return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/api/promotions/<int:promo_id>', methods=['GET', 'PUT', 'DELETE'])
@manager_required
def api_single_promotion(promo_id):
    promo = Promotion.query.join(Product).filter(
        Promotion.id == promo_id, Product.branch_id == get_current_branch_id()
    ).first_or_404()
    myanmar_tz = pytz.timezone('Asia/Yangon')

    if request.method == 'GET':
        return jsonify({
            'id': promo.id,
            'product_id': promo.product_id,
            'product_name': promo.product.name,
            'sku': promo.product.sku,
            'product_code': promo.product.product_number,
            'product_number': promo.product.product_number,
            'discount_type': promo.discount_type,
            'discount_value': promo.discount_value,
            'start_date': promo.start_date.astimezone(myanmar_tz).isoformat() if promo.start_date.tzinfo else myanmar_tz.localize(promo.start_date).isoformat(),
            'end_date': promo.end_date.astimezone(myanmar_tz).isoformat() if promo.end_date.tzinfo else myanmar_tz.localize(promo.end_date).isoformat()
        })

    elif request.method == 'DELETE':
        db.session.delete(promo)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Promotion deleted'})

    elif request.method == 'PUT':
        data = request.get_json()
        try:
            # Update fields if provided
            if 'start_date' in data:
                start_dt = datetime.fromisoformat(data['start_date'])
                promo.start_date = myanmar_tz.localize(start_dt)
            if 'end_date' in data:
                end_dt = datetime.fromisoformat(data['end_date'])
                promo.end_date = myanmar_tz.localize(end_dt)
            if 'discount_type' in data:
                promo.discount_type = data['discount_type']
            if 'discount_value' in data:
                promo.discount_value = data['discount_value']

            # Validate date range
            if promo.end_date <= promo.start_date:
                return jsonify({'success': False, 'message': 'End date must be after start date'}), 400

            db.session.commit()
            return jsonify({'success': True, 'message': 'Promotion updated'})
        except Exception as e:
            db.session.rollback()
            return jsonify({'success': False, 'message': str(e)}), 500

# Customer API Endpoints
@app.route('/api/pos/customers', methods=['GET'])
@login_required
def api_pos_customers():
    """Checkout lookup, not a customer-management or credit-account endpoint."""
    customers = Customer.query.filter_by(branch_id=get_current_branch_id()).order_by(Customer.name).all()
    return jsonify([{'id': customer.id, 'name': customer.name, 'phone': customer.phone} for customer in customers])


@app.route('/api/customers', methods=['GET', 'POST'])
@manager_required
def api_customers():
    branch_id = get_current_branch_id()
    
    if request.method == 'GET':
        customers = Customer.query.filter_by(branch_id=branch_id).all()
        return jsonify([{
            'id': c.id,
            'name': c.name,
            'phone': c.phone,
            'email': c.email,
            'address': c.address,
            'created_at': c.created_at.isoformat(),
            'total_debt': money_float(sum(max(to_decimal(d.balance), Decimal('0.00')) for d in c.debts if d.balance > 0))
        } for c in customers])
    
    elif request.method == 'POST':
        data = request.get_json()
        if not data or not 'name' in data:
            return jsonify({'success': False, 'message': 'Missing required fields'}), 400
        
        customer = Customer(
            name=data['name'],
            phone=data.get('phone'),
            email=data.get('email'),
            address=data.get('address'),
            branch_id=branch_id
        )
        db.session.add(customer)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Customer added'}), 201

# Purchase Order & Receiving API Endpoints
def purchase_orders_for_filters(search_query='', status_filter='', supplier_filter='',
                                start_date='', end_date='', *, as_query=False, prefix=False, page_bound=False):
    """Purchase orders for the tab's filters, newest first.

    Shared by the purchase order list API and its PDF/Excel exports so a
    downloaded report always matches the tab's filtered view.
    """
    query = PurchaseOrder.query

    if search_query:
        if prefix:
            pattern = prefix_pattern(search_query)
            if not page_bound:
                by_number = db.session.query(PurchaseOrder.id).filter(PurchaseOrder.po_number.like(pattern, escape='\\'))
                by_supplier = db.session.query(PurchaseOrder.id).filter(PurchaseOrder.supplier_id.in_(
                    db.session.query(Supplier.id).filter(Supplier.name.like(pattern, escape='\\'))))
                query = query.filter(PurchaseOrder.id.in_(by_number.union(by_supplier)))
        else:
            like_query = f"%{search_query}%"
            query = query.filter(
                (PurchaseOrder.po_number.ilike(like_query)) |
                (Supplier.name.ilike(like_query))
            ).join(Supplier)

    if status_filter == 'invoiced':
        query = query.filter(PurchaseOrder.id.in_(select(PurchaseInvoice.purchase_order_id)))
    elif status_filter:
        query = query.filter(PurchaseOrder.status == status_filter)

    if supplier_filter:
        try:
            query = query.filter(PurchaseOrder.supplier_id == int(supplier_filter))
        except ValueError:
            raise InventoryQueryError('Invalid supplier ID') from None

    if start_date:
        try:
            start_dt = datetime.strptime(start_date, '%Y-%m-%d')
            query = query.filter(PurchaseOrder.created_at >= start_dt)
        except ValueError:
            raise InventoryQueryError('Invalid start date') from None

    if end_date:
        try:
            end_dt = datetime.strptime(end_date, '%Y-%m-%d') + timedelta(days=1)
            query = query.filter(PurchaseOrder.created_at < end_dt)
        except ValueError:
            raise InventoryQueryError('Invalid end date') from None

    if as_query:
        if search_query and prefix and page_bound:
            # Preserve all predicates (supplier/status/date) inside every probe.
            probes = [query.filter(PurchaseOrder.po_number.like(pattern, escape='\\')),
                      query.filter(PurchaseOrder.supplier_id.in_(db.session.query(Supplier.id).filter(
                          Supplier.name.like(pattern, escape='\\'))))]
            return query.filter(PurchaseOrder.id.in_(bounded_search_ids(probes, PurchaseOrder.id)))
        return query
    return query.options(joinedload(PurchaseOrder.supplier), joinedload(PurchaseOrder.creator),
        joinedload(PurchaseOrder.approver)).order_by(PurchaseOrder.id.desc()).limit(100).all()


def serialize_purchase_register(orders):
    """Aggregate only the selected orders' lines, never instantiate line graphs."""
    ids = [po.id for po in orders]
    invoices = purchase_invoice_summaries(ids)
    receipt_ids = {po_id for (po_id,) in db.session.query(GoodsReceipt.purchase_order_id)
        .filter(GoodsReceipt.purchase_order_id.in_(ids)).distinct()} if ids else set()
    stats = {row.purchase_order_id: row for row in db.session.query(
        PurchaseOrderItem.purchase_order_id,
        func.count(PurchaseOrderItem.id).label('items_count'),
        func.sum(case((PurchaseOrderItem.received_qty >= PurchaseOrderItem.ordered_qty, 1), else_=0)).label('received_count'),
        func.sum(PurchaseOrderItem.ordered_qty).label('ordered'),
        func.sum(PurchaseOrderItem.received_qty).label('received'),
        func.min(Product.branch_id).label('min_branch'),
        func.max(Product.branch_id).label('max_branch'),
    ).outerjoin(Product, Product.id == PurchaseOrderItem.product_id)
     .filter(PurchaseOrderItem.purchase_order_id.in_(ids))
     .group_by(PurchaseOrderItem.purchase_order_id).all()} if ids else {}
    branch_ids = {po.branch_id for po in orders if po.branch_id}
    branch_ids.update(row.min_branch for row in stats.values() if row.min_branch)
    names = dict(db.session.query(Branch.id, Branch.name).filter(Branch.id.in_(branch_ids)).all()) if branch_ids else {}
    result = []
    for po in orders:
        stat = stats.get(po.id)
        branch_id = stat.min_branch if stat and stat.min_branch else po.branch_id
        result.append({
            'id': po.id, 'po_number': po.po_number, 'supplier_id': po.supplier_id,
            'supplier_name': po.supplier.name if po.supplier else 'Unknown',
            'product_branch': ('Multiple branches' if stat and stat.min_branch != stat.max_branch
                               else names.get(branch_id, 'Unassigned')),
            'status': po.status, 'status_label': purchase_order_status_label(po.status),
            'invoice': invoices.get(po.id),
            'has_goods_receipt': po.id in receipt_ids,
            'total_amount': po.total_amount, 'notes': po.notes,
            'expected_delivery_date': po.expected_delivery_date.isoformat() if po.expected_delivery_date else None,
            'created_by': po.creator.username if po.creator else None,
            'approved_by': po.approver.username if po.approver else None,
            'approved_at': po.approved_at.isoformat() if po.approved_at else None,
            'created_at': po.created_at.isoformat(),
            'updated_at': po.updated_at.isoformat() if po.updated_at else None,
            'items_count': stat.items_count if stat else 0,
            'received_items_count': int(stat.received_count or 0) if stat else 0,
            'total_ordered': int(stat.ordered or 0) if stat else 0,
            'total_received': int(stat.received or 0) if stat else 0,
        })
    return result


def purchase_order_product_branch_label(po, items=None):
    """Describe the catalog branches represented by a shared purchase order.

    Callers that already loaded the order's lines (exports) pass them in so the
    label costs no extra query; the SQL fallback covers single-order reads.
    """
    if items is None:
        minimum, maximum = db.session.query(func.min(Product.branch_id), func.max(Product.branch_id))\
            .join(PurchaseOrderItem, PurchaseOrderItem.product_id == Product.id)\
            .filter(PurchaseOrderItem.purchase_order_id == po.id).one()
    else:
        branch_ids = {item.product.branch_id for item in items
                      if item.product and item.product.branch_id}
        minimum = min(branch_ids) if branch_ids else None
        maximum = max(branch_ids) if branch_ids else None
    if minimum != maximum:
        return 'Multiple branches'
    branch_id = minimum or po.branch_id
    branch = db.session.get(Branch, branch_id) if branch_id else None
    return branch.name if branch else 'Unassigned'


def purchase_order_letterhead_context(po, currency_code):
    """Token values for the branch's purchase-order letterhead.

    Client details stay on the branch record (plus the receipt brand override),
    so the saved template holds only layout and wording, never copied company
    data that could drift out of date.
    """
    branch = db.session.get(Branch, po.branch_id) if po.branch_id else None
    brand_name = (get_branch_setting('receipt_brand_name', '', po.branch_id) or '').strip()
    supplier = po.supplier
    return {
        'brand_name': brand_name or (branch.name if branch else 'Parrot POS'),
        'branch_name': branch.name if branch else 'Unassigned',
        'branch_address': (branch.address or '') if branch else '',
        'branch_phone': (branch.phone or '') if branch else '',
        'branch_email': (branch.email or '') if branch else '',
        'po_number': po.po_number or '',
        'po_date': po.created_at.strftime('%Y-%m-%d') if po.created_at else '',
        'po_status': (po.status or '').upper(),
        'expected_delivery': (po.expected_delivery_date.strftime('%Y-%m-%d')
                              if po.expected_delivery_date else ''),
        'supplier_name': supplier.name if supplier else '',
        'supplier_contact': (supplier.contact_person or '') if supplier else '',
        'supplier_phone': (supplier.phone or '') if supplier else '',
        'total': format_currency(po.total_amount, currency_code),
    }


def purchase_invoice_summaries(ids):
    if not ids:
        return {}
    from purchase_invoicing import invoice_payload
    return {invoice.purchase_order_id: invoice_payload(invoice) for invoice in
            PurchaseInvoice.query.options(defer(PurchaseInvoice.snapshot)).filter(
                PurchaseInvoice.purchase_order_id.in_(ids))}


def serialize_purchase_order(po, include_items=False):
    """Purchase order payload shared by the list API and the exports."""
    items = list(po.items)
    payload = {
        'id': po.id,
        'po_number': po.po_number,
        'supplier_id': po.supplier_id,
        'supplier_name': po.supplier.name if po.supplier else 'Unknown',
        'product_branch': purchase_order_product_branch_label(po, items),
        'status': po.status,
        'status_label': purchase_order_status_label(po.status),
        'total_amount': po.total_amount,
        'expected_delivery_date': po.expected_delivery_date.isoformat() if po.expected_delivery_date else None,
        'notes': po.notes,
        'created_by': po.creator.username if po.creator else None,
        'approved_by': po.approver.username if po.approver else None,
        'approved_at': po.approved_at.isoformat() if po.approved_at else None,
        'created_at': po.created_at.isoformat(),
        'updated_at': po.updated_at.isoformat() if po.updated_at else None,
        'items_count': len(items),
        'received_items_count': sum(1 for i in items if i.received_qty >= i.ordered_qty),
        'total_ordered': sum(i.ordered_qty for i in items),
        'total_received': sum(i.received_qty for i in items),
    }
    if include_items:
        payload['items'] = [{
            'product_name': item.product.name if item.product else 'Unknown product',
            'sku': item.product.sku if item.product else None,
            'product_sku': item.product.sku if item.product else None,
            'product_code': item.product.product_number if item.product else None,
            'product_number': item.product.product_number if item.product else None,
            'ordered_qty': item.ordered_qty,
            'received_qty': item.received_qty,
            'unit_cost': item.unit_cost,
            'line_total': money_float(
                safe_to_decimal(item.ordered_qty) * safe_to_decimal(item.unit_cost or 0)
            ),
        } for item in items]
    return payload


@app.route('/api/purchase_orders', methods=['GET', 'POST'])
@manager_or_boss_required
def api_purchase_orders():
    if request.method == 'GET':
        # Get filter parameters
        search_query = (request.args.get('q') or '').strip()
        status_filter = (request.args.get('status') or '').strip()
        supplier_filter = (request.args.get('supplier_id') or '').strip()
        start_date = (request.args.get('start_date') or '').strip()
        end_date = (request.args.get('end_date') or '').strip()

        register = request.args.get('view') == 'register'
        query = purchase_orders_for_filters(
            search_query, status_filter, supplier_filter,
            start_date, end_date, as_query=True, prefix=register, page_bound=register,
        ).options(joinedload(PurchaseOrder.supplier), joinedload(PurchaseOrder.creator), joinedload(PurchaseOrder.approver))
        if register:
            rows, paging = cursor_rows(query, PurchaseOrder.id)
            return jsonify(items=serialize_purchase_register(rows), **paging)
        rows = query.order_by(PurchaseOrder.id.desc()).limit(100).all()
        return jsonify(serialize_purchase_register(rows))

    data = request.get_json() or {}
    supplier_id = data.get('supplier_id')
    items = data.get('items') or []
    expected_delivery_date = data.get('expected_delivery_date')

    if not supplier_id or not items:
        return jsonify({'success': False, 'message': 'Supplier and at least one item are required'}), 400
    if not isinstance(items, list) or len(items) > ORDER_LINE_LIMIT:
        raise InventoryQueryError(f'An order may contain at most {ORDER_LINE_LIMIT} lines')

    supplier = db.session.get(Supplier, supplier_id)
    if not supplier:
        return jsonify({'success': False, 'message': 'Supplier not found'}), 404

    try:
        # Parse expected delivery date
        exp_delivery_dt = None
        if expected_delivery_date:
            try:
                exp_delivery_dt = datetime.fromisoformat(expected_delivery_date.replace('Z', '+00:00'))
            except ValueError:
                try:
                    exp_delivery_dt = datetime.strptime(expected_delivery_date, '%Y-%m-%d')
                except ValueError:
                    pass
        
        po = PurchaseOrder(
            po_number=generate_po_number(),
            supplier_id=supplier_id,
            status='draft',
            notes=(data.get('notes') or '').strip() or None,
            expected_delivery_date=exp_delivery_dt,
            created_by=session.get('user_id'),
            branch_id=get_current_branch_id()
        )
        db.session.add(po)
        db.session.flush()

        from purchase_invoicing import parse_unit_cost
        total_amount = Decimal('0.00')
        for item in items:
            if not isinstance(item, dict):
                db.session.rollback()
                return jsonify({'success': False, 'message': 'Each order item must be an object'}), 400
            product_id = item.get('product_id')
            raw_quantity = item.get('ordered_qty', 0)
            try:
                if isinstance(raw_quantity, bool):
                    raise ValueError
                ordered_qty = int(raw_quantity)
                if isinstance(raw_quantity, float) and not raw_quantity.is_integer():
                    raise ValueError
                if isinstance(raw_quantity, str) and str(ordered_qty) != raw_quantity.strip():
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                db.session.rollback()
                return jsonify({'success': False, 'message': 'Ordered quantity must be a positive whole number'}), 400
            try:
                unit_cost = parse_unit_cost(item.get('unit_cost', 0) or 0)
            except ValueError as error:
                db.session.rollback()
                return jsonify({'success': False, 'message': str(error)}), 400

            if ordered_qty <= 0:
                db.session.rollback()
                return jsonify({'success': False, 'message': 'Ordered quantity must be greater than 0'}), 400

            product = db.session.get(Product, product_id)
            if not product:
                db.session.rollback()
                return jsonify({'success': False, 'message': f'Product not found: {product_id}'}), 404

            po_item = PurchaseOrderItem(
                purchase_order_id=po.id,
                product_id=product_id,
                ordered_qty=ordered_qty,
                received_qty=0,
                unit_cost=float(unit_cost)
            )
            db.session.add(po_item)
            total_amount += ordered_qty * unit_cost

        if total_amount > Decimal('999999999999.99'):
            db.session.rollback()
            return jsonify({'success': False, 'message': 'Purchase order total is too large'}), 400
        po.total_amount = float(total_amount)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Purchase order created', 'purchase_order_id': po.id, 'po_number': po.po_number}), 201
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error creating purchase order: {str(e)}")
        return jsonify({'success': False, 'message': 'Failed to create purchase order'}), 500


@app.route('/api/purchase_orders/products', methods=['GET'])
@manager_or_boss_required
def api_purchase_order_products():
    """Catalog choices from every branch (or a filtered branch) for the shared purchase form."""
    query = Product.query
    exact_id = request.args.get('id')
    offset = 0
    if exact_id:
        query = query.filter(Product.id == bounded_integer('id', 1, 2147483647))
    else:
        raw_branch_id = (request.args.get('branch_id') or '').strip()
        selected_branch_id = None
        if raw_branch_id and raw_branch_id.lower() != 'all':
            if raw_branch_id.lower() == 'current':
                selected_branch_id = get_current_branch_id()
            else:
                selected_branch_id = bounded_integer('branch_id', 1, 2147483647)
                if not Branch.query.filter_by(id=selected_branch_id, is_active=True).first():
                    raise InventoryQueryError('Branch filter is stale or inactive')
            if selected_branch_id is not None:
                query = query.filter(Product.branch_id == selected_branch_id)
        category_branch_id = selected_branch_id if selected_branch_id is not None else get_current_branch_id()
        query = filter_product_category(query, category_branch_id)
        search = (request.args.get('q') or '').strip()
        if search:
            query = query.filter(Product.id.in_(product_lookup_candidates(search)))
        raw_offset = (request.args.get('offset') or '').strip()
        if raw_offset:
            try:
                offset = int(raw_offset)
            except ValueError:
                raise InventoryQueryError('offset must be a non-negative integer') from None
            if offset < 0 or offset > 50000:
                raise InventoryQueryError('offset must be between 0 and 50000')
    ordered = query.order_by(Product.name.collate('NOCASE'), Product.id)
    if offset:
        ordered = ordered.offset(offset)
    products = ordered.limit(bounded_integer('limit', 30, 50)).all()
    branch_ids = {product.branch_id for product in products if product.branch_id}
    branch_names = dict(db.session.query(Branch.id, Branch.name).filter(Branch.id.in_(branch_ids)).all()) if branch_ids else {}
    return jsonify([{
        'id': product.id,
        'name': product.name,
        'price': product.price,
        'cost': product.cost,
        'stock': product.stock,
        'category': product.category,
        'branch_id': product.branch_id,
        'branch_name': branch_names.get(product.branch_id, 'Unassigned'),
        'sku': product.sku,
        'product_code': product.product_number,
        'product_number': product.product_number,
        'barcode': product.barcode,
    } for product in products])

@app.route('/api/purchase_orders/export', methods=['GET'])
@manager_or_boss_required
def export_purchase_orders():
    """Download the purchase order register as a professional PDF or Excel report.

    Uses exactly the tab's filters (search, status, supplier, date range), and
    the workbook adds a line-item sheet plus a report-info cover sheet.
    """
    search_query = (request.args.get('q') or '').strip()
    status_filter = (request.args.get('status') or '').strip()
    supplier_filter = (request.args.get('supplier_id') or '').strip()
    start_date = (request.args.get('start_date') or '').strip()
    end_date = (request.args.get('end_date') or '').strip()
    report_format = normalize_report_format(request.args.get('format'))
    query = purchase_orders_for_filters(
        search_query, status_filter, supplier_filter,
        start_date, end_date, as_query=True, prefix=request.args.get('search_mode') == 'prefix',
    )
    query = export_rows(query, PurchaseOrder.id)
    # Bound the line-item sheet too, not just the number of orders.
    line_probe = (db.session.query(PurchaseOrderItem.id).filter(
        PurchaseOrderItem.purchase_order_id.in_(query.with_entities(PurchaseOrder.id))
    ).limit(EXPORT_ROW_LIMIT + 1).all())
    if len(line_probe) > EXPORT_ROW_LIMIT:
        raise InventoryQueryError(f'Export exceeds {EXPORT_ROW_LIMIT:,} line items. Narrow the date range.', 413)
    purchase_orders = query.options(joinedload(PurchaseOrder.supplier), joinedload(PurchaseOrder.creator),
        joinedload(PurchaseOrder.approver), selectinload(PurchaseOrder.items).joinedload(PurchaseOrderItem.product))
    purchase_orders = purchase_orders.order_by(PurchaseOrder.id.desc()).all()
    supplier_name = ''
    if supplier_filter:
        supplier = db.session.get(Supplier, int(supplier_filter)) if supplier_filter.isdigit() else None
        supplier_name = supplier.name if supplier else supplier_filter

    records = [serialize_purchase_order(po, include_items=True) for po in purchase_orders]
    invoices = purchase_invoice_summaries([po.id for po in purchase_orders])
    for record in records:
        record['invoice'] = invoices.get(record['id'])
    filters_text = describe_filters({
        'Search': search_query,
        'Status': purchase_order_status_label(status_filter) if status_filter else '',
        'Supplier': supplier_name,
        'From': start_date,
        'To': end_date,
    })
    report = build_purchase_order_report(
        records,
        brand={'name': get_setting('pos_name', DEFAULT_RECEIPT_BRAND_NAME)},
        branch_name='All branches',
        generated_by=session.get('username') or '',
        filters_text=filters_text,
        currency_suffix=get_currency_suffix(),
    )

    if report_format == 'pdf':
        payload = build_report_pdf(report)
    else:
        payload = build_report_xlsx(
            report,
            extra_sheets=[
                build_purchase_order_item_sheet(
                    records, currency_suffix=get_currency_suffix()
                )
            ],
        )
    filename = report_filename(report['file_stem'], report_format)
    response = make_response(payload)
    response.headers['Content-Type'] = report_content_type(report_format)
    response.headers['Content-Disposition'] = report_disposition(filename, report_format)
    return response


@app.route('/api/purchase_orders/summary', methods=['GET'])
@manager_or_boss_required
def api_purchase_orders_summary():
    """Get purchase order summary statistics"""
    now = datetime.utcnow()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    
    fields = {'total': func.count(PurchaseOrder.id)}
    for status in ('draft', 'pending', 'approved', 'partially_received', 'received', 'cancelled'):
        key = 'pending_approval' if status == 'pending' else status
        fields[key] = func.coalesce(func.sum(case((PurchaseOrder.status == status, 1), else_=0)), 0)
    fields['monthly_received'] = func.coalesce(func.sum(case((and_(
        PurchaseOrder.status == 'received', PurchaseOrder.updated_at >= month_start), 1), else_=0)), 0)
    fields['monthly_amount'] = func.coalesce(func.sum(case((and_(
        PurchaseOrder.created_at >= month_start, PurchaseOrder.status != 'cancelled'), PurchaseOrder.total_amount), else_=0)), 0)
    values = db.session.query(*(expression.label(key) for key, expression in fields.items())).one()
    result = dict(values._mapping)
    result['invoiced'] = PurchaseInvoice.query.count()
    result['monthly_amount'] = money_float(result['monthly_amount'])
    return jsonify(result)

@app.route('/api/purchase_orders/<int:po_id>', methods=['GET', 'PUT', 'DELETE'])
@manager_or_boss_required
def api_single_purchase_order(po_id):
    if request.method in ('PUT', 'DELETE'):
        from record_management import edit_purchase_order, delete_purchase_order
        data = request.get_json(silent=True)
        if request.method == 'PUT':
            result, status = edit_purchase_order(db, globals(), po_id, data,
                                                actor_id=session.get('user_id'))
        else:
            result, status = delete_purchase_order(db, globals(), po_id,
                confirm=data.get('confirm', False) if isinstance(data, dict) else False,
                actor_id=session.get('user_id'))
        return jsonify(result), status
    po = PurchaseOrder.query.options(joinedload(PurchaseOrder.supplier), joinedload(PurchaseOrder.creator),
        joinedload(PurchaseOrder.approver)).filter_by(id=po_id).first()
    if not po:
        return jsonify({'success': False, 'message': 'Purchase order not found'}), 404

    if request.method == 'GET':
        item_query = PurchaseOrderItem.query.filter_by(purchase_order_id=po_id).options(joinedload(PurchaseOrderItem.product))
        if request.args.get('view') == 'receiving':
            items, paging = cursor_rows(item_query, PurchaseOrderItem.id)
        else:
            items = item_query.order_by(PurchaseOrderItem.id).limit(ORDER_LINE_LIMIT + 1).all()
            if len(items) > ORDER_LINE_LIMIT:
                raise InventoryQueryError('This legacy order exceeds 500 detail lines. Use paged Receiving to process it.', 413)
            paging = {'has_more': False, 'next_cursor': None}
        return jsonify({
            **paging,
            'id': po.id,
            'po_number': po.po_number,
            'supplier_id': po.supplier_id,
            'supplier_name': po.supplier.name if po.supplier else 'Unknown',
            'product_branch': purchase_order_product_branch_label(po),
            'supplier_phone': po.supplier.phone if po.supplier else None,
            'supplier_email': po.supplier.email if po.supplier else None,
            'supplier_address': po.supplier.address if po.supplier else None,
            'status': po.status,
            'status_label': purchase_order_status_label(po.status),
            'invoice': purchase_invoice_summaries([po.id]).get(po.id),
            'has_goods_receipt': db.session.query(GoodsReceipt.query.filter_by(purchase_order_id=po.id).exists()).scalar(),
            'total_amount': po.total_amount,
            'expected_delivery_date': po.expected_delivery_date.isoformat() if po.expected_delivery_date else None,
            'notes': po.notes,
            'created_by': po.creator.username if po.creator else None,
            'approved_by': po.approver.username if po.approver else None,
            'approved_at': po.approved_at.isoformat() if po.approved_at else None,
            'cancelled_at': po.cancelled_at.isoformat() if po.cancelled_at else None,
            'cancelled_reason': po.cancelled_reason,
            'created_at': po.created_at.isoformat(),
            'updated_at': po.updated_at.isoformat() if po.updated_at else None,
            'items': [{
                'id': item.id,
                'product_id': item.product_id,
                'product_name': item.product.name if item.product else 'Unknown',
                'product_sku': item.product.sku if item.product else None,
                'product_code': item.product.product_number if item.product else None,
                'product_number': item.product.product_number if item.product else None,
                'product_barcode': item.product.barcode if item.product else None,
                'ordered_qty': item.ordered_qty,
                'received_qty': item.received_qty,
                'remaining_qty': item.ordered_qty - item.received_qty,
                'unit_cost': item.unit_cost,
                'line_total': item.ordered_qty * item.unit_cost
            } for item in items]
        })
    


@app.route('/api/purchase_orders/<int:po_id>/approve', methods=['POST'])
@manager_or_boss_required
def api_approve_purchase_order(po_id):
    """Approve a purchase order"""
    po = db.session.get(PurchaseOrder, po_id)
    if not po:
        return jsonify({'success': False, 'message': 'Purchase order not found'}), 404
    
    if po.status not in ('draft', 'pending'):
        return jsonify({'success': False, 'message': 'Only draft or pending purchase orders can be approved'}), 400
    
    po.status = 'approved'
    po.approved_by = session.get('user_id')
    po.approved_at = datetime.utcnow()
    db.session.commit()
    
    return jsonify({'success': True, 'message': 'Purchase order approved'})

@app.route('/api/purchase_orders/<int:po_id>/submit', methods=['POST'])
@manager_or_boss_required
def api_submit_purchase_order(po_id):
    """Submit a draft purchase order for approval"""
    po = db.session.get(PurchaseOrder, po_id)
    if not po:
        return jsonify({'success': False, 'message': 'Purchase order not found'}), 404
    
    if po.status != 'draft':
        return jsonify({'success': False, 'message': 'Only draft purchase orders can be submitted'}), 400
    
    po.status = 'pending'
    db.session.commit()
    
    return jsonify({'success': True, 'message': 'Purchase order submitted for approval'})

@app.route('/api/purchase_orders/<int:po_id>/cancel', methods=['POST'])
@manager_or_boss_required
def api_cancel_purchase_order(po_id):
    """Cancel a purchase order"""
    from purchase_receiving import cancel_purchase_order
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(success=False, message='A JSON object is required'), 400
    result, status = cancel_purchase_order(db, globals(), po_id, data.get('reason'))
    return jsonify(result), status


@app.route('/api/purchase_orders/<int:po_id>/invoice', methods=['GET', 'POST', 'DELETE'])
@manager_or_boss_required
def api_purchase_invoice(po_id):
    from purchase_invoicing import create_purchase_invoice, invoice_payload
    if request.method == 'POST':
        result, status = create_purchase_invoice(db, globals(), po_id, request.get_json(silent=True),
            actor_id=session.get('user_id'), get_currency=get_currency_code)
        return jsonify(result), status
    if request.method == 'DELETE':
        from record_management import delete_purchase_invoice
        data = request.get_json(silent=True)
        result, status = delete_purchase_invoice(db, globals(), po_id,
            confirm=data.get('confirm', False) if isinstance(data, dict) else False,
            actor_id=session.get('user_id'))
        return jsonify(result), status
    invoice = db.session.get(PurchaseInvoice, po_id)
    if not invoice:
        return jsonify(success=False, message='Purchase invoice not found'), 404
    return jsonify(invoice=invoice_payload(invoice, include_items=True))


@app.route('/api/purchase_orders/<int:po_id>/receipts', methods=['GET'])
@manager_or_boss_required
def api_purchase_order_receipts(po_id):
    if not db.session.get(PurchaseOrder, po_id):
        return jsonify(success=False, message='Purchase order not found'), 404
    query = GoodsReceipt.query.filter_by(purchase_order_id=po_id)
    rows, paging = cursor_rows(query, GoodsReceipt.id)
    return jsonify(**paging, items=[{'id': row.id, 'number': row.number, 'created_at': row.created_at.isoformat(),
        'actor_id': row.actor_id, **row.snapshot} for row in rows])

@app.route('/api/purchase_orders/<int:po_id>/receipts/<int:receipt_id>/print', methods=['GET'])
@manager_or_boss_required
def api_print_goods_receipt(po_id, receipt_id):
    receipt = GoodsReceipt.query.filter_by(id=receipt_id, purchase_order_id=po_id).first()
    if receipt is None:
        return jsonify(success=False, message='Goods receipt not found'), 404
    po = db.session.get(PurchaseOrder, po_id)
    branch = db.session.get(Branch, po.branch_id) if po and po.branch_id else None
    if branch is None:
        return jsonify(success=False, message='Ordering branch not found'), 404
    snapshot = receipt.snapshot or {}
    lines = snapshot.get('items') or []
    return verification_pdf(branch, 'Goods Receipt', receipt.number,
        [('Receipt number', receipt.number), ('Purchase order', snapshot.get('po_number') or po.po_number),
         ('Supplier', snapshot.get('supplier_name') or '-'),
         ('Received at', receipt.created_at.strftime('%Y-%m-%d %H:%M UTC')),
         ('Ordering branch', branch.name)],
        ('#', 'Product', 'SKU / Product Code', 'Ordered', 'Received', 'Physical count'),
        [(index, line.get('product_name') or '-',
          ' / '.join(v for v in (line.get('sku'), line.get('product_code') or line.get('product_number')) if v) or '-',
          line.get('ordered_qty') or 0, line.get('received_qty') or 0, '________')
         for index, line in enumerate(lines, 1)],
        'GOODS RECEIPT VERIFICATION  |  Compare received units against physical stock',
        header_context={'po_number': snapshot.get('po_number') or po.po_number,
                        'po_date': po.created_at.strftime('%Y-%m-%d') if po.created_at else ''})


@app.route('/api/purchase_orders/<int:po_id>/receive', methods=['POST'])
@manager_or_boss_required
def api_receive_purchase_order(po_id):
    from purchase_receiving import receive_purchase_order
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(success=False, message='A JSON object is required'), 400
    try:
        result, status = receive_purchase_order(db, {
            'PurchaseOrder': PurchaseOrder, 'WarehouseInventory': WarehouseInventory,
            'PurchaseOrderItem': PurchaseOrderItem, 'ReceiptRequest': ReceiptRequest,
        }, po_id, data.get('items'), idempotency_key=(data['idempotency_key'] if 'idempotency_key' in data else request.headers.get('Idempotency-Key')),
            actor_id=session.get('user_id'))
        return jsonify(result), status
    except Exception:
        app.logger.exception('Error receiving purchase order')
        return jsonify(success=False, message='Failed to process receiving'), 500

@app.route('/api/purchase_orders/<int:po_id>/print', methods=['GET'])
@manager_or_boss_required
def api_print_purchase_order(po_id):
    """Generate the printable Purchase Order PDF at any stage after creation."""
    po = PurchaseOrder.query.options(
        joinedload(PurchaseOrder.supplier),
        joinedload(PurchaseOrder.creator),
        joinedload(PurchaseOrder.approver),
    ).filter_by(id=po_id).first()
    if not po:
        return jsonify({'success': False, 'message': 'Purchase order not found'}), 404
    invoice = db.session.get(PurchaseInvoice, po_id, options=[defer(PurchaseInvoice.snapshot)])
    items = PurchaseOrderItem.query.filter_by(purchase_order_id=po_id).options(
        joinedload(PurchaseOrderItem.product).joinedload(Product.unit_ref)
    ).order_by(PurchaseOrderItem.id).limit(ORDER_LINE_LIMIT + 1).all()
    if len(items) > ORDER_LINE_LIMIT:
        raise InventoryQueryError('This legacy order exceeds the 500-line print limit.', 413)

    currency = invoice.currency if invoice else get_currency_code()
    buffer = io.BytesIO()
    branch = db.session.get(Branch, po.branch_id) if po.branch_id else None
    template = get_po_template(branch)
    logo_filename = get_branch_setting(PO_TEMPLATE_LOGO_SETTING, '', po.branch_id)
    page_width, page_height = (dimension * mm for dimension in po_template_page_size(template))
    logo_path = os.path.join(app.config['PO_LOGO_FOLDER'], logo_filename) if logo_filename else None
    letterhead = purchase_order_letterhead_context(po, currency)
    margin = template['page_inset_mm'] * mm

    doc = SimpleDocTemplate(buffer, pagesize=(page_width, page_height), title=f'Purchase Order {po.po_number}',
                           rightMargin=margin, leftMargin=margin,
                           topMargin=margin, bottomMargin=20*mm)
    elements = [
        PurchaseOrderTemplateHeader(template, letterhead),
        Spacer(1, 8),
    ]
    supplier = po.supplier
    lines = []
    for item in items:
        product = item.product
        cost = safe_to_decimal(item.unit_cost)
        lines.append((product.name if product else 'Unknown product', product.sku if product else None,
                      product.product_number if product else None,
                      item.ordered_qty, product.unit_ref.symbol if product and product.unit_ref else None,
                      format_money_number(round_money(cost), currency),
                      format_money_number(round_money(cost * item.ordered_qty), currency)))

    invoice_fields = (
        [('Supplier invoice no.', invoice.supplier_reference),
         ('Invoice date', invoice.invoice_date.isoformat()),
         ('Matched total', f'{format_money_number(Decimal(invoice.total_minor) / 100, invoice.currency)} {invoice.currency}')]
        if invoice else None
    )
    summary_fields = [
        ('Prepared by', po.creator.username if po.creator else '-'),
        ('Approved by', po.approver.username if po.approver else 'Pending approval'),
        ('Total items', f'{len(items)} line(s) / {sum(i.ordered_qty for i in items)} unit(s)'),
        ('Order total', f'{format_money_number(round_money(po.total_amount), currency)} {currency}'),
    ]

    elements.extend(purchase_order_body(
        doc.width - 12,  # SimpleDocTemplate frames have 6pt padding on each side.
        details=[('PO number', po.po_number), ('Order date', letterhead['po_date']),
                 ('Expected delivery', letterhead['expected_delivery'] or 'Not specified'),
                 ('Order status', purchase_order_status_label(po.status)),
                 ('Product branch', purchase_order_product_branch_label(po, items))],
        buyer=[('Company', letterhead['brand_name']), ('Ordering branch', letterhead['branch_name']),
               ('Address', letterhead['branch_address']), ('Phone', letterhead['branch_phone']),
               ('Email', letterhead['branch_email'])],
        supplier=[('Company', supplier.name if supplier else 'Unknown supplier'),
                  ('Contact', supplier.contact_person if supplier else None),
                  ('Address', supplier.address if supplier else None),
                  ('Phone', supplier.phone if supplier else None), ('Email', supplier.email if supplier else None),
                  ('Tax ID', supplier.tax_id if supplier else None),
                  ('Payment terms on file', supplier.payment_terms if supplier else None)],
        invoice=invoice_fields,
        summary=summary_fields,
        lines=lines, currency=currency, total=format_money_number(round_money(po.total_amount), currency), notes=po.notes,
    ))

    def stamp_footer(canvas, document):
        draw_po_template_footer(canvas, document, template, letterhead)

    def stamp_later_page(canvas, document):
        draw_po_continuation(canvas, document, po.po_number)
        stamp_footer(canvas, document)

    # afterPage runs after all flowables, so the logo may cover text and tables.
    doc.afterPage = lambda: draw_po_template_logo(doc.canv, doc, template, logo_path)
    doc.build(elements, onFirstPage=stamp_footer, onLaterPages=stamp_later_page)
    buffer.seek(0)
    
    response = make_response(buffer.getvalue())
    response.headers['Content-Type'] = 'application/pdf'
    response.headers['Content-Disposition'] = f'inline; filename=PO_{po.po_number}.pdf'
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@app.route('/api/purchase_orders/<int:po_id>/invoice/print', methods=['GET'])
@manager_or_boss_required
def api_print_purchase_invoice(po_id):
    """Generate a printable Purchase Invoice PDF after the invoice is recorded."""
    po = PurchaseOrder.query.options(
        joinedload(PurchaseOrder.supplier),
        joinedload(PurchaseOrder.creator),
    ).filter_by(id=po_id).first()
    if not po:
        return jsonify({'success': False, 'message': 'Purchase order not found'}), 404
    invoice = db.session.get(PurchaseInvoice, po_id)
    if not invoice:
        return jsonify(success=False, message='Purchase invoice not found. Create the purchase invoice before printing.'), 404

    snapshot = invoice.snapshot or {}
    snapshot_items = snapshot.get('items') or []
    product_ids = {item.get('product_id') for item in snapshot_items if item.get('product_id')}
    unit_map = {}
    if product_ids:
        products = Product.query.options(joinedload(Product.unit_ref)).filter(Product.id.in_(product_ids)).all()
        unit_map = {p.id: (p.unit_ref.symbol if p.unit_ref else None) for p in products}

    receipts = GoodsReceipt.query.filter_by(purchase_order_id=po_id).order_by(GoodsReceipt.id.asc()).all()
    actor = db.session.get(User, invoice.actor_id) if invoice.actor_id else None

    buffer = io.BytesIO()
    branch = db.session.get(Branch, po.branch_id) if po.branch_id else None
    template = copy.deepcopy(get_po_template(branch))
    for element in template['elements']:
        if element.get('id') == 'title':
            element['text'] = 'PURCHASE INVOICE'
        elif element.get('id') == 'reference':
            element['text'] = f'Invoice {invoice.supplier_reference}  \u00b7  {invoice.invoice_date.isoformat()}'
    logo_filename = get_branch_setting(PO_TEMPLATE_LOGO_SETTING, '', po.branch_id)
    page_width, page_height = (dimension * mm for dimension in po_template_page_size(template))
    logo_path = os.path.join(app.config['PO_LOGO_FOLDER'], logo_filename) if logo_filename else None
    letterhead = purchase_order_letterhead_context(po, invoice.currency)
    margin = template['page_inset_mm'] * mm

    doc = SimpleDocTemplate(buffer, pagesize=(page_width, page_height),
                            title=f'Purchase Invoice {invoice.supplier_reference}',
                            rightMargin=margin, leftMargin=margin,
                            topMargin=margin, bottomMargin=20 * mm)
    elements = [
        PurchaseOrderTemplateHeader(template, letterhead),
        Spacer(1, 8),
    ]
    supplier = po.supplier
    lines = []
    total_qty = 0
    for item in snapshot_items:
        qty = int(item.get('quantity') or 0)
        total_qty += qty
        cost = safe_to_decimal(item.get('unit_cost') or 0)
        lines.append((
            item.get('product_name') or 'Unknown product',
            item.get('sku'),
            item.get('product_code') or item.get('product_number'),
            qty,
            unit_map.get(item.get('product_id')),
            format_money_number(round_money(cost), invoice.currency),
            format_money_number(round_money(cost * qty), invoice.currency),
        ))

    total_display = format_money_number(Decimal(invoice.total_minor) / 100, invoice.currency)
    grn_numbers = ', '.join(r.number for r in receipts) if receipts else 'Legacy receipt (pre-GRN)'
    receipt_details = [
        ('GRN number(s)', grn_numbers),
        ('Receipts count', f'{len(receipts)} receipt(s)' if receipts else 'Legacy'),
        ('Total received', f'{len(snapshot_items)} line(s) / {total_qty} unit(s)'),
        ('Matched total', f'{total_display} {invoice.currency}'),
    ]
    invoice_details = [
        ('Supplier invoice no.', invoice.supplier_reference),
        ('Invoice date', invoice.invoice_date.isoformat()),
        ('Purchase order', snapshot.get('po_number') or po.po_number),
        ('Order date', letterhead['po_date']),
        ('Recorded by', actor.username if actor else '-'),
        ('Recorded at', invoice.created_at.strftime('%Y-%m-%d %H:%M UTC') if invoice.created_at else '-'),
    ]

    elements.extend(purchase_invoice_body(
        doc.width - 12,
        invoice_details=invoice_details,
        receipt_details=receipt_details,
        buyer=[('Company', letterhead['brand_name']), ('Ordering branch', letterhead['branch_name']),
               ('Address', letterhead['branch_address']), ('Phone', letterhead['branch_phone']),
               ('Email', letterhead['branch_email'])],
        supplier=[('Company', snapshot.get('supplier_name') or (supplier.name if supplier else 'Unknown supplier')),
                  ('Contact', supplier.contact_person if supplier else None),
                  ('Address', supplier.address if supplier else None),
                  ('Phone', supplier.phone if supplier else None), ('Email', supplier.email if supplier else None),
                  ('Tax ID', supplier.tax_id if supplier else None),
                  ('Payment terms on file', supplier.payment_terms if supplier else None)],
        lines=lines,
        currency=invoice.currency,
        total=total_display,
        notes=po.notes,
    ))

    def stamp_footer(canvas, document):
        draw_po_template_footer(canvas, document, template, letterhead)

    def stamp_later_page(canvas, document):
        draw_po_continuation(canvas, document, invoice.supplier_reference, label='PURCHASE INVOICE')
        stamp_footer(canvas, document)

    doc.afterPage = lambda: draw_po_template_logo(doc.canv, doc, template, logo_path)
    doc.build(elements, onFirstPage=stamp_footer, onLaterPages=stamp_later_page)
    buffer.seek(0)

    safe_ref = re.sub(r'[^A-Za-z0-9._-]+', '_', invoice.supplier_reference).strip('_') or po.po_number
    response = make_response(buffer.getvalue())
    response.headers['Content-Type'] = 'application/pdf'
    response.headers['Content-Disposition'] = f'inline; filename=Invoice_{safe_ref}.pdf'
    response.headers['Cache-Control'] = 'private, no-store'
    return response

# Supplier API Endpoints
@app.route('/api/suppliers/categories', methods=['GET'])
@manager_required
def api_supplier_categories():
    """Category choices for the shared supplier form, independent of active branch."""
    branch_names = {branch.id: branch.name for branch in Branch.query.all()}
    categories = Category.query.order_by(Category.name.asc()).all()
    # This endpoint spans every branch, so resolve the parent chains from the
    # rows already loaded instead of a lazy query per category.
    paths = category_paths(categories)
    return jsonify([{
        'id': category.id,
        'name': category.name,
        'branch_name': branch_names.get(category.branch_id, 'Unassigned'),
        # Supplier forms show the full shelf path when a category is nested.
        'path': paths.get(category.id, (category.name, 0))[0],
        'depth': paths.get(category.id, (category.name, 0))[1],
    } for category in categories])


@app.route('/api/suppliers', methods=['GET', 'POST'])
def api_suppliers():
    if 'user_id' not in session:
        return jsonify({'error': 'Unauthorized'}), 401
    role = session.get('role')
    if role not in ADMIN_ROLES:
        if not (role == 'accounting' and request.method == 'GET' and request.args.get('view') == 'lookup'):
            return jsonify({'error': 'Manager access required'}), 403
    branch_id = get_current_branch_id()
    
    if request.method == 'GET':
        query = Supplier.query
        if request.args.get('view') == 'lookup':
            if request.args.get('id'):
                query = query.filter(Supplier.id == bounded_integer('id', 1, 2147483647))
            else:
                search = (request.args.get('q') or '').strip()
                if search:
                    query = query.filter(Supplier.name.like(prefix_pattern(search), escape='\\'))
            rows = query.order_by(Supplier.name.collate('NOCASE'), Supplier.id).limit(
                bounded_integer('limit', 30, 50)).all()
            return jsonify([{'id': row.id, 'name': row.name, 'is_active': bool(row.is_active)} for row in rows])
        search_query = (request.args.get('q') or '').strip()
        active_filter = (request.args.get('active') or '').strip().lower()
        category_filter = (request.args.get('category') or '').strip()
        category_id_filter = request.args.get('category_id')

        if search_query:
            like_query = f"%{search_query}%"
            query = query.filter(
                (Supplier.name.ilike(like_query)) |
                (Supplier.contact_person.ilike(like_query)) |
                (Supplier.phone.ilike(like_query)) |
                (Supplier.email.ilike(like_query))
            )

        if active_filter in ('active', 'inactive'):
            query = query.filter(Supplier.is_active.is_(active_filter == 'active'))
        
        if category_id_filter:
            try:
                query = query.filter(Supplier.category_id == int(category_id_filter))
            except ValueError:
                pass  # Invalid category_id, ignore filter
        elif category_filter:
            paths = category_paths(Category.query.all())
            matching_ids = [cid for cid, (path, _) in paths.items() if path == category_filter]
            query = query.filter(or_(
                Supplier.category == category_filter,
                Supplier.category_id.in_(matching_ids),
            ))

        suppliers = query.order_by(Supplier.name.asc()).all()
        path_map = category_paths_for_products(suppliers)
        return jsonify([{
            'id': s.id,
            'name': s.name,
            'contact_person': s.contact_person,
            'phone': s.phone,
            'email': s.email,
            'address': s.address,
            'payment_terms': s.payment_terms,
            'lead_time_days': s.lead_time_days,
            'is_active': bool(s.is_active),
            'notes': s.notes,
            'category': s.category_ref.name if s.category_ref else s.category,
            'top_level_category': _top_level_from_path(path_map.get(s.category_id, (s.category, None))[0]),
            'category_path': path_map.get(s.category_id, (s.category, None))[0],
            'parent_category': path_map.get(s.category_id, (None, None))[1],
            'category_id': s.category_id,
            'tax_id': s.tax_id,
            'website': s.website,
            'bank_name': s.bank_name,
            'bank_account': s.bank_account,
            'quality_rating': s.quality_rating,
            'delivery_rating': s.delivery_rating,
            'total_orders': s.total_orders,
            'on_time_deliveries': s.on_time_deliveries,
            'performance_score': round(((s.quality_rating or 0) + (s.delivery_rating or 0)) / 2, 1) if s.quality_rating or s.delivery_rating else 0,
            'created_at': s.created_at.isoformat(),
            'updated_at': s.updated_at.isoformat() if s.updated_at else None
        } for s in suppliers])

    elif request.method == 'POST':
        data = request.get_json()
        if not data or not data.get('name'):
            return jsonify({'success': False, 'message': 'Supplier name is required'}), 400

        supplier_name = str(data['name']).strip()
        if not supplier_name:
            return jsonify({'success': False, 'message': 'Supplier name is required'}), 400

        email = (data.get('email') or '').strip() or None
        if email and '@' not in email:
            return jsonify({'success': False, 'message': 'Invalid supplier email address'}), 400

        lead_time_days = data.get('lead_time_days')
        if lead_time_days in ('', None):
            lead_time_days = None
        else:
            try:
                lead_time_days = int(lead_time_days)
                if lead_time_days < 0:
                    return jsonify({'success': False, 'message': 'Lead time cannot be negative'}), 400
            except (TypeError, ValueError):
                return jsonify({'success': False, 'message': 'Lead time must be a whole number'}), 400

        existing_supplier = Supplier.query.filter(Supplier.name.ilike(supplier_name)).first()
        if existing_supplier:
            return jsonify({'success': False, 'message': 'Supplier with this name already exists'}), 400

        category_id = data.get('category_id')
        category = db.session.get(Category, category_id) if category_id else None
        if category_id and not category:
            return jsonify({'success': False, 'message': 'Category not found'}), 400
        if not category_id and data.get('category'):
            category_name = str(data['category']).strip()
            category = Category.query.filter(
                db.func.lower(Category.name) == category_name.lower()
            ).first()
            if not category:
                return jsonify({'success': False, 'message': 'Category not found'}), 400

        supplier = Supplier(
            name=supplier_name,
            contact_person=(data.get('contact_person') or '').strip() or None,
            phone=(data.get('phone') or '').strip() or None,
            email=email,
            address=(data.get('address') or '').strip() or None,
            payment_terms=(data.get('payment_terms') or '').strip() or None,
            lead_time_days=lead_time_days,
            is_active=bool(data.get('is_active', True)),
            notes=(data.get('notes') or '').strip() or None,
            category_id=category.id if category else None,
            category=category.name if category else None,
            tax_id=(data.get('tax_id') or '').strip() or None,
            website=(data.get('website') or '').strip() or None,
            bank_name=(data.get('bank_name') or '').strip() or None,
            bank_account=(data.get('bank_account') or '').strip() or None,
            quality_rating=float(data.get('quality_rating', 0) or 0),
            delivery_rating=float(data.get('delivery_rating', 0) or 0),
            branch_id=branch_id
        )
        db.session.add(supplier)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Supplier added', 'supplier_id': supplier.id}), 201

@app.route('/api/suppliers/<int:supplier_id>', methods=['GET', 'PUT', 'DELETE'])
@manager_required
def api_single_supplier(supplier_id):
    supplier = db.session.get(Supplier, supplier_id)
    if not supplier:
        return jsonify({'success': False, 'message': 'Supplier not found'}), 404

    if request.method == 'GET':
        # Calculate performance metrics
        total_orders = supplier.total_orders or 0
        on_time = supplier.on_time_deliveries or 0
        on_time_rate = round((on_time / total_orders) * 100, 1) if total_orders > 0 else 0
        category_path, parent_category = category_paths_for_products([supplier]).get(
            supplier.category_id, (supplier.category, None))
        
        return jsonify({
            'id': supplier.id,
            'name': supplier.name,
            'contact_person': supplier.contact_person,
            'phone': supplier.phone,
            'email': supplier.email,
            'address': supplier.address,
            'payment_terms': supplier.payment_terms,
            'lead_time_days': supplier.lead_time_days,
            'is_active': bool(supplier.is_active),
            'notes': supplier.notes,
            'category': supplier.category_ref.name if supplier.category_ref else supplier.category,
            'top_level_category': _top_level_from_path(category_path),
            'category_path': category_path,
            'parent_category': parent_category,
            'category_id': supplier.category_id,
            'tax_id': supplier.tax_id,
            'website': supplier.website,
            'bank_name': supplier.bank_name,
            'bank_account': supplier.bank_account,
            'quality_rating': supplier.quality_rating,
            'delivery_rating': supplier.delivery_rating,
            'total_orders': total_orders,
            'on_time_deliveries': on_time,
            'on_time_rate': on_time_rate,
            'created_at': supplier.created_at.isoformat(),
            'updated_at': supplier.updated_at.isoformat() if supplier.updated_at else None
        })

    elif request.method == 'PUT':
        data = request.get_json()
        if not data:
            return jsonify({'success': False, 'message': 'No data provided'}), 400

        name = data.get('name', supplier.name)
        if not name or not str(name).strip():
            return jsonify({'success': False, 'message': 'Supplier name is required'}), 400

        cleaned_name = str(name).strip()
        duplicate = Supplier.query.filter(
            Supplier.id != supplier.id,
            Supplier.name.ilike(cleaned_name),
        ).first()
        if duplicate:
            return jsonify({'success': False, 'message': 'Supplier with this name already exists'}), 400

        email = data.get('email', supplier.email)
        email = (email or '').strip() or None
        if email and '@' not in email:
            return jsonify({'success': False, 'message': 'Invalid supplier email address'}), 400

        lead_time_days = data.get('lead_time_days', supplier.lead_time_days)
        if lead_time_days in ('', None):
            lead_time_days = None
        else:
            try:
                lead_time_days = int(lead_time_days)
                if lead_time_days < 0:
                    return jsonify({'success': False, 'message': 'Lead time cannot be negative'}), 400
            except (TypeError, ValueError):
                return jsonify({'success': False, 'message': 'Lead time must be a whole number'}), 400

        supplier.name = cleaned_name
        supplier.contact_person = (data.get('contact_person', supplier.contact_person) or '').strip() or None
        supplier.phone = (data.get('phone', supplier.phone) or '').strip() or None
        supplier.email = email
        supplier.address = (data.get('address', supplier.address) or '').strip() or None
        supplier.payment_terms = (data.get('payment_terms', supplier.payment_terms) or '').strip() or None
        supplier.lead_time_days = lead_time_days
        supplier.is_active = bool(data.get('is_active', supplier.is_active))
        supplier.notes = (data.get('notes', supplier.notes) or '').strip() or None
        if 'category_id' in data:
            category_id = data.get('category_id')
            category = (
                db.session.get(Category, supplier.category_id)
                if category_id and str(category_id) == str(supplier.category_id)
                else db.session.get(Category, category_id) if category_id else None
            )
            if category_id and not category:
                return jsonify({'success': False, 'message': 'Category not found'}), 400
            supplier.category_id = category.id if category else None
            supplier.category = category.name if category else None
        elif 'category' in data:
            category_name = str(data.get('category') or '').strip()
            category = Category.query.filter(
                db.func.lower(Category.name) == category_name.lower()
            ).first() if category_name else None
            if category_name and not category:
                return jsonify({'success': False, 'message': 'Category not found'}), 400
            supplier.category_id = category.id if category else None
            supplier.category = category.name if category else None
        supplier.tax_id = (data.get('tax_id', supplier.tax_id) or '').strip() or None
        supplier.website = (data.get('website', supplier.website) or '').strip() or None
        supplier.bank_name = (data.get('bank_name', supplier.bank_name) or '').strip() or None
        supplier.bank_account = (data.get('bank_account', supplier.bank_account) or '').strip() or None
        if 'quality_rating' in data:
            supplier.quality_rating = float(data['quality_rating'] or 0)
        if 'delivery_rating' in data:
            supplier.delivery_rating = float(data['delivery_rating'] or 0)
        supplier.updated_at = datetime.utcnow()

        db.session.commit()
        return jsonify({'success': True, 'message': 'Supplier updated'})

    elif request.method == 'DELETE':
        if (PurchaseOrder.query.filter_by(supplier_id=supplier.id).first()
                or SupplierCommunication.query.filter_by(supplier_id=supplier.id).first()
                or SupplierPriceAgreement.query.filter_by(supplier_id=supplier.id).first()):
            return jsonify({'success': False, 'message': 'Supplier has linked records and cannot be deleted'}), 409
        db.session.delete(supplier)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Supplier deleted'})

@app.route('/api/suppliers/<int:supplier_id>/orders', methods=['GET'])
@manager_required
def api_supplier_orders(supplier_id):
    """Get all purchase orders for a supplier"""
    supplier = db.session.get(Supplier, supplier_id)
    if not supplier:
        return jsonify({'success': False, 'message': 'Supplier not found'}), 404
    
    orders = PurchaseOrder.query.filter_by(supplier_id=supplier_id).order_by(PurchaseOrder.created_at.desc()).all()
    return jsonify([{
        'id': po.id,
        'po_number': po.po_number,
        'status': po.status,
        'total_amount': po.total_amount,
        'created_at': po.created_at.isoformat(),
        'items_count': len(po.items)
    } for po in orders])

@app.route('/api/suppliers/<int:supplier_id>/communications', methods=['GET', 'POST'])
@manager_required
def api_supplier_communications(supplier_id):
    """Get or add supplier communications"""
    supplier = db.session.get(Supplier, supplier_id)
    if not supplier:
        return jsonify({'success': False, 'message': 'Supplier not found'}), 404
    
    if request.method == 'GET':
        communications = SupplierCommunication.query.filter_by(supplier_id=supplier_id).order_by(SupplierCommunication.created_at.desc()).all()
        return jsonify([{
            'id': c.id,
            'communication_type': c.communication_type,
            'subject': c.subject,
            'content': c.content,
            'created_by': c.creator.username if c.creator else None,
            'created_at': c.created_at.isoformat()
        } for c in communications])
    
    elif request.method == 'POST':
        data = request.get_json() or {}
        comm_type = (data.get('communication_type') or '').strip()
        subject = (data.get('subject') or '').strip()
        content = (data.get('content') or '').strip()
        
        if not comm_type or comm_type not in ('call', 'email', 'meeting', 'other'):
            return jsonify({'success': False, 'message': 'Valid communication type required (call, email, meeting, other)'}), 400
        
        comm = SupplierCommunication(
            supplier_id=supplier_id,
            communication_type=comm_type,
            subject=subject or None,
            content=content or None,
            created_by=session.get('user_id')
        )
        db.session.add(comm)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Communication logged'})

@app.route('/api/suppliers/<int:supplier_id>/ratings', methods=['POST'])
@manager_required
def api_supplier_ratings(supplier_id):
    """Update supplier ratings"""
    supplier = db.session.get(Supplier, supplier_id)
    if not supplier:
        return jsonify({'success': False, 'message': 'Supplier not found'}), 404
    
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not any(
        field in data for field in ('quality_rating', 'delivery_rating')
    ):
        return jsonify({'success': False, 'message': 'Provide quality or delivery ratings'}), 400

    ratings = {}
    for field, label in (('quality_rating', 'Quality'), ('delivery_rating', 'Delivery')):
        if field not in data:
            continue
        try:
            if isinstance(data[field], bool):
                raise ValueError('Boolean is not a rating')
            value = float(data[field])
        except (TypeError, ValueError):
            return jsonify({'success': False, 'message': f'Invalid {label.lower()} rating'}), 400
        if not math.isfinite(value) or not (value == 0 or 1 <= value <= 5):
            return jsonify({'success': False, 'message': f'{label} rating must be 1–5, or 0 for Not rated'}), 400
        ratings[field] = value

    # Validate the entire request before mutating either score.
    for field, value in ratings.items():
        setattr(supplier, field, value)
    supplier.updated_at = datetime.utcnow()
    db.session.commit()
    return jsonify({'success': True, 'message': 'Ratings updated'})

@app.route('/api/suppliers/<int:supplier_id>/products', methods=['GET', 'POST'])
@manager_required
def api_supplier_products(supplier_id):
    """Get or add supplier-specific product pricing"""
    supplier = db.session.get(Supplier, supplier_id)
    if not supplier:
        return jsonify({'success': False, 'message': 'Supplier not found'}), 404
    
    if request.method == 'GET':
        agreements = SupplierPriceAgreement.query.join(Product).filter(
            SupplierPriceAgreement.supplier_id == supplier_id,
        ).all()
        branch_names = {branch.id: branch.name for branch in Branch.query.all()}
        return jsonify([{
            'id': a.id,
            'product_id': a.product_id,
            'product_name': a.product.name if a.product else 'Unknown',
            'sku': a.product.sku if a.product else None,
            'product_sku': a.product.sku if a.product else None,
            'product_code': a.product.product_number if a.product else None,
            'product_number': a.product.product_number if a.product else None,
            'product_branch': branch_names.get(a.product.branch_id, '') if a.product else '',
            'agreed_price': a.agreed_price,
            'valid_from': a.valid_from.isoformat() if a.valid_from else None,
            'valid_to': a.valid_to.isoformat() if a.valid_to else None,
            'notes': a.notes
        } for a in agreements])
    
    elif request.method == 'POST':
        data = request.get_json() or {}
        product_id = data.get('product_id')
        agreed_price = data.get('agreed_price')
        
        if not product_id or agreed_price is None:
            return jsonify({'success': False, 'message': 'Product and agreed price are required'}), 400
        
        product = db.session.get(Product, product_id)
        if not product:
            return jsonify({'success': False, 'message': 'Product not found'}), 404
        
        valid_from = None
        valid_to = None
        if data.get('valid_from'):
            try:
                valid_from = datetime.fromisoformat(data['valid_from'].replace('Z', '+00:00'))
            except ValueError:
                pass
        if data.get('valid_to'):
            try:
                valid_to = datetime.fromisoformat(data['valid_to'].replace('Z', '+00:00'))
            except ValueError:
                pass
        
        agreement = SupplierPriceAgreement(
            supplier_id=supplier_id,
            product_id=product_id,
            agreed_price=float(agreed_price),
            valid_from=valid_from,
            valid_to=valid_to,
            notes=(data.get('notes') or '').strip() or None
        )
        db.session.add(agreement)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Price agreement added'})

# ==================== Warehouse Management APIs ====================

def warehouse_inventory_query(search_query='', low_stock=False, *, prefix=False, page_bound=False):
    query = WarehouseInventory.query.join(Product).filter(WarehouseInventory.quantity > 0)
    query = filter_product_category(query, get_current_branch_id())
    if low_stock:
        query = query.filter(WarehouseInventory.quantity <= LOW_STOCK_THRESHOLD)
    if search_query:
        if prefix:
            if page_bound:
                pattern = prefix_pattern(search_query)
                probes = [query.filter(Product.name.like(pattern, escape='\\')),
                          query.filter(Product.barcode.like(pattern, escape='\\')),
                          query.filter(Product.sku.like(pattern, escape='\\')),
                          query.filter(Product.product_number.like(pattern, escape='\\'))]
                query = query.filter(WarehouseInventory.id.in_(bounded_search_ids(probes, WarehouseInventory.id)))
            else:
                query = query.filter(WarehouseInventory.product_id.in_(product_prefix_ids(search_query)))
        else:
            pattern = f'%{search_query}%'
            query = query.filter(or_(Product.name.ilike(pattern), Product.barcode.ilike(pattern),
                                     Product.sku.ilike(pattern), Product.product_number.ilike(pattern)))
    return query


def serialize_warehouse_rows(inventory):
    product_ids = {item.product_id for item in inventory}
    totals = dict(db.session.query(WarehouseInventory.product_id, func.sum(WarehouseInventory.quantity))
        .filter(WarehouseInventory.product_id.in_(product_ids))
        .group_by(WarehouseInventory.product_id).all()) if product_ids else {}
    branch_ids = {item.product.branch_id for item in inventory if item.product and item.product.branch_id}
    branch_names = dict(db.session.query(Branch.id, Branch.name).filter(Branch.id.in_(branch_ids)).all()) if branch_ids else {}
    return [{
        'id': item.id, 'product_id': item.product_id,
        'product_name': item.product.name if item.product else 'Unknown',
        'product_branch': branch_names.get(item.product.branch_id, '') if item.product else '',
        'barcode': item.product.barcode if item.product else None,
        'sku': item.product.sku if item.product else None,
        'product_sku': item.product.sku if item.product else None,
        'product_code': item.product.product_number if item.product else None,
        'product_number': item.product.product_number if item.product else None,
        'quantity': item.quantity, 'total_warehouse_qty': int(totals.get(item.product_id, 0) or 0),
        'main_stock': item.product.stock if item.product else 0,
        'location': item.location, 'batch_number': item.batch_number, 'unit_cost': item.unit_cost,
        'total_value': money_float(safe_to_decimal(item.quantity) * safe_to_decimal(item.unit_cost or 0)),
        'received_date': item.received_date.isoformat() if item.received_date else None,
        'expiry_date': item.expiry_date.isoformat() if item.expiry_date else None,
        'notes': item.notes, 'created_at': item.created_at.isoformat(),
        'updated_at': item.updated_at.isoformat() if item.updated_at else None,
    } for item in inventory]


def warehouse_inventory_records(search_query='', low_stock=False):
    """Warehouse stock rows (quantity > 0) with the tab's optional filters.

    Shared by the stock list API and its PDF/Excel exports so a downloaded
    report always matches what the Warehouse tab is showing.
    """
    query = export_rows(warehouse_inventory_query(search_query, low_stock,
        prefix=request.args.get('search_mode') == 'prefix'), WarehouseInventory.id)
    return serialize_warehouse_rows(query.options(joinedload(WarehouseInventory.product))
        .order_by(WarehouseInventory.id.desc()).all())

@app.route('/api/warehouse', methods=['GET'])
@manager_required
def api_warehouse_inventory():
    """Get all warehouse inventory with optional filters"""
    search_query = (request.args.get('q') or '').strip()
    low_stock = request.args.get('low_stock', '').strip().lower() == 'true'

    register = request.args.get('view') == 'register'
    query = warehouse_inventory_query(search_query, low_stock, prefix=register, page_bound=register).options(joinedload(WarehouseInventory.product))
    if register:
        rows, paging = cursor_rows(query, WarehouseInventory.id)
        return jsonify(items=serialize_warehouse_rows(rows), **paging)
    return jsonify(serialize_warehouse_rows(query.order_by(WarehouseInventory.id.desc()).limit(100).all()))

@app.route('/api/warehouse/export', methods=['GET'])
@manager_required
def export_warehouse_stock():
    """Download the warehouse stock list as a professional PDF or Excel report.

    Honours the same search / low-stock filters as the Warehouse tab, then adds
    the letterhead, KPI summary, totals and page numbering the report needs.
    """
    search_query = (request.args.get('q') or '').strip()
    low_stock = request.args.get('low_stock', '').strip().lower() == 'true'
    report_format = normalize_report_format(request.args.get('format'))
    records = warehouse_inventory_records(search_query, low_stock)
    report = build_warehouse_stock_report(
        records,
        brand={'name': get_setting('pos_name', DEFAULT_RECEIPT_BRAND_NAME)},
        branch_name='Shared Warehouse',
        generated_by=session.get('username') or '',
        filters_text=describe_filters({
            'Search': search_query,
            'Low stock only': low_stock,
        }),
        currency_suffix=get_currency_suffix(),
    )

    payload = build_report_pdf(report) if report_format == 'pdf' else build_report_xlsx(report)
    filename = report_filename(report['file_stem'], report_format)
    response = make_response(payload)
    response.headers['Content-Type'] = report_content_type(report_format)
    response.headers['Content-Disposition'] = report_disposition(filename, report_format)
    return response

@app.route('/api/warehouse/summary', methods=['GET'])
@manager_required
def api_warehouse_summary():
    """Get warehouse summary statistics (SQL aggregates; no ORM hydration)."""
    # Round each batch to cents and sum integers: the original code rounded
    # every batch with Decimal ROUND_HALF_UP, and a per-row Python callback for
    # a million batches took ~11s. SQLite's ROUND(..., 2) also rounds halves
    # away from zero, so 3 x 0.105 still yields 0.32 as a batch total.
    batch_cents = func.cast(func.round(
        WarehouseInventory.quantity * WarehouseInventory.unit_cost, 2) * 100, db.Integer)
    active = WarehouseInventory.quantity > 0
    # Two passes on purpose: one grouped DISTINCT count (which can walk the
    # product_id index) and one row aggregate, instead of forcing a single scan
    # to build a distinct set and evaluate money math at the same time.
    total_skus = db.session.query(
        func.count(func.distinct(WarehouseInventory.product_id))
    ).filter(active).scalar() or 0
    total_units, total_cents, low_stock_count = db.session.query(
        func.coalesce(func.sum(WarehouseInventory.quantity), 0),
        func.coalesce(func.sum(batch_cents), 0),
        func.coalesce(func.sum(case((WarehouseInventory.quantity <= LOW_STOCK_THRESHOLD, 1), else_=0)), 0),
    ).join(Product).filter(active).one()
    
    # Get recent transfers count (last 7 days)
    week_ago = datetime.utcnow() - timedelta(days=7)
    recent_transfers = WarehouseTransfer.query.filter(
        WarehouseTransfer.created_at >= week_ago,
    ).count()
    
    return jsonify({
        'total_skus': total_skus,
        'total_units': total_units,
        'total_value': money_float(Decimal(total_cents) / 100),
        'recent_transfers': recent_transfers,
        'low_stock_count': low_stock_count
    })

@app.route('/api/warehouse/transfer', methods=['POST'])
@manager_required
def api_warehouse_transfer():
    """Transfer stock from the shared warehouse to a selected branch."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(success=False, message='A JSON object is required'), 400

    def positive_integer(value):
        if isinstance(value, bool) or not re.fullmatch(r'[0-9]+', str(value)):
            raise ValueError()
        number = int(value)
        if number < 1 or number > 2147483647:
            raise ValueError()
        return number

    try:
        product_id = positive_integer(data.get('product_id'))
        quantity = positive_integer(data.get('quantity'))
        target = data.get('target_branch_id')
        target_branch_id = (get_current_branch_id() if target in (None, '', 'current')
                            else positive_integer(target))
    except (TypeError, ValueError):
        return jsonify(success=False, message='Product, quantity and target must be positive integers'), 400
    batch_number = data.get('batch_number') or None
    transfer_batch_id = data.get('transfer_batch_id') or None
    notes = data.get('notes') or None
    key = data.get('idempotency_key') or request.headers.get('Idempotency-Key') or None
    if any(value is not None and not isinstance(value, str) for value in (batch_number, transfer_batch_id, notes, key)):
        return jsonify(success=False, message='Invalid transfer metadata'), 400
    if key and (len(key) > 128 or not key.strip()):
        return jsonify(success=False, message='Invalid idempotency key'), 400
    if transfer_batch_id is not None:
        transfer_batch_id = transfer_batch_id.strip()
        if not transfer_batch_id or len(transfer_batch_id) > 64:
            return jsonify(success=False, message='Invalid transfer batch ID'), 400
    notes = notes.strip() if notes else None
    fingerprint_parts = [product_id, quantity, target_branch_id, batch_number, notes, session.get('user_id')]
    if transfer_batch_id:
        fingerprint_parts.append(transfer_batch_id)
    fingerprint = hashlib.sha256(json.dumps(
        fingerprint_parts,
        separators=(',', ':')).encode()).hexdigest()
    try:
        # Discard the read-only authorization transaction before acquiring the
        # SQLite writer lock. All reads and writes below share this transaction.
        db.session.rollback()
        db.session.execute(text('BEGIN IMMEDIATE'))
        if key:
            previous = db.session.get(TransferRequest, key)
            if previous:
                if previous.fingerprint != fingerprint:
                    db.session.rollback()
                    return jsonify(success=False, message='Idempotency key already used for another transfer'), 409
                result = dict(success=True, replayed=True, transfer_id=previous.transfer_id,
                              target_product_id=previous.target_product_id,
                              new_main_stock=previous.resulting_stock,
                              message='Transfer already completed')
                db.session.rollback()
                return jsonify(result)
        product = db.session.get(Product, product_id)
        target_branch = Branch.query.filter_by(id=target_branch_id, is_active=True).first()
        if not product or not target_branch:
            db.session.rollback()
            return jsonify(success=False, message='Product or target branch not found'), 404
        # Validate identity before debiting any batch. A catalog copy whose
        # barcode was edited needs explicit reconciliation, not silent credit
        # to inventory that the source's physical barcode can no longer scan.
        target_product = Product.query.filter_by(
            branch_id=target_branch_id, catalog_id=product.catalog_id).first() if product.catalog_id else None
        if target_product and product.barcode and target_product.barcode != product.barcode:
            db.session.rollback()
            return jsonify(success=False, message='Destination catalog barcode differs. Reconcile product barcodes before transferring.'), 409
        if not target_product and product.barcode:
            target_product = Product.query.filter_by(branch_id=target_branch_id, barcode=product.barcode).first()
        sku_match = Product.query.filter_by(branch_id=target_branch_id, sku=product.sku).first() if product.sku else None
        if sku_match and (not target_product or sku_match.id != target_product.id):
            db.session.rollback()
            return jsonify(success=False, message='Destination SKU belongs to another catalog product. Reconcile SKU before transferring.'), 409
        if target_product and product.sku and target_product.sku and product.sku.lower() != target_product.sku.lower():
            db.session.rollback()
            return jsonify(success=False, message='Destination catalog SKU differs. Reconcile SKU before transferring.'), 409
        pn_match = Product.query.filter_by(branch_id=target_branch_id, product_number=product.product_number).first() if product.product_number else None
        if pn_match and (not target_product or pn_match.id != target_product.id):
            db.session.rollback()
            return jsonify(success=False, message='Destination product code belongs to another catalog product. Reconcile product code before transferring.'), 409
        if target_product and product.product_number and target_product.product_number and product.product_number.lower() != target_product.product_number.lower():
            db.session.rollback()
            return jsonify(success=False, message='Destination catalog product code differs. Reconcile product code before transferring.'), 409
        warehouse_query = WarehouseInventory.query.filter_by(product_id=product_id)
        if batch_number:
            warehouse_query = warehouse_query.filter_by(batch_number=batch_number)
        warehouse_query = warehouse_query.filter(WarehouseInventory.quantity > 0)
        available = warehouse_query.with_entities(func.sum(WarehouseInventory.quantity)).scalar() or 0
        if available < quantity:
            db.session.rollback()
            return jsonify(success=False, message=f'Insufficient warehouse stock. Available: {available}'), 400
        remaining = quantity
        processed = 0
        while remaining:
            items = warehouse_query.order_by(WarehouseInventory.received_date, WarehouseInventory.id).limit(100).all()
            for item in items:
                if not remaining:
                    break
                processed += 1
                if processed > ORDER_LINE_LIMIT:
                    db.session.rollback()
                    return jsonify(success=False, message='Transfer spans more than 500 batches. Transfer a smaller quantity.'), 400
                take = min(item.quantity, remaining)
                with db.accounting.stock_mutation():
                    changed = WarehouseInventory.query.filter(
                        WarehouseInventory.id == item.id, WarehouseInventory.quantity >= take
                    ).update({WarehouseInventory.quantity: WarehouseInventory.quantity - take}, synchronize_session=False)
                if changed != 1:
                    raise RuntimeError('Warehouse stock changed during transfer')
                remaining -= take
            # Bulk updates bypass identity synchronization; discard stale quantities
            # before the next bounded FIFO chunk.
            for item in items:
                db.session.expire(item)

        # Catalog identity, not display name, links barcode-less copies. A
        # physical barcode is an explicit identity in the destination branch.
        if not target_product:
            source_category = product.category_ref
            category_name = source_category.name if source_category else product.category
            category = None
            if category_name:
                category = Category.query.filter(Category.branch_id == target_branch_id,
                    func.lower(Category.name) == category_name.lower()).first()
                if not category:
                    category = Category(name=category_name, branch_id=target_branch_id,
                        description=source_category.description if source_category else None,
                        color=source_category.color if source_category else '#6c757d',
                        is_active=True, sort_order=source_category.sort_order if source_category else 0)
                    db.session.add(category)
                    db.session.flush()
            if not product.catalog_id:
                product.catalog_id = uuid.uuid4().hex
            target_product = Product(
                catalog_id=product.catalog_id, barcode=product.barcode, sku=product.sku,
                product_number=product.product_number,
                name=product.name, price=product.price, cost=product.cost, stock=0,
                category=category.name if category else None,
                category_id=category.id if category else None, unit_id=product.unit_id,
                tax_rate=product.tax_rate, photo_filename=product.photo_filename,
                reorder_point=product.reorder_point, reorder_quantity=product.reorder_quantity,
                reorder_enabled=product.reorder_enabled, branch_id=target_branch_id)
            db.session.add(target_product)
            db.session.flush()
        db.session.flush()
        Product.query.filter_by(id=target_product.id).update(
            {Product.stock: func.coalesce(Product.stock, 0) + quantity}, synchronize_session=False)
        db.session.refresh(target_product)
        transfer = WarehouseTransfer(product_id=product_id, quantity=quantity, from_warehouse=True,
            batch_number=batch_number, transfer_batch_id=transfer_batch_id,
            performed_by=session.get('user_id'), branch_id=target_branch_id,
            notes=notes or f'Transferred from warehouse to {target_branch.name}',
            idempotency_key=key, request_fingerprint=fingerprint,
            target_product_id=target_product.id, resulting_stock=target_product.stock)
        db.session.add(transfer)
        snapshot_warehouse_transfer(transfer)
        db.session.flush()
        if key:
            db.session.add(TransferRequest(key=key, fingerprint=fingerprint,
                target_product_id=target_product.id, resulting_stock=target_product.stock,
                transfer_id=transfer.id))
        db.accounting.post_transfer(transfer)
        db.session.commit()
        return jsonify(success=True, transfer_id=transfer.id, transfer_batch_id=transfer.transfer_batch_id,
            target_product_id=target_product.id,
            new_main_stock=target_product.stock,
            message=f'Transferred {quantity} units to {target_branch.name}')
    except AccountingError as error:
        db.session.rollback()
        return jsonify(success=False, message=error.message), error.status
    except (OperationalError, IntegrityError):
        db.session.rollback()
        return jsonify(success=False, message='Inventory changed or is busy. Retry with the same idempotency key.'), 409
    except Exception:
        db.session.rollback()
        app.logger.exception('Error transferring from warehouse')
        return jsonify(success=False, message='Failed to process transfer'), 500

@app.route('/api/warehouse/transfers', methods=['GET'])
@manager_required
def api_warehouse_transfers():
    """Bounded shared-warehouse history; filters apply before count/pagination."""
    try:
        page = int(request.args.get('page', 1))
        per_page = int(request.args.get('per_page', 50))
        if page < 1 or page > 1000000 or per_page < 1:
            raise ValueError()
        per_page = min(per_page, 100)
        branch = request.args.get('branch_id', '').strip()
        if branch and (not branch.isdigit() or not 1 <= int(branch) <= 2147483647):
            raise ValueError()
        dates = {}
        for key in ('date_from', 'date_to'):
            value = request.args.get(key, '').strip()
            if value:
                if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
                    raise ValueError()
                dates[key] = datetime.strptime(value, '%Y-%m-%d')
        if dates.get('date_from', datetime.min) > dates.get('date_to', datetime.max):
            raise ValueError()
        end = dates['date_to'] + timedelta(days=1) if 'date_to' in dates else None
    except (ValueError, OverflowError):
        return jsonify(error='Invalid pagination, branch or date filter'), 400
    query = WarehouseTransfer.query
    if branch:
        query = query.filter_by(branch_id=int(branch))
    if 'date_from' in dates:
        query = query.filter(WarehouseTransfer.created_at >= dates['date_from'])
    if end:
        query = query.filter(WarehouseTransfer.created_at < end)
    search = request.args.get('search', '').strip()
    if len(search) > 200:
        return jsonify(error='Search must be at most 200 characters'), 400
    if search:
        # Escape LIKE wildcards; snapshot JSON is also the durable search source.
        needle = '%' + search.replace('!', '!!').replace('%', '!%').replace('_', '!_') + '%'
        terms = [WarehouseTransfer.history_snapshot.ilike(needle, escape='!'),
                 WarehouseTransfer.notes.ilike(needle, escape='!'),
                 WarehouseTransfer.batch_number.ilike(needle, escape='!'),
                 WarehouseTransfer.transfer_batch_id.ilike(needle, escape='!')]
        reference = re.fullmatch(r'(?:WT-)?(\d+)', search, flags=re.I)
        if reference:
            reference_id = int(reference.group(1))
            if reference_id > 9223372036854775807:
                return jsonify(error='Transfer reference is out of range'), 400
            terms.append(WarehouseTransfer.id == reference_id)
        query = query.filter(db.or_(*terms))
    batch_key_expr = case(
        (and_(WarehouseTransfer.transfer_batch_id.isnot(None), WarehouseTransfer.transfer_batch_id != ''),
         WarehouseTransfer.transfer_batch_id),
        else_=db.literal('single:') + db.cast(WarehouseTransfer.id, db.String),
    )
    grouped = query.with_entities(
        batch_key_expr.label('batch_key'),
        func.max(WarehouseTransfer.created_at).label('latest_at'),
        func.max(WarehouseTransfer.id).label('latest_id'),
    ).group_by(batch_key_expr)
    total = db.session.query(func.count()).select_from(grouped.subquery()).scalar() or 0
    page_batches = (
        grouped.order_by(db.desc('latest_at'), db.desc('latest_id'))
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )
    real_batch_ids = [row.batch_key for row in page_batches if not row.batch_key.startswith('single:')]
    single_ids = [int(row.batch_key.split(':', 1)[1]) for row in page_batches if row.batch_key.startswith('single:')]
    grouped_rows = {}
    if real_batch_ids or single_ids:
        fetch_terms = []
        if real_batch_ids:
            fetch_terms.append(WarehouseTransfer.transfer_batch_id.in_(real_batch_ids))
        if single_ids:
            fetch_terms.append(WarehouseTransfer.id.in_(single_ids))
        for transfer in WarehouseTransfer.query.filter(or_(*fetch_terms)).order_by(WarehouseTransfer.id.asc()).all():
            key = transfer.transfer_batch_id if transfer.transfer_batch_id else f'single:{transfer.id}'
            grouped_rows.setdefault(key, []).append(transfer)
    items = [
        serialize_warehouse_transfer_batch(grouped_rows[row.batch_key])
        for row in page_batches
        if row.batch_key in grouped_rows
    ]
    response = jsonify(items=items,
        total=total, page=page, per_page=per_page, total_pages=(total + per_page - 1) // per_page)
    response.headers['Cache-Control'] = 'private, no-store, max-age=0'
    return response


@app.route('/warehouse/transfers/<int:transfer_id>/print', methods=['GET'])
@manager_required
def print_warehouse_transfer(transfer_id):
    transfer = db.session.get(WarehouseTransfer, transfer_id)
    if not transfer:
        response = make_response('Transfer not found', 404)
    else:
        if transfer.transfer_batch_id:
            batch_rows = (
                WarehouseTransfer.query.filter_by(transfer_batch_id=transfer.transfer_batch_id)
                .order_by(WarehouseTransfer.id.asc())
                .all()
            )
        else:
            batch_rows = [transfer]
        batch = serialize_warehouse_transfer_batch(batch_rows)
        branch = db.session.get(Branch, batch.get('target_branch_id')) if batch.get('target_branch_id') else None
        customization = get_receipt_customization_settings(branch)
        doc_header = {
            'brand_name': (customization.get('brand_name') or '').strip() or DEFAULT_RECEIPT_BRAND_NAME,
            'tagline': (customization.get('tagline') or '').strip(),
            'address_lines': [line.strip() for line in (customization.get('effective_address') or '').splitlines() if line.strip()],
            'phone': (customization.get('effective_phone') or '').strip(),
            'email': (customization.get('effective_email') or '').strip(),
            'website': (customization.get('website') or '').strip(),
            'tax_id': (customization.get('tax_id') or '').strip(),
            'logo_url': customization.get('logo_url') or None,
        }
        response = make_response(render_template('warehouse_transfer_print.html', batch=batch, transfer=batch, doc=doc_header))
    response.headers['Cache-Control'] = 'private, no-store, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    return response

@app.route('/api/customers/<int:customer_id>', methods=['GET', 'PUT', 'DELETE'])
@manager_required
def api_single_customer(customer_id):
    branch_id = get_current_branch_id()
    customer = Customer.query.filter_by(id=customer_id, branch_id=branch_id).first()
    if not customer:
        return jsonify({'success': False, 'message': 'Customer not found'}), 404
    
    if request.method == 'GET':
        return jsonify({
            'id': customer.id,
            'name': customer.name,
            'phone': customer.phone,
            'email': customer.email,
            'address': customer.address,
            'created_at': customer.created_at.isoformat()
        })
    
    elif request.method == 'PUT':
        data = request.get_json()
        if not data:
            return jsonify({'success': False, 'message': 'No data provided'}), 400
        
        customer.name = data.get('name', customer.name)
        customer.phone = data.get('phone', customer.phone)
        customer.email = data.get('email', customer.email)
        customer.address = data.get('address', customer.address)
        
        db.session.commit()
        return jsonify({'success': True, 'message': 'Customer updated'})
    
    elif request.method == 'DELETE':
        db.session.rollback()
        accounting = getattr(db, 'accounting', None)
        try:
            if accounting is not None:
                accounting.write_lock()
            else:
                db.session.execute(text('BEGIN IMMEDIATE'))
        except OperationalError:
            db.session.rollback()
            return jsonify(success=False, message='Customer changes are busy. Reload before retrying.'), 409
        customer = Customer.query.filter_by(id=customer_id, branch_id=branch_id).first()
        if not customer:
            db.session.rollback()
            return jsonify({'success': False, 'message': 'Customer not found'}), 404

        total_debt = sum(d.balance for d in customer.debts if d.balance > 0)
        if total_debt > 0:
            db.session.rollback()
            return jsonify({'success': False, 'message': 'Cannot delete customer with outstanding debts'}), 400
        if (Debt.query.filter_by(customer_id=customer_id).first()
                or DebtPayment.query.filter_by(customer_id=customer_id).first()):
            db.session.rollback()
            return jsonify({'success': False, 'message': 'Customer has debt or payment history and must be retained'}), 409

        # Receipts stay valid after the customer record goes: unlink the sales
        # instead of cascading a delete into financial history.
        Sale.query.filter_by(customer_id=customer_id).update(
            {'customer_id': None}, synchronize_session=False)
        db.session.delete(customer)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Customer deleted'})

# Debt API Endpoints
@app.route('/api/debts', methods=['GET', 'POST'])
@manager_required
def api_debts():
    branch_id = get_current_branch_id()
    
    if request.method == 'GET':
        query = Debt.query.join(Customer, Debt.customer_id == Customer.id).filter(Debt.branch_id == branch_id)
        search_query = (request.args.get('q') or '').strip()
        debt_type = (request.args.get('type') or '').strip().lower()
        status = (request.args.get('status') or '').strip().lower()
        aging = (request.args.get('aging') or '').strip().lower()
        customer_id = request.args.get('customer_id')
        start_date = request.args.get('start_date')
        end_date = request.args.get('end_date')
        min_amount = request.args.get('min_amount')
        max_amount = request.args.get('max_amount')

        if search_query:
            like_query = f"%{search_query}%"
            query = query.filter(
                (Customer.name.ilike(like_query)) |
                (Customer.phone.ilike(like_query)) |
                (Debt.notes.ilike(like_query))
            )

        # Status filters (all debts are now actual debts, no payment type)
        if status == 'open':
            query = query.filter(Debt.balance > 0)
        elif status == 'closed':
            query = query.filter(Debt.balance <= 0)
        elif status == 'pending':
            query = query.filter(Debt.balance == Debt.amount)
        elif status == 'partial':
            query = query.filter(Debt.balance > 0, Debt.balance < Debt.amount)
        elif status == 'overdue':
            query = query.filter(Debt.balance > 0, Debt.due_date != None, Debt.due_date < datetime.utcnow())

        if customer_id:
            query = query.filter(Debt.customer_id == customer_id)

        if start_date:
            try:
                start_dt = datetime.strptime(start_date, '%Y-%m-%d')
                query = query.filter(Debt.date >= start_dt)
            except ValueError:
                pass

        if end_date:
            try:
                end_dt = datetime.strptime(end_date, '%Y-%m-%d')
                query = query.filter(Debt.date <= end_dt)
            except ValueError:
                pass

        if min_amount:
            try:
                query = query.filter(Debt.amount >= float(min_amount))
            except ValueError:
                pass

        if max_amount:
            try:
                query = query.filter(Debt.amount <= float(max_amount))
            except ValueError:
                pass

        debts = query.order_by(Debt.date.desc(), Debt.id.desc()).all()
        
        # Filter by aging if specified
        if aging:
            filtered_debts = []
            for d in debts:
                days = calculate_debt_aging_days(d.date)
                aging_status = get_debt_aging_status(days)
                if aging_status == aging:
                    filtered_debts.append(d)
            debts = filtered_debts
        
        return jsonify([serialize_debt(d) for d in debts])
    
    elif request.method == 'POST':
        data = request.get_json() or {}
        if not data or not all(k in data for k in ['customer_id', 'amount']):
            return jsonify({'success': False, 'message': 'Missing required fields'}), 400

        customer = Customer.query.filter_by(id=data['customer_id'], branch_id=branch_id).first()
        if not customer:
            return jsonify({'success': False, 'message': 'Customer not found'}), 404

        debt_type = (data.get('type') or 'debt').strip().lower()
        if debt_type != 'debt':
            return jsonify({'success': False, 'message': 'Only debt records can be created from this endpoint'}), 400

        sale_id = data.get('sale_id')
        if sale_id:
            sale = Sale.query.filter_by(id=sale_id, branch_id=branch_id).first()
            if not sale:
                return jsonify({'success': False, 'message': 'Referenced sale not found'}), 404

        try:
            amount = to_decimal(data['amount'])
        except Exception:
            return jsonify({'success': False, 'message': 'Invalid amount value'}), 400

        if amount <= 0:
            return jsonify({'success': False, 'message': 'Amount must be greater than 0'}), 400

        # Parse due date if provided
        due_date = None
        if data.get('due_date'):
            try:
                due_date = datetime.fromisoformat(str(data['due_date']).replace('Z', '+00:00'))
            except ValueError:
                pass

        db.session.rollback()
        accounting = getattr(db, 'accounting', None)
        try:
            if accounting is not None:
                accounting.write_lock()
            else:
                db.session.execute(text('BEGIN IMMEDIATE'))
        except AccountingError as error:
            db.session.rollback()
            return jsonify(success=False, message=error.message), error.status
        except OperationalError:
            db.session.rollback()
            return jsonify(success=False, message='Debt changes are busy. Reload before retrying.'), 409
        customer = Customer.query.filter_by(id=data['customer_id'], branch_id=branch_id).first()
        if not customer:
            db.session.rollback()
            return jsonify({'success': False, 'message': 'Customer not found'}), 404
        if sale_id:
            sale = Sale.query.filter_by(id=sale_id, branch_id=branch_id).first()
            if not sale:
                db.session.rollback()
                return jsonify({'success': False, 'message': 'Referenced sale not found'}), 404

        try:
            if accounting is not None and accounting.config():
                raise AccountingError('Create receivables through a credit sale so the AR journal and customer balance post together', 409)
            debt = Debt(
                customer_id=customer.id,
                sale_id=sale_id,
                amount=round_money(amount),
                balance=round_money(amount),
                due_date=due_date,
                status='pending',
                notes=(data.get('notes') or '').strip() or None,
                created_by=session.get('user_id'),
                branch_id=branch_id
            )
            db.session.add(debt)
            db.session.commit()
            return jsonify({'success': True, 'message': 'Debt record added', 'debt': serialize_debt(debt)}), 201
        except AccountingError as error:
            db.session.rollback()
            return jsonify({'success': False, 'message': error.message}), error.status
        except Exception as e:
            db.session.rollback()
            app.logger.error(f"Error creating debt: {str(e)}")
            return jsonify({'success': False, 'message': 'Failed to create debt record'}), 500

@app.route('/api/debts/summary', methods=['GET'])
@manager_required
def api_debts_summary():
    """Get debt summary statistics"""
    branch_id = get_current_branch_id()
    # Get all outstanding debts (all debts are actual debts now, no type filter needed)
    outstanding_debts = Debt.query.filter(Debt.balance > 0, Debt.branch_id == branch_id).all()
    
    total_outstanding = sum(d.balance for d in outstanding_debts)
    total_debts = len(outstanding_debts)
    
    # Calculate aging breakdown
    aging_breakdown = {'current': 0, 'due_soon': 0, 'overdue': 0, 'critical': 0}
    aging_amounts = {'current': 0, 'due_soon': 0, 'overdue': 0, 'critical': 0}
    
    for d in outstanding_debts:
        days = calculate_debt_aging_days(d.date)
        aging_status = get_debt_aging_status(days)
        aging_breakdown[aging_status] += 1
        aging_amounts[aging_status] += d.balance
    
    # Get customers with outstanding debts
    customers_with_debt = set(d.customer_id for d in outstanding_debts)
    
    # Get this month's payments from DebtPayment table
    now = datetime.utcnow()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    monthly_payments = DebtPayment.query.filter(
        DebtPayment.payment_date >= month_start,
        DebtPayment.branch_id == branch_id
    ).all()
    total_payments_this_month = sum(p.amount for p in monthly_payments)
    
    # Get overdue count
    overdue_count = sum(1 for d in outstanding_debts if d.due_date and d.due_date < now)
    
    return jsonify({
        'total_outstanding': money_float(total_outstanding),
        'total_debts': total_debts,
        'customers_with_debt': len(customers_with_debt),
        'aging_breakdown': aging_breakdown,
        'aging_amounts': {k: money_float(v) for k, v in aging_amounts.items()},
        'total_payments_this_month': money_float(total_payments_this_month),
        'overdue_count': overdue_count
    })

@app.route('/api/debts/aging', methods=['GET'])
@manager_required
def api_debts_aging():
    """Get debt aging analysis"""
    branch_id = get_current_branch_id()
    outstanding_debts = Debt.query.filter(Debt.balance > 0, Debt.branch_id == branch_id).all()
    
    aging_data = {
        'current': [],
        'due_soon': [],
        'overdue': [],
        'critical': []
    }
    
    for d in outstanding_debts:
        days = calculate_debt_aging_days(d.date)
        aging_status = get_debt_aging_status(days)
        debt_data = serialize_debt(d)
        aging_data[aging_status].append(debt_data)
    
    return jsonify(aging_data)

@app.route('/api/debts/export', methods=['GET'])
@manager_required
def export_debts():
    """Export debts to Excel"""
    branch_id = get_current_branch_id()
    query = Debt.query.join(Customer, Debt.customer_id == Customer.id).filter(Debt.branch_id == branch_id)
    
    # Apply filters
    status = request.args.get('status')
    customer_id = request.args.get('customer_id')
    
    if status == 'open':
        query = query.filter(Debt.balance > 0)
    elif status == 'closed':
        query = query.filter(Debt.balance <= 0)
    if customer_id:
        query = query.filter(Debt.customer_id == customer_id)
    
    debts = query.order_by(Debt.date.desc()).all()
    
    data = []
    for d in debts:
        days_outstanding = calculate_debt_aging_days(d.date)
        data.append({
            'ID': d.id,
            'Customer': d.customer.name if d.customer else 'Unknown',
            'Phone': d.customer.phone if d.customer else '',
            'Amount': d.amount,
            'Balance': d.balance,
            'Days Outstanding': days_outstanding,
            'Due Date': d.due_date.strftime('%Y-%m-%d') if d.due_date else '',
            'Status': calculate_debt_status(d),
            'Date': d.date.strftime('%Y-%m-%d %H:%M'),
            'Notes': d.notes or ''
        })
    
    df = pd.DataFrame(data)
    output = io.BytesIO()
    zero_dec = is_zero_decimal_currency()
    with pd.ExcelWriter(output, engine='xlsxwriter') as writer:
        df.to_excel(writer, sheet_name='Debts', index=False)
        if not df.empty:
            workbook = writer.book
            worksheet = writer.sheets['Debts']
            int_fmt = workbook.add_format({'num_format': '#,##0'})
            dec_fmt = workbook.add_format({'num_format': '#,##0.00'})
            for col_name in ('Amount', 'Balance'):
                if col_name in df.columns:
                    col_idx = df.columns.get_loc(col_name)
                    for row_idx, val in enumerate(df[col_name], start=1):
                        num = float(val or 0)
                        rounded = round(num, 2)
                        fmt = int_fmt if (zero_dec and rounded == int(rounded)) else dec_fmt
                        worksheet.write_number(row_idx, col_idx, num, fmt)
    output.seek(0)
    
    response = make_response(output.getvalue())
    response.headers['Content-Type'] = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    response.headers['Content-Disposition'] = 'attachment; filename=debts_report.xlsx'
    return response

@app.route('/api/debts/bulk', methods=['POST'])
@manager_required
def bulk_debt_operations():
    """Perform bulk operations on debts"""
    data = request.get_json()
    if not data:
        return jsonify({'success': False, 'message': 'No data provided'}), 400
    
    action = data.get('action')
    debt_ids = data.get('debt_ids', [])
    
    if not action or not debt_ids:
        return jsonify({'success': False, 'message': 'Action and debt IDs are required'}), 400
    
    debts = Debt.query.filter(
        Debt.id.in_(debt_ids), Debt.branch_id == get_current_branch_id()
    ).all()
    if not debts:
        return jsonify({'success': False, 'message': 'No debts found'}), 404
    
    try:
        if action == 'mark_contacted':
            for d in debts:
                d.last_contacted_at = datetime.utcnow()
                if data.get('notes'):
                    existing_notes = d.communication_notes or ''
                    d.communication_notes = existing_notes + '\n' + data.get('notes') if existing_notes else data.get('notes')
            db.session.commit()
            return jsonify({'success': True, 'message': f'{len(debts)} debts marked as contacted'})
        
        elif action == 'update_due_date':
            due_date = data.get('due_date')
            if not due_date:
                return jsonify({'success': False, 'message': 'Due date is required'}), 400
            try:
                new_due_date = datetime.fromisoformat(str(due_date).replace('Z', '+00:00'))
            except ValueError:
                return jsonify({'success': False, 'message': 'Invalid date format'}), 400
            
            for d in debts:
                d.due_date = new_due_date
            db.session.commit()
            return jsonify({'success': True, 'message': f'{len(debts)} debts updated'})
        
        elif action == 'delete':
            deleted = 0
            for d in debts:
                # Skip debts with payments (balance less than original amount)
                if d.amount > d.balance:
                    continue  # Skip debts with payment history
                db.session.delete(d)
                deleted += 1
            db.session.commit()
            return jsonify({'success': True, 'message': f'{deleted} debts deleted'})
        
        else:
            return jsonify({'success': False, 'message': 'Unknown action'}), 400
    
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error in bulk operation: {str(e)}")
        return jsonify({'success': False, 'message': 'Failed to perform operation'}), 500

@app.route('/api/debts/<int:debt_id>', methods=['GET', 'PUT', 'DELETE'])
@manager_required
def api_single_debt(debt_id):
    debt = Debt.query.filter_by(id=debt_id, branch_id=get_current_branch_id()).first()
    if not debt:
        return jsonify({'success': False, 'message': 'Debt record not found'}), 404
    
    if request.method == 'GET':
        return jsonify(serialize_debt(debt))
    
    elif request.method == 'PUT':
        data = request.get_json()
        if not data:
            return jsonify({'success': False, 'message': 'No data provided'}), 400
        
        debt.notes = data.get('notes', debt.notes)
        
        if data.get('due_date'):
            try:
                debt.due_date = datetime.fromisoformat(str(data['due_date']).replace('Z', '+00:00'))
            except ValueError:
                pass
        
        if data.get('communication_notes'):
            existing = debt.communication_notes or ''
            timestamp = datetime.utcnow().strftime('%Y-%m-%d %H:%M')
            debt.communication_notes = f"{existing}\n[{timestamp}] {data['communication_notes']}".strip()
            debt.last_contacted_at = datetime.utcnow()
        
        debt.status = calculate_debt_status(debt)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Debt record updated', 'debt': serialize_debt(debt)})
    
    elif request.method == 'DELETE':
        if debt.amount > debt.balance:
            return jsonify({'success': False, 'message': 'Cannot delete debt record with existing payments'}), 400

        db.session.delete(debt)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Debt record deleted'})

@app.route('/api/customers/<int:customer_id>/debts', methods=['GET'])
@manager_required
def api_customer_debts(customer_id):
    branch_id = get_current_branch_id()
    customer = Customer.query.filter_by(id=customer_id, branch_id=branch_id).first()
    if not customer:
        return jsonify({'success': False, 'message': 'Customer not found'}), 404
    
    debts = Debt.query.filter_by(customer_id=customer_id, branch_id=branch_id).order_by(Debt.date.desc(), Debt.id.desc()).all()
    
    # Calculate customer summary - total outstanding debt balance
    total_debt = sum(d.balance for d in debts if d.balance > 0)
    
    # Calculate total paid from DebtPayment records
    total_paid = sum(p.amount for p in DebtPayment.query.filter_by(customer_id=customer_id, branch_id=branch_id).all())
    
    return jsonify({
        'customer': {
            'id': customer.id,
            'name': customer.name,
            'phone': customer.phone,
            'email': customer.email,
            'address': customer.address
        },
        'summary': {
            'total_outstanding': money_float(total_debt),
            'total_paid': money_float(total_paid)
        },
        'debts': [serialize_debt(d) for d in debts]
    })

@app.route('/api/customers/<int:customer_id>/history', methods=['GET'])
@manager_required
def api_customer_purchase_history(customer_id):
    """What one customer bought from this branch, newest first.

    A sale belongs to the customer when the cashier selected them at checkout
    (Sale.customer_id). Sales recorded before that link existed still count when
    they were charged to the customer's account or delivered to their address.
    """
    branch_id = get_current_branch_id()
    customer = Customer.query.filter_by(id=customer_id, branch_id=branch_id).first()
    if not customer:
        return jsonify({'success': False, 'message': 'Customer not found'}), 404

    purchase_limit = bounded_integer('limit', 25, 100)

    # Legacy links are only a fallback for sales without an explicit customer.
    # Both the link and sale must belong to this branch, even for old data.
    legacy_debts = select(Debt.sale_id).where(
        Debt.customer_id == customer_id, Debt.branch_id == branch_id)
    legacy_deliveries = select(Delivery.sale_id).where(
        Delivery.customer_id == customer_id, Delivery.branch_id == branch_id)
    matching = and_(Sale.branch_id == branch_id, or_(
        Sale.customer_id == customer_id,
        and_(Sale.customer_id.is_(None), or_(
            Sale.id.in_(legacy_debts), Sale.id.in_(legacy_deliveries)))))
    visits, total_spent, first_purchase, last_purchase = db.session.query(
        func.count(Sale.id), func.coalesce(func.sum(Sale.total), 0),
        func.min(Sale.date), func.max(Sale.date)).filter(matching).one()
    sales = (Sale.query.options(joinedload(Sale.user)).filter(matching)
             .order_by(Sale.date.desc(), Sale.id.desc())
             .limit(purchase_limit).all())

    # Aggregate across the entire history in SQL, but only load item details for
    # the visible page. This avoids unbounded Python lists and IN parameters.
    product_name = func.coalesce(Product.name, 'Deleted product')
    quantity = func.coalesce(SaleItem.quantity, 0)
    line_value = func.coalesce(SaleItem.price, 0) * quantity
    product_totals = (db.session.query(
        product_name.label('name'), func.sum(quantity).label('quantity'),
        func.sum(line_value).label('spent'))
        .join(Sale, Sale.id == SaleItem.sale_id)
        .outerjoin(Product, Product.id == SaleItem.product_id)
        .filter(matching).group_by(product_name)
        .order_by(func.sum(quantity).desc(), func.sum(line_value).desc(), product_name)
        .limit(5).all())
    total_items = (db.session.query(func.coalesce(func.sum(quantity), 0))
                   .select_from(SaleItem).join(Sale, Sale.id == SaleItem.sale_id)
                   .filter(matching).scalar())
    outstanding_debt = (db.session.query(func.coalesce(func.sum(Debt.balance), 0))
                        .filter(Debt.customer_id == customer_id,
                                Debt.branch_id == branch_id, Debt.balance > 0).scalar())
    page_ids = [sale.id for sale in sales]
    item_rows = []
    if page_ids:
        item_rows = (db.session.query(
            SaleItem.sale_id, SaleItem.quantity, SaleItem.price, Product.name, Unit.symbol)
            .outerjoin(Product, Product.id == SaleItem.product_id)
            .outerjoin(Unit, Unit.id == Product.unit_id)
            .filter(SaleItem.sale_id.in_(page_ids)).order_by(SaleItem.id).all())
    items_by_sale = {}
    for row in item_rows:
        quantity_value = int(row.quantity or 0)
        unit_price = float(row.price or 0)
        items_by_sale.setdefault(row.sale_id, []).append({
            'name': row.name or 'Deleted product',
            'quantity': quantity_value,
            'unit_price': money_float(unit_price),
            'line_total': money_float(unit_price * quantity_value),
            'unit_symbol': row.symbol,
        })
    purchases = [{
        'id': sale.id,
        'transaction_id': sale.transaction_id,
        'date': sale.date.isoformat() if sale.date else None,
        'total': money_float(sale.total),
        'tax': money_float(sale.tax),
        'payment_method': sale.payment_method,
        'cashier': sale.user.username if sale.user else None,
        'items': items_by_sale.get(sale.id, []),
    } for sale in sales]

    return jsonify({
        'success': True,
        'customer': {
            'id': customer.id,
            'name': customer.name,
            'phone': customer.phone,
            'email': customer.email,
            'address': customer.address,
        },
        'summary': {
            'visits': visits,
            'total_spent': money_float(total_spent),
            'average_sale': money_float(total_spent / visits) if visits else 0.0,
            'total_items': total_items,
            'first_purchase': first_purchase.isoformat() if first_purchase else None,
            'last_purchase': last_purchase.isoformat() if last_purchase else None,
            'outstanding_debt': money_float(outstanding_debt),
        },
        'top_products': [
            {'name': row.name, 'quantity': row.quantity, 'spent': money_float(row.spent)}
            for row in product_totals
        ],
        'purchases': purchases,
        'has_more': visits > purchase_limit,
        'limit': purchase_limit,
    })


@app.route('/api/debts/<int:debt_id>/payment', methods=['POST'])
@manager_required
def make_debt_payment(debt_id):
    from debt_payments import record_debt_payment
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or 'amount' not in data:
        return jsonify({'success': False, 'message': 'Payment amount is required'}), 400
    try:
        payload, status = record_debt_payment(
            db, AI_MODELS, debt_id, data['amount'], notes=data.get('notes'),
            idempotency_key=data.get('idempotency_key'), actor_id=session.get('user_id'),
            branch_id=get_current_branch_id())
        return jsonify(payload), status
    except Exception as error:
        db.session.rollback()
        app.logger.error(f"Error recording debt payment: {str(error)}")
        return jsonify({'success': False, 'message': 'Failed to record payment'}), 500

@app.route('/api/debts/<int:debt_id>/print', methods=['GET'])
@manager_required
def print_debt_receipt(debt_id):
    """Generate PDF receipt for debt payment"""
    debt = Debt.query.filter_by(id=debt_id, branch_id=get_current_branch_id()).first()
    if not debt:
        return jsonify({'success': False, 'message': 'Debt record not found'}), 404
    
    buffer = io.BytesIO()
    page_width = 80 * mm
    left_margin = 4 * mm
    right_margin = 4 * mm
    content_width = page_width - left_margin - right_margin
    
    doc = SimpleDocTemplate(buffer, pagesize=(page_width, 150*mm), 
                           rightMargin=right_margin, leftMargin=left_margin,
                           topMargin=4*mm, bottomMargin=4*mm)
    styles = getSampleStyleSheet()
    elements = []
    
    elements.append(Paragraph("PARROT POS", styles['Heading4']))
    elements.append(Paragraph("DEBT RECEIPT", styles['Normal']))
    elements.append(Spacer(1, 6))
    
    info = [
        ["Date:", debt.date.strftime("%Y-%m-%d %H:%M")],
        ["Customer:", debt.customer.name if debt.customer else "N/A"],
        ["Amount:", format_currency(debt.amount)],
        ["Balance:", format_currency(debt.balance)],
        ["Status:", calculate_debt_status(debt).upper()],
    ]
    if debt.notes:
        info.append(["Notes:", debt.notes[:50]])
    
    t = Table(info, colWidths=[content_width * 0.35, content_width * 0.65])
    t.setStyle(TableStyle([
        ('FONT', (0, 0), (-1, -1), 'Helvetica'),
        ('FONTSIZE', (0, 0), (-1, -1), 8),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
    ]))
    elements.append(t)
    elements.append(Spacer(1, 8))
    elements.append(Paragraph("Thank you!", styles['Normal']))
    
    doc.build(elements)
    buffer.seek(0)
    
    response = make_response(buffer.getvalue())
    response.headers['Content-Type'] = 'application/pdf'
    response.headers['Content-Disposition'] = f'inline; filename=debt_receipt_{debt_id}.pdf'
    return response

# ============================================
# AI Agent API Endpoints
# ============================================

# Model registry for the AI tool container. This is an explicit allowlist of the
# domain models tools may reach, and it is kept to business data only. AppSetting
# is intentionally omitted: it stores credentials (the account-creation barrier
# hash, the AI API key, ...) that no agent tool should ever read or rewrite, so
# the Loli agent has no path to the barrier even if a future tool is added.
AI_MODELS = {
    'User': User,
    'Branch': Branch,
    'Category': Category,
    'Product': Product,
    'Supplier': Supplier,
    'PurchaseOrder': PurchaseOrder,
    'PurchaseOrderItem': PurchaseOrderItem,
    'GoodsReceipt': GoodsReceipt,
    'ReceiptRequest': ReceiptRequest,
    'PurchaseInvoice': PurchaseInvoice,
    'SupplierCommunication': SupplierCommunication,
    'SupplierPriceAgreement': SupplierPriceAgreement,
    'WarehouseInventory': WarehouseInventory,
    'WarehouseTransfer': WarehouseTransfer,
    'TransferRequest': TransferRequest,
    'Sale': Sale,
    'SaleItem': SaleItem,
    'Promotion': Promotion,
    'Coupon': Coupon,
    'Unit': Unit,
    'StockMovement': StockMovement,
    'Customer': Customer,
    'Debt': Debt,
    'DebtPayment': DebtPayment,
    'Delivery': Delivery,
    'delivery_operations': delivery_operations,
    'ReturnExchange': ReturnExchange,
    'ReturnExchangeItem': ReturnExchangeItem,
    'ScheduledReport': report_scheduler.models['ScheduledReport'],
    'ScheduledReportRun': report_scheduler.models['ScheduledReportRun'],
    # Service objects and newer feature models for read-only AI tools.
    'report_scheduler': report_scheduler,
    'CashierShift': CashierShift,
    'shift_operations': shift_operations,
    'accounting': accounting,
    'inventory_reminders': inventory_reminders,
    'CatalogCommit': CatalogCommit,
    'get_branch_receipt_profile': get_branch_receipt_profile,
    'get_label_profiles_snapshot': get_label_profiles_snapshot,
    'get_rounding_settings': get_rounding_settings,
    'get_currency_code': get_currency_code,
    'get_currency_suffix': get_currency_suffix,
}


def get_ai_orchestrator():
    """Get the current user's isolated AI conversation."""
    orchestrator = get_orchestrator(
        db, AI_MODELS, get_setting, app,
        conversation_id=session.get('user_id')
    )
    orchestrator.set_request_context({
        'branch_id': get_current_branch_id(),
        'user_id': session.get('user_id'),
        'role': session.get('role')
    })
    # SQLite-backed memory is always available; Mem0 upgrades it to semantic
    # retrieval when a local embedding backend is configured.
    orchestrator.memory_service = get_persistent_memory_service()
    return orchestrator


MEMORY_SCOPES = {'private', 'branch_shared'}


def get_persistent_memory_service():
    """Load the optional local-memory integration without making app startup depend on it."""
    try:
        from ai_memory_service import get_memory_service
        service = get_memory_service(
            db=db, registry_model=MemoryRegistry, audit_model=MemoryAudit
        )
        if service is None:
            return None
        return service
    except (ImportError, ModuleNotFoundError) as exc:
        app.logger.info('Persistent memory is unavailable: %s', exc)
    except Exception as exc:
        app.logger.warning('Persistent memory failed to initialize: %s', exc)
    return None


def memory_scope_from_request(data=None):
    value = ((data or {}).get('scope') or request.args.get('scope') or 'private').strip().lower()
    return value if value in MEMORY_SCOPES else None


def may_manage_memory_scope(scope):
    return scope != 'branch_shared' or session.get('role') in ('manager', 'boss')


def record_memory_audit(action, memory_id=None, scope=None, details=None):
    """Audit metadata only; submitted and recalled memory text must not enter this log."""
    db.session.add(MemoryAudit(
        actor_user_id=session.get('user_id'),
        branch_id=get_current_branch_id(),
        memory_id=str(memory_id)[:191] if memory_id else None,
        action=action[:30],
        scope=scope,
        details=(details or '')[:500] or None,
    ))


def visible_memory_registry_query(scope=None, include_archived=False):
    branch_id = get_current_branch_id()
    user_id = session.get('user_id')
    query = MemoryRegistry.query.filter_by(branch_id=branch_id)
    if not include_archived:
        query = query.filter(or_(MemoryRegistry.status == 'active', MemoryRegistry.status.is_(None)))
    if scope == 'private':
        return query.filter_by(user_id=user_id, scope='private')
    if scope == 'branch_shared':
        return query.filter_by(scope='branch_shared')
    return query.filter(or_(MemoryRegistry.user_id == user_id, MemoryRegistry.scope == 'branch_shared'))


def capture_low_risk_memory(command):
    """Allow Loli to learn only explicit, preference-like statements after a successful turn."""
    service = get_persistent_memory_service()
    if not service or not getattr(service, 'should_auto_save', lambda _: False)(command):
        return
    try:
        result = service.remember(
            content=command, user_id=session['user_id'], branch_id=get_current_branch_id(),
            scope='private', source='automatic', explicit=False, allow_auto=True,
            db=db, registry_model=MemoryRegistry, audit_model=MemoryAudit,
        )
        if isinstance(result, dict) and result.get('saved'):
            db.session.commit()
    except Exception as exc:
        db.session.rollback()
        app.logger.info('Optional low-risk AI memory was not saved: %s', exc)


@app.route('/api/agent/memories', methods=['GET', 'POST'])
@agent_required
def api_agent_memories():
    """List or explicitly save memory, bounded to the active user and branch."""
    # Authorization must precede optional-backend availability so a disabled
    # feature cannot reveal whether a caller was permitted to share memory.
    if request.method == 'POST':
        requested_scope = memory_scope_from_request(request.get_json(silent=True) or {})
        if requested_scope == 'branch_shared' and not may_manage_memory_scope(requested_scope):
            return jsonify({'success': False, 'error': 'Manager access required for branch-shared memory'}), 403
    service = get_persistent_memory_service()
    if not service:
        return jsonify({'success': False, 'error': 'Memory service is unavailable'}), 503

    if request.method == 'GET':
        scope = memory_scope_from_request()
        if not scope and request.args.get('scope'):
            return jsonify({'success': False, 'error': 'Invalid memory scope'}), 400
        limit = min(max(request.args.get('limit', 50, type=int) or 50, 1), 100)
        include_archived = str(request.args.get('include_archived', '')).strip().lower() in ('1', 'true', 'yes')
        memories = [entry.to_dict() for entry in visible_memory_registry_query(scope, include_archived=include_archived)
                    .order_by(MemoryRegistry.updated_at.desc()).limit(limit).all()]
        return jsonify({'success': True, 'memories': memories})

    data = request.get_json(silent=True) or {}
    content = data.get('content')
    scope = memory_scope_from_request(data)
    always = bool(data.get('always', data.get('pinned', False)))
    if not scope:
        return jsonify({'success': False, 'error': 'Invalid memory scope'}), 400
    if not isinstance(content, str) or not content.strip():
        return jsonify({'success': False, 'error': 'Memory content is required'}), 400
    if len(content) > 4000:
        return jsonify({'success': False, 'error': 'Memory content is too long'}), 400
    if not may_manage_memory_scope(scope):
        return jsonify({'success': False, 'error': 'Manager access required for branch-shared memory'}), 403

    try:
        result = service.remember(
            content=content.strip(), user_id=session['user_id'], branch_id=get_current_branch_id(),
            scope=scope, source='manual', pinned=always, db=db,
            registry_model=MemoryRegistry, audit_model=MemoryAudit,
        )
        if result is False or result is None:
            return jsonify({'success': False, 'error': 'Memory service did not save the memory'}), 503
        memory_id = str((result.get('id') or result.get('memory_id')) if isinstance(result, dict) else result)
        if not memory_id or memory_id == 'None':
            return jsonify({'success': False, 'error': 'Memory service returned no memory identifier'}), 502
        entry = MemoryRegistry.query.filter_by(memory_id=memory_id).first()
        if not entry:
            # Do not duplicate raw user input in the SQL registry.  A service
            # may return a separately sanitized label after its validation.
            safe_summary = (result.get('summary') if isinstance(result, dict) else None) or 'Manual memory'
            entry = MemoryRegistry(memory_id=memory_id, user_id=session['user_id'],
                                   branch_id=get_current_branch_id(), scope=scope,
                                   summary=str(safe_summary)[:500], source='manual',
                                   pinned=always)
            db.session.add(entry)
        record_memory_audit('created', memory_id, scope)
        db.session.commit()
        return jsonify({'success': True, 'memory': entry.to_dict()}), 201
    except ValueError as exc:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(exc)}), 400
    except Exception as exc:
        db.session.rollback()
        app.logger.warning('Memory save failed: %s', exc)
        return jsonify({'success': False, 'error': 'Unable to save memory'}), 503


@app.route('/api/agent/memories/<string:memory_id>', methods=['DELETE'])
@agent_required
def api_delete_agent_memory(memory_id):
    entry = visible_memory_registry_query().filter_by(memory_id=memory_id).first()
    if not entry:
        return jsonify({'success': False, 'error': 'Memory not found'}), 404
    if entry.scope == 'branch_shared' and not may_manage_memory_scope(entry.scope):
        return jsonify({'success': False, 'error': 'Manager access required for branch-shared memory'}), 403
    service = get_persistent_memory_service()
    if not service:
        return jsonify({'success': False, 'error': 'Memory service is unavailable'}), 503
    try:
        result = service.forget(memory_id=entry.memory_id, user_id=session['user_id'],
                                branch_id=entry.branch_id, scope=entry.scope, db=db,
                                registry_model=MemoryRegistry, audit_model=MemoryAudit)
        if result is False or (isinstance(result, dict) and not result.get('deleted', False)):
            return jsonify({'success': False, 'error': 'Memory service did not remove the memory'}), 503
        db.session.delete(entry)
        record_memory_audit('deleted', memory_id, entry.scope)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Memory deleted'})
    except Exception as exc:
        db.session.rollback()
        app.logger.warning('Memory deletion failed: %s', exc)
        return jsonify({'success': False, 'error': 'Unable to delete memory'}), 503


@app.route('/api/agent/memories/<string:memory_id>', methods=['PATCH'])
@agent_required
def api_update_agent_memory(memory_id):
    """Toggle always-on (pinned) or active/archived status for a visible memory."""
    entry = visible_memory_registry_query(include_archived=True).filter_by(memory_id=memory_id).first()
    if not entry:
        return jsonify({'success': False, 'error': 'Memory not found'}), 404
    if entry.scope == 'branch_shared' and not may_manage_memory_scope(entry.scope):
        return jsonify({'success': False, 'error': 'Manager access required for branch-shared memory'}), 403
    service = get_persistent_memory_service()
    if not service:
        return jsonify({'success': False, 'error': 'Memory service is unavailable'}), 503
    data = request.get_json(silent=True) or {}
    pinned = data.get('pinned', data.get('always'))
    status = data.get('status')
    if pinned is None and status is None:
        return jsonify({'success': False, 'error': 'pinned or status is required'}), 400
    try:
        outcome = service.set_memory_state(
            entry.memory_id,
            user_id=session['user_id'],
            branch_id=entry.branch_id,
            pinned=bool(pinned) if pinned is not None else None,
            status=str(status).strip().lower() if status is not None else None,
            allow_shared=may_manage_memory_scope('branch_shared'),
            db=db, registry_model=MemoryRegistry, audit_model=MemoryAudit,
        )
        if not isinstance(outcome, dict) or not outcome.get('updated'):
            reason = (outcome or {}).get('reason') or 'Unable to update memory'
            code = 400 if 'limit' in reason else 404 if 'not found' in reason else 403 if 'manager' in reason else 503
            return jsonify({'success': False, 'error': reason}), code
        record_memory_audit(
            'updated',
            entry.memory_id,
            entry.scope,
            json.dumps({'pinned': bool(entry.pinned), 'status': entry.status}),
        )
        db.session.commit()
        return jsonify({'success': True, 'memory': entry.to_dict()})
    except ValueError as exc:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(exc)}), 400
    except Exception as exc:
        db.session.rollback()
        app.logger.warning('Memory update failed: %s', exc)
        return jsonify({'success': False, 'error': 'Unable to update memory'}), 503


@app.route('/api/agent/memories/consolidate', methods=['POST'])
@agent_required
def api_consolidate_agent_memories():
    """Run Loli's self-improvement maintenance pass: merge duplicates, prune failing lessons, promote proven ones."""
    service = get_persistent_memory_service()
    if not service:
        return jsonify({'success': False, 'error': 'Memory service is unavailable'}), 503
    try:
        summary = service.consolidate_memories(
            user_id=session['user_id'],
            branch_id=get_current_branch_id(),
            db=db, registry_model=MemoryRegistry, audit_model=MemoryAudit,
        )
        record_memory_audit('consolidated', None, 'private', json.dumps(summary))
        db.session.commit()
        return jsonify({'success': True, 'summary': summary})
    except Exception as exc:
        db.session.rollback()
        app.logger.warning('Memory consolidation failed: %s', exc)
        return jsonify({'success': False, 'error': 'Unable to consolidate memories'}), 503


@app.route('/api/agent/feedback', methods=['GET', 'POST'])
@agent_required
def api_agent_feedback():
    """Collect per-chat thumbs up/down feedback and feed it into Loli's self-improving memory."""
    branch_id = get_current_branch_id()
    user_id = session['user_id']

    if request.method == 'GET':
        limit = min(max(request.args.get('limit', 25, type=int) or 25, 1), 100)
        base_q = ChatFeedback.query.filter_by(user_id=user_id, branch_id=branch_id)
        total = base_q.count()
        thumbs_up = base_q.filter_by(rating=1).count()
        thumbs_down = base_q.filter_by(rating=-1).count()
        recent_rows = base_q.order_by(ChatFeedback.updated_at.desc()).limit(limit).all()

        mem_base = visible_memory_registry_query(include_archived=True)
        all_mems = mem_base.all()
        active_mems = [m for m in all_mems if (m.status or 'active') != 'archived']
        archived_mems = [m for m in all_mems if (m.status or 'active') == 'archived']
        lessons_count = sum(1 for m in active_mems if (m.memory_type or '') == 'lesson' or m.source == 'feedback_lesson')
        satisfaction_rate = round((thumbs_up / total) * 100, 1) if total > 0 else None

        return jsonify({
            'success': True,
            'stats': {
                'total': total,
                'thumbs_up': thumbs_up,
                'thumbs_down': thumbs_down,
                'satisfaction_rate': satisfaction_rate,
                'lessons_count': lessons_count,
                'active_memories': len(active_mems),
                'archived_memories': len(archived_mems),
            },
            'feedback': [row.to_dict() for row in recent_rows],
        })

    data = request.get_json(silent=True) or {}
    message_key = str(data.get('message_key') or '').strip()[:120]
    if not message_key:
        return jsonify({'success': False, 'error': 'message_key is required'}), 400
    try:
        rating = int(data.get('rating'))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'rating must be 1 or -1'}), 400
    if rating not in (1, -1):
        return jsonify({'success': False, 'error': 'rating must be 1 or -1'}), 400

    reason = str(data.get('reason') or '').strip().lower()[:60] or None
    comment = str(data.get('comment') or '').strip()[:500] or None
    user_prompt = str(data.get('user_prompt') or '').strip()[:500] or None
    assistant_reply = str(data.get('assistant_reply') or '').strip()[:1000] or None
    mode = str(data.get('mode') or 'agent').strip().lower()[:20]
    recalled_ids = data.get('recalled_memory_ids')
    if not isinstance(recalled_ids, list):
        recalled_ids = []
    recalled_ids = [str(item)[:191] for item in recalled_ids[:20] if item]
    tools_used = data.get('tools_used')
    if not isinstance(tools_used, list):
        tools_used = []
    tools_used = [str(item)[:80] for item in tools_used[:20] if item]

    service = get_persistent_memory_service()
    if service and comment and getattr(service, 'is_sensitive', lambda _: False)(comment):
        return jsonify({'success': False, 'error': 'Sensitive data must not be submitted in feedback notes'}), 400

    try:
        existing = ChatFeedback.query.filter_by(
            user_id=user_id, branch_id=branch_id, message_key=message_key
        ).first()
        previous_rating = int(existing.rating) if existing is not None else None

        if existing is None:
            record = ChatFeedback(
                message_key=message_key,
                user_id=user_id,
                branch_id=branch_id,
                rating=rating,
                reason=reason,
                comment=comment,
                user_prompt=user_prompt,
                assistant_reply=assistant_reply,
                mode=mode,
                recalled_memory_ids=json.dumps(recalled_ids) if recalled_ids else None,
                tools_used=json.dumps(tools_used) if tools_used else None,
            )
            db.session.add(record)
        else:
            record = existing
            record.rating = rating
            if reason is not None:
                record.reason = reason
            if comment is not None:
                record.comment = comment
            if user_prompt and not record.user_prompt:
                record.user_prompt = user_prompt
            if assistant_reply and not record.assistant_reply:
                record.assistant_reply = assistant_reply
            if recalled_ids:
                record.recalled_memory_ids = json.dumps(recalled_ids)
            if tools_used:
                record.tools_used = json.dumps(tools_used)
            record.updated_at = datetime.utcnow()

        learning = {
            'reinforced_ids': [],
            'penalized_ids': [],
            'archived_ids': [],
            'learned_memory': None,
            'summary_message': 'Thanks for the feedback!' if rating == 1 else 'Feedback recorded.',
        }
        if service is not None:
            reflector = None
            if rating == -1 and bool(data.get('use_llm_reflection', False)):
                try:
                    orchestrator = get_ai_orchestrator()
                    reflector = getattr(orchestrator, 'reflect_on_feedback', None)
                except Exception:
                    reflector = None
            learning = service.process_feedback(
                user_id=user_id,
                branch_id=branch_id,
                rating=rating,
                reason=record.reason,
                comment=record.comment,
                user_prompt=record.user_prompt,
                assistant_reply=record.assistant_reply,
                recalled_memory_ids=recalled_ids or (json.loads(record.recalled_memory_ids) if record.recalled_memory_ids else []),
                tools_used=tools_used or (json.loads(record.tools_used) if record.tools_used else []),
                previous_rating=previous_rating,
                reflector=reflector,
                db=db, registry_model=MemoryRegistry, audit_model=MemoryAudit,
            )
            if isinstance(learning.get('learned_memory'), dict) and learning['learned_memory'].get('id'):
                record.learned_memory_id = str(learning['learned_memory']['id'])[:191]

        record_memory_audit(
            'feedback_up' if rating == 1 else 'feedback_down',
            record.learned_memory_id,
            'private',
            json.dumps({
                'rating': rating,
                'reason': record.reason,
                'reinforced': len(learning.get('reinforced_ids') or []),
                'penalized': len(learning.get('penalized_ids') or []),
                'archived': len(learning.get('archived_ids') or []),
            }),
        )
        db.session.commit()
        return jsonify({
            'success': True,
            'feedback': record.to_dict(),
            'learning': learning,
        }), 200 if existing is not None else 201
    except ValueError as exc:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(exc)}), 400
    except Exception as exc:
        db.session.rollback()
        app.logger.warning('Chat feedback save failed: %s', exc)
        return jsonify({'success': False, 'error': 'Unable to save feedback'}), 503


@app.route('/api/agent/feedback/<int:feedback_id>', methods=['DELETE'])
@agent_required
def api_delete_agent_feedback(feedback_id):
    """Delete one feedback entry owned by the current user in the active branch."""
    record = ChatFeedback.query.filter_by(
        id=feedback_id, user_id=session['user_id'], branch_id=get_current_branch_id()
    ).first()
    if not record:
        return jsonify({'success': False, 'error': 'Feedback not found'}), 404
    try:
        db.session.delete(record)
        record_memory_audit('feedback_deleted', record.learned_memory_id, 'private', str(feedback_id))
        db.session.commit()
        return jsonify({'success': True, 'message': 'Feedback removed'})
    except Exception as exc:
        db.session.rollback()
        app.logger.warning('Chat feedback delete failed: %s', exc)
        return jsonify({'success': False, 'error': 'Unable to delete feedback'}), 503


@app.route('/api/agent/memories/forget', methods=['POST'])
@agent_required
def api_forget_agent_memory():
    """Compatibility endpoint for a UI forget action; delegates to the same guarded delete path."""
    memory_id = (request.get_json(silent=True) or {}).get('memory_id')
    if not isinstance(memory_id, str) or not memory_id.strip():
        return jsonify({'success': False, 'error': 'memory_id is required'}), 400
    return api_delete_agent_memory(memory_id.strip())


@app.route('/api/agent/memories/forget-all', methods=['POST'])
@agent_required
def api_forget_all_agent_memories():
    """Forget only the current user's private memories in the active branch."""
    entries = visible_memory_registry_query('private').all()
    service = get_persistent_memory_service()
    if not service:
        return jsonify({'success': False, 'error': 'Memory service is unavailable'}), 503
    try:
        for entry in entries:
            result = service.forget(
                memory_id=entry.memory_id, user_id=session['user_id'], branch_id=entry.branch_id,
                scope='private', db=db, registry_model=MemoryRegistry, audit_model=MemoryAudit,
            )
            if not isinstance(result, dict) or not result.get('deleted'):
                raise RuntimeError('Memory service did not remove a private memory')
            db.session.delete(entry)
            record_memory_audit('deleted', entry.memory_id, 'private', 'bulk forget')
        db.session.commit()
        return jsonify({'success': True, 'message': f'Forgot {len(entries)} private memories'})
    except Exception as exc:
        db.session.rollback()
        app.logger.warning('Bulk memory deletion failed: %s', exc)
        return jsonify({'success': False, 'error': 'Unable to forget private memories'}), 503


def _agent_plan_step_limit():
    """Effective AI plan-step cap reported to the dashboard.

    Mirrors ``AgentOrchestrator._max_plan_steps`` so the input always shows the
    value the agent will actually use.
    """
    try:
        raw = get_setting(PLAN_STEP_LIMIT_SETTING)
        value = int(str(raw).strip()) if str(raw or '').strip() else MAX_PLAN_STEPS
    except (TypeError, ValueError):
        value = MAX_PLAN_STEPS
    return max(MIN_PLAN_STEPS, min(value, MAX_PLAN_STEPS_LIMIT))


@app.route('/api/agent/plan-limit', methods=['GET', 'POST'])
@agent_required
def api_agent_plan_limit():
    """Read or save the AI plan-step cap (manager/owner only).

    Raising it lets one command change more records at once (for example a bulk
    product update); lowering it keeps every request small. The orchestrator
    reads the saved value on the next turn and clamps it to a safe range.
    """
    if request.method == 'GET':
        return jsonify({
            'success': True,
            'max_plan_steps': _agent_plan_step_limit(),
            'default': MAX_PLAN_STEPS,
            'min': MIN_PLAN_STEPS,
            'max': MAX_PLAN_STEPS_LIMIT,
        })

    payload = request.get_json(silent=True) or {}
    try:
        value = int(str(payload.get('max_plan_steps')).strip())
    except (TypeError, ValueError):
        return jsonify({'success': False,
                        'error': 'max_plan_steps must be a whole number'}), 400
    if not MIN_PLAN_STEPS <= value <= MAX_PLAN_STEPS_LIMIT:
        return jsonify({
            'success': False,
            'error': (f'max_plan_steps must be between {MIN_PLAN_STEPS} '
                      f'and {MAX_PLAN_STEPS_LIMIT}'),
        }), 400
    try:
        set_setting(PLAN_STEP_LIMIT_SETTING, str(value))
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500
    return jsonify({'success': True, 'max_plan_steps': value})


@app.route('/api/agent/chat', methods=['POST'])
@agent_required
def agent_chat():
    """
    Process a chat command through the AI Agent
    Expects JSON: {"command": "your command here"}

    Manager/owner only. There is no approval round-trip: a planned write runs
    immediately, so the reply always reflects what really happened.
    """
    try:
        data = request.get_json()
        if not data or 'command' not in data:
            return jsonify({
                'success': False,
                'error': 'Missing required field: command'
            }), 400

        command = data['command'].strip()
        if not command:
            return jsonify({
                'success': False,
                'error': 'Command cannot be empty'
            }), 400

        # Process the command through the agent
        mode = data.get('mode', 'agent')
        orchestrator = get_ai_orchestrator()
        result = orchestrator.process_command(command, session.get('user_id'), mode=mode)
        # "#remember ..." already wrote an always-on memory deterministically;
        # auto-capture must never double-save a command.
        if result.get('success') and not command.startswith('#'):
            capture_low_risk_memory(command)

        return jsonify(result)

    except Exception as e:
        app.logger.error(f"AI Agent error: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e),
            'message': 'An error occurred while processing your request.'
        }), 500


@app.route('/api/agent/status', methods=['GET'])
@agent_required
def agent_status():
    """Get the current status of the AI Agent"""
    try:
        orchestrator = get_ai_orchestrator()
        status = orchestrator.get_status()
        return jsonify({
            'success': True,
            'status': status
        })
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@app.route('/api/agent/history', methods=['GET'])
@agent_required
def agent_history():
    """Get the conversation history (truncated for display)"""
    try:
        orchestrator = get_ai_orchestrator()
        history = orchestrator.get_conversation_history()
        return jsonify({
            'success': True,
            'history': history
        })
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@app.route('/api/agent/clear', methods=['POST'])
@agent_required
def agent_clear():
    """Clear this user's conversation context (the widget keeps its own copy)."""
    try:
        orchestrator = get_ai_orchestrator()
        orchestrator.clear_conversation()
        return jsonify({
            'success': True,
            'message': 'Conversation history cleared'
        })
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@app.route('/healthz', methods=['GET'])
def healthcheck():
    """Lightweight container health endpoint without database side effects."""
    return jsonify({'status': 'ok'})


from product_import import register_product_import
register_product_import(app, db, globals())

from warehouse_import import register_warehouse_import
register_warehouse_import(app, db, globals())

from branch_stock_adjustment import register_branch_stock_adjustment
register_branch_stock_adjustment(app, db, globals())

from warehouse_transfer_import import register_warehouse_transfer_import
register_warehouse_transfer_import(app, db, globals())

# Loli's report schedules are delivered by one daemon poller inside this
# process. It no-ops under pytest/Testing and when AI_SCHEDULER_ENABLED is off.
report_scheduler.start()

# MOQ reminders share the same deployment model: one poller, no-op in tests and
# when INVENTORY_REMINDER_ENABLED is off.
inventory_reminders.start()


@app.route('/api/coupons', methods=['GET', 'POST'])
@manager_required
def api_coupons():
    branch_id = get_current_branch_id()
    myanmar_tz = pytz.timezone('Asia/Yangon')
    if request.method == 'GET':
        coupons = Coupon.query.filter_by(branch_id=branch_id).order_by(Coupon.created_at.desc()).all()
        now = datetime.now(myanmar_tz)
        out = []
        for c in coupons:
            is_active_now = bool(c.is_active)
            if c.start_date:
                sd = c.start_date if c.start_date.tzinfo else myanmar_tz.localize(c.start_date)
                if now < sd: is_active_now = False
            if c.end_date:
                ed = c.end_date if c.end_date.tzinfo else myanmar_tz.localize(c.end_date)
                if now > ed: is_active_now = False
            if c.usage_limit is not None and (c.used_count or 0) >= c.usage_limit:
                is_active_now = False
            out.append({'id': c.id, 'code': c.code, 'name': c.name,
                'discount_type': c.discount_type, 'discount_value': c.discount_value,
                'coupon_kind': c.coupon_kind,
                'start_date': (c.start_date.astimezone(myanmar_tz).isoformat() if c.start_date and c.start_date.tzinfo else (myanmar_tz.localize(c.start_date).isoformat() if c.start_date else None)),
                'end_date': (c.end_date.astimezone(myanmar_tz).isoformat() if c.end_date and c.end_date.tzinfo else (myanmar_tz.localize(c.end_date).isoformat() if c.end_date else None)),
                'usage_limit': c.usage_limit, 'used_count': c.used_count or 0,
                'min_subtotal': c.min_subtotal or 0.0, 'is_active': bool(c.is_active),
                'is_active_now': is_active_now})
        return jsonify(out)
    data = request.get_json() or {}
    code = str(data.get('code') or '').strip().upper()
    if not code:
        return jsonify({'success': False, 'message': 'Coupon code is required'}), 400
    if Coupon.query.filter_by(code=code).first():
        return jsonify({'success': False, 'message': 'Coupon code already exists'}), 400
    discount_type = data.get('discount_type', 'percent')
    if discount_type not in ('percent', 'fixed'):
        return jsonify({'success': False, 'message': 'Invalid discount type'}), 400
    try:
        discount_value = float(data.get('discount_value', 0))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': 'Invalid discount value'}), 400
    if math.isnan(discount_value) or math.isinf(discount_value):
        return jsonify({'success': False, 'message': 'Invalid discount value'}), 400
    if discount_value < 0:
        return jsonify({'success': False, 'message': 'Discount value cannot be negative'}), 400
    coupon_kind = data.get('coupon_kind', 'time_based')
    if coupon_kind not in ('one_time', 'time_based', 'limited'):
        return jsonify({'success': False, 'message': 'Invalid coupon kind'}), 400
    usage_limit = data.get('usage_limit')
    if usage_limit in ('', None):
        usage_limit = None
    else:
        try:
            usage_limit = int(usage_limit)
            if usage_limit < 1: raise ValueError()
        except (TypeError, ValueError):
            return jsonify({'success': False, 'message': 'Invalid usage limit'}), 400
    if coupon_kind == 'one_time':
        usage_limit = 1
    min_subtotal = data.get('min_subtotal', 0) or 0
    try:
        min_subtotal = float(min_subtotal)
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': 'Invalid minimum subtotal'}), 400
    if math.isnan(min_subtotal) or math.isinf(min_subtotal) or min_subtotal < 0:
        return jsonify({'success': False, 'message': 'Invalid minimum subtotal'}), 400
    start_date = None; end_date = None
    if data.get('start_date'):
        try:
            sd = datetime.fromisoformat(str(data['start_date']).replace('Z', '+00:00'))
            start_date = sd.astimezone(myanmar_tz) if sd.tzinfo else myanmar_tz.localize(sd)
        except Exception:
            return jsonify({'success': False, 'message': 'Invalid start date'}), 400
    if data.get('end_date'):
        try:
            ed = datetime.fromisoformat(str(data['end_date']).replace('Z', '+00:00'))
            end_date = ed.astimezone(myanmar_tz) if ed.tzinfo else myanmar_tz.localize(ed)
        except Exception:
            return jsonify({'success': False, 'message': 'Invalid end date'}), 400
    if start_date and end_date and end_date <= start_date:
        return jsonify({'success': False, 'message': 'End date must be after start date'}), 400
    coupon = Coupon(code=code, name=(data.get('name') or '').strip() or None,
                    discount_type=discount_type, discount_value=discount_value,
                    coupon_kind=coupon_kind, start_date=start_date, end_date=end_date,
                    usage_limit=usage_limit, min_subtotal=min_subtotal,
                    is_active=bool(data.get('is_active', True)), branch_id=branch_id)
    db.session.add(coupon); db.session.commit()
    return jsonify({'success': True, 'message': 'Coupon created!', 'id': coupon.id}), 201

@app.route('/api/coupons/<int:coupon_id>', methods=['GET', 'PUT', 'DELETE'])
@manager_required
def api_single_coupon(coupon_id):
    branch_id = get_current_branch_id()
    coupon = Coupon.query.filter_by(id=coupon_id, branch_id=branch_id).first_or_404()
    myanmar_tz = pytz.timezone('Asia/Yangon')
    if request.method == 'GET':
        return jsonify({'id': coupon.id, 'code': coupon.code, 'name': coupon.name,
            'discount_type': coupon.discount_type, 'discount_value': coupon.discount_value,
            'coupon_kind': coupon.coupon_kind,
            'start_date': (coupon.start_date.astimezone(myanmar_tz).isoformat() if coupon.start_date and coupon.start_date.tzinfo else (myanmar_tz.localize(coupon.start_date).isoformat() if coupon.start_date else None)),
            'end_date': (coupon.end_date.astimezone(myanmar_tz).isoformat() if coupon.end_date and coupon.end_date.tzinfo else (myanmar_tz.localize(coupon.end_date).isoformat() if coupon.end_date else None)),
            'usage_limit': coupon.usage_limit, 'used_count': coupon.used_count or 0,
            'min_subtotal': coupon.min_subtotal or 0.0, 'is_active': bool(coupon.is_active)})
    if request.method == 'DELETE':
        db.session.delete(coupon); db.session.commit()
        return jsonify({'success': True, 'message': 'Coupon deleted'})
    data = request.get_json() or {}
    if 'code' in data:
        new_code = str(data['code']).strip().upper()
        if new_code and new_code != coupon.code:
            if Coupon.query.filter(Coupon.code == new_code, Coupon.id != coupon.id).first():
                return jsonify({'success': False, 'message': 'Coupon code already exists'}), 400
            coupon.code = new_code
    if 'name' in data: coupon.name = (data.get('name') or '').strip() or None
    if 'discount_type' in data and data['discount_type'] in ('percent', 'fixed'):
        coupon.discount_type = data['discount_type']
    if 'discount_value' in data:
        try: coupon.discount_value = float(data['discount_value'])
        except (TypeError, ValueError): return jsonify({'success': False, 'message': 'Invalid discount value'}), 400
        if math.isnan(coupon.discount_value) or math.isinf(coupon.discount_value) or coupon.discount_value < 0:
            return jsonify({'success': False, 'message': 'Invalid discount value'}), 400
    if 'coupon_kind' in data and data['coupon_kind'] in ('one_time', 'time_based', 'limited'):
        coupon.coupon_kind = data['coupon_kind']
        if coupon.coupon_kind == 'one_time': coupon.usage_limit = 1
    if 'usage_limit' in data:
        ul = data.get('usage_limit')
        if ul in ('', None): coupon.usage_limit = None
        else:
            try: coupon.usage_limit = int(ul)
            except (TypeError, ValueError): return jsonify({'success': False, 'message': 'Invalid usage limit'}), 400
    if 'min_subtotal' in data:
        try: coupon.min_subtotal = float(data['min_subtotal'] or 0)
        except (TypeError, ValueError): return jsonify({'success': False, 'message': 'Invalid minimum subtotal'}), 400
        if math.isnan(coupon.min_subtotal) or math.isinf(coupon.min_subtotal) or coupon.min_subtotal < 0:
            return jsonify({'success': False, 'message': 'Invalid minimum subtotal'}), 400
    if 'is_active' in data: coupon.is_active = bool(data['is_active'])
    if 'start_date' in data:
        if data['start_date'] in ('', None): coupon.start_date = None
        else:
            try:
                sd = datetime.fromisoformat(str(data['start_date']).replace('Z', '+00:00'))
                coupon.start_date = sd.astimezone(myanmar_tz) if sd.tzinfo else myanmar_tz.localize(sd)
            except Exception: return jsonify({'success': False, 'message': 'Invalid start date'}), 400
    if 'end_date' in data:
        if data['end_date'] in ('', None): coupon.end_date = None
        else:
            try:
                ed = datetime.fromisoformat(str(data['end_date']).replace('Z', '+00:00'))
                coupon.end_date = ed.astimezone(myanmar_tz) if ed.tzinfo else myanmar_tz.localize(ed)
            except Exception: return jsonify({'success': False, 'message': 'Invalid end date'}), 400
    if coupon.start_date and coupon.end_date and coupon.end_date <= coupon.start_date:
        return jsonify({'success': False, 'message': 'End date must be after start date'}), 400
    if coupon.coupon_kind == 'one_time':
        coupon.usage_limit = 1
    db.session.commit()
    return jsonify({'success': True, 'message': 'Coupon updated'})

@app.route('/api/coupons/validate', methods=['POST'])
@login_required
def api_validate_coupon():
    data = request.get_json() or {}
    code = str(data.get('code') or '').strip().upper()
    if not code: return jsonify({'success': False, 'message': 'Coupon code required'}), 400
    branch_id = get_current_branch_id()
    coupon = Coupon.query.filter_by(code=code, branch_id=branch_id).first()
    if not coupon: return jsonify({'success': False, 'message': 'Invalid coupon code'}), 404
    myanmar_tz = pytz.timezone('Asia/Yangon')
    now = datetime.now(myanmar_tz)
    if not coupon.is_active: return jsonify({'success': False, 'message': 'Coupon is inactive'}), 400
    if coupon.start_date:
        sd = coupon.start_date if coupon.start_date.tzinfo else myanmar_tz.localize(coupon.start_date)
        if now < sd: return jsonify({'success': False, 'message': 'Coupon not yet valid'}), 400
    if coupon.end_date:
        ed = coupon.end_date if coupon.end_date.tzinfo else myanmar_tz.localize(coupon.end_date)
        if now > ed: return jsonify({'success': False, 'message': 'Coupon expired'}), 400
    if coupon.usage_limit is not None and (coupon.used_count or 0) >= coupon.usage_limit:
        return jsonify({'success': False, 'message': 'Coupon usage limit reached'}), 400
    try: subtotal = to_decimal(data.get('subtotal', 0))
    except Exception: subtotal = Decimal('0')
    if coupon.min_subtotal and subtotal < to_decimal(coupon.min_subtotal):
        return jsonify({'success': False, 'message': 'Minimum subtotal not met'}), 400
    if coupon.discount_type == 'percent':
        discount = (subtotal * to_decimal(coupon.discount_value or 0) / Decimal('100')).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    else:
        discount = to_decimal(coupon.discount_value or 0).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    if discount > subtotal: discount = subtotal
    return jsonify({'success': True, 'code': coupon.code, 'discount_type': coupon.discount_type,
                   'discount_value': coupon.discount_value, 'discount': str(discount),
                   'min_subtotal': coupon.min_subtotal or 0.0})


def _shift_models():
    return {
        'CashierShift': CashierShift,
        'Sale': Sale,
        'ReturnExchange': ReturnExchange,
        'User': User,
        'Branch': Branch,
    }


@app.route('/api/shifts/current', methods=['GET'])
@login_required
def api_current_shift():
    role = session.get('role')
    if role not in ('cashier', 'manager', 'boss'):
        return jsonify({'success': False, 'message': 'Shift access is not available for this account role'}), 403
    branch_id = get_current_branch_id()
    shift = shift_operations.get_active_shift(db, CashierShift, session['user_id'], branch_id)
    if shift is None:
        return jsonify({'success': True, 'shift': None})
    return jsonify({
        'success': True,
        'shift': shift_operations.serialize_shift(
            db, _shift_models(), shift,
            include_transactions=False,
            blind=(role == 'cashier'),
        ),
    })


@app.route('/api/shifts/today-report', methods=['GET'])
@login_required
def api_cashier_shift_report():
    role = session.get('role')
    if role not in ('cashier', 'manager', 'boss'):
        return jsonify({'success': False, 'message': 'Shift report is not available for this account role'}), 403
    return jsonify(shift_operations.get_today_cashier_report(
        db, _shift_models(),
        user_id=session['user_id'],
        role=role,
        branch_id=get_current_branch_id(),
    ))


@app.route('/api/shifts/open', methods=['POST'])
@login_required
def api_open_shift():
    role = session.get('role')
    if role not in ('cashier', 'manager', 'boss'):
        return jsonify({'success': False, 'message': 'Shift access is not available for this account role'}), 403
    data = request.get_json(silent=True)
    if data is None and request.data:
        return jsonify({'success': False, 'message': 'Invalid JSON payload'}), 400
    try:
        shift = shift_operations.open_shift(
            db, _shift_models(),
            user_id=session['user_id'],
            branch_id=get_current_branch_id(),
            data=data or {},
            actor_role=role,
        )
        return jsonify({'success': True, 'message': f'Shift {shift["shift_number"]} started', 'shift': shift}), 201
    except ShiftError as exc:
        payload = {'success': False, 'message': exc.message}
        if exc.code:
            payload['code'] = exc.code
        return jsonify(payload), exc.status


@app.route('/api/shifts/<int:shift_id>/close', methods=['POST'])
@login_required
def api_close_shift(shift_id):
    if session.get('role') not in ('cashier', 'manager', 'boss'):
        return jsonify({'success': False, 'message': 'Shift access is not available for this account role'}), 403
    data = request.get_json(silent=True)
    if data is None and request.data:
        return jsonify({'success': False, 'message': 'Invalid JSON payload'}), 400
    try:
        shift = shift_operations.close_shift(
            db, _shift_models(),
            shift_id=shift_id,
            actor_user_id=session['user_id'],
            actor_role=session.get('role'),
            branch_id=get_current_branch_id(),
            data=data or {},
        )
        return jsonify({'success': True, 'message': f'Shift {shift["shift_number"]} closed', 'shift': shift}), 200
    except ShiftError as exc:
        payload = {'success': False, 'message': exc.message}
        if exc.code:
            payload['code'] = exc.code
        return jsonify(payload), exc.status


@app.route('/api/shifts/<int:shift_id>/note', methods=['PUT'])
@login_required
def api_update_shift_note(shift_id):
    if session.get('role') not in ('cashier', 'manager', 'boss'):
        return jsonify({'success': False, 'message': 'Shift access is not available for this account role'}), 403
    data = request.get_json(silent=True)
    if data is None:
        return jsonify({'success': False, 'message': 'Invalid JSON payload'}), 400
    try:
        shift = shift_operations.update_shift_note(
            db, _shift_models(),
            shift_id=shift_id,
            actor_user_id=session['user_id'],
            actor_role=session.get('role'),
            branch_id=get_current_branch_id(),
            data=data,
        )
        return jsonify({'success': True, 'message': 'Review note saved', 'shift': shift}), 200
    except ShiftError as exc:
        payload = {'success': False, 'message': exc.message}
        if exc.code:
            payload['code'] = exc.code
        return jsonify(payload), exc.status


@app.route('/api/shifts', methods=['GET'])
@login_required
def api_shifts():
    if session.get('role') not in ('cashier', 'manager', 'boss'):
        return jsonify({'success': False, 'message': 'Shift access is not available for this account role'}), 403
    try:
        result = shift_operations.list_shifts(
            db, _shift_models(),
            actor_user_id=session['user_id'],
            actor_role=session.get('role'),
            branch_id=get_current_branch_id(),
            args=request.args,
        )
        return jsonify(result)
    except ShiftError as exc:
        return jsonify({'success': False, 'message': exc.message}), exc.status


@app.route('/api/shifts/<int:shift_id>', methods=['GET'])
@login_required
def api_single_shift(shift_id):
    role = session.get('role')
    if role not in ('cashier', 'manager', 'boss'):
        return jsonify({'success': False, 'message': 'Shift access is not available for this account role'}), 403
    shift = db.session.get(CashierShift, shift_id)
    if not shift:
        return jsonify({'success': False, 'message': 'Shift not found'}), 404
    branch_id = get_current_branch_id()
    if role == 'cashier':
        if shift.user_id != session['user_id'] or shift.branch_id != branch_id:
            return jsonify({'success': False, 'message': 'Shift not found'}), 404
    elif role == 'manager' and branch_id and shift.branch_id != branch_id:
        return jsonify({'success': False, 'message': 'Shift not found'}), 404
    is_blind = (role == 'cashier' and shift.status == 'open')
    return jsonify({
        'success': True,
        'shift': shift_operations.serialize_shift(
            db, _shift_models(), shift,
            include_transactions=not is_blind,
            blind=is_blind,
        ),
    })


@app.route('/shifts/print', methods=['GET'])
@login_required
def print_shifts_report():
    """Printable attendance, cash reconciliation & employee KPI shift report."""
    role = session.get('role')
    if role not in ('cashier', 'manager', 'boss'):
        return 'Shift print access is not available for this account role', 403
    branch_id = get_current_branch_id()
    branch = db.session.get(Branch, branch_id) if branch_id else None
    suffix = get_currency_suffix()

    def fmt_money(value):
        if value is None:
            return '—'
        try:
            num = float(value)
        except (TypeError, ValueError):
            return '—'
        text_val = f'{num:,.2f}'.rstrip('0').rstrip('.') if '.' in f'{num:,.2f}' else f'{num:,.0f}'
        return f'{text_val}{suffix}'

    def fmt_duration(seconds):
        if seconds is None:
            return '—'
        total = max(0, int(seconds))
        hours, rem = divmod(total, 3600)
        mins = rem // 60
        return f'{hours}h {mins:02d}m'

    single_id = request.args.get('shift_id', type=int)
    if single_id:
        shift = db.session.get(CashierShift, single_id)
        if not shift:
            return 'Shift not found', 404
        if role == 'cashier' and (shift.user_id != session['user_id'] or shift.branch_id != branch_id):
            return 'Shift not found', 404
        if role == 'manager' and branch_id and shift.branch_id != branch_id:
            return 'Shift not found', 404
        is_blind = (role == 'cashier' and shift.status == 'open')
        raw_items = [shift_operations.serialize_shift(
            db, _shift_models(), shift, include_transactions=False, blind=is_blind,
        )]
        title = f'Shift Report — {shift.shift_number}'
        filters_summary = f'Single shift ({shift.shift_number})'
    else:
        from werkzeug.datastructures import MultiDict
        args = MultiDict(request.args)
        args['page'] = '1'
        args['per_page'] = '200'
        result = shift_operations.list_shifts(
            db, _shift_models(),
            actor_user_id=session['user_id'],
            actor_role=role,
            branch_id=branch_id,
            args=args,
        )
        raw_items = result.get('items', [])
        title = 'Cashier Shifts, Attendance & KPI Report'
        filter_parts = []
        if request.args.get('q'):
            filter_parts.append(f"Search: {request.args.get('q')}")
        if request.args.get('status'):
            filter_parts.append(f"Status: {request.args.get('status')}")
        if request.args.get('start') or request.args.get('end'):
            filter_parts.append(f"Date: {request.args.get('start') or '…'} to {request.args.get('end') or '…'}")
        filters_summary = ' · '.join(filter_parts) if filter_parts else 'All shifts'

    shifts_view = []
    emp_groups = {}
    total_seconds = 0
    total_sales = 0.0
    net_variance = 0.0
    open_count = 0
    closed_count = 0
    gap_count = 0

    for item in raw_items:
        unlocked = item.get('report_unlocked') is not False
        dur = item.get('duration_seconds') or 0
        total_seconds += dur
        if item.get('status') == 'open':
            open_count += 1
        else:
            closed_count += 1
        if unlocked:
            total_sales += float(item.get('total_sales') or 0)
            if item.get('cash_variance') is not None:
                net_variance += float(item['cash_variance'])
            if item.get('has_gap'):
                gap_count += 1

        var = item.get('cash_variance')
        if var is None:
            var_display = '—'
        elif abs(var) < 0.005:
            var_display = f'Balanced ({fmt_money(0)})'
        elif var > 0:
            var_display = f'+{fmt_money(var)} Over'
        else:
            var_display = f'-{fmt_money(abs(var))} Short'

        notes_parts = [p for p in (item.get('opening_notes'), item.get('closing_notes')) if p]
        enriched = dict(item)
        enriched.update({
            'duration_display': fmt_duration(dur),
            'total_sales_display': fmt_money(item.get('total_sales')) if unlocked else 'Hidden',
            'opening_cash_display': fmt_money(item.get('opening_cash')),
            'expected_cash_display': fmt_money(item.get('expected_cash')) if unlocked else 'Hidden',
            'closing_cash_display': fmt_money(item.get('closing_cash')),
            'variance_display': var_display,
            'notes_combined': ' | '.join(notes_parts) if notes_parts else '—',
        })
        shifts_view.append(enriched)

        emp_key = item.get('username') or f"User #{item.get('user_id')}"
        emp = emp_groups.setdefault(emp_key, {
            'username': emp_key,
            'role': item.get('user_role') or '',
            'shift_count': 0,
            'total_seconds': 0,
            'first_clock_in': None,
            'last_clock_out': None,
            'sales_count': 0,
            'total_sales': 0.0,
            'net_variance': 0.0,
            'gap_count': 0,
        })
        emp['shift_count'] += 1
        emp['total_seconds'] += dur
        opened_str = item.get('opened_at_local')
        closed_str = item.get('closed_at_local')
        if opened_str and (emp['first_clock_in'] is None or opened_str < emp['first_clock_in']):
            emp['first_clock_in'] = opened_str
        if closed_str and (emp['last_clock_out'] is None or closed_str > emp['last_clock_out']):
            emp['last_clock_out'] = closed_str
        if unlocked:
            emp['sales_count'] += int(item.get('sales_count') or 0)
            emp['total_sales'] += float(item.get('total_sales') or 0)
            if var is not None:
                emp['net_variance'] += float(var)
            if item.get('has_gap'):
                emp['gap_count'] += 1

    employee_kpis = []
    for emp in sorted(emp_groups.values(), key=lambda e: e['username'].lower()):
        nv = emp['net_variance']
        nv_disp = fmt_money(0) if abs(nv) < 0.005 else (f'+{fmt_money(nv)}' if nv > 0 else f'-{fmt_money(abs(nv))}')
        employee_kpis.append({
            **emp,
            'total_hours_display': fmt_duration(emp['total_seconds']),
            'first_clock_in': emp['first_clock_in'] or '—',
            'last_clock_out': emp['last_clock_out'] or '—',
            'total_sales_display': fmt_money(emp['total_sales']),
            'net_variance_display': nv_disp,
        })

    kpi_var_disp = fmt_money(0) if abs(net_variance) < 0.005 else (
        f'+{fmt_money(net_variance)}' if net_variance > 0 else f'-{fmt_money(abs(net_variance))}'
    )
    kpi = {
        'total_shifts': len(shifts_view),
        'open_shifts': open_count,
        'closed_shifts': closed_count,
        'total_hours_display': fmt_duration(total_seconds),
        'total_sales_display': fmt_money(total_sales),
        'net_variance': net_variance,
        'net_variance_display': kpi_var_disp,
        'gap_shifts': gap_count,
    }
    return render_template(
        'shifts_print.html',
        title=title,
        brand_name=get_setting('pos_name', DEFAULT_RECEIPT_BRAND_NAME),
        branch_name=branch.name if branch else 'All Branches',
        filters_summary=filters_summary,
        generated_at=audit_local_datetime(datetime.utcnow()).strftime('%Y-%m-%d %H:%M'),
        generated_by=session.get('username') or 'Staff',
        kpi=kpi,
        employee_kpis=employee_kpis if not single_id else [],
        shifts=shifts_view,
    )


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=8888, debug=os.environ.get('FLASK_DEBUG') == '1')
