"""把辦公文件裡「可翻譯的文字」抽出來，翻好之後原位換回去。

用途：文件翻譯 —— 產出**同一種格式**的檔案，內容換成譯文，而**排版不動**。

做法是直接在檔案的 XML 上動手，不重排版面：
  * OOXML（`.docx` / `.xlsx`）是一個 zip，文字在 `<w:t>` / `<t>` 這些節點裡
  * ODF（`.odt` / `.ods`）也是 zip，文字在 `text:p` / `text:span` / `text:h` 裡

**以「段落」為單位翻譯，譯文寫回第一個文字節點、其餘清空。** 為什麼不逐節點
翻：一個句子常被切成好幾個 run（改個字體、標個粗體就會切開），逐節點翻等於
把半句話丟給 LLM，譯出來的東西會走樣。段落的框、表格的格、頁首頁尾都還在
原位，所以版面不會跑掉。**能依行切開的地方會依行切開**（一格裡的紅色斜體
補充自己一行時，那個顏色留得住）；剩下的限制是同**一行**裡的混合格式
（半句粗體）會統一成該行第一個 run 的樣式。

不碰的東西：欄位碼（`w:instrText`）、樣式定義、關聯檔、圖片、數字與純符號。
"""
from __future__ import annotations

import io
import re
import threading
import zipfile
from dataclasses import dataclass, field
from typing import Callable, Optional
# **解析**使用者上傳的 XML 一律走 defusedxml —— stdlib 的 ElementTree
# 對「十億笑聲」這類實體展開攻擊是脆弱的（一份幾 KB 的 .docx 可以撐爆
# 記憶體）。它**不會**解析外部實體，所以沒有讀檔的 XXE，但 DoS 那條是真的。
# 注意：defusedxml 擋下攻擊時丟的是 `EntitiesForbidden` 之類，
# **不是 ParseError** —— except 要一起收，否則會變成 500。
from xml.etree import ElementTree as ET          # 建構用（安全）
from defusedxml.ElementTree import fromstring as _safe_fromstring
from defusedxml.common import DefusedXmlException

# ---- 命名空間 ----------------------------------------------------------
_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_XL = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_TEXT = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_XML = "http://www.w3.org/XML/1998/namespace"

#: 哪些 zip 內的檔案要掃。頁首頁尾也要翻，不然翻完的文件抬頭還是原文。
#: `document` 後面允許數字 —— **主檔不一定叫 `word/document.xml`**：Word 在某些
#: 編輯之後會寫成 `word/document2.xml`，那種檔案照樣是合法的 .docx。寫死名字
#: 的話那份文件會「找不到可以翻譯的文字」，而使用者完全看不出為什麼。
_DOCX_PARTS = re.compile(
    r"^word/(document\d*|header\d*|footer\d*|footnotes|endnotes)\.xml$")
_XLSX_PARTS = re.compile(r"^xl/(sharedStrings\.xml|worksheets/sheet\d+\.xml)$")
#: 簡報：投影片本身與備忘稿。母片 / 版面配置不翻（那是版型的佔位文字）。
_PPTX_PARTS = re.compile(r"^ppt/(slides|notesSlides)/[a-zA-Z]+\d+\.xml$")
#: ODF：內容一定要掃。`styles.xml` 只有**文書檔**要掃（頁首頁尾的真實文字在
#: 那裡）—— 試算表與簡報的 `styles.xml` 只有「Page 1」「<number>」這種頁碼
#: 佔位字，翻了不但沒用，還會把頁碼欄位變成一句譯文。
_ODF_PARTS = re.compile(r"^content\.xml$")
_ODT_PARTS = re.compile(r"^(content|styles)\.xml$")

#: 純數字 / 日期 / 符號 / 網址 —— 丟給 LLM 只會拿回一句廢話，直接跳過。
_SKIP = re.compile(
    r"^\s*(?:"
    r"[\d\s.,:;/\\%+\-()\[\]{}<>=*#~^&|!?'\"$€£¥￥、，。；：（）【】《》「」…—–·]*"
    r"|https?://\S+"
    r"|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+"
    # `<number>` / `<date>` 這種是欄位佔位字（頁碼、日期），不是內容
    r"|<[a-zA-Z-]{1,20}>"
    r")\s*$"
)

