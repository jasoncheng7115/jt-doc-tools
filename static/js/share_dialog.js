// 工作區檔案分享對話框（v1.17.70；標記與樣式在 templates/components/share_dialog.html）。
// 「我的工作區」與辦公文件編輯器共用：window.ShareDialog.open(file_id, 檔名, { onChange(share) })。
// 對象搜尋、每個對象「可下載」「可編輯」、到期日、複製連結、撤銷都打 /workspace/api/share*（只給擁有者）。
(function () {
  if (!document.getElementById('wssDlg')) return;
  const WSS = { fileId: null, share: null, members: [], maxDays: 30, pick: [], onChange: null };
  const wssIcon = n => document.getElementById('wssIcons').content.querySelector('[data-icon="' + n + '"]').firstElementChild.cloneNode(true);
  const WSS_TYPE = { user: tr('使用者'), group: tr('群組'), ou: tr('組織單位') };
  function _ymd(d) { return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0'); }
  function wssRenderMembers() {
    const ul = document.getElementById('wssMembers');
    ul.textContent = '';
    WSS.members.forEach((m, i) => {
      const li = document.createElement('li');
      const ty = document.createElement('span'); ty.className = 'ty'; ty.textContent = WSS_TYPE[m.type] || m.type;
      const nm = document.createElement('span'); nm.className = 'nm'; nm.textContent = m.name || m.key;
      if (m.detail) nm.title = m.detail;
      const lb = document.createElement('label');
      const cb = document.createElement('input'); cb.type = 'checkbox'; cb.checked = !!m.download;
      cb.addEventListener('change', () => { m.download = cb.checked; });
      lb.appendChild(cb); lb.appendChild(document.createTextNode(tr('可下載')));
      // 辦公文件＋多人共編開著才給「可編輯」：對方用辦公文件編輯器跟你一起改這一份
      const le = document.createElement('label');
      le.hidden = !WSS.coedit;
      const ce = document.createElement('input'); ce.type = 'checkbox'; ce.checked = !!m.edit && WSS.coedit;
      ce.addEventListener('change', () => { m.edit = ce.checked; });
      le.appendChild(ce); le.appendChild(document.createTextNode(tr('可編輯')));
      const rm = document.createElement('button'); rm.type = 'button'; rm.title = tr('移除'); rm.setAttribute('aria-label', tr('移除'));
      rm.appendChild(wssIcon('x'));
      rm.addEventListener('click', () => { WSS.members.splice(i, 1); wssRenderMembers(); });
      li.append(ty, nm, le, lb, rm);
      ul.appendChild(li);
    });
    document.getElementById('wssCount').textContent = WSS.members.length;
    document.getElementById('wssEmpty').hidden = WSS.members.length > 0;
  }
  function wssAdd(t, s) {
    if (WSS.members.some(m => m.type === t && m.key === s.key)) return;
    WSS.members.push({ type: t, key: s.key, name: s.name, detail: s.detail, download: false, edit: false });
    wssRenderMembers();
  }
  let _wssTimer = null;
  async function wssSearch() {
    const q = document.getElementById('wssSearch').value.trim();
    const box = document.getElementById('wssPick');
    WSS.pick = [];
    if (!q) { box.hidden = true; box.textContent = ''; return; }
    const r = await fetch('/workspace/api/share-subjects?q=' + encodeURIComponent(q));
    if (!r.ok) { box.hidden = true; return; }
    const d = await r.json();
    if (document.getElementById('wssSearch').value.trim() !== q) return;   // 打字中，已經有更新的查詢
    box.textContent = '';
    [['user', d.users], ['group', d.groups], ['ou', d.ous]].forEach(([t, arr]) => {
      if (!arr || !arr.length) return;
      const h = document.createElement('div'); h.className = 'wss-pick-h'; h.textContent = WSS_TYPE[t];
      box.appendChild(h);
      arr.forEach(s => {
        WSS.pick.push([t, s]);
        const b = document.createElement('button'); b.type = 'button';
        const n = document.createElement('span'); n.className = 'wss-pk-n'; n.textContent = s.name || s.key;
        const det = document.createElement('span'); det.className = 'muted'; det.textContent = s.detail ? ' ' + s.detail : '';
        n.appendChild(det);
        const add = document.createElement('span'); add.className = 'wss-pk-add'; add.appendChild(wssIcon('plus'));
        add.appendChild(document.createTextNode(tr('加入')));
        b.append(n, add);
        b.addEventListener('click', () => wssAdd(t, s));
        box.appendChild(b);
      });
    });
    if (!WSS.pick.length) {
      const no = document.createElement('div'); no.className = 'wss-pick-none'; no.textContent = tr('找不到符合的使用者、群組或組織單位。');
      box.appendChild(no);
    }
    box.hidden = false;
  }
  function wssShowLink() {
    const row = document.getElementById('wssLinkRow');
    const on = !!(WSS.share && WSS.share.id && WSS.share.active !== false);
    row.hidden = !on;
    document.getElementById('wssRevoke').hidden = !on;
    if (on) document.getElementById('wssLink').value = location.origin + '/workspace/shared/' + WSS.share.id;
  }
  async function wssOpen(fileId, name, opts) {
    WSS.onChange = (opts && opts.onChange) || null;
    const r = await fetch('/workspace/api/share/' + encodeURIComponent(fileId));
    if (!r.ok) return alert(await window.friendlyServerError(r, tr('讀取分享設定失敗')));
    const d = await r.json();
    WSS.fileId = fileId; WSS.share = d.share; WSS.maxDays = d.max_days || 30; WSS.coedit = !!d.coedit;
    WSS.members = ((d.share && d.share.targets) || []).map(t => ({ type: t.type, key: t.key, name: t.name, detail: t.detail, download: !!t.download, edit: !!t.edit }));
    document.getElementById('wssCoeditHint').hidden = !WSS.coedit;
    document.getElementById('wssFile').textContent = name;
    document.getElementById('wssSearch').value = '';
    document.getElementById('wssPick').hidden = true;
    const exp = document.getElementById('wssExp');
    const now = new Date();
    exp.min = _ymd(new Date(now.getTime() + 86400000));
    exp.max = _ymd(new Date(now.getTime() + WSS.maxDays * 86400000));
    exp.value = d.share && d.share.expires_at ? _ymd(new Date(d.share.expires_at * 1000)) : _ymd(new Date(now.getTime() + 7 * 86400000));
    document.getElementById('wssExpHint').textContent = tr('最長 {0} 天').replace('{0}', WSS.maxDays);
    wssShowPermanent();
    wssRenderMembers();
    wssShowLink();
    document.getElementById('wssDlg').hidden = false;
    document.getElementById('wssSearch').focus();
  }
  // 管理員設的長期分享：不顯示到期日（不會到期），擁有者照樣可以改對象或撤銷
  function wssShowPermanent() {
    const perm = !!(WSS.share && WSS.share.active && WSS.share.permanent);
    document.getElementById('wssExp').hidden = perm;
    document.getElementById('wssExpHint').hidden = perm;
    document.getElementById('wssPerm').hidden = !perm;
  }
  function wssClose() { document.getElementById('wssDlg').hidden = true; }
  function wssExpiresAt() {
    const v = document.getElementById('wssExp').value;
    if (!v) return 0;
    const [y, m, dd] = v.split('-').map(Number);
    const end = new Date(y, m - 1, dd, 23, 59, 0).getTime() / 1000;
    return Math.min(end, Date.now() / 1000 + WSS.maxDays * 86400);   // 最後一天：到這個時間點為止
  }
  document.getElementById('wssSearch').addEventListener('input', () => { clearTimeout(_wssTimer); _wssTimer = setTimeout(wssSearch, 250); });
  document.getElementById('wssSearch').addEventListener('keydown', (e) => {
    if (e.key !== 'Enter') return;
    e.preventDefault();
    if (WSS.pick.length) wssAdd(WSS.pick[0][0], WSS.pick[0][1]);
  });
  document.getElementById('wssCancel').addEventListener('click', wssClose);
  document.getElementById('wssDlg').addEventListener('click', (e) => { if (e.target.id === 'wssDlg') wssClose(); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !document.getElementById('wssDlg').hidden) wssClose(); });
  document.getElementById('wssCopy').addEventListener('click', async () => {
    const v = document.getElementById('wssLink').value;
    try { await navigator.clipboard.writeText(v); if (window.showToast) window.showToast(tr('已複製連結'), 'ok'); }
    catch (_e) { const inp = document.getElementById('wssLink'); inp.focus(); inp.select(); }
  });
  document.getElementById('wssSave').addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    if (!WSS.members.length) {
      if (!(WSS.share && WSS.share.id)) return alert(tr('請先加入分享對象。'));
      if (!(await window.showConfirm(tr('沒有任何分享對象，儲存後就會撤銷這個分享。'), { title: tr('撤銷分享'), kind: 'warn', okText: tr('撤銷') }))) return;
    }
    btn.disabled = true;
    try {
      const r = await fetch('/workspace/api/share/' + encodeURIComponent(WSS.fileId), {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ targets: WSS.members.map(m => ({ type: m.type, key: m.key, download: !!m.download, edit: !!(m.edit && WSS.coedit) })), expires_at: wssExpiresAt() }),
      });
      if (!r.ok) return alert(await window.friendlyServerError(r, tr('儲存分享失敗')));
      WSS.share = (await r.json()).share;
      wssShowLink();
      wssShowPermanent();
      if (window.showToast) window.showToast(WSS.members.length ? tr('已儲存分享，對方會收到通知') : tr('已撤銷分享'), 'ok');
      if (WSS.onChange) WSS.onChange(WSS.share);
    } finally { btn.disabled = false; }
  });
  document.getElementById('wssRevoke').addEventListener('click', async () => {
    if (!(await window.showConfirm(tr('撤銷後所有對象立刻打不開這個檔案。'), { title: tr('撤銷分享'), kind: 'danger', okText: tr('撤銷') }))) return;
    const r = await fetch('/workspace/api/share/' + encodeURIComponent(WSS.fileId), { method: 'DELETE' });
    if (!r.ok) return alert(await window.friendlyServerError(r, tr('撤銷分享失敗')));
    WSS.share = null; WSS.members = [];
    wssRenderMembers(); wssShowLink(); wssClose();
    if (WSS.onChange) WSS.onChange(null);
  });

  window.ShareDialog = { open: wssOpen, close: wssClose };
})();
