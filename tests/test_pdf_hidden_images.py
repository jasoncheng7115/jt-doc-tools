"""頁面上看不到的圖片：掃描、清除、擷取時標示；浮水印的壓平與圖片浮水印。"""
from __future__ import annotations

import io
import json
import zipfile

import fitz
import pytest
from PIL import Image

from app.core import pdf_flatten, pdf_hidden_images as H


def _png(color, size=(300, 200)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def _doc():
    d = fitz.open()
    p = d.new_page()
    p.insert_text((72, 72), "visible text")
    p.insert_image(fitz.Rect(72, 100, 372, 300), stream=_png("blue"))
    return d, p


def _set_contents(d, p, data):
    x = d.get_new_xref()
    d.update_object(x, "<<>>")
    d.update_stream(x, data)
    d.xref_set_key(p.xref, "Contents", f"{x} 0 R")


def _unused(size=(300, 200)):
    """第 1 頁的資源多列一張紅圖，內容沒有畫它。"""
    d, p = _doc()
    before = p.read_contents()
    p.insert_image(fitz.Rect(400, 400, 500, 500), stream=_png("red", size))
    _set_contents(d, p, before)
    return d.tobytes()


def _scan(data):
    with fitz.open(stream=data) as d:
        return H.scan(d, data)


def _clean(data):
    with fitz.open(stream=data) as d:
        n = H.remove(d)
        return n, d.tobytes(garbage=4, deflate=True, clean=True)


def _images(data):
    with fitz.open(stream=data) as d:
        return [H._size(d, x) for x in range(1, d.xref_length()) if d.xref_is_image(x)]


def _pixels(data):
    with fitz.open(stream=data) as d:
        return [p.get_pixmap(dpi=60).samples for p in d]


def test_unused_image_is_found_with_thumbnail_and_removed():
    data = _unused()
    rows = _scan(data)
    assert [(r["reason"], r["pages"], r["width"], r["height"]) for r in rows] == [("unused", [1], 300, 200)]
    assert rows[0]["thumb"].startswith("data:image/png;base64,")
    n, out = _clean(data)
    assert n == 1 and _images(out) == [[300, 200]] and _scan(out) == []
    assert _pixels(out) == _pixels(data), "清除不可以改變畫面"


def test_outside_page_and_tiny():
    for rect, reason in ((fitz.Rect(2000, 2000, 2100, 2100), "outside-page"), (fitz.Rect(10, 10, 11, 11), "tiny")):
        d, p = _doc()
        p.insert_image(rect, stream=_png("red"))
        data = d.tobytes()
        assert [r["reason"] for r in _scan(data)] == [reason]
        n, out = _clean(data)
        assert n == 1 and _scan(out) == [] and [300, 200] in _images(out) and _images(out).count([300, 200]) == 1


def test_orphan_page_image():
    d, _ = _doc()
    q = d.new_page()
    q.insert_image(fitz.Rect(0, 0, 300, 200), stream=_png("red"))
    d.delete_page(1)
    data = d.tobytes()
    assert [r["reason"] for r in _scan(data)] == ["orphan"]
    assert _images(_clean(data)[1]) == [[300, 200]]


def test_image_left_in_an_earlier_version(tmp_path):
    f = tmp_path / "v.pdf"
    d, p = _doc()
    p.insert_image(fitz.Rect(72, 400, 372, 600), stream=_png("red", (320, 200)))
    d.save(f)
    d = fitz.open(f)
    x = next(i[0] for i in d[0].get_images() if i[2] == 320)
    d[0].replace_image(x, stream=_png("green", (310, 200)))
    d.saveIncr()
    d.close()
    data = f.read_bytes()
    rows = _scan(data)
    assert [(r["reason"], r["width"]) for r in rows] == [("old-version", 320)] and rows[0]["thumb"]
    assert _scan(_clean(data)[1]) == []


@pytest.mark.parametrize("case", ["plain", "form", "rot90", "rot270", "crop", "annot", "alpha", "escaped", "twice"])
def test_visible_images_are_not_reported(case):
    d, p = _doc()
    if case == "form":
        s = fitz.open()
        s.new_page().insert_image(fitz.Rect(0, 0, 300, 200), stream=_png("green"))
        p.show_pdf_page(fitz.Rect(100, 400, 300, 600), s, 0)
    elif case.startswith("rot"):
        p.set_rotation(int(case[3:]))
    elif case == "crop":
        p.set_cropbox(fitz.Rect(50, 50, 400, 400))
    elif case == "annot":
        p.add_stamp_annot(fitz.Rect(300, 500, 400, 600), stamp=_png("purple"))
    elif case == "alpha":
        buf = io.BytesIO()
        Image.new("RGBA", (300, 200), (255, 0, 0, 90)).save(buf, "PNG")
        p.insert_image(fitz.Rect(100, 400, 300, 500), stream=buf.getvalue())
    elif case == "escaped":
        n = p.get_images()[0][7]
        _set_contents(d, p, p.read_contents().replace(f"/{n} Do".encode(), f"/#{ord(n[0]):02x}{n[1:]} Do".encode()))
    elif case == "twice":                       # 同一張圖一處看得到、一處在頁面外
        p.insert_image(fitz.Rect(2000, 2000, 2100, 2100), xref=p.get_images()[0][0])
    assert _scan(d.tobytes()) == []


def test_draw_operator_inside_string_or_comment_does_not_count():
    d, p = _doc()
    p.insert_image(fitz.Rect(1, 1, 99, 99), stream=_png("red"))
    op = f"/{p.get_images()[1][7]} Do".encode()
    _set_contents(d, p, p.read_contents().replace(op, b"BT (" + op + rb" \) ) Tj ET % " + op + b"\n"))
    assert [r["reason"] for r in _scan(d.tobytes())] == ["unused"]


def test_resources_shared_by_pages():
    """兩頁共用同一份資源、各畫一張：都看得到。"""
    d, p = _doc()
    p.insert_image(fitz.Rect(1, 1, 99, 99), stream=_png("red"))
    a, b = [i[7] for i in p.get_images()]
    q = d.new_page()
    p = d[0]
    d.xref_set_key(q.xref, "Resources", d.xref_get_key(p.xref, "Resources")[1])
    _set_contents(d, p, f"q 100 0 0 100 50 50 cm /{a} Do Q".encode())
    _set_contents(d, q, f"q 100 0 0 100 50 50 cm /{b} Do Q".encode())
    assert _scan(d.tobytes()) == []


def test_flatten_keeps_look_and_size_and_drops_everything_else(tmp_path):
    d, p = _doc()
    p.set_rotation(90)
    d.set_metadata({"author": "someone"})
    src, dst = tmp_path / "a.pdf", tmp_path / "b.pdf"
    d.save(src)
    assert pdf_flatten.flatten(src, dst, 150) == 1
    with fitz.open(src) as a, fitz.open(dst) as b:
        assert b[0].rect == a[0].rect and not b[0].get_text().strip() and not b.metadata.get("author")
        assert len(b[0].get_images()) == 1
        x, y = a[0].get_pixmap(dpi=40), b[0].get_pixmap(dpi=40)
        assert (x.width, x.height) == (y.width, y.height)
        diff = sum(abs(m - n) for m, n in zip(x.samples, y.samples)) / len(x.samples)
        assert diff < 3
    assert pdf_flatten.clamp_dpi("x") == 200 and pdf_flatten.clamp_dpi(9999) == 300 and pdf_flatten.clamp_dpi(1) == 100


# ---- 端點

WM = "/tools/pdf-watermark/api/pdf-watermark"


def _file(data):
    return {"file": ("a.pdf", data, "application/pdf")}


def test_scan_api_and_clean(client):
    data = _unused()
    r = client.post("/tools/pdf-hidden-scan/api/pdf-hidden-scan", files=_file(data)).json()
    assert r["totals"]["hidden_images"] == 1 and "thumb" not in r["findings"]["hidden_images"][0]
    r = client.post("/tools/pdf-hidden-scan/api/pdf-hidden-scan", files=_file(data), data={"thumbs": "true"}).json()
    assert r["findings"]["hidden_images"][0]["thumb"]
    up = client.post("/tools/pdf-hidden-scan/scan", files=_file(data)).json()["upload_id"]
    r = client.post("/tools/pdf-hidden-scan/clean", json={"upload_id": up, "strip": ["hidden_images"]}).json()
    assert r["removed"]["hidden_images"] == 1
    assert _images(client.get(r["download_url"]).content) == [[300, 200]]


def test_extract_marks_images_not_visible(client):
    data = _unused()
    items = client.post("/tools/pdf-extract-images/extract", files=_file(data)).json()["items"]
    assert [(i["hidden"], i["hidden_reason"]) for i in items] == [(False, None), (True, "unused")]
    z = client.post("/tools/pdf-extract-images/api/pdf-extract-images", files=_file(data)).content
    assert zipfile.ZipFile(io.BytesIO(z)).namelist() == ["p001_img01.png", "p001_img02_hidden.png"]


def test_watermark_warns_unless_flattened(client):
    data = _unused()
    r = client.post(WM, files=_file(data), data={"text": "X"})
    assert json.loads(r.headers["X-JTDT-Warnings"]) == [{"code": "hidden_images", "count": 1}]
    r = client.post(WM, files=_file(data), data={"text": "X", "flatten": "true"})
    assert r.status_code == 200 and "X-JTDT-Warnings" not in r.headers and len(_images(r.content)) == 1
    d, _ = _doc()
    assert "X-JTDT-Warnings" not in client.post(WM, files=_file(d.tobytes()), data={"text": "X"}).headers


def test_image_watermark_only_uses_watermark_and_logo(client, monkeypatch, tmp_path):
    from app.core.asset_manager import asset_manager
    from app.core import asset_access

    class A:
        def __init__(self, i, t):
            self.id, self.type, self.name, self.is_default = i, t, t, False
    items = {str(n) * 32: A(str(n) * 32, t) for n, t in enumerate(("logo", "watermark", "stamp", "signature"))}
    png = _png("green", (400, 100))
    path = tmp_path / "logo.png"
    path.write_bytes(png)
    monkeypatch.setattr(asset_manager, "get", lambda i: items.get(i))
    monkeypatch.setattr(asset_manager, "list", lambda type=None: [a for a in items.values() if a.type == type])
    monkeypatch.setattr(asset_manager, "file_path", lambda a: path)
    got = client.get("/tools/pdf-watermark/api/images").json()["images"]
    assert sorted(i["type"] for i in got) == ["logo", "watermark"] and set(got[0]) == {"id", "name", "type", "is_default"}
    d, _ = _doc()
    data = d.tobytes()
    for i, a in items.items():
        r = client.post(WM, files=_file(data), data={"asset_id": i, "mode": "single", "rotation_deg": 0})
        assert r.status_code == (200 if a.type in ("logo", "watermark") else 400), a.type
    # 編號格式不對的，連查都不查
    monkeypatch.setattr(asset_manager, "get", lambda i: pytest.fail(f"不該拿去查：{i}"))
    for bad in ("../../etc/passwd", "0" * 31, "Z" * 32):
        assert client.post(WM, files=_file(data), data={"asset_id": bad}).status_code == 400, bad
    monkeypatch.setattr(asset_manager, "get", lambda i: items.get(i))
    monkeypatch.setattr(asset_access, "can_use_asset", lambda req, a: False)
    assert client.post(WM, files=_file(data), data={"asset_id": "0" * 32}).status_code == 400
    assert client.post(WM, files=_file(data), data={}).status_code == 400
    assert client.post(WM, files=_file(data), data={"text": "x", "asset_id": "0" * 32}).status_code == 400


def test_mcp_definitions():
    from app.mcp import registry, runner
    t = registry.BY_NAME["pdf_watermark"]
    assert "watermark_image_list" in registry.BY_NAME
    assert {"asset_id", "flatten", "flatten_dpi", "size_mm", "gap_mm"} <= set(t.params)
    for bad in ({}, {"text": " "}, {"text": "a", "asset_id": "0" * 32}):
        with pytest.raises(registry.ParamError):
            t.check(bad)
    t.check({"text": "a"})

    class R:
        headers = {"X-JTDT-Warnings": '[{"code": "hidden_images", "count": 2}, {"code": "other", "count": 1}]'}
    got = runner._warnings(R)
    assert len(got) == 1 and got[0]["count"] == 2 and "flatten" in got[0]["message"]
    R.headers = {"X-JTDT-Warnings": "not json"}
    assert runner._warnings(R) == []
