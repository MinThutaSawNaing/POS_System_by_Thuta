/* Bulk branch physical stock count & adjustment via Excel/CSV.
 * Always previewed with a signed state token and explicitly confirmed. */
(function (root) {
  "use strict";

  function affectedCount(summary) {
    return (Number(summary?.increase) || 0) + (Number(summary?.decrease) || 0);
  }

  function createBranchStockAdjuster(env) {
    let busy = false, preview = null, token = null, error = "", snapshot = null;
    let confirming = false;
    let revision = 0;

    const settings = () => ({
      file: env.file(),
      branchId: env.branchId(),
      mapping: JSON.stringify(env.mapping()),
      reason: String(env.reason?.() || "").trim(),
    });
    const unchanged = saved => {
      const current = settings();
      return saved && current.file === saved.file && current.branchId === saved.branchId &&
        current.mapping === saved.mapping && current.reason === saved.reason;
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
        reason: saved.reason,
      };
    }

    async function inspect() {
      if (busy) return;
      const saved = settings(), ownRevision = ++revision;
      token = null; preview = null; snapshot = null; error = "";
      if (!saved.file || !saved.branchId) {
        error = "Choose a spreadsheet and an active branch first."; render(); return;
      }
      busy = true; render();
      try {
        const data = await env.request("/api/products/stock-adjustment/preview", payload(saved));
        if (revision !== ownRevision || !unchanged(saved)) return;
        if (!data.success) throw new Error(data.message || "Could not preview stock adjustment.");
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
      const message = `Apply branch stock adjustments to ${affectedCount(s)} product(s) ` +
        `(${s.increase} increase, ${s.decrease} decrease, net ${s.net_delta >= 0 ? "+" : ""}${s.net_delta})?`;
      confirming = true; render();
      let confirmed = false;
      try { confirmed = await env.confirm(message, {...s}); }
      finally { confirming = false; }
      if (!confirmed || !canCommit()) { render(); return; }
      const saved = snapshot, signedToken = token, ownRevision = revision;
      busy = true; error = ""; render();
      try {
        const data = await env.request("/api/products/stock-adjustment/commit", {
          ...payload(saved),
          preview_token: signedToken,
        });
        if (!data.success) throw new Error(data.message || "Stock adjustment failed. Preview again.");
        token = null; snapshot = null;
        if (revision === ownRevision && unchanged(saved)) {
          preview = null;
          busy = false; render();
          env.committed(data);
        }
      } catch (reason) {
        token = null;
        if (revision === ownRevision) error = reason.message + " Preview again before applying.";
      } finally { busy = false; render(); }
    }

    return {preview: inspect, commit, invalidate, state};
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = {createBranchStockAdjuster};
  }
  if (!root.document) return;

  const doc = root.document, el = id => doc.getElementById(id);
  const modal = el("branchStockAdjustmentModal");
  if (!modal) return;

  const fields = {
    product_id: "Product ID",
    product_name: "Product Name",
    barcode: "Barcode",
    sku: "SKU",
    product_code: "Product Code",
    counted_stock: "Counted Stock (exact)",
    qty_delta: "Qty Adjustment (+/-)",
    unit_cost: "Unit Cost (for increases)",
    reason: "Reason",
  };

  const branchId = () => typeof currentBranch !== "undefined" && currentBranch?.id &&
    !dashboardSessionStale && !dashboardBranchStale && !branchSwitchInFlight &&
    hasCapability("catalog.write") ? String(currentBranch.id) : null;

  const mapping = () => {
    const result = {};
    Object.keys(fields).forEach(key => {
      const select = el("branch-adj-map-" + key);
      if (select) result[key] = select.value;
    });
    return result;
  };

  async function downloadSpreadsheet(url, fallbackFilename) {
    const errBox = el("branch-adj-error");
    if (errBox) { errBox.textContent = ""; errBox.classList.add("d-none"); }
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
      if (errBox) { errBox.textContent = message; errBox.classList.remove("d-none"); }
      if (typeof showToast === "function") showToast(message, "error");
    }
  }

  let headers = [], mappingReady = false;
  function renderColumns(columns, inferred) {
    if (mappingReady && JSON.stringify(columns) === JSON.stringify(headers)) return;
    headers = columns; mappingReady = true;
    const holder = el("branch-adj-columns"); holder.replaceChildren();
    Object.entries(fields).forEach(([key, label]) => {
      const wrapper = doc.createElement("div"); wrapper.className = "col-12 col-sm-6 col-lg-4";
      const title = doc.createElement("label"); title.className = "form-label small";
      title.htmlFor = "branch-adj-map-" + key; title.textContent = label;
      const select = doc.createElement("select"); select.className = "form-select form-select-sm";
      select.id = title.htmlFor;
      const empty = doc.createElement("option"); empty.value = ""; empty.textContent = "Not imported";
      select.appendChild(empty);
      columns.forEach(header => {
        const option = doc.createElement("option"); option.value = header; option.textContent = header;
        select.appendChild(option);
      });
      select.value = inferred[key] || "";
      select.addEventListener("change", adjuster.invalidate);
      wrapper.appendChild(title); wrapper.appendChild(select); holder.appendChild(wrapper);
    });
    el("branch-adj-mapping").classList.remove("d-none");
  }

  function renderRows(previewData) {
    const table = el("branch-adj-rows"); table.replaceChildren();
    const changesOnly = el("branch-adj-changes-only")?.checked === true;
    const rows = previewData.rows || [];
    const visible = changesOnly ? rows.filter(r => r.action !== "skip") : rows;
    if (!visible.length && rows.length) {
      const tr = doc.createElement("tr");
      const td = doc.createElement("td");
      td.colSpan = 7;
      td.className = "text-muted text-center py-3";
      td.textContent = "All rows have no stock change. Uncheck 'Show changes & errors only' to view them.";
      tr.appendChild(td);
      table.appendChild(tr);
      return;
    }
    visible.forEach(row => {
      const tr = doc.createElement("tr");
      const codes = [row.barcode, row.sku, row.product_code].filter(Boolean).join(" / ") || "—";
      const deltaText = row.action === "increase" || row.action === "decrease"
        ? `${row.before_stock} → ${row.after_stock} (${row.delta >= 0 ? "+" : ""}${row.delta})`
        : (row.before_stock !== null && row.before_stock !== undefined ? String(row.before_stock) : "—");
      [row.row ?? "—", row.name || "", codes, deltaText].forEach(val => {
        const td = doc.createElement("td"); td.textContent = String(val); tr.appendChild(td);
      });
      const actTd = doc.createElement("td");
      const badge = doc.createElement("span");
      const styles = {
        increase: "badge text-bg-success",
        decrease: "badge text-bg-warning",
        skip: "badge text-bg-secondary",
        error: "badge text-bg-dark",
      };
      badge.className = styles[row.action] || "badge text-bg-secondary";
      badge.textContent = row.action;
      actTd.appendChild(badge);
      tr.appendChild(actTd);

      const detTd = doc.createElement("td");
      detTd.textContent = row.message || "";
      tr.appendChild(detTd);
      if (row.action === "error") tr.className = "table-danger";
      table.appendChild(tr);
    });
  }

  async function loadHistory() {
    const list = el("branch-adj-history-list");
    if (!list || !branchId()) return;
    list.replaceChildren();
    try {
      const res = await root.fetch("/api/products/stock-adjustment/commits", {credentials: "same-origin"});
      const data = await res.json();
      if (!res.ok || !data.success) throw new Error(data.message || "Could not load adjustment history.");
      const commits = data.commits || [];
      if (!commits.length) {
        const empty = doc.createElement("div");
        empty.className = "text-muted small py-3 text-center border rounded";
        empty.textContent = "No branch stock adjustments recorded yet for this branch.";
        list.appendChild(empty);
        return;
      }
      commits.forEach(item => {
        const card = doc.createElement("div");
        card.className = "border rounded p-2 mb-2 bg-body-tertiary";
        const s = item.summary || {};
        const header = doc.createElement("div");
        header.className = "d-flex flex-wrap align-items-center gap-2";
        const code = doc.createElement("code");
        code.textContent = "#" + item.commit_hash;
        const msg = doc.createElement("strong");
        msg.textContent = item.message;
        header.append(code, msg);
        const sub = doc.createElement("div");
        sub.className = "small text-muted mt-1";
        sub.textContent = `${item.created_at_local || ""} · by ${item.author_username || "System"} · ` +
          `+${s.increase || 0} increased · -${s.decrease || 0} decreased (net ${(s.net_delta || 0) >= 0 ? "+" : ""}${s.net_delta || 0})`;
        card.append(header, sub);
        list.appendChild(card);
      });
    } catch (err) {
      const div = doc.createElement("div");
      div.className = "alert alert-danger small";
      div.textContent = err.message;
      list.appendChild(div);
    }
  }

  const adjuster = createBranchStockAdjuster({
    file: () => el("branch-adj-file").files[0],
    branchId,
    mapping: () => mappingReady ? mapping() : {},
    reason: () => el("branch-adj-reason")?.value || "",
    confirm: (message, s) => typeof showConfirmDialogAsync === "function"
      ? showConfirmDialogAsync({
          title: "Confirm branch stock adjustment",
          message,
          confirmLabel: "Apply adjustments",
          cancelLabel: "Keep reviewing",
          variant: "warning",
          icon: "bi-sliders",
          stats: [
            {label: "Increased", value: Number(s.increase) || 0, tone: "success"},
            {label: "Decreased", value: Number(s.decrease) || 0, tone: "warning"},
            {label: "Unchanged", value: Number(s.skip) || 0, tone: "secondary"},
          ],
          note: "Updates live branch stock immediately and posts accounting FIFO entries when Accounting is enabled.",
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
      catch (err) { throw new Error("The server could not read this stock adjustment."); }
      if (!response.ok) throw new Error(data.message || "Stock adjustment request failed.");
      return data;
    },
    render(state) {
      modal.setAttribute("aria-busy", String(state.busy));
      el("branch-adj-working").classList.toggle("d-none", !state.busy);
      el("branch-adj-preview-btn").disabled = state.busy;
      el("branch-adj-confirm-btn").disabled = !state.canCommit;
      el("branch-adj-error").textContent = state.error;
      el("branch-adj-error").classList.toggle("d-none", !state.error);
      el("branch-adj-preview").classList.toggle("d-none", !state.preview);
      if (!state.preview) return;
      const s = state.preview.summary;
      el("branch-adj-summary").textContent =
        `${s.increase} increase · ${s.decrease} decrease · net ${s.net_delta >= 0 ? "+" : ""}${s.net_delta} · ${s.skip} unchanged · ${s.error} error(s)`;
      const notices = el("branch-adj-warnings"); notices.replaceChildren();
      const warningsList = state.preview.warnings || [];
      el("branch-adj-warnings-box")?.classList.toggle("d-none", warningsList.length === 0);
      warningsList.forEach(w => {
        const li = doc.createElement("li"); li.textContent = w; notices.appendChild(li);
      });
      renderRows(state.preview);
    },
    committed(data) {
      const s = data.summary || {};
      const hashTag = data.commit?.commit_hash ? ` (#${data.commit.commit_hash})` : "";
      showToast(`Branch stock adjusted${hashTag}: ${s.increase || 0} increased, ${s.decrease || 0} decreased.`, "success");
      el("branch-adj-file").value = "";
      mappingReady = false; headers = [];
      el("branch-adj-columns").replaceChildren();
      el("branch-adj-mapping").classList.add("d-none");
      if (el("branch-adj-reason")) el("branch-adj-reason").value = "";
      bootstrap.Modal.getInstance(modal)?.hide();
      if (typeof invalidateProductsCache === "function") invalidateProductsCache();
      if (typeof loadProducts === "function") loadProducts();
      if (typeof loadDashboardStats === "function") loadDashboardStats();
      if (typeof loadProductsForPOS === "function") loadProductsForPOS();
    },
  });

  function switchTab(tab) {
    const isHist = tab === "history";
    el("branch-adj-tab-import")?.classList.toggle("active", !isHist);
    el("branch-adj-tab-history")?.classList.toggle("active", isHist);
    el("branch-adj-pane-import")?.classList.toggle("d-none", isHist);
    el("branch-adj-pane-history")?.classList.toggle("d-none", !isHist);
    el("branch-adj-preview-btn")?.classList.toggle("d-none", isHist);
    el("branch-adj-confirm-btn")?.classList.toggle("d-none", isHist);
    if (isHist) loadHistory();
  }

  el("branch-adj-tab-import")?.addEventListener("click", () => switchTab("import"));
  el("branch-adj-tab-history")?.addEventListener("click", () => switchTab("history"));
  el("branch-adj-file").addEventListener("change", () => {
    mappingReady = false; headers = []; el("branch-adj-columns").replaceChildren();
    el("branch-adj-mapping").classList.add("d-none"); adjuster.invalidate();
  });
  el("branch-adj-reason")?.addEventListener("input", adjuster.invalidate);
  el("branch-adj-changes-only")?.addEventListener("change", () => {
    const cur = adjuster.state().preview;
    if (cur) renderRows(cur);
  });
  el("branch-adj-preview-btn").addEventListener("click", adjuster.preview);
  el("branch-adj-confirm-btn").addEventListener("click", adjuster.commit);
  el("branch-adj-prefill-btn")?.addEventListener("click", () => {
    if (requireCapability("catalog.write")) {
      downloadSpreadsheet("/api/products/stock-adjustment/template?include_products=1", "branch_stock_count.xlsx");
    }
  });
  el("branch-adj-template-btn")?.addEventListener("click", () => {
    if (requireCapability("catalog.write")) {
      downloadSpreadsheet("/api/products/stock-adjustment/template", "branch_stock_adjustment_template.xlsx");
    }
  });

  modal.addEventListener("show.bs.modal", event => {
    if (!branchId()) { event.preventDefault(); return; }
    el("branch-adj-branch").textContent = currentBranch.name || String(currentBranch.id);
    adjuster.invalidate();
    switchTab("import");
  });
  modal.addEventListener("hidden.bs.modal", () => adjuster.invalidate());
  adjuster.invalidate();
})(typeof window === "undefined" ? globalThis : window);
