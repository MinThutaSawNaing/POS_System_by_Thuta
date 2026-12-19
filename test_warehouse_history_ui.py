"""Dedicated history UI regression coverage; no stock writes or live server required."""
from pathlib import Path
import shutil
import subprocess

import pytest

from test_delivery_actions_browser import BROWSER
from test_offline_sync_javascript import _run_node_script

SOURCE = (Path(__file__).parent / 'templates/dashboard.html').read_text(encoding='utf-8')
HISTORY = SOURCE.split('// ===== WAREHOUSE TRANSFER HISTORY =====', 1)[1].split(
    '// ===== END WAREHOUSE TRANSFER HISTORY =====', 1)[0]

HARNESS = r'''
let authorized=true, allowed=true, identity='one';
const branchesList=[{id:1,name:'Branch <One>',is_active:true},{id:2,name:'Old',is_active:false}];
const requests=[], printed=[];
function requireCapability(){return authorized;}
function warehouseTransferAllowed(){return allowed;}
function inventoryIdentity(){return identity;}
function escapeHtml(v){return String(v).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');}
function loadUrlInPrintFrame(url){printed.push(url); return true;}
const bootstrap={Modal:{getOrCreateInstance(){return{show(){}}}}};
function fetch(url){return new Promise(resolve=>requests.push({url,resolve}));}
function reply(i,items=[],extra={}){requests[i].resolve({ok:true,json:async()=>({items,total:41,page:1,per_page:20,total_pages:3,...extra})});}
function check(ok,message){if(!ok)throw Error(message);}
const row={id:42,reference:'WT-00000042',product_name:'Widget <safe>',created_at:'2026-01-01T10:00:00',
 target_branch_name:'Other branch',source_warehouse:'Shared warehouse',quantity:2,total_quantity:2,item_count:1,unit:'pcs',notes:'<script>bad<\/script>'};
const batchRow={id:50,reference:'WT-00000050',product_name:'Item A (+1 more)',created_at:'2026-01-02T10:00:00',
 target_branch_name:'Other branch',source_warehouse:'Shared warehouse',quantity:7,total_quantity:7,item_count:2,unit:'pcs',
 batch_number:'2 lots',notes:'Batch note',items:[
  {id:50,product_name:'Item A <safe>',quantity:3,unit:'pcs',sku:'SKU-A',batch_number:'LOT-1'},
  {id:51,product_name:'Item B',quantity:4,unit:'pcs',sku:'SKU-B',batch_number:'LOT-2'}
 ]};
'''

CASES = r'''
check(formatTransferHistoryTimestamp('2026-01-01T10:00:00')===new Date('2026-01-01T10:00:00Z').toLocaleString(),'Naive timestamps are UTC');
check(formatTransferHistoryTimestamp('2026-01-01T10:00:00Z')===new Date('2026-01-01T10:00:00Z').toLocaleString(),'Explicit UTC preserved');
check(formatTransferHistoryTimestamp('2026-01-01T16:30:00+06:30')===new Date('2026-01-01T10:00:00Z').toLocaleString(),'Explicit timezone preserved');
check(formatTransferHistoryTimestamp(null)==='-' && formatTransferHistoryTimestamp('invalid')==='-','Invalid timestamps safe');
const opened=showTransferHistoryModal();
check(requests.length===1,'Initial request');
let url=new URL(requests[0].url,'http://localhost');
check(!url.searchParams.has('branch_id') && url.searchParams.get('per_page')==='20','All branch paged contract');
reply(0,[batchRow,row]);await opened;
check(document.getElementById('transfer-history-table').innerHTML.includes('WT-00000042'),'Reference visible');
check(document.getElementById('transfer-history-table').innerHTML.includes('WT-00000050'),'Batch reference visible');
check(document.getElementById('transfer-history-table').innerHTML.includes('2 items'),'Batch item count badge visible');
check(document.getElementById('transfer-history-table').innerHTML.includes('<details>') && document.getElementById('transfer-history-table').innerHTML.includes('Item B'),'Expandable batch items rendered');
check(document.getElementById('transfer-history-table').innerHTML.includes('&lt;safe&gt;'),'Escaped names');
check(printWarehouseTransfer(42)===true && printed[0]==='/warehouse/transfers/42/print','Canonical hidden frame print');
check(printWarehouseTransfer(50)===true && printed[1]==='/warehouse/transfers/50/print','Batch print uses canonical frame');
check(printWarehouseTransfer('42/../9')===false && printWarehouseTransfer(99)===false,'Reject unknown IDs');
document.getElementById('transfer-history-search').value='Widget';
document.getElementById('transfer-history-branch').value='2';
document.getElementById('transfer-history-from').value='2026-01-01';
document.getElementById('transfer-history-to').value='2026-01-31';
const filtered=loadTransferHistory(1);
url=new URL(requests[1].url,'http://localhost');
check(url.searchParams.get('search')==='Widget' && url.searchParams.get('branch_id')==='2' && url.searchParams.get('date_to')==='2026-01-31','Filter query');
reply(1,[row]);await filtered;
const second=loadTransferHistory(2);reply(2,[row],{page:2});await second;
check(document.getElementById('transfer-history-page').textContent==='Page 2 of 3','Page label');
check(!document.getElementById('transfer-history-prev').disabled,'Previous enabled');
const old=loadTransferHistory(1),fresh=loadTransferHistory(1);
reply(4,[],{total:0,total_pages:0});await fresh;
reply(3,[row]);await old;
check(document.getElementById('transfer-history-table').innerHTML.includes('No transfers match'),'Stale response ignored');
check(printWarehouseTransfer(42)===false,'Empty results revoke print IDs');
const failed=loadTransferHistory(1);requests[5].resolve({ok:false,json:async()=>{throw Error('Must not parse');}});await failed;
check(document.getElementById('transfer-history-status').textContent.includes('Failed'),'HTTP error state');
const pending=loadTransferHistory(1);identity='two';reply(6,[row]);await pending;
check(!document.getElementById('transfer-history-table').innerHTML.includes('WT-00000042'),'Context stale ignored');
const closing=loadTransferHistory(1);
transferHistoryState.request++;transferHistoryState.ids.clear();
reply(7,[row]);await closing;
check(!document.getElementById('transfer-history-table').innerHTML.includes('WT-00000042'),'Closed modal response ignored');
document.getElementById('transfer-history-from').value='2026-02-01';
await loadTransferHistory(1);
check(requests.length===8 && document.getElementById('transfer-history-status').textContent.includes('From date'),'Invalid dates');
authorized=false;await showTransferHistoryModal();check(requests.length===8,'Permission guard');
'''


