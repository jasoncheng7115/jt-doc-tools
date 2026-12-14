"""含密碼欄位的 `<form>` 一律宣告 `method="post"`（v1.17.72，原始碼掃描「Password Management: Insecure Submission」）。

這些表單平常由頁面程式攔下送出（fetch），但沒寫 `method` 時瀏覽器的預設是 GET：
頁面程式還沒接上（載入慢、程式出錯）就按 Enter，密碼會被放進網址，留在瀏覽器紀錄、反向代理與伺服器的存取紀錄裡。
寫了 `method="post"` 之後，就算程式沒接上，最壞也只是送一個會被拒絕的 POST，密碼不會出現在網址上。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_FORM = re.compile(r"<form\b([^>]*)>(.*?)</form>", re.S | re.I)


def _offenders() -> list[str]:
    bad = []
    for p in sorted((ROOT / "app").rglob("*.html")):
        s = p.read_text(encoding="utf-8")
        for m in _FORM.finditer(s):
            if re.search(r'type\s*=\s*["\']password["\']', m.group(2), re.I) \
                    and not re.search(r'method\s*=\s*["\']post["\']', m.group(1), re.I):
                bad.append(f"{p.relative_to(ROOT)}:{s[:m.start()].count(chr(10)) + 1}")
    return bad


def test_password_forms_declare_post():
    bad = _offenders()
    assert not bad, "這些含密碼欄位的表單沒有 method=\"post\"（瀏覽器預設 GET 會把密碼放進網址）：\n  " + "\n  ".join(bad)


def test_the_scan_finds_password_forms_at_all():
    """反向對照：掃描真的看得到含密碼欄位的表單（登入頁一定有），避免規則寫壞變成永遠沒事。"""
    n = 0
    for p in (ROOT / "app").rglob("*.html"):
        for m in _FORM.finditer(p.read_text(encoding="utf-8")):
            if re.search(r'type\s*=\s*["\']password["\']', m.group(2), re.I):
                n += 1
    assert n >= 5, n


def test_post_forms_carry_the_csrf_token_field():
    """`method="post"` 的表單都要有隱藏的 `csrf_token` 欄位（v1.17.72）：表單本身由頁面程式送出、
    權杖其實走標頭，但弱點掃描（ZAP「Absence of Anti-CSRF Tokens」）看的是表單裡有沒有權杖欄位 ——
    補了 `method="post"` 沒補這個欄位，發版前的 ZAP 會出 Medium。"""
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent / "app"
    bad = []
    for f in root.rglob("*.html"):
        s = f.read_text(encoding="utf-8")
        for m in re.finditer(r'<form\b[^>]*method="post"[^>]*>(.*?)</form>', s, re.S | re.I):
            if 'name="csrf_token"' not in m.group(1):
                bad.append(f"{f.relative_to(root.parent)}:{s[:m.start()].count(chr(10)) + 1}")
    assert not bad, f"這些 POST 表單沒有 csrf_token 欄位：{bad}"
