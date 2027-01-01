"""隱藏內容掃描的核心 —— **只 import `fitz`**。

## 為什麼要單獨一支

這段會在**獨立子行程**裡跑（`core.pdf_isolate`，外部稽核 F04）。
子行程的啟動成本落在每一次請求上，所以它 import 什麼很要緊 —— 實測：

| import | 時間 |
|---|---:|
| 空的 python | 90 ms |
| `fitz` | 303 ms |
| **這支工具的 `router`（FastAPI ＋ 設定鏈）** | **1375 ms** |

原本子行程 import 的是 `router`，於是每次隔離呼叫多付 **1.6 秒** ——
使用者盯著看的畫面上那是很久。把掃描本體抽出來之後只剩約 0.4 秒。

**規劃時量的是「spawn ＋ import PyMuPDF ＋ 開檔 = 385 ms」，
沒有把「我們自己的 import 鏈」算進去** —— 實際做才看得到差在哪裡。
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import fitz


def _load(name: str):
    """照檔案路徑載入 `app/core/<name>.py`（跟這支一樣只 import `fitz`），不經過 `app` 套件。"""
    path = Path(__file__).resolve().parents[2] / "core" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_scan_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pdf_hidden_images = _load("pdf_hidden_images")
pdf_clipped_images = _load("pdf_clipped_images")
pdf_cropped_content = _load("pdf_cropped_content")
pdf_actions = _load("pdf_actions")

#: 多媒體註解（3D、影片、聲音、Flash）
MEDIA = {"3D", "RichMedia", "Movie", "Screen", "Sound"}

_JS_DETAIL = {
    "names": "文件開啟時執行的 JavaScript",
    "open-action": "/OpenAction（開檔即執行動作）",
    "page-js": "第 {0} 頁的頁面、欄位或註解帶有 JavaScript",
    "xfa": "XFA 表單裡的指令碼",
    "other": "檔案裡有 JavaScript",
}


def _name(s: str) -> str:
    """PyMuPDF 把 UTF-8 的檔名當成 Latin-1 讀：還原得回來就還原。"""
    try:
        return s.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return s


def media_annots(page) -> list:
    return [a for a in page.annots() or [] if a.type[1] in MEDIA]


def _on_white(page, spans: list) -> list:
    """白色文字底下是不是白的（看不見）；畫不出來、判斷不了回 None。藍底、黑底上的白字看得見，不是隱藏文字。

    看畫出來的結果，只看字身那一截（不含上下留白，底框可能只有字那麼高）：深色畫素有三成以上，
    而且裡面有更亮的字，才算看得見。整塊都是深的，表示文字被別的東西蓋住，一樣看不見。"""
    try:
        area = max(1.0, page.rect.width * page.rect.height)
        zoom = min(3.0, (6_000_000 / area) ** 0.5)
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), colorspace=fitz.csGRAY, alpha=False)
    except Exception:  # noqa: BLE001
        return [None] * len(spans)
    out, data, stride = [], memoryview(pix.samples), pix.stride
    for sp, flat in spans:
        box = fitz.Rect(*sp["bbox"])
        if flat:                                        # 橫排：基線往上一個大寫字母高
            base, size = sp["origin"][1], float(sp["size"])
            box = fitz.Rect(box.x0, max(box.y0, base - size * 0.72), box.x1, min(box.y1, base))
        r = (box * page.rotation_matrix * fitz.Matrix(zoom, zoom)).irect & fitz.IRect(0, 0, pix.width, pix.height)
        if r.is_empty:
            out.append(True)
            continue
        got = [v for y in range(r.y0, r.y1, max(1, r.height // 60)) for v in data[y * stride + r.x0:y * stride + r.x1]]
        dark = sorted(v for v in got if v < 225)
        out.append(len(dark) < 0.3 * len(got) or max(got) < dark[len(dark) // 2] + 30)
    return out


def hidden_spans(page, *, sure: bool = False) -> list[tuple[str, str, tuple]]:
    """看不見的文字：`(原因, 文字, 位置)`。掃描、清除、清除後的檢查用同一套判斷。
    `sure`：只要確定看不見的（清除用）；判斷不了的白字照樣列出來，但不動手刪。"""
    out, white = [], []
    rect = page.rect
    for block in page.get_text("dict").get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            for sp in line.get("spans", []):
                text = (sp.get("text") or "").strip()
                if not text:
                    continue
                box = sp.get("bbox", (0, 0, 0, 0))
                if int(sp.get("color", 0) or 0) == 0xFFFFFF:
                    white.append((("white", text, box), (sp, tuple(line.get("dir", (1, 0))) == (1.0, 0.0))))
                    continue
                # 文字座標是頁面旋轉之前的，要先轉成看到的方向才能跟頁面大小比
                x0, y0, x1, y1 = fitz.Rect(*box) * page.rotation_matrix
                if x1 < 0 or y1 < 0 or x0 > rect.width or y0 > rect.height:
                    out.append(("outside-page", text, box))       # 整段在頁面外
                elif float(sp.get("size", 0) or 0) < 0.5:
                    out.append(("zero-size", text, box))
    if white:
        found = zip((w for w, _ in white), _on_white(page, [s for _, s in white]))
        out += [w for w, hidden in found if hidden or (hidden is None and not sure)]
    return out


def _scan(doc: "fitz.Document", data: bytes = b"") -> dict:
    """Walk the document and collect every class of hidden / risky
    content we support removing. Returns {category: [findings]}."""
    js_events: list[dict] = []
    embeds: list[dict] = []
    uri_links: list[dict] = []
    launch_actions: list[dict] = []
    hidden_text: list[dict] = []
    annot_details: list[dict] = []
    threed_multi: list[dict] = []

    # 1) JavaScript 與開檔動作：整份檔案逐一物件找，不只目錄
    for e in pdf_actions.find_js(doc):
        row = {"scope": "page" if e["page"] else "document", "kind": e["kind"],
               "detail": _JS_DETAIL[e["kind"]].replace("{0}", str(e["page"]))}
        if e["page"]:
            row["page"] = e["page"]
        js_events.append(row)

    # 2) 夾帶的檔案：文件層級的清單有大小與說明，其他地方（附件註解、關聯檔案）只有名稱
    try:
        for name in doc.embfile_names():
            try:
                meta = doc.embfile_info(name) or {}
                embeds.append({
                    "name": _name(meta.get("ufilename") or meta.get("filename") or name),
                    "size": meta.get("size"),
                    "subtype": meta.get("subject") or meta.get("description") or "",
                })
            except Exception:
                embeds.append({"name": _name(name)})
    except Exception:
        pass
    embeds += [{"name": e["name"]} for e in pdf_actions.find_files(doc) if not e["listed"]]

    for pno in range(doc.page_count):
        page = doc[pno]
        # 3) Link actions — URI or Launch
        try:
            for link in page.get_links() or []:
                kind = link.get("kind")
                # PyMuPDF: link["kind"] — 1=GOTO, 2=GOTOR, 3=LAUNCH, 4=URI, ...
                if kind == fitz.LINK_LAUNCH:
                    launch_actions.append({"page": pno + 1,
                                           "target": link.get("file", "")})
                elif kind == fitz.LINK_URI:
                    uri_links.append({"page": pno + 1,
                                      "uri": link.get("uri", "")})
        except Exception:
            pass

        # 4) Annotations with triggers
        try:
            for annot in (page.annots() or []):
                t = annot.type
                info = annot.info or {}
                annot_details.append({
                    "page": pno + 1,
                    "type": t[1] if isinstance(t, (list, tuple)) else str(t),
                    "author": info.get("title", ""),
                    "content": (info.get("content") or "")[:80],
                })
        except Exception:
            pass

        # 5) 看不見的文字
        try:
            hidden_text += [{"page": pno + 1, "reason": why, "text": text[:60]} for why, text, _box in hidden_spans(page)]
        except Exception:
            pass

        # 6) 3D / 多媒體
        try:
            if media_annots(page):
                threed_multi.append({"page": pno + 1})
        except Exception:
            pass

    return {
        "js_events": js_events,
        "embeds": embeds,
        "uri_links": uri_links,
        "launch_actions": launch_actions,
        "hidden_text": hidden_text,
        "annot_details": annot_details,
        "threed_multi": threed_multi,
        # 沒有顯示的圖片（附縮圖）
        "hidden_images": pdf_hidden_images.scan(doc, data),
        # 只露出一部分的圖片（附縮圖，沒露出來的部分標紅）
        "clipped_images": pdf_clipped_images.scan(doc),
        # 裁切框外的內容（逐頁，附整張紙的縮圖）
        "cropped_content": pdf_cropped_content.scan(doc),
    }


def scan_path(src: str) -> dict:
    """開檔 ＋ 掃描 —— **隔離子行程的進入點**。

    只收路徑、只回可以 JSON 序列化的東西，因為它要跨行程傳。
    """
    with open(src, "rb") as fh:
        data = fh.read()
    with fitz.open(str(src)) as doc:
        return _scan(doc, data)
