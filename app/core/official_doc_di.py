"""公文撰擬的草稿 → 政府電子公文的 DI 檔（文書本文檔，XML）。

## 為什麼是 DI 不是接公文系統

各機關的公文系統（筆硯公文製作、各家廠商的線上簽核系統）都收「匯入 DI 檔」—— 認得的欄位填進
對應欄位，認不得的放本文。所以公文撰擬**不接任何公文系統的 API**：產出標準格式，承辦人匯入自己的
系統，照常取號、會辦、決行、發文（2026-10-09 使用者：「規劃一下匯出 DI 檔功能」）。

## 格式

檔案管理局〈文書及檔案管理電腦化作業規範〉附錄 5，現行 104 版 DTD（109 年 12 月修正）：
函 `104_2_utf8.dtd`、簽 `104_5_utf8.dtd`，一律 UTF-8。DTD 跟著程式放在 `di_dtd/`（行政規則的附錄，
依著作權法第 9 條不是著作權的標的；出處見那個資料夾的說明），**匯出前與預覽時都拿它驗一次**。

* **元素順序固定**（DTD 的內容模型），順序錯了交換時會被退件 —— 由這支依順序組，不靠模板。
* **來源是畫面上目前的文字**（`official_doc.parse_text`，跟 ODT / PDF 匯出同一套），使用者改過的字照樣進來。
* **機關代碼**：先用案件存著的「名稱 → 代碼」（使用者從地址簿挑的），沒有才照名稱查地址簿
  （**名稱完全相同而且只有一筆**才填）；都沒有就留空並講出來。**填錯代碼比空著糟**。
* 發文日期、發文字號、文號留空就留空 —— 公文系統取號時給；有填就照填，**不拆、不猜**
  （發文字號整串放進 `<文字>`，DTD 允許這一種）。
* **不丟字**：認不出欄位的行併進前一段的文字，並在注意事項講出幾行。〔待補〕〔待確認〕原樣留著
  （匯入後在公文系統裡看得到要補什麼）。
* 簽辦意見不是一種文別（寫在公文系統的簽辦欄裡），不出 DI。
"""
from __future__ import annotations

import re
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote, unquote

from . import official_doc as od

DTD_DIR = Path(__file__).resolve().parent / "di_dtd"
DTD_FILES = {"letter": "104_2_utf8.dtd", "sign": "104_5_utf8.dtd",
             "meeting": "104_4_utf8.dtd", "site": "104_B_utf8.dtd"}   # 後兩個：`official_doc_notice`
ROOTS = {"letter": "函", "sign": "簽"}
MEDIA_TYPE = "application/xml"

#: 注意事項：樣板＋參數（前端 `tr(template)` 再填參數；組好的中文句子英日介面翻不動）
MESSAGES = {
    "codes_missing": "這些機關沒有對到機關代碼：{0}。匯入後請在公文系統裡選機關。",
    "book_missing": "機關地址簿還沒下載，機關代碼都是空的。",
    "placeholders": "還有 {0} 個〔待補〕〔待確認〕，匯入後要在公文系統裡補上。",
    "unplaced": "有 {0} 行認不出是哪個欄位，已經併進前一段。",
    "receiver_many": "受文者寫了好幾個機關，DI 檔的受文者只放得下一個：照原文放，機關代碼留空。",
}

_SPEEDS = ("普通件", "速件", "最速件")
_SECRECY = ("密", "機密", "極機密", "絕對機密")
_SEP_RE = re.compile(r"[、，,；;]")
_BAD_XML_CHARS = re.compile(r"[^\t\n\r -퟿-�\U00010000-\U0010ffff]")
_ATTACHED_RE = re.compile(r"[（(]\s*(?:均)?含附件\s*[）)]\s*$")
_FILE_KEYS = ("檔號", "保存年限")
_DATE_RE = re.compile(r"^(?:中華民國)?\s*(\d{2,3})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日$")


class DiNotApplicable(ValueError):
    """這份草稿出不了 DI（簽辦意見、找不到主旨）。訊息是給使用者看的中文（我們自己寫的）。"""


def _clean(s: str) -> str:
    return _BAD_XML_CHARS.sub("", str(s or "")).strip()


def _sub(parent: ET.Element, tag: str, text: Optional[str] = None, **attrs) -> ET.Element:
    e = ET.SubElement(parent, tag, {k: v for k, v in attrs.items() if v is not None})
    if text is not None:
        e.text = _clean(text)
    return e


def _marker(m: str) -> str:
    """項次標記照官方範例：括號用半形（「(一)」「(1)」），其餘照原樣。"""
    return (m or "").replace("（", "(").replace("）", ")")


def _roc_date(v: str) -> str:
    v = (v or "").strip()
    m = _DATE_RE.match(v)
    if not m:
        return v
    return f"中華民國{int(m.group(1))}年{int(m.group(2))}月{int(m.group(3))}日"


def _names(v: str) -> list[str]:
    return [p.strip() for p in _SEP_RE.split(v or "") if p.strip()]


class _Codes:
    """名稱 → 機關代碼：先用使用者挑的，沒有才照名稱查地址簿；記下沒對到的。"""

    def __init__(self, chosen: Optional[dict], lookup: Optional[Callable[[str], str]]):
        self.chosen = {str(k).strip(): str(v).strip() for k, v in (chosen or {}).items()
                       if isinstance(k, str) and isinstance(v, str) and v.strip()}
        self.lookup = lookup
        self.missing: list[str] = []

    def __call__(self, name: str) -> str:
        name = (name or "").strip()
        # 〔待補〕還沒填；「本局資訊安全科」「本公司」是自己內部的單位 —— 本來就沒有機關代碼，不算沒對到
        if not name or od.PLACEHOLDER_RE.search(name) or name.startswith("本"):
            return ""
        code = self.chosen.get(name, "")
        if not code and self.lookup:
            try:
                code = self.lookup(name) or ""
            except Exception:  # noqa: BLE001 — 查不到就是沒有代碼
                code = ""
        if not code and name not in self.missing:
            self.missing.append(name)
        return code


