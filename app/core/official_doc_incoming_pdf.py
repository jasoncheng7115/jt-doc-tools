"""收到的電子公文，新格式：沒有 `.di`，本文就是 PDF，機關、文號、主旨等資料在新的交換表單（`.sw`）。

依〈文書及檔案管理電腦化作業規範〉修正草案（115 年 4 月 28 日版）與檔案局同時公布的範例檔。
**還是草案**：欄位以範例檔與欄位定義表為準，讀取時放寬（少一欄、檔名對不上都照樣讀），不拿 XSD 擋人。

回傳的形狀跟舊格式（`official_doc_incoming.read`）完全一樣，多一個 `format: "pdf"`。
"""
from __future__ import annotations

import hashlib
import re
from typing import Optional

from . import official_doc_di as di
from . import official_doc_incoming as inc

#: 代碼清冊（草案附錄 4）。表單裡只有代碼，畫面要顯示名稱
DOC_KINDS = {"1": "令", "2": "函", "3": "公告", "4": "開會通知單", "5": "簽", "6": "簽稿會核單",
             "7": "會銜公文會辦單", "8": "公文時效統計", "9": "呈", "A": "咨", "B": "會勘通知單", "C": "便簽",
             "Z": "其他"}
LETTER_KINDS = {"1": "函", "2": "書函", "3": "交辦案件通知單", "4": "交議案件通知單", "5": "催辦案件通知單",
                "6": "移文單", "7": "機密文書機密等級變更或註銷建議單", "8": "機密文書機密等級變更或註銷通知單",
                "9": "執行命令", "A": "獎懲建議函", "B": "派免建議函"}
ORDER_KINDS = {"1": "令", "2": "獎懲令", "3": "派免令"}
OTHER_KINDS = {"1": "公務電話紀錄", "2": "手令或手諭", "3": "報告", "4": "箋函", "5": "聘書", "6": "證明書",
               "7": "證書或執照", "8": "契約書", "9": "提案", "A": "紀錄", "B": "節略", "C": "說帖", "D": "代電",
               "E": "原本", "F": "判決書", "G": "起訴書", "H": "處分書", "I": "定型化表單"}
SPEEDS = {"1": "普通件", "2": "速件", "3": "最速件"}
SECRECY = {"1": "普通", "2": "密"}
COPIES = {"1": "正本", "2": "副本"}

#: 本文檔名：機關代碼 10＋單位代碼 7（可省）＋時間與流水號 13
_BODY_NAME = re.compile(r"[A-Z0-9]{10}(U[A-Z0-9]{6})?\d{13}\.pdf", re.I)
_ATTACH_NAME = re.compile(r"\S.*?\.[A-Za-z0-9_]+(?=\s|$)", re.S)
MAX_TEXT = 60000
MAX_PAGES = 200


def _plain(root):
    """拿掉命名空間，後面照名稱找就好。"""
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.rsplit("}", 1)[-1]
    return root


def find_form(files: list[tuple[str, bytes]]):
    """新格式的交換表單 → `(檔名, 根元素)`；沒有就 None。舊的 `.sw` 沒有「公文簡易內容」，不會認錯。"""
    for name, data in files:
        if inc._ext(name) not in (".sw", ".xml"):
            continue
        try:
            root = _plain(inc._parse(data))
        except inc.IncomingError:
            continue
        if root.tag == "交換表單" and root.find("公文簡易內容") is not None:
            return name, root
    return None


def _code(el) -> str:
    return ((el.get("代碼") or "") if el is not None else "").strip()


def _named(el, table: dict) -> str:
    """代碼 → 名稱。114 年 10 月的草案直接寫文字，照樣收。"""
    code = _code(el)
    return table.get(code, "" if re.fullmatch(r"[0-9A-Za-z]?", code) else code)


def _kind(info) -> tuple[str, str]:
    """→（畫面上的文別, 公文類別）。"""
    el = info.find("文別")
    if el is None:
        return "", ""
    main = _named(el.find("公文類別"), DOC_KINDS) or _named(el, {})
    for tag, table in (("函類別", LETTER_KINDS), ("令類別", ORDER_KINDS), ("其他類別", OTHER_KINDS)):
        sub = _named(el.find(tag), table)
        if sub:
            return sub, main or sub
    return main, main


