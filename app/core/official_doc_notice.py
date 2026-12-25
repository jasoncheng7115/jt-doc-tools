"""開會通知單、會勘通知單：填表單 → 公文文字、DI 檔、交換包。**不用模型** —— 全是欄位，沒有要寫的內容。

文字的寫法跟 `official_doc_incoming._lines()` 讀回來的一樣：自己產生的 DI 給收文那一頁讀，
看到的就是這裡的草稿（測試釘住）；版面也共用同一套匯出。

* 日期由使用者選，**星期由程式算**（人自己寫常常對不上）。
* 出席者、列席者、副本都放進交換表單（SW）：前兩者是正本，副本是副本。只有對得到機關代碼的機關才放，
  個人與內部單位照樣印在通知單上、但要另外通知（畫面會列出來）。
"""
from __future__ import annotations

import datetime as _dt
import re
import xml.etree.ElementTree as ET
from typing import Any, Callable, Optional

from . import official_doc as od
from . import official_doc_di as di

KINDS = {"meeting": ("開會通知單", "開會"), "site": ("會勘通知單", "會勘")}
SPEEDS = ("普通件", "速件", "最速件")
MAX_LINE = 200
MAX_PEOPLE = 60
MAX_NOTES = 20
MAX_NOTE_CHARS = 500

#: 一定要填的欄位（DTD 必填；缺了收文機關也看不懂）
REQUIRED = {"org": "發文機關", "subject": "事由", "date": "日期", "start": "開始時間", "place": "地點",
            "host": "主持人", "attendees": "出席者"}

ERRORS = {
    "missing": "還沒填：{0}。",
    "bad_date": "日期不正確。",
    "bad_time": "時間不正確。",
    "end_before_start": "結束時間要晚於開始時間。",
    "too_many": "{0}最多 {1} 個。",
}
_SEP = re.compile(r"[\n、，,；;]+")
_WEEK = "一二三四五六日"


class NoticeError(ValueError):
    """填的內容不能用（呼叫端回 400）。`code` 對 `ERRORS`。"""

    def __init__(self, code: str, *args: str):
        self.code, self.args_ = code, [str(a) for a in args]
        super().__init__(ERRORS[code].format(*self.args_))


def _line(v: Any, limit: int = MAX_LINE) -> str:
    return re.sub(r"\s+", " ", di._clean(v if isinstance(v, str) else ""))[:limit].strip()


def _people(v: Any, label: str) -> list[str]:
    raw = _SEP.split(v) if isinstance(v, str) else [x for x in (v or []) if isinstance(x, str)]
    out: list[str] = []
    for n in (_line(x, 80) for x in raw):
        if n and n not in out:
            out.append(n)
    if len(out) > MAX_PEOPLE:
        raise NoticeError("too_many", label, MAX_PEOPLE)
    return out