class _Body:
    """主旨之後的段落：段名 → 條列（照層級巢狀）→ 認不出的行併進前一段。"""

    def __init__(self, root: ET.Element):
        self.root = root
        self.para: Optional[ET.Element] = None
        self.stack: list[ET.Element] = []        # 目前每一層的條列
        self.last: Optional[ET.Element] = None   # 最後一個有「文字」可以接的元素
        self.unplaced = 0

    def label(self, name: str, text: str) -> None:
        self.para = _sub(self.root, "段落", None, **{"段名": f"{name}："})
        self.stack = []
        if text:
            _sub(self.para, "文字", text)
        self.last = self.para

    def item(self, level: int, marker: str, text: str) -> None:
        if self.para is None:            # 主旨之後直接接項次（少見）：開一段沒有段名的
            self.para = _sub(self.root, "段落", None, **{"段名": ""})
            self.stack = []
        level = max(1, min(int(level or 1), 4))
        del self.stack[level - 1:]
        parent = self.stack[-1] if self.stack else self.para
        it = _sub(parent, "條列", None, **{"序號": _marker(marker)})
        _sub(it, "文字", text)
        self.stack.append(it)
        self.last = it

    def append(self, text: str) -> bool:
        """認不出的行併進前一個元素的文字（中文接在後面，不加空白）。"""
        if self.last is None:
            return False
        node = self.last.find("文字")
        if node is None:
            node = ET.Element("文字")
            self.last.insert(0, node)
            node.text = ""
        node.text = (node.text or "") + _clean(text)
        self.unplaced += 1
        return True


def _blocks(text: str) -> list[dict]:
    return od.parse_text(text)


def _contact_lines(blocks: list[dict]) -> set[int]:
    from .official_doc_odt import _contact_zone
    return _contact_zone(blocks)


def _ordered_letter(blocks: list[dict], codes: _Codes, notes: list,
                    attachments: Optional[list[str]] = None) -> ET.Element:
    root = ET.Element("函")
    contact = _contact_lines(blocks)
    meta = {b["key"]: str(b.get("value") or "").strip() for b in blocks if b.get("kind") == "meta"}
    title = next((b["text"] for b in blocks if b.get("kind") == "title"), "")
    org = re.sub(r"[\s　]*函$", "", title).strip()

    sender = _sub(root, "發文機關")
    _sub(sender, "全銜", org)
    _sub(sender, "機關代碼", codes(org))
    _sub(root, "函類別", None, **{"代碼": "函"})

    address = ""
    lines: list[str] = []
    for i in sorted(contact):
        b = blocks[i]
        if b.get("kind") == "meta" and b.get("key") == "地址":
            address = str(b.get("value") or "")
        else:
            lines.append(str(b.get("text") or ""))
    _sub(root, "地址", address)
    for ln in lines or [""]:
        _sub(root, "聯絡方式", ln)

    recv = _sub(root, "受文者")
    rv = meta.get("受文者", "")
    many = len(_names(rv)) > 1
    _sub(recv, "全銜", rv)
    _sub(recv, "機關代碼", "" if many else codes(rv))
    if many:
        notes.append({"code": "receiver_many", "args": []})

    date = _sub(root, "發文日期")
    _sub(date, "年月日", _roc_date(meta.get("發文日期", "")))
    no = _sub(root, "發文字號")
    if meta.get("發文字號"):
        _sub(no, "文字", meta["發文字號"])
    else:
        _sub(no, "字", "")
        num = _sub(no, "文號")
        for t in ("年度", "流水號", "支號"):
            _sub(num, t, "")
    speed = meta.get("速別", "")
    if speed in _SPEEDS:
        _sub(root, "速別", None, **{"代碼": speed})
    if "密等及解密條件或保密期限" in meta:
        v = meta["密等及解密條件或保密期限"]
        sec = _sub(root, "密等及解密條件或保密期限")
        if v in _SECRECY:
            _sub(sec, "密等", None, **{"代碼": v})
            _sub(sec, "解密條件或保密期限", "")
        else:
            _sub(sec, "密等")
            _sub(sec, "解密條件或保密期限", v)
    if "附件" in meta or attachments:
        att = _sub(root, "附件")
        _sub(att, "文字", meta.get("附件") or "如附件")
        if attachments:
            # 交換包：附件檔以內部子集宣告的 NDATA 實體參照（ATTCH1、ATTCH2…）
            _sub(att, "附件檔名", None,
                 **{"附件名": " ".join(f"ATTCH{i}" for i in range(1, len(attachments) + 1))})
    return root


def _fill_body(root: ET.Element, blocks: list[dict], *, mode: str, start: int) -> int:
    """主旨與段落；回傳認不出、併進前一段的行數。主旨找不到丟 DiNotApplicable。"""
    subj_i = next((i for i, b in enumerate(blocks) if b.get("kind") == "label"
                   and b.get("label") == "主旨"), None)
    if subj_i is None:
        raise DiNotApplicable("找不到「主旨：」那一行，產生不了 DI 檔（主旨是必填欄位）。")
    subj = _sub(root, "主旨")
    _sub(subj, "文字", str(blocks[subj_i].get("text") or ""))
    body = _Body(root)
    body.last = subj
    for b in blocks[subj_i + 1:]:
        kind = b.get("kind")
        if kind == "label":
            body.label(str(b.get("label") or ""), str(b.get("text") or ""))
        elif kind == "item":
            body.item(b.get("level") or 1, str(b.get("marker") or ""), str(b.get("text") or ""))
        elif kind == "para":
            body.append(str(b.get("text") or ""))
        else:   # meta / ending / date：主旨之後的框（正副本、署名、敬陳）由呼叫端處理
            break
    return body.unplaced


