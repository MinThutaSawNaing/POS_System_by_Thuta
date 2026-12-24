"""Tests for Accounting Job tracking, Account/General Ledger API, and Ledger PDF/XLSX exports."""

from datetime import timedelta
import io
import uuid
import xml.etree.ElementTree as ET
import zipfile

from sqlalchemy import inspect, text

from test_accounting import build_app


def _login(app, fixture, role='manager'):
    client = app.test_client()
    user = fixture['user'] if role == 'manager' else fixture.get(role, fixture['user'])
    with client.session_transaction() as sess:
        sess.update(
            user_id=user.id,
            username=user.username,
            role=role,
            branch_id=fixture['branch'].id,
        )
    return client


def _activate(client, branch_id):
    resp = client.post('/api/accounting/setup', json={
        'key': str(uuid.uuid4()),
        'confirm': True,
        'stock_costs_reviewed': True,
        'opening_balances': [
            {'branch_id': None, 'account_code': 'CASH', 'debit': '500000.00', 'credit': '0.00'},
            {'branch_id': branch_id, 'account_code': 'CASH', 'debit': '100000.00', 'credit': '0.00'},
            {'branch_id': branch_id, 'account_code': 'BANK', 'debit': '200000.00', 'credit': '0.00'},
        ],
        'payables': [],
    })
    assert resp.status_code == 200, resp.get_data(as_text=True)


def _xlsx_all_text(xlsx_bytes):
    """Extract all inline/shared string and numeric cell values from an xlsx archive."""
    texts = []
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as zf:
        shared = []
        if 'xl/sharedStrings.xml' in zf.namelist():
            root = ET.fromstring(zf.read('xl/sharedStrings.xml'))
            for si in root.iter():
                if si.tag.endswith('}si') or si.tag == 'si':
                    shared.append(''.join(t.text or '' for t in si.iter() if t.tag.endswith('}t') or t.tag == 't'))
            texts.extend(shared)
        for name in zf.namelist():
            if name.startswith('xl/worksheets/sheet') and name.endswith('.xml'):
                root = ET.fromstring(zf.read(name))
                for elem in root.iter():
                    if elem.tag.endswith('}t') or elem.tag.endswith('}v'):
                        if elem.text:
                            texts.append(elem.text)
    return texts


def test_ensure_schema_upgrades_legacy_tables_idempotently():
    app, db, models, service, fixture = build_app()
    with app.app_context():
        # Simulate a legacy database where accounting_journal and accounting_line lack 'job'
        with db.engine.begin() as conn:
            conn.execute(text('PRAGMA foreign_keys=OFF'))
            conn.execute(text('DROP TABLE accounting_line'))
            conn.execute(text('DROP TABLE accounting_journal'))
            conn.execute(text(
                'CREATE TABLE accounting_journal ('
                'id INTEGER PRIMARY KEY, source_key VARCHAR(200) NOT NULL UNIQUE, '
                'source_type VARCHAR(48) NOT NULL, date DATE NOT NULL, '
                'memo VARCHAR(1000) NOT NULL DEFAULT "", currency VARCHAR(12) NOT NULL, '
                'actor_id INTEGER, reversal_of INTEGER UNIQUE)'
            ))
            conn.execute(text(
                'CREATE TABLE accounting_line ('
                'id INTEGER PRIMARY KEY, journal_id INTEGER NOT NULL, '
                'location_id INTEGER NOT NULL, account_code VARCHAR(40) NOT NULL, '
                'amount_minor BIGINT NOT NULL, reference VARCHAR(200))'
            ))
            conn.execute(text('PRAGMA foreign_keys=ON'))

        assert 'job' not in {c['name'] for c in inspect(db.engine).get_columns('accounting_journal')}
        assert 'job' not in {c['name'] for c in inspect(db.engine).get_columns('accounting_line')}

        service.ensure_schema()
        assert 'job' in {c['name'] for c in inspect(db.engine).get_columns('accounting_journal')}
        assert 'job' in {c['name'] for c in inspect(db.engine).get_columns('accounting_line')}

        # Calling a second time is a safe no-op
        service.ensure_schema()


