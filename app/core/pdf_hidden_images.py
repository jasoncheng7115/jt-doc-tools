"""找出 PDF 裡「頁面上看不到」的圖片，並可清除。**只 import `fitz` 與標準函式庫**（隔離子行程會載入）。

做法是照頁面內容實際畫出的物件走一遍（含表單物件、註解外觀），算出每張圖畫在哪裡，
再跟檔案裡所有的圖片物件比對。分成六種：

| reason | 意思 |
|---|---|
| `unused` | 列在頁面資源裡，但沒有任何頁面畫出來 |
| `orphan` | 在檔案裡，但沒有任何頁面用到 |
| `thumbnail` | 頁面內嵌的縮圖 |
| `outside-page` | 畫在頁面範圍外 |
| `tiny` | 縮到看不見 |
| `old-version` | 只存在檔案內殘留的舊版本 |

不判斷「被別的東西蓋住」與「放在關閉的圖層」。
"""
from __future__ import annotations

import base64
import hashlib
import re

import fitz

#: 顯示出來的長邊小於這個（pt）就當作看不見
TINY_PT = 2.0
#: 像素數不到這個的小點（版面用的間隔圖）不列入 `tiny`
TINY_MIN_PIXELS = 256
MAX_FORM_DEPTH = 12
MAX_FORM_RUNS = 20000
MAX_OLD_VERSIONS = 20
THUMB_PX = 160
MAX_THUMBS = 40

_REF = re.compile(r"(\d+) 0 R")
_ENTRY = re.compile(r"/([^\s/<>\[\]()]+)\s+(\d+) 0 R")
_TOKEN = re.compile(
    rb"%[^\r\n]*"
    rb"|\((?:[^()\\]|\\.|\((?:[^()\\]|\\.|\((?:[^()\\]|\\.)*\))*\))*\)"
    rb"|<<|>>|<[0-9A-Fa-f\s]*>"
    rb"|/[^\s/<>\[\](){}%]*"
    rb"|[\[\]{}]"
    rb"|[^\s/<>\[\](){}%]+", re.S)
#: 組成路徑的指令要幾個數字；結束路徑的指令（裁切在這時生效）
_PATH_ARGS = {b"m": 2, b"l": 2, b"c": 6, b"v": 4, b"y": 4, b"re": 4, b"h": 0}
_PATH_END = {b"n", b"f", b"F", b"f*", b"S", b"s", b"B", b"B*", b"b", b"b*"}
MAX_CLIP_OPS = 5000
_INLINE_END = re.compile(rb"\sEI(?=[\s/]|$)")
_IDENT = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _mul(m, n):
    """先套 m 再套 n。"""
    return (m[0] * n[0] + m[1] * n[2], m[0] * n[1] + m[1] * n[3],
            m[2] * n[0] + m[3] * n[2], m[2] * n[1] + m[3] * n[3],
            m[4] * n[0] + m[5] * n[2] + n[4], m[4] * n[1] + m[5] * n[3] + n[5])


def _unit_box(m):
    xs = (m[4], m[4] + m[0], m[4] + m[2], m[4] + m[0] + m[2])
    ys = (m[5], m[5] + m[1], m[5] + m[3], m[5] + m[1] + m[3])
    return min(xs), min(ys), max(xs), max(ys)


def _rect_path(x0, y0, x1, y1):
    return (("re", x0, y0, x1 - x0, y1 - y0),)


def _name(raw: str) -> str:
    return re.sub(r"#([0-9A-Fa-f]{2})", lambda m: chr(int(m.group(1), 16)), raw)


