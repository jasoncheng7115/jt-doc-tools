"""內建文件規則：每一條都有會命中的樣本；乾淨的文件不命中；拆解有上限、壞檔不丟例外。

樣本都是這裡自己拼的，沒有真的惡意內容。容易被防毒誤認的字串拆開寫。"""
import io
import struct
import time
import zipfile
import zlib

import pytest

from app.core import upload_rules as ur
from app.core import upload_scan as us

yara_x = pytest.importorskip("yara_x")

DOS = b"MZ" + b"\0" * 60 + b"This program " + b"cannot be run in DOS mode"
RELS = '<Relationships xmlns="r"><Relationship Id="rId1" Type="http://x/relationships/{0}" Target="{1}" TargetMode="External"/></Relationships>'


@pytest.fixture(scope="module")
def rules():
    c = yara_x.Compiler()
    ur.define_globals(c)
    c.new_namespace("builtin")
    c.add_source(ur.BUILTIN_RULES)
    assert not c.warnings(), c.warnings()          # 會拖慢速度的樣式也算
    return c.build()


def hits(data: bytes, rules) -> set:
    return {h["rule"] for h in ur.scan(data, rules, rules, timeout=60)}


# ------------------------------------------------------------------ 拼檔案

def z(files: dict, comp=zipfile.ZIP_DEFLATED) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", comp) as f:
        for k, v in files.items():
            f.writestr(k, v)
    return b.getvalue()


def ooxml(files: dict) -> bytes:
    return z({"[Content_Types].xml": "<Types/>", "word/document.xml": "<w:document/>", **files})


def odf(files: dict) -> bytes:
    return z({"mimetype": "application/vnd.oasis.opendocument.text", "META-INF/manifest.xml": "<m/>",
              "content.xml": "<office:document-content/>", **files})


def ole(streams: dict) -> bytes:
    """最小的 OLE 複合檔：一個 FAT 磁區、每個資料流都放在一般磁區（補到 4096 以上）。"""
    entries, body, fat = [], b"", [0xFFFFFFFD]
    n_dir = (len(streams) + 1 + 3) // 4
    nxt = 1 + n_dir
    for i in range(n_dir):
        fat.append(0xFFFFFFFE if i == n_dir - 1 else 2 + i)
    for name, data in streams.items():
        data = data + b"\0" * max(0, 4096 - len(data))
        n = (len(data) + 511) // 512
        entries.append((name, 2, nxt, len(data)))
        body += data.ljust(n * 512, b"\0")
        fat += [nxt + i + 1 for i in range(n - 1)] + [0xFFFFFFFE]
        nxt += n
    assert len(fat) <= 128, "測試用的產生器只放得下一個 FAT 磁區"
    d = b""
    for name, typ, start, size in [("Root Entry", 5, 0xFFFFFFFE, 0)] + entries:
        u = name.encode("utf-16-le")
        d += (u.ljust(64, b"\0") + struct.pack("<HBB", len(u) + 2, typ, 1) + struct.pack("<III", *[0xFFFFFFFF] * 3)
              + b"\0" * 36 + struct.pack("<IQ", start, size))
    head = (ur.OLE_MAGIC + b"\0" * 16 + struct.pack("<HHHHH", 0x3E, 3, 0xFFFE, 9, 6) + b"\0" * 6
            + struct.pack("<IIIIIIIII", 0, 1, 1, 0, 4096, 0xFFFFFFFE, 0, 0xFFFFFFFE, 0)
            + struct.pack("<109I", 0, *[0xFFFFFFFF] * 108))
    return head + struct.pack("<128I", *(fat + [0xFFFFFFFF] * (128 - len(fat)))) + d.ljust(n_dir * 512, b"\0") + body


def vba_pack(src: str) -> bytes:
    """只用原樣字元的 MS-OVBA 壓縮（合法，但沒有真的變小）。"""
    raw, out = b"Attribute VB_Name = \"M\"\r\n" + src.encode(), b"\x01"
    for i in range(0, len(raw), 3600):
        part = raw[i:i + 3600]
        chunk = b"".join(b"\0" + part[j:j + 8] for j in range(0, len(part), 8))
        out += struct.pack("<H", 0xB000 | (len(chunk) - 1)) + chunk
    return out