def _letter(text: str, codes: _Codes, notes: list,
            attachments: Optional[list[str]] = None) -> ET.Element:
    blocks = _blocks(text)
    root = _ordered_letter(blocks, codes, notes, attachments)
    unplaced = _fill_body(root, blocks, mode="letter", start=0)
    meta = {b["key"]: str(b.get("value") or "").strip() for b in blocks if b.get("kind") == "meta"}
    copies = _sub(root, "正本")
    names = _names(meta.get("正本", "")) or [""]
    for n in names:
        _sub(copies, "全銜", n)
    cc_names = _names(meta.get("副本", ""))
    if "副本" in meta:
        cc = _sub(root, "副本")
        for n in cc_names:
            attached = bool(_ATTACHED_RE.search(n))
            _sub(cc, "全銜", _ATTACHED_RE.sub("", n).strip())
            if attached:
                _sub(cc, "含附件", "含附件")
    # 正本、副本的機關代碼不在 DI 本文裡（交換表單 SW 才有）—— 這一期不查也不提醒，免得以為漏了東西
    after = False
    for b in blocks:
        if b.get("kind") == "meta" and b.get("key") in ("正本", "副本"):
            after = True
            continue
        if after and b.get("kind") == "ending":
            _sub(root, "署名", str(b.get("text") or ""))
    if unplaced:
        notes.append({"code": "unplaced", "args": [str(unplaced)]})
    return root


def _sign(text: str, notes: list) -> ET.Element:
    blocks = _blocks(text)
    root = ET.Element("簽")
    head = next((b["text"] for b in blocks if b.get("kind") == "head"), "")
    unit = re.sub(r"^簽[\s　]*於", "", head).strip()
    sender = _sub(root, "發文機關")
    _sub(sender, "全銜", unit)
    _sub(sender, "機關代碼", "")
    num = _sub(root, "文號")
    for t in ("年度", "流水號", "支號"):
        _sub(num, t, "")
    unplaced = _fill_body(root, blocks, mode="sign", start=0)
    titles: list[str] = []
    in_ending = False
    for b in blocks:
        if b.get("kind") == "ending":
            t = str(b.get("text") or "").strip()
            if t == "敬陳":
                in_ending = True
                continue
            if in_ending and t:
                titles.append(t)
    if titles:
        jc = _sub(root, "敬陳")
        for t in titles:
            _sub(jc, "職稱", t)
    _sub(root, "署名", "")
    date = next((b["text"] for b in blocks if b.get("kind") == "date"), "")
    _sub(root, "年月日", _roc_date(date))
    if unplaced:
        notes.append({"code": "unplaced", "args": [str(unplaced)]})
    return root


def build(text: str, mode: str, *, org_codes: Optional[dict] = None,
          lookup: Optional[Callable[[str], str]] = None,
          book_available: bool = True,
          attachments: Optional[list[str]] = None, dm_name: str = "") -> tuple[bytes, list[dict]]:
    """草稿文字 → (DI 檔的位元組, 注意事項 `[{code, args}]`)。

    `org_codes`：案件存著的「名稱 → 代碼」；`lookup(name) -> code`：照名稱查地址簿（名稱完全相同
    而且只有一筆才回代碼）。簽辦意見、找不到主旨 → `DiNotApplicable`。"""
    if mode not in ROOTS:
        raise DiNotApplicable("簽辦意見不是一種文別（寫在公文系統的簽辦欄裡），沒有 DI 檔；"
                              "請用「複製純文字」貼進公文系統。")
    notes: list[dict] = []
    codes = _Codes(org_codes, lookup if book_available else None)
    root = (_letter(text, codes, notes, attachments) if mode == "letter"
            else _sign(text, notes))
    if mode == "letter":
        if not book_available:
            notes.insert(0, {"code": "book_missing", "args": []})
        elif codes.missing:
            notes.insert(0, {"code": "codes_missing", "args": ["、".join(codes.missing)]})
    n = len(od.PLACEHOLDER_RE.findall(text or ""))
    if n:
        notes.append({"code": "placeholders", "args": [str(n)]})
    return serialise(root, DTD_FILES[mode], attachments if mode == "letter" else None, dm_name), notes


def serialise(root: ET.Element, dtd: str, attachments: Optional[list[str]] = None,
              dm_name: str = "") -> bytes:
    """XML 樹 → DI 檔。附件宣告成 `ATTCH1…` 實體；夾帶文書訊息檔時照規範附錄 4 例十二宣告。"""
    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="unicode", short_empty_elements=True)
    decl = "".join(f'<!ENTITY ATTCH{i} SYSTEM "{n}" NDATA _X>\n'
                   for i, n in enumerate(attachments or [], 1))
    if decl:
        decl += '<!NOTATION _X SYSTEM "">\n'
    if dm_name:
        decl += (f'<!ENTITY 文書訊息表單 SYSTEM "{dm_name}" NDATA DM>\n'
                 '<!NOTATION DM SYSTEM "">\n')
    subset = f" [\n{decl}]" if decl else ""
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<!DOCTYPE {root.tag} SYSTEM "{dtd}"{subset}>\n' + body + "\n").encode("utf-8")


def validate(data: bytes, mode: str) -> tuple[bool, list[str]]:
    """拿跟著程式的 104 版 DTD 驗一次：(通過嗎, 前幾條錯誤)。

    DTD 要用**檔案路徑**載入 —— 它用 `SYSTEM "104_basic_utf8.ent"` 參照標籤集，相對路徑照 DTD 檔
    所在的位置解析；用檔案物件載入的話標籤集一個都讀不到，全部報「沒有宣告」。
    解析我們自己的 XML 時也不載外部實體、不連網路。"""
    from lxml import etree
    if b"<!ENTITY" in data[:4096]:
        return _validate_with_subset(data, mode)
    dtd = etree.DTD(str(DTD_DIR / DTD_FILES[mode]))
    parser = etree.XMLParser(load_dtd=False, no_network=True, resolve_entities=False)
    try:
        doc = etree.fromstring(data, parser)
    except etree.XMLSyntaxError as e:
        return False, [str(e)[:200]]
    ok = dtd.validate(doc)
    return bool(ok), [str(e)[:200] for e in dtd.error_log.filter_from_errors()[:5]]


