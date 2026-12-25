"""還原演練：備份一整站 → 在全新的位置還原 → 重新啟動，逐項核對東西真的回來了。

單元測試驗的是「有沒有複製到檔案」；這裡驗的是「照 OPS.md 的步驟做，使用者登得進去、檔案打得開」。
每一步都起真的服務行程，資料全是當場建的假資料，放在 tmp_path。打包與解開用系統的 `tar`（手冊寫的指令，
Windows 10 起也內建），還原後逐檔比對雜湊值。

平常不跑的兩種用法：
* `JTDT_DRILL_LARGE=1`：大資料量（約 5 GB、兩萬個檔、兩百萬筆稽核記錄），要 20 GB 以上的空間。
* `JTDT_DRILL_KEEP=<目錄>` 把備份留下來；拿到另一種作業系統上用 `JTDT_DRILL_FROM=<目錄>` 還原（跨系統搬家）。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
PW_ADMIN, PW_USER = "Drill-Admin-2026!", "Drill-User-2026!"
TEXT = "還原演練的內容\n".encode()

SEED = r"""
import json, sys
from app.core import auth_db, audit_db, auth_settings, roles, user_manager, secret_storage, workspace
from app.core.api_tokens import api_tokens
from app.core.asset_manager import asset_manager
import io
from PIL import Image
auth_db.init(); audit_db.init(); roles.seed_builtin_roles()
auth_settings.save({'backend': 'local'})
user_manager.create_local('jtdt-admin', 'Admin', sys.argv[1], roles=['admin'])
uid = user_manager.create_local('drill-user', 'Drill', sys.argv[2])
secret_storage.set_enabled(True)
s = auth_settings.get(); s['ldap']['service_password'] = 'bind-secret'; auth_settings.save(s)
b = io.BytesIO(); Image.new('RGBA', (40, 40), (200, 0, 0, 255)).save(b, 'PNG')
a = asset_manager.create_from_bytes('drill-seal', 'stamp', b.getvalue())
f = workspace.save_bytes_for_key(workspace.key_for_user_id(uid), sys.argv[3].encode(), '還原演練 檔案（一）.txt')
t = api_tokens.create('drill')
print(json.dumps({'uid': uid, 'asset': a.id, 'file': f.get('id') or f.get('file_id'), 'token': t.token}))
"""

PROBE = r"""
import json, sys
from app.core import auth_settings
from app.core.api_tokens import api_tokens
print(json.dumps({'bind': auth_settings.get()['ldap']['service_password'],
                  'token': bool(api_tokens.lookup(sys.argv[1]))}))
