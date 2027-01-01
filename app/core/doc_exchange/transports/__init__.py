"""傳送方式的登記表。目前只有「手動」：檔案交給使用者，由人送出、再回來登記。"""
from __future__ import annotations

from dataclasses import dataclass

DEFAULT = "manual"


class NotSupported(RuntimeError):
    pass


@dataclass(frozen=True)
class Handover:
    """交出去的結果。`automatic` 為假：檔案只是交給使用者，有沒有送出要由人回來登記。"""
    automatic: bool


class Transport:
    id = ""
    label = ""
    #: 一包合計的上限（位元組）與附件個數
    max_bytes = 0
    max_attachments = 0

    def send(self, package, *, doc_no: str) -> Handover:
        """真的送出去。只能由使用者明確按下的送件動作呼叫，**不可以放在產生或下載交換包的路徑上**。"""
        raise NotSupported("send")


_REGISTRY: dict[str, Transport] = {}


def register(t: Transport) -> None:
    if not t.id:
        raise ValueError("bad transport")
    _REGISTRY[t.id] = t


def get(transport_id: str = DEFAULT) -> Transport:
    from . import manual  # noqa: F401 —— 載入時登記
    if transport_id not in _REGISTRY:
        raise NotSupported(str(transport_id)[:20])
    return _REGISTRY[transport_id]
