# 封閉網路 / 離線安裝

給「機器連不到 GitHub 與 PyPI」的環境（GitHub issue #45）。兩條路，**先看你的
網路實際長什麼樣**再選：

| 你的情況 | 選哪條 |
|---|---|
| 目標機器完全不能連外，但你有另一台可以連外的機器 | **A. 用 Docker 映像檔帶進內網** |
| 公司有 PyPI 代理 / 內部鏡像，GitHub 可間接取得 | **B. 走代理直接安裝**（不必做映像檔） |
| 辦公文件編輯器要用的網頁 Office 伺服器連不到外網 | **C. 網頁 Office 伺服器的離線包** |

都不需要改程式，也不需要我們提供特製版本。

> **本專案不提供預先建置的容器映像 —— 這是刻意的授權風險控制，不是缺漏。**
>
> 本體採 AGPL-3.0，而 OCR 那條路會帶進 PyTorch 與 NVIDIA CUDA runtime 這類
> **專有授權**元件。把它們打包成映像再散布，等於由我們替第三方元件重新散布，
> 授權風險我們不承擔。`Dockerfile` 提供的是**可重現的建置配方**，映像請自行
> 建置（`docker compose build`）；預設建置不含 EasyOCR / PyTorch / CUDA。

---

## A. 用 Docker 映像檔帶進內網

### A-1. 在**有網路**的機器建映像檔

```bash
git clone https://github.com/jasoncheng7115/jt-doc-tools.git
cd jt-doc-tools
docker build -t jt-doc-tools:local .
```

建置約 10–20 分鐘（視網速），映像檔約 **3.7 GB**。

### A-2. 匯出成單一檔案

```bash
docker save jt-doc-tools:local | gzip -1 > jtdt-image.tgz    # 約 940 MB
```

用隨身碟 / 內部檔案交換區把 `jtdt-image.tgz` 帶進內網。

### A-3. 在**內網**機器載入並啟動

```bash
docker load -i jtdt-image.tgz
docker volume create jtdt-data          # 資料目錄，換映像檔時資料留著
docker run -d --name jt-doc-tools \
    -p 8765:8765 \
    -v jtdt-data:/data \
    --restart unless-stopped \
    jt-doc-tools:local
```

開瀏覽器到 `http://<內網機器>:8765/`。

> **對外服務請放在反向代理 + HTTPS 後面**，不要把 8765 直接暴露 —— 見
> [OPS.md](OPS.md)。

### A-4. 之後怎麼升級

在有網路的機器重新 build → save → 帶進內網 → load → 換容器：

```bash
docker stop jt-doc-tools && docker rm jt-doc-tools
docker run -d --name jt-doc-tools -p 8765:8765 -v jtdt-data:/data \
    --restart unless-stopped jt-doc-tools:<新版本>
```

**資料在 volume 裡，不會因為換映像檔而消失**（設定、帳號、稽核、歷史都在
`/data`）。升級前仍建議先 `docker run --rm -v jtdt-data:/data -v $PWD:/backup
alpine tar czf /backup/jtdt-data.tgz -C /data .` 備一份。

### 這個映像檔裡有什麼、沒有什麼

| 項目 | 狀態 |
|---|---|
| 全部 46 個工具 | ✅ |
| LibreOffice（格式轉換那一整類） | ✅ 內建 |
| 中文字型（Noto CJK） | ✅ 內建 —— 少了它，寫進 PDF 的中文會是空白方框 |
| HEIC / HEIF 照片 | ✅ 內建 |
| OCR（tesseract，含繁中） | ✅ 內建 |
| **OCR（EasyOCR / PyTorch）** | ❌ **刻意不裝**，見下 |

**為什麼不裝 EasyOCR**：Linux 的 PyTorch wheel 會拉進 2 GB 以上的 **NVIDIA CUDA
執行期**，那是專有授權元件，而本程式是 AGPL-3.0，打包成同一個散布物有疑慮；
容器裡多半也沒有 GPU。**OCR 仍然可用** —— 程式偵測不到 EasyOCR 會自動退回
tesseract。要更快的 OCR 請用「外接 GPU OCR 伺服器」（管理區有一鍵部署腳本）。

真的要在映像檔內含 EasyOCR：`docker build --build-arg WITH_EASYOCR=1 .`
（映像檔會大 2 GB 以上，並含 NVIDIA 專有元件，散布前請自行確認授權）。

---

## B. 走公司代理直接安裝

目標機器連得到**公司的 PyPI 代理**、GitHub 可間接取得時，用這條 —— 不必做
映像檔，之後也能照常 `jtdt update`。

### B-1. 取得原始碼

```bash
# 情況一：內部有 git 鏡像
git clone https://<內部git>/jt-doc-tools.git /opt/jt-doc-tools

# 情況二：從能連外的機器下載壓縮檔帶進來
#   curl -L https://github.com/jasoncheng7115/jt-doc-tools/archive/refs/heads/main.tar.gz -o jtdt.tgz
tar xzf jtdt.tgz && mv jt-doc-tools-main /opt/jt-doc-tools
```

### B-2. 指向公司的套件代理再安裝

```bash
export UV_INDEX_URL="https://<公司代理>/simple"     # uv 讀這個環境變數
export PIP_INDEX_URL="https://<公司代理>/simple"    # 少數 fallback 路徑會用到

# 封閉網路一定會被安裝腳本的網路預檢擋下（它會探 github.com / jsdelivr /
# astral.sh）—— 明確略過：
export JTDT_SKIP_NET_CHECK=1

# uv 也抓不到（它預設從 astral.sh 下載）。系統上已經有 uv 就會自動沿用；
# 放在非標準路徑時用 JTDT_UV_PATH 指給它：
#   apt install uv   /   pip install uv --index-url $PIP_INDEX_URL   /   直接複製 binary
export JTDT_UV_PATH=/usr/bin/uv        # 選填，PATH 上找得到就不用設

cd /opt/jt-doc-tools
sudo -E bash install.sh                # -E 保留上面這些環境變數
```