def macro(src: str) -> bytes:
    return ooxml({"word/vbaProject.bin": ole({"_VBA_PROJECT": b"\xcc\x61", "Module1": b"\x01\x02\x03" + vba_pack(src)})})


def pdf(*objs: str) -> bytes:
    return b"%PDF-1.7\n" + b"".join(b"%d 0 obj %s endobj\n" % (i, o.encode()) for i, o in enumerate(objs, 1)) + b"%%EOF"


def pdf_packed(content: bytes, dic: str = "/Type /ObjStm") -> bytes:
    body = zlib.compress(content)
    return (b"%PDF-1.7\n1 0 obj << " + dic.encode() + b" /Filter /FlateDecode /Length %d >>\nstream\r\n" % len(body)
            + body + b"\nendstream endobj\n%%EOF")


PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 20
SVG = b'<svg xmlns="http://www.w3.org/2000/svg">%s</svg>'
SHELL = "WScr" + "ipt.Shell"

SAMPLES = {
    "pdf_javascript": pdf("<< /S /JavaScript /JS (app.alert(1)) >>"),
    "pdf_launch_action": pdf("<< /S /Launch /F (a.txt) >>"),
    "pdf_auto_action": pdf("<< /OpenAction 2 0 R >>", "<< /S /JavaScript /JS (x) >>"),
    "pdf_embedded_file": pdf("<< /Type /EmbeddedFile >>"),
    "pdf_embedded_program": pdf("<< /Type /Filespec /F (setup.exe) >>"),
    "pdf_submit_form": pdf("<< /S /SubmitForm /F (https://example.com/) >>"),
    "pdf_import_data": pdf("<< /S /ImportData /F (a.fdf) >>"),
    "pdf_remote_document": pdf("<< /S /GoToR /F (b.pdf) >>"),
    "pdf_network_path": pdf(r"<< /S /GoToR /F (\\\\192.0.2.1\\share\\a.pdf) >>"),
    "pdf_rich_media": pdf("<< /Subtype /RichMedia >>"),
    "pdf_xfa_form": pdf("<< /XFA 5 0 R >>"),
    "pdf_hidden_names": pdf("<< /S /J#61vaScript /JS (x) >>"),
    "pdf_script_obfuscated": pdf("<< /S /JavaScript /JS (e" + "val(une" + "scape('x'))) >>"),
    "ooxml_macro": macro("Sub A()\r\nEnd Sub"),
    "ole_macro": ole({"_VBA_PROJECT": b"x"}),
    "office_auto_exec_macro": macro("Sub Document_Open()\r\nEnd Sub"),
    "office_macro_runs_program": macro("Set s = CreateObject(\"" + SHELL + "\")"),
    "office_macro_downloads": macro("Set s = CreateObject(\"MSXML2.XML" + "HTTP\")"),
    "office_macro_powershell": macro("x = \"power" + "shell -File a.ps1\""),
    "office_macro_memory_api": macro("Declare Function Virtual" + "Alloc Lib \"kernel32\"\r\nDeclare Sub RtlMove" + "Memory Lib \"kernel32\""),
    "office_macro_writes_file": macro("Open p For Binary As #1"),
    "office_macro_persistence": macro("s.Reg" + "Write \"HKCU\\a\", 1"),
    "office_macro_obfuscated": macro("x = " + " & ".join(["Chr(65)"] * 45)),
    "office_excel4_macro": ooxml({"xl/macrosheets/sheet1.xml": "<x/>"}),
    "office_remote_template": ooxml({"word/_rels/settings.xml.rels": RELS.format("attachedTemplate", "https://example.com/a.dotm")}),
    "office_remote_object": ooxml({"word/_rels/document.xml.rels": RELS.format("oleObject", "https://example.com/a.html!")}),
    "office_msdt_protocol": ooxml({"word/x.xml": "location.href='ms-" + "msdt:/id'"}),
    "office_dde": ooxml({"word/document.xml": "<w:instrText>DDE" + "AUTO c:\\\\windows\\\\a</w:instrText>"}),
    "office_ole_package": ooxml({"word/embeddings/oleObject1.bin": ole({"\x01Ole10Native": b"abc"})}),
    "office_activex": ooxml({"word/activeX/activeX1.xml": "<x/>"}),
    "office_equation_object": ooxml({"word/embeddings/oleObject1.bin": ole({"\x01CompObj": b"Equation.3 " + bytes.fromhex("02ce020000000000c000000000000046")})}),
    "office_embedded_webpage": ooxml({"word/_rels/document.xml.rels": RELS.format("aFChunk", "/word/a.mht")}),
    "office_ribbon_onload": ooxml({"customUI/customUI.xml": '<customUI xmlns="x" onLoad="Init"/>'}),
    "odf_macro": odf({"Basic/Standard/Module1.xml": "<x/>"}),
    "odf_auto_macro": odf({"content.xml": '<script:event-listener script:language="ooo:script" script:event-name="dom:load" xlink:href="vnd.sun.star.script:Standard.M.Main"/>'}),
    "odf_remote_object": odf({"content.xml": '<draw:object-ole xlink:href="https://example.com/a.ole"/>'}),
    "rtf_object": b"{\\rtf1{\\object\\objemb{\\*\\objdata 0105}}}",
    "rtf_equation_object": b"{\\rtf1{\\*\\objdata 4571756174696F6E2E33}}",
    "rtf_linked_object": b"{\\rtf1{\\object\\objautlink}}",
    "rtf_remote_template": b"{\\rtf1{\\*\\template https://example.com/a.dotm}}",
    "rtf_embedded_program": b"{\\rtf1 546869732070726f6772616d2063616e6e6f742062652072756e}",
    "svg_script": SVG % b"<script>1</script>",
    "svg_embedded_html": SVG % b'<foreignObject><iframe src="https://example.com"/></foreignObject>',
    "html_smuggling": b"<html><script>var b=new " + b"Blob([at" + b"ob('eA==')]);a.href=URL.createObject" + b"URL(b);a.download='x'</script>",
    "image_with_server_script": PNG + b"<?ph" + b"p echo 1; ?>",
    "postscript_file_access": b"%!PS\n(%pi" + b"pe%id) (r) file",
    "image_script_delegate": b"push graphic-context\nfill 'url(https://example.com/a.png)'",
    "embedded_executable": ooxml({"word/embeddings/a.bin": DOS}),
    "executable_file": DOS,
    "shortcut_file": bytes.fromhex("4c0000000114020000000000c000000000000046") + b"\0" * 60,
    "script_file": b"Set s = CreateObject(\"" + SHELL.encode() + b"\")",
    "onenote_embedded_file": bytes.fromhex("e4525c7b8cd8a74daeb15378d02996d3") + b"\0" * 64
                             + bytes.fromhex("e716e3bd65261145a4c48d4d0b7a9eac") + b"<HTA:APPLI" + b"CATION>",
    "archive_with_program": z({"a/setup.exe": "x"}),
    "archive_double_extension": z({"invoice.pdf.exe": "x"}),
    "reversed_file_name": z({"a\u202efdp.exe": "x"}),
    "archive_path_escape": z({"../../a.txt": "x"}),
}


