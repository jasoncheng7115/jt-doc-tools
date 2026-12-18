"""通知管理員（用每位管理員自己設定的通知管道）。

原本只有「定期檢查新版」用得到，寫在 `update_check` 裡；v1.17.77 上傳檔案檢查也要通知管理員，
抽出來共用。未啟用登入時只有一個工作區，就通知那一個。呼叫端自己負責節流與不寫敏感內容。
"""
from __future__ import annotations

from ..logging_setup import get_logger

logger = get_logger(__name__)


def admin_ids() -> list[int]:
    from . import auth_settings, permissions, user_manager
    if not auth_settings.is_enabled():
        return []
    out = []
    for u in user_manager.list_users():
        try:
            if u.get("enabled", True) and permissions.is_admin(int(u["id"])):
                out.append(int(u["id"]))
        except Exception:  # noqa: BLE001
            continue
    return out


def send(subject: str, text: str) -> int:
    """送給每位管理員；回傳成功送出的人數。失敗只記錄，不丟例外（通知不可以讓主流程失敗）。"""
    from . import auth_settings, notify_channels, notify_settings, workspace
    keys = ([workspace.key_for_user_id(uid) for uid in admin_ids()] if auth_settings.is_enabled()
            else [workspace.key_for_user_id(None)])
    sent = 0
    for key in keys:
        try:
            channels, merged = notify_settings.resolve_for_user(key)
            if not channels:
                continue
            failed = {c: e for c, e in notify_channels.broadcast(merged, channels, subject, text).items() if e}
            if failed:
                logger.warning("管理員通知部分失敗：%s", sorted(failed))
            else:
                sent += 1
        except Exception:  # noqa: BLE001
            logger.warning("管理員通知失敗", exc_info=True)
    return sent
