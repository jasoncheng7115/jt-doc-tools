"""「我的工作區 → 交給工具」（v1.17.70，使用者 2026-12-13）：`app/core/tool_inputs.py` 與 `/workspace/api/handoff-tools`。

* 對照表要跟工具頁實際的上傳框一致：渲染每一支工具頁，第一個上傳框的 `accept` 換算成副檔名，跟表上的一樣
  （改了上傳框沒改表就紅；用共用上傳元件、會接收 `?from_ws=` 的工具都要在表上，不在的要寫理由）
* API 只列這個人能用、收得了這個格式的工具；別人的檔、不存在的檔 404
"""
from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from app import main as app_main
from app.core import tool_inputs

_IMG = {".png", ".jpg", ".jpeg", ".tif", ".tiff"}

#: 用共用上傳元件、但**刻意不列**在「交給工具」的（寫理由）
_NOT_LISTED = {
    "aes-zip": "已停用的工具",
}


def _norm(accept: str) -> set[str]:
    out: set[str] = set()
    for a in (accept or "").split(","):
        a = a.strip().lower()
        if not a:
            continue
        if a == "application/pdf":
            out.add(".pdf")
        elif a == "image/*":
            out |= _IMG
        elif "/" not in a:
            out.add(a)
    return out


@pytest.fixture(scope="module")
def pages():
    c = TestClient(app_main.app)
    out = {}
    for t in app_main.tools:
        if not t.metadata.enabled:
            continue
        r = c.get(f"/tools/{t.metadata.id}/")
        if r.status_code != 200:
            continue
        m = re.search(r'<div class="file-upload"[^>]*data-accept="([^"]*)"', r.text)
        out[t.metadata.id] = {"accept": m.group(1) if m else None, "fileupload": "new FileUpload(" in r.text}
    return out


def test_the_table_matches_each_tools_upload_box(pages):
    wrong = []
    for tid, exts in tool_inputs.TOOL_INPUTS.items():
        p = pages.get(tid)
        assert p is not None, f"表上的 {tid} 不是一支開著的工具"
        assert p["fileupload"], f"{tid} 沒有用共用上傳元件，收不到 ?from_ws=，不該在表上"
        if _norm(p["accept"]) != set(exts):
            wrong.append(f"{tid}: 頁面 {sorted(_norm(p['accept']))} / 表 {sorted(exts)}")
    assert not wrong, "交給工具的格式表跟工具頁的上傳框不一致：\n  " + "\n  ".join(wrong)


def test_every_shared_upload_tool_is_listed_or_explained(pages):
    dyn = set(tool_inputs.all_tools())
    missing = [tid for tid, p in pages.items()
               if p["fileupload"] and p["accept"] and tid not in dyn and tid not in _NOT_LISTED]
    assert not missing, f"這些工具用共用上傳元件（收得到 ?from_ws=）卻沒列在 tool_inputs：{missing}"


def test_dynamic_tools_use_their_own_constants():
    from app.core import audio_formats, office_editor
    t = tool_inputs.all_tools()
    assert set(t["office-editor"]) == set(office_editor.EDIT_EXTS)
    assert set(t["meeting-transcribe"]) == set(audio_formats.AUDIO_EXTS)
    assert tool_inputs.accepts("pdf-compress", ".PDF") and not tool_inputs.accepts("pdf-compress", ".docx")
    assert not tool_inputs.accepts("no-such-tool", ".pdf") and not tool_inputs.accepts("pdf-compress", "")


@pytest.fixture
def env(admin_session):
    import fitz
    from app.core import permissions, user_manager, workspace as ws
    ws.save_settings({"enabled": True})
    a = user_manager.create_local("ti-alice", "Alice", "UserPass1234")
    b = user_manager.create_local("ti-bob", "Bob", "UserPass1234")
    doc = fitz.open(); doc.new_page()
    pdf = ws.save_bytes_for_key(f"u{a}", doc.tobytes(), "報告.pdf", user_label="ti-alice@local")
    from app.core import sessions
    def client(uid):
        tok, _ = sessions.issue(uid, remember=False, ip="127.0.0.1", ua="pytest")
        c = TestClient(app_main.app); c.cookies.set(sessions.COOKIE_NAME, tok); return c
    yield {"a": a, "b": b, "pdf": pdf["file_id"], "ca": client(a), "cb": client(b), "perm": permissions}


def test_handoff_menu_lists_usable_tools_for_the_format(env):
    e = env
    r = e["ca"].get(f"/workspace/api/handoff-tools?file_id={e['pdf']}")
    assert r.status_code == 200, r.text
    ids = [t["id"] for t in r.json()["tools"]]
    assert "pdf-compress" in ids and "pdf-merge" in ids
    assert "doc-translate" not in ids and "meeting-summary" not in ids, "收不了 PDF 的不列"
    assert all(t["url"] == f"/tools/{t['id']}/" for t in r.json()["tools"])
    # 拿掉這個人的權限：不列
    e["perm"].set_subject_roles("user", str(e["a"]), [])
    e["perm"].grant_tool("user", str(e["a"]), "pdf-merge")
    e["perm"].invalidate_cache()
    ids = [t["id"] for t in e["ca"].get(f"/workspace/api/handoff-tools?file_id={e['pdf']}").json()["tools"]]
    assert ids == ["pdf-merge"], ids


def test_handoff_menu_only_for_own_files(env):
    e = env
    assert e["cb"].get(f"/workspace/api/handoff-tools?file_id={e['pdf']}").status_code == 404
    assert e["ca"].get("/workspace/api/handoff-tools?file_id=" + "0" * 32).status_code == 404
    assert e["ca"].get("/workspace/api/handoff-tools?file_id=../x").status_code == 404
