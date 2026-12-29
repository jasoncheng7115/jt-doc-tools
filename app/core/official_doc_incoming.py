"""收到的電子公文（從公文電子交換系統下載的那一包）→ 看得懂的內容、附件檢查、可以列印的 PDF。

規範：〈文書及檔案管理電腦化作業規範〉（109 年 12 月）第十四點與附錄 2 圖 2-8「傳遞交換（收文）流程」——
收文之後要檢查附件有沒有缺、格式合不合，列印時加頁碼、騎縫標識與「電子公文交換戳記」。

**這支不連交換中心，也不驗證真偽。** 雜湊值與簽章在信封檔裡，由交換系統（WebjAgent / jAgent）驗過才放行，
下載出來的包裡沒有；所以畫面只能說「附件齊不齊、格式對不對」，**不可以說「已驗證」**。
確認收文與退文同樣只有交換系統送得出去。

兩種格式都讀：現行的（本文是 `.di`）與修正草案的（本文是 PDF，在 `official_doc_incoming_pdf`）。

讀別人的檔案，解析器跟 `official_doc_di.read` 一樣保守：不載外部 DTD、不連網路、不展開實體。
"""
from __future__ import annotations

import hashlib
import io
import re
import unicodedata
import zipfile
from typing import Optional

from . import official_doc_di as di
from . import zip_guard

#: 現行規範以 10 MB 為原則，修正草案放寬到 100 MB
MAX_TOTAL = 100 * 1024 * 1024
MAX_FILES = 60

#: 對外行文的文別。簽、便簽、會核單是機關內部的，不會出現在收文裡
KINDS = ("函", "令", "公告", "開會通知單", "會勘通知單")
_NOT_ATTACHMENT = (".di", ".sw", ".dm")
_RISKY = (".exe", ".com", ".scr", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".jse", ".wsf", ".hta",
          ".msi", ".lnk", ".jar", ".dll", ".pif", ".reg", ".iso", ".img", ".html", ".htm", ".svg")

#: 文書訊息代碼（附錄 6 表 6-16）
DM_CODES = di.DM_CODES

ERRORS = {
    "no_di": "找不到公文本文（.di，或 PDF 與 .sw）。請上傳從公文電子交換系統下載的整包 zip，或把本文與附件一起選取。",
    "no_body": "交換表單寫的公文本文「{0}」不在這一包裡，請在交換系統重新下載。",
    "sealed": "這是加密的密件公文（.so），要用機關憑證在公文電子交換系統解密，這裡讀不到內容。",
    "many_di": "裡面有 {0} 份公文本文（.di），請一次上傳一份公文。",
    "too_many": "檔案超過 {0} 個。",
    "too_big": "解開後超過 {0} MB。",
    "bad_zip": "壓縮檔讀不開（毀損、加密，或解開後大得不合理）。",
    "not_xml": "公文本文讀不出內容：不是 XML，或檔案已經毀損。",
    "kind": "這是「{0}」；收文只支援函、令、公告、開會通知單與會勘通知單。",
}

NOTES = {
    "missing": "公文列出的附件「{0}」不在這一包裡。請向發文機關確認，或在交換系統重新下載。",
    "mismatch": "「{0}」的內容跟副檔名不符，請先確認來源再開啟。",
    "risky": "「{0}」是可以執行程式的檔案類型，不是公文附件常用的格式，請先確認來源再開啟。",
    "extra": "「{0}」在這一包裡，但公文沒有列出這個附件。",
    "empty": "「{0}」是空的檔案。",
    "dm": "發文機關註明：{0}。",
    "dm_note": "發文機關註明：{0}（{1}）。",
    "text_attachment": "公文寫了附件「{0}」，但沒有附上電子檔，可能另外寄送。",
    "body_name": "交換表單寫的本文檔名是「{0}」，跟這一包裡的「{1}」不同，請核對內容。",
    "no_text": "公文本文是掃描影像，讀不出文字；下面只列出交換表單上的資料，內容請看 PDF。",
    "encrypted": "這份公文標示密等「{0}」，請依機關的保密規定處理。",
}


