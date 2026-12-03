"""用印申請的通知：輪到誰審、被退回、待用印、完成、用印失敗。

沿用站台的通知設定與每個人自己選的管道（Email、Zulip、Telegram…）：只寄案件連結，
**不夾帶文件**；連結要登入、要通過案件權限才打得開。通知失敗只記錄，**絕不影響案件本身**，
也不會重新產檔。在背景執行緒送，不讓使用者的請求等 SMTP。
"""
from __future__ import annotations

import logging
import threading
from typing import Iterable

logger = logging.getLogger(__name__)

SUBJECTS = {
    "review": "用印申請待你審核：{number} {subject}",
    "returned": "用印申請被退回補件：{number} {subject}",
    "rejected": "用印申請被駁回：{number} {subject}",
    "awaiting_stamp": "用印申請已核准，待你用印：{number} {subject}",
    "approved": "用印申請已核准，等待保管人用印：{number} {subject}",
    "done": "用印完成：{number} {subject}",
    "stamp_failed": "用印失敗，請重試：{number} {subject}",
}


_CASE_RE = __import__("re").compile(r"^[A-Za-z0-9_-]{1,64}$")


#: 信裡的狀態標籤
BADGES = {
    "review": ("待你審核", "pending"), "returned": ("退回補件", "error"), "rejected": ("已駁回", "error"),
    "awaiting_stamp": ("待你用印", "pending"), "approved": ("已核准", "ok"), "done": ("用印完成", "ok"),
    "stamp_failed": ("用印失敗", "error"),
}


def _link(case_id: str) -> str:
    """案件連結：通知設定的站台網址優先；沒填就用觸發這則通知的人連進來的網址（同一個站台）。

    用 `?case=` 不用 `#case=`：沒登入時先轉登入頁，`next` 只帶得回路徑與查詢字串，`#` 後面會丟掉
    （2026-12-03 使用者：通知要能點進去審核，沒登入先導登入）。"""
    if not _CASE_RE.fullmatch(str(case_id or "")):
        return ""
    try:
        from . import notify_settings
        base = (notify_settings.get().get("site_url") or "").strip()
    except Exception:  # noqa: BLE001
        base = ""
    if not base:
        from .job_manager import current_origin
        base = current_origin()
    return (base.rstrip("/") + f"/seal-request?case={case_id}") if base else ""


#: 內嵌圖片的 Content-ID（跟作業完成通知同一套版型）
LOGO_CID = "jtdt-logo"
ICON_CID = "jtdt-seal-icon"


def email_card(*, headline: str, badge: str, badge_kind: str, rows: list[tuple[str, str]],
               link: str, action_text: str, fallback_note: str, footer: str) -> tuple[str, dict]:
    """Email 的 HTML 版＋內嵌圖片（2026-12-03 使用者：純文字的通知太醜）。
    做不出來就回空字串 —— 照樣寄純文字版，不可以因為排版而不通知。"""
    try:
        from . import branding, notify_email_assets as assets, notify_email_html
        html = notify_email_html.render_notice(
            site_name=branding.get_site_name("Jason Tools 文件工具箱"), headline=headline,
            badge=badge, badge_kind=badge_kind, rows=rows, action_url=link,
            action_text=action_text, note="" if link else fallback_note, footer=footer,
            logo_cid=LOGO_CID, icon_cid=ICON_CID)
        images: dict = {}
        logo = assets.site_logo_png()
        if logo:
            images[LOGO_CID] = logo
        icon = assets.named_icon_png("seal-request")
        if icon:
            images[ICON_CID] = icon
        return html, images
    except Exception as e:  # noqa: BLE001
        logger.warning("用印通知的 HTML 版做不出來，改寄純文字：%s", e)
        return "", {}


def _send(user_ids: list[int], subject: str, text: str, html: str = "",
          images: dict | None = None) -> None:
    from . import notify_channels, notify_settings, workspace
    for uid in user_ids:
        try:
            channels, merged = notify_settings.resolve_for_user(workspace.key_for_user_id(uid))
            if not channels:
                continue
            failed = {c: e for c, e in notify_channels.broadcast(
                merged, channels, subject, text, html or None, images or None).items() if e}
            if failed:
                logger.warning("用印申請通知部分失敗（使用者 %s）：%s", uid, failed)
        except Exception as e:  # noqa: BLE001
            logger.warning("用印申請通知失敗（使用者 %s）：%s", uid, e)


def notify(kind: str, case: dict, user_ids: Iterable[int], comment: str = "") -> None:
    """送通知（背景執行緒）。`kind` 見 `SUBJECTS`。"""
    ids = sorted({int(u) for u in user_ids if u is not None})
    if not ids or kind not in SUBJECTS:
        return
    subject = SUBJECTS[kind].format(number=case.get("number", ""), subject=(case.get("subject") or "")[:60])
    lines = [subject, f"流程：{case.get('flow_name', '')}", f"申請人：{case.get('applicant_label', '')}"]
    if comment:
        lines.append(f"意見：{comment[:500]}")
    link = _link(case.get("id", ""))
    fallback = "請登入本站，在側欄的「用印申請」查看。"
    lines.append(f"開啟案件：{link}" if link else fallback)
    text = "\n".join(lines)
    badge, badge_kind = BADGES.get(kind, ("", "info"))
    html, images = email_card(
        headline=SUBJECTS[kind].split("：", 1)[0], badge=badge, badge_kind=badge_kind,
        rows=[("案號", str(case.get("number", ""))), ("主旨", (case.get("subject") or "")[:200]),
              ("流程", str(case.get("flow_name", ""))), ("申請人", str(case.get("applicant_label", ""))),
              ("意見", comment[:500] if comment else "")],
        link=link, action_text="開啟案件", fallback_note=fallback,
        footer="這封信只包含案號、主旨與處理狀態，不含文件內容。")
    threading.Thread(target=_send, args=(ids, subject, text, html, images), daemon=True,
                     name="seal-notify").start()
