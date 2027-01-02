"""Accrual ledger and accounting HTTP API. No application import or startup I/O.

Amounts are signed integer minor units (debits positive). Source integrations
must use post()/document() in their own transaction; neither method commits.
"""
from collections import defaultdict
from datetime import date as Date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import wraps
import hashlib
import hmac
import json
from pathlib import Path
import re

from flask import Blueprint, current_app, has_app_context, has_request_context, jsonify, request, session
from sqlalchemy import case, event, func, inspect, select, text
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, attributes, selectinload

from accounting_paging import (
    ACCOUNTING_PAGE_SIZE, bounded_page_size, decode_cursor, encode_cursor,
    page_response, prefix_pattern, search_query, seek_asc_id, seek_asc_pair,
    seek_desc_id, seek_desc_pair, seek_prefix_asc,
)


ACCOUNTS = {
    code: dict(code=code, name=name, type=kind, control=control)
    for code, name, kind, control in (
        ('CASH', 'Cash', 'asset', False), ('BANK', 'Bank', 'asset', False),
        ('AR', 'Accounts receivable', 'asset', True),
        ('INVENTORY', 'Inventory', 'asset', True),
        ('FIXED_ASSETS', 'Fixed assets', 'asset', True),
        ('ACCUM_DEPR', 'Accumulated depreciation', 'asset', True),
        ('AP', 'Accounts payable', 'liability', True),
        ('GRNI', 'Goods received not invoiced', 'liability', True),
        ('TAX_PAYABLE', 'Tax payable', 'liability', False),
        ('OPENING_EQUITY', 'Opening equity', 'equity', True),
        ('CAPITAL', 'Capital', 'equity', False),
        ('INTERBRANCH', 'Interbranch clearing', 'asset', True),
        ('SALES', 'Sales', 'income', False),
        ('SALES_RETURNS', 'Sales returns', 'income', False),
        ('OTHER_INCOME', 'Other income', 'income', False),
        ('COGS', 'Cost of goods sold', 'expense', True),
        ('RENT', 'Rent', 'expense', False),
        ('UTILITIES', 'Utilities', 'expense', False),
        ('SALARIES', 'Salaries', 'expense', False),
        ('GENERAL_EXPENSE', 'General expense', 'expense', False),
        ('DEPRECIATION', 'Depreciation', 'expense', True),
        ('INVENTORY_ADJUSTMENT', 'Inventory adjustment', 'expense', True),
        ('ASSET_DISPOSAL', 'Asset disposal gain / loss', 'expense', True),
        ('ROUNDING', 'Rounding adjustments', 'expense', True),
    )
}
MAX_MINOR = 99_999_999_999_999


class AccountingError(Exception):
    def __init__(self, message, status=400, retryable=False):
        super().__init__(message)
        self.message, self.status, self.retryable = message, status, retryable


def parse_money(value, allow_negative=False):
    """Strict fixed-point money, at most twelve whole digits and two decimals."""
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise AccountingError('Money must be a decimal string with at most two decimal places')
    if isinstance(value, Decimal):
        if not value.is_finite() or value.adjusted() > 11 or value.as_tuple().exponent < -2:
            raise AccountingError('Money is out of range or has more than two decimal places')
        value = format(value, 'f')
    value = str(value)
    pattern = r'-?[0-9]{1,12}(?:\.[0-9]{1,2})?' if allow_negative else r'[0-9]{1,12}(?:\.[0-9]{1,2})?'
    if not re.fullmatch(pattern, value):
        raise AccountingError('Money must have at most twelve whole digits and two decimal places')
    result = int(Decimal(value) * 100)
    if abs(result) > MAX_MINOR:
        raise AccountingError('Money is out of range')
    return result


def stored_money(value, allow_negative=False):
    """Convert a persisted operational float/Decimal/str column to integer minor units."""
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise AccountingError('Stored monetary value is invalid')
    try:
        dec = Decimal(str(value))
    except InvalidOperation:
        raise AccountingError('Stored monetary value is invalid') from None
    if not dec.is_finite():
        raise AccountingError('Stored monetary value must be finite')
    quantized = dec.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    if not allow_negative and quantized < 0:
        raise AccountingError('Stored monetary value cannot be negative')
    result = int(quantized * 100)
    if abs(result) > MAX_MINOR:
        raise AccountingError('Money is out of range')
    return result


def money(value):
    if type(value) is not int:
        raise AccountingError('Minor units must be integers')
    # Integer formatting also preserves exact very large report totals.
    sign = '-' if value < 0 else ''
    whole, fraction = divmod(abs(value), 100)
    return f'{sign}{whole}.{fraction:02d}'


def _string(value, label, maximum=200, empty=False):
    if not isinstance(value, str) or len(value) > maximum or any(not c.isprintable() for c in value):
        raise AccountingError(f'{label} must be printable text of at most {maximum} characters')
    value = value.strip()
    if not empty and not value:
        raise AccountingError(f'{label} is required')
    return value


def _integer(value, label, minimum=1, maximum=2_147_483_647):
    if type(value) is not int or not minimum <= value <= maximum:
        raise AccountingError(f'{label} must be an integer from {minimum} to {maximum}')
    return value


