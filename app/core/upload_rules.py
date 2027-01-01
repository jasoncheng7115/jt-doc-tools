"""上傳檔案檢查的內建文件規則，以及「把文件拆開再比對」。

規則描述的是「值得管理員知道」的結構，不是病毒碼；命中只記錄與通知，不擋檔案。

直接比對檔案的原始內容看不到壓縮過的部分：Office 2007 之後的格式是 ZIP、VBA 原始碼另外壓縮、
PDF 的物件可以整批壓縮。`expand()` 把這些拆成一塊一塊，每一塊帶兩個全域變數給規則用：

* `jt_kind`：外層檔案的種類（`pdf` `ooxml` `odf` `zip` `ole` `rtf` `other`）
* `jt_part`：這一塊是什麼。`raw`＝原始檔案、`names`＝裡面的檔名清單、`vba`＝解開的巨集原始碼、
  `pdf`＝PDF 的物件（不含資料流）、`stream`＝PDF 解開的資料流、其他＝ZIP 裡的路徑（小寫）

拆解的總量、個數、時間都有上限：檔案是別人給的，不可以拿來耗盡記憶體。
"""
from __future__ import annotations

import array
import contextlib
import io
import mmap
import re
import struct
import sys
import time
import zipfile
import zlib
from typing import Iterator, NamedTuple, Optional

from . import pdf_actions, zip_guard

MAX_TOTAL = 96 * 1024 * 1024       # 解開後總共最多看這麼多
MAX_PART = 16 * 1024 * 1024        # 一塊最多看這麼多
MAX_PARTS = 3000
MAX_MINI = 64 * 1024 * 1024       # OLE 裡放小資料流的那一塊
MAX_ZIP_INDEX = 4 * 1024 * 1024    # ZIP 的檔案清單；一筆最少 46 個位元組，讀進來會放大十幾倍
MAX_NAMES = 20000
_PICTURES = (b"\x89PNG", b"\xff\xd8\xff", b"GIF8")
MAX_DEPTH = 3                      # 壓縮檔裡的文件、文件裡夾帶的文件