def _date(v: str) -> str:
    """`1150223` → `中華民國115年2月23日`；已經是文字的照抄。"""
    m = re.fullmatch(r"(\d{3})(\d{2})(\d{2})", v)
    return f"中華民國{int(m[1])}年{int(m[2])}月{int(m[3])}日" if m else v


def _doc_no(info) -> str:
    t = di._read_text
    word, no = t(info.find("發文字號/字")), info.find("發文字號/文號")
    if no is None:
        return word
    num = t(no)
    if len(no):                                  # 分成年度、流水號、支號的寫法
        year, serial, branch = (t(no.find(x)) for x in ("年度", "流水號", "支號"))
        num = f"{year}{serial}{branch}"
    m = re.fullmatch(r"(\d{10})([0-9A-Za-z]?)", num)
    if m:
        num = m[1] + (f"-{m[2]}" if m[2] else "")
    return f"{word}第{num}號" if num else word


def _recipients(root) -> list[dict]:
    """交換對象：一個元素裡可以連續放好幾組（全銜、機關代碼、單位代碼、含附件、本別）。"""
    out: list[dict] = []
    for box in root.findall("交換對象"):
        cur: Optional[dict] = None
        for el in box:
            text = di._read_text(el)
            if el.tag == "全銜":
                cur = {"name": text[:150], "code": "", "copy": "", "with_attachments": True}
                out.append(cur)
            elif cur is None:
                continue
            elif el.tag == "機關代碼":
                cur["code"] = text[:20]
            elif el.tag == "含附件":
                cur["with_attachments"] = text != "不含附件"
            elif el.tag == "本別":
                cur["copy"] = _named(el, COPIES) or _named(el.find("收發處理本別"), COPIES)
    return out


def attachment_names(raw: str, actual: list[str]) -> list[str]:
    """`附件名="附件1.odt 附件 2.pdf"`：所有附件寫在同一個屬性、用空白隔開，檔名自己也可能有空白。
    先拿包裡實際有的檔名去對（長的先），剩下的再照副檔名切。"""
    raw = re.sub(r"\s+", " ", raw or "").strip()
    found: list[tuple[int, str]] = []
    rest = raw
    for name in sorted({re.sub(r"\s+", " ", n) for n in actual if n}, key=len, reverse=True):
        m = re.search(rf"(?:(?<=\s)|^){re.escape(name)}(?=\s|$)", rest, re.I)
        if m:
            found.append((m.start(), name))
            rest = rest[:m.start()] + " " * len(m[0]) + rest[m.end():]
    found += [(m.start(), m[0]) for m in _ATTACH_NAME.finditer(rest)]
    return [n for _pos, n in sorted(found)]


def _body(root, form_name: str, files: list[tuple[str, bytes]]) -> tuple[str, bytes, str]:
    """本文 PDF → `(檔名, 內容, 表單寫的檔名)`。表單寫的檔名不在包裡時，照跟表單同名、
    符合命名規則的順序找；都沒有才算缺本文。"""
    listed = ""
    for path in ("本文檔/本文檔名", "本文呈現檔/本文檔名"):
        el = root.find(path)
        if el is not None:
            listed = inc._base(el.get("本文名") or "")
            break
    if inc._ext(listed) == ".so" or any(inc._ext(n) == ".so" for n, _d in files):
        raise inc.IncomingError("sealed")
    pdfs = [(n, d) for n, d in files if inc._ext(n) == ".pdf" and b"%PDF" in d[:1024]]
    for want in (listed, form_name.rsplit(".", 1)[0] + ".pdf"):
        for n, d in pdfs:
            if want and inc._key(n) == inc._key(want):
                return n, d, listed
    named = [(n, d) for n, d in pdfs if _BODY_NAME.fullmatch(n)]
    if len(named) == 1:
        return *named[0], listed
    raise inc.IncomingError("no_body", listed or "PDF")


