"""pdf-to-office 第三引擎 draw（版面重現）測試。

分兩層：
* 單元層：自製最小 .odg（不需 soffice）測 ``_build_writer_odt`` 的重組邏輯 —
  真 Writer mimetype、頁數、每頁尺寸、形狀頁面錨定、zip-slip 過濾、空頁、
  安全解析器（XXE）、大小防護。
* 端到端層：需 LibreOffice-draw / OxOffice，跑真 PDF → odt / docx；無則 skip。
"""
from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path

import pytest

from app.core.office_convert import find_soffice
from app.tools.pdf_to_office.engines import draw_engine as de

WRITER_MIME = "application/vnd.oasis.opendocument.text"


# --------------------------------------------------------------------------
# helper：自製最小 Draw .odg（office:drawing > draw:page > draw:frame）
# --------------------------------------------------------------------------
def _make_odg(path: Path, pages: list[list[tuple]], pics: dict | None = None):
    """pages: 每頁一個 shape list，shape = (x_cm, y_cm, w_cm, h_cm, text)。"""
    ns = (
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
        'xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0" '
        'xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0"'
    )
    body_pages = ""
    for shapes in pages:
        frames = ""
        for (x, y, w, h, t) in shapes:
            frames += (
                '<draw:frame draw:style-name="gr1" svg:x="%.2fcm" svg:y="%.2fcm" '
                'svg:width="%.2fcm" svg:height="%.2fcm">'
                "<draw:text-box><text:p>%s</text:p></draw:text-box></draw:frame>"
                % (x, y, w, h, t)
            )
        body_pages += '<draw:page draw:name="p">%s</draw:page>' % frames
    autostyles = (
        '<office:automatic-styles>'
        '<style:style style:name="gr1" style:family="graphic">'
        '<style:graphic-properties/></style:style>'
        '</office:automatic-styles>'
    )
    content = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content %s>%s'
        '<office:body><office:drawing>%s</office:drawing></office:body>'
        '</office:document-content>' % (ns, autostyles, body_pages)
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("mimetype", "application/vnd.oasis.opendocument.graphics",
                   zipfile.ZIP_STORED)
        z.writestr("content.xml", content)
        for name, data in (pics or {}).items():
            z.writestr(name, data)


# --------------------------------------------------------------------------
# 單元層（不需 soffice）
# --------------------------------------------------------------------------
def test_build_writer_odt_real_writer_mimetype(tmp_path):
    odg = tmp_path / "a.odg"
    _make_odg(odg, [[(2, 2, 5, 1, "hello")]])
    odt = tmp_path / "a.odt"
    n_pages, n_imgs, _ = de._build_writer_odt(odg, odt, [(21.0, 29.7)])
    assert n_pages == 1
    with zipfile.ZipFile(odt) as z:
        # mimetype 必須是真 Writer（非 graphics）且為第一個且不壓縮
        assert z.read("mimetype").decode() == WRITER_MIME
        first = z.infolist()[0]
        assert first.filename == "mimetype"
        assert first.compress_type == zipfile.ZIP_STORED


def test_build_writer_odt_multipage(tmp_path):
    odg = tmp_path / "m.odg"
    _make_odg(odg, [[(2, 2, 5, 1, "p1")], [(2, 2, 5, 1, "p2")], [(2, 2, 5, 1, "p3")]])
    odt = tmp_path / "m.odt"
    n_pages, _, _ = de._build_writer_odt(odg, odt, [(21.0, 29.7)] * 3)
    assert n_pages == 3
    content = zipfile.ZipFile(odt).read("content.xml").decode()
    # 每頁一段落；形狀用「段落錨定 + 位置相對頁面」（page 錨定在 .docx 沒有對應
    # 概念，會讓所有頁的物件擠成一頁 —— 見 draw_engine 的說明）
    assert 'text:anchor-type="paragraph"' in content
    assert content.count('text:style-name="JtPg') >= 3


def test_build_writer_odt_per_page_sizes(tmp_path):
    odg = tmp_path / "s.odg"
    _make_odg(odg, [[(1, 1, 3, 1, "a")], [(1, 1, 3, 1, "b")], [(1, 1, 3, 1, "c")]])
    odt = tmp_path / "s.odt"
    sizes = [(21.0, 29.7), (14.8, 21.0), (29.7, 21.0)]  # A4 / A5 / 橫向
    de._build_writer_odt(odg, odt, sizes)
    styles = zipfile.ZipFile(odt).read("styles.xml").decode()
    # 每頁一個 page-layout（每頁自己的 master page → docx 才會 section 分頁），
    # 另加尺寸群組版（零頁 fallback 用）→ 3 頁 3 尺寸 = 3 + 3
    assert styles.count("<style:page-layout ") == 6
    assert "14.800cm" in styles and "29.700cm" in styles
    # ODF 順序：office:styles → automatic-styles → master-styles
    assert styles.index("<office:styles") < styles.index("automatic-styles") \
        < styles.index("master-styles")


def test_build_writer_odt_same_size_dedup(tmp_path):
    odg = tmp_path / "d.odg"
    _make_odg(odg, [[(1, 1, 3, 1, "a")], [(1, 1, 3, 1, "b")]])
    odt = tmp_path / "d.odt"
    de._build_writer_odt(odg, odt, [(21.0, 29.7), (21.0, 29.7)])
    styles = zipfile.ZipFile(odt).read("styles.xml").decode()
    # 尺寸群組仍去重成 1，但「每頁一個 master page」另各產生 1 個 → 2 + 1 = 3
    assert styles.count("<style:page-layout ") == 3
    assert styles.count('style:name="JtPL_p') == 2      # 每頁各一
    assert styles.count('style:name="JtPL0"') == 1      # 尺寸群組去重後只 1 個


def test_build_writer_odt_empty_pages(tmp_path):
    odg = tmp_path / "e.odg"
    _make_odg(odg, [])  # 零頁
    odt = tmp_path / "e.odt"
    n_pages, _, _ = de._build_writer_odt(odg, odt, [(21.0, 29.7)])
    assert n_pages == 0
    # 仍是合法非空 Writer body（至少一個空段落）
    content = zipfile.ZipFile(odt).read("content.xml").decode()
    assert "<text:p" in content
    assert zipfile.ZipFile(odt).read("mimetype").decode() == WRITER_MIME


def test_build_writer_odt_keeps_images(tmp_path):
    odg = tmp_path / "i.odg"
    _make_odg(odg, [[(2, 2, 3, 3, "x")]], pics={"Pictures/1.png": b"\x89PNG_fake"})
    odt = tmp_path / "i.odt"
    _, n_imgs, _ = de._build_writer_odt(odg, odt, [(21.0, 29.7)])
    assert n_imgs == 1
    with zipfile.ZipFile(odt) as z:
        assert "Pictures/1.png" in z.namelist()
        assert 'full-path="Pictures/1.png"' in z.read("META-INF/manifest.xml").decode()


