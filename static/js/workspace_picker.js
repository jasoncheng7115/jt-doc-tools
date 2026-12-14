// Workspace picker + save helpers — shared across all tools.
//
// Loaded globally (only when the workspace feature is enabled). Provides:
//   window.openWorkspacePicker({accept, onPick, multiple, onPickMany})
//                                                 — modal to choose saved file(s)
//   window.workspaceFileAsFile(fileId, meta)      — fetch a saved file as a File
//   window.saveToWorkspace(blobOrSpec, name, tool)— POST output into workspace
//   window.workspaceAcceptExts(acceptAttr, wsExts) — accept ∩ 工作區清單
(function () {
  function fmtBytes(n) {
    if (!n) return '0 B';
    const u = ['B', 'KB', 'MB', 'GB']; let i = 0; let v = n;
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return (i === 0 ? v : v.toFixed(1)) + ' ' + u[i];
  }
  // 存入時間：**同名檔案只能靠它分辨**（2026-10-03 使用者回報工作區裡有兩個同名的逐字稿，
  // 挑選視窗只列檔名與大小，不知道要選哪一個）。格式跟「我的工作區」那一頁相同。
  function fmtTime(ts) {
    return window.jtTime ? window.jtTime.dt(ts) : '';
  }
  function esc(s) { const d = document.createElement('div'); d.textContent = s == null ? '' : s; return d.innerHTML; }

  // 沒有預覽圖的檔案（錄音 / 錄影、純文字）在卡片上畫的圖示。
  // **哪些型別沒有預覽圖由伺服器端說**（清單 API 的 `preview` / `kind`），這裡只負責畫。
  // 「我的工作區」那一頁也用這一份，不另寫。樣式在 platform.css 的 `.ws-noprev`。
  const NOPREV_ICONS = {
    audio: '<path d="M12 3a3 3 0 0 0-3 3v6a3 3 0 0 0 6 0V6a3 3 0 0 0-3-3z"/><path d="M19 11a7 7 0 0 1-14 0"/><path d="M12 18v3"/>',
    video: '<rect x="3" y="6" width="13" height="12" rx="2"/><path d="M16 10l5-3v10l-5-3z"/>',
    text: '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/><path d="M9 13h6"/><path d="M9 17h6"/>',
  };
  function noPreviewHtml(f) {
    const kind = NOPREV_ICONS[f && f.kind] ? f.kind : 'text';
    const ext = String((f && f.ext) || '').replace('.', '').toUpperCase();
    return '<div class="ws-noprev ws-noprev-' + kind + '" role="img" aria-label="'
      + esc(tr('沒有預覽圖')) + '">'
      + '<svg width="34" height="34" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">'
      + NOPREV_ICONS[kind] + '</svg>'
      + '<span class="ws-noprev-ext">' + esc(ext) + '</span></div>';
  }

  // 這個上傳框收得下、而且工作區供應得了的副檔名交集。
  //
  // **工作區那半邊的清單一律讀 `data-ws-exts`（伺服器端給），不可寫死。**
  // 第一版把它寫死成 {pdf, png}，而工作區從 v1.14.6 起實際收 9 種 ——
  // 於是 accept 只有 docx/xlsx 的工具（辦公文件格式互轉）按鈕永遠不接線、
  // 按了沒反應，而且沒有任何錯誤（2026-08-17 使用者回報）。
  // 跟「存至工作區」按鈕那宗（v1.14.35）是同一家族的清單漂移。
  function workspaceAcceptExts(acceptAttr, wsExtsAttr) {
    const server = String(wsExtsAttr || '').toLowerCase().split(/\s+/)
      .filter(Boolean);
    const ws = server.length ? server
      : ['pdf', 'png'];      // 舊模板沒帶清單時的保守退路
    const a = (acceptAttr || '').toLowerCase();
    if (!a.trim() || a.includes('*/*')) return ws;
    // 圖片：`image/*` 收全部圖片；寫成 MIME（`image/jpeg`、`image/tiff`）或副檔名（`.jpeg`、`.tiff`）也算
    const ALIAS = { jpg: ['jpg', 'jpeg'], tif: ['tif', 'tiff'] };
    const IMAGES = ['png', 'jpg', 'tif'];
    const out = ws.filter((e) =>
      (ALIAS[e] || [e]).some((x) => a.includes('.' + x) || a.includes('/' + x))
      || (e === 'pdf' && a.includes('pdf'))
      || (IMAGES.includes(e) && a.includes('image/*')));
    return out;
  }

  // 工作區有沒有開 —— `base.html` 的 `<meta name="jt-workspace">`（伺服器端給）。
  //
  // 這支檔案不只 base.html 在載：幾支工具自己也載（為了「轉送」），所以工作區被管理員停用時
  // 照樣在。那時「存至工作區」「從工作區載入」不可以出現（按下去只會 404），轉送要直接走
  // 作業結果（2026-10-08 客戶回報：工作區沒開，轉逐字稿按「轉送會議摘要」沒反應）。
  // 沒有這個 meta 的頁面照舊當成有開（舊行為）。
  function workspaceOn() {
    const m = document.querySelector('meta[name="jt-workspace"]');
    return !m || m.getAttribute('content') !== 'off';
  }

  async function workspaceFileAsFile(fileId, meta) {
    // 編號只收 32 位十六進位並編碼：可能來自網址（`?from_ws=`），不可以讓它改寫成別的路徑
    const id = String(fileId == null ? '' : fileId);
    if (!/^[0-9a-f]{32}$/.test(id)) throw new Error(tr('讀取工作區檔案失敗'));
    const r = await fetch('/workspace/file/' + encodeURIComponent(id));
    if (!r.ok) throw new Error(tr('讀取工作區檔案失敗'));
    const blob = await r.blob();
    const name = (meta && meta.name) || ('workspace' + ((meta && meta.ext) || ''));
    const type = (meta && meta.mime) || blob.type || 'application/octet-stream';
    return new File([blob], name, { type });
  }

  // 一次抓多個工作區檔案（同時抓，順序照傳進來的）
  function workspaceFilesAsFiles(picks) {
    return Promise.all((picks || []).map(p => workspaceFileAsFile(p.id, p.meta)));
  }

  // Save a tool's output into the workspace.
  //   spec: {jobId} | {blob} | {url}
  async function saveToWorkspace(spec, name, tool) {
    const fd = new FormData();
    if (name) fd.append('name', name);
    if (tool) fd.append('source_tool', tool);
    if (spec && spec.jobId) {
      fd.append('job_id', spec.jobId);
    } else if (spec && spec.blob) {
      fd.append('file', spec.blob, name || 'file');
    } else if (spec && spec.url) {
      const rr = await fetch(spec.url);
      if (!rr.ok) throw new Error(tr('讀取輸出檔失敗'));
      const blob = await rr.blob();
      fd.append('file', blob, name || 'file');
    } else {
      throw new Error(tr('沒有可儲存的內容'));
    }
    const r = await fetch('/workspace/save', { method: 'POST', body: fd });
    if (!r.ok) {
      throw new Error(await window.friendlyServerError(r, tr('存至工作區失敗')));
    }
    return await r.json();  // { ok, file, duplicate }
  }

  function buildModal() {
    let m = document.getElementById('ws-picker-modal');
    if (m) return m;
    m = document.createElement('div');
    m.id = 'ws-picker-modal';
    m.className = 'ws-picker-backdrop';
    m.hidden = true;
    m.innerHTML =
      '<div class="ws-picker-dialog" role="dialog" aria-modal="true">' +
      '  <div class="ws-picker-head"><b>' + tr('從工作區載入') + '</b>' +
      '    <button type="button" class="ws-picker-close" aria-label="' + tr('關閉') + '">' +
      '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M6 6l12 12"/><path d="M6 18L18 6"/></svg></button></div>' +
      '  <div class="ws-picker-body"><div class="ws-picker-status muted">' + tr('載入中…') + '</div>' +
      '    <div class="ws-picker-grid"></div></div>' +
      '  <div class="ws-picker-foot" hidden><span class="ws-picker-hint muted">' + tr('可以點選多個檔案') + '</span>' +
      '    <button type="button" class="btn ws-picker-cancel">' + tr('取消') + '</button>' +
      '    <button type="button" class="btn btn-primary ws-picker-ok" disabled><span>' + tr('載入選取的檔案') + '</span></button></div>' +
      '</div>';
    document.body.appendChild(m);
    // 樣式在 platform.css 的「工作區選擇視窗」區塊 —— **不可以在這裡動態
    // 注入 <style>**：CSP 的 style-src 只收 'self' 與 nonce，動態注入的
    // 沒有 nonce 會被整段擋掉，視窗變成攤在頁尾的無樣式 div（沒有遮罩、
    // 沒有置中），看起來像「按了沒反應」（2026-08-17 使用者回報，
    // 用印與騎縫章兩頁都中）。功能面不會有任何例外，只有 console 一行
    // CSP 違規 —— 所以「沒有 JS 錯誤」的檢查抓不到它。
    m.querySelector('.ws-picker-close').addEventListener('click', () => { m.hidden = true; });
    m.querySelector('.ws-picker-cancel').addEventListener('click', () => { m.hidden = true; });
    m.addEventListener('click', (e) => { if (e.target === m) m.hidden = true; });
    return m;
  }

  async function openWorkspacePicker(opts) {
    opts = opts || {};
    const exts = opts.accept && opts.accept.length ? opts.accept : ['pdf', 'png'];
    const m = buildModal();
    const grid = m.querySelector('.ws-picker-grid');
    const status = m.querySelector('.ws-picker-status');
    // 一次選多個（收多個檔的上傳框才開）：點卡片是勾選，按下方按鈕才載入。
    // 同一個視窗在同一頁可能先後給單選與多選的上傳框用，所以每次打開都重設。
    const multi = !!opts.multiple;
    const foot = m.querySelector('.ws-picker-foot');
    const okBtn = m.querySelector('.ws-picker-ok');
    foot.hidden = true;
    okBtn.disabled = true;
    okBtn.onclick = null;
    grid.innerHTML = '';
    status.textContent = tr('載入中…');
    status.hidden = false;
    m.hidden = false;
    let files = [];
    try {
      const r = await fetch('/workspace/api/list?accept=' + encodeURIComponent(exts.join(',')));
      if (!r.ok) throw new Error(await window.friendlyServerError(r, tr('載入工作區失敗')));
      files = (await r.json()).files || [];
    } catch (e) { status.textContent = e.message || tr('載入工作區失敗'); return; }
    if (!files.length) { status.textContent = tr('工作區內沒有符合的檔案（{0}）。').replace('{0}', exts.join(' / ').toUpperCase()); return; }
    status.hidden = true;
    if (multi) foot.hidden = false;
    grid.innerHTML = files.map(f => {
      const ext = (f.ext || '').replace('.', '');
      // 縮圖載不到就換成副檔名徽章 —— **不可以寫成 `onerror="…"` 屬性**：CSP 不收行內事件，
      // 那段永遠不會執行，畫面留一張破圖（下面用 addEventListener 接）。
      // 沒有預覽圖的型別（錄音檔、純文字）由伺服器端說（`preview: false`），直接畫圖示，
      // 不去要一張註定是空白的縮圖。
      const thumb = f.preview === false ? noPreviewHtml(f)
        : '<img src="/workspace/thumb/' + f.file_id + '" alt="" loading="lazy" data-ext="'
          + esc(ext.toUpperCase()) + '">';
      const tool = f.source_tool_name || f.source_tool || '';
      return '<div class="ws-pick-card" data-id="' + f.file_id + '"'
        + (multi ? ' role="checkbox" aria-checked="false"' : '')
        + (tool ? ' title="' + esc(tr(tool)) + '"' : '') + '>' +
        (multi ? '<span class="ws-pick-check" aria-hidden="true"></span>' : '') +
        '<div class="ws-pick-thumb">' + thumb + '</div>' +
        '<div class="ws-pick-info"><div class="ws-pick-name">' + esc(f.name) + '</div>' +
        '<div class="ws-pick-meta">' + fmtBytes(f.size) + '</div>' +
        (f.saved_at ? '<div class="ws-pick-meta ws-pick-time">' + esc(fmtTime(f.saved_at)) + '</div>' : '') +
        '</div></div>';
    }).join('');
    grid.querySelectorAll('.ws-pick-thumb img').forEach(img => {
      img.addEventListener('error', () => {
        const b = document.createElement('span');
        b.className = 'ws-pick-badge';
        b.textContent = img.dataset.ext || '';
        img.replaceWith(b);
      }, { once: true });
    });
    if (multi) {
      // 勾選的順序就是載入的順序（多檔合併時順序有意義）
      const chosen = [];
      const okLabel = okBtn.querySelector('span');
      const refresh = () => {
        okBtn.disabled = !chosen.length;
        okLabel.textContent = chosen.length
          ? tr('載入選取的 {0} 個檔案').replace('{0}', chosen.length)
          : tr('載入選取的檔案');
      };
      refresh();
      grid.querySelectorAll('.ws-pick-card').forEach(card => {
        card.addEventListener('click', () => {
          const id = card.dataset.id;
          const at = chosen.indexOf(id);
          if (at >= 0) chosen.splice(at, 1); else chosen.push(id);
          const on = at < 0;
          card.classList.toggle('selected', on);
          card.setAttribute('aria-checked', on ? 'true' : 'false');
          refresh();
        });
      });
      okBtn.onclick = async () => {
        const picks = chosen.map(id => ({ id, meta: files.find(x => x.file_id === id) }));
        m.hidden = true;
        try {
          if (opts.onPickMany) await opts.onPickMany(picks);
          else for (const p of picks) await opts.onPick(p.id, p.meta);
        } catch (e) { alert(e.message || tr('載入失敗')); }
      };
      return;
    }
    grid.querySelectorAll('.ws-pick-card').forEach(card => {
      card.addEventListener('click', async () => {
        const id = card.dataset.id;
        const meta = files.find(x => x.file_id === id);
        m.hidden = true;
        try { await opts.onPick(id, meta); }
        catch (e) { alert(e.message || tr('載入失敗')); }
      });
    });
  }

  // Wire a 「存至工作區」 button for direct-download tools. `specFn` runs on
  // click and returns {url|blob, name, tool}. `saveToWorkspace` can fetch a
  // blob: URL just as well as a server URL, so the same anchor.href works for
  // both client-blob and server-file downloads.
  function attachWorkspaceSave(btn, specFn) {
    if (!btn || !window.saveToWorkspace || !workspaceOn()) { if (btn) btn.hidden = true; return; }
    btn.hidden = false;
    btn.disabled = false;
    const orig = btn.dataset.wsOrig || (btn.dataset.wsOrig = btn.innerHTML);
    btn.innerHTML = orig;
    btn.onclick = async () => {
      btn.disabled = true;
      try {
        const s = await specFn();
        const res = await window.saveToWorkspace(s, s.name, s.tool);
        const dup = res && res.duplicate;
        btn.innerHTML = tr('已存至工作區');
        if (window.showToast) window.showToast(
          dup ? tr('已存至工作區（工作區已有同名檔，已另存一份）') : tr('已存至工作區'), 'ok');
      } catch (e) {
        btn.disabled = false;
        (window.showAlert || window.alert)(e.message || tr('存至工作區失敗'));
      }
    };
  }

  // Wire a 「從工作區載入」 button for tools with a CUSTOM upload UI (not the
  // shared file_upload component). On pick it sets the given <input type=file>
  // and dispatches a 'change' event, so the tool's existing handler runs.
  function attachWorkspaceLoadButton(btn, inputEl, opts) {
    opts = opts || {};
    if (!btn || !inputEl || !window.openWorkspacePicker || !workspaceOn()) {
      if (btn) btn.hidden = true;
      return;
    }
    const exts = (opts.accept && opts.accept.length)
      ? opts.accept : workspaceAcceptExts(inputEl.getAttribute('accept') || '',
          (btn.dataset && btn.dataset.wsExts) || '');
    if (!exts.length) { btn.hidden = true; return; }
    // 收多個檔的上傳框（`<input multiple>`）可以一次選多個 —— 一份一份點太慢
    // （2026-10-28 客戶建議，掃描拼合一次要正反面兩個檔）。
    const setFiles = (list) => {
      try { const dt = new DataTransfer(); list.forEach(f => dt.items.add(f)); inputEl.files = dt.files; } catch (_e) {}
      inputEl.dispatchEvent(new Event('change', { bubbles: true }));
    };
    btn.addEventListener('click', (e) => {
      e.preventDefault(); e.stopPropagation();
      openWorkspacePicker({
        accept: exts,
        multiple: !!inputEl.multiple,
        onPick: async (id, meta) => setFiles([await workspaceFileAsFile(id, meta)]),
        onPickMany: async (picks) => setFiles(await workspaceFilesAsFiles(picks)),
      });
    });
    takeHandoff(exts, !!inputEl.multiple, setFiles);
  }

  // 「我的工作區 → 交給工具」帶過來的檔（`?from_ws=<id>[,<id>…]`，v1.17.71）：自己寫上傳框的工具
  // （圖片轉 PDF、掃描拼合、電子發票、名片辨識…）也接收 —— 原本只有共用上傳元件收，選單上就少了這些工具
  // （使用者 2026-12-14：選圖片時圖片轉 PDF 不在清單上）。一頁只有第一個接收者拿（`__jtHandoffClaimed`，
  // 跟共用上傳元件同一個旗標）。網址先清掉（重新整理不再抓一次）；伺服器端 `/workspace/file/` 本來就驗歸屬。
  function takeHandoff(exts, multiple, setFiles) {
    if (window.__jtHandoffClaimed) return;
    let ids;
    try {
      const raw = new URLSearchParams(window.location.search).get('from_ws') || '';
      ids = raw.split(',').filter((v) => /^[A-Za-z0-9_-]{6,64}$/.test(v)).slice(0, 50);
    } catch (_e) { return; }
    if (!ids.length) return;
    window.__jtHandoffClaimed = true;
    try {
      const u = new URL(window.location.href);
      ['from_ws', 'from_job', 'from_name'].forEach((k) => u.searchParams.delete(k));
      window.history.replaceState({}, '', u.toString());
    } catch (_e) { /* 清不掉不影響功能 */ }
    (async () => {
      try {
        const r = await fetch('/workspace/api/list');
        if (!r.ok) throw new Error();
        const byId = {};
        ((await r.json()).files || []).forEach((f) => { byId[f.file_id] = f; });
        // 編號用伺服器清單回來的那一份（網址上的只拿來比對），不把網址的值直接接進請求
        let picks = ids.filter((id) => byId[id]).map((id) => ({ id: byId[id].file_id, meta: byId[id] }))
          .filter((p) => exts.includes(String(p.meta.ext || '').replace('.', '').toLowerCase()));
        if (!multiple) picks = picks.slice(0, 1);
        const skipped = (multiple ? ids.length : 1) - picks.length;
        if (!picks.length) {
          (window.showAlert || window.alert)(tr('這個工具不接受這種檔案格式，或檔案已經刪除。'));
          return;
        }
        if (skipped > 0 && window.showAlert) {
          window.showAlert(tr('有 {0} 個檔案沒帶過來（已刪除，或這個工具不收那種格式）。').replace('{0}', skipped));
        }
        setFiles(await workspaceFilesAsFiles(picks));
      } catch (_e) {
        (window.showAlert || window.alert)(tr('上一個工具的檔案取不到了（可能已刪除或過期），請重新上傳。'));
      }
    })();
  }

  // 把這個工具的產出送去**另一個工具**繼續處理。
  //
  // 走**我的工作區**當中轉：檔案是持久的，重啟、隔天回來都還在，使用者也
  // 看得到、刪得掉。之後要把多個工具串成工作流程也是走這條路，所以接口
  // 一開始就做成通用的（給 toolId 就好，不綁任何特定工具）。
  //
  // 工作區被管理員停用時退回作業結果（`from_job`）—— 那條路作業會過期、
  // 重啟後也不在，所以只當退路。
  //
  //   spec: {jobId} | {blob} | {url}   —— 與 saveToWorkspace 相同
  //         另外可以帶 `fallbackJobId`：送 blob / url 的工具，工作區沒開時改帶這件作業的結果
  //         （轉逐字稿送的是畫面上那份 JSON，作業結果是同一個檔，改過的發言者名字也在裡面）
  //
  // 帶不過去時**丟出錯誤**，呼叫端要接住並講出來 —— 沒接的話使用者按了沒反應。
  async function handoffToTool(toolId, spec, name, fromTool) {
    const qs = new URLSearchParams();
    if (name) qs.set('from_name', name);
    let usedWorkspace = false;
    if (workspaceOn()) {
      try {
        const res = await saveToWorkspace(spec, name, fromTool || '');
        const fid = res && res.file && (res.file.id || res.file.file_id);
        if (fid) { qs.set('from_ws', fid); usedWorkspace = true; }
      } catch (_e) {
        // 存檔失敗（額度滿了、格式不收…）—— 不要卡住使用者，改走作業結果
      }
    }
    if (!usedWorkspace) {
      const jid = spec && (spec.jobId || spec.fallbackJobId);
      if (!jid) {
        throw new Error(tr('工作區沒有開，這份內容帶不過去 —— 請先下載，再到那個工具上傳。'));
      }
      qs.set('from_job', jid);
    }
    window.location.href = '/tools/' + toolId + '/?' + qs.toString();
  }

  window.handoffToTool = handoffToTool;
  window.workspaceOn = workspaceOn;
  window.openWorkspacePicker = openWorkspacePicker;
  window.attachWorkspaceSave = attachWorkspaceSave;
  window.attachWorkspaceLoadButton = attachWorkspaceLoadButton;
  window.workspaceFileAsFile = workspaceFileAsFile;
  window.workspaceFilesAsFiles = workspaceFilesAsFiles;
  window.saveToWorkspace = saveToWorkspace;
  window.workspaceAcceptExts = workspaceAcceptExts;
  window.workspaceNoPreviewHtml = noPreviewHtml;
})();
