"""使用者看到的錯誤訊息：不出現整串 JSON、不露出伺服器路徑、照介面語言。

以前三種都有：上傳壞檔時畫面印出 `{"detail":"…"}`；作業失敗原因是 PyMuPDF 的
英文例外加暫存檔完整路徑；英文介面的作業清單仍寫「3 個檔案」。
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


# ---- 作業失敗原因 ----------------------------------------------------------

def test_broken_file_exception_becomes_a_sentence():
    import fitz
    from app.config import settings
    from app.core import user_errors as ue
    settings.temp_dir.mkdir(parents=True, exist_ok=True)
    bad = settings.temp_dir / "user_errors_broken.pdf"
    bad.write_bytes(b"not a pdf")
    try:
        with pytest.raises(Exception) as ei:       # 用真的例外，不是照印象編的字串
            fitz.open(str(bad))
    finally:
        bad.unlink(missing_ok=True)
    assert ue.friendly(ei.value) == ue.BROKEN_FILE_MESSAGE


def test_temp_paths_are_reduced_to_the_file_name():
    from app.config import settings
    from app.core.user_errors import friendly, strip_temp_paths
    p = settings.temp_dir / "job1" / "in put.pdf"
    out = friendly(f"soffice 無法轉換 {p}：逾時")
    assert str(settings.temp_dir) not in out and "put.pdf" in out and "逾時" in out
    # 設定頁刻意寫出來的路徑不能被吃掉
    assert strip_temp_paths("請修改 /etc/hosts") == "請修改 /etc/hosts"
    assert friendly(None) == ""


def test_failed_job_shows_the_friendly_reason():
    from app.config import settings
    from app.core.job_manager import job_manager

    def boom(job):
        raise RuntimeError(f"Failed to open file '{settings.temp_dir}/split_x_in.pdf'.")

    job = job_manager.submit("pdf-split", boom)
    end = time.time() + 30
    while time.time() < end and job.status not in ("error", "done"):
        time.sleep(0.02)
    time.sleep(0.05)
    from app.core.user_errors import BROKEN_FILE_MESSAGE
    end = time.time() + 10
    while time.time() < end and job.error != BROKEN_FILE_MESSAGE:
        time.sleep(0.02)
    assert job.status == "error" and job.error == BROKEN_FILE_MESSAGE


# ---- 作業清單的「N 個檔案」 --------------------------------------------------

@pytest.mark.parametrize("lang,want", [("zh-TW", "3 個檔案"), ("en", "3 file"), ("ja", "3"), ("th", "3")])
def test_file_count_follows_the_ui_language(lang, want):
    from starlette.requests import Request
    from app.main import _job_display_name
    req = Request({"type": "http", "method": "GET", "path": "/", "query_string": b"",
                   "headers": [(b"cookie", f"jtdt_locale={lang}".encode())]})
    got = _job_display_name(req, {"count": 3}, None)
    assert want in got
    if lang != "zh-TW":
        assert "個檔案" not in got


# ---- 前端 jtdtError --------------------------------------------------------

_NODE = shutil.which("node")

_HARNESS = """
globalThis.window = globalThis;
globalThis.tr = (s, ...v) => 'T:' + s.replace(/\\{(\\d+)\\}/g, (_, i) => v[i]);
globalThis.friendlyServerError = async () => 'TOO-BIG';
%s
const R = (status, body) => ({status, statusText: 'X', text: async () => body});
(async () => {
  const cases = %s;
  const out = [];
  for (const [s, b] of cases) out.push(await jtdtError(R(s, b)));
  console.log(JSON.stringify(out));
})();
"""


@pytest.mark.skipif(not _NODE, reason="沒有 node")
def test_jtdt_error_never_returns_raw_json(tmp_path):
    cases = [
        [400, json.dumps({"detail": "只支援 PDF"})],
        [422, json.dumps({"detail": [{"loc": ["body"], "msg": "缺欄位"}]})],
        [400, json.dumps({"detail": {"message": "檔案太多"}})],
        [500, "<html><body>nginx</body></html>"],
        [502, ""],
        [413, "whatever"],
        [400, json.dumps({"other": 1})],
        [400, "純文字"],
    ]
    js = tmp_path / "t.js"
    js.write_text(_HARNESS % ((ROOT / "static/js/error_format.js").read_text(encoding="utf-8"),
                              json.dumps(cases)), encoding="utf-8")
    r = subprocess.run([_NODE, str(js)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr[:500]
    got = json.loads(r.stdout)
    assert got == ["T:只支援 PDF", "T:缺欄位", "T:檔案太多", "T:伺服器錯誤（HTTP 500）",
                   "HTTP 502 X", "TOO-BIG", "HTTP 400 X", "T:純文字"]


# ---- 模板不可以直接顯示回應本文 ------------------------------------------------

#: 這幾行拿的不是錯誤訊息（CSS、匯入檔），或前面已經先試過 `jtdtError`。
_RAW_TEXT_OK = {
    "image_to_pdf.html": 2,
    "meeting_summary.html": 1,
    "translation_glossary.html": 1,
}


def test_templates_do_not_show_the_raw_response_body():
    seen, bad = 0, []
    for p in sorted((ROOT / "app").rglob("templates/**/*.html")):
        text = p.read_text(encoding="utf-8")
        seen += 1
        n = len(re.findall(r"await\s+\w+\.text\(\)", text))
        if n > _RAW_TEXT_OK.get(p.name, 0):
            bad.append(f"{p.name}: {n}")
    assert seen > 80
    assert not bad, "改用 `await jtdtError(r)`，不要直接顯示 `await r.text()`：" + "、".join(bad)
