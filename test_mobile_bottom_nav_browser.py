"""Verify the mobile bottom navigation bar and center-circle All Tabs menu in real Chrome."""
import re
import subprocess
from pathlib import Path

from jinja2 import Environment, FileSystemLoader
import pytest

from test_delivery_actions_browser import BROWSER
from test_offline_sync_javascript import _function


ROOT = Path(__file__).parent


def _render_dashboard_shell(role: str) -> str:
    env = Environment(loader=FileSystemLoader(str(ROOT / "templates")))
    return env.get_template("dashboard.html").render(
        session={"role": role, "username": f"{role}_user", "user_id": 1},
        pos_name="Parrot POS",
        currency_code="MMK",
        currency_suffix="MMK",
    )


def _extract_mobile_nav_harness(role: str) -> str:
    rendered = _render_dashboard_shell(role)
    styles = re.search(r"<style>(.*?)</style>", rendered, re.S).group(1)
    sidebar_html = rendered[
        rendered.index("<!-- Sidebar Overlay for Mobile -->") : rendered.index("<!-- Main Content -->")
    ]
    mobile_nav_html = rendered[
        rendered.index("<!-- Role-Separated Mobile Bottom Navigation Bar") : rendered.index(
            '<script src="/public/vendor/bootstrap/bootstrap.bundle.min.js"></script>'
        )
    ]
    source = (ROOT / "templates/dashboard.html").read_text(encoding="utf-8")
    js_helpers = "\n".join(
        _function(source, name)
        for name in (
            "initSidebarSwipeGestures",
            "getMobileNavRoleConfig",
            "getMobilePrimarySectionOrder",
            "getAuthorizedAccountingBooks",
            "createMobileAccountingBookTile",
            "getAuthorizedMobileTabs",
            "syncMobileConnectionStatus",
            "createMobileTabTile",
            "renderMobileBottomNav",
            "syncMobileBottomNav",
            "setMobileTabMenuOpen",
            "openMobileTabMenu",
            "closeMobileTabMenu",
            "toggleMobileTabMenu",
            "initMobileBottomNav",
        )
    )
    accounting_tabs_html = ""
    if role == "accounting" and 'id="accounting-tabs"' in rendered:
        accounting_tabs_html = rendered[
            rendered.index('<div id="accounting-tabs"') : rendered.index('<div id="accounting-panel"')
        ]
    return styles, sidebar_html, mobile_nav_html, js_helpers, accounting_tabs_html


def test_left_edge_swipe_conflict_is_removed():
    source = (ROOT / "templates/dashboard.html").read_text(encoding="utf-8")
    swipe_fn = _function(source, "initSidebarSwipeGestures")
    assert "touchstart" not in swipe_fn
    assert "touchmove" not in swipe_fn
    assert "touchend" not in swipe_fn
    assert "addSwipeHint" not in swipe_fn
    assert 'viewport-fit=cover' in source


def test_mobile_bottom_nav_is_server_separated_by_role():
    for role, expected_slots, expected_center_label, expected_badge in (
        ("boss", ["reports", "pos", "sales", "products"], "All", "Boss"),
        ("manager", ["reports", "pos", "sales", "products"], "All", "Manager"),
        ("cashier", ["pos", "sales", "products", "shifts"], "More", "Cashier"),
        ("accounting", ["accounting", "reports", "sales", "returns"], "Books", "Accounting"),
    ):
        html = _render_dashboard_shell(role)
        nav_block = html[
            html.index('<!-- Role-Separated Mobile Bottom Navigation Bar') : html.index(
                '<script src="/public/vendor/bootstrap/bootstrap.bundle.min.js"></script>'
            )
        ]
        assert f'data-mobile-nav-role="{role}"' in nav_block
        assert f'>{expected_badge}</span>' in nav_block
        assert f'id="mobile-nav-center-label">{expected_center_label}</span>' in nav_block
        for idx, sec in enumerate(expected_slots):
            assert f'id="mobile-nav-slot-{idx}" data-mobile-slot="{idx}" data-mobile-section="{sec}"' in nav_block
        if role == "cashier":
            assert 'data-mobile-section="accounting"' not in nav_block
            assert 'data-mobile-section="settings"' not in nav_block
            assert 'bi-journals' not in nav_block
        elif role == "accounting":
            assert 'data-mobile-section="pos"' not in nav_block
            assert 'data-mobile-section="shifts"' not in nav_block
            assert 'bi-journals' in nav_block


