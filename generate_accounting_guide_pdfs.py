"""Generate downloadable English, Burmese, and Bilingual Accounting Guide PDFs.

Reads the canonical #accounting-guide-en and #accounting-guide-my panes directly
from templates/accounting.html so the in-app modal and downloadable PDFs always
stay identical in content. Uses headless Chromium/Edge for full HarfBuzz
OpenType shaping of Myanmar (Burmese) Unicode script.
"""

from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent
TEMPLATE_PATH = ROOT / "templates" / "accounting.html"
OUT_DIR = ROOT / "UserGuide"

BROWSER_CANDIDATES = (
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
)


class _PaneExtractor(HTMLParser):
    """Extract the inner HTML of specific top-level div ids."""

    def __init__(self, target_ids: set[str]):
        super().__init__(convert_charrefs=False)
        self.target_ids = target_ids
        self.captured: dict[str, list[str]] = {tid: [] for tid in target_ids}
        self._active_id: str | None = None
        self._depth = 0
        self._skip_banner_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]):
        attr_map = dict(attrs)
        if self._active_id is None:
            el_id = attr_map.get("id")
            if tag == "div" and el_id in self.target_ids:
                self._active_id = el_id
                self._depth = 1
            return

        if self._skip_banner_depth > 0:
            self._skip_banner_depth += 1
            return

        classes = set((attr_map.get("class") or "").split())
        if "accounting-guide-lang-banner" in classes:
            self._skip_banner_depth = 1
            return

        self._depth += 1
        self.captured[self._active_id].append(self.get_starttag_text() or f"<{tag}>")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]):
        if self._active_id is not None and self._skip_banner_depth == 0:
            self.captured[self._active_id].append(self.get_starttag_text() or f"<{tag}/>")

    def handle_endtag(self, tag: str):
        if self._active_id is None:
            return
        if self._skip_banner_depth > 0:
            self._skip_banner_depth -= 1
            return
        self._depth -= 1
        if self._depth == 0:
            self._active_id = None
            return
        self.captured[self._active_id].append(f"</{tag}>")

    def handle_data(self, data: str):
        if self._active_id is not None and self._skip_banner_depth == 0:
            self.captured[self._active_id].append(data)

    def handle_entityref(self, name: str):
        if self._active_id is not None and self._skip_banner_depth == 0:
            self.captured[self._active_id].append(f"&{name};")

    def handle_charref(self, name: str):
        if self._active_id is not None and self._skip_banner_depth == 0:
            self.captured[self._active_id].append(f"&#{name};")


def extract_guide_panes() -> tuple[str, str]:
    html = TEMPLATE_PATH.read_text(encoding="utf-8")
    parser = _PaneExtractor({"accounting-guide-en", "accounting-guide-my"})
    parser.feed(html)
    en_html = "".join(parser.captured["accounting-guide-en"]).strip()
    my_html = "".join(parser.captured["accounting-guide-my"]).strip()
    if not en_html or not my_html:
        raise RuntimeError("Failed to extract #accounting-guide-en or #accounting-guide-my from templates/accounting.html")
    return en_html, my_html


def find_browser() -> Path:
    for candidate in BROWSER_CANDIDATES:
        if candidate.is_file():
            return candidate
    for name in ("chrome", "google-chrome", "chromium", "msedge"):
        found = shutil.which(name)
        if found:
            return Path(found)
    raise RuntimeError("Could not find Chrome or Edge to render PDFs.")


def font_face_css() -> str:
    rules = []
    regular = Path(r"C:\Windows\Fonts\mmrtext.ttf")
    bold = Path(r"C:\Windows\Fonts\mmrtextb.ttf")
    if regular.is_file():
        rules.append(
            f"@font-face {{ font-family: 'MyanmarDoc'; src: url('{regular.as_uri()}'); font-weight: 400; font-style: normal; }}"
        )
    if bold.is_file():
        rules.append(
            f"@font-face {{ font-family: 'MyanmarDoc'; src: url('{bold.as_uri()}'); font-weight: 700; font-style: normal; }}"
        )
    return "\n".join(rules)


