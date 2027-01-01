/* Live-only accounting workspace. No financial payloads or drafts enter browser storage. */
(() => {
  "use strict";
  const root = document.getElementById("accounting-section");
  if (!root) return;
  const el = name => document.getElementById(`accounting-${name}`);
  const API = "/api/accounting";
  const PAGE_SIZE = 120;
  const PAGED_TABS = new Set(["ledger", "journals", "expenses", "assets", "receivables", "payables", "inventory", "invoices"]);
  const DATE_TABS = new Set(["statements", "ledger", "journals", "expenses", "invoices"]);
  const SEARCH_PLACEHOLDERS = {
    ledger: "Search description, reference, job, or account",
    journals: "Search memo prefix or #ID",
    expenses: "Search payee prefix or #ID",
    assets: "Search asset name prefix or #ID",
    receivables: "Search customer prefix or #sale ID",
    payables: "Search reference prefix or #ID",
    inventory: "Search product name, product code, SKU, barcode or #ID",
    invoices: "Search invoice number prefix or #ID",
  };
  const tabs = [...root.querySelectorAll("[data-accounting-tab]")];
  const emptyPaging = () => ({cursor: null, stack: [], nextCursor: null, hasMore: false, page: 1});
  const state = {identity: null, epoch: 0, load: 0, list: 0, detail: 0, doubleEntry: 0, status: null,
    opening: null, tab: "statements", paging: emptyPaging(), blockerPaging: emptyPaging(),
    listAbort: null, doubleEntryAbort: null, searchTimer: null, live: false, loading: false, pending: false,
    editor: null, setup: null, items: [], serial: 0, paymentBlockers: [], resolvingPayments: false};
  function resetPaging() { state.paging = emptyPaging(); }
  function abortListRequest() {
    if (state.listAbort) {
      try { state.listAbort.abort(); } catch (_) {}
      state.listAbort = null;
    }
  }
  function abortDoubleEntryRequest() {
    if (state.doubleEntryAbort) {
      try { state.doubleEntryAbort.abort(); } catch (_) {}
      state.doubleEntryAbort = null;
    }
  }
  const identity = () => typeof inventoryIdentity === "function" ? inventoryIdentity() : null;
  const allowed = () => typeof hasCapability === "function" && hasCapability("section.accounting") && (hasCapability("accounting") || hasCapability("admin"));
  const online = () => navigator.onLine !== false &&
    !(typeof isBrowserOffline === "function" && isBrowserOffline()) &&
    !(typeof checkoutServerUnavailable !== "undefined" && checkoutServerUnavailable);
  const usable = () => allowed() && identity() === state.identity &&
    !(typeof dashboardSessionStale !== "undefined" && dashboardSessionStale) &&
    !(typeof dashboardBranchStale !== "undefined" && dashboardBranchStale) &&
    !(typeof branchSwitchInFlight !== "undefined" && branchSwitchInFlight);
  const visible = () => root.style.display !== "none" && !root.hidden;
  const today = () => {
    if (state.status?.today && /^\d{4}-\d{2}-\d{2}$/.test(state.status.today)) return state.status.today;
    const d = new Date();
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  };
  function node(tag, text, className) {
    const result = document.createElement(tag);
    if (text != null) result.textContent = String(text);
    if (className) result.className = className;
    return result;
  }
  function button(text, callback, className = "btn btn-outline-secondary", icon = null) {
    const result = node("button", icon ? null : text, className);
    result.type = "button";
    if (icon) {
      const glyph = node("i", null, `bi ${icon}`);
      glyph.setAttribute("aria-hidden", "true");
      result.append(glyph, node("span", text));
    }
    result.addEventListener("click", callback);
    return result;
  }
  function badge(text, tone = "neutral") {
    return node("span", text, `accounting-badge accounting-badge-${tone}`);
  }
  function skeleton(rows = 5) {
    const card = node("div", null, "accounting-skeleton-card");
    card.setAttribute("role", "status");
    card.setAttribute("aria-label", "Loading live records");
    const widths = ["38%", "100%", "94%", "98%", "86%", "92%"];
    for (let i = 0; i < rows; i++) {
      const bar = node("div", null, "accounting-skeleton-row");
      bar.style.width = widths[i % widths.length];
      card.append(bar);
    }
    return card;
  }
  function message(target, text) {
    target.textContent = text || "";
    target.hidden = !text;
  }
  function error(text, target = el("error")) {
    message(target, text);
    if (text && visible()) target.focus({preventScroll: true});
  }
  function id(value, label = "ID") {
    const n = Number(value);
    if (!/^\d+$/.test(String(value)) || !Number.isSafeInteger(n) || n <= 0) throw new Error(`${label} must be a positive numeric ID.`);
    return n;
  }
  function cents(value, label = "Amount") {
    const text = String(value ?? "").trim();
    if (!/^(\d+|\d{1,3}(,\d{3})*)(\.\d{1,2})?$/.test(text)) throw new Error(`${label} must be a non-negative amount with at most two decimals.`);
    const [whole, fraction = ""] = text.replace(/,/g, "").split(".");
    return BigInt(whole) * 100n + BigInt(fraction.padEnd(2, "0"));
  }
  function fromCents(value) {
    const sign = value < 0n ? "-" : "";
    const n = value < 0n ? -value : value;
    return `${sign}${n / 100n}.${String(n % 100n).padStart(2, "0")}`;
  }
  function money(value, positive = false, label = "Amount") {
    const n = cents(value, label);
    if (positive && n === 0n) throw new Error(`${label} must be greater than zero.`);
    return fromCents(n);
  }
  function displayMoney(value, currencyOverride = "") {
    const raw = String(value ?? "0").replace(/,/g, "").trim();
    const negative = raw.startsWith("-");
    const unsigned = negative ? raw.slice(1) : raw;
    let normalized = unsigned;
    if (typeof money === "function") {
      try { normalized = money(unsigned); }
      catch (_) { return String(value ?? "0"); }
    } else if (!/^\d+(?:\.\d+)?$/.test(unsigned)) {
      return String(value ?? "0");
    }
    const [whole, fraction = "00"] = normalized.split(".");
    const grouped = whole.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    const dec = fraction.padEnd(2, "0").slice(0, 2);
    const sign = negative && (whole !== "0" || dec !== "00") ? "-" : "";
    const currency = String(
      currencyOverride
      || (typeof state !== "undefined" ? (state?.status?.currency || state?.opening?.currency || "") : "")
    ).trim().toUpperCase();
    if ((currency === "MMK" || currency === "THB") && dec === "00") {
      return `${sign}${grouped}`;
    }
    return `${sign}${grouped}.${dec}`;
  }
  function date(value, label = "Date") {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(value) || Number.isNaN(Date.parse(`${value}T12:00:00Z`)) ||
        new Date(`${value}T12:00:00Z`).toISOString().slice(0, 10) !== value) throw new Error(`${label} must be a valid YYYY-MM-DD date.`);
    return value;
  }
  function postingDate(value) {
    date(value);
    if (state.status?.start_date && value < state.status.start_date) throw new Error("Posting date cannot precede the accounting start date.");
    if (state.status?.today && value > state.status.today) throw new Error(`Posting date cannot be after ${state.status.today}.`);
    if (state.status?.locked_through && value <= state.status.locked_through) throw new Error(`Posting is locked through ${state.status.locked_through}. Choose a later date.`);
    return value;
  }
  const locations = () => state.status?.locations || [];
  const locationName = value => locations().find(item => String(item.id) === String(value))?.name || `Location ${value}`;
  const central = item => item && (item.branch_id == null || ["central", "warehouse"].includes(item.kind));
  const selectedLocation = () => locations().find(item => String(item.id) === el("location").value);
  function writeLocation(branchOnly = false, centralOnly = false) {
    const item = selectedLocation();
    if (!item) throw new Error("Choose one accounting location. All locations is for reports only.");
    if (branchOnly && central(item)) throw new Error("Inventory count corrections are available for shop stock only.");
    if (centralOnly && !central(item)) throw new Error("Supplier bills and purchase returns belong to the central warehouse. Select that location first.");
    return id(item.id, "Location");
  }
  function query(values) {
    const params = new URLSearchParams();
    Object.entries(values).forEach(([key, value]) => { if (value !== "" && value != null) params.set(key, String(value)); });
    return params.toString();
  }
  function token() { return {identity: identity(), epoch: state.epoch}; }
  function current(t) { return t.identity === identity() && t.identity === state.identity && t.epoch === state.epoch && usable(); }
  async function request(path, body, requestOptions = null) {
    if (!online()) throw new Error("Accounting requires a live connection. Reconnect, refresh and retry; nothing is queued offline.");
    if (!usable()) throw new Error("Account or branch changed. Reload the dashboard before continuing.");
    const controller = new AbortController();
    let timedOut = false;
    const timeout = setTimeout(() => { timedOut = true; controller.abort(); }, 30000);
    const external = requestOptions?.signal || null;
    const onExternalAbort = () => controller.abort();
    if (external) {
      if (external.aborted) {
        clearTimeout(timeout);
        const cancelled = new Error("Request cancelled.");
        cancelled.aborted = true;
        throw cancelled;
      }
      external.addEventListener("abort", onExternalAbort, {once: true});
    }
    try {
      // The dashboard fetch wrapper adds the rendered account and branch headers.
      const response = await fetch(path, {method: body ? "POST" : "GET", cache: "no-store",
        credentials: "same-origin", signal: controller.signal,
        headers: body ? {"Content-Type": "application/json", "Accept": "application/json"} : {"Accept": "application/json"},
        ...(body ? {body: JSON.stringify(body)} : {})});
      const data = await response.json().catch(() => null);
      if (!response.ok || data?.success === false) {
        const failure = new Error(data?.message || data?.error || `Request failed (HTTP ${response.status}).`);
        // A timeout, transport failure, server failure or unreadable success can
        // follow a committed transaction. Never mint a replacement key for it.
        failure.definite = data?.retryable !== true && response.status >= 400 && response.status < 500 && ![408, 425, 429].includes(response.status);
        throw failure;
      }
      if (!data || response.redirected) throw new Error("The server did not return accounting JSON. Check your sign-in and connection.");
      return data;
    } catch (failure) {
      if (failure.name === "AbortError") {
        if (!timedOut && external?.aborted) {
          const cancelled = new Error("Request cancelled.");
          cancelled.aborted = true;
          throw cancelled;
        }
        throw new Error("The request timed out. Its outcome has not been confirmed.");
      }
      throw failure;
    } finally {
      clearTimeout(timeout);
      if (external) external.removeEventListener("abort", onExternalAbort);
    }
  }
  function options(select, choices, placeholder) {
    select.replaceChildren();
    if (placeholder != null) select.append(new Option(placeholder, ""));
    choices.forEach(([value, label]) => select.append(new Option(String(label), String(value))));
  }
  function field(parent, name, label, type = "text", value = "", choices = null, required = true) {
    const wrap = node("div", null, "col-12 col-sm-6 col-lg-4");
    const input = node(choices ? "select" : "input", null, choices ? "form-select" : "form-control");
    input.id = `accounting-field-${++state.serial}`;
    input.name = name;
    input.required = required;
    if (choices) options(input, choices, "Choose…");
    else input.type = type;
    if (type === "number") { input.step = "1"; input.min = "1"; }
    if (type === "money") {
      input.type = "text";
      input.inputMode = "decimal";
      input.pattern = "([0-9]+|[0-9]{1,3}(,[0-9]{3})*)([.][0-9]{1,2})?";
      input.title = "Enter a non-negative amount with up to two decimals (e.g. 80000.00 or 80,000.00).";
      input.maxLength = 22;
    }
    input.value = value;
    const caption = node("label", `${label}${required ? " *" : ""}`, "form-label");
    caption.htmlFor = input.id;
    wrap.append(caption, input);
    parent.append(wrap);
    return input;
  }
  function check(parent, label) {
    const wrap = node("div", null, "form-check my-3");
    const input = node("input", null, "form-check-input");
    input.type = "checkbox"; input.required = true; input.id = `accounting-field-${++state.serial}`;
    const caption = node("label", label, "form-check-label"); caption.htmlFor = input.id;
    wrap.append(input, caption); parent.append(wrap);
    return input;
  }
  function table(title, columns, items, opts = null) {
    const compact = Boolean(opts && opts.compact);
    const pageLimit = typeof PAGE_SIZE === "number" ? PAGE_SIZE : 120;
    const maxRows = Math.max(1, Math.min(Number(opts?.pageSize) || pageLimit, pageLimit));
    const list = Array.isArray(items) ? items : [];
    const totalPages = Math.max(1, Math.ceil(list.length / maxRows));
    let localPage = 1;
    const card = node("div", null, "accounting-table-card");
    const headerBar = node("div", null, "accounting-table-header");
    const countBadge = node("span", "", "accounting-table-count");
    headerBar.append(node("div", title, "accounting-table-title"), countBadge);
    const wrap = node("div", null, compact ? "table-responsive accounting-table-scroll-compact" : "table-responsive");
    wrap.tabIndex = 0; wrap.setAttribute("role", "region"); wrap.setAttribute("aria-label", title);
    const grid = node("table", null, "table table-hover align-middle mb-0");
    grid.append(node("caption", title, "visually-hidden"));
    const head = node("thead"), header = node("tr"), body = node("tbody");
    columns.forEach(([label, , numeric]) => {
      const th = node("th", label, numeric ? "accounting-money" : ""); th.scope = "col"; header.append(th);
    });
    head.append(header);
    const inlinePager = totalPages > 1 ? node("div", null, "accounting-inline-pager") : null;
    function renderSlice() {
      const start = (localPage - 1) * maxRows;
      const slice = list.slice(start, start + maxRows);
      countBadge.textContent = totalPages > 1
        ? `Showing ${start + 1}–${start + slice.length} of ${list.length} rows (${maxRows}/page)`
        : `${slice.length} ${slice.length === 1 ? "row" : "rows"}`;
      const fragment = document.createDocumentFragment();
      slice.forEach(item => {
        const tr = node("tr");
        columns.forEach(([, render, numeric]) => {
          const td = node("td", null, numeric ? "accounting-money" : "text-break");
          const content = render(item);
          if (content instanceof Node) td.append(content); else td.textContent = String(content ?? "—");
          tr.append(td);
        });
        fragment.append(tr);
      });
      if (!slice.length) {
        const tr = node("tr"), td = node("td", "No entries for this scope and filters.", "text-muted py-4 text-center");
        td.colSpan = columns.length; tr.append(td); fragment.append(tr);
      }
      body.replaceChildren(fragment);
      wrap.scrollTop = 0;
      if (inlinePager) {
        inlinePager.replaceChildren();
        const controls = node("div", null, "d-flex flex-wrap gap-1 align-items-center");
        const firstBtn = button("First", () => { localPage = 1; renderSlice(); }, "btn btn-outline-secondary btn-sm", "bi-chevron-double-left");
        const prevBtn = button("Previous", () => { if (localPage > 1) { localPage--; renderSlice(); } }, "btn btn-outline-secondary btn-sm", "bi-chevron-left");
        const nextBtn = button("Next", () => { if (localPage < totalPages) { localPage++; renderSlice(); } }, "btn btn-outline-secondary btn-sm", "bi-chevron-right");
        firstBtn.disabled = localPage <= 1;
        prevBtn.disabled = localPage <= 1;
        nextBtn.disabled = localPage >= totalPages;
        controls.append(firstBtn, prevBtn, nextBtn);
        inlinePager.append(node("span", `Page ${localPage} of ${totalPages} · max ${maxRows} rows per page`, "text-muted"), controls);
      }
    }
    renderSlice();
    grid.append(head, body); wrap.append(grid);
    if (inlinePager) card.append(headerBar, wrap, inlinePager);
    else card.append(headerBar, wrap);
    return card;
  }
  function clearDoubleEntry(hideModal = false) {
    abortDoubleEntryRequest();
    ++state.doubleEntry;
    const modalEl = el("double-entry-modal");
    if (hideModal && modalEl && globalThis.bootstrap?.Modal) {
      try { globalThis.bootstrap.Modal.getInstance(modalEl)?.hide(); } catch (_) {}
    }
    if (el("double-entry-error")) message(el("double-entry-error"), "");
    if (el("double-entry-loading")) el("double-entry-loading").hidden = true;
    if (el("double-entry-summary")) { el("double-entry-summary").replaceChildren(); el("double-entry-summary").hidden = true; }
    if (el("double-entry-content")) el("double-entry-content").replaceChildren();
    if (el("double-entry-ref")) { el("double-entry-ref").textContent = ""; el("double-entry-ref").hidden = true; }
    if (el("double-entry-currency")) { el("double-entry-currency").textContent = ""; el("double-entry-currency").hidden = true; }
    if (el("double-entry-footer-note")) el("double-entry-footer-note").textContent = "";
  }
  function clearResults() {
    abortListRequest();
    ++state.list; ++state.detail;
    state.items = [];
    el("results").replaceChildren(); el("pagination").replaceChildren(); el("pagination").hidden = true;
    el("document").replaceChildren(); el("document").hidden = true;
    root.querySelectorAll("a[data-accounting-export]").forEach(link => link.remove());
  }
  function syncControls() {
    const blocked = state.pending || state.loading || state.resolvingPayments || !online() || !usable();
    tabs.forEach(tab => { tab.disabled = blocked || Boolean(state.editor?.uncertain); });
    el("location").disabled = blocked || Boolean(state.editor);
    el("refresh").disabled = state.pending || state.loading || Boolean(state.editor?.uncertain || state.setup?.uncertain);
    el("filter-form").querySelectorAll("input,select,button").forEach(input => { input.disabled = blocked; });
    el("toolbar").querySelectorAll("button").forEach(input => { input.disabled = blocked || !state.live; });
    el("pagination").querySelectorAll("button").forEach(input => { if (blocked) input.disabled = true; });
    el("setup-fields").disabled = blocked || !state.opening || Boolean(state.setup?.uncertain);
    el("activate").disabled = blocked || state.paymentBlockers.length > 0 || (!state.opening && !state.setup?.uncertain);
    el("complete-all-payments").disabled = blocked || !state.paymentBlockers.length;
    el("correct-activation-balance").disabled = blocked || !state.live || Boolean(state.editor);
    el("add-activation-payable").disabled = blocked || !state.live || Boolean(state.editor);
    el("reset").disabled = blocked || !state.live || Boolean(state.editor);
    if (state.editor) {
      state.editor.fields.disabled = blocked || !state.live || state.editor.uncertain;
      state.editor.submit.disabled = blocked || !state.live;
      state.editor.cancel.disabled = state.pending || state.editor.uncertain;
    }
    root.querySelectorAll("[data-accounting-action]").forEach(input => { input.disabled = blocked || !state.live; });
  }
  function acknowledgeDraft() {
    if (!state.editor) return true;
    error("Save or discard the open form before changing this view. An unconfirmed request must be retried with the same key.", state.editor.error);
    return false;
  }
  function accountOptions(expense = false, opening = false) {
    return (state.status?.accounts || []).filter(account => !account.control &&
      (!expense || account.type === "expense") &&
      (!opening || ["CASH", "BANK", "TAX_PAYABLE", "CAPITAL"].includes(account.code)))
      .map(account => [account.code, `${account.code} — ${account.name}`]);
  }
  const cashOptions = [["CASH", "Cash"], ["BANK", "Bank"]];
  const locationOptions = () => locations().map(item => [item.id, item.name]);
  const openingLocations = () => state.opening ? [
    ...state.opening.locations,
    {branch_id: null, name: "Central warehouse / head office"}
  ] : [];

  // Use the same bounded shared-supplier lookup as Purchase Orders. The visible
  // choice is the supplier record while its real ID remains the submitted value.
  function supplierFields(parent, prefix = "supplier") {
    const supplier = field(parent, `${prefix}_id`, "Supplier", "text", "", []);
    if (typeof makeRemoteInventorySelect !== "function") {
      supplier.disabled = true;
      throw new Error("The shared supplier selector is unavailable. Reload the dashboard before adding a supplier balance.");
    }
    makeRemoteInventorySelect(supplier, "/api/suppliers?view=lookup", "Supplier");
    return supplier;
  }

  function removableLine(container, title) {
    const fields = node("fieldset", null, "border rounded p-3 mb-3");
    fields.append(node("legend", title, "float-none w-auto px-2 h6"));
    const row = node("div", null, "row g-3 align-items-end");
    const remove = button(`Remove ${title.toLowerCase()}`, () => { fields.remove(); container.dispatchEvent(new Event("input", {bubbles: true})); }, "btn btn-outline-secondary mt-2");
    fields.append(row, remove); container.append(fields); return {fields, row};
  }
  function addOpeningLine() {
    const {fields, row} = removableLine(el("opening-lines"), "Opening balance");
    field(row, "location", "Location", "text", openingLocations()[0]?.branch_id || "",
      openingLocations().map(item => [item.branch_id, item.name]));
    field(row, "account", "Account", "text", "", accountOptions(false, true));
    const debit = field(row, "debit", "Debit", "money", "", null, false);
    const credit = field(row, "credit", "Credit", "money", "", null, false);
    debit.placeholder = "Example: 100000.00";
    credit.placeholder = "Example: 25000.00";
    fields.dataset.openingLine = "true"; updateEquity();
  }
  function addOpeningPayable() {
    const {fields, row} = removableLine(el("opening-payables"), "Supplier balance");
    supplierFields(row);
    const reference = field(row, "reference", "Reference");
    const amount = field(row, "amount", "Amount owed", "money");
    reference.placeholder = "Example: INV-2026-001";
    amount.placeholder = "Example: 50000.00";
    field(row, "due_date", "Due date", "date", "", null, false);
    fields.dataset.openingPayable = "true"; updateEquity();
  }
  const value = (parent, name) => parent.querySelector(`[name="${name}"]`).value.trim();
  function readOpening() {
    return [...el("opening-lines").children].map(row => {
      const loc = openingLocations().find(item => String(item.branch_id) === value(row, "location"));
      if (!loc) throw new Error("Select a valid location for each opening balance.");
      const debit = money(value(row, "debit") || "0"), credit = money(value(row, "credit") || "0");
      if ((debit !== "0.00") === (credit !== "0.00")) throw new Error("Each opening row needs either a debit or a credit, not both.");
      return {branch_id: loc.branch_id == null ? null : id(loc.branch_id, "Branch"),
        account_code: value(row, "account"), debit, credit};
    });
  }
  function updateEquity() {
    if (!state.opening) { el("opening-equity").textContent = "Refresh the live opening review to calculate opening equity."; return; }
    try {
      const balances = new Map();
      const add = (branch, name, amount) => {
        const key = branch == null ? "central" : String(branch);
        const old = balances.get(key) || {name, total: 0n}; old.total += amount; balances.set(key, old);
      };
      (state.opening.locations || []).forEach(loc => add(loc.branch_id, loc.name,
        cents(loc.stock_value || 0) + cents(loc.receivables || 0)));
      add(null, "Central warehouse", cents(state.opening.warehouse?.value || 0) - cents(state.opening.unbilled_receipts || 0));
      [...el("opening-lines").children].forEach(row => {
        const loc = openingLocations().find(item => String(item.branch_id) === value(row, "location"));
        if (loc) add(loc.branch_id, loc.name, cents(value(row, "debit") || "0") - cents(value(row, "credit") || "0"));
      });
      [...el("opening-payables").children].forEach(row => add(null, "Central warehouse", -cents(value(row, "amount") || "0")));
      const total = [...balances.values()].reduce((sum, loc) => sum + loc.total, 0n);
      el("opening-equity").textContent = `Computed opening equity: ${fromCents(total)} ${state.opening.currency || state.status.currency}. ` +
        [...balances.values()].map(loc => `${loc.name}: ${fromCents(loc.total)}`).join("; ") + ". Positive equity is a credit; negative equity is a debit. The server calculates the final balancing entries.";
    } catch (_) { el("opening-equity").textContent = "Enter valid two-decimal opening amounts to preview net assets and opening equity."; }
  }
  function renderOpening(data) {
    el("opening-summary").replaceChildren(table(`Opening review — ${data.date} · ${data.currency}`, [
      ["Location", row => row.name], ["Stock quantity", row => row.stock_quantity, true],
      ["Stock value", row => displayMoney(row.stock_value), true], ["Receivables", row => displayMoney(row.receivables), true],
    ], [...(data.locations || []), {name: "Central warehouse", stock_quantity: data.warehouse?.quantity,
      stock_value: data.warehouse?.value, receivables: "0.00"}]));
    const warnings = el("opening-warnings"); warnings.replaceChildren();
    (data.warnings || []).forEach(item => warnings.append(node("p", typeof item === "string" ? item : JSON.stringify(item))));
    if (data.unvalued_stock?.length) {
      warnings.append(node("p", "Unvalued stock needs cost review before activation:", "fw-semibold"));
      const list = node("ul", null, "mb-0");
      data.unvalued_stock.forEach(item => list.append(node("li", `${item.name} (#${item.product_id}) — ${item.quantity} at ${typeof item.location === "object" ? JSON.stringify(item.location) : item.location}`)));
      warnings.append(list);
    }
    warnings.hidden = !warnings.childNodes.length; updateEquity();
  }

  function renderPaymentBlockers(data) {
    const section = el("payment-blockers"), list = el("payment-blockers-list");
    const pager = el("payment-blockers-pagination");
    const limit = typeof PAGE_SIZE === "number" ? PAGE_SIZE : 120;
    state.paymentBlockers = Array.isArray(data?.payments) ? data.payments.slice(0, limit) : [];
    list.replaceChildren();
    state.paymentBlockers.forEach(payment => {
      const row = node("div", null, "list-group-item bg-transparent");
      const layout = node("div", null, "d-flex flex-wrap justify-content-between align-items-center gap-3");
      const details = node("div");
      details.append(node("strong", `${displayMoney(payment.amount, payment.currency)} ${payment.currency}`));
      details.append(node("div", `${payment.branch} · ${payment.cashier}`, "small"));
      details.append(node("div", `Order ${payment.order_id} · ${payment.created_at || "time unavailable"}`, "small text-muted"));
      const action = button("Complete sale", () => completePaymentBlocker(payment.id, action), "btn btn-danger btn-sm");
      action.setAttribute("aria-label", `Complete captured payment order ${payment.order_id}`);
      layout.append(details, action); row.append(layout); list.append(row);
    });
    section.hidden = !state.paymentBlockers.length;
    const more = Boolean(data?.has_more || data?.truncated);
    message(el("payment-blockers-status"), state.paymentBlockers.length
      ? `${state.paymentBlockers.length}${more ? "+" : ""} captured payment${state.paymentBlockers.length === 1 ? "" : "s"} block activation.`
      : "No captured payments are waiting for sale completion.");
    if (pager) {
      pager.replaceChildren();
      const paging = state.blockerPaging || {page: 1, stack: [], cursor: null};
      paging.hasMore = more;
      paging.nextCursor = data?.next_cursor || null;
      if (more || paging.page > 1) {
        const controls = node("div", null, "d-flex flex-wrap gap-2 align-items-center");
        const prev = button("Previous", () => {
          if (!paging.stack.length) return;
          paging.cursor = paging.stack.pop();
          paging.page = Math.max(1, paging.page - 1);
          loadPaymentBlockers();
        }, "btn btn-outline-danger btn-sm", "bi-chevron-left");
        prev.disabled = paging.page <= 1;
        const next = button("Next", () => {
          if (!paging.hasMore || !paging.nextCursor) return;
          paging.stack.push(paging.cursor);
          paging.cursor = paging.nextCursor;
          paging.page += 1;
          loadPaymentBlockers();
        }, "btn btn-outline-danger btn-sm", "bi-chevron-right");
        next.disabled = !paging.hasMore || !paging.nextCursor;
        controls.append(prev, next);
        pager.append(node("span", `Page ${paging.page} · showing ${state.paymentBlockers.length} (max ${limit} per page)`, "small text-muted"), controls);
        pager.hidden = false;
      } else {
        pager.hidden = true;
      }
    }
    syncControls();
  }

  async function loadPaymentBlockers(reset = false) {
    if (reset) state.blockerPaging = emptyPaging();
    const qs = query({per_page: PAGE_SIZE, cursor: state.blockerPaging.cursor});
    const data = await request(`${API}/payment-blockers?${qs}`);
    renderPaymentBlockers(data);
  }

  async function completePaymentBlocker(paymentId, action) {
    if (state.resolvingPayments) return false;
    state.resolvingPayments = true; message(el("payment-blockers-status"), "Completing the saved sale safely…"); syncControls();
    if (action) action.textContent = "Completing…";
    try {
      await request(`${API}/payment-blockers/${encodeURIComponent(paymentId)}/complete`, {});
      await loadPaymentBlockers(true);
      if (!state.paymentBlockers.length) {
        message(el("notice"), "All captured payments now have completed sales. Activation is available after the opening review refreshes.");
        await loadAccounting();
      }
      return true;
    } catch (failure) {
      message(el("payment-blockers-status"), `${failure.message} The captured payment remains safe and unlinked; correct the shown stock, price, promotion, branch currency, or cashier-account issue, then retry here. Do not collect payment again.`);
      return false;
    } finally {
      state.resolvingPayments = false;
      if (action) action.textContent = "Complete sale";
      syncControls();
    }
  }

  async function completeAllPaymentBlockers() {
    if (state.resolvingPayments || !state.paymentBlockers.length) return;
    const ids = state.paymentBlockers.map(payment => payment.id);
    for (const paymentId of ids) {
      const completed = await completePaymentBlocker(paymentId);
      if (!completed) break;
    }
  }

  async function saveOperation(op, build, path, success) {
    if (state.pending) return;
    if (!usable() || op.identity !== identity()) { error("Account or branch changed. Reload before posting.", op.error); return; }
    if (!online() || !state.live) { error("Reconnect and refresh live accounting data before posting. Nothing is queued offline.", op.error); return; }
    let payload;
    try {
      if (op.uncertain) payload = op.payload;
      else {
        if (!op.form.reportValidity()) return;
        payload = build();
        if (!op.key) {
          if (!globalThis.crypto?.randomUUID) throw new Error("Secure UUID generation is unavailable. Use HTTPS or localhost before posting.");
          op.key = crypto.randomUUID();
        }
        payload = {...payload, key: op.key};
        op.payload = payload;
      }
    } catch (failure) { error(failure.message, op.error); return; }
    state.pending = true; op.form.setAttribute("aria-busy", "true");
    message(op.error, ""); op.progress.textContent = "Posting to the live ledger…"; syncControls();
    const requestIdentity = identity();
    try {
      const response = await request(API + path, payload);
      if (requestIdentity !== identity() || !usable()) return;
      op.key = null; op.payload = null; op.uncertain = false;
      op.progress.textContent = "Saved successfully.";
      success();
      message(el("notice"), response?.message || "Saved to the ledger. Refreshing live balances…");
    } catch (failure) {
      if (requestIdentity !== identity() || !usable()) return;
      op.uncertain = !failure.definite;
      op.progress.textContent = op.uncertain ? "Outcome unconfirmed. The original values and request key are retained; use Retry to safely confirm this same operation. Do not re-enter it elsewhere." : "Not saved. Correct the form and retry.";
      op.submit.textContent = op.uncertain ? "Retry the same request" : op.submitLabel;
      error(failure.message, op.error);
    } finally {
      state.pending = false; op.form.removeAttribute("aria-busy"); syncControls();
    }
    if (!op.key && usable() && visible()) await loadAccounting();
  }
  function closeEditor() {
    if (state.pending || state.editor?.uncertain) return;
    state.editor = null; el("editor").replaceChildren(); el("editor").hidden = true; syncControls();
  }
  function openEditor(title, help, path, buildFields, buildPayload, {centralOnly = false, branchOnly = false, locationRequired = true} = {}) {
    if (!acknowledgeDraft()) return;
    if (locationRequired) try { writeLocation(branchOnly, centralOnly); } catch (failure) { error(failure.message); return; }
    if (!state.live || !usable() || !online()) { error("Refresh live accounting data before opening a form."); return; }
    const host = el("editor"); host.replaceChildren(); host.hidden = false;
    const body = node("div", null, "card-body");
    const headerRow = node("div", null, "d-flex align-items-start justify-content-between gap-2 mb-2");
    const heading = node("h3", title, "h5 mb-0"); heading.tabIndex = -1;
    const closeIcon = node("button", null, "btn-close");
    closeIcon.type = "button"; closeIcon.setAttribute("aria-label", "Discard form");
    closeIcon.addEventListener("click", closeEditor);
    headerRow.append(heading, closeIcon);
    body.append(headerRow, node("p", `${help}${locationRequired ? ` Location: ${locationName(el("location").value)}.` : ""} Required fields are marked *.`, "text-muted small"));
    const form = node("form"); form.autocomplete = "off";
    const fields = node("fieldset"); fields.append(node("legend", title, "visually-hidden"));
    const row = node("div", null, "row g-3"); fields.append(row);
    const controls = buildFields(row, fields);
    const alert = node("div", null, "alert alert-danger mt-3"); alert.hidden = true; alert.tabIndex = -1; alert.setAttribute("role", "alert");
    const progress = node("p", "", "mt-3 small text-muted"); progress.setAttribute("role", "status"); progress.setAttribute("aria-live", "polite");
    const actions = node("div", null, "d-flex flex-wrap gap-2 mt-3 pt-2 border-top");
    const submit = node("button", "Post to ledger", "btn btn-primary"); submit.type = "submit";
    const cancel = button("Discard form", closeEditor, "btn btn-outline-secondary");
    actions.append(submit, cancel); form.append(fields, alert, progress, actions); body.append(form); host.append(body);
    const op = {form, fields, error: alert, progress, submit, cancel, identity: identity(),
      location: locationRequired ? writeLocation(branchOnly, centralOnly) : null,
      key: null, uncertain: false, submitLabel: "Post to ledger", dirty: false};
    state.editor = op;
    form.addEventListener("input", () => { op.dirty = true; });
    form.addEventListener("submit", event => {
      event.preventDefault();
      saveOperation(op, () => buildPayload(controls, op), path, closeEditorAfterSuccess);
    });
    if (typeof host.scrollIntoView === "function") {
      const reduced = globalThis.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
      host.scrollIntoView({behavior: reduced ? "auto" : "smooth", block: "nearest"});
    }
    heading.focus(); syncControls();
  }
  function closeEditorAfterSuccess() {
    state.editor = null; el("editor").replaceChildren(); el("editor").hidden = true;
  }
  function dated(row) { return field(row, "date", "Posting date", "date", today()); }
  function payment(kind, item) {
    const ar = kind === "receivables";
    openEditor(ar ? "Receive customer payment" : "Pay supplier", `${ar ? item.customer_name : item.supplier_name} · ${item.reference || item.sale_id || item.id} · Outstanding ${displayMoney(item.balance)}. This settles the existing record, not a duplicate debt.`,
      `/${kind}/${id(item.id)}/pay`, row => ({date: dated(row), amount: field(row, "amount", "Payment amount", "money", money(item.balance)),
        account: field(row, "account", ar ? "Receive into" : "Pay from", "text", "CASH", cashOptions)}), controls => {
        const amount = money(controls.amount.value, true);
        if (cents(amount) > cents(item.balance)) throw new Error("Payment exceeds the displayed outstanding balance. Refresh if it changed.");
        return {date: postingDate(controls.date.value), amount, [ar ? "paid_to" : "paid_from"]: controls.account.value};
      }, {centralOnly: !ar});
  }
  function newExpense() {
    openEditor("Record expense", "Record a paid operating expense. Supplier credit bills belong in Payables.", "/expenses", row => ({
      date: dated(row), account: field(row, "account", "Expense account", "text", "", accountOptions(true)),
      amount: field(row, "amount", "Amount", "money"), paid: field(row, "paid", "Pay from", "text", "CASH", cashOptions),
      payee: field(row, "payee", "Payee"), description: field(row, "description", "Description"),
      job: field(row, "job", "Job (optional)", "text", "", null, false),
    }), (c, op) => {
      const job = c.job.value.trim();
      return {date: postingDate(c.date.value), location_id: op.location, account_code: c.account.value,
        amount: money(c.amount.value, true), paid_from: c.paid.value, payee: c.payee.value.trim(),
        description: c.description.value.trim(), ...(job ? {job} : {})};
    });
  }
  function newAsset() {
    openEditor("Register fixed asset", "Register a purchase or a reviewed opening asset. Opening asset uses opening equity instead of cash/bank. Depreciation is posted manually after review, not on an automatic schedule.", "/assets", row => {
      const life = field(row, "life", "Useful life (months)", "number");
      life.max = "1200";
      return {
        date: dated(row), name: field(row, "name", "Asset name"), category: field(row, "category", "Category"),
        cost: field(row, "cost", "Cost", "money"), salvage: field(row, "salvage", "Salvage value", "money", "0.00", null, false),
        life,
        paid: field(row, "paid", "Funding", "text", "CASH", [...cashOptions, ["OPENING_EQUITY", "Opening asset — opening equity (no cash payment)"]]),
        job: field(row, "job", "Job (optional)", "text", "", null, false),
      };
    }, (c, op) => {
      const cost = money(c.cost.value, true), salvage = money(c.salvage.value || "0");
      if (cents(salvage) > cents(cost)) throw new Error("Salvage value cannot exceed cost.");
      const job = c.job.value.trim();
      return {date: postingDate(c.date.value), location_id: op.location, name: c.name.value.trim(), category: c.category.value.trim(),
        cost, salvage_value: salvage, life_months: id(c.life.value, "Useful life"), paid_from: c.paid.value,
        ...(job ? {job} : {})};
    });
  }
  function assetAction(item, dispose) {
    const depreciable = cents(item.carrying_value) - cents(item.salvage_value);
    const summary = dispose
      ? `${item.name} · Carrying value ${displayMoney(item.carrying_value)}. Disposal removes the asset and records proceeds and gain/loss. It does not delete its history.`
      : `${item.name} · Carrying value ${displayMoney(item.carrying_value)} · Remaining depreciable ${displayMoney(fromCents(depreciable > 0n ? depreciable : 0n))}. Review the amount and period yourself; no automatic depreciation schedule runs.`;
    openEditor(dispose ? "Dispose of asset" : "Post reviewed depreciation", summary,
      `/assets/${id(item.id)}/${dispose ? "dispose" : "depreciate"}`, (row, fields) => {
        const controls = {date: dated(row), amount: field(row, "amount", dispose ? "Disposal proceeds (zero allowed)" : "Reviewed depreciation amount", "money", dispose ? "0.00" : "", null, !dispose)};
        if (dispose) controls.paid = field(row, "paid", "Receive proceeds into", "text", "CASH", cashOptions);
        controls.confirm = check(fields, dispose ? "I confirm disposal and its asset, cash and gain/loss impact." : "I reviewed this depreciation amount and confirm posting it once for this period.");
        return controls;
      }, c => {
        if (dispose) return {date: postingDate(c.date.value), proceeds: money(c.amount.value || "0"), paid_to: c.paid.value};
        const amount = money(c.amount.value, true);
        if (cents(amount) > depreciable) throw new Error("Depreciation exceeds the remaining depreciable value (carrying value minus salvage value).");
        return {date: postingDate(c.date.value), amount};
      });
  }
  function newBill() {
    openEditor("Add non-stock supplier bill", "Central warehouse only. Stock purchase invoices are posted automatically from Purchases: do not duplicate them here. This form records additional NON-stock expenses owed to a supplier.", "/payables", row => ({
      date: dated(row), supplier: supplierFields(row), reference: field(row, "reference", "Supplier reference"),
      due: field(row, "due", "Due date", "date", "", null, false), amount: field(row, "amount", "Amount", "money"),
      account: field(row, "account", "Non-stock expense account", "text", "", accountOptions(true)),
      job: field(row, "job", "Job (optional)", "text", "", null, false),
    }), c => {
      const job = c.job.value.trim();
      return {date: postingDate(c.date.value), supplier_id: id(c.supplier.value, "Supplier"), reference: c.reference.value.trim(),
        ...(c.due.value ? {due_date: date(c.due.value)} : {}), amount: money(c.amount.value, true), expense_account: c.account.value,
        ...(job ? {job} : {})};
    }, {centralOnly: true});
  }
  function newJournal() {
    openEditor("Post manual journal", "Control accounts are excluded. Every location must balance separately; a debit in one shop cannot balance a credit in another.", "/journals", (row, fields) => {
      const controls = {
        date: dated(row),
        memo: field(row, "memo", "Memo / reason"),
        job: field(row, "job", "Job (optional)", "text", "", null, false),
      };
      const lines = node("div", null, "accounting-lines mt-3"), totals = node("p", "", "fw-semibold mb-0");
      totals.setAttribute("role", "status"); totals.setAttribute("aria-live", "polite");
      const update = () => {
        try {
          const byLocation = new Map(); let debit = 0n, credit = 0n;
          [...lines.children].forEach(line => {
            const d = cents(value(line, "debit") || "0"), c = cents(value(line, "credit") || "0");
            debit += d; credit += c;
            const loc = value(line, "location"); byLocation.set(loc, (byLocation.get(loc) || 0n) + d - c);
          });
          totals.textContent = `Debit ${displayMoney(fromCents(debit))} · Credit ${displayMoney(fromCents(credit))} · Difference ${displayMoney(fromCents(debit - credit))}. ` +
            [...byLocation].map(([loc, amount]) => `${locationName(loc)} difference: ${displayMoney(fromCents(amount))}`).join("; ");
        } catch (_) { totals.textContent = "Enter valid two-decimal amounts to calculate journal totals."; }
      };
      const add = () => {
        const {row: line} = removableLine(lines, "Journal line");
        field(line, "location", "Location", "text", el("location").value, locationOptions());
        field(line, "account", "Account (non-control)", "text", "", accountOptions());
        field(line, "debit", "Debit", "money", "0.00", null, false); field(line, "credit", "Credit", "money", "0.00", null, false);
        field(line, "job", "Job (optional)", "text", "", null, false); update();
      };
      const lineActions = node("div", null, "d-flex flex-wrap gap-2 mb-3");
      lineActions.append(button("Add journal line", add));
      fields.append(lines, lineActions, totals); lines.addEventListener("input", update); add(); add();
      controls.lines = lines; return controls;
    }, c => {
      const sums = new Map();
      const lines = [...c.lines.children].map(line => {
        const location = id(value(line, "location"), "Location"), debit = money(value(line, "debit") || "0"), credit = money(value(line, "credit") || "0");
        if ((debit !== "0.00") === (credit !== "0.00")) throw new Error("Every journal line needs either a debit or a credit, not both.");
        sums.set(location, (sums.get(location) || 0n) + cents(debit) - cents(credit));
        const lineJob = line.querySelector('[name="job"]')?.value?.trim() || "";
        return {location_id: location, account_code: value(line, "account"), debit, credit, ...(lineJob ? {job: lineJob} : {})};
      });
      if (lines.length < 2 || [...sums.values()].some(sum => sum !== 0n)) throw new Error("The journal must contain at least two lines and balance separately at every location.");
      const headerJob = c.job?.value?.trim() || "";
      return {date: postingDate(c.date.value), memo: c.memo.value.trim(), ...(headerJob ? {job: headerJob} : {}), lines};
    });
  }
  function correctActivationBalance() {
    openEditor("Correct activation balance", "Post an auditable correction without changing the activation date or original opening journal. Stock, receivables, supplier AP, fixed assets and purchase accruals must be corrected in their dedicated workflows.",
      "/activation-corrections", (row, fields) => {
        const controls = {date: dated(row), account: field(row, "account", "Opening account", "text", "", accountOptions(false, true)),
          debit: field(row, "debit", "Debit", "money", "", null, false), credit: field(row, "credit", "Credit", "money", "", null, false),
          reason: field(row, "reason", "Correction reason")};
        check(fields, "I reviewed this correction and understand that it adds a new journal instead of rewriting activation history.");
        return controls;
      }, (c, op) => {
        const debit = money(c.debit.value || "0"), credit = money(c.credit.value || "0");
        if ((debit !== "0.00") === (credit !== "0.00")) throw new Error("Enter exactly one nonzero debit or credit.");
        return {kind: "balance", date: postingDate(c.date.value), location_id: op.location,
          account_code: c.account.value, debit, credit, reason: c.reason.value.trim()};
      });
  }
  function addActivationPayable() {
    openEditor("Add missed activation supplier balance", "Central warehouse only. This records a supplier balance omitted from activation against opening equity. Do not use it for a stock invoice already recorded in Purchases.",
      "/activation-corrections", (row, fields) => {
        const controls = {date: dated(row), supplier: supplierFields(row), reference: field(row, "reference", "Supplier reference"),
          amount: field(row, "amount", "Amount owed", "money"), due: field(row, "due", "Due date", "date", "", null, false),
          reason: field(row, "reason", "Correction reason")};
        check(fields, "I verified that this supplier balance was omitted from activation and is not already recorded elsewhere.");
        return controls;
      }, c => ({kind: "payable", date: postingDate(c.date.value), supplier_id: id(c.supplier.value, "Supplier"),
        reference: c.reference.value.trim(), amount: money(c.amount.value, true),
        ...(c.due.value ? {due_date: date(c.due.value)} : {}), reason: c.reason.value.trim()}), {centralOnly: true});
  }
  function resetAccounting() {
    openEditor("Erase all accounting data", "This is irreversible. Operational POS records remain, but every accounting-owned record and activation setting will be deleted. A system audit record and cryptographic ledger fingerprint will remain.",
      "/reset", (row, fields) => {
        const controls = {username: field(row, "username", "Your exact username"),
          password: field(row, "password", "Your current POS password", "password"),
          confirmation: field(row, "confirmation", "Type DELETE ALL ACCOUNTING"),
          reason: field(row, "reason", "Reason for permanent reset")};
        controls.password.autocomplete = "current-password"; controls.password.maxLength = 1024;
        check(fields, "I understand that accounting history will be permanently erased and cannot be restored from the retained audit fingerprint.");
        check(fields, "I verified that required financial exports or backups have already been created.");
        return controls;
      }, c => {
        if (c.confirmation.value !== "DELETE ALL ACCOUNTING") throw new Error("Type DELETE ALL ACCOUNTING exactly.");
        return {username: c.username.value.trim(), password: c.password.value,
          confirmation: c.confirmation.value, reason: c.reason.value.trim()};
      }, {locationRequired: false});
  }
  function reverseJournal(item) {
    openEditor("Reverse journal", `Journal #${item.id}: ${item.memo || item.source_type}. This creates an equal and opposite journal; it does not delete the original. Only manual and expense journals are reversible here.`,
      `/journals/${id(item.id)}/reverse`, (row, fields) => {
        const controls = {date: dated(row)};
        fields.append(node("p", "Reason: correct or cancel this manual/expense posting. Check its cash, expense and location impact before proceeding.", "mt-3"));
        check(fields, "I reviewed the reason and impact and confirm an equal and opposite posting."); return controls;
      }, c => ({date: postingDate(c.date.value)}));
  }
  function adjustInventory() {
    openEditor("Correct shop inventory count", "Shop stock only. The correction updates stock and its accounting journal together. Negative quantities remove remaining FIFO stock; positive quantities require the reviewed incoming unit cost. Catalog costs are not edited here.", "/inventory/adjust", (row, fields) => {
      const c = {date: dated(row), product: field(row, "product", "Product ID", "number"), quantity: field(row, "quantity", "Quantity change (+add / −remove)", "number"),
        cost: field(row, "cost", "Unit cost (additions only)", "money"), reason: field(row, "reason", "Count correction reason")};
      c.quantity.removeAttribute("min");
      const update = () => { c.cost.required = Number(c.quantity.value) > 0; c.cost.disabled = Number(c.quantity.value) <= 0; };
      c.quantity.addEventListener("input", update); update();
      check(fields, "I reviewed the physical count and confirm the stock and journal correction."); return c;
    }, (c, op) => {
      const quantity = Number(c.quantity.value);
      if (!Number.isSafeInteger(quantity) || quantity === 0) throw new Error("Quantity change must be a non-zero signed whole number.");
      return {date: postingDate(c.date.value), location_id: op.location, product_id: id(c.product.value, "Product"), quantity,
        ...(quantity > 0 ? {unit_cost: money(c.cost.value)} : {}), reason: c.reason.value.trim()};
    }, {branchOnly: true});
  }
  function purchaseReturn(payable = null) {
    const choices = state.items.map(item => [item.id, `#${item.id} · ${item.supplier_name} · ${item.reference}`]);
    openEditor("Return purchase stock", "Return only remaining central warehouse batches matched to the selected purchase invoice. Sold or transferred stock cannot be returned here. The server verifies invoice/batch ownership and remaining quantity. Unpaid value reduces the supplier bill; any excess requires an explicit cash or bank refund.", "/purchase-returns", (row, fields) => {
      const c = {date: dated(row), payable: field(row, "payable", "Purchase payable ID", "number", payable?.id || ""),
        choice: field(row, "payable_choice", "Payables on this page", "text", payable?.id || "", choices, false), reason: field(row, "reason", "Return reason"),
        paid: field(row, "paid_to", "Refund account (if return exceeds unpaid balance)", "text", "CASH", cashOptions)};
      c.choice.addEventListener("change", () => { if (c.choice.value) c.payable.value = c.choice.value; });
      const searchRow = node("div", null, "row g-3 my-2");
      const search = field(searchRow, "batch_search", "Find warehouse batches by product", "search", "", null, false);
      const batchChoice = field(searchRow, "batch_choice", "Remaining warehouse batch", "text", "", [], false);
      const status = node("p", "Search for remaining batches; results are not pre-matched to an invoice. Check the batch against the original purchase.", "small text-muted");
      status.setAttribute("role", "status");
      const lines = node("div", null, "accounting-lines"); let sequence = 0, cursor = null, next = null;
      const add = (batch = "") => {
        const {row: line} = removableLine(lines, "Return batch");
        field(line, "warehouse_id", "Warehouse batch ID", "number", batch);
        field(line, "quantity", "Quantity to return", "number", "1");
      };
      const lookup = async (more = false) => {
        const t = token(), seq = ++sequence, term = search.value.trim();
        if (!more) cursor = null;
        find.disabled = true; moreButton.disabled = true; status.textContent = "Loading warehouse batches…";
        try {
          const data = await request(`/api/warehouse?${query({view: "register", per_page: 30, limit: 30, q: term, cursor})}`);
          if (!current(t) || seq !== sequence || !fields.isConnected || term !== search.value.trim()) return;
          if (!Array.isArray(data.items)) throw new Error("Warehouse register must return items.");
          options(batchChoice, data.items.slice(0, 30).filter(item => Number(item.quantity) > 0).map(item => [item.id,
            `#${item.id} · ${item.product_name} · batch ${item.batch_number || "—"} · remaining ${item.quantity}`]), "Choose a remaining batch");
          next = data.has_more ? data.next_cursor : null;
          status.textContent = "Up to 30 batches shown. Add a selected batch, search by product, or use Next batches. Only matched purchase stock is accepted.";
          status.setAttribute("role", "status");
        } catch (failure) {
          if (current(t) && seq === sequence) { status.textContent = failure.message; status.setAttribute("role", "alert"); }
        } finally { if (seq === sequence) { find.disabled = false; moreButton.disabled = !next; } }
      };
      const find = button("Find batches", () => lookup());
      const moreButton = button("Next batches", () => { cursor = next; lookup(true); }); moreButton.disabled = true;
      search.addEventListener("input", () => { sequence++; next = null; find.disabled = false; moreButton.disabled = true; options(batchChoice, [], "Search again"); });
      search.addEventListener("keydown", event => { if (event.key === "Enter") { event.preventDefault(); find.click(); } });
      const tools = node("div", null, "d-flex flex-wrap gap-2 mt-2 mb-3"); tools.append(find, moreButton,
        button("Add selected batch", () => { if (batchChoice.value) add(batchChoice.value); else { status.textContent = "Choose a batch first."; status.setAttribute("role", "alert"); } }),
        button("Add batch ID manually", () => add()));
      fields.append(searchRow, status, tools, lines);
      check(fields, "I verified every batch belongs to this purchase invoice and remains in central warehouse stock.");
      add(); c.lines = lines; return c;
    }, c => {
      const seen = new Set();
      const items = [...c.lines.children].map(line => {
        const batch = id(value(line, "warehouse_id"), "Warehouse batch");
        if (seen.has(batch)) throw new Error("Combine duplicate batch IDs into one return row."); seen.add(batch);
        return {warehouse_inventory_id: batch, quantity: id(value(line, "quantity"), "Return quantity")};
      });
      if (!items.length) throw new Error("Add at least one matched warehouse batch.");
      return {date: postingDate(c.date.value), payable_id: id(c.payable.value, "Payable"), items, reason: c.reason.value.trim(), paid_to: c.paid.value};
    }, {centralOnly: true});
  }
  function periodLock() {
    openEditor("Lock accounting period", "This applies to the entire ledger, not just the selected location. Posting on or before the chosen date will be blocked. This is irreversible in this workspace: no unlock is supported.", "/period-lock", (row, fields) => {
      const through = field(row, "through", "Lock through (inclusive)", "date", today());
      check(fields, "I reviewed and exported the statements and confirm this irreversible ledger-wide lock. There is no unlock."); return {through};
    }, c => {
      const through = date(c.through.value);
      if (state.status?.start_date && through < state.status.start_date) throw new Error("Lock date cannot precede the accounting start date.");
      if (state.status?.today && through > state.status.today) throw new Error(`Lock date cannot be after ${state.status.today}.`);
      if (state.status?.locked_through && through <= state.status.locked_through) throw new Error("Choose a date after the existing lock.");
      return {through};
    }, {locationRequired: false});
  }

  function navigationURL(path) {
    if (typeof buildIdentityNavigationURL === "function") return buildIdentityNavigationURL(path);
    if (typeof dashboardIdentityUrl === "function") return dashboardIdentityUrl(path);
    return null;
  }
  function exportLinks(parent, path, filters, t = token()) {
    [["pdf", "PDF / Print", "bi-printer", "btn btn-outline-secondary"], ["xlsx", "Excel (XLSX)", "bi-file-earmark-spreadsheet", "btn btn-outline-primary"]].forEach(([format, label, icon, variant]) => {
      const route = `${API}${path}?${query({...filters, format})}`;
      const link = node("a", null, variant);
      const glyph = node("i", null, `bi ${icon}`);
      glyph.setAttribute("aria-hidden", "true");
      link.append(glyph, node("span", label));
      link.dataset.accountingExport = "true";
      const href = navigationURL(route);
      if (!href) { link.setAttribute("aria-disabled", "true"); return; }
      link.href = href; // Same-tab navigation, always bound to the rendered identity.
      link.addEventListener("click", event => {
        const fresh = current(t) && online() && state.live && !state.pending;
        const bound = fresh ? navigationURL(route) : null;
        if (!bound) { event.preventDefault(); error("Refresh live accounting data before downloading."); return; }
        link.href = bound;
      });
      parent.append(link);
    });
  }
  const labels = {statements: "Statements", ledger: "Ledger", journals: "Journals", expenses: "Expenses", assets: "Assets",
    receivables: "Receivables", payables: "Payables", inventory: "Inventory", invoices: "Invoices"};
  const helps = {
    statements: "Review period statements, export PDF / Excel, or explicitly lock a reviewed period.",
    ledger: "Detailed account and general ledger showing Date, Description, Amounts, Location, and Job. Export to PDF or Excel.",
    journals: "Live ledger entries. Only manual and expense journals can be reversed here; source transactions stay in their original workflows.",
    expenses: "Paid operating expenses by location. Use Payables for supplier bills purchased on credit.",
    assets: "Fixed assets, carrying values and reviewed manual depreciation. No depreciation schedule runs automatically.",
    receivables: "Existing customer credit sales and Debts remain the source records. Payments here settle the same receivable; do not create a duplicate debt.",
    payables: "Shared central warehouse owns accounts payable. Stock invoices post automatically from Purchases; manual bills here are NON-stock only.",
    inventory: "Remaining FIFO valuation, not editable catalog cost. Shop count corrections update stock and journal together.",
    invoices: "Immutable invoice snapshots for sales, sales returns, purchases and purchase returns. Export the selected snapshot to PDF or Excel.",
  };
  function configureTab(presetAccount = null) {
    tabs.forEach(tab => { const active = tab.dataset.accountingTab === state.tab;
      tab.classList.toggle("active", active); tab.setAttribute("aria-selected", String(active)); tab.tabIndex = active ? 0 : -1; });
    el("panel").setAttribute("aria-labelledby", `accounting-tab-${state.tab}`);
    el("panel-title").textContent = labels[state.tab]; el("panel-help").textContent = helps[state.tab];
    const dates = DATE_TABS.has(state.tab);
    const datesRequired = state.tab === "statements";
    el("start-group").hidden = !dates; el("end-group").hidden = !dates;
    el("start").required = datesRequired; el("end").required = datesRequired;
    if (datesRequired) {
      const defaultStart = state.status?.start_date || `${today().slice(0, 7)}-01`;
      const defaultEnd = today();
      if (!el("start").value || (state.status?.start_date && el("start").value < state.status.start_date)) el("start").value = defaultStart;
      if (!el("end").value || el("end").value > defaultEnd || el("end").value < el("start").value) el("end").value = defaultEnd;
    }
    const ledgerAccounts = [["all", "All accounts (General ledger)"],
      ...(state.status?.accounts || []).map(a => [a.code, `${a.code} — ${a.name}`])];
    const kinds = state.tab === "statements" ? [["profit-loss", "Profit and loss"], ["balance-sheet", "Balance sheet"], ["trial-balance", "Trial balance"]] :
      state.tab === "ledger" ? ledgerAccounts :
      state.tab === "invoices" ? [["", "All document types"], ["sales", "Sales"], ["sales-return", "Sales returns"], ["purchase", "Purchases"], ["purchase-return", "Purchase returns"]] :
      state.tab === "assets" ? [["", "All statuses"], ["active", "Active only"], ["disposed", "Disposed only"]] :
      state.tab === "payables" ? [["", "All bills"], ["true", "Unpaid balance only"]] : [];
    const kindLabels = {statements: "Report type", ledger: "Account", invoices: "Document type", assets: "Asset status", payables: "Payment status"};
    if (el("kind-label")) el("kind-label").textContent = kindLabels[state.tab] || "Filter";
    el("kind-group").hidden = !kinds.length; options(el("kind"), kinds);
    if (state.tab === "ledger" && presetAccount) el("kind").value = presetAccount;
    const isLedger = state.tab === "ledger";
    if (el("job-group")) el("job-group").hidden = !isLedger;
    if (el("job") && !isLedger) el("job").value = "";
    const searchable = Boolean(SEARCH_PLACEHOLDERS[state.tab]);
    if (el("search-group")) el("search-group").hidden = !searchable;
    if (el("search")) {
      el("search").value = "";
      el("search").placeholder = SEARCH_PLACEHOLDERS[state.tab] || "Search prefix or #ID";
    }
    if (el("filter-wrap")) el("filter-wrap").hidden = !dates && !kinds.length && !searchable && !isLedger;
    const toolbar = el("toolbar"); toolbar.replaceChildren();
    const actions = {
      statements: [["Lock period…", periodLock, "btn btn-outline-danger", "bi-lock"]],
      ledger: [],
      journals: [["New manual journal", newJournal, "btn btn-primary", "bi-plus-lg"]],
      expenses: [["Record expense", newExpense, "btn btn-primary", "bi-plus-lg"]],
      assets: [["Register asset", newAsset, "btn btn-primary", "bi-plus-lg"]],
      receivables: [],
      payables: [
        ["Add non-stock bill", newBill, "btn btn-primary", "bi-plus-lg"],
        ["Return purchase stock", () => purchaseReturn(), "btn btn-outline-secondary", "bi-arrow-return-left"],
      ],
      inventory: [["Correct shop count", adjustInventory, "btn btn-primary", "bi-sliders"]],
      invoices: [],
    };
    actions[state.tab].forEach(([label, action, variant, icon]) => toolbar.append(button(label, action, variant, icon)));
    updateScope(); syncControls();
  }
  function openAccountLedger(accountCode) {
    if (!acknowledgeDraft() || state.pending || !usable()) return;
    state.tab = "ledger";
    resetPaging();
    configureTab(accountCode || "all");
    loadList();
  }
  function updateScope() {
    const loc = selectedLocation();
    el("scope-note").textContent = loc ? `${loc.name} · ${central(loc) ? "Central warehouse — shared supplier liabilities" : "Shop — sales, cash and receivables"}. Monetary values: ${state.status?.currency || ""}.` :
      "All locations — consolidated statements and read-only reports. Select one location before any write.";
  }
  function filters() {
    const result = {location_id: el("location").value};
    if (DATE_TABS.has(state.tab)) {
      const startVal = el("start").value.trim(), endVal = el("end").value.trim();
      if (state.tab === "statements" || startVal) result.start = date(startVal, "From date");
      if (state.tab === "statements" || endVal) result.end = date(endVal, "Through date");
      if (result.start && result.end && result.start > result.end) throw new Error("From date cannot be after Through date.");
    }
    if (state.tab === "statements" || state.tab === "invoices") {
      if (el("kind").value) result.kind = el("kind").value;
    } else if (state.tab === "ledger") {
      if (el("kind").value && el("kind").value !== "all") result.account_code = el("kind").value;
      const jobVal = el("job")?.value?.trim();
      if (jobVal) result.job = jobVal;
    } else if (state.tab === "assets" && el("kind").value) {
      result.status = el("kind").value;
    } else if (state.tab === "payables" && el("kind").value) {
      result.only_open = el("kind").value;
    }
    const q = el("search")?.value?.trim();
    if (q && SEARCH_PLACEHOLDERS[state.tab]) result.q = q;
    if (PAGED_TABS.has(state.tab)) {
      result.per_page = PAGE_SIZE;
      if (state.paging.cursor) result.cursor = state.paging.cursor;
    }
    return result;
  }
  function rowActions(item, actions) {
    const group = node("div", null, "d-flex flex-nowrap gap-1"); const t = token(), seq = state.list;
    actions.forEach(([label, action, variant = "btn btn-outline-primary btn-sm", icon = null]) => {
      const control = button(label, () => {
        if (current(t) && seq === state.list && state.live && online()) action(item);
        else error("This entry is no longer current. Refresh before acting.");
      }, variant, icon); control.dataset.accountingAction = "true"; group.append(control);
    });
    return group;
  }
  function journalLines(item) {
    const detail = node("details", null, "accounting-lines-details");
    const count = Number.isInteger(item.line_count) ? item.line_count : (item.lines?.length || 0);
    detail.append(node("summary", `${count} ${count === 1 ? "line" : "lines"}`));
    const bodyHost = node("div");
    detail.append(bodyHost);
    const cols = [["Location", line => locationName(line.location_id)], ["Account", line => line.account_code],
      ["Job", line => line.job || "—"], ["Description / Ref", line => line.reference || "—"],
      ["Debit", line => displayMoney(line.debit), true], ["Credit", line => displayMoney(line.credit), true]];
    const t = token(), seq = state.list, locId = el("location").value;
    const linePaging = emptyPaging();
    let loaded = false, inFlight = false;
    async function loadLinesPage() {
      if (inFlight || !current(t) || seq !== state.list) return;
      inFlight = true;
      bodyHost.replaceChildren(node("div", "Loading journal lines…", "small text-muted py-1"));
      try {
        const qs = query({location_id: locId, per_page: PAGE_SIZE, cursor: linePaging.cursor});
        const data = await request(`${API}/journals/${id(item.id)}/lines?${qs}`);
        if (!current(t) || seq !== state.list) return;
        const rows = Array.isArray(data.items) ? data.items : [];
        linePaging.hasMore = Boolean(data.has_more);
        linePaging.nextCursor = data.next_cursor || null;
        loaded = true;
        bodyHost.replaceChildren(table(`Journal #${item.id} lines`, cols, rows, {compact: true}));
        if (linePaging.hasMore || linePaging.page > 1) {
          const nav = node("div", null, "accounting-inline-pager border rounded-bottom");
          const controls = node("div", null, "d-flex flex-wrap gap-1");
          const prev = button("Previous", () => {
            if (!linePaging.stack.length) return;
            linePaging.cursor = linePaging.stack.pop();
            linePaging.page = Math.max(1, linePaging.page - 1);
            loadLinesPage();
          }, "btn btn-outline-secondary btn-sm", "bi-chevron-left");
          prev.disabled = linePaging.page <= 1;
          const next = button("Next", () => {
            if (!linePaging.hasMore || !linePaging.nextCursor) return;
            linePaging.stack.push(linePaging.cursor);
            linePaging.cursor = linePaging.nextCursor;
            linePaging.page += 1;
            loadLinesPage();
          }, "btn btn-outline-secondary btn-sm", "bi-chevron-right");
          next.disabled = !linePaging.hasMore || !linePaging.nextCursor;
          controls.append(prev, next);
          nav.append(node("span", `Page ${linePaging.page} · ${rows.length} lines (max ${PAGE_SIZE}/page)`, "text-muted"), controls);
          bodyHost.append(nav);
        }
      } catch (failure) {
        if (current(t) && seq === state.list) {
          bodyHost.replaceChildren(node("div", failure.message, "small text-danger py-1"));
        }
      } finally { inFlight = false; }
    }
    detail.addEventListener("toggle", () => {
      if (!detail.open || loaded || inFlight) return;
      if (Array.isArray(item.lines)) {
        loaded = true;
        bodyHost.replaceChildren(table(`Journal #${item.id} lines`, cols, item.lines, {compact: true}));
        return;
      }
      loadLinesPage();
    });
    return detail;
  }
  function sourceBadge(type) {
    const tone = type === "manual" ? "info" : type === "expense" ? "warning" : "neutral";
    return badge(String(type || "—").replace(/_/g, " "), tone);
  }
  function renderList(data) {
    const definitions = {
      journals: [["Date", x => x.date], ["Journal", x => `#${x.id}`], ["Memo", x => x.memo],
        ["Source", x => {
          if (!x.reversed_by) return sourceBadge(x.source_type);
          const wrap = node("div", null, "d-flex flex-wrap gap-1 align-items-center");
          wrap.append(sourceBadge(x.source_type), badge(`Reversed (#${x.reversed_by})`, "warning"));
          return wrap;
        }], ["Lines", journalLines],
        ["Actions", x => rowActions(x, [
          ["Double Entry", item => openDoubleEntry("journal", item.id), "btn btn-outline-secondary btn-sm", "bi-journal-check"],
          ...(["manual", "expense"].includes(x.source_type) && !x.reversed_by
            ? [["Reverse…", reverseJournal, "btn btn-outline-danger btn-sm", "bi-arrow-counterclockwise"]]
            : []),
        ])]],
      expenses: [["Date", x => x.date], ["Payee", x => x.payee], ["Description", x => x.description], ["Account", x => x.account_code],
        ["Location", x => x.location_name || (x.location_id != null ? locationName(x.location_id) : "—")],
        ["Job", x => x.job || "—"],
        ["Paid from", x => {
          if (!x.reversed_by) return badge(x.paid_from || "—", "neutral");
          const wrap = node("div", null, "d-flex flex-wrap gap-1 align-items-center");
          wrap.append(badge(x.paid_from || "—", "neutral"), badge(`Reversed (#${x.reversed_by})`, "warning"));
          return wrap;
        }], ["Amount", x => displayMoney(x.amount), true],
        ["Actions", x => rowActions(x, [
          ["Double Entry", item => openDoubleEntry("expense", item.id), "btn btn-outline-secondary btn-sm", "bi-journal-check"],
        ])]],
      assets: [["Asset", x => x.name], ["Category", x => x.category], ["Acquired", x => x.acquired_on], ["Cost", x => displayMoney(x.cost), true],
        ["Salvage", x => displayMoney(x.salvage_value), true], ["Life (months)", x => x.life_months, true], ["Depreciation", x => displayMoney(x.accumulated_depreciation), true],
        ["Carrying value", x => displayMoney(x.carrying_value), true], ["Status", x => badge(x.status || "—", x.status === "disposed" ? "neutral" : "success")],
        ["Actions", x => rowActions(x, [
          ["Double Entry", item => openDoubleEntry("asset", item.id), "btn btn-outline-secondary btn-sm", "bi-journal-check"],
          ...(x.status === "disposed" ? [] : [
            ...(cents(x.carrying_value) > cents(x.salvage_value) ? [["Depreciate…", item => assetAction(item, false), "btn btn-outline-secondary btn-sm", "bi-graph-down-arrow"]] : []),
            ["Dispose…", item => assetAction(item, true), "btn btn-outline-danger btn-sm", "bi-trash3"],
          ]),
        ])]],
      receivables: [["Customer", x => x.customer_name], ["Sale", x => x.sale_id], ["Branch", x => x.branch_id], ["Due", x => x.due_date],
        ["Original amount", x => displayMoney(x.amount), true], ["Balance", x => displayMoney(x.balance), true],
        ["Actions", x => rowActions(x, [
          ["Double Entry", item => openDoubleEntry("receivable", item.id), "btn btn-outline-secondary btn-sm", "bi-journal-check"],
          ...(Number(x.balance) > 0 ? [["Receive payment", item => payment("receivables", item), "btn btn-outline-primary btn-sm", "bi-cash-stack"]] : []),
        ])]],
      payables: [["Supplier", x => `${x.supplier_name} (#${x.supplier_id})`], ["Reference", x => x.reference], ["Invoice date", x => x.invoice_date], ["Due", x => x.due_date],
        ["Total", x => displayMoney(x.total), true], ["Balance", x => displayMoney(x.balance), true],
        ["Actions", x => rowActions(x, [
          ["Double Entry", item => openDoubleEntry("payable", item.id), "btn btn-outline-secondary btn-sm", "bi-journal-check"],
          ...(Number(x.balance) > 0 ? [["Pay supplier", item => payment("payables", item), "btn btn-outline-primary btn-sm", "bi-credit-card"]] : []),
          ["Return stock…", purchaseReturn, "btn btn-outline-secondary btn-sm", "bi-arrow-return-left"],
        ])]],
      inventory: [["Product", x => `${x.product_name} (#${x.product_id})`], ["Location", x => x.location_name], ["Quantity", x => x.quantity, true], ["FIFO value", x => displayMoney(x.value), true]],
      invoices: [["Number", x => x.number], ["Kind", x => badge(String(x.kind || "—").replace(/-/g, " "), "info")], ["Date", x => x.date], ["Total", x => displayMoney(x.total), true],
        ["Actions", x => rowActions(x, [
          ["Double Entry", item => openDoubleEntry("invoice", item.id), "btn btn-outline-secondary btn-sm", "bi-journal-check"],
          ["View snapshot", invoiceDetails, "btn btn-outline-primary btn-sm", "bi-eye"],
        ])]],
    };
    if (state.tab === "inventory") {
      const kpiGrid = node("div", null, "accounting-kpi-grid");
      const kpiCard = node("div", null, "accounting-kpi-card");
      kpiCard.append(
        node("div", "Total remaining FIFO value", "accounting-kpi-label"),
        node("div", `${displayMoney(data.total_value)} ${state.status.currency}`, "accounting-kpi-value")
      );
      kpiGrid.append(kpiCard);
      if (data.total_quantity != null) {
        const qtyCard = node("div", null, "accounting-kpi-card");
        qtyCard.append(
          node("div", "Total remaining units", "accounting-kpi-label"),
          node("div", Number(data.total_quantity).toLocaleString(), "accounting-kpi-value")
        );
        kpiGrid.append(qtyCard);
      }
      el("results").append(kpiGrid);
    }
    const caption = `${labels[state.tab]} · ${selectedLocation()?.name || "All locations"} · ${state.status.currency}`;
    el("results").append(table(caption, definitions[state.tab], data.items));
  }
  function renderLedger(data, params) {
    const currency = data.currency || state.status?.currency || "";
    const single = Boolean(data.account_code);
    const kpiGrid = node("div", null, "accounting-kpi-grid");
    const kpis = [];
    if (single && data.opening_balance != null) {
      kpis.push(["Opening balance", `${displayMoney(data.opening_balance)} ${currency}`.trim()]);
    }
    kpis.push(
      ["Total debit", `${displayMoney(data.total_debit ?? "0.00")} ${currency}`.trim()],
      ["Total credit", `${displayMoney(data.total_credit ?? "0.00")} ${currency}`.trim()],
      [single ? "Closing balance" : "Net amount", `${displayMoney(data.closing_balance ?? "0.00")} ${currency}`.trim()],
      ["Entries", Number(data.row_count ?? (data.items || []).length).toLocaleString()],
    );
    kpis.forEach(([label, val]) => {
      const card = node("div", null, "accounting-kpi-card");
      card.append(node("div", label, "accounting-kpi-label"), node("div", val, "accounting-kpi-value"));
      kpiGrid.append(card);
    });
    el("results").append(kpiGrid);

    const columns = [
      ["Date", x => x.date],
      ["Journal", x => `#${x.journal_id}`],
      ["Account", x => `${x.account_code} — ${x.account_name}`],
      ["Description", x => x.description || "—"],
      ["Location", x => x.location_name || locationName(x.location_id)],
      ["Job", x => x.job || "—"],
      ["Debit", x => (x.debit && x.debit !== "0.00") ? displayMoney(x.debit) : "", true],
      ["Credit", x => (x.credit && x.credit !== "0.00") ? displayMoney(x.credit) : "", true],
      ["Amount", x => displayMoney(x.amount), true],
      ...(single ? [["Balance", x => x.running_balance != null ? displayMoney(x.running_balance) : "—", true]] : []),
      ["Actions", x => rowActions(x, [
        ["Double Entry", item => openDoubleEntry("journal", item.journal_id), "btn btn-outline-secondary btn-sm", "bi-journal-check"],
      ])],
    ];
    const title = single
      ? `Account Ledger · ${data.account_code} (${data.account_name}) · ${data.location_name || "All locations"} · ${currency}`
      : `General Ledger · All accounts · ${data.location_name || "All locations"} · ${currency}`;
    el("results").append(table(title, columns, data.items || []));
    const exportParams = {...params};
    delete exportParams.cursor;
    delete exportParams.per_page;
    exportLinks(el("toolbar"), "/ledger/export", exportParams);
  }
  function renderStatements(data, params) {
    const scope = selectedLocation()?.name || "All locations";
    const totalEntries = Object.entries(data.totals || {});
    if (totalEntries.length) {
      const kpiGrid = node("div", null, "accounting-kpi-grid");
      totalEntries.forEach(([name, amount]) => {
        const kpiCard = node("div", null, "accounting-kpi-card");
        kpiCard.append(
          node("div", name.replace(/_/g, " "), "accounting-kpi-label"),
          node("div", `${displayMoney(amount)} ${data.currency || state.status?.currency || ""}`.trim(), "accounting-kpi-value")
        );
        kpiGrid.append(kpiCard);
      });
      el("results").append(kpiGrid);
    }
    const ledgerLinkCol = typeof openAccountLedger === "function"
      ? [["Ledger", row => (row.code && row.code !== "RETAINED_EARNINGS")
          ? button("View ledger", () => openAccountLedger(row.code), "btn btn-outline-primary btn-sm", "bi-book")
          : "—"]]
      : [];
    const statementColumns = data.kind === "trial-balance"
      ? [["Section", row => row.section], ["Account", row => row.code], ["Description", row => row.label],
         ["Debit", row => displayMoney(row.debit), true], ["Credit", row => displayMoney(row.credit), true], ...ledgerLinkCol]
      : [["Section", row => row.section], ["Account", row => row.code], ["Description", row => row.label],
         ["Amount", row => displayMoney(row.amount), true], ...ledgerLinkCol];
    el("results").append(table(`${data.title} · ${scope} · ${data.start || params.start} through ${data.end || params.end} · ${data.currency}`,
      statementColumns, data.rows || []));
    exportLinks(el("toolbar"), "/statements/export", params);
  }
  function paginate(data) {
    const nav = el("pagination"); nav.replaceChildren();
    if (!PAGED_TABS.has(state.tab)) { nav.hidden = true; return; }
    state.paging.hasMore = Boolean(data.has_more);
    state.paging.nextCursor = data.next_cursor || null;
    const perPage = Math.min(Number(data.per_page) || PAGE_SIZE, PAGE_SIZE);
    const controls = node("div", null, "d-flex flex-wrap gap-2 align-items-center");
    const first = button("First", () => {
      if (!acknowledgeDraft() || state.paging.page <= 1) return;
      resetPaging(); loadList();
    }, "btn btn-outline-secondary btn-sm", "bi-chevron-double-left");
    first.disabled = state.paging.page <= 1;
    const previous = button("Previous", () => {
      if (!acknowledgeDraft() || !state.paging.stack.length) return;
      state.paging.cursor = state.paging.stack.pop();
      state.paging.page = Math.max(1, state.paging.page - 1);
      loadList();
    }, "btn btn-outline-secondary btn-sm", "bi-chevron-left");
    previous.disabled = state.paging.page <= 1;
    const next = button("Next", () => {
      if (!acknowledgeDraft() || !state.paging.hasMore || !state.paging.nextCursor) return;
      state.paging.stack.push(state.paging.cursor);
      state.paging.cursor = state.paging.nextCursor;
      state.paging.page += 1;
      loadList();
    }, "btn btn-outline-secondary btn-sm", "bi-chevron-right");
    next.disabled = !state.paging.hasMore || !state.paging.nextCursor;
    controls.append(first, previous, next);
    const tail = state.paging.hasMore ? "More records available" : "End of records";
    const summary = node("span", `Page ${state.paging.page} · ${state.items.length} ${state.items.length === 1 ? "row" : "rows"} shown (max ${perPage}/page) · ${tail}`, "small text-muted");
    nav.append(summary, controls); nav.hidden = false;
  }
  async function loadList() {
    clearResults(); message(el("error"), "");
    if (!state.live || !online() || !usable()) { error("Reconnect and refresh to load live accounting records."); return; }
    if (!selectedLocation() && !["statements", "ledger", "inventory", "invoices", "journals", "expenses", "assets", "receivables", "payables"].includes(state.tab)) {
      el("results").append(node("p", "Choose a specific location to view this operational register.", "alert alert-info")); return;
    }
    let params;
    try { params = filters(); } catch (failure) { error(failure.message); return; }
    const t = token(), seq = ++state.list, tab = state.tab;
    const controller = new AbortController();
    state.listAbort = controller;
    el("results").append(skeleton(5)); el("results").setAttribute("aria-busy", "true");
    try {
      const data = await request(`${API}/${tab}?${query(params)}`, null, {signal: controller.signal});
      if (!current(t) || seq !== state.list || tab !== state.tab) return;
      el("results").replaceChildren();
      if (tab === "statements") renderStatements(data, params);
      else if (tab === "ledger") {
        if (!Array.isArray(data.items)) throw new Error("The accounting ledger response must contain items.");
        state.items = data.items.slice(0, PAGE_SIZE);
        renderLedger({...data, items: state.items}, params);
        paginate(data);
      } else {
        if (!Array.isArray(data.items)) throw new Error("The accounting list response must contain items.");
        state.items = data.items.slice(0, PAGE_SIZE);
        renderList({...data, items: state.items});
        paginate(data);
      }
      const scroller = el("results").querySelector(".table-responsive");
      if (scroller) scroller.scrollTop = 0;
    } catch (failure) {
      if (failure?.aborted || !current(t) || seq !== state.list) return;
      el("results").replaceChildren(); error(failure.message);
    } finally {
      if (state.listAbort === controller) state.listAbort = null;
      if (seq === state.list) { el("results").removeAttribute("aria-busy"); syncControls(); }
    }
  }
  function snapshotNode(value, depth = 0) {
    if (value == null || typeof value !== "object") return node("span", value == null ? "—" : value);
    if (depth > 7) return node("pre", JSON.stringify(value, null, 2), "text-wrap text-break");
    if (Array.isArray(value)) {
      if (value.length && value.every(item => item && typeof item === "object" && !Array.isArray(item))) {
        const keys = [...new Set(value.flatMap(item => Object.keys(item)))];
        return table("Snapshot entries", keys.map(key => [key.replace(/_/g, " "), item => snapshotNode(item[key], depth + 1)]), value, {compact: true});
      }
      const list = node("ul"); value.forEach(item => { const entry = node("li"); entry.append(snapshotNode(item, depth + 1)); list.append(entry); }); return list;
    }
    const list = node("dl", null, "row");
    Object.entries(value).forEach(([key, item]) => {
      const detail = node("dd", null, "col-12 col-md-8 text-break"); detail.append(snapshotNode(item, depth + 1));
      list.append(node("dt", key.replace(/_/g, " "), "col-12 col-md-4"), detail);
    }); return list;
  }
  async function invoiceDetails(item) {
    const t = token(), seq = ++state.detail, list = state.list;
    const host = el("document"); host.hidden = false; host.replaceChildren(node("p", "Loading invoice snapshot…", "p-3"));
    try {
      const data = await request(`${API}/invoices/${id(item.id)}`);
      if (!current(t) || seq !== state.detail || list !== state.list) return;
      const body = node("div", null, "card-body"); const title = node("h3", `Invoice ${item.number}`, "h5"); title.tabIndex = -1;
      const tools = node("div", null, "d-flex flex-wrap gap-2 mb-3");
      const deBtn = button("Double Entry", () => openDoubleEntry("invoice", item.id), "btn btn-outline-primary", "bi-journal-check");
      deBtn.dataset.accountingAction = "true";
      tools.append(deBtn);
      exportLinks(tools, `/invoices/${id(item.id)}/export`, {}, t);
      tools.append(button("Close snapshot", () => { ++state.detail; host.replaceChildren(); host.hidden = true; }, "btn btn-outline-secondary", "bi-x-lg"));
      body.append(title, tools, snapshotNode(data.snapshot ?? data)); host.replaceChildren(body);
      if (typeof host.scrollIntoView === "function") {
        const reduced = globalThis.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
        host.scrollIntoView({behavior: reduced ? "auto" : "smooth", block: "nearest"});
      }
      title.focus();
    } catch (failure) { if (current(t) && seq === state.detail && list === state.list) { host.replaceChildren(); host.hidden = true; error(failure.message); } }
  }

  function renderDoubleEntry(data, voucherType, voucherId, linePaging = null) {
    const voucher = data?.voucher || {};
    const entries = Array.isArray(data?.entries) ? data.entries : [];
    const currency = voucher.currency || state.status?.currency || "";
    const refBadge = el("double-entry-ref");
    if (refBadge) {
      refBadge.textContent = voucher.ref || "";
      refBadge.hidden = !voucher.ref;
    }
    const currBadge = el("double-entry-currency");
    if (currBadge) {
      currBadge.textContent = currency;
      currBadge.hidden = !currency;
    }

    const summary = el("double-entry-summary");
    if (summary) {
      summary.replaceChildren();
      const headLine = node("div", null, "d-flex flex-wrap align-items-baseline justify-content-between gap-2");
      headLine.append(node("div", voucher.title || "Double Entry", "fw-semibold"));
      if (voucher.date) headLine.append(node("div", `Date: ${voucher.date}`, "small text-muted"));
      summary.append(headLine);
      if (voucher.subtitle) summary.append(node("div", voucher.subtitle, "small text-muted mt-1"));

      const debitLedgers = new Map();
      const creditLedgers = new Map();
      entries.forEach(entry => {
        (entry.lines || []).forEach(line => {
          const label = `${line.account_name || line.account_code} (${line.account_code})`;
          if (line.side === "debit" || (line.debit && line.debit !== "0.00")) debitLedgers.set(line.account_code, label);
          if (line.side === "credit" || (line.credit && line.credit !== "0.00")) creditLedgers.set(line.account_code, label);
        });
      });
      if (debitLedgers.size || creditLedgers.size) {
        const flow = node("div", null, "accounting-de-flow");
        if (debitLedgers.size) {
          const drGroup = node("div", null, "d-flex flex-wrap align-items-center gap-1");
          drGroup.append(node("span", "Debit (DR):", "text-muted fw-semibold me-1"));
          debitLedgers.forEach(label => drGroup.append(node("span", label, "accounting-de-chip accounting-de-chip-dr")));
          flow.append(drGroup);
        }
        if (debitLedgers.size && creditLedgers.size) {
          const arrow = node("i", null, "bi bi-arrow-right text-muted mx-1");
          arrow.setAttribute("aria-hidden", "true");
          flow.append(arrow);
        }
        if (creditLedgers.size) {
          const crGroup = node("div", null, "d-flex flex-wrap align-items-center gap-1");
          crGroup.append(node("span", "Credit (CR):", "text-muted fw-semibold me-1"));
          creditLedgers.forEach(label => crGroup.append(node("span", label, "accounting-de-chip accounting-de-chip-cr")));
          flow.append(crGroup);
        }
        summary.append(flow);
      }
      summary.hidden = false;
    }

    const content = el("double-entry-content");
    if (content) {
      content.replaceChildren();
      if (!entries.length) {
        content.append(node("div", data?.note || "No double-entry ledger postings were found for this voucher.", "alert alert-info mb-0"));
      } else {
        entries.forEach(entry => {
          const card = node("div", null, "accounting-de-card");
          const cardHead = node("div", null, "accounting-de-card-head");
          const left = node("div", null, "d-flex flex-wrap align-items-center gap-2");
          left.append(
            node("strong", entry.ref || `Journal #${entry.journal_id}`),
            node("span", entry.date || "", "text-muted"),
            sourceBadge(entry.source_type),
          );
          if (entry.memo) left.append(node("span", entry.memo, "text-break"));
          const right = node("div", null, "d-flex flex-wrap align-items-center gap-2");
          if (entry.reversal_of) {
            right.append(button(`Reversal of #${entry.reversal_of}`, () => openDoubleEntry("journal", entry.reversal_of), "btn btn-outline-secondary btn-sm"));
          }
          if (entry.reversed_by) {
            right.append(button(`Reversed by #${entry.reversed_by}`, () => openDoubleEntry("journal", entry.reversed_by), "btn btn-outline-warning btn-sm"));
          }
          right.append(
            badge(`${entry.line_count ?? (entry.lines || []).length} ${(entry.line_count ?? (entry.lines || []).length) === 1 ? "line" : "lines"}`, "neutral"),
            badge(entry.balanced === false ? "Unbalanced" : "Balanced", entry.balanced === false ? "danger" : "success"),
          );
          cardHead.append(left, right);
          card.append(cardHead);

          const wrap = node("div", null, "accounting-de-table-wrap");
          const grid = node("table", null, "table table-hover align-middle accounting-de-table");
          const head = node("thead"), hrow = node("tr");
          [
            ["Ref", ""],
            ["Code", ""],
            ["Account Description", ""],
            ["Description", ""],
            ["Location", ""],
            ["Job", ""],
            [`Local DR${currency ? ` (${currency})` : ""}`, "text-end"],
            [`Local CR${currency ? ` (${currency})` : ""}`, "text-end"],
          ].forEach(([label, cls]) => {
            const th = node("th", label, cls);
            th.scope = "col";
            hrow.append(th);
          });
          head.append(hrow);

          const body = node("tbody");
          const fragment = document.createDocumentFragment();
          (entry.lines || []).forEach(line => {
            const tr = node("tr", null, line.matched ? "accounting-de-matched" : "");
            const isDebit = line.side === "debit" || (line.debit && line.debit !== "0.00");
            const isCredit = line.side === "credit" || (line.credit && line.credit !== "0.00");
            tr.append(node("td", line.ref || entry.ref || "", "text-nowrap"));

            const codeTd = node("td", null, "text-nowrap");
            codeTd.append(node("span", line.account_code || "—", "accounting-de-code"));
            tr.append(codeTd);

            const acctTd = node("td");
            const acctWrap = node("div", null, "d-flex flex-wrap align-items-center gap-1");
            acctWrap.append(node("span", line.account_name || line.account_code || "—", "fw-medium"));
            if (line.account_type) acctWrap.append(badge(line.account_type, "neutral"));
            acctTd.append(acctWrap);
            tr.append(acctTd);

            const descTd = node("td", null, "text-break");
            const descText = line.description || entry.memo || "—";
            descTd.append(node("div", descText));
            if (line.reference && !descText.includes(line.reference)) {
              descTd.append(node("div", `Ref: ${line.reference}`, "small text-muted"));
            }
            tr.append(descTd);

            tr.append(node("td", line.location_name || locationName(line.location_id), "text-break"));
            tr.append(node("td", line.job || entry.job || "—", "text-break"));
            tr.append(node("td", isDebit ? displayMoney(line.debit) : "", "accounting-de-dr"));
            tr.append(node("td", isCredit ? displayMoney(line.credit) : "", "accounting-de-cr"));
            fragment.append(tr);
          });
          body.append(fragment);

          const foot = node("tfoot"), frow = node("tr");
          const totalLabel = node("td", "Total", "text-end text-uppercase small text-muted");
          totalLabel.colSpan = 6;
          frow.append(
            totalLabel,
            node("td", displayMoney(entry.total_debit), "accounting-de-dr"),
            node("td", displayMoney(entry.total_credit), "accounting-de-cr"),
          );
          foot.append(frow);

          grid.append(head, body, foot);
          wrap.append(grid);
          card.append(wrap);

          const singleJournal = ["journal", "expense", "invoice"].includes(voucherType);
          if (entry.has_more_lines || (singleJournal && linePaging && linePaging.page > 1)) {
            const pager = node("div", null, "accounting-inline-pager");
            if (singleJournal && linePaging) {
              const controls = node("div", null, "d-flex flex-wrap gap-1");
              const prev = button("Previous", () => {
                if (!linePaging.stack.length) return;
                const nextState = {
                  ...linePaging,
                  stack: linePaging.stack.slice(0, -1),
                  cursor: linePaging.stack[linePaging.stack.length - 1],
                  page: Math.max(1, linePaging.page - 1),
                };
                openDoubleEntry(voucherType, voucherId, nextState);
              }, "btn btn-outline-secondary btn-sm", "bi-chevron-left");
              prev.disabled = linePaging.page <= 1;
              const next = button("Next", () => {
                if (!entry.has_more_lines || !entry.next_line_cursor) return;
                const nextState = {
                  ...linePaging,
                  stack: [...linePaging.stack, linePaging.cursor],
                  cursor: entry.next_line_cursor,
                  page: linePaging.page + 1,
                };
                openDoubleEntry(voucherType, voucherId, nextState);
              }, "btn btn-outline-secondary btn-sm", "bi-chevron-right");
              next.disabled = !entry.has_more_lines || !entry.next_line_cursor;
              controls.append(prev, next);
              pager.append(
                node("span", `Page ${linePaging.page} · showing ${(entry.lines || []).length} of ${entry.line_count} lines (totals include all lines)`, "text-muted"),
                controls,
              );
            } else {
              pager.append(
                node("span", `Showing first ${(entry.lines || []).length} of ${entry.line_count} lines (totals include all lines).`, "text-muted"),
                button(`Inspect full journal #${entry.journal_id}`, () => openDoubleEntry("journal", entry.journal_id), "btn btn-outline-primary btn-sm", "bi-journal-check"),
              );
            }
            card.append(pager);
          }
          content.append(card);
        });
        if (data?.has_more_entries) {
          content.append(node("div", "Showing the first 50 linked ledger vouchers. Use the Journals tab to inspect additional entries.", "small text-muted mt-2"));
        }
      }
    }

    const footerNote = el("double-entry-footer-note");
    if (footerNote) {
      if (!entries.length) {
        footerNote.textContent = "No ledger postings for this voucher.";
      } else {
        const countText = entries.length > 1 ? `${entries.length} posted vouchers · ` : "";
        const statusText = data?.balanced === false ? "Out of balance" : "Balanced (DR = CR)";
        footerNote.textContent = `${countText}${statusText} · Total DR ${displayMoney(data.total_debit)} · Total CR ${displayMoney(data.total_credit)}${currency ? ` ${currency}` : ""}`;
      }
    }
  }

  async function openDoubleEntry(voucherType, voucherId, linePaging = null) {
    if (!state.live || !online() || !usable()) {
      error("Reconnect and refresh live accounting data before inspecting double entry.");
      return;
    }
    let cleanId;
    try { cleanId = id(voucherId, "Voucher"); } catch (failure) { error(failure.message); return; }
    const paging = linePaging || emptyPaging();
    abortDoubleEntryRequest();
    const t = token(), seq = ++state.doubleEntry;
    const controller = new AbortController();
    state.doubleEntryAbort = controller;

    if (el("double-entry-error")) message(el("double-entry-error"), "");
    if (el("double-entry-summary")) { el("double-entry-summary").replaceChildren(); el("double-entry-summary").hidden = true; }
    if (el("double-entry-content")) el("double-entry-content").replaceChildren();
    if (el("double-entry-ref")) { el("double-entry-ref").textContent = ""; el("double-entry-ref").hidden = true; }
    if (el("double-entry-currency")) { el("double-entry-currency").textContent = ""; el("double-entry-currency").hidden = true; }
    if (el("double-entry-footer-note")) el("double-entry-footer-note").textContent = "Loading…";
    if (el("double-entry-loading")) el("double-entry-loading").hidden = false;

    const modalEl = el("double-entry-modal");
    if (modalEl && globalThis.bootstrap?.Modal) {
      try { globalThis.bootstrap.Modal.getOrCreateInstance(modalEl).show(); } catch (_) {}
    }

    try {
      const qs = query({
        voucher_type: voucherType,
        voucher_id: cleanId,
        per_page: PAGE_SIZE,
        ...(paging.cursor ? {cursor: paging.cursor} : {}),
      });
      const data = await request(`${API}/double-entry?${qs}`, null, {signal: controller.signal});
      if (!current(t) || seq !== state.doubleEntry) return;
      renderDoubleEntry(data, voucherType, cleanId, paging);
    } catch (failure) {
      if (failure?.aborted || !current(t) || seq !== state.doubleEntry) return;
      if (el("double-entry-error")) error(failure.message, el("double-entry-error"));
      else error(failure.message);
      if (el("double-entry-footer-note")) el("double-entry-footer-note").textContent = "";
    } finally {
      if (state.doubleEntryAbort === controller) state.doubleEntryAbort = null;
      if (seq === state.doubleEntry && el("double-entry-loading")) el("double-entry-loading").hidden = true;
    }
  }

  async function loadAccounting() {
    if (!allowed()) { root.hidden = true; return; }
    if (state.pending) return;
    const who = identity();
    if (who !== state.identity) {
      state.identity = who; state.epoch++; state.status = null; state.opening = null; state.editor = null; state.setup = null;
      state.paymentBlockers = []; state.resolvingPayments = false;
      el("setup-form").reset(); el("opening-lines").replaceChildren(); el("opening-payables").replaceChildren();
      renderPaymentBlockers({payments: []});
      el("editor").replaceChildren(); el("editor").hidden = true;
      message(el("setup-error"), ""); message(el("notice"), "");
    }
    if (state.editor?.uncertain || state.setup?.uncertain) {
      error("An earlier posting has an unconfirmed outcome. Retry it with its retained request key before refreshing."); return;
    }
    state.epoch++; const t = token(), seq = ++state.load;
    resetPaging();
    state.blockerPaging = emptyPaging();
    state.live = false; state.loading = true; clearResults();
    el("opening-summary").replaceChildren(); el("opening-warnings").replaceChildren(); el("opening-warnings").hidden = true;
    el("book-status").textContent = ""; message(el("error"), ""); el("loading").hidden = false;
    el("refresh-icon")?.classList.add("accounting-spin"); syncControls();
    try {
      const status = await request(`${API}/status`);
      if (!current(t) || seq !== state.load) return;
      if (!Array.isArray(status.locations) || !Array.isArray(status.accounts)) throw new Error("Accounting status must contain locations and accounts.");
      const first = !state.status; state.status = status;
      el("book-status").textContent = status.configured ? `${status.currency} · Active since ${status.start_date} · ${status.locked_through ? `Locked through ${status.locked_through}` : "No locked period"} · Reactivation is not required; use activation corrections for omissions.` : "Accounting is not activated.";
      el("setup").hidden = Boolean(status.configured); el("workspace").hidden = !status.configured;
      el("reset-panel").hidden = !status.accounting_reset_allowed;
      const oldLocation = el("location").value;
      options(el("location"), locationOptions(), "All locations (reports only)");
      if (locations().some(item => String(item.id) === oldLocation)) el("location").value = oldLocation;
      if (!status.configured) {
        const opening = await request(`${API}/opening`);
        if (!current(t) || seq !== state.load) return;
        state.opening = opening; renderOpening(opening);
        await loadPaymentBlockers(true);
        if (!current(t) || seq !== state.load) return;
        if (!state.setup) {
          el("setup-progress").textContent = "";
          state.setup = {form: el("setup-form"), fields: el("setup-fields"), error: el("setup-error"), progress: el("setup-progress"),
            submit: el("activate"), submitLabel: "Activate with reviewed balances", identity: who, key: null, uncertain: false};
        }
      } else {
        state.opening = null;
        state.paymentBlockers = []; renderPaymentBlockers({payments: []});
        if (state.setup && !state.setup.uncertain) {
          state.setup = null;
          el("setup-form").reset();
          el("opening-lines").replaceChildren();
          el("opening-payables").replaceChildren();
          message(el("setup-error"), "");
        }
        if (first || !el("start").value || (status.start_date && el("start").value < status.start_date)) {
          el("start").value = status.start_date || `${today().slice(0, 7)}-01`; el("end").value = today(); configureTab();
        } else if (!el("end").value || el("end").value > today() || el("end").value < el("start").value) {
          el("end").value = today();
        }
        updateScope();
      }
      state.live = true;
    } catch (failure) {
      if (current(t) && seq === state.load) { state.opening = null; updateEquity(); error(failure.message); }
    } finally {
      if (seq === state.load) { state.loading = false; el("loading").hidden = true; el("refresh-icon")?.classList.remove("accounting-spin"); syncControls(); }
    }
    if (current(t) && state.live && state.status.configured) await loadList();
  }
  window.loadAccounting = loadAccounting;

  el("setup-form").addEventListener("submit", event => {
    event.preventDefault(); const op = state.setup; if (!op) return;
    saveOperation(op, () => ({confirm: el("setup-confirm").checked, stock_costs_reviewed: el("costs-reviewed").checked,
      opening_balances: readOpening(), payables: [...el("opening-payables").children].map(row => ({
        supplier_id: id(value(row, "supplier_id"), "Supplier"), reference: value(row, "reference"), amount: money(value(row, "amount"), true),
        ...(value(row, "due_date") ? {due_date: date(value(row, "due_date"))} : {}),
      }))}), "/setup", () => { el("setup-form").reset(); el("opening-lines").replaceChildren(); el("opening-payables").replaceChildren(); state.setup = null; });
  });
  el("add-opening").addEventListener("click", addOpeningLine);
  el("add-opening-payable").addEventListener("click", addOpeningPayable);
  el("correct-activation-balance").addEventListener("click", correctActivationBalance);
  el("add-activation-payable").addEventListener("click", addActivationPayable);
  el("reset").addEventListener("click", resetAccounting);
  el("complete-all-payments").addEventListener("click", completeAllPaymentBlockers);
  el("setup-form").addEventListener("input", updateEquity);
  el("refresh").addEventListener("click", loadAccounting);
  const GUIDE_LANG_META = {
    en: {label: "Download PDF (EN)", filename: "Accounting_User_Guide_English.pdf"},
    my: {label: "Download PDF (မြန်မာ)", filename: "Accounting_User_Guide_Burmese.pdf"},
    both: {label: "Download PDF (EN + မြန်မာ)", filename: "Accounting_User_Guide_English_Burmese.pdf"},
  };
  let guideLang = "en";
  let guideLangManual = false;
  function guidePdfRoute(lang) {
    const safeLang = Object.prototype.hasOwnProperty.call(GUIDE_LANG_META, lang) ? lang : "both";
    return `${API}/guide/pdf?lang=${encodeURIComponent(safeLang)}`;
  }
  function bindGuidePdfLink(link, lang) {
    if (!link) return null;
    const safeLang = Object.prototype.hasOwnProperty.call(GUIDE_LANG_META, lang) ? lang : "both";
    const route = guidePdfRoute(safeLang);
    const hasIdentityHelper = typeof buildIdentityNavigationURL === "function" || typeof dashboardIdentityUrl === "function";
    const bound = hasIdentityHelper ? navigationURL(route) : route;
    link.setAttribute("download", GUIDE_LANG_META[safeLang].filename);
    if (bound) {
      link.href = bound;
      link.removeAttribute("aria-disabled");
    } else {
      link.href = route;
      link.setAttribute("aria-disabled", "true");
    }
    return bound;
  }
  function syncGuidePdfLinks() {
    const primary = el("guide-download-pdf");
    const meta = GUIDE_LANG_META[guideLang] || GUIDE_LANG_META.both;
    if (el("guide-download-label")) el("guide-download-label").textContent = meta.label;
    bindGuidePdfLink(primary, guideLang);
    const modal = el("help-modal");
    if (modal) {
      modal.querySelectorAll("[data-guide-pdf-lang]").forEach(link => {
        bindGuidePdfLink(link, link.dataset.guidePdfLang);
      });
    }
  }
  function setGuideLanguage(lang, opts) {
    const safeLang = Object.prototype.hasOwnProperty.call(GUIDE_LANG_META, lang) ? lang : "en";
    guideLang = safeLang;
    if (opts && opts.manual) guideLangManual = true;
    const modal = el("help-modal");
    if (!modal) return;
    modal.querySelectorAll("[data-guide-lang]").forEach(btn => {
      const active = btn.dataset.guideLang === safeLang;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-pressed", String(active));
    });
    const enPane = el("guide-en");
    const myPane = el("guide-my");
    if (enPane) enPane.hidden = safeLang === "my";
    if (myPane) myPane.hidden = safeLang === "en";
    if (el("help-modal-body")) {
      el("help-modal-body").classList.toggle("is-bilingual", safeLang === "both");
    }
    syncGuidePdfLinks();
  }
  if (el("help-modal")) {
    const helpModal = el("help-modal");
    helpModal.querySelectorAll("[data-guide-lang]").forEach(btn => {
      btn.addEventListener("click", () => setGuideLanguage(btn.dataset.guideLang, {manual: true}));
    });
    const handleGuidePdfClick = (link, getLang) => {
      if (!link) return;
      link.addEventListener("click", event => {
        const chosen = getLang();
        const bound = bindGuidePdfLink(link, chosen);
        if (!online()) {
          event.preventDefault();
          error("Connect to the internet before downloading the Accounting Guide PDF.");
          return;
        }
        if (!bound) {
          event.preventDefault();
          error("Refresh the page before downloading the Accounting Guide PDF.");
        }
      });
    };
    handleGuidePdfClick(el("guide-download-pdf"), () => guideLang);
    helpModal.querySelectorAll("[data-guide-pdf-lang]").forEach(link => {
      handleGuidePdfClick(link, () => link.dataset.guidePdfLang);
    });
    helpModal.addEventListener("show.bs.modal", () => {
      if (!guideLangManual) {
        const appLang = document.body?.classList?.contains("lang-my") ? "my" : "en";
        setGuideLanguage(appLang);
      } else {
        syncGuidePdfLinks();
      }
    });
    setGuideLanguage(document.body?.classList?.contains("lang-my") ? "my" : "en");
  }
  if (el("double-entry-modal")) {
    el("double-entry-modal").addEventListener("hidden.bs.modal", () => {
      abortDoubleEntryRequest();
      ++state.doubleEntry;
    });
  }
  el("location").addEventListener("change", () => { resetPaging(); updateScope(); loadList(); });
  el("filter-form").addEventListener("submit", event => { event.preventDefault(); resetPaging(); loadList(); });
  ["start", "end"].forEach(name => el(name).addEventListener("change", () => { resetPaging(); clearResults(); }));
  el("kind").addEventListener("change", () => { resetPaging(); loadList(); });
  ["search", "job"].forEach(name => {
    if (el(name)) {
      el(name).addEventListener("input", () => {
        if (state.searchTimer) clearTimeout(state.searchTimer);
        state.searchTimer = setTimeout(() => {
          state.searchTimer = null;
          if (!state.live || !usable() || !online()) return;
          resetPaging(); loadList();
        }, 250);
      });
    }
  });
  tabs.forEach((tab, index) => {
    tab.addEventListener("click", () => {
      if (!acknowledgeDraft() || state.pending || !usable()) return;
      state.tab = tab.dataset.accountingTab; resetPaging(); configureTab(); loadList();
    });
    tab.addEventListener("keydown", event => {
      let target;
      if (event.key === "ArrowRight") target = (index + 1) % tabs.length;
      if (event.key === "ArrowLeft") target = (index + tabs.length - 1) % tabs.length;
      if (event.key === "Home") target = 0;
      if (event.key === "End") target = tabs.length - 1;
      if (target != null) { event.preventDefault(); tabs[target].focus(); tabs[target].click(); }
    });
  });
  function clearLiveAccounting() {
    if (state.searchTimer) { clearTimeout(state.searchTimer); state.searchTimer = null; }
    state.epoch++; state.live = false; resetPaging(); clearResults(); clearDoubleEntry(true); state.opening = null;
    el("opening-summary").replaceChildren(); el("opening-warnings").replaceChildren(); el("opening-warnings").hidden = true;
    updateEquity(); error("Offline: financial data is unavailable. Drafts stay on this screen, but no accounting form can be submitted or queued."); syncControls();
  }
  function handleAccountingConnection(event) {
    if (!visible()) return;
    const status = event?.detail?.status;
    if (status === "offline") { clearLiveAccounting(); return; }
    if (!state.identity || !["online", "synced"].includes(status) || state.live || state.loading || state.pending) return;
    // Refreshing is read-only. Uncertain operations require an explicit retry.
    if (state.editor?.uncertain || state.setup?.uncertain) { state.live = true; syncControls(); message(el("notice"), "Connection restored. Retry the retained request to confirm its outcome."); }
    else loadAccounting();
  }
  window.addEventListener("offline", clearLiveAccounting);
  // The dashboard emits this only after its server-health probe settles.
  window.addEventListener("pos-connection-status", handleAccountingConnection);
  window.addEventListener("beforeunload", event => {
    if (state.pending || state.editor?.dirty || state.editor?.uncertain || state.setup?.key ||
        (!el("setup").hidden && (el("opening-lines").children.length || el("opening-payables").children.length))) {
      event.preventDefault(); event.returnValue = "";
    }
  });
  // Leaving this SPA section discards rendered financial results, not an editable
  // form or its retry key. Re-entry always invokes the live section loader.
  new MutationObserver(() => {
    if (!visible()) {
      if (state.searchTimer) { clearTimeout(state.searchTimer); state.searchTimer = null; }
      state.epoch++; resetPaging(); clearResults(); clearDoubleEntry(true); el("opening-summary").replaceChildren();
    }
  }).observe(root, {attributes: true, attributeFilter: ["style", "hidden"]});
})();
