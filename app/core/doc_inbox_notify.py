"""收文匣的通知：分文、退回分文、期限。寄法照每個人在個人設定選的管道。

通知只寫來文機關、字號、主旨與期限，不含公文內容；**有密等的連主旨都不寫**。
"""
from __future__ import annotations

import threading
from typing import Iterable

FOOTER = "這封信只包含來文機關、字號、主旨與期限，不含公文內容。"
FALLBACK = "請登入本站，在側欄的「收文匣」查看。"


def _link(item_id: str) -> str:
    base = ""
    try:
        from . import notify_settings
        base = (notify_settings.get().get("site_url") or "").strip()
    except Exception:  # noqa: BLE001
        base = ""
    if not base:
        from .job_manager import current_origin
        base = current_origin()
    return f"{base.rstrip('/')}/doc-inbox?id={item_id}" if base else ""


def _notify(head: str, badge: str, kind: str, item: dict, to: Iterable[int], extra: list[tuple[str, str]]) -> None:
    ids = sorted({int(u) for u in to if u is not None})
    if not ids:
        return
    from . import seal_notify
    secret = item["secrecy"] not in ("", "普通")
    title = "（有密等，請登入查看）" if secret else item["subject"]
    subject = f"{head}：{item['number']} {title[:60]}"
    rows = [("收文號", item["number"]), ("來文機關", item["org"]), ("發文字號", item["doc_no"]), ("主旨", title[:200]),
            ("辦理期限", item["due_date"].replace("-", "/")), *extra]
    rows = [(k, v) for k, v in rows if v]
    link = _link(item["id"])
    text = "\n".join([subject, *(f"{k}：{v}" for k, v in rows), f"開啟公文：{link}" if link else FALLBACK])

    def send() -> None:                 # 排版與寄送都在背景：不可以讓「分文」等圖示算完
        html, images = seal_notify.email_card(headline=head, badge=badge, badge_kind=kind, rows=rows, link=link,
                                              action_text="開啟公文", fallback_note=FALLBACK, footer=FOOTER)
        seal_notify._send(ids, subject, text, html, images)

    threading.Thread(target=send, daemon=True, name="doc-inbox-notify").start()


def assigned(item: dict, comment: str) -> None:
    _notify("有一份公文分給你辦理", "待辦理", "pending", item, [item["assignee_id"]], [("說明", comment[:500])])


def sent_back(item: dict, clerks: Iterable[int], who: str, comment: str) -> None:
    _notify("公文退回分文", "待分文", "pending", item, clerks, [("承辦人", who), ("原因", comment[:500])])


def due(item: dict, to: Iterable[int], over: bool) -> None:
    _notify("公文已超過辦理期限" if over else "公文辦理期限快到了", "已到期" if over else "快到期",
            "error" if over else "pending", item, to, [("承辦人", item["assignee_label"])])