SUPPORTED_EXTS = (".doc", ".docx", ".odt",
                  ".xls", ".xlsx", ".ods",
                  ".ppt", ".pptx", ".odp")
#: 舊的二進位格式沒辦法直接改 XML —— 先轉成新格式、翻完再轉回去。
LEGACY_TO_MODERN = {".doc": ".docx", ".xls": ".xlsx", ".ppt": ".pptx"}


def is_supported(filename: str) -> bool:
    return (filename or "").lower().endswith(SUPPORTED_EXTS)


def should_translate(text: str) -> bool:
    """這段文字值得送去翻嗎？"""
    t = (text or "").strip()
    if len(t) < 1:
        return False
    return not _SKIP.match(t)


@dataclass
class TextUnit:
    """一段可翻譯的文字，以及它在檔案裡的位置。"""
    part: str                     # zip 裡的哪一個檔案
    index: int                    # 該檔案裡的第幾段
    text: str                     # 原文（同一段所有文字節點接起來）
    nodes: list = field(repr=False, default_factory=list)   # 對應的 XML 節點
    owners: dict = field(repr=False, default_factory=dict)  # 文字節點 → 所屬 run


def _localname(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


#: Word 的相容包裝：同一個圖形存兩份，`mc:Choice` 是新的（DrawingML）、
#: `mc:Fallback` 是舊的（VML）。內容一樣，只翻其中一份就好。
_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"


def _docx_skipped_paragraphs(root: ET.Element) -> set[int]:
    """哪些 `w:p` 不可以當成一段。

    兩類：
    1. **裡面還有別的 `w:p`** —— 那是包著文字方塊的外層容器，它的文字是
       所有子孫串起來的結果，翻了會被塞進第一個方塊裡。
    2. **`mc:Fallback` 底下的** —— 跟 `mc:Choice` 是同一份內容的兩種存法。
    """
    skip: set[int] = set()
    for para in root.iter(f"{{{_W}}}p"):
        for _inner in para.iter(f"{{{_W}}}p"):
            if _inner is not para:
                skip.add(id(para))
                break
    for fb in root.iter(f"{{{_MC}}}Fallback"):
        for para in fb.iter(f"{{{_W}}}p"):
            skip.add(id(para))
    return skip


def _iter_paragraph_nodes(root: ET.Element, kind: str):
    """回傳 [(段落元素, [文字節點, ...])]。"""
    out: list[tuple[ET.Element, list[ET.Element], dict]] = []
    if kind == "docx":
        # **文字方塊會讓同一段文字被收好幾次。** 一個含文字方塊的段落，
        # `para.iter()` 會把方塊裡的文字也收進來 —— 於是外層拿到「整頁
        # 串成一段」，方塊自己又各拿一次。寫回去時那一大段會被塞進**第一個
        # 文字方塊**裡（實測：12 頁的年報，第一個小標題方塊收到整頁 4,882 字
        # 的譯文），版面直接毀掉。
        #
        # 而且 Word 的 `mc:AlternateContent` 會把同一個方塊存兩份
        # （`mc:Choice` 走 DrawingML、`mc:Fallback` 走 VML）—— 兩份都翻就是
        # **兩倍的 LLM 費用**，而且兩份可能翻得不一樣，不同的閱讀器看到不同
        # 的內容。實測一份 12 頁的文件：44,900 字被算成 180,532 字（四倍）。
        skip = _docx_skipped_paragraphs(root)
        for para in root.iter(f"{{{_W}}}p"):
            if id(para) in skip:
                continue
            nodes = [n for n in para.iter(f"{{{_W}}}t")]
            if nodes:
                # 記下每個文字節點屬於哪個 run —— 寫進中文時要在 run 上指定
                # 東亞字型，否則 Word 會退到文件預設的東亞字型（實測是日文的
                # MS Mincho）：字形是日文的、行高也跟著變大，看起來就是
                # 「行距怎麼變了」。
                owner = {}
                for run in para.iter(f"{{{_W}}}r"):
                    for tn in run.iter(f"{{{_W}}}t"):
                        owner[id(tn)] = run
                out.append((para, nodes, owner))
    elif kind == "xlsx":
        # sharedStrings：一個 <si> 是一格的內容（可能被切成多個 <r><t>）
        for si in root.iter(f"{{{_XL}}}si"):
            nodes = [n for n in si.iter(f"{{{_XL}}}t")]
            if nodes:
                out.append((si, nodes, {}))
        # 直接寫在工作表裡的 inline string
        for isx in root.iter(f"{{{_XL}}}is"):
            nodes = [n for n in isx.iter(f"{{{_XL}}}t")]
            if nodes:
                out.append((isx, nodes, {}))
    elif kind == "pptx":
        # 簡報的文字在 DrawingML 裡：一個 <a:p> 是一段，切成多個 <a:r><a:t>
        for para in root.iter(f"{{{_A}}}p"):
            nodes = [n for n in para.iter(f"{{{_A}}}t")]
            if nodes:
                out.append((para, nodes, {}))
    else:  # odf
        for tag in ("p", "h"):
            for para in root.iter(f"{{{_TEXT}}}{tag}"):
                nodes = _odf_text_nodes(para)
                if nodes:
                    out.append((para, nodes, {}))
    return out


def _odf_text_nodes(para: ET.Element) -> list[ET.Element]:
    """ODF 的文字散在元素的 text/tail 上，這裡回傳「帶文字的元素」。

    直接回元素、稍後用 `.text` 存取 —— ODF 沒有 `<w:t>` 那種單純的文字節點。
    """
    nodes = []
    if (para.text or "").strip():
        nodes.append(para)
    for el in para.iter():
        if el is para:
            continue
        if _localname(el.tag) in ("s", "tab", "line-break"):
            continue
        if (el.text or "").strip():
            nodes.append(el)
    return nodes


def _node_text(node: ET.Element, kind: str) -> str:
    return node.text or ""


def _set_node_text(node: ET.Element, kind: str, value: str) -> None:
    node.text = value
    if kind in ("docx", "xlsx") and value != value.strip():
        # Word / Excel 預設會吃掉前後空白，要明講保留。**換行也算**：依行分組
        # 之後，組與組之間的換行是寫在後一組的**開頭**，沒有這個屬性那個換行
        # 就可能被吃掉 —— 兩行黏成一行，而且不會有任何錯誤。
        node.set(f"{{{_XML}}}space", "preserve")


def _kind_for(part: str, ext: str) -> str:
    if ext == ".docx":
        return "docx"
    if ext == ".xlsx":
        return "xlsx"
    if ext == ".pptx":
        return "pptx"
    return "odf"


def _parts_for(ext: str) -> re.Pattern:
    return {".docx": _DOCX_PARTS, ".xlsx": _XLSX_PARTS,
            ".pptx": _PPTX_PARTS, ".odt": _ODT_PARTS}.get(ext, _ODF_PARTS)



#: 目標語言 → 該用哪個東亞字型。**不設的話 Word 會退到文件預設的東亞字型**，
#: 而多數英文範本的預設是日文的 MS Mincho：字形是日文的（過 / 直 / 骨 寫法不同）、
#: 行高也比中文字型大，看起來就是「翻完行距變了」。
#: 挑的都是各平台常見、且該語言的正確字型。
_EAST_ASIAN_FONT = {
    "zh-TW": "Microsoft JhengHei", "zh": "Microsoft JhengHei",
    "zh-CN": "Microsoft YaHei",
    "ja": "Yu Gothic",
    "ko": "Malgun Gothic",
}
_CJK_RE = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")


def east_asian_font_for(target_lang: str) -> str:
    return _EAST_ASIAN_FONT.get(target_lang or "", "")


def _set_run_east_asian_font(run: ET.Element, font: str) -> None:
    """在 run 上指定東亞字型（`w:rPr/w:rFonts/@w:eastAsia`）。

    只補**東亞**那一格，不動 ascii / hAnsi —— 段落裡原本的英文、數字要維持
    原本的字型，那也是版面的一部分。
    """
    if not font:
        return
    rpr = run.find(f"{{{_W}}}rPr")
    if rpr is None:
        rpr = ET.Element(f"{{{_W}}}rPr")
        run.insert(0, rpr)      # rPr 一定要是 run 的第一個子元素
    fonts = rpr.find(f"{{{_W}}}rFonts")
    if fonts is None:
        fonts = ET.SubElement(rpr, f"{{{_W}}}rFonts")
        rpr.remove(fonts)
        rpr.insert(0, fonts)    # rFonts 要排在 rPr 的最前面
    fonts.set(f"{{{_W}}}eastAsia", font)


def _line_groups(nodes: list[ET.Element], kind: str
                 ) -> list[tuple[int, list[ET.Element]]]:
    """把一段文字依「行」切成幾組，回傳 [(這組有幾行, 節點清單), ...]。

    **為什麼要分組**：譯文若全部寫進第一個節點，整段就統一成第一個 run 的樣式
    —— 試算表常見的「說明文字 + 換行 + 紅色斜體的補充」翻完之後那行補充
    **會變成黑色正體**（使用者實測回報：「有些字顏色翻譯後失去了」）。格式沒有
    錯誤訊息、版面也沒跑掉，只是那個「這是新增要求」的紅字提示不見了。

    切點只落在**沒有任何節點跨過去**的換行處：那裡切開，每一行的譯文就能寫回
    它自己的 run，行層級的顏色 / 斜體 / 粗體都留得住。跨行的節點（一個 run 裡
    就含換行）併成同一組 —— 那種情形本來就無法分辨格式屬於哪一行。
    """
    texts = [_node_text(n, kind) for n in nodes]
    full = "".join(texts)
    n_lines = full.count("\n") + 1
    if n_lines == 1 or len(nodes) == 1:
        return [(n_lines, list(nodes))]

    # 每個換行字元的位置（第 i 個換行結束第 i 行）
    nl_pos = [i for i, ch in enumerate(full) if ch == "\n"]
    # 這個換行處可不可以切：擁有該換行字元的那個節點，不能同時含有它前後的字。
    # 兩種寫法都要認 —— Excel 多半把換行放在 run 的**結尾**（`<t>說明&#10;</t>`），
    # 別的產生器則會放在下一個 run 的**開頭**。只認一種的話，另一種檔案就整段
    # 併成一組、格式照樣被吃掉（而且完全看不出來）。
    splittable = [False] * len(nl_pos)
    starts_new = [False] * len(nl_pos)   # 該換行屬於「下一組」的第一個字
    starts: list[int] = []
    pos = 0
    for t in texts:
        starts.append(pos)
        pos += len(t)
    for bi, p_nl in enumerate(nl_pos):
        for ni, st in enumerate(starts):
            en = st + len(texts[ni])
            if st <= p_nl < en:
                if en == p_nl + 1:
                    splittable[bi] = True
                elif st == p_nl:
                    splittable[bi] = True
                    starts_new[bi] = True
                break

    # 依可切的換行處把「行」分組
    line_group: list[int] = []
    g = 0
    for i in range(n_lines):
        line_group.append(g)
        if i < len(splittable) and splittable[i]:
            g += 1
    n_groups = g + 1

    # 節點依「起點落在哪一行」歸到那一行的組
    buckets: list[list[ET.Element]] = [[] for _ in range(n_groups)]
    for ni, node in enumerate(nodes):
        st = starts[ni]
        # 節點以換行開頭而且那個換行是切點時，這個節點屬於**後面**那一組
        line = sum(1 for bi, p_nl in enumerate(nl_pos)
                   if p_nl < st or (p_nl == st and starts_new[bi]))
        buckets[line_group[min(line, n_lines - 1)]].append(node)

    counts = [0] * n_groups
    for gi in line_group:
        counts[gi] += 1

    # **分不到節點的組要併進隔壁，不可以留著也不可以整段放棄。**
    # 真實檔案很常見這種收尾：最後一個 run 只裝一個換行（`<r><rPr 紅色/><t>\n</t></r>`）
    # —— 那個換行會切出一個「空白行」的組，而它前後的節點都歸給別組，於是這一組
    # 一個節點都沒有。早期版本遇到這種就整段退回「全部寫進第一個節點」，結果就是
    # **那份客戶檔案的紅字還是變黑的**（使用者實測回報「有字顏色沒出來啊」）——
    # 修法明明在，卻被這條保險擋掉了。併進前一組就同時保住文字與其他組的格式。
    groups = [[counts[i], buckets[i]] for i in range(n_groups)]
    merged: list[list] = []
    for k, gnodes in groups:
        if not gnodes and merged:
            merged[-1][0] += k          # 併進前一組（那幾行接在前一組後面）
        elif not gnodes and not merged:
            groups_rest = None          # 第一組就是空的 → 留著，等下一組來收
            merged.append([k, gnodes])
        else:
            if merged and not merged[-1][1]:
                # 前面那組（開頭的空組）沒有節點 → 讓這一組一起收走
                k += merged.pop()[0]
            merged.append([k, gnodes])
    return [(k, g) for k, g in merged]


#: 試算表會把「上次看到哪裡」存進檔案裡（`sheetView/@topLeftCell`、凍結
#: 窗格的 `pane/@topLeftCell`、以及選取的儲存格）。這份文件的原稿停在
#: 第 338 列 —— 那裡什麼都沒有，於是**翻譯後的檔案一打開是一片空白**，
#: 要往上捲才看得到內容（使用者回報「乍看是空的」）。
#:
#: 這不是我們弄壞的（原稿本來就停在那裡），但我們交出去的是一份要給人
#: **打開來核對譯文**的新檔案，開在空白處等於看起來像失敗了。所以寫回
#: 檔案時把捲動位置歸零 —— 只動顯示狀態，凍結窗格、選取範圍的分割位置
#: 都照舊，儲存格內容一個位元都不變。
_XLSX_SHEET_PART = re.compile(r"^xl/worksheets/sheet\d+\.xml$")


def _col_name(n: int) -> str:
    """1 -> A、27 -> AA。"""
    name = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        name = chr(65 + rem) + name
    return name


def _reset_sheet_scroll(root: ET.Element) -> None:
    """把工作表的捲動位置移回內容的開頭。"""
    for view in root.iter(f"{{{_XL}}}sheetView"):
        panes = view.findall(f"{{{_XL}}}pane")
        x_split = y_split = 0
        frozen = False
        for pane in panes:
            try:
                x_split = int(float(pane.get("xSplit") or 0))
                y_split = int(float(pane.get("ySplit") or 0))
            except ValueError:
                x_split = y_split = 0
            frozen = (pane.get("state") or "").startswith("frozen")
            if not frozen:
                x_split = y_split = 0
            if pane.get("topLeftCell"):
                pane.set("topLeftCell",
                         f"{_col_name(x_split + 1)}{y_split + 1}")
        if view.get("topLeftCell"):
            view.set("topLeftCell", "A1")
        # 選取的儲存格也要跟著回來 —— 只把捲軸移回去，Excel 會為了顯示
        # 作用儲存格再捲回原處，等於沒改
        quadrant = {"topLeft": (0, 0), "topRight": (x_split, 0),
                    "bottomLeft": (0, y_split), "bottomRight": (x_split, y_split)}
        for sel in view.findall(f"{{{_XL}}}selection"):
            col, row = quadrant.get(sel.get("pane") or "topLeft", (0, 0))
            cell = f"{_col_name(col + 1)}{row + 1}"
            if sel.get("activeCell"):
                sel.set("activeCell", cell)
            if sel.get("sqref"):
                sel.set("sqref", cell)


#: ODF 試算表把同一件事存在 `settings.xml`（LibreOffice 存檔時才會寫）。
#: 那一份不在要翻譯的清單裡、是原封不動複製過去的，所以同樣會把「上次
#: 停在第幾列」帶到翻譯後的檔案。這幾個項目純粹是顯示狀態，歸零就是
#: 「從頭開始看」；分割 / 凍結的位置存在別的項目裡，不受影響。
_ODS_SCROLL_ITEMS = ("CursorPositionX", "CursorPositionY",
                     "PositionLeft", "PositionRight",
                     "PositionTop", "PositionBottom")
_ODS_SCROLL_RE = re.compile(
    r'(<config:config-item config:name="(?:' + "|".join(_ODS_SCROLL_ITEMS)
    + r')" config:type="int">)\d+(</config:config-item>)')


def _reset_ods_scroll(raw: bytes) -> bytes:
    """把 ODF 試算表的捲動位置歸零；改不動就原樣回傳。"""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw
    patched = _ODS_SCROLL_RE.sub(r"\g<1>0\g<2>", text)
    if patched == text:
        return raw
    return patched.encode("utf-8")


def extract_units(data: bytes, ext: str) -> tuple[list[TextUnit], dict]:
    """抽出所有可翻譯的段落。

    回傳 (units, state)；`state` 要原封不動交給 `rebuild()`。
    """
    ext = ext.lower()
    part_re = _parts_for(ext)
    units: list[TextUnit] = []
    trees: dict[str, ET.ElementTree] = {}
    # zip 炸彈：判斷集中在 `zip_guard`，全站一份
    from .zip_guard import open_zip
    with open_zip(data) as zf:
        names = zf.namelist()
        raw = {n: zf.read(n) for n in names}
    for name in names:
        if not part_re.match(name):
            continue
        try:
            root = _safe_fromstring(raw[name])
        except ET.ParseError:
            continue
        kind = _kind_for(name, ext)
        trees[name] = ET.ElementTree(root)
        for i, (_para, nodes, owner) in enumerate(
                _iter_paragraph_nodes(root, kind)):
            text = "".join(_node_text(n, kind) for n in nodes)
            if should_translate(text):
                units.append(TextUnit(part=name, index=i, text=text,
                                      nodes=nodes, owners=owner))
    return units, {"raw": raw, "names": names, "trees": trees, "ext": ext}


def _mirror_docx_fallback(root: ET.Element) -> None:
    """把 `mc:Choice` 裡的文字複製到同一組的 `mc:Fallback`。

    **兩邊的文字節點數量對不上就整組不動** —— 硬對會把 A 方塊的譯文寫進
    B 方塊，比留著原文更糟。
    """
    for alt in root.iter(f"{{{_MC}}}AlternateContent"):
        choice = alt.find(f"{{{_MC}}}Choice")
        fallback = alt.find(f"{{{_MC}}}Fallback")
        if choice is None or fallback is None:
            continue
        src = [n for n in choice.iter(f"{{{_W}}}t")]
        dst = [n for n in fallback.iter(f"{{{_W}}}t")]
        if not src or len(src) != len(dst):
            continue
        for a, b in zip(src, dst):
            b.text = a.text
            space = a.get(f"{{{_XML}}}space")
            if space:
                b.set(f"{{{_XML}}}space", space)


# ---------- 輸出 XML 時保住原本的命名空間 ----------
#
# **ElementTree 輸出時會把沒註冊的命名空間前綴改名（`x14ac` → `ns3`），並丟掉沒有
# 被用到的宣告**。對 XML 本身這不算錯，但 Office 有兩個地方是**用前綴的名字**指的：
#
# * `mc:Ignorable="x14ac xr xr2 xr3"`（Excel 工作表、Word 主文件都有）
# * `<mc:Choice Requires="wps">`（Word 的文字方塊）
#
# 前綴被改名或宣告被丟掉之後，那幾個名字就指向不存在的東西 —— 依相容性規格
# （ECMA-376 第 3 部）讀取端要報錯：**Excel 判定內容有問題、修復時把資料清掉**，
# 使用者看到的是一份空白的試算表。**LibreOffice 不理這些屬性**，所以用它畫的
# 預覽完全正常 —— 「預覽可以、下載後空白」（v1.16.9 客戶回報）。
#
# 這個洞從文件翻譯上線就在，一直沒被發現：我們手上所有的試算表樣本都是
# OxOffice / LibreOffice 存的，**沒有 `mc:Ignorable`**，測不出來。
#
# 做法：①用原檔自己的前綴輸出（整份文件裡出現過的宣告都算）②根元素上原本有、
# 輸出時被丟掉的宣告補回去 ③XML 宣告照原樣（`standalone="yes"`）。
# `ET._namespace_map` 是全行程共用的，改動期間鎖住、輸出完整份還原。

_DECL_RE = re.compile(rb'xmlns:([A-Za-z_][\w.-]*)\s*=\s*"([^"]*)"')
_XML_DECL_RE = re.compile(rb"^\s*<\?xml[^>]*\?>")
_SER_LOCK = threading.Lock()


def _root_start_tag(data: bytes) -> bytes:
    """根元素的開始標籤（跳過 XML 宣告、處理指令與註解）。"""
    i = 0
    while True:
        j = data.find(b"<", i)
        if j < 0:
            return b""
        if data.startswith(b"<!--", j):
            i = data.find(b"-->", j) + 3
            if i < 3:
                return b""
            continue
        if data[j + 1:j + 2] in (b"?", b"!"):
            i = data.find(b">", j) + 1
            if i <= 0:
                return b""
            continue
        k = data.find(b">", j)
        return data[j:k + 1] if k > j else b""


def _serialize(tree: ET.ElementTree, original: bytes) -> bytes:
    """把改過的 XML 輸出成 bytes，前綴與宣告照原檔（理由見上方說明）。"""
    # 整份文件出現過的宣告都當成「這個網址用這個前綴」—— 內層元素宣告的也算
    # （ElementTree 會把它們一律提到根元素上）。同一個網址第一次出現的前綴為準。
    decls = [(p.decode("utf-8", "replace"), u.decode("utf-8", "replace"))
             for p, u in _DECL_RE.findall(original)]
    all_prefixes = {p for p, _u in decls}
    prefix_of: dict[str, str] = {}
    taken: set[str] = set()
    for prefix, uri in decls:
        if prefix == "xml" or uri in prefix_of:
            continue
        if prefix in taken:
            # 同一個前綴在不同層指向兩個網址（XML 允許內層重新宣告）。提到根元素
            # 之後只能留一個，另一個換一個文件裡沒出現過的名字 —— 不然會輸出兩個
            # 同名的 `xmlns:` 宣告，整份檔案讀不進去。
            n = 2
            while f"{prefix}{n}" in all_prefixes or f"{prefix}{n}" in taken:
                n += 1
            prefix = f"{prefix}{n}"
        prefix_of[uri] = prefix
        taken.add(prefix)
    with _SER_LOCK:
        saved = dict(ET._namespace_map)
        try:
            wanted = set(prefix_of.values())
            # 同一個前綴不可以同時指向兩個網址（會輸出兩個同名宣告 = 壞掉的 XML）
            for uri in [u for u, p in ET._namespace_map.items()
                        if p in wanted and prefix_of.get(u) != p]:
                del ET._namespace_map[uri]
            ET._namespace_map.update(prefix_of)
            buf = io.BytesIO()
            tree.write(buf, encoding="UTF-8", xml_declaration=True)
        finally:
            ET._namespace_map.clear()
            ET._namespace_map.update(saved)
    out = buf.getvalue()

    # 根元素上原本有、輸出時被丟掉的宣告補回去（`mc:Ignorable` 常常列著文件裡
    # 沒用到的前綴，例如 `xr2 xr3` —— 它們一樣要有宣告）。
    ostart = _root_start_tag(out)
    if ostart:
        have = {p for p, _u in _DECL_RE.findall(ostart)}
        missing = [(p, u) for p, u in _DECL_RE.findall(_root_start_tag(original))
                   if p not in have and p != b"xml"]
        if missing:
            add = b"".join(b' xmlns:' + p + b'="' + u + b'"' for p, u in missing)
            end = len(ostart) - (2 if ostart.endswith(b"/>") else 1)
            out = out.replace(ostart, ostart[:end] + add + ostart[end:], 1)

    # XML 宣告照原樣 —— 只在原檔也是 UTF-8（或沒寫編碼）時，我們輸出的就是 UTF-8。
    m1, m2 = _XML_DECL_RE.match(original), _XML_DECL_RE.match(out)
    if m1 and m2:
        decl = m1.group(0).strip()
        enc = re.search(rb'encoding\s*=\s*["\']([^"\']+)', decl)
        if enc is None or enc.group(1).lower().replace(b"-", b"") == b"utf8":
            out = decl + out[m2.end():]
    return out


def rebuild(state: dict, translations: dict[int, str], units: list[TextUnit],
            target_lang: str = "") -> bytes:
    """把譯文寫回原檔，回傳新的檔案內容。

    `translations` 是 {units 的索引: 譯文}；沒有譯文的段落保持原文。
    給了 `target_lang` 時，寫進東亞文字的 run 會一併指定對應的東亞字型
    （見 `_EAST_ASIAN_FONT`）。
    """
    ext = state["ext"]
    ea_font = east_asian_font_for(target_lang)
    for idx, unit in enumerate(units):
        new = translations.get(idx)
        if new is None or new == unit.text:
            continue
        kind = _kind_for(unit.part, ext)
        groups = _line_groups(unit.nodes, kind)
        lines = new.split("\n")
        if sum(k for k, _ in groups) != len(lines) or any(not g for _, g in groups):
            # 行數對不上（模型自己在譯文裡塞了換行）→ 退回「全部寫進第一個節點」。
            # **不可以硬湊** —— 錯開一行就把 A 行的譯文套上 B 行的格式。
            # （分不到節點的組已經在 `_line_groups` 併進隔壁了，這裡是最後一道保險。）
            groups = [(len(lines), list(unit.nodes))]
        at = 0
        for k, gnodes in groups:
            chunk = "\n".join(lines[at:at + k])
            at += k
            # 組與組之間的換行由「後一組」帶著 —— 前一組的節點會被清空，
            # 分隔的換行字元本來就在那裡面
            if at - k > 0:
                chunk = "\n" + chunk
            _set_node_text(gnodes[0], kind, chunk)
            if kind == "docx" and ea_font and _CJK_RE.search(chunk):
                run = unit.owners.get(id(gnodes[0]))
                if run is not None:
                    _set_run_east_asian_font(run, ea_font)
            for n in gnodes[1:]:
                _set_node_text(n, kind, "")

    # 把譯文鏡射到 `mc:Fallback`。我們只翻 `mc:Choice`（同一個文字方塊的兩種
    # 存法），不鏡射的話交出去的檔案會**藏著一份完整的原文**：新版 Word 與
    # LibreOffice 看的是 Choice、顯示譯文，但用 VML 那條路的閱讀器會看到英文，
    # 全文搜尋與字數統計也會把兩份都算進去。
    if ext == ".docx":
        for tree in state["trees"].values():
            _mirror_docx_fallback(tree.getroot())

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in state["names"]:
            tree = state["trees"].get(name)
            if tree is not None and _XLSX_SHEET_PART.match(name):
                _reset_sheet_scroll(tree.getroot())
            if tree is not None:
                # **不可以直接 `tree.write()`** —— 前綴會被改名、宣告會被丟掉，
                # Excel / Word 會把檔案當成毀損（見 `_serialize` 上方的說明）。
                payload = _serialize(tree, state["raw"][name])
            else:
                payload = state["raw"][name]
                if ext == ".ods" and name == "settings.xml":
                    payload = _reset_ods_scroll(payload)
            # mimetype 必須是第一個且不壓縮，否則 ODF 讀不進去
            if name == "mimetype":
                zf.writestr(name, payload, zipfile.ZIP_STORED)
            else:
                zf.writestr(name, payload)
    return out.getvalue()


def register_namespaces() -> None:
    """保留原本的命名空間前綴，免得寫回去變成 ns0: 這種。"""
    ET.register_namespace("w", _W)
    ET.register_namespace("", _XL)
    ET.register_namespace("text", _TEXT)
    ET.register_namespace("a", _A)


register_namespaces()
