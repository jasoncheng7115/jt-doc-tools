"""作業完成通知信的 HTML 版型。

## 為什麼要有 HTML 版

原本的通知信是**純文字**，看起來像系統告警而不是「你的檔案好了」。使用者拿它跟
jt-glogarch 的通知信比較 —— 那邊已經是 multipart（純文字 + 簡單 HTML）。

## 寫 HTML 郵件的實際限制（不是裝飾性的講究）

信件不是網頁，下面每一條都會實際壞掉：

* **`<style>` 區塊會被丟掉**（Gmail 的網頁版直接移除 head）→ 一律**行內樣式**。
* **flex / grid 不能用**（Outlook 走 Word 排版引擎）→ 版面用 `<table>`。
* **外部圖片預設被擋** → 不放 logo 圖檔，改用純色標題列 + 文字。
* **深色模式會反轉顏色** → 每個區塊都明確指定背景色與文字色，不要靠預設值。
* **使用者提供的內容一定要跳脫** —— 檔名是使用者自己取的，直接塞進 HTML 就是
  一封可被注入的信。
* **卡片要跟著讀信窗格縮**（使用者回報：窗格拉窄，白色卡片停在 560px、右邊被切掉）。
  用 email 業界的「fluid hybrid」寫法，三層各管一種讀信軟體：
  外層 `<div style="max-width:560px">`（有些讀信軟體不認表格上的 max-width）、
  卡片表格 `width="100%"` ＋ `style="width:100%;max-width:560px"`（兩邊都寫：
  有的消毒程式只留屬性、有的只留 style）。
  **刻意不給 Outlook 桌面版固定 560 寬的外框**（`<!--[if mso]>`，業界常見寫法）：
  Outlook 不認 max-width，給了固定寬度它就照寫 —— 讀信窗格比 584px 窄時出現橫向捲動，
  正是使用者回報的那個問題。不給的話 Outlook 是整個窗格寬（卡片比較寬，但永遠不會被切）。
  **不可以出現比 320 寬的固定寬度**；寬度 100% 的表格不可以再帶左右
  padding（內容盒模型的讀信軟體會多出 24px 而超出窗格）—— padding 放在格子上。
  長檔名 / 長原因用 `word-break:break-word` ＋ `overflow-wrap:anywhere` 折行，
  欄位表 `table-layout:fixed`：不支援折行的讀信軟體也只會在格子裡溢出，
  不會把整張卡片撐寬。

所以這裡不用任何模板引擎、不引外部 CSS，就是一份把上述限制寫死的字串組裝。

## 一律附純文字版

`multipart/alternative`：讀信軟體挑得到哪個就顯示哪個。純文字版不是敷衍 ——
命令列讀信、無障礙輔助、以及把信件轉成通知摘要的服務都靠它。
"""
from __future__ import annotations

from html import escape

#: 品牌色（與側欄同一個紫）
_BRAND = "#6d5ae0"
#: 內文的深色（欄位值用）。
_INK = "#334155"
#: 標題的深色。刻意比純黑淡一階 —— 近黑（#0f172a）在信件裡配上方的紫色標題列
#: 顯得過重（使用者回報「標題字顏色太深」）。
_TITLE = "#334155"
_MUTED = "#64748b"
_LINE = "#e5e7eb"
_OK_BG, _OK_FG = "#ecfdf5", "#047857"
_ERR_BG, _ERR_FG = "#fef2f2", "#b91c1c"
#: 卡片的最大寬度（max-width；不認 max-width 的 Outlook 桌面版是整個窗格寬）。
_CARD_MAX = 560
#: 長字串折行：`break-word` 給多數讀信軟體，`overflow-wrap:anywhere` 讓表格的
#: 最小寬度也跟著縮（只寫 `overflow-wrap:break-word` 的話，表格會先被長檔名撐寬）。
_WRAP = "word-break:break-word;overflow-wrap:anywhere;word-wrap:break-word"


