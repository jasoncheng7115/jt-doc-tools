"""把標準輸入的內容交給 Windows 的 AMSI 掃描（主機上有註冊的防毒軟體會來檢查），印出一行 JSON。

輸入是一段一段的：四個位元組的長度（大端序）＋內容，最後一段長度是 0。抓到就停。

由 `upload_scan` 用獨立的子行程執行：防毒廠商的程式庫會載入到呼叫的行程裡，卡住或當掉時只影響這一支。
單獨一個檔案、只用標準函式庫，也不匯入本專案的模組。

輸出 `{"hr": 整數, "step": 失敗的步驟, "result": 整數或 null, "complete": 全部收到了}`；
`hr` 不是 0 就是沒有掃到，`complete` 不是 true 表示有內容沒有收到。
"""
import json
import sys


def blocks(stream, state):
    while True:
        head = stream.read(4)
        if len(head) < 4:
            return                                           # 沒有結尾的記號：中途斷了
        size = int.from_bytes(head, "big")
        if not size:
            state["complete"] = True
            return
        data = stream.read(size)
        if len(data) < size:
            return
        yield data


def rank(result):
    """惡意程式最優先，再來是管理原則封鎖（0x4000–0x4FFF），其他都算沒有發現。"""
    return 2 if result >= 32768 else 1 if 0x4000 <= result <= 0x4FFF else 0


def scan(stream, name="jt-doc-tools upload"):
    import ctypes
    from ctypes import wintypes
    amsi = ctypes.WinDLL("amsi.dll", winmode=0x800)      # 只從系統目錄載入
    ole32 = ctypes.WinDLL("ole32.dll", winmode=0x800)
    ptr = ctypes.c_void_p
    hresult = ctypes.c_long
    amsi.AmsiInitialize.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ptr)]
    amsi.AmsiInitialize.restype = hresult
    amsi.AmsiOpenSession.argtypes = [ptr, ctypes.POINTER(ptr)]
    amsi.AmsiOpenSession.restype = hresult
    amsi.AmsiScanBuffer.argtypes = [ptr, ctypes.c_char_p, wintypes.ULONG, wintypes.LPCWSTR, ptr,
                                    ctypes.POINTER(ctypes.c_int)]
    amsi.AmsiScanBuffer.restype = hresult
    amsi.AmsiCloseSession.argtypes = [ptr, ptr]
    amsi.AmsiCloseSession.restype = None
    amsi.AmsiUninitialize.argtypes = [ptr]
    amsi.AmsiUninitialize.restype = None
    ole32.CoInitializeEx(None, 0)
    ctx, session, result = ptr(), ptr(), ctypes.c_int(0)
    hr = amsi.AmsiInitialize("jt-doc-tools", ctypes.byref(ctx))
    if hr != 0:
        return {"hr": hr & 0xFFFFFFFF, "step": "initialize", "result": None}
    try:
        hr = amsi.AmsiOpenSession(ctx, ctypes.byref(session))
        if hr != 0:
            return {"hr": hr & 0xFFFFFFFF, "step": "session", "result": None}
        try:
            worst, failed, state = 0, 0, {"complete": False}
            for data in blocks(stream, state):
                hr = amsi.AmsiScanBuffer(ctx, data, len(data), name, session, ctypes.byref(result))
                if hr != 0:
                    failed = hr & 0xFFFFFFFF
                    continue                                 # 其他段照樣掃：抓到比「沒掃到」重要
                worst = max(worst, result.value, key=rank)
                if worst >= 32768:
                    break
            if failed and not rank(worst):
                return {"hr": failed, "step": "scan", "result": None}
            return {"hr": 0, "step": "", "result": worst, "complete": state["complete"]}
        finally:
            amsi.AmsiCloseSession(ctx, session)
    finally:
        amsi.AmsiUninitialize(ctx)


def main():
    try:
        out = scan(sys.stdin.buffer)
    except (OSError, AttributeError) as exc:              # 沒有 amsi.dll（舊版 Windows）
        out = {"hr": 0xFFFFFFFF, "step": type(exc).__name__, "result": None}
    sys.stdout.write(json.dumps(out) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
