// 重要的動作要先確認是本人（規則在 app/core/reauth.py）。
// `jtFetch(網址, 設定)` 跟 fetch 一樣用；伺服器說要確認時，問完再自動重送一次。取消就回原本那個 403，
// 並標上 `jtAsked`：已經問過了，畫面不必再跳一次錯誤訊息。
(function () {
  'use strict';
  async function needs(r) {
    if (r.status !== 403) return null;
    try { var j = await r.clone().json(); if (j.code === 'PASSWORD_EXPIRED') { location.href = '/password-expired'; return null; } return j.code === 'REAUTH_REQUIRED' ? (j.detail || {}).method || 'browser' : null; }
    catch (_e) { return null; }
  }
  // 回 true ＝ 已經確認
  async function ask(method) {
    if (method !== 'totp' && method !== 'password') {
      await window.showAlert(tr('這個動作要先確認是你本人。請登出後重新登入，登入後 10 分鐘內就可以做；也可以先啟用兩步驟驗證，以後改輸入驗證碼。'),
        { title: tr('確認身分'), kind: 'warn' });
      return false;
    }
    var text = method === 'totp' ? tr('請輸入驗證 App 顯示的 6 位數驗證碼。') : tr('請輸入你的登入密碼。');
    for (var note = ''; ;) {
      var v = await window.showPrompt((note ? note + '\n' : '') + text, {
        title: tr('確認身分'), kind: note ? 'warn' : 'info', okText: tr('確認'),
        inputType: method === 'password' ? 'password' : 'text' });
      if (v === null || v === undefined) return false;
      if (!v.trim()) { note = ''; continue; }
      var r = await fetch('/me/reauth', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ answer: v }) });
      if (r.ok) return true;
      var j = await r.json().catch(function () { return {}; });
      note = tr(j.message || '確認失敗，請再試一次');
      if (j.code === 'login' || r.status === 429 || r.status === 401 || r.status === 503) { await window.showAlert(note, { title: tr('確認身分'), kind: 'danger' }); return false; }
    }
  }
  window.jtFetch = async function (url, init) {
    var r = await fetch(url, init), how = await needs(r);
    if (!how) return r;
    if (await ask(how)) return fetch(url, init);
    r.jtAsked = true;
    return r;
  };
})();
