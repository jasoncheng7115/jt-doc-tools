"""Canonical end-user IP resolution for AUDIT / HISTORY / DISPLAY.

Single source of truth so every place that records "who did this from where"
agrees. Honours ``X-Forwarded-For`` (left-most hop = original client) set by a
trusted reverse proxy, falling back to the transport peer.

Why this module exists: uvicorn is started with ``proxy_headers=False`` (so the
proxy-SSO trust decision can rely on the *real* transport peer, not a spoofable
header — see ``proxy_sso``). That means ``request.client.host`` is the nginx
peer (``127.0.0.1``) under a reverse proxy, NOT the workstation. Audit/history
must therefore read XFF themselves. Regression history: v1.12.61 turned off
proxy_headers and every site still using ``request.client.host`` started logging
``127.0.0.1`` (fixed in v1.12.65 by routing them through here).

SECURITY: never use ``real_client_ip`` for a trust/authorisation decision. When
the app is reachable without going through the proxy, a client can forge
X-Forwarded-For. Access lists, rate limits and ticket binding use
``trusted_client_ip`` / ``throttle_keys`` below: the forwarded header only counts
when the TCP peer is a known proxy, and it is read from the right, so a value the
client put in front of it is ignored.
"""
from __future__ import annotations

import ipaddress
import logging
import socket
import threading
import time
from typing import Iterable, Optional
from urllib.parse import urlsplit

log = logging.getLogger(__name__)


def real_client_ip(request) -> str:
    """Best-effort end-user IP for audit / history / display (max 64 chars)."""
    try:
        xff = request.headers.get("X-Forwarded-For", "") or ""
    except Exception:
        xff = ""
    if xff:
        # left-most is the original client (per convention)
        return xff.split(",", 1)[0].strip()[:64]
    try:
        return (request.client.host if getattr(request, "client", None) else "")[:64]
    except Exception:
        return ""


def forwarded_scheme(request) -> str:
    """對外的協定（`https` / `http`）。

    **`X-Forwarded-Proto` 可能是逗號串**：多層反向代理時每一層各自附加，
    變成 `https, http`。取**第一段**才是最外層面對使用者的那一段。

    這個判斷原本散在四個地方各寫一份，v1.14.29 只修了 cookie 那一份，
    另外三個沒跟著改（v1.14.31 對抗式驗證抓到）。後果不只是少個旗標：

    * `app/main.py` 的 HSTS：`XFP='https, http'` 時**整個 HSTS 標頭不發**，
      而同一份回應的 session cookie 卻正確帶了 `Secure` —— 同一個請求對
      「這是不是 HTTPS」給出兩個互相矛盾的答案。
    * `sso_routes._public_base()`：產出 `'https, http://doc.example.com'`
      這種壞掉的字串，直接成為 OIDC 的 `redirect_uri` 與 SAML 的 ACS URL
      → 與 IdP 註冊值比對失敗，**登入全掛**。

    前後空白也要吃掉（`' https '` 原本一樣失效）。
    """
    try:
        fwd = request.headers.get("X-Forwarded-Proto", "") or ""
    except Exception:  # noqa: BLE001
        fwd = ""
    first = fwd.split(",")[0].strip().lower()
    if first in ("http", "https"):
        return first
    try:
        return (request.url.scheme or "http").lower()
    except Exception:  # noqa: BLE001
        return "http"


def forwarded_host(request) -> str:
    """對外的主機名。`X-Forwarded-Host` 同樣可能是逗號串。"""
    try:
        h = request.headers.get("X-Forwarded-Host", "") or ""
    except Exception:  # noqa: BLE001
        h = ""
    first = h.split(",")[0].strip()
    if first:
        return first
    try:
        return request.url.netloc
    except Exception:  # noqa: BLE001
        return ""


# --------------------------------------------------------------------------- 判斷權限用的來源 IP
#
# 受信任的反向代理＝本機、管理員在「認證設定」填的、反向代理 SSO（有啟用時）填的，
# 加上**本站網址指到的那台**：管理員填的站台網址解析出來的位址，就是使用者連進來的那台代理。
# 最後這項是為了代理在另一台機器的既有站台 —— 升級之後不必先改設定，文件伺服器照樣能存檔。

