"""公文檔案格式的登記表。每一種格式是一個模組，要有：

* `ID`、`LABEL`
* `recipients(doc, book)`：每一個受文機關會不會放進去、不會的原因
* `build(doc, book, base)`：做出整包，回 `Package`；做不出來丟 `FormatError`
"""
from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
from types import ModuleType

DEFAULT = "v104"
_MODULES = {"v104": ".v104"}


class FormatError(ValueError):
    """這份公文做不成交換用的檔案。`code` 與 `params` 給畫面組訊息。"""

    def __init__(self, code: str, params: list[str] | None = None, message: str = ""):
        self.code, self.params = code, list(params or [])
        super().__init__(message or code)


@dataclass(frozen=True)
class Package:
    """`data` 是整包 zip；`size` 是裡面檔案合計（上限通常看這個）。"""
    data: bytes
    size: int
    names: tuple[str, ...]
    recipients: tuple[dict, ...]
    valid: bool
    errors: tuple[str, ...] = ()
    notes: tuple[dict, ...] = ()


def get(format_id: str = DEFAULT) -> ModuleType:
    if format_id not in _MODULES:
        raise FormatError("unknown_format", [str(format_id)[:20]])
    return import_module(_MODULES[format_id], __package__)


def available() -> list[dict]:
    return [{"id": k, "label": get(k).LABEL} for k in _MODULES]
