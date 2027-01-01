"""PDF 的 `/OpenAction`：指定開檔時顯示哪一頁不是 JavaScript，不可以報、也不可以清掉；真的會執行的動作照樣要報。"""
from __future__ import annotations

import fitz
import pytest

from app.core.pdf_actions import open_action_runs


def _pdf(action: str, *, indirect: bool = False) -> bytes:
    doc = fitz.open()
    doc.new_page()
    page = doc.page_xref(0)
    value = action.replace("PAGE", f"{page} 0 R")
    if indirect:
        x = doc.get_new_xref()
        doc.update_object(x, value)
        value = f"{x} 0 R"
    if value:
        doc.xref_set_key(doc.pdf_catalog(), "OpenAction", value)
    return doc.tobytes()


CASES = [("", False), ("[PAGE /Fit]", False), ("<</S/GoTo/D[PAGE /Fit]>>", False),
         ("<</S/JavaScript/JS(app.alert\\(1\\))>>", True), ("<</S/Launch/F(a.exe)>>", True),
         ("<</S/GoTo/D[PAGE /Fit]/Next<</S/JavaScript/JS(x)>>>>", True)]


@pytest.mark.parametrize("indirect", [False, True])
@pytest.mark.parametrize("action, runs", CASES)
def test_only_real_actions_count(action, runs, indirect):
    data = _pdf(action, indirect=indirect and bool(action))
    assert open_action_runs(fitz.open(stream=data, filetype="pdf")) is runs


@pytest.mark.parametrize("action, runs", CASES[1:4])
def test_hidden_content_tool_keeps_the_view_setting(tmp_path, action, runs):
    data = _pdf(action)
    from app.tools.pdf_hidden_scan.router import _clean_sync
    from app.tools.pdf_hidden_scan.scan_core import _scan
    assert ("open-action" in {e["kind"] for e in _scan(fitz.open(stream=data, filetype="pdf"), data)["js_events"]}) is runs
    src, out = tmp_path / "a.pdf", tmp_path / "b.pdf"
    src.write_bytes(data)
    _clean_sync(src, out, {"js"})
    after = fitz.open(out)
    kept = after.xref_get_key(after.pdf_catalog(), "OpenAction")[0] != "null"
    assert after.page_count == 1 and kept is not runs, "顯示設定要留著，會執行的動作要清掉"