def build_document_html(
    *,
    doc_title: str,
    subtitle: str,
    badge: str,
    footer_label: str,
    en_html: str | None = None,
    my_html: str | None = None,
) -> str:
    sections = []
    if en_html and my_html:
        sections.append(
            f"""
            <section class="guide-section guide-en" lang="en">
              <div class="lang-pill">PART 1 &middot; ENGLISH</div>
              {en_html}
            </section>
            <section class="guide-section guide-my page-break" lang="my">
              <div class="lang-pill">PART 2 &middot; မြန်မာဘာသာ (BURMESE — ENGLISH TERMS)</div>
              {my_html}
            </section>
            """
        )
    elif en_html:
        sections.append(f'<section class="guide-section guide-en" lang="en">{en_html}</section>')
    elif my_html:
        sections.append(f'<section class="guide-section guide-my" lang="my">{my_html}</section>')

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>{doc_title}</title>
  <style>
    {font_face_css()}
    @page {{
      size: A4 portrait;
      margin: 11.5mm 13mm 14mm 13mm;
      @bottom-left {{
        content: "{footer_label}";
        font-family: 'Segoe UI', 'MyanmarDoc', sans-serif;
        font-size: 8pt;
        color: #6b7280;
      }}
      @bottom-right {{
        content: "Page " counter(page) " of " counter(pages);
        font-family: 'Segoe UI', sans-serif;
        font-size: 8pt;
        color: #6b7280;
      }}
    }}
    * {{
      box-sizing: border-box;
    }}
    body {{
      margin: 0;
      color: #161616;
      font-family: 'Segoe UI', 'MyanmarDoc', 'Myanmar Text', sans-serif;
      font-size: 8.9pt;
      line-height: 1.45;
      -webkit-print-color-adjust: exact;
      print-color-adjust: exact;
    }}
    .doc-header {{
      background: #0f62fe;
      color: #ffffff;
      border-radius: 6px;
      padding: 11px 16px;
      margin-bottom: 11px;
    }}
    .doc-header-top {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
      margin-bottom: 3px;
    }}
    .doc-brand {{
      font-size: 7.8pt;
      font-weight: 700;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      opacity: 0.9;
    }}
    .doc-badge {{
      background: rgba(255, 255, 255, 0.2);
      border: 1px solid rgba(255, 255, 255, 0.35);
      border-radius: 999px;
      padding: 2px 9px;
      font-size: 7.6pt;
      font-weight: 600;
      font-family: 'Segoe UI', 'MyanmarDoc', 'Myanmar Text', sans-serif;
    }}
    .doc-header h1 {{
      margin: 0 0 2px 0;
      font-size: 15pt;
      font-weight: 700;
      line-height: 1.25;
      color: #ffffff;
    }}
    .doc-header p {{
      margin: 0;
      font-size: 8.6pt;
      opacity: 0.94;
      font-family: 'Segoe UI', 'MyanmarDoc', 'Myanmar Text', sans-serif;
    }}
    .lang-pill {{
      display: inline-block;
      background: #edf5ff;
      color: #0043ce;
      border: 1px solid #bfdbfe;
      border-radius: 4px;
      padding: 2px 8px;
      font-size: 8pt;
      font-weight: 700;
      margin-bottom: 6px;
      font-family: 'Segoe UI', 'MyanmarDoc', 'Myanmar Text', sans-serif;
    }}
    .page-break {{
      page-break-before: always;
      break-before: page;
    }}
    .guide-section > p.text-muted {{
      color: #4b5563;
      margin: 0 0 7px 0;
      font-size: 8.9pt;
    }}
    .guide-my {{
      font-family: 'MyanmarDoc', 'Myanmar Text', 'Segoe UI', sans-serif;
      line-height: 1.62;
      font-size: 8.85pt;
    }}
    .guide-my strong {{
      font-weight: 700;
    }}
    h4 {{
      color: #0f62fe;
      font-size: 10.6pt;
      font-weight: 700;
      margin: 10px 0 5px 0;
      padding-bottom: 3px;
      border-bottom: 1.5px solid #dbeafe;
      break-after: avoid;
      page-break-after: avoid;
    }}
    h4 + p {{
      break-after: avoid;
      page-break-after: avoid;
    }}
    h5 {{
      color: #161616;
      font-size: 9.4pt;
      font-weight: 700;
      margin: 0 0 2.5px 0;
    }}
    p {{
      margin: 0 0 3.5px 0;
    }}
    ul {{
      margin: 2.5px 0 5px 0;
      padding-left: 17px;
    }}
    li {{
      margin-bottom: 2.5px;
      break-inside: avoid;
      page-break-inside: avoid;
    }}
    .guide-my li {{
      margin-bottom: 3px;
    }}
    .border.rounded {{
      background: #f8fafc;
      border: 1px solid #e2e8f0;
      border-left: 3.5px solid #0f62fe;
      border-radius: 5px;
      padding: 6px 10px;
      margin-bottom: 5.5px;
      break-inside: avoid;
      page-break-inside: avoid;
    }}
    .border.rounded ul {{
      margin-bottom: 0;
    }}
    code {{
      font-family: 'Consolas', 'Cascadia Mono', ui-monospace, monospace;
      font-size: 8.2pt;
      background: #eef2ff;
      color: #1e3a8a;
      padding: 0.5px 4px;
      border-radius: 3px;
      border: 1px solid #dbeafe;
    }}
    .doc-note {{
      margin-top: 6px;
      padding: 5px 9px;
      background: #f4f4f4;
      border-radius: 4px;
      font-size: 7.9pt;
      color: #525252;
      break-inside: avoid;
    }}
  </style>
