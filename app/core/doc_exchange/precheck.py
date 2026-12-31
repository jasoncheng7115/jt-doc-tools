"""發文前檢查。送核前（`final=False`，文號與日期還沒有）與產生交換包前（`final=True`）用同一支。

回 `[{code, level, args}]`：`block` 不能往下走、`warn` 只提醒。訊息文字在 `MESSAGES`。
"""
from __future__ import annotations

import re
import time
from typing import Optional

from .. import official_doc as od
from .. import official_doc_di as di
from . import AddressBook, Document, formats
from .transports import Transport

BOOK_MAX_AGE_DAYS = 7
SECRECY_KEY = "密等及解密條件或保密期限"
_ATTACH_WORD = re.compile(r"如附件|附件\s*[一二三四五六七八九十0-9]|檢[附送陳]|隨函")

MESSAGES = {
    "not_letter": "只有函可以發文，這一份不是函。",
    "missing": "還沒有填「{0}」。",
    "placeholder": "還有 {0} 處〔待補〕或〔待確認〕沒有處理。",
    "secret": "有密等的公文不能電子交換，請改用其他方式遞送。",
    "too_many": "附件最多 {0} 個。",
    "bad_ext": "「{0}」不是公文附件常用的格式（收 PDF、ODF、Office、純文字、圖片）。",
    "empty_file": "「{0}」是空的檔案。",
    "too_big": "本文、交換表單與附件合計 {0}，超過上限 {1}，請縮小附件。",
    "no_recipient": "受文機關都不能電子交換，請改寄紙本。",
    "invalid": "產生的檔案不符合公文格式：{0}",
    "build_failed": "這份公文做不出交換用的檔案：{0}",
    "paper": "「{0}」不能電子交換，要另外寄紙本。",
    "book_missing": "還沒有下載機關地址簿，機關代碼可能對不到。",
    "book_old": "機關地址簿已經 {0} 天沒有更新，機關可能已停用或更名。",
    "attachment_missing": "本文提到附件，但沒有放附件檔案。",
    "attachment_unmentioned": "放了附件，但本文的「附件」欄是空的。",
}
LEVELS = {"paper": "warn", "book_missing": "warn", "book_old": "warn", "attachment_missing": "warn",
          "attachment_unmentioned": "warn"}


def _issue(code: str, *args) -> dict:
    return {"code": code, "level": LEVELS.get(code, "block"), "args": [str(a) for a in args]}


def message(issue: dict) -> str:
    return MESSAGES[issue["code"]].format(*issue["args"])


def blocking(issues: list[dict]) -> bool:
    return any(i["level"] == "block" for i in issues)


def meta_of(text: str) -> dict[str, str]:
    """本文裡有欄名的行：主旨、受文者、正本、發文字號…；`發文機關` 取抬頭那一行。"""
    out: dict[str, str] = {}
    for b in od.parse_text(text or ""):
        kind = b.get("kind")
        if kind == "meta":                              # `text` 是含欄名的整行，空白的欄位不可以拿它當值
            out.setdefault(b["key"], str(b.get("value") or "").strip())
        elif kind == "label":
            out.setdefault(b["label"], str(b.get("text") or "").strip())
        elif kind == "title":
            out.setdefault("發文機關", re.sub(r"[\s　]*函$", "", str(b.get("text") or "")).strip())
    return out


def run(doc: Document, *, transport: Transport, format_id: str = formats.DEFAULT, final: bool = False,
        book: Optional[AddressBook] = None, now: Optional[float] = None) -> tuple[list[dict], Optional[formats.Package]]:
    """回（問題清單, 做好的包）。有擋下的問題時沒有包；`final=False` 也會試做一次來量大小，但不回。"""
    from . import address_book
    book = book if book is not None else address_book()
    issues: list[dict] = []
    if doc.mode != "letter":
        return [_issue("not_letter")], None
    meta = meta_of(doc.text)
    need = ["發文機關", "受文者", "主旨", "正本"] + (["發文日期", "發文字號"] if final else [])
    issues += [_issue("missing", k) for k in need if not meta.get(k)]
    n = len(od.PLACEHOLDER_RE.findall(doc.text or ""))
    if n:
        issues.append(_issue("placeholder", n))
    if meta.get(SECRECY_KEY, "") not in ("", "普通"):
        issues.append(_issue("secret"))
    if len(doc.attachments) > transport.max_attachments:
        issues.append(_issue("too_many", transport.max_attachments))
    for name, data in doc.attachments:
        if not name.lower().endswith(di.EXCHANGE_ATTACH_EXTS):
            issues.append(_issue("bad_ext", name[:80]))
        elif not data:
            issues.append(_issue("empty_file", name[:80]))
    raw = sum(len(d) for _n, d in doc.attachments)
    if raw > transport.max_bytes:                        # 不必把過大的內容真的打包一次
        issues.append(_issue("too_big", di._size_text(raw), di._size_text(transport.max_bytes)))

    if not book.available:
        issues.append(_issue("book_missing"))
    elif book.updated_at:
        days = int(((now or time.time()) - book.updated_at) // 86400)
        if days > BOOK_MAX_AGE_DAYS:
            issues.append(_issue("book_old", days))
    if doc.attachments and not meta.get("附件"):
        issues.append(_issue("attachment_unmentioned"))
    elif not doc.attachments and (meta.get("附件") not in (None, "", "無") or _ATTACH_WORD.search(doc.text)):
        issues.append(_issue("attachment_missing"))

    if blocking(issues):
        return issues, None
    fmt = formats.get(format_id)
    try:
        pkg = fmt.build(doc, book)
    except formats.FormatError as e:
        if e.code == "too_big":
            issues.append(_issue("too_big", e.params[0] if e.params else "?", di._size_text(transport.max_bytes)))
        elif e.code in ("no_recipient", "bad_ext", "empty_file", "too_many"):
            issues.append(_issue(e.code, *e.params))
        else:
            issues.append(_issue("build_failed", str(e)))
        return issues, None
    if max(pkg.size, len(pkg.data)) > transport.max_bytes:
        issues.append(_issue("too_big", di._size_text(max(pkg.size, len(pkg.data))), di._size_text(transport.max_bytes)))
    if not pkg.valid:
        issues.append(_issue("invalid", "；".join(pkg.errors)[:200]))
    issues += [_issue("paper", r["name"]) for r in pkg.recipients if not r["included"] and r["reason"] in
               ("no_code", "not_exchangeable")]
    return issues, (None if blocking(issues) or not final else pkg)
