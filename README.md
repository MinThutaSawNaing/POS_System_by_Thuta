# 🦜 Parrot POS

Professional, full-featured **Point of Sale (POS)** system built with **Flask** for retail and small business operations.

Parrot POS helps teams run day-to-day store workflows from one dashboard: product management, checkout, inventory, promotions, sales reporting, customer/supplier records, debt management, barcode labels, role-based user access, and an intelligent AI assistant.

Managers and owners can hide the floating AI chat avatar in **Settings → AI assistant → Floating AI chat avatar**. Choose **On** or **Off**, then click **Save avatar preference**. This preference applies to the signed-in user on the current browser, persists after refresh, and does not delete chat history. Return to the same setting to show the avatar again.

## Optional email two-step login

Configure Resend SMTP in **Settings → Email** (host, port, user, SMTP password/API key, and sender), then use **Users → Add email** to opt individual users in. Email linking and unlinking are managed in Users only. Password-only login stays unchanged until an email is verified; unlinking requires the account password and an inbox code.

See [setup, security controls, and recovery notes](docs/email-two-factor.md) before enabling this on production accounts.

---

## ✨ Highlights

- **Modern POS Interface**
  - Fast product search and cart workflow
  - Category buttons for quick browsing and one-tap Receipts/Reset shortcuts
  - Stock badges turn green (>10), yellow (5-10), orange (1-4) and bright red (out) so low shelves are obvious
  - Managers can view customer purchase history in the Customers tab
  - Product and cart panels resize by dragging the divider between them (remembered per device)
  - Sale History has a Back to POS button for returning to checkout
  - Keyboard shortcuts: `F2` focuses the scan box, `Esc` clears the search and category filter
  - Multiple payment methods
  - Cash received and refund/change support

- **Automatic Offline Checkout**
  - Detects central-server outages even when Wi-Fi still appears connected; no manual offline checkbox
  - Saves eligible cash sales and receipts on the current device, scoped to the original user and branch
  - Automatically uploads saved sales when the server is reachable again
  - Safely retries uncertain checkouts with the original sale ID, basket and tender, preventing duplicate sales and stock deductions
  - Uses retry backoff instead of repeatedly submitting failed requests; stock/price conflicts, permission denials and damaged records require attention
  - Uncluttered POS checkout, with saved-sale status, receipt printing and record downloads under **Sales History → Manager help / saved sales**
  - Offline operation requires an already-open, signed-in POS screen and a previously cached branch catalogue; offline login/reload is not supported
  - While offline (including a detected POS-server outage), reload shortcuts are blocked and leaving/reloading requests the browser's confirmation warning. Keep the screen open: browsers may ignore that warning, especially on mobile, and cannot guarantee that toolbar refresh or closing is blocked. Normal online refresh remains available.
  - Loaded tabs keep their content while offline rather than reload solely because a cache timer expired. Online tabs refresh after their freshness window, relevant edits, or an explicit Refresh.
  - New offline sales are **cash only**, without coupons, delivery, debt, card/mobile or split payments
  - POS automatically saves visited product pages, search results and product details for offline cart additions, name/SKU search and barcode scanning. This is a bounded, partial snapshot (up to 2,000 recently loaded products), not a download of the entire branch catalogue. Load required products while online; products never loaded on this device are unavailable offline. New catalogue products still require the server.

- **Configurable Business Settings**
  - POS branding support
  - Currency switching between:
    - Dollar (`$`)
    - Myanmar Kyat (`MMK`)
    - Thai Baht (`THB`)
  - Currency display format uses **suffix style** (e.g., `100$`, `100MMK`, `100THB`)

- **Inventory & Product Management**
  - Product CRUD with photo upload and preview
  - Barcode support with printable labels
  - Optional SKU stock codes, separate from barcodes, with branch-scoped uniqueness, search, imports and exports
  - Cost, category, tax rate, stock control
  - Centralized category management with color coding
  - Per-product MOQ (minimum stock level) with a dashboard reminder panel, once-a-day email alerts to branch managers and the boss, and a Settings -> Inventory bulk editor for one, many, or all products with sales-based smart suggestions
  - [Previewed Excel product imports](docs/product-excel-import.md) with column matching and explicit duplicate handling
  - Multi-select in the Products tab: tick rows (the selection survives paging) and print labels, export just the selected products, move them to one category, or delete them together