def _ops(data: bytes):
    """內容串流 → 只留會影響位置的指令：('q',)、('Q',)、('cm', 矩陣)、('Do', 名稱)、
    ('W', 路徑, 是不是奇偶規則)。路徑是 [(指令, 數字…)]；太長的裁切路徑不記（當作沒有裁切）。"""
    out, nums, last, pos = [], [], None, 0
    path, clip = [], None
    while True:
        m = _TOKEN.search(data, pos)
        if not m:
            return out
        t = m.group(0)
        pos = m.end()
        c = t[:1]
        if c in b"0123456789+-.":
            try:
                nums.append(float(t))
            except ValueError:
                nums = []
            continue
        if c == b"/":
            last = _name(t[1:].decode("latin-1"))
            continue
        if t in (b"q", b"Q"):
            out.append((t.decode(),))
        elif t == b"cm" and len(nums) >= 6:
            out.append(("cm", tuple(nums[-6:])))
        elif t == b"Do" and last is not None:
            out.append(("Do", last))
        elif t in _PATH_ARGS:
            n = _PATH_ARGS[t]
            if len(path) <= MAX_CLIP_OPS and len(nums) >= n:
                path.append((t.decode(), *nums[len(nums) - n:]))
        elif t in (b"W", b"W*"):
            clip = t == b"W*"
        elif t in _PATH_END:
            if clip is not None and len(path) <= MAX_CLIP_OPS:
                out.append(("W", tuple(path), clip))
            path, clip = [], None
        elif t == b"ID":                      # 內嵌影像的資料：跳到 EI
            e = _INLINE_END.search(data, pos)
            pos = e.end() if e else len(data)
        nums = []


class _Walker:
    def __init__(self, doc):
        self.doc = doc
        self.images = {x for x in range(1, doc.xref_length()) if self._is_image(x)}
        self.placed: dict[int, list] = {}      # xref -> [(頁, 框或 None)]；None ＝ 一律當作看得到
        self.shown: dict[int, list] = {}       # xref -> [(頁, 矩陣, 裁切)]；裁切是 ((路徑, 奇偶, 矩陣), …)
        self.listed: dict[int, set] = {}       # xref -> 列在哪些頁的資源裡
        self._ops_cache: dict[int, list] = {}
        self._res_cache: dict[int, dict] = {}
        self._reach_cache: dict[int, set] = {}

    def _is_image(self, x) -> bool:
        try:
            return self.doc.xref_is_image(x)
        except Exception:
            return False

    def _key(self, x, key):
        try:
            return self.doc.xref_get_key(x, key)
        except Exception:
            return ("null", "null")

    def _sub(self, holder, key) -> str:
        """`holder` 底下的 `key` → 物件文字（間接參照就取它指到的物件）。"""
        t, v = self._key(holder, key)
        if t == "xref":
            try:
                return self.doc.xref_object(int(v.split()[0]), compressed=True) or ""
            except Exception:
                return ""
        return v if t == "dict" else ""

    def resources(self, holder) -> dict:
        """頁面 / 表單物件的資源：{'x': {名稱: xref}, 'other': 其他可能帶圖的資源文字}；沒有就回 None。"""
        if holder in self._res_cache:
            return self._res_cache[holder]
        res, at = None, holder
        for _ in range(40):                    # 頁面的資源可以繼承自上層
            if self._key(at, "Resources")[0] in ("dict", "xref"):
                other = " ".join(self._sub(at, f"Resources/{k}") for k in ("Pattern", "ExtGState", "Font", "Shading"))
                res = {"x": {_name(n): int(r) for n, r in _ENTRY.findall(self._sub(at, "Resources/XObject"))},
                       "other": other}
                break
            t, v = self._key(at, "Parent")
            if t != "xref":
                break
            at = int(v.split()[0])
        self._res_cache[holder] = res
        return res

    def reach(self, text: str) -> set:
        """從一段物件文字往下走得到的圖片（圖樣、軟遮罩、字型、註解用）。"""
        found, seen, todo = set(), set(), [int(r) for r in _REF.findall(text)]
        while todo and len(seen) < 50000:
            x = todo.pop()
            if x in seen:
                continue
            seen.add(x)
            if x in self.images:
                found.add(x)
                continue
            try:
                obj = self.doc.xref_object(x, compressed=True) or ""
            except Exception:
                continue
            if re.search(r"/Type\s*/Pages?\b", obj):
                continue
            obj = re.sub(r"/(?:Parent|P|Popup|Dest|IRT)\s*\d+ 0 R", "", obj)
            todo.extend(int(r) for r in _REF.findall(obj))
        return found

    def _form_images(self, x) -> set:
        if x not in self._reach_cache:
            self._reach_cache[x] = self.reach(f"{x} 0 R")
        return self._reach_cache[x]

    def _always(self, text, pno):
        for x in self.reach(text) if text else ():
            self.placed.setdefault(x, []).append((pno, None))

    def run(self, pno, data, res, ctm, depth=0, stack=(), clips=()):
        ops = data if isinstance(data, list) else _ops(data)
        saved = []
        for op in ops:
            if op[0] == "q":
                saved.append((ctm, clips))
            elif op[0] == "Q":
                if saved:
                    ctm, clips = saved.pop()
            elif op[0] == "cm":
                ctm = _mul(op[1], ctm)
            elif op[0] == "W":
                clips += ((op[1], op[2], ctm),)
            else:
                x = (res or {}).get("x", {}).get(op[1])
                if x is None:
                    continue
                if x in self.images:
                    self.placed.setdefault(x, []).append((pno, _unit_box(ctm)))
                    self.shown.setdefault(x, []).append((pno, ctm, clips))
                    continue
                if self._key(x, "Subtype") != ("name", "/Form") or x in stack:
                    continue
                if self._key(x, "Resources")[0] in ("dict", "xref") and not self._form_images(x):
                    continue                            # 裡面沒有圖，不用細看
                self._forms += 1
                if depth >= MAX_FORM_DEPTH or self._forms > MAX_FORM_RUNS:
                    self._always(f"{x} 0 R", pno)       # 太深 / 太多：不細算，當作看得到
                    continue
                if x not in self._ops_cache:
                    try:
                        self._ops_cache[x] = _ops(self.doc.xref_stream(x) or b"")
                    except Exception:
                        self._ops_cache[x] = []
                own = self.resources(x) if self._key(x, "Resources")[0] in ("dict", "xref") else res
                nums = [float(n) for n in re.findall(r"-?\d*\.?\d+", self._key(x, "Matrix")[1])]
                m = tuple(nums) if len(nums) == 6 else _IDENT
                if own is not res:
                    self._always((own or {}).get("other", ""), pno)
                inner = _mul(m, ctm)
                box = [float(n) for n in re.findall(r"-?\d*\.?\d+", self._key(x, "BBox")[1])]
                bound = ((_rect_path(*box), False, inner),) if len(box) == 4 else ()
                self.run(pno, self._ops_cache[x], own, inner, depth + 1, stack + (x,), clips + bound)

    def walk(self):
        for pno in range(self.doc.page_count):
            page = self.doc[pno]
            res = self.resources(page.xref)
            self._forms = 0
            on_page = set(self.reach((res or {}).get("other", "")))
            for r in (res or {}).get("x", {}).values():
                on_page |= {r} if r in self.images else self._form_images(r)
            for x in on_page:
                self.listed.setdefault(x, set()).add(pno)
            if on_page:
                self._always((res or {}).get("other", ""), pno)
                self.run(pno, page.read_contents() or b"", res, _IDENT)
            t, v = self._key(page.xref, "Annots")
            self._always(self._sub_any(t, v), pno)

    def _sub_any(self, t, v) -> str:
        if t == "xref":
            try:
                return self.doc.xref_object(int(v.split()[0]), compressed=True) or ""
            except Exception:
                return ""
        return v if t == "array" else ""