def _row(label: str, value: str) -> str:
    """一列「標籤 / 值」。用 table row —— 這是唯一在所有讀信軟體都可靠的排版。"""
    return (
        '<tr>'
        f'<td style="padding:7px 0;color:{_MUTED};font-size:13px;'
        'white-space:nowrap;vertical-align:top;width:72px">'
        f'{escape(label)}</td>'
        f'<td style="padding:7px 0;color:{_INK};font-size:14px;{_WRAP}">'
        f'{escape(value)}</td>'
        '</tr>'
    )


def _link(url: str, text: str) -> str:
    """信裡的連結。沒有網址時退回純文字的引號寫法。

    沒設定站台網址就**不要**放連結 —— 指向 localhost 的連結點了只會更困惑。
    """
    if not url:
        return f'「{escape(text)}」'
    return (f'<a href="{escape(url, quote=True)}" '
            f'style="color:{_BRAND};font-weight:600;text-decoration:underline">'
            f'{escape(text)}</a>')


def _note_box(kind: str, fallback: str, workspace_url: str,
              jobs_url: str) -> str:
    """結果放在哪裡的那一行。

    句子在**這裡**組，不由呼叫端傳現成的 HTML 進來 —— 那樣遲早會有人把沒跳脫的
    字串傳進來。呼叫端只給「哪一種情況」與網址。
    """
    if kind == "workspace":
        body = "結果已自動存入" + _link(workspace_url, "我的工作區") + "。"
    elif kind == "jobs":
        body = "可到" + _link(jobs_url, "我的作業") + "頁下載結果。"
    elif fallback:
        body = escape(fallback)
    else:
        return ""
    return (
        f'<div style="margin-top:14px;padding:11px 13px;background:#f8fafc;'
        f'border:1px solid {_LINE};border-radius:8px;color:{_MUTED};'
        f'font-size:13px;line-height:1.6;{_WRAP}">{body}</div>'
    )


def _header(site_name: str, logo_cid: str) -> str:
    """標題列：站台 logo + 站名。

    圖片走 `cid:` 內嵌附件 —— 外部網址會被讀信軟體擋掉（見
    `notify_email_assets` 的說明）。**一定要寫死 width / height**：沒有尺寸時，
    圖還沒載入前版面會跳動，Outlook 甚至會用原始像素大小把版面撐爆。
    """
    logo = ""
    if logo_cid:
        logo = (
            f'<img src="cid:{escape(logo_cid, quote=True)}" width="28" '
            'height="28" alt="" style="display:block;border:0;'
            'border-radius:6px">'
        )
    return (
        # **圓角要畫在這一格自己身上**，不能只靠外層表格的 `overflow:hidden`
        # 去裁切 —— 多數讀信軟體不支援 overflow 裁切子元素，結果就是卡片是圓角、
        # 裡面的色塊卻是直角（使用者實際收到的信就是這樣）。
        f'<tr><td style="background:{_BRAND};padding:14px 24px;'
        'border-radius:12px 12px 0 0">'
        '<table role="presentation" cellpadding="0" cellspacing="0"><tr>'
        + (f'<td style="padding-right:10px">{logo}</td>' if logo else '')
        + '<td style="color:#ffffff;font-size:14px;font-weight:600;'
          f'vertical-align:middle;{_WRAP}">{escape(site_name)}</td>'
        '</tr></table></td></tr>'
    )


def _headline(headline: str, icon_cid: str) -> str:
    """標題列（工具圖示 + 文字）。圖示用的是網站上同一顆（同色塊、同圖形）。"""
    icon = ""
    if icon_cid:
        icon = (
            f'<td style="padding-right:11px;width:40px">'
            f'<img src="cid:{escape(icon_cid, quote=True)}" width="40" '
            'height="40" alt="" style="display:block;border:0;'
            'border-radius:10px"></td>'
        )
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0"><tr>'
        + icon +
        f'<td style="font-size:19px;font-weight:700;color:{_TITLE};'
        f'line-height:1.4;vertical-align:middle;{_WRAP}">{escape(headline)}</td>'
        '</tr></table>'
    )


