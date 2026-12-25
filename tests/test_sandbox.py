"""處理程序隔離（bubblewrap，`core.sandbox`）。

兩部分：

* **參數與接線**（任何平台都跑）：要蓋掉的目錄在放回來的路徑之前、資料目錄
  一定蓋掉、環境變數清乾淨、不能用時原樣執行；soffice / Ghostscript /
  PDF 隔離子行程三個入口都經過 `sandbox.wrap`。
* **實際隔離**（這台機器能用 bwrap 才跑）：讀不到資料目錄、連不到本機的
  服務、寫不了系統目錄、看不到其他行程、逾時殺得掉整棵行程樹。
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from app.core import sandbox


@pytest.fixture(autouse=True)
def _fresh_state():
    sandbox._state.update(at=0.0, ok=False, reason="", checked=False)
    yield
    sandbox._state.update(at=0.0, ok=False, reason="", checked=False)


def _force(monkeypatch, ok: bool = True, exe: str = "/usr/bin/bwrap"):
    monkeypatch.setattr(sandbox, "probe", lambda force=False: (ok, "" if ok else "x"))
    monkeypatch.setattr(sandbox, "bwrap_path", lambda: exe)


def _data_dir(monkeypatch, tmp_path) -> Path:
    from app.config import settings
    d = tmp_path / "data"
    d.mkdir()
    (d / "secret.txt").write_text("TOP-SECRET", encoding="utf-8")
    monkeypatch.setattr(settings, "data_dir", d)
    return d


# ─────────────────────────────── 參數

def test_hidden_dirs_come_before_the_paths_put_back(monkeypatch, tmp_path):
    data = _data_dir(monkeypatch, tmp_path)
    work = tmp_path / "work"; work.mkdir()
    src = tmp_path / "in.docx"; src.write_bytes(b"x")
    a = sandbox.build_args([work], [src])
    assert a[:3] == ["--die-with-parent", "--new-session", "--unshare-all"]
    assert a[a.index("--ro-bind"):a.index("--ro-bind") + 3] == ["--ro-bind", "/", "/"]
    tmpfs = [a[i + 1] for i, x in enumerate(a) if x == "--tmpfs"]
    assert str(data.resolve()) in tmpfs
    last_tmpfs = max(i for i, x in enumerate(a) if x == "--tmpfs")
    assert a.index("--bind") > last_tmpfs
    assert a[a.index("--bind") + 1] == str(work.resolve())
    ro = [a[i + 1] for i, x in enumerate(a) if x == "--ro-bind"]
    assert str(src.resolve()) in ro
    assert a.index(str(src.resolve())) > last_tmpfs


def test_environment_is_cleared_except_locale_and_path(monkeypatch, tmp_path):
    monkeypatch.setenv("JTDT_TEST_SECRET_TOKEN", "abc")
    monkeypatch.setenv("LANG", "zh_TW.UTF-8")
    a = sandbox.build_args([tmp_path])
    assert "--clearenv" in a
    kept = {a[i + 1] for i, x in enumerate(a) if x == "--setenv"}
    assert "LANG" in kept and "PATH" in kept and "HOME" in kept
    assert "JTDT_TEST_SECRET_TOKEN" not in kept
    assert a.index("--clearenv") < a.index("--setenv")


def test_unreadable_home_does_not_break_it(monkeypatch, tmp_path):
    """systemd 的 ProtectHome：/home 底下一律 EACCES，查字型目錄不可以讓整個隔離失敗。"""
    real = Path.is_dir

    def is_dir(self):
        if str(self).startswith(("/home/", "/root/")):
            raise PermissionError(13, "Permission denied", str(self))
        return real(self)
    monkeypatch.setattr(Path, "is_dir", is_dir)
    assert "--clearenv" in sandbox.build_args([tmp_path])


def test_missing_path_is_an_error_not_silently_skipped(tmp_path):
    with pytest.raises(FileNotFoundError):
        sandbox.build_args([tmp_path / "nope"])


def test_wrap_is_a_no_op_when_unusable(monkeypatch, tmp_path):
    _force(monkeypatch, ok=False)
    assert sandbox.wrap(["/bin/true"], writable=[tmp_path]) == ["/bin/true"]


def test_env_switch_turns_it_off(monkeypatch):
    monkeypatch.setenv("JTDT_SANDBOX", "off")
    ok, reason = sandbox.probe(force=True)
    assert not ok and "JTDT_SANDBOX" in reason


def test_only_linux(monkeypatch):
    monkeypatch.setattr(sandbox.sys, "platform", "win32")
    assert sandbox.probe(force=True)[0] is False
    assert sandbox.wrap(["x"]) == ["x"]


def test_wrap_puts_bwrap_in_front(monkeypatch, tmp_path):
    _force(monkeypatch)
    out = sandbox.wrap(["/bin/echo", "hi"], writable=[tmp_path])
    assert out[0] == "/usr/bin/bwrap"
    assert out[-3:] == ["--", "/bin/echo", "hi"]
    assert sandbox.is_wrapped(out)


def _fake_bwrap(tmp_path, body: str) -> str:
    p = tmp_path / "bin" / "bwrap"
    p.parent.mkdir(exist_ok=True)
    p.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    p.chmod(0o755)
    return str(p)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_probe_reports_why_and_caches(monkeypatch, tmp_path):
    exe = _fake_bwrap(tmp_path, 'echo "bwrap: setting up uid map: Permission denied" >&2; exit 1')
    monkeypatch.setattr(sandbox, "bwrap_path", lambda: exe)
    monkeypatch.delenv("JTDT_SANDBOX", raising=False)
    ok, reason = sandbox.probe(force=True)
    assert not ok and "uid map" in reason
    # 換成能用的 bwrap，快取期間仍是舊結果；強制重查才更新
    exe2 = _fake_bwrap(tmp_path, "exit 0")
    monkeypatch.setattr(sandbox, "bwrap_path", lambda: exe2)
    assert sandbox.probe()[0] is False
    assert sandbox.probe(force=True)[0] is True


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_bwrap_failure_at_run_time_invalidates_the_cache(monkeypatch, tmp_path):
    exe = _fake_bwrap(tmp_path, "exit 0")
    monkeypatch.setattr(sandbox, "bwrap_path", lambda: exe)
    monkeypatch.delenv("JTDT_SANDBOX", raising=False)
    assert sandbox.probe(force=True)[0] is True
    sandbox.note_stderr(b"converting... warning: javaldx")   # 被包住的程式自己的輸出：不動
    assert sandbox._state["checked"] is True
    sandbox.note_stderr(b"bwrap: Can't mount proc on /newroot/proc: Operation not permitted")
    assert sandbox._state["checked"] is False


def test_no_bwrap_installed(monkeypatch):
    if not sys.platform.startswith("linux"):
        pytest.skip("Linux only")
    monkeypatch.setattr(sandbox, "bwrap_path", lambda: None)
    monkeypatch.delenv("JTDT_SANDBOX", raising=False)
    ok, reason = sandbox.probe(force=True)
    assert not ok and "bubblewrap" in reason


# ─────────────────────────────── 三個入口都接上

def test_soffice_paths_from_arguments(tmp_path, monkeypatch):
    from app.core import office_convert as oc
    out = tmp_path / "out"; out.mkdir()
    src = tmp_path / "in.docx"; src.write_bytes(b"x")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pdf").write_text("不是來源檔")        # 跟 --convert-to 的值同名
    args = [f"-env:UserInstallation={oc._profile_uri(tmp_path / 'profile')}",
            "--headless", "--convert-to", "pdf", "--outdir", str(out), "in.docx"]
    new, w, r = oc._sandbox_paths(args)
    assert out.resolve() in w and tmp_path.resolve() in w
    assert r == [src.resolve()]
    assert new[-1] == str(src.resolve())          # 相對路徑換成絕對路徑
    assert new[3] == "pdf"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_soffice_command_is_wrapped(monkeypatch, tmp_path):
    from app.core import office_convert as oc
    _force(monkeypatch)
    out = tmp_path / "out"; out.mkdir()
    src = tmp_path / "in.docx"; src.write_bytes(b"x")
    cmd, _ = oc._build_soffice_cmd("/opt/x/soffice", ["--convert-to", "pdf", "--outdir", str(out), str(src)])
    assert cmd[0] == "/usr/bin/bwrap"
    assert cmd[cmd.index("--bind") + 1] == str(out.resolve())
    assert ["--ro-bind", str(src.resolve()), str(src.resolve())] == cmd[cmd.index(str(src.resolve())) - 1:cmd.index(str(src.resolve())) + 2]
    assert cmd[cmd.index("--") + 1] == "/opt/x/soffice"


def test_pdf_isolate_is_wrapped(monkeypatch, tmp_path):
    from app.core import pdf_isolate
    _force(monkeypatch)
    src = tmp_path / "a.pdf"; src.write_bytes(b"%PDF-1.4")
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, '{"ok": true, "result": 1}', "")
    monkeypatch.setattr(pdf_isolate.subprocess, "run", fake_run)
    assert pdf_isolate.run_isolated("hidden_scan", {"src": str(src)}) == 1
    a = seen["argv"]
    assert a[0] == "/usr/bin/bwrap"
    assert str(src.resolve()) in a and "--bind" not in a      # 只唯讀，沒有可寫的路徑
    assert a[a.index("--") + 1] == sys.executable


def test_ghostscript_is_wrapped(monkeypatch, tmp_path):
    import importlib
    pc = importlib.import_module("app.tools.pdf_compress.router")
    _force(monkeypatch)
    src = tmp_path / "a.pdf"; src.write_bytes(b"%PDF-1.4")
    out = tmp_path / "o"; out.mkdir()
    seen = {}
    monkeypatch.setattr(pc.subprocess, "run", lambda cmd, **kw: seen.setdefault("cmd", cmd))
    pc._run_ghostscript(src, out / "b.pdf", "ebook", "/usr/bin/gs")
    c = seen["cmd"]
    assert c[0] == "/usr/bin/bwrap"
    assert c[c.index("--bind") + 1] == str(out.resolve())
    assert c[c.index("--") + 1] == "/usr/bin/gs"


# ─────────────────────────────── 實際隔離

def _really_usable() -> bool:
    if not sys.platform.startswith("linux") or not sandbox.bwrap_path():
        return False
    sandbox._state.update(checked=False)
    return sandbox.probe(force=True)[0]


needs_bwrap = pytest.mark.skipif(not _really_usable(), reason="這台機器不能用 bwrap")


def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60, **kw)


@needs_bwrap
def test_cannot_read_the_data_dir(monkeypatch, tmp_path):
    """資料目錄放在 /tmp **以外**（/tmp 本來就整個蓋掉，放在那裡證明不了什麼）——
    跟有些安裝一樣放在安裝目錄底下。"""
    import shutil
    from app.config import settings
    base = Path(__file__).resolve().parents[1] / f".sandbox-test-{uuid.uuid4().hex}"
    try:
        base.mkdir()
    except OSError:
        pytest.skip("專案目錄不可寫")
    try:
        (base / "secret.txt").write_text("TOP-SECRET", encoding="utf-8")
        monkeypatch.setattr(settings, "data_dir", base)
        work = tmp_path / "work"; work.mkdir()
        p = _run(sandbox.wrap(["/bin/cat", str(base / "secret.txt")], writable=[work]))
        assert p.returncode != 0 and "TOP-SECRET" not in p.stdout
        # 沒包的話讀得到（對照組：證明上面不是路徑寫錯）
        assert "TOP-SECRET" in _run(["/bin/cat", str(base / "secret.txt")]).stdout
    finally:
        shutil.rmtree(base, ignore_errors=True)


@needs_bwrap
def test_no_network_even_to_localhost(tmp_path):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0)); srv.listen(1)
    port = srv.getsockname()[1]
    code = (f"import socket,sys\ntry:\n socket.create_connection(('127.0.0.1',{port}),3)\n"
            " print('CONNECTED')\nexcept OSError as e:\n print('BLOCKED', e)")
    try:
        p = _run(sandbox.wrap([sys.executable, "-c", code], writable=[tmp_path]))
        assert "BLOCKED" in p.stdout, p.stdout + p.stderr
        assert "CONNECTED" in _run([sys.executable, "-c", code]).stdout   # 對照組
    finally:
        srv.close()


@needs_bwrap
def test_read_only_system_and_writable_work_dir(tmp_path):
    work = tmp_path / "work"; work.mkdir()
    p = _run(sandbox.wrap(["/bin/sh", "-c", "touch /usr/jtdt-sandbox-probe; echo hi > out.txt"],
                          writable=[work]))
    assert "Read-only" in p.stderr or "Permission denied" in p.stderr
    assert not Path("/usr/jtdt-sandbox-probe").exists()
    assert (work / "out.txt").read_text().strip() == "hi"


@needs_bwrap
def test_source_is_read_only(tmp_path):
    src = tmp_path / "in.txt"; src.write_text("orig")
    work = tmp_path / "work"; work.mkdir()
    _run(sandbox.wrap(["/bin/sh", "-c", f"echo changed > {src}"], writable=[work], readable=[src]))
    assert src.read_text() == "orig"


@needs_bwrap
def test_cannot_see_other_processes(tmp_path):
    p = _run(sandbox.wrap(["/bin/sh", "-c", "ls /proc | grep -c '^[0-9]'"], writable=[tmp_path]))
    assert int(p.stdout.strip()) < 10


@needs_bwrap
def test_other_files_in_tmp_are_hidden(tmp_path):
    other = Path("/tmp") / f"jtdt-sandbox-other-{uuid.uuid4().hex}"
    other.write_text("someone else's upload")
    work = tmp_path / "work"; work.mkdir()
    try:
        p = _run(sandbox.wrap(["/bin/cat", str(other)], writable=[work]))
        assert p.returncode != 0 and "someone" not in p.stdout
    finally:
        other.unlink()


@needs_bwrap
def test_kill_tree_kills_everything_inside(tmp_path):
    from app.core import proc_tree
    marker = f"jtdt-sandbox-kill-{uuid.uuid4().hex}"
    code = "import time,subprocess,sys; subprocess.Popen([sys.executable,'-c','import time; time.sleep(300)','" + marker + "']); time.sleep(300)"
    proc = subprocess.Popen(sandbox.wrap([sys.executable, "-c", code, marker], writable=[tmp_path]),
                            start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def alive() -> int:
        n = 0
        for d in Path("/proc").iterdir():
            if d.name.isdigit():
                try:
                    if marker.encode() in (d / "cmdline").read_bytes():
                        n += 1
                except OSError:
                    pass
        return n
    for _ in range(50):
        if alive() >= 2:
            break
        time.sleep(0.1)
    assert alive() >= 2
    proc_tree.kill_tree(proc.pid)
    proc.wait(timeout=10)
    for _ in range(50):
        if alive() == 0:
            break
        time.sleep(0.1)
    assert alive() == 0


@needs_bwrap
def test_real_soffice_conversion_runs_inside(monkeypatch, tmp_path):
    from app.core import office_convert as oc
    if not oc.find_soffice():
        pytest.skip("沒有 soffice")
    seen = []
    real = oc._build_soffice_cmd

    def spy(*a, **k):
        cmd, kw = real(*a, **k)
        seen.append(cmd)
        return cmd, kw
    monkeypatch.setattr(oc, "_build_soffice_cmd", spy)
    src = tmp_path / "a.html"
    src.write_text("<h1>隔離測試</h1><p>中文段落</p>", encoding="utf-8")
    oc.convert_to_pdf(src, tmp_path / "a.pdf", timeout=120)
    assert (tmp_path / "a.pdf").stat().st_size > 1000
    assert seen and sandbox.is_wrapped(seen[0])


@needs_bwrap
def test_program_inside_a_hidden_dir_still_runs(tmp_path):
    """要執行的程式本身在 /tmp（或 /home）底下：所在目錄唯讀放回去，不然 execvp 找不到。"""
    prog = tmp_path / "bin" / "fake_soffice.sh"
    prog.parent.mkdir()
    prog.write_text("#!/bin/sh\necho ran-inside\n", encoding="utf-8")
    prog.chmod(0o755)
    work = tmp_path / "work"; work.mkdir()
    p = _run(sandbox.wrap([str(prog)], writable=[work]))
    assert p.returncode == 0 and "ran-inside" in p.stdout, p.stderr


@needs_bwrap
def test_install_dir_under_a_hidden_dir_still_runs(monkeypatch, tmp_path):
    """CI 的工作目錄在 /home 底下、HOME 又是它的上層（v1.17.82 CI 抓到）：蓋掉 HOME 等於把
    安裝目錄與 Python 環境一起蓋掉，PDF 解析子行程直接跑不起來（隱藏內容掃描 500）。
    安裝目錄要唯讀放回去；資料目錄放在安裝目錄底下的話仍然要蓋掉。"""
    import shutil
    import fitz
    from app.config import settings
    from app.core import pdf_isolate
    root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("HOME", str(root.parent))          # 像 CI：HOME 是安裝目錄的上層
    data = root / f".sandbox-test-data-{uuid.uuid4().hex}"
    data.mkdir()
    try:
        (data / "secret.txt").write_text("TOP-SECRET", encoding="utf-8")
        monkeypatch.setattr(settings, "data_dir", data)
        pdf = tmp_path / "a.pdf"
        d = fitz.open(); d.new_page().insert_text((72, 72), "hello"); d.save(pdf); d.close()
        assert pdf_isolate.run_isolated("hidden_scan", {"src": str(pdf)}) is not None
        p = _run(sandbox.wrap(["/bin/cat", str(data / "secret.txt")], writable=[tmp_path]))
        assert "TOP-SECRET" not in p.stdout
        p = _run(sandbox.wrap(["/bin/ls", str(root / "app")], writable=[tmp_path]))
        assert "core" in p.stdout, p.stderr                 # 安裝目錄看得到
    finally:
        shutil.rmtree(data, ignore_errors=True)


# ---- bwrap 自己沒啟動成功就重試（v1.17.93）----
# 掛載點在它啟動的那一瞬間消失（Docker 容器結束）會讓那一次失敗；轉檔不該因此失敗，更不該改成不隔離。

def _flaky_bwrap(tmp_path, monkeypatch, fails):
    """前 `fails` 次照真的錯誤訊息失敗，之後交給真的 bwrap。"""
    real, box = sandbox.bwrap_path(), tmp_path / "flaky"
    box.mkdir()
    exe = box / "bwrap"
    exe.write_text(f'''#!/bin/sh
n=$(cat {box}/n 2>/dev/null || echo 0); echo $((n+1)) > {box}/n
if [ "$n" -lt {fails} ]; then
  echo "bwrap: Can't bind mount /oldroot/ on /newroot/: Unable to apply mount flags: remount: Invalid argument" >&2; exit 1
fi
exec {real} "$@"
''', encoding="utf-8")
    exe.chmod(0o755)
    monkeypatch.setattr(sandbox, "bwrap_path", lambda: str(exe))
    monkeypatch.setattr(sandbox, "RETRY_WAIT", 0.01)
    return box / "n"


@needs_bwrap
def test_probe_survives_one_transient_failure(monkeypatch, tmp_path):
    _flaky_bwrap(tmp_path, monkeypatch, 1)
    try:
        assert sandbox.probe(force=True) == (True, ""), "碰巧失敗一次就變成 10 分鐘不隔離"
    finally:
        monkeypatch.undo()
        sandbox.probe(force=True)


@needs_bwrap
@pytest.mark.parametrize("fails,ok", [(2, True), (99, False)])
def test_soffice_is_retried_inside_the_sandbox(monkeypatch, tmp_path, fails, ok):
    from app.core import office_convert as oc
    assert sandbox.usable()
    n = _flaky_bwrap(tmp_path, monkeypatch, fails)
    work = tmp_path / "work"; work.mkdir()
    cmd = sandbox.wrap(["/bin/sh", "-c", "echo ran; ls /root 2>&1 | wc -l"], writable=[work])
    assert sandbox.is_wrapped(cmd)
    rc, out, err = oc._run_soffice(cmd, {}, 30, "逾時")
    assert (rc == 0) is ok and (b"ran" in out) is ok, (rc, out, err)
    assert int(n.read_text()) == (fails + 1 if ok else sandbox.ATTEMPTS), "要有上限，不可以一直重跑"


@needs_bwrap
def test_pdf_isolate_is_retried(monkeypatch, tmp_path):
    import fitz
    from app.core import pdf_isolate
    assert sandbox.usable()
    n = _flaky_bwrap(tmp_path, monkeypatch, 1)
    pdf = tmp_path / "a.pdf"
    d = fitz.open(); d.new_page().insert_text((72, 72), "hello"); d.save(pdf); d.close()
    assert pdf_isolate.run_isolated("hidden_scan", {"src": str(pdf)}) is not None
    assert int(n.read_text()) == 2


def test_failures_of_the_program_itself_are_not_retried():
    wrapped = ["/usr/bin/bwrap", "--", "soffice"]
    assert not sandbox.should_retry(wrapped, 1, b"Error: source file could not be loaded", 0)
    assert not sandbox.should_retry(wrapped, 0, b"bwrap: x", 0)
    assert not sandbox.should_retry(["soffice"], 1, b"bwrap: x", 0)
