"""Tests for multi-branch receipt management, offline persistence/sync, and End Shift change display."""

import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

import pytest
from werkzeug.security import generate_password_hash

from test_offline_sync_javascript import _function, _run_node_script


CHILD = os.environ.get('POS_RECEIPT_MGMT_TEST_CHILD') == '1'
ROOT = Path(__file__).resolve().parent
NODE = shutil.which('node')

# Minimal valid 1x1 PNG bytes for logo upload tests
PNG_1X1 = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01'
    b'\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82'
)


@pytest.mark.skipif(CHILD, reason='Parent launcher only')
def test_isolated_multi_branch_receipt_management():
    with tempfile.TemporaryDirectory(prefix='pos-receipt-mgmt-') as directory:
        env = dict(os.environ, POS_RECEIPT_MGMT_TEST_CHILD='1', POS_RECEIPT_MGMT_INSTANCE=directory)
        result = subprocess.run(
            [sys.executable, '-m', 'pytest', str(Path(__file__).resolve()), '-q', '--tb=short'],
            env=env, capture_output=True, text=True, timeout=300,
            cwd=ROOT,
        )
    assert result.returncode == 0, result.stdout + '\n' + result.stderr


@pytest.fixture(scope='module')
def backend():
    if not CHILD:
        pytest.skip('Runs in disposable subprocess')
    from flask import Flask
    original = Flask.__init__

    def isolated_init(self, *args, **kwargs):
        kwargs['instance_path'] = os.environ['POS_RECEIPT_MGMT_INSTANCE']
        original(self, *args, **kwargs)

    with patch.object(Flask, '__init__', isolated_init):
        import app as module

    module.app.config.update(
        TESTING=True,
        RECEIPT_LOGO_FOLDER=os.path.join(os.environ['POS_RECEIPT_MGMT_INSTANCE'], 'receipt_logos'),
    )
    os.makedirs(module.app.config['RECEIPT_LOGO_FOLDER'], exist_ok=True)
    with module.app.app_context():
        assert str(module.db.engine.url.database).startswith(os.environ['POS_RECEIPT_MGMT_INSTANCE'])
    yield module
    with module.app.app_context():
        module.db.session.remove()
        module.db.engine.dispose()


@pytest.fixture
def world(backend):
    m = backend
    with m.app.app_context():
        m.db.session.remove()
        protected = set(m.accounting.protected_tables)
        for table in reversed(m.db.metadata.sorted_tables):
            if table.name in protected:
                continue
            m.db.session.execute(table.delete())
        m.db.session.commit()

        branches = []
        for idx in range(1, 21):
            b = m.Branch(
                name=f'Branch {idx:02d}',
                code=f'BR{idx:02d}',
                address=f'Default Location {idx}',
                phone=f'+95 9 000 {idx:04d}',
                email=f'default{idx}@shop.example',
                is_default=(idx == 1),
                is_active=True,
            )
            branches.append(b)
        m.db.session.add_all(branches)
        m.db.session.flush()

        pw = generate_password_hash('secret123')
        manager = m.User(username='mgr_receipt', password=pw, role='manager', branch_id=branches[0].id)
        cashier = m.User(username='cashier_b2', password=pw, role='cashier', branch_id=branches[1].id)
        m.db.session.add_all([manager, cashier])
        m.db.session.flush()

        p_b5 = m.Product(
            name='Espresso', barcode='ESP-05', price=3500.0, cost=1200.0,
            stock=25, tax_rate=0, branch_id=branches[4].id,
        )
        m.db.session.add(p_b5)
        m.db.session.commit()

        yield {
            'm': m,
            'branches': branches,
            'manager': manager,
            'cashier': cashier,
            'product_b5': p_b5,
        }
        m.db.session.rollback()
        m.db.session.remove()


def _client_as(world, user, branch):
    client = world['m'].app.test_client()
    with client.session_transaction() as sess:
        sess['user_id'] = user.id
        sess['username'] = user.username
        sess['role'] = user.role
        sess['branch_id'] = branch.id
    return client