def _validate_with_subset(data: bytes, mode: str) -> tuple[bool, list[str]]:
    """有內部子集（交換包的附件實體）時：外部 DTD 物件看不到文件自己宣告的實體，
    `附件名` 的 ENTITIES 會被當成沒宣告 —— 改成解析時一起驗，DTD 從 `di_dtd/` 讀。

    **只拿來驗我們自己產生的檔**；不展開實體、不連網路（附件的 NDATA 實體本來就不會被讀）。"""
    from lxml import etree
    parser = etree.XMLParser(load_dtd=True, dtd_validation=True, no_network=True,
                             resolve_entities=False)
    base = (DTD_DIR / f"check.{mode}.di").as_uri()
    try:
        etree.fromstring(uri_safe(data), parser, base_url=base)
    except etree.XMLSyntaxError as e:
        # 錯誤訊息開頭帶著 DTD 在伺服器上的路徑 —— 拿掉，不外露
        errs = ([str(x).replace(base, "")[:200] for x in parser.error_log.filter_from_errors()[:5]]
                or [str(e).replace(base, "")[:200]])
        return False, errs
    return True, []


# ------------------------------------------------------------------ ZIP 交換包（DI＋SW＋附件）
#
# 第二期（v1.17.58，2026-12-02 使用者：「做」）：企業用公文電子交換系統（檔案管理局的網頁版收發模組，
# 要工商憑證）發文時，上傳「DI 檔＋交換表單 SW 檔＋附件」或一個裝著它們的 zip。這裡產生那個 zip；
# **不送交換中心、不接公文電子交換系統** —— 上傳與簽章照樣由使用者在公文電子交換系統做。
#
# 規則（104 版 DTD 與公開的使用注意事項）：
# * DI、SW 一律 UTF-8（Big5 會發文失敗）。
# * DI＋SW＋附件合計不可超過 2 MB，zip 也不可超過 2 MB。
# * 附件在 DI 的內部子集宣告成 NDATA 實體（ATTCH1、ATTCH2…），`<附件檔名 附件名="ATTCH1 …"/>` 參照。
# * SW 照 `104_roster_utf8.dtd`：每一位受文機關「全銜、機關代碼、（含附件）、本別」。
#   官方實作範例的 SW 在全銜＋機關代碼後面多放了單位代碼，自己驗不過 DTD —— 這裡照 DTD 不照範例。
# * **沒有機關代碼、或地址簿標 F / D（目前無法電子交換）的機關不放進 SW**，講出來要改寄紙本。
#   代碼填錯會交換到別的機關，所以跟 DI 一樣不猜（名稱完全相同而且只有一筆才填）。

SW_DTD = "104_roster_utf8.dtd"
DM_DTD = "104_DM_utf8.dtd"
#:公文電子交換系統：DI＋SW＋附件合計、或 zip 本身，都不可超過 2 MB
EXCHANGE_MAX_BYTES = 2 * 1024 * 1024
EXCHANGE_MAX_ATTACHMENTS = 20
#: 公文附件常見的格式；壓縮檔、執行檔不收（收文端多半擋，也避免夾帶）
EXCHANGE_ATTACH_EXTS = (".pdf", ".odt", ".ods", ".odp", ".doc", ".docx", ".xls", ".xlsx",
                        ".ppt", ".pptx", ".txt", ".csv", ".jpg", ".jpeg", ".png", ".tif", ".tiff")
_BAD_NAME_CHARS = re.compile(r'[\x00-\x1f\x7f"\'<>&%\\/:*?|]')

EXCHANGE_MESSAGES = {
    "sign": "簽是機關內部的文件，不對外交換；ZIP 交換包只做函。",
    "no_recipient": "正本、副本裡沒有任何一個機關可以電子交換（都沒有機關代碼，或地址簿標示目前無法電子交換）。",
    "too_big": "DI、交換表單與附件合計 {0}，超過公文電子交換系統的 2 MB 上限；請縮小附件，或在說明裡改附下載位址。",
    "too_many": "附件最多 {0} 個。",
    "bad_ext": "「{0}」不是公文附件常用的格式（收 PDF、ODF、Office、純文字、圖片）。",
    "empty_file": "「{0}」是空的檔案。",
    "bad_dm": "文書訊息的種類不正確。",
}

#: 每一位受文機關沒放進 SW 的原因（前端 `tr()` 用）
RECIPIENT_REASONS = {
    "no_code": "沒有對到機關代碼，請改寄紙本，或從地址簿挑選機關後再產生一次。",
    "not_exchangeable": "機關地址簿標示目前無法電子交換，請改寄紙本。",
    "internal": "本機關內部單位，不經電子交換。",
    "duplicate": "跟前面的機關代碼相同，只放一次。",
}


class ExchangeError(ValueError):
    """交換包做不出來（呼叫端回 400）。`code` 對 `EXCHANGE_MESSAGES`，`args` 是樣板參數。"""

    def __init__(self, code: str, *args: str):
        self.code, self.args_ = code, [str(a) for a in args]
        super().__init__(EXCHANGE_MESSAGES[code].format(*self.args_))


def _size_text(n: int) -> str:
    return f"{n / 1048576:.2f} MB" if n >= 1048576 else f"{max(1, round(n / 1024))} KB"


def package_base(doc_no: str, now: Optional[float] = None) -> str:
    """交換包裡主檔的檔名（不含副檔名）：發文字號裡的號碼，例如「嘉資字第1150000001號」→ `1150000001`。

    還沒有字號時用月日時分。只用英數字：對方的系統不一定收得下中文檔名。"""
    import time
    runs = re.findall(r"[0-9A-Za-z]{3,30}", unicodedata.normalize("NFKC", doc_no or ""))
    return runs[-1] if runs else time.strftime("%m%d%H%M", time.localtime(now))


def _recipients(text: str, codes: _Codes,
                can_exchange: Callable[[str], bool]) -> list[dict]:
    """草稿的正本、副本 → `[{name, kind, code, attached, included, reason}]`（照原文順序）。

    正本空著時用受文者（只寫一個機關的話）。"""
    blocks = _blocks(text)
    meta = {b["key"]: str(b.get("value") or "").strip() for b in blocks if b.get("kind") == "meta"}
    entries: list[tuple[str, str]] = [(n, "正本") for n in _names(meta.get("正本", ""))]
    if not entries:
        recv = _names(meta.get("受文者", ""))
        if len(recv) == 1:
            entries = [(recv[0], "正本")]
    entries += [(n, "副本") for n in _names(meta.get("副本", ""))]
    out: list[dict] = []
    seen: set[str] = set()
    for raw, kind in entries:
        attached = bool(_ATTACHED_RE.search(raw))
        name = _ATTACHED_RE.sub("", raw).strip()
        if not name or od.PLACEHOLDER_RE.search(name):
            continue
        row = {"name": name, "kind": kind, "code": "", "attached": attached,
               "included": False, "reason": ""}
        if name.startswith("本"):
            row["reason"] = "internal"
        else:
            row["code"] = codes(name)
            if not row["code"]:
                row["reason"] = "no_code"
            elif not can_exchange(row["code"]):
                row["reason"] = "not_exchangeable"
            elif row["code"].lower() in seen:
                row["reason"] = "duplicate"
            else:
                seen.add(row["code"].lower())
                row["included"] = True
        out.append(row)
    return out


