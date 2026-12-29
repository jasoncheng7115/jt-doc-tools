"""營利事業統一編號的檢查碼。**全站只有這一份**，不要在各工具裡另外寫。

財政部 2023 年 4 月起把檢查邏輯由「被 10 整除」改為「被 5 整除」，舊號碼全數仍然通過。
"""
from __future__ import annotations

import re

_WEIGHTS = (1, 2, 1, 2, 1, 2, 4, 1)


def is_valid(no: str) -> bool:
    """8 位數字（全形也算）而且檢查碼正確。第 7 位是 7 時，乘積 28 的數字和可以取 1 或 0。"""
    if not re.fullmatch(r"\d{8}", no or ""):
        return False
    total = 0
    for d, w in zip(no, _WEIGHTS):
        p = int(d) * w
        total += p // 10 + p % 10
    return total % 5 == 0 or (int(no[6]) == 7 and (total + 1) % 5 == 0)