_AUTO_TTL = 600.0
_auto_lock = threading.Lock()
_auto_ips: frozenset = frozenset()
_auto_at = 0.0
_auto_key: tuple = ()
_auto_busy = False


def _norm(value: str):
    """「1.2.3.4」「1.2.3.4:5678」「[::1]:80」「::ffff:1.2.3.4」→ ip 物件；不是 IP 回 None。"""
    v = (value or "").strip().strip('"')
    if v.startswith("["):
        v = v[1:].split("]", 1)[0]
    elif v.count(":") == 1:                          # IPv4 帶埠號（IIS ARR 會這樣送）
        v = v.split(":", 1)[0]
    try:
        ip = ipaddress.ip_address(v)
    except ValueError:
        return None
    return getattr(ip, "ipv4_mapped", None) or ip


def _peer(request):
    try:
        return _norm(request.client.host if getattr(request, "client", None) else "")
    except Exception:  # noqa: BLE001
        return None


def clean_proxies(value) -> list[str]:
    """管理員填的反向代理清單 → 去重的 IP / CIDR；格式不對或涵蓋所有位址丟 ValueError（訊息給畫面用）。"""
    if isinstance(value, str):
        value = value.replace(",", "\n").splitlines()
    out: list[str] = []
    for raw in value or []:
        p = str(raw or "").strip()
        if not p:
            continue
        try:
            net = ipaddress.ip_network(p, strict=False)
        except ValueError:
            raise ValueError(f"「{p[:60]}」不是合法的 IP 或 CIDR") from None
        if net.prefixlen == 0 or p in ("0.0.0.0", "::"):
            raise ValueError(f"「{p[:60]}」會信任所有來源，等於關閉防偽造保護，不允許")
        if p not in out:
            out.append(p)
    if len(out) > 50:
        raise ValueError("反向代理最多 50 筆")
    return out


def _site_hosts() -> tuple:
    """管理員填過的本站網址裡的主機名稱（回連網址、站台網址、SSO 的對外網址）。"""
    urls = []
    try:
        from . import office_editor
        urls.append(office_editor.get().get("wopi_base"))
    except Exception:  # noqa: BLE001
        pass
    try:
        from . import notify_settings
        urls.append(notify_settings.get().get("site_url"))
    except Exception:  # noqa: BLE001
        pass
    try:
        from . import sso_settings
        urls.append(sso_settings.get().get("base_url"))
    except Exception:  # noqa: BLE001
        pass
    hosts = set()
    for u in urls:
        try:
            h = (urlsplit(str(u or "").strip()).hostname or "").lower()
        except ValueError:
            continue
        if h:
            hosts.add(h)
    return tuple(sorted(hosts))


def _resolve(hosts: Iterable[str]) -> frozenset:
    out = set()
    for h in hosts:
        try:
            for info in socket.getaddrinfo(h, None, type=socket.SOCK_STREAM):
                ip = _norm(str(info[4][0]).split("%", 1)[0])
                if ip is not None and not ip.is_unspecified:
                    out.add(ip)
        except (OSError, UnicodeError):
            log.info("解析本站網址的主機名稱失敗，反向代理要由管理員填寫")
    return frozenset(out)


def _refresh(hosts: tuple) -> None:
    global _auto_ips, _auto_at, _auto_key, _auto_busy
    try:
        ips = _resolve(hosts)
        with _auto_lock:
            if ips or not hosts or hosts != _auto_key:   # 一時解析不到：沿用上一次的
                _auto_ips = ips
            _auto_at, _auto_key = time.monotonic(), hosts
    finally:
        with _auto_lock:
            _auto_busy = False