@pytest.mark.skipif(not shutil.which('node'), reason='Node required')
def test_history_pagination_filters_errors_stale_context_and_print():
    fields = ['transferHistoryModal', 'transfer-history-branch', 'transfer-history-search',
              'transfer-history-from', 'transfer-history-to', 'transfer-history-table',
              'transfer-history-status', 'transfer-history-prev', 'transfer-history-next', 'transfer-history-page']
    setup = 'const fields={};\n' + ''.join(
        f'fields[{name!r}]={{value:"",innerHTML:"",textContent:"",dataset:{{}},addEventListener(){{}}}};\n'
        for name in fields) + 'const document={getElementById:id=>fields[id]};\n'
    script = setup + HARNESS + HISTORY + '\n(async()=>{' + CASES + '\nconsole.log(JSON.stringify({passed:true}));})().catch(e=>{console.error(e);process.exit(1)});'
    try:
        assert _run_node_script(script)['passed']
    except subprocess.CalledProcessError as error:
        pytest.fail(error.stdout + error.stderr)


@pytest.mark.skipif(not BROWSER, reason='Local browser required')
@pytest.mark.parametrize('width', [1440, 390])
def test_history_real_dom_desktop_mobile(tmp_path, width):
    markup = SOURCE.split('<!-- Transfer History Modal -->', 1)[1].split('<!-- Confirmation Modal -->', 1)[0]
    script = HARNESS + HISTORY + '\n(async()=>{' + CASES + r'''
document.getElementById('transfer-history-table').innerHTML='<tr><td>Long wrapped product name</td></tr>';
const table=document.querySelector('#transferHistoryModal table');
check(table.parentElement.classList.contains('table-responsive'),'Mobile horizontal scroll container');
check(document.getElementById('transfer-history-filters').querySelectorAll('label').length===4,'Labelled filters');
check(document.querySelector('label[for="transfer-history-from"]').textContent.includes('UTC') && document.querySelector('label[for="transfer-history-to"]').textContent.includes('UTC'),'UTC filter dates labelled');
check(document.getElementById('transferHistoryModal').getAttribute('aria-labelledby')==='transferHistoryTitle','Accessible modal');
document.body.dataset.testResult='passed';
})().catch(e=>{document.body.dataset.testResult='failed';document.body.append(e.stack);});'''
    page = tmp_path / 'history.html'
    page.write_text('<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"><style>.table-responsive{overflow-x:auto}table{width:100%}td{overflow-wrap:anywhere}</style></head><body>' + markup + '<script>' + script + '</script></body></html>', encoding='utf-8')
    result = subprocess.run([BROWSER, '--headless', '--disable-gpu', '--no-sandbox', '--no-first-run',
                             '--no-default-browser-check', f'--user-data-dir={tmp_path / "profile"}',
                             f'--window-size={width},900', '--virtual-time-budget=3000', '--dump-dom', page.as_uri()],
                            capture_output=True, text=True, encoding='utf-8', timeout=60)
    assert 'data-test-result="passed"' in result.stdout, result.stdout[-6000:] + result.stderr[-1000:]