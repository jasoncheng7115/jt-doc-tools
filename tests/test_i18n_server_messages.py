"""伺服器送出去的中文訊息（錯誤、作業進度）在英日泰介面要翻得出來（v1.17.88）。

以前只有前端的 `tr()` 靠「數字換成 `{0}`」認得回來，帶檔名、例外名稱的句子認不回來，
而且大部分訊息根本沒有譯文。現在三件事都要成立：

* 每一條訊息都有英日泰譯文（從程式碼抓，不是手列清單）。
* 填了變數的句子認得回原本的鍵；伺服器端與瀏覽器端的規則一致。
* 錯誤回應照這次請求的介面語言回；沒帶語言資訊的 API 呼叫維持繁中（既有串接看到的字不變）。
"""
from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from app.core import i18n

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ["en", "ja", "th"]
HAN = re.compile(r"[㐀-鿿]")
SLOT = re.compile(r"\{\d+\}")
_RAISERS = re.compile(r"(?:Error|Exception)$|^_?err$|^_ui_text$")
_REPORTERS = re.compile(r"progress|_cb$|report|say|_step|^step$|_emit$|_tick$|_msg|set_message")
_NAMES = re.compile(r"MESSAGE$|(?:^|_)(?:warning|error|note|reason)$")
_FIELDS = ("error", "reason", "message", "detail", "msg", "warning", "note", "last_error")


def _norm(s: str) -> str:
    return SLOT.sub("{}", s).strip()


def _text(node) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):           # "第 %d/%d 頁" % (…)
        left = _text(node.left)
        return left and re.sub(r"%[-0-9.]*[sdf]", "{}", left)
    return None


def _texts(node) -> list[str]:
    """一條訊息可能的樣子。用 `+` 接起來的，其中一段是 `"…" if x else ""` 時兩種都算。"""
    if isinstance(node, ast.IfExp):
        return _texts(node.body) + _texts(node.orelse)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return [a + b for a in _texts(node.left) for b in _texts(node.right)]
    s = _text(node)
    return ["{}" if s is None else s]


def _taiwan_only() -> set[str]:
    return {p.parent.name for p in (ROOT / "app" / "tools").glob("*/*.py")
            if re.search(r"locales\s*=\s*(?:ui_locale\.)?TAIWAN_ONLY", p.read_text(encoding="utf-8"))}


def _candidates(node) -> list:
    if isinstance(node, ast.Call):
        name = getattr(node.func, "id", getattr(node.func, "attr", ""))
        if _RAISERS.search(name):
            return list(node.args) + [k.value for k in node.keywords if k.arg in ("detail", "content")]
        if _REPORTERS.search(name):
            return list(node.args) + [k.value for k in node.keywords]
        return [k.value for k in node.keywords if k.arg in _FIELDS]      # Result(ok=False, error="…")
    elif isinstance(node, ast.Assign):
        if any(isinstance(t, ast.Attribute) and (t.attr == "message" or t.attr.endswith("error")) for t in node.targets):
            return [node.value]
        if any(isinstance(t, ast.Name) and _NAMES.search(t.id) for t in node.targets):    # 固定的一句放在常數 / 變數裡
            return [node.value]
    elif isinstance(node, ast.Dict):
        return [v for k, v in zip(node.keys, node.values)
                if isinstance(k, ast.Constant) and k.value in _FIELDS]
    return []


def _messages(src: str) -> list[tuple[int, str]]:
    out = []
    for node in ast.walk(ast.parse(src)):
        todo = _candidates(node)
        for x in todo:                        # 邊走邊加：`a if c else b`、`x or '…'`、dict 的值
            if isinstance(x, ast.IfExp):
                todo += [x.body, x.orelse]
            elif isinstance(x, ast.BoolOp):
                todo += x.values
            elif isinstance(x, ast.Dict):
                todo += x.values
            else:
                out += [(x.lineno, t) for t in _texts(x) if HAN.search(t)]
    return out