- **Sales, Analytics & Reporting**
  - Transaction history and sale details
  - Dashboard metrics and charts
  - Date-range reporting with export support (Excel, PDF)
  - Printable receipts and barcode labels
  - Professional stock and purchase order reports (branded PDF and Excel downloads)
  - Sales trends analysis

- **Append-Only System Logs**
  - Automatically records committed sales, returns/exchanges, stock movements, and administrative changes
  - Captures the operator, branch, time, affected record, request path, and field-level before/after values
  - Redacts passwords, API keys, tokens, receipt snapshots, and other sensitive payloads
  - Manager/boss-only Logs tab grouped by Asia/Yangon business day, with search, category/action/actor/date filters, and pagination
  - Downloads up to 10,000 matching events as a UTF-8 TXT file; larger exports require narrower filters
  - Displays up to 30 events per page inside a scrollable card; additional rows are fetched only when another page is requested
  - Stores redacted before/after details as compact compressed payloads to reduce long-term disk growth

- **Business Modules**
  - Delivery dispatch, manual carrier tracking, private photo/signature proof, attempt history, retries, manager/owner soft deletion, and separate COD reconciliation; see [delivery operations](docs/delivery-operations.md)
  - Promotions (fixed and percentage discounts)
  - Customer management
  - Debt & payment tracking with aging analysis
  - Supplier management with price agreements
  - Purchase order system (create, approve, cancel); use **Select Multiple Products** to search, tick products across searches, and add them together with editable quantities and costs
  - Warehouse inventory management with transfers; tick products across pages and use **Transfer Selected** to review quantities and transfer them to one branch
  - User roles (`boss`, `manager`, `accounting`, `cashier`)

- **Multi-Branch Support**
  - Manage multiple store locations from a single system
  - Complete data isolation between branches (products, sales, customers, etc.)
  - Easy branch switching via Settings
  - Default branch configuration with automatic fallback
  - Branch-specific reporting and analytics

- **Dynamic Units of Measurement**
  - Per-product units (grams, kilograms, pounds, liters, units, ...)
  - Editable conversion relationships between units of the same type (1 kg = 1000 g)
  - Managed in Settings → Units of Measurement, with a quick converter
  - Unit symbols shown on product lists, POS cards and the sale cart

- **AI Agent Assistant (Loli)**
  - Branch-aware natural language operations queries
  - Inventory, procurement, warehouse, sales, customer, debt, delivery, promotion, and return summaries
  - Smart reorder recommendations and sales trend analysis
  - Secure Markdown-formatted responses backed by live database data

### Working with SKUs

In **Products**, enter an optional SKU when adding or editing a product, for
example `TSH-BLK-M-001`. Keep leading zeros by treating codes as text. Leave the
field blank if the product does not need a SKU. Nonblank SKUs are unique within
each branch (case-insensitive); barcode scanning remains a separate feature.

Managers and owners can ask Loli to work with SKU identifiers, for example:

- "Show stock for SKU TSH-BLK-M-001."
- "Change the selling price of SKU TSH-BLK-M-001 to 25."
- "Set the SKU of product 42 to TSH-BLK-M-001."

The assistant resolves the exact SKU to a product before acting. Its normal
permissions and approval rules still apply. Select the intended branch first;
do not assume a SKU identifies the same product across different branches.

- **Windows Setup Script**
  - `SetupTheSoftware.bat` creates a virtual environment and installs dependencies

---

### Sales statements and Excel workbooks

In **Reports**, select the date range and branch scope, then choose **Generate report**.
The statement shows sales, tax, checkout change, transaction counts, payment allocations,
and the five most recent transactions. Amounts use the configured business currency.

