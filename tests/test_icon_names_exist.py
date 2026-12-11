"""樣板裡 `icon('名稱')` 用到的名稱一定要在 `components/icons.html` 裡有定義。

沒定義的名稱不會報錯，macro 會畫一個空心圓（`{%- else -%}` 那一支）——
畫面上看起來像「圖示不對」，而且沒有任何紅字（2026-12-11 使用者：辦公文件編輯器的「關閉」是一個圓圈，
原因是寫成 `icon('x')`，正確名稱是 `close`；角色管理的「取消全選」也是同一個錯，一直沒人發現）。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _defined() -> set[str]:
    src = (ROOT / "app/web/templates/components/icons.html").read_text(encoding="utf-8")
    return set(re.findall(r"name == '([a-z0-9-]+)'", src))


def test_every_literal_icon_name_is_defined():
    names = _defined()
    assert len(names) > 50, "讀不到圖示清單 —— 檢查本身壞了"
    bad = []
    for p in list((ROOT / "app").rglob("*.html")):
        src = re.sub(r"\{#.*?#\}", "", p.read_text(encoding="utf-8"), flags=re.S)   # 樣板註解裡的說明不算
        for m in re.finditer(r"icon\(\s*'([^']+)'", src):
            if m.group(1) not in names:
                bad.append(f"{p.relative_to(ROOT)}: {m.group(1)}")
    assert not bad, "這些圖示名稱沒有定義（畫出來會是空心圓）：\n" + "\n".join(bad)


def test_the_check_catches_an_unknown_name():
    """反向對照：一個不存在的名稱要被抓到（不然上面那條可能是假綠）。"""
    assert "x" not in _defined() and "close" in _defined()
