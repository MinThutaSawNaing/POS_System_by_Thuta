"""Saved label profile editor/print behaviour, executing dashboard code in Node."""
import shutil
from pathlib import Path

import pytest

from test_offline_sync_javascript import _function, _run_node_script

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is required")
SOURCE = (Path(__file__).parent / "templates/dashboard.html").read_text(encoding="utf-8")
PROFILES = "//" + SOURCE.split("// Label profiles: saved print state", 1)[1].split(
    "function saveReceiptPrinterSettings()", 1
)[0]
HARNESS = r"""
const assert = require('node:assert/strict');
const fields = {};
function element() { return {value:'',checked:false,disabled:false,children:[],
  appendChild(el){this.children.push(el)}, append(...els){this.children.push(...els)},
  set textContent(text){this.text=text; this.children=[]},get textContent(){return this.text},
  remove(){},submit(){submitted=this.children}}; }
const document = {getElementById:id=>fields[id] || null,createElement:element,
  querySelectorAll:()=>[],body:{appendChild(){}}};
let currentBranch={id:1}, submitted=null, allowed=true;
const APP_SETTINGS={};
const toasts=[], requests=[];
function hasManagerAccess(){return allowed}
function requireCapability(){return allowed}
function showToast(...args){toasts.push(args)}
function saveSettingsPayload(payload,button,message,callback){
  requests.push(payload); callback({success:true,branch_id:currentBranch.id,...payload,
    label_profiles_revision:'saved-revision'});
}
"""


def run(body, extras=""):
    return _run_node_script(HARNESS + PROFILES + "\n" + extras + r"""
Object.keys(LABEL_PROFILE_FIELDS).concat(['label-profile-select','label-profile-name',
'label-profile-printer','label-profile-disabled','label-profile-default',
'barcode-label-profile','barcode-label-profile-summary']).forEach(id=>fields[id]=element());
acceptLabelProfiles({branch_id:1,label_geometry:{label_width_mm:40},label_profiles_revision:'initial-revision'});
""" + body + "\nconsole.log(JSON.stringify({ok:true}));")


def test_legacy_edit_duplicate_default_save_and_safe_names():
    run(r"""
assert.equal(labelProfileState.saved.profiles[0].id,'default');
assert.equal(fields['label-width-mm'].value,40);
captureLabelProfileEdits();assert.equal(labelProfileState.dirty,false);
fields['label-profile-name'].value='<img src=x onerror=alert(1)>';
fields['label-profile-printer'].value='Printer A';
fields['label-offset-x-mm'].value='2.5';
captureLabelProfileEdits();
assert.ok(fields['label-profile-select'].children[0].textContent.startsWith('<img'));
assert.equal(fields['label-profile-select'].children[0].innerHTML,undefined);
refreshLabelProfilesUI();
assert.equal(fields['label-offset-x-mm'].value,'2.5');
acceptLabelProfiles({branch_id:1,label_profiles:labelProfileState.saved,label_profiles_revision:'initial-revision'});
assert.equal(fields['label-offset-x-mm'].value,'2.5');
assert.equal(selectedLabelPrintProfile().geometry.label_offset_x_mm,0);
addLabelProfile(true);
assert.equal(labelProfileState.draft.profiles.length,2);
assert.notEqual(labelProfileState.selectedId,'default');
fields['label-profile-default'].checked=true;
captureLabelProfileEdits();
saveLabelPrintingSettings();
assert.equal(requests.length,1);
assert.deepEqual(Object.keys(requests[0]),['label_profiles','label_profiles_revision']);
assert.equal(requests[0].label_profiles_revision,'initial-revision');
assert.equal(requests[0].label_profiles.profiles[1].geometry.label_offset_x_mm,2.5);
assert.equal(labelProfileState.dirty,false);
labelProfileState.saving=false; // Stubbed synchronous save; real cleanup is a Promise microtask.
selectLabelProfile('default');
fields['label-profile-disabled'].checked=true;
captureLabelProfileEdits();saveLabelPrintingSettings();
assert.equal(fields['barcode-label-profile'].children.length,1);
""", _function(SOURCE, "saveLabelPrintingSettings"))


def test_validation_and_branch_isolation():
    run(r"""
fields['label-offset-y-mm'].value='11';
saveLabelPrintingSettings(); assert.equal(requests.length,0);
fields['label-offset-y-mm'].value='0';fields['label-columns'].value='1.5';
saveLabelPrintingSettings(); assert.equal(requests.length,0);
fields['label-columns'].value='3';fields['label-profile-disabled'].checked=true;
saveLabelPrintingSettings(); assert.equal(requests.length,0);
currentBranch={id:2};ensureLabelProfileBranch();
assert.equal(labelProfileState.saved,null);assert.equal(labelProfileState.dirty,false);
assert.equal(selectedLabelPrintProfile(),null);
assert.equal(fields['barcode-label-profile'].children.length,0);
acceptLabelProfiles({branch_id:1});assert.equal(labelProfileState.saved,null);
acceptLabelProfiles({branch_id:2});assert.equal(labelProfileState.saved.profiles[0].geometry.label_width_mm,32);
""", _function(SOURCE, "saveLabelPrintingSettings"))


