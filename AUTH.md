# 認證 / 角色 / 稽核合規

啟用認證後（單機模式不需要這段）支援職責分離（separation of duties）。

## 角色一覽

| 角色 | 用途 | 工具權限 | 設定權限 | 可看 audit / system-status | **可看 user 隱私 4 頁** | 強制 2FA |
|---|---|---|---|---|---|---|
| `admin` | 系統管理員 | ✓ 全部 | ✓ 全部 | ✓ | **✗（v1.5.0 強化）** | 可選 |
| **`auditor`** 稽核員 | 合規稽核 | ✗ 不可使用任何工具 | ✗ | ✓ 唯讀 | ✓ 唯讀 | **強制** |
| `default-user` 一般使用者 | 日常文書 | ✓（不含表單填寫 / 用印與簽名） | ✗ | ✗ | ✗ | 可選 |
| `clerk` 文管 | 文件管理 | 部分（合併 / 拆分 / 轉檔等） | ✗ | ✗ | ✗ | 可選 |
| `finance` 財務 | 財務 | default + 表單 / 用印 / 浮水印 / 加密 | ✗ | ✗ | ✗ | 可選 |
| `sales` 業務 | 業務 | default + 表單 / 用印 / 浮水印 | ✗ | ✗ | ✗ | 可選 |
| `legal-sec` 法務資安 | 法務資安 | default + 去識別化 / 隱藏掃描 / 加密解密 | ✗ | ✗ | ✗ | 可選 |

**「user 隱私 4 頁」**：上傳檔案記錄、表單填寫歷史、用印簽名歷史、浮水印歷史。這 4 頁含 user 真實上傳 / 填寫的內容，**v1.5.0 起連 admin 都看不到**，只有稽核員可看。

## 內建帳號：`jtdt-admin` 與 `jtdt-auditor`

啟用認證後系統會自動維護兩個內建帳號，**用途分開、不可混用**：

| 項目 | `jtdt-admin` | `jtdt-auditor` |
|---|---|---|
| 何時建立 | 第一次啟用認證時，由 `/setup-admin` 頁面建立 | 啟用認證時自動建立（v1.5.0+） |
| 角色 | `admin`（管理員） | `auditor`（稽核員） |
| 預設密碼 | 您建立時設定 | **無**（NULL）— 必須先 `sudo jtdt reset-password jtdt-auditor` 才能登入 |
| 強制 2FA | 否（可選） | **是**（不可停用） |
| 可使用工具 | ✓ 全部 | ✗ 完全不可 |
| 可改設定 | ✓ 全部 | ✗ 完全不可 |
| 可看 user 隱私 4 頁 | **✗** | ✓ 唯讀 |
| 可被刪除 | ✗ 受 `is_admin_seed` 保護 | ✗ 受 `is_audit_seed` 保護 |
| 可在 `/admin/permissions` 改角色 / 工具 | ✗ 鎖住 | ✗ 鎖住 |
| 用途 | 日常維運：管理 user / 角色 / 認證設定 / 工具設定 / 升級 / 服務 | 合規稽核：查看 user 上傳了什麼 / 處理過什麼歷史 |

**為什麼分兩個內建帳號**：合規規範（ISO 27001:2022 等）要求「管系統的人」與「看記錄的人」分離 — admin 不該偷看 user 隱私資料，稽核員不該動系統設定。任何一方都不該擁有完整存取權，這就是 separation of duties。

## 第一次設定流程（建議）

```bash
# 1. 啟用認證 + 建立 admin（在 web 設定頁 /admin/auth-settings 或 /setup-admin 操作）
#    → jtdt-admin 帳號 + jtdt-auditor 帳號自動建立

# 2. 替 jtdt-auditor 設密碼（admin 也無法看到 jtdt-auditor 的隱私頁面，所以必須先設）
sudo jtdt reset-password jtdt-auditor

# 3. 把上面設的密碼交給合規 / 稽核同仁
#    他們在 /login 登入 → 自動導向 /2fa-verify 顯示 QR
#    用 Authenticator app 掃 QR → 輸 6 碼完成首次設定
```

## 建立額外稽核員（多人合規團隊）

```bash
# 互動 prompt 輸入密碼（建議）
sudo jtdt audit-user create alice

# 一次給密碼（自動化用）
sudo jtdt audit-user create bob --password 'StrongP@ss123' --display-name '張稽核'
```

