"""主機時間有沒有同步：三種結果都要說得對，查不到不可以說成沒同步。"""
from __future__ import annotations

import subprocess

import pytest

from app.core import time_sync as T


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(T, "_last", None)


@pytest.mark.parametrize("out,want", [
    ("Leap Indicator: 0(no warning)\r\nStratum: 3\r\n".encode(), "synced"),
    ("Leap Indicator: 3(not synchronized)\r\nStratum: 0\r\n".encode(), "unsynced"),
    ("跳躍指示器: 3(未同步)\r\n階層: 0\r\n".encode("cp950"), "unsynced"),
    ("跳躍指示器: 0(沒有警告)\r\n".encode("cp950"), "synced"),
    (b"The service has not been started.", "unknown"), (b"", "unknown")])
def test_windows_output(out, want):
    assert T.parse_w32tm(out) == want


def test_windows_service_not_running(monkeypatch):
    monkeypatch.setattr(T.sys, "platform", "win32")
    monkeypatch.setattr(T.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, b"", b""))
    assert T.status() == "unknown"


@pytest.mark.parametrize("boom", [OSError("x"), AttributeError("adjtimex"), subprocess.TimeoutExpired("w32tm", 10)])
def test_anything_wrong_is_unknown(monkeypatch, boom):
    def bad():
        raise boom
    monkeypatch.setattr(T, "_linux", bad)
    monkeypatch.setattr(T, "_windows", bad)
    assert T.status() == "unknown"


def test_other_systems_are_unknown(monkeypatch):
    monkeypatch.setattr(T.sys, "platform", "darwin")
    assert T.status() == "unknown"


def test_answer_is_kept_for_a_while(monkeypatch):
    calls = []
    monkeypatch.setattr(T.sys, "platform", "linux")
    monkeypatch.setattr(T, "_linux", lambda: calls.append(1) or "synced")
    assert [T.status(), T.status(), T.status(fresh=True)] == ["synced"] * 3 and len(calls) == 2


def test_this_machine_answers():
    assert T.status(fresh=True) in ("synced", "unsynced", "unknown")
