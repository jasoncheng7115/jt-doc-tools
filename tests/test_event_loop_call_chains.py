"""async 函式呼叫的同步函式裡藏著重活：照呼叫鏈一路追下去也要是 0（v1.17.88）。

`test_no_blocking_endpoints.py` 只看端點本身有沒有直接寫重活，看不到「端點呼叫的函式
裡面才轉檔 / 等 LLM / 蓋章」。v1.17.88 照呼叫鏈盤點找到 80 多支，最長的是
`POST /tools/meeting-transcribe/api/...`：在事件迴圈上輪詢等語音服務，一等就是好幾分鐘。

三層都驗：
1. 全站追下去是 0（例外要寫理由）；
2. 盤點工具自己真的抓得到（合成的小專案）；
3. 真的跑起來，處理期間別人的請求照樣回得來。
"""
from __future__ import annotations

import asyncio
import importlib
import json
import threading

import fitz
import httpx
import pytest

import app.main as app_main
from tools import check_event_loop_blocking as C


def test_no_async_function_reaches_heavy_work():
    rows = [r for r in C.Audit().run() if (r[0], r[1]) not in C.ALLOWED]
    assert not rows, "會卡住全站：\n" + "\n".join(
        f"  {f}:{ln} {n} -> {' > '.join(ch)}" for f, n, ln, ch in rows)


def test_every_exception_is_still_needed():
    used = {(r[0], r[1]) for r in C.Audit().run()}
    assert set(C.ALLOWED) <= used, "例外清單裡有已經不需要的"


def _project(tmp_path, **files):
    for rel, src in files.items():
        p = tmp_path / "app" / (rel.replace("__", "/") + ".py").replace("INIT", "__init__")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src, encoding="utf-8")
    return {(name, chain[-1]) for _, name, _, chain in C.Audit(tmp_path).run()}


HELPER = """
import subprocess
def convert(p): subprocess.run([p])
def wrap(p): return convert(p)
class Client:
    def ask_model(self):
        import httpx
        return httpx.post('x')
def lines(p):
    for x in p:
        convert(x)
        yield x
"""


@pytest.mark.parametrize("body,caught", [
    ("await asyncio.to_thread(H.wrap, 1)", False),
    ("H.wrap(1)", True),                                       # 兩層之下
    ("wrap2(1)", True),                                        # from … import … as …
    ("client.ask_model()", True),                              # 物件的類別看不出來，照方法名稱認
    ("import fitz\n    with fitz.open('a') as d:\n        d.save('b')", True),
    ("from PIL import Image\n    im = Image.open('a')\n    im = im.convert('RGB')\n    im.save('b')", True),
    ("settings.save('b')", False),                             # 不是文件 / 圖片
    ("def work():\n        H.wrap(1)\n    await asyncio.to_thread(work)", False),
    ("def work():\n        H.wrap(1)\n    work()", True),      # 包了閉包卻在這裡直接呼叫
    ("return Stream(H.lines([1]))", False),                    # 產生器：呼叫當下不執行
])
def test_the_audit_itself(tmp_path, body, caught):
    got = _project(tmp_path, helper=HELPER,
                   router="import asyncio\nfrom . import helper as H\nfrom .helper import wrap as wrap2\n"
                          f"async def ep(client, settings, Stream):\n    {body}\n")
    assert bool(got) is caught, got


STORE = """
import subprocess
class Store:
    def __init__(self, prefix): self.prefix = prefix
    def events(self): return []
    def pack(self): subprocess.run(['x'])
"""
OTHER = """
import httpx
class Remote:
    def events(self): return httpx.get('x')
"""


@pytest.mark.parametrize("call,caught", [
    ("S.events()", False),              # 別的類別有同名而且做重活的方法，不可以算到這裡
    ("S.pack()", True),                 # 別名後面真的有重活，要追得到
    ("S.STORE.pack()", True),
    ("S.STORE.events()", False),
])
def test_the_audit_follows_module_level_aliases(tmp_path, call, caught):
    """`events, pack = STORE.events, STORE.pack`：共用核心的用法，類別還經過套件轉出一次。"""
    got = _project(tmp_path, kit__INIT="from .store import Store\n", kit__store=STORE, other=OTHER,
                   seal="from . import kit\nSTORE = kit.Store(prefix='a')\nevents, pack = STORE.events, STORE.pack\n",
                   router=f"from . import seal as S\nasync def ep():\n    {call}\n")
    assert bool(got) is caught, got


def test_approval_hooks_do_no_heavy_work():
    """簽核核心的掛鉤是傳進去的函式，照呼叫鏈追不到，逐一檢查。"""
    import ast
    audit = C.Audit()
    seen = 0
    for mod in audit.mods.values():
        for call in (n for n in ast.walk(mod.tree) if isinstance(n, ast.Call)):
            if not ast.unparse(call.func).endswith("ApprovalEngine"):
                continue
            for kw in call.keywords:
                if kw.arg not in ("ready", "on_stage", "on_approved", "on_closed"):
                    continue
                v = kw.value.body.func if isinstance(kw.value, ast.Lambda) else kw.value
                fn = mod.funcs[ast.unparse(v)]
                seen += 1
                assert not audit.heavy(mod, fn), (mod.name, kw.arg, audit.heavy(mod, fn))
    assert seen >= 4