新稽核員的密碼產生流程同上：第一次登入後自動走 `/2fa-verify` setup。

## 一般 user / admin 自助啟用 2FA

點 sidebar 上方自己的帳號名稱 → 「我的帳號」modal → **兩步驟驗證 (TOTP)** 區塊：

- **未啟用**：按「啟用 2FA」→ 掃 QR → 輸 6 碼 → 完成
- **已啟用**：可「重新生 secret」（換手機時用）或「停用 2FA」
- **稽核員角色**：強制啟用，看得到「重新生 secret」但停用按鈕被擋

下次登入會在密碼後多一步驗證碼。

## 帳號鎖定 / 解鎖（v1.5.0 加）

連錯密碼 5 次該帳號 + 來源 IP 會鎖 15 分鐘。admin 可在：

- **`/admin/users`** 找到被鎖的 user，每行旁有黃底「解鎖」按鈕
- **`/admin/auth-settings`** 點「清除所有鎖定」一鍵清光（多人撞密碼把整個辦公室 IP 鎖死時用）

## 本機帳號的密碼期限

在 **`/admin/auth-settings`** 的「本機帳號的密碼最長使用天數」設定，`0` 是不限（預設）。超過天數的人登入後會先進到更換密碼的頁面，換好才能使用。

- 只管本機帳號；LDAP / AD 與單一登入的帳號由來源端管理。
- 既有帳號從升級到 v1.18.5 那天起算。
- 管理員自己的密碼也會到期；忘記密碼時用 `jtdt reset-password` 重設。

## 重要的動作之前再次確認身分

變更兩步驟驗證的設定，以及發文匣的核准、取號與產生交換包，都要在登入或確認後 10 分鐘內執行；超過時會要求再輸入一次登入密碼，有啟用 2FA 的輸入驗證碼。用單一登入而且沒有啟用 2FA 的人要重新登入。

## admin 替 user 重設 2FA

user 手機遺失 / 換手機時，admin 在 `/admin/users` 點該 user 旁的「重設 2FA」 → 清掉舊 secret + 撤銷所有 session → user 下次登入會重新看到 QR setup。

## 緊急復原（鎖在外面、忘密碼、認證設錯）

啟用 LDAP / AD 認證或本機認證後若不小心鎖死自己（例：AD 設定錯、admin 忘密碼、伺服器搬遷後 LDAP URI 對不上），全部可在伺服器命令列復原，**不需要重灌、不會掉資料**：

```bash
# 看目前認證狀態
sudo jtdt auth show

# 切回未啟用認證（最快解封；所有 session 失效）
sudo jtdt auth disable
sudo jtdt restart

# 改用本機帳號模式（保留既有使用者）
sudo jtdt auth set-local
sudo jtdt restart

# 重設管理員密碼（互動 prompt 輸入兩次新密碼）
sudo jtdt reset-password jtdt-admin
```

> Windows 沒有 `sudo`，請以「系統管理員身分執行 PowerShell」後直接跑 `jtdt auth disable` / `jtdt reset-password jtdt-admin`。

復原後若要重新啟用 LDAP / AD，可在 web 設定頁重新填一次參數，前述切換**不會清掉**舊的使用者 / 角色 / 權限資料（只清 session，所以舊 cookie 失效）。

## 稽核 log + log forwarding

啟用認證後所有敏感操作（登入、權限變更、工具呼叫含檔名、設定變更）都會記下，預設保留 90 天，可在 `/admin/audit` 查看 + 過濾 + 匯出 CSV。

支援轉發到 SIEM:
- syslog (UDP/TCP)
- CEF (HP/ArcSight)
- GELF (Graylog/JSON)

設定在 `/admin/log-forward`，多 destination 並行，失敗 retry 3 次後寫一筆 `audit_forward_failed` 進本機 audit。

## SSO 單一登入（OIDC + SAML，v1.12+）

SSO 是**附加**登入方式，與本機 / LDAP / AD **並存** —— 啟用後本機 `jtdt-admin` 仍可登入，當作 IdP 故障時的緊急備用帳號（break-glass）。設定在 `/admin/sso`。