def _all_messages() -> list[tuple[str, str]]:
    skip = _taiwan_only() | {"vat_db.py", "vat_updater.py"}
    out = []
    for p in sorted((ROOT / "app").rglob("*.py")):
        rel = p.relative_to(ROOT)
        if skip & set(rel.parts) or p.name.startswith("vat_"):
            continue
        out += [(f"{rel}:{ln}", t) for ln, t in _messages(p.read_text(encoding="utf-8"))]
    return out


def test_every_server_message_is_translated():
    msgs = _all_messages()
    assert len(msgs) > 900, f"只抓到 {len(msgs)} 條 —— 抓取的範圍不對"
    known = {_norm(k) for k in i18n.catalog("en")}
    bad = sorted({f"{w}  {t[:70]}" for w, t in msgs if _norm(t) not in known
                  and not (t.endswith("字{}") and _norm(t[:-2]) in known)})        # 後面接的是逐段組出來的補充說明
    assert not bad, f"{len(bad)} 條伺服器訊息沒有譯文：\n  " + "\n  ".join(bad[:30])


def test_the_message_scan_has_teeth():
    src = ("raise HTTPException(400, '檔案太大')\n"
           "raise ToolError(f'找不到 {x}')\n"
           "job.message = '完成' if ok else '失敗'\n"
           "return {'error': msg or '發生錯誤', 'label': '欄位名稱'}\n"
           "_ui_text(request, '請先登入')\n"
           "raise FetchError('全部失敗：' + '；'.join(x))\n"
           "last_error = f'完成（{n} 頁' + (f'、{m} 頁略過' if m else '') + '）'\n"
           "return Result(ok=False, error=f'逾時 {s} 秒', label='標籤')\n"
           "BROKEN_MESSAGE = '檔案打不開'\n"
           "log.info('寫進記錄檔的不算')\n")
    assert sorted(t for _, t in _messages(src)) == sorted(["檔案太大", "找不到 {}", "完成", "失敗", "發生錯誤", "請先登入", "檔案打不開", "逾時 {} 秒",
                                                          "全部失敗：{}", "完成（{} 頁、{} 頁略過）", "完成（{} 頁）"])


CAT = {
    "轉換失敗：{0}": "Conversion failed: {0}",
    "處理第 {0}/{1} 個檔案：{2}": "Processing file {0}/{1}: {2}",
    "「{0}」超過 {1} 字的上限。": '"{0}" is over the {1}-character limit.',
    "找不到「{0}」這顆章": 'Stamp "{0}" not found',
    "主旨": "Subject",
    "{0}：{1}": "{0}: {1}",
    "無法連線：{0}（{1}）": "Cannot connect: {0} ({1})",
}
CASES = {
    "轉換失敗：soffice exited 1": "Conversion failed: soffice exited 1",
    "轉換失敗：a$&b {1} $1": "Conversion failed: a$&b {1} $1",            # 值裡的特殊字元照原樣
    "轉換失敗：constructor": "Conversion failed: constructor",             # 不可以撈到物件的內建屬性
    "處理第 2/5 個檔案：報價單.pdf": "Processing file 2/5: 報價單.pdf",
    "「主旨」超過 60 字的上限。": '"Subject" is over the 60-character limit.',   # 固定的欄位名稱一起換
    "找不到「範例章」這顆章": 'Stamp "範例章" not found',
    "無法連線：host（timeout）": "Cannot connect: host (timeout)",
    "完全沒有收錄的一句：abc": "完全沒有收錄的一句：abc",                      # `{0}：{1}` 固定文字太少，不可以硬套
    "轉換失敗：" + "x" * 700: "轉換失敗：" + "x" * 700,                       # 太長的不比（不是一句訊息）
}