class IncomingError(ValueError):
    def __init__(self, code: str, *params):
        self.code, self.params = code, [str(p) for p in params]
        super().__init__(ERRORS[code].format(*self.params))


def _entry_name(info: zipfile.ZipInfo) -> str:
    """壓縮檔裡的檔名：沒有標 UTF-8 的多半是 Big5（Windows 的壓縮工具）。"""
    name = info.filename
    if not info.flag_bits & 0x800:
        try:
            name = name.encode("cp437").decode("cp950")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return _base(name)


def _base(name: str) -> str:
    out = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    return re.sub(r"[\x00-\x1f\x7f]", "", out).strip()[:200]


def _key(name: str) -> str:
    return unicodedata.normalize("NFC", _base(name)).casefold()


def unpack(uploads: list[tuple[str, bytes]]) -> list[tuple[str, bytes]]:
    """上傳的檔案 → 這份公文的所有檔案。只有一個 zip 時解開它；附件裡的 zip 不再往下解。"""
    uploads = [(_base(n), d) for n, d in uploads]
    if len(uploads) == 1 and uploads[0][1][:4] == b"PK\x03\x04" \
            and uploads[0][0].lower().endswith(".zip"):
        out: list[tuple[str, bytes]] = []
        left = MAX_TOTAL
        try:
            with zipfile.ZipFile(io.BytesIO(uploads[0][1])) as zf:
                zip_guard.check(zf)
                infos = [i for i in zf.infolist() if not i.is_dir()
                         and not i.filename.startswith("__MACOSX/")
                         and not _base(i.filename).startswith("._")]
                if len(infos) > MAX_FILES:
                    raise IncomingError("too_many", MAX_FILES)
                for info in infos:
                    with zf.open(info) as f:
                        data = f.read(left + 1)
                    left -= len(data)
                    if left < 0:
                        raise IncomingError("too_big", MAX_TOTAL // 1048576)
                    out.append((_entry_name(info), data))
        except IncomingError:
            raise
        except (zipfile.BadZipFile, zip_guard.ZipBombError, OSError, RuntimeError,
                NotImplementedError, EOFError, ValueError):
            raise IncomingError("bad_zip") from None
        except Exception as e:  # zlib.error / LZMAError 不是上面任何一個的子類別
            if type(e).__name__ in ("error", "LZMAError"):
                raise IncomingError("bad_zip") from None
            raise
        return out
    if len(uploads) > MAX_FILES:
        raise IncomingError("too_many", MAX_FILES)
    if sum(len(d) for _n, d in uploads) > MAX_TOTAL:
        raise IncomingError("too_big", MAX_TOTAL // 1048576)
    return uploads


def _parse(data: bytes):
    from lxml import etree
    if len(data) > di.READ_MAX_BYTES:
        raise IncomingError("not_xml")
    parser = etree.XMLParser(load_dtd=False, no_network=True, resolve_entities=False,
                             dtd_validation=False, huge_tree=False,
                             remove_comments=True, remove_pis=True)
    try:
        root = etree.fromstring(di.uri_safe(di._as_utf8(data)), parser)
    except (etree.XMLSyntaxError, ValueError):       # DiReadError 是 ValueError
        raise IncomingError("not_xml") from None
    if root is None or not isinstance(root.tag, str):
        raise IncomingError("not_xml")
    return root


def _entities(root) -> dict[str, str]:
    """內部子集宣告的外部檔案：`{實體名稱: 檔名}`。只看宣告，不讀取任何東西。"""
    dtd = root.getroottree().docinfo.internalDTD
    out: dict[str, str] = {}
    if dtd is None:
        return out
    for e in dtd.iterentities():
        url = getattr(e, "system_url", None)
        if e.name and url:
            out[e.name] = _base(di.system_name(url))
    return out


#: 副檔名 → 開頭的位元組。沒列的副檔名不判斷
_OLE = b"\xd0\xcf\x11\xe0"
_MAGIC = {
    ".pdf": (b"%PDF",), ".jpg": (b"\xff\xd8\xff",), ".jpeg": (b"\xff\xd8\xff",),
    ".png": (b"\x89PNG",), ".gif": (b"GIF8",), ".tif": (b"II*\x00", b"MM\x00*"),
    ".tiff": (b"II*\x00", b"MM\x00*"), ".zip": (b"PK",),
    ".odt": (b"PK",), ".ods": (b"PK",), ".odp": (b"PK",), ".odg": (b"PK",),
    # 有密碼的 docx / xlsx / pptx 外層是 OLE；.doc / .xls 常常其實是 RTF、HTML 或新格式
    ".docx": (b"PK", _OLE), ".xlsx": (b"PK", _OLE), ".pptx": (b"PK", _OLE),
    ".doc": (_OLE, b"{\\rtf", b"PK"), ".xls": (_OLE, b"PK"), ".ppt": (_OLE, b"PK"),
}


def _ext(name: str) -> str:
    return ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""


def _file_status(name: str, data: bytes) -> str:
    if not data:
        return "empty"
    if _ext(name) in _RISKY or data[:2] == b"MZ" or data[:4] == b"\x7fELF":
        return "risky"
    magic = _MAGIC.get(_ext(name))
    if magic:
        head = data[:1024] if _ext(name) == ".pdf" else data[:8]     # PDF 前面常有幾個雜訊位元組
        if not (any(m in head for m in magic) if _ext(name) == ".pdf" else head.startswith(magic)):
            return "mismatch"
    return "ok"


def check_attachments(listed: list[str], files: list[tuple[str, bytes]], notes: list) -> list[dict]:
    """公文列出的檔名 × 這一包實際有的檔案（不含本文）。有問題的順便寫進 `notes`。"""
    by_key = {_key(n): (n, d) for n, d in files}
    rows, seen = [], set()
    for name in listed:
        k = _key(name)
        if not k or k in seen or _ext(name) in _NOT_ATTACHMENT:
            continue
        seen.add(k)
        got = by_key.get(k)
        rows.append({"name": got[0] if got else name, "size": len(got[1]) if got else 0,
                     "status": _file_status(*got) if got else "missing"})
    for name, data in files:
        k = _key(name)
        if k in seen or _ext(name) in _NOT_ATTACHMENT:
            continue
        seen.add(k)
        st = _file_status(name, data)
        rows.append({"name": name, "size": len(data), "status": st if st != "ok" else "extra"})
    for r in rows:
        if r["status"] != "ok":
            notes.append({"code": r["status"], "args": [r["name"]]})
    return rows


def _attachments(root, ents: dict, files: list[tuple[str, bytes]], di_name: str,
                 notes: list) -> list[dict]:
    """公文宣告的附件 × 這一包實際有的檔案。`status`：ok / missing / mismatch / risky / empty / extra。"""
    listed: list[str] = []
    for el in root.iter("附件檔名"):
        for ref in (el.get("附件名") or "").split():
            listed.append(ents.get(ref, ref))
    # 只在標題宣告、本文沒有參照的也算（有些系統這樣寫）；.sw / .dm 不是附件
    listed += [n for n in ents.values() if n not in listed]
    pres = _key(_presentation_name(di_name))
    rows = check_attachments(listed, [(n, d) for n, d in files if _key(n) != pres], notes)
    if not rows:
        text = di._read_text(root.find("附件/文字"))
        if text and not re.fullmatch(r"(無|如文|如主旨|如說明\S{0,6}|[-－])[。.]?", text):
            notes.append({"code": "text_attachment", "args": [text[:80]]})
    return rows


def _presentation_name(di_name: str) -> str:
    """本文呈現檔的檔名（規範第十五點（九）2）：`abc.di` → `abc_di.pdf`。"""
    return (di_name[:-3] if di_name.lower().endswith(".di") else di_name) + "_di.pdf"


def _message(files: list[tuple[str, bytes]], notes: list) -> None:
    """文書訊息檔（.dm）：修正重發、錯發、測試…要第一眼就看到。讀不懂的略過。"""
    for name, data in files:
        if _ext(name) != ".dm":
            continue
        try:
            root = _parse(data)
        except IncomingError:
            continue
        for e in root.iter():                     # 修正草案的 .dm 多了命名空間
            if isinstance(e.tag, str) and "}" in e.tag:
                e.tag = e.tag.rsplit("}", 1)[-1]
        el = root.find("文書訊息代碼")
        code = ((el.get("代碼") if el is not None else "") or "1").strip()
        label = DM_CODES.get(code)
        if not label:
            continue
        memo = di._read_text(root.find("訊息備註"))[:200]
        notes.insert(0, {"code": "dm_note", "args": [label, memo]} if memo
                     else {"code": "dm", "args": [label]})


def _date_of(el) -> str:
    return "".join(di._read_text(el.find(t)) for t in ("年月日",)) if el is not None else ""


def _when(el) -> str:
    """開會時間 / 會勘時間：年月日（星期）時分。"""
    day, week, hm = (di._read_text(el.find(t)) for t in ("年月日", "星期", "時分"))
    week = week.removeprefix("星期")
    return f"{day}{f'（星期{week}）' if week else ''}{hm}"


def _doc_no(root) -> str:
    el = root.find("發文字號")
    if el is None:
        return ""
    whole = di._read_text(el.find("文字"))
    if whole:
        return whole
    word = di._read_text(el.find("字"))
    year, serial, branch = (di._read_text(el.find("文號/" + t)) for t in ("年度", "流水號", "支號"))
    if not (year or serial):
        return word
    return f"{word}第{year}{serial}{'-' + branch if branch else ''}號"


def _lines(root, kind: str) -> tuple[list[str], dict]:
    """公文內容 → 逐行文字（跟公文撰擬的草稿同一種寫法，匯出同一套版面）與重點欄位。"""
    t = di._read_text
    sender = root.find("發文機關")
    org = (t(sender.find("全銜")) or t(sender.find("單位名"))) if sender is not None else ""
    title_kind = kind
    for tag in ("函類別", "令類別"):
        el = root.find(tag)
        if el is not None:
            title_kind = (el.get("代碼") or t(el) or kind).strip() or kind
    receiver = "、".join(di._who(root.find("受文者")))
    speed_el = root.find("速別")
    speed = ((speed_el.get("代碼") or "") if speed_el is not None else "").strip()
    sec = root.find("密等及解密條件或保密期限")
    level = cond = ""
    if sec is not None:
        lv = sec.find("密等")
        level = ((lv.get("代碼") or t(lv)) if lv is not None else "").strip()
        cond = t(sec.find("解密條件或保密期限"))
    date, no = _date_of(root.find("發文日期")), _doc_no(root)
    subject = t(root.find("主旨/文字")) or t(root.find("開會事由/文字")) or t(root.find("會勘事由/文字"))
    out = ["檔　　號：", "保存年限：", f"{org}　{title_kind}"]
    address = t(root.find("地址"))
    if address:
        out.append(f"地址：{address}")
    out += [v for v in (t(e) for e in root.findall("聯絡方式")) if v]
    if root.find("受文者") is not None:
        out.append(f"受文者：{receiver}")
    out += [f"發文日期：{date}", f"發文字號：{no}"]
    if speed:
        out.append(f"速別：{speed}")
    if sec is not None:
        out.append("密等及解密條件或保密期限：" + "　".join(x for x in (level, cond) if x))
    att = t(root.find("附件/文字"))
    if root.find("附件") is not None:
        out.append(f"附件：{att}")
    times = [w for tag in ("開會時間", "會勘時間") for w in map(_when, root.findall(tag)) if w]
    place = t(root.find("開會地點/文字")) or t(root.find("會勘地點/文字"))
    if kind in ("開會通知單", "會勘通知單"):
        verb = kind[:2]
        out += [f"{verb}事由：{subject}", f"{verb}時間：{'；'.join(times)}", f"{verb}地點：{place}",
                f"主持人：{'、'.join(di._who(root.find('主持人')))}"]
        contact = root.find("聯絡人及電話")
        if contact is not None:
            out.append("聯絡人及電話：" + "　".join(v for v in (t(c) for c in contact) if v))
        out.append(f"出席者：{'、'.join(di._who(root.find('出席者')))}")
        if root.find("列席者") is not None:
            out.append(f"列席者：{'、'.join(di._who(root.find('列席者')))}")
    else:
        out.append(f"主旨：{subject}")
    out += di._para_lines(root, [])
    if root.find("正本") is not None:
        out.append(f"正本：{'、'.join(di._who(root.find('正本')))}")
    if root.find("副本") is not None:
        out.append(f"副本：{'、'.join(di._who(root.find('副本')))}")
    memo = root.find("備註")
    if memo is not None:
        body = di._para_lines(memo, [])
        if body and not body[0].startswith("備註"):
            body[0] = "備註：" + body[0]
        out += body
    out += [v for v in (t(e) for e in root.findall("署名")) if v]
    fields = {"title_line": f"{org}　{title_kind}", "kind": title_kind, "org": org, "org_code": di._code_of(sender), "receiver": receiver,
              "date": date, "doc_no": no, "speed": speed, "secrecy": level, "subject": subject,
              "when": "；".join(times), "place": place, "attachment_text": att}
    return out, fields


def read(uploads: list[tuple[str, bytes]]) -> dict:
    """整包 → `{fields, text, attachments, notes, presentation, files}`；讀不了丟 `IncomingError`。

    `files` 是解開後的 `[(檔名, 內容)]`，`presentation` 是本文呈現檔的檔名（沒有就空字串）。"""
    files = unpack(uploads)
    dis = [(n, d) for n, d in files if _ext(n) == ".di"]
    if not dis:                      # 有些系統存成 .xml：看根元素，不看副檔名
        for n, d in files:
            if _ext(n) != ".xml":
                continue
            try:
                if _parse(d).tag in KINDS:
                    dis.append((n, d))
            except IncomingError:
                continue
    if not dis:
        from . import official_doc_incoming_pdf as v2
        form = v2.find_form(files)
        if form:
            return v2.read(files, form)
        if any(_ext(n) == ".so" for n, _d in files):
            raise IncomingError("sealed")
        raise IncomingError("no_di")
    if len(dis) > 1:
        raise IncomingError("many_di", len(dis))
    name, data = dis[0]
    root = _parse(data)
    if root.tag not in KINDS:
        raise IncomingError("kind", di._clean(root.tag)[:20] or "?")
    lines, fields = _lines(root, root.tag)
    notes: list[dict] = []
    rest = [(n, d) for n, d in files if n != name]
    rows = _attachments(root, _entities(root), rest, name, notes)
    if fields["secrecy"] and fields["secrecy"] != "普通":
        notes.insert(0, {"code": "encrypted", "args": [fields["secrecy"]]})
    _message(files, notes)
    pres = next((n for n, d in rest if _key(n) == _key(_presentation_name(name))
                 and b"%PDF" in d[:1024]), "")
    return {"format": "di", "fields": fields, "text": "\n".join(lines), "attachments": rows, "notes": notes,
            "presentation": pres, "di_name": name, "files": files,
            "digest": hashlib.sha256(data).hexdigest()}


# ------------------------------------------------------------------ 列印用的 PDF
#
# 規範第十四點（二十二）：加印頁碼、騎縫標識，文末載明「電子公文交換戳記」。騎縫標識每兩頁之間一次、
# 切開後分別印在相鄰兩頁，角度與位置隨機；只有一頁不印。校對字組由公文內容算出來，
# 同一份公文每次列印都一樣 —— 它用來對紙本各頁是不是同一份，**不是**真偽驗證。

STAMP_TEXT = "電子公文交換戳記"
#: 新格式的本文 PDF 由發文機關加好頁碼與騎縫標識，交換戳記也取消了；收文方只加收文時間
RECEIVED_TEXT = "電子收文"


def check_code(digest: str, page: int) -> str:
    return hashlib.sha256(f"jtdt-seam:{digest}:{page}".encode()).hexdigest()[:8].upper()


def printable(pdf: bytes, digest: str, *, stamp_lines: Optional[list[str]] = None,
              page_numbers: bool = True, seam: bool = True, stamp_title: str = STAMP_TEXT) -> bytes:
    """加上頁碼、騎縫標識、戳記。頁面先正規化（`/Rotate` 歸零），座標才不會落錯位置。"""
    import secrets

    import fitz
    from PIL import Image

    from ..tools.pdf_seam_stamp import stamp_source

    src = fitz.open(stream=pdf, filetype="pdf")
    out = fitz.open()
    try:
        for i, p in enumerate(src):
            page = out.new_page(width=p.rect.width, height=p.rect.height)
            page.show_pdf_page(page.rect, src, i)
        n = out.page_count
        for i, page in enumerate(out):
            w, h = page.rect.width, page.rect.height
            if page_numbers:
                _text_image(page, f"第 {i + 1} 頁，共 {n} 頁", fitz.Point(w / 2, h - 20), 9)
            if not seam or i + 1 >= n:
                continue
            png = stamp_source.generate(f"騎縫 {check_code(digest, i + 1)}", shape="rect")
            img = Image.open(io.BytesIO(png)).convert("RGBA")
            img = img.rotate(secrets.randbelow(41) - 20, expand=True, resample=Image.BICUBIC)
            nxt = out[i + 1]
            top = 0.25 + secrets.randbelow(500) / 1000
            full_w = 110.0
            full_h = full_w * img.height / img.width
            half = img.width // 2
            for target, box in ((page, (0, 0, half, img.height)),
                                (nxt, (half, 0, img.width, img.height))):
                buf = io.BytesIO()
                img.crop(box).save(buf, "PNG")
                tw, th = target.rect.width, target.rect.height
                y = min(th * top, th - full_h - 30)
                x = tw - full_w / 2 if target is page else 0
                target.insert_image(fitz.Rect(x, y, x + full_w / 2, y + full_h),
                                    stream=buf.getvalue(), overlay=True)
        if stamp_lines is not None:
            last = out[-1]
            w, h = last.rect.width, last.rect.height
            for k, line in enumerate([stamp_title, *stamp_lines][::-1]):
                _text_image(last, line, fitz.Point(w - 40, h - 36 - k * 12), 8, right=True)
        out.subset_fonts()                  # 只留用到的字，不然每份多 2 MB
        return out.tobytes(garbage=3, deflate=True)
    finally:
        out.close()
        src.close()


def build_pdf(meta: dict, presentation: Optional[bytes], *, marks: bool, received_at: float) -> bytes:
    """可以列印的 PDF（`meta` 是 `read()` 的結果或存下來的那幾欄）。

    現行格式加頁碼、騎縫標識與交換戳記；修正草案的格式**發文機關已經加好了**，只加收文時間。"""
    import time

    from . import official_doc_odt as odt
    f = meta["fields"]
    if presentation is not None:
        pdf = presentation
    else:
        pdf, _mt = odt.export(meta["text"], "pdf", title=f["subject"][:40], draft_mark=False,
                              extras=odt.PageExtras(title_line=f["title_line"]))
    if not marks:
        return pdf
    source = "　".join(x for x in (f["org"], f["doc_no"]) if x)

    def when(t: float) -> str:
        return time.strftime("%Y/%m/%d %H:%M", time.localtime(t))

    if meta.get("format") == "pdf":
        return printable(pdf, meta["digest"], page_numbers=False, seam=False, stamp_title=RECEIVED_TEXT,
                         stamp_lines=[source, f"收文時間：{when(received_at)}"])
    return printable(pdf, meta["digest"], stamp_lines=[source, f"列印時間：{when(time.time())}"])


def _text_image(page, text: str, at, size: float, *, right: bool = False) -> None:
    """一行字畫在 `at`（置中或靠右），背後墊白底 —— 蓋在既有內容上也讀得到。"""
    import fitz
    font = _cjk_font()
    width = font.text_length(text, fontsize=size)
    x = at.x - width if right else at.x - width / 2
    page.draw_rect(fitz.Rect(x - 2, at.y - size, x + width + 2, at.y + size * 0.3),
                   color=None, fill=(1, 1, 1), overlay=True)
    tw = fitz.TextWriter(page.rect)
    tw.append(fitz.Point(x, at.y), text, font=font, fontsize=size)
    tw.write_text(page, overlay=True)


def _cjk_font():
    import fitz
    return fitz.Font("cjk")