- **OIDC**：適用 Microsoft 365 / Entra ID、Google Workspace、Keycloak、Okta、Authentik。填 Issuer（discovery 根）、Client ID / Secret 即可；驗證走 JWKS（aud / iss / exp / nonce）。
- **SAML 2.0**：填 IdP EntityID / SSO URL / 簽章憑證；SP metadata 可從 `<base>/auth/saml/metadata` 取得餵給 IdP。預設要求 IdP 簽署 Assertion。

**首次登入自動建帳號（JIT）**：以 OIDC `sub` / SAML `NameID` 為穩定識別，預設給「一般使用者」角色；IdP 群組會同步成本站群組（`source=oidc/saml`），於 `/admin/permissions` 對應到角色，跟 AD 群組一樣。也可在 `/admin/sso` 填「管理員群組」，該群組成員自動取得 admin 角色。

**反向代理注意**：`/admin/sso` 的「對外網址 base URL」務必填**對外 https 網址**（例：`https://docs.example.com`），OIDC redirect URI 與 SAML ACS 都以此為準。在 IdP 端設定：
- OIDC Redirect URI：`https://<你的網域>/auth/oidc/callback`
- SAML ACS：`https://<你的網域>/auth/saml/acs`

### SSO 登入失敗怎麼查原因

畫面上只顯示通用訊息（「SAML 登入失敗，請重試或聯絡管理員」）—— 這是刻意的，
失敗細節不對未登入者洩漏。**完整原因記在兩個地方，管理員都查得到**：

1. **稽核記錄**：`/admin/audit` 篩選事件 `login_fail`，detail 欄有
   「saml: …」/「oidc: …」的具體原因（簽章驗不過、Audience 不符、時間
   偏移、帳號開通失敗…）。
2. **伺服器日誌**：`jtdt logs`（Linux 走 journalctl；Windows 是
   `C:\ProgramData\jt-doc-tools\Logs\` 底下的 `jtdt-svc.out.log`；macOS 是
   `~/Library/Logs/jt-doc-tools.log`）。搜 `SAML`，XML / 簽章 / 解密層
   的失敗連完整堆疊都在這裡。

**ADFS 常見的五個原因**（IdP 端多半不會有錯誤記錄 —— 回應簽發成功，
是我們這端驗不過）：

| 症狀 | 原因 | 處理 |
|---|---|---|
| 解析失敗（xmlsec / decrypt 類例外） | ADFS 信賴憑證者信任啟用了**斷言加密**，但 SP 沒設定憑證 / 私鑰 | ADFS 端移除加密憑證，或在 `/admin/sso` 填 SP 憑證與私鑰 |
| Audience / invalid_response | ADFS 的「識別碼」與 SP EntityID 不一致 | 兩邊都用 `<base>/auth/saml/metadata` |
| 簽章驗證失敗 | 貼錯憑證（token-signing 才對）、或憑證換發過 | 重新匯出 ADFS 的 **token-signing** 憑證貼入 |
| NotOnOrAfter / NotBefore | 兩邊時鐘偏移 | 兩邊都對 NTP |
| 找不到 NameID | ADFS 沒發 NameID claim | 加一條規則把 UPN / sAMAccountName 轉成 Name ID |

**安全**：client secret / SP 私鑰以 Fernet 加密存（金鑰沿用 session secret，檔案 mode 600）；OIDC 走 state + nonce 防 CSRF / 重放；discovery / token / JWKS 端點限 http/https 並封鎖 cloud metadata 位址。

## Reverse Proxy SSO（Kerberos / SPNEGO，v1.12.53+）

已加入 AD 網域、已登入 Windows 的使用者，經前端 Nginx（SPNEGO/Kerberos）驗證後，由 Nginx 傳入帳號標頭（預設 `X-Remote-User`）即自動登入；非網域電腦或未帶標頭者，一律回到 `/login` 用既有方式登入。屬**附加**登入方式，不取代既有後端，`jtdt-admin` 仍可從 `/login` 做 break-glass；auditor 即使經 proxy 認人仍強制 2FA。使用者查詢/同步沿用既有 LDAP / AD 連線。

設定在 `/admin/sso` 頁最下方「Reverse Proxy SSO」。**只採信直連來源 IP 在信任清單內的請求（不看 X-Forwarded-For），並建議服務只綁 127.0.0.1、Nginx 一律覆寫標頭**，防止標頭偽造。完整部署（AD service account / setspn / ktpass / Nginx / 瀏覽器設定 / 資安防護）見 `reverse_proxy_sso.md`。