def test_build_writer_odt_zipslip_pictures_filtered(tmp_path):
    odg = tmp_path / "z.odg"
    _make_odg(odg, [[(1, 1, 2, 2, "x")]],
              pics={"Pictures/../evil.png": b"bad", "Pictures/ok.png": b"good"})
    odt = tmp_path / "z.odt"
    _, n_imgs, _ = de._build_writer_odt(odg, odt, [(21.0, 29.7)])
    assert n_imgs == 1  # 惡意 ../ 名稱被濾掉
    names = zipfile.ZipFile(odt).namelist()
    assert "Pictures/ok.png" in names
    assert not any(".." in n for n in names)


def test_manifest_xml_injection_escaped(tmp_path):
    """Pictures 檔名含 XML 特殊字元 → manifest.xml 仍是合法 XML（防注入破包）。"""
    from lxml import etree

    odg = tmp_path / "inj.odg"
    evil = 'Pictures/a"&<>x.png'  # 全是合法 zip 名，但含 XML 特殊字元
    _make_odg(odg, [[(1, 1, 2, 2, "x")]], pics={evil: b"data"})
    odt = tmp_path / "inj.odt"
    de._build_writer_odt(odg, odt, [(21.0, 29.7)])
    man = zipfile.ZipFile(odt).read("META-INF/manifest.xml")
    # 必須能被 XML parser 解析（沒被 " & < > 破壞）
    root = etree.fromstring(man, de._safe_parser())
    assert root is not None
    # 圖片仍被保留（名稱合法，只是需跳脫）
    assert evil in zipfile.ZipFile(odt).namelist()


def test_control_char_picture_rejected(tmp_path):
    odg = tmp_path / "ctl.odg"
    _make_odg(odg, [[(1, 1, 2, 2, "x")]],
              pics={"Pictures/bad\x01.png": b"x", "Pictures/good.png": b"y"})
    odt = tmp_path / "ctl.odt"
    _, n, _ = de._build_writer_odt(odg, odt, [(21.0, 29.7)])
    assert n == 1  # 含控制字元的被拒
    assert "Pictures/good.png" in zipfile.ZipFile(odt).namelist()


def test_comment_node_in_page_skipped(tmp_path):
    """draw:page 內含 XML 註解節點不得讓轉換爆掉（etree.QName 對 comment 會丟）。"""
    ns = (
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
        'xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"'
    )
    content = (
        '<?xml version="1.0"?><office:document-content %s>'
        '<office:body><office:drawing><draw:page draw:name="p">'
        '<!-- 一個註解節點 -->'
        '<draw:frame svg:x="1cm" svg:y="1cm" svg:width="3cm" svg:height="1cm">'
        '<draw:text-box><text:p>hi</text:p></draw:text-box></draw:frame>'
        '</draw:page></office:drawing></office:body></office:document-content>' % ns
    )
    odg = tmp_path / "c.odg"
    with zipfile.ZipFile(odg, "w") as z:
        z.writestr("mimetype", "application/vnd.oasis.opendocument.graphics")
        z.writestr("content.xml", content)
    odt = tmp_path / "c.odt"
    n_pages, _, _ = de._build_writer_odt(odg, odt, [(21.0, 29.7)])
    assert n_pages == 1  # 沒 crash，正常產出
    assert zipfile.ZipFile(odt).read("mimetype").decode() == WRITER_MIME


def test_rotated_page_size_swapped(tmp_path):
    """90/270 旋轉頁 → 視覺尺寸交換寬高。"""
    import fitz

    pdf = tmp_path / "rot.pdf"
    d = fitz.open()
    p = d.new_page(width=595, height=842)  # A4 直向 media box
    p.insert_text((72, 72), "x", fontsize=12)
    p.set_rotation(90)
    d.save(pdf)
    d.close()
    sizes = de._pdf_page_sizes_cm(pdf)
    w, h = sizes[0]
    # 旋轉 90° → 視覺變橫向（寬 > 高）
    assert w > h


def test_atomic_write_no_partial_on_failure(tmp_path, monkeypatch):
    """打包中途失敗 → out_path 不得留下半截檔。"""
    odg = tmp_path / "a.odg"
    _make_odg(odg, [[(1, 1, 2, 1, "x")]])
    odt = tmp_path / "a.odt"
    odt.write_bytes(b"OLD-GOOD")  # 既有檔
    # 讓 os.replace 之前的 zip 寫入拋錯
    import app.tools.pdf_to_office.engines.draw_engine as mod
    orig = mod.zipfile.ZipFile

    class _Boom:
        def __init__(self, *a, **k):
            raise MemoryError("boom")

    monkeypatch.setattr(mod.zipfile, "ZipFile", _Boom)
    with pytest.raises(MemoryError):
        mod._build_writer_odt(odg, odt, [(21.0, 29.7)])
    monkeypatch.setattr(mod.zipfile, "ZipFile", orig)
    # 沒有 .tmp 殘留
    assert not (odt.with_name(odt.name + ".tmp")).exists()


def test_safe_parser_no_xxe(tmp_path):
    """安全解析器不得展開外部實體（XXE）。"""
    secret = tmp_path / "secret.txt"
    secret.write_text("TOPSECRET", encoding="utf-8")
    from lxml import etree

    xxe = (
        '<?xml version="1.0"?>'
        '<!DOCTYPE r [<!ENTITY x SYSTEM "file://%s">]>'
        '<r>&x;</r>' % secret
    ).encode()
    root = etree.fromstring(xxe, de._safe_parser())
    # 外部實體不得被解析成檔案內容
    assert "TOPSECRET" not in (root.text or "")


def test_content_size_guard(tmp_path, monkeypatch):
    """content.xml 超大 → 拒絕（防資源耗盡）。"""
    odg = tmp_path / "big.odg"
    _make_odg(odg, [[(1, 1, 2, 1, "x")]])
    monkeypatch.setattr(de, "_MAX_CONTENT_BYTES", 10)  # 人為調小
    with pytest.raises(RuntimeError, match="龐大|上限"):
        de._build_writer_odt(odg, tmp_path / "o.odt", [(21.0, 29.7)])


def test_parse_len_cm():
    assert de._parse_len_cm("0.908cm")[0] == pytest.approx(0.908)
    assert de._parse_len_cm("10mm")[0] == pytest.approx(1.0)
    assert de._parse_len_cm("1in")[0] == pytest.approx(2.54)
    assert de._parse_len_cm("28.3465pt")[0] == pytest.approx(1.0, abs=1e-3)
    assert de._parse_len_cm("garbage") is None
    assert de._parse_len_cm("") is None


