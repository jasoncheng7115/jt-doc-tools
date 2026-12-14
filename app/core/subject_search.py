"""挑對象（使用者 / 群組 / 組織單位）的搜尋：給一般使用者用的選人視窗共用。

工作區檔案分享（v1.17.70）與使用者自己管理的共用名片簿（v1.17.71）都要讓**一般使用者**挑對象，
管理員那幾支（`/admin/seal-request/api/subjects`）會整份列出，不適合給一般使用者。這裡的規則：
一定要帶關鍵字（不整份列出全公司的帳號）、每類最多 20 筆、只回顯示用的名稱，停用的帳號不列。
"""
from __future__ import annotations

from typing import Optional


def find(q: str, exclude_uid: Optional[int] = None, limit: int = 20) -> tuple[list, list, list]:
    q = (q or "").strip().lower()
    if not q or len(q) > 100:
        return [], [], []
    from . import group_manager, permissions, user_manager
    users = []
    for u in user_manager.list_users():
        if (exclude_uid is not None and int(u["id"]) == int(exclude_uid)) or not u.get("enabled"):
            continue
        hay = " ".join(str(u.get(k) or "") for k in ("username", "display_name", "email")).lower()
        if q in hay:
            users.append({"key": str(u["id"]), "name": u.get("display_name") or u.get("username"),
                          "detail": f"{u.get('username', '')}@{u.get('source', '')}"})
            if len(users) >= limit:
                break
    groups = [{"key": str(g["id"]), "name": g.get("name"), "detail": g.get("source") or ""}
              for g in group_manager.list_groups() if q in str(g.get("name") or "").lower()][:limit]
    ous = [{"key": o.get("key"), "name": o.get("name"), "detail": o.get("key")}
           for o in (permissions.known_ous() or []) if q in str(o.get("name") or o.get("key") or "").lower()][:limit]
    return users, groups, ous