</head>
<body>
  <header class="doc-header">
    <div class="doc-header-top">
      <span class="doc-brand">Parrot POS &middot; Accounting Module</span>
      <span class="doc-badge">{badge}</span>
    </div>
    <h1>{doc_title}</h1>
    <p>{subtitle}</p>
  </header>
  {''.join(sections)}
  <div class="doc-note">
    Note: Technical accounting terms, account codes, tab titles, and button labels remain in English in both guides to match the live Accounting interface.
  </div>
</body>
</html>
"""


def render_pdf(browser: Path, html_content: str, output_pdf: Path) -> None:
    output_pdf.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="accounting_guide_pdf_") as tmpdir:
        html_file = Path(tmpdir) / "guide.html"
        html_file.write_text(html_content, encoding="utf-8")
        cmd = [
            str(browser),
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-extensions",
            "--allow-file-access-from-files",
            "--no-pdf-header-footer",
            f"--print-to-pdf={output_pdf}",
            html_file.as_uri(),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0 or not output_pdf.is_file() or output_pdf.stat().st_size == 0:
            raise RuntimeError(
                f"PDF generation failed for {output_pdf.name} (code {result.returncode}): {result.stderr}"
            )


def main() -> None:
    en_html, my_html = extract_guide_panes()
    browser = find_browser()
    print(f"Using browser: {browser}")

    targets = [
        (
            OUT_DIR / "Parrot_Accounting_User_Guide_EN.pdf",
            dict(
                doc_title="Accounting Beginner Guide",
                subtitle="Complete reference for first-time setup, controls, all 9 Accounting tabs, and step-by-step example use cases.",
                badge="English",
                footer_label="Parrot POS — Accounting Beginner Guide (English)",
                en_html=en_html,
            ),
        ),
        (
            OUT_DIR / "Parrot_Accounting_User_Guide_MY.pdf",
            dict(
                doc_title="Accounting Beginner Guide (မြန်မာဘာသာ)",
                subtitle="Accounting စတင်သတ်မှတ်ခြင်း၊ Tab (၉) ခုလုံးနှင့် လက်တွေ့အသုံးပြုပုံ ဥပမာများ လမ်းညွှန် (Accounting terms in English)",
                badge="မြန်မာ (Burmese)",
                footer_label="Parrot POS — Accounting Beginner Guide (မြန်မာ)",
                my_html=my_html,
            ),
        ),
        (
            OUT_DIR / "Parrot_Accounting_User_Guide_EN_MY.pdf",
            dict(
                doc_title="Accounting Beginner Guide (English & မြန်မာ)",
                subtitle="Bilingual User Guide with step-by-step example use cases — English & Burmese (English accounting terms).",
                badge="English + မြန်မာ",
                footer_label="Parrot POS — Accounting Beginner Guide (English & မြန်မာ)",
                en_html=en_html,
                my_html=my_html,
            ),
        ),
    ]

    for output_path, kwargs in targets:
        html_doc = build_document_html(**kwargs)
        render_pdf(browser, html_doc, output_path)
        print(f"Generated {output_path.name} ({output_path.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