def test_text_frame_width_padded(tmp_path):
    """含文字的 frame svg:width 應被加寬（防裁尾字），純線條/矩形不動。"""
    odg = tmp_path / "p.odg"
    _make_odg(odg, [[(2, 2, 1.0, 0.4, "1,200")]])
    odt = tmp_path / "p.odt"
    de._build_writer_odt(odg, odt, [(21.0, 29.7)])
    content = zipfile.ZipFile(odt).read("content.xml").decode()
    m = re.search(r'svg:width="([0-9.]+)cm"', content)
    assert m is not None
    # 原 1.0cm → 1.0*1.18+0.15 = 1.33cm 左右
    assert float(m.group(1)) > 1.2


def test_text_frame_background_transparent(tmp_path):
    """無填色文字框搬到 Writer 要透明（否則白底遮住底下灰底表頭/綠底）；
    有 solid 填色的形狀（背景色塊）維持填色不被誤透明。"""
    # 自製 odg：一個 fill=none 文字框 + 一個 solid 灰底形狀
    ns = (
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
        'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0" '
        'xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"'
    )
    content = (
        '<?xml version="1.0"?><office:document-content %s>'
        '<office:automatic-styles>'
        '<style:style style:name="gtxt" style:family="graphic">'
        '<style:graphic-properties draw:fill="none"/></style:style>'
        '<style:style style:name="gfill" style:family="graphic">'
        '<style:graphic-properties draw:fill="solid" draw:fill-color="#cccccc"/></style:style>'
        '</office:automatic-styles>'
        '<office:body><office:drawing><draw:page draw:name="p">'
        '<draw:rect draw:style-name="gfill" svg:x="1cm" svg:y="1cm" svg:width="8cm" svg:height="1cm"/>'
        '<draw:frame draw:style-name="gtxt" svg:x="1cm" svg:y="1cm" svg:width="3cm" svg:height="1cm">'
        '<draw:text-box><text:p>label</text:p></draw:text-box></draw:frame>'
        '</draw:page></office:drawing></office:body></office:document-content>' % ns
    )
    odg = tmp_path / "bg.odg"
    with zipfile.ZipFile(odg, "w") as z:
        z.writestr("mimetype", "application/vnd.oasis.opendocument.graphics")
        z.writestr("content.xml", content)
    odt = tmp_path / "bg.odt"
    de._build_writer_odt(odg, odt, [(21.0, 29.7)])
    out = zipfile.ZipFile(odt).read("content.xml").decode()
    gtxt = re.search(r'name="gtxt"[^>]*><style:graphic-properties([^>]*)', out).group(1)
    gfill = re.search(r'name="gfill"[^>]*><style:graphic-properties([^>]*)', out).group(1)
    # 無填色文字框 → 100% 透明背景
    assert 'background-transparency="100%"' in gtxt
    assert 'draw:fill="none"' in gtxt
    # solid 填色形狀 → 維持 solid，不被套透明
    assert 'draw:fill="solid"' in gfill
    assert 'background-transparency' not in gfill


def test_classify_cjk_font_maps_by_style():
    """CJK 字型依明/楷/黑風格對應標準台灣名 + generic；Latin 字型不動。"""
    assert de._classify_cjk_font("MingLiU") == ("新細明體", "roman")
    assert de._classify_cjk_font("PMingLiU") == ("新細明體", "roman")
    assert de._classify_cjk_font("Microsoft JhengHei") == ("微軟正黑體", "swiss")
    assert de._classify_cjk_font("DFKai-SB") == ("標楷體", "script")
    assert de._classify_cjk_font("GPDGIG+MingLiU") == ("新細明體", "roman")  # subset prefix
    assert de._classify_cjk_font("新細明體") == ("新細明體", "roman")
    assert de._classify_cjk_font("標楷體") == ("標楷體", "script")


def test_classify_leaves_latin_fonts_untouched():
    """含 sans/serif 的 Latin 字型不可被誤判成中文字型（英文字會變中文）。"""
    for latin in ("Liberation Sans", "Liberation Serif", "DejaVu Sans",
                  "Noto Sans", "Noto Sans CJK SC", "Arial", "Times New Roman",
                  "Helvetica", "OpenSymbol", "Courier New"):
        assert de._classify_cjk_font(latin) == (None, None), latin


def test_remap_fonts_only_cjk_facefaces(tmp_path):
    """_remap_fonts 只改 CJK font-face（補標準名 + generic），Latin font-face 不動。"""
    from lxml import etree

    ns = ('xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
          'xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0" '
          'xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"')
    xml = (
        '<office:document-content %s><office:font-face-decls>'
        '<style:font-face style:name="MingLiU" svg:font-family="MingLiU"/>'
        '<style:font-face style:name="Liberation Sans" svg:font-family="Liberation Sans" '
        'style:font-family-generic="roman"/>'
        '</office:font-face-decls></office:document-content>' % ns
    ) .encode()
    root = etree.fromstring(xml, de._safe_parser())
    changed = de._remap_fonts(root)
    assert changed == 1
    faces = root.find(de._q("office", "font-face-decls"))
    by_name = {f.get(de._q("style", "name")): f for f in faces}
    # MingLiU → 新細明體 + generic roman
    assert by_name["MingLiU"].get(de._q("svg", "font-family")) == "新細明體"
    assert by_name["MingLiU"].get(de._q("style", "font-family-generic")) == "roman"
    # Liberation Sans 保持不動（沒被改成中文字型）
    assert by_name["Liberation Sans"].get(de._q("svg", "font-family")) == "Liberation Sans"


def test_office_version_normalized_to_1_3(tmp_path):
    """content.xml 的 office:version 必須正規化成 1.3，與自組的 styles.xml /
    manifest 一致 —— 否則新版 LibreOffice(26.2+，產 odg 標 1.4) 會因版本不一致
    整份拒絕載入（source file could not be loaded）。"""
    # 自製一個 office:version="1.4" 的 odg（模擬新版 LibreOffice 產出）
    ns = ('xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
          'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0" '
          'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
          'xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"')
    content = (
        '<?xml version="1.0"?><office:document-content %s office:version="1.4">'
        '<office:body><office:drawing><draw:page draw:name="p">'
        '<draw:frame svg:x="1cm" svg:y="1cm" svg:width="3cm" svg:height="1cm">'
        '<draw:text-box><text:p>x</text:p></draw:text-box></draw:frame>'
        '</draw:page></office:drawing></office:body></office:document-content>' % ns
    )
    odg = tmp_path / "v14.odg"
    with zipfile.ZipFile(odg, "w") as z:
        z.writestr("mimetype", "application/vnd.oasis.opendocument.graphics")
        z.writestr("content.xml", content)
    odt = tmp_path / "v14.odt"
    de._build_writer_odt(odg, odt, [(21.0, 29.7)])
    c = zipfile.ZipFile(odt).read("content.xml").decode()
    st = zipfile.ZipFile(odt).read("styles.xml").decode()
    man = zipfile.ZipFile(odt).read("META-INF/manifest.xml").decode()
    assert 'office:version="1.3"' in c
    assert 'office:version="1.4"' not in c
    # 三者一致
    assert 'office:version="1.3"' in st
    assert 'manifest:version="1.3"' in man


