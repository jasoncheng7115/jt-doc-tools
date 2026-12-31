"""發文匣的通知：待審核、已決行、退回與不同意。寄法照每個人在個人設定選的管道。

通知只寫主旨、受文機關與文號，不含本文與附件。
"""
from __future__ import annotations

import threading
from typing import Iterable

FOOTER = "這封信只包含公文的名稱、受文機關與文號，不含公文內容。"
FALLBACK = "請登入本站，在側欄的「發文匣」查看。"


def _link(case_id: str) -> str:
    base = ""
    try:
        from . import notify_settings
        base = (notify_settings.get().get("site_url") or "").strip()
    except Exception:  # noqa: BLE001
        base = ""
    if not base:
        from .job_manager import current_origin
        base = current_origin()
    return f"{base.rstrip('/')}/doc-outbox?id={case_id}" if base else ""


def _notify(head: str, badge: str, kind: str, case: dict, to: Iterable[int], extra: list[tuple[str, str]]) -> None:
    ids = sorted({int(u) for u in to if u is not None})
    if not ids:
        return
    from . import seal_notify
    subject = f"{head}：{case['subject'][:60]}"
    rows = [("名稱", case["subject"]), ("受文機關", case["receiver"]), ("發文字號", case["doc_no"]),
            ("擬稿人", case["applicant_label"]), *extra]
    rows = [(k, v) for k, v in rows if v]
    link = _link(case["id"])
    text = "\n".join([subject, *(f"{k}：{v}" for k, v in rows), f"開啟公文：{link}" if link else FALLBACK])

    def send() -> None:                 # 排版與寄送都在背景：按「核准」不必等
        html, images = seal_notify.email_card(headline=head, badge=badge, badge_kind=kind, rows=rows, link=link,
                                              action_text="開啟公文", fallback_note=FALLBACK, footer=FOOTER)
        seal_notify._send(ids, subject, text, html, images)

    threading.Thread(target=send, daemon=True, name="doc-outbox-notify").start()


def to_review(case: dict, reviewers: Iterable[int]) -> None:
    _notify("有一份公文待你審核", "待審核", "pending", case, reviewers, [])


def approved(case: dict, clerks: Iterable[int]) -> None:
    """決行後通知收發人員取號，也讓擬稿人知道。"""
    _notify("公文已決行，待取號發文", "已決行", "ok", case, {*clerks, case["applicant_id"]}, [])


def closed(case: dict, state: str, comment: str) -> None:
    back = state == "returned"
    _notify("公文退回修改" if back else "公文未獲同意", "退回修改" if back else "不同意", "error", case,
            [case["applicant_id"]], [("原因", comment[:500])])