def render(*, site_name: str, ok: bool, tool: str, filename: str,
           elapsed: str, error: str = "", note: str = "",
           action_url: str = "", logo_cid: str = "", icon_cid: str = "",
           note_kind: str = "", workspace_url: str = "") -> str:
    """組出通知信的 HTML。所有參數都當成不可信的字串處理。"""
    status_bg, status_fg = (_OK_BG, _OK_FG) if ok else (_ERR_BG, _ERR_FG)
    status_text = "已完成" if ok else "失敗"
    headline = f"{tool} {status_text}"

    rows = [_row("工具", tool)]
    if filename:
        rows.append(_row("檔案", filename))
    rows.append(_row("耗時", elapsed))
    if error:
        rows.append(_row("原因", error[:300]))

    action = ""
    if action_url and ok:
        # 按鈕用 table + 背景色做 —— `<button>` 在信裡不會被渲染成按鈕。
        action = (
            '<table role="presentation" cellpadding="0" cellspacing="0" '
            'style="margin:18px 0 4px">'
            '<tr><td style="border-radius:8px;background:' + _BRAND + '">'
            f'<a href="{escape(action_url, quote=True)}" '
            'style="display:inline-block;padding:11px 22px;color:#ffffff;'
            'font-size:14px;font-weight:600;text-decoration:none;'
            'border-radius:8px">開啟「我的作業」</a>'
            '</td></tr></table>'
        )

    note_html = _note_box(note_kind, note, workspace_url, action_url)

    # 用 list + join，不要靠字串隱式相接 —— 中間夾了函式呼叫時，
    # 隱式相接會變成語法錯誤（改這裡時踩過一次）。
    parts = [
        # viewport：手機上的讀信軟體沒有它會用 980px 的虛擬寬度排版再縮放。
        # Gmail 會丟掉整個 <head>，那不影響 —— 版面本身就是流動的。
        '<!DOCTYPE html><html><head>'
        '<meta http-equiv="Content-Type" content="text/html; charset=utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="x-apple-disable-message-reformatting">'
        '</head><body style="margin:0;padding:0;width:100%;'
        'background:#f1f5f9;-webkit-text-size-adjust:100%;'
        '-ms-text-size-adjust:100%">',
        # 外層灰底：padding 放在格子上，不放在 width=100% 的表格上
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'border="0" style="width:100%;background:#f1f5f9">',
        '<tr><td align="center" style="padding:24px 12px">',
        # 不認表格 max-width 的讀信軟體靠這一層 div 收窄
        f'<div style="max-width:{_CARD_MAX}px;margin:0 auto">',
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'border="0" style="width:100%;max-width:{_CARD_MAX}px;margin:0 auto;'
        'background:#ffffff;border-radius:12px;'
        f'overflow:hidden;border:1px solid {_LINE};'
        'font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\','
        '\'Noto Sans TC\',sans-serif">',

        _header(site_name, logo_cid),

        f'<tr><td style="padding:22px 24px;{_WRAP}">',
        _headline(headline, icon_cid),
        f'<div style="display:inline-block;margin-top:10px;padding:4px 11px;'
        f'border-radius:999px;background:{status_bg};color:{status_fg};'
        f'font-size:12.5px;font-weight:600">{escape(status_text)}</div>',
        # table-layout:fixed：欄寬照第一列（標籤 72px、其餘給值），長檔名在不支援
        # 折行的讀信軟體裡也只會在格子裡溢出，不會把卡片撐寬
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'border="0" style="width:100%;table-layout:fixed;margin-top:14px;'
        f'border-top:1px solid {_LINE}">',
        "".join(rows),
        '</table>',
        action,
        note_html,
        '</td></tr>',

        f'<tr><td style="padding:14px 24px;border-top:1px solid {_LINE};'
        'border-radius:0 0 12px 12px;'
        f'color:{_MUTED};font-size:11.5px;line-height:1.6;{_WRAP}">'
        '這封信只包含工具名稱、檔名與狀態，<b>不含檔案內容</b>。<br>'
        '不想再收到可到「我的作業 → 通知設定」關閉。'
        '</td></tr>',

        '</table>',
        '</div>',
        '</td></tr></table></body></html>',
    ]
    return "".join(parts)


#: `render_notice` 狀態標籤的配色
_BADGE = {"ok": (_OK_BG, _OK_FG), "error": (_ERR_BG, _ERR_FG), "pending": ("#fffbeb", "#b45309"),
          "info": ("#eef2ff", "#4338ca")}


