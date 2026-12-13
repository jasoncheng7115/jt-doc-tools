"""事務機掃描：掃完轉向（v1.17.69）。

客戶的 RICOH IM C2500（A3 機種）平台玻璃以長邊為「寬」：A4 直放掃出來半邊空白，橫放才滿版、但內容轉了 90°。
加「轉向」選項（不轉 / 向右 90° / 180° / 向左 90°，順時針度數），掃完在存檔之前轉好：

* 設定只收 0 / 90 / 180 / 270，不送給設備（ScanSettings XML 不變）；
* PDF：頁面尺寸跟著轉、內容方向正確、/Rotate 維持 0（用印、OCR 等工具對 /Rotate 處理不一）；
* JPEG：像素轉好、解析度照原本；
* 暫存再合併的流程每次掃描各自轉好，合併後方向照舊；
* 轉向記在那台事務機的偏好（跟著帳號；共用事務機每個人各記各的）。
不對真的事務機送 ScanJobs：全部用假的 eSCL 設備。
"""
from __future__ import annotations

import io

import fitz
import pytest

from app.core import mfp_escl as E
from app.core import mfp_output
from tests.test_mfp_escl import Fake, caps_xml, fake  # noqa: F401
from tests.test_mfp_fetch_tool import fake_probe  # noqa: F401
from tests.test_mfp_shared_and_scan import (  # noqa: F401
    API, _make_shared, _own_device, _wait_scan, escl_probe, fake_scan, people,
)


def _landscape_pdf_with_mark() -> bytes:
    """A4 橫放（842×595）、左上角一塊黑：轉向後看黑塊跑到哪個角。"""
    d = fitz.open()
    pg = d.new_page(width=842, height=595)
    pg.draw_rect(fitz.Rect(0, 0, 80, 80), color=(0, 0, 0), fill=(0, 0, 0))
    b = d.tobytes()
    d.close()
    return b


def _landscape_jpeg_with_mark(dpi=300) -> bytes:
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (1200, 800), "white")
    ImageDraw.Draw(im).rectangle((0, 0, 150, 150), fill="black")
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=90, dpi=(dpi, dpi))
    return buf.getvalue()


def _dark_corner_pdf(path) -> str:
    with fitz.open(str(path)) as d:
        pg = d[0]
        assert pg.rotation == 0, "要真的轉好，不可以只設 /Rotate"
        pix = pg.get_pixmap()
        w, h = pix.width, pix.height
        cs = {"TL": (5, 5), "TR": (w - 6, 5), "BL": (5, h - 6), "BR": (w - 6, h - 6)}
        dark = [k for k, (x, y) in cs.items() if pix.pixel(x, y)[0] < 60]
    assert len(dark) == 1, dark
    return dark[0]


def _dark_corner_img(im) -> str:
    w, h = im.size
    cs = {"TL": (5, 5), "TR": (w - 6, 5), "BL": (5, h - 6), "BR": (w - 6, h - 6)}
    dark = [k for k, xy in cs.items() if im.convert("L").getpixel(xy) < 60]
    assert len(dark) == 1, dark
    return dark[0]


def _scan(f, tmp_path, opts):
    caps = E.parse_capabilities(f.caps)
    return E.scan("127.0.0.1", "127.0.0.1", "http", f.port, caps, opts, tmp_path / "w")


# --------------------------------------------------------------------- 設定

def test_rotate_is_validated_and_not_sent_to_the_device():
    caps = E.parse_capabilities(caps_xml())
    xml0, eff0 = E.build_settings(caps, {"source": "platen"})
    assert eff0["rotate"] == 0
    for r in (0, 90, 180, 270, "90"):
        xml, eff = E.build_settings(caps, {"source": "platen", "rotate": r})
        assert eff["rotate"] == int(r)
        assert xml == xml0, "轉向不送給設備"
    for bad in (45, 360, -90, "x", True, [90]):
        with pytest.raises(E.ScanError) as e:
            E.build_settings(caps, {"source": "platen", "rotate": bad})
        assert e.value.code == "SCAN_OPTION_INVALID" and e.value.detail == {"field": "rotate"}, bad


