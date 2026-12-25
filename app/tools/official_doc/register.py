"""收發文登記與期限的頁面與端點。資料與期限規則在 `app/core/official_doc_register.py`。

每個人只看得到自己的（管理員也一樣）；沒有啟用登入時是單機模式，全部看得到。"""
from __future__ import annotations

import asyncio
import csv
import io
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from ...core import csv_safe
from ...core import official_doc_register as reg
from ...core import upload_owner as _uo
from ...core.http_utils import content_disposition
from ...core.safe_paths import require_uuid_hex

router = APIRouter()
_GONE = "找不到這筆登記。"


def _who(request: Request) -> dict:
    return {"owner_uid": _uo.current_user_id(request), "everyone": not _uo.auth_enabled()}


async def _body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise HTTPException(400, "請求內容不是 JSON 物件。")
    return body


def _view(e: dict) -> dict:
    return {**{k: v for k, v in e.items() if k not in ("owner_uid", "notified", "deleted_at", "notice")},
            "has_notice": bool(e["notice"])}


@router.get("/register", response_class=HTMLResponse)
async def register_page(request: Request):
    return request.app.state.templates.TemplateResponse(request, "official_doc_register.html", {
        "request": request, "labels": reg.LABELS, "auth_on": _uo.auth_enabled()})


@router.get("/register/list")
async def register_list(request: Request, direction: str = "", status: str = "", q: str = ""):
    rows = await asyncio.to_thread(lambda: reg.listing(
        **_who(request), direction=direction, status=status, q=q[:200]))
    return {"entries": [_view(e) for e in rows]}


@router.get("/register/export.csv")
async def register_csv(request: Request, direction: str = "", status: str = "", q: str = ""):
    rows = await asyncio.to_thread(lambda: reg.listing(
        **_who(request), direction=direction, status=status, q=q[:200]))
    states = {"waiting": "等確認", "received": "已接收", "paper": "已改寄紙本"}
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["收發別", "收發時間", "文別", "發文字號", "發文日期", "主旨", "機關", "辦理期限", "狀態",
                "受文機關", "備註"])
    for e in rows:
        w.writerow(csv_safe.row([
            "收文" if e["direction"] == "in" else "發文",
            time.strftime("%Y/%m/%d %H:%M", time.localtime(e["event_at"])), e["kind"], e["doc_no"],
            e["doc_date"].replace("-", "/"), e["subject"], e["org"], e["due_date"].replace("-", "/"),
            "已辦畢" if e["status"] == "done" else "辦理中",
            "；".join(f"{r['name']}（{states[r['state']]}）" for r in e["recipients"]), e["note"]]))
    name = f"收發文登記-{time.strftime('%Y%m%d')}.csv"
    return Response(("﻿" + buf.getvalue()).encode("utf-8"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": content_disposition(name), "Cache-Control": "no-store"})


@router.post("/register")
async def register_add(request: Request):
    body = await _body(request)
    try:
        e = await asyncio.to_thread(reg.add, _uo.current_user_id(request),
                                    str(body.get("direction") or ""), body)
    except reg.RegisterError as err:
        raise HTTPException(400, str(err)) from None
    return _view(e)


@router.get("/register/{entry_id}")
async def register_get(entry_id: str, request: Request):
    """一筆登記；通知單的連表單內容一起給（再編輯用）。"""
    require_uuid_hex(entry_id, "entry_id")
    e = await asyncio.to_thread(lambda: reg.get(entry_id=entry_id, **_who(request)))
    if not e:
        raise HTTPException(404, _GONE)
    return {**_view(e), "notice": e["notice"]}


@router.post("/register/{entry_id}")
async def register_update(entry_id: str, request: Request):
    """改有送來的欄位。`recipients` 每一位的 `state`：waiting / received / paper；全部確認過就自動標成辦畢。"""
    require_uuid_hex(entry_id, "entry_id")
    body = await _body(request)
    try:
        e = await asyncio.to_thread(lambda: reg.update(entry_id=entry_id, raw=body, **_who(request)))
    except reg.RegisterError as err:
        raise HTTPException(400, str(err)) from None
    if not e:
        raise HTTPException(404, _GONE)
    return _view(e)


@router.delete("/register/{entry_id}")
async def register_delete(entry_id: str, request: Request):
    require_uuid_hex(entry_id, "entry_id")
    if not await asyncio.to_thread(lambda: reg.delete(entry_id=entry_id, **_who(request))):
        raise HTTPException(404, _GONE)
    return {"ok": True}