def render_notice(*, site_name: str, headline: str, badge: str = "", badge_kind: str = "info",
                  rows: list[tuple[str, str]] | None = None, action_url: str = "",
                  action_text: str = "", note: str = "", footer: str = "",
                  logo_cid: str = "", icon_cid: str = "", intro: str = "") -> str:
    """一般通知（用印申請、AI 用印…）的 HTML 版：跟作業完成通知同一張卡片。

    所有參數都當成不可信的字串（案件主旨是申請人寫的）。按鈕只在有網址時出現；
    沒有網址時 `note` 講怎麼從站內找到（沒設站台網址就不放連結，見 `_link`）。"""
    bg, fg = _BADGE.get(badge_kind, _BADGE["info"])
    rows_html = "".join(_row(k, v) for k, v in (rows or []) if v)
    action = ""
    if action_url and action_text:
        action = (
            '<table role="presentation" cellpadding="0" cellspacing="0" '
            'style="margin:18px 0 4px">'
            '<tr><td style="border-radius:8px;background:' + _BRAND + '">'
            f'<a href="{escape(action_url, quote=True)}" '
            'style="display:inline-block;padding:11px 22px;color:#ffffff;'
            'font-size:14px;font-weight:600;text-decoration:none;'
            f'border-radius:8px">{escape(action_text)}</a>'
            '</td></tr></table>'
        )
    note_html = ""
    if note:
        note_html = (
            f'<div style="margin-top:14px;padding:11px 13px;background:#f8fafc;'
            f'border:1px solid {_LINE};border-radius:8px;color:{_MUTED};'
            f'font-size:13px;line-height:1.6;{_WRAP}">{escape(note)}</div>'
        )
    intro_html = ""
    if intro:
        # 說明句（每行一段），放在標題下面、欄位上面
        intro_html = "".join(
            f'<p style="margin:12px 0 0;color:#1f2937;font-size:14.5px;line-height:1.7;{_WRAP}">{escape(line)}</p>'
            for line in intro.splitlines() if line.strip())
    badge_html = ""
    if badge:
        badge_html = (f'<div style="display:inline-block;margin-top:10px;padding:4px 11px;'
                      f'border-radius:999px;background:{bg};color:{fg};'
                      f'font-size:12.5px;font-weight:600">{escape(badge)}</div>')
    parts = [
        '<!DOCTYPE html><html><head>'
        '<meta http-equiv="Content-Type" content="text/html; charset=utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="x-apple-disable-message-reformatting">'
        '</head><body style="margin:0;padding:0;width:100%;'
        'background:#f1f5f9;-webkit-text-size-adjust:100%;'
        '-ms-text-size-adjust:100%">',
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'border="0" style="width:100%;background:#f1f5f9">',
        '<tr><td align="center" style="padding:24px 12px">',
        f'<div style="max-width:{_CARD_MAX}px;margin:0 auto">',
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'border="0" style="width:100%;max-width:{_CARD_MAX}px;margin:0 auto;'
        'background:#ffffff;border-radius:12px;'
        f'overflow:hidden;border:1px solid {_LINE};'
        'font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\','
        '\'Noto Sans TC\',sans-serif">',
        _header(site_name, logo_cid),
        f'<tr><td style="padding:22px 24px;{_WRAP}">',
        _headline(headline, icon_cid),
        badge_html,
        intro_html,
        ('<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
         'border="0" style="width:100%;table-layout:fixed;margin-top:14px;'
         f'border-top:1px solid {_LINE}">' + rows_html + '</table>') if rows_html else "",
        action,
        note_html,
        '</td></tr>',
        f'<tr><td style="padding:14px 24px;border-top:1px solid {_LINE};'
        'border-radius:0 0 12px 12px;'
        f'color:{_MUTED};font-size:11.5px;line-height:1.6;{_WRAP}">'
        + escape(footer or "") +
        '<br>不想再收到可到「我的作業 → 通知設定」關閉。'
        '</td></tr>',
        '</table>',
        '</div>',
        '</td></tr></table></body></html>',
    ]
    return "".join(parts)
