"""一份文件一把鎖：把「最後一次檢查權限與版本」跟「寫進檔案」綁成一件事。

存檔（WOPI PutFile）的內容要收好幾秒，收之前檢查過的權限，到真正寫檔時可能已經被撤銷；
版本比對之後、寫檔之前，也可能有另一個人先存進來。所以寫檔的一方在這把鎖裡重新檢查、
比對版本、寫完才放開。

撤銷的一方改完資料之後呼叫 `barrier()`：等正在寫的那一次寫完才回去。於是「撤銷已經完成」
之後，不會再有用舊權限寫進來的內容 —— 比撤銷早一步通過檢查的，在撤銷回應之前就寫完了；
晚一步的，在鎖裡重新檢查時就看到已經撤銷。

服務是單一行程，鎖放在記憶體。用完就回收（計數歸零才丟），正在用的不會被清掉。
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Iterator, Optional

_guard = threading.Lock()
_locks: dict[str, list] = {}                 # key -> [RLock, 使用中＋等待中的數量]


@contextmanager
def lock(key: str) -> Iterator[None]:
    """`key` 用 `office_editor.file_key()` 的格式（`u<擁有者>-<檔案編號>`）。同一個執行緒可以重入。"""
    with _guard:
        ent = _locks.setdefault(key, [threading.RLock(), 0])
        ent[1] += 1
    try:
        with ent[0]:
            yield
    finally:
        with _guard:
            ent[1] -= 1
            if ent[1] <= 0 and _locks.get(key) is ent:
                _locks.pop(key, None)


def barrier(key: Optional[str] = None) -> None:
    """等這份文件（不給＝所有文件）正在進行的寫入結束。權限的變更已經存好之後才呼叫。"""
    if key is not None:
        keys = [key]
    else:
        with _guard:
            keys = list(_locks)
    for k in keys:
        with _guard:
            busy = k in _locks
        if busy:
            with lock(k):
                pass
