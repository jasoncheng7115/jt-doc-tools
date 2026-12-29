"""簽核共用核心：流程範本的關卡、送出時凍結、核准 / 退回 / 駁回 / 撤回 / 改派、處理紀錄。

工具要多人審核時用這一套，不要另外再做。每個工具各自提供：

* `ApprovalStore`：自己的資料庫檔、資料表前綴、案件目錄與額外欄位。
* `ApprovalEngine`：功能開關、全部核准後進入哪個狀態、要通知誰。
* 自己的畫面與 API、送出前檢查、要凍結的內容、誰看得到文件。

用印申請（`seal_store`、`seal_flow`）是第一個使用者。**這個目錄不可以 import 任何一個工具的模組**
（`tests/test_approval_core.py` 會檢查）。
"""
from .engine import MAX_N, MAX_STAGES, RULES, ApprovalEngine, clean_stages
from .errors import MESSAGES, FlowError
from .store import CASE_ID_RE, ApprovalStore

__all__ = ["ApprovalEngine", "ApprovalStore", "CASE_ID_RE", "FlowError", "MAX_N", "MAX_STAGES", "MESSAGES",
           "RULES", "clean_stages"]
