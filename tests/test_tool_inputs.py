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


_INPUT = re.compile(r"<input\b[^>]*>", re.S)


def _inputs(html: str) -> dict[str, dict]:
    """頁面上每個 `<input type="file">`：id → accept、multiple。"""
    out = {}
    for tag in _INPUT.findall(html):
        if 'type="file"' not in tag:
            continue
        mid = re.search(r'\bid="([^"]+)"', tag)
        acc = re.search(r'\baccept="([^"]*)"', tag)
        if mid:
            out[mid.group(1)] = {"accept": acc.group(1) if acc else "", "multiple": bool(re.search(r"\smultiple\b", tag))}
    return out


def _receiver(html: str):
    """接收 `?from_ws=` 的上傳框：共用上傳元件的第一個，或掛「從工作區載入」按鈕
    （`attachWorkspaceLoadButton(按鈕, 輸入框)`）的那個輸入框。回 (種類, accept, multiple) 或 None。"""
    ins = _inputs(html)
    if "new FileUpload(" in html:
        m = re.search(r'<div class="file-upload" id="([^"]+)"[^>]*data-accept="([^"]*)"', html)
        if m:
            inp = ins.get(f"{m.group(1)}-input", {})
            return "fileupload", m.group(2), inp.get("multiple", False)
    m = re.search(r"attachWorkspaceLoadButton\((.*)", html)
    if not m:
        return None
    arg = m.group(1).split(",", 1)[1].strip() if "," in m.group(1) else ""
    arg = re.sub(r"\)\s*;?\s*$", "", arg).strip()
    idm = re.search(r"""(?:\$|getElementById)\(\s*['"]([^'"]+)['"]\s*\)""", arg)
    if idm:
        iid = idm.group(1)
    else:                                            # 變數：找 const fi = document.getElementById('x')
        v = re.search(r"(?:\b|,\s*)" + re.escape(arg) + r"""\s*=\s*(?:\$|document\.getElementById)\(\s*['"]([^'"]+)['"]""", html)
        if not v:
            return None
        iid = v.group(1)
    inp = ins.get(iid)
    return ("attach", inp["accept"], inp["multiple"]) if inp else None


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
        rec = _receiver(r.text)
        out[t.metadata.id] = {"accept": rec[1] if rec else None, "fileupload": bool(rec), "kind": rec and rec[0],
                              "multiple": bool(rec and rec[2])}
    return out


#: LLM 沒設定時整頁不畫上傳框的工具：渲染比對不到，改比對樣板原始碼
_NEEDS_LLM = {"translate-doc": "app/tools/translate_doc/templates/translate_doc.html"}


def test_llm_tools_table_matches_the_template_source():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    for tid, rel in _NEEDS_LLM.items():
        rec = _receiver((root / rel).read_text(encoding="utf-8"))
        assert rec and rec[0] == "attach", tid
        assert _norm(rec[1]) == set(tool_inputs.TOOL_INPUTS[tid]), (tid, rec)
        assert (tid in tool_inputs.MULTI) == rec[2], tid


def test_the_table_matches_each_tools_upload_box(pages):
    wrong = []
    for tid, exts in tool_inputs.TOOL_INPUTS.items():
        if tid in _NEEDS_LLM and not pages.get(tid, {}).get("fileupload"):
            continue
        p = pages.get(tid)
        assert p is not None, f"表上的 {tid} 不是一支開著的工具"
        assert p["fileupload"], f"{tid} 沒有共用上傳元件、也沒有掛「從工作區載入」，收不到 ?from_ws=，不該在表上"
        if _norm(p["accept"]) != set(exts):
            wrong.append(f"{tid}: 頁面 {sorted(_norm(p['accept']))} / 表 {sorted(exts)}")
    assert not wrong, "交給工具的格式表跟工具頁的上傳框不一致：\n  " + "\n  ".join(wrong)


def test_every_shared_upload_tool_is_listed_or_explained(pages):
    dyn = set(tool_inputs.all_tools())
    missing = [tid for tid, p in pages.items()
               if p["fileupload"] and p["accept"] and tid not in dyn and tid not in _NOT_LISTED]
    assert not missing, f"這些工具收得到 ?from_ws=（共用上傳元件或「從工作區載入」）卻沒列在 tool_inputs：{missing}"


def test_batch_handoff_only_lists_upload_boxes_that_take_several_files(pages):
    """「批次交給工具」只列收多個檔的上傳框（v1.17.71）。`MULTI` 要跟頁面上接收檔案的上傳框 `multiple` 一致。"""
    page_multi = {tid for tid, p in pages.items() if p["fileupload"] and p["multiple"]}
    want = {t for t in page_multi if t in tool_inputs.all_tools()}
    assert set(tool_inputs.MULTI) == want, (sorted(set(tool_inputs.MULTI) - want), sorted(want - set(tool_inputs.MULTI)))


def test_custom_upload_tools_are_offered(pages):
    """使用者 2026-12-14：選圖片時「圖片轉 PDF」不在清單上 —— 自己寫上傳框的工具也要收（`attachWorkspaceLoadButton`）。"""
    for tid in ("image-to-pdf", "scan-merge", "einvoice-scan", "transit-proof", "business-card-reader"):
        assert pages[tid]["kind"] == "attach", (tid, pages.get(tid))
        assert tid in tool_inputs.all_tools(), tid
    assert tool_inputs.accepts("image-to-pdf", ".png") and tool_inputs.accepts("image-to-pdf", ".jpg")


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



def test_batch_menu_needs_every_format_and_a_multi_file_tool(env):
    import fitz
    from app.core import workspace as ws
    e = env
    doc = fitz.open(); doc.new_page()
    pdf2 = ws.save_bytes_for_key(f"u{e['a']}", doc.tobytes(), "附件.pdf", user_label="ti-alice@local")["file_id"]
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 8, 8), False)
    png = ws.save_bytes_for_key(f"u{e['a']}", pix.tobytes("png"), "圖.png", user_label="ti-alice@local")["file_id"]
    r = e["ca"].get(f"/workspace/api/handoff-tools?file_ids={e['pdf']},{pdf2}")
    assert r.status_code == 200, r.text
    ids = [t["id"] for t in r.json()["tools"]]
    assert "pdf-merge" in ids and "pdf-compress" not in ids, "批次只列收多個檔的工具"
    assert all(t in tool_inputs.MULTI for t in ids)
    ids = [t["id"] for t in e["ca"].get(f"/workspace/api/handoff-tools?file_ids={e['pdf']},{png}").json()["tools"]]
    assert "scan-merge" in ids and "pdf-merge" not in ids and "image-to-pdf" not in ids, ids
    ids = [t["id"] for t in e["ca"].get(f"/workspace/api/handoff-tools?file_id={png}").json()["tools"]]
    assert "image-to-pdf" in ids, "選圖片時要有圖片轉 PDF"
    # 別人的檔、重複、超過 50 個、格式不對 → 404
    assert e["cb"].get(f"/workspace/api/handoff-tools?file_ids={e['pdf']},{pdf2}").status_code == 404
    assert e["ca"].get(f"/workspace/api/handoff-tools?file_ids={e['pdf']},{e['pdf']}").status_code == 404
    assert e["ca"].get("/workspace/api/handoff-tools?file_ids=" + ",".join(["a" * 32] * 51)).status_code == 404
    assert e["ca"].get(f"/workspace/api/handoff-tools?file_ids={e['pdf']},../x").status_code == 404
