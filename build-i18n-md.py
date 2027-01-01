#!/usr/bin/env python3
"""從中文 README 產出其他語言版（`README.md` → `README_en.md` / `README_ja.md`）。

跟介紹站同一個原則：**中文版是唯一的來源，英文版用生成的**。同一份文件放兩個
地方一定會漂 —— 這個專案已經吃過好幾次虧。

Markdown 用**逐行**對照（一行一條）：README 的每一行本來就自成一個句子或項目，
比在行內拆標記可靠得多。程式碼區塊（``` 圍起來的）整段跳過。

用法：
    python3 github/build-i18n-md.py --extract    # 抽出待翻的行
    python3 github/build-i18n-md.py              # 產生所有語言
    python3 github/build-i18n-md.py --lang ja    # 只做日文
    python3 github/build-i18n-md.py --check      # 只檢查有沒有漏翻
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

GH = Path(__file__).resolve().parent
I18N = GH / "docs" / "i18n"
CJK = re.compile(r"[㐀-鿿]")
FENCE = re.compile(r"^\s*```")
# 版本號每一版都會變。把它換成佔位符再查表，否則「標題」那一行每次 bump
# 就變成新的鍵 —— 譯文查不到、英文版標題無聲地退回中文（v1.14.95 踩到）。
VER = re.compile(r"v\d+\.\d+\.\d+")
VER_PH = "vX.Y.Z"


def _key(line: str) -> str:
    return VER.sub(VER_PH, line)


def _apply(rep: str, line: str) -> str:
    """把譯文裡的佔位符換回這一行實際的版本號。"""
    m = VER.search(line)
    return rep.replace(VER_PH, m.group(0)) if m else rep


def _lines(md: str) -> list[str]:
    """回傳要翻的行（去重、保持順序）。程式碼區塊整段跳過。"""
    out, in_code = [], False
    for ln in md.splitlines():
        if FENCE.match(ln):
            in_code = not in_code
            continue
        if in_code or not CJK.search(ln):
            continue
        t = _key(ln.strip())
        if t and t not in out:
            out.append(t)
    return out


#: 只放在繁體中文版的段落（例如贊助，只收新台幣）：其他語言整段拿掉，也不列入待翻。
#: 寫在一行之中的（例如徽章列）只拿掉那一段，換行要留著。
_ZH_ONLY = re.compile(r"[ \t]*<!-- zh-only -->(?:[^\n]*?<!-- /zh-only -->(?=\n)|.*?<!-- /zh-only -->\n*)", re.S)


def extract(src: Path, cat_path: Path) -> int:
    md = _ZH_ONLY.sub("", src.read_text(encoding="utf-8"))
    cat = json.loads(cat_path.read_text(encoding="utf-8")) if cat_path.exists() else {}
    keys = _lines(md)
    for k in keys:
        cat.setdefault(k, "")
    cat = {k: v for k, v in cat.items() if k in keys}
    cat_path.parent.mkdir(parents=True, exist_ok=True)
    cat_path.write_text(json.dumps(cat, ensure_ascii=False, indent=1) + "\n",
                        encoding="utf-8")
    todo = sum(1 for v in cat.values() if not v)
    print(f"{src.name}: {len(keys)} 行，未翻 {todo}")
    return todo


def build(src: Path, cat_path: Path, dst: Path) -> int:
    md = _ZH_ONLY.sub("", src.read_text(encoding="utf-8"))
    cat = json.loads(cat_path.read_text(encoding="utf-8"))
    out, in_code, missing = [], False, 0
    for ln in md.splitlines():
        if FENCE.match(ln):
            in_code = not in_code
            out.append(ln)
            continue
        if in_code or not CJK.search(ln):
            out.append(ln)
            continue
        raw = ln.strip()
        rep = cat.get(_key(raw)) or ""
        if not rep:
            missing += 1
            out.append(ln)                      # 沒翻的原樣留著中文
        else:
            out.append(ln.replace(raw, _apply(rep, raw), 1))  # 保留縮排與清單符號
    dst.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"{dst.name}: 產生完成（{missing} 行還沒翻）")
    return missing


def _locales() -> "list[str]":
    """要產出哪些語言 —— **唯一來源是 `ui_locale.DOC_LOCALES`**，
    不在這裡另外寫一份（同一份清單放兩個地方一定會漂）。"""
    import sys as _sys
    _sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from app.core.ui_locale import DEFAULT_LOCALE, DOC_LOCALES
    return [c for c in DOC_LOCALES if c != DEFAULT_LOCALE]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--extract", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--lang", default=None, help="只做這個語言（預設全部）")
    a = ap.parse_args()
    rc = 0
    for lang in ([a.lang] if a.lang else _locales()):
        src = GH / "README.md"
        cat = I18N / f"readme.{lang}.json"
        dst = GH / f"README_{lang}.md"
        if a.extract or a.check:
            rc |= 1 if extract(src, cat) and a.check else 0
        else:
            rc |= 1 if build(src, cat, dst) else 0
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