Managers and bosses can choose **Download Excel** to export all matching transactions,
not just the five-row preview. The workbook includes **Sales Register**, **Daily Summary**,
**Payment Summary**, and **Report Info** sheets, with numeric amounts, totals, frozen
headers, filters, and landscape print formatting. Report Info records the business,
reporting period, branch scope, currency, and generation details.

**Change given** is cash returned at checkout, not a merchandise-return refund, and
is not deducted from sales. Use **Returns & Exchanges** for return settlement reporting.

---

## 📏 Units of Measurement

Products can be counted in any unit — pieces, grams, kilograms, pounds, liters, meters, or custom units you define yourself.

- **Settings → Units of Measurement** lists every unit with its type, its relationship to the group's base unit (e.g. `1 kg = 1000 g`), how many products use it, and its active status. Managers can add, edit, deactivate or delete units there (deleting is blocked while products or other units still reference the unit).
- Every unit belongs to a **type group** (`count`, `weight`, `volume`, `length`, `custom`). One unit per group is the **base unit** (factor 1); all others store a conversion factor to it, so any two units of the same group convert through the base. Weight (g/kg/lb/oz), volume (ml/l), count (unit/pair/dozen) and length (m/cm/ft/in) defaults are seeded on first startup.
- The **Quick Convert** widget in the same card converts any related pair (e.g. 2 kg → 2000 g) via `GET /api/units/convert`.
- The **Add/Edit Product** forms have a Unit dropdown; the chosen symbol is displayed in the products table, on POS product cards (`Stock: 5 kg`) and on cart lines.

Unit API: `GET/POST /api/units`, `PUT/DELETE /api/units/<id>` (writes are manager-only), `GET /api/units/convert?from_id=&to_id=&quantity=`.

---

## 🤖 AI Agent Assistant (Loli)

Parrot POS features an intelligent AI assistant named **Loli** that helps manage inventory, procurement, and business operations through natural language conversations.

Loli always answers from the **currently active branch**. It uses read-only live-data tools, so it can summarize operations accurately without creating or changing records.

### AI Agent Capabilities

The AI assistant can help with:

- **Inventory Management**
  - Check stock levels for all products
  - Identify low stock and out-of-stock items
  - Get product details and information
  - Receive automated reorder suggestions

- **Purchase Orders**
  - Create new purchase orders from suppliers
  - Approve or cancel pending orders
  - View purchase order history and status

- **Supplier Management**
  - List all suppliers with contact information
  - Get supplier details and price agreements
  - Compare supplier pricing

- **Warehouse Operations**
  - Check warehouse inventory levels
  - Create warehouse-to-store transfers
  - Manage unstocked items

- **Sales Analysis**
  - View sales trends over time
  - Identify top-selling products
  - Analyze revenue performance

- **Customers, Debts & Deliveries**
  - Find customers and outstanding balances
  - Review overdue debt and aging status
  - Check delivery stages, priorities, and open delivery work
  - Update manual carrier details, record attempts/retries and COD reconciliation, inspect proof metadata, and confirm safe delivery deletion; actual photos/signatures are captured through the delivery dialog

- **Promotions, Categories & Returns**
  - Review active, upcoming, and expired promotions
  - Summarize categories and product coverage
  - Review recent returns and exchanges

### How to Use the AI Agent

1. Log in to the POS dashboard
2. Click the **AI Assistant** widget in the bottom-right corner
3. Type your question or command in natural language

**Example queries:**
- "Check low stock items"
- "Show me sales trends for last 30 days"
- "Create a purchase order for supplier ABC"
- "What products need reordering?"
- "Show inventory status"
- "Transfer 50 units of Product X from warehouse"
- "Which customer debts are overdue?"
- "Show urgent deliveries"
- "What promotions are active?"
- "What branch am I working in?"

### AI Agent Features

