"""上傳檔案檢查的涵蓋範圍（v1.17.77）：掛在全站、MCP 傳檔另外掃、原始碼不放完整的防毒測試字串。

行為本身在 test_upload_scan.py。
"""
from __future__ import annotations

from pathlib import Path

from app.core import upload_scan as us


def test_guard_is_on_every_route_and_mcp_upload_scans_itself():
    from app.main import app
    from tools.route_index import iter_routes
    # 新版 Starlette（1.6 起）include 進來的路由由 route_index 包一層（加前綴），isinstance(APIRoute)
    # 認不出來（2026-12-18 CI：FastAPI 0.139 / Starlette 1.11 只剩幾條）→ 看有沒有 dependant
    routes = [r for r in iter_routes(app) if getattr(r, "dependant", None) is not None]
    assert len(routes) > 300, "路由清單讀不到（要經過 tools.route_index，新版 FastAPI 才看得到 include 進來的路由）"
    missing = [r.path for r in routes
               if not any(getattr(d.call, "__name__", "") == "guard_uploads" for d in r.dependant.dependencies)]
    assert not missing, f"這些路由沒有掛上傳檢查：{missing[:10]}"
    src = (Path(__file__).resolve().parents[1] / "app/mcp/server.py").read_text(encoding="utf-8")
    seg = src[src.index('@router.post("/mcp/files/upload")'):src.index('@router.get("/mcp/files/download")')]
    assert "upload_scan.check_path" in seg and '"BLOCKED"' in seg and seg.index("check_path") < seg.index("save_file_for_key")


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
