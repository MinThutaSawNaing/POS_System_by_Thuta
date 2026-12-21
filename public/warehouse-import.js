/* Shared warehouse stock imports, full-table sync, and mini version control are
 * previewed and explicitly confirmed, never automatic. */
(function (root) {
  "use strict";

  function affectedCount(summary) {
    return (Number(summary?.create) || 0) + (Number(summary?.update) || 0) + (Number(summary?.delete) || 0);
  }

  function createWarehouseImporter(env) {
    let busy = false, preview = null, token = null, error = "", snapshot = null;
    let confirming = false;
    let revision = 0;

    const settings = () => ({
      file: env.file(),
      ready: env.ready(),
      mapping: JSON.stringify(env.mapping()),
      duplicate_mode: env.duplicateMode(),
    });
    const unchanged = saved => {
      const current = settings();
      return saved && current.file === saved.file && current.ready === saved.ready &&
        current.mapping === saved.mapping && current.duplicate_mode === saved.duplicate_mode;
    };
    const canCommit = () => !busy && !confirming && !!token && unchanged(snapshot) &&
      !preview?.summary?.error && affectedCount(preview?.summary) > 0;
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
        duplicate_mode: saved.duplicate_mode,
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
        const data = await env.request("/api/warehouse/import/preview", payload(saved));
        if (revision !== ownRevision || !unchanged(saved)) return;
        if (!data.success) throw new Error(data.message || "Could not preview the spreadsheet.");
        env.columns?.(data.columns || [], data.mapping || {});
        preview = {...data.preview, warnings: data.preview?.warnings || data.warnings || []};
        token = data.preview_token; snapshot = settings();
      } catch (reason) {
        if (revision === ownRevision) error = reason.message;
      } finally { busy = false; render(); }
    }

    async function commit() {
      if (!canCommit()) return;
      const summary = preview.summary;
      const deletes = Number(summary.delete) || 0;
      const message = deletes > 0
        ? `Apply ${summary.create} new batch(es), ${summary.update} update(s), ${deletes} removal(s), and ${summary.skip} skipped?`
        : `Apply ${summary.create} new batch(es), ${summary.update} update(s), and ${summary.skip} skipped to the shared warehouse?`;
      confirming = true; render();
      let confirmed = false;
      try { confirmed = await env.confirm(message, {...summary}); }
      finally { confirming = false; }
      if (!confirmed || !canCommit()) { render(); return; }
      const saved = snapshot, signedToken = token, ownRevision = revision;
      const commitNote = String(env.commitMessage?.() || "").trim();
      busy = true; error = ""; render();
      try {
        const commitPayload = {...payload(saved), preview_token: signedToken};
        if (commitNote) commitPayload.commit_message = commitNote;
        const data = await env.request("/api/warehouse/import/commit", commitPayload);
        if (!data.success) throw new Error(data.message || "Warehouse import failed. Preview again before retrying.");
        token = null; snapshot = null;
        if (revision === ownRevision && unchanged(saved)) {
          preview = null;
          busy = false; render();
          env.committed(data);
        }
      } catch (reason) {
        token = null;
        if (revision === ownRevision) error = reason.message + " Preview again before importing.";
      } finally { busy = false; render(); }
    }

    return {preview: inspect, commit, invalidate, state};
  }

  function createWarehouseVersionHistory(env) {
    let busy = false, confirming = false, error = "";
    let commits = [], retentionLimit = 10, minGuaranteed = 3;
    let detail = null, restorePreview = null, restoreToken = null, restoreMeta = null;
    let revision = 0;

    const canRestore = () => !busy && !confirming && !!restoreToken && !!restorePreview &&
      !restorePreview.summary?.error && affectedCount(restorePreview.summary) > 0;
    const state = () => ({
      busy, confirming, error, commits, retentionLimit, minGuaranteed,
      detail, restorePreview, restoreMeta, canRestore: canRestore(),
    });
    const render = () => env.render(state());

    function reset() {
      revision++;
      busy = false; confirming = false; error = "";
      detail = null; restorePreview = null; restoreToken = null; restoreMeta = null;
      render();
    }

    async function load() {
      if (!env.ready()) { commits = []; render(); return; }
      const ownRevision = ++revision;
      busy = true; error = ""; detail = null; restorePreview = null; restoreToken = null; restoreMeta = null;
      render();
      try {
        const data = await env.request("/api/warehouse/import/commits", {method: "GET"});
        if (revision !== ownRevision) return;
        if (!data.success) throw new Error(data.message || "Could not load warehouse version history.");
        commits = data.commits || [];
        retentionLimit = Number(data.retention_limit) || 10;
        minGuaranteed = Number(data.min_guaranteed_commits) || 3;
      } catch (reason) {
        if (revision === ownRevision) error = reason.message;
      } finally {
        if (revision === ownRevision) { busy = false; render(); }
      }
    }

    async function inspectCommit(commitId) {
      if (busy) return;
      const ownRevision = ++revision;
      busy = true; error = ""; restorePreview = null; restoreToken = null; restoreMeta = null;
      render();
      try {
        const data = await env.request(`/api/warehouse/import/commits/${commitId}`, {method: "GET"});
        if (revision !== ownRevision) return;
        if (!data.success) throw new Error(data.message || "Could not load commit details.");
        detail = data.commit;
      } catch (reason) {
        if (revision === ownRevision) error = reason.message;
      } finally {
        if (revision === ownRevision) { busy = false; render(); }
      }
    }

    async function previewRestore(commitId, target = "after") {
      if (busy) return;
      const ownRevision = ++revision;
      busy = true; error = ""; detail = null; restorePreview = null; restoreToken = null; restoreMeta = null;
      render();
      try {
        const data = await env.request(`/api/warehouse/import/commits/${commitId}/restore/preview`, {
          method: "POST",
          body: {target},
        });
        if (revision !== ownRevision) return;
        if (!data.success) throw new Error(data.message || "Could not preview warehouse restore.");
        restorePreview = {...data.preview, warnings: data.warnings || []};
        restoreToken = data.restore_token;
        restoreMeta = {commitId, target, commit: data.commit};
      } catch (reason) {
        if (revision === ownRevision) error = reason.message;
      } finally {
        if (revision === ownRevision) { busy = false; render(); }
      }
    }

    async function commitRestore() {
      if (!canRestore()) return;
      const summary = restorePreview.summary;
      const meta = restoreMeta;
      const verb = meta.target === "before" ? "Undo warehouse commit" : "Restore warehouse to";
      const message = `${verb} #${meta.commit?.commit_hash || meta.commitId}? ` +
        `${summary.create} recreated, ${summary.update} updated, ${summary.delete} removed.`;
      confirming = true; render();
      let confirmed = false;
      try {
        confirmed = await env.confirm(message, {
          ...summary,
          isRollback: true,
          commitHash: meta.commit?.commit_hash || String(meta.commitId),
          target: meta.target,
        });
      } finally { confirming = false; }
      if (!confirmed || !canRestore()) { render(); return; }
      const ownRevision = revision;
      const signedToken = restoreToken;
      const note = String(env.restoreMessage?.() || "").trim();
      busy = true; error = ""; render();
      try {
        const body = {target: meta.target, restore_token: signedToken};
        if (note) body.commit_message = note;
        const data = await env.request(`/api/warehouse/import/commits/${meta.commitId}/restore/commit`, {
          method: "POST",
          body,
        });
        if (!data.success) throw new Error(data.message || "Restore failed. Preview restore again.");
        restoreToken = null; restorePreview = null; restoreMeta = null;
        if (revision === ownRevision) {
          busy = false; render();
          env.restored(data);
        }
      } catch (reason) {
        restoreToken = null;
        if (revision === ownRevision) error = reason.message;
      } finally {
        if (revision === ownRevision) { busy = false; render(); }
      }
    }

    function clearDetail() {
      if (busy || confirming) return;
      error = "";
      detail = null; restorePreview = null; restoreToken = null; restoreMeta = null;
      render();
    }

    return {load, inspectCommit, previewRestore, commitRestore, clearDetail, reset, state};
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = {createWarehouseImporter, createWarehouseVersionHistory};
  }
  if (!root.document) return;

  const doc = root.document, el = id => doc.getElementById(id);
  const modal = el("importWarehouseModal");
  if (!modal) return;

  const fields = {
    warehouse_id: "Warehouse ID (existing rows)",
    action: "Action (blank / update / delete / skip)",
    product_id: "Product ID",
    branch_code: "Catalog Branch",
    product_name: "Product Name",
    barcode: "Barcode",
    sku: "SKU",
    product_code: "Product Code",
    quantity: "Warehouse Qty",
    qty_delta: "Qty Adjustment (+/-)",
    unit_cost: "Unit Cost",
    location: "Location / Shelf",
    batch_number: "Batch Number",
    received_date: "Received Date",
    expiry_date: "Expiry Date",
    notes: "Notes",
  };
  const fieldLabels = {
    quantity: "Warehouse Qty", unit_cost: "Unit Cost", location: "Location",
    batch_number: "Batch", received_date: "Received", expiry_date: "Expiry", notes: "Notes",
  };

  const ready = () => !dashboardSessionStale && hasCapability("admin");
  const mapping = () => {
    const result = {};
    Object.keys(fields).forEach(key => {
      const select = el("warehouse-import-map-" + key);
      if (select) result[key] = select.value;
    });
    return result;
  };

  function formatDiffValue(value) {
    if (value === null || value === undefined || value === "") return "—";
    if (typeof value === "number" && Number.isFinite(value)) {
      return Number.isInteger(value) ? value.toLocaleString() : value.toLocaleString(undefined, {maximumFractionDigits: 4});
    }
    return String(value);
  }

  function formatRowDetail(row) {
    const diffText = Object.entries(row.field_diffs || {}).map(([key, change]) =>
      `${fieldLabels[key] || key}: ${formatDiffValue(change.before)} → ${formatDiffValue(change.after)}`
    ).join("; ");
    const fallbackChanges = !diffText ? Object.entries(row.changes || {}).map(([key, value]) =>
      `${fieldLabels[key] || fields[key] || key}: ${formatDiffValue(value)}`
    ).join("; ") : "";
    return [row.message, diffText || fallbackChanges].filter(Boolean).join(" — ");
  }

  function actionBadge(action) {
    const span = doc.createElement("span");
    const styles = {
      create: "badge text-bg-success",
      update: "badge text-bg-primary",
      delete: "badge text-bg-danger",
      skip: "badge text-bg-secondary",
      error: "badge text-bg-dark",
    };
    span.className = styles[action] || "badge text-bg-secondary";
    span.textContent = action;
    return span;
  }

  function refreshWarehouseAfterWrite() {
    if (typeof invalidateSectionCache === "function") invalidateSectionCache("warehouse");
    if (typeof clearWarehouseSelection === "function") clearWarehouseSelection();
    if (typeof loadWarehouseInventory === "function") loadWarehouseInventory();
    if (typeof loadWarehouseSummary === "function") loadWarehouseSummary();
    if (typeof loadDashboardStats === "function") loadDashboardStats();
  }

  async function downloadSpreadsheet(url, fallbackFilename, errorBoxId) {
    const errorBox = errorBoxId ? el(errorBoxId) : null;
    if (errorBox) { errorBox.textContent = ""; errorBox.classList.add("d-none"); }
    try {
      const response = await root.fetch(url, {credentials: "same-origin"});
      if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        throw new Error(data.message || "Could not download spreadsheet.");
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
      const message = reason?.message || "Could not download spreadsheet.";
      if (errorBox) { errorBox.textContent = message; errorBox.classList.remove("d-none"); }
      if (typeof showToast === "function") showToast(message, "error");
    }
  }

  let headers = [], mappingReady = false;
  function renderColumns(columns, inferred) {
    if (mappingReady && JSON.stringify(columns) === JSON.stringify(headers)) return;
    headers = columns; mappingReady = true;
    const holder = el("warehouse-import-columns"); holder.replaceChildren();
    Object.entries(fields).forEach(([key, label]) => {
      const wrapper = doc.createElement("div"); wrapper.className = "col-12 col-sm-6 col-lg-3";
      const title = doc.createElement("label"); title.className = "form-label small";
      title.htmlFor = "warehouse-import-map-" + key; title.textContent = label;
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
    el("warehouse-import-mapping").classList.remove("d-none");
  }

  function renderImportRows(previewData) {
    const table = el("warehouse-import-rows"); table.replaceChildren();
    const changesOnly = el("warehouse-import-changes-only")?.checked === true;
    const rows = previewData.rows || [];
    const visible = changesOnly ? rows.filter(r => r.action !== "skip") : rows;
    if (!visible.length && rows.length) {
      const tr = doc.createElement("tr");
      const td = doc.createElement("td");
      td.colSpan = 7;
      td.className = "text-muted text-center py-3";
      td.textContent = "All rows are unchanged or skipped. Uncheck 'Show changes, deletes & errors only' to view them.";
      tr.appendChild(td);
      table.appendChild(tr);
      return;
    }
    visible.forEach(row => {
      const tr = doc.createElement("tr");
      const codes = [row.barcode, row.sku, row.product_code].filter(Boolean).join(" / ") || "—";
      [row.row ?? "—", row.warehouse_id ? `#${row.warehouse_id}` : "New", row.product_name || "", codes, row.batch_number || "—"].forEach(value => {
        const td = doc.createElement("td"); td.textContent = String(value ?? ""); tr.appendChild(td);
      });
      const actionTd = doc.createElement("td");
      actionTd.appendChild(actionBadge(row.action));
      tr.appendChild(actionTd);
      const detailTd = doc.createElement("td");
      detailTd.textContent = formatRowDetail(row);
      tr.appendChild(detailTd);
      if (row.action === "error") tr.className = "table-danger";
      else if (row.action === "delete") tr.className = "table-warning";
      table.appendChild(tr);
    });
  }

  const importer = createWarehouseImporter({
    file: () => el("warehouse-import-file").files[0],
    ready,
    mapping: () => mappingReady ? mapping() : {},
    duplicateMode: () => el("warehouse-import-mode").value,
    commitMessage: () => el("warehouse-import-commit-note")?.value || "",
    confirm: (message, summary) => typeof root.warehouseImportConfirmDialog === "function"
      ? root.warehouseImportConfirmDialog(message, summary)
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
      catch (error) { throw new Error(response.status === 413 ? "File exceeds the 15 MB upload limit." : "The server could not read this import. Please retry."); }
      if (!response.ok) throw new Error(data.message || "The warehouse import request failed.");
      return data;
    },
    render(state) {
      const anyBusy = state.busy || history.state().busy;
      modal.setAttribute("aria-busy", String(anyBusy));
      el("warehouse-import-working").classList.toggle("d-none", !state.busy);
      el("warehouse-import-preview-btn").disabled = state.busy;
      el("warehouse-import-confirm-btn").disabled = !state.canCommit;
      modal.querySelectorAll("#warehouse-import-pane-import input, #warehouse-import-pane-import select").forEach(control => {
        control.disabled = state.busy;
      });
      modal.querySelectorAll("[data-bs-dismiss], #warehouse-import-tab-import, #warehouse-import-tab-history").forEach(control => {
        control.disabled = anyBusy || state.confirming || history.state().confirming;
      });
      el("warehouse-import-error").textContent = state.error;
      el("warehouse-import-error").classList.toggle("d-none", !state.error);
      el("warehouse-import-preview").classList.toggle("d-none", !state.preview);
      if (!state.preview) return;
      const summary = state.preview.summary;
      const deletePart = summary.delete !== undefined ? ` · ${summary.delete} remove` : "";
      el("warehouse-import-summary").textContent =
        `${summary.create} new · ${summary.update} update${deletePart} · ${summary.skip} skip · ${summary.error} error(s)`;
      const notices = el("warehouse-import-warnings"); notices.replaceChildren();
      const warningsList = state.preview.warnings || [];
      const warningsBox = el("warehouse-import-warnings-box");
      if (warningsBox) warningsBox.classList.toggle("d-none", warningsList.length === 0);
      warningsList.forEach(warning => {
        const line = doc.createElement("li"); line.textContent = warning; notices.appendChild(line);
      });
      renderImportRows(state.preview);
    },
    committed(data) {
      const summary = data.summary || {};
      const hashTag = data.commit?.commit_hash ? ` (#${data.commit.commit_hash})` : "";
      const delPart = summary.delete ? `, ${summary.delete} removed` : "";
      showToast(`Warehouse import complete${hashTag}: ${summary.create || 0} added, ${summary.update || 0} updated${delPart}, ${summary.skip || 0} skipped.`, "success");
      el("warehouse-import-file").value = "";
      mappingReady = false; headers = [];
      el("warehouse-import-columns").replaceChildren();
      el("warehouse-import-mapping").classList.add("d-none");
      if (el("warehouse-import-commit-note")) el("warehouse-import-commit-note").value = "";
      bootstrap.Modal.getInstance(modal)?.hide();
      refreshWarehouseAfterWrite();
    },
  });

  const history = createWarehouseVersionHistory({
    ready,
    restoreMessage: () => el("warehouse-history-restore-note")?.value || "",
    confirm: (message, summary) => typeof root.warehouseImportConfirmDialog === "function"
      ? root.warehouseImportConfirmDialog(message, summary)
      : root.confirm(message),
    async request(path, options) {
      const init = {method: options.method || "GET", credentials: "same-origin"};
      if (options.body !== undefined) {
        init.headers = {"Content-Type": "application/json"};
        init.body = JSON.stringify(options.body);
      }
      const response = await root.fetch(path, init);
      let data;
      try { data = await response.json(); }
      catch (error) { throw new Error("The server returned an unexpected response."); }
      if (!response.ok) throw new Error(data.message || "Warehouse version history request failed.");
      return data;
    },
    render(state) {
      const anyBusy = state.busy || importer.state().busy;
      modal.setAttribute("aria-busy", String(anyBusy));
      modal.querySelectorAll("[data-bs-dismiss], #warehouse-import-tab-import, #warehouse-import-tab-history").forEach(control => {
        control.disabled = anyBusy || state.confirming || importer.state().confirming;
      });
      el("warehouse-history-working")?.classList.toggle("d-none", !state.busy);
      const errEl = el("warehouse-history-error");
      if (errEl) {
        errEl.textContent = state.error;
        errEl.classList.toggle("d-none", !state.error);
      }
      const list = el("warehouse-history-list");
      if (list) {
        list.replaceChildren();
        if (!state.commits.length && !state.busy) {
          const empty = doc.createElement("div");
          empty.className = "text-muted small py-3 text-center border rounded";
          empty.textContent = "No warehouse import commits yet. Every committed Excel import or rollback will be saved here (up to " + state.retentionLimit + " commits).";
          list.appendChild(empty);
        } else {
          state.commits.forEach(item => {
            const card = doc.createElement("div");
            card.className = "border rounded p-3 mb-2 bg-body-tertiary";
            const top = doc.createElement("div");
            top.className = "d-flex flex-wrap justify-content-between align-items-start gap-2";

            const meta = doc.createElement("div");
            const headerLine = doc.createElement("div");
            headerLine.className = "d-flex flex-wrap align-items-center gap-2";
            const hashBadge = doc.createElement("code");
            hashBadge.className = "fw-semibold";
            hashBadge.textContent = "#" + item.commit_hash;
            const kindBadge = doc.createElement("span");
            kindBadge.className = item.kind === "rollback" ? "badge text-bg-warning" : "badge text-bg-success";
            kindBadge.textContent = item.kind === "rollback" ? "Rollback" : "Import";
            const title = doc.createElement("strong");
            title.textContent = item.message;
            headerLine.append(hashBadge, kindBadge, title);

            const sub = doc.createElement("div");
            sub.className = "small text-muted mt-1";
            const s = item.summary || {};
            sub.textContent = `${item.created_at_local || item.created_at || ""} · by ${item.author_username || "System"} · ` +
              `+${s.create || 0} new · ~${s.update || 0} updated · -${s.delete || 0} removed` +
              (item.source_filename ? ` · ${item.source_filename}` : "");
            meta.append(headerLine, sub);

            const actions = doc.createElement("div");
            actions.className = "d-flex flex-wrap gap-1";

            const makeBtn = (label, cls, onClick, titleText) => {
              const btn = doc.createElement("button");
              btn.type = "button";
              btn.className = "btn btn-sm " + cls;
              btn.textContent = label;
              btn.disabled = state.busy;
              if (titleText) btn.title = titleText;
              btn.addEventListener("click", onClick);
              return btn;
            };
            actions.append(
              makeBtn("Diff", "btn-outline-secondary", () => history.inspectCommit(item.id), "Inspect exact warehouse batch changes in this commit"),
              makeBtn("Excel", "btn-outline-success", () => {
                if (requireCapability("admin")) {
                  downloadSpreadsheet(
                    `/api/warehouse/import/commits/${item.id}/export?target=after`,
                    `warehouse_commit_${item.commit_hash}_after.xlsx`,
                    "warehouse-history-error"
                  );
                }
              }, "Download this warehouse version as an editable Excel workbook"),
              makeBtn("Restore", "btn-outline-primary", () => history.previewRestore(item.id, "after"), "Preview restoring warehouse stock to this commit's state"),
              makeBtn("Undo", "btn-outline-danger", () => history.previewRestore(item.id, "before"), "Preview undoing this commit (restore state right before it)")
            );

            top.append(meta, actions);
            card.appendChild(top);
            list.appendChild(card);
          });
        }
      }

      const detailBox = el("warehouse-history-detail");
      if (!detailBox) return;
      detailBox.replaceChildren();
      if (state.detail) {
        detailBox.classList.remove("d-none");
        const heading = doc.createElement("div");
        heading.className = "d-flex justify-content-between align-items-center mb-2";
        const h6 = doc.createElement("h6");
        h6.className = "mb-0";
        h6.textContent = `Commit #${state.detail.commit_hash} — ${state.detail.message} (${state.detail.before_count} → ${state.detail.after_count} active batches)`;
        const closeBtn = doc.createElement("button");
        closeBtn.type = "button";
        closeBtn.className = "btn btn-sm btn-outline-secondary";
        closeBtn.textContent = "Close diff";
        closeBtn.addEventListener("click", () => history.clearDetail());
        heading.append(h6, closeBtn);
        detailBox.appendChild(heading);

        const wrap = doc.createElement("div");
        wrap.className = "table-responsive";
        wrap.style.maxHeight = "18rem";
        const tbl = doc.createElement("table");
        tbl.className = "table table-sm table-striped align-middle mb-0";
        tbl.innerHTML = "<thead><tr><th>Batch ID</th><th>Product</th><th>Batch #</th><th>Action</th><th>Changes</th></tr></thead>";
        const tbody = doc.createElement("tbody");
        (state.detail.diff || []).forEach(entry => {
          const tr = doc.createElement("tr");
          [entry.warehouse_id ? `#${entry.warehouse_id}` : "—", entry.product_name || "", entry.batch_number || "—"].forEach(v => {
            const td = doc.createElement("td"); td.textContent = String(v); tr.appendChild(td);
          });
          const actTd = doc.createElement("td"); actTd.appendChild(actionBadge(entry.action)); tr.appendChild(actTd);
          const chTd = doc.createElement("td");
          if (entry.action === "update") {
            chTd.textContent = Object.entries(entry.diffs || {}).map(([k, d]) =>
              `${fieldLabels[k] || k}: ${formatDiffValue(d.before)} → ${formatDiffValue(d.after)}`
            ).join("; ");
          } else {
            const parts = [];
            if (entry.quantity !== null && entry.quantity !== undefined) parts.push(`Qty: ${formatDiffValue(entry.quantity)}`);
            if (entry.unit_cost !== null && entry.unit_cost !== undefined) parts.push(`Cost: ${formatDiffValue(entry.unit_cost)}`);
            chTd.textContent = parts.join("; ");
          }
          tr.appendChild(chTd);
          tbody.appendChild(tr);
        });
        tbl.appendChild(tbody);
        wrap.appendChild(tbl);
        detailBox.appendChild(wrap);
      } else if (state.restorePreview && state.restoreMeta) {
        detailBox.classList.remove("d-none");
        const meta = state.restoreMeta;
        const s = state.restorePreview.summary || {};
        const heading = doc.createElement("h6");
        heading.textContent = (meta.target === "before"
          ? `Preview: Undo commit #${meta.commit?.commit_hash} (restore state before it)`
          : `Preview: Restore warehouse to commit #${meta.commit?.commit_hash}`) +
          ` — ${s.create || 0} recreate · ${s.update || 0} restore · ${s.delete || 0} remove · ${s.error || 0} error(s)`;
        detailBox.appendChild(heading);

        if ((state.restorePreview.warnings || []).length) {
          const ul = doc.createElement("ul");
          ul.className = "small text-warning-emphasis mb-2";
          state.restorePreview.warnings.forEach(w => {
            const li = doc.createElement("li"); li.textContent = w; ul.appendChild(li);
          });
          detailBox.appendChild(ul);
        }

        const wrap = doc.createElement("div");
        wrap.className = "table-responsive mb-2";
        wrap.style.maxHeight = "18rem";
        const tbl = doc.createElement("table");
        tbl.className = "table table-sm table-striped align-middle mb-0";
        tbl.innerHTML = "<thead><tr><th>Batch ID</th><th>Product</th><th>Batch #</th><th>Action</th><th>Details</th></tr></thead>";
        const tbody = doc.createElement("tbody");
        const visibleRows = (state.restorePreview.rows || []).filter(r => r.action !== "skip");
        if (!visibleRows.length) {
          const tr = doc.createElement("tr");
          const td = doc.createElement("td");
          td.colSpan = 5;
          td.className = "text-muted text-center py-2";
          td.textContent = "Live warehouse already matches this version. Nothing to change.";
          tr.appendChild(td);
          tbody.appendChild(tr);
        } else {
          visibleRows.forEach(row => {
            const tr = doc.createElement("tr");
            [row.warehouse_id ? `#${row.warehouse_id}` : "New", row.product_name || "", row.batch_number || "—"].forEach(v => {
              const td = doc.createElement("td"); td.textContent = String(v); tr.appendChild(td);
            });
            const actTd = doc.createElement("td"); actTd.appendChild(actionBadge(row.action)); tr.appendChild(actTd);
            const detTd = doc.createElement("td"); detTd.textContent = formatRowDetail(row); tr.appendChild(detTd);
            if (row.action === "error") tr.className = "table-danger";
            else if (row.action === "delete") tr.className = "table-warning";
            tbody.appendChild(tr);
          });
        }
        tbl.appendChild(tbody);
        wrap.appendChild(tbl);
        detailBox.appendChild(wrap);

        const controls = doc.createElement("div");
        controls.className = "d-flex flex-wrap align-items-center gap-2";
        const noteInput = doc.createElement("input");
        noteInput.type = "text";
        noteInput.id = "warehouse-history-restore-note";
        noteInput.className = "form-control form-control-sm flex-grow-1";
        noteInput.maxLength = 200;
        noteInput.placeholder = "Optional rollback note (e.g. Revert morning stock count)";
        noteInput.disabled = state.busy;

        const cancelBtn = doc.createElement("button");
        cancelBtn.type = "button";
        cancelBtn.className = "btn btn-sm btn-outline-secondary";
        cancelBtn.textContent = "Cancel";
        cancelBtn.disabled = state.busy;
        cancelBtn.addEventListener("click", () => history.clearDetail());

        const applyBtn = doc.createElement("button");
        applyBtn.type = "button";
        applyBtn.id = "warehouse-history-restore-confirm-btn";
        applyBtn.className = "btn btn-sm btn-warning";
        applyBtn.textContent = "Confirm rollback";
        applyBtn.disabled = !state.canRestore;
        applyBtn.addEventListener("click", history.commitRestore);

        controls.append(noteInput, cancelBtn, applyBtn);
        detailBox.appendChild(controls);
      } else {
        detailBox.classList.add("d-none");
      }
    },
    restored(data) {
      const s = data.summary || {};
      const hashTag = data.commit?.commit_hash ? ` (#${data.commit.commit_hash})` : "";
      showToast(`Warehouse restored${hashTag}: ${s.create || 0} recreated, ${s.update || 0} updated, ${s.delete || 0} removed.`, "success");
      refreshWarehouseAfterWrite();
      history.load();
    },
  });

  function switchModalTab(tabName) {
    const isHistory = tabName === "history";
    const iState = importer.state(), hState = history.state();
    if (iState.busy || iState.confirming || hState.busy || hState.confirming) return;
    el("warehouse-import-tab-import")?.classList.toggle("active", !isHistory);
    el("warehouse-import-tab-history")?.classList.toggle("active", isHistory);
    el("warehouse-import-tab-import")?.setAttribute("aria-selected", String(!isHistory));
    el("warehouse-import-tab-history")?.setAttribute("aria-selected", String(isHistory));
    el("warehouse-import-pane-import")?.classList.toggle("d-none", isHistory);
    el("warehouse-import-pane-history")?.classList.toggle("d-none", !isHistory);
    el("warehouse-import-preview-btn")?.classList.toggle("d-none", isHistory);
    el("warehouse-import-confirm-btn")?.classList.toggle("d-none", isHistory);
    if (isHistory) history.load();
  }

  let requestedOpenTab = "import";
  el("warehouse-excel-history-btn")?.addEventListener("click", () => {
    if (!requireCapability("admin")) return;
    requestedOpenTab = "history";
    bootstrap.Modal.getOrCreateInstance(modal).show();
  });
  el("warehouse-import-tab-import")?.addEventListener("click", () => switchModalTab("import"));
  el("warehouse-import-tab-history")?.addEventListener("click", () => switchModalTab("history"));
  el("warehouse-history-refresh-btn")?.addEventListener("click", () => history.load());

  el("warehouse-import-file").addEventListener("change", () => {
    mappingReady = false; headers = []; el("warehouse-import-columns").replaceChildren();
    el("warehouse-import-mapping").classList.add("d-none"); importer.invalidate();
  });
  el("warehouse-import-mode").addEventListener("change", importer.invalidate);
  el("warehouse-import-changes-only")?.addEventListener("change", () => {
    const current = importer.state().preview;
    if (current) renderImportRows(current);
  });
  el("warehouse-import-preview-btn").addEventListener("click", importer.preview);
  el("warehouse-import-confirm-btn").addEventListener("click", importer.commit);
  el("warehouse-import-template-btn").addEventListener("click", () => {
    if (requireCapability("admin")) {
      downloadSpreadsheet("/api/warehouse/import/template", "warehouse_import_template.xlsx", "warehouse-import-error");
    }
  });
  el("warehouse-import-prefill-btn")?.addEventListener("click", () => {
    if (!requireCapability("admin")) return;
    const params = new URLSearchParams({include_items: "1"});
    const search = (el("warehouse-search")?.value || "").trim();
    const lowStock = el("warehouse-low-stock-filter")?.value || "";
    if (search) params.set("q", search);
    if (lowStock === "true") params.set("low_stock", "true");
    downloadSpreadsheet(
      `/api/warehouse/import/template?${params.toString()}`,
      "warehouse_stock_editable.xlsx",
      "warehouse-import-error"
    );
  });

  modal.addEventListener("show.bs.modal", event => {
    if (!ready()) { event.preventDefault(); return; }
    importer.invalidate();
    history.reset();
    switchModalTab(requestedOpenTab);
    requestedOpenTab = "import";
  });
  modal.addEventListener("hide.bs.modal", event => {
    const state = importer.state(), hState = history.state();
    if (state.busy || state.confirming || hState.busy || hState.confirming) event.preventDefault();
  });
  modal.addEventListener("hidden.bs.modal", () => {
    importer.invalidate();
    history.reset();
    requestedOpenTab = "import";
  });
  importer.invalidate();
})(typeof window === "undefined" ? globalThis : window);