def test_values_computed_once_are_ready_before_the_first_request():
    """`ONCE` 裡的每一支都要真的存在，而且啟動時就算好。"""
    import inspect
    warm = inspect.getsource(app_main._warm_caches)
    for full in C.ONCE:
        mod, _, name = full.rpartition(".")
        assert callable(getattr(importlib.import_module(mod), name)), full
        assert name in warm, f"{full} 沒有在啟動時先算好"
    from fastapi.testclient import TestClient
    from app.core import host_stats
    host_stats._IS_CONTAINER_CACHE = None
    with TestClient(app_main.app):
        assert host_stats._IS_CONTAINER_CACHE is not None


# ---------------------------------------------------------------- 真的跑 --

# 判準不看時間長短：重活做到一半停下來等，要等到「健康檢查回應了」才放行。
# 事件迴圈被卡住的話，健康檢查永遠不會回應，重活就會等到逾時。
# （原本是「0.9 秒內要回應」，測試機忙的時候會誤報。）
GIVE_UP = 10.0


def _pdf() -> bytes:
    d = fitz.open()
    d.new_page().insert_text((72, 72), "A123456789 hello")
    b = d.tobytes()
    d.close()
    return b


_started = threading.Event()
_answered = threading.Event()
_outcome: list[bool] = []


def _slow(real):
    def f(*a, **k):
        _started.set()
        _outcome.append(_answered.wait(GIVE_UP))
        return real(*a, **k)
    return f


def _deident_api(mp):
    M = importlib.import_module("app.core.office_convert")
    pdf = _pdf()
    mp.setattr(M, "convert_to_pdf", _slow(lambda src, dst, **k: dst.write_bytes(pdf)))
    return ("/tools/doc-deident/api/doc-deident",
            {"files": {"file": ("a.docx", b"PK\x03\x04x", "application/octet-stream")}})


def _watermark_preview(mp):
    S = importlib.import_module("app.tools.pdf_watermark.service")
    mp.setattr(S, "apply_watermark", _slow(S.apply_watermark))
    return ("/tools/pdf-watermark/preview-watermarked",
            {"files": {"file": ("a.pdf", _pdf(), "application/pdf")}, "data": {"params": json.dumps({"text": "DRAFT"})}})


def _stamp_preview(mp):
    U = importlib.import_module("app.core.pdf_utils")
    R = importlib.import_module("app.tools.pdf_stamp.router")
    from PIL import Image
    from app.config import settings
    png = settings.temp_dir / "t_loop_stamp.png"
    Image.new("RGBA", (40, 40), (200, 0, 0, 255)).save(png)

    async def source(*a, **k):
        return png, {}
    mp.setattr(R, "_resolve_stamp_source", source)
    mp.setattr(U, "stamp_pdf", _slow(U.stamp_pdf))
    return ("/tools/pdf-stamp/preview-stamped",
            {"files": {"file": ("a.pdf", _pdf(), "application/pdf")}, "data": {"stamp_id": "x"}})


def _llm_deident(mp):
    R = importlib.import_module("app.tools.text_deident.router")
    from app.core.llm_settings import llm_settings
    mp.setattr(llm_settings, "is_enabled", lambda *a: True)      # 別的測試換過之後，實例上會留著一份
    mp.setattr(R, "_llm_extra_findings", _slow(lambda *a: []))
    return "/tools/text-deident/detect", {"json": {"text": "hello world", "llm_augment": True}}


def _transcribe_api(mp):
    R = importlib.import_module("app.tools.meeting_transcribe.router")
    mp.setattr(R.jtlw_settings, "is_configured", lambda *a: True)

    def job(sync, file_id, *a, **k):
        R._out_path(file_id).write_text(json.dumps({"segments": []}), encoding="utf-8")
    mp.setattr(R, "_run_job", _slow(job))
    return ("/tools/meeting-transcribe/api/meeting-transcribe",
            {"files": {"file": ("a.wav", b"RIFF0000WAVE", "audio/wav")}})


@pytest.mark.parametrize("case", [_deident_api, _watermark_preview, _stamp_preview, _llm_deident, _transcribe_api],
                         ids=lambda f: f.__name__.strip("_"))
def test_other_requests_answer_while_it_works(auth_off, monkeypatch, case):
    url, kw = case(monkeypatch)

    _started.clear()
    _answered.clear()
    _outcome.clear()

    async def main():
        transport = httpx.ASGITransport(app=app_main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=60) as c:
            work = asyncio.create_task(c.post(url, **kw))
            while not _started.is_set() and not work.done():
                await asyncio.sleep(0.02)
            hz = await c.get("/healthz")
            _answered.set()
            return hz.status_code, await work

    hz, res = asyncio.run(main())
    assert res.status_code == 200, res.text[:300]
    assert hz == 200 and _outcome, "放慢的那一段沒有跑到，這個案例等於沒測"
    assert _outcome[0], f"處理期間其他請求被卡住，等了 {GIVE_UP:.0f} 秒都沒有回應"


def test_waiting_work_does_not_use_up_the_thread_pool(auth_off):
    """等 LLM / 語音服務的工作一多，預覽圖不可以跟著排隊：池子要比預設（核心數 + 4）大。"""
    from fastapi.testclient import TestClient

    async def forty_at_once():                                    # 真的同時跑，不讀事件迴圈的內部欄位（uvloop 沒有）
        gate = threading.Barrier(40, timeout=60)
        await asyncio.gather(*(asyncio.to_thread(gate.wait) for _ in range(40)))
        return True
    with TestClient(app_main.app) as c:
        assert c.portal.call(forty_at_once)