def build_sw(recipients: list[dict], *, has_attachments: bool) -> bytes:
    """交換表單（SW）。正本有附件時一律標含附件；副本只有原文寫了（含附件）的才標。"""
    root = ET.Element("交換表單")
    for r in recipients:
        if not r.get("included"):
            continue
        _sub(root, "全銜", r["name"])
        _sub(root, "機關代碼", r["code"])
        if has_attachments and (r["kind"] == "正本" or r.get("attached")):
            _sub(root, "含附件", "含附件")
        kind = _sub(root, "本別")
        _sub(kind, "收發處理本別", None, **{"代碼": r["kind"]})
    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="unicode", short_empty_elements=True)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<!DOCTYPE 交換表單 SYSTEM "{SW_DTD}">\n' + body + "\n").encode("utf-8")


#: 文書訊息代碼（規範附錄 6 表 6-16）
DM_CODES = {"1": "文書本文修正重發", "2": "附件修正重發", "3": "本文附件修正重發",
            "4": "錯發", "5": "測試", "6": "本文附件未修正重發"}
DM_MEMO_MAX = 200


def build_dm(code: str, memo: str = "") -> bytes:
    """文書訊息檔（DM）：告訴收文機關這一份是修正重發、錯發或測試。"""
    if code not in DM_CODES:
        raise ExchangeError("bad_dm")
    root = ET.Element("文書訊息表單")
    _sub(root, "文書訊息代碼", None, **{"代碼": code})
    _sub(root, "訊息備註", re.sub(r"\s+", " ", memo or "")[:DM_MEMO_MAX] or DM_CODES[code])
    return serialise(root, DM_DTD)


def validate_dm(data: bytes) -> tuple[bool, list[str]]:
    return _validate_plain(data, DM_DTD)


def validate_sw(data: bytes) -> tuple[bool, list[str]]:
    return _validate_plain(data, SW_DTD)


def _validate_plain(data: bytes, dtd_file: str) -> tuple[bool, list[str]]:
    from lxml import etree
    dtd = etree.DTD(str(DTD_DIR / dtd_file))
    parser = etree.XMLParser(load_dtd=False, no_network=True, resolve_entities=False)
    try:
        doc = etree.fromstring(data, parser)
    except etree.XMLSyntaxError as e:
        return False, [str(e)[:200]]
    ok = dtd.validate(doc)
    return bool(ok), [str(e)[:200] for e in dtd.error_log.filter_from_errors()[:5]]


def plan_exchange(text: str, mode: str, *, org_codes: Optional[dict] = None,
                  lookup: Optional[Callable[[str], str]] = None,
                  can_exchange: Optional[Callable[[str], bool]] = None,
                  book_available: bool = True) -> list[dict]:
    """產生之前先看：哪些機關會放進交換表單、哪些不會（與原因）。簽 → `ExchangeError("sign")`。"""
    if mode != "letter":
        raise ExchangeError("sign")
    codes = _Codes(org_codes, lookup if book_available else None)
    return _recipients(text, codes, can_exchange or (lambda _c: True))


def build_exchange(text: str, mode: str, *, base: str = "",
                   attachments: Optional[list[tuple[str, bytes]]] = None,
                   org_codes: Optional[dict] = None,
                   lookup: Optional[Callable[[str], str]] = None,
                   can_exchange: Optional[Callable[[str], bool]] = None,
                   book_available: bool = True, dm_code: str = "", dm_memo: str = "",
                   presentation: Optional[bytes] = None) -> dict:
    """函的草稿＋附件 → 交換包（見 `pack_exchange`）。簽、沒有可交換的機關 → `ExchangeError`。

    `base` 空著時照本文的發文字號取（`package_base`）。"""
    if mode != "letter":
        raise ExchangeError("sign")
    recipients = plan_exchange(text, mode, org_codes=org_codes, lookup=lookup,
                               can_exchange=can_exchange, book_available=book_available)
    if not base:
        base = package_base(next((str(b.get("value") or "") for b in _blocks(text)
                                  if b.get("kind") == "meta" and b.get("key") == "發文字號"), ""))

    def _di(names: list[str], dm_name: str) -> tuple[bytes, list]:
        return build(text, mode, org_codes=org_codes, lookup=lookup,
                     book_available=book_available, attachments=names, dm_name=dm_name)

    return pack_exchange(_di, mode, recipients, base=base, attachments=attachments,
                         dm_code=dm_code, dm_memo=dm_memo, presentation=presentation)