def test_print_hidden_profile_and_no_helpers_compatibility():
    run(r"""
document.querySelectorAll=()=>[{getAttribute:()=> '7'}];
document.querySelector=()=>({value:'2'});
function dashboardIdentityUrl(){return '/print'}
function createPrintFrame(){return {name:'frame'}}
function navigatePrintFrame(frame,callback){callback();return true}
const bootstrap={Modal:{getInstance:()=>null}};
generateBarcodeLabels();
assert.equal(submitted.find(el=>el.name==='profile_id').value,'default');
assert.equal(submitted.find(el=>el.name==='label_profiles_revision').value,'initial-revision');
assert.equal(submitted.find(el=>el.name==='quantities').value,'{"7":2}');
currentBranch={id:2};submitted=null;
generateBarcodeLabels();assert.equal(submitted,null);
""", _function(SOURCE, "generateBarcodeLabels"))


def test_settings_load_integrates_profiles_in_network_and_offline_paths():
    load = _function(SOURCE, "loadSettings")
    assert load.count('acceptLabelProfiles(data)') == 2
    assert 'ensureLabelProfileBranch()' in load
    assert 'settingsBranchId' in load
    assert '++labelProfilesRefreshSequence' in load
    assert 'profilesSequence === labelProfilesRefreshSequence' in load
    # Native selects emit input before change: capturing that event would rebuild
    # the options and revert the user's selection before onchange can read it.
    assert "if (event.target.id !== 'label-profile-select') captureLabelProfileEdits()" in SOURCE


def test_startup_refresh_accepts_profiles_only_for_matching_branch():
    """Branch resolution can occur after the first settings response was ignored."""
    refresh = _function(SOURCE, "refreshAutomatedOfflineFetchOnStartup")
    assert '++labelProfilesRefreshSequence' in refresh
    _run_node_script(r"""
const assert = require('node:assert/strict');
let currentBranch={id:1};
const dashboardBranchStale=false, dashboardSessionStale=false;
const startupSettingsRequest=Promise.resolve();
const APP_SETTINGS={automatedOfflineFetch:false};
const accepted=[];
function acceptLabelProfiles(data){accepted.push(data)}
let responseBranch=1, switchDuringRequest=false;
async function fetch(){
  if(switchDuringRequest) currentBranch={id:2};
  return {ok:true,json:async()=>({branch_id:responseBranch,label_profiles:{
    profiles:[{id:'roll',name:'Saved roll'}],default_profile_id:'roll'}})};
}
""" + refresh + r"""
(async()=>{
  await refreshAutomatedOfflineFetchOnStartup();
  assert.equal(accepted.length,1);
  assert.equal(accepted[0].label_profiles.default_profile_id,'roll');
  responseBranch=2;
  await refreshAutomatedOfflineFetchOnStartup();
  assert.equal(accepted.length,1,'reject response from a different branch');
  responseBranch=1;switchDuringRequest=true;
  await refreshAutomatedOfflineFetchOnStartup();
  assert.equal(accepted.length,1,'reject old branch response after switching');
  console.log(JSON.stringify({ok:true}));
})().catch(error=>{console.error(error);process.exit(1)});
""")


def test_refresh_preserves_edit_base_and_rejects_old_branch_results():
    run(r"""
let responseBranch=1, remoteRevision='remote-two';
let switchDuringRequest=false;
async function fetch(){
  if(switchDuringRequest) currentBranch={id:2};
  const profiles=JSON.parse(JSON.stringify(labelProfileState.saved));
  profiles.profiles[0].name='Updated on another device';
  return {ok:true,json:async()=>({branch_id:responseBranch,
    label_profiles:profiles,label_profiles_revision:remoteRevision})};
}
(async()=>{
  fields['label-profile-name'].value='My unsaved edit';
  captureLabelProfileEdits();
  await refreshLabelProfilesFromServer();
  assert.equal(labelProfileState.saved.profiles[0].name,'Updated on another device');
  assert.equal(labelProfileState.draft.profiles[0].name,'My unsaved edit');
  assert.equal(labelProfileState.savedRevision,'remote-two');
  assert.equal(labelProfileState.baseRevision,'initial-revision');
  await refreshLabelProfilesFromServer(true);
  assert.equal(labelProfileState.dirty,false);
  assert.equal(labelProfileState.draft.profiles[0].name,'Updated on another device');
  assert.equal(labelProfileState.baseRevision,'remote-two');
  labelProfileState.saving=true;
  acceptLabelProfiles({branch_id:1,label_profiles:labelProfileState.saved,
    label_profiles_revision:'late-old-response'});
  assert.equal(labelProfileState.savedRevision,'remote-two');
  labelProfileState.saving=false;
  remoteRevision='remote-three';switchDuringRequest=true;
  assert.equal(await refreshLabelProfilesFromServer(),false);
  assert.equal(labelProfileState.savedRevision,'remote-two');
})().catch(error=>{console.error(error);process.exit(1)});
""")


def test_reload_does_not_discard_edits_typed_while_fetch_is_pending():
    run(r"""
let finish;
function fetch(){return new Promise(resolve=>{finish=resolve})}
(async()=>{
  const remote=JSON.parse(JSON.stringify(labelProfileState.saved));
  remote.profiles[0].name='Remote saved';
  const pending=refreshLabelProfilesFromServer(true);
  fields['label-profile-name'].value='Typed while loading';
  captureLabelProfileEdits();
  finish({ok:true,json:async()=>({branch_id:1,label_profiles:remote,label_profiles_revision:'remote'})});
  await pending;
  assert.equal(labelProfileState.draft.profiles[0].name,'Typed while loading');
  assert.equal(labelProfileState.saved.profiles[0].name,'Remote saved');
  assert.equal(labelProfileState.baseRevision,'initial-revision');
  assert.equal(labelProfileState.dirty,true);
})().catch(error=>{console.error(error);process.exit(1)});
""")