def test_every_builtin_rule_has_a_sample():
    listed = [r["rule"] for r in us.builtin_rules()]
    assert len(listed) == len(set(listed)) == ur.BUILTIN_RULES.count("\nrule "), "規則說明的格式要解析得到"
    assert set(listed) == set(SAMPLES)
    assert {r["group"] for r in us.builtin_rules()} == set(ur.GROUPS)
    assert sum(len(g["rules"]) for g in us.rule_groups()) == len(listed)


@pytest.mark.parametrize("name", sorted(SAMPLES))
def test_rule_hits_its_sample(name, rules):
    assert name in hits(SAMPLES[name], rules)


CLEAN = {
    "pdf": pdf("<< /Type /Catalog /OpenAction [3 0 R /Fit] /AAPL 1 >>", "<< /S /URI /URI (https://example.com/a.exe) >>"),
    "pdf-font-hash": pdf("<< /BaseFont /ABCDEF+Noto#20Sans#23 >>"),
    "docx": ooxml({"word/_rels/document.xml.rels": RELS.format("hyperlink", "https://example.com/"),
                   "word/media/image1.png": PNG, "word/embeddings/Microsoft_Excel.xlsx": ooxml({"xl/workbook.xml": "<x/>"})}),
    "xlsx-link": ooxml({"xl/externalLinks/externalLink1.xml": "<externalLink><externalBook/></externalLink>"}),
    "odt": odf({"styles.xml": "<x/>", "Pictures/a.png": PNG}),
    "macro-free-ole": ole({"WordDocument": b"abc", "1Table": b"x"}),
    "rtf": b"{\\rtf1\\ansi hello}",
    "svg": SVG % b'<path d="M0 0"/><style>.on-top{}</style>',
    "html": b"<html><body><svg></svg><script>console.log(1)</script></body></html>",
    "text": "會議紀錄：請在 PowerShell 執行安裝程式，附件為 setup.exe。".encode(),
    "csv": b"a,b\n1,2\n",
    "zip": z({"docs/a.pdf": pdf("<< /Type /Catalog >>"), "b.txt": "x"}),
    "png": PNG,
    "eps": b"%!PS-Adobe-3.0 EPSF-3.0\n(hello) show",
    "empty": b"",
}