def _shape(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() or value.keys() - set(required) - set(optional):
        raise AccountingError('Invalid fields; required: ' + ', '.join(sorted(required)))
    return value


def _models(db):
    if hasattr(db, '_accounting_models'):
        return db._accounting_models

    class Config(db.Model):
        __tablename__ = 'accounting_config'
        id = db.Column(db.Integer, primary_key=True, default=1)
        currency = db.Column(db.String(12), nullable=False)
        start_date = db.Column(db.Date, nullable=False)
        activated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
        locked_through = db.Column(db.Date)
        __table_args__ = (db.CheckConstraint('id = 1'),)

    class Location(db.Model):
        __tablename__ = 'accounting_location'
        id = db.Column(db.Integer, primary_key=True)
        branch_id = db.Column(db.Integer, unique=True)
        kind = db.Column(db.String(16), nullable=False)
        name = db.Column(db.String(160), nullable=False)
        __table_args__ = (
            db.CheckConstraint("(kind = 'warehouse' AND branch_id IS NULL) OR (kind = 'branch' AND branch_id IS NOT NULL)"),
            db.Index('uq_accounting_warehouse', 'kind', unique=True,
                     sqlite_where=text("kind = 'warehouse'"), postgresql_where=text("kind = 'warehouse'")),
        )

    class Journal(db.Model):
        __tablename__ = 'accounting_journal'
        id = db.Column(db.Integer, primary_key=True)
        source_key = db.Column(db.String(200), unique=True, nullable=False)
        source_type = db.Column(db.String(48), nullable=False, index=True)
        date = db.Column(db.Date, nullable=False, index=True)
        memo = db.Column(db.String(1000), nullable=False, default='')
        job = db.Column(db.String(200))
        currency = db.Column(db.String(12), nullable=False)
        actor_id = db.Column(db.Integer)
        reversal_of = db.Column(db.Integer, db.ForeignKey('accounting_journal.id'), unique=True)
        lines = db.relationship('Line', back_populates='journal', lazy='selectin', order_by='Line.id')
        __table_args__ = (
            db.Index('idx_acc_journal_date_id', 'date', 'id'),
            db.Index('idx_acc_journal_type_date_id', 'source_type', 'date', 'id'),
            db.Index('idx_acc_journal_memo_nocase', text('memo COLLATE NOCASE'), 'id'),
        )

    class Line(db.Model):
        __tablename__ = 'accounting_line'
        id = db.Column(db.Integer, primary_key=True)
        journal_id = db.Column(db.Integer, db.ForeignKey('accounting_journal.id'), nullable=False, index=True)
        location_id = db.Column(db.Integer, db.ForeignKey('accounting_location.id'), nullable=False, index=True)
        account_code = db.Column(db.String(40), nullable=False, index=True)
        amount_minor = db.Column(db.BigInteger, nullable=False)
        reference = db.Column(db.String(200))
        job = db.Column(db.String(200))
        journal = db.relationship(Journal, back_populates='lines')
        __table_args__ = (
            db.CheckConstraint(f'amount_minor != 0 AND amount_minor BETWEEN {-MAX_MINOR} AND {MAX_MINOR}'),
            db.Index('idx_acc_line_journal_loc', 'journal_id', 'location_id', 'id'),
            db.Index('idx_acc_line_account_ref', 'account_code', 'reference', 'amount_minor'),
        )

    class Asset(db.Model):
        __tablename__ = 'accounting_asset'
        id = db.Column(db.Integer, primary_key=True)
        location_id = db.Column(db.Integer, db.ForeignKey('accounting_location.id'), nullable=False, index=True)
        name = db.Column(db.String(160), nullable=False)
        category = db.Column(db.String(100), nullable=False)
        acquired_on = db.Column(db.Date, nullable=False)
        cost_minor = db.Column(db.BigInteger, nullable=False)
        salvage_minor = db.Column(db.BigInteger, nullable=False, default=0)
        life_months = db.Column(db.Integer, nullable=False)
        accumulated_minor = db.Column(db.BigInteger, nullable=False, default=0)
        status = db.Column(db.String(16), nullable=False, default='active')
        last_depreciation_date = db.Column(db.Date)
        __table_args__ = (
            db.CheckConstraint(f'cost_minor > 0 AND cost_minor <= {MAX_MINOR}'),
            db.CheckConstraint('salvage_minor >= 0 AND salvage_minor <= cost_minor'),
            db.CheckConstraint('accumulated_minor >= 0 AND accumulated_minor <= cost_minor - salvage_minor'),
            db.CheckConstraint("status IN ('active', 'disposed') AND life_months > 0"),
            db.Index('idx_acc_asset_loc_id', 'location_id', 'id'),
            db.Index('idx_acc_asset_status_id', 'status', 'id'),
            db.Index('idx_acc_asset_loc_status_id', 'location_id', 'status', 'id'),
            db.Index('idx_acc_asset_name_nocase', text('name COLLATE NOCASE'), 'id'),
        )

    class Payable(db.Model):
        __tablename__ = 'accounting_payable'
        id = db.Column(db.Integer, primary_key=True)
        location_id = db.Column(db.Integer, db.ForeignKey('accounting_location.id'), nullable=False, index=True)
        supplier_id = db.Column(db.Integer, nullable=False, index=True)
        reference = db.Column(db.String(120), nullable=False)
        invoice_date = db.Column(db.Date, nullable=False)
        due_date = db.Column(db.Date)
        total_minor = db.Column(db.BigInteger, nullable=False)
        balance_minor = db.Column(db.BigInteger, nullable=False)
        source_key = db.Column(db.String(200), unique=True, nullable=False)
        __table_args__ = (
            db.UniqueConstraint('supplier_id', 'reference', name='uq_accounting_supplier_reference'),
            db.CheckConstraint(f'total_minor >= 0 AND total_minor <= {MAX_MINOR}'),
            db.CheckConstraint('balance_minor >= 0 AND balance_minor <= total_minor'),
            db.Index('idx_acc_payable_loc_id', 'location_id', 'id'),
            db.Index('idx_acc_payable_open_id', 'id',
                     sqlite_where=text('balance_minor > 0'), postgresql_where=text('balance_minor > 0')),
            db.Index('idx_acc_payable_loc_open_id', 'location_id', 'id',
                     sqlite_where=text('balance_minor > 0'), postgresql_where=text('balance_minor > 0')),
            db.Index('idx_acc_payable_ref_nocase', text('reference COLLATE NOCASE'), 'id'),
        )

    class Document(db.Model):
        __tablename__ = 'accounting_document'
        id = db.Column(db.Integer, primary_key=True)
        source_key = db.Column(db.String(200), unique=True, nullable=False)
        kind = db.Column(db.String(24), nullable=False, index=True)
        location_id = db.Column(db.Integer, db.ForeignKey('accounting_location.id'), nullable=False, index=True)
        date = db.Column(db.Date, nullable=False, index=True)
        number = db.Column(db.String(48), unique=True)
        snapshot = db.Column(db.JSON, nullable=False)
        total_minor = db.Column(db.BigInteger, nullable=False)
        __table_args__ = (
            db.CheckConstraint("kind IN ('sales', 'sales-return', 'purchase', 'purchase-return')"),
            db.CheckConstraint(f'total_minor >= 0 AND total_minor <= {MAX_MINOR}'),
            db.Index('idx_acc_doc_date_id', 'date', 'id'),
            db.Index('idx_acc_doc_kind_date_id', 'kind', 'date', 'id'),
            db.Index('idx_acc_doc_loc_date_id', 'location_id', 'date', 'id'),
            db.Index('idx_acc_doc_loc_kind_date_id', 'location_id', 'kind', 'date', 'id'),
            db.Index('idx_acc_doc_number_nocase', text('number COLLATE NOCASE'), 'id'),
        )

    class Command(db.Model):
        """Atomic request receipts prevent reapplying mutable subledger actions."""
        __tablename__ = 'accounting_command'
        id = db.Column(db.Integer, primary_key=True)
        key = db.Column(db.String(200), nullable=False, unique=True)
        fingerprint = db.Column(db.String(64), nullable=False)
        response = db.Column(db.JSON, nullable=False)

    class DailyBalance(db.Model):
        """Pre-aggregated daily account balances for O(days) statements at million-row scale."""
        __tablename__ = 'accounting_daily_balance'
        date = db.Column(db.Date, primary_key=True)
        location_id = db.Column(db.Integer, db.ForeignKey('accounting_location.id'), primary_key=True)
        account_code = db.Column(db.String(40), primary_key=True)
        net_minor = db.Column(db.BigInteger, nullable=False, default=0)
        debit_minor = db.Column(db.BigInteger, nullable=False, default=0)
        credit_minor = db.Column(db.BigInteger, nullable=False, default=0)
        line_count = db.Column(db.Integer, nullable=False, default=0)
        __table_args__ = (
            db.Index('idx_acc_daily_loc_date', 'location_id', 'date', 'account_code', 'net_minor'),
            db.Index('idx_acc_daily_date_acc', 'date', 'account_code', 'net_minor'),
        )

    class JournalLocation(db.Model):
        """Location-indexed journal lookup table to avoid O(N) correlated EXISTS scans."""
        __tablename__ = 'accounting_journal_location'
        location_id = db.Column(db.Integer, db.ForeignKey('accounting_location.id'), primary_key=True)
        journal_id = db.Column(db.Integer, db.ForeignKey('accounting_journal.id'), primary_key=True)
        date = db.Column(db.Date, nullable=False)
        source_type = db.Column(db.String(48), nullable=False)
        __table_args__ = (
            db.Index('idx_acc_jloc_loc_date_id', 'location_id', 'date', 'journal_id'),
            db.Index('idx_acc_jloc_loc_type_date_id', 'location_id', 'source_type', 'date', 'journal_id'),
        )

    class InventorySummary(db.Model):
        """Per-location FIFO valuation totals maintained atomically for O(1) KPI reads."""
        __tablename__ = 'accounting_inventory_summary'
        location_id = db.Column(db.Integer, db.ForeignKey('accounting_location.id'), primary_key=True)
        total_quantity = db.Column(db.BigInteger, nullable=False, default=0)
        total_value_minor = db.Column(db.BigInteger, nullable=False, default=0)

    class RollupState(db.Model):
        """High-watermark tracker enabling instant O(1) rollup freshness checks."""
        __tablename__ = 'accounting_rollup_state'
        id = db.Column(db.Integer, primary_key=True, default=1)
        last_line_id = db.Column(db.Integer, nullable=False, default=0)
        last_journal_id = db.Column(db.Integer, nullable=False, default=0)
        last_layer_id = db.Column(db.Integer, nullable=False, default=0)
        __table_args__ = (db.CheckConstraint('id = 1'),)

    models = {c.__name__: c for c in (
        Config, Location, Journal, Line, Asset, Payable, Document, Command,
        DailyBalance, JournalLocation, InventorySummary, RollupState,
    )}
    db._accounting_models = models
    return models


class AccountingService:
    parse_money = staticmethod(parse_money)
    money = staticmethod(money)
    AccountingError = AccountingError
    accounts = ACCOUNTS

    def __init__(self, app, db, ns):
        self.app, self.db, self.ns = app, db, ns
        self.__dict__.update(_models(db))
        self._insert_token = object()
        self._mutation_token = object()
        self._schema_ensured_engines = set()

    def ensure_schema(self):
        """Idempotently add newer optional columns (e.g., job) to existing DBs."""
        engine = self.db.engine
        opts = {'_accounting_guard_token': self._mutation_token}

        def _upgrade(conn):
            insp = inspect(conn)
            tables = set(insp.get_table_names())
            ensured_all = True
            for table_name in ('accounting_journal', 'accounting_line'):
                if table_name not in tables:
                    ensured_all = False
                    continue
                cols = {c['name'] for c in insp.get_columns(table_name)}
                if 'job' not in cols:
                    conn.execute(
                        text(f'ALTER TABLE {table_name} ADD COLUMN job VARCHAR(200)').execution_options(**opts)
                    )
            return ensured_all

        if self.db.session().in_transaction():
            ensured_all = _upgrade(self.db.session.connection())
        else:
            with engine.begin() as conn:
                ensured_all = _upgrade(conn)
        if ensured_all:
            self._schema_ensured_engines.add(id(engine))

    def _ensure_schema_once(self):
        engine = self.db.engine
        if id(engine) in self._schema_ensured_engines:
            return
        if self.db.session()._flushing:
            return
        self.ensure_schema()

    @staticmethod
    def today():
        # Yangon has no DST; avoid relying on OS tzdata on Windows.
        return datetime.now(timezone(timedelta(hours=6, minutes=30))).date()

    @staticmethod
    def external_date(value):
        if type(value) is Date:
            return value
        if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
            raise AccountingError('Date must be YYYY-MM-DD')
        try:
            return Date.fromisoformat(value)
        except ValueError:
            raise AccountingError('Invalid calendar date') from None

    def config(self):
        self._ensure_schema_once()
        with self.db.session.no_autoflush:
            pending = next((o for o in self.db.session.new if isinstance(o, self.Config)), None)
            if pending is not None:
                return pending
            if self.db.session.info.get('_accounting_config_missing'):
                return None
            config = self.db.session.get(self.Config, 1)
            if config is None:
                self.db.session.info['_accounting_config_missing'] = True
            return config

    def require_config(self):
        config = self.config()
        if config is None:
            raise AccountingError('Accounting must be explicitly activated first', 409)
        if config.currency != self.ns['get_currency_code']():
            raise AccountingError('Accounting currency cannot change after activation', 409)
        return config

    def validate_date(self, value):
        value = self.external_date(value)
        config = self.require_config()
        if value < config.start_date or value > self.today():
            raise AccountingError('Posting date must be between activation and today')
        if config.locked_through and value <= config.locked_through:
            raise AccountingError('This accounting period is locked', 409)
        return value

    def location(self, branch_id):
        if branch_id is not None:
            _integer(branch_id, 'Branch')
        with self.db.session.no_autoflush:
            for obj in self.db.session.new:
                if isinstance(obj, self.Location) and obj.branch_id == branch_id:
                    return obj
            result = self.Location.query.filter_by(branch_id=branch_id).first()
        if result is None:
            raise AccountingError('Branch has no configured accounting location', 409)
        return result

    def require_location(self, location_id, active=False):
        _integer(location_id, 'Location')
        result = self.db.session.get(self.Location, location_id)
        if result is None:
            raise AccountingError('Accounting location not found', 404)
        if active and result.branch_id is not None:
            branch = self.db.session.get(self.ns['Branch'], result.branch_id)
            if branch is None or not branch.is_active:
                raise AccountingError('This branch is not active', 403)
        return result

    def write_lock(self):
        """Begin a fresh serialized writer after the request's authentication reads."""
        if self.db.session.new or self.db.session.dirty or self.db.session.deleted:
            raise AccountingError('Cannot acquire accounting lock with pending changes', 409)
        self.db.session.rollback()
        if self.db.engine.dialect.name != 'sqlite':
            raise AccountingError('Accounting writes require the configured SQLite writer lock', 503)
        self.db.session.execute(text('BEGIN IMMEDIATE'))

    def _add_immutable(self, obj):
        obj._accounting_insert_token = self._insert_token
        if isinstance(obj, self.Config):
            self.db.session.info['_accounting_config_missing'] = False
        self.db.session.add(obj)
        return obj

    def _mutate(self, obj, **values):
        mapper = inspect(type(obj))
        model = mapper.class_
        if model not in self._mutable_columns or not values or not values.keys() <= self._mutable_columns[model]:
            raise AccountingError('Accounting field cannot be changed', 409)
        identity = inspect(obj).identity
        if identity is None or obj in self.db.session.deleted:
            raise AccountingError('Accounting record is not available for update', 409)
        layer_delta = None
        if model is getattr(self, 'Layer', None) and ('remaining' in values or 'remaining_minor' in values):
            old_rem = int(obj.remaining or 0)
            old_val = int(obj.remaining_minor or 0)
            new_rem = int(values.get('remaining', old_rem))
            new_val = int(values.get('remaining_minor', old_val))
            dq, dv = new_rem - old_rem, new_val - old_val
            if dq or dv:
                layer_delta = (obj.location_id, dq, dv)
        criteria = [column == value for column, value in zip(mapper.primary_key, identity)]
        statement = model.__table__.update().where(*criteria).values(**values)
        self.db.session.execute(statement.execution_options(_accounting_guard_token=self._mutation_token))
        if layer_delta is not None:
            loc_id, dq, dv = layer_delta
            self._upsert_inventory_summary(self.db.session.connection(), [(loc_id, dq, dv)])
        for key, value in values.items():
            attributes.set_committed_value(obj, key, value)
        return obj

    def _upsert_inventory_summary(self, connection, deltas):
        if not deltas:
            return
        table = self.InventorySummary.__table__
        opts = {'_accounting_guard_token': self._mutation_token}
        for loc_id, dq, dv in deltas:
            stmt = sqlite_insert(table).values(
                location_id=loc_id, total_quantity=dq, total_value_minor=dv,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=['location_id'],
                set_={
                    'total_quantity': table.c.total_quantity + stmt.excluded.total_quantity,
                    'total_value_minor': table.c.total_value_minor + stmt.excluded.total_value_minor,
                },
            )
            connection.execute(stmt.execution_options(**opts))

    def _apply_flush_rollups(self, connection, new_lines, new_layers):
        opts = {'_accounting_guard_token': self._mutation_token}
        max_line_id = 0
        max_journal_id = 0
        max_layer_id = 0
        if new_lines:
            daily = defaultdict(lambda: [0, 0, 0, 0])
            jlocs = {}
            for line in new_lines:
                if line.id and line.id > max_line_id:
                    max_line_id = line.id
                if line.journal_id and line.journal_id > max_journal_id:
                    max_journal_id = line.journal_id
                journal = line.journal
                jdate = journal.date
                jtype = journal.source_type
                amt = int(line.amount_minor)
                bucket = daily[(jdate, line.location_id, line.account_code)]
                bucket[0] += amt
                if amt > 0:
                    bucket[1] += amt
                else:
                    bucket[2] += -amt
                bucket[3] += 1
                jlocs[(line.location_id, line.journal_id)] = (jdate, jtype)
            daily_table = self.DailyBalance.__table__
            for (jdate, loc_id, code), (net, deb, cred, cnt) in daily.items():
                stmt = sqlite_insert(daily_table).values(
                    date=jdate, location_id=loc_id, account_code=code,
                    net_minor=net, debit_minor=deb, credit_minor=cred, line_count=cnt,
                )
                stmt = stmt.on_conflict_do_update(
                    index_elements=['date', 'location_id', 'account_code'],
                    set_={
                        'net_minor': daily_table.c.net_minor + stmt.excluded.net_minor,
                        'debit_minor': daily_table.c.debit_minor + stmt.excluded.debit_minor,
                        'credit_minor': daily_table.c.credit_minor + stmt.excluded.credit_minor,
                        'line_count': daily_table.c.line_count + stmt.excluded.line_count,
                    },
                )
                connection.execute(stmt.execution_options(**opts))
            jloc_table = self.JournalLocation.__table__
            jloc_rows = [
                {'location_id': loc_id, 'journal_id': jid, 'date': jdate, 'source_type': jtype}
                for (loc_id, jid), (jdate, jtype) in jlocs.items()
            ]
            if jloc_rows:
                stmt = sqlite_insert(jloc_table).values(jloc_rows).on_conflict_do_nothing(
                    index_elements=['location_id', 'journal_id']
                )
                connection.execute(stmt.execution_options(**opts))
        if new_layers:
            inv = defaultdict(lambda: [0, 0])
            for layer in new_layers:
                if layer.id and layer.id > max_layer_id:
                    max_layer_id = layer.id
                if layer.remaining or layer.remaining_minor:
                    bucket = inv[layer.location_id]
                    bucket[0] += int(layer.remaining)
                    bucket[1] += int(layer.remaining_minor)
            if inv:
                self._upsert_inventory_summary(
                    connection, [(loc_id, vals[0], vals[1]) for loc_id, vals in inv.items()]
                )
        if max_line_id or max_journal_id or max_layer_id:
            state_table = self.RollupState.__table__
            stmt = sqlite_insert(state_table).values(
                id=1,
                last_line_id=max_line_id,
                last_journal_id=max_journal_id,
                last_layer_id=max_layer_id,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=['id'],
                set_={
                    'last_line_id': func.max(state_table.c.last_line_id, stmt.excluded.last_line_id),
                    'last_journal_id': func.max(state_table.c.last_journal_id, stmt.excluded.last_journal_id),
                    'last_layer_id': func.max(state_table.c.last_layer_id, stmt.excluded.last_layer_id),
                },
            )
            connection.execute(stmt.execution_options(**opts))

    def ensure_rollups_synced(self, commit=True):
        """O(1) single-query watermark check; catches up upgraded or bulk-seeded DBs."""
        self._ensure_schema_once()
        row = self.db.session.execute(text(
            'SELECT '
            'COALESCE((SELECT last_line_id FROM accounting_rollup_state WHERE id = 1), 0), '
            'COALESCE((SELECT last_journal_id FROM accounting_rollup_state WHERE id = 1), 0), '
            'COALESCE((SELECT last_layer_id FROM accounting_rollup_state WHERE id = 1), 0), '
            'COALESCE((SELECT MAX(id) FROM accounting_line), 0), '
            'COALESCE((SELECT MAX(id) FROM accounting_journal), 0), '
            'COALESCE((SELECT MAX(id) FROM accounting_layer), 0)'
        )).one()
        last_line, last_journal, last_layer, max_line, max_journal, max_layer = row
        if last_line >= max_line and last_journal >= max_journal and last_layer >= max_layer:
            return
        opts = {'_accounting_guard_token': self._mutation_token}
        conn = self.db.session.connection()
        if max_line > last_line:
            conn.execute(text(
                'INSERT INTO accounting_daily_balance '
                '(date, location_id, account_code, net_minor, debit_minor, credit_minor, line_count) '
                'SELECT j.date, l.location_id, l.account_code, '
                'SUM(l.amount_minor), '
                'SUM(CASE WHEN l.amount_minor > 0 THEN l.amount_minor ELSE 0 END), '
                'SUM(CASE WHEN l.amount_minor < 0 THEN -l.amount_minor ELSE 0 END), '
                'COUNT(l.id) '
                'FROM accounting_line l '
                'JOIN accounting_journal j ON j.id = l.journal_id '
                'WHERE l.id > :last_line AND l.id <= :max_line '
                'GROUP BY j.date, l.location_id, l.account_code '
                'ON CONFLICT(date, location_id, account_code) DO UPDATE SET '
                'net_minor = net_minor + excluded.net_minor, '
                'debit_minor = debit_minor + excluded.debit_minor, '
                'credit_minor = credit_minor + excluded.credit_minor, '
                'line_count = line_count + excluded.line_count'
            ).execution_options(**opts), {'last_line': last_line, 'max_line': max_line})
        if max_journal > last_journal:
            conn.execute(text(
                'INSERT OR IGNORE INTO accounting_journal_location (location_id, journal_id, date, source_type) '
                'SELECT DISTINCT l.location_id, j.id, j.date, j.source_type '
                'FROM accounting_journal j '
                'JOIN accounting_line l ON l.journal_id = j.id '
                'WHERE j.id > :last_journal AND j.id <= :max_journal'
            ).execution_options(**opts), {'last_journal': last_journal, 'max_journal': max_journal})
        if max_layer > last_layer:
            conn.execute(self.InventorySummary.__table__.delete().execution_options(**opts))
            conn.execute(text(
                'INSERT INTO accounting_inventory_summary (location_id, total_quantity, total_value_minor) '
                'SELECT location_id, COALESCE(SUM(remaining), 0), COALESCE(SUM(remaining_minor), 0) '
                'FROM accounting_layer WHERE remaining > 0 GROUP BY location_id'
            ).execution_options(**opts))
        state_table = self.RollupState.__table__
        stmt = sqlite_insert(state_table).values(
            id=1,
            last_line_id=max(last_line, max_line),
            last_journal_id=max(last_journal, max_journal),
            last_layer_id=max(last_layer, max_layer),
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=['id'],
            set_={
                'last_line_id': func.max(state_table.c.last_line_id, stmt.excluded.last_line_id),
                'last_journal_id': func.max(state_table.c.last_journal_id, stmt.excluded.last_journal_id),
                'last_layer_id': func.max(state_table.c.last_layer_id, stmt.excluded.last_layer_id),
            },
        )
        conn.execute(stmt.execution_options(**opts))
        if commit and not (self.db.session.new or self.db.session.dirty or self.db.session.deleted):
            self.db.session.commit()

    def _flush(self):
        # Source installers may call post from before_flush. SQLAlchemy will
        # persist the newly added journal and relationships in that same flush.
        if not self.db.session()._flushing:
            self.db.session.flush()

    def _find_source(self, cls, source_key):
        with self.db.session.no_autoflush:
            for obj in self.db.session.new:
                if isinstance(obj, cls) and obj.source_key == source_key:
                    return obj
            return cls.query.filter_by(source_key=source_key).first()

    def post(self, source_key, source_type, date, memo, lines, *, reversal_of=None, actor_id=None, job=None):
        config = self.require_config()
        source_key = _string(source_key, 'Source key', 200)
        source_type = _string(source_type, 'Source type', 48)
        date = self.external_date(date)
        memo = _string(memo, 'Memo', 1000, empty=True)
        header_job = _string(job, 'Job', 200, empty=True) or None if job is not None else None
        if not isinstance(lines, list) or not 2 <= len(lines) <= 1000:
            raise AccountingError('A journal requires 2–1000 lines')
        cleaned, totals = [], defaultdict(int)
        with self.db.session.no_autoflush:
            for line in lines:
                if isinstance(line, (tuple, list)):
                    if len(line) not in (3, 4, 5):
                        raise AccountingError('Line tuple must have 3, 4, or 5 elements')
                    line = {
                        'location_id': line[0],
                        'account_code': line[1],
                        'amount_minor': line[2],
                        'reference': line[3] if len(line) >= 4 else None,
                        'job': line[4] if len(line) >= 5 else None,
                    }
                else:
                    _shape(line, ('location_id', 'account_code', 'amount_minor'), ('reference', 'job'))
                loc = self.require_location(line['location_id'])
                code = line['account_code']
                if not isinstance(code, str) or code not in ACCOUNTS:
                    raise AccountingError('Unknown account code')
                amount = _integer(line['amount_minor'], 'Minor units', -MAX_MINOR, MAX_MINOR)
                reference = line.get('reference')
                if reference is not None:
                    reference = _string(reference, 'Reference', 200, empty=True) or None
                raw_line_job = line.get('job')
                if raw_line_job is not None:
                    line_job = _string(raw_line_job, 'Job', 200, empty=True) or None
                else:
                    line_job = None
                effective_job = line_job if line_job is not None else header_job
                if amount:
                    cleaned.append(dict(location_id=loc.id, account_code=code,
                                        amount_minor=amount, reference=reference, job=effective_job))
                    totals[loc.id] += amount
        if len(cleaned) < 2 or any(totals.values()):
            raise AccountingError('Journal must balance separately at every location')
        canonical = lambda rows: sorted(
            (r['location_id'], r['account_code'], r['amount_minor'], r.get('reference') or '', r.get('job') or '')
            for r in rows
        )
        previous = self._find_source(self.Journal, source_key)
        if previous:
            previous_lines = [dict(location_id=l.location_id, account_code=l.account_code,
                                   amount_minor=l.amount_minor, reference=l.reference, job=l.job) for l in previous.lines]
            if (previous.source_type, previous.date, previous.memo, previous.currency, previous.job or '',
                    canonical(previous_lines)) != (
                    source_type, date, memo, config.currency, header_job or '', canonical(cleaned)):
                raise AccountingError('Source key was already used for different journal content', 409)
            return previous
        self.validate_date(date)
        journal = self.Journal(source_key=source_key, source_type=source_type, date=date,
                               memo=memo, job=header_job, currency=config.currency,
                               actor_id=actor_id if actor_id is not None else (
                                   session.get('user_id') if has_request_context() else None),
                               reversal_of=reversal_of)
        self._add_immutable(journal)
        for values in cleaned:
            line = self.Line(journal=journal, **values)
            self._add_immutable(line)
        self._flush()
        return journal

    def _post_reversal(self, original, source_key, date):
        source_key = _string(source_key, 'Reversal source key', 200)
        date = self.external_date(date)
        previous = self._find_source(self.Journal, source_key)
        lines = [dict(location_id=line.location_id, account_code=line.account_code,
                      amount_minor=-line.amount_minor, reference=line.reference, job=line.job)
                 for line in original.lines]
        if previous:
            if (previous.source_type, previous.date, previous.reversal_of, previous.memo, previous.currency,
                    previous.job or '',
                    sorted((line.location_id, line.account_code, line.amount_minor, line.reference or '', line.job or '')
                           for line in previous.lines)) != (
                    'reversal', date, original.id, 'Reversal of journal ' + str(original.id),
                    original.currency, original.job or '',
                    sorted((line['location_id'], line['account_code'], line['amount_minor'],
                            line['reference'] or '', line['job'] or '')
                           for line in lines)):
                raise AccountingError('Reversal key was already used for different content', 409)
            return previous
        if self.Journal.query.filter_by(reversal_of=original.id).first():
            raise AccountingError('Journal was already reversed', 409)
        return self.post(source_key, 'reversal', date, 'Reversal of journal ' + str(original.id), lines,
                         reversal_of=original.id, job=original.job)

    def document(self, kind, source_key, location_id, date, total_minor, snapshot):
        self.require_config()
        if kind not in ('sales', 'sales-return', 'purchase', 'purchase-return'):
            raise AccountingError('Invalid document kind')
        source_key = _string(source_key, 'Document source key', 200)
        self.require_location(location_id)
        date = self.external_date(date)
        _integer(total_minor, 'Document total', 0, MAX_MINOR)
        if not isinstance(snapshot, dict):
            raise AccountingError('Document snapshot must be an object')
        try:
            encoded = json.dumps(snapshot, sort_keys=True, allow_nan=False, ensure_ascii=False)
            if len(encoded.encode('utf-8')) > 1_000_000:
                raise AccountingError('Document snapshot is too large', 413)
            snapshot = json.loads(encoded)
        except (TypeError, ValueError, RecursionError):
            raise AccountingError('Document snapshot must contain finite JSON values') from None
        previous = self._find_source(self.Document, source_key)
        if previous:
            if (previous.kind, previous.location_id, previous.date, previous.total_minor, previous.snapshot) != (
                    kind, location_id, date, total_minor, snapshot):
                raise AccountingError('Document source key was already used for different content', 409)
            return previous
        self.validate_date(date)
        doc = self.Document(kind=kind, source_key=source_key, location_id=location_id,
                            date=date, total_minor=total_minor, snapshot=snapshot)
        self._add_immutable(doc)
        self._flush()
        return doc

    def journal_dict(self, journal):
        return dict(id=journal.id, date=journal.date.isoformat(), memo=journal.memo,
                    job=journal.job,
                    source_type=journal.source_type, source_key=journal.source_key,
                    currency=journal.currency, reversal_of=journal.reversal_of,
                    lines=[dict(location_id=l.location_id, account_code=l.account_code,
                                debit=money(max(l.amount_minor, 0)), credit=money(max(-l.amount_minor, 0)),
                                reference=l.reference, job=l.job or journal.job) for l in journal.lines])

    def asset_dict(self, asset):
        return dict(id=asset.id, location_id=asset.location_id, name=asset.name, category=asset.category,
                    acquired_on=asset.acquired_on.isoformat(), cost=money(asset.cost_minor),
                    salvage_value=money(asset.salvage_minor), life_months=asset.life_months,
                    accumulated_depreciation=money(asset.accumulated_minor),
                    carrying_value=money(0 if asset.status == 'disposed' else asset.cost_minor - asset.accumulated_minor),
                    status=asset.status, last_depreciation_date=asset.last_depreciation_date.isoformat() if asset.last_depreciation_date else None)

    def payable_dict(self, payable):
        supplier = self.db.session.get(self.ns['Supplier'], payable.supplier_id)
        return dict(id=payable.id, location_id=payable.location_id, supplier_id=payable.supplier_id,
                    supplier_name=supplier.name if supplier else 'Deleted supplier', reference=payable.reference,
                    invoice_date=payable.invoice_date.isoformat(),
                    due_date=payable.due_date.isoformat() if payable.due_date else None,
                    total=money(payable.total_minor), balance=money(payable.balance_minor))

    def document_dict(self, doc, detail=False):
        result = dict(id=doc.id, source_key=doc.source_key, number=doc.number, kind=doc.kind,
                      date=doc.date.isoformat(), location_id=doc.location_id, total=money(doc.total_minor))
        if detail:
            # Never use live products/prices to reconstruct historical documents.
            result['snapshot'] = doc.snapshot
        return result

    def statement(self, kind, location_id=None, start=None, end=None):
        config = self.require_config()
        if kind not in ('profit-loss', 'balance-sheet', 'trial-balance'):
            raise AccountingError('Invalid statement kind')
        if location_id is not None:
            self.require_location(location_id)
        start = self.external_date(start) if start is not None else config.start_date
        end = self.external_date(end) if end is not None else self.today()
        if start < config.start_date or end < start or end > self.today():
            raise AccountingError('Invalid statement date range')
        # Balance sheet and trial balance are as-of reports, not period movement.
        since = start if kind == 'profit-loss' else config.start_date
        self.ensure_rollups_synced()
        query = self.db.session.query(
            self.DailyBalance.account_code, func.sum(self.DailyBalance.net_minor)
        ).filter(self.DailyBalance.date >= since, self.DailyBalance.date <= end)
        if location_id is not None:
            query = query.filter(self.DailyBalance.location_id == location_id)
        balances = dict(query.group_by(self.DailyBalance.account_code).all())
        rows, totals = [], {}
        income = -sum(balances.get(code, 0) for code, a in ACCOUNTS.items() if a['type'] == 'income')
        expenses = sum(balances.get(code, 0) for code, a in ACCOUNTS.items() if a['type'] == 'expense')
        for code, account in ACCOUNTS.items():
            amount = int(balances.get(code, 0))
            category = account['type']
            if kind == 'profit-loss' and category not in ('income', 'expense'):
                continue
            if kind == 'balance-sheet' and category not in ('asset', 'liability', 'equity'):
                continue
            value = -amount if category in ('income', 'liability', 'equity') and kind != 'trial-balance' else amount
            row = dict(section=category, code=code, label=account['name'], amount=money(value))
            if kind == 'trial-balance':
                row.update(debit=money(max(amount, 0)), credit=money(max(-amount, 0)))
            rows.append(row)
        if kind == 'profit-loss':
            totals = dict(income=income, expenses=expenses, net_profit=income - expenses)
        elif kind == 'balance-sheet':
            assets = sum(balances.get(c, 0) for c, a in ACCOUNTS.items() if a['type'] == 'asset')
            liabilities = -sum(balances.get(c, 0) for c, a in ACCOUNTS.items() if a['type'] == 'liability')
            retained = income - expenses
            equity = -sum(balances.get(c, 0) for c, a in ACCOUNTS.items() if a['type'] == 'equity') + retained
            rows.append(dict(section='equity', code='RETAINED_EARNINGS', label='Current retained earnings', amount=money(retained)))
            totals = dict(assets=assets, liabilities=liabilities, equity=equity,
                          retained_earnings=retained, liabilities_and_equity=liabilities + equity,
                          difference=assets - liabilities - equity)
        else:
            debits = sum(max(v, 0) for v in balances.values())
            credits = sum(max(-v, 0) for v in balances.values())
            totals = dict(debit=debits, credit=credits, difference=debits - credits)
        return dict(title={'profit-loss': 'Profit and loss', 'balance-sheet': 'Balance sheet',
                           'trial-balance': 'Trial balance'}[kind], kind=kind, currency=config.currency,
                    start=since.isoformat(), end=end.isoformat(), location_id=location_id,
                    rows=rows, totals={k: money(int(v)) for k, v in totals.items()})


def _install_guards(service):
    """Guard ORM, legacy bulk methods and direct SQL; schema drop_all is allowed."""
    db = service.db
    if getattr(db, '_accounting_guards', False):
        return
    db._accounting_guards = True
    classes = (service.Journal, service.Line, service.Document, service.Command,
               service.Asset, service.Payable, service.Layer, service.Allocation,
               service.Operation, service.Config, service.Location,
               service.DailyBalance, service.JournalLocation,
               service.InventorySummary, service.RollupState)
    protected = {cls.__tablename__ for cls in classes}
    service.protected_tables = frozenset(protected)
    mutable_columns = {
        service.Asset: {'accumulated_minor', 'status', 'last_depreciation_date'},
        service.Payable: {'balance_minor'},
        service.Layer: {'remaining', 'remaining_minor'},
        service.Allocation: {'returned', 'returned_minor'},
        service.Config: {'locked_through'},
        service.Location: {'name'},
    }
    service._mutable_columns = mutable_columns
    token = object()

    @event.listens_for(Session, 'before_flush')
    def validate_flush(s, context, instances):
        objects = list(s.new) + list(s.dirty) + list(s.deleted)
        relevant = [o for o in objects if isinstance(o, classes)]
        if not relevant:
            return
        active = service if has_app_context() and current_app.extensions.get('accounting') is service else None
        pending_lines, pending_layers = [], []
        for obj in relevant:
            if obj in s.deleted:
                raise AccountingError('Accounting records cannot be deleted', 409)
            if obj in s.new:
                if active is None or getattr(obj, '_accounting_insert_token', None) is not active._insert_token:
                    raise AccountingError('Accounting records must be created through the accounting service', 409)
                if isinstance(obj, service.Line) and obj.journal not in s.new:
                    raise AccountingError('Cannot append lines to an existing journal', 409)
                if isinstance(obj, service.Line):
                    pending_lines.append(obj)
                elif isinstance(obj, service.Layer):
                    pending_layers.append(obj)
            elif s.is_modified(obj, include_collections=False):
                raise AccountingError('Accounting records cannot be changed outside an authorized operation', 409)
        # Only ORM flush INSERTs are authorized. Bulk SQL cannot enter this path.
        connection = s.connection()
        connection.info['_accounting_insert_tables'] = protected
        s.info['_accounting_guard_connection'] = connection
        if pending_lines:
            s.info.setdefault('_acc_new_lines', []).extend(pending_lines)
        if pending_layers:
            s.info.setdefault('_acc_new_layers', []).extend(pending_layers)

    @event.listens_for(Session, 'after_flush_postexec')
    def after_flush(s, context):
        connection = s.info.pop('_accounting_guard_connection', None)
        new_lines = s.info.pop('_acc_new_lines', [])
        new_layers = s.info.pop('_acc_new_layers', [])
        try:
            if connection is not None and not connection.closed and (new_lines or new_layers):
                service._apply_flush_rollups(connection, new_lines, new_layers)
        finally:
            if connection is not None and not connection.closed:
                connection.info.pop('_accounting_insert_tables', None)

    @event.listens_for(Session, 'after_commit')
    @event.listens_for(Session, 'after_rollback')
    def clear_config_cache(session):
        session.info.pop('_accounting_config_missing', None)
        session.info.pop('_acc_new_lines', None)
        session.info.pop('_acc_new_layers', None)

    @event.listens_for(service.Document, 'after_insert')
    def number_document(mapper, connection, target):
        prefix = {'sales': 'SI', 'sales-return': 'SR', 'purchase': 'PI', 'purchase-return': 'PR'}[target.kind]
        number = f'{prefix}-{target.id:08d}'
        connection.execute(service.Document.__table__.update().where(service.Document.id == target.id).values(
            number=number).execution_options(_accounting_guard_token=token))
        attributes.set_committed_value(target, 'number', number)

    with service.app.app_context():
        engine = db.engine

    @event.listens_for(engine, 'rollback')
    @event.listens_for(engine, 'commit')
    def clear_connection(connection):
        connection.info.pop('_accounting_insert_tables', None)

    @event.listens_for(engine, 'before_cursor_execute')
    def guard_sql(connection, cursor, statement, parameters, context, executemany):
        if (context.execution_options.get('_accounting_guard_token') is service._mutation_token
                or context.execution_options.get('_accounting_guard_token') is token):
            return
        compiled = getattr(context, 'compiled', None)
        obj = getattr(compiled, 'statement', None)
        table = getattr(getattr(obj, 'table', None), 'name', None)
        if table in protected and getattr(obj, 'is_insert', False):
            if table in connection.info.get('_accounting_insert_tables', ()):
                return
            raise AccountingError('Bulk inserts into accounting records are prohibited', 409)
        if table in protected and (getattr(obj, 'is_update', False) or getattr(obj, 'is_delete', False)):
            raise AccountingError('Accounting records are immutable', 409)
        # Catch textual/driver SQL too, including CTE and REPLACE writes. Strip
        # comments and string literals; DDL (including test drop_all) is untouched.
        sql = re.sub(r"'(?:''|[^'])*'|/\*[\s\S]*?\*/|--[^\r\n]*", ' ', statement).lower()
        if re.search(r'\b(insert|update|delete|replace)\b', sql) and any(
                re.search(r'\b' + name + r'\b', sql) for name in protected):
            if table in protected and getattr(obj, 'is_insert', False):
                return
            raise AccountingError('Direct accounting record writes are prohibited', 409)


def _register_routes(service):
    s, db = service, service.db
    bp = Blueprint('accounting', __name__, url_prefix='/api/accounting')
    authorize = s.ns.get('accounting_access_required') or s.ns['manager_or_boss_required']

    def route(path, methods=('GET',), setup=False):
        def decorate(fn):
            @wraps(fn)
            @authorize
            def wrapped(*args, **kwargs):
                try:
                    if not setup:
                        s.require_config()
                    return fn(*args, **kwargs)
                except AccountingError:
                    db.session.rollback()
                    raise
                except IntegrityError:
                    db.session.rollback()
                    raise AccountingError('Duplicate reference or conflicting accounting record', 409) from None
                except OperationalError:
                    db.session.rollback()
                    raise AccountingError(
                        'Accounting database is busy or unavailable; retry the same key',
                        409, retryable=True) from None
                except Exception:
                    db.session.rollback()
                    raise
            bp.add_url_rule(path, fn.__name__, wrapped, methods=list(methods))
            return wrapped
        return decorate

    @bp.after_request
    def no_store(response):
        response.headers['Cache-Control'] = 'no-store'
        return response

    def payload(required, optional=()):
        if request.content_length and request.content_length > 1_000_000:
            raise AccountingError('Request is too large', 413)
        return _shape(request.get_json(silent=True), required, optional)

    def query_fields(allowed):
        identity_fields = {'pos_user_id', 'pos_role', 'pos_branch_id'}
        if (set(request.args) - set(allowed) - identity_fields
                or any(len(request.args.getlist(k)) != 1 for k in request.args)):
            raise AccountingError('Invalid or repeated query parameters')

    def location_filter():
        value = request.args.get('location_id')
        if value in (None, ''):
            return None
        if not re.fullmatch(r'[1-9][0-9]{0,9}', value):
            raise AccountingError('Location must be a positive integer')
        return s.require_location(int(value)).id

    def exact_id_term(term):
        cleaned = term[1:] if term.startswith('#') else term
        if re.fullmatch(r'[1-9][0-9]{0,9}', cleaned):
            return int(cleaned)
        return None

    def scoped(query, model, location_id):
        return query.filter(model.location_id == location_id) if location_id is not None else query

    def positive_money(value):
        result = parse_money(value)
        if not result:
            raise AccountingError('Amount must be greater than zero')
        return result

    def cash_account(value):
        if value not in ('CASH', 'BANK'):
            raise AccountingError('Payment account must be CASH or BANK')
        return value

    def expense_account(value):
        if not isinstance(value, str) or value not in ACCOUNTS or ACCOUNTS[value]['type'] != 'expense' or ACCOUNTS[value]['control']:
            raise AccountingError('Choose a non-control expense account')
        return value

    def lines(location_id, *entries):
        return [dict(location_id=location_id, account_code=code, amount_minor=amount,
                     reference=reference) for code, amount, reference in entries if amount]

    def command(action, data, operation, natural_key=None, setup=False):
        key = natural_key if natural_key is not None else _string(data.get('key'), 'Idempotency key', 128)
        receipt_key = f'{action}:{key}'
        fingerprint = hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False,
                                                separators=(',', ':')).encode()).hexdigest()
        s.write_lock()
        # Authentication session may have become stale since the decorator ran.
        if 'User' in s.ns:
            actor = db.session.get(s.ns['User'], session.get('user_id'))
            if actor is None or actor.role not in ('manager', 'boss', 'accounting'):
                raise AccountingError('Manager, boss, or accounting access required', 403)
        if not setup:
            s.require_config()
        previous = s.Command.query.filter_by(key=receipt_key).first()
        if previous:
            if previous.fingerprint != fingerprint:
                raise AccountingError('Idempotency key was already used for a different request', 409)
            result = dict(previous.response, replayed=True)
            db.session.rollback()
            return jsonify(result)
        result = operation()
        if isinstance(result, s.Journal):
            result = {'journal': s.journal_dict(result)}
        elif isinstance(result, s.Document):
            result = {'document': s.document_dict(result, True)}
        if not isinstance(result, dict):
            raise AccountingError('Accounting operation returned an invalid response', 500)
        result = dict(result, success=True)
        s._add_immutable(s.Command(key=receipt_key, fingerprint=fingerprint, response=result))
        db.session.commit()
        return jsonify(result)

    @route('/status', setup=True)
    def status():
        query_fields(())
        config = s.config()
        actor = db.session.get(s.ns['User'], session.get('user_id')) if 'User' in s.ns else None
        return jsonify(configured=config is not None, currency=config.currency if config else s.ns['get_currency_code'](),
                       today=s.today().isoformat(),
                       start_date=config.start_date.isoformat() if config else None,
                       activated_at=config.activated_at.isoformat() if config else None,
                       locked_through=config.locked_through.isoformat() if config and config.locked_through else None,
                       reactivation_required=False,
                       activation_corrections_supported=config is not None,
                       accounting_reset_allowed=bool(config is not None and actor is not None and actor.role == 'boss'),
                       locations=[dict(id=l.id, branch_id=l.branch_id, kind=l.kind, name=l.name)
                                  for l in s.Location.query.order_by(s.Location.id).all()],
                       accounts=list(ACCOUNTS.values()))

    @route('/opening', setup=True)
    def opening():
        query_fields(())
        return jsonify(s.opening_preview())

    def payment_blocker_dicts(rows):
        branch_ids = {row.branch_id for row in rows if row.branch_id is not None}
        user_ids = {row.user_id for row in rows if row.user_id is not None}
        Branch = s.ns['Branch']
        User = s.ns.get('User')
        branches = dict(
            db.session.query(Branch.id, Branch.name).filter(Branch.id.in_(branch_ids)).all()
        ) if branch_ids else {}
        users = dict(
            db.session.query(User.id, User.username).filter(User.id.in_(user_ids)).all()
        ) if (User is not None and user_ids) else {}
        return [
            dict(id=intent.id, order_id=intent.order_id, transaction_id=intent.transaction_id,
                 amount=intent.amount, currency=intent.currency,
                 branch_id=intent.branch_id, branch=branches.get(intent.branch_id, f'Branch {intent.branch_id}'),
                 user_id=intent.user_id, cashier=users.get(intent.user_id) or f'User {intent.user_id}',
                 created_at=intent.created_at.isoformat() if intent.created_at else None)
            for intent in rows
        ]

    def payment_recovery_actor():
        """Return the persisted actor for installation-wide activation recovery.

        Accounting setup covers every location and activation is blocked by any
        unresolved capture, so managers, bosses and accounting staff
        intentionally see all branches. Never authorize this privileged recovery
        from mutable session role claims.
        """
        model = s.ns.get('User')
        actor = db.session.get(model, session.get('user_id')) if model is not None else None
        if actor is None or actor.role not in ('manager', 'boss', 'accounting'):
            raise AccountingError('Manager, boss, or accounting access required', 403)
        return actor

    @route('/payment-blockers', setup=True)
    def payment_blockers():
        query_fields(('cursor', 'per_page'))
        payment_recovery_actor()
        size = bounded_page_size(AccountingError)
        raw_cursor = decode_cursor(('str', 'str'), AccountingError)
        cursor_pair = None
        if raw_cursor is not None:
            try:
                cursor_pair = (datetime.fromisoformat(raw_cursor[0]), raw_cursor[1])
            except ValueError:
                raise AccountingError('Invalid cursor or changed filters; restart from the first page') from None
        model = s.ns.get('PaymentIntent')
        if model is None:
            rows, has_more = [], False
        else:
            def base():
                return model.query.filter(model.status == 'SUCCESS', model.sale_transaction_id.is_(None))
            rows, has_more = seek_asc_pair(base, model.created_at, model.id, size, cursor_pair)
        serialized = payment_blocker_dicts(rows)
        next_values = [rows[-1].created_at.isoformat(), rows[-1].id] if has_more and rows else None
        return jsonify(
            success=True,
            payments=serialized,
            total=len(serialized),
            truncated=has_more,
            **page_response(serialized, size, has_more, next_values),
        )

    @route('/payment-blockers/<payment_id>/complete', ('POST',), setup=True)
    def complete_payment_blocker(payment_id):
        data = payload(())
        if data:
            raise AccountingError('No values are accepted for payment completion')
        payment_recovery_actor()
        model = s.ns.get('PaymentIntent')
        intent = db.session.get(model, payment_id) if model is not None else None
        if intent is None or intent.status != 'SUCCESS':
            raise AccountingError('Captured payment was not found or is not verified as successful', 404)
        recovery = s.app.extensions.get('payment_recovery', {}).get('complete_intent')
        if recovery is None:
            raise AccountingError('Payment recovery is unavailable. Refresh after the payment service starts.', 503)
        return recovery(intent, manager_recovery=True)

    @route('/setup', ('POST',), setup=True)
    def setup():
        data = payload(('confirm', 'stock_costs_reviewed', 'opening_balances', 'payables'), ('key',))
        if data['confirm'] is not True or data['stock_costs_reviewed'] is not True:
            raise AccountingError('Opening balances and stock costs require explicit review')
        for name in ('opening_balances', 'payables'):
            if not isinstance(data[name], list) or len(data[name]) > 1000:
                raise AccountingError(f'{name} must be a list of at most 1000 items')
        return command('setup', data, lambda: s.activate(data), natural_key='activation', setup=True)

    @route('/activation-corrections', ('POST',))
    def activation_correction():
        data = payload(('key', 'date', 'kind', 'reason'),
                       ('location_id', 'account_code', 'debit', 'credit',
                        'supplier_id', 'reference', 'amount', 'due_date'))

        def perform():
            posting_date = s.validate_date(data['date'])
            reason = _string(data['reason'], 'Correction reason', 600)
            kind = data['kind']
            if kind == 'balance':
                expected = {'key', 'date', 'kind', 'reason', 'location_id', 'account_code', 'debit', 'credit'}
                if set(data) != expected:
                    raise AccountingError('Balance corrections require only location, account, debit and credit')
                location = s.require_location(data['location_id'])
                account = data['account_code']
                if account not in {'CASH', 'BANK', 'TAX_PAYABLE', 'CAPITAL'}:
                    raise AccountingError(
                        'Activation balance corrections are limited to cash, bank, tax payable and capital. '
                        'Correct stock, receivables, purchases and fixed assets in their source workflows.', 409)
                debit, credit = parse_money(data['debit']), parse_money(data['credit'])
                if bool(debit) == bool(credit):
                    raise AccountingError('Enter exactly one nonzero debit or credit')
                amount = debit - credit
                journal = s.post('activation-correction:' + data['key'], 'activation-correction',
                                 posting_date, 'Activation balance correction: ' + reason,
                                 lines(location.id, (account, amount, reason),
                                       ('OPENING_EQUITY', -amount, reason)))
                return dict(kind=kind, start_date=s.config().start_date.isoformat(),
                            journal=s.journal_dict(journal))
            if kind == 'payable':
                expected = {'key', 'date', 'kind', 'reason', 'supplier_id', 'reference', 'amount'}
                if 'due_date' in data:
                    expected.add('due_date')
                if set(data) != expected:
                    raise AccountingError('Payable corrections require only supplier, reference, amount and optional due date')
                central = s.location(None)
                supplier_id = _integer(data['supplier_id'], 'Supplier')
                supplier = db.session.get(s.ns['Supplier'], supplier_id)
                if supplier is None:
                    raise AccountingError('Supplier not found', 404)
                reference = _string(data['reference'], 'Supplier reference', 120)
                amount = positive_money(data['amount'])
                due = s.external_date(data['due_date']) if data.get('due_date') else None
                payable = s.Payable(location_id=central.id, supplier_id=supplier_id,
                                    reference=reference, invoice_date=s.config().start_date,
                                    due_date=due, total_minor=amount, balance_minor=amount,
                                    source_key='activation-correction-payable:' + data['key'])
                s._add_immutable(payable)
                db.session.flush()
                payable_reference = f'payable:{payable.id}'
                journal = s.post('activation-correction:' + data['key'], 'activation-correction',
                                 posting_date, 'Missed activation supplier balance: ' + reason,
                                 lines(central.id, ('OPENING_EQUITY', amount, payable_reference),
                                       ('AP', -amount, payable_reference)))
                return dict(kind=kind, start_date=s.config().start_date.isoformat(),
                            payable=s.payable_dict(payable), journal=s.journal_dict(journal))
            raise AccountingError('Correction kind must be balance or payable')

        return command('activation-correction', data, perform)

    @route('/reset', ('POST',), setup=True)
    def reset_accounting():
        data = payload(('key', 'username', 'password', 'confirmation', 'reason'))
        key = _string(data['key'], 'Reset request key', 128)
        username = _string(data['username'], 'Username', 80)
        password = data['password']
        confirmation = data['confirmation']
        reason = _string(data['reason'], 'Reset reason', 600)
        if not isinstance(password, str) or not 1 <= len(password) <= 1024:
            raise AccountingError('Current account password is required')
        if confirmation != 'DELETE ALL ACCOUNTING':
            raise AccountingError('Type DELETE ALL ACCOUNTING exactly to confirm the reset')

        s.write_lock()
        actor = db.session.get(s.ns['User'], session.get('user_id')) if 'User' in s.ns else None
        if actor is None or actor.role != 'boss':
            raise AccountingError('Only a boss account can reset all accounting data', 403)
        if not hmac.compare_digest(str(actor.username), username):
            raise AccountingError('The confirmation username does not match the signed-in account', 403)
        verifier = s.ns.get('verify_password_hash')
        if verifier is None or not verifier(getattr(actor, 'password', None), password):
            raise AccountingError('Current account password is incorrect', 403)
        config = s.config()
        if config is None:
            db.session.rollback()
            return jsonify(success=True, configured=False, reset=True, replayed=True,
                           message='Accounting is already unconfigured. No additional data was deleted.')

        models = (s.Allocation, s.Layer, s.Line, s.Journal, s.Document, s.Command,
                  s.Asset, s.Payable, s.Operation, s.Location, s.Config)
        counts = {model.__tablename__: db.session.query(func.count()).select_from(model).scalar()
                  for model in models}
        totals = {
            'journal_debits': money(int(db.session.query(func.coalesce(func.sum(s.Line.amount_minor), 0)).filter(
                s.Line.amount_minor > 0).scalar() or 0)),
            'journal_credits': money(int(-db.session.query(func.coalesce(func.sum(s.Line.amount_minor), 0)).filter(
                s.Line.amount_minor < 0).scalar() or 0)),
            'document_total': money(int(db.session.query(func.coalesce(func.sum(s.Document.total_minor), 0)).scalar() or 0)),
            'payable_total': money(int(db.session.query(func.coalesce(func.sum(s.Payable.total_minor), 0)).scalar() or 0)),
            'payable_balance': money(int(db.session.query(func.coalesce(func.sum(s.Payable.balance_minor), 0)).scalar() or 0)),
            'fifo_remaining_value': money(int(db.session.query(func.coalesce(func.sum(s.Layer.remaining_minor), 0)).scalar() or 0)),
            'fifo_remaining_quantity': int(db.session.query(func.coalesce(func.sum(s.Layer.remaining), 0)).scalar() or 0),
        }
        digest = hashlib.sha256()
        for model in models:
            table = model.__table__
            digest.update((table.name + '\n').encode())
            statement = select(*table.columns)
            primary_key = list(table.primary_key.columns)
            if primary_key:
                statement = statement.order_by(*primary_key)
            for row in db.session.execute(statement).yield_per(500):
                values = []
                for value in row:
                    if isinstance(value, (Date, datetime)):
                        value = value.isoformat()
                    elif isinstance(value, bytes):
                        value = value.hex()
                    values.append(value)
                digest.update(json.dumps(values, sort_keys=True, default=str,
                                         separators=(',', ':')).encode())
                digest.update(b'\n')

        audit = s.ns.get('record_audit_event')
        if audit is None:
            raise AccountingError('System audit logging is unavailable; accounting was not reset', 503)
        audit_row = audit('Accounting', 'reset', 'AccountingLedger', entity_id=key,
                          entity_label='Complete accounting ledger',
                          summary=f'Boss {actor.username} reset all accounting configuration and ledger data.',
                          actor={'user_id': actor.id, 'username': actor.username,
                                 'role': actor.role, 'branch_id': getattr(actor, 'branch_id', None)},
                          changes={
                              'reason': reason,
                              'prior_activation': {
                                  'currency': config.currency,
                                  'start_date': config.start_date.isoformat(),
                                  'activated_at': config.activated_at.isoformat(),
                                  'locked_through': config.locked_through.isoformat() if config.locked_through else None,
                              },
                              'deleted_record_counts': counts,
                              'deleted_totals': totals,
                              'ledger_sha256': digest.hexdigest(),
                              'reset_request_key': key,
                          })
        if audit_row is None:
            raise AccountingError('System audit logging is unavailable; accounting was not reset', 503)

        db.session.info['_accounting_setup'] = True
        options = {'_accounting_guard_token': s._mutation_token}
        connection = db.session.connection()
        for model in (s.DailyBalance, s.JournalLocation, s.InventorySummary, s.RollupState,
                      s.Allocation, s.Layer, s.Line):
            connection.execute(model.__table__.delete().execution_options(**options))
        connection.execute(s.Journal.__table__.delete().where(
            s.Journal.reversal_of.isnot(None)).execution_options(**options))
        connection.execute(s.Journal.__table__.delete().execution_options(**options))
        for model in (s.Document, s.Command, s.Asset, s.Payable, s.Operation,
                      s.Location, s.Config):
            connection.execute(model.__table__.delete().execution_options(**options))
        db.session.commit()
        return jsonify(success=True, configured=False, reset=True,
                       message='All accounting configuration and ledger data were deleted. The audit reset record was retained.')

    def journals_result(expenses=False):
        allowed = ('location_id', 'cursor', 'per_page', 'start', 'end', 'q')
        if not expenses:
            allowed += ('include_lines',)
        query_fields(allowed)
        location_id = location_filter()
        size = bounded_page_size(AccountingError)
        q = search_query(AccountingError)
        include_lines = (not expenses) and (request.args.get('include_lines') == 'true')
        start = s.external_date(request.args['start']) if request.args.get('start') else None
        end = s.external_date(request.args['end']) if request.args.get('end') else None
        if start and end and start > end:
            raise AccountingError('Start date must not follow end date')

        journal_cols = (s.Journal.id, s.Journal.date, s.Journal.memo, s.Journal.job,
                        s.Journal.source_type, s.Journal.source_key, s.Journal.currency,
                        s.Journal.reversal_of)

        def fetch_headers_by_ids(ordered_ids):
            if not ordered_ids:
                return []
            by_id = {
                row.id: row
                for row in db.session.query(*journal_cols).filter(s.Journal.id.in_(ordered_ids)).all()
            }
            return [by_id[jid] for jid in ordered_ids if jid in by_id]

        exact_id = exact_id_term(q) if q else None
        if exact_id is not None:
            decode_cursor(('int',), AccountingError)
            hq = db.session.query(*journal_cols).filter(s.Journal.id == exact_id)
            if expenses:
                hq = hq.filter(s.Journal.source_type == 'expense')
            if start:
                hq = hq.filter(s.Journal.date >= start)
            if end:
                hq = hq.filter(s.Journal.date <= end)
            if location_id is not None:
                s.ensure_rollups_synced(commit=False)
                hq = hq.join(
                    s.JournalLocation,
                    (s.JournalLocation.journal_id == s.Journal.id)
                    & (s.JournalLocation.location_id == location_id),
                )
            headers = hq.limit(1).all()
            has_more, next_values = False, None
        elif q:
            cursor_pair = decode_cursor(('str', 'int'), AccountingError)
            pattern = prefix_pattern(q)
            if location_id is not None:
                s.ensure_rollups_synced(commit=False)

            def base_prefix():
                query = db.session.query(*journal_cols)
                if expenses:
                    query = query.filter(s.Journal.source_type == 'expense')
                if start:
                    query = query.filter(s.Journal.date >= start)
                if end:
                    query = query.filter(s.Journal.date <= end)
                if location_id is not None:
                    query = query.join(
                        s.JournalLocation,
                        (s.JournalLocation.journal_id == s.Journal.id)
                        & (s.JournalLocation.location_id == location_id),
                    )
                return query

            headers, has_more = seek_prefix_asc(
                base_prefix, s.Journal.memo, s.Journal.id, pattern, size, cursor_pair,
            )
            next_values = [headers[-1].memo, headers[-1].id] if has_more and headers else None
        else:
            cursor_pair = decode_cursor(('date', 'int'), AccountingError)
            if location_id is not None:
                s.ensure_rollups_synced(commit=False)

                def base_jloc():
                    query = db.session.query(s.JournalLocation.date, s.JournalLocation.journal_id).filter(
                        s.JournalLocation.location_id == location_id
                    )
                    if expenses:
                        query = query.filter(s.JournalLocation.source_type == 'expense')
                    return query

                pairs, has_more = seek_desc_pair(
                    base_jloc, s.JournalLocation.date, s.JournalLocation.journal_id,
                    size, cursor_pair, min_primary=start, max_primary=end,
                )
                headers = fetch_headers_by_ids([row[1] for row in pairs])
                next_values = [pairs[-1][0], pairs[-1][1]] if has_more and pairs else None
            else:
                def base_journal():
                    query = db.session.query(*journal_cols)
                    if expenses:
                        query = query.filter(s.Journal.source_type == 'expense')
                    return query

                headers, has_more = seek_desc_pair(
                    base_journal, s.Journal.date, s.Journal.id,
                    size, cursor_pair, min_primary=start, max_primary=end,
                )
                next_values = [headers[-1].date, headers[-1].id] if has_more and headers else None

        ids = [row.id for row in headers]
        reversals = dict(
            db.session.query(s.Journal.reversal_of, s.Journal.id)
            .filter(s.Journal.reversal_of.in_(ids)).all()
        ) if ids else {}
        if expenses:
            lines_by_journal = defaultdict(list)
            loc_ids_exp = set()
            if ids:
                line_q = db.session.query(
                    s.Line.journal_id, s.Line.location_id, s.Line.account_code,
                    s.Line.amount_minor, s.Line.reference, s.Line.job,
                ).filter(s.Line.journal_id.in_(ids))
                if location_id is not None:
                    line_q = line_q.filter(s.Line.location_id == location_id)
                for jid, loc_id, code, amt, ref, ljob in line_q.order_by(s.Line.journal_id, s.Line.id).all():
                    lines_by_journal[jid].append((loc_id, code, amt, ref, ljob))
                    loc_ids_exp.add(loc_id)
            loc_names_exp = dict(
                db.session.query(s.Location.id, s.Location.name)
                .filter(s.Location.id.in_(loc_ids_exp)).all()
            ) if loc_ids_exp else {}
            items = []
            for row in headers:
                jlines = lines_by_journal.get(row.id, ())
                expense = next((l for l in jlines if l[1] not in ('CASH', 'BANK')), None)
                payment = next((l for l in jlines if l[1] in ('CASH', 'BANK')), None)
                payee, separator, description = row.memo.partition(': ')
                amt_minor = abs(int(expense[2])) if expense else 0
                exp_loc_id = expense[0] if expense else None
                exp_job = (expense[4] if expense else None) or row.job
                items.append(dict(
                    id=row.id, date=row.date.isoformat(), memo=row.memo,
                    job=exp_job,
                    source_type=row.source_type, source_key=row.source_key,
                    currency=row.currency, reversal_of=row.reversal_of,
                    reversed_by=reversals.get(row.id),
                    payee=payee, description=description if separator else '',
                    account_code=expense[1] if expense else None,
                    paid_from=payment[1] if payment else None,
                    amount=money(amt_minor),
                    location_id=exp_loc_id,
                    location_name=loc_names_exp.get(exp_loc_id, f'Location {exp_loc_id}') if exp_loc_id is not None else None,
                ))
            return jsonify(page_response(items, size, has_more, next_values))

        line_counts = {}
        if ids:
            count_q = db.session.query(s.Line.journal_id, func.count(s.Line.id)).filter(s.Line.journal_id.in_(ids))
            if location_id is not None:
                count_q = count_q.filter(s.Line.location_id == location_id)
            line_counts = dict(count_q.group_by(s.Line.journal_id).all())

        lines_map = defaultdict(list)
        if include_lines and ids:
            header_jobs = {row.id: row.job for row in headers}
            line_q = db.session.query(
                s.Line.journal_id, s.Line.location_id, s.Line.account_code,
                s.Line.amount_minor, s.Line.reference, s.Line.job,
            ).filter(s.Line.journal_id.in_(ids))
            if location_id is not None:
                line_q = line_q.filter(s.Line.location_id == location_id)
            for jid, loc_id, code, amt, ref, ljob in line_q.order_by(s.Line.journal_id, s.Line.id).all():
                lines_map[jid].append(dict(
                    location_id=loc_id, account_code=code,
                    debit=money(max(amt, 0)), credit=money(max(-amt, 0)),
                    reference=ref, job=ljob or header_jobs.get(jid),
                ))

        items = []
        for row in headers:
            entry = dict(
                id=row.id, date=row.date.isoformat(), memo=row.memo,
                job=row.job,
                source_type=row.source_type, source_key=row.source_key,
                currency=row.currency, reversal_of=row.reversal_of,
                reversed_by=reversals.get(row.id),
                line_count=int(line_counts.get(row.id, 0)),
            )
            if include_lines:
                entry['lines'] = lines_map.get(row.id, [])
            items.append(entry)
        return jsonify(page_response(items, size, has_more, next_values))

    @route('/journals')
    def journals():
        return journals_result()

    @route('/journals/<int:journal_id>/lines')
    def journal_lines(journal_id):
        query_fields(('location_id', 'cursor', 'per_page'))
        exists = db.session.query(s.Journal.id, s.Journal.job).filter(s.Journal.id == journal_id).first()
        if exists is None:
            raise AccountingError('Journal not found', 404)
        location_id = location_filter()
        size = bounded_page_size(AccountingError)
        cursor_tuple = decode_cursor(('int',), AccountingError)
        cursor_id = cursor_tuple[0] if cursor_tuple else None
        query = db.session.query(
            s.Line.id, s.Line.location_id, s.Line.account_code,
            s.Line.amount_minor, s.Line.reference, s.Line.job,
        ).filter(s.Line.journal_id == journal_id)
        if location_id is not None:
            query = query.filter(s.Line.location_id == location_id)
        rows, has_more = seek_asc_id(query, s.Line.id, size, cursor_id)
        items = [
            dict(id=row.id, location_id=row.location_id, account_code=row.account_code,
                 debit=money(max(row.amount_minor, 0)), credit=money(max(-row.amount_minor, 0)),
                 reference=row.reference, job=row.job or exists.job)
            for row in rows
        ]
        next_values = [rows[-1].id] if has_more and rows else None
        return jsonify(page_response(items, size, has_more, next_values, journal_id=journal_id))

    VOUCHER_PREFIXES = {
        'sale': 'SI',
        'sales-return': 'SR',
        'purchase-invoice': 'PI',
        'purchase-return': 'PR',
        'supplier-payment': 'PV',
        'supplier-bill': 'SB',
        'collection': 'OR',
        'expense': 'EX',
        'manual': 'JV',
        'reversal': 'RV',
        'receipt': 'GR',
        'transfer': 'TR',
        'stock-adjustment': 'SA',
        'asset-acquisition': 'FA',
        'asset-depreciation': 'DP',
        'asset-disposal': 'AD',
        'opening': 'OB',
        'activation-correction': 'AC',
    }

    def voucher_ref_for(source_type, journal_id, doc_number=None):
        if doc_number:
            return doc_number
        prefix = VOUCHER_PREFIXES.get(source_type, 'JV')
        return f'{prefix}-{journal_id:06d}'

    @route('/double-entry')
    def double_entry():
        query_fields(('voucher_type', 'voucher_id', 'cursor', 'per_page'))
        voucher_type = (request.args.get('voucher_type') or '').strip()
        if voucher_type not in ('journal', 'expense', 'invoice', 'payable', 'receivable', 'asset'):
            raise AccountingError('Invalid voucher type')
        raw_id = (request.args.get('voucher_id') or '').strip()
        if not re.fullmatch(r'[1-9][0-9]{0,9}', raw_id):
            raise AccountingError('Voucher ID must be a positive integer')
        voucher_id = int(raw_id)
        size = bounded_page_size(AccountingError)
        cursor_tuple = decode_cursor(('int',), AccountingError)
        cursor_id = cursor_tuple[0] if cursor_tuple else None
        if cursor_id is not None and voucher_type not in ('journal', 'expense', 'invoice'):
            raise AccountingError('Open the individual journal to paginate its lines')

        config = s.require_config()
        currency = config.currency
        journal_cols = (
            s.Journal.id, s.Journal.date, s.Journal.memo, s.Journal.job, s.Journal.source_type,
            s.Journal.source_key, s.Journal.currency, s.Journal.reversal_of,
        )
        max_voucher_journals = 50
        has_more_entries = False
        highlight_reference = None
        voucher_meta = None
        headers = []
        note = None

        if voucher_type in ('journal', 'expense'):
            hq = db.session.query(*journal_cols).filter(s.Journal.id == voucher_id)
            if voucher_type == 'expense':
                hq = hq.filter(s.Journal.source_type == 'expense')
            row = hq.first()
            if row is None:
                raise AccountingError(
                    'Expense voucher not found' if voucher_type == 'expense' else 'Journal not found', 404
                )
            headers = [row]
            if voucher_type == 'expense':
                payee, sep, desc = row.memo.partition(': ')
                subtitle = f'{payee} — {desc}' if sep else row.memo
                title = f'Expense #{row.id}'
            else:
                subtitle = row.memo
                title = f'Journal #{row.id}'
            voucher_meta = dict(
                type=voucher_type, id=row.id,
                ref=voucher_ref_for(row.source_type, row.id),
                title=title, subtitle=subtitle,
                date=row.date.isoformat(), currency=row.currency,
            )
        elif voucher_type == 'invoice':
            doc = get_document(voucher_id)
            snap = doc.snapshot if isinstance(doc.snapshot, dict) else {}
            party = None
            if isinstance(snap.get('customer'), dict) and snap['customer'].get('name'):
                party = snap['customer']['name']
            elif snap.get('supplier_name'):
                party = snap['supplier_name']
            parts = [p for p in (
                party,
                snap.get('supplier_reference') or snap.get('transaction_id') or snap.get('workflow_id'),
                f'Total {money(doc.total_minor)} {currency}',
            ) if p]
            row = db.session.query(*journal_cols).filter(s.Journal.source_key == doc.source_key).first()
            if row is not None:
                headers = [row]
            else:
                note = 'No ledger entries were posted for this zero-amount document.'
            voucher_meta = dict(
                type='invoice', id=doc.id,
                ref=doc.number or f'DOC-{doc.id:06d}',
                title=f'{doc.number or f"Document #{doc.id}"} · {doc.kind.replace("-", " ").title()}',
                subtitle=' · '.join(parts),
                date=doc.date.isoformat(), currency=currency,
            )
        elif voucher_type == 'payable':
            payable = db.session.get(s.Payable, voucher_id)
            if payable is None:
                raise AccountingError('Payable not found', 404)
            supplier = db.session.get(s.ns['Supplier'], payable.supplier_id)
            supplier_name = supplier.name if supplier else 'Deleted supplier'
            highlight_reference = f'payable:{payable.id}'
            jids = {
                jid for (jid,) in db.session.query(s.Line.journal_id).filter(
                    s.Line.account_code.in_(('AP', 'CASH', 'BANK')),
                    s.Line.reference == highlight_reference,
                ).group_by(s.Line.journal_id).order_by(s.Line.journal_id.asc()).limit(max_voucher_journals + 1).all()
            }
            if payable.source_key:
                src_row = db.session.query(s.Journal.id).filter(s.Journal.source_key == payable.source_key).first()
                if src_row is not None:
                    jids.add(src_row[0])
            if jids:
                all_headers = db.session.query(*journal_cols).filter(
                    s.Journal.id.in_(jids)
                ).order_by(s.Journal.date.asc(), s.Journal.id.asc()).limit(max_voucher_journals + 1).all()
                has_more_entries = len(all_headers) > max_voucher_journals
                headers = all_headers[:max_voucher_journals]
            else:
                note = 'No ledger entries were found for this supplier payable.'
            voucher_meta = dict(
                type='payable', id=payable.id,
                ref=payable.reference,
                title=f'Supplier Bill · {payable.reference}',
                subtitle=f'{supplier_name} · Total {money(payable.total_minor)} · Balance {money(payable.balance_minor)}',
                date=payable.invoice_date.isoformat(), currency=currency,
            )
        elif voucher_type == 'receivable':
            Debt, Customer = s.ns['Debt'], s.ns['Customer']
            debt = db.session.get(Debt, voucher_id)
            if debt is None:
                raise AccountingError('Receivable not found', 404)
            customer = db.session.get(Customer, debt.customer_id) if debt.customer_id else None
            customer_name = customer.name if customer else 'Deleted customer'
            highlight_reference = f'debt:{debt.id}'
            jids = {
                jid for (jid,) in db.session.query(s.Line.journal_id).filter(
                    s.Line.account_code == 'AR',
                    s.Line.reference == highlight_reference,
                ).group_by(s.Line.journal_id).order_by(s.Line.journal_id.asc()).limit(max_voucher_journals + 1).all()
            }
            if getattr(debt, 'sale_id', None):
                src_row = db.session.query(s.Journal.id).filter(
                    s.Journal.source_key == f'sale:{debt.sale_id}'
                ).first()
                if src_row is not None:
                    jids.add(src_row[0])
            if jids:
                all_headers = db.session.query(*journal_cols).filter(
                    s.Journal.id.in_(jids)
                ).order_by(s.Journal.date.asc(), s.Journal.id.asc()).limit(max_voucher_journals + 1).all()
                has_more_entries = len(all_headers) > max_voucher_journals
                headers = all_headers[:max_voucher_journals]
            else:
                note = 'No ledger entries were found for this customer receivable.'
            raw_debt_date = getattr(debt, 'date', None)
            debt_date_str = raw_debt_date.date().isoformat() if isinstance(raw_debt_date, datetime) else (
                raw_debt_date.isoformat() if raw_debt_date else None
            )
            voucher_meta = dict(
                type='receivable', id=debt.id,
                ref=f'AR-{debt.id:06d}',
                title=f'Receivable #{debt.id} · {customer_name}',
                subtitle=(
                    f'{f"Sale #{debt.sale_id} · " if getattr(debt, "sale_id", None) else ""}'
                    f'Original {money(stored_money(debt.amount))} · Balance {money(stored_money(debt.balance))}'
                ),
                date=debt_date_str, currency=currency,
            )
        else:  # asset
            asset = db.session.get(s.Asset, voucher_id)
            if asset is None:
                raise AccountingError('Asset not found', 404)
            highlight_reference = f'asset:{asset.id}'
            jids = {
                jid for (jid,) in db.session.query(s.Line.journal_id).filter(
                    s.Line.account_code.in_(('FIXED_ASSETS', 'ACCUM_DEPR')),
                    s.Line.reference == highlight_reference,
                ).group_by(s.Line.journal_id).order_by(s.Line.journal_id.asc()).limit(max_voucher_journals + 1).all()
            }
            if jids:
                all_headers = db.session.query(*journal_cols).filter(
                    s.Journal.id.in_(jids)
                ).order_by(s.Journal.date.asc(), s.Journal.id.asc()).limit(max_voucher_journals + 1).all()
                has_more_entries = len(all_headers) > max_voucher_journals
                headers = all_headers[:max_voucher_journals]
            else:
                note = 'No ledger entries were found for this fixed asset.'
            carrying = 0 if asset.status == 'disposed' else asset.cost_minor - asset.accumulated_minor
            voucher_meta = dict(
                type='asset', id=asset.id,
                ref=f'FA-{asset.id:06d}',
                title=f'Fixed Asset · {asset.name}',
                subtitle=f'{asset.category} · Cost {money(asset.cost_minor)} · Carrying {money(carrying)}',
                date=asset.acquired_on.isoformat(), currency=currency,
            )

        journal_ids = [h.id for h in headers]
        source_keys = [h.source_key for h in headers if h.source_key]
        doc_numbers = dict(
            db.session.query(s.Document.source_key, s.Document.number)
            .filter(s.Document.source_key.in_(source_keys)).all()
        ) if source_keys else {}
        reversals = dict(
            db.session.query(s.Journal.reversal_of, s.Journal.id)
            .filter(s.Journal.reversal_of.in_(journal_ids)).all()
        ) if journal_ids else {}

        if voucher_type == 'journal' and headers and doc_numbers.get(headers[0].source_key):
            voucher_meta['ref'] = doc_numbers[headers[0].source_key]

        totals_by_journal = {}
        if journal_ids:
            agg_rows = db.session.query(
                s.Line.journal_id,
                func.coalesce(func.sum(case((s.Line.amount_minor > 0, s.Line.amount_minor), else_=0)), 0),
                func.coalesce(func.sum(case((s.Line.amount_minor < 0, -s.Line.amount_minor), else_=0)), 0),
                func.count(s.Line.id),
            ).filter(s.Line.journal_id.in_(journal_ids)).group_by(s.Line.journal_id).all()
            for jid, deb_sum, cred_sum, lcnt in agg_rows:
                totals_by_journal[jid] = (int(deb_sum or 0), int(cred_sum or 0), int(lcnt or 0))

        raw_lines_by_journal = defaultdict(list)
        line_meta_by_journal = {}
        if len(headers) == 1:
            jid = headers[0].id
            lq = db.session.query(
                s.Line.id, s.Line.journal_id, s.Line.location_id, s.Line.account_code,
                s.Line.amount_minor, s.Line.reference, s.Line.job,
            ).filter(s.Line.journal_id == jid)
            lrows, has_more_lines = seek_asc_id(lq, s.Line.id, size, cursor_id)
            raw_lines_by_journal[jid] = lrows
            next_line_cursor = (
                encode_cursor([lrows[-1].id])
                if (has_more_lines and lrows and voucher_type in ('journal', 'expense', 'invoice'))
                else None
            )
            line_meta_by_journal[jid] = (bool(has_more_lines), next_line_cursor)
        elif headers:
            total_line_count = sum(totals_by_journal.get(h.id, (0, 0, 0))[2] for h in headers)
            if total_line_count <= size:
                all_lrows = db.session.query(
                    s.Line.id, s.Line.journal_id, s.Line.location_id, s.Line.account_code,
                    s.Line.amount_minor, s.Line.reference, s.Line.job,
                ).filter(s.Line.journal_id.in_(journal_ids)).order_by(s.Line.journal_id.asc(), s.Line.id.asc()).all()
                for row in all_lrows:
                    raw_lines_by_journal[row.journal_id].append(row)
                for h in headers:
                    line_meta_by_journal[h.id] = (False, None)
            else:
                for h in headers:
                    lq = db.session.query(
                        s.Line.id, s.Line.journal_id, s.Line.location_id, s.Line.account_code,
                        s.Line.amount_minor, s.Line.reference, s.Line.job,
                    ).filter(s.Line.journal_id == h.id)
                    lrows, has_more_lines = seek_asc_id(lq, s.Line.id, size, None)
                    raw_lines_by_journal[h.id] = lrows
                    line_meta_by_journal[h.id] = (bool(has_more_lines), None)

        loc_ids = {
            row.location_id
            for rows_list in raw_lines_by_journal.values()
            for row in rows_list
        }
        locations_map = dict(
            db.session.query(s.Location.id, s.Location.name)
            .filter(s.Location.id.in_(loc_ids)).all()
        ) if loc_ids else {}

        entries = []
        grand_debit = 0
        grand_credit = 0
        for h in headers:
            ref = voucher_ref_for(h.source_type, h.id, doc_numbers.get(h.source_key))
            deb_minor, cred_minor, lcnt = totals_by_journal.get(h.id, (0, 0, 0))
            grand_debit += deb_minor
            grand_credit += cred_minor
            has_more_lines, next_line_cursor = line_meta_by_journal.get(h.id, (False, None))
            serialized_lines = []
            for row in raw_lines_by_journal.get(h.id, ()):
                acct = ACCOUNTS.get(row.account_code, {})
                amt = int(row.amount_minor)
                serialized_lines.append(dict(
                    id=row.id,
                    ref=ref,
                    location_id=row.location_id,
                    location_name=locations_map.get(row.location_id, f'Location {row.location_id}'),
                    account_code=row.account_code,
                    account_name=acct.get('name', row.account_code),
                    account_type=acct.get('type', 'other'),
                    description=h.memo,
                    reference=row.reference,
                    job=row.job or h.job,
                    debit=money(max(amt, 0)),
                    credit=money(max(-amt, 0)),
                    side='debit' if amt > 0 else 'credit',
                    matched=bool(highlight_reference and row.reference == highlight_reference),
                ))
            entries.append(dict(
                journal_id=h.id,
                ref=ref,
                date=h.date.isoformat(),
                source_type=h.source_type,
                source_key=h.source_key,
                memo=h.memo,
                job=h.job,
                currency=h.currency,
                reversal_of=h.reversal_of,
                reversed_by=reversals.get(h.id),
                line_count=lcnt,
                total_debit=money(deb_minor),
                total_credit=money(cred_minor),
                balanced=(deb_minor == cred_minor),
                has_more_lines=has_more_lines,
                next_line_cursor=next_line_cursor,
                lines=serialized_lines,
            ))

        return jsonify(
            success=True,
            voucher=voucher_meta,
            entries=entries,
            total_debit=money(grand_debit),
            total_credit=money(grand_credit),
            balanced=(grand_debit == grand_credit),
            has_more_entries=has_more_entries,
            per_page=size,
            note=note,
        )

    @route('/journals', ('POST',))
    def create_journal():
        data = payload(('key', 'date', 'memo', 'lines'), ('job',))
        def perform():
            if not isinstance(data['lines'], list) or not 2 <= len(data['lines']) <= 1000:
                raise AccountingError('A journal requires 2–1000 lines')
            header_job = _string(data['job'], 'Job', 200, empty=True) or None if data.get('job') is not None else None
            values = []
            for row in data['lines']:
                _shape(row, ('location_id', 'account_code', 'debit', 'credit'), ('reference', 'job'))
                loc = s.require_location(row['location_id'], active=True)
                code = row['account_code']
                if not isinstance(code, str) or code not in ACCOUNTS or ACCOUNTS[code]['control']:
                    raise AccountingError('Manual journals cannot use control, opening or interbranch accounts')
                debit, credit = parse_money(row['debit']), parse_money(row['credit'])
                if bool(debit) == bool(credit):
                    raise AccountingError('Each line must have exactly one nonzero debit or credit')
                ref = _string(row['reference'], 'Reference', 200, empty=True) or None if row.get('reference') is not None else None
                line_job = _string(row['job'], 'Job', 200, empty=True) or None if row.get('job') is not None else None
                values.append(dict(location_id=loc.id, account_code=code, amount_minor=debit - credit,
                                   reference=ref, job=line_job))
            return s.post('manual:' + data['key'], 'manual', data['date'], data['memo'], values, job=header_job)
        return command('manual', data, perform)

    @route('/journals/<int:journal_id>/reverse', ('POST',))
    def reverse_journal(journal_id):
        data = payload(('key', 'date'))
        def perform():
            original = db.session.get(s.Journal, journal_id)
            if original is None:
                raise AccountingError('Journal not found', 404)
            if original.source_type not in ('manual', 'expense') or original.reversal_of is not None:
                raise AccountingError('Only original manual journals and expenses may be reversed', 409)
            if s.Journal.query.filter_by(reversal_of=journal_id).first():
                raise AccountingError('Journal was already reversed', 409)
            date = s.validate_date(data['date'])
            if date < original.date:
                raise AccountingError('Reversal cannot precede the original journal')
            for line in original.lines:
                s.require_location(line.location_id, active=True)
            return s._post_reversal(original, 'reversal:' + data['key'], date)
        return command('reversal', dict(data, journal_id=journal_id), perform)

    @route('/expenses')
    def expenses():
        return journals_result(True)

    @route('/expenses', ('POST',))
    def create_expense():
        data = payload(('key', 'date', 'location_id', 'account_code', 'amount', 'paid_from', 'payee', 'description'),
                       ('job',))
        def perform():
            loc = s.require_location(data['location_id'], active=True)
            amount = positive_money(data['amount'])
            code, cash = expense_account(data['account_code']), cash_account(data['paid_from'])
            payee = _string(data['payee'], 'Payee', 160)
            description = _string(data['description'], 'Description', 600)
            job_val = _string(data['job'], 'Job', 200, empty=True) or None if data.get('job') is not None else None
            return s.post('expense:' + data['key'], 'expense', data['date'], f'{payee}: {description}',
                          lines(loc.id, (code, amount, payee), (cash, -amount, payee)), job=job_val)
        return command('expense', data, perform)

    @route('/assets')
    def assets():
        query_fields(('location_id', 'status', 'cursor', 'per_page', 'q'))
        location_id = location_filter()
        status_val = (request.args.get('status') or '').strip()
        if status_val and status_val not in ('active', 'disposed'):
            raise AccountingError('Invalid asset status')
        size = bounded_page_size(AccountingError)
        q = search_query(AccountingError)
        exact_id = exact_id_term(q) if q else None

        def base():
            query = scoped(s.Asset.query, s.Asset, location_id)
            if status_val:
                query = query.filter(s.Asset.status == status_val)
            return query

        if exact_id is not None:
            decode_cursor(('int',), AccountingError)
            rows = base().filter(s.Asset.id == exact_id).limit(1).all()
            has_more, next_values = False, None
        elif q:
            cursor_pair = decode_cursor(('str', 'int'), AccountingError)
            rows, has_more = seek_prefix_asc(
                base, s.Asset.name, s.Asset.id, prefix_pattern(q), size, cursor_pair,
            )
            next_values = [rows[-1].name, rows[-1].id] if has_more and rows else None
        else:
            cursor_tuple = decode_cursor(('int',), AccountingError)
            cursor_id = cursor_tuple[0] if cursor_tuple else None
            rows, has_more = seek_desc_id(base(), s.Asset.id, size, cursor_id)
            next_values = [rows[-1].id] if has_more and rows else None
        return jsonify(page_response([s.asset_dict(row) for row in rows], size, has_more, next_values))

    @route('/assets', ('POST',))
    def create_asset():
        data = payload(('key', 'date', 'location_id', 'name', 'category', 'cost', 'salvage_value', 'life_months', 'paid_from'),
                       ('job',))
        def perform():
            loc = s.require_location(data['location_id'], active=True)
            date = s.validate_date(data['date'])
            cost, salvage = positive_money(data['cost']), parse_money(data['salvage_value'])
            if salvage > cost:
                raise AccountingError('Salvage value cannot exceed cost')
            paid_from = data['paid_from']
            if paid_from == 'OPENING_EQUITY':
                if date != s.config().start_date:
                    raise AccountingError('Opening assets must be dated on the activation date')
            else:
                cash_account(paid_from)
            job_val = _string(data['job'], 'Job', 200, empty=True) or None if data.get('job') is not None else None
            asset = s.Asset(location_id=loc.id, acquired_on=date, name=_string(data['name'], 'Asset name', 160),
                            category=_string(data['category'], 'Category', 100), cost_minor=cost,
                            salvage_minor=salvage, life_months=_integer(data['life_months'], 'Useful life', 1, 1200),
                            accumulated_minor=0, status='active')
            s._add_immutable(asset)
            db.session.flush()
            reference = f'asset:{asset.id}'
            journal = s.post('asset:' + data['key'], 'asset-acquisition', date,
                             ('Reviewed opening asset: ' if paid_from == 'OPENING_EQUITY' else 'Asset acquisition: ') + asset.name,
                             lines(loc.id, ('FIXED_ASSETS', cost, reference), (paid_from, -cost, reference)),
                             job=job_val)
            return dict(asset=s.asset_dict(asset), journal=s.journal_dict(journal))
        return command('asset', data, perform)

    def get_asset(asset_id, date):
        asset = db.session.get(s.Asset, asset_id)
        if asset is None:
            raise AccountingError('Asset not found', 404)
        s.require_location(asset.location_id, active=True)
        if asset.status != 'active':
            raise AccountingError('Asset is already disposed', 409)
        if date < asset.acquired_on or (asset.last_depreciation_date and date < asset.last_depreciation_date):
            raise AccountingError('Asset posting cannot precede acquisition or the last depreciation')
        return asset

    @route('/assets/<int:asset_id>/depreciate', ('POST',))
    def depreciate_asset(asset_id):
        data = payload(('key', 'date', 'amount'))
        def perform():
            date = s.validate_date(data['date'])
            asset = get_asset(asset_id, date)
            amount = positive_money(data['amount'])
            if amount > asset.cost_minor - asset.salvage_minor - asset.accumulated_minor:
                raise AccountingError('Depreciation exceeds the remaining depreciable value')
            reference = f'asset:{asset.id}'
            journal = s.post('depreciation:' + data['key'], 'asset-depreciation', date, 'Reviewed manual depreciation: ' + asset.name,
                             lines(asset.location_id, ('DEPRECIATION', amount, reference), ('ACCUM_DEPR', -amount, reference)))
            s._mutate(asset, accumulated_minor=asset.accumulated_minor + amount,
                      last_depreciation_date=date)
            return dict(asset=s.asset_dict(asset), journal=s.journal_dict(journal))
        return command('depreciation', dict(data, asset_id=asset_id), perform)

    @route('/assets/<int:asset_id>/dispose', ('POST',))
    def dispose_asset(asset_id):
        data = payload(('key', 'date', 'proceeds', 'paid_to'))
        def perform():
            date = s.validate_date(data['date'])
            asset = get_asset(asset_id, date)
            proceeds, paid_to = parse_money(data['proceeds']), cash_account(data['paid_to'])
            ref = f'asset:{asset.id}'
            journal = s.post('disposal:' + data['key'], 'asset-disposal', date, 'Asset disposal: ' + asset.name,
                             lines(asset.location_id, (paid_to, proceeds, ref), ('FIXED_ASSETS', -asset.cost_minor, ref),
                                   ('ACCUM_DEPR', asset.accumulated_minor, ref),
                                   ('ASSET_DISPOSAL', asset.cost_minor - asset.accumulated_minor - proceeds, ref)))
            s._mutate(asset, status='disposed')
            return dict(asset=s.asset_dict(asset), journal=s.journal_dict(journal))
        return command('disposal', dict(data, asset_id=asset_id), perform)

    @route('/payables')
    def payables():
        query_fields(('location_id', 'only_open', 'cursor', 'per_page', 'q'))
        location_id = location_filter()
        only_open = request.args.get('only_open')
        if only_open not in (None, '', 'true', 'false'):
            raise AccountingError('Invalid only_open filter')
        size = bounded_page_size(AccountingError)
        q = search_query(AccountingError)
        exact_id = exact_id_term(q) if q else None

        def base():
            query = scoped(s.Payable.query, s.Payable, location_id)
            if only_open == 'true':
                query = query.filter(s.Payable.balance_minor > 0)
            return query

        if exact_id is not None:
            decode_cursor(('int',), AccountingError)
            rows = base().filter(s.Payable.id == exact_id).limit(1).all()
            has_more, next_values = False, None
        elif q:
            cursor_pair = decode_cursor(('str', 'int'), AccountingError)
            rows, has_more = seek_prefix_asc(
                base, s.Payable.reference, s.Payable.id, prefix_pattern(q), size, cursor_pair,
            )
            next_values = [rows[-1].reference, rows[-1].id] if has_more and rows else None
        else:
            cursor_tuple = decode_cursor(('int',), AccountingError)
            cursor_id = cursor_tuple[0] if cursor_tuple else None
            rows, has_more = seek_desc_id(base(), s.Payable.id, size, cursor_id)
            next_values = [rows[-1].id] if has_more and rows else None

        Supplier = s.ns['Supplier']
        supplier_ids = {row.supplier_id for row in rows}
        suppliers = dict(
            db.session.query(Supplier.id, Supplier.name).filter(Supplier.id.in_(supplier_ids)).all()
        ) if supplier_ids else {}
        items = [
            dict(id=p.id, location_id=p.location_id, supplier_id=p.supplier_id,
                 supplier_name=suppliers.get(p.supplier_id, 'Deleted supplier'),
                 reference=p.reference, invoice_date=p.invoice_date.isoformat(),
                 due_date=p.due_date.isoformat() if p.due_date else None,
                 total=money(p.total_minor), balance=money(p.balance_minor))
            for p in rows
        ]
        return jsonify(page_response(items, size, has_more, next_values))

    @route('/payables', ('POST',))
    def create_payable():
        data = payload(('key', 'date', 'supplier_id', 'reference', 'amount', 'expense_account'), ('due_date', 'job'))
        def perform():
            date = s.validate_date(data['date'])
            loc = s.location(None)
            supplier_id = _integer(data['supplier_id'], 'Supplier')
            supplier = db.session.get(s.ns['Supplier'], supplier_id)
            if supplier is None or not supplier.is_active:
                raise AccountingError('Active supplier not found', 404)
            amount, code = positive_money(data['amount']), expense_account(data['expense_account'])
            due = s.external_date(data['due_date']) if data.get('due_date') else None
            if due and due < date:
                raise AccountingError('Due date cannot precede invoice date')
            job_val = _string(data['job'], 'Job', 200, empty=True) or None if data.get('job') is not None else None
            payable = s.Payable(location_id=loc.id, supplier_id=supplier_id,
                                reference=_string(data['reference'], 'Supplier reference', 120), invoice_date=date,
                                due_date=due, total_minor=amount, balance_minor=amount, source_key='bill:' + data['key'])
            s._add_immutable(payable)
            db.session.flush()
            reference = f'payable:{payable.id}'
            journal = s.post('bill:' + data['key'], 'supplier-bill', date, 'Supplier expense bill: ' + payable.reference,
                             lines(loc.id, (code, amount, reference), ('AP', -amount, reference)),
                             job=job_val)
            return dict(payable=s.payable_dict(payable), journal=s.journal_dict(journal))
        return command('bill', data, perform)

    @route('/payables/<int:payable_id>/pay', ('POST',))
    def pay_supplier(payable_id):
        data = payload(('key', 'date', 'amount', 'paid_from'))
        def perform():
            payable = db.session.get(s.Payable, payable_id)
            if payable is None:
                raise AccountingError('Payable not found', 404)
            if payable.location_id != s.location(None).id:
                raise AccountingError('Supplier payables must belong to the central warehouse', 409)
            date = s.validate_date(data['date'])
            if date < payable.invoice_date:
                raise AccountingError('Payment cannot precede the supplier invoice')
            amount, cash = positive_money(data['amount']), cash_account(data['paid_from'])
            if amount > payable.balance_minor:
                raise AccountingError('Payment exceeds the payable balance')
            ref = f'payable:{payable.id}'
            journal = s.post('supplier-payment:' + data['key'], 'supplier-payment', date,
                             'Supplier payment: ' + payable.reference,
                             lines(payable.location_id, ('AP', amount, ref), (cash, -amount, ref)))
            s._mutate(payable, balance_minor=payable.balance_minor - amount)
            return dict(payable=s.payable_dict(payable), journal=s.journal_dict(journal))
        return command('supplier-payment', dict(data, payable_id=payable_id), perform)

    @route('/receivables')
    def receivables():
        query_fields(('location_id', 'cursor', 'per_page', 'q'))
        location_id = location_filter()
        size = bounded_page_size(AccountingError)
        q = search_query(AccountingError)
        cursor_tuple = decode_cursor(('int',), AccountingError)
        cursor_id = cursor_tuple[0] if cursor_tuple else None
        Debt = s.ns['Debt']
        Customer = s.ns['Customer']
        query = db.session.query(
            Debt.id, Debt.customer_id, Debt.branch_id, Debt.sale_id,
            Debt.amount, Debt.balance, Debt.due_date,
        ).filter(Debt.balance >= 0.005)
        if location_id is not None:
            loc = s.require_location(location_id)
            if loc.branch_id is None:
                return jsonify(page_response([], size, False, None))
            query = query.filter(Debt.branch_id == loc.branch_id)
        if q:
            exact_id = exact_id_term(q)
            if exact_id is not None:
                query = query.filter((Debt.id == exact_id) | (Debt.sale_id == exact_id))
            else:
                customer_ids = [
                    cid for (cid,) in db.session.query(Customer.id)
                    .filter(Customer.name.like(prefix_pattern(q), escape='\\'))
                    .order_by(Customer.name.collate('NOCASE'), Customer.id)
                    .limit(500).all()
                ]
                if not customer_ids:
                    return jsonify(page_response([], size, False, None))
                query = query.filter(Debt.customer_id.in_(customer_ids))
        rows, has_more = seek_desc_id(query, Debt.id, size, cursor_id)
        cids = {row.customer_id for row in rows if row.customer_id is not None}
        customers = dict(
            db.session.query(Customer.id, Customer.name).filter(Customer.id.in_(cids)).all()
        ) if cids else {}
        items = [
            dict(id=row.id,
                 customer_name=customers.get(row.customer_id, 'Deleted customer'),
                 branch_id=row.branch_id, sale_id=row.sale_id,
                 amount=money(stored_money(row.amount)),
                 balance=money(stored_money(row.balance)),
                 due_date=row.due_date.date().isoformat() if isinstance(row.due_date, datetime) else (
                     row.due_date.isoformat() if row.due_date else None))
            for row in rows
        ]
        next_values = [rows[-1].id] if has_more and rows else None
        return jsonify(page_response(items, size, has_more, next_values))

    @route('/receivables/<int:debt_id>/pay', ('POST',))
    def collect_receivable(debt_id):
        data = payload(('key', 'date', 'amount', 'paid_to'))
        def perform():
            Debt, DebtPayment = s.ns['Debt'], s.ns['DebtPayment']
            debt = db.session.get(Debt, debt_id)
            if debt is None:
                raise AccountingError('Receivable not found', 404)
            loc = s.location(debt.branch_id)
            s.require_location(loc.id, active=True)
            date = s.external_date(data['date'])
            amount, cash = positive_money(data['amount']), cash_account(data['paid_to'])
            source_key, ref = 'collection:' + data['key'], f'debt:{debt.id}'
            previous = s.Journal.query.filter_by(source_key=source_key).first()
            if previous:
                actual = sorted((l.location_id, l.account_code, l.amount_minor, l.reference or '') for l in previous.lines)
                expected = sorted(((loc.id, 'AR', -amount, ref), (loc.id, cash, amount, '')))
                if previous.date != date or actual != expected:
                    raise AccountingError('Collection key was already used for different content', 409)
                return dict(journal=s.journal_dict(previous), replayed=True)
            s.validate_date(date)
            debt_date = debt.date.date() if isinstance(debt.date, datetime) else debt.date
            if debt_date and date < debt_date:
                raise AccountingError('Collection cannot precede the receivable')
            balance = stored_money(debt.balance)
            if amount > balance:
                raise AccountingError('Collection exceeds the receivable balance')
            payment = DebtPayment(debt_id=debt.id, customer_id=debt.customer_id, amount=float(Decimal(amount) / 100),
                                  branch_id=debt.branch_id, processed_by=session.get('user_id'),
                                  payment_date=datetime.combine(date, datetime.min.time()), notes='Accounting collection')
            payment._accounting_key = data['key']
            payment._accounting_date = date
            payment._accounting_account = cash
            remaining = balance - amount
            debt.balance = float(Decimal(remaining) / 100)
            if not remaining:
                debt.status = 'paid'
            else:
                due = debt.due_date
                if isinstance(due, Date) and not isinstance(due, datetime):
                    due = datetime.combine(due, datetime.min.time())
                if due and due.tzinfo:
                    due = due.astimezone(timezone.utc).replace(tzinfo=None)
                debt.status = 'overdue' if due and datetime.utcnow() > due else 'partial'
            db.session.add(payment)
            db.session.flush()
            s.post_collection(payment)
            journal = s._find_source(s.Journal, source_key)
            if journal is None:
                raise AccountingError('Receivable collection integration did not post its journal', 500)
            db.session.flush()
            return dict(journal=s.journal_dict(journal), balance=money(balance - amount))
        return command('collection', dict(data, debt_id=debt_id), perform)

    @route('/inventory')
    def inventory():
        query_fields(('location_id', 'cursor', 'per_page', 'q'))
        size = bounded_page_size(AccountingError)
        cursor_pair = decode_cursor(('int', 'int'), AccountingError)
        q = search_query(AccountingError)
        return jsonify(s.inventory_report(location_filter(), per_page=size, cursor=cursor_pair, search=q))

    @route('/inventory/adjust', ('POST',))
    def adjust_inventory():
        # Detailed adjustment shape is owned and validated by the FIFO installer.
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise AccountingError('Expected a JSON object')
        return command('inventory-adjust', data, lambda: s.adjust_inventory(data))

    @route('/purchase-returns', ('POST',))
    def purchase_return():
        data = payload(('key', 'date', 'payable_id', 'items', 'reason'), ('paid_to',))
        if not isinstance(data['items'], list) or not 1 <= len(data['items']) <= 500:
            raise AccountingError('Purchase return requires 1–500 items')
        _integer(data['payable_id'], 'Payable')
        _string(data['reason'], 'Return reason', 600)
        for item in data['items']:
            _shape(item, ('warehouse_inventory_id', 'quantity'))
            _integer(item['warehouse_inventory_id'], 'Warehouse inventory')
            _integer(item['quantity'], 'Quantity')
        return command('purchase-return', data, lambda: s.purchase_return(data))

    @route('/invoices')
    def invoices():
        query_fields(('kind', 'location_id', 'start', 'end', 'cursor', 'per_page', 'q'))
        location_id = location_filter()
        kind = request.args.get('kind')
        if kind and kind not in ('sales', 'sales-return', 'purchase', 'purchase-return'):
            raise AccountingError('Invalid document kind')
        start = s.external_date(request.args['start']) if request.args.get('start') else None
        end = s.external_date(request.args['end']) if request.args.get('end') else None
        if start and end and start > end:
            raise AccountingError('Start date must not follow end date')
        size = bounded_page_size(AccountingError)
        q = search_query(AccountingError)
        exact_id = exact_id_term(q) if q else None
        doc_cols = (s.Document.id, s.Document.source_key, s.Document.number,
                    s.Document.kind, s.Document.date, s.Document.location_id, s.Document.total_minor)

        def base():
            # Column projection omits the large Document.snapshot JSON blob from list queries.
            query = db.session.query(*doc_cols)
            if location_id is not None:
                query = query.filter(s.Document.location_id == location_id)
            if kind:
                query = query.filter(s.Document.kind == kind)
            return query

        if exact_id is not None:
            decode_cursor(('int',), AccountingError)
            dq = base().filter(s.Document.id == exact_id)
            if start:
                dq = dq.filter(s.Document.date >= start)
            if end:
                dq = dq.filter(s.Document.date <= end)
            rows = dq.limit(1).all()
            has_more, next_values = False, None
        elif q:
            cursor_pair = decode_cursor(('str', 'int'), AccountingError)

            def base_prefix():
                dq = base()
                if start:
                    dq = dq.filter(s.Document.date >= start)
                if end:
                    dq = dq.filter(s.Document.date <= end)
                return dq

            rows, has_more = seek_prefix_asc(
                base_prefix, s.Document.number, s.Document.id, prefix_pattern(q), size, cursor_pair,
            )
            next_values = [rows[-1].number or '', rows[-1].id] if has_more and rows else None
        else:
            cursor_pair = decode_cursor(('date', 'int'), AccountingError)
            rows, has_more = seek_desc_pair(
                base, s.Document.date, s.Document.id, size, cursor_pair,
                min_primary=start, max_primary=end,
            )
            next_values = [rows[-1].date, rows[-1].id] if has_more and rows else None

        items = [
            dict(id=row.id, source_key=row.source_key, number=row.number, kind=row.kind,
                 date=row.date.isoformat(), location_id=row.location_id, total=money(row.total_minor))
            for row in rows
        ]
        return jsonify(page_response(items, size, has_more, next_values))

    def get_document(document_id):
        doc = db.session.get(s.Document, document_id)
        if doc is None:
            raise AccountingError('Document not found', 404)
        s.require_location(doc.location_id)
        return doc

    @route('/invoices/<int:document_id>')
    def invoice(document_id):
        query_fields(())
        return jsonify(s.document_dict(get_document(document_id), True))

    def export_report(title, rows, columns, meta, totals=None):
        from reports import build_report_pdf, build_report_xlsx, column, is_zero_decimal_currency
        fmt = request.args.get('format', 'pdf')
        if fmt not in ('pdf', 'xlsx'):
            raise AccountingError('Export format must be pdf or xlsx')
        currency = s.config().currency
        zero_dec = is_zero_decimal_currency(currency)

        def clean_zero_dec(val):
            if not zero_dec or not isinstance(val, str):
                return val
            stripped = val.strip()
            if stripped.endswith('.00') and stripped[:-3].lstrip('-').replace(',', '').isdigit():
                return stripped[:-3]
            return val

        cleaned_rows = [
            {k: clean_zero_dec(v) for k, v in row.items()} if isinstance(row, dict) else row
            for row in rows
        ]
        cleaned_meta = [
            dict(item, value=clean_zero_dec(item.get('value'))) if isinstance(item, dict) else item
            for item in meta
        ]
        # Text money columns intentionally preserve exact Decimal strings: the
        # generic reports money formatter converts to float. Builders escape PDF
        # text and disable Excel formulas/hyperlinks for all string cells.
        report = dict(title=title, subtitle='Accrual accounting · ' + currency,
                      sheet_name='Accounting', file_stem='accounting',
                      columns=[column(key, label, width=width, align=align) for key, label, width, align in columns],
                      rows=cleaned_rows, meta=cleaned_meta, totals={},
                      summary=[dict(label=k.replace('_', ' ').title(), value=clean_zero_dec(v))
                               for k, v in (totals or {}).items()],
                      notes=['Amounts are exact decimal text in the accounting currency.'], currency_suffix=currency)
        content = build_report_pdf(report) if fmt == 'pdf' else build_report_xlsx(report)
        response = current_app.response_class(content, mimetype='application/pdf' if fmt == 'pdf' else
                                               'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response.headers['Content-Disposition'] = f'attachment; filename="accounting.{fmt}"'
        return response

    @route('/invoices/<int:document_id>/export')
    def export_invoice(document_id):
        query_fields(('format',))
        doc = get_document(document_id)
        # Flatten every frozen field, including unknown future source fields.
        rows = []
        def flatten(value, path=''):
            if isinstance(value, dict):
                for key, child in value.items():
                    flatten(child, f'{path}.{key}' if path else key)
            elif isinstance(value, list):
                for index, child in enumerate(value, 1):
                    flatten(child, f'{path}[{index}]')
            else:
                rows.append(dict(field=str(path), value='' if value is None else str(value)))
        flatten(doc.snapshot)
        return export_report(doc.number, rows, [('field', 'Field', 35, 'left'), ('value', 'Value', 65, 'left')],
                             [dict(label='Date', value=doc.date.isoformat()), dict(label='Kind', value=doc.kind),
                              dict(label='Total', value=money(doc.total_minor))])

    def statement_result():
        query_fields(('kind', 'location_id', 'start', 'end', 'format'))
        return s.statement(request.args.get('kind', 'profit-loss'), location_filter(),
                           request.args.get('start'), request.args.get('end'))

    @route('/statements')
    def statements():
        return jsonify(statement_result())

    @route('/statements/export')
    def export_statement():
        result = statement_result()
        columns = [('section', 'Section', 15, 'left'), ('code', 'Account', 22, 'left'), ('label', 'Name', 35, 'left')]
        columns += [('debit', 'Debit', 18, 'right'), ('credit', 'Credit', 18, 'right')] if result['kind'] == 'trial-balance' else [
            ('amount', 'Amount', 22, 'right')]
        loc_name = 'Consolidated'
        if result['location_id'] is not None:
            loc_obj = db.session.get(s.Location, result['location_id'])
            loc_name = loc_obj.name if loc_obj else f"Location {result['location_id']}"
        return export_report(result['title'], result['rows'], columns,
                             [dict(label='From', value=result['start']), dict(label='Through', value=result['end']),
                              dict(label='Location', value=loc_name)], result['totals'])

    def _contains_pattern(value):
        return '%' + value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'

    def _ledger_description(memo, reference):
        memo_s = (memo or '').strip()
        ref_s = (reference or '').strip()
        if memo_s and ref_s:
            return memo_s if ref_s in memo_s else f'{memo_s} — {ref_s}'
        return memo_s or ref_s

    def _query_ledger(export_mode=False):
        allowed = ('account_code', 'location_id', 'start', 'end', 'job', 'q')
        if export_mode:
            allowed += ('format',)
        else:
            allowed += ('cursor', 'per_page', 'limit')
        query_fields(allowed)

        config = s.require_config()
        raw_account = (request.args.get('account_code') or '').strip()
        if not raw_account or raw_account.lower() == 'all':
            account_code = None
        else:
            if raw_account not in ACCOUNTS:
                raise AccountingError('Unknown account code')
            account_code = raw_account

        location_id = location_filter()
        loc_name = 'All locations'
        if location_id is not None:
            loc_obj = db.session.get(s.Location, location_id)
            loc_name = loc_obj.name if loc_obj else f'Location {location_id}'

        start = s.external_date(request.args['start']) if request.args.get('start') else None
        end = s.external_date(request.args['end']) if request.args.get('end') else None
        if start and end and start > end:
            raise AccountingError('Start date must not follow end date')

        raw_job = request.args.get('job')
        job_filter = _string(raw_job, 'Job', 200, empty=True) if raw_job not in (None, '') else ''
        q = search_query(AccountingError)

        eff_job = func.coalesce(s.Line.job, s.Journal.job, '')

        def build_query(apply_dates=True):
            query = db.session.query(
                s.Line.id.label('line_id'),
                s.Line.journal_id.label('journal_id'),
                s.Journal.date.label('date'),
                s.Line.account_code.label('account_code'),
                s.Journal.memo.label('memo'),
                s.Line.reference.label('reference'),
                s.Line.amount_minor.label('amount_minor'),
                s.Line.location_id.label('location_id'),
                s.Line.job.label('line_job'),
                s.Journal.job.label('journal_job'),
                s.Journal.source_type.label('source_type'),
                s.Journal.source_key.label('source_key'),
            ).join(s.Journal, s.Line.journal_id == s.Journal.id)
            if account_code is not None:
                query = query.filter(s.Line.account_code == account_code)
            if location_id is not None:
                query = query.filter(s.Line.location_id == location_id)
            if job_filter:
                query = query.filter(eff_job.ilike(_contains_pattern(job_filter), escape='\\'))
            if q:
                pat = _contains_pattern(q)
                query = query.filter(
                    s.Journal.memo.ilike(pat, escape='\\')
                    | func.coalesce(s.Line.reference, '').ilike(pat, escape='\\')
                    | eff_job.ilike(pat, escape='\\')
                    | s.Journal.source_type.ilike(pat, escape='\\')
                    | s.Line.account_code.ilike(pat, escape='\\')
                )
            if apply_dates:
                if start is not None:
                    query = query.filter(s.Journal.date >= start)
                if end is not None:
                    query = query.filter(s.Journal.date <= end)
            return query

        opening_balance_minor = None
        if account_code is not None:
            if start is not None:
                open_q = build_query(apply_dates=False).filter(s.Journal.date < start).with_entities(
                    func.coalesce(func.sum(s.Line.amount_minor), 0)
                )
                opening_balance_minor = int(open_q.scalar() or 0)
            else:
                opening_balance_minor = 0

        agg_row = build_query(apply_dates=True).with_entities(
            func.count(s.Line.id),
            func.coalesce(func.sum(case((s.Line.amount_minor > 0, s.Line.amount_minor), else_=0)), 0),
            func.coalesce(func.sum(case((s.Line.amount_minor < 0, -s.Line.amount_minor), else_=0)), 0),
            func.coalesce(func.sum(s.Line.amount_minor), 0),
        ).one()
        row_count = int(agg_row[0] or 0)
        total_debit_minor = int(agg_row[1] or 0)
        total_credit_minor = int(agg_row[2] or 0)
        net_period_minor = int(agg_row[3] or 0)
        closing_balance_minor = (
            opening_balance_minor + net_period_minor
            if opening_balance_minor is not None
            else net_period_minor
        )

        if export_mode:
            size = 5000
            cursor_tuple = None
        else:
            if request.args.get('per_page') not in (None, ''):
                size = bounded_page_size(AccountingError)
            elif request.args.get('limit') not in (None, ''):
                raw_lim = request.args.get('limit')
                if not re.fullmatch(r'[1-9][0-9]{0,8}', raw_lim):
                    raise AccountingError('Invalid limit')
                size = min(int(raw_lim), ACCOUNTING_PAGE_SIZE)
            else:
                size = ACCOUNTING_PAGE_SIZE
            cursor_tuple = decode_cursor(('date', 'int', 'int'), AccountingError)

        rows_q = build_query(apply_dates=True)
        running = opening_balance_minor if account_code is not None else None
        if cursor_tuple is not None:
            c_date, c_jid, c_lid = cursor_tuple
            if account_code is not None:
                prior_delta = build_query(apply_dates=True).filter(
                    (s.Journal.date < c_date)
                    | ((s.Journal.date == c_date) & (
                        (s.Journal.id < c_jid)
                        | ((s.Journal.id == c_jid) & (s.Line.id <= c_lid))
                    ))
                ).with_entities(func.coalesce(func.sum(s.Line.amount_minor), 0)).scalar() or 0
                running = opening_balance_minor + int(prior_delta)
            rows_q = rows_q.filter(
                (s.Journal.date > c_date)
                | ((s.Journal.date == c_date) & (
                    (s.Journal.id > c_jid)
                    | ((s.Journal.id == c_jid) & (s.Line.id > c_lid))
                ))
            )

        fetched = rows_q.order_by(s.Journal.date.asc(), s.Journal.id.asc(), s.Line.id.asc()).limit(size + 1).all()
        has_more = len(fetched) > size
        rows = fetched[:size]

        loc_ids = {r.location_id for r in rows}
        locations_map = dict(
            db.session.query(s.Location.id, s.Location.name)
            .filter(s.Location.id.in_(loc_ids)).all()
        ) if loc_ids else {}

        items = []
        for r in rows:
            amt = int(r.amount_minor)
            deb = max(amt, 0)
            cred = max(-amt, 0)
            if running is not None:
                running += amt
            acct = ACCOUNTS.get(r.account_code, {})
            resolved_job = r.line_job or r.journal_job or ''
            items.append(dict(
                id=r.line_id,
                journal_id=r.journal_id,
                date=r.date.isoformat(),
                account_code=r.account_code,
                account_name=acct.get('name', r.account_code),
                memo=r.memo or '',
                reference=r.reference or '',
                description=_ledger_description(r.memo, r.reference),
                debit_minor=deb,
                credit_minor=cred,
                amount_minor=amt,
                debit=money(deb),
                credit=money(cred),
                amount=money(amt),
                running_balance_minor=running,
                running_balance=money(running) if running is not None else None,
                location_id=r.location_id,
                location_name=locations_map.get(r.location_id, f'Location {r.location_id}'),
                job=resolved_job,
                source_type=r.source_type,
                source_key=r.source_key,
            ))

        next_values = [rows[-1].date, rows[-1].journal_id, rows[-1].line_id] if has_more and rows else None
        meta = dict(
            account_code=account_code,
            account_name=ACCOUNTS[account_code]['name'] if account_code else 'All accounts',
            location_id=location_id,
            location_name=loc_name,
            start=start.isoformat() if start else None,
            end=end.isoformat() if end else None,
            job=job_filter,
            currency=config.currency,
            opening_balance_minor=opening_balance_minor,
            opening_balance=money(opening_balance_minor) if opening_balance_minor is not None else None,
            total_debit_minor=total_debit_minor,
            total_debit=money(total_debit_minor),
            total_credit_minor=total_credit_minor,
            total_credit=money(total_credit_minor),
            closing_balance_minor=closing_balance_minor,
            closing_balance=money(closing_balance_minor),
            row_count=row_count,
        )
        return items, size, has_more, next_values, meta

    @route('/ledger')
    def ledger():
        items, size, has_more, next_values, meta = _query_ledger(export_mode=False)
        return jsonify(page_response(items, size, has_more, next_values, **meta))

    @route('/ledger/export')
    def export_ledger():
        items, _size, _has_more, _next_values, meta = _query_ledger(export_mode=True)
        single = meta['account_code'] is not None
        title = (
            f"Account Ledger — {meta['account_code']} ({meta['account_name']})"
            if single else 'General Ledger — All Accounts'
        )
        export_rows = []
        for item in items:
            export_rows.append(dict(
                date=item['date'],
                journal=f"#{item['journal_id']}",
                account=f"{item['account_code']} — {item['account_name']}",
                description=item['description'],
                location=item['location_name'],
                job=item['job'],
                debit=item['debit'],
                credit=item['credit'],
                amount=item['amount'],
                balance=item['running_balance'] if item['running_balance'] is not None else '',
            ))
        columns = [
            ('date', 'Date', 11, 'left'),
            ('journal', 'Journal', 9, 'left'),
            ('account', 'Account', 18, 'left'),
            ('description', 'Description', 28, 'left'),
            ('location', 'Location', 16, 'left'),
            ('job', 'Job', 14, 'left'),
            ('debit', 'Debit', 13, 'right'),
            ('credit', 'Credit', 13, 'right'),
            ('amount', 'Amount', 13, 'right'),
        ]
        if single:
            columns.append(('balance', 'Balance', 14, 'right'))
        report_meta = [
            dict(label='Account', value=f"{meta['account_code']} — {meta['account_name']}" if single else 'All accounts'),
            dict(label='Location', value=meta['location_name']),
            dict(label='From', value=meta['start'] or s.config().start_date.isoformat()),
            dict(label='Through', value=meta['end'] or s.today().isoformat()),
            dict(label='Job', value=meta['job'] or 'All'),
        ]
        totals = {}
        if single:
            totals['opening_balance'] = meta['opening_balance']
        totals['total_debit'] = meta['total_debit']
        totals['total_credit'] = meta['total_credit']
        totals['closing_balance'] = meta['closing_balance']
        return export_report(title, export_rows, columns, report_meta, totals)

    GUIDE_PDF_FILES = {
        'en': ('Parrot_Accounting_User_Guide_EN.pdf', 'Accounting_User_Guide_English.pdf'),
        'my': ('Parrot_Accounting_User_Guide_MY.pdf', 'Accounting_User_Guide_Burmese.pdf'),
        'both': ('Parrot_Accounting_User_Guide_EN_MY.pdf', 'Accounting_User_Guide_English_Burmese.pdf'),
    }

    @route('/guide/pdf', setup=True)
    def export_guide_pdf():
        query_fields(('lang',))
        lang = (request.args.get('lang') or 'both').strip().lower()
        if lang not in GUIDE_PDF_FILES:
            raise AccountingError('Guide language must be en, my, or both')
        source_name, download_name = GUIDE_PDF_FILES[lang]
        guide_path = Path(__file__).resolve().parent / 'UserGuide' / source_name
        if not guide_path.is_file():
            guide_path = Path(current_app.root_path) / 'UserGuide' / source_name
        if not guide_path.is_file():
            raise AccountingError('Accounting guide PDF is not available', 404)
        response = current_app.response_class(guide_path.read_bytes(), mimetype='application/pdf')
        response.headers['Content-Disposition'] = f'attachment; filename="{download_name}"'
        return response

    @route('/period-lock', ('POST',))
    def period_lock():
        data = payload(('through',), ('key',))
        through = s.external_date(data['through'])
        def perform():
            config = s.config()
            if config.locked_through and through < config.locked_through:
                raise AccountingError('Accounting periods cannot be unlocked', 409)
            if through < config.start_date or through > s.today():
                raise AccountingError('Lock date must be between activation and today', 400)
            s.ensure_rollups_synced(commit=False)
            balances = db.session.query(
                s.DailyBalance.location_id, func.sum(s.DailyBalance.net_minor)
            ).filter(s.DailyBalance.date <= through).group_by(s.DailyBalance.location_id).all()
            if any(amount for _, amount in balances):
                raise AccountingError('Cannot lock an unbalanced trial balance', 409)
            s._mutate(config, locked_through=through)
            return dict(locked_through=through.isoformat())
        return command('period-lock', data, perform, natural_key=through.isoformat())

    service.app.register_blueprint(bp)


def register_accounting(app, db, ns):
    """Register once before create_all and return the shared accounting service."""
    if 'accounting' in app.extensions:
        return app.extensions['accounting']
    service = AccountingService(app, db, ns)
    app.extensions['accounting'] = service
    db.accounting = service

    @app.errorhandler(AccountingError)
    def accounting_error(error):
        db.session.rollback()
        response = jsonify(success=False, message=error.message, retryable=error.retryable)
        response.headers['Cache-Control'] = 'no-store'
        return response, error.status

    from accounting_operations import install_operations
    install_operations(service)
    _install_guards(service)
    _register_routes(service)
    return service
