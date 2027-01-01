# API 使用手冊

Jason Tools 文件工具箱對外提供 RESTful API，所有工具皆有對應 endpoint，可整合到自動化流程、自家系統或排程工作。

> **基本原則**：API 預設可不認證（與 web UI 同步開放）；需要鎖時管理員到 admin 「API Token」頁開啟 enforce 模式並核發 bearer token。

---

## 目錄

- [1. 認證](#1-認證)
- [2. 通用約定](#2-通用約定)
- [3. 文件轉換 API](#3-文件轉換-api)
- [4. PDF 編修 API](#4-pdf-編修-api)
- [5. PDF 擷取與分析 API](#5-pdf-擷取與分析-api)
- [6. 表單與簽章 API](#6-表單與簽章-api)
- [7. 安全與隱私 API](#7-安全與隱私-api)
- [8. 文字與比對 API](#8-文字與比對-api)
- [9. 商務查詢 API](#9-商務查詢-api)
- [9b. 事務機掃描取件 API](#9b-事務機掃描取件-api)
- [9c. 用印申請 API](#9c-用印申請-api)
- [9d. 收文匣 API](#9d-收文匣-api)
- [9e. 發文匣 API](#9e-發文匣-api)
- [10. Job 模式 API](#10-job-模式-api)
- [10b. MCP（AI 客戶端）](#10b-mcpai-客戶端)
- [11. 管理端 API](#11-管理端-api)
- [12. 整合範例](#12-整合範例)
- [13. CLI 管理 token](#13-cli-管理-token)
- [14. 速率限制 / 大檔上限](#14-速率限制--大檔上限)
- [15. 變更歷史](#15-變更歷史)

---

## 1. 認證

### 不啟用認證（預設）

新安裝預設不啟用認證，所有 `/api/*` 直接可用，無需 token。

### 啟用 API token

管理員到 `admin → API Token`：
1. 點「核發新 token」→ 輸入用途名稱（例 `gitlab-ci`）→ 拿到 64 字 hex token（**只顯示一次，存好**）
2. 勾選「Enforce — 沒帶 token 一律拒絕」並儲存

之後所有 `/api/*` 必須帶以下任一形式：

```http
Authorization: Bearer 64char-hex-token-here
```

或 query string：

```http
GET /api/jobs/abc123?token=64char-hex-token-here
```

建議一律用標頭：網址會留在代理的存取記錄與瀏覽器歷史裡。query string 只給沒辦法帶標頭的程式用。

未帶或 token 無效 → `401 Unauthorized` JSON：

```json
{"ok": false, "detail": "需要有效的 API token（Authorization: Bearer ...）"}
```

> Token 透過 admin / `jtdt` CLI 管理，與 web 認證 (`jtdt-admin` / LDAP / AD) 完全獨立。

---

## 2. 通用約定

| 項目 | 說明 |
|---|---|
| Base URL | `http://your-server:8765`（依 `JTDT_HOST` / `JTDT_PORT` 而定，以下範例用 `localhost:8765`） |
| Content-Type | 上傳檔案：`multipart/form-data`；JSON：`application/json` |
| 認證標頭 | `-H "Authorization: Bearer YOUR_TOKEN"`（未啟用 enforce 時可省略） |
| 回應格式 | JSON（除非明確回 PDF / PNG / ZIP 二進位資料） |
| 錯誤格式 | `{"detail": "錯誤訊息"}` + 對應 HTTP 4xx/5xx |
| 錯誤訊息的語言 | 預設繁體中文；帶 Cookie `jtdt_locale=en`（或 `ja`、`th`）就回該語言。程式判斷請看 HTTP 狀態碼，不要比對文字 |
| 大檔處理 | 大型 / 耗時操作走 **job 模式**：先回 `{"job_id": "..."}`，再用 `/api/jobs/{job_id}` 輪詢，完成後 `/api/jobs/{job_id}/download` 取結果 |

> 以下每個端點都附 `curl` 範例。回傳檔案的端點用 `--output 檔名` 存檔；回傳 JSON 的端點可接 `| jq` 美化。

---

## 3. 文件轉換 API

### 辦公文件轉 PDF

把 辦公文件 轉成 PDF（走 OxOffice / LibreOffice 引擎）。

```text
POST /api/convert-to-pdf
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | 辦公文件 文件 |

```bash
curl -X POST http://localhost:8765/api/convert-to-pdf \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@報告.docx" \
  --output 報告.pdf
```

回應：PDF 二進位（`application/pdf`）。失敗 4xx + JSON `{"detail": "..."}`。

### 辦公文件格式互轉

同一類文件之間互轉格式：文書檔↔文書檔、試算表↔試算表、簡報↔簡報。走 job 模式回 `job_id`。

**先問可用的目標格式再送轉換。** `target` 的值會因安裝而異（沒裝 Impress
模組就不會有簡報那一組），不要把 id 寫死在自己的程式裡：

```text
GET /tools/office-convert/formats
```

```bash
curl -s http://localhost:8765/tools/office-convert/formats \
  -H "Authorization: Bearer YOUR_TOKEN" | jq
# → {"families": [{"id": "text", "name": "文書檔",
#                  "sources": ["odt", "docx", ...],
#                  "targets": [{"id": "docx-2007", "ext": "docx",
#                               "label": "Word 2007", "note": "...",
#                               "common": true}, ...]}, ...]}
```

```text
POST /tools/office-convert/convert
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | 辦公文件，可重複帶多份（多份會打包成 ZIP） |
| `target` | str | ✓ | 目標格式 id，取自上面的 `formats` |

同一次請求裡的檔案**必須同屬一類**（不能把試算表和文書檔混在一起送），
而且要與 `target` 所屬的類一致，否則回 400。

```bash
# 文書檔：.odt 轉成 Word 97–2003
curl -X POST http://localhost:8765/tools/office-convert/convert \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@報告.odt" -F "target=doc" | jq
# → {"job_id": "...", "download_url": "/api/jobs/.../download"}

# 簡報：.pptx 轉成 ODF 簡報
curl -X POST http://localhost:8765/tools/office-convert/convert \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@簡報.pptx" -F "target=odp" | jq
```

`.docx` / `.xlsx` / `.pptx` 各有兩個目標可選，差別是**相容模式**不是只有名稱：

| 目標 id | 產出 | 相容模式 |
|---|---|---|
| `docx-2007` | Word 2007 寫法 | 12 |
| `docx-365` | Word 2010–365 寫法 | 15 |
| `xlsx-2007` / `xlsx-ooxml` | Excel 2007–365 / Office Open XML | — |
| `pptx-2007` / `pptx-ooxml` | PowerPoint 2007–365 / Office Open XML | — |

回應：`{"job_id": "...", "download_url": "..."}`。單檔回原格式，多檔回 ZIP。
失敗 4xx + JSON `{"detail": "..."}`。

### 圖片轉 PDF

把一張或多張圖片合併成單一 PDF。

```text
POST /tools/image-to-pdf/api/image-to-pdf
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `files` | file（可多個） | ✓ | PNG / JPG / GIF / TIFF / WebP / HEIC |
| `page_size` | str | | `A4`（預設）/ `A3` / `A5` / `B5` / `Letter` / `Legal` / `Tabloid` / `original` |
| `margin_mm` | float | | 邊距（mm），預設 `0` |
| `rotations` | str | | 各圖旋轉角度 CSV（對應上傳順序），例 `0,90,0` |
| `filename` | str | | 輸出檔名 |

```bash
curl -X POST http://localhost:8765/tools/image-to-pdf/api/image-to-pdf \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "files=@p1.jpg" -F "files=@p2.png" \
  -F "page_size=A4" -F "margin_mm=5" \
  --output album.pdf
```

回應：PDF 二進位。

### PDF 轉圖片

把 PDF 或辦公文件每頁轉成 PNG / WebP / JPEG（多頁自動打包 ZIP）。
大小可以用 DPI，也可以直接指定寬度（每一頁縮放成同一個寬度，高度依頁面比例）。

```text
POST /tools/pdf-to-image/convert
GET  /tools/pdf-to-image/download/{upload_id}
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF 或辦公文件（非 PDF 會先轉成 PDF） |
| `format` | string | | 輸出格式：`png`（預設）/ `webp` / `jpeg`（`jpg` 也收）；其他值回 400 |
| `width` | int | | 每一頁的寬度（像素，16～10000）；有給就不看 `dpi`。超出範圍回 400，不會安靜地改成別的寬度 |
| `dpi` | int | | 沒給 `width` 時的解析度，預設 `200`，範圍 72～600 |
| `quality` | int | | WebP / JPEG 的品質 1～100，預設 `80`；PNG 無損，不看這個值 |

單頁超過 4000 萬像素（或 WebP 單邊超過 16383 像素，那是格式本身的限制）時會縮小輸出，
那一頁的 `reduced` 是 `true`，頂層的 `reduced_pages` 列出是哪幾頁。

```bash
# 1. 上傳並轉換（網頁用：WebP、寬 1920）
curl -X POST http://localhost:8765/tools/pdf-to-image/convert \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@slides.pdf" -F "format=webp" -F "width=1920" | jq
# → {"upload_id": "...", "page_count": 3, "format": "webp", "size_mode": "width",
#    "width": 1920, "dpi": null, "reduced_pages": [], "pages": [{"width_px": 1920, ...}]}

# 依 DPI 轉 PNG
curl -X POST http://localhost:8765/tools/pdf-to-image/convert \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@document.pdf" -F "dpi=200" | jq

# 2. 下載
curl -s http://localhost:8765/tools/pdf-to-image/download/abc123 \
  -H "Authorization: Bearer YOUR_TOKEN" --output pages.zip
```

回應：第 1 步回每一頁的資訊（`width_px` / `height_px` / `dpi` / `size_bytes` / `reduced`）與 `upload_id`；第 2 步拿圖，單頁是該格式的圖片、多頁是 ZIP（裡面每一頁的檔名像 `slides_p1.webp`）。

### PDF 轉 Office

把 PDF 反轉成 Word（.docx）或 OpenDocument（.odt）。走 job 模式回 `job_id`。

```text
POST /tools/pdf-to-office/convert
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF |
| `output_format` | str | | `docx`（預設）/ `odt` |
| `engine` | str | | 轉換引擎：`pdf2docx-refine`（預設，穩定）/ `jtdt-reform`（自家版面重組）/ `jtdt-layout`（版面重現：LibreOffice/OxOffice Draw 精準匯入 + 自家轉換引擎重組成 docx/odt，版面近 1:1 的頁面錨定文字方塊，含圖片 / 框線；本質非流動文字、無真表格） |
| `enable_postprocess` | bool | | 僅 `pdf2docx-refine` 有效：是否套 jtdt-refine 後處理（25 fixer），預設 `false` |

```bash
# 預設引擎 pdf2docx-refine
curl -X POST http://localhost:8765/tools/pdf-to-office/convert \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@form.pdf" -F "output_format=docx" \
  | jq
# → {"job_id": "...", "download_url": "/api/jobs/.../download"}

# 改用自家 jtdt-reform 引擎
curl -X POST http://localhost:8765/tools/pdf-to-office/convert \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@form.pdf" -F "output_format=odt" -F "engine=jtdt-reform" \
  | jq

# 改用 jtdt-layout 版面重現引擎（表單 / 多欄 / 含框線表格版面最接近原 PDF）
curl -X POST http://localhost:8765/tools/pdf-to-office/convert \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@form.pdf" -F "output_format=odt" -F "engine=jtdt-layout" \
  | jq
```

回應：`{"job_id": "...", "download_url": "..."}`；之後用第 10 章的 job API 輪詢 + 取結果。

**取得轉換前後對照縮圖**：job 完成後，`GET /api/jobs/{job_id}` 的 `meta.preview` 內含
`page_indices`（要預覽的 0-based 頁碼清單，≤ 6 頁全取 / > 6 頁取前 2 + 中 2 + 後 2）、
`orig_pages`、`result_pages`、`orig_chars`、`result_chars`。逐頁縮圖用：

```text
GET /tools/pdf-to-office/preview/{job_id}/orig/{page}     # 轉換前（原 PDF）
GET /tools/pdf-to-office/preview/{job_id}/result/{page}   # 轉換後（docx/odt 渲染）
```

`page` 為 1-based 頁碼（對應 `page_indices` 元素 +1），回傳 `image/png`。

```bash
# 完成後讀 preview 頁碼清單
curl -s http://localhost:8765/api/jobs/$JOB \
  -H "Authorization: Bearer YOUR_TOKEN" | jq '.meta.preview'
# 取第 1 頁的前 / 後對照縮圖
curl -s http://localhost:8765/tools/pdf-to-office/preview/$JOB/orig/1 \
  -H "Authorization: Bearer YOUR_TOKEN" --output before_p1.png
curl -s http://localhost:8765/tools/pdf-to-office/preview/$JOB/result/1 \
  -H "Authorization: Bearer YOUR_TOKEN" --output after_p1.png
```

---

### PDF 轉 Markdown

把 PDF 抽成 Markdown。單次呼叫直接回內容，不走 job 模式。

```text
POST /tools/pdf-to-markdown/api/pdf-to-markdown
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF |
| `include_images` | bool | | 是否一併輸出內嵌圖片，預設 `false` |
| `page_separator` | bool | | 頁與頁之間插入分隔線，預設 `true` |
| `image_format` | str | | 圖片格式 `png`（預設）/ `jpg`，僅 `include_images=true` 時有效 |

```bash
# 只要文字：回 text/markdown
curl -X POST http://localhost:8765/tools/pdf-to-markdown/api/pdf-to-markdown \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@report.pdf" --output report.md

# 連圖片一起：回 ZIP（.md + 圖片檔）
curl -X POST http://localhost:8765/tools/pdf-to-markdown/api/pdf-to-markdown \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@report.pdf" -F "include_images=true" --output report.zip
```

**回應型別依 `include_images` 而不同**：`false` 回 `text/markdown`，`true` 回 `application/zip`。

---

### 辦公文件編輯器

在瀏覽器裡用網頁 Office 伺服器（Collabora Online / OxOOL / NCODS）開工作區的辦公文件（Beta，管理員啟用後才可用；要啟用登入）。

```text
GET  /tools/office-editor/api/files
POST /tools/office-editor/api/open
GET  /tools/office-editor/api/shared/{share_id}
GET  /tools/office-editor/api/session/{session}
POST /tools/office-editor/api/session/{session}/ack
POST /tools/office-editor/api/session/{session}/close
```

`api/files` 回這個使用者工作區裡可以開的檔案（`.docx` `.xlsx` `.pptx` `.odt` `.ods` `.odp` `.doc` `.xls` `.ppt`；舊格式能不能編輯看伺服器）。
`api/open` 收 JSON：

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file_id` | str | ✓（沒帶 `share_id` 時） | 工作區檔案編號（只能是自己的） |
| `share_id` | str | | 一起編輯別人分享的檔（v1.17.70）：工作區檔案分享的分享編號，要有那個分享的「可編輯」；檔案仍在擁有者的工作區，存檔改寫擁有者那一份 |
| `mode` | str | | `edit`（預設）/ `view` |

伺服器由本站依管理員設的策略挑（優先順序 / 平均分配 / 依格式 / 固定，連不上或滿了換下一台）；同一份文件正在編輯時一律開在同一台。沒有可用的伺服器回 503。

回 `{action_url, access_token, access_token_ttl, theme, session, save_on_close, server, file}`。要自己嵌入時，用表單 POST `access_token`、`access_token_ttl`（`theme` 不是空的時也一起送）到 `action_url`（target 指向 iframe），不要把權杖放進網址。
`save_on_close` 為 `true`（NCODS）時，伺服器要等最後一位編輯者關閉文件後才存回工作區，畫面不會收到「已存檔」。

`api/shared/{share_id}` 回分享進來、可以一起編輯的那份檔（`file`：`name`、`size`、`saved_at`、`owner`）與現在開著的人（`editing`）；沒有編輯權、不是辦公文件、多人共編關著、沒有辦公文件編輯器權限一律 404。

編輯畫面開著時，每幾秒 `GET api/session/{session}` 問一次狀態（只能問自己的，別人的回 404）：`state` 為 `terminating`（管理員強制中止，請先存檔再關閉）、`terminated`，或 `revoked`（經分享開的：分享撤銷、到期、拿掉編輯權，權杖已經失效、請關掉編輯畫面）；`others` 是同一份文件其他開著的人（`user`、`mode`）。存好之後 `POST …/ack`（JSON `{saved}`），權杖立刻失效（NCODS 再留 2 分鐘給關閉後的存檔）；自己關掉編輯畫面時 `POST …/close`。

```bash
curl -s -X POST http://localhost:8765/tools/office-editor/api/open \
  -H "Authorization: Bearer YOUR_TOKEN" -H "Content-Type: application/json" \
  -d '{"file_id": "0123456789abcdef0123456789abcdef", "mode": "view"}'
```

網頁 Office 伺服器回來讀寫檔案走 WOPI（由伺服器呼叫，不是給使用者用的）：

```text
GET  /wopi/files/{file_key}            CheckFileInfo
GET  /wopi/files/{file_key}/contents   GetFile
POST /wopi/files/{file_key}/contents   PutFile（X-WOPI-Override: PUT）
POST /wopi/files/{file_key}            LOCK / UNLOCK / REFRESH_LOCK / GET_LOCK
```

每一次都驗權杖（網址只收 `access_token`、`access_token_ttl`，以及伺服器重新連線時帶的 `permission`＝edit / readonly / view）、伺服器簽章（`X-WOPI-Proof`）與來源 IP；失敗一律 401 / 404。
經工作區分享一起編輯時（v1.17.70），同一份文件大家用擁有者的 `file_key`（同一台伺服器、同一個編輯工作階段），權杖另外綁分享編號，每一次都重新檢查分享（撤銷、到期、拿掉編輯權、帳號停用、離開群組，下一次讀寫就 401）；CheckFileInfo 的 `UserId` 是操作者、`OwnerId` 是擁有者，擁有者沒給下載時 `DisableExport` / `DisablePrint` 為 `true`。

### Markdown 轉辦公文件

把 Markdown 轉成 PDF / Word / OpenDocument。內容可用 `file` 上傳，也可以直接用 `text` 帶進來。

```text
POST /tools/markdown-to-doc/api/markdown-to-doc
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | △ | Markdown 檔。與 `text` 擇一 |
| `text` | str | △ | 直接帶 Markdown 內容。與 `file` 擇一 |
| `format` | str | | `pdf`（預設）/ `docx` / `odt`。其他值回 400 |
| `theme` | str | | 版面主題，預設 `classic`。可用的值：`classic` / `github` / `academic` / `book` / `report` / `mono` / `teal` / `indigo` / `forest` / `coral` / `navy-gold` / `magazine`。不認得的值改用 `classic` |
| `font` | str | | 字型，預設 `default` |
| `title` | str | | 文件標題 |

```bash
# 檔案轉 PDF
curl -X POST http://localhost:8765/tools/markdown-to-doc/api/markdown-to-doc \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@notes.md" -F "format=pdf" --output notes.pdf

# 直接帶內容轉 Word
curl -X POST http://localhost:8765/tools/markdown-to-doc/api/markdown-to-doc \
  -H "Authorization: Bearer YOUR_TOKEN" \
  --form-string "text=# 標題

內文。" -F "format=docx" --output notes.docx
```

直接回檔案本身（不是 JSON）。`format` 給了 `pdf` / `docx` / `odt` 以外的值回 `400`。

圖片只收內嵌圖片（`data:image/png;base64,…` 等）。網址的圖片（`https://…`）改成連結、相對路徑的圖片只留替代文字：轉檔時不連網路、不讀伺服器上的檔案。略過幾張寫在回應標頭 `X-Remote-Images-Skipped`。

---

## 4. PDF 編修 API


### PDF 轉簡報

把 PDF 反轉成 PowerPoint（.pptx）或 OpenDocument 簡報（.odp），**一頁對一張投影片**，
投影片尺寸沿用原稿（直向 PDF 也照樣還原）。走 job 模式回 `job_id`。

只有一顆引擎（jtdt-layout 版面重現），因此**沒有** `engine` 參數。

```text
POST /tools/pdf-to-slides/convert
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF |
| `output_format` | str | | `pptx`（預設）/ `odp` |

```bash
curl -X POST http://localhost:8765/tools/pdf-to-slides/convert \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@deck.pdf" -F "output_format=pptx" \
  | jq
# → {"job_id": "...", "download_url": "/api/jobs/.../download"}

# 輸出 OpenDocument 簡報（物件多時比 .pptx 快）
curl -X POST http://localhost:8765/tools/pdf-to-slides/convert \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@deck.pdf" -F "output_format=odp" \
  | jq
```

前後對照縮圖與 pdf-to-office 相同：

```text
GET /tools/pdf-to-slides/preview/{job_id}/orig/{page}     # 轉換前（原 PDF）
GET /tools/pdf-to-slides/preview/{job_id}/result/{page}   # 轉換後（簡報渲染）
```

job 完成後 `GET /api/jobs/{job_id}` 的 `meta.stats` 內含 `pages`（投影片張數）、
`images`、`objects`（物件總數）。

> **環境需求**：需要 office 套件的 **Impress 模組**（`oxoffice-impress` /
> `libreoffice-impress`）。缺模組時只會看到「轉檔成功但找不到輸出」，
> 可在「設定 → 相依套件檢查」確認。

### PDF 合併

把多份 PDF 依上傳順序合併為一份。

```text
POST /tools/pdf-merge/api/pdf-merge
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `files` | file（可多個） | ✓ | 兩份以上 PDF |

```bash
curl -X POST http://localhost:8765/tools/pdf-merge/api/pdf-merge \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "files=@a.pdf" -F "files=@b.pdf" -F "files=@c.pdf" \
  --output merged.pdf
```

回應：合併後的 PDF。

### PDF 分割

依頁數 / 範圍切分 PDF。

```text
POST /tools/pdf-split/api/pdf-split
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF |
| `mode` | str | | `each`（預設，每頁一份）/ `ranges`（依範圍，每段一份） |
| `ranges` | str | | mode=ranges 時的範圍，例 `1-3,5,7-9`（每一段切成一份） |

```bash
curl -X POST http://localhost:8765/tools/pdf-split/api/pdf-split \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@big.pdf" -F "mode=ranges" -F "ranges=1-3,8-10" \
  --output parts.zip
```

回應：切出的 PDF（多份打包 ZIP）。

### PDF 頁面處理

刪除 / 抽取 / 重排頁面。

```text
POST /tools/pdf-pages/api/pdf-pages
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF |
| `mode` | str | ✓ | `keep`（只留）/ `delete`（刪除）/ `reorder`（重排） |
| `spec` | str | ✓ | 頁碼規格，例 `1,3,5-8` |

```bash
curl -X POST http://localhost:8765/tools/pdf-pages/api/pdf-pages \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@document.pdf" -F "mode=keep" -F "spec=1,3,5-8" \
  --output picked.pdf
```

回應：處理後的 PDF。

### PDF 旋轉

旋轉指定頁面。

```text
POST /tools/pdf-rotate/api/pdf-rotate
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF |
| `angle` | int | | `90`（預設）/ `180` / `270`，順時針 |
| `mode` | str | | 給了就取代 `angle`：`rotate-90` / `rotate-180` / `rotate-270` / `flip-h`（左右翻轉）/ `flip-v`（上下翻轉） |
| `pages` | str | | 套用頁碼，例 `1,3-5`；`all` 或空白 = 全部 |
| `per_page` | str | | 逐頁設定（JSON 物件，頁碼從 1 起），例 `{"2": "flip-h", "5": "none"}`；`none` = 這頁不動。優先於 `mode` / `pages` |

```bash
curl -X POST http://localhost:8765/tools/pdf-rotate/api/pdf-rotate \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@scan.pdf" -F "angle=90" -F "pages=1-4" \
  --output rotated.pdf
```

回應：旋轉後的 PDF。

### PDF 加頁碼

在頁面指定位置加頁碼。

```text
POST /tools/pdf-pageno/api/pdf-pageno
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF |
| `position` | str | | `br`（右下，預設）/ `bc`（下方置中）/ `bl` / `tl` / `tc` / `tr`（t = 上、b = 下、l / c / r = 左 / 中 / 右） |
| `fmt` | str | | 格式樣板：`{n}` 是目前頁碼、`{N}` 是總頁數（`{total}` 同 `{N}`），例 `第 {n} 頁` / `{n} / {N}` |
| `start` | int | | 起始頁碼，預設 `1` |
| `from_page` / `to_page` | int | | 只在這個範圍裡編頁碼（1 起；`to_page=0` 到最後一頁，預設全部）；`{N}` 只算範圍內的頁數 |
| `font_size` | float | | 字級，預設 `11` |
| `margin_mm` | float | | 邊距（mm） |
| `color` | str | | 文字顏色 hex，例 `#000000` |

```bash
curl -X POST http://localhost:8765/tools/pdf-pageno/api/pdf-pageno \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@report.pdf" -F "position=bottom-center" \
  -F "fmt=第 {n} / {N} 頁" -F "start=1" \
  --output numbered.pdf
```

回應：加完頁碼的 PDF。

### PDF 頁面加框

替每一頁加上框線。收 PDF 與文書檔（辦公文件；文書檔會先自動轉成 PDF），輸出一律是 PDF。

```text
POST /tools/pdf-border/api/pdf-border
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF 或文書檔 |
| `mode` | str | | `page`（自頁緣內縮，預設）/ `content`（貼齊該頁內容） |
| `margin_mm` | float | | 邊距（mm），預設 `5` |
| `width_pt` | float | | 線寬（pt），預設 `1.5` |
| `color` | str | | 框線顏色 hex，預設 `#333333` |
| `style` | str | | `solid`（預設）/ `dashed` / `dotted` |
| `radius_mm` | float | | 圓角半徑（mm），預設 `0`（直角） |
| `opacity` | float | | 不透明度 `0`~`1`，預設 `1` |
| `double` | bool | | 內外雙框（獎狀 / 證書風格），預設 `false` |
| `double_gap_mm` | float | | 雙框兩線間距（mm），預設 `1.5` |
| `shadow` | bool | | 外側陰影，預設 `false` |
| `shadow_color` | str | | 陰影顏色 hex，預設 `#000000` |
| `shadow_blur_mm` | float | | 陰影擴散（mm），預設 `1.2` |
| `shadow_offset_mm` | float | | 陰影位移（mm），預設 `0.6` |
| `shadow_opacity` | float | | 陰影濃度 `0`~`1`，預設 `0.25` |
| `pages` | str | | 指定頁面，例 `1,3,5-8`；留空 = 全部 |
| `skip_first` | bool | | 首頁不加框（投影片封面常是滿版設計），預設 `false` |

```bash
curl -X POST http://localhost:8765/tools/pdf-border/api/pdf-border \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@slides.pptx" -F "mode=page" -F "margin_mm=4" \
  -F "width_pt=2" -F "color=#1e293b" -F "skip_first=true" \
  --output slides_border.pdf
```

回應：加完框線的 PDF。所有數值都會在伺服器端夾在安全範圍內。

### PDF 書籤與目錄

替 PDF 加書籤（閱讀器左側的導覽）與可點的目錄頁。**傳多個檔案會自動串接，並以檔名建立第一層書籤**，子文件原有的書籤降一層保留。收 PDF 與文書檔（文書檔會先自動轉成 PDF）。

```text
POST /tools/pdf-bookmark/api/pdf-bookmark
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `files` | file[] | ✓ | 一或多個 PDF / 文書檔。多檔時依順序串接 |
| `bookmarks` | str | | 自己指定書籤（JSON 陣列，每筆 `{"title","page","level"}`）。給了就取代自動產生的 |
| `auto` | bool | | 依字級自動偵測標題，預設 `false`（只在沒有 `bookmarks` 且單檔時有作用） |
| `toc_page` | bool | | 插入目錄頁，預設 `false`。**網頁介面的預設是勾起來的**，API 維持 `false` 是為了不讓既有的自動化呼叫突然多出一頁 |
| `toc_at` | int | | 目錄插在第幾頁之前，預設 `1`（最前面）。**有封面就填 `2`** |
| `toc_title` | str | | 目錄頁標題，預設 `目錄` |
| `toc_max_level` | int | | 目錄列到第幾層（1~3），預設 `3` |
| `toc_dots` | bool | | 標題與頁碼之間畫引導點，預設 `true` |

書籤的**層級必須從 1 開始且一次只能加一層**（1→3 會被自動修成 1→2），**頁碼超出總頁數會被夾到最後一頁** —— 兩者都會自動修正，不會失敗。插入目錄頁之後頁碼會自動往後移，不需要自己算 —— **`toc_at` 之前的書籤不會被動到**（指向封面的那一筆仍然是第 1 頁）。

```bash
# 多檔串接 + 以檔名建書籤 + 產生目錄頁
curl -X POST http://localhost:8765/tools/pdf-bookmark/api/pdf-bookmark \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "files=@投標須知.pdf" -F "files=@規格書.pdf" -F "files=@價格標.pdf" \
  -F "toc_page=true" \
  --output 標案文件.pdf

# 單檔 + 自己指定書籤
curl -X POST http://localhost:8765/tools/pdf-bookmark/api/pdf-bookmark \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "files=@report.pdf" \
  -F 'bookmarks=[{"title":"第一章","page":1,"level":1},{"title":"1.1 背景","page":3,"level":2}]' \
  --output report_bm.pdf
```

回應：加好書籤的 PDF。

### PDF 騎縫章

一個印章切成數片蓋在連續頁面上 —— 任何一頁被抽換或掉頁，那一片就對不起來。收 PDF 與文書檔。

```text
POST /tools/pdf-seam-stamp/api/pdf-seam-stamp
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF 或文書檔，**至少 2 頁** |
| `stamp` | file | | 自己的印章圖（PNG / JPG，接近純白的底會自動去掉）。不給就由系統產生 |
| `text` | str | | 系統產生時的章面文字，預設 `騎縫章`（4 字以內排成田字） |
| `shape` | str | | `circle`（預設）/ `square` / `rect` |
| `color` | str | | 印章顏色 hex，預設 `#c81414` |
| `mode` | str | | `side`（側邊騎縫，預設）/ `spread`（對開跨頁） |
| `group` | int | | 一個章跨幾頁，預設 `2`；`0` = 整份文件一個章 |
| `edge` | str | | side 模式貼哪一邊：`right`（預設）/ `left` |
| `size_mm` | float | | 章的大小（mm），預設 `40` |
| `offset_mm` | float | | 離頁緣（mm），預設 `3` |
| `pos_mm` | float | | 上下位置（mm），`0` = 垂直置中 |
| `angle_deg` | float | | 角度，預設 `0` |
| `opacity` | float | | 濃度 `0`~`1`，預設 `1` |
| `jitter_pos` | bool | | 每組高度亂數，預設 `false` |
| `jitter_angle` | bool | | 每組角度亂數（上限 ±8 度），預設 `false` |
| `seed` | int | | 亂數種子；`0` = 隨機 |

**角度是整個章先轉好才切片** —— 反過來（先切再各自旋轉）接縫會對不起來。**同一組內的片位置與角度完全一致**，否則拼不回去。

```bash
curl -X POST http://localhost:8765/tools/pdf-seam-stamp/api/pdf-seam-stamp \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@contract.pdf" -F "text=節省" -F "group=3" \
  -F "mode=side" -F "size_mm=45" -F "jitter_angle=true" \
  --output contract_seam.pdf
```

回應：蓋好騎縫章的 PDF。

### 掃描修正

把拍歪、掃歪的文件裁掉黑邊、拉正、去除不勻的底色。手機翻拍時會抓出紙張的
四個角做透視校正。**完全不用 AI 也不用 GPU**（傳統影像處理，CPU 約 0.8 秒/頁
@200 dpi）。

```text
POST /tools/doc-straighten/api/doc-straighten
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF、圖片（含手機拍的 HEIC）或文書檔 |
| `dpi` | int | | 處理解析度，150 / 200（預設）/ 300 |
| `binarize` | bool | | 轉成黑白。**預設關閉** —— 實測會讓中文的細筆畫消失、文字辨識率明顯下降；它的用途是縮小檔案 |
| `detect_quad` | bool | | 偵測紙張邊界做透視校正（預設開）。抓不到時自動退回只做拉正 |
| `enhance` | bool | | 清晰化：壓平不勻的底色與陰影（**預設開**）。實測手機翻拍的單邊硬陰影，文字辨識率 0.472 → 0.982；已經很平的掃描件開著也是零變動 |
| `size_w` / `size_h` / `size_unit` | str | | 輸出每頁的尺寸，`size_unit` 是 `px`（預設）或 `mm`；沒填或不合法 = 照拉正後的大小 |

```bash
curl -X POST http://localhost:8765/tools/doc-straighten/api/doc-straighten \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@scan.pdf" -F "dpi=200" \
  -o straightened.pdf -D -
# 回應標頭：
#   X-Straighten-Pages: 12
#   X-Straighten-Worst-Residual: 0.10      ← 修正後殘留的歪斜角（越接近 0 越好）
```

**`X-Straighten-Worst-Residual` 是驗收指標**：轉錯方向時「角度」看起來有變化，
只有殘留角會現形。正常應該在 0.2° 以內。

網頁介面走背景作業：`POST /tools/doc-straighten/load` 上傳 →
`POST /tools/doc-straighten/submit` 送出（回 `job_id`）→
`GET /api/jobs/{job_id}` 輪詢 → `GET /api/jobs/{job_id}/download` 取結果。
逐頁預覽是 `POST /tools/doc-straighten/preview`（回修正角度與殘留角）。

### PDF 頁面尺寸統一

把混合尺寸的頁面統一成同一種紙張。內容維持向量（文字仍選得到），不是轉成圖片。

```text
POST /tools/pdf-page-size/api/pdf-page-size
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF 或文書檔 |
| `paper` | str | | `a3` / `a4`（預設）/ `a5` / `b4` / `b5` / `letter` / `legal` / `tabloid` / `custom` |
| `custom_w_mm` `custom_h_mm` | float | | `paper=custom` 時的寬高（mm） |
| `orientation` | str | | `auto`（跟著原頁，預設）/ `portrait` / `landscape` |
| `fit` | str | | `scale`（縮放留白，預設，不會掉內容）/ `center`（置中不縮放，超出會裁掉）/ `crop`（放大填滿） |
| `align` | str | | `center`（預設）/ `top-left` |
| `keep_same` | bool | | 原本就是目標尺寸的頁面不動，預設 `true` |

```bash
curl -X POST http://localhost:8765/tools/pdf-page-size/api/pdf-page-size \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@tender.pdf" -F "paper=a4" -F "orientation=auto" -F "fit=scale" \
  --output tender_a4.pdf
```

回應：統一尺寸後的 PDF。

### PDF 多頁合一（N-up）

把多頁縮排到單頁（2-up / 4-up 等）。

```text
POST /tools/pdf-nup/api/pdf-nup
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF |
| `cols` | int | | 每頁欄數，預設 `2` |
| `rows` | int | | 每頁列數，預設 `1`（`cols × rows` 最多 64） |
| `paper` | str | | `a4`（預設）/ `a3` / `a5` / `b4` / `b5` / `letter` / `legal` / `custom` |
| `paper_w_mm` / `paper_h_mm` | float | | `paper=custom` 時的寬高（mm） |
| `orientation` | str | | `auto`（預設）/ `portrait` / `landscape` |
| `margin_mm` | float | | 四邊邊距（mm），預設 `10` |
| `gap_mm` | float | | 格子之間的間距（mm），預設 `5` |
| `direction` | str | | `ltr`（先左右再上下，預設）/ `ttb`（先上下再左右） |
| `reverse` | bool | | 倒序排列，預設 `false` |
| `auto_rotate` | bool | | 自動旋轉原頁以塞滿格子，預設 `true` |
| `page_align` | str | | 原頁在格子裡的位置：`center`（預設）/ `left-top` |
| `show_border` / `border_width_pt` / `border_color` | bool / float / str | | 格子框線，預設不畫、`0.5` pt、`#94a3b8` |
| `show_page_num` / `page_num_format` / `page_num_size_pt` | bool / str / float | | 在格子裡印原頁碼（`{n}` 原頁碼、`{t}` 總頁數），預設不印、`{n}`、`8` pt |
| `pad_blanks` | bool | | 最後一張不足時補空白格，預設 `true` |
| `show_crop_marks` / `crop_mark_len_mm` | bool / float | | 裁切標記，預設不畫、`4` mm |

數值會夾在合理範圍內；邊距與間距不會大到把格子擠沒。

```bash
curl -X POST http://localhost:8765/tools/pdf-nup/api/pdf-nup \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@slides.pdf" -F "cols=2" -F "rows=2" \
  -F "paper=A4" -F "orientation=landscape" \
  --output 4up.pdf
```

回應：N-up 後的 PDF。

### PDF 壓縮

縮小 PDF 檔案大小。

```text
POST /tools/pdf-compress/api/pdf-compress
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF |
| `preset` | str | | `gentle`（輕度）/ `balanced`（預設，平衡）/ `aggressive`（最小） |

```bash
curl -X POST http://localhost:8765/tools/pdf-compress/api/pdf-compress \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@large.pdf" -F "preset=balanced" \
  --output small.pdf
```

回應：壓縮後的 PDF。

### 掃描拼合

把多張掃描（如證件正、反面）中「有內容的區塊」自動偵測出來、保留原彩色，合成到同一張 A4 白底 PDF。排列方式由 `layout` 決定：預設依各塊在原掃描中的相對位置（重疊時不重排），或改成自動排列成互不重疊（需拖曳微調請改用網頁介面）。

```text
POST /tools/scan-merge/api/scan-merge
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `files` | file（可多個） | ✓ | 掃描檔，PDF / PNG / JPG / TIFF / WebP，各含一塊內容 |
| `whiten` | bool | | 是否把淡灰 / 微黃的掃描底色提亮成純白（不影響彩色內容），預設 `true` |
| `filename` | str | | 輸出檔名，預設 `scan-merge.pdf` |
| `layout` | str | | 排列方式：`original`（預設，依原始位置，可能重疊）或 `auto`（依上傳順序由上而下、由左而右排好，互不重疊；放不下時等比例縮小）。其他值回 `400` |

```bash
curl -X POST http://localhost:8765/tools/scan-merge/api/scan-merge \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "files=@id-front.jpg" -F "files=@id-back.jpg" \
  -F "whiten=true" -F "layout=auto" \
  --output id-merged.pdf
```

回應：單張 A4 白底 PDF 二進位。

**每一份都偵測不到內容區塊時回 `422`**（例如整張全白、或掃描時蓋子沒關的純黑）。
那不是請求格式的問題，而是「送進來的圖裡沒有東西可以拼」—— 訊息會說清楚是哪一種。

---

## 5. PDF 擷取與分析 API

### PDF 文字擷取

抽出 PDF 內所有文字（自動處理壞 CMap / OCR 雙層）。

```text
POST /tools/pdf-extract-text/api/pdf-extract-text
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF |

```bash
curl -X POST http://localhost:8765/tools/pdf-extract-text/api/pdf-extract-text \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@document.pdf" | jq
```

回應 JSON：逐頁文字 + 全文。

### PDF 圖片擷取

抽出 PDF 內嵌的所有圖片。頁面上看不到的圖片，檔名結尾是 `_hidden`。

```text
POST /tools/pdf-extract-images/api/pdf-extract-images
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF |

```bash
curl -X POST http://localhost:8765/tools/pdf-extract-images/api/pdf-extract-images \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@document.pdf" \
  --output images.zip
```

回應：圖片打包 ZIP。

### PDF 附件擷取

列出 / 抽出 PDF 內嵌附件（embedded files）。

```text
POST /tools/pdf-attachments/api/pdf-attachments
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF |

```bash
curl -X POST http://localhost:8765/tools/pdf-attachments/api/pdf-attachments \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@with_attachments.pdf" \
  --output attachments.zip
```

回應：附件清單 + 內容（ZIP）。

### PDF 中繼資料

讀取 / 清除 PDF metadata、XMP、書籤、註解、表單。

```text
POST /tools/pdf-metadata/api/pdf-metadata
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF |
| `clear_info` | bool | | 清除文件資訊（作者 / 標題 / 軟體等） |
| `clear_xmp` | bool | | 清除 XMP metadata |
| `clear_toc` | bool | | 清除書籤 / 目錄 |
| `clear_annots` | bool | | 清除註解 |
| `clear_forms` | bool | | 清除表單欄位 |

```bash
curl -X POST http://localhost:8765/tools/pdf-metadata/api/pdf-metadata \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@document.pdf" -F "clear_info=true" -F "clear_xmp=true" \
  --output cleaned.pdf
```

回應：未帶 clear_* 旗標 → 回 metadata JSON；帶旗標 → 回清除後的 PDF。

### PDF 字數統計

統計頁數、字數、詞數、閱讀時間與高頻詞。

```text
POST /tools/pdf-wordcount/api/pdf-wordcount
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF、辦公文件（.doc / .docx / .odt / .xls / .xlsx / .ods / .ppt / .pptx / .odp）或純文字（.txt / .md / .csv / .log / .json / .xml / .html） |

辦公文件會**先轉成 PDF 再統計** —— 頁數與每頁字數才是「真的印出來會長那樣」的
數字。因此這支端點在收辦公文件時需要 Office 引擎（OxOffice / LibreOffice）。

```bash
curl -X POST http://localhost:8765/tools/pdf-wordcount/api/pdf-wordcount \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@document.pdf" | jq
```

回應 JSON（節錄）：

```json
{
  "filename": "document.pdf",
  "page_count": 12,
  "char_count": 18342,
  "word_count": 3521,
  "estimated_reading_minutes": 12.5,
  "per_page_chars": [/* ... */],
  "top_words_zh2": [/* ... */], "top_words_en": [/* ... */]
}
```

### 會議錄音轉逐字稿

把會議錄音或錄影轉成**帶時間與發言者**的逐字稿。辨識在外部語音服務（JTLW）
那側跑 —— **要先在管理區「語音服務（JTLW）」設定好**，沒設定回 **503**。

```text
POST /tools/meeting-transcribe/api/meeting-transcribe
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | 音訊 `.m4a` / `.mp3` / `.wav` / `.aac` / `.ogg` / `.opus` / `.flac`，影片 `.mp4` / `.mov` / `.mkv` / `.webm` |
| `language` | string | | `auto`（預設）或 BCP-47（`zh-Hant` / `en` / `ja` / `ko` …）。對方不支援時**送件當下**就回 400。`zh` / `zh-TW` 會換成 `zh-Hant` 再送出 |
| `num_speakers` | string | | 預設 `0` ＝ 讓它自己判。**建議就留 0** |
| `terms` | string | | **專有名詞或會議背景**（選填）：與會者姓名、公司與產品名稱、術語，一行一個，或用頓號 / 逗號 / 分號分隔；已知的聽錯寫法寫成「聽錯的寫法 → 正確寫法」一行；也可以寫幾句會議背景 |

**專有名詞**（v1.16.39 起）送給語音服務當專有名詞表，**用在校正**：寫對的照原樣保留，拼法相近的誤聽改成你寫的寫法（語音服務介面版本 2.8 起，只修標點的校正也會改）。一行寫一個最好（`Proxmox`、`PVE`、`Proxmox VE` 各一行）；聽成拼法差很多的寫法時校正不一定改得回來。**辨識時不參考這份清單**：語音服務實測過，清單上的詞沒出現在那場會議時，辨識會把它憑空插進逐字稿，所以不採用。重複的（不分大小寫）只留第一個、順序照你給的。最多 500 個，超過回 **400**，**不會安靜截掉**（被截掉的詞不會被用到，而呼叫端會以為送出去了）。

**已知的聽錯寫法**（v1.16.49 起）：已經知道會聽錯成什麼的，寫成一行「聽錯的寫法 → 正確寫法」（箭頭也可以寫 `->` 或 `=>`；好幾個聽錯的寫法用頓號 / 逗號分隔），例如 `Proksmox、Proxmux → Proxmox`。語音服務在校正之前照表換掉：不經過語言模型、任何校正等級都做，原始辨識層不變；拼法差很多、校正認不出來的誤聽靠這個才改得回來。英文要整個詞相符才換、不分大小寫，中文照字面 —— 中文的聽錯寫法太短的話可能換到別的詞裡面，請寫具體一點。正確寫法也會當成專有名詞送出。規則照語音服務：每個詞最多 20 個聽錯的寫法、每個 2～200 字；箭頭右邊只能寫一個詞（用頓號、逗號、分號、`|`、`／` 或一邊有空白的 `/` 隔開的算好幾個，`TCP/IP` 是一個詞）；聽錯的寫法不可以是清單上的另一個詞（照表換會把寫對的換掉；清單上寫成 `Proxmox VE / PVE` 的，`Proxmox VE` 與 `PVE` 各算一個詞）；同一個聽錯的寫法不可以對到兩個詞。違反時回 **400** 並講出是哪一行，不會送出去。一行有兩個以上箭頭、`#` 開頭或寫成句子的，照舊當會議背景。語音服務介面版本 2.9 起才收；舊版（或問不到版本）時不送，回應的 `variants_sent` 是 `false`。

寫成句子的行**不當成專有名詞送出**（v1.16.44 起）：有句號、驚嘆號、問號，或拆開之後有一段超過 40 字 / 10 個漢字的那一行，整行當會議背景 —— 一整句當成專有名詞，校正時照原樣保留、拿去比對拼法都沒有意義。「與會者：王小明、Bianca」這種行，冒號前面的標籤不送、後面照一串詞送；只有標籤的那一行（「與會人員如下：」）不送；`#` 開頭的標題行、一個字母都沒有的日期 / 時間 / 純數字也不送（v1.16.48）。整段原文放在回應的 `context`，轉送會議摘要時帶進會議背景。

**發言者分離用哪一種方法，看語音服務的版本**（v1.16.31 起）：語音服務的介面版本是 2.5 以上時，本系統會要求用 NVIDIA Nemotron 分辨發言者；2.4 以前（或問不到版本）時用原本的方法。回應的 `speaker_engine` 寫出這一件要求的是哪一種。語音服務在同一批真實辨識結果上量過（不指定人數）：中文 20 場「發言者搞錯」18.52% → 2.92%、英文 16 場 12.31% → 4.65%。

**同一個 `num_speakers` 在兩種方法下的意思相反**：

| | Nemotron（`speaker_engine` = `auto`） | 原本的方法（`legacy`） |
|---|---|---|
| 填的數字 | **只當上限**：分出來的人比它多才合併，比它少不動 | **硬分成那麼多群** |
| 填得比實際多 | 沒有影響 | 把主要發言者拆開 |
| 填得比實際少 | 把不同的人併成同一位 | 把不同的人併成同一位 |
| 建議 | 不確定就留 0；**寧可多填、不要少填** | 不確定就留 0；只講一兩句的人不要算進去 |

Nemotron 下指定正確人數與不指定的差距只有 0.01 個百分點（20 場、95% 信賴區間 [−0.03, 0.00]），**只能說「不輸」，不要為了「更準」去填它**。

新方法最多分出 8 位發言者。指定超過 8 位時，語音服務一定改用原本的方法；沒有指定時，只有新方法 8 個位置都用滿、而且原本的方法分出超過 8 位才會改用，否則照用新方法、最多分出 8 位。改用時原因寫在回應的 `diarization.reason`（代碼）與 `diarization.note`（說明）。確定超過 8 位的會議請指定人數。

**`auto` 只看錄音開頭約 30 秒的講話，決定整場用哪一種語言** —— 不是逐段判斷。
開頭若有人先講另一種語言（20 秒就夠），整場都可能辨識錯；開頭的靜音、雜音不影響。
已知整場的語言時請直接指定。
中英**整句**交錯的會議請指定佔多數的語言：另一種語言的整句大多無法正確辨識
（中文句子裡夾英文術語沒有問題）。

**這支是同步的** —— 37 分鐘的會議實測 7~8 分鐘（辨識 ＋ 發言者分離 ＋ 校正），
呼叫端的逾時要放寬。要背景處理請走網頁那條路
（`POST /upload` → `POST /start` → 拿作業編號輪詢 `/api/jobs/{id}`）。

| 狀態碼 | 意思 | 要做什麼 |
|---|---|---|
| **400** | 檔案格式不收、檔案是空的、專有名詞太多、聽錯的寫法寫得不對，或語音服務退回你帶的參數（`language` / `num_speakers` / 專有名詞） | 改參數；語言不確定就用 `auto` |
| **502** | 語音服務收下了但處理失敗（辨識失敗、結果是空的、它自己出錯） | 訊息裡有原因；一直發生請管理員查語音服務 |
| **503** | 還沒設定語音服務，或連不上 | 請管理員檢查「語音服務（JTLW）」設定與連線 |
| **504** | 等太久還沒結果（排隊超過 4 小時，或辨識超過上限） | 已經請對方取消；稍後再送 |

```bash
curl -X POST http://localhost:8765/tools/meeting-transcribe/api/meeting-transcribe \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@meeting.m4a" \
  -F "language=auto" \
  -F "num_speakers=0" \
  -F "terms=王小明、Bianca、Proxmox VE" | jq
```

回應 JSON（節錄）：

```json
{
  "source": {"filename": "meeting.m4a", "size_bytes": 17823213},
  "remote_job_id": "job_01M34PVW581P2QD3Q0YFT5Y903",
  "status": "succeeded",
  "uncorrected": false,
  "diarize_skipped": false,
  "speaker_engine": "auto",
  "diarization": {"requested": "auto", "engine": "nemotron", "note": null, "reason": null},
  "diarize_fallback": null,
  "diarize_saturated": false,
  "terms": ["王小明", "Bianca", "Proxmox VE"],
  "glossary": {"entries": 3, "keep_terms": 3, "asr_bias_terms": 0, "variants": 0},
  "variants": {},
  "variants_sent": false,
  "asr": {"model": "large-v3-turbo", "location": "gpu_server", "device": "cuda"},
  "context": "第四季備份規劃會議。\n王小明\nBianca\nProxmox VE",
  "layers": {"raw": 1045, "final": 1045, "speakers": 1045},
  "tasks": ["transcribe", "diarize", "correct"],
  "summary": {"correction_level": "punctuation_only",
              "correction": {"edited": 612, "variant_replacements": 0}},
  "upload_id": "3f9c0a1e5b7d4c2a9e8f6b1d0c3a5e7f",
  "retry_until": 1790000000.0,
  "segments": [
    {"seq": 1, "text": "各位早，我們開始。", "speaker": "S1",
     "start_ms": 1450, "end_ms": 2650}
  ]
}
```

**`segments` 是三層併起來的**：文字用校正後的、時間來自原始辨識層、
發言者來自 speakers 層，三層以 `seq` 對應。對不上的段落**不會硬湊** ——
寧可那一段沒有發言者，也不要把別人的名字貼上去。

`uncorrected` 為 `true` 代表**校正那一步失敗了**，你拿到的是原始辨識結果
（標點與錯字沒有修過）—— 這時候別把它當成校正過的內容去比對。

`diarize_skipped` 為 `true` 代表**這次用的辨識模式不做發言者分離**（例如台語模式）。
這時 `segments` 沒有 `speaker` 欄位，也不會把 `num_speakers` 送給語音服務。
辨識模式能做哪些處理以語音服務提供的清單為準，送件前會先查。

回應裡的 `speaker_engine` 是這一件**要求的**分離方法（`auto` 是 Nemotron、`legacy` 是原本的方法，沒做分離時是 `null`），`diarization` 是語音服務回報**實際用了哪一種**（介面版本 2.5 起才有，舊版是 `null`）。要求了 `auto` 而 `engine` 是 `legacy` 時，`note` 寫著原因（例如指定超過 8 人）。

回應裡的 `diarize_fallback` 只在要求了 Nemotron 卻改用原本的方法時才有，其他情況是 `null`：`reason` 是語音服務給的代碼（介面版本 2.6 起），`text` 是本系統依代碼挑的說明句子；代碼不認得或語音服務沒有給代碼時，`text` 是通用句子，`note` 附上語音服務的原文說明。

回應裡的 `diarize_saturated` 為 `true` 代表**新方法（Nemotron）的 8 個位置都用滿了**：實際發言者可能更多，有些人會被併進別人名下。確定超過 8 位時請帶 `num_speakers` 重送（語音服務介面版本 2.7 起才有這個訊號，舊版一律 `false`）。

回應裡的 `terms` 是這一件送出去的專有名詞（整理過的清單），`glossary` 是語音服務回報的用法：`entries` 收到幾個、`keep_terms` 幾個照原樣保持、`asr_bias_terms` 辨識時參考了幾個（平常是 0：辨識時不參考；只有語音服務的 GPU 伺服器不能用、改在服務本機辨識時才會大於 0）。沒送專有名詞時 `terms` 是空陣列、`glossary` 是 `null`。`context` 是 `terms` 那一欄的原文（含沒當成專有名詞的句子），沒填時是空字串。回應裡的 `asr` 是語音服務回報的辨識模型（`model`）、在哪裡跑（`location`：`gpu_server` 或 `api_host`）與裝置（`device`），語音服務介面版本 2.8 起才有，舊版或辨識失敗時是 `null`。

回應裡的 `variants` 是這一件寫的聽錯寫法（`{"Proxmox": ["Proksmox", "Proxmux"]}`，沒寫時是空物件），`variants_sent` 是有沒有真的送給語音服務（介面版本 2.9 起才收；`false` 時逐字稿沒有照表換）。換了幾處在 `summary.correction.variant_replacements`，語音服務收下幾個聽錯的寫法在 `glossary.variants`（這兩個也是 2.9 起才有）。

`speaker` 是代號（`S1` / `S2`…）。姓名對照是呼叫端自己的事；
網頁那條路可以點代號直接改成人名。

#### 補專有名詞、只重跑校正

轉完才發現人名或術語寫錯時，可以補專有名詞、**只重跑校正**（v1.16.41 起）：不重新辨識，`seq`、時間與發言者都不變，只有文字換成新的校正結果。

存好逐字稿之後，語音服務那邊會**再保留最多 24 小時**給你重跑（管理員可以在「語音服務（JTLW）」設定頁改短，0 ＝ 存好就請它刪除、不能重跑），之後本系統自動請它刪除。回應的 `retry_until` 是最晚還能重跑的時間（UNIX 秒；不能重跑時是 `null`），`upload_id` 是下面兩支要帶的編號。

```text
POST /tools/meeting-transcribe/retry
```

| 參數（JSON） | 類型 | 必填 | 說明 |
|---|---|---|---|
| `upload_id` | string | ✓ | 同步 API 回應裡的 `upload_id` |
| `terms` | string 或 string[] | ✓ | 專有名詞（**整份**，不是只有新增的，聽錯的寫法也要一起帶 —— 語音服務會用這一份取代原本的清單）；規則同送件時 |

回 `{"job_id": "…"}`，用 `/api/jobs/{id}` 輪詢；做完後 `GET /tools/meeting-transcribe/result/{upload_id}` 拿新的逐字稿（`retry.count` 是重跑過幾次）。

重跑只動校正，不重新辨識。聽成拼法差很多的寫法、校正認不出來的，寫成「聽錯的寫法 → 正確寫法」一行一起帶（語音服務介面版本 2.9 起照表換）。

| 狀態碼 | 意思 |
|---|---|
| **400** | 沒帶專有名詞、專有名詞太多，或聽錯的寫法寫得不對 |
| **409** | 不能重跑：已經請語音服務刪除（超過保留時間或已經按過「不用再改了」）、這次的辨識模式沒有校正、離刪除不到 15 分鐘，或正在重跑 —— 訊息會講是哪一種 |
| **503** | 還沒設定語音服務 |

```bash
curl -X POST http://localhost:8765/tools/meeting-transcribe/retry \
  -H "Authorization: Bearer YOUR_TOKEN" -H "Content-Type: application/json" \
  -d '{"upload_id": "UPLOAD_ID", "terms": ["王小明", "Bianca", "Proxmox VE", "Proksmox → Proxmox"]}'
```

不需要再重跑時，請語音服務**現在就刪除**它那份逐字稿（本系統這邊的逐字稿不受影響）：

```text
POST /tools/meeting-transcribe/done
```

```bash
curl -X POST http://localhost:8765/tools/meeting-transcribe/done \
  -H "Authorization: Bearer YOUR_TOKEN" -H "Content-Type: application/json" \
  -d '{"upload_id": "UPLOAD_ID"}'
```

回 `{"ok": true, "acked": true}`。`acked` 是 `false` 代表暫時連不上語音服務，本系統稍後會自動再通知一次。

---

### 會議摘要

把會議逐字稿整理成摘要、決議、待辦、風險與章節，**每一條都附段號**。

```text
POST /tools/meeting-summary/api/meeting-summary
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | 逐字稿：`.vtt` / `.srt` / `.json` / `.txt` / `.md` / `.docx` / `.odt` |
| `second_pass` | string | | `1`（預設）跑第二輪複審；`0` 只跑第一輪，快但漏抓與誤抓都會多 |
| `context` | string | | **會議背景**（選填，上限 4000 字）：主題、與會者與職稱、專有名詞說明，或你自己要交代的話 |
| `replacements` | string | | **分析前先換掉的寫法**（選填）：JSON 陣列 `[{"from": "Bianka", "to": "Bianca"}]`，通常是從下面 `/api/term-suggestions` 的建議裡挑的。不是 JSON 陣列回 **400** |

**`context` 只拿來讀懂逐字稿，不會變成項目的來源。**
知道「某某是營運副總、會議主席」對判斷誰在交辦、誰是負責人很有幫助，
但背景裡寫的事情**沒有在會議上發生過** —— 決議 / 待辦 / 風險 / 未決問題
一律只從逐字稿產生。除了提示裡明講之外，還有兩道機制擋著：
引用驗證（項目必須指得回逐字稿的段落，背景不在被比對的範圍裡），
以及「跟背景很像、而且明顯比跟逐字稿更像」就丟掉。
被丟掉的會計進 `dropped_count`。

**這支是同步的** —— 一場兩小時的會議要跑幾分鐘（約 30~60 次模型請求），
呼叫端的逾時要放寬。要背景處理請走網頁那條路
（`POST /upload` → `POST /start` → 拿作業編號輪詢 `/api/jobs/{id}`）。

需要先在管理區啟用 LLM；沒啟用回 **503**。逐字稿讀不出東西回 **400**
（訊息會說得出支援哪些格式）。

**時間戳記是選用的**：純文字逐字稿沒有時間時，摘要 / 決議 / 待辦照常有，
但 `speaker_stats` 會是空的、`charts` 不會包含 `speaker_share` 與 `timeline`
—— 那兩個要靠時間算，猜出來的數字不能用。

```bash
curl -X POST http://localhost:8765/tools/meeting-summary/api/meeting-summary \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@meeting.vtt" \
  --form-string 'context=會議主題：第四季預算
與會者
王小明：財務部經理，會議主席
李美華：法務專員' | jq
```

回應 JSON（節錄）：

```json
{
  "summary": { "text": "這場會議確認了第四季的預算…",
               "grounded": true, "unsupported": [] },
  "items": {
    "decisions": [
      { "text": "第四季預算維持原案", "segment_ids": [18, 19] }
    ],
    "actions": [
      { "text": "月底前把修訂版寄給法務", "owner": "李美華",
        "due_text": "月底", "segment_ids": [42] }
    ],
    "risks": [], "questions": [], "impacts": []
  },
  "chapters": [
    { "title": "預算討論", "start_seq": 1, "end_seq": 60,
      "start_ms": 0, "end_ms": 840000, "duration_ms": 840000,
      "segment_ids": [1, 2, 3], "percentage": 38.5 }
  ],
  "mindmap": [
    { "node_id": "c1", "parent_id": null, "label": "預算討論",
      "type": "topic", "segment_ids": [1] }
  ],
  "charts": ["timeline", "topic_share", "speaker_share", "mindmap"],
  "speaker_stats": {
    "王小明": { "speaking_ms": 512000, "percentage": 61.2,
                "turn_count": 24, "average_turn_ms": 21333,
                "chars": 4210, "char_pct": 58.3, "first_seq": 1 }
  },
  "dropped_count": 3,
  "llm_calls": 41,
  "context": "會議主題：第四季預算\n與會者\n王小明：財務部經理，會議主席\n李美華：法務專員",
  "source": { "filename": "meeting.vtt", "segments": 186 }
}
```

摘要的 `grounded` 表示摘要裡的數字與英文詞**在逐字稿裡都找得到**，找不到的列在 `unsupported`（中文的講法是否忠實只能靠人看與段號）。

回應裡的 `context` 是送進來的會議背景（去掉頭尾空白），**沒送就沒有這個欄位**；網頁匯出的文件會把它原文放在標題之後、摘要之前。

`dropped_count` 是**引用對不上原文而被丟掉的項目數** —— 每一條抽出來的內容
都要在它宣稱的段落裡找得到，找不到就不留。這個數字偏高時代表模型在編，
換一個模型會比調參數有效。

#### 依會議背景修正逐字稿的專有名詞

逐字稿常把人名、產品名寫錯（`Bianca` 寫成 `Bianka`、王小明寫成王曉明）。會議背景裡寫了正確的寫法時，這支可以找出逐字稿裡**可能**寫錯的地方，**只建議、不改、不存**，也不需要 LLM：

```text
POST /tools/meeting-summary/api/term-suggestions
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | 逐字稿（同上） |
| `context` | string | | 會議背景；沒給就沒有建議 |

```bash
curl -X POST http://localhost:8765/tools/meeting-summary/api/term-suggestions \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@meeting.vtt" \
  -F "context=與會者：王小明（財務長）、Bianca（PM）" | jq
```

```json
{
  "terms": ["王小明", "Bianca"],
  "suggestions": [
    {"from": "Bianka", "to": "Bianca", "count": 2, "seqs": [2],
     "example": "報價我已經寄給 Bianka 了，Bianka 會再確認。"},
    {"from": "王曉明", "to": "王小明", "count": 1, "seqs": [1],
     "example": "王曉明今天要報告第四季的預算。"}
  ]
}
```

比對規則是固定的，寧可少建議也不亂建議：英文差一兩個字母、或中間多了空白 / 連字號；中文三到八個字、**每個字讀音都對得上**（同音不同字）。只差大小寫、單複數、兩個字的詞、背景自己就這樣寫的、像兩個詞都說得通的，一律不建議。

挑好的放進 `/api/meeting-summary` 的 `replacements`，**分析之前**套用：英文照整個詞換（`Biankas` 不會被換掉一截），回應多一個 `replacements`（實際換了什麼、各幾處，一處都沒換到的不列）。網頁那條路匯出的 `.json` 附著逐字稿，換過的段落把原文留在 `orig_text`。

建議抓不到的寫法（辨識聽錯差太多，例如 `Groxmoxity` 應為 `Proxmox`）也可以自己放進 `replacements`，規則相同；英文換的時候**分大小寫**，要連小寫的 `groxmoxity` 一起換就另外放一組。

```bash
curl -X POST http://localhost:8765/tools/meeting-summary/api/meeting-summary \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@meeting.vtt" \
  -F "context=與會者：王小明（財務長）、Bianca（PM）" \
  --form-string 'replacements=[{"from": "Bianka", "to": "Bianca"}]' | jq '.replacements'
# → [{"from": "Bianka", "to": "Bianca", "count": 2}]
```

### PDF OCR

對掃描 PDF 做文字辨識，加上可選取的文字層。

```text
POST /tools/pdf-ocr/api/pdf-ocr
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF |
| `lang` | str | | 語言，例 `chi_tra+eng`（預設）/ `eng` / `chi_sim` |
| `dpi` | int | | 渲染解析度，預設 `300` |
| `skip_pages_with_text` | bool | | 已有文字層的頁略過，預設 `true` |

```bash
curl -X POST http://localhost:8765/tools/pdf-ocr/api/pdf-ocr \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@scan.pdf" -F "lang=chi_tra+eng" -F "dpi=300" \
  | jq
# → {"job_id": "...", "upload_id": "...", "download_url": "/api/jobs/.../download"}
```

回應：`job_id`（OCR 在背景跑）。用第 10 章的作業 API 輪詢，完成後從 `download_url` 下載加上文字層的 PDF。第一次使用會先下載辨識模型，要多等一段時間。

#### 外部 GPU OCR Server

管理員可在 `admin/ocr-langs → 外部 GPU 識別伺服器` 部署 `jt-ocr-server` 到 GPU 主機，jtdt 透過 HTTP 呼叫遠端 EasyOCR，速度比 CPU 快 10× 以上。設定相關 admin endpoints：

```text
GET  /admin/ocr-langs/deploy/install.sh        # 下載安裝腳本
GET  /admin/ocr-langs/deploy/uninstall.sh      # 下載解除安裝腳本
GET  /admin/api/ocr-langs/external/status      # 讀取目前設定
POST /admin/api/ocr-langs/external/save        # 儲存 URL / Token / Timeout / 啟用
POST /admin/api/ocr-langs/external/test        # 測試連接
```

啟用後 `/tools/pdf-ocr/*` 與內部呼叫 EasyOCR 的工具會自動走遠端 GPU，連線失敗自動退回本機。`jt-ocr-server` 自身對外端點：

```text
GET  /healthz        # 不需 token,回 GPU/VRAM 資訊
GET  /version        # 需 Bearer token
POST /ocr            # 需 Bearer token,multipart image + langs form
```

### PDF 註解整理

列出 PDF 所有註解（頁碼、類型、作者、內容、座標、時間）。

```text
POST /tools/pdf-annotations/api/pdf-annotations
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF |

```bash
curl -X POST http://localhost:8765/tools/pdf-annotations/api/pdf-annotations \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@reviewed.pdf" | jq
```

回應 JSON：每筆註解的詳細資訊。

### PDF 註解清除

移除 PDF 註解（可依類型 / 作者篩選）。

```text
POST /tools/pdf-annotations-strip/api/pdf-annotations-strip
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF |
| `types` | str | | 只清這些類型 CSV（`Highlight` / `Text` / `FreeText` ...），空白 = 全清 |
| `authors` | str | | 只清這些作者 CSV，空白 = 全清 |
| `mode` | str | | 處理模式 |

```bash
curl -X POST http://localhost:8765/tools/pdf-annotations-strip/api/pdf-annotations-strip \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@reviewed.pdf" -F "types=Highlight,Text" \
  --output clean.pdf
```

回應：清除後的 PDF。

### PDF 註解平面化

把註解燒進頁面內容流（收件方無法移除；表單欄位仍可填）。

```text
POST /tools/pdf-annotations-flatten/api/pdf-annotations-flatten
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF |

```bash
curl -X POST http://localhost:8765/tools/pdf-annotations-flatten/api/pdf-annotations-flatten \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@annotated.pdf" \
  --output flattened.pdf
```

回應：平面化後的 PDF。

### PDF 隱藏內容掃描

掃描 PDF 內的隱藏內容：JavaScript、嵌入檔案、外部連結、啟動外部程式、隱藏文字、註解、3D / 多媒體、沒有顯示的圖片、只露出一部分的圖片、裁切框外的內容。

```text
POST /tools/pdf-hidden-scan/api/pdf-hidden-scan
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF |
| `thumbs` | bool | | 「沒有顯示的圖片」、「只露出一部分的圖片」與「裁切框外的內容」每一項附縮圖（PNG data URL），預設 `false` |

```bash
curl -X POST http://localhost:8765/tools/pdf-hidden-scan/api/pdf-hidden-scan \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@document.pdf" | jq
```

回應 JSON：`findings`（各類的明細）與 `totals`（各類的數量）。

JavaScript 在 `findings.js_events`，每一段一項：`scope` 是 `document`（整份文件）或 `page`（屬於某一頁，`page` 是頁碼，從 1 起算），`kind` 是觸發的位置。只指定開檔時顯示哪一頁的設定不會列出。

沒有顯示的圖片在 `findings.hidden_images`，欄位是 `reason`、`pages`、`width`、`height`：

| `reason` | 說明 |
|---|---|
| `unused` | 列在頁面資源裡，沒有畫出來 |
| `orphan` | 沒有任何頁面用到 |
| `thumbnail` | 頁面內嵌的縮圖 |
| `outside-page` | 畫在頁面範圍外 |
| `tiny` | 縮到看不見 |
| `old-version` | 檔案內殘留的舊版本 |

不判斷被其他內容蓋住的圖片，以及放在關閉圖層的圖片。

只露出一部分的圖片在 `findings.clipped_images`，每張圖一項：

| 欄位 | 說明 |
|---|---|
| `pages` | 出現在哪幾頁，從 1 起算 |
| `width`、`height` | 圖片的寬高（畫素） |
| `visible` | 看得到的部分占整張圖的百分比 |

同一張圖在別處完整顯示，或沒露出來的部分只有單一顏色時不列出。

裁切框外的內容在 `findings.cropped_content`，每一頁一項：

| 欄位 | 說明 |
|---|---|
| `page` | 頁碼，從 1 起算 |
| `texts`、`images`、`drawings` | 框外的文字、圖片、線條或色塊各有幾處 |
| `text` | 框外文字的開頭，最多 80 個字 |
| `crop`、`media` | 裁切框與整張紙的寬高（pt） |

跨過裁切框邊緣的線條與色塊不列出。

### 加密紙本備份

**刻意沒有建立與還原的 API**：加密、金鑰分片、產生 PDF、讀 QR、還原全部在瀏覽器裡做，主機看不到內容、金鑰與分片（不會有任何端點收秘密）。對外只有下面這些不含秘密的端點。

```text
GET  /paper-backup/offline
GET  /paper-backup/offline.json
POST /tools/paper-backup/audit
```

- `GET /paper-backup/offline`：下載離線還原程式（一個 HTML 檔，按兩下就能用、不需連網）。要登入（啟用登入時），但不需要這支工具的權限；同一版本、同一語言的內容固定，回應標頭 `X-JTDT-SHA256` 是它的 SHA-256。語言跟著介面語言。
- `GET /paper-backup/offline.json`：離線還原程式的 `filename`、`size`、`sha256`。
- `POST /tools/paper-backup/audit`：瀏覽器建立 / 還原完成後記一筆稽核（`paper_backup_create` / `paper_backup_restore`）。只收這些欄位，多送任何欄位（例如標題、內容、分片）回 400：

| 欄位 | 說明 |
|---|---|
| `action` | `create` / `restore` |
| `backup_id` | 備份 ID（16 個小寫十六進位字元） |
| `t` / `n` | 門檻與份數（2 ≤ t ≤ n ≤ 16） |
| `mode` / `density` / `blocks` | 只在 `create`：`paper`（固定）、`low` / `medium` / `high`、主文件區塊數（1～2000） |
| `ok` | 只在 `restore`：是否還原成功 |

```bash
curl -OJ http://localhost:8765/paper-backup/offline \
  -H "Authorization: Bearer YOUR_TOKEN"
```

---

## 6. 表單與簽章 API

### PDF 表單填寫

自動辨識表單欄位並填入公司主檔資料。

```text
POST /tools/pdf-fill/api/pdf-fill
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | 待填的表單（PDF 或辦公文件） |
| `company_id` | str | | 公司主檔 ID（管理員建立；清單見下方）；空白 = 目前選用的那一家。**指定的公司不存在回 400**，不會改用別家公司的資料 |
| `font_id` | str | | 填寫字型 ID，預設 `auto` |

```bash
curl -X POST http://localhost:8765/tools/pdf-fill/api/pdf-fill \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@vendor_form.pdf" -F "company_id=acme" \
  --output filled.pdf
```

回應：填好的 PDF。

**列出可以用的公司**（只有編號與名稱，不含任何欄位資料）：

```text
GET /tools/pdf-fill/api/companies
```

```bash
curl -s http://localhost:8765/tools/pdf-fill/api/companies \
  -H "Authorization: Bearer YOUR_TOKEN" | jq
# → {"companies": [{"id": "acme", "name": "範例股份有限公司", "is_active": true}, ...]}
```

`is_active` 是沒指定 `company_id` 時會用的那一家。

### PDF 用印 / 簽名

在 PDF 上疊加印章 / 簽名圖。

```text
POST /tools/pdf-stamp/api/pdf-stamp
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF |
| `stamp_image` | file | | 印章 / 簽名圖（透明 PNG 佳）。跟 `asset_id` 二選一 |
| `asset_id` | str | | 改用資產庫裡的印章 / 簽名 / Logo（id 請向管理員取得：管理區的資產管理，或 `GET /admin/api/assets`）。跟 `stamp_image` 二選一 |
| `x_mm` | float | | 左下角 X 位置（mm） |
| `y_mm` | float | | 左下角 Y 位置（mm） |
| `width_mm` | float | | 寬度（mm） |
| `height_mm` | float | | 高度（mm） |
| `rotation_deg` | float | | 旋轉角度，預設 `0` |
| `page_mode` | str | | `all`（每頁）/ `first` / `last`，預設 `all` |
| `pages_json` | str | | 指定頁：JSON 陣列，0 起算頁碼（如 `[0,2,4]`）。提供時優先於 `page_mode`；超出範圍的頁碼會被忽略 |
| `placements_json` | str | | **每頁獨立位置**（選用）。JSON 陣列，每個物件自帶頁碼與座標 → 不同頁可放不同位置、**同一頁可放多個**。提供時會忽略 `x_mm` / `y_mm` / `width_mm` / `height_mm` / `rotation_deg` / `page_mode` / `pages_json`；**未提供則行為與舊版完全相同** |

```bash
curl -X POST http://localhost:8765/tools/pdf-stamp/api/pdf-stamp \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@contract.pdf" -F "stamp_image=@chop.png" \
  -F "x_mm=150" -F "y_mm=30" -F "width_mm=30" -F "height_mm=30" \
  -F "pages_json=[0,2]" \
  --output stamped.pdf
```

回應：蓋章後的 PDF。

位置欄位沒給時：用 `asset_id` 就照那顆章在資產庫設好的位置，上傳圖則是 105 / 250 / 30 / 30 mm。

```bash
# 用資產庫裡的公司大章，位置照資產庫的設定
curl -X POST http://localhost:8765/tools/pdf-stamp/api/pdf-stamp \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@contract.pdf" -F "asset_id=ASSET_ID" \
  --output stamped.pdf
```

透過 API 蓋的章跟網頁版一樣會存進「用印簽名歷史」（原檔與成品，稽核員可查）；上傳的印章圖不另外存檔，只記下指紋。

**每頁獨立位置（placements）**：適合多頁合約 / 續保單這種「每頁簽名位置不同、同一頁要簽好幾處」的情境。

| placement 欄位 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `page` | int | ✓ | 0 起算頁碼；超過該 PDF 頁數者自動跳過 |
| `x_mm` / `y_mm` | float | ✓ | 位置（mm） |
| `width_mm` / `height_mm` | float | | 尺寸（mm），預設 30×30 |
| `rotation_deg` | float | | 旋轉角度，預設 `0` |
| `asset_id` | str | | 這一處改用資產庫裡的某一顆章（沒給就用上面的 `stamp_image` 或 `asset_id`）。每一處都有自己的 `asset_id` 時不必上傳圖 |

```bash
# 第 1 頁蓋 2 處、第 3 頁蓋 1 處，第 2 頁不蓋
curl -X POST http://localhost:8765/tools/pdf-stamp/api/pdf-stamp \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@policy.pdf" -F "stamp_image=@sign.png" \
  -F 'placements_json=[
        {"page":0,"x_mm":40,"y_mm":250,"width_mm":20,"height_mm":20},
        {"page":0,"x_mm":150,"y_mm":100,"width_mm":20,"height_mm":20},
        {"page":2,"x_mm":100,"y_mm":150,"width_mm":25,"height_mm":25}]' \
  --output stamped.pdf
```

### PDF 浮水印

加文字或圖片浮水印，也可以把每一頁壓平成一張圖。

```text
POST /tools/pdf-watermark/api/pdf-watermark
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF |
| `text` | str | 擇一 | 浮水印文字 |
| `asset_id` | str | 擇一 | 站上既有的浮水印圖片或 Logo 的編號（由下面的 `/api/images` 列出） |
| `size_mm` | float | | 圖片長邊（mm），10–200，預設 `60` |
| `gap_mm` | float | | 平鋪時的間距（mm），0–200，預設 `30` |
| `opacity` | float | | 不透明度 0.05–1，預設 `0.25` |
| `rotation_deg` | float | | 旋轉角度，預設 `30` |
| `mode` | str | | `tile`（平鋪，預設）/ `single`（單一個） |
| `page_mode` | str | | `all`（每一頁，預設）/ `first`（只有第一頁）/ `last`（只有最後一頁） |
| `text_color` | str | | 文字顏色 hex |
| `text_size_pt` | float | | 字級（pt），預設 `18` |
| `text_wrap` | bool | | 文字太長、轉了角度後會超出頁面時自動換行，預設 `true`；`false` 一律一整行 |
| `flatten` | bool | | 每一頁合成一張圖，預設 `false`。壓平後文字不能選取或搜尋，連結、書籤、中繼資料不保留 |
| `flatten_dpi` | int | | 壓平的解析度，100–300，預設 `200` |

```bash
curl -X POST http://localhost:8765/tools/pdf-watermark/api/pdf-watermark \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@document.pdf" -F "text=機密" \
  -F "opacity=0.12" -F "mode=tile" \
  --output watermarked.pdf
```

回應：加浮水印後的 PDF。沒有壓平而來源檔有頁面上看不到的圖片時，標頭 `X-JTDT-Warnings` 會列出張數，例如 `[{"code": "hidden_images", "count": 2}]`。

列出可以當浮水印的圖片（只回編號與名稱，不回圖檔；不含印章與簽名）：

```text
GET /tools/pdf-watermark/api/images
```

回應：`{"images": [{"id", "name", "type", "is_default"}]}`，`type` 是 `watermark` 或 `logo`。

### PDF 編輯器

依 overlay JSON 模型把文字 / 圖片 / 形狀 / 遮罩燒進 PDF（含真刪 redaction）。

```text
POST /tools/pdf-editor/api/pdf-editor
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | 原 PDF |
| `model` | str (JSON) | ✓ | overlay 物件模型 JSON 字串 |

```bash
curl -X POST http://localhost:8765/tools/pdf-editor/api/pdf-editor \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@document.pdf" \
  -F 'model={"version":1,"pages":[{"page":0,"objects":[{"id":"o1","type":"text","x":100,"y":200,"w":120,"h":20,"text":"已蓋章","font_size":14,"color":"#cc0000"}]}]}' \
  --output edited.pdf
```

回應：套用 overlay 後的 PDF。模型格式詳見 web UI 的 pdf-editor。

**經 MCP（AI）呼叫時不收圖片**：`type` 是 `image` 或帶 `asset_id` / `existing_src` 的物件回 400。圖片可以是資產庫裡的印章、簽名，AI 用印另有規則，不可以從編輯器繞過。一般 API 呼叫不受影響。

座標與尺寸的單位是 pt（左上角為原點）。轉過的物件另外帶 `angle`（順時針角度）與 `quad`（轉完之後的四個角 `[[x,y],…]`，依序左上、右上、右下、左下）；文字、圖片、矩形、橢圓、白底、螢光筆都適用。圖片可帶 `opacity`（`0`~`1`）。

---

## 7. 安全與隱私 API

### PDF 加密

加使用者 / 擁有者密碼並設定權限。

```text
POST /tools/pdf-encrypt/api/pdf-encrypt
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF |
| `user_pw` | str | | 開啟密碼 |
| `owner_pw` | str | | 權限密碼 |
| `algorithm` | str | | `aes-256`（預設）/ `aes-128` / `rc4-128` |
| `allow_print` | bool | | 允許列印，預設 `true` |
| `allow_print_hq` | bool | | 允許高品質列印，預設 `false` |
| `allow_copy` | bool | | 允許複製內容，預設 `false` |
| `allow_modify` | bool | | 允許修改內容，預設 `false` |
| `allow_annotate` | bool | | 允許加註解，預設 `false` |
| `allow_form` | bool | | 允許填寫表單，預設 `false` |
| `allow_assemble` | bool | | 允許插入、刪除、旋轉頁面，預設 `false` |
| `allow_accessibility` | bool | | 允許螢幕報讀等無障礙工具讀取文字，預設 `true` |

```bash
curl -X POST http://localhost:8765/tools/pdf-encrypt/api/pdf-encrypt \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@document.pdf" -F "user_pw=open123" \
  -F "owner_pw=admin456" -F "algorithm=AES-256" -F "allow_print=true" \
  --output encrypted.pdf
```

回應：加密後的 PDF。

### PDF 解密

用密碼移除 PDF 加密。

```text
POST /tools/pdf-decrypt/api/pdf-decrypt
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | 加密的 PDF |
| `password` | str | | 開啟密碼；只有權限限制、沒有開啟密碼的 PDF 可以留空 |
| `use_filename_as_password` | bool | | 設為 true 時，用不含副檔名的檔名當密碼試 |
| `thsr_mode` | bool | | 設為 true 時啟用高鐵模式：台灣高鐵電子車票 PDF 的開啟密碼是出發日期，日期範圍內每一天都試 |
| `thsr_date_from` / `thsr_date_to` | str | 高鐵模式必填 | 日期範圍，`YYYY-MM-DD`；顛倒會自動對調，最多 800 天 |
| `thsr_date_format` | str | | 密碼的日期寫法，預設 `YYYYMMDD`（高鐵）；只能含 Y、M、D 與 `-` `/` `.` `_` 空白 |

密碼依序試：高鐵模式的日期 → 檔名 → `password`。

```bash
curl -X POST http://localhost:8765/tools/pdf-decrypt/api/pdf-decrypt \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@encrypted.pdf" -F "password=open123" \
  --output decrypted.pdf

# 高鐵模式：在 2026-08-01 到 2026-10-31 之間找出發日期
curl -X POST http://localhost:8765/tools/pdf-decrypt/api/pdf-decrypt \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@thsr-ticket.pdf" -F "thsr_mode=true" \
  -F "thsr_date_from=2026-08-01" -F "thsr_date_to=2026-10-31" \
  -OJ
```

回應：解密後的 PDF。高鐵模式解開的檔名是出發日期（例如 `20261108.pdf`，日期格式裡的 `/` `.` 換成 `_`），其他是 `<原檔名>_decrypted.pdf`。密碼都不對回 400；高鐵模式會說試了幾天。

### 文件去識別化

對 Word / PDF 文件偵測並遮蔽個資（regex / 可選 LLM）。

```text
POST /tools/doc-deident/api/doc-deident
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF / Word 文件 |
| `types` | str | | 要偵測的 PII 類型 CSV（身分證 / 電話 / email / 地址 ...），空白 = 預設集 |
| `mode` | str | | `mask`（遮罩，預設）/ `redact`（真刪）/ `replace`（換成假值） |
| `replacements` | str | | 僅 `replace`：JSON 物件 `{"原值": "指定的新值"}`。沒指定的一律自動產生 |
| `valid_checksum` | str | | 僅 `replace`：`1` 或 `true` = 產生可通過檢查碼的假值（見下方說明） |
| `custom` | str | | 自訂偵測規則，一行一條（格式見表格下方） |

`custom` 每一行是「標籤、`|`、regex」，例如 `代號|PROJ-\d+`；沒有 `|` 的整行當 regex。「重複裡面又有重複」的寫法（例如 `(a+)+`）會被拒絕（400）。

```bash
curl -X POST http://localhost:8765/tools/doc-deident/api/doc-deident \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@contract.pdf" -F "mode=mask" \
  --output deidentified.pdf
```

回應：去識別化後的檔案。

#### 替換模式（`mode=replace`）

把偵測到的資料換成另一個看起來正常、但不是真的值 —— 適合拿去測試系統、
給外部看的報表、教學範例。原文一樣是**真的刪除**。

沒有在 `replacements` 裡指定的值會**自動產生**，依欄位型別給對的樣子
（身分證、統編、手機、Email、信用卡、人名、地址、日期…），而且**同一個原值
在整份文件裡固定對應同一個假值**。

`valid_checksum` 預設不開，產生的假值**刻意不通過檢查碼**，絕不會撞到真人資料。
設成 `1` 之後身分證 / 統編 / 信用卡會算出正確的檢查碼（拿去測試系統不會被擋，
但算得出來的號碼有可能剛好是某個真人的）。Email 用 `example.com`、IP 用
`192.0.2.x`、MAC 用 `00:00:5E`，都是文件專用的保留範圍，兩種設定都安全。

```bash
curl -X POST http://localhost:8765/tools/doc-deident/api/doc-deident \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@contract.pdf" -F "mode=replace" \
  -F 'replacements={"0912345678":"0955555555"}' \
  -F "valid_checksum=1" \
  --output replaced.pdf
```

### 文字去識別化

對純文字偵測並遮蔽個資。

```text
POST /tools/text-deident/api/text-deident
```

Body（JSON）：

| 欄位 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `text` | str | ✓ | 待處理文字 |
| `mode` | str | | `mask`（預設）/ `redact` |
| `types` | array | | 要偵測的 PII 類型 ID 陣列，省略 = 預設集 |
| `custom_regex` | str | | 自訂偵測 regex |

```bash
curl -X POST http://localhost:8765/tools/text-deident/api/text-deident \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"text":"我的電話是 0912345678，身分證 A123456789","mode":"mask"}'
```

回應 JSON：遮蔽後文字 + 命中的 PII 清單。

---

## 8. 文字與比對 API

### 文字差異比對

比對兩段文字差異。

```text
POST /tools/text-diff/api/text-diff
```

Body（JSON）：

| 欄位 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `text_a` | str | ✓ | 舊版文字 |
| `text_b` | str | ✓ | 新版文字 |

```bash
curl -X POST http://localhost:8765/tools/text-diff/api/text-diff \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"text_a":"原始內容\n第二行","text_b":"修改內容\n第二行"}'
```

回應 JSON：每段差異的類型（`equal` / `insert` / `delete` / `replace`）與內容。

### 文件差異比對

比對兩份文件（PDF / Word）內容差異。

```text
POST /tools/doc-diff/api/doc-diff
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file_a` | file | ✓ | 舊版文件 |
| `file_b` | file | ✓ | 新版文件 |

```bash
curl -X POST http://localhost:8765/tools/doc-diff/api/doc-diff \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file_a=@v1.pdf" -F "file_b=@v2.pdf" | jq
```

回應 JSON：逐段差異結構。每一頁除了 `diff`（逐行的文字差異）之外還帶著：

| 欄位 | 說明 |
|---|---|
| `uid` | 這次比對的識別碼（**回應最上層**），拿去抓頁面圖 |
| `pages[].marks.a` / `.b` | 那一頁的差異框。每筆是 `{tag, line, rects}`，`tag` 是 `delete` / `insert` / `replace` |
| `pages[].marks[].rects` | `[x, y, w, h]`，**0~1 的比例**（不是畫素）—— 乘上你顯示的頁面圖尺寸就是位置 |
| `pages[].size.a` / `.b` | 該頁的 pt 尺寸 `[寬, 高]` |

抽不到文字座標時（掃描件、文字被轉成外框）`marks` 會是空陣列 ——
**那不代表沒有差異**，`diff` 那邊還是有的。

#### 頁面圖

```text
GET /tools/doc-diff/page-image/{uid}/{slot}/{page}
```

| 參數 | 說明 |
|---|---|
| `uid` | 上面那次比對回的識別碼 |
| `slot` | `a`（舊版）或 `b`（新版） |
| `page` | 從 1 開始 |

回 `image/png`（150 dpi）。Office 檔回的是**轉成 PDF 之後**的版面。
檔案過期會回 `410`；`uid` / `slot` / `page` 不合法一律 `404`。

```bash
curl -X POST http://localhost:8765/tools/doc-diff/api/doc-diff \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file_a=@v1.pdf" -F "file_b=@v2.pdf" > diff.json
UID=$(jq -r .uid diff.json)
curl -H "Authorization: Bearer YOUR_TOKEN" \
  "http://localhost:8765/tools/doc-diff/page-image/$UID/b/1" -o page1.png
```

### 清單處理

對文字清單做去重、排序、計數、集合運算等管線處理。

```text
POST /tools/text-list/api/text-list
```

Body（JSON）：

| 欄位 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `text` | str | ✓ | 每行一筆的清單文字 |
| `ops` | array | | 處理管線，每個元素 `{"op": "..."}`；op 可為 `dedup` / `sort` / `count` / `exclude` / `lower` / `upper` / `title` 等 |

```bash
curl -X POST http://localhost:8765/tools/text-list/api/text-list \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"text":"banana\napple\napple\ncherry","ops":[{"op":"dedup"},{"op":"sort"}]}'
```

回應 JSON：`{"lines": [...], "count": N, "original_count": M, ...}`。

**自訂正規式的限制**（清單處理的 `filter` 加 `"regex": true`、文字去識別化的 `custom_regex`、文件去識別化的 `custom`）：「重複裡面又有重複」（例如 `(a+)+`、`(\d+)*`）這種可能非常慢的寫法回 400；其他的放在專用的處理執行緒跑，同時太多件回 503，請稍後再試。

### 文件翻譯

把整份辦公文件翻成另一種語言，**回傳同格式、同版面的檔案** —— 只換文字，
不重排版面。支援 `.doc` / `.docx` / `.odt`、`.xls` / `.xlsx` / `.ods`、
`.ppt` / `.pptx` / `.odp`。

> **不收 PDF**：PDF 裡沒有段落，文字是定位好的碎片，換成長度不同的譯文之後
> 版面一定跑掉。要翻 PDF 請用下面的「逐句翻譯」。

```text
POST /tools/doc-translate/api/doc-translate
```

Form（multipart）：

| 欄位 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | 辦公文件（上列九種副檔名） |
| `target_lang` | str | | 目標語言，預設 `zh-TW` |
| `source_lang` | str | | `auto`（預設）/ `en` / `ja` / `ko` … |
| `domain` | str | | 領域提示（法律合約、醫療報告…），提升專業用詞準確度 |

```bash
curl -X POST http://localhost:8765/tools/doc-translate/api/doc-translate \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@contract.docx" \
  -F "target_lang=en" \
  -F "domain=法律合約" \
  -o contract_translated.docx
```

回應是**翻譯後的檔案本身**（`Content-Disposition: attachment`），格式與上傳的相同。

> 這個端點是**同步**的：整份翻完才回應，大檔會撞到反向代理的逾時。
> 網頁介面走的是背景作業版（`POST /tools/doc-translate/start`，
> 送出後用 `/api/jobs/{job_id}` 查進度，完成後到
> `GET /tools/doc-translate/download/{upload_id}` 取檔）。
>
> 需 admin 啟用 LLM 服務（`/admin/llm-settings`）。未啟用回 `503`。

### 逐句翻譯

走本地端 LLM 逐句翻譯。

```text
POST /tools/translate-doc/api/translate-doc
```

Body（JSON）：

| 欄位 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `text` | str | ✓ | 待翻譯文字 |
| `source_lang` | str | | `auto`（預設）/ `en` / `zh` / `ja` / `ko` ... |
| `target_lang` | str | | 目標語言，預設 `zh-TW` |
| `domain` | str | | 領域提示（提升專業詞彙準確度） |

```bash
curl -X POST http://localhost:8765/tools/translate-doc/api/translate-doc \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"text":"Hello world. This is a test.","source_lang":"auto","target_lang":"zh-TW"}'
```

回應 JSON：

```json
{
  "source_lang": "en",
  "target_lang": "zh-TW",
  "results": [
    {"src": "Hello world.", "translated": "你好，世界。", "error": ""},
    {"src": "This is a test.", "translated": "這是一個測試。", "error": ""}
  ]
}
```

> 需 admin 啟用 LLM 服務（`/admin/llm-settings`）。未啟用回 `503`。

#### 大量句子：背景作業版

上面那個端點是**同步**的：整份翻完才回應，句數一多就會撞到反向代理的逾時。
幾百句以上請改用背景作業 —— 送出後立刻拿到作業編號，翻譯在伺服器繼續跑，
**呼叫端可以離線**，之後再回來查進度與結果。

```text
POST /tools/translate-doc/start
GET  /tools/translate-doc/job/{job_id}?start=0
```

`start` 的 Body（JSON）：

| 欄位 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `sentences` | list[str] | ✓ | 已切好的句子陣列（自己切，或先用 `/extract-text`） |
| `source_lang` | str | | `auto`（預設）/ `en` / `zh` … |
| `target_lang` | str | | 目標語言，預設 `zh-TW` |
| `domain` | str | | 領域提示 |
| `filename` | str | | 顯示用的來源檔名（會出現在「我的作業」） |

```bash
JOB=$(curl -s -X POST http://localhost:8765/tools/translate-doc/start \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"sentences":["Hello world.","This is a test."],"target_lang":"zh-TW"}' \
  | jq -r .job_id)

curl -s "http://localhost:8765/tools/translate-doc/job/$JOB" \
  -H "Authorization: Bearer YOUR_TOKEN" | jq
```

查詢的回應：

```json
{
  "status": "running",
  "progress": 0.5,
  "message": "翻譯中… 1 / 2 句",
  "elapsed": 3.2,
  "total": 2,
  "start": 0,
  "results": [
    {"src": "Hello world.", "translated": "你好，世界。"},
    {"src": "This is a test."}
  ],
  "cancelled": false
}
```

* `status`：`pending` / `running` / `done` / `error` / `cancelled` / `interrupted`
* **原文一送出就查得到**（右側還沒翻好的項目沒有 `translated` 欄位），
  所以呼叫端可以邊跑邊顯示。
* `start=N` 只回第 N 筆之後的資料 —— 幾萬句時不必每次拉全部。
* 取消請用共用的作業端點：`POST /api/jobs/{job_id}/cancel`。
* 歸屬與其他作業端點一致：非擁有者一律 `404`。

### 公文撰擬

把白話需求寫成「簽」或「函」，或依來文與辦理方向擬「簽辦意見」。**回傳的是草稿**：段名、項次、結語、稱謂由程式排，內容由模型寫；草稿裡的金額、日期、法規、條號、文號與「業經核准」這類說法都拿去跟你送進來的內容比，找不到依據的放在 `issues`（不刪）。網頁介面在中文、英文、日文介面都可以用；不論介面語言，產出一律是繁體中文的臺灣公文格式。

```text
POST /tools/official-doc/api/official-doc
```

Body（JSON），三種模式共用：

| 欄位 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `mode` | str | | 模式：`sign`（簽，預設）/ `letter`（函）/ `endorse`（簽辦意見） |
| `length` | str | | 篇幅：`short`（精簡）/ `normal`（一般，預設）/ `long`（詳細） |
| `use_kb` | bool | | 設成 `true` 時先在公文知識庫裡找跟這件事相關的資料再撰寫（預設不查）。查得到哪些資料集依這把 Token 的使用者決定；只有用途是「業務依據」的資料算草稿的依據 |
| `use_history` | bool | | 設成 `true` 時先在**這把 Token 的使用者自己**的歷史案件裡找內容相近的（最多 3 件，取最新一版）當寫法參考（預設不查）。查不到別人的案件，管理員也一樣；歷史案件不算草稿的依據 |

簽（`mode=sign`）：

| 欄位 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `narrative` | str | ✓ | 需求敘述：用白話寫要辦的事（為什麼、要做什麼、多少錢、什麼時候），上限 4,000 字 |
| `unit` | str | | 承辦單位，寫進抬頭「簽　　於〇〇」 |
| `addressee` | str | | 陳核對象，一行一個（接在「敬陳」後面） |
| `closing` | str | | 主旨結語：`核示`（預設，「，簽請　核示。」）/ `鑒核` / `核准` / `none`（只加句號） |
| `with_date` | bool | | 設成 `true` 時，在抬頭下面加上今天的民國日期 |

函（`mode=letter`）：

| 欄位 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `narrative` | str | ✓ | 需求敘述：要請對方做什麼、期限、附件，上限 4,000 字 |
| `issuer` | str | | 發文身分：`agency`（公務機關，預設）/ `company`（企業發給政府機關）。企業時 `relation` 固定是 `company`（送什麼都不看），自稱「本公司」、稱對方 `貴〇`（看不出來時 `貴機關`），不用 `鈞〇`、不套簽的寫法；抬頭不寫檔號、保存年限、密等，地址、統一編號、聯絡人、署名用印沒填就標 `〔待補：…〕` |
| `org` | str | | 發文機關全銜（企業時是公司名稱），寫進標題 `〇〇〇　函` |
| `receiver` | str | | 受文者。稱謂取受文者名稱的最後一個字（`東湖區公所` → `貴所`） |
| `relation` | str | | 行文關係：`up`（上行，對上級機關）/ `peer`（平行）/ `down`（下行，對所屬機關）/ `people`（對人民或團體）/ `unknown`（不確定，預設）。稱謂與期望語都依它決定；`unknown` 時草稿把期望語與稱謂標成 `〔待確認：…〕`。企業發函由 `issuer=company` 決定，這裡不用送 |
| `closing` | str | | 期望語，**要屬於那個行文關係**（見下表），空的＝該行文關係的第一個；`relation=unknown` 時不收 |
| `speed` | str | | 速別：`普通件`（預設）/ `速件` / `最速件` |
| `doc_no` | str | | 發文字號（選填），例如 `府資字第1150000001號`，上限 200 字。沒送就留空，草稿不會自己編一個 |
| `copies` | str | | 正本（空的＝同受文者） |
| `cc` | str | | 副本 |
| `signature` | str | | 署名，例如 `局長　王○○` |
| `contact_fields` | object | | 聯絡資訊，一欄一個鍵（每一欄都可以不送）：`address` 地址、`tax_id` 統一編號（只有 `issuer=company` 才用）、`person` 聯絡人姓名、`person_label` 那一欄在草稿上的名稱（`聯絡人`（預設）或 `承辦人`）、`phone` 電話、`fax` 傳真、`email` 電子信箱。欄位名稱與順序由系統寫，沒送的欄不出現；值裡的換行收成一行 |
| `contact` | str | | 舊寫法：一行一項的文字，上限 500 字。有送 `contact_fields` 時不看這一欄。認得的行（地址、住址、聯絡人、承辦人、電話、傳真、電子信箱、統一編號…）分進各欄，**認不得的行不放進草稿**，列在回應的 `contact_unplaced` |
| `attachments` | str | | 附件 |
| `org_codes` | object | | 機關名稱對機關代碼的對照（選填）：鍵是機關全銜、值是機關代碼（例如 `Q1000000`），最多 40 筆，匯出 DI 檔時用。只存名稱寫在發文機關、受文者、正本或副本裡，而且公文電子交換系統地址簿裡那個代碼就是這個名稱的；對不上的不存（不回錯） |

| `relation` | 稱謂 | 可用的期望語 |
|---|---|---|
| `up` | `鈞〇`（`鈞府`、`鈞部`） | `請　鑒核` / `請　核示` / `請　鑒察` / `請　核備` |
| `peer` | `貴〇` | `請　查照` / `請　查照辦理` / `請　查照見復` / `請　惠允見復` / `請　同意見復` |
| `down` | `貴〇` | `請　照辦` / `請　查照` / `請　轉知` / `請　確實辦理` |
| `people` | `台端`（團體用 `貴〇`） | `請　查照` / `請　照辦` |
| `company` | `貴〇`（看不出來時 `貴機關`） | `請　查照` / `請　惠予審查` / `請　惠予辦理` / `請　惠予同意` / `請　惠復` |

稱謂前空一格（挪抬）、`擬請　貴局` 與 `請求　貴局` 改成 `請　貴局` 都由程式處理。發文日期、檔號、密等**留空** —— 那些由公文系統發文時給；發文字號只寫你送的 `doc_no`，沒送也留空。

簽辦意見（`mode=endorse`）：

| 欄位 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `source` | str | ✓ | 來文內容（或你整理的來文大綱），上限 12,000 字 |
| `direction` | str | ✓ | 辦理方向：你打算怎麼辦理，上限 2,000 字。**沒填回 400** —— 同意、駁回或存查是你的決定，不替你決定 |
| `outline` | bool | | 設成 `true` 表示 `source` 是你整理的大綱，不是來文全文 |
| `units` | str | | 承辦/協辦單位 |
| `internal_deadline` | str | | 內部期限（跟來文的期限分開寫） |
| `fmt` | str | | 格式：`compact`（精簡一段，預設）/ `list`（條列） |
| `closing` | str | | 結尾：`陳核`（預設）/ `陳閱` / `none` |

依修改後的資料重新產生（三種模式都收，選填）：

| 欄位 | 類型 | 說明 |
|---|---|---|
| `facts` | array | 上一次回應的 `facts`（可以改過）。帶了就不再請模型整理資料，只撰寫一次。**伺服器會重新判斷每一項的狀態**：標成 `provided` 的，`quote` 要真的在 `narrative` / `source` 裡找得到，不然降成 `inferred` |
| `overrides` | object | 以欄位代號對應新的值，例如 `{"budget_source": "115年度資訊設備費"}`。改過的那一項狀態變成 `confirmed`，檢查拿它當依據；給空字串表示「沒有這項資料」 |

承辦單位、陳核對象等短欄位與 `overrides` 的值上限 200 字。**超過上限一律回 400 並講出上限與目前字數，不會自動截斷**（截掉的部分可能正好是期限或條件）；選項不在清單裡也回 400。

```bash
curl -X POST http://localhost:8765/tools/official-doc/api/official-doc \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"mode": "sign", "unit": "資訊室", "addressee": "主任秘書\n局長",
       "narrative": "本局資訊室兩台印表機已使用8年，經常卡紙，維修廠商表示零件已停產。擬以115年度資訊設備費新臺幣6萬元汰換雷射印表機2台，預計11月30日前完成採購。"}' | jq
```

回應 JSON（`facts` 節錄；這份草稿的說明多寫了一條你沒提到的法規，所以 `issues` 有兩條）：

```json
{
  "mode": "sign",
  "text": "簽　　於資訊室\n主旨：汰換資訊室雷射印表機2台，簽請　核示。\n說明：\n一、本局資訊室印表機已使用8年，經常卡紙，維修廠商表示零件已停產。\n二、經費由115年度資訊設備費支應，並依政府採購法第49條辦理。\n擬辦：擬購置雷射印表機2台，預算新臺幣6萬元，於11月30日前完成採購。\n敬陳\n主任秘書\n局長",
  "facts": [
    { "key": "amount", "label": "金額", "value": "新臺幣6萬元",
      "quote": "新臺幣6萬元", "status": "provided" },
    { "key": "budget_source", "label": "經費來源", "value": "115年度資訊設備費",
      "quote": "115年度資訊設備費", "status": "provided" }
  ],
  "issues": [
    { "code": "law_unsupported", "severity": "error",
      "message": "法規「政府採購法」不是你提供的，請確認是否適用，或刪除。",
      "template": "法規「{0}」不是你提供的，請確認是否適用，或刪除。",
      "args": ["政府採購法"], "snippet": "政府採購法" },
    { "code": "article_unsupported", "severity": "error",
      "message": "「第49條」不是你提供的條號，請確認或刪除。",
      "template": "「{0}」不是你提供的條號，請確認或刪除。",
      "args": ["第49條"], "snippet": "第49條" }
  ],
  "llm_calls": 2
}
```

簽辦意見：

```bash
curl -X POST http://localhost:8765/tools/official-doc/api/official-doc \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"mode": "endorse", "units": "資訊室", "direction": "擬由資訊室填報後函復",
       "source": "嘉禾市政府115年10月1日府資字第1150012345號函：請各機關於115年10月20日前填報資訊設備盤點資料，逾期視同無資料。"}' | jq '.text'
# → "嘉禾市政府函請各機關於115年10月20日前填報資訊設備盤點資料，擬由資訊室填報後函復，陳核。"
```

函：

```bash
curl -X POST http://localhost:8765/tools/official-doc/api/official-doc \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"mode": "letter", "org": "嘉禾市資訊局", "receiver": "嘉禾市東湖區公所",
       "relation": "down", "closing": "請\u3000照辦", "cc": "本局資訊管理科",
       "signature": "局長\u3000王○○", "attachments": "資訊資產清冊1份",
       "contact_fields": {"address": "嘉禾市文化路1號", "person_label": "承辦人",
                          "person": "王小明", "phone": "(02)1234-5678"},
       "narrative": "請各區公所於115年10月20日前填報資訊資產清冊，以電子郵件回傳。"}' | jq -r '.text'
```

回應欄位：

| 欄位 | 說明 |
|---|---|
| `text` | 草稿全文（純文字，可以直接貼進公文系統）。沒提供的必要資料寫成 `〔待補：…〕`、互相矛盾的寫成 `〔待確認：…〕`，不會自行補上或擇一 |
| `facts` | 資料表，每一項是 `{key, label, value, quote, status}`。狀態有五種：`provided`（原文有，`quote` 是原文裡的那一段）、`inferred`（模型推論的，要確認）、`missing`（未提供）、`conflict`（矛盾，另有 `values` 列出各種寫法）、`confirmed`（你在 `overrides` 改過的，原本的值記在 `was`） |
| `issues` | 檢查結果，依嚴重度排序。嚴重度有三種：`error`（找不到依據，或草稿還寫著你改掉的舊值）、`todo`（待補、待確認）、`hint`（建議）。每一條的 `message` 是填好的中文，`template` 與 `args` 是同一句的樣板與參數（要自己翻譯時用），`snippet` 是草稿裡的那一段原文 |
| `llm_calls` | 這次呼叫了模型幾次（回答不合格式而重問也算） |
| `references` | 有 `use_kb` 或 `use_history` 時參考了哪些資料：`{id, title, dataset_name, version_label, locator_text, heading, purpose, text, source_url, used}`。`purpose` 是 `substantive_basis`（業務依據，**只有這一種算依據**）/ `format_reference`（格式與用語參考）/ `style_example`（寫作範例）/ `past_case`（自己的歷史案件，另有 `case_id`、`case_rev`、`case_updated`）；`used` 是模型說它有引用。兩個都沒用時是空陣列 |
| `kb_note` | 公文知識庫的狀況：空字串（正常，或沒用公文知識庫）/ `none`（找不到相關資料）/ `failed`（查詢失敗；草稿照樣產生，只是沒有參考資料，原因寫在服務記錄） |
| `history_note` | 歷史案件的狀況：空字串（正常，或沒用歷史案件）/ `none`（自己的案件裡沒有相近的）/ `failed`（查詢失敗；草稿照樣產生） |
| `contact_unplaced` | 用舊寫法 `contact` 送的聯絡資訊裡，對不到任何欄位、沒有放進草稿的那幾行（陣列；都對得到時是空陣列） |

| `code` | 意思 |
|---|---|
| `qty_unsupported` / `date_unsupported` | 金額、數量或日期在你給的內容裡找不到（萬元換算、中文數字、民國與西元都會換算後再比） |
| `law_unsupported` / `article_unsupported` / `docno_unsupported` | 法規名稱、條號、文號不是你提供的 |
| `claim_unsupported` | 「業經核准」「已決標」「依法應」「驗收合格」「免罰」「不可抗力」這類把事情寫成已確定的說法，你沒有這樣寫。你在需求裡寫的「不要寫成已經核准」是寫作指示，不算你有寫 |
| `word_unsupported` | 草稿寫了「含稅」「未稅」，你提供的內容裡沒有 |
| `placeholder` | 草稿裡的 `〔待補：…〕` / `〔待確認：…〕`，送出前要補上 |
| `missing_fact` | 缺了該有的資料：要花錢卻沒寫金額或經費來源、沒寫目的或辦理方式、沒寫期程；函還有沒填受文者或發文機關（企業發函是公司名稱） |
| `relation_unknown` | 函的行文關係是「不確定」，期望語與稱謂要送出前確認 |
| `salutation` | 函的稱謂跟行文關係不合（上行文寫了 `貴〇`、非上行文或企業發的函寫了 `鈞〇`） |
| `company_wording` | 企業發的函寫了機關內部簽的用語（`擬辦`、`簽請`、`陳核`）或機關的自稱（`本局`） |
| `action_not_in_direction` / `action_negated` | 簽辦意見的 `擬…` 裡出現你的辦理方向沒有的動作，或你明講不要的動作（例如方向寫 `不用轉知`，草稿寫 `擬轉知`） |
| `missing_section` | 簽沒有「主旨」段（`error`）或「擬辦」段（`hint`） |
| `long_subject` | 主旨超過 120 字 |
| `omitted` | 原文提到的數字、日期或你自己寫的條號，草稿裡沒寫到 |
| `proposal_no_approval` | 簽的擬辦沒有寫請主管同意什麼（`擬請同意…`） |
| `weekday_mismatch` | 日期與星期對不上（沒寫年份的以今年算，訊息會講出來）；不會替你改 |
| `date_past` | 期限已經過了（寫成 `…前` 的期限；`原本預計…前` 這種舊期限不算） |
| `attachment_mentioned` | 函：你的內容提到要附東西，附件欄卻是空的 |
| `stale_value` | 你在 `overrides` 改過的值，草稿還寫著舊的 |
| `injection_suspect` | 來文裡有一段像是寫給 AI 的指令。那一句在送模型之前已經拿掉，也不拿來當依據；草稿仍要逐句核對 |

**檢查驗不到語意**：因果寫反、結論寫錯只能靠人看；`issues` 是空的不代表草稿是對的，送出前一定要人工核對。

狀態碼：欄位不對（必填沒填、超過上限、選項不在清單裡）回 **400**；LLM 沒啟用回 **503**；模型呼叫失敗，或連問兩次都沒照格式回答，回 **502**（訊息是固定的一句，原因只寫進服務記錄）。

**這支是同步的**（一份約 2～4 次模型請求），呼叫端的逾時要放寬。要背景處理、或要改完草稿再檢查與匯出，走下面網頁用的那條路。

#### 背景作業與匯出（網頁用的那條路）

這幾支一樣可以帶 Bearer token 呼叫；**每一支都要帶案件編號（`case_id`），而且只拿得到自己的案件**。

| 端點 | 說明 |
|---|---|
| `POST /tools/official-doc/start` | 欄位同上（JSON）。回 `{"job_id": "...", "case_id": "...", "contact_unplaced": [...]}`；用 `/api/jobs/{job_id}` 查進度，完成後作業的結果檔是 ODT 草稿（`/api/jobs/{job_id}/download`） |
| `GET /tools/official-doc/result/{case_id}` | 取結果：`{case_id, mode, inputs, title, draft, created_at}`，`draft` 是 `{mode, text, facts, issues, content, llm_calls}`；過期或被清掉回 **410** |
| `POST /tools/official-doc/check` | 送 `{"case_id": "...", "text": "改過的草稿"}`，回 `{"issues": [...]}`：拿目前的文字重新檢查，**不呼叫模型**；依據是建立案件時你送進來的內容 |
| `POST /tools/official-doc/export` | 送 `{"case_id": "...", "text": "...", "fmt": "odt", "title": "...", "draft_mark": true, "extras": {...}}`，回檔案。格式（`fmt`）有 `txt` / `odt` / `docx` / `pdf` / `png` / `svg` / `json` / `di`；照**送來的文字**匯出，也就是你改過的版本 |
| `POST /tools/official-doc/di-preview` | 送 `{"case_id": "...", "text": "...", "title": "..."}`，回 `{filename, mode, root, dtd, xml, notes, valid, errors}`：跟匯出 `di` 同一支產生器，`xml` 就是下載拿到的那一份；`valid` 是有沒有通過 DTD 檢查，`notes` 是注意事項（`{code, args}`，例如沒對到機關代碼的機關） |
| `POST /tools/official-doc/exchange-plan` | ZIP 交換包（DI＋交換表單 SW＋附件，給用公文電子交換系統發文的企業）產生之前先看：送 `{"case_id": "...", "text": "..."}`，回 `{recipients, reasons, messages, max_bytes, max_files, exts, dm_codes}`。`recipients` 是正本、副本每一個機關的 `{name, kind, code, attached, included, reason}`：`included` 為 false 時 `reason` 是 `no_code`（沒對到機關代碼）、`not_exchangeable`（地址簿標示目前無法電子交換）、`internal`（本機關內部單位）或 `duplicate`（代碼重複）。只做函，簽回 400 |
| `POST /tools/official-doc/exchange-package` | multipart：`case_id`、`text`、`title`、`attachments`（可多個，最多 20 個；PDF、ODF、Office、純文字、圖片）；選填 `dm_code`（文書訊息：`4` 修正重發、`5` 錯發、`6` 測試）、`dm_memo`、`presentation=true`（放進本文呈現檔 PDF，需要 Office 引擎）、`add_to_register=true`（加進收發文登記）。回 zip，內含 `<號碼>.di`、`<號碼>.sw` 與改名後的附件 `<號碼>_ATTCH1.pdf`…（號碼取自發文字號，沒有字號時用月日時分）；附件在 DI 裡以 NDATA 實體宣告。DI、SW 與附件合計、zip 本身都不可超過 2 MB（公文電子交換系統的上限）。沒有任何可以交換的機關、超過上限、附件格式不收 → 400，`detail` 是 `{code, args, message}`。標頭 `X-Jtdt-Exchange-Recipients` / `X-Jtdt-Exchange-Skipped` 是放進與沒放進交換表單的機關數。**只產生檔案，不送交換中心** |
| `GET /tools/official-doc/orgs` | 查機關名稱（公文電子交換系統地址簿，管理員下載過才有）：參數 `q`（名稱或代碼開頭）與 `limit`（1 到 2000，預設 10），回 `{"orgs": [{"name": "...", "id": "...", "exchangeable": true}], "exact": "...", "total": 23, "max": 2000}`；`exchangeable` 為 false 是地址簿標示這個機關目前無法電子交換（STATUSCODE 為 F 或 D，紙本照寄）；`exact` 是名稱完全相同而且只有一筆時的機關代碼，同名好幾個就是空的；`total` 是符合的總筆數（清單只列前幾筆時用來講出還有幾筆沒列），`max` 是一次最多列幾筆。排序：名稱完全相同的在前，接著是主機關，內部單位排在後面 |
| `POST /tools/official-doc/extract-text` | multipart `file` → `{"text": "...", "chars": 11, "filename": "..."}`：從 PDF、Word（`.docx` / `.doc`）、ODT、RTF、純文字（`.txt` / `.md`）抽出文字給你貼進欄位，**檔案不留**；上限 20 MB |
| `GET /tools/official-doc/api/cases` | 歷史案件清單：`{"cases": [...], "show_owner": false, "limit": 500}`，新的在前。查詢參數 `q`（比對名稱、標題、文號、案件編號）與 `mode`（`sign` / `letter` / `endorse`）都選填。每一筆有 `case_id`、`name`、`title`（檔名用，主旨前 20 字）、`subject`（主旨整句）、`doc_no`（文號；函撰擬時填的發文字號、DI 匯入的函與簽會自動帶入，之後可以補填或改）、`mode`、`latest_rev`、`issues`、`created_at`、`updated_at`、`deleted`、`imported`（從 DI 檔匯入的）、`di_ok`（下載得到 DI 檔嗎）；管理員拿到的是每個人的（含已刪除），多一個 `owner` |
| `GET /tools/official-doc/case/{case_id}` | 一個案件的清單資料，加上 `has_result` 與 `job`（最近一件作業的 `{id, status}`，還在跑時可以接著查進度） |
| `POST /tools/official-doc/case/{case_id}/rename` | 送 `{"name": "..."}` 改名（最多 80 字，超過回 **400**，不截斷）；空字串＝用草稿的標題 |
| `POST /tools/official-doc/case/{case_id}/doc-no` | 送 `{"doc_no": "..."}` 補填或修改案件的文號（例如簽送出去之後在公文系統取的號），回清單那一筆。最多 60 字，超過或不是文字回 **400**，不截斷；空字串＝清掉。只是案件的紀錄，**不改草稿** |
| `DELETE /tools/official-doc/case/{case_id}` | 刪除案件：之後本人查不到、打不開；真的從磁碟移除照「檔案保留 / 清理」的公文撰擬案件保留期（預設 365 天，從刪除那天起算） |
| `GET /tools/official-doc/case/{case_id}/di` | 下載案件**最新那一版**的 DI 檔（檔名是案件名稱或標題）；簽辦意見沒有 DI 檔，回 **400**。標頭 `X-Jtdt-Di-Valid` 是有沒有通過 DTD 檢查，`X-Jtdt-Di-Notes` 是注意事項有幾條 |
| `POST /tools/official-doc/cases/di` | 送 `{"case_ids": ["...", "..."]}`（最多 100 件），回 zip，一件一個 DI 檔。簽辦意見與還沒有草稿的略過：打包了幾件在標頭 `X-Jtdt-Di-Count`，略過幾件在 `X-Jtdt-Di-Skipped`；全部都略過回 **400**。**任何一件不是你的就整批回 404** |
| `POST /tools/official-doc/cases/import` | multipart `files`（可以好幾個，DI 檔或整包 zip，一次最多 50 份），每一份 DI 檔變成一件歷史案件，擁有者是上傳的人。回 `{"imported": [{filename, case_id, title, mode, mode_name, notes, issues}], "failed": [{filename, code, args, error}], "skipped": 2}`：讀不進來的一份不影響其他份；`skipped` 是壓縮檔裡不是 DI 檔的檔案數。只收函與簽；讀檔時不展開實體、不連網路，每份上限 1 MB |
| `POST /tools/official-doc/incoming/read` | 收到的電子公文：multipart `files`（整包 zip，或本文與附件，合計最多 100 MB；本文是 `.di`，或修正草案的 PDF ＋ `.sw`）。回 `{upload_id, format, fields, text, attachments, notes, has_presentation}`：`attachments` 每一項有 `index`、`name`、`size`、`status`（`ok` / `missing` / `mismatch` / `risky` / `empty` / `extra`），`notes` 每一項有 `code`、`args`、`message`。讀不了回 **400**，`detail` 是 `{code, args, message}`。不驗證電子簽章；上傳的檔案是暫存檔，過期後以下端點回 **410** |
| `GET /tools/official-doc/incoming/{upload_id}/pdf` | 可以列印的 PDF，加印頁碼、騎縫標識與「電子公文交換戳記」（`format` 是 `pdf` 的只加印電子收文時間）；`?marks=false` 不加。包裡沒有本文呈現檔時需要 Office 引擎，沒有引擎回 **503** |
| `GET /tools/official-doc/incoming/{upload_id}/attachment/{index}` | 下載一個附件（`index` 來自 `attachments`）；公文列了但包裡沒有的回 **404** |
| `GET /tools/official-doc/incoming/{upload_id}/prefill` | 來文整理成公文撰擬的輸入 `{mode, inputs}`；`?as=endorse`（預設，簽辦意見）或 `?as=letter`（復函） |
| `POST /tools/official-doc/incoming/{upload_id}/register` | 把這份來文加進收發文登記，選填 `{"due_date": "YYYY-MM-DD"}`。回 `{id}` |
| `POST /tools/official-doc/notice/preview` | 開會、會勘通知單：送表單欄位，回 `{text, recipients, reasons}`。`kind` 是 `meeting` 或 `site`；必填 `org`、`subject`、`date`（YYYY-MM-DD）、`start`（HH:MM）、`place`、`host`、`attendees`；選填 `end`、`receiver`、`host_title`、`contact`、`contact_title`、`phone`、`observers`、`cc`、`notes`、`doc_date`、`doc_no`、`speed`、`attachment`、`signature`、`org_codes`。多個機關用 `、` 隔開。星期由程式計算，不使用語言模型。欄位不對回 **400**，`detail` 是 `{code, args, message}` |
| `POST /tools/official-doc/notice/export` | 同一份欄位加 `format`：`pdf`、`docx`、`odt` 或 `di`。前三種需要 Office 引擎的回 **503** |
| `POST /tools/official-doc/notice/package` | 通知單的 ZIP 交換包，multipart：`inputs`（上述欄位的 JSON）、`attachments`，以及 `dm_code`、`dm_memo`、`presentation`、`add_to_register`，意義與限制同 `exchange-package` |
| `GET /tools/official-doc/register/list` | 收發文登記，只列自己的：`?direction=in&status=open&q=`（`direction` 是 `in` 或 `out`，`status` 是 `open` 或 `done`，都可以不給）。每一筆的 `deadlines` 是 `{code, at, state}`，`state` 為 `later`、`soon` 或 `over` |
| `GET /tools/official-doc/register/export.csv` | 同樣條件匯出 CSV |
| `POST /tools/official-doc/register` | 新增一筆：`{"direction": "in", "subject": "...", "org", "doc_no", "event_at", "due_date", "note", "track", "recipients"}`，`subject` 必填 |
| `GET /tools/official-doc/register/{id}` | 取得一筆；不是自己的一律 **404** |
| `POST /tools/official-doc/register/{id}` | 修改：只送要改的欄位。`recipients` 每一項的 `state` 是 `waiting`、`received` 或 `paper` |
| `DELETE /tools/official-doc/register/{id}` | 刪除（保留 365 天後才真正清除） |

案件（輸入、草稿、版本）存在伺服器上，照「檔案保留 / 清理」的保留期留著，不跟著暫存檔的保留期走。
別人的、不存在的、已刪除的案件一律回同一個 **404**（分得出來的話，就能拿任意編號問「這個案件存不存在」）。

匯出的細節：

* ODT 由程式直接產生，**不需要 Office 引擎**；Word 與 PDF（`docx` / `pdf`）經 Office 引擎轉，沒有引擎時回 **503**。
* 頁首預設標「草稿」，`draft_mark` 設成 `false` 就不標。檔名用 `title`（最長 40 字，檔名不能用的字元會拿掉），下載的檔名是 `<title>-草稿.<fmt>`。
* 字型用標楷體；伺服器上沒有標楷體時，PDF 改用其他楷體，再沒有就用明體。
* JSON 帶 `"format": "jtdt-official-doc"` 與 `"format_version": 1`，內容是整份案件；`draft.text` 換成送來的文字，`draft.issues` 依那份文字重新檢查。
* 電子公文 DI 檔（`di`）是政府電子公文的文書本文檔（XML），格式照檔案管理局〈文書及檔案管理電腦化作業規範〉104 版 DTD（函 `104_2_utf8.dtd`、簽 `104_5_utf8.dtd`），給承辦人匯入機關自己的公文系統，再照常取號、簽核、發文。發文日期、發文字號、文號留空就留空，有填就整串照放；機關代碼先用 `org_codes`，沒有才照名稱查地址簿（名稱完全相同而且只有一筆才填）。簽辦意見沒有 DI 檔，找不到「主旨：」那一行也產生不了，兩種都回 **400**。回應標頭 `X-Jtdt-Di-Valid` 是有沒有通過 DTD 檢查（`1` 或 `0`），`X-Jtdt-Di-Notes` 是注意事項幾條。
* 圖片（`png` / `svg`）跟 PDF 同一個版面：一頁時回那一張（PNG 200 dpi；SVG 的字轉成外框，沒有標楷體的電腦也長得一樣），多頁時一頁一張打包成 zip（`<title>-草稿-png.zip`），最多 30 頁。

版面加註（`extras`，選填；只用在 `odt` / `docx` / `pdf` / `png` / `svg`，**不會寫進草稿文字**，預覽圖也照著畫）：

| 欄位 | 說明 |
|---|---|
| `page_numbers` | 設成 `true` 時頁尾加「第○頁　共○頁」 |
| `binding_line` | 設成 `true` 時左側加裝訂線（虛線與「裝」「訂」「線」） |
| `copy_mark` | 左上角的標示：`正本` / `副本` / `抄本`；只有函才有 |
| `send_method` | 左上角的「發文方式：…」：`電子交換` / `郵寄` / `掛號郵寄` / `專差送達` / `親自送達` / `傳真` / `電子郵件`；只有函才有 |
| `delegate` | 署名下方印「本案依分層負責規定授權○○決行」的那幾個字（例如 `業務主管`），最多 20 字；只有機關發的函才有 |
| `receiver_address` | 受文者的郵遞區號與地址（開窗信封），印在「受文者」上面，最多 80 字；只有函才有 |
| `endorse_frame` | 設成 `true` 時加上單獨列印用的抬頭與承辦人欄：最上面 `簽辦意見` 與來文那一行（機關與文號），最下面承辦人與日期；只有簽辦意見才有。來文那一行由伺服器從案件的資料表取，送來的不收 |

選項不在清單上、字數超過回 **400**；不適用的欄位（例如簽送來 `copy_mark`）直接不用。

```bash
# 改完草稿之後重新檢查，再匯出 ODT
curl -X POST http://localhost:8765/tools/official-doc/check \
  -H "Authorization: Bearer YOUR_TOKEN" -H "Content-Type: application/json" \
  -d '{"case_id": "CASE_ID", "text": "簽　　於資訊室\n主旨：…"}' | jq '.issues'

curl -X POST http://localhost:8765/tools/official-doc/export \
  -H "Authorization: Bearer YOUR_TOKEN" -H "Content-Type: application/json" \
  -d '{"case_id": "CASE_ID", "text": "簽　　於資訊室\n主旨：…", "fmt": "odt", "title": "汰換印表機"}' \
  -o draft.odt

# 匯出電子公文 DI 檔（匯入機關的公文系統用）
curl -X POST http://localhost:8765/tools/official-doc/export \
  -H "Authorization: Bearer YOUR_TOKEN" -H "Content-Type: application/json" \
  -d '{"case_id": "CASE_ID", "text": "嘉禾市資訊局　函\n…\n主旨：…", "fmt": "di", "title": "盤點"}' \
  -o draft.di
```

需要先在管理區啟用 LLM（`/admin/llm-settings`）。`check`、`export`、`result` 與 `extract-text` 不呼叫模型。

---

## 9. 商務查詢 API

### 統編查詢（單筆）

依 8 位統一編號反查公司 / 機關名稱、地址、行業類別。

```text
POST /tools/vat-lookup/api/vat-lookup
```

Body（JSON）：`{"vat": "12345678"}`

```bash
curl -X POST http://localhost:8765/tools/vat-lookup/api/vat-lookup \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"vat":"12345678"}' | jq
```

回應 JSON 的欄位：

- 基本資料：`vat`、`name`、`address`、`org_type`、`category`、`industries`、`owner`、`status`（後兩項只有部分來源有）。
- 稅籍登記的其他資料（v1.16.92 起）：`hq_vat` 是總機構統一編號（分支機構才有）；`capital` 是資本額（元，整數）；`founded` 是設立日期（西元 `YYYY-MM-DD`）；`uses_invoice` 是否使用統一發票（`true` / `false`）。
- 沒有資料時是 `null`：政府機關與學校沒有這幾項；既有站台升級後要等下一次更新統編資料庫才有值。

找不到回 `404`。

### 統編查詢（path style）

同上，但用 GET + path 參數。

```text
GET /api/vat-lookup/{vat}
```

```bash
curl http://localhost:8765/api/vat-lookup/12345678 \
  -H "Authorization: Bearer YOUR_TOKEN" | jq
```

回應 JSON：同單筆查詢。

### 統編查詢（批次）

一次查多筆統編。

```text
POST /tools/vat-lookup/api/vat-lookup/batch
```

Body（JSON）：`{"vats": ["12345678", "23456789"]}`

```bash
curl -X POST http://localhost:8765/tools/vat-lookup/api/vat-lookup/batch \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"vats":["12345678","23456789"]}' | jq
```

回應 JSON：每筆查詢結果陣列。

### 電子發票掃描

解析電子發票 QR Code 內容。

```text
POST /tools/einvoice-scan/api/einvoice-scan
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | 含發票 QR Code 的圖片 / PDF |

```bash
curl -X POST http://localhost:8765/tools/einvoice-scan/api/einvoice-scan \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@invoice.jpg" | jq
```

回應 JSON：發票號碼、日期、金額、賣方統編等。

### 電子發票後端狀態

查 QR Code 解碼後端（zbar）是否可用。

```text
GET /tools/einvoice-scan/api/backend-status
```

```bash
curl http://localhost:8765/tools/einvoice-scan/api/backend-status \
  -H "Authorization: Bearer YOUR_TOKEN" | jq
```

回應 JSON：`{"available": true/false, ...}`。

### 送件前檢核

一次建案件、上傳檔案、開始檢核（背景作業）。案件會出現在工具頁的案件清單，跟網頁做的一樣。

```text
POST /tools/submission-check/api/submission-check
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `files` | file[] | ✓ | 要送出的文件，PDF / 辦公文件 / 圖片，一次最多 50 個、合計 200 MB |
| `case_name` | str | | 案件名稱 |
| `main_entity_name` | str | | 送件的公司或個人名稱（每份文件都會比對） |
| `main_entity_identifier` | str | | 它的統一編號或身分證字號 |
| `counterparty_name` | str | | 送件對象 |
| `case_number` | str | | 案號 |
| `deadline` | str | | 截止日，`YYYY-MM-DD` |
| `allow_llm` | bool | | 預設 `true`（站台設定了 LLM 才會用）；`false` 時不跑 LLM 文字、LLM 視覺兩層，報告裡標成略過 |

```bash
curl -X POST http://localhost:8765/tools/submission-check/api/submission-check \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "files=@quote.pdf" -F "files=@contract.pdf" \
  -F "main_entity_name=範例股份有限公司" -F "allow_llm=false" | jq
# → {"job_id": "...", "case_id": "...", "version": "v1", "result_url": "/tools/submission-check/result/.../v1", ...}

# 做完之後讀報告
curl -s http://localhost:8765/tools/submission-check/result/$CASE/v1 \
  -H "Authorization: Bearer YOUR_TOKEN" | jq '.summary'
```

回應：`job_id`、`case_id`、`version`、`result_url`（報告）、`case_url`（工具頁的案件畫面）。用第 10 章的 job API 等作業做完，再讀 `result_url`；報告是 JSON（`summary` 有分數、各層狀態，另有每份文件與跨文件的發現）。

### 送件前檢核 — 自家公司主檔

管理送件前檢核用的自家公司實體（CRUD）。

```text
GET    /tools/submission-check/api/self-entities
POST   /tools/submission-check/api/self-entities
PUT    /tools/submission-check/api/self-entities/{entity_id}
DELETE /tools/submission-check/api/self-entities/{entity_id}
```

POST / PUT 參數：`name`、`tax_id`、`address`、`aliases`、`type`、`note`。

```bash
# 列出
curl http://localhost:8765/tools/submission-check/api/self-entities \
  -H "Authorization: Bearer YOUR_TOKEN" | jq

# 新增
curl -X POST http://localhost:8765/tools/submission-check/api/self-entities \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "name=Acme 股份有限公司" -F "tax_id=12345678" \
  -F "address=台北市..." -F "type=company"

# 更新
curl -X PUT http://localhost:8765/tools/submission-check/api/self-entities/abc123 \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "name=Acme 國際" -F "tax_id=12345678"

# 刪除
curl -X DELETE http://localhost:8765/tools/submission-check/api/self-entities/abc123 \
  -H "Authorization: Bearer YOUR_TOKEN"
```

回應 JSON：實體清單 / 操作結果。

---

### 乘車證明整理

解析一批台鐵 / 高鐵 / Uber 乘車證明 PDF，回結構化 JSON。**只解析、不寫入使用者的清單**。

```text
POST /tools/transit-proof/api/transit-proof
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `files` | file[] | ✓ | 乘車證明 PDF，一次最多 200 個 |

```bash
curl -X POST http://localhost:8765/tools/transit-proof/api/transit-proof \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "files=@proof1.pdf" -F "files=@proof2.pdf" | jq
```

```json
{
  "ok": true,
  "count": 1,
  "entries": [{"date": "...", "from": "...", "to": "...", "amount": 0}],
  "failed": [{"file": "other.pdf",
              "error": "無法辨識為乘車證明（格式不符或版面不支援）"}]
}
```

**認不出來的檔案不會讓整批失敗** —— 成功的進 `entries`，失敗的逐檔列在 `failed`
（HTTP 仍是 200）。要判斷有沒有漏，看 `failed` 是不是空的，不要只看 HTTP 狀態。
超過 200 個檔案回 `400`；完全沒帶 `files` 回 `422`。

### 名片辨識

照片或掃描檔裡的名片 → 切卡、辨識、校對 → 聯絡人清單。不需要 LLM；OCR 走「設定 → OCR」的引擎。
辨識批次只有建立的人看得到（啟用登入時依帳號；未啟用登入時這台電腦上的人共用），別人的批次、不存在的編號一律 404。
批次預設保留 30 天，到期連同原圖與裁圖一起刪除；可以隨時刪除。

```text
POST   /tools/business-card-reader/api/batches                         # 建立批次（上傳）
GET    /tools/business-card-reader/api/batches                         # 我的批次清單
GET    /tools/business-card-reader/api/batches/{batch_id}              # 批次內容（頁、卡面框、辨識行、聯絡人）
PATCH  /tools/business-card-reader/api/batches/{batch_id}              # 整批的備註
DELETE /tools/business-card-reader/api/batches/{batch_id}              # 立即清除
GET    /tools/business-card-reader/api/batches/{batch_id}/pages/{page_id}/image?max=1600
GET    /tools/business-card-reader/api/batches/{batch_id}/cards/{card_id}/image?max=0
PUT    /tools/business-card-reader/api/batches/{batch_id}/pages/{page_id}/cards   # 改框
POST   /tools/business-card-reader/api/batches/{batch_id}/mode         # 改收件模式（不用重新上傳）
POST   /tools/business-card-reader/api/batches/{batch_id}/recognize    # 全部辨識（背景）
POST   /tools/business-card-reader/api/batches/{batch_id}/cards/{card_id}/retry   # 重新辨識（可改用另一種語言）
POST   /tools/business-card-reader/api/batches/{batch_id}/lang         # 整批改用另一種語言重新辨識
GET    /tools/business-card-reader/api/langs                           # 可選的辨識語言、這台能不能用
POST   /tools/business-card-reader/api/batches/{batch_id}/cards/{card_id}/contacts  # 同一張卡再加一位
POST   /tools/business-card-reader/api/batches/{batch_id}/contacts/save-all  # 全部儲存 / 全部確認
POST   /tools/business-card-reader/api/batches/{batch_id}/contacts/merge          # 同一批合併兩位（正反面 / 同一人）
POST   /tools/business-card-reader/api/batches/{batch_id}/contacts/{contact_id}/unmerge
POST   /tools/business-card-reader/api/business-card-reader                      # 一次完成：上傳 → 辨識 → 回聯絡人 JSON
PUT    /tools/business-card-reader/api/batches/{batch_id}/contacts/{contact_id}     # 校對 / 確認 / 排除
DELETE /tools/business-card-reader/api/batches/{batch_id}/contacts/{contact_id}
POST   /tools/business-card-reader/api/batches/{batch_id}/export/preview
POST   /tools/business-card-reader/api/batches/{batch_id}/export
```

**建立批次**（multipart）：`files`（可多個；JPEG、PNG、PDF，主機有解碼元件時另收 HEIC）、`mode`＝`single`（每張圖片一張名片，建立後直接在背景辨識）
或 `multi`（每張圖片多張名片，先停在確認範圍，用 `PUT …/cards` 改框後再 `POST …/recognize`）；
`lang`＝`zh`（繁中＋英文，預設）/ `ja`（日文＋英文）；`event`、`source`、`tags`（逗號分隔）、`memo` 是人工補充，套用到這批每一位聯絡人（跟名片原文分開存）。
一批最多 50 個檔、100 頁、300 張卡面，單檔 40 MB；超過回 400 / 413 並說明怎麼拆批。回 201 與批次內容。

```bash
curl -X POST http://localhost:8765/tools/business-card-reader/api/batches \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "files=@card1.jpg" -F "files=@card2.jpg" -F "mode=single" -F "event=展場" | jq '.id, .counts'
```

批次內容的 `counts`：`files`、`pages`、`cards`（卡面）、`cards_done`、`cards_failed`、`cards_pending`、`contacts`（聯絡人，不含排除）、`confirmed`、`check`。
`status`：`frames`（多卡模式等確認範圍）、`recognizing`、`review`。輪詢到 `cards_pending` 為 0 就辨識完了。
每張卡面（`pages[].cards[]`）辨識完帶 `engine`（實際用的 OCR 引擎）、`secs`（這張從拉正到擷取完的秒數）與 `ocr_secs`（其中文字辨識的秒數），
`lang`（這張用的語言：自己選過的優先，沒有就跟著批次）、`lang_own`（這張自己選過語言）、`lang_used`（上一次實際辨識用的語言）；批次本身另有 `lang`。

**辨識語言**：`zh`（繁中＋英文）/ `ja`（日文＋英文）。日文名片另有日文的規則：公司（株式会社、（株）、一般社団法人…）、部門與職稱
（「営業部 部長」）、姓名（「山田 太郎」，假名讀音那一行不當欄位）、郵遞區號（〒100-0005 → `zip`）與地址、手機（070 / 080 / 090 開頭 11 碼、+81）。
EasyOCR（本機或遠端 GPU）認得的語言都能選（第一次用會下載模型）；只有 Tesseract 時要先在「設定 → OCR 引擎」裝日文訓練檔，否則建立批次回 400 並說明。
`GET …/langs` 回 `{"zh": {"ok", "via", "hint"}, "ja": {…}}`。
**改語言重新辨識**：`POST …/cards/{card_id}/retry` 帶 `{"lang": "ja"}` 只改這一張（一疊台灣名片裡夾一張日文的）；
`POST …/batches/{batch_id}/lang` 帶 `{"lang": "ja"}` 整批改（辨識過的全部重新辨識）。兩者都保留人工改過、確認過的欄位，稽核 `business_card_relang`。

**改框**（JSON）：`{"cards": [{"id"?, "quad": [[x,y]×4], "rotate": 0|90|180|270, "memo"?}], "recognize": true?}`，座標是頁影像的像素；
沒帶 `id` 的是新增的框，清單裡沒有的框會刪除。框位或角度沒變的卡保留辨識結果，改過的才重新辨識。數值不收 NaN、無限大、太小的框；一頁最多 60 張。

**改收件模式**（JSON）：`{"mode": "multi" | "single", "pages": [頁編號…]?}`，上傳後發現模式選錯時用，不必重新上傳。
只改指定的頁（省略＝整批），那幾頁重新找卡面、原本的辨識結果與修改清掉，其他頁不動。`multi` 停在確認範圍（`status=frames`）、
`single` 直接在背景辨識。背景還在辨識時會先等手上那一張做完（最多 60 秒，否則 409）。單卡模式下 `pages[].multi_hint=true` 表示那張圖看起來有好幾張名片。

**聯絡人**：`fields` 是清單，每一項 `{"id", "key", "value", "status", "reason", "source", "ext"?, "label"?, "zip"?, "norm"?}`，
`key` 是 `name`、`name_en`、`title`、`title_en`、`department`、`department_en`、`company`、`company_en`、`vat`、`mobile`、`phone`、`fax`、`email`、`url`、`address`、`im`；
電話、Email、地址這類可以有好幾筆。`status`：`auto`（辨識值）、`check`（需確認，`reason` 寫原因）、`confirmed`（人工確認）、`deleted`。
`source.method` 是 `ocr` / `qr` / `manual`，`source.box` 是那一行在卡面圖上的位置（`[left, top, width, height]`）。
存檔：`PUT …/contacts/{id}` 帶 `fields`（整份）、`notes`（`event` / `source` / `tags` / `memo`）、`status`（`check` / `confirmed` / `excluded`）；
`status=confirmed` 時這位的每個欄位一併標成人工確認。重新辨識（`retry`）保留人工改過、確認過的欄位。
**全部儲存**：`POST …/contacts/save-all` 帶 `{"items": [{"id", "fields"?, "notes"?}], "confirm_all"?: true}`，一次存好幾位；
先整份檢查（有一筆不對就整批不存），`confirm_all=true` 另把所有沒排除、還沒確認的聯絡人標成已確認（欄位一併算人工確認）。回 `saved`、`confirmed` 與批次內容。

**匯出**（JSON）：`format`＝`csv` / `xlsx` / `ods` / `vcf` / `json`；`scope`＝`confirmed`（預設）/ `all`（含待確認）/ `selected`（另帶 `ids`）；
試算表 `table=true` 打開就有篩選與搜尋（XLSX 是 Excel 表格、ODS 是自動篩選），`false` 純資料；`lang`＝`zh`（中文欄名）/ `en`（英文代碼）；
`columns` 可選欄位與順序；CSV 另有 `encoding`（`utf-8` 預設 / `big5`；Big5 沒有的字回 422，不會無聲變成問號）、`bom`（預設 true，只對 UTF-8）與 `safe`（預設 true：`=`、`+`、`-`、`@`、tab、換行或前置空白開頭的值前面加單引號）；
JSON 另有 `include_source`。一人一列，第二支以後的電話、Email 等各自一欄，欄數依這次匯出最多的那一位展開。
XLSX 另有 `layout`＝`standard`（預設，上面這種）/ `roster`（「名片總表」版面：第 1 列標題與更新日期、第 2 列欄名，中英文欄位並列：
新增日期、性質（＝標籤）、公司全名、Company Name、部門、Department、姓名、Full Name、職稱、Job Title、電話、傳真、手機、Email、公司網址、
地址（中文）、Address（英文）、取得來源（活動＋來源）、備註；同一格的多筆值換行，名片有統編或通訊帳號時接在最後；
附「性質清單」與空白的「常用」工作表；`table`、`columns`、`lang` 不適用）。`layout=roster` 搭配其他格式回 400。
電話、分機、郵遞區號、統編在 XLSX、ODS 都是文字型別。沒有任何一位可以匯出時回 409。`export/preview` 回 `count`、`headers`、前 5 列、`skipped_check`、`excluded`，以及 `big5_missing`（Big5 沒有的字，最多 10 個）與 `big5_missing_count`。

```bash
curl -X POST http://localhost:8765/tools/business-card-reader/api/batches/BATCH_ID/export \
  -H "Authorization: Bearer YOUR_TOKEN" -H "Content-Type: application/json" \
  -d '{"format": "xlsx", "scope": "all", "table": true}' -OJ
```

稽核：建立批次 `business_card_batch`、改收件模式 `business_card_mode`、全部確認 `business_card_confirm_all`、匯出 `business_card_export`、立即清除 `business_card_delete`（只記批次編號、筆數與格式，不記聯絡人內容）。

**一次完成**（multipart，給程式與 MCP 用）：`files`、`mode`、`lang`、`event` / `source` / `tags` / `memo` 同建立批次，另有 `wait`（10～600 秒，預設 120）。
多卡模式自動找到的每一張直接辨識（沒有人確認範圍）。回 `batch_id`、`done`（`false` ＝還沒做完，之後用批次 API 接著讀）、`counts`、
`contacts`（每位的 `fields`：`key` / `value` / `status` / `reason`）與 `review_url`。**結果未經人工校對**：`status` 是 `check` 的欄位要人確認。

```bash
curl -X POST http://localhost:8765/tools/business-card-reader/api/business-card-reader \
  -H "Authorization: Bearer YOUR_TOKEN" -F "files=@card.jpg" -F "mode=single" | jq '.contacts[0].fields'
```

**同一批合併**：`POST …/contacts/merge` 帶 `{"keep", "other"}`，other 併進 keep（英文面的姓名、公司放進外文欄位；電話、Email 不重複），
卡面都算 keep 的。批次內容的 `merge_hints` 列出可能是同一位的兩筆（`reason`＝`front_back` 正反面 / `duplicate` 同一人；`by`＝`email` / `mobile`）。
`POST …/contacts/{id}/unmerge` 解除最近一次合併（兩位回到合併前的樣子，合併之後的修改會不見；沒合併過回 409）。
`GET …/batches/{id}?lite=true` 不帶每張卡的 OCR 文字行（辨識中輪詢用）。辨識走全站的作業系統，會出現在「我的作業」（`view_url` 回到那一批）。

#### 名片簿

```text
GET    /tools/business-card-reader/api/books                                   # 我看得到的名片簿與角色（owner / edit / view）、can_manage、can_create
POST   /tools/business-card-reader/api/books                                   # 自己建立共用名片簿 {"name", "keep_days"?}（建立者是管理人）
PATCH  /tools/business-card-reader/api/books/{book_id}                         # 個人：保留天數 {"keep_days"}；共用（管理人）：{"name"?, "keep_days"?}
DELETE /tools/business-card-reader/api/books/{book_id}                         # 管理人刪除整本 {"confirm": 名稱}
GET    /tools/business-card-reader/api/books/{book_id}/members                 # 管理人看成員
PUT    /tools/business-card-reader/api/books/{book_id}/members                 # 管理人整份換掉成員 {"members": [{"type", "key", "role": view|edit|manage}]}
GET    /tools/business-card-reader/api/subjects?q=                             # 管理人挑成員：使用者 / 群組 / 組織單位（要帶關鍵字，每類最多 20 筆）
GET    /tools/business-card-reader/api/books/{book_id}/people?q=&tag=&limit=&offset=
GET    /tools/business-card-reader/api/books/{book_id}/people/{person_id}      # 目前資料、歷史名片、互動紀錄
PUT    /tools/business-card-reader/api/books/{book_id}/people/{person_id}      # {"fields"?, "notes"?}
DELETE /tools/business-card-reader/api/books/{book_id}/people/{person_id}
POST   /tools/business-card-reader/api/books/{book_id}/people/merge            # {"keep", "others": [...]}
GET    /tools/business-card-reader/api/books/{book_id}/people/{person_id}/cards/{card_id}/image
POST   /tools/business-card-reader/api/books/{book_id}/people/{person_id}/interactions        # {"kind", "note", "at"?}
PUT    /tools/business-card-reader/api/books/{book_id}/people/{person_id}/interactions/{id}
DELETE /tools/business-card-reader/api/books/{book_id}/people/{person_id}/interactions/{id}
POST   /tools/business-card-reader/api/books/{book_id}/export                  # 參數同批次匯出，另有 ids / q / tag
POST   /tools/business-card-reader/api/books/{book_id}/import                  # multipart file：匯入檔案（先比對、自動去重）
POST   /tools/business-card-reader/api/books/{book_id}/import/{token}/preview  # {"mapping"} 改了欄位對應後重新比對
POST   /tools/business-card-reader/api/books/{book_id}/import/{token}/apply    # {"mapping"?, "decisions": {列號: add|merge|skip}}
DELETE /tools/business-card-reader/api/books/{book_id}/import/{token}
GET    /tools/business-card-reader/api/books/{book_id}/duplicates              # 名片簿裡可能是同一人的幾組
POST   /tools/business-card-reader/api/batches/{batch_id}/save-to-book/preview # {"book", "scope" | "ids"} → 每位可能是同一人的
POST   /tools/business-card-reader/api/batches/{batch_id}/save-to-book         # {"book", "items": [{"contact_id", "action": new|merge|skip, "person_id"?}]}
```

個人名片簿只有本人（`owner`）看得到；共用名片簿依成員角色：`view` 可以查詢、看、匯出，`edit` 另外可以存進來、修改、合併、刪除、記互動。
看不到的名片簿一律 404，只能查詢卻要修改回 403。`q` 是空白分開的關鍵字（每個都要出現在某個欄位或備註），`tag` 是完整的標籤。
互動 `kind`＝`meeting` / `call` / `email` / `visit` / `other`，`at` 是時間戳記（省略＝現在）。存進名片簿時 `preview` 依 Email → 手機 → 姓名＋公司
找名片簿裡可能是同一人的（`matches[].reason`）；`merge` 讓那個人多一張名片紀錄（含名片圖），目前資料換成新的，舊的留在歷史名片。
保留期限每本各自設（依最後更新起算，0 ＝永久），個人名片簿受管理員的上限限制。稽核：`business_card_book_query`（不記關鍵字）、
`business_card_book_view`、`business_card_book_save`、`business_card_book_edit`、`business_card_book_merge`、`business_card_book_delete`、
`business_card_book_export`、`business_card_interaction`。

**使用者自己建立、自己管理的共用名片簿**（v1.17.71）：要啟用登入、管理員沒關掉 `users_can_create`（`can_create` 會說）。建立者是**管理人**（`manage`，對內容等同 `edit`，另外管名稱、保留期限、成員，可以刪除整本）；成員改的時候至少要留一位管理人（400）。不是管理人改設定或成員回 403，看不到的一律 404。**有管理人的名片簿管理員改不了成員、名稱與保留期限**（`/admin/business-cards/api/…` 回 409），只看得到管理人與成員數，只能刪除整本（通知管理人）；管理人帳號都停用了，管理員才能重新指定。稽核：`business_card_book_create`、`business_card_book_update`、`business_card_book_members`、`business_card_book_delete`。

**匯入檔案到名片簿**（要可編修）：檔案格式同「合併之前匯出的檔案」（XLSX / ODS / CSV / VCF / JSON，上限相同），上傳回 `token`、`kind`、
`headers`、前 5 列、`mapping`、`targets` 與**自動去重**的比對結果 `items`：每一列 `{"row", "kind", "default", "who", "match", "dup_of"}`，
`kind`＝`new`（名片簿裡沒有，預設 `add`）/ `match`（Email → 手機 → 姓名＋公司 找到名片簿裡的人，預設 `merge`：那個人多一筆來源 `import` 的紀錄、
目前資料補上檔案多的值）/ `dup`（跟同一個檔案第 `dup_of` 列是同一人，預設 `skip`；選 `merge` 併進那一列匯入後的人）/ `empty`（整列空白，略過）。
比對當下不寫入；`apply` 才寫進去並刪掉暫存檔，回 `added` / `merged` / `skipped`。暫存檔約 2 小時，過期回 410，別人的或別本名片簿的 `token` 一律 404。
**檢查重複**：`duplicates` 回 `groups`（每組 `people` 與 `reasons`：Email / 手機 / 姓名與公司相同；A 跟 B 同手機、B 跟 C 同 Email 算同一組）與 `can_edit`；
合併用 `people/merge`。稽核：`business_card_book_import_upload`、`business_card_book_import`（只記筆數）、`business_card_book_duplicates`。

#### 合併之前匯出的檔案或名片清單

```text
POST   /tools/business-card-reader/api/batches/{batch_id}/list-merge                     # multipart file（CSV / XLSX / ODS / VCF / JSON）
POST   /tools/business-card-reader/api/batches/{batch_id}/list-merge/{token}/plan        # {"mapping"?, "scope", "pairs"?}
POST   /tools/business-card-reader/api/batches/{batch_id}/list-merge/{token}/download    # 參數同匯出（csv / xlsx / ods / vcf / json）＋ decisions
DELETE /tools/business-card-reader/api/batches/{batch_id}/list-merge/{token}
POST   /tools/business-card-reader/api/batches/{batch_id}/list-merge/{token}/ai-check    # 選用，見下
```

可以上傳之前從這裡匯出的檔案（五種格式都收；VCF 也收手機或通訊錄匯出的 vCard），或自己的聯絡人清單，跟這一批合併並去除重複。
上傳回 `token`、`kind`（檔案種類）、`headers`、前 5 列、`mapping`（欄號 → 欄位，自動對應）與可選的 `targets`；VCF / JSON 先排成跟匯出一樣的表格（中文欄名）。清單只暫存在伺服器暫存區（約 2 小時），
只用在這次整合，過期回 410。`plan` 回每一位的 `kind`（`new` 新增 / `same` 相同 / `update` 清單缺的補上 / `conflict` 兩邊不同；
清單裡沒配到的列是 `untouched`，照原樣保留）、`diffs` 與規則判斷不了的 `pairs`；`pairs` 參數可以手動指定「這位就是清單第幾列」。
同一條規則有好幾列符合時，挑差異最少、還沒被別張名片配走的那一列（清單裡有重複的人，或同一人的正反面是兩列時，不會兩張都併進同一列）。
`download` 的 `decisions`＝`{contact_id: add | merge | skip | keep_list | use_card}`：原本的列與欄全部保留、順序不變，新的人接在最後；
存成 VCF / JSON 時，對應不到欄位的欄不會帶過去。
清單上面有一列標題、欄名在第二列（例如「名片總表」版面）也認得；中文欄名與英文欄名並列的（「公司全名」＋「Company Name」、
「姓名」＋「Full Name」）英文那一欄對到外文欄位，「性質」對到標籤。上傳的是「名片總表」時，存成 XLSX 照原本的版面寫回
（新增的人補上今天的新增日期）；別的清單也可以帶 `layout=roster` 存成名片總表。名片簿的「匯入檔案」同樣認得這個版面。
上限 20 MB、5,000 列、100 欄；舊版 Excel（.xls）不收。

#### AI 協助（選用，預設關閉）

```text
GET    /tools/business-card-reader/api/ai                                          # 有沒有開、模型、資料送到哪台主機
POST   /tools/business-card-reader/api/batches/{batch_id}/contacts/{contact_id}/ai-suggest
POST   /tools/business-card-reader/api/batches/{batch_id}/list-merge/{token}/ai-check  # {"pairs": [{"contact_id", "row"}]}（最多 30 組）
```

要全站 LLM 啟用、而且管理員在「設定 → 名片簿」打開，沒開回 409。`ai-check` 只送那幾組的欄位文字，回 `same` / `confidence` / `reason`；
`ai-suggest` 文字模式只送那一張的 OCR 文字、看圖模式送那一張裁好的名片圖，回的每個欄位都是 `status: check`，
跟 OCR 原文不一樣時 `reason` 寫明。AI 的結果只是建議，不會自己寫進聯絡人。稽核 `business_card_ai`（只記筆數）。

批次的 `expires_at` 依管理員在「檔案保留 / 清理」設定的天數（`business_cards_days`，預設 30；0 ＝不自動刪，`expires_at` 為 `null`）從建立時間起算；刪除帳號時一起刪除。
`GET /tools/business-card-reader/handoff-qr` 回這一頁網址的 QR Code（PNG，畫面「用手機接續」用；不帶任何登入資訊）。

---

## 9b. 事務機掃描取件 API

> **FUJIFILM 機內信箱取件與 RICOH 文件伺服器取件（IM C2000、IM C2010、IM C2510、IM C3500、IM C3510）已在實機驗證，其他廠牌與型號的取件是實驗功能。** 目前做得到的是新增事務機、連線測試與型號辨識、
> 從支援 eSCL（AirPrint / Mopria 掃描）的事務機掃描直接存進工作區、管理員設定的共用事務機，
> 以及 FUJIFILM 事務機的機內信箱取件、Canon / Konica Minolta / SHARP 的檔案分享取件、KYOCERA / RICOH 的直接取件（都是實驗功能）。網頁上的工具頁與管理頁用的也是這組端點。
> 工具原名「事務機取件」，v1.16.89 起改名「事務機掃描取件」；網址與工具代號都不變。

**每一台都屬於呼叫者本人**（用 API token 呼叫時是 token 的持有者）：別人的事務機一律回 `404`，
不透露存不存在。**共用事務機**由管理員建立並指定成員（使用者、群組含子群組），成員看得到、可以重新測試與掃描，
不能改名或移除。未啟用登入時只接受本機的瀏覽器或帶有效 API token 的呼叫。

**稽核**：每個操作都寫稽核記錄（連線測試、新增 / 改名 / 移除事務機、列文件、共用事務機與成員的設定）。掃描與取件寫兩筆：送出時（`mfp_scan_start`、`mfp_box_fetch`、`mfp_share_fetch`，記選了哪些文件、要不要刪除原件），做完時（`mfp_job_done`，記實際結果、存進工作區的檔案數，以及從設備上刪掉了哪幾份原件）。不記密碼與文件內容。

**連線測試的安全範圍**：只連內部網路位址（私有 IP；回送、鏈路本地、公網與本服務主機自己的位址一律拒絕），
只測網頁連接埠 `80`、`443`、`8080`、`8443`；只發 `GET`（讀首頁與 eSCL 的能力表 `/eSCL/ScannerCapabilities`）、
不傳送任何帳密或 Cookie；轉址只跟同一台設備。每人 5 分鐘內最多 10 次，同時只能跑一個。

**使用者自行新增事務機**由管理員決定（預設允許，見下面「使用設定」）。關掉時一般使用者呼叫連線測試、儲存回 `403`
（`USER_DEVICES_DISABLED`），自己以前新增的在清單上是 `paused: true`，不能測試、掃描、取件，但可以改名、移除；
共用事務機照常，管理員不受限。

**排隊**：同一台**實體設備**（依解析後的位址判斷）一次只做一件事。連線測試最多等 30 秒，
等不到回 `429`（`DEVICE_BUSY`，附 `waiting`）；掃描在背景排隊。每台最多 10 件（`DEVICE_QUEUE_FULL`）、
每人在同一台最多 2 件（`OWNER_QUEUE_FULL`），超過直接回 `429`，不會送到設備。

### 連線測試

```text
POST /tools/mfp-fetch/api/detect
```

| 參數（JSON） | 類型 | 必填 | 說明 |
|---|---|---|---|
| `host` | string | ✓ | 事務機的 IP 或主機名稱（不含 `http://`、路徑、連接埠） |
| `port` | int |  | `80` / `443` / `8080` / `8443`；不帶就 HTTPS 443 與 HTTP 80 都測 |
| `scheme` | string |  | `http` / `https`；只帶連接埠時依連接埠判斷 |

```bash
curl -X POST http://localhost:8765/tools/mfp-fetch/api/detect \
  -H "Authorization: Bearer YOUR_TOKEN" -H "Content-Type: application/json" \
  -d '{"host": "192.168.1.50"}' | jq
```

```json
{
  "ok": true,
  "token": "（15 分鐘內有效，用來儲存這台）",
  "report": {
    "target": {"host": "192.168.1.50"},
    "steps": [{"step": "dns", "ok": true, "code": "ADDR_OK", "message": "位址通過檢查（內部網路）"}],
    "attempts": [{"scheme": "https", "port": 443, "reachable": true,
                  "steps": [{"step": "tls", "ok": false, "code": "TLS_VERIFY_FAILED",
                             "detail": {"reason": {"verify_message": "self-signed certificate"}}}]}],
    "detection": {"vendor": "FUJIFILM", "family": "Apeos", "model": "C5571",
                  "status": "first_batch_unverified", "evidence": [{"what": "model", "field": "title"}]},
    "summary": {"reachable": true, "reachable_on": ["https:443"], "status": "first_batch_unverified",
                "scan": true},
    "escl": {"scheme": "https", "port": 443, "model": "...",
             "sources": {"platen": {"colors": ["color", "gray"], "formats": ["pdf", "jpeg"],
                                    "resolutions": [200, 300, 600]}}}
  }
}
```

報告裡的 `escl` 是這台的 eSCL 掃描能力（沒有就是 `null`）：有哪些來源（`platen` 平台玻璃、`adf` 自動送紙器、
`adf_duplex` 雙面），以及各自能選的色彩、格式與解析度。有 `escl` 的事務機才能用下面的「掃描」。

報告裡的密碼、`Authorization`、Cookie 值、CSRF token、工作階段 ID 一律遮蔽成「已遮蔽，長度 N」；
網頁內容只留去除標籤後的前 500 字，表單只列欄位名稱與型別。
位址或連接埠不合規定時回 `400`，`code` 是 `ADDR_LOOPBACK`、`ADDR_PUBLIC`、`PORT_NOT_ALLOWED`、`HOST_INVALID` 等；
太頻繁回 `429`（`RATE_LIMITED` / `BUSY`）。

`detection.status` 的值：

- `supported`：已通過實機驗證（目前是 Apeos C5571）
- `supported_same_series`：跟已驗證型號同系列（Apeos C7071 / C6571 / C4571 / C3571 / C3071 / C2571，以 Apeos C5571 實機驗證）
- `first_batch_unverified`：首批規劃的型號，尚未實機驗證
- `same_vendor_unverified`：同廠牌，尚未驗證是否支援
- `experimental_vendor`：Canon、Konica Minolta、SHARP（檔案分享取件）與 KYOCERA、RICOH（直接取件），都是實驗功能
- `unsupported_vendor`：其他廠牌，目前沒有取件方式（支援 eSCL 的話仍可以掃描）
- `login_required`：要登入後才能辨識型號
- `unknown`：無法辨識型號
- `unreachable`：連不上設備

已在實機上通過取件的型號回 `supported`：FUJIFILM Apeos C5571（同系列另標 `supported_same_series`），RICOH IM C2000 / C2010 / C2510 / C3500 / C3510。之前存下的辨識結果會套用目前的清單，不必重新測試。

### 我的事務機

```text
GET    /tools/mfp-fetch/api/connections                 # 清單
POST   /tools/mfp-fetch/api/connections                 # 儲存：{"token": "...", "display_name": "三樓行政區"}
GET    /tools/mfp-fetch/api/connections/{id}            # 單筆（含最近一次報告）
PATCH  /tools/mfp-fetch/api/connections/{id}            # 改名：{"display_name": "..."}
POST   /tools/mfp-fetch/api/connections/{id}/test       # 用存下來的位址與連線方式重新測試
GET    /tools/mfp-fetch/api/connections/{id}/report     # 下載最近一次診斷報告（見下方「診斷報告」）
DELETE /tools/mfp-fetch/api/connections/{id}            # 從清單移除（不影響設備）
```

儲存只收連線測試回的 `token`（不收位址），存下來的一定是測過的那一台；token 過期或不是本人的回 `410`。
同一個位址與連線方式重複儲存回 `409`（`DUPLICATE`），每人最多 20 台（`LIMIT`）。
目前**不儲存任何帳密**。

清單的每一筆另外有：`shared`（是不是共用事務機）、`can_manage`（能不能改名、移除）、
`scan`（能不能掃描與可選的設定，沒有 eSCL 是 `null`）、`box`（能不能機內信箱取件，目前只有 FUJIFILM）、
`share`（檔案分享取件可用的方式，例如 `{"routes": ["canon_webdav", "canon_smb"]}`，沒有是 `null`）、
`paused`（管理員關掉自行新增時，自己的事務機暫停使用）、`queue`（`{"busy": true, "waiting": 1, "kind": "scan"}`，
這台現在有沒有在忙、後面排了幾件）。清單本身另回 `can_add`（呼叫者能不能新增事務機）。
共用事務機對成員是唯讀的：改名與移除回 `403`（`SHARED_READ_ONLY`）。
另有 `rules_stale`：上次是用舊的辨識規則判斷、而且當時沒認出來（`unknown` / `unsupported_vendor` / `login_required`），
重新測試可能就認得了（網頁版標「可重新測試」）。

事務機記在**帳號**名下，不是瀏覽器：同一個帳號換一台電腦登入看得到同一份清單。
本機帳號、LDAP 帳號、SSO 帳號是不同的帳號，各有各的清單。

#### 記住的設定

```text
GET /tools/mfp-fetch/api/connections/{id}/prefs?kind=box     # kind：box（機內信箱）、share（檔案分享 / 直接取件）或 scan（掃描的轉向 `rotate`）
PUT /tools/mfp-fetch/api/connections/{id}/prefs              # {"kind": "box", "patch": {"trust": "<64 碼 sha256>", "box": "96"}}
```

信任的憑證指紋（`trust`）、同意以 HTTP / 未加密方式傳送（`http` / `plain`）、上次的信箱編號（`box`）、帳號（`user`）、
連線目標（`target`）、取件方式（`route`）、登入方式（`mode`），跟著帳號存在伺服器。**不存任何密碼**，
不認得的欄位與格式不對的值直接丟掉；值給 `null` 或空字串等於清掉。

共用事務機：管理員設的 `trust` / `http` / `plain` 是這台的設定，成員讀到的就是那一份（回應的 `managed` 列出由管理員設定的欄位）；
成員要改那幾個欄位回 `409`（`PREF_MANAGED`），取件時請求裡帶的指紋或同意也會被管理員的設定取代。
管理員沒設的時候，成員可以存自己的。改 `trust` / `http` / `plain` 會寫稽核（`mfp_trust`，指紋只記前 16 碼）。

### 診斷報告

連線測試的完整紀錄，可以選格式下載。已儲存的事務機下載最近一次測試；還沒儲存的測試結果用連線測試回的 `token`。

```text
GET  /tools/mfp-fetch/api/connections/{id}/report?format=pdf   # 已儲存的事務機
POST /tools/mfp-fetch/api/detect/report                        # 還沒儲存的測試結果：{"token": "...", "format": "pdf"}
```

參數 `format` 選格式：

- 不帶或 `json`：原始報告，欄位齊全；回報問題時附這一份。
- 給人看的版本 `txt`、`md`、`html`、`pdf`：內容跟畫面上「詳細」一致，固定字串依介面語言（`jtdt_locale` cookie）。

報告在產生時就已遮蔽帳號、密碼、Cookie 與工作階段資訊，換格式不會多出任何內容。
連線測試回的 `token` 只有本人能用、15 分鐘內有效，下載不會用掉它（之後照樣可以儲存）；過期或不是本人的回 `404`（`REPORT_EXPIRED`）。
格式不對回 `422`（`REPORT_FORMAT_INVALID`）。

```bash
curl -o mfp-report.pdf "http://localhost:8765/tools/mfp-fetch/api/connections/3/report?format=pdf" \
  -H "Authorization: Bearer YOUR_TOKEN"
```

### 掃描（eSCL）

從事務機掃描，存進**呼叫者自己**的工作區。先把文件放在平台玻璃上（或送紙器裡）再呼叫。

```text
POST /tools/mfp-fetch/api/connections/{id}/scan       # 開始掃描（202，回掃描紀錄）
GET  /tools/mfp-fetch/api/scans                       # 最近 20 筆
GET  /tools/mfp-fetch/api/scans/{scan_id}             # 狀態與進度
POST /tools/mfp-fetch/api/scans/{scan_id}/cancel      # 取消（排隊中的直接移出；掃描中的會刪掉設備上的掃描工作）
GET  /tools/mfp-fetch/api/scans/{scan_id}/download    # 沒存進工作區時下載（留 24 小時；多個檔案打包成 ZIP）
```

| 參數（JSON） | 類型 | 說明 |
|---|---|---|
| `source` | string | 這台 `scan.sources` 裡有的來源：`platen`（預設）、`adf`、`adf_duplex` |
| `color` | string | `color`（預設）/ `gray` / `bw` |
| `resolution` | int | 解析度（dpi），要是這台支援的；預設 300 |
| `paper` | string | `a4`（預設）/ `letter` / `max` |
| `format` | string | 存成 `pdf`（預設，多頁合成一份）或 `jpeg`（每頁一個檔，設備要能出 JPEG）；可選的值在 `scan.sources.<來源>.outputs` |
| `file_name` | string | 檔名（選填，最多 100 字，自動補副檔名；路徑與特殊字元會去掉） |
| `hold` | bool | `true`：掃完先暫存、不存進工作區（紀錄標 `HELD`），之後用下面的「先暫存、最後合併」存成一份 PDF。只在存成 PDF 時有效；預設 `false` |
| `rotate` | int | 掃完轉向（順時針度數）：`0`（預設，不轉）/ `90`（向右）/ `180` / `270`（向左）。存檔前轉好，PDF 與 JPEG 都適用；不送給設備。A3 機種把 A4 橫放、選 `90` 就是直式滿版。會記成這個帳號用這台的預設（`prefs?kind=scan`） |

```bash
curl -X POST http://localhost:8765/tools/mfp-fetch/api/connections/3/scan \
  -H "Authorization: Bearer YOUR_TOKEN" -H "Content-Type: application/json" \
  -d '{"source": "platen", "color": "gray", "resolution": 300, "file_name": "合約掃描"}' | jq
```

掃描紀錄的 `status`：`queued`（排隊中，`ahead` 是前面還有幾件）、`running`（`phase` 是 `checking` /
`scanning` / `merging` / `downloading` / `check_av` / `check_rules` / `saving`；`check_av`、`check_rules` 是正在掃描病毒碼、檢查文件規則）、`done`（`pages`、`bytes`、`workspace_file_id`）、`error`（`error_code`、
`error_message`）、`cancelled`。`kind` 是 `scan`（掃描）或 `box`（機內信箱取件）；`files` 列出存下來的每一個檔案
（`name`、`pages`、`workspace_file_id`、`has_file`）。只存進呼叫者自己的工作區，別人拿 id 查不到也下載不到。`settings.via` 是這次走的協定（例如 `{"protocol": "eSCL", "scheme": "https", "port": 443}`），`tls_verified` 是憑證有沒有通過驗證。

設定不在這台的能力範圍回 `400`（`SCAN_OPTION_INVALID`）；沒有 eSCL 回 `400`（`SCAN_NOT_SUPPORTED`）；
隊伍滿了回 `429`。掃描中的錯誤寫在紀錄的 `error_code`：`SCAN_DEVICE_BUSY`（有人在機器上操作）、
`SCAN_ADF_EMPTY`、`SCAN_AUTH_REQUIRED`（設備要求登入才能掃描，目前不支援）、`SCAN_NO_DOCUMENT`、
`SCAN_BAD_DOCUMENT`、`SCAN_TOO_LARGE`、`SCAN_TIMEOUT` 等。**不送任何帳密**。

#### 先暫存、最後合併成一份 PDF

平台玻璃一次只能掃一頁：每次掃描帶 `"hold": true`，掃完先暫存（不進工作區），看過預覽、接著掃，
最後照想要的頁序合併成一份多頁 PDF 存進工作區。暫存 24 小時；每人最多暫存 40 次（超過回 `400`
`HOLD_TOO_MANY`），一次最多合併 300 頁。

```text
GET  /tools/mfp-fetch/api/scans/held?conn_id={id}            # 還沒合併的暫存掃描（conn_id 選填）
GET  /tools/mfp-fetch/api/scans/{scan_id}/preview/{page}?w=240  # 第 page 頁（從 0 起算）的預覽 PNG；w 是 240 或 1200
POST /tools/mfp-fetch/api/scans/merge                        # 合併成一份 PDF 存進工作區（回新的掃描紀錄）
POST /tools/mfp-fetch/api/scans/discard                      # 清除暫存的掃描
```

合併的 body：`pages` 是 `[["掃描 id", 第幾頁], …]`，順序就是合併後的頁序，可以跳過不要的頁；
`file_name` 選填；`release` 選填，列出也要一起清掉的暫存掃描（例如頁面全部不要的那幾次）。合併後用到的暫存掃描
一併清掉（紀錄的 `workspace_note` 變成 `MERGED_SOURCE`）。來源不是呼叫者的、已過期或已清除回 `404`
（`MERGE_SOURCE_GONE`）。工作區停用時，合併結果跟一般掃描一樣留在暫存區 24 小時給本人下載。

```bash
curl -X POST http://localhost:8765/tools/mfp-fetch/api/scans/merge \
  -H "Authorization: Bearer YOUR_TOKEN" -H "Content-Type: application/json" \
  -d '{"pages": [["9f2c…", 0], ["a71b…", 0], ["9f2c…", 1]], "file_name": "合約"}' | jq
```

清除的 body：`{"scans": ["掃描 id", …]}`，回 `{"discarded": 清掉幾次}`（不是呼叫者的不算）。

### 機內信箱取件（FUJIFILM，實驗性）

> **推測實作，尚未在實機上驗證。** 相容性實作，用 WebDAV 讀取 FUJIFILM 事務機的機內信箱
> （PROPFIND 列文件、GET 下載），只送這兩種請求，不會刪除或修改設備上的文件；但設備或信箱若設定成
> 「取件後刪除」，刪除是設備自己做的（見下面「取件後刪除」的確認參數）。只有辨識為 FUJIFILM、
> 連線測試連得上的事務機能用，其他回 400（BOX_NOT_FUJIFILM）。

```text
POST /tools/mfp-fetch/api/connections/{id}/box/list    # 列出信箱裡的文件
POST /tools/mfp-fetch/api/connections/{id}/box/fetch   # 取件（202，回作業紀錄；進度一樣看 /api/scans/{id}）
```

| 參數（JSON） | 類型 | 說明 |
|---|---|---|
| `box` | int | 信箱編號（1～999） |
| `box_password` | string | 信箱密碼（沒有設就不帶） |
| `user` / `password` | string | 事務機要求登入時才需要：使用者在事務機上的帳號與密碼 |
| `trust_sha256` | string | HTTPS 憑證沒通過驗證時（事務機多半是自簽憑證），使用者核對過的憑證 SHA-256 指紋 |
| `allow_http` | bool | 這台只用 HTTP 時要帶 `true`（同意帳密與文件以未加密方式在內網傳送） |
| `target` | string | 選填，例如 `"https:443"`；要是連線測試連得上的那一組，不帶就 HTTPS 優先 |
| `documents` | string[] | 取件時用：要取的文件編號（列文件回的 `id`），一次最多 20 份 |
| `output` | string | 取件時用：`pdf`（預設，每份文件一個 PDF）或 `original`（設備給的原始 TIFF / JPEG，不轉檔） |
| `confirm_delete_after_get` | bool | 取件時用：信箱或文件設定成「取件後刪除」時要帶 `true` 才會取 |
| `delete_after` | bool | 取件並刪除（實驗功能）：帶 `true` 時，每份文件的檔案都存好（工作區或暫存區）之後，才用 WebDAV DELETE 刪除事務機上的那份原件，刪完再列一次信箱確認；作業紀錄每份文件的 `source` 是 `SOURCE_DELETED`（已刪）或 `DELETE_NOT_DONE`（設備沒刪，`delete_status` 是設備回的狀態碼），沒存好的那份 `delete` 是 `DELETE_SKIPPED_NOT_SAVED`、不刪。帶了這個就不用另外帶 `confirm_delete_after_get` |

```bash
curl -X POST http://localhost:8765/tools/mfp-fetch/api/connections/3/box/list \
  -H "Authorization: Bearer YOUR_TOKEN" -H "Content-Type: application/json" \
  -d '{"box": 1, "box_password": "1234", "trust_sha256": "9F:2A:..."}' | jq
```

```json
{
  "ok": true,
  "box": 1,
  "box_name": "Box 1",
  "delete_after_get": false,
  "documents": [{"id": "5", "name": "報價單", "pages": 3, "size": 482113, "modified": "...",
                 "format": "TIF", "compression": "MMR", "how": "whole", "delete_after_get": false}],
  "via": {"protocol": "WebDAV", "scheme": "https", "port": 443},
  "tls": {"verified": false, "pinned": true, "sha256": "9f2a..."},
  "trace": [{"method": "PROPFIND", "path": "/dav/box-1", "depth": "1", "status": 401,
             "challenges": [{"scheme": "digest", "realm": "box-1"}]},
            {"method": "PROPFIND", "path": "/dav/box-1", "depth": "1", "status": 207, "auth": "digest"}]
}
```

**帳密只用在這次請求**（`box/fetch` 則是那件作業的記憶體裡），不寫進資料庫、紀錄檔或協定紀錄；
設備要求認證時只送一次，失敗就停（不換組合重試，避免帳號被鎖）。`trace` 是協定紀錄
（方法、路徑、狀態碼、認證方式與 realm，不含帳密），實機驗證時用來對照。

設備端的錯誤一律回 `422`（不是 `401`，那是本站自己的登入），`code` 是：

- 憑證沒通過驗證：`TLS_UNTRUSTED`，`detail.certificate` 有指紋與內容；核對後帶 `trust_sha256` 再呼叫
- 憑證跟信任的指紋不一樣：`TLS_IDENTITY_FAILED`，已停止（沒有存取信箱）
- 這台只用 HTTP：`PLAIN_HTTP_NEEDS_CONSENT`，要帶 `allow_http: true`
- 要信箱密碼、要事務機的帳號密碼：`AUTH_REQUIRED_BOX`、`AUTH_REQUIRED_USER`
- 認證失敗、設備要求的認證方式不支援：`AUTH_FAILED`、`AUTH_MODE_UNSUPPORTED`
- 找不到信箱、沒有權限、WebDAV 沒有啟用、回應格式不對：`BOX_NOT_FOUND`、`BOX_FORBIDDEN`、`WEBDAV_UNAVAILABLE`、`DAV_BAD_RESPONSE` 等
- 設備不接受這次的請求（HTTP 406）：`DAV_REQUEST_NOT_ACCEPTED`，`detail.stage` 是被拒的階段（`probe` 探測或 `list` 列文件）、`detail.profile` 是當時的請求格式（`modern` / `legacy`）

取件作業的紀錄跟掃描同一份（`kind: "box"`）：`files` 是存下來的每一個檔案（`name`、`pages`、
`workspace_file_id`），`items` 是每份文件的結果（`status`、`error_code`、`format_note`、
`source`：`SOURCE_KEPT` 原件還在 / `SOURCE_GONE` 取件後設備上已經沒有 / `SOURCE_UNKNOWN`）。
部分文件沒取到時 `status` 仍是 `done`、`error_code` 是 `BOX_PARTIAL`。轉成 PDF 失敗（例如 TIFF 用了不支援的壓縮）
會改存原始檔，`format_note` 是 `PDF_FALLBACK_ORIGINAL`。

### 檔案分享取件（Canon、Konica Minolta、SHARP、KYOCERA、RICOH，實驗性）

> **實驗功能，尚未在實機上驗證。** 依原廠手冊公開的方式，讀取事務機上的檔案分享：
> Canon Advanced Box（WebDAV 或 SMB 的共享空間、個人空間）、Konica Minolta 公用信箱（SMB）、SHARP 的 NAS（SMB）。
> KYOCERA 的機內文件匣與 RICOH 的文件伺服器走設備的文件服務（SOAP），為相容性實作，不是原廠公開的介面。
> 只讀取，不刪除、改名或寫入設備上的檔案。清單上可以用的事務機會標出可用的取件方式，其他廠牌回 400（SHARE_ROUTE_INVALID）。

```text
POST /tools/mfp-fetch/api/connections/{id}/share/list    # 列出位置、資料夾與檔案
POST /tools/mfp-fetch/api/connections/{id}/share/fetch   # 取件（202，回作業紀錄；進度看 /api/scans/{id}）
```

| 參數（JSON） | 類型 | 說明 |
|---|---|---|
| `route` | string | 取件方式：`canon_webdav`、`canon_smb`、`konica_smb`、`sharp_smb`、`kyocera_soap`（HTTPS 9091）、`kyocera_soap_http`（HTTP 9090）、`ricoh_soap`（連線測試連得上的那組協定與連接埠）（清單上的 `share.routes`） |
| `root` | string | 位置：Canon 是 `share`（共享空間）或 `users`（個人空間）；SHARP 是設備列出的分享；Konica 由信箱編號找出，不用帶；KYOCERA 是文件匣編號或 `polling`（遙控資料盒，目前只能列出）；RICOH 是 `documents`（文件伺服器的共用資料夾）或列檔回傳的資料夾代號（`~` 開頭） |
| `path` | string[] | 列檔時用：資料夾路徑，一層一個名稱（例如 `["2026", "十月"]`），不帶就是位置的最上層 |
| `user` / `password` | string | Canon、SHARP、KYOCERA、RICOH：事務機上的帳號與密碼（沒有設認證就不帶；RICOH 選帳號密碼登入時要帶）；網域帳號寫成 `網域\帳號` |
| `box` / `box_password` | string | Konica：信箱編號與信箱密碼。KYOCERA：`box_password` 是文件匣密碼；RICOH：`box_password` 是文件密碼（有設密碼的文件才要） |
| `auth_mode` | string | RICOH 的登入方式：`auto`（預設：有帳號走帳號密碼，有 User Code 依設備列出的類型，都沒有就用「不需登入」）、`none`（不需登入）、`account`（帳號密碼：設備支援就換票證，否則用 `startSession`）、`user_code`、`user_code_ext`（User Code、延伸 User Code）。登入只送一次，不換方式重試 |
| `user_code` | string | RICOH 的 User Code（只能是數字，開頭的 0 保留） |
| `folder_password` | string | RICOH 文件伺服器資料夾的密碼（4～8 位數字，當字串、開頭的 0 保留）；只送一次，錯了回 `FOLDER_PASSWORD_FAILED`，沒帶而資料夾有密碼回 `folder_state` |
| `trust_sha256` / `allow_http` | | WebDAV 的憑證指紋與 HTTP 同意，跟機內信箱取件一樣 |
| `allow_plain` | bool | SMB 不加密，要帶 `true`（同意檔案以未加密方式在內網傳送） |
| `files` | string[][] | 取件時用：要取的檔案，每個是一條路徑（例如 `[["2026", "合約.tif"]]`），一次最多 50 個 |
| `output` | string | 取件時用：`pdf`（預設：TIFF / JPEG 轉成 PDF，PDF 與其他檔案照原樣）或 `original`（一律不轉檔） |

列檔回傳 `roots`（可選的位置，`label` 是顯示名稱、`shared` 表示共享）、`root`、`path`、`entries`（`name`、`dir`、`size`、`modified`）、
`shared`、`via`（`{"protocol": "WebDAV"}`、`{"protocol": "SMB", "port": 445}` 或 `{"protocol": "SOAP"}`）與 `trace`（協定紀錄，不含帳密）。
KYOCERA / RICOH 的 `entries[].name` 是編碼過的識別碼（`~` 開頭），取件時照原樣放進 `files`；顯示用 `label`。
RICOH 有密碼的文件 `locked` 是 `true`。RICOH 取得到的是文件伺服器裡的文件：`roots` 除了共用資料夾，還有設備上的資料夾（`folder: true`，`locked` 是 `true` / `false`，設備沒說是 `null`）；選有密碼的資料夾而沒帶 `folder_password` 時，照樣回 `roots`，另外帶 `folder_state`（`code` 是 `FOLDER_PASSWORD_REQUIRED`、`FOLDER_PASSWORD_FAILED` 或 `FOLDER_LOCKED`）。資料夾清單讀不到時只列共用資料夾，`folder_error` 寫原因。KYOCERA 的 `polling`（遙控資料盒）列得出文件，取件回 `KYOCERA_POLLING_DOWNLOAD_UNCONFIRMED`（取件參數還在確認，不送猜的值）。
**共享的位置其他人也看得到**，不是只屬於呼叫者的文件。

SMB 只用 NTLMv2；設備只肯用 SMB1 就在認證之前停下來（`SMB1_REFUSED`），能簽章就簽章，內容不加密。
設備端的錯誤一律回 `422`：`SMB_PLAIN_NEEDS_CONSENT`、`SMB_AUTH_FAILED`、`SMB_CONNECT_FAILED`（445 連接埠沒開）、
`SHARE_FORBIDDEN`、`SHARE_NOT_FOUND`、`BOX_SHARE_NOT_FOUND`（Konica 找不到這個信箱的分享）、`SHARE_LOGIN_PAGE`，
以及跟機內信箱取件相同的 `TLS_UNTRUSTED`、`AUTH_FAILED` 等。KYOCERA / RICOH 另有 `SOAP_UNAVAILABLE`（設備的文件服務沒有回應）、
`BOX_PASSWORD_FAILED`、`DOC_PASSWORD_REQUIRED`、`DOC_PASSWORD_FAILED`、`SESSION_EXPIRED`、`SOAP_BUSY`、
`RICOH_AUTH_UNSUPPORTED`（設備沒有可用的登入方式）、`RICOH_AUTH_MODE_REQUIRED`（還沒選登入方式，什麼都沒送）、`RICOH_AUTH_MODE_MISMATCH`、`RICOH_AUTH_INPUT_CONFLICT`、
`RICOH_AUTH_PROFILE_UNSUPPORTED`、`RICOH_USER_CODE_REQUIRED`、`RICOH_PASSWORD_UNSUPPORTED`、`RICOH_SESSION_REJECTED`（設備沒有接受這次登入）、
`RICOH_URL_UNSUPPORTED`（下載網址不在這台設備，或是 FTP）。
一份文件分成幾個部分回來時，`pdf` 照順序合成一份，`original` 各存一個檔並加頁序。
作業紀錄的 `kind` 是 `share`，其餘欄位跟信箱取件一樣。

### 共用事務機（管理員）

管理員建立、指定成員（使用者或群組；群組含子群組的成員）。非管理員呼叫回 `403`（`ADMIN_ONLY`）。
網頁版在「設定 → 共用事務機」。成員還是要有「事務機掃描取件」的工具權限。

```text
GET    /tools/mfp-fetch/api/shared                  # 清單（含成員數）
POST   /tools/mfp-fetch/api/shared                  # 建立：{"token": "...", "display_name": "三樓"}（token 來自管理員自己的 /api/detect）
PATCH  /tools/mfp-fetch/api/shared/{id}             # 改名
POST   /tools/mfp-fetch/api/shared/{id}/test        # 重新測試
DELETE /tools/mfp-fetch/api/shared/{id}             # 移除（成員一起清掉）
GET    /tools/mfp-fetch/api/shared/{id}/members     # 成員（含名稱，以及使用者有沒有這支工具的權限）
PUT    /tools/mfp-fetch/api/shared/{id}/members     # 整份換掉：{"members": [{"type": "user", "key": "12"}, {"type": "group", "key": "3"}]}
GET    /tools/mfp-fetch/api/shared-subjects         # 挑成員用：使用者與群組清單
```

成員只收存在的使用者與群組，其他回 `400`（`MEMBERS_INVALID`）。刪除帳號或群組時成員資格一起拿掉；
刪除建立者的帳號不會刪掉共用事務機。

管理員自己也要列在成員裡才會出現在自己的「我的事務機」清單。

```text
GET  /tools/mfp-fetch/api/shared/local          # {"count": 2}：未啟用登入時新增的事務機有幾台
POST /tools/mfp-fetch/api/shared/adopt-local    # 轉成共用事務機：{"moved": 1, "left": 1}
```

未啟用登入時新增的事務機記在「本機」名下，啟用登入之後任何帳號都看不到。`adopt-local` 把它們轉成共用事務機
（連同當時信任的憑證與同意），之後再設定成員；跟既有共用事務機位址與連線方式相同的不轉（`left` 是留下的台數），
超過共用事務機上限的也留著。未啟用登入時呼叫回 `400`；會寫稽核（`mfp_shared_adopt_local`）。

### 使用設定（管理員）

```text
GET /tools/mfp-fetch/api/settings     # {"settings": {"allow_user_devices": true, "updated_at": ...}}
PUT /tools/mfp-fetch/api/settings     # {"allow_user_devices": false}
```

設定項目 `allow_user_devices`（預設 `true`）決定一般使用者能不能自己新增事務機。值一定要是 `true` / `false`，否則回 `400`
（`SETTINGS_INVALID`）；非管理員回 `403`。改設定會寫稽核（`mfp_settings_update`），設定備份的「事務機掃描取件」分類會包含它。
網頁版在「設定 → 共用事務機」最上面的「使用設定」。

---

## 9c. 用印申請 API

要用「僅限核准案件使用」的章時，送出用印申請、逐關審核，全部通過後由那顆章的保管人確認用印。功能要管理員啟用、而且要啟用帳號登入；沒有啟用時每支都回 404。所有端點都要登入（瀏覽器的登入 cookie，或綁了使用者的 API Token），只看得到跟自己有關的案件；無關的案件、文件、附件一律回 404。

| 端點 | 方法 | 說明 |
|---|---|---|
| `/seal-request/api/home` | GET | 我能用的流程、待我審核的件數 |
| `/seal-request/api/flows/{flow_id}/assets` | GET | 這個流程裡我能申請的章（只有名稱、種類、尺寸，沒有原始圖檔） |
| `/seal-request/api/cases` | GET | 案件清單：`box=mine`（我的申請）、`review`（待我審核）、`stamp`（待我用印）、`handled`（我已處理）、`all`（管理員與稽核員） |
| `/seal-request/api/cases` | POST | 建立草稿，內文 `{"flow_id": 1}` |
| `/seal-request/api/cases/{case_id}` | GET / PUT / DELETE | 讀取；修改主旨、用途（`subject`、`purpose` 必填）、收件對象、文件類別、希望完成日期、補充說明、申請的章（`assets`）與希望位置（`placements`：`asset_id`、`doc`（哪一份文件，省略＝第一份）、`page`、`position` 為 `br` / `bl` / `tr` / `tl` / `center` / `custodian`）；刪除只限從未送出的草稿 |
| `/seal-request/api/cases/{case_id}/documents` | POST | 加一份用印文件（PDF，或可以轉成 PDF 的辦公文件；有開啟密碼或數位簽章的 PDF 會被擋）。一件最多 20 份，超過回 400 `TOO_MANY_DOCS`；回傳的 `case.docs` 是目前的文件清單（`id`、`name`、`pages`、`page_sizes`） |
| `/seal-request/api/cases/{case_id}/documents/{doc_id}` | GET / DELETE | 下載某一份（`version` 指定版本）；移除某一份（只限草稿與補件中，標在這份上的希望位置一起拿掉） |
| `/seal-request/api/cases/{case_id}/documents/{doc_id}/pages/{page}` | GET | 某一份某一頁的預覽圖（PNG） |
| `/seal-request/api/cases/{case_id}/document` | POST / GET | 舊寫法：上傳會換掉全部文件、只留這一份；下載第一份 |
| `/seal-request/api/cases/{case_id}/pages/{page}` | GET | 舊寫法：第一份某一頁的預覽圖 |
| `/seal-request/api/cases/{case_id}/attachments` | POST | 加入參考附件（不會被蓋章） |
| `/seal-request/api/cases/{case_id}/attachments/{att_id}` | GET / DELETE | 下載 / 移除參考附件 |
| `/seal-request/api/cases/{case_id}/submit` | POST | 送出（補件後重送也是這支，會成為新版本、從第一關重審） |
| `/seal-request/api/cases/{case_id}/approve` | POST | 核准（只有輪到的審核者，申請者本人不行），內文可帶 `{"comment": "…"}` |
| `/seal-request/api/cases/{case_id}/return` | POST | 退回補件，`comment` 必填 |
| `/seal-request/api/cases/{case_id}/reject` | POST | 駁回，`comment` 必填 |
| `/seal-request/api/cases/{case_id}/withdraw` | POST | 申請者撤回 |
| `/seal-request/api/cases/{case_id}/comment` | POST | 留言，內文 `{"text": "…"}`（不改變審核狀態） |
| `/seal-request/api/cases/{case_id}/assets/{asset_id}/image` | GET | 核准的章圖（只給這件案件的保管人，只在待用印、用印中、用印失敗時） |
| `/seal-request/api/cases/{case_id}/stamp` | POST | 保管人確認用印：`placements`（每處 `asset_id`、`doc`、`page`、`x_mm`、`y_mm`、`width_mm`、`height_mm`、`rotation_deg`，只能用核准的章、每顆至少一處、每一份文件至少一處，否則回 400 `SEAL_NOT_USED` / `DOC_NOT_STAMPED`）、`exec_id`（這次按下的編號，32 位十六進位；重送同一個編號不會蓋兩次）。任何一份文件或章圖跟核准時不同回 409 `DOC_CHANGED` / `ASSET_CHANGED`；全部蓋好才算完成，有一份失敗就全部不算 |
| `/seal-request/api/cases/{case_id}/custodian-return` | POST | 保管人退回申請者補件，`comment` 必填 |
| `/seal-request/api/cases/{case_id}/result` | GET | 下載用印後的 PDF（作廢後只有稽核員拿得到）；多份時不帶參數回 ZIP、`doc=<doc_id>` 只下載那一份 |
| `/seal-request/api/cases/{case_id}/result/workspace` | POST | 申請者把用印後的 PDF 存到自己的工作區（多份時每份各存一個檔，回 `file_ids`） |

```bash
curl http://localhost:8765/seal-request/api/cases?box=review \
  -H "Authorization: Bearer YOUR_TOKEN" | jq
```

錯誤一律回 `{"ok": false, "code": "…", "message": "…"}`，例如合格的審核者不夠時送出回 409 `INSUFFICIENT_APPROVERS`（`detail` 寫是哪一關、需要幾人、目前幾人），狀態已經被別人改過回 409 `BAD_STATE`。

## 9d. 收文匣 API

單位共用的收文：收發人員把公文電子交換系統下載的公文包放進來、分文，承辦人辦理。功能要管理員啟用、而且要啟用帳號登入；沒有啟用時每支都回 404。所有端點都要登入（瀏覽器的登入 cookie，或綁了使用者的 API Token）。收發人員（`clerks`）與單位主管（`managers`）看得到單位的全部公文，承辦人（`handlers`）只看得到分給自己的；看不到的一律回 404。

| 端點 | 方法 | 說明 |
|---|---|---|
| `/doc-inbox/api/state` | GET | 我所在的單位與角色 `units`、待處理件數 `todo` |
| `/doc-inbox/api/items` | GET | 公文清單 `{items, total}`，新的在前。參數都選填：`unit`、`state`（`new` 待分文 / `open` 辦理中 / `done` 已辦畢 / `returned` 退文 / `active` 未結案）、`q`、`mine=true`（分給我的）、`overdue=true`（已逾期）、`limit`（最多 200）、`offset` |
| `/doc-inbox/api/export.csv` | GET | 同樣條件匯出 CSV |
| `/doc-inbox/api/units/{unit_id}/upload` | POST | 收文（收發人員）：multipart `files`，最多 200 個檔案、合計 200 MB。每個 zip 是一份公文，零散的檔案合起來算一份。回 `results`，每一份的 `status` 是 `received`、`duplicate`（已經收過）或 `error`（`code`、`message`），一份有問題不影響其他份 |
| `/doc-inbox/api/units/{unit_id}/candidates` | GET | 可以分給誰（收發人員、單位主管） |
| `/doc-inbox/api/items/{item_id}` | GET | 一份公文：欄位、文字、附件檢查結果、處理紀錄 `events`、同字號的其他份 `related`、我現在能做的動作 `actions`、完整性 `integrity`（`ok` 沒有被動過；`changed` 跟收文時不同；其他值是沒有辦法確認） |
| `/doc-inbox/api/items/{item_id}/assign` | POST | 分文：`{"rev": 1, "assignee": 5, "due_date": "2027-01-31", "comment": "…"}`，`due_date` 與 `comment` 選填 |
| `/doc-inbox/api/items/{item_id}/due` | POST | 改辦理期限：`due_date`，空字串＝清掉 |
| `/doc-inbox/api/items/{item_id}/done` | POST | 辦畢 |
| `/doc-inbox/api/items/{item_id}/send-back` | POST | 承辦人退回分文，`comment` 必填 |
| `/doc-inbox/api/items/{item_id}/return` | POST | 標成退文，`comment` 必填。實際退文要在公文電子交換系統辦理 |
| `/doc-inbox/api/items/{item_id}/reopen` | POST | 已辦畢或退文的改回辦理 |
| `/doc-inbox/api/items/{item_id}/note` | POST | 加註說明，`comment` 必填 |
| `/doc-inbox/api/items/{item_id}/delete` | POST | 刪除（收發人員），`comment` 必填；365 天後才真正清除 |
| `/doc-inbox/api/items/{item_id}/original` | GET | 下載原始公文包（zip） |
| `/doc-inbox/api/items/{item_id}/pdf` | GET | 可以列印的 PDF；`?marks=false` 不加印標記 |
| `/doc-inbox/api/items/{item_id}/attachment/{index}` | GET | 下載一個附件 |
| `/doc-inbox/api/items/{item_id}/draft` | POST | 把來文帶進公文撰擬，回可以打開的網址 `endorse`（簽辦意見）與 `letter`（復函）；要有公文撰擬的權限 |

```bash
curl http://localhost:8765/doc-inbox/api/units/UNIT_ID/upload \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "files=@first.zip" -F "files=@second.zip" | jq
```

除了 `note`，每次變更都要帶 `rev`（讀到的那一版）；已經被別人更新過回 409 `CONFLICT`，狀態不對回 409 `BAD_STATE`，角色不能做回 403 `NOT_ALLOWED`。

下載原始公文包、附件、PDF 與帶進公文撰擬之前，都會重新比對收文時的紀錄；不同時回 409 `CONTENT_CHANGED`，沒有辦法確認時回 409 `SEAL_UNKNOWN`。

## 9e. 發文匣 API

把函送核、決行、取文號，再產生 ZIP 交換包。功能要管理員在「設定 → 電子公文交換」啟用、而且要啟用帳號登入；沒有啟用時每支都回 404。所有端點都要登入（瀏覽器的登入 cookie，或綁了使用者的 API Token）。單位與人員跟收文匣共用：單位裡的人都可以擬稿送核，收發人員（`clerks`）取號與發文、看得到已決行以後的公文，單位主管（`managers`）看得到單位的全部公文；看不到的一律回 404。

| 端點 | 方法 | 說明 |
|---|---|---|
| `/doc-outbox/api/state` | GET | 我所在的單位與角色 `units`、待處理件數 `todo` |
| `/doc-outbox/api/items` | GET | 公文清單 `{items, total}`，最近更新的在前。參數都選填：`view`（`mine` 我擬的 / `review` 待我審核 / `desk` 待發文 / `all`）、`unit`、`state`、`q`、`limit`（最多 200）、`offset` |
| `/doc-outbox/api/items` | POST | 新的一件：`{"unit_id": "…", "title": "…", "text": "…", "org_codes": {}}`；`"blank": true` 用空白函；`"case_id"` 從自己的公文撰擬案件帶入。只收函 |
| `/doc-outbox/api/items/{case_id}` | GET | 一件公文：本文、附件、檢查結果 `issues`、關卡 `stages`、處理紀錄 `events`、我現在能做的動作 `actions`、完整性 `integrity`（`ok`、`changed`、`missing`，其他值是沒有辦法確認） |
| `/doc-outbox/api/items/{case_id}` | PUT | 擬稿人修改 `title`、`text`、`org_codes`（只有擬稿與退回修改時可以） |
| `/doc-outbox/api/items/{case_id}/attachments` | POST | 加附件：multipart `rev`、`files` |
| `/doc-outbox/api/items/{case_id}/attachments/{att_id}` | GET / DELETE | 下載 / 移除附件（移除要帶 `?rev=`） |
| `/doc-outbox/api/items/{case_id}/pdf` | GET | 本文的 PDF；取號之前有「草稿」浮水印 |
| `/doc-outbox/api/items/{case_id}/submit` | POST | 送核；單位有多個流程時帶 `flow_id`。檢查沒過回 409 `CHECK_FAILED`，`detail.issues` 列出原因 |
| `/doc-outbox/api/items/{case_id}/approve` | POST | 核准；最後一關核准就是決行。不能核自己擬的公文 |
| `/doc-outbox/api/items/{case_id}/return` | POST | 退回修改，`comment` 必填；重新送核從第一關開始 |
| `/doc-outbox/api/items/{case_id}/reject` | POST | 不同意，`comment` 必填 |
| `/doc-outbox/api/items/{case_id}/withdraw` | POST | 擬稿人撤回 |
| `/doc-outbox/api/items/{case_id}/number` | POST | 決行後取號（收發人員）：`doc_date`（空著＝今天）；人工填寫文號的單位帶 `doc_no` |
| `/doc-outbox/api/items/{case_id}/package` | POST | 下載 ZIP 交換包（收發人員）：`{"presentation": true}` 放進本文的 PDF。內容跟決行的那一版不同時回 409 `CONTENT_CHANGED` |
| `/doc-outbox/api/items/{case_id}/sent` | POST | 登記已送出（收發人員）；只是記錄，本站不知道對方有沒有收到 |
| `/doc-outbox/api/items/{case_id}/unsent` | POST | 取消已送出，`comment` 必填 |
| `/doc-outbox/api/items/{case_id}/reopen` | POST | 已決行或已取號的退回擬稿，`comment` 必填；重新決行後沿用原號 |
| `/doc-outbox/api/items/{case_id}/void` | POST | 作廢（收發人員），`comment` 必填；號碼不再使用 |
| `/doc-outbox/api/items/{case_id}/comment` | POST | 加註說明，`comment` 必填 |
| `/doc-outbox/api/items/{case_id}/delete` | POST | 擬稿人刪除（擬稿、撤回、不同意的）；365 天後才真正清除 |

```bash
curl http://localhost:8765/doc-outbox/api/items/CASE_ID/submit \
  -H "Authorization: Bearer YOUR_TOKEN" -H "Content-Type: application/json" \
  -d '{"rev": 2, "comment": "請核示"}' | jq
```

除了 `comment` 與 `package`，每次變更都要帶 `rev`（讀到的那一版）；已經被別人更新過回 409 `CONFLICT`，狀態不對回 409 `BAD_STATE`，角色不能做回 403 `NOT_ALLOWED`。

送核之後，案件、每一張核准與檔案都要跟當時的紀錄一致，才能核准、取號、下載與登記送出；不一致時回 409 `CONTENT_CHANGED`，沒有辦法確認時回 409 `SEAL_UNKNOWN`。

**再次確認身分**：`approve`、`number` 與 `package` 預設要在登入或確認後 10 分鐘內執行，否則回 403 `REAUTH_REQUIRED`，`detail.method` 是確認方式。用 `POST /me/reauth` 確認，**只接受瀏覽器的登入 cookie，API Token 不能做這三個動作**；管理員可以在「設定 → 電子公文交換」關閉。

| 端點 | 方法 | 說明 |
|---|---|---|
| `/me/reauth` | GET | 回傳確認方式 `method`（`password` 登入密碼、`totp` 驗證碼、`login` 要重新登入）與還有幾秒不必再確認 `left` |
| `/me/reauth` | POST | 送 `{"answer": "…"}`，內容是密碼或驗證碼；錯 5 次後 10 分鐘內回 429 |

ZIP 交換包裡是 `<號碼>.di`、`<號碼>.sw`、`<號碼>_ATTCH1.pdf`…，有放本文 PDF 時多一個 `<號碼>_di.pdf`；號碼取自發文字號。

## 10. Job 模式 API

長時間或批次操作走 job queue。流程：

1. 呼叫對應工具的提交 endpoint → 拿到 `{"job_id": "..."}`
2. 輪詢 `GET /api/jobs/{job_id}` 直到 `status == "completed"`
3. 下載 `GET /api/jobs/{job_id}/download` 取結果（單檔 PDF / 多檔 ZIP）

### LLM 校驗（pdf-fill）

```text
POST /api/llm-review
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `file` | file | ✓ | PDF（已填好欄位，準備校驗） |
| `template_id` | str | ✓ | 範本 ID（admin 端記住的版型） |
| `rounds` | int | | 審查輪數，預設讀 admin 設定 |

```bash
curl -X POST http://localhost:8765/api/llm-review \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -F "file=@filled.pdf" -F "template_id=vendor_form_v3" \
  | jq
# → {"job_id": "..."}
```

回應：`{"job_id": "..."}`。

### 查 job 狀態

```text
GET /api/jobs/{job_id}
```

```bash
curl http://localhost:8765/api/jobs/abc123 \
  -H "Authorization: Bearer YOUR_TOKEN" | jq
```

回應：

```json
{
  "job_id": "abc123...",
  "status": "running",
  "progress": 0.65,
  "message": "校驗第 5 / 12 欄位",
  "error": null,
  "tool": "pdf-fill-llm"
}
```

`status`：`pending` / `running` / `completed` / `failed`。

### 下載 job 結果

```text
GET /api/jobs/{job_id}/download
GET /api/jobs/{job_id}/download/{filename}    # 同一份結果，只是讓瀏覽器存成這個檔名
```

```bash
curl http://localhost:8765/api/jobs/abc123/download \
  -H "Authorization: Bearer YOUR_TOKEN" \
  --output result.pdf
```

回應：結果檔（PDF / ZIP）。未完成（`status != completed`）回 `409`。

### 下載 job 結果為 PNG

```text
GET /api/jobs/{job_id}/download-png
```

```bash
curl http://localhost:8765/api/jobs/abc123/download-png \
  -H "Authorization: Bearer YOUR_TOKEN" \
  --output result.zip
```

回應：把 job 的 PDF 結果 render 成 PNG（多頁 / 多檔自動打 ZIP）。

### 列出自己的作業（「我的作業」）

```text
GET /api/jobs?active=false&limit=50&offset=0
```

「我的作業」頁用的清單，只列自己的作業（`active=true` 只列排隊中與進行中的）。每一列有 `status`、`progress`、`has_result`（下載檔還在不在）、`view_url`（「開啟」要去的那一頁）與 `view_ok`。

回應裡的 `view_ok` 是 `view_url` 那一頁現在還打不打得開：`view_url` 有值但 `view_ok` 是 `false`，代表資料已過保留期被清掉。判斷要不要給「開啟」請用 `view_ok`，**不可以用 `has_result` 代替**（逐句翻譯沒有下載檔，但「開啟」打得開）。

---

## 10b. MCP（AI 客戶端）

讓 Claude Code、Codex CLI、OpenCode 這類 AI 客戶端透過 MCP（Model Context Protocol）呼叫本站**不用 LLM** 的工具。
**預設關閉**，管理員在「設定 → MCP（AI 連接）」打開。

```text
POST /mcp                   # JSON-RPC 2.0（Streamable HTTP，只回 JSON、無狀態）
GET  /mcp                   # 405（不提供 SSE）
POST /mcp/files/upload      # 用一次性票證上傳檔案進工作區
GET  /mcp/files/download    # 用一次性票證下載工作區的檔案
```

**認證**：`Authorization: Bearer <API Token>`。這張 Token 要在設定頁另外勾「允許 MCP」；站台啟用認證時，
Token 要綁定使用者（「API Token」頁的「綁定使用者」欄，或 `POST /admin/api/tokens/owner`），權限照那位使用者（沒有某支工具的權限就看不到、也叫不動）。有帶 `Origin` 標頭時要是站台網址那個來源。
協定版本支援 `2025-11-25`、`2025-06-18`、`2025-03-26`、`2024-11-05`。

**允許 MCP 的 Token 只能經 MCP 使用**（v1.17.38 起）：拿它直接呼叫一般 API 回 403 `MCP_TOKEN_REST_DENIED`。
AI 客戶端讀得到自己設定裡的 Token，同一張如果也能直接打 API，MCP 這一層的限制（AI 用印、PDF 編輯器不收圖片、沒開放的工具）就沒有作用。
要寫程式呼叫 API，請另外建一張沒有允許 MCP 的 Token。

**工具清單只有固定 9 個**（不管開放多少支本站工具都不會變多，不會佔滿模型的上下文）：

| MCP 工具 | 作用 |
|---|---|
| `jtdt_catalog` | 列出可以執行的工具（名稱、分類、一行說明） |
| `jtdt_describe` | 一支工具的參數、輸入檔與範例 |
| `jtdt_run` | 執行：`tool`、`files`（工作區檔案編號）、`params`；結果存進工作區。超過約 45 秒回 `job_id` |
| `job_status` | 等待 / 取得 `jtdt_run` 的結果 |
| `workspace_list` | 列出自己工作區的檔案 |
| `workspace_upload_url` | 取得一次性上傳指令（`curl`），讓 AI 自己上傳本機檔案 |
| `workspace_upload_inline` | 256 KB 以下的小檔直接用 Base64 上傳（給不能執行指令的客戶端） |
| `workspace_download_url` | 取得一次性下載指令（`curl`） |
| `workspace_read_text` | 分頁讀工作區裡的文字檔 |

目前開放的工具（共 48 支）：

* 文件轉換：`office_to_pdf`（辦公文件轉 PDF）、`document_to_images`（辦公文件轉圖片）、`image_to_pdf`（圖片轉 PDF）、`pdf_to_markdown`（PDF 轉 Markdown）、`markdown_to_document`（Markdown 轉辦公文件）、`office_convert`（辦公文件格式互轉）、`pdf_to_office`（PDF 轉文書檔）、`pdf_to_slides`（PDF 轉簡報）
* PDF 編修：`pdf_merge`（檔案合併）、`pdf_split`（頁面分拆）、`pdf_compress`（PDF 壓縮）、`pdf_rotate`（頁面轉向）、`pdf_page_numbers`（插入頁碼）、`pdf_watermark`（浮水印）、`watermark_image_list`（浮水印：可用圖片清單）、`pdf_flatten_annotations`（註解平面化）、`pdf_remove_annotations`（註解清除）、`pdf_encrypt`（PDF 密碼保護）、`pdf_decrypt`（PDF 密碼解除）、`pdf_n_up`（多頁合併）、`pdf_clean_metadata`（中繼資料清除）、`pdf_reorder_pages`（頁面整理）、`pdf_page_size`（頁面尺寸統一）、`pdf_bookmarks`（書籤與目錄）、`document_straighten`（掃描修正）、`pdf_add_border`（頁面加框）、`scan_merge`（掃描拼合）、`document_deidentify`（文件去識別化）、`pdf_fill_form`（表單自動填寫）、`pdf_edit`（PDF 編輯器）
* 擷取與統計：`pdf_extract_text`（擷取文字）、`document_word_count`（字數統計）、`pdf_extract_images`（擷取圖片）、`pdf_ocr`（OCR 文字辨識）、`pdf_extract_attachments`（PDF 附件萃取）、`pdf_hidden_content_scan`（隱藏內容掃描）、`text_list_process`（清單處理）、`transit_proof_parse`（乘車證明整理）、`pdf_list_annotations`（註解整理）、`einvoice_scan`（電子發票處理）、`text_deidentify`（文字去識別化）、`meeting_transcribe`（會議錄音轉逐字稿）、`business_card_read`（名片辨識）
* 比對：`text_diff`（文字差異比對）、`document_diff`（文件差異比對）、`submission_check`（送件前檢核）
* 查詢：`vat_lookup`（統編查詢）、`pdf_fill_companies`（表單自動填寫：公司清單）

PDF 密碼解除（`pdf_decrypt`，也支援高鐵模式）、表單自動填寫（`pdf_fill_companies`、`pdf_fill_form`，填進去的是公司資料）、會議錄音轉逐字稿（`meeting_transcribe`，檔案大、處理久）、名片辨識（`business_card_read`，處理的是別人的聯絡資料、結果未經人工校對）預設不開放，要管理員另外勾選。有 LLM 選項的工具（文件 / 文字去識別化、註解整理、電子發票處理、送件前檢核、表單自動填寫等）經 MCP 一律不使用 LLM。PDF 編輯器（`pdf_edit`）經 MCP 只能放文字與圖形，不收圖片、印章、簽名。用印、騎縫章、以 LLM 為核心的工具（公文撰擬、逐句翻譯、文件翻譯、會議摘要）、事務機與加密紙本備份不經 MCP 開放。辦公文件格式互轉與 OCR 文字辨識在伺服器端是背景作業，`jtdt_run` 會等到做完；等太久會先回作業編號，AI 用 `job_status` 查。設定頁點工具卡片可以看每一支給 AI 的用法、參數與回傳值。

執行時在伺服器內部用**同一張 Token** 呼叫各工具原本的 API，檢查、權限、稽核都跟 REST 一樣（稽核標「經由 MCP」）。

**檔案大小上限**：`jtdt_catalog` 與 `workspace_list` 的回應都帶 `limits`（`upload_max_mb`、`audio_video_max_mb`、`inline_max_kb`、`workspace_quota_mb`、`workspace_free_mb`、`retention_hours`、`ticket_minutes`），AI 上傳前就看得到；
值跟實際檢查用同一份設定（工作區單檔上限與全站請求上限取小的），`null` 是本站沒設上限，前面若有反向代理可能更小。

**檔案傳輸（檔案內容不經過模型）**：`workspace_upload_url` / `workspace_download_url` 回一張一次性票證與 `curl` 指令。
票證放在標頭 `X-JTDT-Ticket`（不放網址）、15 分鐘有效、只能用在一個檔；上傳**存好才算用掉**（斷線可以重傳，
成功後再送回 `409` 與原本的檔案編號）；可以帶 `sha256`，不符回 `422`；比申報的大小大回 `413`；預設綁發出時的來源 IP。
網址用設定的站台網址組；**站台網址沒填時用這次呼叫連進來的網址**（`Host` 標頭＋反向代理的 `X-Forwarded-Proto`，`Host` 格式不對就不發）。網址是 HTTP 時要管理員另外允許。`Origin` 檢查一律只認設定的站台網址，不跟著 `Host`。

```bash
# 列出工具（JSON-RPC）
curl -s -X POST http://localhost:8765/mcp \
  -H "Authorization: Bearer YOUR_TOKEN" -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | jq

# 上傳（票證從 workspace_upload_url 拿）
curl -sS --fail-with-body -H 'X-JTDT-Ticket: TICKET' -F 'file=@report.pdf' http://localhost:8765/mcp/files/upload
# → {"ok": true, "file_id": "...", "name": "report.pdf", "bytes": 12345, "sha256": "..."}
```

**客戶端設定**（設定頁有填好網址的範例）：

```bash
# Claude Code
claude mcp add --transport http jt-doc-tools https://docs.example.com/mcp --header "Authorization: Bearer YOUR_TOKEN"
```

```toml
# Codex CLI：~/.codex/config.toml（Token 放環境變數 JTDT_TOKEN）
[mcp_servers.jt-doc-tools]
url = "https://docs.example.com/mcp"
bearer_token_env_var = "JTDT_TOKEN"
```

```json
{"mcp": {"jt-doc-tools": {"type": "remote", "url": "https://docs.example.com/mcp", "enabled": true,
  "oauth": false, "headers": {"Authorization": "Bearer {env:JTDT_TOKEN}"}}}}
```

上面是 OpenCode 的 `opencode.json`。Claude Desktop 用 `mcp-remote` 轉接（只能用 256 KB 以下的小檔）。

**限制與稽核**：每張 Token 每分鐘的呼叫數、同時執行的作業數有上限（設定頁可調）；每一次執行寫 `mcp_call` 稽核
（工具、Token 名稱、使用者、來源 IP、輸入與輸出的檔案編號），上傳 / 下載寫 `mcp_upload` / `mcp_download`，不記文件內容與票證。

**管理端點**（管理員，session）：`GET /admin/mcp`（設定頁）、`POST /admin/mcp/save`（總開關、站台網址、開放的工具、
限流、票證設定、`allow_stamp`）、`POST /admin/mcp/token`（`{"preview": "<遮罩>", "allowed": true}`，打開 / 關閉某張 Token 連 MCP；
`{"preview": "<遮罩>", "stamp": true}`，打開 / 關閉這張 Token 經 AI 用印，要先綁使用者、允許 MCP）。

### AI 用印（v1.17.38）

AI 經 MCP 用資產庫裡**事先開放 AI 使用**的章蓋章。**預設關閉**，以下條件缺一個就拒絕（AI 的工具清單裡也看不到）：

1. 站台啟用帳號登入
2. 「設定 → MCP」打開「允許 AI 用印」
3. 那張 API Token 綁定使用者，而且在 Token 清單勾「用印」（改綁給別人、關掉 MCP 時自動收回）
4. 使用者有「用印與簽名」（騎縫章要「騎縫章」）的工具權限
5. 那顆章在「設定 → 用印申請」開放 AI 使用（使用模式要是「直接使用」），使用者在可以用的對象裡，今天還沒到上限
   （每日上限算「處」：一次蓋 4 處算 4；檢查與扣用量在同一個交易裡，蓋章失敗會退回）

不收上傳的圖片、不收文字產生的章；章的圖檔不給 AI。「僅限核准案件使用」的章 AI 一律不能用。

MCP 工具（條件齊了才看得到，不在上面「開放的工具」逐支開關）：`stamp_list`（可以用的章）、`pdf_stamp`（用印與簽名）、
`pdf_seam_stamp`（騎縫章）、`stamp_request_status`（查待確認的那一件），以及 v1.17.54 的常用組合
`stamp_preset_list`、`stamp_preset_save`、`stamp_preset_delete`。

對應的端點是 **MCP 轉呼叫用的**：只收經 MCP 來的呼叫（拿允許 MCP 的 Token 直接打會被上面那條擋下，回 403），網頁登入也不能用這幾支蓋章。
AI 一律經 MCP 的 `jtdt_run` 呼叫上面四個 MCP 工具；下面列出來是為了說明參數與回應：

```text
GET  /api/ai-stamp/seals?tool=pdf-stamp        # 或 tool=pdf-seam-stamp
POST /tools/pdf-stamp/api/ai-stamp             # file（PDF 或文書檔）+ placements_json 或 preset（擇一）+ dry_run
POST /tools/pdf-seam-stamp/api/ai-seam-stamp   # file + asset_id + 騎縫章設定
GET  /api/ai-stamp/requests/{request_id}
GET  /api/ai-stamp/presets                     # 常用組合（自己的）
POST /api/ai-stamp/presets                     # {"name", "placements"}：新增或覆蓋
POST /api/ai-stamp/presets/delete              # {"name"}
```

`placements_json` 是陣列，每一項 `{"asset_id", "page", 位置, 大小}`（v1.17.54 起）：

* `page`：整數是第幾頁（0 起算）；字串是 `all`、`first`、`last`、`3`、`2-5`、`1,3,5-6`（1 起算）。超出頁數回 400。
* 位置三選一：`x_mm` / `y_mm`（左上角為原點，顯示的頁面座標）；`anchor`（`top-left`、`top-center`、`top-right`、`center-left`、`center`、`center-right`、`bottom-left`、`bottom-center`、`bottom-right`）加 `margin_mm`（離邊，預設 15）；`anchor_text`（頁面上的字，例如「負責人」「立書人」，1～50 字）加 `anchor_side`（`right` 預設 / `left` / `above` / `below` / `over`）、`gap_mm`（預設 2）、`anchor_match`（`first` 預設 / `last` / 1 起算的第幾個）。`anchor` 與 `anchor_text` 都可以再加 `offset_x_mm` / `offset_y_mm`（往右、往下為正）。都沒給就用那顆章在資產庫設好的位置。
* 頁數是好幾頁時，`anchor_text` 找不到的頁跳過（回應的 `skipped`）；每一頁都找不到回 400（掃描檔沒有文字層就找不到，請改用座標或 `anchor`）。
* 大小：只給 `width_mm`（或只給 `height_mm`）時另一邊照章的比例；都沒給用章設好的大小。另有 `rotation_deg`、`opacity`（0.05～1）。
* 算出來的位置一律夾在頁面裡（回應的 `clamped` 標出有被夾過的）。

一件最多 50 項、展開成每一處之後最多 200 處；每日上限算展開後的處數。數值不收 NaN、無限大，寬高要大於 0、不超過 2000 mm，角度在 ±360 之間；不認得的欄位回 400。`preset` 是常用組合的名稱（跟 `placements_json` 擇一）。檔案可以是 PDF 或文書檔（先轉成 PDF 再蓋）。

`dry_run=true` 時不蓋、不扣用量、不建立待確認，回 `{"dry_run": true, "placements", "skipped", "preview": {"page", "page_number", "png_base64"}}`。預覽圖是第一處那一頁，章的位置只畫框線與章名、不放章圖（還沒確認的章不可以有蓋好的樣子）；章還是要能用（沒開放 AI 的章一樣 403）。經 MCP 時預覽圖存進工作區，回 `preview_files`。

每一處的實際落點（`asset_id`、`name`、`page`、`page_number`、`x_mm`、`y_mm`、`width_mm`、`height_mm`、`rotation_deg`、`opacity`、`how`、`clamped`）在 202 的回應裡、蓋好時在 `X-JTDT-Stamp-Placements` 標頭（JSON；太長時只有 `count`）；經 MCP 一律放在結果的 `placements`，下次可以直接拿來重用。

常用組合是每個人自己的（別人看不到），只存位置設定、不存章圖；存的時候每一顆章都要是你現在能用的，用的時候照樣過授權、上限與本人確認。名稱 1～40 字、不收控制字元與 `<` `>`，每人最多 50 個（超過回 409 `TOO_MANY_PRESETS`）；稽核 `ai_stamp_preset`。本人在網頁「AI 用印確認」頁也看得到、可以刪除（`GET /ai-stamp/api/presets`、`POST /ai-stamp/api/presets/delete`，只收網頁登入）。

批次：MCP 的 `pdf_stamp` 一次可以給 1～20 個檔，每一份各自送一次（各自是一件 AI 用印、各自扣用量與等確認），結果在 `results`（每份的 `source` 與 `status`：`done` / `pending` / `error`）；某一份失敗不影響已經蓋好的。

騎縫章的設定欄位同 `/api/pdf-seam-stamp`（`mode`、`group`、`edge`、
`size_mm`、`offset_mm`、`pos_mm`、`angle_deg`、`opacity`、`jitter_pos`、`jitter_angle`、`seed`），但只收 `asset_id`，
不收 `stamp`、`text`、`shape`、`color`。

MCP 的 `jtdt_run` 範例（`files` 是先用 `/mcp/files/upload` 傳上去的工作區檔案編號）：

```json
{"tool": "pdf_stamp", "files": ["<file_id>"],
 "params": {"placements_json": "[{\"asset_id\": \"<seal id>\", \"page\": \"last\", \"anchor_text\": \"負責人\", \"width_mm\": 20}]",
            "dry_run": true}}
```

回應：不需要確認的章直接回蓋好的 PDF（標頭 `X-JTDT-AI-Stamp` 是這一次的編號）；需要確認的章回 **202**
`{"status": "pending", "request_id", "expires_at"}`，Token 綁定的本人在網頁「用印申請」的「AI 用印」分頁（`/seal-request#ai`；v1.17.56 以前是獨立的 `/ai-stamp`，舊網址會轉過去）按核准後，
`GET /api/ai-stamp/requests/{request_id}` 的 `status` 變成 `approved` 並帶 `file.file_id`（存在本人的工作區）。
核准與退回只能用網頁登入（`POST /ai-stamp/api/{request_id}/approve`、`POST /ai-stamp/api/{request_id}/reject`），帶 API Token 的請求一律 403；
24 小時沒處理變成 `expired`、檔案刪除。按核准時再檢查一次條件（章的 AI 授權與對象、工具權限、AI 用印與 MCP 開關、帳號啟用），
有任何一項已經不成立就回 409 `NO_LONGER_ALLOWED`，這件變成 `void`、檔案刪除。每人同時待確認最多 20 件、待確認區最多 500 MB（超過回 429 `TOO_MANY_PENDING`）。
通知只寫章名、Token 名稱與時間，不寫 AI 送來的檔名。確認頁另外用 `GET /ai-stamp/api/pending`、`GET /ai-stamp/api/{request_id}/preview/{page}`（加 `?size=large` 是放大檢視用的大圖）。

錯誤：條件不符 403（訊息帶代碼，例如 `MCP_OFF`、`STAMP_OFF`、`TOKEN_NOT_MCP`、`TOKEN_NOT_ALLOWED`、`NOT_VIA_MCP`、`ASSET_NOT_ALLOWED`）、超過每日上限 429。
原本的 `/api/pdf-stamp`、`/api/pdf-seam-stamp` 不收經 MCP 來的呼叫（403）。

每一次寫稽核 `ai_stamp`（核准 / 退回 / 逾時寫 `ai_stamp_decision`）：使用者、Token 名稱、章、頁、原檔與成品的 SHA-256、
是否經確認、確認者；不含章的圖。產出的 PDF 文件資訊裡有一筆不顯示的 `JTDTAIStamp`（編號與時間）。
管理員：`GET /admin/mcp/ai-stamp`（紀錄頁）、`GET /admin/mcp/ai-stamp.json`、`GET /admin/mcp/ai-stamp.csv`
（篩選 `asset_id`、`user_id`、`since`、`until`，日期 `YYYY-MM-DD`）；每顆章的 AI 設定是
`PUT /admin/seal-request/api/assets/{asset_id}` 的 `ai`（`enabled`、`subjects`、`confirm`、`daily_limit`）。

---

## 11. 管理端 API

需 admin 登入或 admin role token。

### 辦公文件編輯器設定

```text
GET  /admin/office-editor/api/settings
PUT  /admin/office-editor/api/settings
POST /admin/office-editor/api/test
POST /admin/office-editor/api/check
GET  /admin/office-editor/api/sessions
POST /admin/office-editor/api/sessions/terminate
```

`PUT` 收 JSON：`enabled`、`strategy`（`priority` / `balance` / `by_format` / `fixed`）、`servers`（清單順序＝優先順序，每台 `{name, kind: "cool" | "oxool" | "ncods", url, enabled, allowed_ips, max_docs, use, formats, theme}`；`allowed_ips` 必填，沒填這台的讀寫一律拒絕；`theme` 選填（COOL / OxOOL：開編輯器時送給伺服器的佈景主題名稱，伺服器改載入 `browser/dist/<theme>/` 的樣式；一行安裝的 OxOOL 放好了 `jtdt`，共編時別人的名字標籤一直顯示、字放大；只收英數、底線、連字號，最多 32 字）、`wopi_base`（網頁 Office 伺服器回連本站的網址）、`token_hours`（1～24）。要先啟用登入才能 `enabled: true`。`GET` 另外回每台的 `status`（`health`：`up` / `down` / `unknown`，`open`：目前開著幾份）。
`test` 收 `{kind, url}`（或 `server_id`），讀伺服器的 discovery，回 `{product, version, edit, view, view_only, proof_key, family, kind_mismatch, alias_snippet, snippet_kind}`。`alias_snippet` 是伺服器那邊要加的允許設定：COOL / OxOOL 是 alias_groups 的一行（`snippet_kind: "wsd"`），NCODS 是 ipfilter 的一條規則（`snippet_kind: "ncods"`）；`kind_mismatch` 為 `true` 表示選的類型跟伺服器實際的不符。
`check`：狀態還不知道（`unknown`，例如服務剛重啟）的伺服器各讀一次 discovery，回每台的 `status`（設定頁打開時自動呼叫）。
`sessions` 回正在編輯的文件（`sid`、`user`、`file`、`server`、`kind`、`mode`、`opened_at`、`last_wopi`、`state`、`page_open`、`locked`、`save_on_close`）；`sessions/terminate` 收 `{sid}`（一份）或 `{server_id}`（整台），強制中止並記稽核。

### 工作區檔案分享設定

```text
GET    /admin/workspace-share/api/settings
PUT    /admin/workspace-share/api/settings
GET    /admin/workspace-share/api/shares
PUT    /admin/workspace-share/api/shares/{share_id}/permanent
DELETE /admin/workspace-share/api/shares/{share_id}
```

`PUT` 收 JSON：`enabled`、`coedit`（多人共編，預設 `true`；關掉時既有的編輯權一律不作用）、`max_days`（分享到期上限，1～3650 天，預設 30）、`remind_days`（到期前幾天提醒擁有者，0～30，0＝不提醒）、`notify_filename`（Email / 通訊軟體的分享通知要不要寫檔名，預設 `false`）。要先啟用登入才能 `enabled: true`（409 `AUTH_REQUIRED`）。`GET settings` 另外回 `auth_enabled`、`workspace_enabled`、`active`（三個條件都成立才真的作用）。
`shares` 列出分享中的檔案（`id`、`owner`、`name`、`targets` 對象數、`created_at`、`expires_at`、`permanent`），管理員看不到檔案內容；`DELETE` 撤銷一筆並記稽核 `workspace_share_revoke`（`by_admin: true`）。
`permanent` 收 JSON `{permanent: true|false}`：設成**長期分享**（不到期、檔案不被保留期限清掉、不寄到期提醒，直到擁有者或管理員撤銷）或改回一般分享（到期＝現在起算 `max_days` 天）；記稽核 `workspace_share_permanent`。長期分享在各 API 回 `permanent: true`、`expires_at: null`；擁有者改分享對象時送的到期日不影響長期分享。找不到（不存在、已撤銷、已到期）404。

### 上傳檔案檢查

```text
GET  /admin/upload-scan/api/status
PUT  /admin/upload-scan/api/settings
POST /admin/upload-scan/api/test
```

兩層都選用、預設關閉（v1.17.77）。`PUT` 收 JSON：`av`（`enabled`、`engine`：`auto` / `clamav` / `defender` / `amsi`、`clamd`：空白或 socket 路徑或 `tcp://主機:埠`、`max_mb` 1～2048、`timeout_s` 5～600）與 `rules`（`enabled`、`extra_dir`：這台主機上存在的絕對路徑或空白）。文件規則要先在主機上 `sudo jtdt rules install`（YARA-X，預設不裝），沒裝時 `rules.enabled: true` 回 400。`status` 回目前設定、病毒碼掃描引擎是否可用（ClamAV 版本、Defender 或 AMSI）、YARA-X 是否安裝與版本、自訂規則檔與編譯失敗的檔案。`test` 用防毒測試字串（EICAR）與一份帶 JavaScript 的範例 PDF 實際檢查一次，回 `{av: {engine, detected, signature, unscanned}, rules: {hits, error}}`，不寫稽核。

啟用病毒碼掃描後，所有上傳端點（含本文件的 `/api/*` 與 MCP 傳檔）收到判定有惡意程式的檔案時回 **400**（`detail` 寫檔名與病毒碼名稱；MCP 傳檔回 `{"ok": false, "error": "BLOCKED", "signature": …}`），檔案不會進到工具；掃毒服務連不上、逾時或超過 `max_mb` 時照常處理。稽核事件：`upload_blocked`、`upload_unscanned`、`upload_rule_match`（文件規則命中只記錄、不擋）。

```text
GET /upload-scan/progress/{progress_id}?after=0&wait=true
```

上傳時想知道檢查進行到哪裡（v1.17.94）：自己產生一個 32 位小寫十六進位的編號，放在上傳請求的 `X-Upload-Scan-Id` 標頭，再用同一個編號查這個端點。回 `{seq, stage, engine, index, total, checks}`：`stage` 是 `av`（掃描病毒碼）、`rules`（檢查文件規則）、`done`（檢查結束），還沒開始或沒有啟用檢查時是空字串；`index` / `total` 是第幾個檔案；`checks` 是各項結果，值為 `passed`（通過）、`skipped`（沒有檢查到）、`partial`（文件規則只檢查了一部分：有密碼、內容太多或層數太深）、`flagged`（文件規則有命中，不擋）、`blocked`（拒收）；`rules_seen` 只說文件規則有沒有全部檢查（`passed`、`partial`、`skipped`），有命中時也看得出來。`after` 帶上次的 `seq`，`wait=true` 時狀態一變就回，最多等 10 秒。只有上傳的人查得到，編號格式不正確回 400。

### 列出資產

列出所有印章 / 簽名 / Logo / 浮水印資產。

```text
GET /admin/api/assets
```

```bash
curl http://localhost:8765/admin/api/assets \
  -H "Authorization: Bearer ADMIN_TOKEN" | jq
```

### 讀取 / 更新 LLM 設定

```text
GET  /admin/api/llm/settings
POST /admin/api/llm/settings
```

```bash
# 讀取
curl http://localhost:8765/admin/api/llm/settings \
  -H "Authorization: Bearer ADMIN_TOKEN" | jq

# 更新
curl -X POST http://localhost:8765/admin/api/llm/settings \
  -H "Authorization: Bearer ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"enabled":true,"base_url":"http://localhost:11434","model":"gemma4:26b"}'
```

`api_key` **讀取時不會回傳金鑰本身**：已設定時是 `"__KEPT__"`，沒設定是空字串。
更新時送 `"__KEPT__"` 或不送這個欄位＝不動，送新的字串＝換成這把（加密存放），送空字串＝移除。

### 測試 LLM 連線

```text
POST /admin/api/llm/test-connection
```

| 參數 | 類型 | 必填 | 說明 |
|---|---|---|---|
| `base_url` | str | | 要測的位址。**不給就測目前已存檔的設定** |
| `api_key` | str | | 同上，不給就用已存檔的。送 `"__KEPT__"` 時，**只有 `base_url` 跟存檔的一樣才會帶上存著的金鑰** |
| `timeout_seconds` | num | | 上限 30 秒（管理頁不能卡住） |

JSON body。管理頁的「測試連線」按鈕會把**還沒存檔**的那組設定帶進來；
命令列只想確認「現在這組通不通」時整個 body 都可以省略。

```bash
# 測目前存檔的設定
curl -X POST http://localhost:8765/admin/api/llm/test-connection \
  -H "Authorization: Bearer ADMIN_TOKEN" | jq
# → {"ok": true, "latency_ms": 42, "error": null, "models": [...]}

# 測一組還沒存的設定
curl -X POST http://localhost:8765/admin/api/llm/test-connection \
  -H "Authorization: Bearer ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"base_url": "http://10.0.0.5:11434/v1"}' | jq
```

連不上時**回 200**、`ok: false` 加 `error` —— 「我們測不到對方」不是
這個請求本身失敗。

### 抓 LLM 模型清單

```text
GET /admin/api/llm/models
```

```bash
curl http://localhost:8765/admin/api/llm/models \
  -H "Authorization: Bearer ADMIN_TOKEN" | jq
```

### 系統相依套件狀態

```text
GET /admin/api/sys-deps
```

```bash
curl http://localhost:8765/admin/api/sys-deps \
  -H "Authorization: Bearer ADMIN_TOKEN" | jq
```

### 企業 logo 狀態

```text
GET /admin/api/branding
```

```bash
curl http://localhost:8765/admin/api/branding \
  -H "Authorization: Bearer ADMIN_TOKEN" | jq
```

回傳有沒有上傳企業 Logo、站台名稱，以及目前的左側選單配色（`sidebar_theme`）與內建 Logo（`builtin_logo`）；清單 `sidebar_themes` 列出 12 種配色（`id`、`kind` 是 `gradient` 或 `solid`、`tone` 是 `dark` 或 `light`、名稱、說明），清單 `builtin_logos` 列出兩個內建 Logo（`jt` Jason Tools Logo、`doc` 文件圖示）。另有首頁 Logo 光暈（`hero_glow`）與標題文字（`hero_title`）的顏色，清單 `hero_glows`（8 種，`none` 是不要光暈）與 `hero_titles`（7 種）列出可選的代號與名稱。`sidebar_desc` 是左側選單的名稱下面要不要列說明（預設 `true`）。

### 左側選單配色、說明文字與內建 Logo

```text
POST /admin/branding/appearance
```

```bash
curl -X POST http://localhost:8765/admin/branding/appearance \
  -H "Authorization: Bearer ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"sidebar_theme": "ocean", "builtin_logo": "doc"}'
```

送 `sidebar_theme`、`builtin_logo`、`hero_glow`、`hero_title`、`sidebar_desc`（`true` / `false`）其中一項或幾項，代號見上一節的清單；有一項不認得就回 **400**，一項都不改。回改完之後的設定，加上 `sidebar_tone`（`dark` / `light`）與側欄、頁籤圖示現在該用的 Logo 網址（`sidebar_logo`、`icon_logo`）。上傳過企業 Logo 時一律用那一張，內建 Logo 的選擇在還原預設之後才生效。改了寫一筆稽核記錄（`settings_change`，對象 `branding`）。

### 預設介面語言

```text
POST /admin/branding/default-locale
```

```bash
curl -X POST http://localhost:8765/admin/branding/default-locale \
  -H "Authorization: Bearer ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"locale": "zh-Hant"}'
```

設定沒有選過語言的人看到的介面語言。`locale` 是 `zh-Hant`、`en`、`ja`、`th` 其中一個（固定用那一種），或 `browser-zh` / `browser`（跟著瀏覽器語言，語言清單裡沒有中文、日文、泰文時用繁中 / 英文）；不認得的值回 **400**。目前的值在 `GET /admin/api/branding` 的 `default_locale`。改了寫一筆稽核記錄（`settings_change`，對象 `branding`）。

### 收文匣（管理員）

功能開關、保留期限，以及每個單位的收發人員、承辦人與單位主管。功能預設不啟用；啟用前要先啟用帳號登入（否則回 409 `AUTH_REQUIRED`）。管理員在這裡只看得到件數，看不到公文。

| 端點 | 方法 | 說明 |
|---|---|---|
| `/admin/doc-inbox/api/state` | GET | 目前狀態：`enabled`、`auth_enabled`、`retention_days`、`units` |
| `/admin/doc-inbox/api/settings` | PUT | 改設定，只送要改的：`{"enabled": true, "retention_days": 0}`（從結案那天起算，0 ＝ 不自動刪除） |
| `/admin/doc-inbox/api/units` | POST | 新增單位：`name` 必填，`clerks`、`handlers`、`managers` 選填；人員、群組與組織單位寫成 `{"type": "user", "key": "5"}`（`user` / `group` / `ou`） |
| `/admin/doc-inbox/api/units/{unit_id}` | PUT / DELETE | 修改（只送要改的，含 `enabled`）/ 刪除；還有公文的單位不能刪除（409 `UNIT_NOT_EMPTY`），可以停用 |

```bash
curl http://localhost:8765/admin/doc-inbox/api/state \
  -H "Authorization: Bearer ADMIN_TOKEN" | jq
```

### 電子公文交換（管理員）

發文匣的功能開關、保留期限、各單位的文號規則與送核流程。功能預設不啟用；啟用前要先啟用帳號登入（否則回 409 `AUTH_REQUIRED`）。單位與人員在收文匣的設定維護。管理員在這裡看不到公文內容。

| 端點 | 方法 | 說明 |
|---|---|---|
| `/admin/doc-outbox/api/state` | GET | 目前狀態：`enabled`、`auth_enabled`、`retention_days`、`units`（含文號規則 `rule`）、`flows`、需要改派的 `stuck`、再次確認身分 `reauth`、安全檢查 `safety`（主機時間 `clock`、稽核記錄檢查 `audit`、是否轉送 `forward`、密碼期限 `password_days`） |
| `/admin/doc-outbox/api/settings` | PUT | 改設定，只送要改的：`{"enabled": true, "retention_days": 0, "reauth": true}`（保留天數從結束那天起算，0 ＝ 不自動刪除；`reauth` 是再次確認身分） |
| `/admin/doc-outbox/api/units/{unit_id}/numbering` | PUT | 文號規則：`word`（發文字）、`with_year`、`digits`（1～10）、`yearly`（每年重新編號）、`start`、`manual`（人工填寫） |
| `/admin/doc-outbox/api/flows` | POST | 新增送核流程：`name`、`description`、`enabled`、`units`（適用單位，空＝全部）、`applicants`、`stages`（同用印流程） |
| `/admin/doc-outbox/api/flows/{flow_id}` | PUT / DELETE | 修改 / 刪除流程；已經送出的公文不受影響 |
| `/admin/doc-outbox/api/items/{case_id}/reassign` | POST | 改派目前這一關的審核者：`candidates`、`reason`（必填） |

```bash
curl http://localhost:8765/admin/doc-outbox/api/state \
  -H "Authorization: Bearer ADMIN_TOKEN" | jq
```

功能啟用而且「再次確認身分」開著時，這一節與收文匣單位名單的變更也要先確認身分（403 `REAUTH_REQUIRED`）。

### 稽核記錄的防竄改檢查（管理員）

| 端點 | 方法 | 說明 |
|---|---|---|
| `/admin/audit/check` | POST | 從頭檢查一次稽核記錄：`status`（`ok`、`problem`、`no_key`、`not_started`）、檢查筆數 `checked`、`problems`（第幾筆、哪一種異常）、異常總數 `total`、啟用防竄改之前的筆數 `legacy`。記錄很多時要幾十秒 |

### 用印申請（管理員）

功能開關，以及每顆印章 / 簽名的管制設定。功能預設不啟用；啟用前要先啟用帳號登入；還有「僅限核准案件使用」的章時不能停用（回 409 `STILL_CONTROLLED`，`detail.assets` 列出是哪幾顆）。沒有啟用時也可以先設定保管人、可申請對象、用印流程與保留期限；只有把章改成 `approval` 要等啟用之後（否則回 409 `NOT_ENABLED`）。

| 端點 | 方法 | 說明 |
|---|---|---|
| `/admin/seal-request/api/state` | GET | 目前狀態：`enabled`、`auth_enabled`、每顆印章與簽名的 `mode`、`custodians`、`requesters` |
| `/admin/seal-request/api/enabled` | PUT | 啟用 / 停用，內文 `{"enabled": true}` |
| `/admin/seal-request/api/assets/{asset_id}` | PUT | 改一顆章：`mode`（`direct` 直接使用 / `approval` 僅限核准案件使用）、`custodians`（保管人）、`requesters`（可申請對象）；人員與群組寫成 `{"type": "user", "key": "使用者編號"}` 或 `{"type": "group", "key": "群組編號"}` |
| `/admin/seal-request/api/subjects` | GET | 挑選保管人與可申請對象用的使用者、群組清單 |
| `/admin/seal-request/api/flows` | GET / POST | 列出 / 新增用印流程：`name`、`description`、`enabled`、`applicants`（申請對象，空＝不限）、`assets`（適用的章，空＝全部受管制的章）、`stages`（每關 `name`、`rule` 為 `any` / `all` / `n`、`n`、`candidates`）、`watermark`（用印時附加浮水印，不附加就給 `{}`：`enabled`、`source` 為 `text` / `asset`；文字用 `text`（最多 100 字，可用 `{編號}` / `{number}`、`{日期}` / `{date}`）、`color`、`text_size_pt`；圖用 `asset_id`（資產庫裡種類是浮水印的）；共用 `opacity`、`rotation_deg`、`size_mm`、`gap_mm`。設定不正確回 400 `BAD_WATERMARK`） |
| `/admin/seal-request/api/flows/{flow_id}` | PUT / DELETE | 修改（版本 +1，已送出的案件照舊）/ 刪除流程 |
| `/admin/seal-request/api/simulate` | POST | 模擬一件申請（只讀：不建案件、不發通知）：`flow`（流程內容，可以是還沒儲存的）、`applicant`（申請者的使用者編號）、`assets`（要用的章，省略＝流程適用的全部）。回 `result.ok`、`result.items`（每項 `level` 為 `error` / `warn` / `info` / `ok`、`code`、`detail`，例如 `SIM_STAGE_SHORT` 某一關人數不足）、`result.stages`（每關合格的審核者）、`result.common_custodians` |
| `/admin/seal-request/api/cases` | GET | 案件總覽（只有案件資料、不含文件），`stage.stuck` 表示合格的審核者不夠、需要改派 |
| `/admin/seal-request/api/cases/{case_id}/reassign` | POST | 改派目前這一關的審核者，內文 `{"candidates": […], "reason": "…"}`，原因必填 |
| `/admin/seal-request/api/cases/{case_id}/void` | POST | 作廢已完成的案件，內文 `{"reason": "…"}`，原因必填 |
| `/admin/seal-request/api/retention` | PUT | 案件保留期限，內文 `{"days": 0}`（0 ＝ 不自動刪除，最多 36500） |

```bash
curl http://localhost:8765/admin/seal-request/api/state \
  -H "Authorization: Bearer ADMIN_TOKEN" | jq
```

設成「僅限核准案件使用」的章，在用印與簽名、騎縫章、PDF 編輯器（含 `/tools/pdf-stamp/api/pdf-stamp` 等對外 API）一律回 403，資產圖檔網址也拿不到。

### 名片簿（管理員）

共用名片簿與成員、個人名片簿的保留上限、名片辨識的 AI 協助開關。管理員管理名片簿與成員，但看不到名片簿裡的人。每一項修改都寫稽核。

| 端點 | 方法 | 說明 |
|---|---|---|
| `/admin/business-cards/api/state` | GET | 目前設定：`personal_max_days`（個人名片簿保留上限）、`users_can_create`（使用者可以自己建立共用名片簿）、`ai`（AI 協助的開關、模式與全站 LLM 狀態）、`shared`（共用名片簿：名稱、人數、保留期限、`managed`、`managers`、`member_count`；有管理人的 `members` 是空的，不含裡面的人）、`personal`（個人名片簿的本數與總人數） |
| `/admin/business-cards/api/settings` | PUT | `{"personal_max_days": 0}`（個人名片簿保留上限，0 ＝不限，最多 36500）、`{"users_can_create": true}`（使用者可以自己建立共用名片簿，預設開），可以只帶其中一個 |
| `/admin/business-cards/api/ai` | PUT | AI 協助，內文 `{"enabled": true, "mode": "text"}`（`mode` 為 `text` / `vision`）；全站 LLM 沒啟用時打開也不會作用 |
| `/admin/business-cards/api/books` | POST | 新增共用名片簿，內文 `{"name": "…", "keep_days": 0}` |
| `/admin/business-cards/api/books/{book_id}` | PUT / DELETE | 改名稱與保留期限 `{"name"?, "keep_days"?}`（有管理人的 409）；刪除要帶 `{"confirm": "名片簿名稱"}`（連同裡面的人、名片圖、互動紀錄；有管理人的會通知管理人） |
| `/admin/business-cards/api/books/{book_id}/members` | PUT | 成員整份替換，內文 `{"members": [{"type", "key", "role"}]}`：`type` 為 `user` / `group` / `ou`，`role` 為 `view`（可查詢）/ `edit`（可編修）/ `manage`（管理人，交出去之後管理員就改不了）；有可用管理人的 409；格式錯回 400、原本的成員不變 |

### 設定匯出清單

```text
GET /admin/api/settings-export/categories
```

```bash
curl http://localhost:8765/admin/api/settings-export/categories \
  -H "Authorization: Bearer ADMIN_TOKEN" | jq
```

### Token 管理

```text
POST /admin/api/tokens/create    # 核發新 token
POST /admin/api/tokens/revoke    # 撤銷 token
POST /admin/api/tokens/enforce   # 開關 enforce 模式
POST /admin/api/tokens/owner     # 綁定使用者：{"token": "<Token 或畫面上的遮罩>", "user_id": 12}，null 是解除
GET  /admin/api/tokens/owner-candidates?q=王   # 挑使用者用：啟用中的帳號，最多 20 筆
```

站台啟用認證時，Token 要綁一個使用者，它的權限就是那個人的權限；**連 MCP 的 Token 一定要綁**。
新核發的 Token 預設綁給核發的管理員（回應的 `owner_user_id`），網頁版在「API Token」頁的「綁定使用者」欄改綁。
使用者不存在或已停用回 `400`、找不到 Token 回 `404`、未啟用認證時回 `400`。
核發、撤銷、開關 enforce、綁定都會寫稽核（`api_token_change`，記名稱與動作，不記 Token）。

```bash
# 核發
curl -X POST http://localhost:8765/admin/api/tokens/create \
  -H "Authorization: Bearer ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"label":"gitlab-ci"}' | jq

# 綁給使用者 12（MCP 回「This API token has no owner」時）
curl -X POST http://localhost:8765/admin/api/tokens/owner \
  -H "Authorization: Bearer ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"token":"<要綁的 Token>","user_id":12}'

# 開啟 enforce
curl -X POST http://localhost:8765/admin/api/tokens/enforce \
  -H "Authorization: Bearer ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"enforce":true}'
```

---

### 簽章網址取檔（不是給人呼叫的）

有些外部服務只收「網址」—— 檔案不是我們上傳給它，是它拿我們給的網址自己來拉。
這種情況我們給的是**短效簽章網址**，而不是 API Token：

```text
GET /api/speech/audio/{file_id}?exp=<到期的 unix 秒數>&sig=<簽章>
```

* **認證是網址本身**，不帶 `Authorization`。簽章綁住「檔案 id ＋ 到期時間」，
  所以改 `exp` 延期會讓簽章失效。
* **驗不過一律回 404** —— 格式不對、簽章錯、過期、檔案不在，四種在外面
  看起來一模一樣（回 403 等於告訴對方「這個 id 是存在的」）。
* 網址由伺服器端產生，**沒有公開的端點可以要一組簽章** ——
  這一條列在這裡是為了「這份文件不漏掉任何端點」，不是給你呼叫的。

拉檔拿到 404 時，最常見的原因是**網址過期**而不是檔案不見了。

### 管理介面自己用的 XHR 端點

下面這些是**管理頁面自己呼叫的端點**，不是穩定的對外介面：它們的參數與回傳
會跟著頁面改，**不保證相容**。列出來的目的是「這份文件不漏掉任何端點」，
需要自動化的話請優先用上面那些有明確契約的 API。

| 端點 | 方法 | 對應的管理頁 |
|---|---|---|
| `/admin/api/check-latest-version` | POST | 相依套件檢查 —— 立刻檢查有沒有新版（結果也給首頁提示用，手動檢查不寄通知） |
| `/admin/api/update-check` | GET / PUT | 每天自動檢查新版：`{"enabled": true}`（預設關閉）與最近一次檢查結果（`last_check_at`、`last_ok`、`last_error`、`latest`、`is_outdated`） |
| `/admin/api/upload-limit/probe` | POST | 系統狀態 —— 量反向代理的上傳上限 |
| `/admin/api/llm/context-variant` | POST | LLM 設定 —— 在 Ollama 上建一個上下文較大的版本（`model` 與 `num_ctx`，回新名字，例如 `gemma4:26b-ctx32k`；只對已存檔的伺服器建，原本的模型不動）|
| `/admin/api/ocr-langs/set-engine` | POST | OCR 語言包 —— 切換預設引擎 |
| `/admin/api/ocr-langs/set-quality` | POST | OCR 語言包 —— 切換辨識品質 |
| `/admin/api/ocr-langs/switch-active` | POST | OCR 語言包 —— 切換啟用的語言 |
| `/admin/jobs/api/list` | GET | 作業佇列 —— 目前的作業清單 |
| `/admin/jobs/api/history` | GET | 作業佇列 —— 歷史紀錄 |
| `/admin/jobs/api/cancel/{job_id}` | POST | 作業佇列 —— 取消一件作業 |
| `/admin/jobs/api/pause` | POST | 作業佇列 —— 暫停 / 恢復派送 |
| `/admin/jobs/api/concurrency` | POST | 作業佇列 —— 最大同時作業數 |
| `/admin/jobs/api/priority-users` | GET / POST | 作業佇列 —— 優先派送名單（**順序就是優先序**）|
| `/admin/jobs/api/user-search` | GET | 作業佇列 —— 指定優先使用者時的搜尋框 |
| `/admin/api/jtlw/settings` | POST | 語音服務（JTLW）—— 存送件位址與金鑰 |
| `/admin/api/jtlw/test` | POST | 語音服務（JTLW）—— 測連線（`/health` ＋ `/capabilities` 兩段）|
| `/admin/api/jtlw/profiles` | GET | 語音服務（JTLW）—— 取對方提供的處理設定清單（下拉用）|
| `/admin/knowledge/api/overview` | GET | 公文知識庫 —— 資料集、段數、目前的檢索方式 |
| `/admin/knowledge/api/datasets` | POST | 公文知識庫 —— 建立資料集 |
| `/admin/knowledge/api/datasets/{dataset_id}` | POST | 公文知識庫 —— 修改資料集（名稱、類別、用途、可見群組）|
| `/admin/knowledge/api/datasets/{dataset_id}/delete` | POST | 公文知識庫 —— 刪除資料集（連同版本與段落）|
| `/admin/knowledge/api/datasets/{dataset_id}/versions` | GET | 公文知識庫 —— 資料集裡的文件版本 |
| `/admin/knowledge/api/datasets/{dataset_id}/upload` | POST | 公文知識庫 —— 上傳文件（背景處理）|
| `/admin/knowledge/api/versions/{version_id}/activate` | POST | 公文知識庫 —— 啟用這一版 |
| `/admin/knowledge/api/versions/{version_id}/deactivate` | POST | 公文知識庫 —— 停用這一版 |
| `/admin/knowledge/api/versions/{version_id}/delete` | POST | 公文知識庫 —— 刪除這一版 |
| `/admin/knowledge/api/versions/{version_id}/reprocess` | POST | 公文知識庫 —— 重新切段 |
| `/admin/knowledge/api/versions/{version_id}/meta` | POST | 公文知識庫 —— 改版本資訊（版本、日期、發布機關、出處網址）|
| `/admin/knowledge/api/versions/{version_id}/preview` | GET | 公文知識庫 —— 看切出來的段落 |
| `/admin/knowledge/api/versions/{version_id}/file` | GET | 公文知識庫 —— 下載原檔 |
| `/admin/knowledge/api/search` | POST | 公文知識庫 —— 試查 |
| `/admin/knowledge/api/embedding` | GET / POST | 公文知識庫 —— 嵌入服務設定（`use_llm_server` 預設 `true`：沿用 LLM 設定裡公文撰擬用的那台；金鑰不回傳；GET 另附沿用的那台 `llm_server` 與重建進度 `rebuild`；畫面在 LLM 設定頁）|
| `/admin/knowledge/api/embedding/test` | POST | 公文知識庫 —— 測嵌入服務連線 |
| `/admin/knowledge/api/embedding/models` | POST | 公文知識庫 —— 列出伺服器上的嵌入模型（給「嵌入模型」下拉用；Ollama 只列能做嵌入的；每個模型附 `usage`：系統會自動加的前綴與載入參數，沒有的是 `null`）|
| `/admin/knowledge/api/rebuild` | POST | 公文知識庫 —— 重建向量索引（背景）|
| `/admin/knowledge/api/vectors/disable` | POST | 公文知識庫 —— 停用向量檢索（退回關鍵字檢索）|
| `/admin/knowledge/api/groups` | GET | 公文知識庫 —— 設定可見群組用的群組清單 |
| `/admin/knowledge/api/gov/status` | GET | 公文知識庫 → 政府公開資料 —— 來源、下載檔、選取與匯入的狀態（不連外）|
| `/admin/knowledge/api/gov/{gid}/search` | GET | 公文知識庫 → 政府公開資料 —— 在已下載的清單裡搜尋（`q`、`limit`、`offset`；`browse=1` 沒有關鍵字時回整份清單、`level` 依位階篩選、`keys_only=1` 回整個範圍的代碼給全選用）|
| `/admin/knowledge/api/gov/{gid}/selection` | GET / POST | 公文知識庫 → 政府公開資料 —— 選取的項目（POST `{keys, confirm}`；量大回 409 `need_confirm`）|
| `/admin/knowledge/api/gov/{gid}/selection/reset` | POST | 公文知識庫 → 政府公開資料 —— 選取回到預設建議 |
| `/admin/knowledge/api/gov/packages/{pid}` | POST | 公文知識庫 → 政府公開資料 —— 改下載網址 / 備用網址 |
| `/admin/knowledge/api/gov/packages/{pid}/reset` | POST | 公文知識庫 → 政府公開資料 —— 網址還原預設 |
| `/admin/knowledge/api/gov/packages/{pid}/upload` | POST | 公文知識庫 → 政府公開資料 —— 手動上傳下載檔，換上之後接著匯入選取的項目（背景處理）|
| `/admin/knowledge/api/gov/{gid}/download` | POST | 公文知識庫 → 政府公開資料 —— 下載清單（背景，不匯入）|
| `/admin/knowledge/api/gov/{gid}/import` | POST | 公文知識庫 → 政府公開資料 —— 匯入選取的項目（背景）|
| `/admin/knowledge/api/gov/{gid}/update` | POST | 公文知識庫 → 政府公開資料 —— **下載並匯入**（畫面上唯一的按鈕）：重新下載 ＋ 匯入選取的項目，有異動的才建新版本；全部下載失敗但有上次的清單時照那份匯入（結果 `summary.stale_list`）（背景）|

政府公開資料那幾支的 `{gid}` 是 `moj`（全國法規資料庫）/ `ndc`（國發會行政規則）/ `ey`（行政院釋例），`{pid}` 是 `moj-law`、`moj-order`、`ndc-rules-1`、`ndc-rules-2`、`ey-mailbox`、`ey-interp`。

另外 `GET /admin/knowledge/api/datasets/{dataset_id}/versions` 的回應多了選用欄位 `gov`（政府公開資料匯入的版本才有：`group`、`group_name`、`key`、`license`、`attribution`、`notice`、`abolished`）。

---

## 12. 整合範例

### GitLab CI / GitHub Actions：把 Word 文件自動轉 PDF

```yaml
# .gitlab-ci.yml
convert-docs:
  script:
    - |
      for f in docs/*.docx; do
        curl -fsSL -X POST "http://jtdt.internal:8765/api/convert-to-pdf" \
          -H "Authorization: Bearer $JTDT_TOKEN" \
          -F "file=@$f" \
          --output "build/$(basename "$f" .docx).pdf"
      done
  artifacts:
    paths: [build/]
```

### Python 客戶端：批次清掉 PDF 註解

```python
import requests
from pathlib import Path

API = "http://localhost:8765"
TOKEN = "YOUR_64_HEX_TOKEN"
H = {"Authorization": f"Bearer {TOKEN}"}

for pdf in Path("incoming/").glob("*.pdf"):
    with pdf.open("rb") as f:
        r = requests.post(
            f"{API}/tools/pdf-annotations-strip/api/pdf-annotations-strip",
            headers=H,
            files={"file": (pdf.name, f, "application/pdf")},
        )
    r.raise_for_status()
    (Path("clean/") / pdf.name).write_bytes(r.content)
    print(f"OK {pdf.name}")
```

### Shell：監看 job 完成後下載

```bash
#!/bin/bash
TOKEN="YOUR_TOKEN"
API="http://localhost:8765"

JOB=$(curl -fsSL -X POST "$API/api/llm-review" \
  -H "Authorization: Bearer $TOKEN" \
  -F "file=@filled.pdf" -F "template_id=vendor_form_v3" \
  | jq -r .job_id)

echo "Job: $JOB"

while :; do
  S=$(curl -fsSL "$API/api/jobs/$JOB" -H "Authorization: Bearer $TOKEN")
  STATE=$(echo "$S" | jq -r .status)
  PROG=$(echo "$S" | jq -r .progress)
  echo "  $STATE  $PROG"
  [ "$STATE" = "completed" ] && break
  [ "$STATE" = "failed" ] && { echo "Failed"; exit 1; }
  sleep 2
done

curl -fsSL "$API/api/jobs/$JOB/download" \
  -H "Authorization: Bearer $TOKEN" \
  --output reviewed.pdf
echo "Saved: reviewed.pdf"
```

### Node.js：逐句翻譯

```js
const r = await fetch(
  'http://localhost:8765/tools/translate-doc/api/translate-doc',
  {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'Authorization': 'Bearer YOUR_TOKEN',
    },
    body: JSON.stringify({
      text: 'Hello world. This is a test.',
      source_lang: 'auto',
      target_lang: 'zh-TW',
    }),
  }
);
const j = await r.json();
console.log(j.results);
// [{src: 'Hello world.', translated: '你好，世界。', error: ''}, ...]
```

---

## 13. CLI 管理 token

```bash
# 列出
sudo jtdt auth show

# 檔案裡只有雜湊與密文（v1.16.78 起），讀檔看不到 Token 原文；
# 要看原文請到管理頁「API Token」按「顯示」

# 撤銷（CLI 沒提供撤銷，必要時直接清掉檔案後重啟服務）：
sudo systemctl stop jt-doc-tools
sudo rm /var/lib/jt-doc-tools/data/api_tokens.json
sudo systemctl start jt-doc-tools
# 重啟後 admin UI 重新核發
```

---

## 14. 速率限制 / 大檔上限

目前**沒有內建** rate limit。建議部署時用反向代理（nginx / Caddy）加：

- `client_max_body_size 100M`（必設，否則 PDF 大檔會被拒）
- `proxy_read_timeout 900s` + `proxy_send_timeout 900s`（必設 — LLM 工具單筆推理常 5-15 分鐘，預設 60s 必定 504）
- `proxy_buffering off`（LLM streaming 友善）
- **多層 nginx 情境（自架 LLM proxy + jt-doc-tools 兩台 nginx）每一層都要設**，一層用預設整鏈就斷
- 如有公開暴露需求，建議加上 `limit_req_zone` 防濫用

詳見 [OPS.md](./OPS.md) 的「反向代理」段與「504 Gateway Timeout 排錯流程」。

---

## 14b. 使用者工作區（session 認證，非 Bearer API）

「我的工作區」是綁定登入 session 的網頁功能（cookie 認證），**不屬於對外 Bearer API**，因為每個檔案以登入者帳號隔離。需 admin 在「工作區設定」啟用；停用時下列端點一律回 404。

| 端點 | 方法 | 說明 |
|---|---|---|
| `/workspace` | GET | 「我的工作區」頁面 |
| `/workspace/api/list` | GET | 列出自己的檔案（`?accept=pdf,png` 過濾）+ 容量 + 保留時數；每個檔案多 `preview`（有沒有縮圖）與 `kind`（`pdf` / `image` / `office` / `text` / `audio` / `video`） |
| `/workspace/api/count` | GET | 檔案數（側欄徽章用） |
| `/workspace/save` | POST | 存檔：`job_id`（伺服器端複製 job 結果）或 `file`（直接上傳 bytes）。格式依內容判斷：PDF / PNG、辦公文件、純文字、錄音 / 錄影檔（.m4a / .mp3 / .wav / .aac / .ogg / .opus / .flac / .mp4 / .mov / .mkv / .webm）；錄音檔另有單檔上限（`max_audio_mb`），超過回 413 |
| `/workspace/file/{file_id}` | GET | 取檔（`?dl=1` 下載）|
| `/workspace/thumb/{file_id}` | GET | 縮圖（PDF 首頁渲染 / PNG 原圖）；純文字與錄音檔回 1×1 透明佔位圖（`Cache-Control: no-store`），請照 `preview` 判斷，不要拿它當縮圖 |
| `/workspace/delete` | POST | 刪除（`file_id`）|
| `/workspace/rename` | POST | 重新命名（`file_id`、`name`）|
| `/workspace/api/handoff-tools?file_id=` | GET | 「交給工具」選單：這個人能用（權限、介面語言、外部服務設定完整）、而且收得了這個檔案格式的工具（`id`、`name`、`group`、`url`）；打開 `url?from_ws=<file_id>&from_name=<檔名>` 就把檔案帶過去。改帶 `file_ids=<id>,<id>…`（最多 50 個）是「批次交給工具」：只列每種格式都收得了、而且一次收得了多個檔的工具，打開 `url?from_ws=<id>,<id>…`。只看自己的檔，別人的、重複的 404 |
| `/tools/meeting-transcribe/from-workspace` | POST | 把自己工作區裡的錄音檔交給轉逐字稿（JSON `{"file_id": "…"}`，不重新上傳），回的內容同 `/tools/meeting-transcribe/upload`；別人的檔案 / 不存在 → 404、不是錄音 → 400、語音服務沒設定 → 503 |

容量額度、單檔上限、錄音檔上限、保留時數、版本保留數與天數（`versions_keep` / `versions_days`）、啟用 / 停用由 admin 在 `/admin/workspace` 設定（全站統一，無個人特例）。

### 檔案分享（v1.17.70 起，Beta）

把自己工作區的一個檔案分享給使用者、群組或組織單位（OU）。檔案仍在擁有者的工作區、不複製；要啟用登入，管理員在 `/admin/workspace-share` 開啟，沒開時下列端點一律 404（`share-counts` / `shared-with-me` 回 `enabled: false`）。

| 端點 | 方法 | 說明 |
|---|---|---|
| `/workspace/api/share/{file_id}` | GET | 這個檔案目前的分享（`share`：`id`、`targets`、`expires_at`、`active`）、`can_share`、`max_days` |
| `/workspace/api/share/{file_id}` | PUT | 設定分享：JSON `{"targets": [{"type": "user", "key": "12", "download": false, "edit": true}], "expires_at": 1767225600}`；`type` 是 `user`、`group` 或 `ou`，每個對象各自一組權限（檢視一定有，`download` 另外給）；`edit`＝可以用辦公文件編輯器一起編輯（只對辦公文件、而且管理員開著多人共編才作用）；`targets` 空＝撤銷；`expires_at`（Unix 秒）要在現在之後、不超過上限天數（400 `BAD_EXPIRES`）；沒有「分享工作區檔案」權限 403 `NO_PERMISSION`；新加的對象照各自的通知設定收到通知 |
| `/workspace/api/share/{file_id}` | DELETE | 撤銷 |
| `/workspace/api/share-counts` | GET | 我哪些檔案正在分享、各分享給幾個對象（`counts`）、分享到什麼時候（`ends`，file_id → Unix 秒，同一個檔取最晚的；分享中的檔案不被保留期限清掉，結束後才從結束時間重新算），加上 `enabled`、`can_share`；`editing` 是現在有人用辦公文件編輯器開著的檔案（file_id → 開著的人） |
| `/workspace/api/share-subjects?q=` | GET | 挑分享對象：使用者、群組、組織單位；一定要帶關鍵字，每類最多 20 筆 |
| `/workspace/api/shared-with-me` | GET | 與我共用：別人分享給我、現在還能開的檔案（`share_id`、`name`、`owner`、`owner_info`＝`{name, account, source}` 分享者的帳號與認證來源、`download`、`edit`、`expires_at`；`coedit`＝現在能用辦公文件編輯器一起編輯、`editing`＝現在開著的人） |
| `/workspace/shared/{share_id}` | GET | 分享連結頁（要登入、要在分享對象裡；分享的人自己也能打開確認，v1.18.2） |
| `/workspace/shared/{share_id}/info` | GET | 檔名、分享人、權限、預覽方式（`kind`：`pages` / `image` / `text` / `none`）與頁數；`mine`＝這是自己分享的檔案（v1.18.2） |
| `/workspace/shared/{share_id}/page/{n}` | GET | 第 n 頁（從 0 起）畫成 PNG（PDF 與辦公文件；`?w=` 寬度）|
| `/workspace/shared/{share_id}/image` | GET | 圖片重新畫成 PNG |
| `/workspace/shared/{share_id}/text` | GET | 純文字內容 |
| `/workspace/shared/{share_id}/download` | GET | 下載原檔（要有下載權限，或是分享的人自己）|

### 版本歷史（v1.17.70 起）

辦公文件編輯器存回工作區時（擁有者自己或分享對象一起編輯），**新一輪編輯的第一次存檔前**先把舊內容存成一個版本（隔 30 分鐘沒存檔算新一輪；一直編輯則每 2 小時留一次）。版本放在檔案自己的目錄、算擁有者的容量，放不下時先丟最舊的、還是放不下就這一次不留（存檔照常）。每個檔案最多 `versions_keep` 個、`versions_days` 天（工作區設定，預設 10、30；保留數 0＝不留）。只有擁有者看得到，別人與分享對象一律 404。`/workspace/api/list` 的檔案多 `versions`（有幾個舊版本）。

| 端點 | 方法 | 說明 |
|---|---|---|
| `/workspace/api/versions/{file_id}` | GET | 版本清單（新的在前：`id`、`saved_at` 內容時間、`archived_at`、`by` 存檔的人、`reason`＝`edit` / `restore`、`size`），加上 `keep`、`days`、`editing`（正在編輯中） |
| `/workspace/api/versions/{file_id}/{vid}` | GET | 下載那一版（檔名加上版本時間） |
| `/workspace/api/versions/{file_id}/{vid}/restore` | POST | 還原：先把目前內容存成一個版本（`restore`），再寫回那一版；正在辦公文件編輯器裡編輯 409 `EDITING`、容量不夠 413 `QUOTA` |
| `/workspace/api/versions/{file_id}/{vid}` | DELETE | 刪掉那一版 |

稽核：`workspace_version_restore`、`workspace_version_delete`、`workspace_version_download`；容量不夠沒留版本時 `workspace_version_skipped`。

被分享者的每一個端點都重新檢查（撤銷、到期、帳號停用、群組異動當下生效），不通過一律 404、不說原因。分享中的檔案不被工作區保留期限清除；分享到期或撤銷後從那時起重新計算。稽核：`workspace_share_set`、`workspace_share_revoke`、`workspace_share_view`、`workspace_share_download`。

---

## 14c. 使用者通知與收件匣（session 認證，非 Bearer API）

跟 §14b 的工作區同性質：綁登入 session（cookie），**不屬於對外 Bearer API**，
因為內容按登入者隔離。未登入一律 401 / 302。

| 端點 | 方法 | 說明 |
|---|---|---|
| `/api/my/notify` | GET | 讀自己的通知設定（要不要在作業完成時通知、走哪些管道）|
| `/api/my/notify` | POST | 存自己的通知設定 |
| `/api/my/inbox` | GET | 站內通知列表（未讀優先）|
| `/api/my/inbox/seen` | POST | 標記已讀（`id` 或 `all=1`）|
| `/api/update-notice/dismiss` | POST | 首頁「有新版」提示條按「這一版不再提醒」：`{"version": "x.y.z"}`，記在這位管理員自己的偏好；只有管理員（單機模式＝開網頁的人）可以用 |
| `/api/my/zulip-link` | GET | Zulip 綁定狀態：已綁定的帳號（`linked`）、進行中的綁定（`pending`：代碼、到期時間、要私訊的 Bot、等待確認的 Zulip 帳號 `candidate`）|
| `/api/my/zulip-link/start` | POST | 產生一次性綁定代碼（10 分鐘有效）；把它在 Zulip 私訊給通知 Bot |
| `/api/my/zulip-link/confirm` | POST | 確認綁定 `candidate`（`{"code": "..."}`）；綁定與代碼消耗一次完成 |
| `/api/my/zulip-link/cancel` | POST | 取消進行中的綁定 |
| `/api/my/zulip-link` | DELETE | 解除綁定（之後的 Zulip 通知改用 email 私訊）|

> 這幾支**刻意不列入 Bearer API**：它們回傳的是「這個登入者的」資料，
> 拿 token 呼叫沒有意義（token 綁的是使用者，但這些端點的設計是給瀏覽器用的）。

---

## 15. 變更歷史

API 介面遵循 SemVer：minor 版本（如 1.4.x → 1.5.x）保證**後相容**；major 版本（1.x → 2.x）才會 breaking。新加 endpoint 不算 breaking。

完整變更紀錄見 [CHANGELOG.md](./CHANGELOG.md)。
