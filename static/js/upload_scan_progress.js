// 上傳檔案檢查的進度：檔案送到伺服器之後正在掃描病毒碼（ClamAV / Microsoft Defender）或檢查文件規則
// （YARA-X）時，把這件事顯示出來。只有管理員啟用檢查時 base.html 才載入這支。
//
// 做在「請求」那一層（fetch 與 XHR），不是每一頁自己接：帶檔案的 FormData 一律加上編號標頭
// `X-Upload-Scan-Id`，再用同一個編號問伺服器掃到哪裡。文字顯示在正在處理的上傳框裡；
// 頁面沒有上傳框（或上傳框不在處理中）時，顯示在畫面下方的小條。
// 處理完列出通過了哪些檢查；沒掃到的照實說沒掃到。上傳框還看得到檔名就列在檔名下面，
// 已經清空或收起來就顯示在畫面下方並寫出檔名。同一個檔案在同一頁重送（預覽、套用）不重複講。
(function () {
  if (window.jtUploadScan || !window.fetch) return;
  const HEADER = 'X-Upload-Scan-Id';
  const rawFetch = window.fetch;
  const active = new Map();          // 編號 → 目前的文字
  const announced = new Set();       // 已經講過結果的檔案
  const RESULT_MS = 8000;
  let chip = null;
  let notice = null;
  let noticeTimer = 0;
  const noticed = new Map();         // 畫面下方正在顯示的結果

  function filesOf(body) {
    if (!(body instanceof FormData)) return [];
    return Array.from(body.values()).filter((v) => v instanceof File);
  }
  function hasFile(body) { return filesOf(body).length > 0; }
  function sameOrigin(url) {
    try { return new URL(url || '', window.location.href).origin === window.location.origin; }
    catch (e) { return false; }
  }
  function newId() {
    const b = new Uint8Array(16);
    window.crypto.getRandomValues(b);
    return Array.from(b, (x) => x.toString(16).padStart(2, '0')).join('');
  }
  function textOf(p) {
    const many = p.total > 1;
    if (p.stage === 'av') {
      const name = engineName(p);
      return many ? tr('正在掃描病毒碼（{0}），第 {1} / {2} 個檔案…', name, p.index, p.total)
        : tr('正在掃描病毒碼（{0}）…', name);
    }
    if (p.stage === 'rules') {
      return many ? tr('正在檢查文件規則（YARA-X），第 {0} / {1} 個檔案…', p.index, p.total)
        : tr('正在檢查文件規則（YARA-X）…');
    }
    return '';
  }
  function engineName(p) {
    return p.engine === 'defender' ? 'Microsoft Defender' : p.engine === 'amsi' ? tr('主機的防毒軟體') : 'ClamAV';
  }
  // 檢查結果 → [{ok, text}]。被拒收的不列，頁面自己會顯示原因
  function resultLines(p) {
    const c = p.checks || {};
    if (p.stage !== 'done' || c.av === 'blocked') return [];
    const out = [];
    if (c.av === 'passed') out.push({ ok: true, text: tr('病毒碼掃描通過（{0}）', engineName(p)) });
    if (c.av === 'skipped') out.push({ ok: false, text: tr('沒有經過完整的病毒碼掃描（檔案太大、內容看不到或掃描服務沒有回應）') });
    if (c.rules === 'passed') out.push({ ok: true, text: tr('文件規則檢查通過（YARA-X）') });
    if (c.rules === 'flagged') out.push({ ok: false, text: tr('文件規則找到需要留意的內容（不影響使用，已記錄）') });
    const seen = c.rules === 'flagged' ? c.rules_seen : c.rules;      // 有命中也要說有沒有看完整
    if (seen === 'partial') out.push({ ok: false, text: tr('文件規則只檢查了一部分（有密碼，或內容太多、層數太深）') });
    if (seen === 'skipped') out.push({ ok: false, text: tr('沒有經過文件規則檢查') });
    return out;
  }
  // 一條檢查結果：圖示（同 icons.html 的 check / warn）＋文字。上傳框裡（file_upload.js）也用這支
  const ICONS = {
    ok: ['M5 12l5 5L20 7'],
    warn: ['M12 9v4', 'M12 17h.01', 'M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z'],
  };
  function resultNode(l) {
    const kind = l.ok ? 'ok' : 'warn', NS = 'http://www.w3.org/2000/svg';
    const s = document.createElement('span');
    s.className = 'jt-scan-result ' + kind;
    const svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('aria-hidden', 'true');
    ICONS[kind].forEach((d) => { const p = document.createElementNS(NS, 'path'); p.setAttribute('d', d); svg.appendChild(p); });
    const text = document.createElement('span');
    text.textContent = l.text;
    s.append(svg, text);
    return s;
  }
  // 畫面下方的結果：寫出檔名；結果一樣的檔案合成一組
  function notify(entries) {
    if (!notice) {
      notice = document.createElement('div');
      notice.className = 'jt-scan-chip jt-scan-notice';
      notice.setAttribute('role', 'status');
      notice.hidden = true;
      document.body.appendChild(notice);
    }
    if (notice.hidden) noticed.clear();
    entries.forEach((e) => noticed.set(e.key, e));
    const groups = new Map();
    noticed.forEach((e) => {
      const k = e.lines.map((l) => l.text).join('|');
      if (!groups.has(k)) groups.set(k, { names: [], lines: e.lines });
      groups.get(k).names.push(...e.names);
    });
    notice.textContent = '';
    groups.forEach((g) => {
      const name = document.createElement('div');
      name.className = 'jt-scan-file';
      name.textContent = g.names.length > 1 ? tr('{0} 個檔案：{1}', g.names.length, g.names.join(tr('、'))) : g.names[0];
      notice.appendChild(name);
      g.lines.forEach((l) => {
        notice.appendChild(resultNode(l));
      });
    });
    notice.hidden = false;
    clearTimeout(noticeTimer);
    noticeTimer = setTimeout(() => { notice.hidden = true; }, RESULT_MS);
  }
  const visible = (z) => z.isConnected && z.offsetParent !== null;
  function busyZones() {
    return [...document.querySelectorAll('.file-upload .drop-zone.uploading')].filter((z) => z._jtFu && visible(z));
  }
  async function finish(id, zones, sig, names) {
    const r = await rawFetch('/upload-scan/progress/' + id + '?wait=false', { headers: { Accept: 'application/json' } });
    if (!r.ok) return;
    const lines = resultLines(await r.json());
    if (!lines.length) return;
    const entry = { key: sig, names: names, lines: lines };
    zones.forEach((z) => z._jtFu.addScanResult(entry));
    // 同一個檔案重送（預覽、套用）不重複講；從上傳框送出的是使用者自己再挑一次，照樣講
    const known = announced.has(sig) && !zones.size;
    announced.add(sig);
    if (known) return;
    // 有些頁面收到檔案就把上傳框清空或收起來：框裡看不到檔名了，改在畫面下方講
    setTimeout(() => { if (![...zones].some((z) => z._jtFu.showsFile())) notify([entry]); }, 400);
  }
  function render() {
    let text = '';
    active.forEach((t) => { if (t) text = t; });
    let shown = false;
    document.querySelectorAll('.file-upload .drop-zone').forEach((z) => {
      if (!z._jtFu) return;
      const here = !!text && z.classList.contains('uploading') && z.offsetParent !== null;
      z._jtFu.setScanText(here ? text : '');
      shown = shown || here;
    });
    if (text && !shown) {
      if (!chip) {
        chip = document.createElement('div');
        chip.className = 'jt-scan-chip';
        chip.setAttribute('role', 'status');
        const s = document.createElement('span');
        s.className = 'jtdt-spinner';
        chip.append(s, document.createElement('span'));
        document.body.appendChild(chip);
      }
      chip.lastChild.textContent = text;
      chip.hidden = false;
    } else if (chip) {
      chip.hidden = true;
    }
  }
  function start(id, body) {
    const ctl = new AbortController();
    const names = filesOf(body).map((f) => f.name);
    const sig = filesOf(body).map((f) => [f.name, f.size, f.lastModified].join('/')).join('|');
    const zones = new Set(busyZones());
    setTimeout(() => busyZones().forEach((z) => zones.add(z)), 0);   // 有些頁面送出之後才標成處理中
    active.set(id, '');
    (async () => {
      let after = 0;
      while (active.has(id)) {
        const r = await rawFetch('/upload-scan/progress/' + id + '?after=' + after,
          { signal: ctl.signal, headers: { Accept: 'application/json' } });
        if (!r.ok || !active.has(id)) return;
        const p = await r.json();
        if (!active.has(id)) return;
        if (p.seq > after) { after = p.seq; active.set(id, textOf(p)); render(); }
        if (p.stage === 'done') return;
      }
    })().catch(() => {});             // 問不到進度不影響上傳本身
    return function stop() {
      if (!active.delete(id)) return;
      ctl.abort();
      render();
      finish(id, zones, sig, names).catch(() => {});
    };
  }

  window.fetch = function (input, init) {
    const url = typeof input === 'string' ? input : (input && (input.url || input.href)) || '';
    if (!init || !hasFile(init.body) || !sameOrigin(url)) return rawFetch.apply(this, arguments);
    const id = newId();
    const headers = new Headers(init.headers || {});
    headers.set(HEADER, id);
    const p = rawFetch.call(this, input, Object.assign({}, init, { headers: headers }));
    const stop = start(id, init.body);
    p.then(stop, stop);
    return p;
  };

  const XO = XMLHttpRequest.prototype.open;
  const XS = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method, url) {
    this._jtScanUrl = String(url || '');
    return XO.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function (body) {
    if (hasFile(body) && sameOrigin(this._jtScanUrl)) {
      const id = newId();
      this.setRequestHeader(HEADER, id);
      let stop = null;
      let ended = false;
      this.upload.addEventListener('load', () => { if (!ended && !stop) stop = start(id, body); }, { once: true });
      this.addEventListener('loadend', () => { ended = true; if (stop) stop(); }, { once: true });
    }
    return XS.apply(this, arguments);
  };

  window.jtUploadScan = { render: render, notify: notify, resultNode: resultNode };
})();
