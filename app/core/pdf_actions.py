"""PDF 裡會自己執行的東西：JavaScript、開檔動作、夾帶的檔案。找與清都看**物件結構**，不是搜尋文字。

只 import `fitz` 與標準庫：隱藏內容掃描的子行程會照檔案路徑載入這一支。

* 動作可以放在很多地方：目錄的 `/OpenAction`、`/AA`、`/Names` 底下的 JavaScript 樹、頁面與欄位的 `/AA`、
  註解與連結的 `/A`、接在別的動作後面的 `/Next`，而且每一段都可以另外放成一個物件再引用。
  所以逐一走過檔案裡**每一個物件**，不從目錄一路找下去。
* 一個物件本身就是要清掉的動作時，把它換成 `null`：所有引用它的地方同時失效，不必找出是誰引用的。
"""
from __future__ import annotations

import re
from typing import Any, Iterator

_TOK = re.compile(r"<<|>>|\[|\]|\((?:[^()\\]|\\.)*\)|<[0-9A-Fa-f\s]*>|/[^\s/<>\[\]()]*|\d+ \d+ R\b|[^\s/<>\[\]()]+", re.S)
_REF = re.compile(r"(\d+) \d+ R$")


class _Bad(ValueError):
    pass


def parse(text: str) -> Any:
    """MuPDF 印出來的物件 → dict（鍵不含斜線）、list，其餘是原本的文字。看不懂丟 `ValueError`。"""
    toks = _TOK.findall(text)
    pos = 0

    def value(depth: int) -> Any:
        nonlocal pos
        if depth > 60 or pos >= len(toks):
            raise _Bad("object")
        t = toks[pos]
        pos += 1
        if t == "<<":
            out: dict = {}
            while pos < len(toks) and toks[pos] != ">>":
                k = toks[pos]
                pos += 1
                if not k.startswith("/"):
                    raise _Bad("key")
                out[k[1:]] = value(depth + 1)
            pos += 1
            return out
        if t == "[":
            arr = []
            while pos < len(toks) and toks[pos] != "]":
                arr.append(value(depth + 1))
            pos += 1
            return arr
        if t in (">>", "]"):
            raise _Bad("bracket")
        return t
    return value(0)


def dump(v: Any) -> str:
    if isinstance(v, dict):
        return "<<" + " ".join(f"/{k} {dump(x)}" for k, x in v.items()) + ">>"
    if isinstance(v, list):
        return "[" + " ".join(dump(x) for x in v) + "]"
    return v


def _objects(doc, *words: str) -> Iterator[tuple[int, Any]]:
    """含有任一個字的物件（先用文字篩，只有可能的才解析）。看不懂的給 `None`。"""
    for x in range(1, doc.xref_length()):
        try:
            text = doc.xref_object(x, compressed=True, ascii=True)
        except (RuntimeError, ValueError):
            continue
        if any(w in text for w in words):
            try:
                yield x, parse(text)
            except ValueError:
                yield x, None


def _is_js(v: Any) -> bool:
    return isinstance(v, dict) and (v.get("S") == "/JavaScript" or (v.get("S") != "/Rendition" and "JS" in v and "S" in v))


def _prune(v: Any) -> tuple[Any, int]:
    """拿掉裡面的 JavaScript：回 (剩下的, 拿掉幾個)。整個都要拿掉時剩下的是 None。"""
    if _is_js(v):
        return None, 1
    n = 0
    if isinstance(v, dict):
        out = {}
        for k, x in v.items():
            if k == "JavaScript":
                n += _prune(x)[1]                   # 文件層級的 JavaScript 樹：整棵不要
                continue
            if k == "JS":                           # 多媒體動作附帶的指令碼
                n += 1
                continue
            left, m = _prune(x)
            n += m
            if left is None or (m and left in ({}, [])):
                continue
            out[k] = left
        return out, n
    if isinstance(v, list):
        kept = []
        for x in v:
            left, m = _prune(x)
            n += m
            if left is not None:
                kept.append(left)
        return kept, n
    return v, 0


def _ref(v: Any) -> int:
    m = _REF.match(v) if isinstance(v, str) else None
    return int(m.group(1)) if m else 0


def _get(doc, v: Any) -> Any:
    """是引用就取出那個物件。"""
    n = _ref(v)
    if not n:
        return v
    try:
        return parse(doc.xref_object(n, compressed=True, ascii=True))
    except (RuntimeError, ValueError):
        return None