# --------------------------------------------------------------------- 掃描結果

@pytest.mark.parametrize("deg, corner, size", [
    (0, "TL", (842, 595)),
    (90, "TR", (595, 842)),      # 順時針 90°：左上角跑到右上角，A4 橫放 → 直式
    (180, "BR", (842, 595)),
    (270, "BL", (595, 842)),
])
def test_pdf_is_rotated_before_saving(fake, tmp_path, deg, corner, size):
    fake.docs = [_landscape_pdf_with_mark()]
    res = _scan(fake, tmp_path, {"source": "platen", "rotate": deg})
    with fitz.open(res["path"]) as d:
        r = d[0].rect
        assert (round(r.width), round(r.height)) == size
    assert _dark_corner_pdf(res["path"]) == corner
    assert res["settings"]["rotate"] == deg


@pytest.mark.parametrize("deg, corner, size", [(90, "TR", (800, 1200)), (180, "BR", (1200, 800)), (270, "BL", (800, 1200))])
def test_jpeg_pixels_are_rotated_and_keep_the_resolution(fake, tmp_path, deg, corner, size):
    from PIL import Image
    fake.caps = caps_xml(adf=True)
    fake.doc_type = "image/jpeg"
    fake.docs = [_landscape_jpeg_with_mark()]
    res = _scan(fake, tmp_path, {"source": "adf", "format": "jpeg", "rotate": deg})
    with Image.open(res["files"][0]["path"]) as im:
        assert im.size == size
        assert round(im.info["dpi"][0]) == 300
        assert _dark_corner_img(im) == corner


def test_jpeg_pages_merged_into_pdf_are_rotated(fake, tmp_path):
    """只能出 JPEG 的設備、存成 PDF：合成之後再轉（每頁都轉）。"""
    fake.caps = caps_xml(adf=True, formats=("image/jpeg",))
    fake.doc_type = "image/jpeg"
    fake.docs = [_landscape_jpeg_with_mark(), _landscape_jpeg_with_mark()]
    res = _scan(fake, tmp_path, {"source": "adf", "resolution": 300, "rotate": 90})
    with fitz.open(res["path"]) as d:
        assert d.page_count == 2
        assert all(p.rect.height > p.rect.width and p.rotation == 0 for p in d)
    assert _dark_corner_pdf(res["path"]) == "TR"


def test_rotate_rejects_bad_values_and_broken_files(tmp_path):
    p = tmp_path / "x.pdf"
    p.write_bytes(b"%PDF-1.4 not really")
    with pytest.raises(mfp_output.OutputError):
        mfp_output.rotate(p, "pdf", 90)
    with pytest.raises(mfp_output.OutputError):
        mfp_output.rotate(p, "pdf", 45)
    mfp_output.rotate(p, "pdf", 0)      # 不轉＝不碰檔案
    assert p.read_bytes() == b"%PDF-1.4 not really"


# --------------------------------------------------------------------- 偏好（跟著帳號）

def test_rotate_is_remembered_per_device_and_per_person(people, fake_scan):
    p = people
    a = p["a"]
    cid = _own_device(a)
    assert a.get(f"{API}/connections/{cid}/prefs", params={"kind": "scan"}).json()["prefs"] == {}
    r = a.post(f"{API}/connections/{cid}/scan", json={"source": "platen", "rotate": 90})
    assert r.status_code == 202, r.text
    s = _wait_scan(a, r.json()["scan"]["id"])
    assert s["status"] == "done"
    assert fake_scan["calls"][-1]["opts"]["rotate"] == 90, "轉向要交給掃描流程"
    assert a.get(f"{API}/connections/{cid}/prefs", params={"kind": "scan"}).json()["prefs"]["rotate"] == 90
    # 改回不轉也記得住（0 不是「沒設」）
    r = a.post(f"{API}/connections/{cid}/scan", json={"source": "platen", "rotate": 0})
    _wait_scan(a, r.json()["scan"]["id"])
    assert a.get(f"{API}/connections/{cid}/prefs", params={"kind": "scan"}).json()["prefs"]["rotate"] == 0
    # 不合法的值：掃描 400、偏好不動；直接寫偏好也只收合法值
    assert a.post(f"{API}/connections/{cid}/scan", json={"source": "platen", "rotate": 45}).status_code == 400
    a.put(f"{API}/connections/{cid}/prefs", json={"kind": "scan", "patch": {"rotate": 45}})
    assert a.get(f"{API}/connections/{cid}/prefs", params={"kind": "scan"}).json()["prefs"]["rotate"] == 0


