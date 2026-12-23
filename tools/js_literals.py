"""逐一取出 JS 裡的字串與樣板字串（認得註解、正規式、`${…}` 巢狀、Jinja 標記）。

正規式配引號會把兩個不相干的引號配成一對，把中間的程式碼整段吞掉；這支逐字元走，
給「有沒有漏包 `tr()`」這類靜態檢查用。
"""
from __future__ import annotations

import re
from typing import NamedTuple

__all__ = ["JsLiteral", "literals"]

_JINJA = re.compile(r"\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}", re.S)
_WORD = re.compile(r"[A-Za-z_$][\w$]*")


class JsLiteral(NamedTuple):
    kind: str        # "str" 或 "tpl"（反引號）
    start: int
    end: int
    text: str        # 樣板字串裡的 `${…}` 換成 \x00


def literals(js: str) -> list[JsLiteral]:
    out: list[JsLiteral] = []
    n = len(js)

    def code(i: int, stop: str) -> int:
        prev, depth = "", 0
        while i < n:
            c = js[i]
            if c in " \t\r\n":
                i += 1
                continue
            if js.startswith("//", i):
                j = js.find("\n", i)
                i = n if j < 0 else j
                continue
            if js.startswith("/*", i):
                j = js.find("*/", i + 2)
                i = n if j < 0 else j + 2
                continue
            if js[i:i + 2] in ("{{", "{%", "{#"):
                m = _JINJA.match(js, i)
                if m and (js[i + 1] != "{" or re.match(r"\{\{-?\s*[\w'\"(]", js[i:i + 40])):
                    i, prev = m.end(), "x"
                    continue
            if c in "'\"":
                j = i + 1
                while j < n and js[j] != c and js[j] != "\n":
                    j += 2 if js[j] == "\\" else 1
                out.append(JsLiteral("str", i, j + 1, js[i + 1:j]))
                i, prev = j + 1, '"'
                continue
            if c == "`":
                j, buf = i + 1, []
                while j < n and js[j] != "`":
                    if js[j] == "\\":
                        buf.append(js[j:j + 2])
                        j += 2
                    elif js.startswith("${", j):
                        buf.append("\x00")
                        j = code(j + 2, "}") + 1
                    else:
                        buf.append(js[j])
                        j += 1
                out.append(JsLiteral("tpl", i, j + 1, "".join(buf)))
                i, prev = j + 1, '"'
                continue
            if c == "/" and (prev == "" or prev in "(,=:[!&|?{};+-*%<>~^"
                             or prev in ("return", "typeof", "case")):
                j, in_cls = i + 1, False                     # 正規式字面
                while j < n and js[j] != "\n":
                    if js[j] == "\\":
                        j += 2
                        continue
                    if js[j] == "[":
                        in_cls = True
                    elif js[j] == "]":
                        in_cls = False
                    elif js[j] == "/" and not in_cls:
                        break
                    j += 1
                i = j + 1
                while i < n and js[i].isalpha():
                    i += 1
                prev = "x"
                continue
            if c == "{":
                depth += 1
            elif c == "}":
                if depth == 0 and stop == "}":
                    return i
                depth -= 1
            m = _WORD.match(js, i)
            if m:
                prev, i = m.group(0), m.end()
                continue
            prev = c
            i += 1
        return i

    code(0, "")
    out.sort(key=lambda x: x.start)
    return out
