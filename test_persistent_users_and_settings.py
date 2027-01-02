"""Regression tests ensuring User Management and global Settings persist across branches."""

import io
import os
import shutil
import tempfile
import unittest
import uuid
from pathlib import Path

from werkzeug.security import generate_password_hash

import app as app_module
from app import (
    ACCOUNT_BARRIER_PASSWORD_SETTING,
    ACCOUNT_BARRIER_USERNAME_SETTING,
    AppSetting,
    Branch,
    User,
    app,
    branch_setting_key,
    db,
    set_setting,
)
from test_offline_sync_javascript import _function, _run_node_script


DASHBOARD_SOURCE = (Path(__file__).parent / 'templates' / 'dashboard.html').read_text(encoding='utf-8')

VALID_PNG = (
    b'\x89PNG\r\n\x1a\n'
    b'\x00\x00\x00\x0dIHDR'
    b'\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00'
    b'\x1f\x15\xc4\x89'
    b'\x00\x00\x00\x0dIDAT\x08\xd7c\xf8\xcf\xc0\xf0\x1f\x00\x05\x00\x01\xff'
    b'\x89\x99=\x1d'
    b'\x00\x00\x00\x00IEND\xaeB`\x82'
)


class PersistentUsersAndSettingsTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True)
        self.context = app.app_context()
        self.context.push()
        self.created_user_ids = []
        self.created_branch_ids = []
        self.original_mmqr_folder = app.config['MMQR_FOLDER']
        self.test_mmqr_folder = tempfile.mkdtemp(prefix='pos-persist-mmqr-')
        app.config['MMQR_FOLDER'] = self.test_mmqr_folder

        self._saved_settings = {}
        for key in (
            'automated_offline_fetch',
            'mmqr_filename',
            'currency_code',
            ACCOUNT_BARRIER_USERNAME_SETTING,
            ACCOUNT_BARRIER_PASSWORD_SETTING,
        ):
            row = AppSetting.query.filter_by(key=key).first()
            self._saved_settings[key] = row.value if row else None

        set_setting(ACCOUNT_BARRIER_USERNAME_SETTING, 'persist_master')
        set_setting(ACCOUNT_BARRIER_PASSWORD_SETTING, generate_password_hash('PersistMaster!123'))

        self.default_branch = Branch.query.filter_by(is_active=True).order_by(Branch.is_default.desc(), Branch.id.asc()).first()
        self.manager = User.query.filter_by(role='manager').first()
        self.assertIsNotNone(self.default_branch)
        self.assertIsNotNone(self.manager)

    def tearDown(self):
        if self.created_user_ids:
            User.query.filter(User.id.in_(self.created_user_ids)).delete(synchronize_session=False)
        for bid in self.created_branch_ids:
            AppSetting.query.filter(AppSetting.key.like(f'branch_{bid}_%')).delete(synchronize_session=False)
        if self.created_branch_ids:
            Branch.query.filter(Branch.id.in_(self.created_branch_ids)).delete(synchronize_session=False)
        for key, value in self._saved_settings.items():
            row = AppSetting.query.filter_by(key=key).first()
            if value is None:
                if row:
                    db.session.delete(row)
            elif row:
                row.value = value
            else:
                db.session.add(AppSetting(key=key, value=value))
        db.session.commit()
        app.config['MMQR_FOLDER'] = self.original_mmqr_folder
        shutil.rmtree(self.test_mmqr_folder, ignore_errors=True)
        self.context.pop()

    def _client(self, branch_id=None, role='manager', user_id=None):
        client = app.test_client()
        with client.session_transaction() as sess:
            sess['user_id'] = user_id or self.manager.id
            sess['username'] = self.manager.username
            sess['role'] = role
            sess['branch_id'] = branch_id or self.default_branch.id
        return client

    def _unlock_barrier(self, client):
        challenge = client.get('/api/account_barrier/challenge').get_json()
        unlock = client.post('/api/account_barrier/unlock', json={
            'username': 'persist_master',
            'password': 'PersistMaster!123',
            'captcha_answer': int(challenge['question']),
        })
        self.assertEqual(unlock.status_code, 200, unlock.get_data(as_text=True))

    def _create_branch(self, client, suffix=None):
        tag = (suffix or uuid.uuid4().hex[:6]).upper()
        resp = client.post('/api/branches', json={
            'name': f'Branch {tag}',
            'code': f'BR-{tag}',
        })
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        branch_id = resp.get_json()['branch']['id']
        self.created_branch_ids.append(branch_id)
        return resp.get_json()['branch']

    def test_users_tab_persists_across_newly_created_branches_and_allows_cross_branch_crud(self):
        client = self._client()
        self._unlock_barrier(client)

        # Create a user assigned to the default branch
        u1_name = f'persist_cashier_{uuid.uuid4().hex[:6]}'
        create_resp = client.post('/api/users', json={
            'username': u1_name,
            'password': 'StrongPassword!1',
            'role': 'cashier',
        })
        self.assertEqual(create_resp.status_code, 201, create_resp.get_data(as_text=True))
        u1 = User.query.filter_by(username=u1_name).first()
        self.assertIsNotNone(u1)
        self.created_user_ids.append(u1.id)
        self.assertEqual(u1.branch_id, self.default_branch.id)

        # Create a brand new branch and switch to it
        new_branch = self._create_branch(client, 'NEWU')
        switch_resp = client.post(f"/api/branches/switch/{new_branch['id']}")
        self.assertEqual(switch_resp.status_code, 200)

        # GET /api/users on the new branch MUST still return existing users from Branch 1
        all_users = client.get('/api/users').get_json()
        by_id = {row['id']: row for row in all_users}
        self.assertIn(self.manager.id, by_id)
        self.assertIn(u1.id, by_id)
        self.assertEqual(by_id[u1.id]['branch_id'], self.default_branch.id)
        self.assertEqual(by_id[u1.id]['branch_name'], self.default_branch.name)

        # Paged search works across username, ID, and branch name
        paged_by_name = client.get(f'/api/users?page=1&per_page=10&q={u1_name}').get_json()
        self.assertEqual([row['id'] for row in paged_by_name['items']], [u1.id])
        paged_by_id = client.get(f'/api/users?page=1&per_page=100&q={u1.id}').get_json()
        self.assertIn(u1.id, [row['id'] for row in paged_by_id['items']])
        paged_by_branch = client.get(f'/api/users?page=1&per_page=100&q={self.default_branch.name}').get_json()
        self.assertIn(u1.id, [row['id'] for row in paged_by_branch['items']])
        by_branch_filter = client.get(f"/api/users?branch_id={self.default_branch.id}").get_json()
        self.assertIn(u1.id, [row['id'] for row in by_branch_filter])
        self.assertEqual(client.get('/api/users?branch_id=invalid').status_code, 400)

        # Manager on the new branch can view, edit (including reassign branch), and delete Branch 1's user
        detail = client.get(f'/api/users/{u1.id}')
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.get_json()['branch_name'], self.default_branch.name)

        before_version = int(u1.email_auth_version or 0)
        update_resp = client.put(f'/api/users/{u1.id}', json={
            'username': u1_name,
            'role': 'cashier',
            'branch_id': new_branch['id'],
        })
        self.assertEqual(update_resp.status_code, 200, update_resp.get_data(as_text=True))
        db.session.expire_all()
        reloaded = db.session.get(User, u1.id)
        self.assertEqual(reloaded.branch_id, new_branch['id'])
        self.assertEqual(reloaded.email_auth_version, before_version + 1)

        # Invalid or inactive branch assignment is rejected cleanly
        self.assertEqual(
            client.put(f'/api/users/{u1.id}', json={'username': u1_name, 'role': 'cashier', 'branch_id': 999999}).status_code,
            400,
        )
        self.assertEqual(
            client.put(f'/api/users/{u1.id}', json={'username': u1_name, 'role': 'cashier', 'branch_id': True}).status_code,
            400,
        )

        # Creating a user with explicit branch_id works regardless of active branch
        u2_name = f'persist_explicit_{uuid.uuid4().hex[:6]}'
        create_explicit = client.post('/api/users', json={
            'username': u2_name,
            'password': 'StrongPassword!2',
            'role': 'cashier',
            'branch_id': self.default_branch.id,
        })
        self.assertEqual(create_explicit.status_code, 201, create_explicit.get_data(as_text=True))
        u2 = User.query.filter_by(username=u2_name).first()
        self.created_user_ids.append(u2.id)
        self.assertEqual(u2.branch_id, self.default_branch.id)

        # Deleting a user belonging to Branch 1 while active on Branch 2 succeeds
        delete_resp = client.delete(f'/api/users/{u2.id}')
        self.assertEqual(delete_resp.status_code, 200)
        self.assertIsNone(db.session.get(User, u2.id))
        self.created_user_ids.remove(u2.id)

        # Cashiers remain blocked from User Management API
        cashier_client = self._client(branch_id=new_branch['id'], role='cashier', user_id=u1.id)
        self.assertEqual(cashier_client.get('/api/users').status_code, 403)
        self.assertEqual(cashier_client.get(f'/api/users/{u1.id}').status_code, 403)

    def test_automated_offline_fetch_and_mmqr_persist_across_new_branches(self):
        client = self._client()
        # Enable automated_offline_fetch, set currency, and upload MMQR on default branch
        save_resp = client.put('/api/settings', json={
            'branch_id': self.default_branch.id,
            'automated_offline_fetch': True,
            'currency_code': 'MMK',
        })
        self.assertEqual(save_resp.status_code, 200, save_resp.get_data(as_text=True))
        self.assertTrue(save_resp.get_json()['automated_offline_fetch'])

        mmqr_resp = client.post(
            '/api/settings/mmqr',
            data={'branch_id': str(self.default_branch.id), 'mmqr': (io.BytesIO(VALID_PNG), 'store_mmqr.png')},
            content_type='multipart/form-data',
        )
        self.assertEqual(mmqr_resp.status_code, 200, mmqr_resp.get_data(as_text=True))
        uploaded_mmqr_url = mmqr_resp.get_json()['mmqr_url']
        self.assertTrue(uploaded_mmqr_url)

        # Create a brand new branch and switch to it
        new_branch = self._create_branch(client, 'NEWS')
        self.assertEqual(client.post(f"/api/branches/switch/{new_branch['id']}").status_code, 200)

        # Settings must stay persistent on the new branch
        new_settings = client.get('/api/settings').get_json()
        self.assertEqual(new_settings['branch_id'], new_branch['id'])
        self.assertTrue(new_settings['automated_offline_fetch'])
        self.assertEqual(new_settings['currency_code'], 'MMK')
        self.assertEqual(new_settings['mmqr_url'], uploaded_mmqr_url)

        # Deleting MMQR from Branch 2 removes it globally across Branch 1 too
        del_resp = client.delete(f"/api/settings/mmqr?branch_id={new_branch['id']}")
        self.assertEqual(del_resp.status_code, 200)
        self.assertIsNone(del_resp.get_json()['mmqr_url'])
        self.assertEqual(client.post(f'/api/branches/switch/{self.default_branch.id}').status_code, 200)
        self.assertIsNone(client.get('/api/settings').get_json()['mmqr_url'])

    def test_legacy_branch_scoped_mmqr_carries_over_to_new_branch(self):
        client = self._client()
        # Simulate an older database that only has a branch-scoped MMQR setting
        AppSetting.query.filter_by(key='mmqr_filename').delete(synchronize_session=False)
        legacy_file = f'{uuid.uuid4().hex}.png'
        with open(os.path.join(self.test_mmqr_folder, legacy_file), 'wb') as handle:
            handle.write(VALID_PNG)
        legacy_key = branch_setting_key(self.default_branch.id, 'mmqr_filename')
        db.session.add(AppSetting(key=legacy_key, value=legacy_file))
        db.session.commit()
        try:
            new_branch = self._create_branch(client, 'LEGM')
            self.assertEqual(client.post(f"/api/branches/switch/{new_branch['id']}").status_code, 200)
            settings = client.get('/api/settings').get_json()
            self.assertEqual(settings['mmqr_url'], f'/uploads/mmqr/{legacy_file}')
        finally:
            AppSetting.query.filter_by(key=legacy_key).delete(synchronize_session=False)
            db.session.commit()

    def test_dashboard_startup_refresh_hydrates_all_settings_after_branch_reload(self):
        refresh = _function(DASHBOARD_SOURCE, 'refreshAutomatedOfflineFetchOnStartup')
        result = _run_node_script(r"""
const assert = require('node:assert/strict');
let currentBranch = {id: 9};
let dashboardBranchStale = false, dashboardSessionStale = false;
let startupSettingsRequest = Promise.resolve();
let automatedOfflineFetchBranchId = null, automatedOfflineFetchEnabled = false;
const APP_SETTINGS = {labelGeometry: {}, receiptCustomization: {}};
const nodes = {
  'pos-offline-mode': {textContent: 'Automated offline fetch: Off'},
  'settings-automated-offline-fetch': {value: 'off'},
};
const document = {getElementById: key => nodes[key] || null};
let applied = 0, aiLoaded = 0, payLoaded = 0, poApplied = null;
function applySettingsUI() { applied++; }
function loadAISettings() { aiLoaded++; }
function loadPaymentSettings() { payLoaded++; }
function setPoTemplateFromSettings(tpl) { poApplied = tpl; }
function hasCapability(cap) { return cap === 'admin'; }
function currencySuffixFromCode(code) { return code === 'MMK' ? ' MMK' : '$'; }
function settingsCacheKey(id) { return `settings:${id}`; }
function offlineCacheGet() { return null; }
function offlineCacheSet() {}
async function fetch() {
  return {
    ok: true,
    json: async () => ({
      branch_id: 9,
      pos_name: 'Parrot POS',
      currency_code: 'MMK',
      currency_suffix: ' MMK',
      automated_offline_fetch: true,
      mmqr_url: '/uploads/mmqr/store.png',
      receipt_paper_size: 'THERMAL_58MM',
      po_template: {page_size: 'A4'},
    }),
  };
}
""" + refresh + r"""
(async () => {
  await refreshAutomatedOfflineFetchOnStartup();
  assert.equal(APP_SETTINGS.automatedOfflineFetch, true);
  assert.equal(APP_SETTINGS.currencyCode, 'MMK');
  assert.equal(APP_SETTINGS.mmqrUrl, '/uploads/mmqr/store.png');
  assert.equal(APP_SETTINGS.receiptPaperSize, 'THERMAL_58MM');
  assert.deepEqual(poApplied, {page_size: 'A4'});
  assert.equal(applied, 1);
  assert.equal(aiLoaded, 1);
  assert.equal(payLoaded, 1);
  assert.equal(nodes['pos-offline-mode'].textContent, 'Automated offline fetch: On');
  assert.equal(nodes['settings-automated-offline-fetch'].value, 'on');
  console.log(JSON.stringify({passed: true}));
})().catch(err => { console.error(err); process.exit(1); });
""")
        self.assertTrue(result['passed'])

    def test_dashboard_users_tab_markup_is_persistent_across_all_branches(self):
        self.assertIn('id="users-branch-indicator"', DASHBOARD_SOURCE)
        users_header = DASHBOARD_SOURCE.split('id="users-section"', 1)[1].split('<div class="row mb-3">', 1)[0]
        self.assertIn('All Branches', users_header)
        self.assertIn('id="add-user-branch"', DASHBOARD_SOURCE)
        self.assertIn('id="edit-user-branch"', DASHBOARD_SOURCE)
        self.assertNotIn('users-active-branch-name', DASHBOARD_SOURCE)
        self.assertIn('Applies across all branches.', DASHBOARD_SOURCE)


if __name__ == '__main__':
    unittest.main()