def pack_exchange(make_di: Callable[[list[str], str], tuple[bytes, list]], mode: str,
                  recipients: list[dict], *, base: str,
                  attachments: Optional[list[tuple[str, bytes]]] = None,
                  dm_code: str = "", dm_memo: str = "",
                  presentation: Optional[bytes] = None) -> dict:
    """DI＋SW＋附件（＋文書訊息檔 DM、本文呈現檔）→ zip。函與通知單共用。

    附件一律改名成 `<主檔名>_ATTCH1.pdf`、`_ATTCH2`…（公文系統常見的寫法，跟 DI 裡的實體名稱對得上），
    所以不會有路徑、不收的字元或重複的檔名。

    回 `{zip, names, di_name, sw_name, dm_name, presentation_name, files, recipients, notes, valid,
    errors, size}`。檢查不過（沒有可交換的機關、超過 2 MB、附件格式）→ `ExchangeError`。"""
    import io
    import zipfile

    attachments = list(attachments or [])
    if len(attachments) > EXCHANGE_MAX_ATTACHMENTS:
        raise ExchangeError("too_many", str(EXCHANGE_MAX_ATTACHMENTS))
    base = re.sub(r"\s+", " ", _BAD_NAME_CHARS.sub("", base or "")).strip(" .")[:60] or "公文"
    di_name, sw_name, dm_name = f"{base}.di", f"{base}.sw", f"{base}.dm"
    #: 規範第十五點（九）2：`abc.di` → `abc_di.pdf`；同 4：附件不可以跟它同名（附件都是 `_ATTCHn`）
    pres_name = f"{base}_di.pdf"
    files: list[tuple[str, bytes]] = []
    for name, data in attachments:
        shown = re.split(r"[\\/]", str(name or ""))[-1][:80]
        if not str(name or "").lower().endswith(EXCHANGE_ATTACH_EXTS):
            raise ExchangeError("bad_ext", shown)
        if not data:
            raise ExchangeError("empty_file", shown)
        files.append((f"{base}_ATTCH{len(files) + 1}.{shown.rpartition('.')[2].lower()}", data))
    if not any(r["included"] for r in recipients):
        raise ExchangeError("no_recipient")

    dm_data = build_dm(dm_code, dm_memo) if dm_code else b""
    di_data, notes = make_di([n for n, _d in files], dm_name if dm_data else "")
    parts = [(di_name, di_data), (sw_name, build_sw(recipients, has_attachments=bool(files)))]
    if dm_data:
        parts.append((dm_name, dm_data))
    if presentation:
        parts.append((pres_name, presentation))
    checks = [validate(di_data, mode), validate_sw(parts[1][1])]
    if dm_data:
        checks.append(validate_dm(dm_data))
    parts += files
    total = sum(len(d) for _n, d in parts)
    if total > EXCHANGE_MAX_BYTES:
        raise ExchangeError("too_big", _size_text(total))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for n, d in parts:
            z.writestr(n, d)
    blob = buf.getvalue()
    if len(blob) > EXCHANGE_MAX_BYTES:
        raise ExchangeError("too_big", _size_text(len(blob)))
    return {"zip": blob, "names": [n for n, _d in parts], "di_name": di_name, "sw_name": sw_name,
            "dm_name": dm_name if dm_data else "",
            "presentation_name": pres_name if presentation else "",
            "files": [n for n, _d in files], "recipients": recipients, "notes": notes,
            "valid": all(ok for ok, _e in checks), "errors": [e for _ok, es in checks for e in es],
            "size": total}


# ------------------------------------------------------------------ 讀回 DI 檔（歷史案件的「上傳 DI 檔」）
#
# 使用者從公文系統匯出的 DI 檔（或以前從這裡下載、在公文系統裡改過的）傳回來，變成一件歷史案件：
# 可以打開來接著改、再匯出，「參考我的歷史案件」也查得到它。
#
# **讀別人的檔案，解析器一律保守**：不載外部 DTD、不連網路、**不展開任何實體**（真實的 DI 檔
# 會在內部子集宣告附件的 `<!ENTITY … NDATA …>`，所以不能一律拒收實體宣告 —— 只是不展開）、
# 拿掉註解與處理指令、不開 huge_tree、檔案有大小上限。實體參照留在樹上，取文字時跳過。
#
# 讀出來的是**跟 `assemble_*` 同一套寫法的純文字**，所以 `build()` 讀得回去：
# 讀 → 產生 → 讀，主旨、段落、條列、正副本、署名都不變（測試釘住）。
# 公文撰擬沒有位置放的欄位（簽的速別、密等…）不硬塞，**講出來沒有匯入哪些**。

#: 一份 DI 檔的上限。真的 DI 檔只有幾 KB（附件是另外的檔案）。
READ_MAX_BYTES = 1024 * 1024
#: 讀出來的文字上限（跟編輯區同一個數字，router 的 `MAX_EDIT_CHARS`）。
READ_MAX_CHARS = 30_000
#: 條列最多讀幾層（DTD 允許無限巢狀；真的公文最多四層）。
_READ_MAX_DEPTH = 8

ROOT_MODES = {v: k for k, v in ROOTS.items()}

#: 讀不進來的原因：樣板＋參數（同 `MESSAGES`）
READ_ERRORS = {
    "too_big": "檔案超過 {0} KB，不像是 DI 檔（DI 檔只有本文，附件是另外的檔案）。",
    "not_xml": "讀不出內容：不是 XML，或檔案已經毀損。",
    "root": "這是「{0}」的 DI 檔；公文撰擬只收「函」與「簽」。",
    "no_subject": "找不到主旨，匯入不了（主旨是必填欄位）。",
    "too_long": "內容超過 {0} 字的上限。",
}

MESSAGES.update({
    "letter_kind": "原本是「{0}」；公文撰擬只有「函」，匯入後以函的格式顯示，再匯出 DI 檔時會是「函」。",
    "attachment_files": "這份 DI 檔附了 {0} 個附件檔，只匯入本文；附件請另外處理。",
    "unmapped": "這些欄位公文撰擬沒有對應的位置，沒有匯入：{0}。",
})


class DiReadError(ValueError):
    """DI 檔讀不進來。`code` 對到 `READ_ERRORS`，`params` 是填進樣板的參數。"""

    def __init__(self, code: str, *params):
        self.code = code
        self.params = [str(p) for p in params]
        super().__init__(READ_ERRORS[code].format(*self.params))


_CJK_EDGE = re.compile(r"[　-鿿＀-￯]")


def _read_text(el) -> str:
    """元素自己的文字（DI 的文字欄位都只有 #PCDATA）。實體參照跳過、只接它後面的文字；
    排版用的換行與縮排收掉（兩邊都是中文就直接接上，否則留一個空白）。"""
    if el is None:
        return ""
    raw = (el.text or "") + "".join((c.tail or "") for c in el)
    raw = _BAD_XML_CHARS.sub("", raw).replace("\r", "\n")
    out = ""
    for part in raw.split("\n"):
        part = part.strip()
        if not part:
            continue
        if out and not (_CJK_EDGE.match(out[-1]) or _CJK_EDGE.match(part[0])):
            out += " "
        out += part
    return out


