"""聊天類通知的排版（v1.17.77；使用者 2026-12-18 附 Zulip 截圖：「通知內容排的不好看」）。

原本把純文字原樣貼過去：一長串網址在手機上斷成好幾行、欄位跟說明混在一起。現在支援格式的通道
（Zulip / Teams / Discord 用 Markdown、Slack 用 mrkdwn、Telegram 用 HTML）：
主旨粗體、「標籤：值」變成粗體標籤的條列、「標籤：網址」變成以標籤為文字的連結、說明另起一段。
LINE / Nextcloud Talk 只收純文字，維持原樣。
"""
from __future__ import annotations

from app.core import notify_channels as nc

URL = "https://doc.example.com/seal-request?req=" + "c" * 32
AI = "\n".join(["AI 用印待你確認", "章：發票章", "Token：mcp", "送出時間：2026/12/14 10:09",
                "24 小時內沒有確認會自動作廢。", f"前往確認：{URL}"])


def test_markdown_layout_for_zulip_teams_discord():
    out = nc.format_chat("AI 用印待你確認", AI, "md")
    assert out.startswith("**AI 用印待你確認**\n\n")
    assert "- **章**：發票章\n- **Token**：mcp\n- **送出時間**：2026/12/14 10:09" in out
    assert "\n\n24 小時內沒有確認會自動作廢。\n\n" in out
    assert out.endswith(f"[前往確認]({URL})")
    assert out.count(URL) == 1, "網址只出現在連結裡，不另外整串貼出來"
    assert "AI 用印待你確認" not in out.split("\n", 1)[1], "內文第一行是主旨時不重複"


def test_sentences_with_a_colon_stay_sentences_and_tail_urls_become_links():
    t = "你在文件工具箱分享的一個檔案將在 3 天內到期，到期後別人就看不到了。\n要延長請到工作區修改分享。\n前往工作區：https://doc.example.com/workspace"
    out = nc.format_chat_body("你分享的檔案快到期了", t, "md")
    assert out == ("你在文件工具箱分享的一個檔案將在 3 天內到期，到期後別人就看不到了。\n要延長請到工作區修改分享。\n\n"
                   "[前往工作區](https://doc.example.com/workspace)")
    # 長句尾巴帶網址（「…：網址」）：句子留著、網址變成連結
    out = nc.format_chat_body("x", "請到這個很長很長很長很長的頁面查看詳細內容：https://doc.example.com/a", "md")
    assert out == "請到這個很長很長很長很長的頁面查看詳細內容\n\n[開啟連結](https://doc.example.com/a)"


def test_values_are_escaped_for_each_flavour():
    t = "名稱：a*b_c [x](y)\n備註：<b>不是標籤</b> & 其他"
    md = nc.format_chat_body("s", t, "md")
    assert r"a\*b\_c \[x\](y)" in md and r"\<b\>" in md
    tg = nc.format_chat("主旨 <i>", t, "telegram")
    assert tg.startswith("<b>主旨 &lt;i&gt;</b>") and "&lt;b&gt;不是標籤&lt;/b&gt; &amp; 其他" in tg
    sl = nc.format_chat_body("s", t, "slack")
    assert "&lt;b&gt;不是標籤&lt;/b&gt; &amp; 其他" in sl
    assert nc.format_chat_body("s", f"前往確認：{URL}", "slack") == f"<{URL}|前往確認>"
    assert nc.format_chat_body("s", f"前往確認：{URL}", "telegram") == f'<a href="{URL}">前往確認</a>'


def test_channels_send_the_formatted_text(monkeypatch):
    sent = {}
    monkeypatch.setattr(nc, "_post", lambda url, **kw: sent.update(url=url, **kw))
    nc.send_telegram({"telegram_token": "t", "telegram_chat_id": "1"}, "AI 用印待你確認", AI)
    assert sent["json"]["parse_mode"] == "HTML" and f'<a href="{URL}">前往確認</a>' in sent["json"]["text"]
    nc.send_slack({"slack_webhook": "https://hooks.example.com/x"}, "AI 用印待你確認", AI)
    assert f"<{URL}|前往確認>" in sent["json"]["text"]
    nc.send_discord({"discord_webhook": "https://discord.example.com/x"}, "AI 用印待你確認", AI)
    assert f"[前往確認]({URL})" in sent["json"]["embeds"][0]["description"]
    # LINE 只收純文字：維持原樣
    nc.send_line({"line_token": "t", "line_to": "U1"}, "AI 用印待你確認", AI)
    assert sent["json"]["messages"][0]["text"] == AI


def test_zulip_payload_uses_markdown(monkeypatch):
    import httpx
    seen = {}

    class R:
        status_code = 200

        def json(self):
            return {"result": "success", "id": 7}

    class C:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, auth=None, data=None):
            seen.update(data)
            return R()

    monkeypatch.setattr(httpx, "Client", C)
    nc.send_zulip({"zulip_site": "https://chat.example.com", "zulip_bot_email": "b@example.com",
                   "zulip_api_key": "k", "zulip_user_id": "9"}, "AI 用印待你確認", AI)
    assert seen["content"].startswith("**AI 用印待你確認**\n\n- **章**：發票章")
    assert f"[前往確認]({URL})" in seen["content"]


def test_job_notification_reads_well():
    from app.core import job_notify
    lines = "工具：PDF 壓縮\n檔案：報告.pdf\n狀態：已完成\n耗時：12 秒\n結果已自動存入「我的工作區」。\n開啟我的工作區：https://doc.example.com/workspace"
    out = nc.format_chat("[完成] PDF 壓縮：報告.pdf", lines, "md")
    assert "- **工具**：PDF 壓縮" in out and "- **耗時**：12 秒" in out
    assert out.endswith("結果已自動存入「我的工作區」。\n\n[開啟我的工作區](https://doc.example.com/workspace)")
    assert job_notify  # 原文的組法在 test_notify_link_uses_browser_origin.py


def test_plain_notices_get_the_same_email_card(monkeypatch):
    """沒有附 HTML 版的通知（分享快到期等）寄信時自動排成卡片（使用者 2026-12-18：之前的通知信有樣式，這封沒有）。"""
    sent = {}
    monkeypatch.setitem(nc._SENDERS, "email",
                        lambda cfg, subject, text, html=None, images=None: sent.update(subject=subject, text=text,
                                                                                         html=html, images=images))
    t = "你在文件工具箱分享的一個檔案將在 3 天內到期，到期後別人就看不到了。\n要延長請到工作區修改分享。\n前往工作區：https://doc.example.com/workspace"
    res = nc.broadcast({"email_to": "a@example.com"}, ["email"], "你分享的檔案快到期了", t)
    assert res == {"email": ""}
    h = sent["html"]
    assert h and "<!DOCTYPE html>" in h and sent["text"] == t, "純文字版照樣留著"
    assert 'href="https://doc.example.com/workspace"' in h and ">前往工作區</a>" in h
    assert "到期後別人就看不到了" in h and h.index("到期後別人就看不到了") < h.index("前往工作區</a>")
    # 「標籤：值」變成欄位；字串一律跳脫
    nc.broadcast({"email_to": "a@example.com"}, ["email"], "主旨 <b>", "使用者：<script>x</script>\n位置：/tools/a")
    assert "&lt;script&gt;" in sent["html"] and "<script>x" not in sent["html"]
    assert "主旨 &lt;b&gt;" in sent["html"]
    # 有附 HTML 的照舊用呼叫端的
    nc.broadcast({"email_to": "a@example.com"}, ["email"], "s", "t", "<p>own</p>", None)
    assert sent["html"] == "<p>own</p>"