def pdf_text(data: bytes) -> str:
    """本文 PDF 的文字，照閱讀順序。掃描成圖的 PDF 回空字串。"""
    import fitz

    from .bad_cmap import clean_pdf_text, strip_bad_cmap_text
    out: list[str] = []
    try:
        with fitz.open(stream=data, filetype="pdf") as doc:
            if doc.needs_pass:
                return ""
            for i, page in enumerate(doc):
                if i >= MAX_PAGES:
                    break
                rows: list[tuple[float, float, float, str]] = []
                for b in page.get_text("dict")["blocks"]:
                    for ln in b.get("lines", ()):
                        text = clean_pdf_text(strip_bad_cmap_text(
                            "".join(s["text"] for s in ln["spans"]))).strip()
                        # 裝訂線的「裝」「訂」「線」與頁碼不是公文內容
                        if text and text not in ("裝", "訂", "線") and not re.fullmatch(
                                r"第\s*\d+\s*頁[，,\s]*共\s*\d+\s*頁", text):
                            x0, y0, _x1, y1 = ln["bbox"]
                            rows.append((y0, x0, y1 - y0, text))
                rows.sort(key=lambda r: (r[0], r[1]))
                line: list[tuple[float, str]] = []
                base = None
                for y, x, h, text in rows:       # 同一行被切成好幾段的接回去
                    if base is not None and y - base > max(2.0, h * 0.5):
                        out.append("　".join(t for _x, t in sorted(line)))
                        line, base = [], None
                    base = y if base is None else base
                    line.append((x, text))
                if line:
                    out.append("　".join(t for _x, t in sorted(line)))
    except Exception:  # noqa: BLE001 —— 別人的 PDF 壞成什麼樣都有；讀不出文字就用表單的內容
        return ""
    return "\n".join(out)[:MAX_TEXT]


def read(files: list[tuple[str, bytes]], form) -> dict:
    form_name, root = form
    t = di._read_text
    info = root.find("公文簡易內容")
    body_name, body, listed = _body(root, form_name, files)
    kind, main = _kind(info)
    if main and main not in inc.KINDS and main not in ("呈", "咨", "其他"):
        raise inc.IncomingError("kind", main)
    sender = root.find("發文機關")
    sender = sender if sender is not None else root.find("傳送機關")
    org = t(sender.find("全銜")) if sender is not None else ""
    rcpt = _recipients(root)
    main_copy = [r["name"] for r in rcpt if r["copy"] != "副本"] or [r["name"] for r in rcpt]
    when = " ".join(x for x in (t(info.find("通知單時間/通知單年月日")),
                                f"（星期{t(info.find('通知單時間/星期'))}）" if t(info.find("通知單時間/星期")) else "",
                                t(info.find("通知單時間/通知單時分")) or t(info.find("通知單時間/時分"))) if x)
    sec = info.find("密等及解密條件或保密期限")
    level = _named(sec.find("密等"), SECRECY) if sec is not None else ""
    subject = t(info.find("發文主旨"))
    fields = {"title_line": f"{org}　{kind}", "kind": kind, "org": org, "org_code": di._code_of(sender),
              "receiver": "、".join(main_copy[:20]), "date": _date(t(info.find("發文日期/年月日"))),
              "doc_no": _doc_no(info), "speed": _named(info.find("速別"), SPEEDS), "secrecy": level,
              "subject": subject, "when": when.replace(" （", "（").replace("） ", "）"),
              "place": t(info.find("通知單地點/文字")), "attachment_text": "",
              "contact": "　".join(v for v in (t(e) for e in info.findall("聯絡方式")) if v)[:600]}

    notes: list[dict] = []
    rest = [(n, d) for n, d in files if n not in (body_name, form_name)]
    raw = " ".join(e.get("附件名") or "" for e in info.iter("附件檔名"))
    rows = inc.check_attachments(attachment_names(raw, [n for n, _d in rest]), rest, notes)
    if listed and inc._key(listed) != inc._key(body_name):
        notes.append({"code": "body_name", "args": [listed, body_name]})
    if level and level != "普通":
        notes.insert(0, {"code": "encrypted", "args": [level]})
    inc._message(files, notes)

    text = pdf_text(body)
    if len(re.sub(r"\s", "", text)) < 10:         # 掃描成圖的 PDF：至少把表單上的內容帶出來
        notes.append({"code": "no_text", "args": []})
        text = "\n".join(x for x in (
            fields["title_line"].strip("　"), fields["contact"], f"受文者：{fields['receiver']}",
            f"發文日期：{fields['date']}", f"發文字號：{fields['doc_no']}", f"速別：{fields['speed']}",
            f"主旨：{subject}", t(info.find("發文內容"))) if x)
    return {"format": "pdf", "fields": fields, "text": text, "attachments": rows, "notes": notes,
            "presentation": body_name, "di_name": form_name, "files": files,
            "digest": hashlib.sha256(body).hexdigest()}