def _digest(doc, x) -> str:
    try:
        raw = doc.xref_stream_raw(x) or b""
    except Exception:
        raw = b""
    return hashlib.sha256(raw).hexdigest() + str(doc.xref_get_key(x, "Width")[1])


def _size(doc, x):
    out = []
    for k in ("Width", "Height"):
        try:
            out.append(int(doc.xref_get_key(x, k)[1]))
        except (ValueError, TypeError):
            out.append(0)
    return out


def _masks(doc, images) -> set:
    """只當作別張圖的遮罩使用的圖片（不單獨列出）。"""
    out = set()
    for x in images:
        for k in ("SMask", "Mask"):
            t, v = doc.xref_get_key(x, k)
            if t == "xref":
                out.add(int(v.split()[0]))
    return out


def thumb(doc, x) -> str:
    """縮圖（data URL）；做不出來回空字串。"""
    try:
        w, h = _size(doc, x)
        if w * h > 60_000_000:
            return ""
        pix = fitz.Pixmap(doc, x)
        if pix.colorspace is None or pix.n - pix.alpha != 3:
            pix = fitz.Pixmap(fitz.csRGB, pix)
        if max(pix.width, pix.height) > THUMB_PX:
            r = THUMB_PX / max(pix.width, pix.height)
            pix = fitz.Pixmap(pix, max(1, int(pix.width * r)), max(1, int(pix.height * r)), None)
        return "data:image/png;base64," + base64.b64encode(pix.tobytes("png")).decode()
    except Exception:
        return ""


