const assert = require("node:assert/strict");
const {createWarehouseImporter, createWarehouseVersionHistory} = require("./warehouse-import.js");

(async () => {
  const states = [];
  let file = {name: "warehouse.xlsx"};
  let mode = "update";
  let committedData = null;

  const importer = createWarehouseImporter({
    file: () => file,
    ready: () => true,
    mapping: () => ({}),
    duplicateMode: () => mode,
    commitMessage: () => "Daily count",
    confirm: async () => true,
    columns: () => {},
    async request(path, payload) {
      if (path === "/api/warehouse/import/preview") {
        return {
          success: true,
          columns: ["Warehouse ID", "Warehouse Qty"],
          mapping: {warehouse_id: "Warehouse ID", quantity: "Warehouse Qty"},
          preview: {summary: {create: 0, update: 2, delete: 0, skip: 0, error: 0}, rows: []},
          warnings: [],
          preview_token: "tok-123",
        };
      }
      assert.equal(path, "/api/warehouse/import/commit");
      assert.equal(payload.preview_token, "tok-123");
      assert.equal(payload.commit_message, "Daily count");
      return {success: true, summary: {create: 0, update: 2, delete: 0, skip: 0}, commit: {commit_hash: "abc12345"}};
    },
    render: s => states.push(s),
    committed: d => { committedData = d; },
  });

  await importer.preview();
  assert.equal(importer.state().canCommit, true);

  // Changing mode invalidates commit eligibility until re-previewed
  mode = "sync";
  assert.equal(importer.state().canCommit, false);
  mode = "update";
  assert.equal(importer.state().canCommit, true);

  await importer.commit();
  assert.equal(committedData?.commit?.commit_hash, "abc12345");
  assert.equal(importer.state().canCommit, false);

  // Version history state machine
  let restoredData = null;
  const history = createWarehouseVersionHistory({
    ready: () => true,
    restoreMessage: () => "Revert count",
    confirm: async () => true,
    async request(path, opts) {
      if (path === "/api/warehouse/import/commits") {
        return {success: true, commits: [{id: 1, commit_hash: "abc12345", message: "Daily count"}], retention_limit: 10};
      }
      if (path === "/api/warehouse/import/commits/1/restore/preview") {
        assert.equal(opts.body.target, "before");
        return {
          success: true,
          commit: {id: 1, commit_hash: "abc12345"},
          preview: {summary: {create: 0, update: 2, delete: 0, skip: 0, error: 0}, rows: []},
          warnings: [],
          restore_token: "rtok-1",
        };
      }
      if (path === "/api/warehouse/import/commits/1/restore/commit") {
        assert.equal(opts.body.restore_token, "rtok-1");
        return {success: true, summary: {create: 0, update: 2, delete: 0}, commit: {commit_hash: "def67890"}};
      }
      throw new Error("Unexpected path: " + path);
    },
    render: () => {},
    restored: d => { restoredData = d; },
  });

  await history.load();
  assert.equal(history.state().commits.length, 1);
  await history.previewRestore(1, "before");
  assert.equal(history.state().canRestore, true);
  await history.commitRestore();
  assert.equal(restoredData?.commit?.commit_hash, "def67890");
  assert.equal(history.state().canRestore, false);

  console.log("warehouse-import.test.js: all assertions passed");
})();
