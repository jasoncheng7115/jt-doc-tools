[繁體中文](README.md) ｜ **English** ｜ [日本語](README_ja.md) ｜ [ไทย](README_th.md)

# Jason Tools Document Toolbox v1.18.4

> ### ⚠ Installed with git before 2026-09-13? Run one command before this upgrade
>
> The project's git history was rewritten on 2026-09-13 (to remove a piece of data that should never have been committed), so every tag now points at a
> new commit. **An older `jtdt update` fails at the `git fetch --tags` step with
> `would clobber existing tag`**, reporting only `git fetch failed` —
> nothing points at the tags as the cause. Run this once and it is fixed for good:
>
> ```bash
> # Linux / macOS
> sudo git -C /opt/jt-doc-tools fetch --tags --force origin
> # Windows (run PowerShell as Administrator)
> git -C "C:\Program Files\jt-doc-tools" fetch --tags --force origin
> ```
>
> **That `-C` is upper case.** Typing `git -c /opt/jt-doc-tools/ …` instead gives you
> 「`fatal: not a git repository (or any of the parent directories): .git`」
> — a lower-case `-c` is the **config** flag (`-c key=value`), so git never changes into that directory
> and looks for `.git` where you are standing instead. The message **reads as though the install were not a git checkout,
> when in fact one letter was mistyped** (reported by a customer on 2026-09-14).
>
> `jtdt update` then works as usual. **Unaffected**: tarball installs, the Windows installer,
> and anything installed after 2026-09-13. Fixed from v1.15.43 onwards.