"""


def _env(data: Path, port: int = 0) -> dict:
    return dict(os.environ, JTDT_DATA_DIR=str(data), JTDT_HOST="127.0.0.1", JTDT_PORT=str(port),
                PYTHONUTF8="1")


def _py(data: Path, code: str, *args: str) -> dict:
    r = subprocess.run([sys.executable, "-c", code, *args], cwd=ROOT, env=_env(data),
                       capture_output=True, text=True, encoding="utf-8", timeout=180)
    assert r.returncode == 0, r.stderr[-2000:]
    return json.loads(r.stdout.strip().splitlines()[-1])


@contextlib.contextmanager
def _server(data: Path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    log = open(data.parent / f"{data.name}.log", "ab")
    p = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
                          "--port", str(port)], cwd=ROOT, env=_env(data, port), stdout=log, stderr=log)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(180):
            assert p.poll() is None, "服務起不來"
            with contextlib.suppress(httpx.HTTPError):
                if httpx.get(base + "/healthz", timeout=2).status_code == 200:
                    break
            time.sleep(0.5)
        else:
            raise AssertionError("服務沒有在時限內啟動")
        yield base
    finally:
        p.terminate()
        try:
            p.wait(30)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait(10)
        log.close()


def _login(base: str, user: str, pw: str) -> httpx.Client:
    c = httpx.Client(base_url=base, timeout=30)
    c.get("/login")
    tok = c.cookies.get("jtdt_csrf") or ""
    c.headers["X-CSRF-Token"] = tok
    c.post("/login", data={"username": user, "password": pw})
    return c


def _logged_in(c: httpx.Client) -> bool:
    return c.get("/workspace/api/list", headers={"Accept": "application/json"}).status_code == 200


def _tar(*args: str) -> None:
    r = subprocess.run(["tar", *args], capture_output=True, timeout=3600)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")[-1500:]


def _pack(data: Path, out: Path) -> Path:
    if shutil.which("tar"):
        _tar("-czf", str(out), "-C", str(data.parent), "data")
    else:
        with tarfile.open(out, "w:gz") as t:
            t.add(data, arcname="data")
    return out


def _unpack(tgz: Path, parent: Path) -> Path:
    parent.mkdir(parents=True, exist_ok=True)
    if shutil.which("tar"):
        _tar("-xzf", str(tgz), "-C", str(parent))
    else:
        with tarfile.open(tgz) as t:
            t.extractall(parent, filter="fully_trusted")
    return parent / "data"


def _hashes(data: Path) -> dict:
    out = {}
    for p in sorted(data.rglob("*")):
        if p.is_file():
            with open(p, "rb") as f:
                out[p.relative_to(data).as_posix()] = hashlib.file_digest(f, "sha256").hexdigest()
    return out


def _integrity(data: Path) -> dict:
    out = {}
    for db in data.glob("*.sqlite"):
        c = sqlite3.connect(db)
        out[db.name] = c.execute("PRAGMA integrity_check").fetchone()[0]
        c.close()
    return out


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    """建一站、跑起來用過、停掉、打包。"""
    root = tmp_path_factory.mktemp("drill")
    src = os.environ.get("JTDT_DRILL_FROM")
    if src:                                              # 別台（別的作業系統）做好的備份
        info = json.loads((Path(src) / "info.json").read_text(encoding="utf-8"))
        return {**info, "root": root, "data": None, "tgz": Path(src) / "backup.tgz"}
    data = root / "old" / "data"
    data.mkdir(parents=True)
    info = _py(data, SEED, PW_ADMIN, PW_USER, TEXT.decode())
    with _server(data) as base:
        c = _login(base, "drill-user", PW_USER)
        assert _logged_in(c), "演練前就登不進去，這次演練不算"
        assert c.get(f"/workspace/file/{info['file']}").content == TEXT
        info["session"] = c.cookies.get("jtdt_session")
    info["hashes"] = _hashes(data)
    info["root"], info["data"], info["tgz"] = root, data, _pack(data, root / "backup.tgz")
    assert _py(data, PROBE, info["token"]) == {"bind": "bind-secret", "token": True}
    keep = os.environ.get("JTDT_DRILL_KEEP")
    if keep:
        shutil.copy2(info["tgz"], Path(keep) / "backup.tgz")
        (Path(keep) / "info.json").write_text(json.dumps(
            {k: v for k, v in info.items() if k not in ("root", "data", "tgz")}), encoding="utf-8")
    return info


def test_full_restore_on_a_new_machine(site):
    data = _unpack(site["tgz"], site["root"] / "new")
    _check_restored(site, data)


@pytest.mark.skipif(sys.platform != "win32", reason="robocopy 只有 Windows 有")
def test_restore_by_robocopy_over_a_fresh_install(site):
    """Windows 搬家照手冊的 `robocopy 來源 目的 /MIR`：目的地已經有剛裝好的那一份，要被完全取代。"""
    src = _unpack(site["tgz"], site["root"] / "usb")
    data = site["root"] / "robo" / "data"
    data.mkdir(parents=True)
    with _server(data) as base:
        assert httpx.get(base + "/healthz", timeout=30).status_code == 200
    r = subprocess.run(["robocopy", str(src), str(data), "/MIR"], capture_output=True, timeout=600)
    assert r.returncode < 8, r.stdout[-1500:]
    _check_restored(site, data)


@pytest.mark.skipif(os.environ.get("JTDT_DRILL_LARGE") != "1", reason="大資料量要另外跑：JTDT_DRILL_LARGE=1")
def test_large_site(site):
    """大資料量：兩萬個小檔、兩百個 25 MB 的檔、兩百萬筆稽核記錄。逐檔比對，並印出各步驟花的時間。"""
    data = _unpack(site["tgz"], site["root"] / "large")
    ws = next(p for p in (data / "workspaces", data / "workspace") if p.is_dir())
    for i in range(20000):
        d = ws / "bulk" / f"{i % 100:02d}"
        if i < 100:
            d.mkdir(parents=True)
        (d / f"{i:05d}.bin").write_bytes(os.urandom(2048))
    for i in range(200):
        (ws / "bulk" / f"大檔-{i:03d}.bin").write_bytes(os.urandom(25 << 20))
    c = sqlite3.connect(data / "audit.sqlite")
    cols = [r[1] for r in c.execute("PRAGMA table_info(audit_events)") if r[1] != "id"]
    row = c.execute(f"SELECT {','.join(cols)} FROM audit_events LIMIT 1").fetchone()
    with c:
        c.executemany(f"INSERT INTO audit_events ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                      (row for _ in range(2_000_000)))
    n = c.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
    c.close()
    want, spent, t = _hashes(data), {}, time.time()
    size = sum(p.stat().st_size for p in data.rglob("*") if p.is_file())
    tgz = _pack(data, site["root"] / "large.tgz")
    spent["打包"], t = time.time() - t, time.time()
    back = _unpack(tgz, site["root"] / "large-back")
    spent["解開"], t = time.time() - t, time.time()
    assert _hashes(back) == want
    spent["比對"], t = time.time() - t, time.time()
    _check_restored({**site, "hashes": want}, back)
    spent["啟動與核對"] = time.time() - t
    c = sqlite3.connect(back / "audit.sqlite")
    assert c.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] >= n
    c.close()
    print(f"資料 {size / 2**30:.1f} GB、{len(want)} 個檔、稽核 {n} 筆、備份檔 {tgz.stat().st_size / 2**30:.1f} GB；",
          "、".join(f"{k} {v:.0f} 秒" for k, v in spent.items()))


def _check_restored(site, data: Path) -> None:
    assert _hashes(data) == site["hashes"], "每一個檔都要一樣，一個不多一個不少"
    assert set(_integrity(data).values()) == {"ok"}
    with _server(data) as base:
        assert httpx.get(base + "/readyz", timeout=30).status_code == 200
        c = _login(base, "drill-user", PW_USER)
        assert _logged_in(c), "原本的密碼要能登入"
        assert c.get(f"/workspace/file/{site['file']}").content == TEXT, "工作區的檔案內容要一樣"
        assert not _logged_in(_login(base, "drill-user", "wrong-password-1")), "錯的密碼不可以登入"
        adm = _login(base, "jtdt-admin", PW_ADMIN)
        r = adm.get(f"/assets/{site['asset']}/file")
        assert r.status_code == 200 and r.content[:4] == b"\x89PNG", "印章圖要讀得到"
        old = httpx.Client(base_url=base, cookies={"jtdt_session": site["session"]})
        assert _logged_in(old), "原本登入中的人不必重新登入"
    assert _py(data, PROBE, site["token"]) == {"bind": "bind-secret", "token": True}, "加密的密碼與 API Token 都要能用"


def test_restore_without_the_key_file(site):
    """資料庫備份在、金鑰（`.session_secret`）不在：本機帳號仍要能登入，加密欄位解不開時不可以整站壞掉。"""
    data = _unpack(site["tgz"], site["root"] / "nokey")
    (data / ".session_secret").unlink()
    with _server(data) as base:
        assert httpx.get(base + "/readyz", timeout=30).status_code == 200
        c = _login(base, "drill-user", PW_USER)
        assert _logged_in(c)
        assert c.get(f"/workspace/file/{site['file']}").content == TEXT
    assert _py(data, PROBE, site["token"])["bind"] == "", "解不開就當沒設定，等管理員重新輸入"


def test_one_database_can_be_restored_from_its_own_backup(site):
    data = _unpack(site["tgz"], site["root"] / "onedb")
    code = "import json\nfrom app.core import db_health\nr = db_health.%s\nprint(json.dumps(r, default=str))"
    assert any(n.startswith("auth.") for n in _py(data, code % "backup_all()")["created"])
    db = data / "auth.sqlite"
    db.write_bytes(b"\x00" * 4096 + os.urandom(8192))
    assert _py(data, code % "restore('auth.sqlite')")["ok"] is True
    with _server(data) as base:
        assert _logged_in(_login(base, "drill-user", PW_USER))


def test_ops_guide_stops_the_service_and_moves_the_old_data_away():
    """手冊的還原步驟：停服務 → 舊資料移到旁邊 → 解開 → 啟動。直接蓋在現有資料夾上會混到舊檔。"""
    from tools.repo_paths import public_root
    text = (public_root() / "OPS.md").read_text(encoding="utf-8")
    sec = text[text.index("## 備份 / 還原"):text.index("## 搬到另一台主機")]
    backup, restore = sec.split("# 還原\n", 1)
    assert backup.index("jtdt stop") < backup.index("tar -czf") < backup.index("jtdt start")
    steps = [restore.index(x) for x in ("jtdt stop", "sudo mv ", "tar -xzf", "chown -R", "jtdt start")]
    assert steps == sorted(steps)
