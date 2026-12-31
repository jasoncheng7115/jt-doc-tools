"""電子公文交換的共用部分：格式、傳送方式、發文前檢查。

* `formats`：一份公文變成哪些檔案。格式規範會修訂，所以每一版各自一個模組，用代號挑。
* `transports`：檔案怎麼交出去、收進來。目前只有「手動」：人自己到交換系統的網頁上傳、下載。
* `precheck`：發文前的檢查，送核前與產生交換包前用同一支。

發文匣（`doc_outbox`）只透過這裡的登記表拿格式與傳送方式，換一種不用改發文匣。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional


@dataclass(frozen=True)
class Document:
    """要發出去的一份公文。`text` 是公文撰擬的純文字寫法，文號與日期已經填好。"""
    text: str
    title: str
    mode: str = "letter"
    attachments: tuple[tuple[str, bytes], ...] = ()
    org_codes: dict = field(default_factory=dict)
    presentation: Optional[bytes] = None


@dataclass(frozen=True)
class AddressBook:
    """機關名稱對代碼的查法。預設用站上下載的地址簿；沒有就是全部查不到。"""
    available: bool = False
    lookup: Optional[Callable[[str], str]] = None
    can_exchange: Optional[Callable[[str], bool]] = None
    updated_at: Optional[float] = None


def address_book() -> AddressBook:
    from .. import official_doc_sources as ods
    try:
        info = ods.address_book_info()
        return AddressBook(bool(ods.has_address_book()), ods.exact_org_code, ods.can_exchange, info.get("updated_at"))
    except Exception:  # noqa: BLE001 —— 地址簿讀不到就是沒有代碼，檢查會講出來
        import logging
        logging.getLogger(__name__).warning("讀機關地址簿失敗", exc_info=True)
        return AddressBook()