def test_dedup_overprint_removes_dups_keeps_legit(tmp_path):
    """疊印去重：移除重複/被覆蓋框（假粗體），但保留正常重複內容（如 ○○○）。"""
    from lxml import etree

    def frame(x, y, w, h, text):
        return (
            '<draw:frame draw:style-name="g" svg:x="%scm" svg:y="%scm" '
            'svg:width="%scm" svg:height="%scm"><draw:text-box><text:p>%s</text:p>'
            '</draw:text-box></draw:frame>' % (x, y, w, h, text)
        )
    ns = ('xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
          'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0" '
          'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
          'xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"')
    shapes = (
        # 疊印：同位置「彰化」×3 → 應留 1
        frame(2, 1, 1, 0.5, "彰化") + frame(2.01, 1.01, 1, 0.5, "彰化")
        + frame(2, 1, 1, 0.5, "彰化")
        # 「鄉鄉」重疊「鄉（」→「鄉鄉」應被移除（字由鄰框保留）
        + frame(6, 1, 1, 0.5, "鄉（") + frame(6.01, 1.01, 0.5, 0.5, "鄉鄉")
        # 正常：○○○ 單獨無重疊 → 必須保留
        + frame(2, 10, 2, 0.5, "○○○")
    )
    content = ('<?xml version="1.0"?><office:document-content %s>'
               '<office:body><office:drawing><draw:page draw:name="p">%s'
               '</draw:page></office:drawing></office:body>'
               '</office:document-content>' % (ns, shapes))
    odg = tmp_path / "op.odg"
    with zipfile.ZipFile(odg, "w") as z:
        z.writestr("mimetype", "application/vnd.oasis.opendocument.graphics")
        z.writestr("content.xml", content)
    odt = tmp_path / "op.odt"
    de._build_writer_odt(odg, odt, [(21.0, 29.7)])
    c = zipfile.ZipFile(odt).read("content.xml").decode()
    assert c.count("彰化") == 1          # 疊印 3→1
    assert "鄉鄉" not in c               # 純重複框移除
    assert "鄉（" in c                    # 鄰框保留（含 鄉）
    assert "○○○" in c                    # 正常重複內容保留（無重疊鄰框）


def test_missing_content_xml(tmp_path):
    bad = tmp_path / "bad.odg"
    with zipfile.ZipFile(bad, "w") as z:
        z.writestr("mimetype", "x")
    with pytest.raises(RuntimeError, match="content.xml"):
        de._build_writer_odt(bad, tmp_path / "o.odt", [(21.0, 29.7)])


# --------------------------------------------------------------------------
# 端到端層（需 LibreOffice-draw / OxOffice）
# --------------------------------------------------------------------------
def _draw_capable() -> bool:
    if not find_soffice():
        return False
    try:
        import tempfile

        import fitz

        with tempfile.TemporaryDirectory() as td:
            pdf = Path(td) / "t.pdf"
            d = fitz.open()
            d.new_page().insert_text((72, 72), "probe", fontsize=12)
            d.save(pdf)
            d.close()
            odg = Path(td) / "t.odg"
            from app.core import office_convert

            office_convert.convert_to_odg(pdf, odg, timeout=60)
            return odg.exists()
    except Exception:
        return False


_DRAW_OK = _draw_capable()
_gate = pytest.mark.skipif(not _DRAW_OK, reason="需 LibreOffice-draw / OxOffice")


def _make_pdf(path: Path, pages=1, text="hello 測試"):
    import fitz

    d = fitz.open()
    for i in range(pages):
        d.new_page().insert_text((72, 72), f"{text} {i+1}", fontsize=14,
                                 fontname="china-t")
    d.save(path)
    d.close()


@_gate
def test_e2e_draw_odt_real_writer(tmp_path):
    pdf = tmp_path / "in.pdf"
    _make_pdf(pdf, pages=2)
    out = tmp_path / "out.odt"
    r = de.convert_via_draw(pdf, out, "odt", timeout=90)
    assert r["ok"], r["error"]
    assert r["pages"] == 2
    assert out.exists()
    assert zipfile.ZipFile(out).read("mimetype").decode() == WRITER_MIME


@_gate
def test_e2e_draw_docx(tmp_path):
    pdf = tmp_path / "in.pdf"
    _make_pdf(pdf, pages=1)
    out = tmp_path / "out.docx"
    r = de.convert_via_draw(pdf, out, "docx", timeout=90)
    assert r["ok"], r["error"]
    assert out.exists()
    # docx 是有效 zip（含 word/document.xml）
    assert "word/document.xml" in zipfile.ZipFile(out).namelist()


@_gate
def test_e2e_corrupt_pdf_graceful(tmp_path):
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"%PDF-1.4\n not a real pdf \n%%EOF")
    out = tmp_path / "out.odt"
    r = de.convert_via_draw(bad, out, "odt", timeout=60)
    # 不得 crash；ok 任一皆可，但若失敗要有清楚錯誤
    assert isinstance(r["ok"], bool)
    if not r["ok"]:
        assert r["error"]


@_gate
def test_e2e_rendered_page_count_matches(tmp_path):
    """關鍵：3 個同尺寸頁必須 render 成 3 頁（驗證 master-page-name 對重複頁型
    仍強制換頁的假設；否則同尺寸頁會塌成 1 頁 + 文字方塊重疊）。"""
    import fitz

    pdf = tmp_path / "3p.pdf"
    d = fitz.open()
    for i in range(3):
        d.new_page(width=595, height=842).insert_text(
            (72, 72), f"page {i+1}", fontsize=14)
    d.save(pdf)
    d.close()
    odt = tmp_path / "3p.odt"
    r = de.convert_via_draw(pdf, odt, "odt", timeout=90)
    assert r["ok"] and r["pages"] == 3
    # render odt → pdf，實際頁數必須是 3（不是塌成 1）
    from app.core import office_convert

    rendered = tmp_path / "3p_render.pdf"
    office_convert.convert_to_pdf(odt, rendered, timeout=90)
    with fitz.open(rendered) as rd:
        assert rd.page_count == 3, f"期望 3 頁，實際 {rd.page_count}"