def test_twenty_branches_unique_receipt_profiles_bulk_apply_logo_and_permissions(world):
    branches = world['branches']
    mgr = _client_as(world, world['manager'], branches[0])
    cashier = _client_as(world, world['cashier'], branches[1])

    # Manager lists all 20 branch receipt profiles
    initial = mgr.get('/api/settings/receipt-profiles')
    assert initial.status_code == 200
    body = initial.get_json()
    assert body['success'] is True
    assert len(body['profiles']) == 20
    assert body['active_branch_id'] == branches[0].id

    # Cashier only sees their assigned branch and cannot edit or bulk-apply
    c_list = cashier.get('/api/settings/receipt-profiles')
    assert c_list.status_code == 200
    assert len(c_list.get_json()['profiles']) == 1
    assert c_list.get_json()['profiles'][0]['branch_id'] == branches[1].id
    assert cashier.put(
        f'/api/settings/receipt-profiles/{branches[1].id}',
        json={'receipt_customization': {'brand_name': 'Hack'}},
    ).status_code == 403
    assert cashier.post(
        '/api/settings/receipt-profiles/bulk-apply',
        json={'source_branch_id': branches[0].id, 'target_branch_ids': 'all', 'fields': ['brand_name']},
    ).status_code == 403

    # Configure 20 unique locations, phone numbers, emails, tax IDs, paper sizes without switching active branch
    for idx, b in enumerate(branches, start=1):
        resp = mgr.put(
            f'/api/settings/receipt-profiles/{b.id}',
            json={
                'paper_size': 'THERMAL_58MM' if idx % 2 == 0 else 'THERMAL_80MM',
                'receipt_customization': {
                    'brand_name': f'Chain Brand #{idx:02d}',
                    'tagline': f'Outlet {idx:02d} Open 9-9',
                    'address': f'No. {idx} Main Road\nTownship {idx}',
                    'phone': f'+95 9 888 {idx:04d}',
                    'email': f'outlet{idx}@chain.example',
                    'website': f'www.chain.example/b{idx}',
                    'tax_id': f'TIN-{idx:05d}',
                    'show_branch_name': (idx != 5),
                    'footer_message': f'Thank you from Branch {idx:02d}!',
                },
            },
        )
        assert resp.status_code == 200, resp.get_data(as_text=True)
        prof = resp.get_json()['profile']
        assert prof['branch_id'] == b.id
        assert prof['has_custom_override'] is True
        assert prof['receipt_customization']['address'] == f'No. {idx} Main Road\nTownship {idx}'
        assert prof['receipt_customization']['phone'] == f'+95 9 888 {idx:04d}'

    # Verify all 20 branches persisted distinct values
    all_after = mgr.get('/api/settings/receipt-profiles').get_json()['profiles']
    by_id = {p['branch_id']: p for p in all_after}
    for idx, b in enumerate(branches, start=1):
        p = by_id[b.id]
        rc = p['receipt_customization']
        assert rc['brand_name'] == f'Chain Brand #{idx:02d}'
        assert rc['effective_address'] == f'No. {idx} Main Road\nTownship {idx}'
        assert rc['effective_phone'] == f'+95 9 888 {idx:04d}'
        assert rc['effective_email'] == f'outlet{idx}@chain.example'
        assert rc['tax_id'] == f'TIN-{idx:05d}'
        assert rc['website'] == f'www.chain.example/b{idx}'
        assert rc['show_branch_name'] is (idx != 5)
        assert p['paper_size'] == ('THERMAL_58MM' if idx % 2 == 0 else 'THERMAL_80MM')

    # Upload a logo to Branch 1, then bulk-apply shared brand/logo/footer to all other 19 branches
    logo_resp = mgr.post(
        f'/api/settings/receipt-profiles/{branches[0].id}/logo',
        data={'logo': (io.BytesIO(PNG_1X1), 'logo.png')},
        content_type='multipart/form-data',
    )
    assert logo_resp.status_code == 200, logo_resp.get_data(as_text=True)
    b1_logo = logo_resp.get_json()['logo_filename']
    assert b1_logo.endswith('.png')

    bulk = mgr.post(
        '/api/settings/receipt-profiles/bulk-apply',
        json={
            'source_branch_id': branches[0].id,
            'target_branch_ids': 'all',
            'fields': ['brand_name', 'logo', 'footer_message'],
        },
    )
    assert bulk.status_code == 200, bulk.get_data(as_text=True)
    bulk_data = bulk.get_json()
    assert bulk_data['updated_count'] == 19
    bulk_by_id = {p['branch_id']: p for p in bulk_data['profiles']}

    # Shared fields were copied to all 20 branches while each branch's unique address/phone/email stayed intact
    for idx, b in enumerate(branches, start=1):
        rc = bulk_by_id[b.id]['receipt_customization']
        assert rc['brand_name'] == 'Chain Brand #01'
        assert rc['logo_filename'] == b1_logo
        assert rc['footer_message'] == 'Thank you from Branch 01!'
        assert rc['effective_address'] == f'No. {idx} Main Road\nTownship {idx}'
        assert rc['effective_phone'] == f'+95 9 888 {idx:04d}'
        assert rc['effective_email'] == f'outlet{idx}@chain.example'

    # Complete a sale on Branch 5 and verify printed receipt contains Branch 5's unique receipt identity
    mgr_b5 = _client_as(world, world['manager'], branches[4])
    sale_resp = mgr_b5.post('/api/sales', json={
        'transaction_id': 'RCP-B5-001',
        'items': [{'product_id': world['product_b5'].id, 'quantity': 1, 'price': 3500}],
        'payment_method': 'cash',
        'cash_received': 5000,
    })
    assert sale_resp.status_code == 201, sale_resp.get_data(as_text=True)

    receipt_html = mgr_b5.get('/api/sales/RCP-B5-001/print').get_data(as_text=True)
    assert 'Chain Brand #01' in receipt_html
    assert 'No. 5 Main Road' in receipt_html
    assert 'Township 5' in receipt_html
    assert '+95 9 888 0005' in receipt_html
    assert 'outlet5@chain.example' in receipt_html
    assert 'TIN-00005' in receipt_html
    assert 'www.chain.example/b5' in receipt_html
    assert 'Outlet 05 Open 9-9' in receipt_html
    assert 'Thank you from Branch 01!' in receipt_html
    # Branch 5 had show_branch_name=False
    assert '<div class="branch-name">Branch 05</div>' not in receipt_html

    # copy_logo_from_filename supports offline bulk-apply logo sync and blocks path traversal
    bad_logo = mgr.put(
        f'/api/settings/receipt-profiles/{branches[1].id}',
        json={'copy_logo_from_filename': '../secret.png'},
    )
    assert bad_logo.status_code == 400
    missing_logo = mgr.put(
        f'/api/settings/receipt-profiles/{branches[1].id}',
        json={'copy_logo_from_filename': 'deadbeef1234.png'},
    )
    assert missing_logo.status_code == 400
    good_logo = mgr.put(
        f'/api/settings/receipt-profiles/{branches[1].id}',
        json={'copy_logo_from_filename': b1_logo},
    )
    assert good_logo.status_code == 200
    assert good_logo.get_json()['profile']['receipt_customization']['logo_filename'] == b1_logo