#: 不會拆的壓縮格式：7z、RAR、gzip、bzip2、xz、CAB
OTHER_ARCHIVES = (b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07", b"\x1f\x8b", b"BZh", b"\xfd7zXZ\x00", b"MSCF")

OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

GROUPS = ("PDF", "Office", "OpenDocument", "RTF", "網頁與圖檔", "壓縮檔與其他")

BUILTIN_RULES = r'''
// ------------------------------------------------------------------ PDF
rule pdf_javascript {
  meta: desc = "PDF 內嵌 JavaScript" group = "PDF"
  strings: $a = "/JavaScript" $b = /\/JS[ \t\r\n(<\[]/
  condition: jt_part == "pdf" and any of them
}
rule pdf_launch_action {
  meta: desc = "PDF 有開啟時執行外部程式的動作（/Launch）" group = "PDF"
  strings: $a = /\/Launch\b/
  condition: jt_part == "pdf" and $a
}
rule pdf_auto_action {
  meta: desc = "PDF 有開啟時自動執行的動作（/OpenAction 或 /AA 搭配 JavaScript）" group = "PDF"
  condition: jt_part == "pdf-auto-script"
}
rule pdf_embedded_file {
  meta: desc = "PDF 夾帶附件檔案（/EmbeddedFile）" group = "PDF"
  strings: $a = "/EmbeddedFile"
  condition: jt_part == "pdf" and $a
}
rule pdf_embedded_program {
  meta: desc = "PDF 夾帶的附件是執行檔或指令碼" group = "PDF"
  strings: $a = /\/U?F[ \t\r\n]*\([^)]{0,200}\.(exe|scr|com|pif|bat|cmd|ps1|vbs|vbe|jse|wsf|hta|lnk|msi|jar|iso|img)\)/ nocase
  condition: jt_part == "pdf" and $a
}
rule pdf_submit_form {
  meta: desc = "PDF 會把表單內容送到網址（/SubmitForm）" group = "PDF"
  strings: $a = "/SubmitForm"
  condition: jt_part == "pdf" and $a
}
rule pdf_import_data {
  meta: desc = "PDF 會匯入外部資料（/ImportData）" group = "PDF"
  strings: $a = "/ImportData"
  condition: jt_part == "pdf" and $a
}
rule pdf_remote_document {
  meta: desc = "PDF 會開啟其他位置或夾帶的文件（/GoToR 或 /GoToE）" group = "PDF"
  strings: $a = /\/GoToR\b/ $b = /\/GoToE\b/
  condition: jt_part == "pdf" and any of them
}
rule pdf_network_path {
  meta: desc = "PDF 指向 Windows 共用資料夾，開啟時可能送出登入資訊" group = "PDF"
  strings: $a = /\/U?F[ \t\r\n]*\(\\\\\\\\[A-Za-z0-9]/
  condition: jt_part == "pdf" and $a
}
rule pdf_rich_media {
  meta: desc = "PDF 內嵌 Flash 或多媒體物件（/RichMedia）" group = "PDF"
  strings: $a = "/RichMedia" $b = "application/x-shockwave-flash"
  condition: jt_part == "pdf" and any of them
}
rule pdf_xfa_form {
  meta: desc = "PDF 使用 XFA 動態表單" group = "PDF"
  strings: $a = /\/XFA\b/
  condition: jt_part == "pdf" and $a
}
rule pdf_hidden_names {
  meta: desc = "PDF 用編碼隱藏動作名稱（常見於規避檢查）" group = "PDF"
  condition: jt_part == "pdf-hidden-names"
}
rule pdf_script_obfuscated {
  meta: desc = "PDF 的 JavaScript 有混淆或常見攻擊手法" group = "PDF"
  strings:
    $a = "eval(" $b = "unescape(" $c = "String.fromCharCode" $d = "util.printf" $e = "Collab.collectEmailInfo"
    $f = "Collab.getIcon" $g = "media.newPlayer" $h = "exportDataObject" $i = "app.launchURL" $j = "%u9090"
  condition: jt_kind == "pdf" and (jt_part == "pdf" or jt_part == "stream") and (2 of them or $e or $f or $g or $h or $j)
}

// ------------------------------------------------------------------ Office
rule ooxml_macro {
  meta: desc = "Office 文件帶巨集（vbaProject.bin）" group = "Office"
  strings: $a = "vbaproject.bin" nocase
  condition: jt_kind == "ooxml" and jt_part == "names" and $a
}
rule ole_macro {
  meta: desc = "舊版 Office 文件帶巨集（VBA 專案）" group = "Office"
  strings: $a = "_VBA_PROJECT" wide
  condition: jt_kind == "ole" and jt_part == "raw" and $a
}
rule office_auto_exec_macro {
  meta: desc = "Office 巨集在開啟或關閉時自動執行（AutoOpen / Document_Open 等）" group = "Office"
  strings:
    $a = /\b(Auto_?(Open|Close|Exec|Exit|New)|Document_(Open|Close|New|BeforeClose)|Workbook_(Open|Activate|BeforeClose|BeforeSave)|DocumentOpen|DocumentBeforeClose)\b/ nocase
  condition: jt_part == "vba" and $a
}
rule office_macro_runs_program {
  meta: desc = "Office 巨集會執行其他程式" group = "Office"
  strings:
    $a = /\bShell[ \t]*\(?[ \t]*["A-Za-z]/ nocase $b = "WScript.Shell" nocase $c = "Shell.Application" nocase
    $d = "ShellExecute" nocase $e = "winmgmts:" nocase $f = "Win32_Process" nocase
  condition: jt_part == "vba" and any of them
}
rule office_macro_downloads {
  meta: desc = "Office 巨集會從網路下載內容" group = "Office"
  strings:
    $a = "URLDownloadToFile" nocase $b = "XMLHTTP" nocase $c = "WinHttpRequest" nocase
    $d = "InternetExplorer.Application" nocase $e = "Net.WebClient" nocase $f = "InternetOpenUrl" nocase
  condition: jt_part == "vba" and any of them
}
rule office_macro_powershell {
  meta: desc = "Office 巨集會呼叫 PowerShell 或命令提示字元" group = "Office"
  strings:
    $a = "powershell" nocase $b = /\bcmd(\.exe)?[ \t]+\/[ck]\b/ nocase $c = "mshta" nocase $d = "rundll32" nocase
    $e = "regsvr32" nocase $f = "certutil" nocase $g = "bitsadmin" nocase
  condition: jt_part == "vba" and any of them
}
rule office_macro_memory_api {
  meta: desc = "Office 巨集會直接呼叫系統的記憶體或執行緒函式" group = "Office"
  strings:
    $a = "VirtualAlloc" nocase $b = "RtlMoveMemory" nocase $c = "CreateThread" nocase $d = "WriteProcessMemory" nocase
    $e = "VirtualProtect" nocase $f = "NtAllocateVirtualMemory" nocase $g = "EnumSystemLocales" nocase
  condition: jt_part == "vba" and 2 of them
}
rule office_macro_writes_file {
  meta: desc = "Office 巨集會寫出二進位檔案" group = "Office"
  strings:
    $a = "ADODB.Stream" nocase $b = "SaveToFile" nocase $c = /\bOpen\b[^\r\n]{1,200}\bFor[ \t]+Binary\b/ nocase
  condition: jt_part == "vba" and any of them
}
rule office_macro_persistence {
  meta: desc = "Office 巨集會修改登錄檔、排程或啟動項目" group = "Office"
  strings:
    $a = "RegWrite" nocase $b = "CurrentVersion\\Run" nocase $c = "schtasks" nocase $d = "Schedule.Service" nocase
    $e = "\\Startup\\" nocase
  condition: jt_part == "vba" and any of them
}
rule office_macro_obfuscated {
  meta: desc = "Office 巨集大量拼湊字元，內容可能經過混淆" group = "Office"
  strings: $a = /\bChrW?\$?[ \t]*\([ \t]*(&H)?[0-9A-F]+/ nocase $b = "StrReverse" nocase $c = /\bXor\b/ nocase
  condition: jt_part == "vba" and (#a > 40 or ($b and #a > 5) or ($c and #a > 15))
}
rule office_excel4_macro {
  meta: desc = "Excel 使用舊式的 Excel 4.0 巨集工作表" group = "Office"
  strings: $a = "xl/macrosheets/" nocase
  condition: jt_kind == "ooxml" and jt_part == "names" and $a
}
rule office_remote_template {
  meta: desc = "Word 文件開啟時會載入網路上的範本" group = "Office"
  strings: $a = /<Relationship[^>]{0,600}attachedTemplate[^>]{0,600}>/ nocase $b = /Target[ \t]*=[ \t]*["'](https?:|\\\\|file:\/\/\/?\\\\|ftp:)/ nocase
  condition: jt_kind == "ooxml" and jt_part endswith ".rels" and $a and $b
}
rule office_remote_object {
  meta: desc = "Office 文件會載入外部物件或網頁（外部 OLE 或框架）" group = "Office"
  strings: $a = /<Relationship[^>]{0,600}\/(oleObject|frame|subDocument|externalLinkPath\/oleObject)["'][^>]{0,600}(https?:|mhtml:|\\\\\\\\)/ nocase
  condition: jt_kind == "ooxml" and jt_part endswith ".rels" and $a
}
rule office_msdt_protocol {
  meta: desc = "文件會呼叫系統工具的特殊網址（ms-msdt、search-ms 等）" group = "Office"
  strings: $a = "ms-msdt:" nocase $b = "search-ms:" nocase $c = "ms-officecmd:" nocase $d = /["'(]mhtml:https?:/ nocase
  condition: (jt_kind == "ooxml" or jt_kind == "rtf" or jt_kind == "other" or jt_kind == "odf") and any of them
}
rule office_dde {
  meta: desc = "Office 文件使用 DDE 執行外部命令" group = "Office"
  strings: $a = /\bDDE(AUTO)?[ \t]+["\\A-Za-z]/ $b = /<ddeLink[^>]{0,300}ddeService[ \t]*=[ \t]*["'](cmd|powershell|mshta|excel|msexcel)/ nocase
  condition: jt_kind == "ooxml" and ((jt_part startswith "word/" and jt_part endswith ".xml" and $a) or (jt_part startswith "xl/externallinks/" and $b))
}
rule office_ole_package {
  meta: desc = "Office 文件內嵌 OLE 套件物件（可以夾帶任意檔案）" group = "Office"
  strings: $a = "Ole10Native" wide $b = "Ole10Native"
  condition: (jt_kind == "ole" or jt_kind == "ooxml") and jt_part != "vba" and any of them
}
rule office_activex {
  meta: desc = "Office 文件內含 ActiveX 控制項" group = "Office"
  strings: $a = "/activex/activex" nocase
  condition: jt_kind == "ooxml" and jt_part == "names" and $a
}
rule office_equation_object {
  meta: desc = "文件內嵌舊版方程式編輯器物件（常見於攻擊文件）" group = "Office"
  strings: $a = "Equation.3" $b = "Equation.3" wide $c = { 02 CE 02 00 00 00 00 00 C0 00 00 00 00 00 00 46 }
  condition: (jt_kind == "ole" or jt_kind == "ooxml") and $c and ($a or $b or jt_part != "raw")
}
rule office_embedded_webpage {
  meta: desc = "Word 文件夾帶整份網頁內容（altChunk）" group = "Office"
  strings: $a = /<Relationship[^>]{0,600}\/aFChunk["'][^>]{0,600}\.(html?|mht|mhtml)["']/ nocase
  condition: jt_kind == "ooxml" and jt_part endswith ".rels" and $a
}
rule office_ribbon_onload {
  meta: desc = "Office 自訂功能區在開啟時執行巨集" group = "Office"
  strings: $a = /<customUI[^>]{0,600}onLoad[ \t]*=/ nocase
  condition: jt_kind == "ooxml" and jt_part startswith "customui/" and $a
}

// ------------------------------------------------------------------ OpenDocument
rule odf_macro {
  meta: desc = "OpenDocument 文件帶巨集" group = "OpenDocument"
  strings: $a = /\bBasic\/[^\n]{1,200}\/[^\n]{1,200}\.xml\n/ $b = /\bScripts\/(python|javascript|beanshell)\/[^\n]{1,200}\n/ nocase
  condition: jt_kind == "odf" and jt_part == "names" and any of them
}
rule odf_auto_macro {
  meta: desc = "OpenDocument 文件在開啟時自動執行巨集" group = "OpenDocument"
  strings: $a = /<script:event-listener[^>]{0,400}event-name[ \t]*=[ \t]*["'](dom:load|office:start-app|office:load-finished|dom:unload)["'][^>]{0,400}(vnd\.sun\.star\.script|macro-name)/ nocase
  condition: jt_kind == "odf" and jt_part endswith ".xml" and $a
}
rule odf_remote_object {
  meta: desc = "OpenDocument 文件會載入網路路徑上的物件" group = "OpenDocument"
  strings: $a = /<(draw:object|draw:object-ole|draw:plugin|draw:applet|draw:floating-frame)\b[^>]{0,400}xlink:href[ \t]*=[ \t]*["'](https?:|file:\/\/[a-z0-9]|\\\\)/ nocase
  condition: jt_kind == "odf" and jt_part endswith ".xml" and $a
}

// ------------------------------------------------------------------ RTF
rule rtf_object {
  meta: desc = "RTF 內嵌物件（objdata / objupdate，常見於攻擊文件）" group = "RTF"
  strings: $a = "\\objdata" $b = "\\objupdate"
  condition: jt_kind == "rtf" and any of them
}
rule rtf_equation_object {
  meta: desc = "RTF 內嵌舊版方程式編輯器物件（常見於攻擊文件）" group = "RTF"
  strings: $a = "4571756174696f6e2e33" nocase $b = "02ce020000000000c000000000000046" nocase
  condition: jt_kind == "rtf" and any of them
}
rule rtf_linked_object {
  meta: desc = "RTF 物件會自動從網路載入內容" group = "RTF"
  strings: $a = "\\objautlink" $b = "4f4c45324c696e6b" nocase $c = "e0c9ea79f9bace118c8200aa004ba90b" nocase
  condition: jt_kind == "rtf" and any of them
}
rule rtf_remote_template {
  meta: desc = "RTF 開啟時會載入網路上的範本" group = "RTF"
  strings: $a = /\{\\\*\\template[ \t\r\n]+[^}]{0,20}(https?:|\\\\\\\\|ftp:)/ nocase
  condition: jt_kind == "rtf" and $a
}
rule rtf_embedded_program {
  meta: desc = "RTF 裡藏有執行檔內容" group = "RTF"
  strings: $a = "546869732070726f6772616d2063616e6e6f742062652072756e" nocase
  condition: jt_kind == "rtf" and $a
}

// ------------------------------------------------------------------ 網頁與圖檔
rule svg_script {
  meta: desc = "SVG 圖檔內含指令碼" group = "網頁與圖檔"
  strings: $svg = "<svg" nocase $html = "<html" nocase $s = "<script" nocase $on = /\son(load|error|click|begin|end|mouse[a-z]+|focus[a-z]*|activate)\s*=/ nocase $j = /href[ \t]*=[ \t]*["']\s*javascript:/ nocase
  condition: jt_kind == "other" and $svg in (0..4096) and not $html in (0..4096) and ($s or $on or $j)
}
rule svg_embedded_html {
  meta: desc = "SVG 圖檔內嵌網頁框架" group = "網頁與圖檔"
  strings: $svg = "<svg" nocase $html = "<html" nocase $f = "<foreignObject" nocase $i = /<(iframe|embed|object|form)\b/ nocase
  condition: jt_kind == "other" and $svg in (0..4096) and not $html in (0..4096) and $f and $i
}
rule html_smuggling {
  meta: desc = "網頁檔會在瀏覽器裡組出檔案並下載" group = "網頁與圖檔"
  strings:
    $h = /<(html|script|svg|body)\b/ nocase $b = "new Blob(" $s = "msSaveOrOpenBlob" $u = "createObjectURL"
    $d = /\.download[ \t]*=/ $e = "atob(" $k = "fromCharCode"
  condition: jt_kind == "other" and $h in (0..8192) and ($s or ($b and $u)) and ($d or $s) and ($e or $k)
}
rule image_with_server_script {
  meta: desc = "圖檔裡藏有網頁伺服器程式碼" group = "網頁與圖檔"
  strings: $a = /<\?php[ \t\r\n]/ nocase $b = "<%@ page" nocase $c = "<%eval" nocase
  condition: jt_part == "raw" and (uint16be(0) == 0xffd8 or uint32be(0) == 0x89504e47 or uint32be(0) == 0x47494638) and any of them
}
rule postscript_file_access {
  meta: desc = "PostScript 檔會讀寫檔案或執行命令" group = "網頁與圖檔"
  strings: $a = "%pipe%" $b = /\([^)]{1,200}\)[ \t\r\n]*\([rwa]\+?\)[ \t\r\n]*file\b/ $c = ".forceput" $d = "/.libfile"
  condition: jt_kind == "other" and uint16be(0) == 0x2521 and any of them
}
rule image_script_delegate {
  meta: desc = "圖片指令檔會讀取外部位置（MVG / MSL）" group = "網頁與圖檔"
  strings: $m = "push graphic-context" nocase $g = /<(image|msl)>\s*<(read|image|write)\b/ nocase $u = /(url\(|filename=)["']?(https?:|ephemeral:|msl:|label:@|\|)/ nocase
  condition: jt_kind == "other" and ($m or $g) and $u
}

// ------------------------------------------------------------------ 壓縮檔與其他
rule embedded_executable {
  meta: desc = "文件裡藏有 Windows 執行檔" group = "壓縮檔與其他"
  strings: $a = "This program cannot be run in DOS mode"
  condition: $a and (jt_part != "raw" or uint16(0) != 0x5a4d)
}
rule executable_file {
  meta: desc = "檔案本身是執行檔" group = "壓縮檔與其他"
  strings: $a = "This program cannot be run in DOS mode"
  condition: jt_part == "raw" and ((uint16(0) == 0x5a4d and $a) or uint32be(0) == 0x7f454c46)
}
rule shortcut_file {
  meta: desc = "檔案是 Windows 捷徑（可以執行任意命令）" group = "壓縮檔與其他"
  condition: uint32be(0) == 0x4c000000 and uint32be(4) == 0x01140200 and uint32be(12) == 0xc0000000
}
rule script_file {
  meta: desc = "檔案是 Windows 指令碼（HTA、VBScript、PowerShell 等）" group = "壓縮檔與其他"
  strings: $a = "<HTA:APPLICATION" nocase $b = /CreateObject[ \t]*\([ \t]*["'](WScript\.Shell|Shell\.Application|Scripting\.FileSystemObject)/ nocase $c = /new[ \t]+ActiveXObject[ \t]*\([ \t]*["'](WScript\.Shell|Shell\.Application|MSXML2)/ nocase $d = /powershell(\.exe)?[ \t][^\r\n]{0,200}-(enc|encodedcommand|e)[ \t]+[A-Za-z0-9+\/=]{40}/ nocase
  condition: jt_kind == "other" and jt_part == "raw" and any of them
}
rule onenote_embedded_file {
  meta: desc = "OneNote 筆記夾帶執行檔或指令碼" group = "壓縮檔與其他"
  strings: $h = { E4 52 5C 7B 8C D8 A7 4D AE B1 53 78 D0 29 96 D3 } $f = { E7 16 E3 BD 65 26 11 45 A4 C4 8D 4D 0B 7A 9E AC } $x = "<HTA:APPLICATION" nocase $m = "This program cannot be run in DOS mode" $w = "WScript.Shell" nocase $p = "powershell" nocase
  condition: $h at 0 and $f and any of ($x, $m, $w, $p)
}
rule archive_with_program {
  meta: desc = "壓縮檔裡有執行檔或指令碼" group = "壓縮檔與其他"
  strings: $a = /\.(exe|scr|com|pif|bat|cmd|ps1|vbs|vbe|jse|wsf|hta|lnk|msi|cpl|jar)\n/ nocase
  condition: jt_part == "names" and (jt_kind == "zip" or jt_kind == "ooxml" or jt_kind == "odf") and $a
}
rule archive_double_extension {
  meta: desc = "壓縮檔裡有偽裝副檔名的檔案（例如 .pdf.exe）" group = "壓縮檔與其他"
  strings: $a = /\.(pdf|docx?|xlsx?|pptx?|jpe?g|png|txt|csv|od[tsp])[ _]{0,100}\.(exe|scr|com|pif|bat|cmd|ps1|vbs|vbe|js|jse|wsf|hta|lnk|msi)\n/ nocase
  condition: jt_part == "names" and $a
}
rule reversed_file_name {
  meta: desc = "檔名用反向文字字元隱藏真正的副檔名" group = "壓縮檔與其他"
  strings: $a = { E2 80 AE }
  condition: jt_part == "names" and $a
}
rule archive_path_escape {
  meta: desc = "壓縮檔裡的檔案想寫到目錄外面" group = "壓縮檔與其他"
  strings: $a = /[\n\/\\]\.\.[\/\\]/ $b = /\n[A-Za-z]:[\/\\]/ $c = "\n/"
  condition: jt_part == "names" and jt_kind == "zip" and any of them
}
'''


class MappedFile(mmap.mmap):
    """唯讀對映的檔案：大檔不整份讀進記憶體。切片、搜尋跟 `bytes` 一樣用。"""

    def seekable(self) -> bool:                   # zipfile 會問；Python 3.13 之前的 mmap 沒有
        return True

    def startswith(self, prefix) -> bool:
        return self[:16].startswith(prefix)


@contextlib.contextmanager
def mapped(f):
    """把開著的檔案對映成 `MappedFile`；空檔、不是真的檔案時給 `bytes`。"""
    try:
        m = MappedFile(f.fileno(), 0, access=mmap.ACCESS_READ)
    except (OSError, ValueError, AttributeError):   # io.UnsupportedOperation 也是 OSError
        f.seek(0)
        yield f.read()
        return
    try:
        yield m
    finally:
        with contextlib.suppress(BufferError):
            m.close()


#: `jt_part` 的固定名稱。壓縮檔裡剛好叫這些名字的檔案前面加 `./`，不可以跟它們混在一起
_KINDS_OF_PART = frozenset({"raw", "names", "vba", "pdf", "stream", "attachment", "pdf-hidden-names"})


class Part(NamedTuple):
    kind: str
    part: str
    data: bytes


class Budget:
    """拆解的額度。`truncated`：有東西因為額度、時間或層數而沒有看到（防毒掃描要據此說「沒有完整掃描」）。"""

    def __init__(self, timeout: float, *, total: int = 0, part: int = 0, pictures: bool = False):
        self.left, self.parts = total or MAX_TOTAL, MAX_PARTS
        self.part, self.pictures = part or MAX_PART, pictures
        self.deadline = time.monotonic() + timeout
        self.truncated = False
        self.locked = False               # 有密碼、打不開的內容
        self.opaque = False               # 不會拆的壓縮格式（7z、RAR 等）

    def take(self, n: int) -> bool:
        self.left -= n
        self.parts -= 1
        return self.ok(0)

    def ok(self, need: int = 1) -> bool:
        good = self.left >= need and self.parts >= need and time.monotonic() < self.deadline
        self.truncated = self.truncated or not good
        return good


def sniff(data: bytes) -> str:
    head = data[:1024]
    if data[:4] in (b"PK\x03\x04", b"PK\x05\x06"):        # 固定的檔頭優先：ZIP 的開頭可能就放著一份 PDF
        return "zip"
    if data[:8] == OLE_MAGIC:
        return "ole"
    if b"%PDF-" in head:
        return "pdf"
    if head.lstrip()[:4] == b"{\\rt":
        return "rtf"
    return "other"


def expand(data: bytes, *, timeout: float = 30.0, budget: Optional[Budget] = None) -> Iterator[Part]:
    """把文件拆成要比對的每一塊；第一塊是原始內容。壞掉的檔案能拆多少算多少，不丟例外。"""
    yield from _expand(data, budget or Budget(timeout), 0)


def _expand(data: bytes, budget: Budget, depth: int) -> Iterator[Part]:
    kind = sniff(data)
    try:
        if kind == "zip":
            yield from _zip(data, budget, depth)
            if b"%PDF-" in data[:1024]:               # 有的程式照樣把它當 PDF 開：兩種都看
                yield from _pdf(data, budget)
            return
        yield Part(kind, "raw", data)
        if kind == "pdf":
            yield from _pdf(data, budget)
        elif kind == "ole":
            yield from _ole(data, budget)
    except (ValueError, struct.error, IndexError, OverflowError, RecursionError):
        budget.truncated = True


def _zip(data: bytes, budget: Budget, depth: int) -> Iterator[Part]:
    if zip_guard.index_size(data if isinstance(data, mmap.mmap) else io.BytesIO(data)) > MAX_ZIP_INDEX:
        budget.truncated = True
        yield Part("zip", "raw", data)
        return
    try:
        zf = zipfile.ZipFile(data if isinstance(data, mmap.mmap) else io.BytesIO(data))  # noqa: SIM115 — 下面的 with 會關
        infos = zf.infolist()
    except (zipfile.BadZipFile, NotImplementedError, ValueError, struct.error, OSError):
        budget.truncated = True
        yield Part("zip", "raw", data)
        return
    with zf:
        names = [i.filename for i in infos]
        low = {n.lower() for n in names}
        kind = ("ooxml" if "[content_types].xml" in low
                else "odf" if "meta-inf/manifest.xml" in low and ("mimetype" in low or "content.xml" in low) else "zip")
        yield Part(kind, "raw", data)
        yield Part(kind, "names", ("\n" + "\n".join(names[:MAX_NAMES]) + "\n").encode("utf-8", "surrogatepass"))
        budget.truncated = budget.truncated or len(names) > MAX_NAMES
        # 先看最可能有問題的，免得被一堆圖片用完額度
        for info in sorted(infos, key=lambda i: _member_rank(i.filename)):
            if info.is_dir():
                continue
            if info.flag_bits & 0x1:
                budget.locked = True
                continue
            if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                budget.truncated = True            # 其他壓縮法會照檔案寫的大小配置記憶體，不解
                continue
            if not budget.ok():
                return
            try:
                with zf.open(info) as f:
                    body = f.read(min(budget.part, budget.left))
                    budget.truncated = budget.truncated or info.file_size > len(body)
            except (zipfile.BadZipFile, NotImplementedError, RuntimeError, zlib.error, EOFError, OSError, ValueError):
                budget.truncated = True            # 損壞或不支援的壓縮法：這一個沒看到
                continue
            if not budget.take(len(body)):
                return
            if body.startswith(_PICTURES) and not budget.pictures:      # 圖片本身不用逐條比對
                continue
            low_name = info.filename.lower()
            yield Part(kind, "./" + low_name if low_name in _KINDS_OF_PART else low_name, body)
            if kind == "zip" and body.startswith(OTHER_ARCHIVES):
                budget.opaque = True
            inner = sniff(body)
            if inner == "ole":
                yield from (p._replace(kind=kind) for p in _ole(body, budget) if p.part != "raw")
            elif inner != "other":
                if depth + 1 < MAX_DEPTH:
                    yield from (p for p in _expand(body, budget, depth + 1) if p.part != "raw" or p.kind in ("pdf", "rtf"))
                else:
                    budget.truncated = True


def _member_rank(name: str) -> int:
    n = name.lower()
    if n.endswith((".bin", ".rels")) or "macro" in n or n.startswith(("basic/", "scripts/", "customui/")):
        return 0
    return 2 if n.endswith((".png", ".jpg", ".jpeg", ".gif", ".emf", ".wmf", ".ttf", ".odttf", ".tif", ".tiff")) else 1


# ------------------------------------------------------------------ PDF

_STREAM = re.compile(rb"stream(?:\r\n|\n|\r)")
#: 不用看的資料流：圖片與字型
_PDF_PICTURE = re.compile(rb"/Subtype\s*/(Image|Type1C|CIDFontType0C|OpenType)|/Length1\b|/(DCT|JPX|CCITTFax|JBIG2)Decode\b")
_HEX_NAME = re.compile(rb"/[A-Za-z0-9#]{2,40}")
_SENSITIVE = (b"JavaScript", b"JS", b"OpenAction", b"AA", b"Launch", b"EmbeddedFile", b"RichMedia", b"XFA",
              b"SubmitForm", b"GoToR", b"GoToE", b"ImportData")


def _plain_names(data: bytes) -> tuple[bytes, bool]:
    """把 `/J#61vaScript` 這種寫法還原。回（還原後的內容, 有沒有藏敏感的名稱）。"""
    hidden = False

    def fix(m: "re.Match[bytes]") -> bytes:
        nonlocal hidden
        s = m.group(0)
        if b"#" not in s:
            return s
        t = re.sub(rb"#([0-9A-Fa-f]{2})", lambda x: bytes([int(x.group(1), 16)]), s)
        if t != s and t[1:] in _SENSITIVE:
            hidden = True
        return t

    return (_HEX_NAME.sub(fix, data), hidden) if b"#" in data else (data, False)


def _note_container(body: bytes, budget: Budget) -> None:
    """PDF 與 OLE 裡夾帶的壓縮檔、文件不再往下拆，要標成沒有全部看到。"""
    if body.startswith(OTHER_ARCHIVES):
        budget.opaque = True
    elif body[:4] == b"PK\x03\x04" or body[:8] == OLE_MAGIC or body[:5] == b"%PDF-":
        budget.truncated = True


class _PdfObjects:
    """只留下跟「自動執行」有關的物件，用來看開檔動作**真的接到** JavaScript，而不是剛好都出現在檔案裡。"""
    #: 有動作的物件；`/AA` 另外放成一個物件時，裡面第一個鍵一定是這些觸發時機之一
    WANTED = re.compile(rb"/(?:OpenAction|AA|JavaScript|JS)\b|^\s*<<\s*/(?:O|C|E|X|D|U|Fo|Bl|PO|PC|PV|PI)\b")
    MAX_ONE, MAX_ALL = 64 * 1024, 8 * 1024 * 1024
    #: 頁面打開、註解所在的頁面打開或看得到時。其他（欄位計算、滑鼠移過）要使用者操作才會執行
    ON_OPEN = ("O", "PO", "PV")

    def __init__(self) -> None:
        self.objs: dict[int, list[bytes]] = {}
        self.size, self.full, self.steps = 0, False, 0

    def add(self, num: int, body: bytes) -> None:
        # `/Next` 在書籤裡也有，而且很多；書籤一定有標題
        if not self.WANTED.search(body) and (b"/Next" not in body or b"/Title" in body):
            return
        if len(body) > self.MAX_ONE or self.size > self.MAX_ALL:
            self.full = True
            return
        self.size += len(body)
        self.objs.setdefault(num, []).append(body)      # 更新過的檔案同一個編號有好幾份，都看

    def add_plain(self, text: bytes) -> None:
        marks = list(re.finditer(rb"(\d{1,10})\s+\d{1,5}\s+obj\b", text))
        for m, nxt in zip(marks, [*marks[1:], None]):
            end = nxt.start() if nxt else len(text)
            stop = text.find(b"endobj", m.end(), end)
            self.add(int(m[1]), text[m.end():stop if stop >= 0 else end])

    def add_stream(self, dic: bytes, body: bytes) -> None:
        """物件資料流：前面是一串「編號 位置」。"""
        m = re.search(rb"/First\s+(\d{1,9})", dic)
        first = int(m[1]) if m else 0
        nums = [int(x) for x in body[:first].split() if x.isdigit() and len(x) < 11]
        pairs = list(zip(nums[::2], nums[1::2]))
        for (num, at), nxt in zip(pairs, [*pairs[1:], (0, len(body))]):
            self.add(num, _plain_names(body[first + at:first + nxt[1] if nxt[0] else len(body)])[0])

    def _values(self, v, depth: int = 0) -> Iterator[object]:
        """引用的話取出那個物件（可能有好幾份）；看不懂的給 None。"""
        m = re.match(r"(\d+) \d+ R$", v) if isinstance(v, str) else None
        if not m:
            yield v
        elif depth < 20:
            for raw in self.objs.get(int(m[1]), []):
                try:
                    got = pdf_actions.parse(re.sub(r"\s+", " ", raw.decode("latin-1")))
                except ValueError:
                    got = None
                yield from self._values(got, depth + 1)

    def _script(self, v, depth: int = 0) -> bool:
        for x in self._values(v):
            self.steps += 1                             # 動作可以互相接成一大片，走太多步也停
            if x is None or depth > 20 or self.steps > 20000:
                return True                             # 看不懂、接太長：寧可列出來
            if isinstance(x, list):
                if any(self._script(y, depth + 1) for y in x):
                    return True
            elif isinstance(x, dict) and (x.get("S") == "/JavaScript" or "JS" in x
                                          or "Next" in x and self._script(x["Next"], depth + 1)):
                return True
        return False

    def runs_script(self) -> bool:
        for raw in [b for many in self.objs.values() for b in many]:
            if b"/OpenAction" not in raw and b"/AA" not in raw:
                continue
            try:
                top = pdf_actions.parse(re.sub(r"\s+", " ", raw.decode("latin-1")))
            except ValueError:
                if b"/JavaScript" in raw:
                    return True
                continue
            todo = [top]
            while todo:
                v = todo.pop()
                if isinstance(v, list):
                    todo += v
                    continue
                if not isinstance(v, dict):
                    continue
                todo += v.values()
                act = v.get("OpenAction")
                if act is not None and any(not isinstance(x, list) and self._script(x) for x in self._values(act)):
                    return True
                for aa in self._values(v["AA"]) if "AA" in v else []:
                    if isinstance(aa, dict) and any(self._script(aa[k]) for k in self.ON_OPEN if k in aa):
                        return True
        return False


def _pdf(data: bytes, budget: Budget) -> Iterator[Part]:
    skeleton: list[bytes] = []
    objs = _PdfObjects()
    room, pos, hidden = budget.part, 0, False

    def keep(a: int, b: int) -> None:
        """留下資料流以外的部分；總量有上限（大檔不可以整份複製進記憶體）。"""
        nonlocal room
        if room <= 0:
            budget.truncated = budget.truncated or b > a
            return
        got = data[a:min(b, a + room)]
        room -= len(got)
        budget.truncated = budget.truncated or len(got) < b - a
        skeleton.append(got)
    while budget.ok():
        m = _STREAM.search(data, pos)
        if not m:
            break
        keep(pos, m.start())
        end = data.find(b"endstream", m.end())
        if end < 0:
            end = len(data)
        dic = data[max(pos, m.start() - 2000):m.start()]
        k = dic.rfind(b" obj")
        dic = dic[k:] if k >= 0 else dic
        # 圖片與字型不看；其他用 Flate 壓的解開來看（物件資料流、JavaScript、附件）
        if b"FlateDecode" in dic and not _PDF_PICTURE.search(dic):
            z = zlib.decompressobj()
            try:
                packed = data[m.end():min(end, m.end() + budget.part)]
                budget.truncated = budget.truncated or len(packed) < end - m.end()
                body = z.decompress(packed, min(budget.part, max(1, budget.left)))
            except zlib.error:
                body = b""
                budget.truncated = True            # 有密碼、損壞，或外面還包了一層別的編碼
            if z.unconsumed_tail or not z.eof:     # 超過上限，或資料不完整
                budget.truncated = True
            if body:
                _note_container(body, budget)
                if not budget.take(len(body)):
                    break
                if b"/ObjStm" in dic:
                    objs.add_stream(dic, body)
                    body, h = _plain_names(body)
                    hidden = hidden or h
                    yield Part("pdf", "pdf", body)
                else:
                    yield Part("pdf", "stream", body)
        elif b"/Filter" not in dic:
            size = end - m.end()
            if size < budget.part and budget.take(size):
                _note_container(data[m.end():min(end, m.end() + 16)], budget)
                yield Part("pdf", "stream", data[m.end():end])
            else:
                budget.truncated = True
        elif not _PDF_PICTURE.search(dic):
            budget.truncated = True                # 不會解的編碼（LZW、ASCII85…）
        pos = end + len(b"endstream")          # 停在 end 的話，下一輪會把 endstream 認成新的一段
    keep(pos, len(data))
    body, h = _plain_names(b"\n".join(skeleton))
    if re.search(rb"/Encrypt\s*(?:\d+\s+\d+\s+R|<<)", body):
        budget.locked = True
    yield Part("pdf", "pdf", body)
    objs.add_plain(body)
    budget.truncated = budget.truncated or objs.full
    if objs.runs_script():
        yield Part("pdf", "pdf-auto-script", b"")
    if hidden or h:
        yield Part("pdf", "pdf-hidden-names", b"")


# ------------------------------------------------------------------ OLE（舊版 Office、vbaProject.bin）

_FREE = 0xFFFFFFFA


def ole_streams(data: bytes, budget: Budget) -> Iterator[tuple[str, bytes]]:
    """讀 OLE 複合檔的每一個資料流（名稱, 內容）。鏈結有環、斷掉、超過上限時有多少算多少，並標成沒有全部看到。

    配置表一律用 `array`（一筆四個位元組）而且不超過檔案實際的磁區數：檔案可以亂寫，不可以照它說的配置記憶體。"""
    if data[:8] != OLE_MAGIC:
        return
    if len(data) < 512:
        budget.truncated = True
        return
    ssz, msz = 1 << min(struct.unpack_from("<H", data, 30)[0], 12), 1 << min(struct.unpack_from("<H", data, 32)[0], 8)
    if ssz < 512 or msz < 16:
        budget.truncated = True
        return
    dir_start, = struct.unpack_from("<I", data, 48)
    cutoff, mini_start = struct.unpack_from("<II", data, 56)
    difat_start, = struct.unpack_from("<I", data, 68)
    sectors, per = len(data) // ssz + 1, ssz // 4
    need = sectors // per + 2                        # 用得到的 FAT 磁區數

    def sector(i: int) -> bytes:
        return data[(i + 1) * ssz:(i + 2) * ssz]

    def table(raw: bytes) -> array.array:
        a = array.array("I", raw[:len(raw) // 4 * 4])
        if sys.byteorder == "big":
            a.byteswap()
        return a

    fat_ids = [x for x in struct.unpack_from("<109I", data, 76) if x < _FREE]
    seen: set[int] = set()
    while difat_start < _FREE and len(fat_ids) < need:
        s = sector(difat_start)
        if len(s) < ssz or difat_start in seen:
            budget.truncated = True
            break
        seen.add(difat_start)
        ids = table(s)
        fat_ids += [x for x in ids[:-1] if x < _FREE]
        difat_start = ids[-1]
    fat = table(b"".join(sector(i) for i in fat_ids[:need]))

    def chain(start: int, links, get, size: int, *, exact: bool = True) -> bytes:
        """`exact`：`size` 是檔案自己寫的長度，讀不到那麼多就是壞掉；否則 `size` 只是上限。"""
        out, visited, got = [], set(), 0
        while start < _FREE and got < size:
            s = get(start)
            if not s or start in visited:
                budget.truncated = True
                break
            visited.add(start)
            out.append(s)
            got += len(s)
            start = links[start] if start < len(links) else _FREE + 4
        if (got < size) if exact else (start < _FREE and got >= size):
            budget.truncated = True
        return b"".join(out)[:size]

    directory = chain(dir_start, fat, sector, 4 * 1024 * 1024, exact=False)
    entries = []
    for off in range(0, len(directory) - 127, 128):
        n, typ = struct.unpack_from("<HB", directory, off + 64)
        start, size = struct.unpack_from("<II", directory, off + 116)
        if typ:
            entries.append((directory[off:off + max(0, min(n, 64) - 2)].decode("utf-16-le", "replace"), typ, start, size))
    root = next((e for e in entries if e[1] == 5), None)
    minis = b""
    links = table(b"")
    if root and root[2] < _FREE:
        minis = chain(root[2], fat, sector, MAX_MINI, exact=False)
        links = table(chain(mini_start, fat, sector, len(minis) // msz * 4 + ssz, exact=False))
    for name, typ, start, size in entries:
        if typ != 2:
            continue
        whole, size = size, min(size, budget.part)
        budget.truncated = budget.truncated or size < whole
        if whole < cutoff:
            yield name, chain(start, links, lambda i: minis[i * msz:(i + 1) * msz], size)
        else:
            yield name, chain(start, fat, sector, size)


def _ole_locked(name: str, body: bytes) -> bool:
    """有密碼的 Office 文件：新格式整份包在 `EncryptedPackage` 裡，舊格式在本文開頭有記號。"""
    n = name.lower()
    if n == "encryptedpackage":
        return True
    if n == "worddocument" and len(body) >= 12:
        return bool(struct.unpack_from("<H", body, 10)[0] & 0x0100)          # FIB 的 fEncrypted
    if n in ("workbook", "book"):
        pos = 0
        for _ in range(8):                                                   # FILEPASS 緊接在 BOF 後面
            if pos + 4 > len(body):
                break
            kind, size = struct.unpack_from("<HH", body, pos)
            if kind == 0x002F:
                return True
            pos += 4 + size
    return False


def vba_decompress(data: bytes) -> bytes:
    """MS-OVBA 2.4.1 的壓縮格式（VBA 原始碼）。"""
    if not data or data[0] != 1:
        return b""
    out, pos = bytearray(), 1
    while pos + 2 <= len(data) and len(out) < MAX_PART:
        head, = struct.unpack_from("<H", data, pos)
        if (head >> 12) & 7 != 3:
            break
        end, pos, begin = min(len(data), pos + (head & 0xFFF) + 3), pos + 2, len(out)
        if not head >> 15:
            out += data[pos:pos + 4096]
            pos = end
            continue
        while pos < end and len(out) - begin < 4096:      # 一段解開後固定不超過 4096
            flags, pos = data[pos], pos + 1
            for bit in range(8):
                if pos >= end:
                    break
                if not (flags >> bit) & 1:
                    out.append(data[pos])
                    pos += 1
                    continue
                if pos + 2 > end:
                    pos = end
                    break
                token, = struct.unpack_from("<H", data, pos)
                pos += 2
                bits = max(4, (len(out) - begin - 1).bit_length())
                length, offset = (token & (0xFFFF >> bits)) + 3, (token >> (16 - bits)) + 1
                src = len(out) - offset
                if src < begin:
                    return bytes(out)
                for i in range(length):
                    out.append(out[src + i])
        pos = end
    return bytes(out)


def _native_payload(d: bytes) -> bytes:
    """「套件」物件裡夾帶的檔案內容：總長、旗標、三段以零結尾的文字（中間有長度），最後是長度＋內容。"""
    try:
        pos = 6
        for _ in range(2):
            pos = d.index(b"\0", pos) + 1
        pos += 4
        n, = struct.unpack_from("<I", d, pos)
        pos += 4 + n
        size, = struct.unpack_from("<I", d, pos)
        return d[pos + 4:pos + 4 + size]
    except (ValueError, struct.error):
        return b""


def _ole(data: bytes, budget: Budget) -> Iterator[Part]:
    names = []
    for name, body in ole_streams(data, budget):
        if not budget.take(len(body)):
            break
        names.append(name)
        budget.locked = budget.locked or _ole_locked(name, body)
        if name.endswith("Ole10Native"):
            inner = _native_payload(body)
            if inner:
                _note_container(inner, budget)
                yield Part("ole", "attachment", inner)
        at = body.find(b"\x00Attribut")          # 模組原始碼一律從 Attribute VB_Name 開始
        if at >= 3 and body[at - 3] == 1:
            src = vba_decompress(body[at - 3:])
            if src and budget.take(len(src)):
                yield Part("ole", "vba", src)
    if names:
        yield Part("ole", "names", ("\n" + "\n".join(names) + "\n").encode("utf-8", "replace"))


_META = re.compile(r'rule\s+(\w+)\s*\{\s*meta:\s*desc\s*=\s*"([^"]+)"\s*group\s*=\s*"([^"]+)"')


def define_globals(compiler) -> None:
    """內建與自訂規則共用的兩個全域變數（要在加入規則之前宣告）。"""
    compiler.define_global("jt_kind", "")
    compiler.define_global("jt_part", "")


def scan(data: bytes, rules, inner_rules, *, timeout: float, path: str = "",
         budget: Optional[Budget] = None) -> list[dict]:
    """拆開之後逐塊比對；同一條規則只回報一次。`path`：原始檔案的位置，有給就由 YARA-X 直接讀檔。
    有沒有全部看到，掃完看 `budget`。

    `rules`＝內建＋自訂，只比對原始檔案；`inner_rules`＝只有內建，比對拆出來的每一塊 ——
    自訂規則是照「整個檔案」寫的（大小、檔頭），拿去比碎片會誤中。"""
    import yara_x
    deadline = time.monotonic() + timeout
    whole, inner = yara_x.Scanner(rules), yara_x.Scanner(inner_rules)
    seen: set = set()
    hits: list[dict] = []
    first = True
    budget = budget or Budget(timeout)
    for p in expand(data, budget=budget):
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        sc, from_file = (whole, path) if first else (inner, "")
        first = False
        sc.set_timeout(max(1, int(left)))
        sc.set_global("jt_kind", p.kind)
        sc.set_global("jt_part", p.part)
        for m in (sc.scan_file(from_file) if from_file else sc.scan(bytes(p.data))).matching_rules:
            if (m.namespace, m.identifier) in seen:
                continue
            seen.add((m.namespace, m.identifier))
            hits.append({"rule": m.identifier, "source": m.namespace,
                         "desc": str(dict(m.metadata).get("desc") or "")[:200]})
    return hits[:40]


def builtin_rules() -> list[dict]:
    """內建規則的代號、說明、分類（設定頁列出來）。"""
    return [{"rule": m.group(1), "desc": m.group(2), "group": m.group(3)} for m in _META.finditer(BUILTIN_RULES)]