def _pages_of(doc) -> dict[int, int]:
    """頁面、註解、欄位與它們的動作用到的物件 → 第幾頁（從 1 起算）。"""
    out: dict[int, int] = {}

    def note(v: Any, page: int) -> Any:
        n = _ref(v)
        if n in out:
            return None                                 # 走過了（動作可以繞成一圈）
        if n:
            out[n] = page
        return _get(doc, v)

    def actions(v: Any, page: int, depth: int = 0) -> None:
        v = note(v, page)
        for x in v if isinstance(v, list) else [v]:
            if x is not v:
                actions(x, page, depth + 1)
            elif isinstance(x, dict) and "Next" in x and depth < 50:
                actions(x["Next"], page, depth + 1)

    def holder(v: Any, page: int) -> None:
        """頁面、註解或欄位：`/A` 是一個動作，`/AA` 是好幾個。"""
        if not isinstance(v, dict):
            return
        if "A" in v:
            actions(v["A"], page)
        many = note(v["AA"], page) if "AA" in v else None
        for x in many.values() if isinstance(many, dict) else []:
            actions(x, page)
    for i in range(doc.page_count):
        try:
            x = doc.page_xref(i)
            page = _get(doc, f"{x} 0 R")
        except (RuntimeError, ValueError):
            continue
        out[x] = i + 1
        holder(page, i + 1)
        annots = _get(doc, page.get("Annots")) if isinstance(page, dict) else None
        for a in annots if isinstance(annots, list) else []:
            a = note(a, i + 1)
            holder(a, i + 1)
            if isinstance(a, dict) and _ref(a.get("Parent")) not in out:        # 欄位的動作可以寫在上一層
                holder(note(a.get("Parent"), i + 1), i + 1)
    return out


def _catalog(doc) -> tuple[int, dict]:
    x = doc.pdf_catalog()
    cat = _get(doc, f"{x} 0 R") if x else None
    return x, cat if isinstance(cat, dict) else {}


def _xfa(doc) -> tuple[list[int], bool]:
    """(XFA 表單裡有指令碼的資料流, 有沒有一般欄位可以取代它)。"""
    form = _get(doc, _catalog(doc)[1].get("AcroForm"))
    if not isinstance(form, dict) or "XFA" not in form:
        return [], False
    x = form["XFA"]
    got = _get(doc, x)
    refs = [_ref(r) for r in got] if isinstance(got, list) else [_ref(x)]
    bad = []
    for n in filter(None, refs):
        try:
            if b"<script" in (doc.xref_stream(n) or b""):
                bad.append(n)
        except (RuntimeError, ValueError):
            bad.append(n)
    return bad, bool(_get(doc, form.get("Fields")))


def find_js(doc) -> list[dict]:
    """檔案裡的 JavaScript 與開檔動作，一項一個 `{"kind", "page"}`（`page` 0＝不屬於哪一頁）。

    `kind`：`names`（文件層級）、`open-action`、`page-js`（頁面、欄位、註解）、`xfa`、`other`。"""
    out: list[dict] = []
    cat_x, cat = _catalog(doc)
    tree = _tree(doc, cat)
    opened = open_action_runs(doc)
    opener = _ref(cat.get("OpenAction"))
    found = []
    for x, v in _objects(doc, "/JS", "/JavaScript"):
        if opened and x == opener:
            continue                                    # 開檔動作另外算一項
        if opened and x == cat_x and isinstance(v, dict):
            v.pop("OpenAction", None)
        found += [x] * (1 if v is None else _prune(v)[1])
    pages = _pages_of(doc) if found else {}
    for x in found:
        out.append({"kind": "page-js" if x in pages else "names" if x in tree or x == cat_x else "other",
                    "page": pages.get(x, 0)})
    if opened:
        out.append({"kind": "open-action", "page": 0})
    out += [{"kind": "xfa", "page": 0} for _ in _xfa(doc)[0]]
    return out


def _tree(doc, cat: dict, key: str = "JavaScript") -> set[int]:
    """目錄 `/Names` 裡某一棵樹用到的物件。"""
    seen: set[int] = {_ref(cat.get("Names"))} - {0}
    names = _get(doc, cat.get("Names"))
    todo = [names.get(key)] if isinstance(names, dict) else []
    while todo and len(seen) < 100000:
        v = todo.pop()
        n = _ref(v)
        if n:
            if n in seen:
                continue
            seen.add(n)
            v = _get(doc, v)
        if isinstance(v, dict) and not _is_js(v):
            todo += [v.get("Kids"), v.get("Names")]
        elif isinstance(v, list):
            todo += v
    return seen


def _write(doc, x: int, old: Any, new: Any) -> None:
    if not doc.xref_is_stream(x):
        doc.update_object(x, dump(new))
        return
    for k in old:                                   # 帶資料流的逐鍵改，不然資料流會不見
        if k not in new:
            doc.xref_set_key(x, k, "null")
        elif new[k] != old[k]:
            doc.xref_set_key(x, k, dump(new[k]))