def test_filled_in_messages_are_recognised_on_the_server(monkeypatch):
    i18n._templates.cache_clear()
    monkeypatch.setattr(i18n, "catalog", lambda _loc: CAT)
    try:
        got = {s: i18n.translate_message(s, "en") for s in CASES}
        assert got == CASES
        assert i18n.translate_message("轉換失敗：x", "zh-Hant") == "轉換失敗：x"
        assert i18n.translate_message("轉換失敗：x", None) == "轉換失敗：x"
        assert i18n.translate_detail({"message": "轉換失敗：x", "code": "轉換失敗：x"}, "en") == \
            {"message": "Conversion failed: x", "code": "轉換失敗：x"}       # 只換給人看的欄位
        assert i18n.translate_detail([1], "en") == [1]
    finally:
        i18n._templates.cache_clear()


def _js(catalog: dict, texts: list[str]) -> list[str]:
    node = shutil.which("node")
    if not node:
        pytest.skip("沒有 node")
    script = (f"global.window = {{}}; require({json.dumps(str(ROOT / 'static/js/i18n.js'))});"
              "const [c, t] = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
              "window.__I18N__ = c; console.log(JSON.stringify(t.map((s) => window.tr(s))));")
    r = subprocess.run([node, "-e", script], input=json.dumps([catalog, texts]),
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_the_browser_side_recognises_the_same_messages():
    assert dict(zip(CASES, _js(CAT, list(CASES)))) == CASES


def test_tr_fills_in_arguments():
    node = shutil.which("node")
    if not node:
        pytest.skip("沒有 node")
    script = (f"global.window = {{}}; require({json.dumps(str(ROOT / 'static/js/i18n.js'))});"
              "window.__I18N__ = {'共 {0} 頁，{1}': '{1}, {0} pages'};"
              "console.log(JSON.stringify([window.tr('共 {0} 頁，{1}', 3, '$& {0}'),"
              " window.tr('沒有收錄 {0}', 5), window.tr('共 {0} 頁，{1}').replace('{0}', 9)]));")
    r = subprocess.run([node, "-e", script], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == ["$& {0}, 3 pages", "沒有收錄 5", "{1}, 9 pages"]


@pytest.mark.parametrize("locale", LOCALES)
def test_the_real_catalogue_translates_filled_in_messages(locale):
    """拿真的語系檔跑一遍：數字變數一律認得回來；其他變數只有固定文字太少的那幾條認不回來。"""
    cat = i18n.catalog(locale)
    by_norm = {_norm(k): k for k in cat}
    keys = sorted({by_norm[_norm(t)] for _, t in _all_messages() if _norm(t) in by_norm})
    for values, allowed in ((["7", "12", "3", "4", "5"], 0), (["a b.pdf", "x$&y", "Err: q", "u", "w"], 14)):
        texts = [SLOT.sub(lambda m: values[int(m.group(0)[1:-1])], k) for k in keys]
        want = [SLOT.sub(lambda m: values[int(m.group(0)[1:-1])], cat[k]) for k in keys]
        got = [i18n.translate_message(t, locale) for t in texts]
        miss = [t for t, g, w in zip(texts, got, want) if g == t and w != t]
        wrong = [(t, g) for t, g, w in zip(texts, got, want) if g != w and g != t]
        assert len(miss) <= allowed, miss[:20]
        assert not [x for x in wrong if HAN.search(x[1]) and locale == "en"], wrong[:5]


@pytest.mark.parametrize("lang,want", [
    ("en-US,en;q=0.9", "en"), ("ja,en;q=0.5", "ja"), ("th", "th"), (None, None), ("zh-TW", None)])
def test_error_responses_follow_the_interface_language(client, monkeypatch, lang, want):
    from app.core import ui_locale
    monkeypatch.setattr(ui_locale, "site_default", lambda: ui_locale.FOLLOW_BROWSER)
    from fastapi import HTTPException

    from app import main
    path = "/_t89/" + (lang or "none").split(",")[0]

    @main.app.get(path)
    async def boom():
        raise HTTPException(400, "轉換失敗：boom")

    try:
        headers = {"accept-language": lang} if lang else {"accept-language": ""}
        r = client.get(path, headers=headers)
        assert r.status_code == 400
        expect = i18n.translate_message("轉換失敗：boom", want) if want else "轉換失敗：boom"
        assert r.json()["detail"] == expect
        if want:
            assert expect != "轉換失敗：boom"
    finally:
        router = main.app.router                 # 只移除上面自己加的那一條
        router.routes[:] = [x for x in router.routes if getattr(x, "path", "") != path]


def test_the_404_page_follows_the_interface_language(client, monkeypatch):
    """打錯網址看到的也要是這一頁，不是一行 JSON；程式呼叫照舊拿 JSON，405 的 `Allow` 不可以掉。"""
    from app.core import ui_locale
    monkeypatch.setattr(ui_locale, "site_default", lambda: ui_locale.FOLLOW_BROWSER)
    en = client.get("/no-such-page", headers={"accept": "text/html", "accept-language": "en"})
    zh = client.get("/no-such-page", headers={"accept": "text/html", "accept-language": "zh-TW"})
    assert en.status_code == zh.status_code == 404
    assert "Page not found" in en.text and "找不到頁面" not in en.text
    assert 'lang="en"' in en.text
    assert "找不到頁面" in zh.text
    # 樣式區塊沒帶 CSP 的 nonce 就整頁沒有樣式：畫面只剩左上角幾行字，內容比對看不出來
    import re
    nonce = re.search(r"style-src [^;]*'nonce-([^']+)'", zh.headers["content-security-policy"]).group(1)
    blocks = re.findall(r"<(?:style|script)\b([^>]*)>", zh.text, re.I)
    assert blocks and all(f'nonce="{nonce}"' in b for b in blocks), blocks
    api = client.get("/no-such-page", headers={"accept": "application/json"})
    assert api.status_code == 404 and api.json() == {"detail": "Not Found"}
    wrong = client.delete("/healthz")
    assert wrong.status_code == 405 and "GET" in wrong.headers.get("allow", "")


#: 作業訊息是好幾段拼起來的（引擎名稱、統計數字、頁碼前綴），照各工具真正送出的樣子
COMPOSED = [
    "完成（1 / 1 頁加了框線）",
    "產生文件 1/3 頁（pdf2docx）",
    "解析第 3/9 頁…（jtdt-reform (Beta)）",
    "產生文件 2/3 頁（pdf2docx + jtdt-refine 後處理）",
    "第 1/2 段（第 1-10 頁）— 重組版面（共 10 頁）…（jtdt-layout 版面重現）",
    "完成：34 KB、Word 格式轉換沒有成功，改交 ODT 檔（Word 也能開啟）、對齊率 98%、合併段落 3、清空段 4",
    "完成（3 頁，處理 2 頁、殘留歪斜最大 1.25°；1 頁本來就是正的且有文字層，原樣保留（文字不會變成圖片）；"
    "2 頁套用了你自己調的轉向 / 四個角）",
    "頁 2 / 5 · 檢查頁面…",
    "頁 2 / 5 · LLM 完整辨識中 gemma4:26b（影像 120KB，800×1100）…",
    "LLM 視覺校對中 gemma4:26b，300 → 120 KB + 45 字…",
    "完成 — 處理 0/1 頁，插入 0 字",
    "完成 — 處理 3/3 頁，插入 120 字，選用 遠端 GPU EasyOCR 失敗 → 退回 本機 Tesseract (CPU), 用時 1.2s，"
    "LLM 對位辨識 (gemma4:26b, 用時 9.1s)",
    "完成 — 處理 3/3 頁，插入 9 字，OCR 引擎: 本機 EasyOCR (CPU)×2 / 本機 Tesseract (CPU)×1 (8.1s)",
    "完成（12 個書籤、2 頁目錄）",
    "完成（調整 3 頁、1 頁原本就對）",
    "撰寫草稿：AI 正在回覆，已收到 120 字（2/3）",
]


@pytest.mark.parametrize("locale", ("en", "th"))
def test_composed_job_messages_are_fully_translated(locale):
    left = [(s, g) for s, g in zip(COMPOSED, _js(i18n.catalog(locale), COMPOSED)) if HAN.search(g) or "，" in g]
    assert not left, left


def test_composing_is_all_or_nothing():
    """拆開各自查，有一段查不到就整句保留中文，不可以變成一半一半。"""
    cat = {"完成": "Done", "處理 {0} 頁": "{0} processed"}
    got = _js(cat, ["完成（處理 3 頁）", "完成（別的說明）", "完成，處理 2 頁", "客戶名單，處理 2 頁", "報告（第 3 份）.pdf"])
    assert got == ["Done (3 processed)", "完成（別的說明）", "Done, 2 processed", "客戶名單，處理 2 頁", "報告（第 3 份）.pdf"]


_FROM_SERVER = re.compile(r"\b(?:j|jj|job|status|st|data|d|res|r|s|c|f)\.(?:message|error)\b")
_SHOWN = re.compile(r"(?:textContent|innerHTML|innerText)\s*=|alert\(|[tT]oast\(|\bsay\(|setStatus\(|new Error\(|\.push\("
                    r"|append\(|\bel\('|Card\(|return ")
_JUST_TESTED = re.compile(r"\s*(?:\)?\s*\?|&&|===|!==|\|\| !|\)\s*(?:return|throw|[{a-zA-Z$]))")


def _shown_without_tr(src: str) -> list[tuple[int, str]]:
    if re.search(r"async function api\([^)]*\)[\s\S]{0,700}message: tr\(", src):        # 取回來的時候就翻好了
        src = re.sub(r"\b(?:res|s)\.message\b", "", src)
    out = []
    for no, line in enumerate(src.splitlines(), 1):
        if line.strip().startswith(("//", "*", "{#")) or not _SHOWN.search(line):
            continue
        for m in _FROM_SERVER.finditer(line):
            depth, wrapped = 0, False
            for k in range(m.start() - 1, -1, -1):                  # 往前找還沒關上的 `tr(`
                if line[k] == ")":
                    depth += 1
                elif line[k] == "(":
                    if depth:
                        depth -= 1
                    elif re.search(r"\btr$", line[:k]):
                        wrapped = True
                        break
            if not wrapped and not _JUST_TESTED.match(line, m.end()):
                out.append((no, line.strip()[:110]))
    return out


def test_server_messages_are_translated_where_they_are_shown():
    """作業的 `message` / `error` 是背景執行緒送來的中文，**每個顯示的地方都要自己包 `tr()`**。"""
    skip = _taiwan_only()
    #: 不是顯示：交給 `showError()`（它自己翻）、判斷這一段翻過沒有
    known = {("mfp_fetch.html", "{ ok: false }, j"), ("translate_doc.html", "r.translated !== undefined")}
    bad = []
    for p in sorted(ROOT.glob("app/**/*.html")) + sorted((ROOT / "static/js").glob("*.js")):
        if skip & set(p.parts):
            continue
        bad += [f"{p.relative_to(ROOT)}:{n} {t}" for n, t in _shown_without_tr(p.read_text(encoding="utf-8"))
                if not any(p.name == f and w in t for f, w in known)]
    assert not bad, "\n".join(bad)


def test_the_display_scan_has_teeth():
    src = ("el.textContent = (job && job.message) || tr('完成');\nel.textContent = tr((job && job.message) || '完成');\n"
           "throw new Error(j.error || tr('失敗'));\nif (j.error) return;\nif (r.error) alert(tr(r.error));\n")
    assert [n for n, _ in _shown_without_tr(src)] == [1, 3]
