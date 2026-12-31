"""手動：本站做好交換包，使用者下載後自己到公文電子交換系統上傳、發送，再回來登記。

本站不連線到那裡，所以不知道對方有沒有收到。
"""
from __future__ import annotations

from ... import official_doc_di as di
from . import DEFAULT, Handover, Transport, register


class ManualTransport(Transport):
    id = DEFAULT
    label = "手動"
    max_bytes = di.EXCHANGE_MAX_BYTES
    max_attachments = di.EXCHANGE_MAX_ATTACHMENTS

    def send(self, package, *, doc_no: str) -> Handover:
        return Handover(automatic=False)


register(ManualTransport())