@_gate
def test_e2e_mixed_page_sizes_rendered(tmp_path):
    """混合頁尺寸（A4 直 / A4 橫）render 後每頁尺寸正確。"""
    import fitz

    pdf = tmp_path / "mix.pdf"
    d = fitz.open()
    d.new_page(width=595, height=842).insert_text((72, 72), "portrait", fontsize=12)
    d.new_page(width=842, height=595).insert_text((72, 72), "landscape", fontsize=12)
    d.save(pdf)
    d.close()
    odt = tmp_path / "mix.odt"
    r = de.convert_via_draw(pdf, odt, "odt", timeout=90)
    assert r["ok"] and r["pages"] == 2
    from app.core import office_convert

    rendered = tmp_path / "mix_render.pdf"
    office_convert.convert_to_pdf(odt, rendered, timeout=90)
    with fitz.open(rendered) as rd:
        assert rd.page_count == 2
        p1, p2 = rd[0].rect, rd[1].rect
        assert p1.height > p1.width       # 第 1 頁直向
        assert p2.width > p2.height       # 第 2 頁橫向


@_gate
def test_e2e_service_dispatch_draw(tmp_path):
    from app.tools.pdf_to_office.service import convert_pdf_to_office

    pdf = tmp_path / "in.pdf"
    _make_pdf(pdf, pages=1)
    res = convert_pdf_to_office(pdf, tmp_path / "work", "odt", engine="jtdt-layout")
    assert res.ok, res.error
    assert res.engine_used == "jtdt-layout"
    assert res.output_path and res.output_path.exists()


# --------------------------------------------------------------------------
# 回歸：_pad_frame_width clamp（框已接近頁緣不可溢出）+ 設計頁 raster fallback
# --------------------------------------------------------------------------
def test_pad_frame_width_never_overflows_page():
    """框原本就接近頁寬時，加寬後不可超出頁緣（頁6「現階段使用」往左突出的根因）。"""
    from lxml import etree
    page_w = 9.6
    # 框 x=0.8, w=8.818 → 已接近頁緣；舊 bug 會套 1.18× 變 ~10.55cm 溢出
    xml = ('<draw:frame xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"'
           ' xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"'
           ' xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"'
           ' svg:x="0.8cm" svg:width="8.818cm">'
           '<draw:text-box><text:p>現階段使用</text:p></draw:text-box></draw:frame>')
    fr = etree.fromstring(xml)
    de._pad_frame_width(fr, page_w_cm=page_w)
    w = float(fr.get("{urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0}width")[:-2])
    # 不變量：加寬後右緣不得超過 max(頁緣, 原框右緣)——即不會比 Draw 原本更溢出。
    orig_right = 0.8 + 8.818
    assert 0.8 + w <= max(page_w, orig_right) + 0.001, \
        f"框比原本更溢出: x0.8 + w{w}"
    # 關鍵：不可套成 1.18× 的 10.55cm（舊 bug）
    assert w < 8.818 * de._FRAME_WIDTH_FACTOR, "不可套滿 1.18× 而溢出"
    assert w >= 8.818 - 0.001, "不可縮到比原寬還小（否則換行）"


def test_pad_frame_width_normal_padding_still_applies():
    """一般（有餘裕的）框仍照常加寬防裁尾。"""
    from lxml import etree
    xml = ('<draw:frame xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"'
           ' xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"'
           ' svg:x="1cm" svg:width="3cm"/>')
    fr = etree.fromstring(xml)
    de._pad_frame_width(fr, page_w_cm=21.0)
    w = float(fr.get("{urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0}width")[:-2])
    assert w > 3.0, "一般框應被加寬"


def test_raster_fallback_for_design_heavy_page(tmp_path):
    """色塊數超過門檻的設計頁 → 改嵌原 PDF 整頁圖（像素級），不搬上千個失真向量。"""
    import fitz
    # 造一張單頁 PDF 當 raster 來源
    doc = fitz.open(); doc.new_page(width=595, height=842).insert_text((72, 100), "COVER")
    pdf = tmp_path / "src.pdf"; doc.save(str(pdf)); doc.close()
    # odg：一頁塞 _RASTER_SHAPE_THRESHOLD+1 個**無文字**小色塊（模擬漸層被拆碎、
    # 文字框比例極低）→ 應觸發 raster。
    n = de._RASTER_SHAPE_THRESHOLD + 1
    shapes = [(0.1, 0.1 + i * 0.01, 1.0, 0.5, "") for i in range(n)]  # 空文字=純色塊
    odg = tmp_path / "d.odg"; _make_odg(odg, [shapes])
    odt = tmp_path / "d.odt"
    de._build_writer_odt(odg, odt, [(21.0, 29.7)], pdf_path=pdf)
    z = zipfile.ZipFile(odt)
    names = z.namelist()
    assert any(x.startswith("Pictures/jtraster_") for x in names), "設計頁應嵌 raster 圖"
    content = z.read("content.xml").decode()
    assert "jtraster_1.png" in content, "content.xml 應引用 raster 圖"
    # 上千個小色塊不應全被搬進來（只剩整頁圖 frame）
    assert content.count("draw:frame") <= 2, "向量色塊應被 raster 取代"


def test_no_raster_for_text_rich_dense_form(tmp_path):
    """密集表單：形狀數超門檻但**文字框比例高（>10%）**→ 維持可編輯 vector，不 raster。
    （IRS 1040 慘案：1010 形狀 / 503 文字框 = 50% 被誤 raster 成不可填的圖片。）"""
    import fitz
    doc = fitz.open(); doc.new_page(); pdf = tmp_path / "form.pdf"; doc.save(str(pdf)); doc.close()
    n = de._RASTER_SHAPE_THRESHOLD + 1
    # 全部都是有文字的框（模擬表單的欄位標籤 / 數字）→ 文字框比例 100%
    shapes = [(0.1, 0.1 + i * 0.01, 1.0, 0.5, "label%d" % i) for i in range(n)]
    odg = tmp_path / "f.odg"; _make_odg(odg, [shapes])
    odt = tmp_path / "f.odt"
    de._build_writer_odt(odg, odt, [(21.0, 29.7)], pdf_path=pdf)
    content = zipfile.ZipFile(odt).read("content.xml").decode()
    assert "jtraster" not in content, "文字密集表單不應被 raster"
    assert "label0" in content, "表單文字應保留為可編輯 vector"


