/* Product catalog imports, full-table sync, and mini version control are
 * previewed and explicitly confirmed, never automatic. */
(function (root) {
  "use strict";
  function affectedCount(summary) {
    return (Number(summary?.create) || 0) + (Number(summary?.update) || 0) + (Number(summary?.delete) || 0);
  }

  function createImporter(env) {
    let busy = false, preview = null, token = null, error = "", snapshot = null;
    let confirming = false;
    let revision = 0;
    const settings = () => ({file: env.file(), scope: env.scope(),
      mapping: JSON.stringify(env.mapping()), duplicate_mode: env.duplicateMode(),
      create_categories: env.createCategories?.() === true,
      auto_generate_codes: env.autoGenerateCodes?.() === true});
    const unchanged = saved => {
      const current = settings();
      return saved && current.file === saved.file && current.scope === saved.scope &&
        current.mapping === saved.mapping && current.duplicate_mode === saved.duplicate_mode &&
        current.create_categories === saved.create_categories &&
        current.auto_generate_codes === saved.auto_generate_codes;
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
      return {file: saved.file, mapping: JSON.parse(saved.mapping),
        duplicate_mode: saved.duplicate_mode, create_categories: saved.create_categories,
        ...(saved.auto_generate_codes ? {auto_generate_codes: true} : {}),
        ...(saved.scope.startsWith("all:") ? {catalog_scope: "all"} : {})};
    }
    async function inspect() {
      if (busy) return;
      const saved = settings(), ownRevision = ++revision;
      token = null; preview = null; snapshot = null; error = "";
      if (!saved.file || !saved.scope) {
        error = "Choose a spreadsheet and an active branch first."; render(); return;
      }
      busy = true; render();
      try {
        const data = await env.request("/api/products/import/preview", payload(saved));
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
        ? `Import ${summary.create} new product(s), update ${summary.update} existing ` +
          `product(s), delete ${deletes} product(s), and skip ${summary.skip}? Stock quantities of remaining products will not change.`
        : `Import ${summary.create} new product(s), update ${summary.update} existing ` +
          `product(s), and skip ${summary.skip}? Stock quantities will not change.`;
      // The confirmation is the dashboard's own window, so it may resolve
      // asynchronously. `confirming` keeps a second click from opening a second
      // window or starting two imports.
      confirming = true; render();
      let confirmed = false;
      try { confirmed = await env.confirm(message, {...summary, ...(snapshot.scope.startsWith("all:") ? {allBranches: true} : {})}); }
      finally { confirming = false; }
      if (!confirmed || !canCommit()) { render(); return; }
      const saved = snapshot, signedToken = token, ownRevision = revision;
      const commitNote = String(env.commitMessage?.() || "").trim();
      busy = true; error = ""; render();
      try {
        const commitPayload = {...payload(saved), preview_token: signedToken};
        if (commitNote) commitPayload.commit_message = commitNote;
        const data = await env.request("/api/products/import/commit", commitPayload);
        if (!data.success) throw new Error(data.message || "Import failed. Preview again before retrying.");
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

  function createVersionHistory(env) {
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
      const currentScope = env.scope();
      if (!currentScope) { commits = []; render(); return; }
      const ownRevision = ++revision;
      busy = true; error = ""; detail = null; restorePreview = null; restoreToken = null; restoreMeta = null;
      render();
      try {
        const query = currentScope.startsWith("all:") ? "?catalog_scope=all" : "?catalog_scope=current";
        const data = await env.request("/api/products/import/commits" + query, {method: "GET"});
        if (revision !== ownRevision) return;
        if (!data.success) throw new Error(data.message || "Could not load catalog version history.");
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
        const data = await env.request(`/api/products/import/commits/${commitId}`, {method: "GET"});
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
        const data = await env.request(`/api/products/import/commits/${commitId}/restore/preview`, {
          method: "POST",
          body: {target},
        });
        if (revision !== ownRevision) return;
        if (!data.success) throw new Error(data.message || "Could not preview catalog restore.");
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
      const verb = meta.target === "before" ? "Undo commit" : "Restore catalog to";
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
          allBranches: meta.commit?.scope === "all" || (meta.commit?.target_branch_ids?.length || 0) > 1,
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
        const data = await env.request(`/api/products/import/commits/${meta.commitId}/restore/commit`, {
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
    module.exports = {createImporter, createVersionHistory};
  }
  if (!root.document) return;
  const doc = root.document, el = id => doc.getElementById(id);
  const modal = el("importProductsModal");
  if (!modal) return;

  const fields = {
    product_id: "Product ID (existing rows)",
    action: "Action (blank / update / delete / skip)",
    name: "Product name *",
    barcode: "Barcode",
    sku: "SKU (optional)",
    product_code: "Product Code (optional)",
    price: "Selling price *",
    cost: "Cost",
    top_level_category: "Top Level Category (Group)",
    category: "Category",
    unit: "Unit",
    tax_rate: "Tax rate (%)",
    photo: "Photo (picture in the cell)",
  };
  const fieldLabels = {
    name: "Name", barcode: "Barcode", sku: "SKU", product_code: "Product Code", product_number: "Product Code", price: "Price", cost: "Cost",
    category: "Category", unit: "Unit", unit_id: "Unit", tax_rate: "Tax rate", photo: "Photo",
  };
  const allBranches = () => el("products-catalog-scope")?.value === "all" && hasCapability("admin");
  const scope = () => typeof currentBranch !== "undefined" && currentBranch?.id &&
    !dashboardSessionStale && !dashboardBranchStale && !branchSwitchInFlight &&
    hasCapability("catalog.write") ? `${allBranches() ? "all:" : ""}${currentBranch.id}` : null;
  const mapping = () => {
    const result = {};
    Object.keys(fields).forEach(key => {
      const select = el("product-import-map-" + key);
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
    return [row.message, diffText || fallbackChanges, row.photo ? `photo: ${row.photo}` : ""].filter(Boolean).join(" — ");
  }

  function actionBadge(action) {
    const span = doc.createElement("span");
    const styles = {
      create: "badge text-bg-success",
      update: "badge text-bg-primary",
      delete: "badge text-bg-danger",
      skip: "badge text-bg-secondary",
      protected: "badge text-bg-warning",
      error: "badge text-bg-dark",
    };
    span.className = styles[action] || "badge text-bg-secondary";
    span.textContent = action;
    return span;
  }

  function refreshAppAfterCatalogWrite() {
    if (typeof invalidateProductsCache === "function") invalidateProductsCache();
    if (typeof cachedCategories !== "undefined") cachedCategories = null;
    if (typeof pageState !== "undefined" && pageState) pageState.products = 1;
    if (typeof loadProducts === "function") loadProducts();
    if (typeof loadDashboardStats === "function") loadDashboardStats();
    if (typeof loadCategoryDropdowns === "function") loadCategoryDropdowns();
    if (typeof loadProductsForPOS === "function") loadProductsForPOS();
    if (typeof loadPOSCategories === "function") loadPOSCategories();
    if (typeof loadProductsForPromotionModal === "function") loadProductsForPromotionModal();
    if (typeof loadProductsForBarcodeLabels === "function" &&
        doc.getElementById("barcodeLabelsModal")?.classList.contains("show")) {
      loadProductsForBarcodeLabels();
    }
    if (typeof checkOfflineProductCatalog === "function") checkOfflineProductCatalog();
    if (typeof cart !== "undefined" && Array.isArray(cart) && cart.length > 0 && typeof showToast === "function") {
      showToast("Catalog updated. Please review items already in your POS cart for updated prices.", "warning", 5000);
    }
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
    const holder = el("product-import-columns"); holder.replaceChildren();
    Object.entries(fields).forEach(([key, label]) => {
      const wrapper = doc.createElement("div"); wrapper.className = "col-12 col-sm-6 col-lg-4";
      const title = doc.createElement("label"); title.className = "form-label small";
      title.htmlFor = "product-import-map-" + key; title.textContent = label;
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
    el("product-import-mapping").classList.remove("d-none");
  }

  function renderImportRows(previewData) {
    const table = el("product-import-rows"); table.replaceChildren();
    const changesOnly = el("product-import-changes-only")?.checked === true;
    const rows = previewData.rows || [];
    const visible = changesOnly ? rows.filter(r => r.action !== "skip") : rows;
    if (!visible.length && rows.length) {
      const tr = doc.createElement("tr");
      const td = doc.createElement("td");
      td.colSpan = 8;
      td.className = "text-muted text-center py-3";
      td.textContent = "All rows are unchanged or skipped. Uncheck 'Show changes & errors only' to view them.";
      tr.appendChild(td);
      table.appendChild(tr);
      return;
    }
    visible.forEach(row => {
      const tr = doc.createElement("tr");
      const detail = formatRowDetail(row);
      [row.row ?? "—", row.branch || currentBranch.name, row.name, row.barcode, row.sku, row.product_code ?? row.product_number].forEach(value => {
        const td = doc.createElement("td"); td.textContent = String(value ?? ""); tr.appendChild(td);
      });
      const actionTd = doc.createElement("td");
      actionTd.appendChild(actionBadge(row.action));
      tr.appendChild(actionTd);
      const detailTd = doc.createElement("td");
      detailTd.textContent = detail;
      tr.appendChild(detailTd);
      if (row.action === "error") tr.className = "table-danger";
      else if (row.action === "delete") tr.className = "table-warning";
      table.appendChild(tr);
    });
  }

  const importer = createImporter({
    file: () => el("product-import-file").files[0], scope,
    mapping: () => mappingReady ? mapping() : {},
    duplicateMode: () => el("product-import-mode").value,
    createCategories: () => el("product-import-create-categories").checked,
    autoGenerateCodes: () => el("product-import-auto-codes")?.checked === true,
    commitMessage: () => el("product-import-commit-note")?.value || "",
    confirm: (message, summary) => typeof root.productImportConfirmDialog === "function"
      ? root.productImportConfirmDialog(message, summary)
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
      if (!response.ok) throw new Error(data.message || "The import request failed.");
      return data;
    },
    render(state) {
      const anyBusy = state.busy || history.state().busy;
      modal.setAttribute("aria-busy", String(anyBusy));
      el("product-import-working").classList.toggle("d-none", !state.busy);
      el("product-import-preview-btn").disabled = state.busy;
      el("product-import-confirm-btn").disabled = !state.canCommit;
      modal.querySelectorAll("#product-import-pane-import input, #product-import-pane-import select").forEach(control => {
        control.disabled = state.busy;
      });
      modal.querySelectorAll("[data-bs-dismiss], #product-import-tab-import, #product-import-tab-history").forEach(control => {
        control.disabled = anyBusy || state.confirming || history.state().confirming;
      });
      el("product-import-error").textContent = state.error;
      el("product-import-error").classList.toggle("d-none", !state.error);
      el("product-import-preview").classList.toggle("d-none", !state.preview);
      if (!state.preview) return;
      const summary = state.preview.summary;
      const deletePart = summary.delete !== undefined ? ` · ${summary.delete} delete` : "";
      el("product-import-summary").textContent =
        `${summary.create} new · ${summary.update} update${deletePart} · ${summary.skip} skip · ${summary.error} error(s)`;
      const notices = el("product-import-warnings"); notices.replaceChildren();
      const warningsList = state.preview.warnings || [];
      const warningsBox = el("product-import-warnings-box");
      if (warningsBox) warningsBox.classList.toggle("d-none", warningsList.length === 0);
      warningsList.forEach(warning => {
        const line = doc.createElement("li"); line.textContent = warning; notices.appendChild(line);
      });
      renderImportRows(state.preview);
    },
    committed(data) {
      const summary = data.summary || {};
      const hashTag = data.commit?.commit_hash ? ` (#${data.commit.commit_hash})` : "";
      const delPart = summary.delete ? `, ${summary.delete} deleted` : "";
      showToast(`Import complete${hashTag}: ${summary.create || 0} added, ${summary.update || 0} updated${delPart}, ${summary.skip || 0} skipped.`, "success");
      el("product-import-file").value = "";
      mappingReady = false; headers = [];
      el("product-import-columns").replaceChildren();
      el("product-import-mapping").classList.add("d-none");
      if (el("product-import-commit-note")) el("product-import-commit-note").value = "";
      markBranchFormSaved("importProductsModal");
      bootstrap.Modal.getInstance(modal)?.hide();
      refreshAppAfterCatalogWrite();
    },
  });

  const history = createVersionHistory({
    scope,
    restoreMessage: () => el("product-history-restore-note")?.value || "",
    confirm: (message, summary) => typeof root.productImportConfirmDialog === "function"
      ? root.productImportConfirmDialog(message, summary)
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
      if (!response.ok) throw new Error(data.message || "Version history request failed.");
      return data;
    },
    render(state) {
      const anyBusy = state.busy || importer.state().busy;
      modal.setAttribute("aria-busy", String(anyBusy));
      modal.querySelectorAll("[data-bs-dismiss], #product-import-tab-import, #product-import-tab-history").forEach(control => {
        control.disabled = anyBusy || state.confirming || importer.state().confirming;
      });
      el("product-history-working")?.classList.toggle("d-none", !state.busy);
      const errEl = el("product-history-error");
      if (errEl) {
        errEl.textContent = state.error;
        errEl.classList.toggle("d-none", !state.error);
      }
      const list = el("product-history-list");
      if (list) {
        list.replaceChildren();
        if (!state.commits.length && !state.busy) {
          const empty = doc.createElement("div");
          empty.className = "text-muted small py-3 text-center border rounded";
          empty.textContent = "No catalog import commits yet for this scope. Every committed Excel import or rollback will be saved here (up to " + state.retentionLimit + " commits).";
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
            const scopeBadge = doc.createElement("span");
            scopeBadge.className = "badge text-bg-light border text-dark";
            scopeBadge.textContent = item.scope === "all" ? "All branches" : (item.branch_names?.[0] || "Branch");
            const title = doc.createElement("strong");
            title.textContent = item.message;
            headerLine.append(hashBadge, kindBadge, scopeBadge, title);

            const sub = doc.createElement("div");
            sub.className = "small text-muted mt-1";
            const s = item.summary || {};
            sub.textContent = `${item.created_at_local || item.created_at || ""} · by ${item.author_username || "System"} · ` +
              `+${s.create || 0} new · ~${s.update || 0} updated · -${s.delete || 0} deleted` +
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
              makeBtn("Diff", "btn-outline-secondary", () => history.inspectCommit(item.id), "Inspect exact product changes in this commit"),
              makeBtn("Excel", "btn-outline-success", () => {
                if (requireCapability("catalog.write")) {
                  downloadSpreadsheet(
                    `/api/products/import/commits/${item.id}/export?target=after`,
                    `catalog_commit_${item.commit_hash}_after.xlsx`,
                    "product-history-error"
                  );
                }
              }, "Download this version as an editable Excel workbook"),
              makeBtn("Restore", "btn-outline-primary", () => history.previewRestore(item.id, "after"), "Preview restoring catalog to this commit's state"),
              makeBtn("Undo", "btn-outline-danger", () => history.previewRestore(item.id, "before"), "Preview undoing this commit (restore state right before it)")
            );

            top.append(meta, actions);
            card.appendChild(top);
            list.appendChild(card);
          });
        }
      }

      const detailBox = el("product-history-detail");
      if (!detailBox) return;
      detailBox.replaceChildren();
      if (state.detail) {
        detailBox.classList.remove("d-none");
        const heading = doc.createElement("div");
        heading.className = "d-flex justify-content-between align-items-center mb-2";
        const h6 = doc.createElement("h6");
        h6.className = "mb-0";
        h6.textContent = `Commit #${state.detail.commit_hash} — ${state.detail.message} (${state.detail.before_count} → ${state.detail.after_count} products)`;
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
        tbl.innerHTML = "<thead><tr><th>Branch</th><th>Product</th><th>Barcode / SKU / Product Code</th><th>Action</th><th>Changes</th></tr></thead>";
        const tbody = doc.createElement("tbody");
        (state.detail.diff || []).forEach(entry => {
          const tr = doc.createElement("tr");
          const code = [entry.barcode, entry.sku, entry.product_code || entry.product_number].filter(Boolean).join(" / ") || "—";
          [entry.branch || "", entry.name || "", code].forEach(v => {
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
            if (entry.price !== null && entry.price !== undefined) parts.push(`Price: ${formatDiffValue(entry.price)}`);
            if (entry.cost !== null && entry.cost !== undefined) parts.push(`Cost: ${formatDiffValue(entry.cost)}`);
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
          : `Preview: Restore catalog to commit #${meta.commit?.commit_hash}`) +
          ` — ${s.create || 0} recreate · ${s.update || 0} restore · ${s.delete || 0} remove · ${s.protected || 0} kept (protected) · ${s.error || 0} error(s)`;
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
        tbl.innerHTML = "<thead><tr><th>Branch</th><th>Product</th><th>Barcode / SKU / Product Code</th><th>Action</th><th>Details</th></tr></thead>";
        const tbody = doc.createElement("tbody");
        const visibleRows = (state.restorePreview.rows || []).filter(r => r.action !== "skip");
        if (!visibleRows.length) {
          const tr = doc.createElement("tr");
          const td = doc.createElement("td");
          td.colSpan = 5;
          td.className = "text-muted text-center py-2";
          td.textContent = "Live catalog already matches this version. Nothing to change.";
          tr.appendChild(td);
          tbody.appendChild(tr);
        } else {
          visibleRows.forEach(row => {
            const tr = doc.createElement("tr");
            const code = [row.barcode, row.sku, row.product_code || row.product_number].filter(Boolean).join(" / ") || "—";
            [row.branch || "", row.name || "", code].forEach(v => {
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
        noteInput.id = "product-history-restore-note";
        noteInput.className = "form-control form-control-sm flex-grow-1";
        noteInput.maxLength = 200;
        noteInput.placeholder = "Optional rollback note (e.g. Revert wrong morning prices)";
        noteInput.disabled = state.busy;

        const cancelBtn = doc.createElement("button");
        cancelBtn.type = "button";
        cancelBtn.className = "btn btn-sm btn-outline-secondary";
        cancelBtn.textContent = "Cancel";
        cancelBtn.disabled = state.busy;
        cancelBtn.addEventListener("click", () => history.clearDetail());

        const applyBtn = doc.createElement("button");
        applyBtn.type = "button";
        applyBtn.id = "product-history-restore-confirm-btn";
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
      showToast(`Catalog restored${hashTag}: ${s.create || 0} recreated, ${s.update || 0} updated, ${s.delete || 0} removed.`, "success");
      refreshAppAfterCatalogWrite();
      history.load();
    },
  });

  function switchModalTab(tabName) {
    const isHistory = tabName === "history";
    const iState = importer.state(), hState = history.state();
    if (iState.busy || iState.confirming || hState.busy || hState.confirming) return;
    el("product-import-tab-import")?.classList.toggle("active", !isHistory);
    el("product-import-tab-history")?.classList.toggle("active", isHistory);
    el("product-import-tab-import")?.setAttribute("aria-selected", String(!isHistory));
    el("product-import-tab-history")?.setAttribute("aria-selected", String(isHistory));
    el("product-import-pane-import")?.classList.toggle("d-none", isHistory);
    el("product-import-pane-history")?.classList.toggle("d-none", !isHistory);
    el("product-import-preview-btn")?.classList.toggle("d-none", isHistory);
    el("product-import-confirm-btn")?.classList.toggle("d-none", isHistory);
    if (isHistory) history.load();
  }

  let requestedOpenTab = "import";
  el("products-catalog-history-btn")?.addEventListener("click", () => {
    if (!requireCapability("catalog.write")) return;
    requestedOpenTab = "history";
    bootstrap.Modal.getOrCreateInstance(modal).show();
  });
  el("product-import-tab-import")?.addEventListener("click", () => switchModalTab("import"));
  el("product-import-tab-history")?.addEventListener("click", () => switchModalTab("history"));
  el("product-history-refresh-btn")?.addEventListener("click", () => history.load());

  el("product-import-file").addEventListener("change", () => {
    mappingReady = false; headers = []; el("product-import-columns").replaceChildren();
    el("product-import-mapping").classList.add("d-none"); importer.invalidate();
  });
  el("product-import-mode").addEventListener("change", importer.invalidate);
  el("product-import-create-categories").addEventListener("change", importer.invalidate);
  el("product-import-auto-codes")?.addEventListener("change", importer.invalidate);
  el("product-import-changes-only")?.addEventListener("change", () => {
    const current = importer.state().preview;
    if (current) renderImportRows(current);
  });
  el("product-import-preview-btn").addEventListener("click", importer.preview);
  el("product-import-confirm-btn").addEventListener("click", importer.commit);
  el("product-import-template-btn").addEventListener("click", () => {
    if (requireCapability("catalog.write")) openReportDownload("/api/products/import/template");
  });
  el("product-import-prefill-btn")?.addEventListener("click", () => {
    if (!requireCapability("catalog.write")) return;
    const scopeParam = allBranches() ? "all" : "current";
    downloadSpreadsheet(
      `/api/products/import/template?include_products=1&catalog_scope=${scopeParam}`,
      `product_catalog_${scopeParam}.xlsx`,
      "product-import-error"
    );
  });
  modal.addEventListener("show.bs.modal", event => {
    if (!scope()) { event.preventDefault(); return; }
    el("product-import-branch").textContent = allBranches() ? "All active branches" : (currentBranch.name || String(currentBranch.id));
    el("product-import-all-help").classList.toggle("d-none", !allBranches());
    importer.invalidate();
    history.reset();
    switchModalTab(requestedOpenTab);
    requestedOpenTab = "import";
  });
  modal.addEventListener("hide.bs.modal", event => {
    const state = importer.state();
    const hState = history.state();
    if (state.busy || state.confirming || hState.busy || hState.confirming) event.preventDefault();
  });
  modal.addEventListener("hidden.bs.modal", () => {
    importer.invalidate();
    history.reset();
    requestedOpenTab = "import";
  });
  importer.invalidate();
})(typeof window === "undefined" ? globalThis : window);
