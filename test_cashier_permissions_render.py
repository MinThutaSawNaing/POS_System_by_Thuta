"""Template render checks complement the extracted Node permission tests."""
from pathlib import Path
import re
import shutil
import subprocess

import pytest
from jinja2 import Environment, FileSystemLoader

SOURCE = (Path(__file__).parent / "templates" / "dashboard.html").read_text(encoding="utf-8")


def render(role):
    return Environment(loader=FileSystemLoader(Path(__file__).parent / "templates")).from_string(SOURCE).render(
        session={"role": role, "username": "Operator"},
        pos_name="Parrot POS", currency_code="MMK", currency_suffix="MMK",
    )


def test_cashier_shell_hides_admin_before_javascript_runs():
    html = render("cashier")
    assert '<body class="operational-workspace">' in html
    assert '[hidden] { display: none !important; }' in html
    for section in ("dashboard", "customers", "debts", "promotions", "suppliers",
                    "purchases", "warehouse", "users", "logs", "settings"):
        if section == "logs":
            assert 'id="logs-section"' not in html
        else:
            assert f'<div data-capability="admin" id="{section}-section"' in html
        if section != "logs":  # logs navigation is already server-rendered manager-only
            assert f'data-capability="admin" onclick="showSection(\'{section}\')"' in html
    assert 'data-capability="branches.switch" id="branch-selector"' in html
    assert 'Cashier workspace' in html
    assert 'Sales history and reports show your sales only.' in html
    assert 'data-capability="catalog.write" data-bs-target="#addProductModal"' in html
    assert 'data-capability="catalog.write" data-bs-target="#addCategoryModal"' in html
    assert 'data-capability="labels" class="btn btn-success"' in html


@pytest.mark.parametrize("role", ["cashier", "manager", "boss"])
def test_saved_sale_controls_live_in_sales_history_not_checkout(role):
    html = render(role)
    before_sales, sales = html.split('<div id="sales-section"', 1)
    sales = sales.split('id="sales-search"', 1)[0]
    for marker in ('id="checkout-recovery-panel"', 'id="checkout-recovery-list"',
                   'id="pending-sales-badge"', 'onclick="exportCheckoutRecovery()"'):
        assert marker not in before_sales
        assert marker in sales
        assert html.count(marker) == 1
    assert 'Saved sales sync automatically. Review or download records here if needed.' in sales
    assert 'Offline saving and syncing are automatic. Offline:' not in html
    assert 'Saved sales retry automatically without charging again. Stock/price conflicts' not in html
    assert 'id="pos-connection-summary"' not in html


@pytest.mark.parametrize("role", ["manager", "boss"])
def test_avatar_preference_has_explicit_save_and_is_not_api_key_save(role):
    html = render(role)
    assert 'id="settings-ai-avatar-enabled"' in html
    assert 'onclick="saveAIAvatarPreference()"' in html
    assert 'id="save-ai-avatar-btn"' in html


@pytest.mark.parametrize("role", ["manager", "boss"])
def test_manager_shell_does_not_use_cashier_css(role):
    html = render(role)
    assert '<body class="">' in html
    assert 'onclick="showSection(\'logs\')"' in html
    assert re.search(r'id="operational-scope-note"[^>]*hidden', html)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js required")
def test_full_rendered_inline_javascript_parses(tmp_path):
    html = render("cashier")
    scripts = re.findall(r'<script(?:\s[^>]*)?>(.*?)</script>', html, re.S)
    path = tmp_path / "dashboard.js"
    path.write_text("\n".join(scripts), encoding="utf-8")
    result = subprocess.run([shutil.which("node"), "--check", str(path)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_accounting_shell_renders_accounting_workspace_and_hides_admin_and_ai():
    html = render("accounting")
    assert '<body class="operational-workspace">' in html
    assert 'Accounting workspace' in html
    assert 'onclick="showSection(\'accounting\')"' in html
    assert 'id="accounting-section"' in html
    assert 'data-capability="accounting"' in html
    assert 'id="logs-section"' not in html
    assert 'onclick="showSection(\'logs\')"' not in html
    assert 'id="loliWidget"' not in html
    assert 'Download Excel' in html
    assert 'Excel workbook includes the full sales register' in html


def test_cashier_shell_excludes_accounting_and_report_excel_note():
    html = render("cashier")
    assert 'id="accounting-section"' not in html
    assert 'onclick="showSection(\'accounting\')"' not in html
    reports = html.split('<!-- Reports Section -->', 1)[1].split('<!-- Promotions Section -->', 1)[0]
    assert 'Download Excel' not in reports
    assert 'Excel workbook includes the full sales register' not in reports


def test_user_role_modals_include_all_four_roles():
    html = render("boss")
    for role in ("cashier", "accounting", "manager", "boss"):
        assert f'<option value="{role}">' in html