def test_no_raster_for_normal_page(tmp_path):
    """一般頁（色塊少）維持向量搬移，不觸發 raster。"""
    import fitz
    doc = fitz.open(); doc.new_page(); pdf = tmp_path / "s.pdf"; doc.save(str(pdf)); doc.close()
    shapes = [(1.0, 1.0 + i, 3.0, 0.5, "text%d" % i) for i in range(5)]
    odg = tmp_path / "n.odg"; _make_odg(odg, [shapes])
    odt = tmp_path / "n.odt"
    de._build_writer_odt(odg, odt, [(21.0, 29.7)], pdf_path=pdf)
    content = zipfile.ZipFile(odt).read("content.xml").decode()
    assert "jtraster" not in content, "一般頁不應觸發 raster"
    assert "text0" in content, "一般頁向量文字應保留"


def test_raster_trigger_large_image(tmp_path):
    """全出血大圖（>55% 頁面）→ 觸發 raster（照片 / 設計封面）。"""
    from lxml import etree
    ns = {"draw": "urn:oasis:names:tc:opendocument:xmlns:drawing:1.0",
          "svg": "urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0",
          "xlink": "http://www.w3.org/1999/xlink"}
    # 頁 21x29.7；一張 20x28 的圖(覆蓋 ~90%)
    frame = etree.SubElement(etree.Element("{%s}page" % ns["draw"]), "{%s}frame" % ns["draw"])
    frame.set("{%s}x" % ns["svg"], "0.5cm"); frame.set("{%s}y" % ns["svg"], "0.5cm")
    frame.set("{%s}width" % ns["svg"], "20cm"); frame.set("{%s}height" % ns["svg"], "28cm")
    etree.SubElement(frame, "{%s}image" % ns["draw"]).set("{%s}href" % ns["xlink"], "Pictures/x.png")
    assert de._page_has_large_image(frame.getparent(), 21.0, 29.7) is True
    # 小圖(覆蓋 ~15%)不觸發
    frame.set("{%s}width" % ns["svg"], "6cm"); frame.set("{%s}height" % ns["svg"], "6cm")
    assert de._page_has_large_image(frame.getparent(), 21.0, 29.7) is False


def test_raster_trigger_skewed_image(tmp_path):
    """斜切 / 旋轉的圖片（Writer 渲染會變黑）→ 觸發 raster。"""
    from lxml import etree
    ns = {"draw": "urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"}
    page = etree.Element("{%s}page" % ns["draw"])
    frame = etree.SubElement(page, "{%s}frame" % ns["draw"])
    frame.set("{%s}transform" % ns["draw"], "skewX(-0.4) rotate(0.2) translate(3cm 4cm)")
    etree.SubElement(frame, "{%s}image" % ns["draw"])
    assert de._page_has_transformed_image(page) is True
    # 未斜切的圖片不觸發
    frame.attrib.pop("{%s}transform" % ns["draw"])
    assert de._page_has_transformed_image(page) is False
    # 斜切但無圖片(純形狀)不觸發
    frame.set("{%s}transform" % ns["draw"], "skewX(-0.4)")
    frame.remove(frame[0])
    assert de._page_has_transformed_image(page) is False


@_gate
def test_e2e_docx_pagination_not_shifted(tmp_path):
    """多頁 → .docx 的內容必須落在正確的頁（不可整體位移）。

    回歸檢查：ODF 的「錨定到第 N 頁」在 OOXML 沒有對應概念，若用 fo:break-before
    做分頁，分頁符會落在前一頁物件的同一段落內 → Word/Writer 把整批頁面錨定物件
    歸到同一頁：第 1 頁空白、內容往後位移（實測 [0,5,10]）。改成「每頁一個
    master page」才會匯出成 section break，分頁才正確。
    """
    import fitz

    from app.core.office_convert import convert_to_pdf

    src = tmp_path / "multi.pdf"
    d = fitz.open()
    for i in range(3):
        d.new_page(width=595, height=842).insert_text(
            (72, 100), f"PAGE{i + 1}", fontsize=24)
    d.save(str(src))
    d.close()

    out = tmp_path / "multi.docx"
    r = de.convert_via_draw(src, out, "docx", timeout=240)
    assert r.get("ok"), r
    # 轉回 PDF 檢查每頁文字（Writer 是 docx 的參考實作）
    rendered = tmp_path / "rendered.pdf"
    convert_to_pdf(out, rendered, timeout=200)
    assert rendered.exists()
    d2 = fitz.open(str(rendered))
    texts = [d2[i].get_text() for i in range(d2.page_count)]
    d2.close()
    assert len(texts) == 3, f"頁數應為 3，實得 {len(texts)}"
    for i, t in enumerate(texts):
        assert f"PAGE{i + 1}" in t, f"第 {i+1} 頁應含 PAGE{i+1}，實得 {t[:40]!r}"
    assert texts[0].strip(), "第 1 頁不可空白（位移的典型症狀）"


# ── .docx VML 疊放順序修正（表單底色不可蓋掉文字）────────────────────────────
def _make_docx_with_vml(path, shapes):
    """組一份最小 .docx：shapes = [(style, 內含文字)]，用 VML w:pict 表示。"""
    import zipfile

    body = "".join(
        '<w:p><w:r><w:pict><v:rect style="%s">%s</v:rect></w:pict></w:r></w:p>'
        % (st, ('<v:textbox><w:txbxContent><w:p><w:r><w:t>%s</w:t></w:r>'
                '</w:p></w:txbxContent></v:textbox>' % txt) if txt else "")
        for st, txt in shapes)
    doc = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml'
        '/2006/main" xmlns:v="urn:schemas-microsoft-com:vml">'
        '<w:body>%s</w:body></w:document>' % body)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", doc)


def test_fix_docx_vml_zorder_pushes_textless_shapes_behind(tmp_path):
    """無文字的 VML 形狀要被壓到文字層之下（負 z-index），且保留相對順序。"""
    import re
    import zipfile

    p = tmp_path / "a.docx"
    _make_docx_with_vml(p, [
        ("width:100pt;height:50pt", ""),        # 底色塊 → 應被壓到背景
        ("width:80pt;height:20pt", "有字"),      # 含文字 → 不動
        ("width:60pt;height:60pt", ""),         # 另一個底色塊
    ])
    n = de._fix_docx_vml_zorder(p)
    assert n == 2, f"應只改 2 個無文字形狀，實得 {n}"
    xml = zipfile.ZipFile(p).read("word/document.xml").decode()
    zs = [int(m) for m in re.findall(r"z-index:(-?\d+)", xml)]
    assert len(zs) == 2 and all(z < 0 for z in zs), zs
    assert zs[0] < zs[1], "相對順序（文件順序）要保留"
    assert "有字" in xml and 'style="width:80pt;height:20pt"' in xml, "含文字者不可被改"


def test_fix_docx_vml_zorder_respects_existing_zindex(tmp_path):
    """已有 z-index 的形狀不覆寫（尊重來源意圖）。"""
    import zipfile

    p = tmp_path / "b.docx"
    _make_docx_with_vml(p, [("width:10pt;height:10pt;z-index:5", "")])
    assert de._fix_docx_vml_zorder(p) == 0
    xml = zipfile.ZipFile(p).read("word/document.xml").decode()
    assert "z-index:5" in xml and "z-index:-" not in xml


