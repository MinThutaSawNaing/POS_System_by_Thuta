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
        rendered.index("<!-- Mobile Bottom Navigation Bar") : rendered.index(
            '<script src="/public/vendor/bootstrap/bootstrap.bundle.min.js"></script>'
        )
    ]
    source = (ROOT / "templates/dashboard.html").read_text(encoding="utf-8")
    js_helpers = "\n".join(
        _function(source, name)
        for name in (
            "initSidebarSwipeGestures",
            "getMobilePrimarySectionOrder",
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
    return styles, sidebar_html, mobile_nav_html, js_helpers


def test_left_edge_swipe_conflict_is_removed():
    source = (ROOT / "templates/dashboard.html").read_text(encoding="utf-8")
    swipe_fn = _function(source, "initSidebarSwipeGestures")
    assert "touchstart" not in swipe_fn
    assert "touchmove" not in swipe_fn
    assert "touchend" not in swipe_fn
    assert "addSwipeHint" not in swipe_fn
    assert 'viewport-fit=cover' in source


@pytest.mark.skipif(not BROWSER, reason="Local Chrome/Chromium/Edge required")
@pytest.mark.parametrize(
    "role,expected_pinned,expected_more_sample",
    [
        ("manager", ["dashboard", "pos", "sales", "products"], ["branch-inventory", "categories", "warehouse", "settings"]),
        ("cashier", ["pos", "sales", "products", "shifts"], ["branch-inventory", "categories", "returns", "deliveries"]),
        ("accounting", ["accounting", "reports", "sales", "returns"], []),
    ],
)
@pytest.mark.parametrize("width,height", [(390, 844), (360, 740), (768, 1024), (1440, 900)])
def test_mobile_bottom_nav_layout_and_circle_menu(
    tmp_path, role, expected_pinned, expected_more_sample, width, height
):
    styles, sidebar_html, mobile_nav_html, js_helpers = _extract_mobile_nav_harness(role)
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
function showSection(sectionId) {{
  currentSection = sectionId;
  visitedSections.push(sectionId);
  syncMobileBottomNav(sectionId);
  closeMobileTabMenu();
}}
function t(key) {{
  return ({{ mobileAll: "All", mobileMoreTabs: "More Tabs", mobileQuickBar: "Quick Bar", logout: "Logout" }})[key] || key;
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

  // Mobile / tablet (< 992px): bottom bar must be visible with 2 left + center circle + 2 right
  check(getComputedStyle(nav).display === "grid", "Bottom nav must be visible as grid on mobile");
  check(getComputedStyle(sidebar).visibility === "hidden", "Desktop sidebar must stay hidden on mobile");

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
  check(!sheet.classList.contains("is-open"), "All Tabs sheet must start closed");

  // Tap center circle -> opens sheet showing all tabs
  centerBtn.click();
  check(sheet.classList.contains("is-open"), "Center circle click must open All Tabs sheet");
  check(centerBtn.getAttribute("aria-expanded") === "true", "aria-expanded must be true when open");

  const moreTiles = [...document.querySelectorAll("#mobile-tab-menu-more-grid .mobile-tab-tile")].map((el) => el.dataset.mobileSection);
  const pinnedTiles = [...document.querySelectorAll("#mobile-tab-menu-pinned-grid .mobile-tab-tile")].map((el) => el.dataset.mobileSection);
  check(JSON.stringify(pinnedTiles) === JSON.stringify({expected_pinned!r}), "Pinned row in sheet must include all 4 bar tabs");
  for (const sec of {expected_more_sample!r}) {{
    check(moreTiles.includes(sec), "Expected non-bar tab inside center circle menu: " + sec);
  }}
  if (CURRENT_USER_ROLE !== "manager") {{
    check(!moreTiles.includes("settings") && !moreTiles.includes("users"), "Non-manager must never see admin tabs");
  }}

  // Tap outside (backdrop) -> sheet closes
  backdrop.click();
  check(!sheet.classList.contains("is-open"), "Tapping backdrop must close All Tabs sheet");
  check(centerBtn.getAttribute("aria-expanded") === "false", "aria-expanded must reset to false");

  // Reopen and tap a non-bar tab if available -> switches section, closes sheet, marks circle active
  if (moreTiles.length > 0) {{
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
        f'{sidebar_html}<div class="main-content" id="main-content"><div style="height:1200px">Content</div></div>'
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