> 企業 TLS 檢查（代理換憑證）不必特別處理 —— 安裝腳本預設就會讓 uv 改用作業系統
> 信任庫（新版 uv 設 `UV_SYSTEM_CERTS=true`、舊版設 `UV_NATIVE_TLS=true`，
> 裝好 uv 之後先問它認得哪一個），程式本身的 `net_ssl` 也是同一套。

### B-3. 之後的更新

```bash
export JTDT_REPO_URL="https://<內部git>/jt-doc-tools.git"   # 指向內部鏡像
export UV_INDEX_URL="https://<公司代理>/simple"
sudo -E jtdt update                                        # -E 保留環境變數
```

---

## C. 網頁 Office 伺服器的離線包

辦公文件編輯器的編輯畫面由另一台**網頁 Office 伺服器**提供（Collabora Online、
OxOffice Online 或 NCODS）。一行安裝腳本 `install-office.sh` 平常要連官方套件庫
（NCODS 要連 ghcr.io 抓映像）；那台伺服器連不到外網時，分兩步做：

### C-1. 在**有網路**的機器做離線包

```bash
curl -fsSL https://raw.githubusercontent.com/jasoncheng7115/jt-doc-tools/main/install-office.sh -o install-office.sh
sudo bash install-office.sh --kind cool --make-bundle /tmp/office-bundle
```

OxOffice Online 改 `--kind oxool`，NCODS 改 `--kind ncods`。

- **這台要跟目標主機是同一個發行版**（Ubuntu 24.04 amd64；COOL 也支援 Ubuntu 22.04、
  Debian 12，兩邊一樣就好）。最穩的是一台剛裝好的同版本機器或 VM。
- **只下載、不安裝**，也不會改這台的套件來源：用暫存的套件清單與快取，把套件連同
  全部相依（一路到系統函式庫）都抓下來，所以剛裝好的目標主機也裝得起來。
- NCODS 要先在這台裝 Docker（`sudo apt-get install docker.io`），用來下載映像；
  映像會核對是不是腳本鎖定的那一版。
- COOL 預設會帶中日韓字型；不要字型就加 `--no-cjk-fonts`（安裝時也要加）。

做好的資料夾裡有：

| 項目 | 內容 |
|---|---|
| `debs/` | 套件與全部相依，以及套件索引 |
| `ncods-image.tar.gz` | NCODS 的映像（只有 NCODS 有） |
| `install-office.sh` | 安裝腳本本身，目標主機不用再準備 |
| `MANIFEST`、`SHA256SUMS` | 種類、發行版、套件清單；每個檔案的 SHA-256 |

實測大小（Ubuntu 24.04）：OxOffice Online 約 350 MB、Collabora Online 約 350 MB、
NCODS 約 1.2 GB（映像佔大部分）。

### C-2. 帶進**內網**安裝

把整個資料夾複製到目標主機（隨身碟、內部檔案分享都可以），用 root 執行：

```bash
sudo bash /path/office-bundle/install-office.sh --kind cool \
  --jtdt https://<jt-doc-tools 網址> --bundle /path/office-bundle
```

- 先核對 `SHA256SUMS`，複製不完整或檔案被改過就停下來；離線包的種類與發行版也要跟這台一樣。
- 套件**只從離線包安裝**：不加原廠套件庫，也不讀這台原本的套件來源。NCODS 的映像載入後
  一樣核對是不是鎖定的那一版。
- 其餘步驟跟線上安裝相同：只允許你的 jt-doc-tools 存取文件、管理後台換成隨機密碼
  （另存 `/root/cool-admin-password.txt` 或 `/root/oxool-admin-password.txt`）、
  OxOffice Online 的 jtdt 佈景主題、最後印出反向代理範例與下一步。`--server-name`、`--ca`
  照常可用。

> **離線包本身沒有簽章。** 套件在做包時已由原廠套件庫的簽章驗證過；`SHA256SUMS`
> 能發現複製不完整，但擋不住有人在運送途中連同 `SHA256SUMS` 一起改掉。運送途中
> 不在你掌控時，在兩邊各跑一次 `sha256sum SHA256SUMS`，用另一個管道（電話、簽核單）
> 核對這一行雜湊。

### C-3. 之後的更新

離線安裝沒有加原廠套件庫，`apt upgrade` 不會更新網頁 Office 伺服器。要更新時重做一次
離線包再照 C-2 安裝；設定檔會先備份，管理後台密碼會換成新的隨機密碼。也可以改用公司
內部的 apt 鏡像。

---

## 常見狀況

**Q：內網沒有 Docker，也沒有 PyPI 代理，能離線裝嗎？**
可以，但要自己把整個 `.venv` 一起搬：在**同樣的作業系統與 CPU 架構**上裝好
（`bash install.sh`），整個 `/opt/jt-doc-tools` 打包帶過去，解到相同路徑即可。
不同發行版 / 架構之間**不要**這樣搬 —— 內含編譯過的原生模組。

**Q：OCR 的模型檔要另外準備嗎？**
tesseract 的繁中訓練檔已經在映像檔裡。EasyOCR 首次辨識會下載約 150 MB 模型 ——
封閉網路裡請改用 tesseract 或外接 GPU OCR 伺服器。

**Q：LLM 加值功能在離線環境還能用嗎？**
可以，但要有**地端 LLM 伺服器**（Ollama / vLLM 等）並在管理區指向它。
沒有的話，那些功能維持關閉，其餘工具完全不受影響。