def _box_reason(doc, placed, x):
    """這張圖的每一處都看不見時回原因，否則回 None。"""
    reason = None
    for pno, box in placed:
        if box is None:
            return None
        page = doc[pno]
        r = fitz.Rect(*box) * page.transformation_matrix
        r.normalize()
        crop = page.cropbox
        if r.x1 <= 0 or r.y1 <= 0 or r.x0 >= crop.width or r.y0 >= crop.height:
            reason = reason or "outside-page"
        elif max(r.width, r.height) < TINY_PT:
            w, h = _size(doc, x)
            if w * h < TINY_MIN_PIXELS:
                return None
            reason = reason or "tiny"
        else:
            return None
    return reason


def find(doc) -> list[dict]:
    """回目前版本裡看不到的圖片：[{xref, reason, pages(從 1 起), width, height}]。"""
    w = _Walker(doc)
    if not w.images:
        return []
    w.walk()
    masks = _masks(doc, w.images)
    page_thumbs = {}
    for pno in range(doc.page_count):
        t, v = w._key(doc.page_xref(pno), "Thumb")
        if t == "xref":
            page_thumbs[int(v.split()[0])] = pno
    hidden, shown = [], set()
    for x in sorted((w.images | set(page_thumbs)) - masks):
        if x in w.placed:
            reason = _box_reason(doc, w.placed[x], x)
            pages = {p for p, _ in w.placed[x]}
        elif x in page_thumbs:
            reason, pages = "thumbnail", {page_thumbs[x]}
        elif x in w.listed:
            reason, pages = "unused", w.listed[x]
        else:
            reason, pages = "orphan", set()
        if reason is None:
            shown.add(_digest(doc, x))
            continue
        width, height = _size(doc, x)
        if reason == "outside-page" and width * height <= 1:
            continue
        hidden.append({"xref": x, "reason": reason, "pages": sorted(p + 1 for p in pages),
                       "width": width, "height": height})
    # 內容跟看得到的圖完全一樣的重複物件不算
    return [h for h in hidden if _digest(doc, h["xref"]) not in shown]


def find_old_versions(doc, data: bytes, with_thumbs=False) -> list[dict]:
    """只存在檔案內舊版本裡的圖片（增量儲存會把舊內容留在檔案裡）。"""
    ends = [m.end() for m in re.finditer(rb"%%EOF", data)]
    if len(ends) < 2:
        return []
    known = {_digest(doc, x) for x in _Walker(doc).images}
    out = []
    for n, end in enumerate(ends[:-1][-MAX_OLD_VERSIONS:], start=1):
        try:
            with fitz.open(stream=data[:end], filetype="pdf") as old:
                images = _Walker(old).images
                for x in sorted(images - _masks(old, images)):
                    d = _digest(old, x)
                    if d in known:
                        continue
                    known.add(d)
                    width, height = _size(old, x)
                    row = {"xref": 0, "reason": "old-version", "pages": [], "version": n,
                           "width": width, "height": height}
                    if with_thumbs and len(out) < MAX_THUMBS:
                        row["thumb"] = thumb(old, x)
                    out.append(row)
        except Exception:
            continue
    return out


def scan(doc, data: bytes = b"", with_thumbs=True) -> list[dict]:
    rows = find(doc)
    if with_thumbs:
        for r in rows[:MAX_THUMBS]:
            r["thumb"] = thumb(doc, r["xref"])
    return rows + (find_old_versions(doc, data, with_thumbs) if data else [])


def remove(doc) -> int:
    """清掉目前版本裡看不到的圖片；要接著用 `garbage=4` 完整存檔才會真的從檔案消失
    （孤兒物件與舊版本也是那一步去掉）。"""
    rows = find(doc)
    for r in rows:
        x = r["xref"]
        if r["reason"] in ("outside-page", "tiny"):
            # 內容裡還有畫它的指令：換成什麼都不畫的 1x1 遮罩，不留下缺少的物件
            doc.update_object(x, "<</Type/XObject/Subtype/Image/Width 1/Height 1/ImageMask true"
                                 "/BitsPerComponent 1/Decode[0 1]>>")
            doc.update_stream(x, b"\xff", compress=False)
        else:
            doc.update_object(x, "null")
    return len(rows)
