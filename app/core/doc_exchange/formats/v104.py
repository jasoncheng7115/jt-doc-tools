"""現行格式：文書本文檔（DI）＋交換表單（SW）＋附件，照 104 版 DTD。

產生器在 `official_doc_di`（公文撰擬的「ZIP 交換包」也用它，兩邊的產出一樣）。
"""
from __future__ import annotations

from ... import official_doc_di as di
from .. import AddressBook, Document
from . import FormatError, Package

ID = "v104"
LABEL = "DI＋交換表單（104 版）"


def _ctx(doc: Document, book: AddressBook) -> dict:
    return {"org_codes": doc.org_codes, "lookup": book.lookup, "can_exchange": book.can_exchange,
            "book_available": book.available}


def recipients(doc: Document, book: AddressBook) -> list[dict]:
    try:
        return di.plan_exchange(doc.text, doc.mode, **_ctx(doc, book))
    except di.ExchangeError as e:
        raise FormatError(e.code, e.args_, str(e)) from None


def build(doc: Document, book: AddressBook) -> Package:
    try:
        r = di.build_exchange(doc.text, doc.mode, attachments=list(doc.attachments),
                              presentation=doc.presentation, **_ctx(doc, book))
    except di.ExchangeError as e:
        raise FormatError(e.code, e.args_, str(e)) from None
    except di.DiNotApplicable as e:
        raise FormatError("not_applicable", [], str(e)) from None
    return Package(r["zip"], r["size"], tuple(r["names"]), tuple(r["recipients"]), r["valid"], tuple(r["errors"]), tuple(r["notes"]))
