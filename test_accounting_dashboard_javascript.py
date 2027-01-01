import json
from pathlib import Path
import subprocess


SOURCE = Path(__file__).with_name('public') / 'accounting.js'
ACCOUNTING_TEMPLATE = Path(__file__).with_name('templates') / 'accounting.html'


def _function(source, name):
    declaration = f'async function {name}('
    if declaration not in source:
        declaration = f'function {name}('
    start = source.index(declaration)
    opening = source.index('{', start)
    depth = 0
    for index in range(opening, len(source)):
        if source[index] == '{':
            depth += 1
        elif source[index] == '}':
            depth -= 1
            if depth == 0:
                return source[start:index + 1]
    raise AssertionError(f'Unclosed function: {name}')


def test_accounting_retries_only_explicitly_retryable_conflicts():
    source = _function(SOURCE.read_text(encoding='utf-8'), 'request')
    script = f"""
const API = '';
let status = 409;
let retryable = false;
function online() {{ return true; }}
function usable() {{ return true; }}
globalThis.fetch = async () => ({{ok: false, status, redirected: false,
  json: async () => ({{success: false, message: 'Busy', retryable}})}});
{source}
(async () => {{
  const result = [];
  for ([status, retryable] of [[409, false], [409, true], [400, false], [503, false]]) {{
    try {{ await request('/setup', {{}}); result.push(null); }}
    catch (error) {{ result.push(error.definite); }}
  }}
  console.log(JSON.stringify(result));
}})();
"""
    result = subprocess.run(['node', '-e', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [True, False, True, False]


def test_uncertain_setup_remains_retryable_without_opening_preview():
    source = _function(SOURCE.read_text(encoding='utf-8'), 'syncControls')
    script = f"""
const controls = {{}};
function control(id) {{
  return controls[id] ||= {{disabled: false, querySelectorAll() {{ return []; }}}};
}}
const tabs = [];
const state = {{pending: false, loading: false, resolvingPayments: false, paymentBlockers: [],
  setup: {{uncertain: true}}, editor: null, opening: null}};
function online() {{ return true; }}
function usable() {{ return true; }}
function el(id) {{ return control(id); }}
const root = {{querySelectorAll() {{ return []; }}}};
{source}
syncControls();
const uncertain = {{activate: controls.activate.disabled, fields: controls['setup-fields'].disabled,
  refresh: controls.refresh.disabled}};
state.setup.uncertain = false;
syncControls();
const inactive = {{activate: controls.activate.disabled}};
console.log(JSON.stringify({{uncertain, inactive}}));
"""
    result = subprocess.run(['node', '-e', script], check=True, capture_output=True, text=True)
    assert json.loads(result.stdout) == {
        'uncertain': {'activate': False, 'fields': True, 'refresh': True},
        'inactive': {'activate': True},
    }


def test_payment_blockers_disable_activation_and_render_direct_completion_actions():
    source = SOURCE.read_text(encoding='utf-8')
    functions = '\n'.join(_function(source, name) for name in (
        'node', 'button', 'message', 'displayMoney', 'renderPaymentBlockers', 'syncControls'))
    script = f"""
const elements = {{}};
function make(id) {{ return elements[id] ||= {{id, hidden: false, disabled: false, textContent: '', children: [],
  replaceChildren(...items) {{ this.children = items; }}, append(...items) {{ this.children.push(...items); }},
  setAttribute(name, value) {{ this[name] = value; }}, addEventListener(name, fn) {{ this[name] = fn; }},
  querySelectorAll() {{ return []; }} }}; }}
const document = {{createElement: tag => make(tag + Math.random())}};
const state = {{pending: false, loading: false, resolvingPayments: false, paymentBlockers: [], opening: {{}}, setup: null, editor: null}};
const tabs = [], root = {{querySelectorAll() {{ return []; }}}};
function el(id) {{ return make(id); }}
function online() {{ return true; }} function usable() {{ return true; }}
function completePaymentBlocker() {{}}
{functions}
renderPaymentBlockers({{payments: [{{id: 'p1', order_id: 'ORDER-1', amount: '5000.00', currency: 'MMK',
  branch: 'Main Shop', cashier: 'cashier-one', created_at: '2026-12-04T10:00:00'}}]}});
const row = elements['payment-blockers-list'].children[0].children[0];
console.log(JSON.stringify({{hidden: elements['payment-blockers'].hidden, activate: elements.activate.disabled,
  status: elements['payment-blockers-status'].textContent, details: row.children[0].children.map(item => item.textContent),
  action: row.children[1].textContent, label: row.children[1]['aria-label']}}));
"""
    result = subprocess.run(['node', '-e', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    assert output['hidden'] is False
    assert output['activate'] is True
    assert output['status'] == '1 captured payment block activation.'
    assert output['details'][0] == '5,000 MMK'
    assert 'Main Shop' in output['details'][1]
    assert 'cashier-one' in output['details'][1]
    assert output['action'] == 'Complete sale'
    assert output['label'] == 'Complete captured payment order ORDER-1'


def test_accounting_template_contains_automatic_payment_resolution_panel():
    template = ACCOUNTING_TEMPLATE.read_text(encoding='utf-8')
    assert 'id="accounting-payment-blockers"' in template
    assert 'id="accounting-complete-all-payments"' in template
    assert 'Try all safe completions' in template


def test_opening_balances_use_reviewed_branches_before_activation():
    source = SOURCE.read_text(encoding='utf-8')
    helpers = '\n'.join(_function(source, name) for name in ('id', 'cents', 'fromCents', 'money', 'readOpening'))
    script = f"""
const state = {{status: {{locations: []}}, opening: {{locations: [
  {{branch_id: 1, name: 'Main'}}, {{branch_id: 2, name: 'Second'}}
]}}}};
const openingLocations = () => state.opening.locations;
const values = {{location: '2', account: 'CASH', debit: '100.00', credit: '0.00'}};
const row = {{querySelector(selector) {{
  const name = selector.match(/\\[name="(.*?)"\\]/)[1];
  return {{value: values[name]}};
}}}};
function el() {{ return {{children: [row]}}; }}
const value = (parent, name) => parent.querySelector(`[name="${{name}}"]`).value.trim();
{helpers}
console.log(JSON.stringify(readOpening()));
"""
    result = subprocess.run(['node', '-e', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [
        {'branch_id': 2, 'account_code': 'CASH', 'debit': '100.00', 'credit': '0.00'},
    ]


def test_opening_balances_allow_central_cash_and_bank():
    source = SOURCE.read_text(encoding='utf-8')
    start = source.index('const openingLocations =')
    opening_locations = source[start:source.index(';', start) + 1]
    helpers = '\n'.join(_function(source, name) for name in ('id', 'cents', 'fromCents', 'money', 'readOpening'))
    script = f"""
const state = {{status: {{locations: []}}, opening: {{locations: [
  {{branch_id: 1, name: 'Main'}}
]}}}};
const values = {{location: 'null', account: 'BANK', debit: '0.00', credit: '25.00'}};
const row = {{querySelector(selector) {{
  const name = selector.match(/\\[name="(.*?)"\\]/)[1];
  return {{value: values[name]}};
}}}};
function el() {{ return {{children: [row]}}; }}
const value = (parent, name) => parent.querySelector(`[name="${{name}}"]`).value.trim();
{opening_locations}
{helpers}
console.log(JSON.stringify(readOpening()));
"""
    result = subprocess.run(['node', '-e', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [
        {'branch_id': None, 'account_code': 'BANK', 'debit': '0.00', 'credit': '25.00'},
    ]


def test_central_opening_choice_and_equity_use_the_same_location_mapping():
    source = SOURCE.read_text(encoding='utf-8')
    start = source.index('const openingLocations =')
    opening_locations = source[start:source.index(';', start) + 1]
    helpers = '\n'.join(_function(source, name) for name in (
        'cents', 'fromCents', 'addOpeningLine', 'updateEquity'))
    script = f"""
const state = {{status: {{currency: 'USD'}}, opening: {{
  currency: 'USD', locations: [{{branch_id: 1, name: 'Main', stock_value: '75.00', receivables: '40.00'}}],
  warehouse: {{value: '60.00'}}, unbilled_receipts: '0.00'
}}}};
const row = values => ({{querySelector(selector) {{
  const name = selector.match(/\\[name="(.*?)"\\]/)[1];
  return {{value: values[name]}};
}}}});
const elements = {{
  'opening-lines': {{children: []}}, 'opening-payables': {{children: []}},
  'opening-equity': {{textContent: ''}}
}};
let locationChoices;
function el(id) {{ return elements[id]; }}
function removableLine() {{ return {{fields: {{dataset: {{}}}}, row: {{}}}}; }}
function field(parent, name, label, type, value, choices) {{
  if (name === 'location') locationChoices = choices;
  return {{placeholder: ''}};
}}
function accountOptions() {{ return []; }}
const value = (parent, name) => parent.querySelector(`[name="${{name}}"]`).value.trim();
{opening_locations}
{helpers}
addOpeningLine();
const choices = locationChoices;
elements['opening-lines'].children = [row({{location: 'null', debit: '0.00', credit: '25.00'}})];
elements['opening-payables'].children = [row({{amount: '10.00'}})];
updateEquity();
console.log(JSON.stringify({{choices, equity: elements['opening-equity'].textContent}}));
"""
    result = subprocess.run(['node', '-e', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    assert output['choices'] == [[1, 'Main'], [None, 'Central warehouse / head office']]
    assert output['equity'].startswith(
        'Computed opening equity: 140.00 USD. Main: 115.00; Central warehouse: 25.00.')


def test_settled_connection_status_reloads_live_only_accounting():
    source = _function(SOURCE.read_text(encoding='utf-8'), 'handleAccountingConnection')
    script = f"""
const calls = {{load: 0, clear: 0, sync: 0}};
const state = {{identity: 'manager:1', live: false, loading: false, pending: false, editor: null, setup: null}};
const notice = {{textContent: ''}};
function visible() {{ return true; }}
function loadAccounting() {{ calls.load++; state.loading = true; }}
function clearLiveAccounting() {{ calls.clear++; state.live = false; }}
function syncControls() {{ calls.sync++; }}
function el(id) {{ return notice; }}
function message(target, text) {{ target.textContent = text; }}
{source}
handleAccountingConnection({{detail: {{status: 'online'}}}});
handleAccountingConnection({{detail: {{status: 'synced'}}}});
state.loading = false;
state.editor = {{uncertain: true}};
handleAccountingConnection({{detail: {{status: 'online'}}}});
const uncertain = {{live: state.live, notice: notice.textContent}};
state.live = false;
state.editor = null;
handleAccountingConnection({{detail: {{status: 'offline'}}}});
state.identity = null;
handleAccountingConnection({{detail: {{status: 'online'}}}});
console.log(JSON.stringify({{calls, uncertain}}));
"""
    result = subprocess.run(['node', '-e', script], check=True, capture_output=True, text=True)
    output = json.loads(result.stdout)
    assert output['calls'] == {'load': 1, 'clear': 1, 'sync': 1}
    assert output['uncertain']['live'] is True
    assert 'retained request' in output['uncertain']['notice']


def test_dashboard_emits_connection_status_after_updating_indicator():
    dashboard = Path(__file__).with_name('templates') / 'dashboard.html'
    source = _function(dashboard.read_text(encoding='utf-8'), 'setConnectionStatus')
    accounting = SOURCE.read_text(encoding='utf-8')
    assert 'window.addEventListener("pos-connection-status", handleAccountingConnection);' in accounting
    script = f"""
const events = [];
const elements = {{
  'connection-status-indicator': {{className: ''}},
  'connection-status-text': {{textContent: ''}},
  'connection-status-icon': {{className: ''}}
}};
const CONNECTION_STATUS = {{
  online: {{text: 'Online mode detected', icon: 'bi-wifi'}},
  offline: {{text: 'Offline mode detected', icon: 'bi-wifi-off'}}
}};
let connectionStatusTimer = null;
const document = {{getElementById: id => elements[id]}};
const window = {{dispatchEvent: event => events.push({{type: event.type, status: event.detail.status,
  text: elements['connection-status-text'].textContent}})}};
class CustomEvent {{
  constructor(type, options) {{ this.type = type; this.detail = options.detail; }}
}}
{source}
setConnectionStatus('online');
setConnectionStatus('offline');
console.log(JSON.stringify(events));
"""
    result = subprocess.run(['node', '-e', script], check=True, capture_output=True, text=True)
    assert json.loads(result.stdout) == [
        {'type': 'pos-connection-status', 'status': 'online', 'text': 'Online mode detected'},
        {'type': 'pos-connection-status', 'status': 'offline', 'text': 'Offline mode detected'},
    ]


def test_accounting_layout_scopes_table_and_grid_safeguards():
    source = ACCOUNTING_TEMPLATE.read_text(encoding='utf-8')

    assert '#accounting-section .row > *' in source
    assert 'min-width: 0; max-width: 100%;' in source
    assert '#accounting-section .table-responsive {' in source
    assert 'max-height: min(56vh, 520px);' in source
    assert 'overflow: auto;' in source
    assert 'overscroll-behavior: contain;' in source
    assert 'scrollbar-gutter: stable;' in source
    assert '#accounting-section .table-responsive.accounting-table-scroll-compact {' in source
    assert '#accounting-section .table-responsive thead th {' in source
    assert 'position: sticky;' in source
    assert 'top: 0;' in source
    assert '#accounting-section .table th:not(.accounting-money) { white-space: normal; }' in source
    assert '#accounting-section .accounting-money {' in source
    assert 'text-align: right;' in source
    assert 'white-space: nowrap;' in source


def test_accounting_navigation_and_filters_keep_space_on_narrow_screens():
    source = ACCOUNTING_TEMPLATE.read_text(encoding='utf-8')

    assert 'class="nav nav-tabs flex-nowrap overflow-auto mb-3"' in source
    assert '#accounting-tabs .nav-link {' in source
    assert 'flex: 0 0 auto;' in source
    assert 'overflow-y: hidden;' in source
    assert 'scrollbar-width: none;' in source
    assert '#accounting-tabs::-webkit-scrollbar { display: none; }' in source
    assert source.count('class="col-12 col-sm-6 col-lg-3"') == 3
    assert 'class="col-12 col-sm-auto"><button type="submit" class="btn btn-outline-primary w-100">' in source
    assert 'class="alert alert-warning mt-3"' in source


def test_accounting_tables_use_individual_scroll_frames_and_compact_nested_tables():
    source = SOURCE.read_text(encoding='utf-8')
    table_fn = _function(source, 'table')
    journal_lines_fn = _function(source, 'journalLines')
    snapshot_fn = _function(source, 'snapshotNode')

    assert 'accounting-table-card' in table_fn
    assert 'accounting-table-header' in table_fn
    assert 'accounting-table-scroll-compact' in table_fn
    assert 'document.createDocumentFragment()' in table_fn
    assert '{compact: true}' in journal_lines_fn
    assert '{compact: true}' in snapshot_fn


def test_accounting_workspace_places_primary_tabs_before_collapsible_admin_drawers():
    template = ACCOUNTING_TEMPLATE.read_text(encoding='utf-8')

    assert template.index('id="accounting-tabs"') < template.index('id="accounting-correct-activation-balance"')
    assert template.index('id="accounting-panel"') < template.index('id="accounting-reset-panel"')
    assert '<details class="accounting-drawer">' in template
    assert 'accounting-btn-amber' in template


def test_accounting_dynamic_form_actions_have_explicit_spacing():
    source = SOURCE.read_text(encoding='utf-8')

    assert '"btn btn-outline-secondary mt-2"' in _function(source, 'removableLine')
    journal = _function(source, 'newJournal')
    assert 'const lineActions = node("div", null, "d-flex flex-wrap gap-2 mb-3");' in journal
    assert 'fields.append(lines, lineActions, totals);' in journal
    assert '"d-flex flex-wrap gap-2 mt-2 mb-3"' in _function(source, 'purchaseReturn')


def test_opening_supplier_balances_use_shared_supplier_records():
    source = SOURCE.read_text(encoding='utf-8')
    supplier_fields = _function(source, 'supplierFields')
    template = ACCOUNTING_TEMPLATE.read_text(encoding='utf-8')

    assert 'field(parent, `${prefix}_id`, "Supplier", "text", "", [])' in supplier_fields
    assert 'makeRemoteInventorySelect(supplier, "/api/suppliers?view=lookup", "Supplier")' in supplier_fields
    assert '"Supplier ID"' not in supplier_fields
    assert 'shared Suppliers tab' in template


def test_opening_balance_fields_show_examples_without_default_amounts():
    source = SOURCE.read_text(encoding='utf-8')
    opening = _function(source, 'addOpeningLine')
    payable = _function(source, 'addOpeningPayable')
    reader = _function(source, 'readOpening')
    template = ACCOUNTING_TEMPLATE.read_text(encoding='utf-8')

    assert '"debit", "Debit", "money", "", null, false' in opening
    assert '"credit", "Credit", "money", "", null, false' in opening
    assert 'debit.placeholder = "Example: 100000.00"' in opening
    assert 'credit.placeholder = "Example: 25000.00"' in opening
    assert 'reference.placeholder = "Example: INV-2026-001"' in payable
    assert 'amount.placeholder = "Example: 50000.00"' in payable
    assert 'money(value(row, "debit") || "0")' in reader
    assert 'money(value(row, "credit") || "0")' in reader
    assert 'placeholders show examples only' in template


def test_active_accounting_offers_audited_activation_corrections_not_destructive_reactivation():
    source = SOURCE.read_text(encoding='utf-8')
    template = ACCOUNTING_TEMPLATE.read_text(encoding='utf-8')
    balance = _function(source, 'correctActivationBalance')
    payable = _function(source, 'addActivationPayable')

    assert 'Accounting stays active after activation; it does not need to be reactivated.' in template
    assert 'never rewrite or duplicate the original activation' in template
    assert 'id="accounting-correct-activation-balance"' in template
    assert 'id="accounting-add-activation-payable"' in template
    assert '"/activation-corrections"' in balance
    assert 'kind: "balance"' in balance
    assert 'accountOptions(false, true)' in balance
    assert 'kind: "payable"' in payable
    assert 'centralOnly: true' in payable
    assert 'Reactivation is not required; use activation corrections for omissions.' in source


def test_boss_only_accounting_reset_requires_password_exact_phrase_and_external_audit_warning():
    source = SOURCE.read_text(encoding='utf-8')
    template = ACCOUNTING_TEMPLATE.read_text(encoding='utf-8')
    reset = _function(source, 'resetAccounting')
    editor = _function(source, 'openEditor')

    assert 'id="accounting-reset-panel"' in template
    assert 'id="accounting-reset"' in template
    assert 'Only a boss can continue.' in template
    assert 'append-only system audit log retains' in template
    assert 'Sales, products, physical stock, debts, purchases, returns, payments, users and branches are not deleted.' in template
    assert '"/reset"' in reset
    assert '"Your current POS password", "password"' in reset
    assert 'current-password' in reset
    assert 'DELETE ALL ACCOUNTING' in reset
    assert reset.count('check(fields,') == 2
    assert 'locationRequired: false' in reset
    assert 'locationRequired = true' in editor
    assert 'el("reset-panel").hidden = !status.accounting_reset_allowed' in source
    assert 'response?.message || "Saved to the ledger. Refreshing live balances…"' in _function(source, 'saveOperation')


def test_accounting_beginner_guide_button_and_modal_cover_setup_and_all_tabs():
    template = ACCOUNTING_TEMPLATE.read_text(encoding='utf-8')
    source = SOURCE.read_text(encoding='utf-8')

    assert 'id="accounting-help-btn"' in template
    assert 'data-bs-target="#accounting-help-modal"' in template
    assert 'bi-question-circle' in template
    assert template.index('id="accounting-help-btn"') < template.index('id="accounting-refresh"')
    assert 'id="accounting-help-modal"' in template
    assert 'id="accounting-guide-en"' in template
    assert 'id="accounting-guide-my"' in template
    assert 'data-guide-lang="en"' in template
    assert 'data-guide-lang="my"' in template
    assert 'data-guide-lang="both"' in template
    assert 'id="accounting-guide-download-pdf"' in template
    assert '/api/accounting/guide/pdf?lang=en' in template
    assert '/api/accounting/guide/pdf?lang=my' in template
    assert '/api/accounting/guide/pdf?lang=both' in template

    my_start = template.index('id="accounting-guide-my"')
    my_section = template[my_start:template.index('</div>\n        </div>\n        <div class="modal-footer', my_start)]
    en_start = template.index('id="accounting-guide-en"')
    en_section = template[en_start:my_start]
    # Burmese guide must contain Myanmar Unicode prose AND keep English accounting/UI terms.
    assert 'မြန်မာ' in my_section
    assert 'Activation မလုပ်မီ' in my_section
    assert '4. Example Use Cases (Step-by-Step)' in en_section
    assert 'Example Use Cases — Step-by-Step' in my_section
    for example_num in range(1, 8):
        assert f'Example {example_num}:' in en_section
        assert f'Example {example_num}:' in my_section
    for topic in (
        'Opening Bank Amount',
        'Opening Supplier Amount',
        'Statements',
        'Ledger',
        'Journals',
        'Double Entry',
        'Expenses',
        'Assets',
        'Receivables',
        'Payables',
        'Inventory',
        'FIFO',
        'Invoices',
    ):
        assert topic in template
        assert topic in my_section

    helpers = '\n'.join(_function(source, name) for name in (
        'guidePdfRoute', 'bindGuidePdfLink', 'syncGuidePdfLinks', 'setGuideLanguage'))
    script = f"""
const API = '/api/accounting';
const GUIDE_LANG_META = {{
  en: {{label: 'Download PDF (EN)', filename: 'Accounting_User_Guide_English.pdf'}},
  my: {{label: 'Download PDF (မြန်မာ)', filename: 'Accounting_User_Guide_Burmese.pdf'}},
  both: {{label: 'Download PDF (EN + မြန်မာ)', filename: 'Accounting_User_Guide_English_Burmese.pdf'}},
}};
let guideLang = 'en', guideLangManual = false;
function buildIdentityNavigationURL(route) {{ return route + '&pos_user_id=7&pos_role=manager'; }}
function navigationURL(route) {{ return buildIdentityNavigationURL(route); }}
function makeEl(dataset = {{}}) {{
  const attrs = {{}}, classes = new Set();
  return {{
    dataset, hidden: false, textContent: '', href: '',
    classList: {{ toggle(name, force) {{ force ? classes.add(name) : classes.delete(name); }}, has(name) {{ return classes.has(name); }} }},
    setAttribute(k, v) {{ attrs[k] = v; }},
    removeAttribute(k) {{ delete attrs[k]; }},
    getAttribute(k) {{ return attrs[k]; }},
  }};
}}
const langBtns = ['en', 'my', 'both'].map(l => makeEl({{guideLang: l}}));
const pdfLinks = ['en', 'my', 'both'].map(l => makeEl({{guidePdfLang: l}}));
const els = {{
  'guide-en': makeEl(),
  'guide-my': makeEl(),
  'guide-download-pdf': makeEl(),
  'guide-download-label': makeEl(),
  'help-modal-body': makeEl(),
  'help-modal': {{
    querySelectorAll(sel) {{
      if (sel === '[data-guide-lang]') return langBtns;
      if (sel === '[data-guide-pdf-lang]') return pdfLinks;
      return [];
    }},
  }},
}};
const el = name => els[name];
{helpers}
const snap = () => ({{
  guideLang,
  enHidden: els['guide-en'].hidden,
  myHidden: els['guide-my'].hidden,
  bilingual: els['help-modal-body'].classList.has('is-bilingual'),
  label: els['guide-download-label'].textContent,
  href: els['guide-download-pdf'].href,
  download: els['guide-download-pdf'].getAttribute('download'),
}});
const states = {{}};
setGuideLanguage('en'); states.en = snap();
setGuideLanguage('my', {{manual: true}}); states.my = snap();
setGuideLanguage('both', {{manual: true}}); states.both = snap();
console.log(JSON.stringify({{states, guideLangManual, dropdownHrefs: pdfLinks.map(l => l.href)}}));
"""
    result = subprocess.run(['node', '-e', script], capture_output=True, text=True, encoding='utf-8')
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out['guideLangManual'] is True
    assert out['states']['en'] == {
        'guideLang': 'en', 'enHidden': False, 'myHidden': True, 'bilingual': False,
        'label': 'Download PDF (EN)',
        'href': '/api/accounting/guide/pdf?lang=en&pos_user_id=7&pos_role=manager',
        'download': 'Accounting_User_Guide_English.pdf',
    }
    assert out['states']['my'] == {
        'guideLang': 'my', 'enHidden': True, 'myHidden': False, 'bilingual': False,
        'label': 'Download PDF (မြန်မာ)',
        'href': '/api/accounting/guide/pdf?lang=my&pos_user_id=7&pos_role=manager',
        'download': 'Accounting_User_Guide_Burmese.pdf',
    }
    assert out['states']['both'] == {
        'guideLang': 'both', 'enHidden': False, 'myHidden': False, 'bilingual': True,
        'label': 'Download PDF (EN + မြန်မာ)',
        'href': '/api/accounting/guide/pdf?lang=both&pos_user_id=7&pos_role=manager',
        'download': 'Accounting_User_Guide_English_Burmese.pdf',
    }
    assert out['dropdownHrefs'] == [
        '/api/accounting/guide/pdf?lang=en&pos_user_id=7&pos_role=manager',
        '/api/accounting/guide/pdf?lang=my&pos_user_id=7&pos_role=manager',
        '/api/accounting/guide/pdf?lang=both&pos_user_id=7&pos_role=manager',
    ]


def test_accounting_all_tables_cap_at_120_rows_and_use_cursor_pagination():
    source = SOURCE.read_text(encoding='utf-8')
    template = ACCOUNTING_TEMPLATE.read_text(encoding='utf-8')

    assert 'const PAGE_SIZE = 120;' in source
    assert 'content-visibility: auto;' in template
    assert 'contain: layout style;' in template
    assert 'id="accounting-search"' in template
    assert 'id="accounting-payment-blockers-pagination"' in template

    helpers = '\n'.join(_function(source, name) for name in (
        'node', 'button', 'table', 'paginate', 'filters', 'date', 'resetPaging'))
    script = f"""
const PAGE_SIZE = 120;
const PAGED_TABS = new Set(["journals", "expenses", "assets", "receivables", "payables", "inventory", "invoices"]);
const DATE_TABS = new Set(["statements", "journals", "expenses", "invoices"]);
const SEARCH_PLACEHOLDERS = {{journals: "j", expenses: "e", assets: "a", receivables: "r", payables: "p", inventory: "i", invoices: "v"}};
const emptyPaging = () => ({{cursor: null, stack: [], nextCursor: null, hasMore: false, page: 1}});
class Node {{
  constructor(tag) {{
    this.tagName = tag; this.children = []; this.listeners = {{}}; this.attributes = {{}};
    this.textContent = ''; this.className = ''; this.disabled = false; this.hidden = false;
    this.scrollTop = 99; this.value = '';
  }}
  append(...items) {{
    for (const item of items) {{
      if (item && item.isFragment) this.children.push(...item.children);
      else this.children.push(item);
    }}
  }}
  replaceChildren(...items) {{ this.children = []; this.append(...items); }}
  setAttribute(k, v) {{ this.attributes[k] = v; }}
  addEventListener(k, fn) {{ (this.listeners[k] ||= []).push(fn); }}
  click() {{ (this.listeners.click || []).forEach(fn => fn()); }}
}}
const document = {{
  createElement: tag => new Node(tag),
  createDocumentFragment: () => ({{isFragment: true, children: [], append(...items) {{ this.children.push(...items); }}}}),
}};
const elements = {{}};
const el = id => elements[id] ||= new Node('div');
const state = {{tab: 'journals', paging: emptyPaging(), items: []}};
let loaded = 0;
function acknowledgeDraft() {{ return true; }}
function loadList() {{ loaded++; }}
{helpers}
// 1) In-memory table() slices 300 rows into 120 + 120 + 60 pages.
const rows300 = Array.from({{length: 300}}, (_, i) => ({{id: i + 1}}));
const card = table('Big Snapshot', [['ID', r => r.id, true]], rows300);
const tbody = card.children[1].children[0].children[2];
const pager = card.children[2];
const countPage1 = tbody.children.length;
const pagerBtns = () => pager.children[1].children;
pagerBtns()[2].click(); // Next -> page 2
const countPage2 = tbody.children.length;
pagerBtns()[2].click(); // Next -> page 3
const countPage3 = tbody.children.length;
pagerBtns()[0].click(); // First -> page 1
const countBack1 = tbody.children.length;

// 2) Cursor pagination works across all 7 register tabs with per_page=120 and no page param.
elements.location = {{value: ''}};
elements.start = {{value: '2026-01-01'}};
elements.end = {{value: '2026-12-05'}};
elements.kind = {{value: ''}};
elements.search = {{value: ''}};
const perTab = {{}};
for (const tab of PAGED_TABS) {{
  state.tab = tab;
  resetPaging();
  state.items = Array.from({{length: 120}}, (_, i) => ({{id: i + 1}}));
  const f1 = filters();
  paginate({{has_more: true, next_cursor: 'tok-' + tab, per_page: 120}});
  const nav = el('pagination');
  const btns = nav.children[1].children;
  btns[2].click(); // Next
  const f2 = filters();
  btns[1].click(); // Previous
  const fBack = filters();
  perTab[tab] = {{
    hidden: nav.hidden,
    perPage: f1.per_page,
    hasOffsetPage: 'page' in f1,
    nextCursor: f2.cursor,
    backCursor: fBack.cursor || null,
  }};
}}
console.log(JSON.stringify({{countPage1, countPage2, countPage3, countBack1, perTab, loaded}}));
"""
    result = subprocess.run(['node', '-e', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert (out['countPage1'], out['countPage2'], out['countPage3'], out['countBack1']) == (120, 120, 60, 120)
    assert out['loaded'] == 14
    for tab in ('journals', 'expenses', 'assets', 'receivables', 'payables', 'inventory', 'invoices'):
        assert out['perTab'][tab] == {
            'hidden': False,
            'perPage': 120,
            'hasOffsetPage': False,
            'nextCursor': f'tok-{tab}',
            'backCursor': None,
        }


def test_journal_lines_lazy_load_on_expand_with_120_row_pagination():
    source = SOURCE.read_text(encoding='utf-8')
    helpers = '\n'.join(_function(source, name) for name in (
        'node', 'button', 'table', 'query', 'id', 'displayMoney', 'money', 'cents', 'fromCents', 'journalLines'))
    script = f"""
const API = '/api/accounting';
const PAGE_SIZE = 120;
const emptyPaging = () => ({{cursor: null, stack: [], nextCursor: null, hasMore: false, page: 1}});
class Node {{
  constructor(tag) {{
    this.tagName = tag; this.children = []; this.listeners = {{}}; this.attributes = {{}};
    this.textContent = ''; this.className = ''; this.disabled = false; this.open = false; this.value = '';
  }}
  append(...items) {{
    for (const item of items) {{
      if (item && item.isFragment) this.children.push(...item.children);
      else this.children.push(item);
    }}
  }}
  replaceChildren(...items) {{ this.children = []; this.append(...items); }}
  setAttribute(k, v) {{ this.attributes[k] = v; }}
  addEventListener(k, fn) {{ (this.listeners[k] ||= []).push(fn); }}
  emit(k) {{ (this.listeners[k] || []).forEach(fn => fn()); }}
}}
const document = {{
  createElement: tag => new Node(tag),
  createDocumentFragment: () => ({{isFragment: true, children: [], append(...items) {{ this.children.push(...items); }}}}),
}};
const el = () => ({{value: '2'}});
const state = {{list: 1}};
const token = () => ({{id: 1}});
const current = () => true;
const locationName = v => 'Loc ' + v;
const urls = [];
async function request(url) {{
  urls.push(url);
  return {{
    items: [{{location_id: 2, account_code: 'CASH', debit: '10.00', credit: '0.00'}}],
    has_more: true, next_cursor: 'line-next-1', per_page: 120,
  }};
}}
{helpers}
(async () => {{
  const widget = journalLines({{id: 77, line_count: 250}});
  const beforeExpandRequests = urls.length;
  const summaryText = widget.children[0].textContent;
  widget.open = true;
  widget.emit('toggle');
  await new Promise(r => setImmediate(r));
  const firstUrl = urls[0];
  // Click Next inside nested journal lines pager.
  const pager = widget.children[1].children[1];
  pager.children[1].children[1].emit('click');
  await new Promise(r => setImmediate(r));
  console.log(JSON.stringify({{beforeExpandRequests, summaryText, urls}}));
}})();
"""
    result = subprocess.run(['node', '-e', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out['beforeExpandRequests'] == 0
    assert out['summaryText'] == '250 lines'
    assert out['urls'][0] == '/api/accounting/journals/77/lines?location_id=2&per_page=120'
    assert out['urls'][1] == '/api/accounting/journals/77/lines?location_id=2&per_page=120&cursor=line-next-1'


def test_double_entry_modal_renders_debit_and_credit_ledgers_and_is_wired_to_vouchers():
    source = SOURCE.read_text(encoding='utf-8')
    template = ACCOUNTING_TEMPLATE.read_text(encoding='utf-8')

    assert 'id="accounting-double-entry-modal"' in template
    assert 'id="accounting-double-entry-summary"' in template
    assert 'id="accounting-double-entry-content"' in template
    assert 'Double Entry' in template

    render_list = _function(source, 'renderList')
    invoice_details = _function(source, 'invoiceDetails')
    for voucher_type in ('journal', 'expense', 'asset', 'receivable', 'payable', 'invoice'):
        assert f'openDoubleEntry("{voucher_type}"' in render_list
    assert 'openDoubleEntry("invoice"' in invoice_details

    helpers = '\n'.join(_function(source, name) for name in (
        'node', 'button', 'badge', 'sourceBadge', 'message', 'query', 'id',
        'cents', 'fromCents', 'money', 'displayMoney', 'renderDoubleEntry', 'openDoubleEntry',
    ))
    script = f"""
const API = '/api/accounting';
const PAGE_SIZE = 120;
const emptyPaging = () => ({{cursor: null, stack: [], nextCursor: null, hasMore: false, page: 1}});
class Node {{
  constructor(tag) {{
    this.tagName = tag; this.children = []; this.listeners = {{}}; this.attributes = {{}};
    this.textContent = ''; this.className = ''; this.disabled = false; this.hidden = false;
  }}
  append(...items) {{
    for (const item of items) {{
      if (item && item.isFragment) this.children.push(...item.children);
      else this.children.push(item);
    }}
  }}
  replaceChildren(...items) {{ this.children = []; this.append(...items); }}
  setAttribute(k, v) {{ this.attributes[k] = v; }}
  addEventListener(k, fn) {{ (this.listeners[k] ||= []).push(fn); }}
}}
const document = {{
  createElement: tag => new Node(tag),
  createDocumentFragment: () => ({{isFragment: true, children: [], append(...items) {{ this.children.push(...items); }}}}),
}};
const elements = {{}};
const el = name => elements[name] ||= new Node('div');
const state = {{live: true, doubleEntry: 0, doubleEntryAbort: null, status: {{currency: 'MMK'}}}};
const token = () => ({{id: 1}});
const current = () => true;
const online = () => true;
const usable = () => true;
const locationName = v => 'Loc ' + v;
function abortDoubleEntryRequest() {{}}
function error(msg) {{ throw new Error(msg); }}
let modalShown = false;
globalThis.bootstrap = {{Modal: {{getOrCreateInstance: () => ({{show() {{ modalShown = true; }}}})}}}};
const urls = [];
async function request(url) {{
  urls.push(url);
  return {{
    success: true,
    voucher: {{
      type: 'payable', id: 5, ref: 'ACV-11225', title: 'Supplier Bill · ACV-11225',
      subtitle: 'AYE CHAN EAIN · Total 987000.00 · Balance 0.00', date: '2026-04-01', currency: 'MMK',
    }},
    entries: [{{
      journal_id: 15, ref: 'PV-000015', date: '2026-04-01', source_type: 'supplier-payment',
      memo: 'Supplier payment: ACV-11225', currency: 'MMK', line_count: 2,
      total_debit: '987000.00', total_credit: '987000.00', balanced: true,
      has_more_lines: false, next_line_cursor: null,
      lines: [
        {{id: 1, ref: 'PV-000015', location_id: 1, location_name: 'Central Warehouse', account_code: 'AP',
          account_name: 'Accounts payable', account_type: 'liability', description: 'Supplier payment: ACV-11225',
          reference: 'payable:5', debit: '987000.00', credit: '0.00', side: 'debit', matched: true}},
        {{id: 2, ref: 'PV-000015', location_id: 1, location_name: 'Central Warehouse', account_code: 'CASH',
          account_name: 'Cash', account_type: 'asset', description: 'Supplier payment: ACV-11225',
          reference: 'payable:5', debit: '0.00', credit: '987000.00', side: 'credit', matched: true}},
      ],
    }}],
    total_debit: '987000.00', total_credit: '987000.00', balanced: true, has_more_entries: false,
  }};
}}
{helpers}
(async () => {{
  await openDoubleEntry('payable', 5);
  const card = elements['double-entry-content'].children[0];
  const table = card.children[1].children[0];
  const headers = table.children[0].children[0].children.map(th => th.textContent);
  const rows = table.children[1].children.map(tr => tr.children.map(td => td.textContent || td.children.map(c => c.textContent).join(' ')));
  const footer = table.children[2].children[0].children.map(td => td.textContent);
  const flowNode = elements['double-entry-summary'].children[2];
  const drChips = flowNode.children[0].children.map(c => c.textContent);
  const crChips = flowNode.children[2].children.map(c => c.textContent);
  console.log(JSON.stringify({{
    modalShown, urls, ref: elements['double-entry-ref'].textContent,
    headers, rows, footer, drChips, crChips,
    footerNote: elements['double-entry-footer-note'].textContent,
  }}));
}})();
"""
    result = subprocess.run(['node', '-e', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out['modalShown'] is True
    assert out['urls'] == ['/api/accounting/double-entry?voucher_type=payable&voucher_id=5&per_page=120']
    assert out['ref'] == 'ACV-11225'
    assert out['headers'] == ['Ref', 'Code', 'Account Description', 'Description', 'Location', 'Job', 'Local DR (MMK)', 'Local CR (MMK)']
    # Debit row has Local DR populated and Local CR blank; credit row has Local DR blank and Local CR populated.
    assert out['rows'][0][6] == '987,000'
    assert out['rows'][0][7] == ''
    assert out['rows'][1][6] == ''
    assert out['rows'][1][7] == '987,000'
    assert out['footer'] == ['Total', '987,000', '987,000']
    assert 'Accounts payable (AP)' in out['drChips']
    assert 'Cash (CASH)' in out['crChips']
    assert 'Balanced (DR = CR)' in out['footerNote']


def test_pay_supplier_prefills_valid_money_input_and_accepts_commas():
    source = SOURCE.read_text(encoding='utf-8')
    helpers = '\n'.join(_function(source, name) for name in (
        'node', 'id', 'cents', 'fromCents', 'money', 'displayMoney', 'options', 'field', 'payment'))
    script = f"""
const state = {{serial: 0}};
const cashOptions = [['CASH', 'Cash'], ['BANK', 'Bank']];
function makeEl(tag) {{
  return {{
    tag, children: [],
    append(...items) {{ this.children.push(...items); }},
    replaceChildren(...items) {{ this.children = items; }},
  }};
}}
const document = {{createElement: tag => makeEl(tag)}};
function Option(label, value) {{ return {{label, value}}; }}
function dated(row) {{ return field(row, 'date', 'Posting date', 'date', '2026-12-18'); }}
function postingDate(v) {{ return v; }}
let captured = null;
function openEditor(title, help, path, buildFields, buildPayload, opts) {{
  const row = makeEl('div');
  const controls = buildFields(row);
  captured = {{title, help, path, controls, buildPayload, opts}};
}}
{helpers}
payment('payables', {{id: 98, supplier_name: 'Kyaw Tun Store', reference: 'INV-0098', balance: '80000.00'}});
const amountInput = captured.controls.amount;
const pattern = new RegExp(`^(?:${{amountInput.pattern}})$`, 'v');
const initialValue = amountInput.value;
const initialMatchesPattern = pattern.test(initialValue);
const payloadInitial = captured.buildPayload(captured.controls);

amountInput.value = '80,000.00';
const commaMatchesPattern = pattern.test(amountInput.value);
const payloadComma = captured.buildPayload(captured.controls);

const invalidCases = ['1,23.45', '-50', '12.345', 'abc', ',100', '1,,000'];
const invalidPatternResults = invalidCases.map(v => pattern.test(v));
const invalidMoneyThrows = invalidCases.map(v => {{
  try {{ money(v); return false; }} catch (_) {{ return true; }}
}});

console.log(JSON.stringify({{
  help: captured.help,
  initialValue,
  initialMatchesPattern,
  payloadInitial,
  commaMatchesPattern,
  payloadComma,
  invalidPatternResults,
  invalidMoneyThrows,
}}));
"""
    result = subprocess.run(['node', '-e', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert 'Outstanding 80,000.00' in out['help']
    assert out['initialValue'] == '80000.00'
    assert out['initialMatchesPattern'] is True
    assert out['payloadInitial'] == {'date': '2026-12-18', 'amount': '80000.00', 'paid_from': 'CASH'}
    assert out['commaMatchesPattern'] is True
    assert out['payloadComma'] == {'date': '2026-12-18', 'amount': '80000.00', 'paid_from': 'CASH'}
    assert out['invalidPatternResults'] == [False] * 6
    assert out['invalidMoneyThrows'] == [True] * 6


def test_trial_balance_columns_period_lock_journal_and_asset_depreciation_guards():
    source = SOURCE.read_text(encoding='utf-8')
    helpers = '\n'.join(_function(source, name) for name in (
        'node', 'button', 'id', 'cents', 'fromCents', 'money', 'displayMoney',
        'date', 'postingDate', 'options', 'field', 'check', 'removableLine',
        'table', 'renderStatements', 'periodLock', 'newJournal', 'assetAction'))
    script = f"""
const state = {{
  serial: 0,
  status: {{currency: 'MMK', start_date: '2026-12-01', today: '2026-12-18', locked_through: null,
    locations: [{{id: 1, name: 'Central Warehouse', kind: 'warehouse', branch_id: null}}],
    accounts: [{{code: 'CASH', name: 'Cash', type: 'asset', control: false}},
               {{code: 'BANK', name: 'Bank', type: 'asset', control: false}}]}},
}};
const cashOptions = [['CASH', 'Cash'], ['BANK', 'Bank']];
const elements = {{}};
class Node {{
  constructor(tag) {{
    this.tag = tag; this.children = []; this.attributes = {{}}; this.listeners = {{}};
    this.className = ''; this.textContent = ''; this.value = '';
  }}
  append(...items) {{ items.forEach(item => {{ if (item?.tag === 'fragment') this.children.push(...item.children); else this.children.push(item); }}); }}
  replaceChildren(...items) {{ this.children = []; this.append(...items); }}
  setAttribute(k, v) {{ this.attributes[k] = v; }}
  addEventListener(k, fn) {{ this.listeners[k] = fn; }}
  dispatchEvent() {{}}
  remove() {{}}
  querySelector(sel) {{
    const m = sel.match(/\\[name="([^"]+)"\\]/);
    if (!m) return null;
    const find = n => {{
      if (n.name === m[1]) return n;
      for (const c of (n.children || [])) {{ const found = find(c); if (found) return found; }}
      return null;
    }};
    return find(this);
  }}
}}
const document = {{
  createElement: tag => new Node(tag),
  createDocumentFragment: () => new Node('fragment'),
}};
function Option(label, value) {{ return {{label, value}}; }}
function el(id) {{ return elements[id] ||= new Node('div'); }}
el('location').value = '1';
const today = () => state.status.today;
const locations = () => state.status.locations;
const locationName = v => locations().find(x => String(x.id) === String(v))?.name || String(v);
const locationOptions = () => locations().map(x => [x.id, x.name]);
const accountOptions = () => state.status.accounts.map(a => [a.code, a.name]);
const selectedLocation = () => null;
const value = (parent, name) => parent.querySelector(`[name="${{name}}"]`).value.trim();
function dated(row) {{ return field(row, 'date', 'Posting date', 'date', today()); }}
function exportLinks() {{}}
const captured = [];
function openEditor(title, help, path, buildFields, buildPayload, opts = {{}}) {{
  const row = new Node('div'), fields = new Node('fieldset');
  const controls = buildFields(row, fields);
  captured.push({{title, help, path, controls, buildPayload, opts}});
}}
{helpers}

// 1. Trial balance renders Debit and Credit columns
renderStatements({{
  title: 'Trial balance', kind: 'trial-balance', currency: 'MMK',
  start: '2026-12-01', end: '2026-12-18',
  totals: {{debit: '80000.00', credit: '80000.00', difference: '0.00'}},
  rows: [{{section: 'asset', code: 'CASH', label: 'Cash', amount: '80000.00', debit: '80000.00', credit: '0.00'}}],
}}, {{start: '2026-12-01', end: '2026-12-18'}});
const tbCard = elements.results.children[1];
const tbHeaders = tbCard.children[1].children[0].children[1].children[0].children.map(th => th.textContent);
const tbRow = tbCard.children[1].children[0].children[2].children[0].children.map(td => td.textContent);

// 2. Period lock does not require a single location and guards future dates
periodLock();
const lockCap = captured[captured.length - 1];
lockCap.controls.through.value = '2026-12-19';
let futureLockBlocked = false;
try {{ lockCap.buildPayload(lockCap.controls); }} catch (_) {{ futureLockBlocked = true; }}

// 3. Manual journal accepts blank unused Debit/Credit and comma amounts
newJournal();
const jCap = captured[captured.length - 1];
jCap.controls.memo.value = 'Move cash to bank';
const [l1, l2] = jCap.controls.lines.children;
const d1 = l1.querySelector('[name="debit"]'), c1 = l1.querySelector('[name="credit"]');
const d2 = l2.querySelector('[name="debit"]'), c2 = l2.querySelector('[name="credit"]');
l1.querySelector('[name="account"]').value = 'BANK';
d1.value = '12,500.00'; c1.value = '';
l2.querySelector('[name="account"]').value = 'CASH';
d2.value = ''; c2.value = '12,500.00';
const journalPayload = jCap.buildPayload(jCap.controls);

// 4. Asset depreciation blocks exceeding carrying_value - salvage_value
assetAction({{id: 7, name: 'Printer', carrying_value: '500.00', salvage_value: '100.00'}}, false);
const depCap = captured[captured.length - 1];
depCap.controls.amount.value = '450.00';
let overDeprBlocked = false;
try {{ depCap.buildPayload(depCap.controls); }} catch (_) {{ overDeprBlocked = true; }}
depCap.controls.amount.value = '400.00';
const depPayload = depCap.buildPayload(depCap.controls);

console.log(JSON.stringify({{
  tbHeaders, tbRow,
  lockOpts: lockCap.opts, futureLockBlocked,
  journalRequiredFlags: [d1.required, c1.required],
  journalPayload,
  depHelp: depCap.help, overDeprBlocked, depPayload,
}}));
"""
    result = subprocess.run(['node', '-e', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out['tbHeaders'] == ['Section', 'Account', 'Description', 'Debit', 'Credit']
    assert out['tbRow'] == ['asset', 'CASH', 'Cash', '80,000', '0']
    assert out['lockOpts'] == {'locationRequired': False}
    assert out['futureLockBlocked'] is True
    assert out['journalRequiredFlags'] == [False, False]
    assert out['journalPayload'] == {
        'date': '2026-12-18',
        'memo': 'Move cash to bank',
        'lines': [
            {'location_id': 1, 'account_code': 'BANK', 'debit': '12500.00', 'credit': '0.00'},
            {'location_id': 1, 'account_code': 'CASH', 'debit': '0.00', 'credit': '12500.00'},
        ],
    }
    assert 'Remaining depreciable 400' in out['depHelp']
    assert out['overDeprBlocked'] is True
    assert out['depPayload'] == {'date': '2026-12-18', 'amount': '400.00'}


def test_ledger_tab_and_job_fields_in_template_and_js():
    template = ACCOUNTING_TEMPLATE.read_text(encoding='utf-8')
    assert "('ledger', 'Ledger', 'bi-book')" in template
    assert 'id="accounting-job"' in template
    assert 'id="accounting-job-group"' in template

    source = SOURCE.read_text(encoding='utf-8')
    helpers = '\n'.join(_function(source, name) for name in (
        'node', 'button', 'id', 'cents', 'fromCents', 'money', 'displayMoney',
        'date', 'postingDate', 'options', 'field', 'removableLine',
        'table', 'newExpense', 'newJournal', 'renderLedger'))
    script = f"""
const state = {{
  serial: 0, list: 1, live: true,
  status: {{currency: 'MMK', start_date: '2026-12-01', today: '2026-12-18', locked_through: null,
    locations: [{{id: 1, name: 'Main Shop', kind: 'branch', branch_id: 1}}],
    accounts: [{{code: 'CASH', name: 'Cash', type: 'asset', control: false}},
               {{code: 'RENT', name: 'Rent', type: 'expense', control: false}}]}},
}};
const cashOptions = [['CASH', 'Cash'], ['BANK', 'Bank']];
const elements = {{}};
class Node {{
  constructor(tag) {{
    this.tag = tag; this.children = []; this.attributes = {{}}; this.listeners = {{}};
    this.className = ''; this.textContent = ''; this.value = '';
  }}
  append(...items) {{ items.forEach(item => {{ if (item?.tag === 'fragment') this.children.push(...item.children); else this.children.push(item); }}); }}
  replaceChildren(...items) {{ this.children = []; this.append(...items); }}
  setAttribute(k, v) {{ this.attributes[k] = v; }}
  addEventListener(k, fn) {{ this.listeners[k] = fn; }}
  dispatchEvent() {{}}
  remove() {{}}
  querySelector(sel) {{
    const m = sel.match(/\\[name="([^"]+)"\\]/);
    if (!m) return null;
    const find = n => {{
      if (n.name === m[1]) return n;
      for (const c of (n.children || [])) {{ const found = find(c); if (found) return found; }}
      return null;
    }};
    return find(this);
  }}
}}
const document = {{ createElement: tag => new Node(tag), createDocumentFragment: () => new Node('fragment') }};
function Option(label, value) {{ return {{label, value}}; }}
function el(id) {{ return elements[id] ||= new Node('div'); }}
el('location').value = '1';
const today = () => state.status.today;
const locations = () => state.status.locations;
const locationName = v => locations().find(x => String(x.id) === String(v))?.name || String(v);
const locationOptions = () => locations().map(x => [x.id, x.name]);
const accountOptions = () => state.status.accounts.map(a => [a.code, a.name]);
const value = (parent, name) => parent.querySelector(`[name="${{name}}"]`).value.trim();
function dated(row) {{ return field(row, 'date', 'Posting date', 'date', today()); }}
function rowActions() {{ return new Node('div'); }}
const exported = [];
function exportLinks(parent, path, params) {{ exported.push({{path, params}}); }}
const captured = [];
function openEditor(title, help, path, buildFields, buildPayload, opts = {{}}) {{
  const row = new Node('div'), fields = new Node('fieldset');
  const controls = buildFields(row, fields);
  captured.push({{title, path, controls, buildPayload, opts}});
}}
{helpers}

// 1. Expense with job
newExpense();
const expCap = captured[0];
expCap.controls.account.value = 'RENT';
expCap.controls.amount.value = '5000.00';
expCap.controls.payee.value = 'Landlord';
expCap.controls.description.value = 'Dec rent';
expCap.controls.job.value = 'JOB-RENT-12';
const expPayload = expCap.buildPayload(expCap.controls, {{location: 1}});

// 2. Manual journal with header job and per-line job
newJournal();
const jCap = captured[1];
jCap.controls.memo.value = 'Site work';
jCap.controls.job.value = 'JOB-SITE-A';
const [l1, l2] = jCap.controls.lines.children;
l1.querySelector('[name="account"]').value = 'RENT';
l1.querySelector('[name="debit"]').value = '1000.00';
l1.querySelector('[name="credit"]').value = '';
l2.querySelector('[name="account"]').value = 'CASH';
l2.querySelector('[name="debit"]').value = '';
l2.querySelector('[name="credit"]').value = '1000.00';
l2.querySelector('[name="job"]').value = 'JOB-CASH-B';
const jPayload = jCap.buildPayload(jCap.controls);

// 3. Render single-account ledger table
renderLedger({{
  account_code: 'CASH', account_name: 'Cash', location_name: 'Main Shop', currency: 'MMK',
  opening_balance: '10000.00', total_debit: '0.00', total_credit: '1000.00', closing_balance: '9000.00', row_count: 1,
  items: [{{
    id: 1, journal_id: 4, date: '2026-12-18', account_code: 'CASH', account_name: 'Cash',
    description: 'Site work', location_id: 1, location_name: 'Main Shop', job: 'JOB-CASH-B',
    debit: '0.00', credit: '1000.00', amount: '-1000.00', running_balance: '9000.00',
  }}],
}}, {{account_code: 'CASH', location_id: '1', cursor: 'abc', per_page: 120}});
const ledgerCard = elements.results.children[1];
const headers = ledgerCard.children[1].children[0].children[1].children[0].children.map(th => th.textContent);
const rowCells = ledgerCard.children[1].children[0].children[2].children[0].children.map(td => td.textContent);

console.log(JSON.stringify({{expPayload, jPayload, headers, rowCells, exported}}));
"""
    result = subprocess.run(['node', '-e', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out['expPayload']['job'] == 'JOB-RENT-12'
    assert out['jPayload']['job'] == 'JOB-SITE-A'
    assert out['jPayload']['lines'][1]['job'] == 'JOB-CASH-B'
    assert 'job' not in out['jPayload']['lines'][0]
    assert out['headers'] == ['Date', 'Journal', 'Account', 'Description', 'Location', 'Job', 'Debit', 'Credit', 'Amount', 'Balance', 'Actions']
    assert out['rowCells'][:10] == ['2026-12-18', '#4', 'CASH — Cash', 'Site work', 'Main Shop', 'JOB-CASH-B', '', '1,000', '-1,000', '9,000']
    assert out['exported'] == [{'path': '/ledger/export', 'params': {'account_code': 'CASH', 'location_id': '1'}}]




