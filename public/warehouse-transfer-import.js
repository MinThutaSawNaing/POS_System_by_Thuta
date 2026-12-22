/* Bulk warehouse-to-branch transfers via Excel/CSV template export & import.
 * Always previewed with a signed state token and explicitly confirmed. */
(function (root) {
  "use strict";

  function transferCount(summary) {
    return Number(summary?.transfer) || 0;
  }

  function createWarehouseTransferImporter(env) {
    let busy = false, preview = null, token = null, error = "", snapshot = null;
    let confirming = false;
    let revision = 0;

    const settings = () => ({
      file: env.file(),
      ready: env.ready(),
      mapping: JSON.stringify(env.mapping()),
      target_branch_id: String(env.targetBranchId?.() || "").trim(),
      notes: String(env.notes?.() || "").trim(),
    });
    const unchanged = saved => {
      const current = settings();
      return saved && current.file === saved.file && current.ready === saved.ready &&
        current.mapping === saved.mapping &&
        current.target_branch_id === saved.target_branch_id &&
        current.notes === saved.notes;
    };
    const canCommit = () => !busy && !confirming && !!token && unchanged(snapshot) &&
      !preview?.summary?.error && transferCount(preview?.summary) > 0;
    const state = () => ({busy, confirming, preview, error, canCommit: canCommit()});
    const render = () => env.render(state());

    function invalidate() {
      revision++; token = null; preview = null; snapshot = null; error = "";
      render();
    }

    function payload(saved) {
      return {
        file: saved.file,
        mapping: JSON.parse(saved.mapping),
        target_branch_id: saved.target_branch_id,
        notes: saved.notes,
      };
    }

    async function inspect() {
      if (busy) return;
      const saved = settings(), ownRevision = ++revision;
      token = null; preview = null; snapshot = null; error = "";
      if (!saved.file || !saved.ready) {
        error = "Choose a spreadsheet first."; render(); return;
      }
      busy = true; render();
      try {
        const data = await env.request("/api/warehouse/transfer/import/preview", payload(saved));
        if (revision !== ownRevision || !unchanged(saved)) return;
        if (!data.success) throw new Error(data.message || "Could not preview the transfer spreadsheet.");
        env.columns?.(data.columns || [], data.mapping || {});
        preview = {...data.preview, warnings: data.preview?.warnings || data.warnings || []};
        token = data.preview_token; snapshot = settings();
      } catch (reason) {
        if (revision === ownRevision) error = reason.message;
      } finally { busy = false; render(); }
    }

    async function commit() {
      if (!canCommit()) return;
      const s = preview.summary;
      const units = Number(s.total_units) || 0;
      const branches = Number(s.branch_count) || 0;
      const message = `Transfer ${units.toLocaleString()} unit(s) across ${s.transfer} line(s) to ${branches} branch(es)?`;
      confirming = true; render();
      let confirmed = false;
      try { confirmed = await env.confirm(message, {...s}); }
      finally { confirming = false; }
      if (!confirmed || !canCommit()) { render(); return; }
      const saved = snapshot, signedToken = token, ownRevision = revision;
      busy = true; error = ""; render();
      try {
        const data = await env.request("/api/warehouse/transfer/import/commit", {
          ...payload(saved),
          preview_token: signedToken,
        });
        if (!data.success) throw new Error(data.message || "Warehouse transfer failed. Preview again before retrying.");
        token = null; snapshot = null;
        if (revision === ownRevision && unchanged(saved)) {
          preview = null;
          busy = false; render();
          env.committed(data);
        }
      } catch (reason) {
        token = null;
        if (revision === ownRevision) error = reason.message + " Preview again before transferring.";
      } finally { busy = false; render(); }
    }

    return {preview: inspect, commit, invalidate, state};
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = {createWarehouseTransferImporter};
  }
  if (!root.document) return;

  const doc = root.document, el = id => doc.getElementById(id);
  const modal = el("warehouseTransferImportModal");
  if (!modal) return;

  const fields = {
    warehouse_id: "Warehouse ID (exact batch)",
    product_id: "Product ID",
    branch_code: "Catalog Branch",
    product_name: "Product Name",
    barcode: "Barcode",
    sku: "SKU",
    product_code: "Product Code",
    batch_number: "Batch Number",
    quantity: "Transfer Qty",
    target_branch: "Target Branch",
    notes: "Notes",
  };

  const ready = () => !dashboardSessionStale && hasCapability("admin");
  const mapping = () => {
    const result = {};
    Object.keys(fields).forEach(key => {
      const select = el("warehouse-tx-map-" + key);
      if (select) result[key] = select.value;
    });
    return result;
  };

  function populateTargetBranches() {
    const select = el("warehouse-tx-target-branch");
    if (!select) return;
    const prev = select.value;
    select.replaceChildren();
    const blank = doc.createElement("option");
    blank.value = "";
    blank.textContent = "Use Target Branch column from Excel";
    select.appendChild(blank);
    const active = (typeof branchesList !== "undefined" && Array.isArray(branchesList) ? branchesList : [])
      .filter(b => b && b.is_active !== false);
    active.forEach(b => {
      const opt = doc.createElement("option");
      opt.value = String(b.id);
      opt.textContent = b.code && b.name && b.code !== b.name ? `${b.name} (${b.code})` : (b.name || b.code || String(b.id));
      select.appendChild(opt);
    });
    if (prev && [...select.options].some(o => o.value === prev)) {
      select.value = prev;
    } else if (typeof currentBranch !== "undefined" && currentBranch?.id && [...select.options].some(o => o.value === String(currentBranch.id))) {
      select.value = String(currentBranch.id);
    }
  }

  function actionBadge(action) {
    const span = doc.createElement("span");
    const styles = {
      transfer: "badge text-bg-success",
      skip: "badge text-bg-secondary",
      error: "badge text-bg-danger",
    };
    span.className = styles[action] || "badge text-bg-secondary";
    span.textContent = action;
    return span;
  }

  function refreshAfterTransfer() {
    if (typeof invalidateSectionCache === "function") invalidateSectionCache("warehouse");
    if (typeof invalidateProductsCache === "function") invalidateProductsCache();
    if (typeof clearWarehouseSelection === "function") clearWarehouseSelection();
    if (typeof loadWarehouseInventory === "function") loadWarehouseInventory();
    if (typeof loadWarehouseSummary === "function") loadWarehouseSummary();
    if (typeof loadProducts === "function") loadProducts();
    if (typeof loadProductsForPOS === "function") loadProductsForPOS();
    if (typeof loadDashboardStats === "function") loadDashboardStats();
  }

  async function downloadSpreadsheet(url, fallbackFilename) {
    const errorBox = el("warehouse-tx-error");
    if (errorBox) { errorBox.textContent = ""; errorBox.classList.add("d-none"); }
    try {
      const response = await root.fetch(url, {credentials: "same-origin"});
      if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        throw new Error(data.message || "Could not download transfer template.");
      }
      const blob = await response.blob();
      const disposition = response.headers.get("content-disposition") || "";
      const match = /filename\*?=(?:UTF-8''|")?([^";\r\n]+)/i.exec(disposition);
      const filename = match ? decodeURIComponent(match[1].replace(/"/g, "")) : fallbackFilename;
      const objectUrl = URL.createObjectURL(blob);
      const link = doc.createElement("a");
      link.href = objectUrl;
      link.download = filename;
      doc.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(objectUrl), 1500);
    } catch (reason) {
      const message = reason?.message || "Could not download transfer template.";
      if (errorBox) { errorBox.textContent = message; errorBox.classList.remove("d-none"); }
      if (typeof showToast === "function") showToast(message, "error");
    }
  }

  let headers = [], mappingReady = false;
  function renderColumns(columns, inferred) {
    if (mappingReady && JSON.stringify(columns) === JSON.stringify(headers)) return;
    headers = columns; mappingReady = true;
    const holder = el("warehouse-tx-columns"); holder.replaceChildren();
    Object.entries(fields).forEach(([key, label]) => {
      const wrapper = doc.createElement("div"); wrapper.className = "col-12 col-sm-6 col-lg-3";
      const title = doc.createElement("label"); title.className = "form-label small";
      title.htmlFor = "warehouse-tx-map-" + key; title.textContent = label;
      const select = doc.createElement("select"); select.className = "form-select form-select-sm";
      select.id = title.htmlFor;
      const empty = doc.createElement("option"); empty.value = ""; empty.textContent = "Not imported";
      select.appendChild(empty);
      columns.forEach(header => {
        const option = doc.createElement("option"); option.value = header; option.textContent = header;
        select.appendChild(option);
      });
      select.value = inferred[key] || "";
      select.addEventListener("change", importer.invalidate);
      wrapper.appendChild(title); wrapper.appendChild(select); holder.appendChild(wrapper);
    });
    el("warehouse-tx-mapping").classList.remove("d-none");
  }

  function renderRows(previewData) {
    const table = el("warehouse-tx-rows"); table.replaceChildren();
    const activeOnly = el("warehouse-tx-active-only")?.checked === true;
    const rows = previewData.rows || [];
    const visible = activeOnly ? rows.filter(r => r.action !== "skip") : rows;
    if (!visible.length && rows.length) {
      const tr = doc.createElement("tr");
      const td = doc.createElement("td");
      td.colSpan = 8;
      td.className = "text-muted text-center py-3";
      td.textContent = "All rows have blank or zero Transfer Qty. Enter Transfer Qty in Excel or uncheck 'Show transfers & errors only'.";
      tr.appendChild(td);
      table.appendChild(tr);
      return;
    }
    visible.forEach(row => {
      const tr = doc.createElement("tr");
      const codes = [row.barcode, row.sku, row.product_code].filter(Boolean).join(" / ") || "—";
      const qtyText = row.quantity ? Number(row.quantity).toLocaleString() : "—";
      [
        row.row ?? "—",
        row.product_name || "",
        codes,
        row.batch_number || (row.warehouse_id ? `#${row.warehouse_id}` : "FIFO"),
        qtyText,
        row.target_branch_name || "—",
      ].forEach(value => {
        const td = doc.createElement("td"); td.textContent = String(value ?? ""); tr.appendChild(td);
      });
      const actionTd = doc.createElement("td");
      actionTd.appendChild(actionBadge(row.action));
      tr.appendChild(actionTd);
      const detailTd = doc.createElement("td");
      detailTd.textContent = row.message || "";
      tr.appendChild(detailTd);
      if (row.action === "error") tr.className = "table-danger";
      table.appendChild(tr);
    });
  }

  const importer = createWarehouseTransferImporter({
    file: () => el("warehouse-tx-file").files[0],
    ready,
    mapping: () => mappingReady ? mapping() : {},
    targetBranchId: () => el("warehouse-tx-target-branch")?.value || "",
    notes: () => el("warehouse-tx-notes")?.value || "",
    confirm: (message, s) => typeof showConfirmDialogAsync === "function"
      ? showConfirmDialogAsync({
          title: "Confirm bulk warehouse transfer",
          message,
          confirmLabel: "Transfer stock",
          cancelLabel: "Keep reviewing",
          variant: "success",
          icon: "bi-arrow-left-right",
          stats: [
            {label: "Transfer lines", value: Number(s.transfer) || 0, tone: "success"},
            {label: "Total units", value: (Number(s.total_units) || 0).toLocaleString(), tone: "primary"},
            {label: "Target branches", value: Number(s.branch_count) || 0, tone: "info"},
          ],
          note: "Deducts from Shared Warehouse and credits each target branch atomically. Completed batches appear in Transfer History.",
        })
      : root.confirm(message),
    columns: renderColumns,
    async request(path, values) {
      const body = new FormData();
      Object.entries(values).forEach(([key, value]) => {
        body.append(key, key === "mapping" ? JSON.stringify(value) : value);
      });
      const response = await root.fetch(path, {method: "POST", body, credentials: "same-origin"});
      let data;
      try { data = await response.json(); }
      catch (err) { throw new Error(response.status === 413 ? "File exceeds the 15 MB upload limit." : "The server could not read this transfer spreadsheet. Please retry."); }
      if (!response.ok) throw new Error(data.message || "Warehouse transfer request failed.");
      return data;
    },
    render(state) {
      modal.setAttribute("aria-busy", String(state.busy));
      el("warehouse-tx-working").classList.toggle("d-none", !state.busy);
      el("warehouse-tx-preview-btn").disabled = state.busy;
      el("warehouse-tx-confirm-btn").disabled = !state.canCommit;
      modal.querySelectorAll("input, select").forEach(control => {
        control.disabled = state.busy;
      });
      modal.querySelectorAll("[data-bs-dismiss]").forEach(control => {
        control.disabled = state.busy || state.confirming;
      });
      el("warehouse-tx-error").textContent = state.error;
      el("warehouse-tx-error").classList.toggle("d-none", !state.error);
      el("warehouse-tx-preview").classList.toggle("d-none", !state.preview);
      if (!state.preview) return;
      const s = state.preview.summary;
      const units = (Number(s.total_units) || 0).toLocaleString();
      el("warehouse-tx-summary").textContent =
        `${s.transfer} transfer(s) (${units} units → ${s.branch_count || 0} branch(es)) · ${s.skip} skipped · ${s.error} error(s)`;
      const notices = el("warehouse-tx-warnings"); notices.replaceChildren();
      const warningsList = state.preview.warnings || [];
      el("warehouse-tx-warnings-box")?.classList.toggle("d-none", warningsList.length === 0);
      warningsList.forEach(w => {
        const li = doc.createElement("li"); li.textContent = w; notices.appendChild(li);
      });
      renderRows(state.preview);
    },
    committed(data) {
      const units = (Number(data.total_units) || 0).toLocaleString();
      const lines = Number(data.transfers_count) || 0;
      const branchCount = Array.isArray(data.batches) ? data.batches.length : 0;
      showToast(`Warehouse transfer complete: ${units} unit(s) across ${lines} line(s) to ${branchCount} branch(es).`, "success");
      el("warehouse-tx-file").value = "";
      mappingReady = false; headers = [];
      el("warehouse-tx-columns").replaceChildren();
      el("warehouse-tx-mapping").classList.add("d-none");
      if (el("warehouse-tx-notes")) el("warehouse-tx-notes").value = "";
      bootstrap.Modal.getInstance(modal)?.hide();
      refreshAfterTransfer();
    },
  });

  el("warehouse-tx-file").addEventListener("change", () => {
    mappingReady = false; headers = []; el("warehouse-tx-columns").replaceChildren();
    el("warehouse-tx-mapping").classList.add("d-none"); importer.invalidate();
  });
  el("warehouse-tx-target-branch")?.addEventListener("change", importer.invalidate);
  el("warehouse-tx-notes")?.addEventListener("input", importer.invalidate);
  el("warehouse-tx-active-only")?.addEventListener("change", () => {
    const cur = importer.state().preview;
    if (cur) renderRows(cur);
  });
  el("warehouse-tx-preview-btn").addEventListener("click", importer.preview);
  el("warehouse-tx-confirm-btn").addEventListener("click", importer.commit);

  el("warehouse-tx-prefill-btn")?.addEventListener("click", () => {
    if (!requireCapability("admin")) return;
    const params = new URLSearchParams({include_items: "1"});
    const search = (el("warehouse-search")?.value || "").trim();
    const lowStock = el("warehouse-low-stock-filter")?.value || "";
    const targetBranch = (el("warehouse-tx-target-branch")?.value || "").trim();
    if (search) params.set("q", search);
    if (lowStock === "true") params.set("low_stock", "true");
    if (targetBranch) params.set("target_branch_id", targetBranch);
    downloadSpreadsheet(
      `/api/warehouse/transfer/import/template?${params.toString()}`,
      "warehouse_transfer_stock.xlsx"
    );
  });
  el("warehouse-tx-template-btn")?.addEventListener("click", () => {
    if (!requireCapability("admin")) return;
    const params = new URLSearchParams();
    const targetBranch = (el("warehouse-tx-target-branch")?.value || "").trim();
    if (targetBranch) params.set("target_branch_id", targetBranch);
    const qs = params.toString();
    downloadSpreadsheet(
      `/api/warehouse/transfer/import/template${qs ? "?" + qs : ""}`,
      "warehouse_transfer_template.xlsx"
    );
  });

  modal.addEventListener("show.bs.modal", event => {
    if (!ready()) { event.preventDefault(); return; }
    populateTargetBranches();
    importer.invalidate();
  });
  modal.addEventListener("hide.bs.modal", event => {
    const state = importer.state();
    if (state.busy || state.confirming) event.preventDefault();
  });
  modal.addEventListener("hidden.bs.modal", () => importer.invalidate());
  importer.invalidate();
})(typeof window === "undefined" ? globalThis : window);
