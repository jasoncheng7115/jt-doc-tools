"""上傳檔案檢查的涵蓋範圍（v1.17.77）：掛在全站、MCP 傳檔另外掃、原始碼不放完整的防毒測試字串。

行為本身在 test_upload_scan.py。
"""
from __future__ import annotations

from pathlib import Path

from app.core import upload_scan as us


def test_guard_is_on_every_route_and_mcp_upload_scans_itself():
    """全站的相依清單裡有上傳檢查，而且沒有另外掛載、會繞過全站相依的子應用程式。

    舊版 FastAPI（鎖檔 0.136 / Starlette 1.3）把全站相依合併進每一條路由的 `dependant`，逐條看得到；
    新版（0.139 / Starlette 1.11，CI 用的）**直接掛在 app 上的照舊**，經 include 進來的改在那一層
    執行時才套上、路由物件上看不到（2026-12-18、12-19 CI；另開新版環境實測上傳檢查照樣執行）。
    所以：全站相依清單要有、沒有旁路掛載、直接掛的逐條看；實際擋不擋得住由 test_upload_scan.py 驗。"""
    from app.main import app
    from tools.route_index import iter_routes
    names = [getattr(d.dependency, "__name__", "") for d in app.router.dependencies]
    assert "guard_uploads" in names, "全站的相依清單裡要有上傳檢查"
    routes = list(iter_routes(app))
    assert len(routes) > 300, "路由清單讀不到（要經過 tools.route_index）"
    mounts = [r for r in routes if type(getattr(r, "_r", r)).__name__ == "Mount"]
    from starlette.staticfiles import StaticFiles
    bad = [r.path for r in mounts if not isinstance(getattr(getattr(r, "_r", r), "app", None), StaticFiles)]
    assert not bad, f"這些掛載不是靜態檔案，可能繞過全站的上傳檢查：{bad}"
    # 直接掛的（舊版是全部）逐條要看得到；新版經 include 那一層的由全站相依在執行時套上
    # （上面已確認在清單裡；實際擋不擋得住由 test_upload_scan.py 打真的上傳端點驗）
    from tools.route_index import iter_routes_with_origin
    missing = [r.path for r, via_include in iter_routes_with_origin(app)
               if not via_include and getattr(r, "dependant", None) is not None
               and not any(getattr(d.call, "__name__", "") == "guard_uploads" for d in r.dependant.dependencies)]
    assert not missing, f"這些路由沒有掛上傳檢查：{missing[:10]}"
    src = (Path(__file__).resolve().parents[1] / "app/mcp/server.py").read_text(encoding="utf-8")
    seg = src[src.index('@router.post("/mcp/files/upload")'):src.index('@router.get("/mcp/files/download")')]
    assert "upload_scan.check_upload_path" in seg and '"BLOCKED"' in seg and seg.index("check_upload_path") < seg.index("save_file_for_key")


def test_eicar_is_never_written_literally_in_the_repo():
    full = us.eicar()
    root = Path(__file__).resolve().parents[1]
    hits = []
    for base in ("app", "tests", "tools", "static"):
        for p in (root / base).rglob("*"):
            if p.is_file() and p.suffix in (".py", ".html", ".js", ".json", ".md", ".txt"):
                try:
                    if full in p.read_bytes():
                        hits.append(str(p.relative_to(root)))
                except OSError:
                    pass
    assert not hits, hits
