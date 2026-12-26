"""上傳檔案檢查的進度：上傳中的頁面問「現在掃到哪裡」（v1.17.94）。

編號由瀏覽器產生（`static/js/upload_scan_progress.js`），跟著上傳請求的標頭送來；
只有同一個人問得到，內容只有階段、第幾個檔案與各項檢查過了沒有，不含檔名、命中的規則與原因。
"""
from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from ..core import upload_owner, upload_scan

router = APIRouter()
#: 狀態沒變時最多等多久才回（長輪詢：階段一變就回，不用每幾百毫秒問一次）
WAIT_S = 10.0


@router.get("/upload-scan/progress/{progress_id}")
async def upload_scan_progress(progress_id: str, request: Request, after: int = 0, wait: bool = True):
    if not upload_scan.PROGRESS_ID.match(progress_id):
        raise HTTPException(400, "編號格式不正確")
    owner = upload_owner.current_user_id(request)
    deadline = time.monotonic() + (WAIT_S if wait else 0)
    while True:
        p = upload_scan.progress_get(owner, progress_id)
        if (p and p["seq"] > after) or time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.05)
        if await request.is_disconnected():
            break
    return JSONResponse(p or {"seq": 0, "stage": "", "engine": "", "index": 0, "total": 0, "checks": {}},
                        headers={"Cache-Control": "no-store"})