- **Smart Tool Selection**: Automatically selects the right tools based on your query
- **Multi-step Tasks**: Handles complex workflows like "check low stock and create purchase orders"
- **No Invented Data**: Data questions are always answered from live database results. If the AI does not call a tool, Loli retries with forced tool calling and falls back to built-in real-data lookups before answering — it never shows guessed figures.
- **Fallback Handling**: Even if the AI service is unavailable, built-in fallback logic ensures core queries still work
- **Conversation History**: Maintains context across multiple questions
- **Real-time Data**: Always works with live database information
- **Branch Awareness**: Operational results are scoped to the currently selected branch
- **Professional Answers**: Supports safe Markdown headings, lists, code, and tables in Loli responses
- **Registered Tools Only**: Loli can call only the tool schemas it was offered. If it invents a tool name, an undocumented argument, or unparseable arguments, the call is rejected before any database code runs, Loli is told exactly which tools exist, and it gets one chance to correct itself. A hallucinated call never produces an answer, and every rejected call still receives a tool result so the conversation sent upstream stays valid.
- **Always-on memory (`#remember`)**: Type `#remember <detail>` in chat to store a private memory. Loli reads always-on memories at the start of every turn — not only when your message happens to share keywords with it. Use `#memory` to list them (with ids) and `#forget <id>` to remove one. These commands are deterministic: no model call is made, so a save confirmation always reflects what the backend actually stored. The **AI Memory** tab in the sidebar shows everything Loli remembers, marks always-on entries, lets you add or forget memories, and repeats the command reference in-app.

### AI Agent Configuration

The AI agent uses the **DeepSeek Official Platform** (`https://api.deepseek.com`, defaulting to `deepseek-flash` with native Thinking Mode enabled) for natural language processing. To configure:

1. Go to **Settings** in the dashboard (or set `DEEPSEEK_API_KEY` in `.env`)
2. Enter your DeepSeek API key from `platform.deepseek.com/api_keys` in the AI Agent section
3. Save settings

> **Model & thinking override**: Set `AI_MODEL=deepseek-flash` (default, powered by DeepSeek-V4.1-Flash) or `AI_MODEL=deepseek-v4-pro` (flagship DeepSeek-V4-Pro). Control Thinking Mode depth with `AI_REASONING_EFFORT` (`none`, `low`, `high` [default], or `max`). You can also set `AI_BASE_URL` to point the assistant at any other OpenAI-compatible endpoint.

> **Note**: The AI agent works with real database data and can perform actual operations like creating purchase orders. Always verify important actions.

> **Security**: The API key is encrypted at rest using your `SECRET_KEY` before it is stored in the database — it is never saved in plaintext. On startup any legacy plaintext key is automatically re-encrypted. If you suspect your key was exposed (for example in a repository or backup), rotate it in your DeepSeek account (`platform.deepseek.com`) and re-enter the new key in Settings. If `SECRET_KEY` ever changes, stored credentials become undecryptable and must be re-entered.

### Optional Loli long-term memory