def test_shared_device_rotate_is_per_member(people, fake_scan):
    p = people
    cid = _make_shared(p["admin"])
    r = p["admin"].put(f"{API}/shared/{cid}/members", json={"members": [
        {"type": "user", "key": str(p["ua"])}, {"type": "user", "key": str(p["ub"])}]})
    assert r.status_code == 200, r.text
    r = p["a"].post(f"{API}/connections/{cid}/scan", json={"source": "platen", "rotate": 270})
    assert r.status_code == 202, r.text
    _wait_scan(p["a"], r.json()["scan"]["id"])
    assert p["a"].get(f"{API}/connections/{cid}/prefs", params={"kind": "scan"}).json()["prefs"]["rotate"] == 270
    assert "rotate" not in p["b"].get(f"{API}/connections/{cid}/prefs", params={"kind": "scan"}).json()["prefs"], \
        "共用事務機：每個人各記各的轉向"


def test_page_offers_the_rotate_option(people):
    html = people["a"].get("/tools/mfp-fetch/").text
    assert 'id="mfScanRotate"' in html and "rotate: Number(document.getElementById('mfScanRotate').value)" in html
    assert "prefs?kind=scan" in html


def test_held_scans_are_rotated_each_and_stay_rotated_when_merged(people, monkeypatch):
    """暫存再合併：每次掃描照自己那次的轉向轉好（這裡一次轉、一次不轉），合併後各頁方向照舊。"""
    from pathlib import Path

    from app.core import mfp_escl, workspace
    monkeypatch.setattr(workspace, "is_enabled", lambda: True)

    def scan(host, ip, scheme, port, caps, opts, workdir, on_progress=None, is_cancelled=None):
        Path(workdir).mkdir(parents=True, exist_ok=True)
        out = Path(workdir) / "scan.pdf"
        out.write_bytes(_landscape_pdf_with_mark())
        mfp_escl._rotate_or_fail(out, "pdf", opts.get("rotate") or 0)      # 真的 scan() 收尾做的事
        return {"path": out, "pages": 1, "bytes": out.stat().st_size,
                "settings": {"source": "platen", "resolution": 300, "rotate": opts.get("rotate")}, "tls_verified": None}
    monkeypatch.setattr(mfp_escl, "scan", scan)
    p = people
    cid = _own_device(p["a"])
    ids = []
    for deg in (90, 0):
        r = p["a"].post(f"{API}/connections/{cid}/scan", json={"source": "platen", "hold": True, "rotate": deg})
        assert r.status_code == 202, r.text
        ids.append(_wait_scan(p["a"], r.json()["scan"]["id"])["id"])
    m = p["a"].post(f"{API}/scans/merge", json={"pages": [[ids[0], 0], [ids[1], 0]]}).json()["scan"]
    meta = workspace.find_for_key(f"u{p['ua']}", m["workspace_file_id"])
    path = workspace._root() / f"u{p['ua']}" / m["workspace_file_id"] / f"file{meta['ext']}"
    with fitz.open(str(path)) as d:
        sizes = [(round(pg.rect.width), round(pg.rect.height)) for pg in d]
        assert all(pg.rotation == 0 for pg in d)
    assert sizes == [(595, 842), (842, 595)], "第一次轉成直式、第二次沒轉"