def auto_proxies(*, wait: float = 0.0) -> frozenset:
    """本站網址指到的位址。查 DNS 在背景做，不擋請求；`wait` 是還沒查過時最多等幾秒。"""
    global _auto_busy
    hosts = _site_hosts()
    th = None
    with _auto_lock:
        stale = hosts != _auto_key or time.monotonic() - _auto_at > _AUTO_TTL or not _auto_at
        if stale and not _auto_busy:
            _auto_busy = True
            th = threading.Thread(target=_refresh, args=(hosts,), daemon=True, name="site-proxy-dns")
            th.start()
    if th is not None and wait > 0:
        th.join(wait)
    with _auto_lock:
        return _auto_ips if _auto_key == hosts else frozenset()


def _configured() -> list[str]:
    try:
        from . import auth_settings
        s = auth_settings.get()
        out = list(s.get("trusted_proxies") or [])
        px = s.get("proxy_sso") or {}
        if px.get("enabled"):
            out += list(px.get("trusted_proxies") or [])
        return out
    except Exception:  # noqa: BLE001 —— 讀不到就只信本機
        return []


def _is_proxy(ip, nets: list, auto: frozenset) -> bool:
    if ip is None:
        return False
    return ip.is_loopback or ip in auto or any(ip in n for n in nets if n.version == ip.version)


def _trust(wait: float) -> tuple[list, frozenset]:
    nets = []
    for p in _configured():
        try:
            nets.append(ipaddress.ip_network(str(p).strip(), strict=False))
        except ValueError:
            continue
    return nets, auto_proxies(wait=wait)


def _xff(request) -> list[str]:
    try:
        vals = (request.headers.getlist("X-Forwarded-For") if hasattr(request.headers, "getlist")
                else [request.headers.get("X-Forwarded-For", "") or ""])
    except Exception:  # noqa: BLE001
        return []
    return [p.strip() for v in vals for p in v.split(",") if p.strip()][-50:]


def _resolve_client(request, wait: float) -> tuple[Optional[object], bool]:
    """（來源 IP, 連線是不是來自受信任的代理）。"""
    peer = _peer(request)
    nets, auto = _trust(wait)
    if not _is_proxy(peer, nets, auto):
        return peer, False
    # 從右往左：每一層代理都把「連到它的那個位址」加在最後，第一個不是代理的就是用戶端。
    # 用戶端自己先帶的假值一定在更左邊，走不到。
    cur = peer
    for part in reversed(_xff(request)):
        ip = _norm(part)
        if ip is None:
            break
        cur = ip
        if not _is_proxy(ip, nets, auto):
            break
    return cur, True


def trusted_client_ip(request, *, wait: float = 0.0) -> str:
    """判斷權限（允許清單、限流、票證綁定）用的來源 IP。認不出來回空字串。"""
    ip, _ = _resolve_client(request, wait)
    return str(ip) if ip is not None else ""


def throttle_keys(request) -> tuple[str, ...]:
    """登入失敗次數記在哪些來源上。第一個用一般門檻，其餘是比較寬的總量（`auth_local.PEER_FACTOR` 倍）。

    連線來自沒設定的代理、又帶著轉送標頭時分不出真假：記成「連線來源>宣稱的來源」，偽造別人的
    位址不會把別人鎖住；另外對連線來源記總量，一直換假位址也會被擋。"""
    ip, via_proxy = _resolve_client(request, 0.0)
    base = str(ip) if ip is not None else (
        (request.client.host if getattr(request, "client", None) else "") or "")[:64]
    if via_proxy:
        return (base,)
    parts = _xff(request)
    if not parts:
        return (base,)
    return (f"{base}>{parts[0][:64]}", base)


def proxy_view(request) -> dict:
    """設定頁顯示用：這次連線來自哪裡、認不認得、自動認得哪些。"""
    ip, via = _resolve_client(request, 0.0)
    return {"peer": str(_peer(request) or ""), "peer_trusted": via, "client": str(ip or ""),
            "forwarded": bool(_xff(request)), "auto": sorted(str(i) for i in auto_proxies())}


def reset_for_tests() -> None:
    global _auto_ips, _auto_at, _auto_key, _auto_busy
    with _auto_lock:
        _auto_ips, _auto_at, _auto_key, _auto_busy = frozenset(), 0.0, (), False