def _clock(v: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", v)
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        raise NoticeError("bad_time")
    return int(m[1]), int(m[2])


def _clock_text(h: int, m: int) -> str:
    """9:00 → 上午9時；14:30 → 下午2時30分。中午 12 點寫「中午12時」，免得看成半夜。"""
    period = "上午" if h < 12 else ("中午" if h == 12 else "下午")
    return f"{period}{h if h <= 12 else h - 12}時{f'{m}分' if m else ''}"


def parse(raw: Any) -> dict:
    """表單 → 整理過的欄位。填錯、沒填 → `NoticeError`。"""
    raw = raw if isinstance(raw, dict) else {}
    kind = raw.get("kind") if raw.get("kind") in KINDS else "meeting"
    f = {"kind": kind, **{k: _line(raw.get(k)) for k in (
        "org", "receiver", "doc_no", "attachment", "subject", "place", "host", "host_title",
        "contact", "contact_title", "phone", "signature", "date", "start", "end", "doc_date")}}
    f["speed"] = raw.get("speed") if raw.get("speed") in SPEEDS else "普通件"
    for key, label in (("attendees", "出席者"), ("observers", "列席者"), ("cc", "副本")):
        f[key] = _people(raw.get(key), label)
    notes = raw.get("notes")
    notes = notes.split("\n") if isinstance(notes, str) else (notes or [])
    f["notes"] = [n for n in (_line(x, MAX_NOTE_CHARS) for x in notes) if n]
    if len(f["notes"]) > MAX_NOTES:
        raise NoticeError("too_many", "備註", MAX_NOTES)
    missing = [label for key, label in REQUIRED.items() if not f[key]]
    if missing:
        raise NoticeError("missing", "、".join(missing))
    try:
        day = _dt.date.fromisoformat(f["date"])
        sent = _dt.date.fromisoformat(f["doc_date"]) if f["doc_date"] else None
    except ValueError:
        raise NoticeError("bad_date") from None
    if day.year < 1912 or (sent and sent.year < 1912):
        raise NoticeError("bad_date")
    start = _clock(f["start"])
    f["day_text"] = _roc(day)
    f["week"] = _WEEK[day.weekday()]
    f["time_text"] = _clock_text(*start)
    if f["end"]:
        end = _clock(f["end"])
        if end <= start:
            raise NoticeError("end_before_start")
        f["time_text"] += f"至{_clock_text(*end)}"
    f["doc_date_text"] = _roc(sent) if sent else ""
    f["receiver"] = f["receiver"] or "如出、列席者及副本行文單位"
    return f


def _roc(d: _dt.date) -> str:
    return f"中華民國{d.year - 1911}年{d.month}月{d.day}日"


def title_line(f: dict) -> str:
    return f"{f['org']}　{KINDS[f['kind']][0]}"


def to_text(f: dict) -> str:
    verb = KINDS[f["kind"]][1]
    out = ["檔　　號：", "保存年限：", title_line(f), f"受文者：{f['receiver']}",
           f"發文日期：{f['doc_date_text']}", f"發文字號：{f['doc_no']}", f"速別：{f['speed']}",
           "密等及解密條件或保密期限：", f"附件：{f['attachment']}",
           f"{verb}事由：{f['subject']}", f"{verb}時間：{f['day_text']}（星期{f['week']}）{f['time_text']}",
           f"{verb}地點：{f['place']}", "主持人：" + f["host"] + f["host_title"]]
    if f["contact"]:
        out.append("聯絡人及電話：" + "　".join(
            x for x in (f["contact"], f["contact_title"], f["phone"]) if x))
    out.append("出席者：" + "、".join(f["attendees"]))
    if f["observers"]:
        out.append("列席者：" + "、".join(f["observers"]))
    if f["cc"]:
        out.append("副本：" + "、".join(f["cc"]))
    if len(f["notes"]) == 1:
        out.append("備註：" + f["notes"][0])
    elif f["notes"]:
        out += ["備註："] + [f"{od._cn_item(i)}、{n}" for i, n in enumerate(f["notes"], 1)]
    if f["signature"]:
        out.append(f["signature"])
    return "\n".join(out)


def recipients(f: dict, codes: "di._Codes", can_exchange: Callable[[str], bool]) -> list[dict]:
    """→ 跟函同一種格式的受文清單（`di.build_sw` 用）。"""
    text = "\n".join(["主旨：-", "正本：" + "、".join(f["attendees"] + f["observers"]),
                      "副本：" + "、".join(f["cc"])])
    return di._recipients(text, codes, can_exchange)


def build_di(f: dict, code: str = "", attachments: Optional[list[str]] = None,
             dm_name: str = "") -> bytes:
    title, verb = KINDS[f["kind"]]
    sub = di._sub
    root = ET.Element(title)
    sender = sub(root, "發文機關")
    sub(sender, "全銜", f["org"])
    sub(sender, "機關代碼", code)
    recv = sub(root, "受文者")
    sub(recv, "全銜", f["receiver"])
    sub(recv, "機關代碼", "")
    if f["contact"]:
        c = sub(root, "聯絡人及電話")
        sub(c, "姓名", f["contact"])
        if f["contact_title"]:
            sub(c, "職稱", f["contact_title"])
        sub(c, "電話", f["phone"])
    sub(sub(root, "發文日期"), "年月日", f["doc_date_text"])
    sub(sub(root, "發文字號"), "文字", f["doc_no"])
    sub(root, "速別", None, **{"代碼": f["speed"]})
    sec = sub(root, "密等及解密條件或保密期限")
    sub(sec, "密等")
    sub(sec, "解密條件或保密期限", "")
    att = sub(root, "附件")
    sub(att, "文字", f["attachment"] or ("如附件" if attachments else ""))
    if attachments:
        sub(att, "附件檔名", None, **{"附件名": " ".join(
            f"ATTCH{i}" for i in range(1, len(attachments) + 1))})
    sub(sub(root, verb + "事由"), "文字", f["subject"])
    when = sub(root, verb + "時間")
    sub(when, "年月日", f["day_text"])
    sub(when, "星期", f["week"])
    sub(when, "時分", f["time_text"])
    sub(sub(root, verb + "地點"), "文字", f["place"])
    host = sub(root, "主持人")
    sub(host, "姓名", f["host"])
    if f["host_title"]:
        sub(host, "職稱", f["host_title"])
    for tag, key in (("出席者", "attendees"), ("列席者", "observers"), ("副本", "cc")):
        if f[key]:
            box = sub(root, tag)
            for n in f[key]:
                sub(box, "全銜", n)
    if f["notes"]:
        para = sub(sub(root, "備註"), "段落", None, **{"段名": "備註："})
        if len(f["notes"]) == 1:
            sub(para, "文字", f["notes"][0])
        else:
            sub(para, "文字", "")
            for i, n in enumerate(f["notes"], 1):
                sub(sub(para, "條列", None, **{"序號": f"{od._cn_item(i)}、"}), "文字", n)
    if f["signature"]:
        sub(root, "署名", f["signature"])
    return di.serialise(root, di.DTD_FILES[f["kind"]], attachments, dm_name)