Loli can use embedded [Mem0 OSS](https://github.com/mem0ai/mem0) long-term memory for approved user preferences and branch-specific aliases. Memory is disabled by default. It is private by user and branch, auditable, and never stores passwords, API keys, payment data, customer contact data, or raw business results.

Regardless of whether Mem0 is configured, the local SQLite memory registry stays available, so `#remember`, `#memory`, and `#forget` work out of the box. Memories saved with `#remember` are marked *always on* (up to 12 injected per turn, bounded in characters) and are re-read on every turn. Memories saved from the **Saved memories** panel stay query-relevant recall, which the API can also mark as always-on with `{"always": true}`.

To add semantic recall on top of the registry, run a local Ollama instance with `llama3.2` and `nomic-embed-text`, then configure `AI_MEMORY_ENABLED=true` and the local-only `AI_MEMORY_MEM0_CONFIG` example in `.env.example`. The memory vector data persists under the existing `/app/instance` volume. If Mem0 or the local models are unavailable, normal Loli chat continues without semantic recall and always-on memory keeps working from the registry.

---

## 🏢 Multi-Branch Support

Parrot POS supports managing multiple store locations from a single installation. Each branch has complete data isolation while sharing the same system configuration.

### Features

- **Branch-scoped operations**: Products, categories, sales, returns, customers, debts, deliveries, and promotions follow the active branch. Suppliers, purchases, and the warehouse are shared across branches.
- **Easy Branch Switching**: Save the branch in Settings to reload the dashboard with that branch's data
- **Branch-specific receipt templates**: Each branch can save its own receipt branding, logo, MMQR image, receipt paper size, and barcode label geometry. Select a branch in Settings → Store profile before editing Receipt & branding or Printing.
- **Default Branch**: Set a default branch for automatic selection on login
- **Session Persistence**: Selected branch is maintained across page navigations
- **Branch Indicators**: Visual indicators show the current active branch in every section
- **Safe warehouse transfers**: Physical barcodes are preserved across branches; same-name products are never silently merged. Retrying the same transfer request uses an idempotency key to avoid moving stock twice.
- **Protected branch switching**: Unsaved carts, staged branding changes and edited forms require confirmation before switching. Queued offline sales remain saved under their original branch; return to that branch to sync them.

### How to Use

1. **Switch Branches**:
   - Go to **Settings** in the dashboard
   - Find the **Branch Selection** section at the top
   - Select your desired branch from the dropdown
   - Click **Save Branch**; the dashboard reloads with that branch's operational data

2. **Set Default Branch** (Manager only):
   - Navigate to **Branches** section
   - Click the star icon next to the desired branch
   - This branch will be automatically selected on future logins

3. **Manage Branches** (Manager only):
   - Create new branches with unique codes
   - Activate/deactivate branches as needed
   - View branch-specific reports and analytics

### Database Architecture

- Single database with `branch_id` foreign keys on all relevant tables
- Automatic filtering by current branch for all API endpoints
- Migration support for existing data (assigns to default branch)

---

## 🧱 Tech Stack

- **Backend:** Python, Flask
- **Database:** SQLite + SQLAlchemy
- **Frontend:** HTML, Bootstrap 5, Vanilla JavaScript
- **Reporting & Documents:** ReportLab, Pandas, XlsxWriter

---

## Project Structure

```text
POS_System_by_Thuta/
├── app.py                    # Main Flask application
├── ai_agent.py               # AI Agent core module
├── agent_orchestrator.py     # AI Agent orchestration and tool management
├── ai_tools.py               # AI Agent database tools
├── ai_tool_guard.py          # Rejects invented tools/arguments before execution
├── ai_memory_service.py      # Optional Mem0 + SQLite always-on memory layer
├── receipt.py                # Thermal receipt snapshots and paper profiles
├── reports.py                # Professional PDF/Excel report builders
├── requirements.txt
├── Dockerfile
├── compose.yaml              # Resource-limited VPS deployment
├── .env.example              # Safe environment template (copy to .env)
├── .dockerignore
├── SetupTheSoftware.bat      # Windows automated setup
├── templates/
│   ├── login.html
│   ├── dashboard.html        # Main dashboard with all modules
│   └── ai_agent_widget.html  # AI assistant chat interface
├── public/
│   └── photos/               # Static assets (logo, icons)
├── uploads/
│   └── products/             # Product photo uploads
├── instance/
│   └── pos.db                # SQLite database
└── README.md
```

---

## ⚙️ Quick Start

### 1) Clone the repository

```bash
git clone https://github.com/MinThutaSawNaing/POS_System_by_Thuta.git
cd POS_System_by_Thuta
```

### 2) Create and activate a virtual environment

```bash
python -m venv .venv
```

**Windows (PowerShell):**

```powershell
.\.venv\Scripts\Activate.ps1
```

### 3) Install dependencies

```bash
pip install -r requirements.txt
```

### 4) Run the application

```bash
python app.py
```

Application URL:

```text
http://127.0.0.1:8888
```

---

## ðŸªŸ Windows Automated Setup

For new Windows machines, you can run the setup script to create the virtual environment and install dependencies:

```bat
SetupTheSoftware.bat
```

After it completes, run:

```bat
.\.venv\Scripts\python.exe app.py
```

---

## 🐳 Docker Deployment (Resource-Limited VPS)

Docker containers have no CPU or memory limit by default. For a VPS, the recommended deployment is `compose.yaml`, which applies conservative limits while keeping the SQLite database and uploads persistent.

### Default resource profile

| Resource | Limit | Notes |
| --- | ---: | --- |
| CPU | `0.75` CPU | The container can use at most 75% of one CPU core. |
| Memory | `768 MiB` | Hard limit; Docker may restart the app if it exceeds this limit. |
| Memory reservation | `384 MiB` | Soft target used when the host is under memory pressure. |
| Memory + swap | `1 GiB` | Allows a small swap buffer instead of unlimited swap usage. |
| Processes/threads | `128` PIDs | Protects the host from process/thread exhaustion. |
| Application workers | `2` threads | Conservative Waitress concurrency for SQLite and small VPS hosts. |
| Temporary storage | `64 MiB` | `/tmp` is a size-limited in-memory filesystem. |
| Container logs | `3 × 10 MiB` | Log rotation prevents Docker logs from filling the VPS disk. |

The `768 MiB` memory limit leaves room for legitimate temporary spikes from Pandas, Excel exports, and PDF generation. If Docker reports OOM kills during large exports, increase it to `1g` rather than disabling the limit.

### Recommended: Docker Compose

Requirements: Docker Engine with the Compose plugin (`docker compose version`).

1. Create the environment file and generate a persistent session secret:

```bash
cp .env.example .env
SECRET=$(python3 -c "import secrets; print(secrets.token_hex(32))")
sed -i "s|^SECRET_KEY=.*|SECRET_KEY=${SECRET}|" .env
chmod 600 .env
```

Do not commit `.env`. Keep the same `SECRET_KEY` across restarts; changing it signs out all existing sessions.

2. Build and start the service:

```bash
docker compose up -d --build
docker compose ps
docker compose logs --tail=100 app
```

3. Verify it:

```bash
curl --fail http://127.0.0.1:8888/healthz
docker stats parrot-pos --no-stream
docker inspect parrot-pos --format '{{.State.Health.Status}}'
```

By default, `POS_BIND_ADDRESS=127.0.0.1`, so the application is reachable only from the VPS itself. This is recommended when Nginx, Caddy, or Cloudflare Tunnel is the public entry point. Set `POS_BIND_ADDRESS=0.0.0.0` in `.env` only if port `8888` must be exposed directly, and restrict it with the VPS firewall.

Application URL from the VPS itself:

```text
http://127.0.0.1:8888
```

### Alternative: resource-limited `docker run`

Build the image:

```bash
docker build -t parrot-pos:latest .
docker volume create parrot-pos-instance
docker volume create parrot-pos-uploads
```

Run it with limits equivalent to the Compose profile:

```bash
docker run -d \
  --name parrot-pos \
  --restart unless-stopped \
  --init \
  --cpus="0.75" \
  --memory="768m" \
  --memory-reservation="384m" \
  --memory-swap="1g" \
  --pids-limit=128 \
  --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=64m,mode=1777 \
  --security-opt no-new-privileges=true \
  --cap-drop ALL \
  --log-driver json-file \
  --log-opt max-size=10m \
  --log-opt max-file=3 \
  -p 127.0.0.1:8888:8888 \
  --env-file .env \
  -v parrot-pos-instance:/app/instance \
  -v parrot-pos-uploads:/app/uploads \
  parrot-pos:latest
```

Named volumes are recommended because the image runs as non-root UID/GID `10001`. If you prefer Linux bind mounts, create and assign them first:

```bash
mkdir -p instance uploads/products
sudo chown -R 10001:10001 instance uploads
```

On Windows, use Docker Compose rather than the Linux `docker run` example; Compose handles path and command differences more reliably.

### Operations

View status, resource usage, health, and logs:

```bash
docker compose ps
docker stats parrot-pos
docker inspect parrot-pos --format 'health={{.State.Health.Status}} oom={{.State.OOMKilled}} restarts={{.RestartCount}}'
docker compose logs -f --tail=100 app
```

Restart or stop without deleting persistent data:

```bash
docker compose restart app
docker compose down
```

Update to the latest source and rebuild:

```bash
git pull --ff-only
docker compose up -d --build
docker image prune -f
```

Back up the named volumes before an update:

```bash
mkdir -p backups
docker compose stop app
docker run --rm -v parrot-pos_pos_instance:/data:ro -v "${PWD}/backups:/backup" alpine sh -c 'tar czf /backup/instance-$(date +%Y%m%d-%H%M%S).tgz -C /data .'
docker run --rm -v parrot-pos_pos_uploads:/data:ro -v "${PWD}/backups:/backup" alpine sh -c 'tar czf /backup/uploads-$(date +%Y%m%d-%H%M%S).tgz -C /data .'
docker compose start app
```

Stopping the app briefly ensures the SQLite backup is consistent. Compose prefixes named volumes with the project name (`parrot-pos`), producing `parrot-pos_pos_instance` and `parrot-pos_pos_uploads`. Confirm names with `docker volume ls` before backup or restore. The manager database-backup function in the dashboard is an alternative that does not require downtime.

Remove the containers **and all persistent POS data** only when you intentionally want a full reset:

```bash
docker compose down --volumes
```

> Warning: `--volumes` permanently deletes the SQLite database and uploaded product images.

---

## 🔐 Default Access

An admin account is auto-created if missing:

- **Username:** `admin`
- **Password:** `admin123`
- **Role:** `manager`

> ⚠️ Security note: For deployment, change default credentials and secret configuration immediately.

---

## 🛠 Operational Notes

- Database initialization runs automatically at startup.
- Uploaded product images are stored under `uploads/products/`.
- Existing databases are migrated automatically for compatible schema updates.
- The AI agent requires an API key to be configured in Settings for full functionality.
- Barcode labels can be printed directly from the product management interface.
- In **Purchases**, create and approve a PO, verify and record the delivery as Goods Received (GRN), then create the matching Purchase Invoice.
- Debt management includes aging analysis (0-30, 31-60, 61-90, 90+ days).
- Warehouse transfers automatically update main stock levels when confirmed.
- Operational records are branch-specific; suppliers, purchasing and warehouse stock are shared manager workflows. Ensure you're on the correct branch before making changes.
- First branch is auto-created on initial setup; additional branches can be added from the Branches section.

---

## 📦 Key Modules

### Purchase Order System
- Create purchase orders from suppliers
- Multi-item support with automatic total calculation
- Shared purchase register across branches; the creation form can select catalog products from every branch
- Approval workflow with status tracking
- Record one GRN per accepted delivery batch; partial receipts update warehouse stock but must be completed before invoicing
- Record one matched supplier invoice per fully received PO, without creating a payment or posting stock again
- Print the individual PO only after its supplier invoice is recorded. The PDF includes the invoice reference, order and supplier details, line items, and totals. It is still a purchase order, not an invoice.
- Cancel unreceived orders with reason logging; orders linked to a GRN or invoice are protected from hard deletion
- Download the filtered register as a branded PDF or Excel workbook (Excel adds a line-item sheet)

### Warehouse Management
- One shared warehouse stock list and summary for every branch
- Transfer warehouse items to a selected branch's product stock
- Manage unstocked products
- Batch transfer operations
- Download the current stock list (PDF/Excel) with stock value totals and low-stock KPIs

### Professional Reporting
- Shared report builders in `reports.py`: letterhead, KPI summary, striped tables, totals and page numbers
- `GET /api/warehouse/export?format=pdf|xlsx` — stock list honouring the tab's search and low-stock filters
- `GET /api/purchase_orders/export?format=pdf|xlsx` — PO register honouring search, status, supplier and date filters
- Manager-only and consistent with the rows shown in each tab; warehouse and purchase order exports include all branches

### Returns & Exchanges
- Dedicated **Returns** tab with refund/settlement KPIs, date range (defaults to today, with Today/This month/All time presets), type and search filters, and branch scope
- `GET /api/returns_exchanges?start&end&mode&q&page&per_page` — branch-scoped, paginated list plus KPI `summary`
- `GET /api/returns_exchanges/export?format=pdf|xlsx` — returns & exchanges register honouring the tab's filters
- `GET /api/returns_exchanges/<workflow_id>/print` — thermal receipt (58/80 mm) for a return or exchange, showing returned items, new items, net, refund and amount collected
- Sales History rows link straight to the tab for that transaction; branch-scoped and available to every role

### Debt Management
- Customer debt tracking with payment history
- Aging analysis reports
- Bulk payment processing
- Automated payment reminders

### Category Management
- Centralized category system for products and suppliers
- Categories are managed per active branch; separate branches may use the same category name
- Product categories remain branch-specific; shared supplier category choices include categories from every branch
- Color-coded categories for visual organization
- Nested categories at any depth (for example Electronics → iOS → iPhones → iPhone 17 Pro Max); products can be assigned to any level
- Category buttons in the POS drill down: top-level shelves first, tap one to see its subcategories, and keep tapping to go deeper
- Tapping a shelf filters the grid to that shelf and everything beneath it; tapping anywhere else keeps the filter and level in place, and breadcrumbs go back up
- A category cannot be deleted while anything still sits beneath it, and it can never be moved under itself or one of its own subcategories
- Automatic synchronization across the system

### Supplier Management
- Supplier profiles with contact information
- Price agreements per product
- Quality rating tracking
- Purchase history per supplier

---

## Using automatic offline checkout

1. While connected, sign in, select the branch and load its product catalogue. Keep that POS screen open during an outage.
2. Press **Complete Sale** as usual. The software checks the central server and automatically saves an eligible cash checkout on the device if the server is unreachable.
3. Keep the same browser profile, user and branch available. Saved sales upload automatically when connectivity returns. Uncertain attempts retry with the exact original checkout, with a delay increasing from one to five minutes.
4. If a sale needs attention, open **Sales History → Manager help / saved sales** to inspect its receipt and errors or download the saved records for reconciliation. Never collect payment again or create another sale to replace an uncertain checkout.

An offline receipt is **provisional**: it does not reserve central stock or prove
server acceptance. Upload checks stock, prices, tax and the expected total; genuine
conflicts are not silently repriced or forced through. Browser storage is not an
off-device backup: **do not clear site data**, discard the device or switch browser
profiles before saved sales are reconciled. Manual retry records a manager-review
acknowledgement; entering a manager name is not an authenticated manager approval.

This remains a **one-central-server** system, not independent branch databases or
fully standalone offline software. See [Offline checkout recovery](docs/offline-checkout-recovery.md)
for the complete policy, limitations and recovery procedure.

## Testing and safe upgrades

For the one-central-server, cash-only browser outbox policy and safe retry/rollback
procedures, see [Offline checkout recovery](docs/offline-checkout-recovery.md).

Install the application requirements and `pytest`; Node.js is needed for the
executed dashboard JavaScript regressions. Run the complete suite without
touching the working database, uploaded files or deployment secrets:

```bash
python run_tests.py
```

Specific modules can be passed as pytest arguments, for example:

```bash
python run_tests.py -q test_branch_stabilization.py test_branch_switch_javascript.py test_ai_shared_workflows.py
```

Before upgrading an existing installation, read `MIGRATION_NOTES.md`. Use
`python backup_database.py --database instance/pos.db --output /safe/path/pos-backup.db`
to create a verified, WAL-aware backup without importing the application.
Back up uploads separately and rehearse the upgrade/restart on a staging copy.
The production workflow runs tests before deploying pushes to `main`.

## Maintainer

**Min Thuta Saw Naing**
GitHub: [@MinThutaSawNaing](https://github.com/MinThutaSawNaing)
Phone: +95 977 144 320

---

## 📄 License

This project is available for learning, customization, and business adaptation.