def _who(el) -> list[str]:
    """正本 / 副本 / 受文者裡的名字：全銜、單位名、總稱、姓名（＋職稱）；「含附件」接在前一個後面。"""
    out: list[str] = []
    if el is None:
        return out
    for c in el:
        if not isinstance(c.tag, str):
            continue
        v = _read_text(c)
        if c.tag in ("全銜", "單位名", "總稱", "姓名"):
            out.append(v)
        elif c.tag == "職稱" and out:
            out[-1] += v
        elif c.tag == "含附件" and out and out[-1]:
            out[-1] += f"（{v or '含附件'}）"
        elif c.tag == "交換表":
            out.append(v)
    return [x for x in out if x]


def _code_of(el) -> str:
    return _read_text(el.find("機關代碼")) if el is not None else ""


def _full_paren(marker: str) -> str:
    """DI 的項次括號是半形（「(一)」），草稿用全形（「（一）」）。"""
    return (marker or "").strip().replace("(", "（").replace(")", "）")


def _para_lines(root, notes: list) -> list[str]:
    lines: list[str] = []

    def items(parent, depth: int) -> None:
        if depth > _READ_MAX_DEPTH:
            return
        for it in parent.findall("條列"):
            line = _full_paren(it.get("序號") or "") + _read_text(it.find("文字"))
            if line:
                lines.append(line)
            items(it, depth + 1)

    for p in root.findall("段落"):
        name = re.sub(r"[：:\s]+$", "", (p.get("段名") or "").strip())
        text = _read_text(p.find("文字"))
        if name:
            lines.append(f"{name}：{text}")
        elif text:
            lines.append(text)
        items(p, 1)
    return lines


def _attachment_files(el) -> int:
    if el is None:
        return 0
    n = 0
    for f in el.findall("附件檔名"):
        n += max(1, len((f.get("附件名") or "").split()))
    return n


def _read_letter(root, notes: list) -> tuple[list[str], dict, dict]:
    sender = root.find("發文機關")
    org = (_read_text(sender.find("全銜")) or _read_text(sender.find("單位名"))) if sender is not None else ""
    codes = {}
    if org and _code_of(sender):
        codes[org] = _code_of(sender)
    kind_el = root.find("函類別")
    kind = (kind_el.get("代碼") or "函").strip() if kind_el is not None else "函"
    if kind != "函":
        notes.append({"code": "letter_kind", "args": [kind]})
    address = _read_text(root.find("地址"))
    contacts = [v for v in (_read_text(e) for e in root.findall("聯絡方式")) if v]
    recv_el = root.find("受文者")
    receiver = "、".join(_who(recv_el))
    if receiver and _code_of(recv_el) and "、" not in receiver:
        codes[receiver] = _code_of(recv_el)
    date = _read_text(root.find("發文日期/年月日"))
    no_el = root.find("發文字號")
    doc_no = ""
    if no_el is not None:
        doc_no = _read_text(no_el.find("文字"))
        if not doc_no:
            word = _read_text(no_el.find("字"))
            num = no_el.find("文號")
            year = _read_text(num.find("年度")) if num is not None else ""
            serial = _read_text(num.find("流水號")) if num is not None else ""
            branch = _read_text(num.find("支號")) if num is not None else ""
            if year or serial:
                doc_no = f"{word}第{year}{serial}{('-' + branch) if branch else ''}號"
            else:
                doc_no = word
    speed_el = root.find("速別")
    speed = (speed_el.get("代碼") or "").strip() if speed_el is not None else ""
    sec_el = root.find("密等及解密條件或保密期限")
    secrecy = None
    if sec_el is not None:
        lvl = sec_el.find("密等")
        lvl = (lvl.get("代碼") or "").strip() if lvl is not None else ""
        cond = _read_text(sec_el.find("解密條件或保密期限"))
        secrecy = "　".join(x for x in (lvl, cond) if x)
    att_el = root.find("附件")
    attachments = _read_text(att_el.find("文字")) if att_el is not None else None
    n_files = _attachment_files(att_el)
    if n_files:
        notes.append({"code": "attachment_files", "args": [str(n_files)]})
    subject = _read_text(root.find("主旨/文字"))
    if root.find("主旨") is None:
        raise DiReadError("no_subject")
    copies = _who(root.find("正本"))
    cc_el = root.find("副本")
    cc = _who(cc_el)
    signatures = [v for v in (_read_text(e) for e in root.findall("署名")) if v]

    lines = ["檔　　號：", "保存年限：", f"{org}　函" if org else "〔待補：機關全銜〕　函"]
    if address:
        lines.append(f"地址：{address}")
    lines += contacts
    lines.append(f"受文者：{receiver}")
    lines.append(f"發文日期：{date}")
    lines.append(f"發文字號：{doc_no}")
    if speed:
        lines.append(f"速別：{speed}")
    if secrecy is not None:
        lines.append(f"密等及解密條件或保密期限：{secrecy}")
    if attachments is not None:
        lines.append(f"附件：{attachments}")
    lines.append(f"主旨：{subject}")
    lines += _para_lines(root, notes)
    lines.append(f"正本：{'、'.join(copies)}")
    if cc_el is not None:
        lines.append(f"副本：{'、'.join(cc)}")
    lines += signatures
    contact = "\n".join(([f"地址：{address}"] if address else []) + contacts)
    fields = {"org": org, "receiver": receiver, "copies": "、".join(copies), "cc": "、".join(cc),
              "signature": "\n".join(signatures), "attachments": attachments or "",
              "speed": speed, "doc_no": doc_no, "contact": contact, "subject": subject}
    return lines, fields, codes


#: 簽的 DTD 有、草稿的簽沒有位置的欄位（有內容才講）
_SIGN_UNMAPPED = (("受文者", "受文者"), ("速別", "速別"), ("密等及解密條件或保密期限", "密等"),
                  ("擬辦方式", "擬辦方式"), ("附件", "附件"), ("署名", "署名"))


def _has_content(el) -> bool:
    if el is None:
        return False
    if any(v for k, v in el.attrib.items()):
        return True
    return any(_read_text(e) for e in el.iter() if isinstance(e.tag, str)) \
        or any(len(e.attrib) for e in el.iter() if isinstance(e.tag, str))


