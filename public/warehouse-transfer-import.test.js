const assert = require("node:assert/strict");
const {createWarehouseTransferImporter} = require("./warehouse-transfer-import.js");

(async () => {
  const states = [];
  let file = {name: "transfer.xlsx"};
  let targetBranchId = "2";
  let notes = "Weekly replenishment";
  let committedData = null;

  const importer = createWarehouseTransferImporter({
    file: () => file,
    ready: () => true,
    mapping: () => ({}),
    targetBranchId: () => targetBranchId,
    notes: () => notes,
    confirm: async () => true,
    columns: () => {},
    async request(path, payload) {
      if (path === "/api/warehouse/transfer/import/preview") {
        return {
          success: true,
          columns: ["Product ID", "Transfer Qty", "Target Branch"],
          mapping: {product_id: "Product ID", quantity: "Transfer Qty", target_branch: "Target Branch"},
          preview: {
            summary: {transfer: 3, skip: 1, error: 0, total_units: 45, branch_count: 2},
            rows: [],
          },
          warnings: [],
          preview_token: "wtx-tok-1",
        };
      }
      assert.equal(path, "/api/warehouse/transfer/import/commit");
      assert.equal(payload.preview_token, "wtx-tok-1");
      assert.equal(payload.target_branch_id, "2");
      assert.equal(payload.notes, "Weekly replenishment");
      return {
        success: true,
        transfers_count: 3,
        total_units: 45,
        batches: [{branch_id: 2, branch_name: "West Branch", items_count: 3, total_units: 45}],
      };
    },
    render: s => states.push(s),
    committed: d => { committedData = d; },
  });

  await importer.preview();
  assert.equal(importer.state().canCommit, true);

  // Changing target branch or notes invalidates commit eligibility until re-previewed
  targetBranchId = "3";
  assert.equal(importer.state().canCommit, false);
  targetBranchId = "2";
  assert.equal(importer.state().canCommit, true);

  notes = "Changed note";
  assert.equal(importer.state().canCommit, false);
  notes = "Weekly replenishment";
  assert.equal(importer.state().canCommit, true);

  await importer.commit();
  assert.equal(committedData?.total_units, 45);
  assert.equal(importer.state().canCommit, false);

  // Preview with errors must never allow commit
  const errImporter = createWarehouseTransferImporter({
    file: () => file,
    ready: () => true,
    mapping: () => ({}),
    targetBranchId: () => "",
    notes: () => "",
    confirm: async () => true,
    columns: () => {},
    async request() {
      return {
        success: true,
        columns: ["Product ID", "Transfer Qty"],
        mapping: {product_id: "Product ID", quantity: "Transfer Qty"},
        preview: {
          summary: {transfer: 1, skip: 0, error: 1, total_units: 5, branch_count: 1},
          rows: [],
        },
        warnings: [],
        preview_token: "wtx-tok-err",
      };
    },
    render: () => {},
    committed: () => {},
  });
  await errImporter.preview();
  assert.equal(errImporter.state().canCommit, false);

  console.log("warehouse-transfer-import.test.js passed");
})().catch(err => {
  console.error(err);
  process.exit(1);
});