@pytest.mark.parametrize("name", sorted(CLEAN))
def test_clean_files_have_no_hits(name, rules):
    assert hits(CLEAN[name], rules) == set()


def test_compressed_content_is_unpacked_first(rules):
    assert "pdf_javascript" in hits(pdf_packed(b"1 0 << /S /JavaScript /JS (x) >>"), rules)
    assert "pdf_hidden_names" in hits(pdf_packed(b"1 0 << /S /#4aavaScript >>"), rules)
    assert "pdf_script_obfuscated" in hits(pdf_packed(b"e" + b"val(une" + b"scape('%41'))", "/Length1x 1"), rules)
    # 壓縮檔裡的文件也看；巨集原始碼用一般比對看不到
    doc = macro("Sub AutoOpen()\r\nEnd Sub")
    assert b"AutoOpen" not in doc
    assert {"ooxml_macro", "office_auto_exec_macro"} <= hits(z({"a/b.docm": doc}), rules)


@pytest.mark.parametrize("packed,want", [
    ("0119B000616263646566676800696A6B6C6D6E6F70007172737475762E", b"abcdefghijklmnopqrstuv."),
    ("012FB00023616161626364658266007061676869 6A013808616B6C00306D6E6F7006710270041072737475761077 78797A003C".replace(" ", ""),
     b"#aaabcdefaaaaghijaaaaaklaaamnopqaaaaaaaaaaaarstuvwxyzaaa"),
    ("0103B00261 4500".replace(" ", ""), b"a" * 73),
])
def test_vba_decompression_matches_the_published_examples(packed, want):
    """MS-OVBA 規格第 3.2 節的三個範例。"""
    assert ur.vba_decompress(bytes.fromhex(packed)) == want