> An integrated PDF / Office document platform. 55 tools cover **form filling and stamping**, **watermarks**, **merge / split / rotate / reorder**, **format conversion**, **scan stitching**, **de-identification**, **word counts**, **annotation handling**, **diffing**, **sentence translation**, **list processing**, **e-invoice processing**, **VAT lookup**, **a page editor**, **encryption / decryption** and more.
>
> Enterprise features: **local / LDAP / AD multi-realm authentication**, **single sign-on** (OIDC + SAML, ready for M365 / Google / Keycloak), **RBAC roles and permissions**, **audit log**, **SIEM forwarding** (syslog / CEF / GELF), **font management**, **user workspace**, **seal requests (stamped by the custodian after approval)**, **background jobs with completion notices**, a **REST API** and **MCP (lets Claude Code / Codex / OpenCode call the non-LLM tools; AI stamping needs each seal approved and can require the owner's confirmation)**.
>
> **No cloud; your data stays with you.** Runs on Linux, macOS and Windows, either standalone or as an internal server for a whole team.

Full introduction site: <https://jasoncheng7115.github.io/jt-doc-tools/index-en.html>

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
[![CodeQL](https://github.com/jasoncheng7115/jt-doc-tools/actions/workflows/codeql.yml/badge.svg?branch=main)](https://github.com/jasoncheng7115/jt-doc-tools/actions/workflows/codeql.yml)
[![OWASP Top 10 (2025)](https://img.shields.io/badge/OWASP%20Top%2010%20(2025)-A01--A10%20covered-success?logo=owasp)](SECURITY.md)
[![Tests](https://img.shields.io/badge/pytest-9225%20passed-brightgreen?logo=pytest)](tests/)
[![Dependabot](https://img.shields.io/badge/Dependabot-enabled-success?logo=dependabot)](.github/dependabot.yml)
[![Python](https://img.shields.io/badge/python-3.12+-blue?logo=python&logoColor=white)](pyproject.toml)
[![Platforms](https://img.shields.io/badge/platforms-Linux%20%7C%20macOS%20%7C%20Windows-lightgrey)](INSTALL.md)

---

## One-line install

### System requirements

| Item | Minimum | Recommended |
|---|---|---|
| Operating system | Ubuntu 20.04+ / Debian 11+ / macOS 12+ / Windows 10 1809+ | any current release |
| Disk | **12 GB** for the machine / VM / container (minimum) | **20 GB+** (leaving room for the data directory) |
| Memory | 2 GB free | 4 GB+ |
| CPU | x86_64 / arm64 (Apple Silicon and Windows 11 ARM both work) | 4 cores+ |
| Network | Internet access to GitHub / PyPI during installation (offline afterwards) | — |
| Python | 3.11+ (the installer sets up its own Python 3.12 in the install directory, so a host with only 3.10 works too) | — |

> **Why 12 GB and not the 5; 8 GB it looks like it needs**:
> - **Base OS**: a minimal Debian / Ubuntu is about 1.5; 2 GB; other distributions or a desktop are larger.
> - **Install-time peak of about 6; 8 GB**: cached.deb packages (~1 GB, OxOffice / LibreOffice dependencies) plus the uv wheel cache (~1; 2 GB; PyTorch alone is 700 MB) plus unpacking. The install script runs `apt-get clean` and `uv cache clean` to release it afterwards, but **during the peak** that space really is needed.
> - **About 3 GB once installed**: the Python environment (~1.5 GB including PyTorch / EasyOCR, the main OCR engine) plus tesseract trained data (~80 MB: chi_tra fast+best plus eng) plus OxOffice/LibreOffice (~1 GB). EasyOCR downloads another ~150 MB of models the first time OCR runs.
> - **The data directory grows**: uploaded files, audit records and history accumulate. If disk is tight, install elsewhere with `JTDT_DATA_DIR=/mnt/big-disk/jtdt curl ... | sudo -E bash`.
>
> **Sizing a container or VM**: 12 GB is the floor that will succeed (2 GB OS + 8 GB peak + 2 GB headroom); give it at least 20 GB for real use so it does not fill up three months later. **An 8 GB container will not fit** (a customer has already hit this).

### The command

**Linux / macOS**:
```bash
curl -fsSL https://raw.githubusercontent.com/jasoncheng7115/jt-doc-tools/main/install.sh | sudo bash
```

**Windows 10 / 11; double-click installer (recommended, no PowerShell needed)**:

Download from [GitHub Releases](https://github.com/jasoncheng7115/jt-doc-tools/releases/latest)
`jt-doc-tools-x.y.z-setup.exe` and double-click it. The wizard is in Traditional Chinese and includes an uninstaller.

> **An older version number in the filename does not matter.** The installer is only a bootstrapper (about 6 MB);
> the code itself is **downloaded from GitHub at install time**, so whichever .exe you have,
> you end up on the latest version. The installer itself is only re-released when the install flow changes.

**Windows 10 / 11; one PowerShell command** (run as Administrator):
```powershell
$f="$env:TEMP\jtdt-install.ps1"; try { Invoke-WebRequest 'https://raw.githubusercontent.com/jasoncheng7115/jt-doc-tools/main/install.ps1' -OutFile $f -UseBasicParsing -TimeoutSec 15 -ErrorAction Stop; powershell -NoProfile -ExecutionPolicy Bypass -File $f } catch { Write-Host "[X] 下載安裝腳本失敗：$($_.Exception.Message)" -ForegroundColor Red }; Read-Host '按 Enter 關閉'
```

When it finishes, open **<http://127.0.0.1:8765/>** in a browser.

> Installation takes about 5; 15 minutes (PyTorch's 700 MB is the bulk of it, depending on your connection). On a slow link, run it inside `screen` or `tmux` so a dropout does not interrupt it.

Detailed installation notes are in **[INSTALL.md](INSTALL.md)** (required tools, platform differences, uninstalling).

> **Code signing**: Free code signing on Windows provided by [SignPath.io](https://signpath.io), certificate by [SignPath Foundation](https://signpath.org).

---

## The 55 tools at a glance

### Forms and stamps
- **Auto-fill forms**; field detection plus template values
- **Stamp and sign**; drag a stamp or signature into place
- **Watermark**; text or image watermarks, batches supported

### Editing
- **Page editor**: text boxes, shapes, whiteout, highlighter, signatures, annotations, genuine object deletion
- **Organise / rotate pages, page numbers, N-up**
- **Page borders** [needs OxOffice/LibreOffice]: a border on every page: width, colour, style, rounded corners, double lines and shadow, inset from the edge or flush with the content, selected pages and skip-first-page; especially for slides. Accepts PDF and office files (office input needs the engine).
- **Scan cleanup** [needs OxOffice/LibreOffice]: crops the black edges off a photographed or crookedly scanned page, straightens it and evens out uneven background; for phone photos it finds the four corners of the sheet and corrects the perspective, reporting the correction angle and the residual skew page by page. Takes PDFs, images and office documents (the engine is only needed for office input).
- **Seam stamp** [needs OxOffice/LibreOffice]: one stamp split across consecutive pages, so **a swapped or missing page is obvious** (that slice no longer lines up); side seams and spreads, a configurable page span, and fixed or random position and angle. The stamp can come from the asset library, your own upload, or be generated from text (office input needs the engine).
- **Unify page size** [needs OxOffice/LibreOffice]: bring mixed page sizes onto one paper size (A4 / A3 / custom): scale to fit, centre without scaling, or crop to fill; mixed orientations rotate automatically and **the content stays vector, so text is still selectable** (not turned into images). Tenders often mix A3 drawings with A4 text; unify them before printing and binding (office input needs the engine).
- **Merge files / split pages**
- **Bookmarks and contents** [needs OxOffice/LibreOffice]; add bookmarks (the reader's side navigation) and a clickable contents page; **select several files and they are joined with each filename as a top-level bookmark**, with each document's own bookmarks one level down; invaluable for tenders and annual reports that combine a dozen files into hundreds of pages. Headings can also be detected automatically or a ready-made contents list pasted in (office input needs the engine).
- **Scan merge**: drop in several scans, detect the areas with content, keep the original colour and compose them onto one white A4 sheet at their original positions; built for both sides of an ID, with drag adjustment and automatic whitening of light grey backgrounds
- **Office Editor** (optional): open documents, spreadsheets and presentations (DOCX / XLSX / PPTX / ODT / ODS / ODP, and legacy DOC / XLS / PPT) from your workspace in the browser to view and edit them; saving writes back to the workspace. The editor is provided by a separately installed web Office server (Collabora Online, OxOOL or NCODS); off by default

### Content
- **Extract text / images / attachments**; with optional LLM paragraph re-flow
- **Word count** [needs OxOffice/LibreOffice]: tables, charts and an LLM summary; accepts PDF, office and plain-text files
- **Meeting summary** [needs OxOffice/LibreOffice] — turns a transcript (.vtt / .srt / .json / .txt / .docx / .odt) into a summary, decisions, action items, risks and chapters; **every entry points back to the segment it came from and who said it**, and clicking it jumps there. When timestamps are present it also works out the speaking share. Export to PDF / Word / ODF / Markdown / chart PNG / JSON
- **Meeting recording to transcript** — turns a recording or video into a transcript **with timings and speakers**, ready to hand to Meeting summary in one click; recognition runs on the speech service (JTLW), so **it only appears once an administrator has set it up**
- **Official document drafting** [needs OxOffice/LibreOffice]: turns a plain-language request into an approval memo (`簽`: subject, explanation, proposed action) or a letter (`函`: forms of address and closing phrases follow the relationship between sender and recipient), or drafts the handling note (`簽辦意見`) for an incoming document from how you plan to handle it; **the program lays out the format and the LLM writes the content**. Amounts, dates, laws, article numbers, document numbers and claims such as "already approved" are compared with what you provided: anything without support is flagged, and anything missing is marked as to be filled in. You can rewrite a paragraph, keep versions, reopen earlier drafts in **Case history**, and use the **official document knowledge base** set up by the administrator (only "substantive basis" material counts as a basis); exports can use the official document templates from the government open data platform (once the administrator has downloaded them). **The checks cannot verify meaning** (causes, conclusions), so always review a draft before sending it. Output is always a Traditional Chinese Taiwan official document, and the English / Japanese interface works too. Exports plain text / ODT (no engine needed) / Word / PDF (Word and PDF need the engine), and can also export the electronic document DI file (XML, for importing into an agency's document system; agency codes for the recipient and others come from the address book). It can also build a ZIP package (DI + exchange form SW + attachments) for businesses that send documents through the official exchange system; agencies the address book marks as unable to exchange are flagged for a paper copy. It also creates **meeting and site inspection notices** from form fields (no model involved), reads incoming electronic documents, and keeps a **document register** with reminders for due dates and exchange deadlines.
- **Annotation report / removal / flattening**
- **OCR**: run OCR on scanned PDFs and images so the text becomes searchable and selectable (the same idea as Live Text in macOS Preview); two engines (**EasyOCR** by default, strong on Chinese, Japanese and Korean; **Tesseract** as a fallback), with optional LLM typo correction. **An external GPU recognition server is supported** (DGX Spark / H100 / 4090 …): download `install.sh` from the admin interface to deploy it, taking a page from 8; 15 seconds on CPU down to 0.3; 0.8 seconds on GPU (**more than 10× faster**).
- **Pre-submission check**: batch verification: page size, embedded fonts, complete fields, leftover personal data, hidden content
- **List tools**; paste text or upload.txt /.csv /.xlsx /.docx /.pdf and treat each line as an item: sort, deduplicate, filter, take the first or last lines, change case and more, combining steps; copy the result or download.txt /.csv /.xlsx
- **e-Invoice processing**: scan a Taiwan e-invoice QR code for the invoice number, date, amount and tax ID, filling in the seller, industry and accounting category (rules plus optional LLM); expense and period checks included, exporting.xlsx /.ods /.csv /.json /.xml /.txt /.md (with a configurable title)
- **Business card reader** — import photos or scans of business cards in one go (phones can shoot several in a row); a photo of several cards is split automatically (drag the corners to adjust). Reads name / company / title / phone / extension / email / VAT number / address (Traditional Chinese + English, or Japanese cards; vertically written cards are recognised too); review each field against the image, then export .xlsx / .ods (plain data or ready to filter) / .csv / .vcf / .json. Save them into **personal or shared card books** for later lookup (when someone changes jobs or gets promoted, earlier cards and interaction records are kept; shared card books have view / edit permissions, can be created by users who manage the members themselves (administrators can neither see the contents nor change the members), and each book has its own retention period), or upload a previous export (including VCF / JSON) or a contact list you already have and merge them with duplicates removed. No AI needed (optional AI assist is available)
- **Transit receipts** — drop in a batch of Taiwan Railway purchase certificates, THSR electronic ticket certificates or Uber trip receipts; date, transport, route and fare are collected into a table with configurable columns, exportable as .xlsx / .ods / .csv / .json / .xml / .txt / .md for expense claims
- **Company ID lookup**: look up an 8-digit tax ID, or search company, agency and school names, addresses and industries with highlighted matches; category filters, batch lookup and CSV export
- **MFP Scan & Fetch** — add an MFP by IP or host name for a connection test and model identification, with step-by-step DNS / TCP / TLS certificate / HTTP diagnostics and a downloadable report; MFPs that support eSCL (AirPrint / Mopria scanning) can scan straight into the workspace (PDF or JPEG). Administrators can create shared MFPs and choose members; each MFP serves one person at a time and others queue automatically. Only internal-network addresses are reached, and connection tests and scans send no credentials. Mailbox retrieval on FUJIFILM MFPs has been verified on a real Apeos C5571 (the same series is supported too), with an optional "fetch and delete" that deletes originals only after the files are saved; file share retrieval from Canon Advanced Box, Konica Minolta public boxes and SHARP NAS (WebDAV / SMB) and direct retrieval from KYOCERA document boxes and the RICOH Document Server (SOAP) are experimental: built from the methods in the manufacturers' manuals or as compatibility implementations and not yet verified on a real device, they only read (never delete). PDF is saved by default

### Conversion [needs OxOffice/LibreOffice]
- **Office to PDF**; batch convert office documents to PDF
- **Office format conversion**; convert within the same kind: documents (.odt /.docx /.doc /.rtf /.txt), spreadsheets (.ods /.xlsx /.xls /.csv) and presentations (.odp /.pptx /.ppt); `.docx` / `.xlsx` / `.pptx` can also target a specific version (Word 2007 or Word 2010; 365, for example)
- **Document to images**: each page of a PDF or office document to PNG / WebP / JPEG, by DPI or at a fixed width; multiple pages are bundled into a ZIP
- **Images to PDF**
- **PDF to Markdown**: convert a PDF into structured Markdown, keeping headings, tables and bold; handy for LLM and RAG pipelines
- **Markdown to office document** [needs OxOffice/LibreOffice]; paste or drop Markdown, apply a theme and export PDF or a word processing file (.docx /.odt), with a preview of every page
- **PDF to Word**; convert a PDF back into a word processing file (.docx /.odt) with three engines: pdf2docx (classic and stable), our own jtdt-reform (geometric rules rebuilding editable body text) and our own jtdt-layout (most faithful to the original: page-anchored text frames keeping position, images and rules almost 1:1)
- **PDF to slides**; convert a PDF into PowerPoint (.pptx) or an OpenDocument presentation (.odp), **one page per slide**, keeping the original slide size (portrait PDFs are reproduced too); uses the jtdt-layout reproduction engine

### Security
- **Document redaction / text redaction**: 14+ kinds of sensitive data: ID numbers, phone numbers, bank accounts, tax IDs, AD DNs and more.
  Three ways to handle them: **redaction** (blacked out and genuinely deleted), **masking** (`0912****678`) and **replacement** (a value that looks normal but is not real; good for test systems and reports shared outside)
- **PDF encryption / decryption**
- **Metadata clearing**
- **Hidden content scan**
- **Encrypted Paper Backup** — encrypt passwords, recovery keys and other critical data onto QR paper; the key is split with threshold sharing (Shamir) among several custodians and enough shares are needed to restore. **Creating and restoring both happen in the browser; the server never sees the content, the key or the shares.** Each share also carries a typed backup code for when the QR code is damaged, and an offline restore tool is included (a single HTML file that works by double-clicking, no network needed)
- **Document compare / text compare**
- **Sentence translation**
- **Document translation** [needs OxOffice/LibreOffice]; translate a whole office document into another language, producing a file with **the same format and layout** (only the text changes). Supports.doc /.docx /.odt,.xls /.xlsx /.ods,.ppt /.pptx /.odp, and shows a preview of the first six pages
- **Compression**

> Tools marked [needs OxOffice/LibreOffice] use OxOffice or LibreOffice (OxOffice first; the Taiwan-localised fork maintained by OSSII, with better CJK support). The other 28 tools only handle PDF, plain text and images and need no Office engine. The install script sets it up for you.

---

## User workspace (optional, administrators can turn it off)

Files your tools produce (PDF / PNG, Word / Excel / PowerPoint, OpenDocument, plain text) can be parked on the server and handed between tools, without downloading and re-uploading in between.

- **Save to workspace**; keep a tool's PDF / PNG / Word / ODT output on the server in one click, isolated per account and visible only to you.
- **Load from workspace**; pull it back into any tool's upload area (OCR → stamp → redaction …) without hunting for the file.
- **The workspace page**: thumbnail previews (the first PDF page rendered), a usage bar and retention period, download / rename / delete, multi-select bulk delete, and drag-and-drop upload; files saved from the office editor keep earlier versions you can download or restore. "Send to tool" opens a tool that accepts that kind of file with it already loaded.
- **Administrator control**: enable or disable the whole feature (disabled means completely hidden), set per-person quotas, per-file limits and retention hours, and clear a user's usage.
- **Isolation and safety**; each person sees only their own files; with authentication off it becomes one shared workspace; retention is enforced by a scheduled cleanup.
- **File sharing and co-editing** (off by default, needs sign-in) — share one file with users, groups or organizational units (OU); it stays in your workspace and is not copied. Each recipient can be allowed to download or not (otherwise they only view an image rendering on the web page) and, for office documents, to edit it together with you in the office editor. Shares expire and can be revoked at any time; recipients find them under "Shared with me" and are notified. Shared files are not removed by the retention period; administrators turn the feature on and manage it under Settings → Workspace file sharing, without access to file contents.

Enabled by default; an administrator can turn it off at any time under “Settings → workspace settings”.

---

## Seal requests (optional, off by default)

Official seals, such as the company seal or the representative's seal, can be set to "approved requests only": a seal request must be submitted and approved stage by stage, and the seal custodian then confirms the position and stamps.

- **Per-seal settings** — each seal and signature is either "use directly" or "approved requests only", with its own requesters and custodians (users, groups, organizational units). Once a seal is restricted, it can no longer be used directly from any stamping entry point, including stamping, cross-page seals and the page editor.
- **Approval flows** — administrators define the review stages; each stage needs any one, all, or a set number of approvers. Applicants can neither approve nor stamp their own requests. A request that is returned and resubmitted becomes a new version and starts again from the first stage.
- **Stamping by the custodian** — once every stage approves, the custodian confirms the position and size of each seal and stamps. Before stamping, the document and the seal images are checked to be unchanged; the request is marked done only after the stamped PDF has been verified.
- **Records** — every document version and every approval, return, rejection, stamping and download is recorded and written to the audit log. Administrators can see request details, reassign a stuck stage and void a request, but cannot see the documents.
- **Notifications** — the people involved are notified when it is their turn to review, and when a request is returned, approved or done (using the completion-notice channels; messages contain a link, not the document).
- **Simulation** — pick an applicant and check the flow against the same rules used at submission (enough reviewers at each stage, allowed to request the seal, a custodian available), without creating a request or notifying anyone.
- **Watermark (optional)** — each flow can add a text or image watermark when stamping (the request number and date can be filled in); the watermark goes on first, then the seals.
- **Retention** — closed requests are not deleted automatically by default; administrators can set a retention period in days according to company policy.

Account login must be enabled first. Administrators enable the feature under "Settings → Seal requests"; custodians, flows and the retention period can be set up before enabling it; it cannot be disabled while any seal is still restricted. Seal requests are an internal approval process: the stamped seal is an image, not a digital signature.

---

## Document inbox (optional, off by default)

Incoming official documents shared by a unit: add the packages downloaded from the exchange system, assign them to handlers and track due dates. It is meant for companies, associations and schools without a records management system, and does not replace a government agency's own system.

- **Many at a time** — select several `.zip` files at once; each one is checked for missing attachments and given a receipt number. The same document is not received twice, and documents with the same number but different content (corrected and resent) point to each other.
- **Reads the old and the new format** — the current format (DI body) and the one in the National Archives Administration's 2026 draft revision (PDF body). The draft has not been promulgated yet; the final text prevails.
- **Assignment and due dates** — clerks or managers assign a document to a handler and set a due date; the people concerned are notified on assignment, when it is nearly due and when it is overdue.
- **Everyone sees only their own** — clerks and managers see all documents of their unit, handlers only the ones assigned to them. Units cannot see each other's documents, and administrators see only counts.
- **Kept and recorded** — the original package is kept unchanged and can be downloaded at any time; every assignment, send-back, completion, return and deletion is recorded. Closed documents are not deleted automatically by default; an administrator can set the number of days to keep them.
- **Carry on from there** — draft an internal opinion or a reply straight from the inbox (official document drafting, requires the LLM to be enabled).

Account login must be enabled first. An administrator turns it on and sets units and people in "Settings → Document inbox". This site does not connect to the exchange system and does not verify electronic signatures; confirm receipt and return documents in the exchange system.

---

## Document outbox (optional, off by default)

Submit letters for approval, sign them off, assign a document number and build the exchange files, which your organisation uploads to the official exchange system itself. For companies, associations and schools without a document system; it does not replace an agency's document management system.

- **Approval and sign-off** — set up several review stages, each approved by any one, all or at least N people; units without a flow are signed off by their manager. Drafters cannot approve their own letters.
- **Document numbers** — assigned only after final approval, with separate numbering for each unit that restarts every year; voided numbers are never reused. Units that already have their own numbering can enter numbers by hand.
- **Checks before sending** — required fields, leftover placeholders, attachment types and sizes, and whether recipients can receive electronically are listed before submission.
- **Content cannot be swapped** — the letter and attachments cannot change after final approval and are compared again before the files are built; assigning a number fills in only the date and document number lines.
- **ZIP package** — the document file, exchange form and attachments are packed into one ZIP named after the document number.

Account login must be enabled first. An administrator turns it on under Settings → Electronic document exchange; units and people are shared with the Document inbox. This site does not connect to the official exchange system and does not include any program, component or certificate of it; using the exchange system requires approval from the competent authority first.

---

## Office Editor (optional, off by default)

Open documents, spreadsheets and presentations (DOCX / XLSX / PPTX / ODT / ODS / ODP, and legacy DOC / XLS / PPT) from your workspace right in the browser to view and edit them; saving writes back to the workspace.

- **The editor comes from a web Office server**: Collabora Online, OxOOL and Nextcloud Office Document Server (NCODS, built from Euro-Office DocumentServer) are supported, all through standard WOPI. Install it separately, preferably on another Linux host; this site stores the files and enforces access. NCODS saves to the workspace only after the last editor has closed the document (the editor says so); if the workspace got a newer version meanwhile, the edit is kept as a separate file "name (`編輯衝突`)" instead of overwriting it. Whether legacy DOC / XLS / PPT can be edited depends on the server (NCODS views them only).
- **Several servers**: four selection strategies (priority, balance, by format, fixed), with automatic failover when a server is unreachable or full; a document being edited always opens on the same server (the same account on two computers edits it together).
- **Who is editing, and forced stop**: the settings page lists who is editing which file, on which server and for how long; an administrator can force-stop one document or every document on a server. The user's screen shows a red notice within 3 seconds, saves and closes, and the document's token stops working afterwards.
- **Setup**: an administrator enters the server URL under Settings → Office Editor settings and enables it (sign-in must be enabled first). "Test connection" shows the server version, the formats it can edit, and the line to add to the server's configuration.
- **One-line web Office server install**: on a separate Ubuntu 24.04 host, run as root `curl -fsSL https://raw.githubusercontent.com/jasoncheng7115/jt-doc-tools/main/install-office.sh | sudo bash -s -- --kind cool --jtdt https://<jt-doc-tools>` (use `--kind oxool` for OxOffice Online, `--kind ncods` for NCODS, which runs in Docker). It adds the official repository, installs, allows only this site to serve documents, turns on certificate verification, and finally prints a reverse-proxy example and the next steps; the settings page has the full quick SOP. OxOffice Online must not share a host with this site or the OxOffice desktop suite (they share the core packages, and spreadsheets then crash); the installer stops when it detects this. The admin console password of COOL / OxOffice Online is replaced with a random one, shown at the end of the install and also saved in `/root/cool-admin-password.txt` or `/root/oxool-admin-password.txt` (readable by root only; delete it once recorded; reset it with `coolconfig` / `oxoolconfig set-admin-password` if forgotten); NCODS keeps its admin panel off.
- **Offline web Office server install**: when the server cannot reach the internet, first make a bundle on a machine with internet access running the same release: `sudo bash install-office.sh --kind cool --make-bundle /tmp/office-bundle` (the packages with all their dependencies, plus the image for NCODS; it only downloads and leaves that machine unchanged). Carry the whole directory into the internal network (for example to the same path) and install with `sudo bash /tmp/office-bundle/install-office.sh --kind cool --jtdt https://<jt-doc-tools> --bundle /tmp/office-bundle`; packages come only from the bundle, and its SHA-256 checksums are verified first. Steps in [OFFLINE.md](OFFLINE.md), section "C".
- **Access**: users can only open files in their own workspace. Every read and write checks the server's signature and the access token (bound to the user, that one file and the read/write mode), and the server's source IP can also be restricted. Saving checks that the format is unchanged and that the workspace quota allows it; opening and saving are both audited.

## Encrypted Paper Backup (Beta)

Server recovery keys, root certificate passwords, disk encryption recovery codes and other data that you only need when something goes wrong, and must never lose, are encrypted and printed as QR paper.

- **Main document + shares** — the content is encrypted with AES-256-GCM into the "main document" (like a locked safe); the key is split with Shamir threshold sharing into N shares for different custodians, and any T of them restore it (2 ≤ T ≤ N ≤ 16). The main document alone, or fewer than T shares, reveals nothing.
- **All in the browser** — creating and restoring both happen in the browser, so the server never sees the content, the key or the shares; the audit log records only the backup ID, threshold and number of shares. Requires HTTPS or local access at 127.0.0.1.
- **Text or files** — type, paste or drop a file (up to 128 KB); three QR densities, A4 / Letter; each share is its own PDF and also carries a typed backup code (each group has a check character) for when a QR code is damaged; every page has a watermark in its margins with who generated it, the IP, the site and the time (it never covers a QR code).
- **Restore** — drop in scanned PDFs or photos (any order, each removable), or scan with the camera over HTTPS; you can see which blocks and shares have been read and what is still missing.
- **Offline restore tool** — a single HTML file that works by double-clicking, with no network and no need for this server; it checks the SHA-256 of its embedded code on start and includes a self-test. Keep a copy with the paper; a copy is also kept in [`paper-backup-offline/`](https://github.com/jasoncheng7115/jt-doc-tools/tree/main/paper-backup-offline) in the source repository, downloadable with a command or a browser (with SHA-256 checksums; instructions are in that folder).
- **Print test page** — print it first the first time or after changing printers: QR codes in three densities, a 50 mm ruler and a public demo backup; scanning it checks every code and actually restores the demo.

Key splitting uses Privy `shamir-secret-sharing` v0.0.3 (the version audited by Cure53 and Zellic), vendored unchanged. With login enabled only administrators can use it by default (they can grant it to others); without login there is no restriction. How long paper lasts depends on the paper, toner and storage conditions, so check it and rehearse restores regularly.

---

## Background jobs and completion notices

Slow work (conversion, OCR, sentence translation, compressing large files …) is handed to the server when you submit it, so **you can close the tab** instead of watching a progress bar.

- **Submit and it runs in the background** — 31 tools go through the job system, including PDF to office / slides, format conversion, OCR, sentence translation, office to PDF, compression, merge, split, watermarks, stamps, seam stamps and pre-submission checks.
- **My jobs**: progress, queue position, elapsed time and the download are all on one page, and a running job can be cancelled. Tools whose output is not a single file (sentence translation, say) take you back to the original page to keep reading the comparison.
- **Nothing vanishes on restart**; job state lives in the database; anything unfinished when the service restarts is marked as interrupted rather than silently disappearing.
- **It will not take the machine down**; memory is estimated before dispatch, and a job that does not fit waits in the queue; the concurrency limits for jobs and Office conversion are both adjustable in the admin area.
- **Web responses come first**; conversion processes run at a lower priority with a limited number of cores (one is kept for the web interface by default), so the interface stays responsive while a large file converts.
- **Saved to the workspace automatically**; only if you have already left the page, so it does not duplicate your own “save to workspace”.
- **Priority dispatch**; an administrator can nominate a few users (senior staff, or time-critical work) whose jobs go straight to the front of the queue. **Running jobs are never interrupted**: the effect is “you are next”, not “you go now”; people on the list still queue among themselves in order, and a job still waits if memory is short.
- **You can see what it is waiting for**: the job list shows which shared resources it needs (Office conversion / OCR / an external service), each with its own concurrency limit, so “why is this taking so long” has a visible answer.

Administrators also get these under “Settings → background jobs and concurrency”:

- **A site-wide job list**: who submitted it, which tool, which file, queue position and how long it has run, filterable to running jobs; every one can be cancelled.
- **Pause dispatch**; let current jobs finish without starting new ones before maintenance. (A running conversion is a separate child process and cannot be frozen, only cancelled; the interface says so plainly.)
- **Performance and history**: running and queued counts, Office conversion usage, CPU and memory, with a historical trend one click away. Memory is measured from the **actual child processes** (soffice is what uses it, not our threads); if it cannot be measured, an estimate is shown and labelled as such.
- **Every concurrency limit is adjustable**: jobs at once, Office conversions at once, external service calls at once, conversion CPU limit and reserved memory. **However large you set them, actual free memory still caps them.**

### Completion notices

When a job ends (successfully or not) you are told. The message contains **only the tool name, file name and status; never the file contents**.

- **In-app**; the sidebar's notification button shows the unread count and recently finished jobs; it works with authentication off too.
- **Email**: an HTML notice carrying the site logo and the tool's icon (images are embedded, so no outbound connection is needed), with a plain-text alternative. The address comes from the account's email field; LDAP / AD / SSO accounts sync it from the source automatically (the attribute is configurable, for example `mail` / `mailPrimaryAddress`), and local accounts can edit it in the account card. When sending through an SMTP server, the server certificate is verified by default (tick "Do not verify the certificate" for self-signed certificates; existing mail settings are ticked automatically on upgrade, so behaviour does not change); with encryption set to "None", the username and password are only sent after ticking "I understand the username and password will be sent in plain text".
- **Chat and webhooks**: Telegram, Slack, Microsoft Teams, Discord, Zulip, Nextcloud Talk, LINE and a generic webhook. **These channels are currently marked as in development**: the payload format has unit tests but has not been verified end to end against the real services; only email has actually been sent and confirmed received.
- **Each person chooses**; users pick which channels they want; administrators fill in the connection settings (SMTP, bot tokens and so on).

Administrators adjust these under “Settings → notifications” and “Settings → background jobs and concurrency”; “Settings → job management” shows every job on the site.

---

## AD / LDAP directory management

Connecting is only the start: what actually goes wrong is the primary DC restarting, permissions hanging off a primary group and never taking effect, leavers staying in the system, and accounts being reused.

- **Failover across several domain controllers**: the server field accepts several hosts (comma or newline separated), tried in order; when the primary DC is restarting, sign-in moves to the next one instead of locking the whole company out. Connections and queries time out, so an unreachable DC gives a clear message within seconds. A DC that comes back rejoins the rotation automatically.
- **AD primary groups (primaryGroupID) count too**: an AD primary group **does not appear in `memberOf`**: make a group the primary group, hang permissions on it, and not one member gets them, with no hint why on the user's “Member Of” tab. They are now included in permission
- **Nested groups inherit**; assign permissions to a parent department group and members of its child groups get them too (the group tree is drawn on screen already, so not inheriting would be more misleading than saying it is unsupported).
- **Leavers and disabled accounts are visible**; the user list gains “gone from the directory” and “disabled in AD” views and badges. The judgement is **based only on a full scan**: a name-filtered sync sees just part of the directory, and using it as the baseline would mark the whole organisation as leavers, so no conclusion is drawn until a full scan has run. Local and SSO
- **Password expiry warning**; shows how many days remain (already expired is marked separately). The date is the value AD computes itself, so people under a fine-grained password policy (PSO) or with “password never expires” are correct; deriving it from the domain default would be wrong.
- **Bulk disable, with a safety valve**; disable an entire view in one click, after being told how many people would actually change; it can also run automatically after each sync (**off by default**). **If a single run would touch more than 20% of the directory accounts it stops entirely and changes nothing**; an expired service-account password or a changed search
- **Who is signed in right now**: the user list shows how many people are online (one person with several browsers counts once); each account shows its current devices (browser / OS, source address, last activity) and can be signed out individually or entirely, with the action recorded in the audit log. If an account may have leaked, you can kick every device without changing the password first.
- **Assign permissions before they sign in**; click any user in the directory browser to assign roles directly, so a new joiner can work on day one; each row under “member of” can be given group permissions on the spot. Previously you could only assign to a whole OU.
- **See at a glance what someone can use**: while editing a user, expand the “effective permissions” panel: which tools they end up with, and which rule granted each one (direct role / group including nested / OU). Read it straight out for an audit response or a handover.

---

## LLM AI extras (optional, off by default)

Connect an OpenAI-compatible backend (local Ollama, an LLM gateway such as LiteLLM, vLLM, LM Studio or a DGX Spark) and **15 tools** gain smart options automatically:

| Tool | What the LLM does | Mode |
|---|---|---|
| Sentence translation | keeps the layout and uses domain vocabulary | text |
| Document translation | Translates a whole office document into another language, producing a file with the same format and layout | text |
| Extract text | rejoins sentences that a two-column PDF cut apart | text |
| OCR | fixes OCR typos (applied only when the word count matches, to prevent hallucinated edits) | text |
| Auto-fill forms | after filling, the LLM inspects the PNG for misplaced or truncated values | **vision** |
| Pre-submission check | meaning checks plus visual inspection of the PNG (covering what regex and structural checks miss) | text + **vision** |
| Document redaction | customer codes, manager names and internal numbers that regex misses | text |
| Text redaction | the same, for plain-text input | text |
| Word count | adds a 3–5 sentence summary and the top 10 keywords | text |
| Meeting summary | Transcript to summary / decisions / action items / risks / chapters, each with a segment number you can check | text |
| Official document drafting | Plain-language request to an approval memo or letter, incoming document to a handling note, paragraph rewriting, case history; can use the official document knowledge base; the program lays out the format and checks the facts | text |
| Annotation report | sorts many review comments into “major / normal / question” | text |
| Document compare | beyond the line diff, a plain-language summary of which clauses changed | text |
| e-Invoice processing | when rules do not match an item, the LLM decides the accounting category | text |
| Business card reader (optional) | Judges whether two entries are the same person when merging a contact list; suggests which field each item belongs to during review (only that one card is sent, and a person always confirms the suggestions) | text + **vision** |

**The core tools do not depend on an LLM at all**; without one configured everything works as before. See **[LLM.md](LLM.md)**.

---

## Speech service integration (optional, off by default)

Turn a **meeting recording** into minutes you can actually use, and **your important recordings never leave your network**.

The recording goes to **[JTLW](https://jasoncheng7115.github.io/jt-live-whisper/)** (jt-live-whisper,
which you can host on your own network) for recognition and speaker separation; **the summary, decisions, action items, mind map and translation all stay in this system**.

### How to use it

1. Admin area → Speech service (JTLW): fill in the endpoint and API key (for a self-signed certificate, just paste the certificate in;
   **do not turn verification off**). Until it is set up, Meeting recording to transcript stays greyed out.
2. Upload the recording or video, then **hand it to Meeting summary in one click**.
3. Or go through the API: `POST /tools/meeting-transcribe/api/meeting-transcribe`.

### What you get

| | |
|---|---|
| Speed | A 28.3-minute meeting takes about **112 seconds** (15x faster than real time, measured) |
| Transcript | Carries **timings and speakers**, so you can listen and read together: click the waveform to play from there, and the matching line lights up as it plays |
| Speakers | Click a code to rename it; by default every line from that speaker changes together |
| Accuracy | Measured against the reference answers of a public corpus (AISHELL-4): **our whole pipeline and the speech service's own figure are 0.12 of a percentage point apart** |

### Why the work is split this way

- **The audio stays on your network.** JTLW is self-hosted, so recordings never have to go to any cloud service.
- **Recordings are handed over through short-lived signed URLs**: no account or credential is given to the other side, and the link expires by itself.
- **The summary and decisions stay in this system**, using the same settings and audit trail as the other 13 LLM-assisted tools.
- **Citations are bound to segment numbers, not to text**: after a re-run of the correction step or a glossary update, decisions and action items that were already
  produced still point back to the same piece of audio.

Leave it unset and nothing changes: **the other 50 tools are entirely unaffected**.

---

## Documentation

| Document | Contents |
|---|---|
| **[INSTALL.md](INSTALL.md)** | Detailed installation on all three platforms, required tools, install locations, system requirements, uninstalling |
| **[OPS.md](OPS.md)** | Day-to-day operations: the `jtdt` command, upgrades, reverse proxies (nginx/Caddy), listen address, backup and restore, moving to another host, scheduled cleanup |
| **[AUTH.md](AUTH.md)** | Authentication / RBAC / built-in accounts (jtdt-admin / jtdt-auditor) / 2FA / SSO (OIDC+SAML) / Reverse Proxy SSO (Kerberos) / account lockout / emergency recovery |
| **[reverse_proxy_sso.md](reverse_proxy_sso.md)** | Reverse Proxy SSO (Kerberos / SPNEGO) end-to-end deployment: AD service account, setspn, ktpass / keytab, nginx configuration, automatic browser sign-in, header spoofing protection |
| **[API.md](API.md)** ([web version](https://jasoncheng7115.github.io/jt-doc-tools/api-en.html)) | REST API: bearer tokens, the endpoint list, upload and response formats, error codes, curl / Python examples, the job flow; connecting MCP (AI clients) |
| **[LLM.md](LLM.md)** | Optional LLM features (off by default): how 15 tools use an LLM, examples, supported LLM servers and gateways (Ollama / LiteLLM / vLLM…), turning thinking off and concurrency |
| **[SECURITY.md](SECURITY.md)** | Security policy, OWASP Top 10 (2025) mapping, vulnerability reporting, GitHub native scan integration |
| **[COMPLIANCE.md](COMPLIANCE.md)** ([web version](https://jasoncheng7115.github.io/jt-doc-tools/compliance-en.html)) | Data protection and compliance: where documents stay, when the tool connects to the outside, the controls it provides and what your organization does, plus mappings to Taiwan's Personal Data Protection Act, GDPR, ISO/IEC 27001:2022 and ISO/IEC 42001:2023 |
| **[CHANGELOG.md](CHANGELOG.md)** | Full change log |
| **[TEST_PLAN.md](TEST_PLAN.md)** | Test checklist and pre-release checks |
| **[OFFLINE.md](OFFLINE.md)** | Air-gapped / offline installation (moving a Docker image, using a company PyPI proxy, offline bundles for the web Office server) |
| **[THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md)** | Third-party licence notices |

---

## Privacy and security notes

- **⚠ Not recommended for direct exposure to the public internet**: colleagues will mostly use it for company **internal and confidential documents** (contracts, quotations, personal data, tax records). On the public internet anyone can try to sign in or upload crafted files, and a leaked account or address means a **risk of data leakage**; on the internal network only colleagues can reach it, and they have to sign in first. **Use it on the internal network or over VPN**; if business needs force exposure, that is at your own risk, and at the very least use a reverse proxy, HTTPS, authentication, enforced two-factor authentication, a WAF or rate limiting, and keep dependencies up to date. See [OPS.md](OPS.md).
- **⚠ Anything beyond local access goes through a reverse proxy with HTTPS**: unless it is one person on this machine (several people, other computers on the internal network, or external access), **put it behind an nginx (or Caddy) reverse proxy with HTTPS and never expose `:8765` directly to the network**. By default the app only binds `127.0.0.1:8765` (plain HTTP, no TLS), so exposing it directly sends passwords and documents in clear text. See below and [OPS.md](OPS.md) for the right setup.
- **No cloud; your data stays with you**; every file is processed on your own server
- **Interface languages** — Traditional Chinese / English / Japanese / Thai (ไทย, from v1.17.84) / Vietnamese (Tiếng Việt); the default follows the browser's language list (Chinese → Traditional Chinese, Japanese → Japanese, Thai → Thai, Vietnamese → Vietnamese; if none of them is listed, new installations use English and sites updated from an older version use Traditional Chinese), and administrators can fix the default language under Appearance and branding. A language picked with the sidebar button (in the account menu when sign-in is on) is remembered. In the Thai interface, PDF output uses the bundled Thai fonts (Noto Sans Thai / Noto Serif Thai), with Thai wrapped by word and tone marks positioned correctly; Vietnamese output uses the bundled Noto Sans / Noto Serif; redaction can treat documents as Thai (national ID, corporate tax ID, phone, name). The documentation and website are also available in Traditional Chinese / English / Japanese / Thai
- **Upload file checks (optional, off by default)**: under Settings > "Upload file checks", an antivirus scan (ClamAV on Linux / macOS, installed on Ubuntu / Debian with one command, `sudo jtdt av install`; the built-in Microsoft Defender on Windows, or another installed antivirus product through AMSI) rejects files found to contain malware; if the scanner cannot be reached the file is let through, logged and reported to administrators. There are also document rules (YARA-X, installed separately with `sudo jtdt rules install`) with 56 built-in rules; ZIP files, Office macros and compressed PDF content are unpacked before matching, and a match is only logged, the file is not blocked
- **Process isolation (Linux)** — Office conversion, PDF compression and PDF parsing run in a bubblewrap sandbox: no network, the data directory and other temporary files are hidden, system directories are read-only. Install and `jtdt update` set it up automatically (Ubuntu 23.10 and later also get an AppArmor profile); check with `jtdt sandbox status`. When it cannot be used, processing runs as before and the dependency page shows why
- **Data encryption: use full-disk encryption**: uploaded files, workspaces and databases are not encrypted by the application itself (the key could only be kept on the same host and would not stop an intrusion); to have all data meet encryption requirements, keep the data directory on a fully encrypted disk (LUKS on Linux, BitLocker on Windows, FileVault on macOS). The LDAP / AD service account password and the remote OCR server token can be switched to encrypted storage under "Authentication settings" (off by default). See "Encryption of data at rest" in [COMPLIANCE.md](COMPLIANCE.md)
- **A separate data directory**; not mixed in with the user's own files, and it does not roam on Windows
- **Authentication is off by default** (single-machine mode); a fresh install works as before; enable it for a team or an internal deployment
- **Audit log + SIEM forwarding**; with authentication on, every sensitive action is recorded and can be forwarded in real time
- **Optional LLM verification**; off by default, enabled only when you point it at your own Ollama or local LLM; nothing goes to a cloud

### Reverse proxy (nginx) security settings

```nginx
server {
    listen 443 ssl;
    http2 on;
    server_name docs.example.com;

    ssl_certificate     /etc/letsencrypt/live/docs.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/docs.example.com/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;

    server_tokens off;            # 不洩 nginx 版本（ZAP「Server Leaks Version」）
    client_max_body_size 300M;    # 必設：上傳大檔
    proxy_read_timeout 900s;      # 必設：LLM 工具單筆推理可能數分鐘
    proxy_send_timeout 900s;
    proxy_buffering off;

    location / {
        proxy_pass http://127.0.0.1:8765/;          # 後端只聽 127.0.0.1
        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;  # 必設：後端據此設 Secure cookie + HSTS
    }
}
```

Security headers (CSP / HSTS / X-Frame-Options / X-Content-Type-Options / Referrer-Policy) are set
**by the backend automatically** (HSTS decided from `X-Forwarded-Proto`) → **do not `add_header` them again in
nginx**, or you get duplicates. The three common pitfalls (must be mounted at the root path, `client_max_body_size`,
timeouts), seven shared requirements, guarding against `X-Forwarded-For` spoofing, and full examples for **nginx / Caddy / Apache / HAProxy /
Traefik / IIS (ARR) / F5 BIG-IP** are all in [OPS.md](OPS.md).

See [SECURITY.md](SECURITY.md).

---

## Development

```bash
# Clone repo
git clone https://github.com/jasoncheng7115/jt-doc-tools
cd jt-doc-tools

# 用 uv 建環境(不修改系統 Python)
uv sync

# 跑測試
uv run pytest

# 開發模式(自動 reload)
JTDT_DEBUG=true uv run python -m app.main
```

---

## Licence

**GNU Affero General Public License v3.0 or later (AGPL-3.0-or-later)**; see [LICENSE](LICENSE).
Third-party licences are in [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md).

### What this means for you

- **Using it yourself (an internal deployment for colleagues)**: completely free, with no extra obligation. You may modify it too.
- **You modified it and offer it as a network service to others** (AGPL section 13, **including internal users**):
  you must make your modified source available to those users. Without modifications there is nothing to do; point them at this project's
  GitHub repository.
- **Distributing it closed-source or inside your own commercial product**: AGPL does not allow that.

AGPL rather than a permissive licence because the core PDF engine, **PyMuPDF, is itself AGPL**
(dual-licensed by Artifex), and this program uses it in the same process.

## Disclaimer

This software is provided “AS IS”, **without warranty of any kind, express or implied**, including but not limited to merchantability, fitness for a particular purpose and non-infringement.

- Users **assume** the entire risk of using this software
- For any **direct, indirect, incidental, consequential or punitive damages** (including data loss, business interruption, loss of revenue or damage to reputation) caused by this software, the authors and contributors **accept no liability**
- When handling personal data or sensitive business documents, users must **ensure for themselves** that they comply with local data protection law, company security policy and related regulations
- The LLM / AI verification features are **optional and off by default**; if you enable them against an external model provider, the data transfer risk is yours
- Output from this software (auto-filled forms, redaction, OCR, LLM proofreading) is **for assistance only**; final correctness is the user's to confirm, and important documents should always be checked against the original
- This software has **no affiliation with, sponsorship from or endorsement by** Adobe, Microsoft, OSSII, The Document Foundation or any other third party
- Company names, product names and trademarks mentioned here (such as FUJIFILM, RICOH, KYOCERA, Konica Minolta, Canon, SHARP, HP, Collabora and OSSII) belong to their respective owners and are used only to describe compatibility; features such as MFP retrieval are independent compatibility implementations, not provided or endorsed by the manufacturers

Continuing to use it means accepting the terms above.

---

## Links and author

- **Introduction site**: <https://jasoncheng7115.github.io/jt-doc-tools/index-en.html>
- **Source repository**: <https://github.com/jasoncheng7115/jt-doc-tools>
- **Report an issue**: <https://github.com/jasoncheng7115/jt-doc-tools/issues>
- **Report a vulnerability**: privately, as described in [SECURITY.md](SECURITY.md); please do not open a public issue

**Jason Cheng** (Jason Tools)