@pytest.mark.skipif(not BROWSER, reason="Local Chrome/Chromium/Edge required")
@pytest.mark.parametrize(
    "role,expected_pinned,expected_more_sample,expected_center_label,expected_accent",
    [
        ("boss", ["reports", "pos", "sales", "products"], ["dashboard", "branch-inventory", "categories", "warehouse", "settings"], "All", "rgb(15, 98, 254)"),
        ("manager", ["reports", "pos", "sales", "products"], ["dashboard", "branch-inventory", "categories", "warehouse", "settings"], "All", "rgb(15, 98, 254)"),
        ("cashier", ["pos", "sales", "products", "shifts"], ["cashier_report", "branch-inventory", "categories", "returns", "deliveries", "reports"], "More", "rgb(13, 148, 136)"),
        ("accounting", ["accounting", "reports", "sales", "returns"], [], "Books", "rgb(16, 124, 65)"),
    ],
)
@pytest.mark.parametrize("width,height", [(390, 844), (360, 740), (768, 1024), (1440, 900)])
def test_mobile_bottom_nav_layout_and_circle_menu(
    tmp_path, role, expected_pinned, expected_more_sample, expected_center_label, expected_accent, width, height
):
    styles, sidebar_html, mobile_nav_html, js_helpers, accounting_tabs_html = _extract_mobile_nav_harness(role)
    css = (ROOT / "public/vendor/bootstrap/bootstrap.min.css").read_text(encoding="utf-8")
    icons = (ROOT / "public/vendor/bootstrap-icons/bootstrap-icons.css").read_text(encoding="utf-8")

    script = f"""
const CURRENT_USER_ROLE = {role!r};
const CASHIER_SECTIONS = new Set(["pos", "shifts", "cashier_report", "products", "branch-inventory", "categories", "sales", "returns", "deliveries", "reports"]);
const ACCOUNTING_SECTIONS = new Set(["accounting", "reports", "sales", "returns"]);
const ALL_SECTIONS = new Set(["dashboard", "pos", "shifts", "cashier_report", "products", "branch-inventory", "categories", "sales", "returns", "accounting", "reports", "promotions", "customers", "debts", "suppliers", "purchases", "warehouse", "deliveries", "memory", "users", "logs", "settings"]);
function hasManagerOrBossAccess() {{ return CURRENT_USER_ROLE === "manager" || CURRENT_USER_ROLE === "boss"; }}
function hasCapability(cap) {{
  if (cap.startsWith("section.")) {{
    const sec = cap.slice(8);
    if (!ALL_SECTIONS.has(sec)) return false;
    if (hasManagerOrBossAccess()) return true;
    if (CURRENT_USER_ROLE === "accounting") return ACCOUNTING_SECTIONS.has(sec);
    if (CURRENT_USER_ROLE === "cashier") return CASHIER_SECTIONS.has(sec);
    return false;
  }}
  if (cap === "accounting") return hasManagerOrBossAccess() || CURRENT_USER_ROLE === "accounting";
  return hasManagerOrBossAccess();
}}
let currentSection = {expected_pinned[0]!r};
const visitedSections = [];
let clickedAccountingBook = null;
document.querySelectorAll("#accounting-tabs [data-accounting-tab]").forEach((btn) => {{
  btn.addEventListener("click", () => {{
    clickedAccountingBook = btn.getAttribute("data-accounting-tab");
    document.querySelectorAll("#accounting-tabs [data-accounting-tab]").forEach((b) => {{
      b.classList.toggle("active", b === btn);
      b.setAttribute("aria-selected", String(b === btn));
    }});
  }});
}});
function showSection(sectionId) {{
  currentSection = sectionId;
  visitedSections.push(sectionId);
  syncMobileBottomNav(sectionId);
  closeMobileTabMenu();
}}
function t(key) {{
  return ({{
    mobileAll: "All",
    mobileMore: "More",
    mobileBooks: "Books",
    mobileMoreTabs: "More Tabs",
    mobileCashierTabs: "Cashier Tabs",
    mobileAccountingBooks: "Accounting Books",
    mobileQuickBar: "Quick Bar",
    mobileCashierBar: "Cashier Bar",
    mobileAccountingBar: "Accounting Bar",
    logout: "Logout"
  }})[key] || key;
}}
function handleLogoutClick(e) {{ e.preventDefault(); return false; }}

let mobilePinnedSections = [];
let mobileTabMenuOpen = false;
let mobileBottomNavInitialized = false;
{js_helpers}

function check(ok, msg) {{ if (!ok) throw new Error(msg); }}

(async () => {{
  // Mirror applyWorkspacePermissions hiding of unauthorized sidebar links
  document.querySelectorAll('[onclick^="showSection("]').forEach((link) => {{
    const sec = link.getAttribute("onclick").match(/showSection\\(['"]([^'"]+)/)?.[1];
    if (sec && !hasCapability("section." + sec)) {{
      link.hidden = true;
      link.closest(".nav-item")?.setAttribute("hidden", "");
    }}
  }});

  initSidebarSwipeGestures();
  initMobileBottomNav();
  syncMobileBottomNav(currentSection);

  const nav = document.getElementById("mobile-bottom-nav");
  const sidebar = document.getElementById("sidebar");
  const centerBtn = document.getElementById("mobile-nav-center-btn");
  const centerLabel = document.getElementById("mobile-nav-center-label");
  const sheet = document.getElementById("mobile-tab-menu-sheet");
  const backdrop = document.getElementById("mobile-tab-menu-backdrop");

  check(!document.getElementById("sidebar-swipe-hint"), "Legacy swipe hint must not exist");
  check(document.documentElement.scrollWidth <= window.innerWidth, "Page must not overflow horizontally");

  if (window.innerWidth >= 992) {{
    check(getComputedStyle(nav).display === "none", "Bottom nav must stay hidden on desktop");
    check(getComputedStyle(sidebar).visibility !== "hidden", "Desktop sidebar must remain visible");
    document.body.dataset.testResult = "passed";
    return;
  }}

  // Mobile / tablet (< 992px): role-separated bottom bar must be visible with 2 left + center circle + 2 right
  check(getComputedStyle(nav).display === "grid", "Bottom nav must be visible as grid on mobile");
  check(getComputedStyle(sidebar).visibility === "hidden", "Desktop sidebar must stay hidden on mobile");
  check(nav.getAttribute("data-mobile-nav-role") === CURRENT_USER_ROLE, "Bottom nav role attribute must match role");
  check(centerLabel.textContent === {expected_center_label!r}, "Unexpected center label: " + centerLabel.textContent);
  check(getComputedStyle(centerBtn).backgroundColor === {expected_accent!r},
    "Role accent color mismatch: got " + getComputedStyle(centerBtn).backgroundColor);

  const slots = [0, 1, 2, 3].map((i) => document.getElementById("mobile-nav-slot-" + i));
  const actualPinned = slots.map((el) => el.dataset.mobileSection);
  check(JSON.stringify(actualPinned) === JSON.stringify({expected_pinned!r}),
    "Unexpected pinned tabs: " + JSON.stringify(actualPinned));

  // Verify left-2, center-circle, right-2 visual ordering and circular shape
  const slotRects = slots.map((el) => el.getBoundingClientRect());
  const circleRect = centerBtn.getBoundingClientRect();
  check(Math.abs(circleRect.width - circleRect.height) < 1, "Center button must be a circle");
  check(circleRect.width >= 52, "Center circle must have a generous touch target");
  check(slotRects[0].right <= slotRects[1].left + 1, "Slot 0 must be left of Slot 1");
  check(slotRects[1].right <= circleRect.left + 8, "Left tabs must sit left of center circle");
  check(circleRect.right <= slotRects[2].left + 8, "Right tabs must sit right of center circle");
  check(slotRects[2].right <= slotRects[3].left + 1, "Slot 2 must be left of Slot 3");

  // Initial active tab highlight
  check(slots[0].classList.contains("active"), "Initial pinned tab must be highlighted");
  check(!sheet.classList.contains("is-open"), "Role menu sheet must start closed");

  // Tap center circle -> opens role-specific sheet
  centerBtn.click();
  check(sheet.classList.contains("is-open"), "Center circle click must open role menu sheet");
  check(centerBtn.getAttribute("aria-expanded") === "true", "aria-expanded must be true when open");

  const pinnedTiles = [...document.querySelectorAll("#mobile-tab-menu-pinned-grid .mobile-tab-tile")].map((el) => el.dataset.mobileSection);
  check(JSON.stringify(pinnedTiles) === JSON.stringify({expected_pinned!r}), "Pinned row in sheet must include all 4 bar tabs");

  if (CURRENT_USER_ROLE === "accounting") {{
    const bookTiles = [...document.querySelectorAll("#mobile-tab-menu-more-grid .mobile-tab-tile[data-mobile-accounting-tab]")].map((el) => el.dataset.mobileAccountingTab);
    check(bookTiles.length === 9, "Accounting Books circle menu must expose all 9 books, got " + bookTiles.length);
    for (const book of ["statements", "ledger", "journals", "expenses", "assets", "receivables", "payables", "inventory", "invoices"]) {{
      check(bookTiles.includes(book), "Missing accounting book tile: " + book);
    }}
    // Tap backdrop closes sheet
    backdrop.click();
    check(!sheet.classList.contains("is-open"), "Tapping backdrop must close sheet");

    // Reopen and tap Expenses book -> switches to accounting section and activates expenses tab
    centerBtn.click();
    document.querySelector('#mobile-tab-menu-more-grid .mobile-tab-tile[data-mobile-accounting-tab="expenses"]').click();
    check(currentSection === "accounting", "Book click must navigate to accounting section");
    check(clickedAccountingBook === "expenses", "Book click must activate #accounting-tab-expenses");
    check(!sheet.classList.contains("is-open"), "Selecting an accounting book must close the sheet");
  }} else {{
    const moreTiles = [...document.querySelectorAll("#mobile-tab-menu-more-grid .mobile-tab-tile")].map((el) => el.dataset.mobileSection);
    for (const sec of {expected_more_sample!r}) {{
      check(moreTiles.includes(sec), "Expected non-bar tab inside center circle menu: " + sec);
    }}
    if (CURRENT_USER_ROLE === "cashier") {{
      check(!moreTiles.includes("settings") && !moreTiles.includes("users") && !moreTiles.includes("accounting"),
        "Cashier must never see admin or accounting tabs");
    }}

    // Tap outside (backdrop) -> sheet closes
    backdrop.click();
    check(!sheet.classList.contains("is-open"), "Tapping backdrop must close menu sheet");
    check(centerBtn.getAttribute("aria-expanded") === "false", "aria-expanded must reset to false");

    // Reopen and tap a non-bar tab -> switches section, closes sheet, marks circle active
    centerBtn.click();
    const targetMore = moreTiles[0];
    const tile = document.querySelector(`#mobile-tab-menu-more-grid .mobile-tab-tile[data-mobile-section="${{targetMore}}"]`);
    tile.click();
    check(currentSection === targetMore, "Clicking a tile in circle menu must navigate to it");
    check(!sheet.classList.contains("is-open"), "Selecting a tab must close the sheet");
    check(centerBtn.classList.contains("has-active-tab"), "Center circle must indicate active non-bar tab");
    check(slots.every((s) => !s.classList.contains("active")), "No pinned tab should show active when non-bar tab is open");
  }}

  // Reopen and tap one of the 4 pinned tabs on bottom bar -> switches section & dismisses sheet
  centerBtn.click();
  check(sheet.classList.contains("is-open"), "Sheet should reopen");
  slots[1].click();
  check(currentSection === {expected_pinned[1]!r}, "Bottom bar tab click must navigate");
  check(!sheet.classList.contains("is-open"), "Tapping a bottom bar tab must close the sheet");
  check(slots[1].classList.contains("active"), "Tapped bottom bar tab must become active");
  check(!centerBtn.classList.contains("has-active-tab"), "Center active indicator must clear for pinned tabs");

  // Escape key closes sheet
  centerBtn.click();
  document.dispatchEvent(new KeyboardEvent("keydown", {{ key: "Escape", bubbles: true }}));
  check(!sheet.classList.contains("is-open"), "Escape must close the sheet");

  // Connection status event updates pill inside sheet
  window.dispatchEvent(new CustomEvent("pos-connection-status", {{ detail: {{ status: "offline" }} }}));
  check(document.getElementById("mobile-connection-status-pill").classList.contains("status-offline"),
    "Offline status must reflect in mobile sheet pill");

  document.body.dataset.testResult = "passed";
}})().catch((err) => {{
  document.body.dataset.testResult = "failed";
  document.body.append(err.stack || String(err));
}});
"""
    page = tmp_path / f"mobile_nav_{role}_{width}.html"
    page.write_text(
        '<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
        f"<style>{css}\n{icons}\n{styles}</style></head>"
        f'<body class="{"operational-workspace" if role not in ("manager", "boss") else ""}">'
        f'{sidebar_html}<div class="main-content" id="main-content">{accounting_tabs_html}<div style="height:1200px">Content</div></div>'
        f"{mobile_nav_html}<script>{script}</script></body></html>",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            BROWSER,
            "--headless",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--no-first-run",
            "--no-default-browser-check",
            f"--user-data-dir={tmp_path / 'profile'}",
            f"--window-size={width},{height}",
            "--virtual-time-budget=3000",
            "--dump-dom",
            page.as_uri(),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert 'data-test-result="passed"' in result.stdout, result.stdout[-4000:] + result.stderr[-1000:]


@pytest.mark.skipif(not BROWSER, reason="Local Chrome/Chromium/Edge required")
@pytest.mark.parametrize("width,height", [(360, 740), (390, 844), (768, 1024), (1280, 800), (1920, 1080)])
def test_mobile_card_tables_and_reports_across_screens(tmp_path, width, height):
    rendered = _render_dashboard_shell("manager")
    styles = re.search(r"<style>(.*?)</style>", rendered, re.S).group(1)
    reports_html = rendered[
        rendered.index("<!-- Reports Section -->") : rendered.index("<!-- Promotions Section -->")
    ].replace('id="reports-section" style="display: none"', 'id="reports-section" style="display: block"')
    products_html = rendered[
        rendered.index("<!-- Products Section -->") : rendered.index("<!-- Branch Inventory Section -->")
    ].replace('id="products-section" style="display: none"', 'id="products-section" style="display: block"')
    source = (ROOT / "templates/dashboard.html").read_text(encoding="utf-8")
    table_js = "\n".join(
        _function(source, name)
        for name in (
            "extractTableHeaderLabels",
            "enhanceMobileTable",
            "enhanceAllMobileTables",
            "scheduleMobileTableEnhancement",
            "initMobileTableEnhancer",
            "toCents",
            "centsToNumber",
            "reportEscape",
            "reportPaymentTotals",
            "renderSalesReport",
            "renderStockReport",
            "applyReportDatePreset",
        )
    )
    css = (ROOT / "public/vendor/bootstrap/bootstrap.min.css").read_text(encoding="utf-8")
    chart_js = (ROOT / "public/vendor/chartjs/chart.umd.min.js").read_text(encoding="utf-8")

    script = r"""
let mobileTableEnhancerObserver = null;
let mobileTableEnhanceScheduled = false;
const pendingMobileTables = new Set();
let generatedCount = 0;
function formatCurrency(v) { return Number(v || 0).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + " MMK"; }
function yangonToday() { return "2027-01-02"; }
function generateReport() { generatedCount++; }
""" + table_js + r"""
function check(ok, msg) { if (!ok) throw new Error(msg); }

(async () => {
  document.getElementById("report-scope-controls").style.display = "block";
  document.getElementById("start-date").value = "2026-12-27";
  document.getElementById("end-date").value = "2027-01-02";

  initMobileTableEnhancer();

  // Render full Sales Report (KPIs + Payment Allocation + 12-col Item Sales Details + Latest Transactions)
  const sampleSales = [
    {
      transaction_id: "TX-20270102-0001",
      date: "2027-01-02T10:15:00",
      branch_name: "Main Branch",
      total: 45000,
      tax: 0,
      refund_amount: 5000,
      payment_method: "cash",
      payment_breakdown: { cash: 45000 },
      items: [
        {
          date: "2027-01-02",
          transaction_id: "TX-20270102-0001",
          item_code: "SKU-001",
          item_name: "Premium Arabica Coffee Beans 500g",
          company_name: "CASH SALES(Main Branch)",
          quantity: 2,
          uom: "Bag",
          discount: 1000,
          selling_price: 23000,
          total_amount: 45000,
          stock_group: "Beverages",
          description_2: "Fresh roast batch"
        }
      ]
    }
  ];
  document.getElementById("report-results").innerHTML = renderSalesReport(sampleSales);

  // Render full 13-col Stock Report with totals footer
  document.getElementById("stock-report-results").innerHTML = renderStockReport({
    include_cost: true,
    items: [
      {
        branch_name: "Main Branch",
        product_name: "Premium Arabica Coffee Beans 500g",
        barcode: "8851234567890",
        sku: "SKU-001",
        product_number: "P-100",
        category: "Beverages",
        shop_stock: 18,
        warehouse_stock: 60,
        total_stock: 78,
        sold_qty: 12,
        status_key: "in_stock",
        unit: "Bag",
        cost: 15000,
        price: 23000,
        stock_value: 1170000,
        retail_value: 1794000
      }
    ]
  });

  // Dynamically populate Products table (all 14 columns: checkbox + photo + data + md/lg-hidden cols + Actions)
  document.getElementById("products-table").innerHTML = `
    <tr>
      <td><input type="checkbox" class="form-check-input"></td>
      <td><span class="badge bg-light text-dark">Img</span></td>
      <td>8851234567890</td>
      <td>SKU-001</td>
      <td>P-100</td>
      <td>Premium Arabica Coffee Beans 500g</td>
      <td>23,000 MMK</td>
      <td data-capability="admin">15,000 MMK</td>
      <td>18</td>
      <td class="d-none d-md-table-cell">Bag</td>
      <td>Drinks</td>
      <td>Beverages</td>
      <td class="d-none d-lg-table-cell">0%</td>
      <td data-capability="catalog.write">
        <button class="btn btn-sm btn-outline-primary">Edit</button>
        <button class="btn btn-sm btn-outline-danger">Delete</button>
      </td>
    </tr>
  `;

  // Wait two frames so MutationObserver + rAF enhancement runs automatically
  await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));

  // Verify quick date preset button updates dates and triggers report generation
  document.querySelector('[data-report-preset="today"]').click();
  check(document.getElementById("start-date").value === "2027-01-02", "Today preset must set start date");
  check(document.getElementById("end-date").value === "2027-01-02", "Today preset must set end date");
  check(generatedCount === 1, "Today preset must trigger generateReport");

  // Verify charts container height is crisp on every viewport
  const salesWrapRect = document.querySelector(".report-chart-wrap--sales").getBoundingClientRect();
  const paymentWrapRect = document.querySelector(".report-chart-wrap--payment").getBoundingClientRect();
  const saleGraphWrapRect = document.querySelector(".report-chart-wrap--sale-graph").getBoundingClientRect();
  check(salesWrapRect.height >= 220 && salesWrapRect.height <= 360, "Sales chart height out of range: " + salesWrapRect.height);
  check(paymentWrapRect.height >= 220 && paymentWrapRect.height <= 360, "Payment chart height out of range: " + paymentWrapRect.height);
  check(saleGraphWrapRect.height >= 220 && saleGraphWrapRect.height <= 360, "Sale Graph height out of range: " + saleGraphWrapRect.height);

  // Verify mobile table labels were populated across both Reports and Products
  const itemTable = document.querySelector("#report-results .item-sales-sheet-table");
  const stockTable = document.querySelector("#stock-report-results table");
  const productsTable = document.querySelector("#products-section table");
  for (const tbl of [itemTable, stockTable, productsTable]) {
    check(tbl.classList.contains("mobile-card-table"), "Table must be enhanced with mobile-card-table");
  }
  const stockFirstRowCells = [...stockTable.querySelectorAll("tbody tr:first-child td")];
  check(stockFirstRowCells[0].getAttribute("data-mobile-label") === "Branch", "Expected Branch label");
  check(stockFirstRowCells[1].getAttribute("data-mobile-label") === "Product", "Expected Product label");
  check(stockFirstRowCells[4].getAttribute("data-mobile-label") === "Shop Stock", "Expected Shop Stock label");
  const stockFootTotal = stockTable.querySelector("tfoot td.mobile-card-total-header");
  check(Boolean(stockFootTotal), "Stock report tfoot must mark Total header");
  const stockFootShop = [...stockTable.querySelectorAll("tfoot td")].find((td) => td.getAttribute("data-mobile-label") === "Shop Stock");
  check(Boolean(stockFootShop), "Stock report tfoot must map colspan-offset Shop Stock label");
  const productActionCell = productsTable.querySelector("tbody td.mobile-card-actions-cell");
  check(Boolean(productActionCell), "Products actions column must be classified as mobile-card-actions-cell");

  if (window.innerWidth < 768) {
    // Phones: tables must render as stacked cards with ZERO horizontal scrolling
    check(document.documentElement.scrollWidth <= window.innerWidth + 1,
      "Page overflowed on mobile: " + document.documentElement.scrollWidth + " > " + window.innerWidth);
    for (const wrap of document.querySelectorAll(".table-responsive.mobile-card-table-wrap")) {
      check(wrap.scrollWidth <= wrap.clientWidth + 2,
        "Mobile card table must not require horizontal sliding: " + wrap.scrollWidth + " > " + wrap.clientWidth);
    }
    check(getComputedStyle(stockTable).display === "block", "Table must stack as block cards on mobile");
    check(getComputedStyle(stockFirstRowCells[0]).display === "flow-root", "Cells must render as flow-root label/value rows on mobile");
    // Previously md-hidden Unit cell must now be visible inside mobile cards
    const unitCell = productsTable.querySelector("tbody td.d-md-table-cell");
    check(getComputedStyle(unitCell).display === "flow-root", "Responsive-hidden columns should show in mobile cards");
  } else {
    // Tablets, laptops, monitors (>= 768px): native table layout must remain completely untouched
    check(getComputedStyle(stockTable).display === "table", "Table must remain native display:table on tablet/desktop");
    check(getComputedStyle(stockFirstRowCells[0]).display === "table-cell", "Cells must remain native table-cell on tablet/desktop");
  }

  document.body.dataset.testResult = "passed";
})().catch((err) => {
  document.body.dataset.testResult = "failed";
  document.body.append(err.stack || String(err));
});
"""
    page = tmp_path / f"tables_reports_{width}.html"
    page.write_text(
        '<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
        f"<style>{css}\n{styles}</style></head><body>"
        f'<div class="main-content" id="main-content">{reports_html}{products_html}</div>'
        f"<script>{chart_js}\n{script}</script></body></html>",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            BROWSER,
            "--headless",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--no-first-run",
            "--no-default-browser-check",
            f"--user-data-dir={tmp_path / 'profile'}",
            f"--window-size={width},{height}",
            "--virtual-time-budget=3000",
            "--dump-dom",
            page.as_uri(),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert 'data-test-result="passed"' in result.stdout, result.stdout[-4000:] + result.stderr[-1000:]

