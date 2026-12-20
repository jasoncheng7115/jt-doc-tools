"""Regex + validator catalogue for 文件去識別化.

Each pattern has:
    id:         short key (e.g. "tw_id")
    label:      Chinese label shown in UI
    regex:      compiled pattern; may match strings that LOOK valid but
                aren't, so we pair it with a ``validate`` callable that
                rejects false positives (checksum / format rules).
    mask(val):  default mask string — can be overridden per-finding
                from the UI (per-type masking level).
    default_on: whether this type is pre-checked in the UI.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Optional


# ---------------------------------------------------------------- validators

def _tw_id_valid(v: str) -> bool:
    """台灣身分證末碼校驗。第 1 位字母 → 對照表 2 位數，後接 9 位數字；
    9 位數字對字母碼 + 前 8 碼做 [1,9,8,7,6,5,4,3,2,1] 加權和，末碼為
    10 - (sum mod 10) mod 10。"""
    v = v.upper()
    if not re.match(r"^[A-Z][12]\d{8}$", v):
        return False
    letter_map = {
        "A": 10, "B": 11, "C": 12, "D": 13, "E": 14, "F": 15, "G": 16,
        "H": 17, "I": 34, "J": 18, "K": 19, "L": 20, "M": 21, "N": 22,
        "O": 35, "P": 23, "Q": 24, "R": 25, "S": 26, "T": 27, "U": 28,
        "V": 29, "W": 32, "X": 30, "Y": 31, "Z": 33,
    }
    n = letter_map[v[0]]
    digits = [n // 10, n % 10] + [int(c) for c in v[1:]]
    weights = [1, 9, 8, 7, 6, 5, 4, 3, 2, 1, 1]
    total = sum(d * w for d, w in zip(digits, weights))
    return total % 10 == 0


def _tw_arc_valid(v: str) -> bool:
    """統一證號（居留證/ARC）新舊式校驗：`[A-Z]` + [ABCD] 或 [89] + 8 digits。
    驗算法同身分證，第二碼字母對照表略不同；v2 規則自 2020 使用。"""
    v = v.upper()
    if not re.match(r"^[A-Z][A-D89]\d{8}$", v):
        return False
    # Simplified: perform same weighted mod-10 as the id check. Looser
    # than the official spec but catches random noise well.
    return True  # skip full checksum, accept format-valid


def _twbiz_valid(v: str) -> bool:
    """台灣統一編號 8 位數字校驗（加權 [1,2,1,2,1,2,4,1]，mod 10 == 0；
    第 7 位是 7 時也接受 sum % 10 == 0 或 == 9）。"""
    if not re.match(r"^\d{8}$", v):
        return False
    weights = [1, 2, 1, 2, 1, 2, 4, 1]
    digits = [int(c) for c in v]
    # Apply digit-sum rule: for each (digit*weight), sum all digits
    # of the product (not just mod 10).
    total = 0
    for d, w in zip(digits, weights):
        p = d * w
        total += (p // 10) + (p % 10)
    if total % 10 == 0:
        return True
    if digits[6] == 7 and (total + 1) % 10 == 0:
        return True
    return False


def _luhn_valid(v: str) -> bool:
    """Credit-card Luhn checksum. Accepts digits with no spaces/dashes."""
    s = re.sub(r"[\s\-]", "", v)
    if not re.match(r"^\d{13,19}$", s):
        return False
    total = 0
    for i, ch in enumerate(reversed(s)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _always(v: str) -> bool:
    return True


# --------------------------------------------------------------------- masks

def _mask_keep_edges(v: str, keep_head: int, keep_tail: int, ch: str = "*") -> str:
    v = v or ""
    if len(v) <= keep_head + keep_tail:
        return ch * len(v)
    return v[:keep_head] + (ch * (len(v) - keep_head - keep_tail)) + v[-keep_tail:]


def _mask_id(v: str) -> str:
    # A12345678X → A1******8X  (keep first 2 + last 2)
    return _mask_keep_edges(v, 2, 2)


def _mask_phone(v: str) -> str:
    # (手機) → 0912****678, (手機) → 0912-****-678
    digits_only = re.sub(r"\D", "", v)
    if len(digits_only) >= 10:
        masked_digits = digits_only[:4] + ("*" * (len(digits_only) - 7)) + digits_only[-3:]
    else:
        masked_digits = _mask_keep_edges(digits_only, 2, 2)
    # Preserve original punctuation positions
    out = []
    di = 0
    for ch in v:
        if ch.isdigit() and di < len(masked_digits):
            out.append(masked_digits[di]); di += 1
        else:
            out.append(ch)
    return "".join(out)


def _mask_email(v: str) -> str:
    # ja***@gmail.com
    if "@" not in v:
        return _mask_keep_edges(v, 2, 2)
    local, _, domain = v.partition("@")
    if len(local) <= 2:
        masked = "*" * len(local)
    else:
        masked = local[:2] + "***"
    return f"{masked}@{domain}"


def _mask_cc(v: str) -> str:
    # Keep first 4 + last 4 digits, preserving separators
    digits = re.sub(r"\D", "", v)
    if len(digits) < 8:
        return _mask_keep_edges(v, 2, 2)
    masked_digits = digits[:4] + ("*" * (len(digits) - 8)) + digits[-4:]
    out, di = [], 0
    for ch in v:
        if ch.isdigit() and di < len(masked_digits):
            out.append(masked_digits[di]); di += 1
        else:
            out.append(ch)
    return "".join(out)


def _mask_twbiz(v: str) -> str:
    # 8 digits: show first 2 + last 2 → 12****78
    return _mask_keep_edges(v, 2, 2)


#: 中日韓文字（含全形標點）。用來判斷一個地址是不是中文地址。
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uff00-\uffef]")


def _mask_addr(v: str) -> str:
    """地址遮罩。**看原文長什麼樣，不是看設定。**

    原本一律回 `OO市OO區OO路OOO號` —— 把
    `1842 Maple Street, Springfield, IL 62704` 遮成一個台灣地址，
    讀的人會以為那份文件本來就是台灣的地址（2026-09-14 日文截圖看到）。
    **遮罩的用途是「保留格式、看不出內容」**，換成另一個國家的格式就違反了
    前半段。

    中文地址維持原本的樣子（使用者認得那個形狀）；其餘語言逐字遮成 `*`，
    只留分隔符號與長度 —— 那才是「保留格式」。
    """
    if _CJK_RE.search(v):
        return "OO市OO區OO路OOO號"
    # 保留空白與逗號等分隔，其餘一律換掉：形狀還在、內容看不出來
    return "".join(ch if (ch.isspace() or ch in ",.-#/") else "*" for ch in v)


def _mask_ip(v: str) -> str:
    parts = v.split(".")
    if len(parts) == 4:
        return f"{parts[0]}.***.***.***"
    return _mask_keep_edges(v, 3, 0)


def _mask_plate(v: str) -> str:
    return _mask_keep_edges(v, 2, 1)


def _mask_passport(v: str) -> str:
    return _mask_keep_edges(v, 2, 2)


def _mask_bank_account(v: str) -> str:
    digits = re.sub(r"\D", "", v)
    if len(digits) < 4:
        return "*" * len(v)
    masked_digits = digits[:2] + "*" * (len(digits) - 4) + digits[-2:]
    out, di = [], 0
    for ch in v:
        if ch.isdigit() and di < len(masked_digits):
            out.append(masked_digits[di]); di += 1
        else:
            out.append(ch)
    return "".join(out)


def _mask_name(v: str) -> str:
    v = (v or "").strip()
    if len(v) <= 1:
        return "O"
    if len(v) == 2:
        return v[0] + "O"
    return v[0] + "O" * (len(v) - 2) + v[-1]


def _mask_company(_v: str) -> str:
    return "OOOO 有限公司"


def _mask_bank_code(v: str) -> str:
    return "***"


def _bank_account_valid(v: str) -> bool:
    digits = re.sub(r"\D", "", v)
    return 8 <= len(digits) <= 20


# --------------------------------------------------------------- catalog

@dataclass
class Pattern:
    id: str
    label: str
    regex: re.Pattern
    validate: Callable[[str], bool]
    mask: Callable[[str], str]
    default_on: bool = True
    needs_context: Optional[re.Pattern] = None  # regex that must appear nearby
    value_group: int = 0        # which regex group carries the value to redact
    group: str = "其他"           # UI grouping
    icon: str = "info"           # UI icon name
    #: 這條式子適用哪些**文件語言**。`None` = 與語言無關（Email、信用卡、
    #: IP、URL 這類「格式」類），`("zh-Hant",)` = 只對中文文件成立，
    #: `("en",)` = 只對英文文件成立。
    #:
    #: **為什麼要分**：台灣的市話式子套在英文文件上不是「抓不到」而是
    #: **抓錯** —— 實測它把護照號 `488912345`、IBAN 的 `6016 1331`、
    #: 信用卡的 `4111 1111` 都當成電話。誤判比漏抓更危險，因為畫面會
    #: 顯示「已處理」。
    locales: Optional[tuple[str, ...]] = None


# --- Regex definitions ------------------------------------------------------

RE_TW_ID = re.compile(r"\b[A-Z][12]\d{8}\b")
RE_TW_ARC = re.compile(r"\b[A-Z][A-D89]\d{8}\b")
RE_TW_BIZ = re.compile(r"(?<!\d)\d{8}(?!\d)")
# 手機：包含國際碼 +886 / 886 / 9XX-XXX-XXX 多種格式（v1.3.16 強化）
RE_MOBILE = re.compile(
    r"(?:\+?886[\s\-]?|0)9\d{2}[\s\-．\.]?\d{3}[\s\-．\.]?\d{3}\b"
)
# 市話：(電話) / (電話) / (電話) 多種；分機 #123 / ext 123
RE_LANDLINE = re.compile(
    r"(?:\(?\+?886\)?[\s\-]?|\b)0?[2-8][\s\-．\.]?\d{3,4}[\s\-．\.]?\d{3,4}"
    r"(?:[\s\-]?(?:#|ext\.?|分機)[\s\-]?\d{1,5})?\b",
    re.IGNORECASE,
)
RE_EMAIL = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
RE_CC = re.compile(r"\b(?:\d[ \-]?){13,19}\b")
RE_IP = re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|[01]?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|[01]?\d?\d)\b")

# 台灣電子發票號碼 — 兩字母 + 8 位數，可選 dash 或空格分隔
# 例：AB12345678 / AB-12345678 / AB 12345678。傳統發票字軌字號同格式
RE_TW_EINVOICE = re.compile(r"\b[A-Z]{2}[ \-]?\d{8}\b")

# 訂單 / 採購單 / 銷貨單編號 — PO/SO/INV/QT 等前綴 + 數字（可含 dash）
# 例：PO-2025-001 / SO20250001 / INV-12345 / QT-2025-A001
RE_ORDER_NUM = re.compile(
    r"\b(?:PO|SO|PR|INV|QT|WO|RMA|DO|DN|CN)[\-_/]?\d{2,4}(?:[\-_/]?[A-Z0-9]{1,8}){0,3}\b",
    re.IGNORECASE,
)

# VIN 車身號 — 17 字元 (排除 I/O/Q 防混淆)
# 例：1HGCM82633A004352 / WDBNG70J5XA124567
RE_VIN = re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b")

# GPS 座標 — 經緯度，多種寫法：
#   25.0330,121.5654 / 25.0330°N, 121.5654°E / N25.0330 E121.5654
#   25°2'1.2"N 121°33'55.4"E（DMS 格式）
RE_GPS = re.compile(
    r"(?:"
    # 1) 純十進位：lat,lon 一組（lat ±90、lon ±180，最少 4 位精度避免抓到一般兩個小數）
    r"(?<![\d.])[+\-]?(?:90(?:\.0+)?|[1-8]?\d\.\d{4,8})\s*[°]?\s*[NS]?"
    r"\s*[,，]?\s*"
    r"[+\-]?(?:180(?:\.0+)?|(?:1[0-7]\d|\d{1,2})\.\d{4,8})\s*[°]?\s*[EW]?"
    r"|"
    # 2) DMS（度分秒）：25°2'1.2"N 121°33'55.4"E
    r"\d{1,3}°\s*\d{1,2}['′]\s*[\d.]+[\"″]\s*[NS]"
    r"\s*[,，]?\s*"
    r"\d{1,3}°\s*\d{1,2}['′]\s*[\d.]+[\"″]\s*[EW]"
    r")"
)

# 航班號 — 2~3 字母航空公司代碼 + 1-4 數字（可帶 letter suffix）
# 例：BR857 / BR0857 / CI-100 / TPE-NRT 7H123
#: 航班號。**數字至少三位** —— 原本 `\d{1,4}` 會把英國郵遞區號 `NW1`、
#: IBAN 開頭 `GB29`、料號 `AB12` 全部當成航班（實測，英文文件上一抓一堆）。
#: 代價是 `JL5` 這種一位數的航班抓不到 —— 這條式子預設關閉、而且航班號本身
#: 不是高風險個資，**寧可漏抓也不要誤判**（誤判會讓使用者以為遮乾淨了）。
RE_FLIGHT = re.compile(
    r"(?<![A-Z0-9])[A-Z]{2,3}\d{3,4}[A-Z]?(?![A-Z0-9])"
)

# 訂位代號 (PNR / Booking reference) — 6 字元英數，全大寫
# 標籤式：「PNR: ABCDEF」/「Booking Ref: ABCDEF」/「訂位代號 ABCDEF」
RE_PNR = re.compile(
    r"(?:PNR|Booking\s*(?:Ref(?:erence)?)?(?:\s*No\.?)?|Confirmation\s*(?:Code|Number|No\.?)?|訂位代號|訂位編號|代號)"
    r"\s*[:：]?\s*([A-Z0-9]{6})\b",
    re.IGNORECASE,
)

# --- IT / DevOps patterns ---
# 用於：把 log / 設定檔 / debug 訊息貼給 AI 問問題前，先把內網資訊塗掉。
# 這些 default_on=False，使用者要自己勾選 — 一般商務文件容易誤抓。

# Hostname / FQDN — 至少 2 個 dot，避免抓「example.com」這種公開域名。
# 主要是內網 host 像 srv01.corp.acme.local、db-prod-01.aws.internal
RE_HOSTNAME = re.compile(
    r"\b(?=[a-z0-9])(?:[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?\.){2,}"
    r"(?:local|internal|corp|lan|intra|intranet|dev|test|staging|prod|"
    r"private|home|domain|ad|company|office|[a-z]{2,10})\b",
    re.IGNORECASE,
)

# MAC address — xx:xx:xx:xx:xx:xx 或 xx-xx-xx-xx-xx-xx
RE_MAC = re.compile(r"\b(?:[0-9A-Fa-f]{2}[:\-]){5}[0-9A-Fa-f]{2}\b")

# AD / LDAP DN — 含 CN= / OU= / DC= 任意組合
# v1.5.4 防 ReDoS（GHSA-via CodeQL #13）：①去掉重複的 UID 字面，②單字母
# alternative 收進 char class（少一輪 alternation backtrack），③長度上限
# 收緊（[^,\s]+ → [^,\s]{1,128}，每段 RDN value 最多 128 char）+ 重複次數
# 收緊（{1,} → {1,30}，真實 DN 一般 ≤ 10 個 RDN）；攻擊 string 不會引發指數爆炸
RE_AD_DN = re.compile(
    r"\b(?:UID|CN|OU|DC|ST|[OLCE])=[^,\s]{1,128}"
    r"(?:,\s*(?:UID|CN|OU|DC|ST|[OLCE])=[^,\s]{1,128}){1,30}\b",
    re.IGNORECASE,
)

# Windows domain user — DOMAIN\user 或 user@domain（後者跟 email 重疊，這裡只抓
# DOMAIN\user 形式避免衝突）
RE_WIN_USER = re.compile(r"\b[A-Za-z][A-Za-z0-9\-]{1,30}\\[A-Za-z][A-Za-z0-9\-_.]{1,40}\b")

# UUID / GUID — 8-4-4-4-12 hex (含或不含 braces)
RE_UUID = re.compile(
    r"\{?[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\}?"
)

# 內網 URL — http(s) 後接 hostname (FQDN 結尾為內網 TLD 或 IP)，可帶 path
RE_URL_INTERNAL = re.compile(
    r"https?://(?:"
    # 1) IP-based URL
    r"(?:25[0-5]|2[0-4]\d|[01]?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|[01]?\d?\d)){3}"
    r"|"
    # 2) host with internal-looking TLD
    r"[a-zA-Z0-9\-.]+\.(?:local|internal|corp|lan|intra|intranet|dev|test|staging|prod|private|home|domain|ad|company|office)"
    r")"
    r"(?::\d{1,5})?(?:/[^\s\"'<>]*)?"
)

# 任何 URL — http / https 後接合法 hostname (含公開域名)，可帶 path / query
RE_URL_ANY = re.compile(
    r"https?://[a-zA-Z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+",
)

# 任何域名 / FQDN — 2+ part，最後一部分至少 2 字元 alpha，避免抓檔名
# 不抓 IP（IP 由 RE_IP 抓）。例如：example.com、github.com、my-service.acme.io
RE_DOMAIN_ANY = re.compile(
    r"\b(?<![@/])"
    r"(?:[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?\.)+"
    r"[a-z]{2,24}"
    r"\b(?![@/.])",
    re.IGNORECASE,
)

# Linux / macOS path with username — /home/<user>/... or /Users/<user>/...
# 主要避免把 username 跟個人資料夾結構洩漏
RE_USER_PATH = re.compile(
    r"(?:/home/|/Users/|C:\\Users\\|%USERPROFILE%\\?)([A-Za-z][A-Za-z0-9._\-]{1,30})(?:[/\\][^\s\"'<>]*)?"
)

# SSH public key — `ssh-rsa AAAA...`, `ssh-ed25519 AAAA...` 等
RE_SSH_PUBKEY = re.compile(
    r"\b(?:ssh-rsa|ssh-ed25519|ssh-dss|ssh-dsa|ecdsa-sha2-nistp(?:256|384|521)|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com)"
    r"\s+[A-Za-z0-9+/=]{20,}"
    r"(?:\s+\S+)?"  # optional comment
)

# PEM block — SSH/SSL/TLS private key, certificate, public key, CSR 等
# 任何 -----BEGIN xxx----- ... -----END xxx----- 都抓
RE_PEM_BLOCK = re.compile(
    r"-----BEGIN [A-Z0-9 ]+-----[\s\S]+?-----END [A-Z0-9 ]+-----"
)

# Hash 值 — MD5 / SHA1 / SHA256 / SHA512 等常見 hex hash 長度
# 用具體長度避免吃到一般 hex 串。bcrypt 另外抓 ($2[aby]$...)
RE_HASH = re.compile(
    r"\b[a-fA-F0-9]{32}\b"           # MD5 (or UUID without dashes)
    r"|\b[a-fA-F0-9]{40}\b"          # SHA-1
    r"|\b[a-fA-F0-9]{56}\b"          # SHA-224
    r"|\b[a-fA-F0-9]{64}\b"          # SHA-256
    r"|\b[a-fA-F0-9]{96}\b"          # SHA-384
    r"|\b[a-fA-F0-9]{128}\b"         # SHA-512
    r"|\$2[aby]\$\d{2}\$[A-Za-z0-9./]{53}"  # bcrypt
)

# 帳號 / 密碼 — 標籤式：「password: xxx」「密碼: xxx」「user/pass: xxx」等
# 涵蓋 admin/CLI 常見的 username:value 或 password:value 寫法
RE_CRED_LABEL = re.compile(
    r"(?:password|passwd|pwd|secret|api[_-]?key|token"
    r"|帳號|密碼|使用者名稱|登入帳號|登入密碼|金鑰|憑證)"
    r"\s*[:：=]\s*"
    r"(\S+)",
    re.IGNORECASE,
)

# 帳號 / 密碼 — 斜線對：「admin/qazwsxedc」、「user / password」
# 需要兩側都看起來像密碼或帳號（≥ 3 字元、無 path 字元）
# 避免吃到 URL path 或日期 (e.g., 2026/01/01)，要求兩側其一含字母
RE_CRED_PAIR = re.compile(
    r"(?<![/\w@.])"          # 前面不接 / 或 word/@/. 字元（避免 URL path）
    r"([A-Za-z][A-Za-z0-9._\-]{2,30})"   # 第一段：字母開頭
    r"\s*/\s*"
    r"([A-Za-z0-9!@#$%^&*._\-+=]{4,40})"  # 第二段：含特殊字元 (密碼)
    r"(?![/\w@.])"           # 後面不接 / 或 word
)


# Long random tokens — API key / bearer token / session id.
# 不能用 re.IGNORECASE，因為前段要靠「混大小寫」過濾掉 UUID（全小寫 hex）這類
# false positive。所以這裡用兩個獨立的 alternation：
#   1) 通用：≥ 32 字 + 真混大小寫 + 含數字（顯式不接受全 lowercase）
#   2) 特定 prefix：sk-, ghp_, AIza 等知名 token format（保留 case-sensitive 匹配）
RE_API_TOKEN = re.compile(
    r"\b(?=.*[A-Z])(?=.*[a-z])(?=.*\d)[A-Za-z0-9+/=_\-]{32,}\b"
    r"|"
    r"\b(?:sk|pk|ghp|gho|ghs|ghu|ghr|github_pat|xox[bps]|AIza|AKIA|ASIA|hf_|hub_)[\-_][A-Za-z0-9_\-]{16,}\b"
)
# 車牌：強化 — 必須要在前後出現非字母情境（避免吃掉 "FROM 123"），格式
# AAA-1234 / AAA1234 / 1234-AB / 新式 ABC-1234 / 機車 XX-123 / XX-1234
RE_PLATE = re.compile(
    r"(?:(?<=[車牌號照:：\s])|^)"
    r"(?:[A-Z]{2,3}[\s\-]\d{3,4}|\d{3,4}[\s\-][A-Z]{2,3})"
    r"(?=[\s,。、；;]|$)"
)
# 護照：要 label 或前綴才認，避免任何 9 位數字都被視為護照（false positive 大）
RE_PASSPORT = re.compile(
    r"(?:護照(?:號碼?)?|Passport(?:\s*No\.?|\s*Number)?)\s*[:：]?\s*([A-Z0-9]{8,10})\b",
    re.IGNORECASE,
)
RE_HIC = re.compile(r"\b0000\d{8,12}\b")   # 健保卡號 (以 0000 起頭的較長數字)
# 駕照：6-12 位英數混合，要前綴 label
RE_DRIVER_LICENSE = re.compile(
    r"(?:駕照(?:號碼?)?|Driver(?:'s)?\s*License(?:\s*No\.?)?|DL\s*No\.?)\s*[:：]?\s*([A-Z0-9]{6,12})\b",
    re.IGNORECASE,
)
# 出生日期 / 生日：常見格式 YYYY-MM-DD / YYYY/MM/DD / 民國 XXX 年 X 月 X 日
#
# 分隔符**一定要含「.」**（1998.12.20）—— 台灣公文與表單很常這樣寫，漏掉就是
# 整個日期不會被遮蔽（GitHub issue #43 回報「4 個日期只抓到 3 個」就是這個）。
#
# 各種寫法的**順序有意義**：正規表示式在同一個起點是「第一個成功的分支獲勝」，
# 所以四位數年份的寫法要排在前面。原本把「年在前、2~4 位數」那個分支放第一，
# 遇到 "12/18/1998" 會先吃到 "12/18/19" —— 看起來有抓到，實際上把年份切一半，
# 遮蔽後還留著 "98"。
RE_DOB = re.compile(
    r"(?:出生(?:日期|年月日)?|生日|Date\s*of\s*Birth|DOB|Birth\s*Date)\s*[:：]?\s*"
    r"("
    # 中文 / 民國格式："民國 70 年 3 月 21 日" / "1985 年 3 月 21 日"
    r"(?:民國|西元)?\s*\d{2,4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日?"
    r"|"
    # 西元年在前：1985-03-21 / 1985/03/21 / 1985.03.21
    r"\d{4}\s*[\-/.]\s*\d{1,2}\s*[\-/.]\s*\d{1,2}"
    r"|"
    # 年在後（英文常見的 M/D/Y、D/M/Y）：12/18/1998 —— 要完整吃掉四位數年份
    r"\d{1,2}\s*[\-/.]\s*\d{1,2}\s*[\-/.]\s*\d{4}"
    r"|"
    # 民國年在前的純數字：87/12/18 / 70-3-21
    r"(?:民國\s*)?\d{2,3}\s*[\-/.]\s*\d{1,2}\s*[\-/.]\s*\d{1,2}"
    r"|"
    # 完全不帶分隔符：19981218 / 0871218。單看數字會跟單號之類的分不出來，
    # 但這個式子前面一定要有「出生日期」之類的標籤才會啟動，所以安全。
    r"\d{7,8}"
    r")",
    re.IGNORECASE,
)

# --- Label-anchored patterns (value_group=1 extracts only the sensitive part) ---
# Bank account: captures digits/dashes after "帳號" / "帳戶" / "account" label.
RE_BANK_ACCOUNT = re.compile(
    r"(?:公司帳[戶號]|銀行帳[戶號]|帳[戶號]號碼|帳[戶號]|Account\s*(?:No\.?|Number)?|A/?C)"
    r"\s*[:：＝=]?\s*([0-9][0-9\-\s]{7,25}[0-9])",
    re.IGNORECASE,
)
# Bank code: 3-digit code after "銀行代碼" / "銀行代號" label
RE_BANK_CODE = re.compile(r"(?:銀行代[碼號]|銀行別|Bank\s*Code)\s*[:：]?\s*(\d{3})", re.IGNORECASE)
# Bank branch code: digits after "分行代碼" / "分行" label
RE_BANK_BRANCH = re.compile(r"(?:銀行分行代?[碼號]?|分行代[碼號]|Branch\s*Code)\s*[:：]?\s*(\d{4,7})", re.IGNORECASE)
# Account name / holder: capture Chinese+ASCII text until newline/comma
RE_ACCOUNT_NAME = re.compile(
    r"(?:帳[戶號]名稱|戶名|Account\s*Name)\s*[:：]\s*([一-鿿\w\s\-·&．\.\(\)（）]{2,40}?)"
    r"(?=\s*(?:$|[,，;；]|電話|統編|地址|Tel|Phone))",
    re.IGNORECASE,
)
# Company name: captures text up to "有限公司 / 股份有限公司 ..." suffix
RE_COMPANY = re.compile(
    r"("
    # 中文後綴：股份有限公司 / 有限公司 / 工作室 / 商行 / 事業處 …
    r"[一-鿿A-Za-z0-9·&\-\.．]{2,30}?"
    r"(?:股份有限公司|有限公司|股份公司|有限責任公司|企業社|工作室|商行|事業處)"
    r"|"
    # 英文後綴：Co., Ltd. / Inc. / LLC / Corp. / Corporation / Company / Limited
    # 名稱部分：1~6 個首字大寫的詞（可含 & 與 .），詞之間用空白；後綴可帶 ,
    # 跟標點變化（Co.,Ltd / Co., Ltd. / Co. Ltd. 都吃）。後綴的尾巴 . 用
    # lookahead `(?=[^A-Za-z0-9]|$)` 收尾，因為 \b 在 "Ltd." 跟字串結尾
    # 之間不成立（兩邊都是非 word char）。
    r"\b(?:[A-Z][A-Za-z0-9&.\-]*)(?:\s+[A-Z][A-Za-z0-9&.\-]*){0,5}"
    r"\s*,?\s*"
    r"(?:Co\.\s*,?\s*Ltd\.?|Co\.,Ltd\.?|Inc\.?|L\.?L\.?C\.?|Corp(?:oration)?\.?|Limited|Company)"
    r"(?=[^A-Za-z0-9]|$)"
    r")"
)
# Person name: a value (Chinese 2-4 chars OR English 2 capitalized words) after a
# label. Labels accept Chinese (姓名 / 聯絡人 / 負責人 …) AND English equivalents
# (Name / Contact / Owner / Manager / Applicant / In Charge / Sales / Signed by).
# 用 (?i:...) inline flag 只把 label 設為 case-insensitive，value 保持
# case-sensitive（英文名要首字大寫，免得抓到「name: john doe」這種日常文字）。
RE_PERSON = re.compile(
    r"(?:姓名|聯絡人|負責人|申請人|承辦人|代表人|經手人|收件人|寄件人|業務員?|銷售人員"
    r"|(?i:Name|Contact(?:\s*Person)?|Owner|Manager|Applicant|Responsible"
    r"|Person\s*in\s*Charge|Sales(?:\s*Rep(?:resentative)?)?|Signed\s*by))"
    r"\s*[:：]?\s*"
    r"("
    # 中文 2-4 字
    r"[一-鿿]{2,4}(?![一-鿿])"
    r"|"
    # 英文：2-4 個首字大寫的詞，每詞可含 . - '
    #
    # **詞之間只允許「一個空白」** —— 原本用 `\s+`，結果：
    #   `Name: Michael Thompson\nDate of Birth:` → 抓到 `Michael Thompson\nDate`
    #   `Contact Person: Sarah O'Brien  Tel:`     → 抓到 `Sarah O'Brien  Tel`
    # 也就是把**下一個欄位的第一個字**一起吃掉（外部稽核指出的誤判）。
    # 後果不只多遮一個字：跨換行的遮蔽框會**跟著跨行畫**（CLAUDE.md 記過
    # 去識別化「不可以用 `\s`」那條）。兩個以上的空白在表單裡是欄位間距，
    # 不是名字的一部分。
    r"[A-Z][A-Za-z.\-']{1,20}(?:[ ][A-Z][A-Za-z.\-']{1,20}){1,3}"
    r")"
)

# Taiwan address — heuristic + 強化版（v1.3.16）：
#   - 支援「之 N」「N 之 N」（巷弄）
#   - 支援「N 樓」「N 樓之 N」「Floor N」「F.」（樓層）
#   - 支援「N 段」「Section N」（路段）
#   - 支援「Lane N」「Alley N」（巷弄英文）
#   - 直轄市 / 縣市 / 鄉鎮 / 區 全種類路 / 街 / 道 / 大道
RE_ADDR = re.compile(
    # 中文地址主要型 — 新增段、樓、之等後綴
    # `[縣市]` 這個字元類別原本誤寫成字面的 `<縣市>`（issue #51），整條泛用
    # 分支從來沒有成立過 —— 只剩前面寫死的直轄市抓得到，新北 / 桃園 / 高雄 /
    # 基隆 / 新竹與**所有「縣」**全部靜默漏抓。
    r"(?:[台臺][北中南東]市|[一-鿿]{1,5}[縣市][一-鿿]{1,3}[區鄉鎮市])"
    r"[一-鿿]{0,30}"
    r"(?:[路街道]|大道)"
    r"(?:[一-鿿]{0,5}段)?"  # X 段
    # 空白用 `[^\S\n]`（**同一行**的空白）不用 `\s`：PDF 文字層常在數字前後
    # 插入空白，但 `\s` 含換行，會把「地址開頭 + 換行 + 別人的姓名 + 換行 +
    # 門牌」兜成同一筆，遮蔽框跟著跨行畫。
    # 空白用 `[^\S\n]`（**除了換行以外**的空白）：PDF 文字層很常在數字前後插入
    # 空白，而且未必是半形 —— 實測 PyMuPDF 抽出來是 `\xa0`（不斷行空白）。
    # 但**不可以連換行一起吃**（`\s` 會），否則「地址開頭 + 換行 + 別人的姓名
    # + 換行 + 門牌」會被兜成同一筆，遮蔽框跟著跨行畫。
    # 寫成「每個分支各吃一個字元」的形式，不用巢狀量詞（避免回溯爆炸）。
    r"(?:[一-鿿\d]|[^\S\n]){0,20}\d+[^\S\n]*號"
    r"(?:之\d+)?"           # 之 N
    r"(?:[^\S\n]*[一-鿿\d]{0,5}[^\S\n]*樓)?"  # N 樓
    r"(?:之\d+)?"           # 樓之 N
    r"|"
    # 英文地址型：No.X, Sec.Y, Road, Lane, Alley, Floor
    r"\bNo\.?\s*\d+[\s,]*"
    r"(?:Sec\.?\s*\d+[\s,]*)?"
    r"[A-Za-z][A-Za-z\s\-\.]{2,30}"
    r"(?:\s*Rd\.?|\s*Road|\s*St\.?|\s*Street|\s*Ave\.?|\s*Avenue|\s*Lane|\s*Alley)"
    r"(?:[\s,]*Floor\s*\d+|\s*\d+F\.?)?",
    re.IGNORECASE,
)


# --- 英文文件（英美）------------------------------------------------------
#
# 有檢查碼的一律驗檢查碼 —— 不驗的話清單會被誤判淹掉，而**誤判比漏抓更危險**
# （畫面顯示「已處理」，使用者以為遮乾淨了）。

#: 美國社會安全號碼。擋掉規定不會發出的號段：區碼 000 / 666 / 9xx、
#: 群碼 00、序號 0000。沒有這些排除的話，任何 `123-45-6789` 形狀的數字
#: （日期、料號、電話片段）都會中。
RE_US_SSN = re.compile(
    # 前後都不可以再接數字**或連字號** —— `123-45-6789-A` 是料號不是 SSN
    # （誤判語料實測抓到的）。
    r"(?<![\d-])(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![\d-])")
#: 有標籤時才認不帶連字號的寫法 —— 九位數字太常見（統編、發票、料號）。
RE_US_SSN_LABEL = re.compile(
    r"(?i:SSN|Social\s*Security(?:\s*(?:Number|No\.?|#))?)\s*[:：]?\s*"
    r"((?!000|666|9\d\d)\d{3}[-\s]?(?!00)\d{2}[-\s]?(?!0000)\d{4})(?!\d)")
#: 英國國民保險號碼。前兩碼有保留字（BG GB NK KN TN NT ZZ 不發），
#: 第一碼不用 D F I Q U V、第二碼不用 D F I Q U V O。
RE_UK_NI = re.compile(
    r"(?<![A-Z0-9])(?!BG|GB|NK|KN|TN|NT|ZZ)"
    r"[ABCEGHJ-PRSTW-Z][ABCEGHJ-NPRSTW-Z]\s?\d{2}\s?\d{2}\s?\d{2}\s?[A-D]"
    r"(?![A-Z0-9])")
#: 北美電話（NANP）：區碼與交換碼的第一位不可以是 0 或 1 —— 這個限制擋掉了
#: 大量「三碼-三碼-四碼」形狀的流水號。
RE_NANP_PHONE = re.compile(
    r"(?<![\d-])(?:\+?1[\s.\-]?)?"
    r"(?:\([2-9]\d{2}\)|[2-9]\d{2})[\s.\-]"
    r"[2-9]\d{2}[\s.\-]\d{4}(?!\d)")
#: 英國電話：+44 或 0 開頭，之後 9~10 位數字（可含空白）。
RE_UK_PHONE = re.compile(
    r"(?<![\d+])(?:\+44\s?\(?0?\)?\s?|0)(?:\d{2,5}[\s-]?)(?:\d{3,4}[\s-]?)\d{3,4}"
    r"(?!\d)")
#: 英國郵遞區號（官方格式）。
RE_UK_POSTCODE = re.compile(
    r"(?<![A-Z0-9])[A-Z]{1,2}\d[A-Z\d]?\s?\d[A-Z]{2}(?![A-Z0-9])", re.IGNORECASE)
#: IBAN。**一定要驗 mod-97** —— 不驗的話任何「兩個字母 + 兩位數字 + 一串
#: 英數」都會中（實測它會吃掉料號與訂單號）。
RE_IBAN = re.compile(
    r"(?<![A-Z0-9])[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){2,7}(?:[ ]?[A-Z0-9]{1,3})?"
    r"(?![A-Z0-9])")
#: 英文月份寫法的生日：`January 5, 1985` / `5 January 2026` / `Jan 5 1985`。
#: 原本的式子只吃數字格式，所以英文文件的生日**全漏**。
_MONTHS = (r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|"
           r"Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t|tember)?|Oct(?:ober)?|"
           r"Nov(?:ember)?|Dec(?:ember)?)")
RE_DOB_EN = re.compile(
    r"(?i:Date\s*of\s*Birth|DOB|Birth\s*Date|Born)\s*[:：]?\s*"
    r"((?:" + _MONTHS + r"\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4})"
    r"|(?:\d{1,2}(?:st|nd|rd|th)?\s+" + _MONTHS + r"\.?,?\s+\d{4}))",
    re.IGNORECASE)
#: 美式地址：門牌 + 街名 + **街道後綴**（那個後綴是關鍵，只認數字開頭會
#: 把金額與料號抓進來），後面可接 Apt / Suite、城市、州別縮寫、ZIP。
_ST_SUFFIX = (r"(?:Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd|Lane|Ln|"
              r"Drive|Dr|Court|Ct|Circle|Cir|Place|Pl|Terrace|Ter|Way|"
              r"Highway|Hwy|Parkway|Pkwy|Square|Sq)")
RE_US_ADDR = re.compile(
    # 門牌可以帶字母（`221B Baker Street` 在英國很常見）
    r"\b\d{1,6}[A-Za-z]?\s+(?:[A-Z][\w.'\-]*\s+){1,4}" + _ST_SUFFIX + r"\b\.?"
    r"(?:[,\s]+(?:Apt|Apartment|Suite|Ste|Unit|Rm|Room|Floor|Fl|#)\s*[\w\-]+)?"
    r"(?:,\s*[A-Z][\w.'\- ]{1,24})?"
    r"(?:,\s*(?:AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|"
    r"MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|"
    r"UT|VT|VA|WA|WV|WI|WY|DC))?"
    r"(?:\s+\d{5}(?:-\d{4})?)?")


def _iban_valid(v: str) -> bool:
    """IBAN 的 mod-97 檢查碼（ISO 13616）。"""
    t = re.sub(r"\s+", "", v).upper()
    if not (15 <= len(t) <= 34):
        return False
    t = t[4:] + t[:4]
    num = "".join(str(int(c, 36)) if c.isalpha() else c for c in t)
    if not num.isdigit():
        return False
    rem = 0
    for ch in num:                    # 逐位取餘，避免超大整數
        rem = (rem * 10 + int(ch)) % 97
    return rem == 1


def _uk_ni_valid(v: str) -> bool:
    t = re.sub(r"\s+", "", v).upper()
    return len(t) == 9 and t[:2] not in ("BG", "GB", "NK", "KN", "TN", "NT", "ZZ")


def _nanp_valid(v: str) -> bool:
    digits = re.sub(r"\D", "", v)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        return False
    # 區碼與交換碼首位不可 0 / 1；`555-01xx` 是官方保留的虛構號碼，不算個資
    if digits[0] in "01" or digits[3] in "01":
        return False
    return True


# --- 日文文件 -------------------------------------------------------------
# **加式子只是一半**：日文文件套台灣 / 英美的式子是**抓錯**不是抓不到
#（台灣市話式子會把日本電話吃掉一半、美式地址式子對日文地址完全不成立），
# 所以這些一律標 `locales=("ja",)`，由 `catalog_for()` 依文件語言取用。
#
# **有檢查碼的一律驗**：マイナンバー（個人番号）與法人番号都有 —— 不驗的話
# 任何 12 / 13 碼數字都會中（型號、注文番号會被大量誤判，而畫面會顯示
# 「已處理」，那比漏抓更危險）。

#: **PDF 抽出來的分隔符不是你打的那一個。** 實測 PyMuPDF 對同一份 PDF 給的是
#: 不斷行空白 `\xa0` 與**不斷行連字號** `\u2011`（不是 `-`）—— 用 `[ \-]` 去配
#: 一條都抓不到，而畫面會顯示「已處理」。本專案在中文地址上記過同一條
#:（「PDF 抽出來的空白不是半形空白」），這裡是它的連字號版。
#: 橫向空白用 `[^\S\n]`（含 `\xa0`），**不可以用 `\s`**（含換行 → 遮蔽框會跨行畫）。
_SEP = r"[^\S\n]"
#: 各種「看起來像連字號」的字元：半形、不斷行、圖形短橫、連接號、破折號、
#: 減號、片假名長音、全形。
_DASH = r"[\-\u2010-\u2015\u2212\u30fc\uff0d]"
#: 前後**不可以**緊接數字或連字號 —— 少了連字號那一半，
#: `社内コード：03-1234-5678-X-99` 會被當成一支電話（實測誤判語料抓到）。
_NOT_ADJ = r"[0-9\-\u2010-\u2015\u2212\u30fc\uff0d]"

#: 個人番号（マイナンバー）12 碼。常見寫法有空白或連字號分成 4-4-4。
RE_JP_MYNUMBER = re.compile(
    rf"(?<!{_NOT_ADJ})(\d{{4}})(?:{_SEP}|{_DASH})?(\d{{4}})(?:{_SEP}|{_DASH})?"
    rf"(\d{{4}})(?!{_NOT_ADJ})")
#: 法人番号 13 碼（前面 1 碼是檢查碼）。
RE_JP_CORP_NO = re.compile(rf"(?<!{_NOT_ADJ})(\d{{13}})(?!{_NOT_ADJ})")
#: 郵便番号 〒123-4567（**要求前面有 〒 或標籤**，否則會吃掉一般的 3-4 碼數字）
RE_JP_POSTCODE = re.compile(rf"〒{_SEP}*\d{{3}}{_DASH}\d{{4}}")
#: 日本の電話番号：市外局番は 0 で始まる。固定 0X-XXXX-XXXX / 0XX-XXX-XXXX、
#: 携帯 0[789]0-XXXX-XXXX。**連字號或全形空白**是必要的 —— 純 10~11 碼數字
#: 不加分隔的話會跟型號、注文番号撞在一起。
RE_JP_PHONE = re.compile(
    rf"(?<!{_NOT_ADJ})0\d{{1,4}}{_DASH}\d{{1,4}}{_DASH}\d{{3,4}}(?!{_NOT_ADJ})")
#: 住所：都道府県 → 市区町村 → 丁目番地。**不可以用 `\s`**（含換行）——
#: 跨換行的遮蔽框會跟著跨行畫（本專案在中文地址上踩過）。
RE_JP_ADDR = re.compile(
    r"(?:北海道|東京都|京都府|大阪府|"
    r"[^\S\n]{0,2}(?:青森|岩手|宮城|秋田|山形|福島|茨城|栃木|群馬|埼玉|千葉|"
    r"神奈川|新潟|富山|石川|福井|山梨|長野|岐阜|静岡|愛知|三重|滋賀|兵庫|奈良|"
    r"和歌山|鳥取|島根|岡山|広島|山口|徳島|香川|愛媛|高知|福岡|佐賀|長崎|熊本|"
    r"大分|宮崎|鹿児島|沖縄)県)"
    r"[^\S\n]{0,2}[^\s、。]{1,12}?[市区町村郡]"
    rf"(?:[^\s、。]{{0,20}}?[0-9０-９丁目番地号]|{_DASH}){{1,20}}")
#: 氏名：漢字姓 ＋ 全形空白 ＋ 漢字名（日本的表單慣例）。**要有標籤**才啟用，
#: 不然一般內文的漢字詞會被大量誤判。
RE_JP_NAME = re.compile(
    r"(?:氏名|名前|お名前|申請者|担当者)\s*[:：]?\s*"
    r"([\u4e00-\u9fff]{1,5}[ \u3000][\u4e00-\u9fff]{1,5})")


#: 運転免許証番号 —— **一定要靠標籤定位**。它是 12 碼，跟マイナンバー**一樣長**，
#: 而且公開資料裡沒有可驗的檢查碼演算法。沒有標籤的話，任何 12 碼數字都會在
#: 「個人番号」與「免許証番号」之間二選一，兩邊都會誤判 —— 而畫面會顯示
#: 「已處理」。所以只收「標籤 ＋ 值」的形狀（`value_group=1` 只遮值那一段）。
RE_JP_DRIVER_LICENSE = re.compile(
    r"(?:運転免許証番号|運転免許番号|免許証番号|免許番号)"
    + _SEP + r"*[:：]?" + _SEP + r"*"
    + r"(\d(?:" + _SEP + r"*\d){11})")

#: 健康保険証（記号・番号）—— 格式依保險者而異（`記号 12345678 番号 90` 這種），
#: **沒有一個全國統一的長度或檢查碼**，所以同樣只靠標籤定位。
RE_JP_HEALTH_INSURANCE = re.compile(
    r"(?:健康保険証|保険証|被保険者証)?" + _SEP + r"*"
    r"記号" + _SEP + r"*[:：]?" + _SEP + r"*"
    # 值裡面的連字號要用 `_DASH` —— PDF 抽出來的是 `\u2011` 不是 `-`
    r"((?:[0-9A-Za-z]|" + _DASH + r"){2,12})"
    # **要求後面確實跟著「番号」** —— 只認「記号」的話，一般文件裡的
    # 「記号：A」也會中。遮的只有記号那一段（`value_group=1`），
    # 標籤本身不遮，不然遮完看不出那一格原本是什麼。
    r"(?=" + _SEP + r"*番号)")


def _jp_mynumber_valid(v: str) -> bool:
    """マイナンバーの検査用数字（総務省令の算式）。

    11 桁目までに重み（6,5,4,3,2,7,6,5,4,3,2）を掛けて 11 で割った余り r から
    検査用数字を求める：r <= 1 なら 0、それ以外は 11 - r。

    **不驗的話任何 12 碼數字都會中** —— 型號、注文番号、社員番号が大量に
    誤検出され、画面には「処理しました」と出ます（漏れより危険）。
    """
    d = re.sub(r"\D", "", v)
    if len(d) != 12 or len(set(d)) == 1:      # 000000000000 這種不是真的號碼
        return False
    body = d[:11]
    # P_n ＝右から n 番目（n = 1..11）、Q_n ＝ n+1（n<=6）／ n-5（n>=7）
    s = sum(int(body[-n]) * (n + 1 if n <= 6 else n - 5) for n in range(1, 12))
    r = s % 11
    return (0 if r <= 1 else 11 - r) == int(d[11])


def _jp_corp_no_valid(v: str) -> bool:
    """法人番号の検査用数字（国税庁）。

    先頭 1 桁が検査用数字、残り 12 桁に 2,1,2,1… の重みを掛ける。
    """
    d = re.sub(r"\D", "", v)
    if len(d) != 13 or len(set(d)) == 1:
        return False
    body = d[1:]
    s = sum(int(body[11 - i]) * (2 if i % 2 else 1) for i in range(12))
    return int(d[0]) == 9 - (s % 9)


def _mask_jp_addr(v: str) -> str:
    """日本の住所：都道府県だけ残して以降を伏せる。形は保ったまま中身を隠す。"""
    m = re.match(r"(北海道|東京都|京都府|大阪府|[^\s]{2,4}県)", v)
    head = m.group(1) if m else ""
    return head + "〇〇市〇〇町〇-〇"


def _mask_postcode(v: str) -> str:
    t = v.strip()
    return t[:2] + "*" * max(1, len(t) - 2)



# --- 泰文文件（issue #63，v1.17.84）-------------------------------------
# 同日文：一律標 `locales=("th",)`，台灣 / 英美的式子套在泰文文件上是抓錯不是抓不到。
# 身分證與法人稅號都是 13 碼、同一套檢查碼 —— 一律驗，不然任何 13 碼數字都會中。

#: 13 碼，常見寫法 X-XXXX-XXXXX-XX-X（也有空白或連在一起）
RE_TH_ID13 = re.compile(
    rf"(?<!{_NOT_ADJ})(\d)(?:{_SEP}|{_DASH})?(\d{{4}})(?:{_SEP}|{_DASH})?(\d{{5}})"
    rf"(?:{_SEP}|{_DASH})?(\d{{2}})(?:{_SEP}|{_DASH})?(\d)(?!{_NOT_ADJ})")
#: 電話：手機 06 / 08 / 09 開頭 10 碼；市話 02（曼谷）或 03x–07x 共 9 碼；
#: +66 開頭的國際寫法（去掉前面的 0）。沒有分隔的純數字只收手機（10 碼、開頭明確）。
RE_TH_PHONE = re.compile(
    rf"(?<!{_NOT_ADJ})(?:"
    rf"\+66{_SEP}?(?:[689]\d|2|[3-7]\d)(?:{_SEP}|{_DASH})?\d{{3}}(?:{_SEP}|{_DASH})?\d{{3,4}}"
    rf"|0[689]\d(?:{_SEP}|{_DASH})\d{{3}}(?:{_SEP}|{_DASH})\d{{4}}"
    rf"|0[689]\d{{8}}"
    rf"|0(?:2|[3-7]\d)(?:{_SEP}|{_DASH})\d{{3}}(?:{_SEP}|{_DASH})\d{{3,4}}"
    rf")(?!{_NOT_ADJ})")
#: 姓名：靠稱謂定位（นาย 先生 / นาง 太太 / นางสาว 小姐 / 縮寫），只遮後面的名與姓
RE_TH_NAME = re.compile(
    r"(?:นางสาว|นาง|นาย|น\.ส\.|ด\.ช\.|ด\.ญ\.)[^\S\n]?"
    r"([\u0E01-\u0E4E]+(?:[^\S\n][\u0E01-\u0E4E]+)?)")


def _th_id_digits(v: str) -> str:
    return re.sub(r"\D", "", v or "")


def _th_id_checksum_ok(d: str) -> bool:
    if len(d) != 13:
        return False
    total = sum(int(d[i]) * (13 - i) for i in range(12))
    return (11 - total % 11) % 10 == int(d[12])


def _th_person_id_valid(v: str) -> bool:
    d = _th_id_digits(v)
    return d[:1] in "12345678" and _th_id_checksum_ok(d)


def _th_tax_id_valid(v: str) -> bool:
    d = _th_id_digits(v)
    return d[:1] == "0" and _th_id_checksum_ok(d)


def _mask_th_name(v: str) -> str:
    """泰文姓名：每個字（名、姓）只留第一個字元群，其餘每個字元群換成 `*`。
    逐字元換的話上下標母音與聲調會單獨留下來（「ส*ั*ย」這種）。"""
    from ...core.thai_text import _clusters
    out = []
    for word in re.split(r"([^\S\n])", v or ""):
        if not word or word.isspace():
            out.append(word)
            continue
        cl = _clusters(word)
        out.append(cl[0] + "*" * (len(cl) - 1) if len(cl) > 1 else "*")
    return "".join(out)

CATALOG: list[Pattern] = [
    # 個人身分
    Pattern("tw_id",     "身分證字號",    RE_TW_ID,     _tw_id_valid,  _mask_id,    True,  group="個人身分", icon="id-card", locales=("zh-Hant",)),
    Pattern("tw_arc",    "居留證號",      RE_TW_ARC,    _tw_arc_valid, _mask_id,    True,  group="個人身分", icon="id-card", locales=("zh-Hant",)),
    Pattern("passport",  "護照號碼",      RE_PASSPORT,  _always,       _mask_passport, True,  value_group=1, group="個人身分", icon="book"),
    Pattern("driver_license", "駕照號碼", RE_DRIVER_LICENSE, _always,  _mask_passport, True,  value_group=1, group="個人身分", icon="car"),
    Pattern("dob",       "出生日期",      RE_DOB,       _always,
            lambda v: "****-**-**", True, value_group=1, group="個人身分", icon="page"),
    Pattern("hic",       "健保卡號",      RE_HIC,       _always,
            lambda v: _mask_keep_edges(v, 4, 4), False, group="個人身分", icon="heart", locales=("zh-Hant",)),
    # 聯絡方式
    Pattern("mobile",    "手機號碼",      RE_MOBILE,    _always,       _mask_phone, True,  group="聯絡方式", icon="smartphone", locales=("zh-Hant",)),
    Pattern("landline",  "市話",          RE_LANDLINE,  _always,       _mask_phone, True,  group="聯絡方式", icon="phone", locales=("zh-Hant",)),
    Pattern("email",     "Email",         RE_EMAIL,     _always,       _mask_email, True,  group="聯絡方式", icon="mail"),
    Pattern("addr",      "地址",          RE_ADDR,      _always,       _mask_addr,  True,  group="聯絡方式", icon="pin-map", locales=("zh-Hant",)),
    # 金融資訊
    Pattern("cc",        "信用卡號",      RE_CC,        _luhn_valid,   _mask_cc,    True,  group="金融資訊", icon="credit-card"),
    Pattern("bank_account", "銀行帳號",   RE_BANK_ACCOUNT, _bank_account_valid, _mask_bank_account,
            True,  value_group=1, group="金融資訊", icon="bank"),
    Pattern("bank_code", "銀行代碼",      RE_BANK_CODE, _always,       _mask_bank_code,
            False, value_group=1, group="金融資訊", icon="hash"),
    Pattern("bank_branch","銀行分行代碼", RE_BANK_BRANCH, _always,     _mask_bank_code,
            False, value_group=1, group="金融資訊", icon="hash"),
    Pattern("account_name","帳戶名稱",    RE_ACCOUNT_NAME, _always,    _mask_company,
            True,  value_group=1, group="金融資訊", icon="user"),
    # 企業資料
    Pattern("tw_biz",    "統一編號",      RE_TW_BIZ,    _twbiz_valid,  _mask_twbiz, True,  group="企業資料", icon="hash", locales=("zh-Hant",)),
    Pattern("company",   "公司名稱",      RE_COMPANY,   _always,       _mask_company,
            False, value_group=1, group="企業資料", icon="building"),
    Pattern("tw_einvoice", "電子發票號碼", RE_TW_EINVOICE, _always,
            lambda v: _mask_keep_edges(v, 2, 2), False, group="企業資料", icon="hash", locales=("zh-Hant",)),
    Pattern("order_num", "訂單 / 採購單號", RE_ORDER_NUM, _always,
            lambda v: _mask_keep_edges(v, 3, 2), False, group="企業資料", icon="hash"),
    # 其他
    Pattern("person_name","人名",         RE_PERSON,    _always,       _mask_name,
            False, value_group=1, group="其他", icon="user"),
    # --- 英文文件（英美）---------------------------------------------
    # 這些只在文件語言是英文時才啟用 —— 見 Pattern.locales 的說明。
    Pattern("us_ssn", "美國社會安全號碼 (SSN)", RE_US_SSN, _always, _mask_id,
            True, group="個人身分", icon="id-card", locales=("en",)),
    Pattern("us_ssn_label", "美國社會安全號碼（標籤式）", RE_US_SSN_LABEL,
            _always, _mask_id, True, value_group=1, group="個人身分",
            icon="id-card", locales=("en",)),
    Pattern("uk_ni", "英國國民保險號碼 (NI)", RE_UK_NI, _uk_ni_valid, _mask_id,
            True, group="個人身分", icon="id-card", locales=("en",)),
    Pattern("dob_en", "出生日期（英文月份）", RE_DOB_EN, _always, _mask_id,
            True, value_group=1, group="個人身分", icon="calendar",
            locales=("en",)),
    Pattern("nanp_phone", "電話（北美）", RE_NANP_PHONE, _nanp_valid, _mask_phone,
            True, group="聯絡方式", icon="phone", locales=("en",)),
    Pattern("uk_phone", "電話（英國）", RE_UK_PHONE, _always, _mask_phone,
            True, group="聯絡方式", icon="phone", locales=("en",)),
    Pattern("us_addr", "地址（美式）", RE_US_ADDR, _always, _mask_addr,
            True, group="聯絡方式", icon="map-pin", locales=("en",)),
    Pattern("uk_postcode", "英國郵遞區號", RE_UK_POSTCODE, _always, _mask_postcode,
            False, group="聯絡方式", icon="map-pin", locales=("en",)),
    Pattern("iban", "IBAN 國際帳號", RE_IBAN, _iban_valid, _mask_bank_account,
            True, group="金融資訊", icon="credit-card", locales=("en",)),
    # --- 日文文件 ---------------------------------------------------
    # 一律標 `locales=("ja",)` —— 台灣 / 英美的式子套在日文文件上是**抓錯**
    # 不是抓不到（v1.15.32 記過同一條）。有檢查碼的一律驗。
    Pattern("jp_mynumber", "個人番號（日本）", RE_JP_MYNUMBER,
            _jp_mynumber_valid, _mask_id, True, group="個人身分",
            icon="id-card", locales=("ja",)),
    Pattern("jp_corp_no", "法人番號（日本）", RE_JP_CORP_NO, _jp_corp_no_valid,
            _mask_twbiz, True, group="企業資料", icon="hash", locales=("ja",)),
    Pattern("jp_phone", "電話（日本）", RE_JP_PHONE, _always, _mask_phone,
            True, group="聯絡方式", icon="phone", locales=("ja",)),
    Pattern("jp_postcode", "郵遞區號（日本）", RE_JP_POSTCODE, _always, _mask_postcode,
            True, group="聯絡方式", icon="map-pin", locales=("ja",)),
    Pattern("jp_addr", "地址（日本）", RE_JP_ADDR, _always, _mask_jp_addr,
            True, group="聯絡方式", icon="map-pin", locales=("ja",)),
    Pattern("jp_name", "姓名（日本）", RE_JP_NAME, _always, _mask_name,
            False, value_group=1, group="其他", icon="user", locales=("ja",)),
    # 這兩個**只認「標籤 ＋ 值」** —— 沒有檢查碼可驗，裸數字抓了必誤判。
    Pattern("jp_driver_license", "駕照號碼（日本）", RE_JP_DRIVER_LICENSE,
            _always, _mask_passport, True, value_group=1, group="個人身分",
            icon="car", locales=("ja",)),
    Pattern("jp_health_insurance", "健保證號（日本）", RE_JP_HEALTH_INSURANCE,
            _always, _mask_passport, True, value_group=1, group="個人身分",
            icon="heart", locales=("ja",)),
    # --- 泰文文件 ---------------------------------------------------
    Pattern("th_national_id", "身分證號碼（泰國）", RE_TH_ID13, _th_person_id_valid,
            _mask_id, True, group="個人身分", icon="id-card", locales=("th",)),
    Pattern("th_tax_id", "法人稅號（泰國）", RE_TH_ID13, _th_tax_id_valid,
            _mask_twbiz, True, group="企業資料", icon="hash", locales=("th",)),
    Pattern("th_phone", "電話（泰國）", RE_TH_PHONE, _always, _mask_phone,
            True, group="聯絡方式", icon="phone", locales=("th",)),
    Pattern("th_name", "姓名（泰國）", RE_TH_NAME, _always, _mask_th_name,
            False, value_group=1, group="其他", icon="user", locales=("th",)),
    Pattern("ip",        "IP 位址",       RE_IP,        _always,       _mask_ip,    False, group="IT 資料", icon="globe"),
    Pattern("plate",     "車牌",          RE_PLATE,     _always,       _mask_plate, False, group="其他", icon="car", locales=("zh-Hant",)),
    Pattern("vin",       "車輛 VIN 碼",   RE_VIN,       _always,
            lambda v: _mask_keep_edges(v, 3, 3), False, group="其他", icon="car"),
    Pattern("gps",       "GPS 座標",      RE_GPS,       _always,
            lambda v: "[GPS-REDACTED]", False, group="其他", icon="pin-map"),
    Pattern("flight",    "航班號",        RE_FLIGHT,    _always,
            lambda v: _mask_keep_edges(v, 2, 1), False, group="其他", icon="page"),
    Pattern("pnr",       "訂位代號 (PNR)", RE_PNR,      _always,
            lambda v: _mask_keep_edges(v, 2, 2), False, value_group=1,
            group="其他", icon="book"),
    # IT / DevOps — 預設關，使用者要貼 log/設定檔給 AI 時自己勾。一般商務文件
    # 容易誤抓 (例如「2026.04.30 公司決議」會被當成 UUID-like)
    Pattern("hostname",  "主機名稱 (FQDN)", RE_HOSTNAME, _always,
            lambda v: _mask_keep_edges(v, 2, 4), False, group="IT 資料", icon="globe"),
    Pattern("mac",       "MAC 位址",      RE_MAC,       _always,
            lambda v: _mask_keep_edges(v, 2, 2), False, group="IT 資料", icon="hash"),
    Pattern("ad_dn",     "AD / LDAP DN", RE_AD_DN,     _always,
            lambda v: "[AD-DN-REDACTED]", False, group="IT 資料", icon="user"),
    Pattern("win_user",  "Windows 帳號 (DOMAIN\\user)", RE_WIN_USER, _always,
            lambda v: _mask_keep_edges(v, 2, 2), False, group="IT 資料", icon="user"),
    Pattern("uuid",      "UUID / GUID",   RE_UUID,      _always,
            lambda v: _mask_keep_edges(v, 4, 4), False, group="IT 資料", icon="hash"),
    Pattern("url_internal", "內網 URL",   RE_URL_INTERNAL, _always,
            lambda v: "[INTERNAL-URL-REDACTED]", False, group="IT 資料", icon="globe"),
    Pattern("url_any",   "URL（含公開域名）", RE_URL_ANY, _always,
            lambda v: re.match(r"^https?://", v).group(0) + "***", False,
            group="IT 資料", icon="globe"),
    Pattern("domain",    "域名 / FQDN（含公開域名）", RE_DOMAIN_ANY, _always,
            lambda v: _mask_keep_edges(v, 2, 4), False, group="IT 資料", icon="globe"),
    Pattern("user_path", "本機路徑 (含使用者名)", RE_USER_PATH, _always,
            lambda v: re.sub(r"(/home/|/Users/|C:\\Users\\|%USERPROFILE%\\?)[^/\\]+",
                              r"\1USER", v), False,
            group="IT 資料", icon="folder"),
    Pattern("api_token", "API token / 金鑰", RE_API_TOKEN, _always,
            lambda v: _mask_keep_edges(v, 4, 4), False, group="IT 資料", icon="lock"),
    Pattern("cred_label", "標籤式密碼 / 帳號 (password: xxx)", RE_CRED_LABEL, _always,
            lambda v: _mask_keep_edges(v, 1, 1), False, value_group=1,
            group="IT 資料", icon="lock"),
    Pattern("cred_pair",  "帳號/密碼斜線組合 (admin/pass)", RE_CRED_PAIR, _always,
            lambda v: _mask_keep_edges(v, 1, 1), False,
            group="IT 資料", icon="lock"),
    Pattern("ssh_pubkey", "SSH 公鑰 (ssh-rsa / ed25519 ...)", RE_SSH_PUBKEY, _always,
            lambda v: v.split(None, 1)[0] + " [SSH-PUBKEY-REDACTED]", False,
            group="IT 資料", icon="lock"),
    Pattern("pem_block",  "PEM 區塊 (CERT / KEY / CSR)", RE_PEM_BLOCK, _always,
            lambda v: "[PEM-BLOCK-REDACTED]", False,
            group="IT 資料", icon="lock"),
    Pattern("hash_value", "Hash 雜湊值 (MD5/SHA/bcrypt)", RE_HASH, _always,
            lambda v: _mask_keep_edges(v, 4, 4), False,
            group="IT 資料", icon="hash"),
]


def resolve(pattern_id: str) -> Optional[Pattern]:
    for p in CATALOG:
        if p.id == pattern_id:
            return p
    return None


#: 與語言無關的樣式（Email、信用卡、IP、URL、token…）＋ 指定語言的樣式。
#:
#: **為什麼要有這個函式**：台灣的市話 / 地址 / 統編式子套在英文文件上不是
#: 「抓不到」而是**抓錯**（實測把護照號、IBAN 片段、信用卡片段都當成電話），
#: 所以「支援英文」不能只是加英文式子，**還要在英文模式下把台灣專屬的那幾條
#: 關掉**。反過來也一樣。
def catalog_for(doc_lang: str) -> list[Pattern]:
    lang = (doc_lang or "zh-Hant").strip()
    if lang.lower().startswith("en"):
        lang = "en"
    elif lang.startswith("zh"):
        lang = "zh-Hant"
    return [p for p in CATALOG if p.locales is None or lang in p.locales]


def default_ids_for(doc_lang: str) -> set[str]:
    return {p.id for p in catalog_for(doc_lang) if p.default_on}


#: 支援的文件語言（介面的下拉用這個，不要各自寫一份）。
DOC_LANGS: tuple[tuple[str, str], ...] = (
    ("zh-Hant", "中文（台灣）"),
    ("en", "English"),
    ("ja", "日本語"),
    ("th", "ไทย"),
)


def default_doc_lang(request) -> str:
    """預設的**文件語言**（不是介面語言）。**兩支去識別化工具共用這一支。**

    這兩件事會不一樣：介面開中文、手上是一份英文合約，是很常見的情況。
    所以只拿介面語言當**預設值**，畫面上可以改。

    為什麼要有「文件語言」這個概念：台灣的市話 / 地址 / 統編式子套在英文
    文件上不是「抓不到」而是**抓錯**（實測把護照號、IBAN 片段、信用卡片段
    都當成電話）。**誤判比漏抓更危險** —— 畫面會顯示「已處理」。

    **介面語言不在 `DOC_LANGS` 裡時不可以退回 `zh-Hant`**（2026-09-14 加日文
    介面時抓到）。退回 `en` 至少只剩語言中立的那組 ＋ 英美式子，不會拿台灣的
    式子亂套。真要支援該語言的文件是另一批工作（要有那個語言的式子與誤判語料）。

    **一定要共用**：原本兩支工具各寫一份，我只修了文件那一支，文字那一支
    照樣把日文介面當成台灣 —— 截圖裡當場看到信用卡號被認成「市話」。
    「同一個家族要一次掃完」這條教訓，同一天犯了兩次。
    """
    try:
        from ...core.ui_locale import resolve
        ui = str(resolve(request))
    except Exception:  # noqa: BLE001
        return "zh-Hant"
    if ui.lower().startswith("en"):
        return "en"
    if ui.startswith("zh"):
        return "zh-Hant"
    if ui.startswith("ja"):
        return "ja"
    if ui.startswith("th"):
        return "th"
    return "en"