def _read_sign(root, notes: list) -> tuple[list[str], dict, dict]:
    sender = root.find("發文機關")
    if sender is None:
        sender = root.find("單位")
    unit = (_read_text(sender.find("全銜")) or _read_text(sender.find("單位名"))) if sender is not None else ""
    date = _read_text(root.find("年月日"))
    if root.find("主旨") is None:
        raise DiReadError("no_subject")
    subject = _read_text(root.find("主旨/文字"))
    titles: list[str] = []
    jc = root.find("敬陳")
    if jc is not None:
        for c in jc:
            if not isinstance(c.tag, str):
                continue
            v = _read_text(c)
            if c.tag == "職稱" and v:
                titles.append(v)
            elif c.tag == "姓名" and v and titles:
                titles[-1] += f"　{v}"
    dropped = [label for tag, label in _SIGN_UNMAPPED if _has_content(root.find(tag))]
    if dropped:
        notes.append({"code": "unmapped", "args": ["、".join(dropped)]})
    # 文號（公文系統取號後才有；空的就是空的，不猜）：年度＋流水號，有支號接「-支號」
    doc_no = ""
    num = root.find("文號")
    if num is not None:
        doc_no = _read_text(num.find("文字"))
        if not doc_no:
            year, serial, branch = (_read_text(num.find(t)) for t in ("年度", "流水號", "支號"))
            if year or serial:
                doc_no = f"{year}{serial}{('-' + branch) if branch else ''}"
    lines = [f"簽　　於{unit}" if unit else "簽　　於〔待補：承辦單位〕"]
    if date:
        lines.append(date)
    lines.append(f"主旨：{subject}")
    lines += _para_lines(root, notes)
    if titles:
        lines.append("敬陳")
        lines += titles
    fields = {"unit": unit, "addressee": "、".join(titles), "date_line": date, "subject": subject,
              "doc_no": doc_no}
    return lines, fields, {}


#: 舊版（Big5 時代）的 DI 檔宣告 `encoding="big5"`；這裡的 libxml2 不一定帶 Big5 轉碼，自己轉成 UTF-8
_DECL_ENC_RE = re.compile(rb"^(\xef\xbb\xbf)?\s*<\?xml[^>]*?encoding\s*=\s*[\"']([A-Za-z0-9_.-]+)[\"']")
_BIG5_NAMES = {"big5": "cp950", "cp950": "cp950", "ms950": "cp950", "x-big5": "cp950",
               "big5-hkscs": "big5hkscs", "big5hkscs": "big5hkscs"}


def _as_utf8(data: bytes) -> bytes:
    m = _DECL_ENC_RE.match(data[:300])
    codec = _BIG5_NAMES.get(m.group(2).decode("ascii").lower()) if m else None
    if not codec:
        return data
    try:
        text = data[len(m.group(1) or b""):].decode(codec)
    except UnicodeDecodeError:
        raise DiReadError("not_xml") from None
    text = re.sub(r"encoding\s*=\s*[\"'][^\"']+[\"']", 'encoding="UTF-8"', text, count=1)
    return text.encode("utf-8")


#: 宣告裡的外部檔名：`<!DOCTYPE 函 SYSTEM "…"`、`<!ENTITY ATTCH1 SYSTEM "清單.pdf"`（PUBLIC 多一段識別碼）
_SYSTEM_RE = re.compile(
    rb"""(<!(?:DOCTYPE|ENTITY)\s+(?:%\s+)?[^\s"'<>%]+\s+(?:SYSTEM|PUBLIC\s+(?:"[^"]*"|'[^']*'))\s+)"""
    rb"""("[^"]*"|'[^']*')""")


def uri_safe(data: bytes) -> bytes:
    """把宣告裡的檔名轉成合法的 URI（`清單.pdf` → `%E6…`），用 `system_name()` 還原。

    舊版 libxml2（Windows 版 lxml 帶的 2.11）遇到檔名有中文就丟 `Invalid URI`，**整份公文讀不進來**；
    2.14 之後不檢查，所以 Linux 上測不出來。"""
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    head, cdata, rest = data.partition(b"<![CDATA[")
    head = _SYSTEM_RE.sub(
        lambda m: m[1] + m[2][:1] + quote(m[2][1:-1], safe="/:").encode("ascii") + m[2][-1:], head)
    return head + cdata + rest


def system_name(uri: str) -> str:
    return unquote(uri)


def read(data: bytes, *, max_chars: int = READ_MAX_CHARS) -> dict:
    """DI 檔 → `{mode, text, subject, fields, org_codes, notes}`。讀不進來丟 `DiReadError`。

    `text` 是草稿的寫法（`parse_text` / `build` 讀得懂）；`org_codes` 是檔案裡寫的「名稱 → 代碼」
    （**還沒驗過**，呼叫端要拿地址簿驗）；`notes` 是 `[{code, args}]`（`MESSAGES` 的樣板）。"""
    if len(data) > READ_MAX_BYTES:
        raise DiReadError("too_big", READ_MAX_BYTES // 1024)
    from lxml import etree
    parser = etree.XMLParser(load_dtd=False, no_network=True, resolve_entities=False,
                             dtd_validation=False, huge_tree=False,
                             remove_comments=True, remove_pis=True)
    try:
        root = etree.fromstring(uri_safe(_as_utf8(data)), parser)
    except (etree.XMLSyntaxError, ValueError):
        raise DiReadError("not_xml") from None
    if root is None or not isinstance(root.tag, str):
        raise DiReadError("not_xml")
    mode = ROOT_MODES.get(root.tag)
    if mode is None:
        raise DiReadError("root", _clean(root.tag)[:20] or "?")
    notes: list[dict] = []
    lines, fields, codes = (_read_letter if mode == "letter" else _read_sign)(root, notes)
    text = "\n".join(lines)
    if len(text) > max_chars:
        raise DiReadError("too_long", max_chars)
    return {"mode": mode, "text": text, "subject": fields.get("subject", ""), "fields": fields,
            "org_codes": codes, "notes": notes}
