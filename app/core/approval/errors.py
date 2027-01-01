"""簽核的錯誤：代碼給程式與 API 用，訊息給畫面用（各工具可以換成自己的說法）。"""
from __future__ import annotations

from typing import Optional


class FlowError(Exception):
    def __init__(self, code: str, status: int = 400, detail: Optional[dict] = None):
        super().__init__(code)
        self.code = code
        self.status = status
        self.detail = detail or {}


MESSAGES = {
    "LOGIN_REQUIRED": "要先登入",
    "NOT_FOUND": "找不到這件申請",
    "FLOW_NOT_FOUND": "找不到這個流程，或你不能使用它",
    "BAD_FLOW": "流程設定不完整或格式不正確",
    "TOO_MANY_FLOWS": "流程太多了",
    "BAD_STATE": "這件申請目前的狀態不能做這個動作（可能剛被別人處理過，請重新整理）",
    "NOT_APPLICANT": "只有申請者本人可以做這個動作",
    "NOT_ELIGIBLE": "你不是這一關的審核者，或已經審過了",
    "SELF_APPROVAL": "不能審核自己的申請",
    "COMMENT_REQUIRED": "請填寫原因",
    "INSUFFICIENT_APPROVERS": "流程裡有一關合格的審核者不夠，無法送出，請洽管理員",
    "NOT_ADMIN": "只有管理員可以改派",
    "BAD_REASSIGN": "改派的設定不正確",
    "REASSIGN_NO_ONE_LEFT": "改派的名單裡要有還沒核准過、而且夠人數的審核者",
    "CONFLICT": "剛剛被別人更新過，請重新整理再試",
}