def test_broken_files_do_not_raise(rules):
    for data in list(SAMPLES.values()):
        for cut in (9, len(data) // 3, len(data) // 2, len(data) - 5):
            hits(data[:max(1, cut)], rules)
    loop = bytearray(ole({"A": b"x"}))
    struct.pack_into("<I", loop, 512 + 4, 1)                     # 目錄的 FAT 指回自己
    hits(bytes(loop), rules)
    hits(ur.OLE_MAGIC + b"\xff" * 2000, rules)


def _pdf_with(head: bytes, body: bytes, trailer: bytes = b"") -> bytes:
    return (b"%PDF-1.7\n1 0 obj\n<<" + head + b"/Length %d>>\nstream\n" % len(body) + body
            + b"\nendstream\nendobj\ntrailer\n<<" + trailer + b">>\n%%EOF")


@pytest.mark.parametrize("name", ["壞的 ZIP", "成員損壞", "PDF 資料流解不開", "PDF 裡夾帶 ZIP", "PDF 有密碼"])
def test_content_that_could_not_be_read_is_reported(name):
    """防毒掃描靠這幾個旗標決定要不要說「沒有掃描」，漏標就會把沒看到的內容說成通過。"""
    good = z({"a.txt": "hello " * 200})
    broken = bytearray(good)
    at = good.index(b"a.txt") + 5
    broken[at:at + 8] = b"\xff" * 8
    flate = b"/Filter/FlateDecode"
    data = {"壞的 ZIP": good[:-30], "成員損壞": bytes(broken),
            "PDF 資料流解不開": _pdf_with(flate, b"not zlib"),
            "PDF 裡夾帶 ZIP": _pdf_with(flate, zlib.compress(good)),
            "PDF 有密碼": _pdf_with(b"", b"x", b"/Encrypt 5 0 R")}[name]
    b = ur.Budget(30)
    list(ur.expand(data, budget=b))
    assert b.locked if name == "PDF 有密碼" else b.truncated


def test_every_pdf_stream_is_unpacked():
    objs = b"".join(b"%d 0 obj\n<</Filter/FlateDecode>>\nstream\n" % i + zlib.compress(b"content-%d" % i)
                    + b"\nendstream\nendobj\n" for i in range(1, 8))
    parts = [p.data for p in ur.expand(b"%PDF-1.7\n" + objs + b"trailer\n<</Root 1 0 R>>\n%%EOF")]
    assert [b"content-%d" % i in parts for i in range(1, 8)] == [True] * 7
    assert b"/Root 1 0 R" in parts[-1] and parts[-1].count(b"FlateDecode") == 7


def test_ordinary_content_is_not_reported_as_unread():
    for data in (z({"a.txt": "hello"}), _pdf_with(b"/Filter/FlateDecode", zlib.compress(b"BT (hi) Tj ET"))):
        b = ur.Budget(30)
        list(ur.expand(data, budget=b))
        assert not (b.truncated or b.locked or b.opaque)


def test_unpacking_is_bounded(rules, monkeypatch):
    monkeypatch.setattr(ur, "MAX_TOTAL", 1024 * 1024)
    monkeypatch.setattr(ur, "MAX_PART", 512 * 1024)
    bomb = z({f"{i}.txt": b"\0" * (4 * 1024 * 1024) for i in range(10)})
    parts = list(ur.expand(bomb))
    assert sum(len(p.data) for p in parts if p.part not in ("raw", "names")) <= 1024 * 1024
    assert max(len(p.data) for p in parts if p.part != "raw") <= 512 * 1024
    monkeypatch.setattr(ur, "MAX_PARTS", 5)
    assert len(list(ur.expand(z({f"{i}.txt": "x" for i in range(500)})))) <= 7
    deep = b"x"
    for _ in range(8):
        deep = z({"a.zip": deep})
    assert len(list(ur.expand(deep))) < 12
    t = time.monotonic()
    list(ur.expand(bomb, timeout=0.0))
    assert time.monotonic() - t < 5


def test_custom_rules_see_the_whole_file_only(rules):
    """自訂規則照「整個檔案」寫：不可以拿去比拆出來的任何一塊（包含巨集原始碼）。"""
    c = yara_x.Compiler()
    ur.define_globals(c)
    c.new_namespace("custom")
    c.add_source('rule tiny { condition: filesize < 20 } rule in_macro { strings: $a = "TopSecretMacro" condition: $a }')
    custom = c.build()
    got = {h["rule"] for h in ur.scan(ooxml({"a.txt": "x"}), custom, rules, timeout=30)}
    assert got == set()
    assert not {"in_macro", "tiny"} & {h["rule"] for h in ur.scan(macro("' TopSecretMacro"), custom, rules, timeout=30)}


# ------------------------------------------------------------------ 第三方審查：額度與「沒有全部看到」

def seen(data: bytes) -> tuple[list, ur.Budget]:
    b = ur.Budget(30)
    return list(ur.expand(data, budget=b)), b


def peak(data: bytes) -> tuple[int, ur.Budget]:
    import tracemalloc
    b = ur.Budget(30)
    tracemalloc.start()
    try:
        for _ in ur.expand(data, budget=b):
            pass
        return tracemalloc.get_traced_memory()[1], b
    finally:
        tracemalloc.stop()


def test_password_protected_office_files_are_locked():
    """有密碼的 Office 文件外層是 OLE：看不到內容，不可以顯示通過。"""
    assert seen(ole({"EncryptedPackage": b"x" * 5000, "EncryptionInfo": b"y" * 100}))[1].locked
    fib = bytearray(600)
    assert not seen(ole({"WordDocument": bytes(fib)}))[1].locked
    fib[11] = 1
    assert seen(ole({"WordDocument": bytes(fib)}))[1].locked
    bof = struct.pack("<HH", 0x0809, 16) + bytes(16)
    assert not seen(ole({"Workbook": bof + struct.pack("<HH", 0x0042, 2) + bytes(2)}))[1].locked
    assert seen(ole({"Workbook": bof + struct.pack("<HH", 0x002F, 6) + bytes(6)}))[1].locked


def test_ole_tables_cannot_use_up_memory():
    """配置表的大小照檔案實際的磁區數算；DIFAT 指向自己也要停。"""
    data = bytearray(ole({"A": b"x" * 5000}))
    data += struct.pack("<I", 7) * (20 * 1024 * 1024 // 4)
    last = len(data) // 512 - 2
    struct.pack_into("<109I", data, 76, *([last] * 109))
    struct.pack_into("<II", data, 68, last, 0xFFFFFFF0)
    used, b = peak(bytes(data))
    assert used < 60 * 1024 * 1024 and b.truncated


def test_broken_ole_chains_are_reported():
    data = bytearray(ole({"Big": b"x" * 9000}))
    whole = [p for p in seen(bytes(data))[0] if p.part == "names"]
    assert whole and not seen(bytes(data))[1].truncated
    assert seen(bytes(data[:len(data) // 2]))[1].truncated


def test_a_huge_archive_index_is_not_loaded():
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as zf:
        for i in range(70000):
            zf.writestr(zipfile.ZipInfo(f"{i:06d}-0123456789"), b"")
    used, budget = peak(b.getvalue())
    assert budget.truncated and used < 20 * 1024 * 1024
    assert not seen(z({f"{i}.txt": b"x" for i in range(500)}))[1].truncated


@pytest.mark.parametrize("comp", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_unusual_compression_is_reported_not_unpacked(comp):
    parts, b = seen(z({"a.txt": b"hello"}, comp))
    assert b.truncated and not any(p.data == b"hello" for p in parts)


def pdf_stream(dic: bytes, body: bytes) -> bytes:
    return b"%PDF-1.7\n1 0 obj <<" + dic + b">>\nstream\n" + body + b"\nendstream endobj\n"


def test_pdf_streams_that_cannot_be_read_are_reported():
    packed = zlib.compress(b"hello world" * 50)
    for dic, body, bad in ((b"/Filter/FlateDecode", packed, False), (b"/Filter/FlateDecode", packed[:-12], True),
                           (b"/Filter/LZWDecode", b"xx", True), (b"/Filter[/ASCII85Decode/FlateDecode]", b"xx", True),
                           (b"/Subtype/Image/Filter/DCTDecode", b"xx", False), (b"", b"plain", False)):
        assert seen(pdf_stream(dic, body))[1].truncated is bad, (dic, body[:8])


def test_plain_pdf_streams_count_against_the_budget():
    data = b"%PDF-1.7\n" + b"1 0 obj <<>>\nstream\nx\nendstream endobj\n" * 5000
    parts, b = seen(data)
    assert len(parts) <= ur.MAX_PARTS + 5 and b.truncated


def test_an_archive_that_starts_with_a_pdf_is_still_an_archive():
    data = z({"a.pdf": b"%PDF-1.4\n", "b/evil.exe": b"MZ"}, zipfile.ZIP_STORED)
    parts = seen(data)[0]
    assert parts[0].kind == "zip" and any(p.part == "b/evil.exe" for p in parts)
    assert any(p.part == "pdf" for p in parts), "有的程式照樣把它當 PDF 開：兩種都要看"


def test_documents_at_the_deepest_level_are_reported():
    deep = pdf_stream(b"/Filter/FlateDecode", zlib.compress(b"x"))
    assert not seen(z({"a.pdf": deep}))[1].truncated
    for _ in range(ur.MAX_DEPTH):
        deep = z({"in": deep})
    assert seen(deep)[1].truncated


def test_vba_output_is_bounded():
    """每一段解開後固定不超過 4096：壞掉的資料不可以讓它一直長。"""
    chunk = b"\xfe" + b"A" + b"\xff\x0f" * 7
    body = (chunk + b"\xff" + b"\xff\x0f" * 8) * 100
    body = body[:4000]
    data = b"\x01" + struct.pack("<H", 0xB000 | (len(body) - 1)) + body
    assert len(ur.vba_decompress(data)) <= 4096 + 4098


# ------------------------------------------------------------------ 開檔自動執行：要真的接得到

def _pdf_objs(objs: dict, *, packed: bool = False) -> bytes:
    """`{編號: 內容}` → 一份 PDF；`packed`＝放進物件資料流。"""
    if packed:
        head, body = b"", b""
        for n, v in objs.items():
            head += b"%d %d " % (n, len(body))
            body += v + b" "
        raw = zlib.compress(head + body)
        return (b"%%PDF-1.7\n9 0 obj\n<</Type/ObjStm/N %d/First %d/Filter/FlateDecode/Length %d>>\nstream\n" % (
            len(objs), len(head), len(raw))) + raw + b"\nendstream\nendobj\n"
    return b"%PDF-1.7\n" + b"".join(b"%d 0 obj\n%s\nendobj\n" % (n, v) for n, v in objs.items())


JS = b"<</S/JavaScript/JS(app.alert(1))>>"
FIELD = b"<</FT/Tx/T(total)/AA<</C 5 0 R/K 5 0 R>>>>"


@pytest.mark.parametrize("packed", [False, True])
@pytest.mark.parametrize("objs, runs", [
    ({1: b"<</Type/Catalog/OpenAction[3 0 R/Fit]>>", 4: FIELD, 5: JS}, False),
    ({1: b"<</Type/Catalog/OpenAction 2 0 R>>", 2: b"<</S/GoTo/D[3 0 R/Fit]>>", 4: FIELD, 5: JS}, False),
    ({1: b"<</Type/Catalog/OpenAction 2 0 R>>", 2: b"[3 0 R /Fit]", 5: JS}, False),
    ({1: b"<</Type/Catalog/OpenAction " + JS + b">>"}, True),
    ({1: b"<</Type/Catalog/OpenAction 5 0 R>>", 5: JS}, True),
    ({1: b"<</Type/Catalog/OpenAction 2 0 R>>", 2: b"<</S/GoTo/D[3 0 R/Fit]/Next[6 0 R 5 0 R]>>", 5: JS, 6: b"<</S/Named/N/NextPage>>"}, True),
    ({3: b"<</Type/Page/AA<</O 5 0 R>>>>", 5: JS}, True),
    ({3: b"<</Type/Page/AA 6 0 R>>", 6: b"<</O 5 0 R>>", 5: JS}, True),
    ({1: b"<</Type/Catalog/OpenAction 2 0 R>>", 2: b"<</S/GoTo/Next 2 0 R>>"}, True),
])
def test_auto_script_needs_a_real_connection(objs, runs, packed, rules):
    assert ("pdf_auto_action" in hits(_pdf_objs(objs, packed=packed), rules)) is runs


def test_many_linked_actions_do_not_take_forever(rules):
    """每個動作都接到其他所有動作：不可以把每一條路都走一遍。"""
    allof = b"[" + b" ".join(b"%d 0 R" % n for n in range(10, 60)) + b"]"
    objs = {1: b"<</Type/Catalog/OpenAction 10 0 R>>", **{n: b"<</S/GoTo/Next" + allof + b">>" for n in range(10, 60)}}
    t0 = time.monotonic()
    assert "pdf_auto_action" in hits(_pdf_objs(objs), rules)
    assert time.monotonic() - t0 < 5
