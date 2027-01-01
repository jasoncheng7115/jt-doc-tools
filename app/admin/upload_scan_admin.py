"""設定 → 上傳檔案檢查（v1.17.77）：病毒碼掃描（ClamAV / Microsoft Defender）與文件規則（YARA-X）。

掛在管理員的 router 底下（整個 router 已經要求管理員）。兩層都選用、預設關閉；規則見
`app/core/upload_scan.py`。每次變更記稽核。
"""
from __future__ import annotations

import asyncio
import re

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse

from ..core import upload_scan

_NO_STORE = {"Cache-Control": "no-store"}


def _audit(request: Request, event: str, details: dict) -> None:
    from ..core import audit_db, client_ip, sessions
    audit_db.log_event(event, username=sessions.user_label(getattr(request.state, "user", None)) or "",
                       ip=client_ip.real_client_ip(request), target="upload_scan", details=details)


_PAREN_VAR = re.compile(r"^(.*?)（([A-Za-z0-9_.:\-]+)）(.*)$", re.S)


def _tr(text: str, request: Request) -> str:
    """掃毒服務的狀態說明（伺服器組的中文）翻成介面語言；括號裡的例外名稱當變數。"""
    if not text:
        return text
    from ..core import i18n, ui_locale
    loc = ui_locale.resolve(request)
    out = i18n.translate_message(text, loc)
    if out != text:
        return out
    m = _PAREN_VAR.match(text)
    if m:
        key = f"{m.group(1)}（{{0}}）{m.group(3)}"
        got = i18n.translate(key, loc)
        if got != key:
            return got.replace("{0}", m.group(2))
    return text


def register(router, templates) -> None:
    @router.get("/upload-scan", response_class=HTMLResponse)
    async def upload_scan_page(request: Request):
        return templates.TemplateResponse(request, "admin_upload_scan.html", {
            "request": request, "builtin_rules": upload_scan.builtin_rules(), "rule_groups": upload_scan.rule_groups(),
            "is_windows": upload_scan.is_windows()})

    @router.get("/upload-scan/api/status")
    async def upload_scan_status(request: Request):
        st = await asyncio.to_thread(upload_scan.status)
        if isinstance(st.get("av"), dict):
            st["av"]["detail"] = _tr(st["av"].get("detail") or "", request)
        return JSONResponse(st, headers=_NO_STORE)

    @router.put("/upload-scan/api/settings")
    async def upload_scan_save(request: Request):
        try:
            body = await request.json()
        except Exception:                      # noqa: BLE001
            return JSONResponse({"ok": False, "detail": "內容不是 JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "detail": "內容格式不正確"}, status_code=400)
        # 原本就啟用、後來主機上沒有 YARA-X 的（搬機）要能存其他設定；這裡只擋「現在才要打開」
        if ((body.get("rules") or {}).get("enabled") and not upload_scan.rules_installed()
                and not upload_scan.get()["rules"]["enabled"]):
            return JSONResponse({"ok": False, "detail": "文件規則檢查還沒有安裝：請在主機上執行 sudo jtdt rules install"
                                 "（Windows 以系統管理員身分執行 jtdt rules install）"}, status_code=400)
        try:
            saved = await asyncio.to_thread(upload_scan.save, body)
        except upload_scan.SettingsError as e:
            # 回固定文字（依代碼查表），不回例外物件本身（CodeQL #240）
            return JSONResponse({"ok": False, "code": e.code,
                                 "detail": upload_scan.SETTINGS_ERRORS.get(e.code, "設定內容不正確")},
                                status_code=400)
        _audit(request, "settings_change", {"rules": saved["rules"], "av": saved["av"]})
        return JSONResponse({"ok": True, "settings": saved}, headers=_NO_STORE)

    @router.post("/upload-scan/api/test")
    async def upload_scan_test(request: Request):
        r = await asyncio.to_thread(upload_scan.self_test)
        if isinstance(r.get("av"), dict) and r["av"].get("unscanned"):
            r["av"]["unscanned"] = _tr(r["av"]["unscanned"], request)
        if isinstance(r.get("av"), dict) and r["av"].get("signature"):
            r["av"]["signature"] = _tr(r["av"]["signature"], request)      # AMSI 沒有病毒碼名稱，回的是固定文字
        return JSONResponse(r, headers=_NO_STORE)
