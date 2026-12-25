"""公文發文補齊（v1.17.93）的畫面，用真的瀏覽器走一次：填通知單 → 下載交換包並登記 → 登記頁標記接收 →
打開通知單再編輯；手機寬度不橫向捲動。

公文那邊的交換包視窗在 `test_official_doc_org_picker_browser.py`。伺服器沿用 `test_official_doc_e2e_kb` 的 `live`。設 `JTDT_SHOT_DIR` 會順便存截圖。
"""
from __future__ import annotations

import base64
import json
import os
import pathlib

import pytest

from tests.test_official_doc_e2e_kb import _js, _wait, live  # noqa: F401

VALUES = {"org": "嘉禾市資訊局", "subject": "資訊系統汰換工作會議", "date": "2027-01-15", "start": "14:30", "end": "16:00",
          "place": "本局第一會議室", "host": "王○○", "host_title": "局長", "attendees": "嘉禾市政府、安心電腦股份有限公司",
          "cc": "本局秘書室", "notes": "請攜帶會議資料。\n會議室不提供紙杯。"}
CODES = {"嘉禾市資訊局": "Q3", "嘉禾市政府": "Q1"}


def _go(send, port, path, ready):
    send("Page.navigate", {"url": f"http://127.0.0.1:{port}/tools/official-doc/{path}"})
    assert _wait(send, f"document.readyState === 'complete' && ({ready})", 60), path


def _shot(send, name):
    d = os.environ.get("JTDT_SHOT_DIR")
    if d:
        r = send("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": True})
        data = (r.get("result") or r)["data"]
        pathlib.Path(d, name + ".png").write_bytes(base64.b64decode(data))


def _fill_and_make(send, values):
    _js(send, f"""(function () {{ var v = {json.dumps(values)}, f = document.getElementById('odnForm');
        Object.keys(v).forEach(function (k) {{ f.elements[k].value = v[k]; }});
        window.OrgPicker.restore({json.dumps(CODES)});
        document.getElementById('odnMake').click(); return true; }})()""")


def _catch_downloads(send):
    """下載不真的存檔，只記檔名。"""
    _js(send, """(function () { window.__dl = [];
        HTMLAnchorElement.prototype.click = function () { window.__dl.push(this.download); }; return true; })()""")


def test_notice_to_register_and_back(live):  # noqa: F811
    port, send, errs = live
    _go(send, port, "notice", "!!window.OrgPicker")
    _fill_and_make(send, {**VALUES, "host": ""})
    assert _wait(send, "!document.getElementById('odnErr').hidden", 20)
    assert _js(send, "document.getElementById('odnErr').textContent") == "還沒填：主持人。"
    _fill_and_make(send, VALUES)
    assert _wait(send, "!document.getElementById('odnOut').hidden", 20)
    assert "（星期五）下午2時30分" in _js(send, "document.getElementById('odnText').textContent")
    assert "放進交換表單" in _js(send, "document.getElementById('odnRcpt').textContent")
    _shot(send, "notice")

    _catch_downloads(send)
    _js(send, "document.getElementById('odnReg').checked = true; document.getElementById('odnPack').click(); true")
    assert _wait(send, "window.__dl.length === 1 && !document.getElementById('odnPack').disabled", 60)
    assert _js(send, "window.__dl[0]").endswith(".zip")
    assert _js(send, "document.getElementById('odnReg').checked") is False, "再下載一次不可以重複登記"
    # 改了內容，舊的結果要收起來
    _js(send, "(function(){var p=document.getElementById('odn_place');p.value='x';p.dispatchEvent(new Event('input',{bubbles:true}));return true;})()")
    assert _js(send, "document.getElementById('odnOut').hidden") is True

    _go(send, port, "register", "document.querySelectorAll('#odrRows tr').length === 1")
    row = _js(send, "document.getElementById('odrRows').textContent")
    assert "資訊系統汰換工作會議" in row and "1 個機關等確認" in row, row
    _shot(send, "register")
    _js(send, "document.querySelector('#odrRows [title=\"編輯\"]').click(); true")
    assert _wait(send, "document.querySelectorAll('#odrFRcpt select').length === 2", 10)
    _shot(send, "register-edit")
    _js(send, """(function () { var s = document.querySelector('#odrFRcpt select'); s.value = 'received';
        document.getElementById('odrSave').click(); return true; })()""")
    assert _wait(send, "document.getElementById('odrCard').hidden && !document.getElementById('odrEmpty').hidden", 20), \
        "每個機關都確認過就自動辦畢，不在「辦理中」裡"

    eid = _js(send, """(async function () { var r = await fetch('/tools/official-doc/register/list');
        return (await r.json()).entries[0].id; })()""")
    _go(send, port, "register?id=" + eid, "document.querySelectorAll('#odrRows tr.hit').length === 1")
    _go(send, port, "notice?from=" + eid, "document.getElementById('odn_place').value === '本局第一會議室'")
    assert _js(send, "window.OrgPicker.collect()") == CODES
    assert not errs, errs


def test_new_entry_by_hand_and_delete(live):  # noqa: F811
    port, send, errs = live
    _go(send, port, "register", "!!window.enhanceJtSelects")
    before = _js(send, "document.querySelectorAll('#odrRows tr').length")
    _js(send, "document.getElementById('odrNew').click(); true")
    _js(send, """(function () { document.getElementById('odrFSubj').value = '<b>手動</b>登記';
        document.getElementById('odrFDue').value = '2020-01-02'; document.getElementById('odrSave').click(); return true; })()""")
    assert _wait(send, f"document.querySelectorAll('#odrRows tr').length === {before + 1}", 20)
    assert _js(send, "!document.querySelector('#odrRows b')")
    assert "2020/01/02" in _js(send, "document.querySelector('#odrRows .odr-dl.over').textContent")
    _js(send, "window.showConfirm = function () { return Promise.resolve(true); };"
              "document.querySelector('#odrRows [title=\"刪除\"]').click(); true")
    assert _wait(send, f"document.querySelectorAll('#odrRows tr').length === {before}", 20)
    assert not errs, errs


@pytest.mark.parametrize("path,ready", [("notice", "!!window.OrgPicker"), ("register", "!!window.enhanceJtSelects")])
def test_narrow_screen_does_not_scroll_sideways(live, path, ready):  # noqa: F811
    port, send, _errs = live
    send("Emulation.setDeviceMetricsOverride", {"width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True})
    try:
        _go(send, port, path, ready)
        assert _js(send, "document.documentElement.scrollWidth") <= 390
        _shot(send, path + "-mobile")
    finally:
        send("Emulation.clearDeviceMetricsOverride", {})
