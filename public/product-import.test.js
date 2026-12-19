const test = require('node:test');
const assert = require('node:assert/strict');
const {createImporter, createVersionHistory} = require('./product-import.js');

function harness() {
  const h = {file: {name: 'products.xlsx'}, scope: 'manager:branch-1',
    mapping: {}, mode: 'skip', createCategories: false, autoGenerateCodes: false,
    requests: [], renders: [], confirmations: [], saved: 0};
  h.importer = createImporter({
    file: () => h.file, scope: () => h.scope, mapping: () => h.mapping,
    duplicateMode: () => h.mode,
    createCategories: () => h.createCategories,
    autoGenerateCodes: () => h.autoGenerateCodes,
    confirm: text => { h.confirmations.push(text); return h.confirmed !== false; },
    render: state => h.renders.push(state), committed: () => { h.saved++; },
    request: async (path, payload) => {
      h.requests.push({path, payload});
      if (h.reply) return h.reply(path, payload);
      return path.endsWith('/preview') ? {success: true, preview_token: 'signed-preview',
        columns: ['Product Name', 'Price'], mapping: {name: 'Product Name', price: 'Price'},
        preview: {rows: [{row: 2, name: 'Coffee', action: 'create'}],
          summary: {create: 1, update: 0, skip: 0, error: 0}, warnings: []}}
        : {success: true, summary: {create: 1, update: 0, skip: 0, error: 0}};
    },
  });
  return h;
}

test('a valid preview never saves until explicit confirmation', async () => {
  const h = harness();
  await h.importer.preview();
  assert.equal(h.requests.length, 1);
  assert.equal(h.saved, 0);
  assert.equal(h.importer.state().canCommit, true);
  h.confirmed = false;
  await h.importer.commit();
  assert.equal(h.requests.length, 1);
  h.confirmed = true;
  await h.importer.commit();
  assert.equal(h.requests[1].path, '/api/products/import/commit');
  assert.equal(h.requests[1].payload.preview_token, 'signed-preview');
  assert.match(h.confirmations[1], /1 new/);
  assert.equal(h.saved, 1);
  assert.equal(h.importer.state().canCommit, false);
});

test('changing file, mapping, duplicate mode or branch invalidates confirmation', async () => {
  for (const change of [h => { h.file = {name: 'other.xlsx'}; },
    h => { h.mapping = {price: 'Cost'}; }, h => { h.mode = 'update'; },
    h => { h.scope = 'manager:branch-2'; }, h => { h.createCategories = true; },
    h => { h.autoGenerateCodes = true; }]) {
    const h = harness(); await h.importer.preview(); change(h);
    await h.importer.commit();
    assert.equal(h.requests.length, 1);
    assert.equal(h.importer.state().canCommit, false);
  }
});

test('invalid rows and all-skipped files cannot be confirmed', async () => {
  for (const summary of [{create: 1, update: 0, skip: 0, error: 1},
    {create: 0, update: 0, skip: 2, error: 0}]) {
    const h = harness(); h.reply = async () => ({success: true, preview_token: 'token',
      preview: {rows: [], summary, warnings: []}});
    await h.importer.preview(); await h.importer.commit();
    assert.equal(h.importer.state().canCommit, false);
    assert.equal(h.requests.length, 1);
  }
});

test('late preview responses cannot revive discarded or different-branch imports', async () => {
  const h = harness(); let resolve;
  h.reply = () => new Promise(done => { resolve = done; });
  const pending = h.importer.preview();
  assert.equal(h.importer.state().busy, true);
  h.importer.invalidate();
  resolve({success: true, preview_token: 'old', preview: {
    rows: [], summary: {create: 1, update: 0, skip: 0, error: 0}}});
  await pending;
  assert.equal(h.importer.state().preview, null);
  assert.equal(h.importer.state().busy, false);
  assert.equal(h.importer.state().canCommit, false);
});