def test_fix_docx_vml_zorder_survives_broken_input(tmp_path):
    """不是 zip / 沒有 document.xml → 安靜回 0，不可丟例外拖垮轉檔。"""
    bad = tmp_path / "bad.docx"
    bad.write_bytes(b"not a zip")
    assert de._fix_docx_vml_zorder(bad) == 0
    assert de._fix_docx_vml_zorder(tmp_path / "missing.docx") == 0


def test_build_writer_odt_reports_object_count(tmp_path):
    """引擎要回報物件數（UI 據此提示「開檔可能很慢」）。"""
    odg = tmp_path / "a.odg"
    _make_odg(odg, [[(2, 2, 5, 1, "甲"), (2, 5, 5, 1, "乙")],
                    [(2, 2, 5, 1, "丙")]])
    odt = tmp_path / "a.odt"
    n_pages, _n_imgs, n_objs = de._build_writer_odt(
        odg, odt, [(21.0, 29.7), (21.0, 29.7)])
    assert n_pages == 2
    assert n_objs == 3, f"三個形狀應回報 3，實得 {n_objs}"


# ── 大型文件自動分段 ────────────────────────────────────────────────────────
def test_plan_page_chunks_packs_by_density():
    """依每頁密度貪婪打包，不是固定頁數（同一份文件密度差很大）。"""
    # 前 4 頁很稀疏、後 2 頁很密
    chunks = de.plan_page_chunks([100, 100, 100, 100, 2400, 2400], target=2500)
    # 前 4 頁很稀疏併成一段；每頁 2400 的兩頁各自成段（併進去就超標）
    assert chunks == [(0, 3), (4, 4), (5, 5)], chunks


def test_plan_page_chunks_single_page_over_target_stands_alone():
    """單頁就超過上限 → 自成一段（不可能再切更細），且不可漏頁。"""
    chunks = de.plan_page_chunks([9000, 10, 9000], target=2500)
    assert chunks == [(0, 0), (1, 1), (2, 2)], chunks


def test_plan_page_chunks_small_doc_stays_one_chunk():
    assert de.plan_page_chunks([100, 100, 100], target=2500) == [(0, 2)]
    assert de.plan_page_chunks([]) == []


def test_plan_page_chunks_covers_every_page():
    """任何切法都要完整覆蓋所有頁、不重疊（漏頁 = 使用者內容遺失）。"""
    import random
    rnd = random.Random(1234)
    for _ in range(50):
        per = [rnd.randint(0, 4000) for _ in range(rnd.randint(1, 40))]
        chunks = de.plan_page_chunks(per, target=2500)
        seen = []
        for a, b in chunks:
            assert a <= b
            seen.extend(range(a, b + 1))
        assert seen == list(range(len(per))), (per, chunks)


def test_estimate_page_objects_counts_per_page(tmp_path):
    """估算要逐頁回報（分段計畫靠它）。"""
    import fitz

    pdf = tmp_path / "e.pdf"
    d = fitz.open()
    p1 = d.new_page(width=595, height=842)
    for i in range(10):
        p1.insert_text((72, 100 + i * 20), f"line {i}", fontsize=11)
    d.new_page(width=595, height=842)          # 空白頁
    d.save(str(pdf))
    d.close()
    est = de.estimate_page_objects(pdf)
    assert len(est) == 2, est
    assert est[0] > 0 and est[1] == 0, est


def test_estimate_page_objects_bad_pdf_returns_empty(tmp_path):
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"not a pdf")
    assert de.estimate_page_objects(bad) == []


def _pdf_text_pages(path: Path) -> list[str]:
    import fitz
    with fitz.open(str(path)) as d:
        return [d[i].get_text() for i in range(d.page_count)]


def _render_pdf(doc: Path, outdir: Path) -> Path:
    from app.core.office_convert import convert_to_pdf

    outdir.mkdir(parents=True, exist_ok=True)
    # 走共用的轉檔：設定目錄各自獨立，逾時也只停自己啟動的那一組
    dst = outdir / (doc.stem + ".pdf")
    convert_to_pdf(doc, dst, timeout=300)
    return dst


def _multipage_pdf(path: Path, n: int) -> None:
    import fitz
    d = fitz.open()
    for i in range(n):
        pg = d.new_page(width=595, height=842)
        pg.insert_text((72, 100), f"PAGE{i + 1}", fontsize=24)
        pg.insert_text((72, 200), f"body text for page {i + 1}", fontsize=12)
    d.save(str(path))
    d.close()


@_gate
@pytest.mark.parametrize("fmt", ["odt", "docx"])
def test_chunked_merge_matches_unchunked_output(tmp_path, fmt):
    """**核心驗證**：分段轉換再合併，要與「整份一次轉」結果等價（頁數 + 逐頁文字）。

    分段只是為了繞開 soffice 的 O(n²) 匯出，使用者不該因此拿到不一樣的文件。
    """
    src = tmp_path / "多頁.pdf"
    _multipage_pdf(src, 6)

    whole = tmp_path / f"whole.{fmt}"
    r1 = de.convert_via_draw(src, whole, fmt, timeout=300)
    assert r1.get("ok"), r1

    merged = tmp_path / f"merged.{fmt}"
    # target=1 → 強制每頁一段（6 段），最嚴苛的合併情境
    r2 = de.convert_via_draw_chunked(src, merged, fmt, timeout=300, target=1)
    assert r2.get("ok"), r2
    assert r2["parts"] == 6, r2
    assert merged.exists() and merged.stat().st_size > 0

    p_whole = _render_pdf(whole, tmp_path / "rw")
    p_merged = _render_pdf(merged, tmp_path / "rm")
    assert p_whole.exists() and p_merged.exists()
    t_whole = _pdf_text_pages(p_whole)
    t_merged = _pdf_text_pages(p_merged)
    assert len(t_merged) == len(t_whole) == 6, (len(t_whole), len(t_merged))
    for i in range(6):
        assert f"PAGE{i + 1}" in t_merged[i], (i, t_merged[i][:60])
        assert f"page {i + 1}" in t_merged[i], (i, t_merged[i][:60])


def test_merge_single_part_is_passthrough(tmp_path):
    """只有一段時直接複製，不做任何 XML 改寫（避免無謂風險）。"""
    from app.tools.pdf_to_office.engines import doc_merge

    src = tmp_path / "a.docx"
    src.write_bytes(b"PK\x03\x04dummy")
    out = tmp_path / "b.docx"
    assert doc_merge.merge_docx([src], out) == 0
    assert out.read_bytes() == src.read_bytes()