def remove_js(doc) -> None:
    """清掉 JavaScript 與會執行的開檔動作。有沒有清乾淨要**存檔、重新開檔之後**再用 `find_js()` 看。"""
    runs = open_action_runs(doc)
    for x, v in list(_objects(doc, "/JS", "/JavaScript")):
        if v is None:
            continue                                # 看不懂的不亂改，留給事後檢查列出來
        left, n = _prune(v)
        if left is None:
            doc.update_object(x, "null")
        elif left != v:
            _write(doc, x, v, left)
    cat = doc.pdf_catalog()
    if runs:
        doc.xref_set_key(cat, "OpenAction", "null")
    if doc.xref_get_key(cat, "AA")[0] != "null":
        doc.xref_set_key(cat, "AA", "null")
    bad, fields = _xfa(doc)
    if bad and fields:                              # 同時有一般欄位：拿掉 XFA 那一份，畫面與填的內容都還在
        form = _catalog(doc)[1].get("AcroForm")
        n = _ref(form)
        doc.xref_set_key(n or cat, "XFA" if n else "AcroForm/XFA", "null")


# ------------------------------------------------------------------ 夾帶的檔案

def find_files(doc) -> list[dict]:
    """夾帶的檔案，不只文件層級的清單：註解裡的附件、頁面與物件的關聯檔案也是。
    `listed`：在文件層級的清單裡（附件面板看得到的）。"""
    out = []
    cat_x, cat = _catalog(doc)
    listed = _tree(doc, cat, "EmbeddedFiles") | {cat_x}

    def walk(v: Any, x: int) -> None:
        if isinstance(v, dict):
            if "EF" in v:
                out.append({"name": _text(v.get("UF") or v.get("F") or ""), "listed": x in listed})
            for y in v.values():
                walk(y, x)
        elif isinstance(v, list):
            for y in v:
                walk(y, x)
    for x, v in _objects(doc, "/EF"):
        walk(v, x) if v is not None else out.append({"name": "?", "listed": x in listed})
    return out


def remove_files(doc) -> None:
    def strip(v: Any) -> Any:
        if isinstance(v, dict):
            return {k: strip(x) for k, x in v.items() if k != "EF"}
        return [strip(x) for x in v] if isinstance(v, list) else v
    for name in list(doc.embfile_names()):
        try:
            doc.embfile_del(name)
        except (RuntimeError, ValueError):
            pass
    for x, v in list(_objects(doc, "/EF")):
        if v is not None:
            _write(doc, x, v, strip(v))


def _text(s: str) -> str:
    """PDF 字串（`(…)` 或 `<16 進位>`）→ 看得懂的文字。"""
    if s.startswith("<"):
        raw = bytes.fromhex(re.sub(r"[^0-9A-Fa-f]", "", s).ljust(2, "0")[: len(s) // 2 * 2])
    else:
        esc = {"n": "\n", "r": "\r", "t": "\t", "b": "", "f": ""}
        s = re.sub(r"\\([0-7]{1,3}|.)", lambda m: chr(int(m[1], 8) & 255) if m[1][0] in "01234567" else esc.get(m[1], m[1]),
                   s[1:-1], flags=re.S)
        raw = s.encode("latin-1", "replace")
    for bom, enc in ((b"\xfe\xff", "utf-16-be"), (b"\xff\xfe", "utf-16-le"), (b"\xef\xbb\xbf", "utf-8")):
        if raw.startswith(bom):
            return raw[len(bom):].decode(enc, "replace")
    return raw.decode("latin-1")


# ------------------------------------------------------------------ 開檔動作

def open_action_runs(doc) -> bool:
    """同 `_runs`；檔案有損壞、讀不出那個物件時當成會執行。"""
    try:
        return _runs(doc)
    except (RuntimeError, ValueError, IndexError, TypeError):
        return True


def _runs(doc) -> bool:
    """有 `/OpenAction` 而且會執行動作才回 True。

    指定開檔時顯示哪一頁、用什麼比例（直接寫位置，或只有 `/GoTo`）是一般的顯示設定，
    不是 JavaScript，也不用清除。看不懂的一律當成會執行。"""
    cat = doc.pdf_catalog()
    if not cat:
        return False
    kind, value = doc.xref_get_key(cat, "OpenAction")
    if kind in ("null", "array"):
        return False
    if kind == "xref":
        n = int(value.split()[0])
        if doc.xref_object(n, compressed=True).lstrip().startswith("["):
            return False
        get = lambda k: doc.xref_get_key(n, k)                       # noqa: E731
    else:
        get = lambda k: doc.xref_get_key(cat, "OpenAction/" + k)     # noqa: E731
    return get("S")[1] != "/GoTo" or get("Next")[0] != "null"