def test_job_recording_tuples_and_serialization_across_endpoints():
    app, db, models, service, fixture = build_app()
    client = _login(app, fixture)
    today = service.today().isoformat()
    _activate(client, fixture['branch'].id)

    with app.app_context():
        central = service.location(None)
        shop = service.location(fixture['branch'].id)
        central_id, shop_id = central.id, shop.id

        # Direct service.post() with 4-tuple and 5-tuple lines + header job default
        j_tuple = service.post(
            'tuple-test:1', 'manual', today, 'Tuple posting',
            [
                (shop_id, 'RENT', 15000, 'ref-4-tuple'),
                (shop_id, 'CASH', -15000, 'ref-5-tuple', 'Line-Override-Job'),
            ],
            job='Header-Default-Job',
        )
        db.session.commit()
        j_dict = service.journal_dict(j_tuple)
        assert j_dict['job'] == 'Header-Default-Job'
        by_acc = {l['account_code']: l for l in j_dict['lines']}
        assert by_acc['RENT']['job'] == 'Header-Default-Job'
        assert by_acc['CASH']['job'] == 'Line-Override-Job'

    # 1. Manual journal with header job + per-line job override
    j_resp = client.post('/api/accounting/journals', json={
        'key': str(uuid.uuid4()),
        'date': today,
        'memo': 'Renovation materials',
        'job': 'JOB-RENO-01',
        'lines': [
            {'location_id': shop_id, 'account_code': 'GENERAL_EXPENSE', 'debit': '3000.00', 'credit': '0.00',
             'reference': 'MAT-101'},
            {'location_id': shop_id, 'account_code': 'CASH', 'debit': '0.00', 'credit': '3000.00',
             'job': 'JOB-CASH-OVERRIDE'},
        ],
    })
    assert j_resp.status_code == 200, j_resp.get_data(as_text=True)
    j_data = j_resp.get_json()['journal']
    assert j_data['job'] == 'JOB-RENO-01'
    j_id = j_data['id']

    # Check GET /journals?include_lines=true
    j_list = client.get('/api/accounting/journals', query_string={'include_lines': 'true'}).get_json()
    found_j = next(item for item in j_list['items'] if item['id'] == j_id)
    assert found_j['job'] == 'JOB-RENO-01'
    lines_by_code = {l['account_code']: l for l in found_j['lines']}
    assert lines_by_code['GENERAL_EXPENSE']['job'] == 'JOB-RENO-01'
    assert lines_by_code['CASH']['job'] == 'JOB-CASH-OVERRIDE'

    # Check GET /journals/<id>/lines
    j_lines = client.get(f'/api/accounting/journals/{j_id}/lines').get_json()
    lines_by_code2 = {l['account_code']: l for l in j_lines['items']}
    assert lines_by_code2['GENERAL_EXPENSE']['job'] == 'JOB-RENO-01'
    assert lines_by_code2['CASH']['job'] == 'JOB-CASH-OVERRIDE'

    # Check GET /double-entry includes job
    de = client.get('/api/accounting/double-entry', query_string={'voucher_type': 'journal', 'voucher_id': j_id}).get_json()
    assert de['entries'][0]['job'] == 'JOB-RENO-01'
    de_lines = {l['account_code']: l for l in de['entries'][0]['lines']}
    assert de_lines['GENERAL_EXPENSE']['job'] == 'JOB-RENO-01'
    assert de_lines['CASH']['job'] == 'JOB-CASH-OVERRIDE'

    # 2. Expense with job
    exp_resp = client.post('/api/accounting/expenses', json={
        'key': str(uuid.uuid4()),
        'date': today,
        'location_id': shop_id,
        'account_code': 'UTILITIES',
        'amount': '4500.00',
        'paid_from': 'BANK',
        'payee': 'City Power',
        'description': 'Monthly electricity',
        'job': 'JOB-SHOP-OPS',
    })
    assert exp_resp.status_code == 200, exp_resp.get_data(as_text=True)
    exp_id = exp_resp.get_json()['journal']['id']

    exp_list = client.get('/api/accounting/expenses').get_json()
    exp_row = next(item for item in exp_list['items'] if item['id'] == exp_id)
    assert exp_row['job'] == 'JOB-SHOP-OPS'
    assert exp_row['location_id'] == shop_id
    assert exp_row['location_name'] == fixture['branch'].name

    # 3. Non-stock supplier bill with job
    bill_resp = client.post('/api/accounting/payables', json={
        'key': str(uuid.uuid4()),
        'date': today,
        'supplier_id': fixture['supplier'].id,
        'reference': 'BILL-JOB-01',
        'amount': '8000.00',
        'expense_account': 'RENT',
        'job': 'JOB-WH-LEASE',
    })
    assert bill_resp.status_code == 200, bill_resp.get_data(as_text=True)
    assert bill_resp.get_json()['journal']['job'] == 'JOB-WH-LEASE'

    # 4. Fixed asset with job
    asset_resp = client.post('/api/accounting/assets', json={
        'key': str(uuid.uuid4()),
        'date': today,
        'location_id': shop_id,
        'name': 'POS Terminal X1',
        'category': 'Equipment',
        'cost': '12000.00',
        'salvage_value': '0.00',
        'life_months': 24,
        'paid_from': 'BANK',
        'job': 'JOB-STORE-FITOUT',
    })
    assert asset_resp.status_code == 200, asset_resp.get_data(as_text=True)
    assert asset_resp.get_json()['journal']['job'] == 'JOB-STORE-FITOUT'