@pytest.mark.skipif(NODE is None, reason='Node required')
def test_offline_receipt_persistence_sync_and_end_shift_change_js():
    source = (ROOT / 'templates/dashboard.html').read_text(encoding='utf-8')
    fn_names = (
        'escapeHtml',
        'scopedOfflineCacheKey',
        'offlineCacheSet',
        'offlineCacheGet',
        'settingsCacheKey',
        'getPendingReceiptProfileMap',
        'savePendingReceiptProfileMap',
        'getCachedReceiptLogoDataMap',
        'getCachedReceiptLogoDataUrl',
        'saveCachedReceiptLogoDataUrl',
        'buildEffectiveReceiptCustomization',
        'mergePendingEntryIntoProfile',
        'persistReceiptProfilesOfflineCache',
        'syncBranchProfileIntoSettingsCache',
        'applyPendingReceiptOverlayToActiveSettings',
        'hydrateReceiptProfilesFromOfflineCache',
        'getReceiptEditorBranchId',
        'getReceiptEditorProfile',
        'resolveEffectiveBranchReceiptConfig',
        'saveReceiptProfileOffline',
        'removeReceiptLogo',
        'syncPendingReceiptProfiles',
        'buildOfflineReceiptSnapshot',
        'openOfflineReceiptWindow',
        'openCloseShiftModal',
    )
    helpers = '\n'.join(_function(source, name) for name in fn_names)

    script = r'''
const CACHE_USER_ID = 10;
const CACHE_USER_ROLE = "manager";
const CURRENT_USER_ROLE = "manager";
const SETTINGS_CACHE_KEY = "pos_settings_cache";
const RECEIPT_PROFILES_CACHE_KEY = "pos_receipt_profiles_cache";
const RECEIPT_PROFILES_PENDING_KEY = "pos_receipt_profiles_pending_sync";
const RECEIPT_LOGO_DATA_CACHE_KEY = "pos_receipt_logo_data_cache";
const BRANCHES_CACHE_KEY = "pos_branches_cache";
const CURRENT_BRANCH_CACHE_KEY = "pos_current_branch_cache";

let currentBranch = { id: 12, name: "Mandalay Branch", code: "MDY", address: "Default MDY", phone: "09-000", email: "mdy@default.test" };
let receiptProfilesList = [];
let receiptProfilesById = {};
let receiptEditorBranchId = 12;
let isSyncingReceiptProfiles = false;
let pendingReceiptLogoFile = null;
let pendingReceiptLogoObjectUrl = null;
let closingShiftSnapshot = null;
let closeShiftModalGeneration = 0;
let onlineState = false;
let writtenHtml = "";
const putRequests = [];
const storage = {};
const localStorage = {
  getItem: k => (k in storage ? storage[k] : null),
  setItem: (k, v) => { storage[k] = String(v); },
  removeItem: k => { delete storage[k]; },
};
const APP_SETTINGS = {
  posName: "Parrot POS",
  currencySuffix: "MMK",
  receiptPaperSize: "THERMAL_80MM",
  receiptCustomization: {
    brand_name: "Parrot POS",
    logo_filename: "",
    logo_url: null,
    logo_data_url: null,
    email: "",
    phone: "",
    address: "",
    tagline: "",
    tax_id: "",
    website: "",
    show_branch_name: true,
    footer_message: "Default footer",
    effective_email: "",
    effective_phone: "",
    effective_address: "",
  },
};
const cart = [{ product_id: 1, name: "Latte", quantity: 2, price: 2500, tax_rate: 0 }];
const toCents = v => Math.round(Number(v || 0) * 100);
const centsToNumber = c => Number((c / 100).toFixed(2));
const formatCurrency = v => Number(v || 0).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + " MMK";
const formatOfflineReceiptMoney = (v, s) => Number(v || 0).toFixed(2) + " " + s;
const formatOfflineReceiptNumber = id => String(id).slice(-8).toUpperCase();
const isBrowserOffline = () => !onlineState;
const hasManagerAccess = () => true;
const hasCapability = () => true;
const applySettingsUI = () => {};
const updateReceiptSyncStatusUI = () => {};
const renderReceiptProfilesDirectory = () => {};
const updateCloseShiftVariancePreview = () => {};
const showToast = () => {};
const createPrintFrame = () => ({
  contentDocument: {
    open() {},
    write(html) { writtenHtml = html; },
    close() {},
  },
});
const printPrintFrame = () => Promise.resolve();
const cleanupPrintFrame = () => {};
const bootstrap = { Modal: { getOrCreateInstance: () => ({ show() {}, hide() {} }) } };

const els = {
  "close-shift-summary": { innerHTML: "" },
  "close-shift-id": { value: "" },
  "close-shift-cash": { value: "", placeholder: "" },
  "close-shift-notes": { value: "" },
  "close-shift-variance-preview": { className: "", textContent: "" },
  "close-shift-variance-wrap": { classList: { toggle() {} } },
  "closeShiftModal": {},
  "username-display": { textContent: "manager1" },
};
const document = { getElementById: id => els[id] || null };

async function fetch(url, opts = {}) {
  if (url.startsWith("/api/shifts/")) {
    return {
      ok: true,
      status: 200,
      json: async () => ({
        success: true,
        shift: {
          id: 42,
          shift_number: "SHF-20261209-0001",
          username: "cashier_a",
          opened_at_local: "2026-12-09 09:00:00",
          report_unlocked: true,
          opening_cash: 10000,
          cash_received_total: 25000,
          change_given_total: 3500,
          cash_sales_total: 21500,
          non_cash_sales_total: 5000,
          cash_collected_total: 1000,
          cash_refunds_total: 500,
          expected_cash: 32000,
        },
      }),
    };
  }
  if (url.startsWith("/api/settings/receipt-profiles/") && opts.method === "PUT") {
    const body = JSON.parse(opts.body);
    putRequests.push({ url, body });
    if (url.endsWith("/999")) {
      return { ok: false, status: 404, json: async () => ({ success: false, message: "Branch not found" }) };
    }
    return {
      ok: true,
      status: 200,
      json: async () => ({
        success: true,
        profile: {
          branch_id: 12,
          branch_name: "Mandalay Branch",
          branch_code: "MDY",
          is_active: true,
          is_default: false,
          branch_defaults: { address: "Default MDY", phone: "09-000", email: "mdy@default.test" },
          paper_size: body.paper_size,
          receipt_customization: { ...body.receipt_customization, logo_filename: body.copy_logo_from_filename || "", effective_address: body.receipt_customization.address, effective_phone: body.receipt_customization.phone, effective_email: body.receipt_customization.email },
          has_custom_override: true,
        },
      }),
    };
  }
  throw new Error("Unexpected fetch: " + url);
}
''' + helpers + r'''
(async () => {
  // 1) Save Branch 12 receipt settings while OFFLINE
  await saveReceiptProfileOffline(12, {
    brand_name: "Mandalay Tea House",
    address: "78th St & 30th St\nMandalay",
    phone: "+95 9 222 1212",
    email: "mdy12@teahouse.example",
    tagline: "Brewed Fresh Daily",
    tax_id: "TIN-MDY-12",
    website: "www.teahouse.example",
    show_branch_name: true,
    footer_message: "Thank you for visiting Mandalay!",
  }, "THERMAL_58MM");

  // 2) Simulate fresh offline hydration from localStorage and print offline receipt
  receiptProfilesList = [];
  receiptProfilesById = {};
  hydrateReceiptProfilesFromOfflineCache();
  const snap = buildOfflineReceiptSnapshot({
    transaction_id: "OFF-MDY-9999",
    payment_method: "cash",
    cash_received: 10000,
  });
  openOfflineReceiptWindow(snap);

  const pendingBefore = Object.keys(getPendingReceiptProfileMap());

  // 2b) Queue a stale deleted branch (999) + a copy_filename logo sync on branch 12
  const pm = getPendingReceiptProfileMap();
  pm["12"].pending_logo_action = "copy_filename";
  pm["12"].pending_logo_filename = "abcdef1234.png";
  pm["999"] = { branch_id: 999, paper_size: "THERMAL_80MM", receipt_customization: { brand_name: "Deleted" } };
  savePendingReceiptProfileMap(pm);

  // 2c) Test discarding a staged unsaved logo without calling fetch/confirm
  let confirmCalls = 0;
  globalThis.showConfirmDialog = () => { confirmCalls++; };
  globalThis.URL = { revokeObjectURL() {} };
  pendingReceiptLogoFile = { name: "temp.png" };
  pendingReceiptLogoObjectUrl = "blob:temp";
  removeReceiptLogo();
  const stagedDiscarded = pendingReceiptLogoFile === null && confirmCalls === 0;

  // 3) Reconnect and sync pending offline receipt edits to server
  onlineState = true;
  const synced = await syncPendingReceiptProfiles(false);
  const pendingAfter = Object.keys(getPendingReceiptProfileMap());

  // 4) Open End Shift modal and verify Change Given and Gross Cash Received are visible
  await openCloseShiftModal(42);
  const endShiftHtml = els["close-shift-summary"].innerHTML;

  console.log(JSON.stringify({
    snap,
    writtenHtml,
    pendingBefore,
    stagedDiscarded,
    synced,
    pendingAfter,
    putRequests,
    endShiftHtml,
  }));
})().catch(e => { console.error(e); process.exit(1); });
'''
    out = _run_node_script(script)
    assert out['snap']['brandName'] == 'Mandalay Tea House'
    assert out['snap']['branchAddress'] == '78th St & 30th St\nMandalay'
    assert out['snap']['branchPhone'] == '+95 9 222 1212'
    assert out['snap']['paperWidthMm'] == 58
    assert out['snap']['taxId'] == 'TIN-MDY-12'
    assert out['snap']['tagline'] == 'Brewed Fresh Daily'

    assert 'Mandalay Tea House' in out['writtenHtml']
    assert '78th St &amp; 30th St' in out['writtenHtml']
    assert '+95 9 222 1212' in out['writtenHtml']
    assert 'Brewed Fresh Daily' in out['writtenHtml']
    assert 'TIN-MDY-12' in out['writtenHtml']
    assert 'www.teahouse.example' in out['writtenHtml']
    assert 'Thank you for visiting Mandalay!' in out['writtenHtml']
    assert 'width: 58mm' in out['writtenHtml']

    assert out['pendingBefore'] == ['12']
    assert out['stagedDiscarded'] is True
    assert out['synced'] == 1
    assert out['pendingAfter'] == []
    req12 = [r for r in out['putRequests'] if r['url'] == '/api/settings/receipt-profiles/12']
    assert len(req12) == 1
    assert req12[0]['body']['paper_size'] == 'THERMAL_58MM'
    assert req12[0]['body']['copy_logo_from_filename'] == 'abcdef1234.png'

    assert 'id="close-shift-change-given"' in out['endShiftHtml']
    assert '3,500.00 MMK' in out['endShiftHtml']
    assert 'id="close-shift-cash-received"' in out['endShiftHtml']
    assert '25,000.00 MMK' in out['endShiftHtml']
    assert 'text-danger' in out['endShiftHtml']
    assert 'text-warning-emphasis' not in out['endShiftHtml']