def test_merge_rejects_empty_list(tmp_path):
    from app.tools.pdf_to_office.engines import doc_merge

    with pytest.raises(ValueError):
        doc_merge.merge_docx([], tmp_path / "x.docx")
    with pytest.raises(ValueError):
        doc_merge.merge_odt([], tmp_path / "x.odt")


@_gate
def test_convert_via_draw_reports_progress(tmp_path):
    """轉檔要逐階段回報進度（沒有回饋使用者會以為當掉）。"""
    import fitz

    src = tmp_path / "p.pdf"
    d = fitz.open()
    for i in range(3):
        d.new_page(width=595, height=842).insert_text((72, 100), f"P{i}", fontsize=20)
    d.save(str(src))
    d.close()

    seen: list[tuple[str, float]] = []
    r = de.convert_via_draw(src, tmp_path / "p.docx", "docx", timeout=300,
                            progress_cb=lambda m, f: seen.append((m, f)))
    assert r.get("ok"), r
    assert len(seen) >= 3, seen
    msgs = " | ".join(m for m, _ in seen)
    assert "匯入" in msgs and "重組" in msgs and "Word" in msgs, msgs
    assert "共 3 頁" in msgs, msgs                    # 要帶總頁數
    fracs = [f for _, f in seen]
    assert fracs == sorted(fracs), fracs             # 進度只能往前
    assert all(0 < f < 1 for f in fracs), fracs


@_gate
def test_chunked_progress_reports_part_and_pages(tmp_path):
    """分段時要回報「第 N/M 段（第 a-b 頁）」，讓使用者知道還有多少。"""
    import fitz

    src = tmp_path / "c.pdf"
    d = fitz.open()
    for i in range(4):
        d.new_page(width=595, height=842).insert_text((72, 100), f"P{i}", fontsize=20)
    d.save(str(src))
    d.close()

    seen: list[tuple[str, float]] = []
    r = de.convert_via_draw_chunked(src, tmp_path / "c.odt", "odt", timeout=300,
                                    target=1,
                                    progress_cb=lambda m, f: seen.append((m, f)))
    assert r.get("ok"), r
    msgs = " | ".join(m for m, _ in seen)
    assert "第 1/4 段" in msgs and "第 4/4 段" in msgs, msgs
    assert "第 1-1 頁" in msgs and "第 4-4 頁" in msgs, msgs
    assert "合併 4 段" in msgs, msgs
    fracs = [f for _, f in seen]
    assert fracs == sorted(fracs), fracs


# ── CJK 字型風格對應（圓體 / 黑體 / 明體 / 楷體）─────────────────────────────
@pytest.mark.parametrize("font,expect", [
    # 台灣簡報常見的圓體 / 黑體 —— 認不出來就會原樣輸出，Linux 上 fontconfig
    # 隨便挑，實測掉到明體，圓潤粗黑標題整個走樣（臺大圖書館簡報踩過）
    ("BCDEEE+DFNYuan-W9-WIN-BF", "微軟正黑體"),      # 華康圓體
    ("GenSenRoundedTW-H", "微軟正黑體"),             # 源泉圓體
    ("DFLiKingHei-W8-WIN-BF", "微軟正黑體"),         # 華康儷金黑
    ("BCDIEE+MicrosoftJhengHeiRegular", "微軟正黑體"),
    # 明體系：GenRyuMin / GenWanMin 名稱裡沒有 "ming"，不特判就會被歸成黑體
    ("MingLiU", "新細明體"),
    ("GenRyuMinTW-B", "新細明體"),
    ("GenWanMinTW", "新細明體"),
    # 楷書
    ("DFKai-SB", "標楷體"),
    ("BiauKai", "標楷體"),
])
def test_cjk_font_style_mapping(font, expect):
    assert de._classify_cjk_font(font)[0] == expect


@pytest.mark.parametrize("font", [
    "ArialMT", "Liberation Sans", "Noto Sans", "Times New Roman",
    "DejaVu Serif", "Helvetica", "Courier New",
])
def test_latin_fonts_never_remapped_to_cjk(font):
    """**關鍵護欄**：Latin 字型不可被判成 CJK，否則英數字會被塞中文字型。

    加圓體 / 黑體 token 時特別容易誤傷（例如通用的 "gothic"、"rounded"）。
    """
    assert de._classify_cjk_font(font) == (None, None)

def test_every_soffice_dependent_test_is_gated():
    """**需要 soffice 的測試一定要掛 `@_gate`** —— 缺相依時要 skip 不是 fail。

    2026-09-06 CI 抓到：runner 上沒有 LibreOffice，這個檔案裡三支後來才加的
    端到端測試沒掛 gate，於是**紅**而不是跳過（`{'ok': False, 'error':
    '找不到 LibreOffice / OxOffice…'}`）。workflow 自己的註解就寫著
    「缺系統相依時要明確 skip 並寫原因，不可以靜靜地當成通過」。

    判準是**這支測試自己的函式體**裡有沒有呼叫會起 soffice 的入口 ——
    用 AST 取範圍，不用正規式切：第一版用「切到下一個 `def test_`」，
    結果把中間的模組層級 helper（`_draw_capable`，它自己就呼叫
    `convert_to_odg`）算進了前一支測試，誤報。掃描器也不可以掃到自己
    （這一條 CLAUDE.md 記過好幾次）。
    """
    import ast
    import inspect

    mod = inspect.getmodule(test_every_soffice_dependent_test_is_gated)
    src = inspect.getsource(mod)
    tree = ast.parse(src)
    #: 這些是真的會起 soffice 行程的入口
    ENTRIES = {"convert_via_draw", "convert_to_odg", "convert_to_docx",
               "convert_to_odt", "convert_to_pdf", "convert_to_text"}
    SELF = "test_every_soffice_dependent_test_is_gated"

    bad = []
    for node in tree.body:                      # **只看模組層級的定義**
        if not isinstance(node, ast.FunctionDef) or not node.name.startswith("test_"):
            continue
        if node.name == SELF:                   # 不要掃到自己
            continue
        called = set()
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                f = sub.func
                name = getattr(f, "attr", None) or getattr(f, "id", None)
                if name:
                    called.add(name)
        if called & ENTRIES:
            decos = {getattr(d, "id", None) or getattr(d, "attr", None)
                     for d in node.decorator_list}
            # `@_gate` 是名字；`@pytest.mark.parametrize` 之類不算
            gated = "_gate" in {getattr(d, "id", None) for d in node.decorator_list}
            if not gated:
                bad.append(node.name)

    assert not bad, (
        "這些測試會真的起 soffice，但沒有掛 `@_gate` —— 缺 LibreOffice 的機器上"
        f"會紅而不是跳過：{bad}")