def test_ledger_api_running_balance_filters_pagination_and_exports():
    app, db, models, service, fixture = build_app()
    client = _login(app, fixture)
    today_date = service.today()
    day1 = (today_date - timedelta(days=2)).isoformat()
    day2 = (today_date - timedelta(days=1)).isoformat()
    day3 = today_date.isoformat()

    _activate(client, fixture['branch'].id)

    with app.app_context():
        # Adjust activation start_date back by 3 days so we can post across 3 distinct dates
        db.session.execute(
            service.Config.__table__.update()
            .where(service.Config.id == 1)
            .values(start_date=today_date - timedelta(days=3))
            .execution_options(_accounting_guard_token=service._mutation_token)
        )
        # Move opening journals back to start_date - 3 days so day2 start_date tests opening balance
        db.session.execute(
            service.Journal.__table__.update()
            .where(service.Journal.source_type == 'opening')
            .values(date=today_date - timedelta(days=3))
            .execution_options(_accounting_guard_token=service._mutation_token)
        )
        db.session.commit()
        central = service.location(None)
        shop = service.location(fixture['branch'].id)
        central_id, shop_id = central.id, shop.id
        shop_name = shop.name

    # Post 3 chronological transactions on CASH at shop
    r1 = client.post('/api/accounting/expenses', json={
        'key': str(uuid.uuid4()),
        'date': day1,
        'location_id': shop_id,
        'account_code': 'RENT',
        'amount': '10000.00',
        'paid_from': 'CASH',
        'payee': 'Landlord A',
        'description': 'Day 1 rent',
        'job': 'JOB-ALPHA',
    })
    assert r1.status_code == 200, r1.get_data(as_text=True)

    r2 = client.post('/api/accounting/expenses', json={
        'key': str(uuid.uuid4()),
        'date': day2,
        'location_id': shop_id,
        'account_code': 'UTILITIES',
        'amount': '2500.00',
        'paid_from': 'CASH',
        'payee': 'Water Co',
        'description': 'Day 2 water',
        'job': 'JOB-BETA',
    })
    assert r2.status_code == 200, r2.get_data(as_text=True)

    r3 = client.post('/api/accounting/journals', json={
        'key': str(uuid.uuid4()),
        'date': day3,
        'memo': 'Cash top-up from bank',
        'job': 'JOB-ALPHA-TOPUP',
        'lines': [
            {'location_id': shop_id, 'account_code': 'CASH', 'debit': '5000.00', 'credit': '0.00', 'reference': 'DEP-9'},
            {'location_id': shop_id, 'account_code': 'BANK', 'debit': '0.00', 'credit': '5000.00'},
        ],
    })
    assert r3.status_code == 200, r3.get_data(as_text=True)

    # 1. General Ledger (all accounts)
    gl_resp = client.get('/api/accounting/ledger', query_string={'location_id': shop_id})
    assert gl_resp.status_code == 200, gl_resp.get_data(as_text=True)
    gl = gl_resp.get_json()
    assert gl['account_code'] is None
    assert gl['account_name'] == 'All accounts'
    assert gl['location_name'] == shop_name
    assert gl['opening_balance_minor'] is None
    assert gl['row_count'] >= 6
    assert gl['total_debit_minor'] == gl['total_credit_minor']  # balanced ledger!
    for row in gl['items']:
        assert {'id', 'journal_id', 'date', 'account_code', 'account_name', 'description',
                'debit_minor', 'credit_minor', 'amount_minor', 'debit', 'credit', 'amount',
                'location_id', 'location_name', 'job', 'source_type', 'source_key'} <= set(row)

    # 2. Single account CASH with start=day2 -> opening balance includes 100,000.00 - 10,000.00 = 90,000.00
    cash_resp = client.get('/api/accounting/ledger', query_string={
        'account_code': 'CASH',
        'location_id': shop_id,
        'start': day2,
        'end': day3,
    })
    assert cash_resp.status_code == 200, cash_resp.get_data(as_text=True)
    cash = cash_resp.get_json()
    assert cash['account_code'] == 'CASH'
    assert cash['account_name'] == 'Cash'
    assert cash['opening_balance_minor'] == 9_000_000  # 90,000.00
    assert cash['opening_balance'] == '90000.00'
    assert cash['row_count'] == 2
    assert len(cash['items']) == 2
    assert cash['items'][0]['date'] == day2
    assert cash['items'][0]['credit_minor'] == 250_000
    assert cash['items'][0]['running_balance_minor'] == 8_750_000  # 87,500.00
    assert cash['items'][0]['job'] == 'JOB-BETA'
    assert cash['items'][0]['location_name'] == shop_name
    assert cash['items'][1]['date'] == day3
    assert cash['items'][1]['debit_minor'] == 500_000
    assert cash['items'][1]['running_balance_minor'] == 9_250_000  # 92,500.00
    assert cash['items'][1]['job'] == 'JOB-ALPHA-TOPUP'
    assert 'DEP-9' in cash['items'][1]['description']
    assert cash['closing_balance_minor'] == 9_250_000

    # 3. Pagination with limit=1 preserves running balance across pages
    p1 = client.get('/api/accounting/ledger', query_string={
        'account_code': 'CASH', 'location_id': shop_id, 'start': day2, 'end': day3, 'limit': 1,
    }).get_json()
    assert len(p1['items']) == 1
    assert p1['has_more'] is True
    assert p1['items'][0]['running_balance_minor'] == 8_750_000

    p2 = client.get('/api/accounting/ledger', query_string={
        'account_code': 'CASH', 'location_id': shop_id, 'start': day2, 'end': day3,
        'limit': 1, 'cursor': p1['next_cursor'],
    }).get_json()
    assert len(p2['items']) == 1
    assert p2['has_more'] is False
    assert p2['items'][0]['running_balance_minor'] == 9_250_000

    # 4. Job filter (case-insensitive substring)
    job_resp = client.get('/api/accounting/ledger', query_string={'job': 'alpha'}).get_json()
    assert job_resp['row_count'] == 4  # 2 lines from day1 expense + 2 lines from day3 journal
    assert all('ALPHA' in row['job'] for row in job_resp['items'])

    # 5. Search q filter
    q_resp = client.get('/api/accounting/ledger', query_string={'q': 'DEP-9'}).get_json()
    assert q_resp['row_count'] == 1
    assert q_resp['items'][0]['reference'] == 'DEP-9'

    # 6. Invalid account_code returns 400
    bad_resp = client.get('/api/accounting/ledger', query_string={'account_code': 'NON_EXISTENT'})
    assert bad_resp.status_code == 400

    # 7. Export Ledger as XLSX (single account)
    xlsx_resp = client.get('/api/accounting/ledger/export', query_string={
        'account_code': 'CASH', 'location_id': shop_id, 'start': day2, 'end': day3, 'format': 'xlsx',
    })
    assert xlsx_resp.status_code == 200, xlsx_resp.get_data(as_text=True)
    assert 'spreadsheetml' in xlsx_resp.mimetype
    xlsx_texts = ' '.join(_xlsx_all_text(xlsx_resp.data))
    for expected in ('Date', 'Description', 'Location', 'Job', 'Debit', 'Credit', 'Amount', 'Balance',
                     day2, day3, shop_name, 'JOB-BETA', 'JOB-ALPHA-TOPUP', '2500.00', '5000.00'):
        assert expected in xlsx_texts, f'Missing {expected!r} in ledger XLSX export'

    # 8. Export Ledger as PDF
    pdf_resp = client.get('/api/accounting/ledger/export', query_string={
        'account_code': 'CASH', 'location_id': shop_id, 'start': day2, 'end': day3, 'format': 'pdf',
    })
    assert pdf_resp.status_code == 200
    assert pdf_resp.mimetype == 'application/pdf'
    assert pdf_resp.data.startswith(b'%PDF-')
    assert len(pdf_resp.data) > 500

    # 9. Export Statement uses location name instead of raw numeric location_id
    stmt_xlsx = client.get('/api/accounting/statements/export', query_string={
        'kind': 'profit-loss', 'location_id': shop_id, 'start': day1, 'end': day3, 'format': 'xlsx',
    })
    assert stmt_xlsx.status_code == 200
    stmt_texts = ' '.join(_xlsx_all_text(stmt_xlsx.data))
    assert shop_name in stmt_texts