test('double clicks issue one commit and a failure requires a fresh preview', async () => {
  const h = harness(); await h.importer.preview(); let reject;
  h.reply = () => new Promise((resolve, fail) => { reject = fail; });
  const saving = h.importer.commit(); await h.importer.commit();
  assert.equal(h.requests.length, 2);
  reject(new Error('The preview is stale.'));
  await saving;
  assert.match(h.importer.state().error, /Preview again/);
  assert.equal(h.importer.state().canCommit, false);
  assert.equal(h.saved, 0);
});

test('successful completion is no longer busy when the modal dismisses', async () => {
  let importer, completionBusy;
  const h = harness();
  importer = createImporter({file: () => h.file, scope: () => h.scope,
    mapping: () => ({}), duplicateMode: () => 'skip', confirm: () => true,
    render() {}, committed() { completionBusy = importer.state().busy; },
    request: async path => path.endsWith('/preview') ? {success: true,
      preview_token: 'token', preview: {rows: [], summary: {create: 1, update: 0, skip: 0, error: 0}}}
      : {success: true, summary: {create: 1, update: 0, skip: 0, error: 0}},
  });
  await importer.preview(); await importer.commit();
  assert.equal(completionBusy, false);
});

function styledHarness() {
  const state = {requests: [], saved: 0, answer: null, busyWhileAsking: null};
  // A stable file object mirrors the real <input> file, which is the same value
  // every time it is read (the importer compares it by identity).
  const file = {name: 'products.xlsx'};
  const importer = createImporter({
    file: () => file, scope: () => 'manager:branch-1',
    mapping: () => ({}), duplicateMode: () => 'skip', createCategories: () => false,
    // The dashboard's confirmation is a Bootstrap window, so it answers later.
    confirm: () => new Promise(resolve => {
      state.answer = resolve;
      state.busyWhileAsking = importer.state().busy;
    }),
    render() {}, committed() { state.saved++; },
    request: async (path, payload) => {
      state.requests.push({path, payload});
      return path.endsWith('/preview')
        ? {success: true, preview_token: 'token', preview: {
            rows: [], summary: {create: 2, update: 1, skip: 0, error: 0}}}
        : {success: true, summary: {create: 2, update: 1, skip: 0, error: 0}};
    },
  });
  return {state, importer};
}

test('a styled confirmation window is awaited and cannot be double committed', async () => {
  const {state, importer} = styledHarness();
  await importer.preview();
  const committing = importer.commit();
  assert.equal(state.busyWhileAsking, false);
  assert.equal(importer.state().confirming, true);
  assert.equal(importer.state().canCommit, false);
  // A second click while the window is open must not queue another import.
  await importer.commit();
  assert.equal(state.requests.length, 1);
  state.answer(true);
  await committing;
  assert.equal(state.requests[1].path, '/api/products/import/commit');
  assert.equal(state.requests[1].payload.preview_token, 'token');
  assert.equal(state.saved, 1);
  assert.equal(importer.state().confirming, false);
  assert.equal(importer.state().canCommit, false);
});

test('declining the confirmation window keeps the preview ready to commit', async () => {
  const {state, importer} = styledHarness();
  await importer.preview();
  const committing = importer.commit();
  state.answer(false);
  await committing;
  assert.equal(state.requests.length, 1);
  assert.equal(state.saved, 0);
  assert.equal(importer.state().confirming, false);
  assert.equal(importer.state().canCommit, true);
});

test('delete-only sync imports can be confirmed and forward optional commit messages', async () => {
  const h = harness();
  h.mode = 'sync';
  h.commitNote = 'Remove discontinued items';
  h.importer = createImporter({
    file: () => h.file, scope: () => h.scope, mapping: () => h.mapping,
    duplicateMode: () => h.mode, createCategories: () => false,
    commitMessage: () => h.commitNote,
    confirm: (text, summary) => { h.confirmations.push({text, summary}); return true; },
    render: state => h.renders.push(state), committed: () => { h.saved++; },
    request: async (path, payload) => {
      h.requests.push({path, payload});
      return path.endsWith('/preview')
        ? {success: true, preview_token: 'sync-token', columns: ['Product ID', 'Action'],
            mapping: {product_id: 'Product ID', action: 'Action'},
            preview: {rows: [{row: 2, name: 'Old Tea', action: 'delete'}],
              summary: {create: 0, update: 0, delete: 1, skip: 0, error: 0}, warnings: []}}
        : {success: true, summary: {create: 0, update: 0, delete: 1, skip: 0, error: 0},
            commit: {commit_hash: 'abcd1234'}};
    },
  });
  await h.importer.preview();
  assert.equal(h.importer.state().canCommit, true);
  assert.equal(h.requests[0].payload.duplicate_mode, 'sync');
  await h.importer.commit();
  assert.equal(h.requests.length, 2);
  assert.equal(h.requests[1].payload.commit_message, 'Remove discontinued items');
  assert.match(h.confirmations[0].text, /delete 1 product/);
  assert.equal(h.confirmations[0].summary.delete, 1);
  assert.equal(h.saved, 1);
});

test('version history loads commits, previews restore, and requires explicit confirmation', async () => {
  const requests = [];
  const confirmations = [];
  let restoredCount = 0;
  let confirmAnswer = null;
  const history = createVersionHistory({
    scope: () => '1',
    restoreMessage: () => 'Revert morning mistake',
    confirm: (message, summary) => new Promise(resolve => {
      confirmations.push({message, summary});
      confirmAnswer = resolve;
    }),
    render() {},
    restored() { restoredCount++; },
    request: async (path, opts) => {
      requests.push({path, opts});
      if (path.startsWith('/api/products/import/commits?')) {
        return {
          success: true, retention_limit: 10, min_guaranteed_commits: 3,
          commits: [
            {id: 3, commit_hash: 'ccc33333', message: 'Day 3'},
            {id: 2, commit_hash: 'bbb22222', message: 'Day 2'},
            {id: 1, commit_hash: 'aaa11111', message: 'Day 1'},
          ],
        };
      }
      if (path.endsWith('/restore/preview')) {
        return {
          success: true,
          commit: {id: 1, commit_hash: 'aaa11111', scope: 'current', target_branch_ids: [1]},
          target: 'after',
          preview: {rows: [{name: 'Tea', action: 'update'}],
            summary: {create: 0, update: 1, delete: 0, skip: 0, protected: 0, error: 0}},
          warnings: [],
          restore_token: 'restore-signed-1',
        };
      }
      return {
        success: true,
        summary: {create: 0, update: 1, delete: 0, skip: 0, protected: 0},
        commit: {id: 4, commit_hash: 'ddd44444', kind: 'rollback'},
      };
    },
  });

  await history.load();
  assert.equal(history.state().commits.length, 3);
  assert.equal(history.state().canRestore, false);

  await history.previewRestore(1, 'after');
  assert.equal(history.state().canRestore, true);
  history.clearDetail();
  assert.equal(history.state().canRestore, false);
  assert.equal(history.state().commits.length, 3);
  await history.previewRestore(1, 'after');
  assert.equal(history.state().canRestore, true);

  // Declining confirmation must never commit the rollback and keeps preview ready.
  const firstAttempt = history.commitRestore();
  assert.equal(history.state().confirming, true);
  await history.commitRestore(); // Double-click ignored while confirming
  assert.equal(confirmations.length, 1);
  confirmAnswer(false);
  await firstAttempt;
  assert.equal(restoredCount, 0);
  assert.equal(history.state().canRestore, true);

  // Approving confirmation sends signed token and optional rollback note.
  const secondAttempt = history.commitRestore();
  confirmAnswer(true);
  await secondAttempt;
  assert.equal(restoredCount, 1);
  const commitReq = requests[requests.length - 1];
  assert.equal(commitReq.path, '/api/products/import/commits/1/restore/commit');
  assert.equal(commitReq.opts.body.restore_token, 'restore-signed-1');
  assert.equal(commitReq.opts.body.commit_message, 'Revert morning mistake');
  assert.equal(confirmations[1].summary.isRollback, true);
  assert.equal(history.state().canRestore, false);
});