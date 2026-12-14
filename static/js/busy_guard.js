// 處理中的按鈕：按下去送出請求就變成不可按，處理完才恢復（全站共用，base.html 載入）。
//
// 為什麼放在全站、不是每一頁自己寫：工具頁有九十幾個，自己寫的只有一部分，
// 沒寫的那些連按兩下就送兩次轉檔（使用者 2026-12-14 回報）。這裡在「請求」那一層接手：
//
//   * 記住最近一次按下的按鈕（對話框裡的確定 / 取消不算，那是在替原本那顆按鈕確認）；
//   * 按下後 3 秒內送出的 POST / PUT / PATCH / DELETE（fetch 或 XHR）就算那顆按鈕的，
//     送出時把按鈕設成 disabled，請求結束 0.4 秒後才恢復（接著送下一個請求的不會中間閃一下）；
//   * 請求回來接著交給 JobProgress 追蹤作業的，等作業結束（完成 / 失敗 / 停止）才恢復；
//   * 頁面自己已經先設成 disabled 的按鈕不接手（那些頁面有自己的恢復時機，接手會提早放開）；
//   * 同一顆主要按鈕 0.8 秒內、第一下的請求還沒送出就按第二下，直接擋掉；
//   * 一般表單送出（整頁換掉）也擋第二次；從上一頁回來時恢復。
//
// 不要這個行為的按鈕加 `data-no-busy`（自己或上層元素）。
(function () {
  if (window.jtBusy) return;
  const FRESH_MS = 3000;       // 按下到送出請求之間允許的時間（中間可能先讀檔、先問伺服器）
  const RELEASE_MS = 400;      // 請求結束到恢復的緩衝：接著交給 JobProgress 的就不會先放開
  const DOUBLE_MS = 800;       // 主要按鈕的連按判斷
  let last = null;             // { btn, t }
  const BTN_SEL = 'button, input[type=submit], input[type=button]';

  function now() { return (window.performance && performance.now) ? performance.now() : Date.now(); }
  function exempt(b) { return !!(b.closest && b.closest('[data-no-busy]')); }

  function hold(b) {
    if (!b || !b.isConnected || exempt(b)) return false;
    if (!b._jtBusy) {
      if (b.disabled) return false;                 // 頁面自己管
      b._jtBusy = true;
      b._jtCount = 0;
      b._jtJobs = new Set();
      b.disabled = true;
      b.classList.add('jt-busy');
      b.setAttribute('aria-busy', 'true');
    }
    if (b._jtTimer) { clearTimeout(b._jtTimer); b._jtTimer = null; }
    b._jtCount += 1;
    return true;
  }
  function release(b) {
    if (!b._jtBusy || b._jtCount > 0 || (b._jtJobs && b._jtJobs.size)) return;
    b._jtBusy = false;
    b.disabled = false;
    b.classList.remove('jt-busy');
    b.removeAttribute('aria-busy');
    if (last && last.btn === b) last = null;        // 這一次按下已經處理完，之後的背景請求不再算它的
  }
  function unhold(b) {
    if (!b._jtBusy) return;
    b._jtCount = Math.max(0, b._jtCount - 1);
    if (b._jtCount === 0) {
      if (b._jtTimer) clearTimeout(b._jtTimer);
      b._jtTimer = setTimeout(() => { b._jtTimer = null; release(b); }, RELEASE_MS);
    }
  }
  function busyButtons() { return [...document.querySelectorAll('.jt-busy')].filter((b) => b._jtBusy); }

  // 這次請求算不算剛剛按下的那顆按鈕的
  function claim(method) {
    const m = String(method || 'GET').toUpperCase();
    if (m === 'GET' || m === 'HEAD' || m === 'OPTIONS') return null;
    if (!last) return null;
    if (now() - last.t > FRESH_MS && !last.btn._jtBusy) { last = null; return null; }
    if (last.page) return null;
    last.sent = true;                               // 這一下的請求已經送出：之後再按就不是「連按」了
    // 送出時按鈕已經是 disabled ＝ 頁面自己在管（有自己的恢復時機）。這一下之後的請求
    // （例如結果回來之後順手存偏好）也都不接手，否則頁面放開之後又被鎖一下
    if (!last.btn._jtBusy && last.btn.disabled) { last.page = true; return null; }
    return hold(last.btn) ? last.btn : null;
  }

  document.addEventListener('click', (e) => {
    const b = e.target && e.target.closest ? e.target.closest(BTN_SEL) : null;
    if (!b) return;
    // 本站確認 / 輸入對話框（modal.js）：在替原本那顆按鈕確認 —— 延長它的時效，不換人
    if (b.closest('.modal-overlay')) { if (last) last.t = now(); return; }
    if (exempt(b)) { last = null; return; }
    // 只擋「上一下的請求還沒送出」的空檔（先讀檔、先問伺服器那段）；請求已經送出的，
    // 按鈕要嘛正在處理中（已經不能按）、要嘛處理完了，再按就是新的一次
    if (last && last.btn === b && !last.sent && b.classList.contains('btn-primary')
        && now() - last.t < DOUBLE_MS) {
      e.preventDefault();
      e.stopImmediatePropagation();
      return;
    }
    last = { btn: b, t: now() };
  }, true);

  // ---- fetch
  const _fetch = window.fetch;
  if (_fetch) {
    window.fetch = function (input, init) {
      let method = init && init.method;
      if (!method && input && typeof input === 'object' && input.method) method = input.method;
      const b = claim(method);
      const p = _fetch.apply(this, arguments);
      if (b) p.then(() => unhold(b), () => unhold(b));
      return p;
    };
  }

  // ---- XHR（上傳進度條用的 uploadWithProgress 走這條）
  const XO = XMLHttpRequest.prototype.open;
  const XS = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method) {
    this._jtMethod = method;
    return XO.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function () {
    const b = claim(this._jtMethod);
    if (b) this.addEventListener('loadend', () => unhold(b), { once: true });
    return XS.apply(this, arguments);
  };

  // ---- 一般表單送出（整頁換掉）：頁面沒攔下來的才算。延後一拍再設 disabled，
  // 否則按鈕的 name / value 不會跟著送出。
  window.addEventListener('submit', (e) => {
    if (e.defaultPrevented) return;
    const b = e.submitter;
    if (!b || exempt(b) || b.disabled) return;
    setTimeout(() => { if (!b.disabled) { b._jtBusy = true; b._jtCount = 1; b._jtJobs = new Set(); b.disabled = true; b.classList.add('jt-busy'); } }, 0);
  });
  // 從上一頁回來（bfcache）：頁面原封不動回來，按鈕還是不能按 → 全部放開
  window.addEventListener('pageshow', (e) => {
    if (!e.persisted) return;
    busyButtons().forEach((b) => { b._jtCount = 0; if (b._jtJobs) b._jtJobs.clear(); release(b); });
  });

  window.jtBusy = {
    // JobProgress 開始追蹤作業：正在處理中的按鈕等這個作業結束才恢復
    jobStart(jp) { busyButtons().forEach((b) => b._jtJobs.add(jp)); },
    jobEnd(jp) {
      busyButtons().forEach((b) => {
        if (b._jtJobs.delete(jp) && !b._jtJobs.size && b._jtCount === 0 && !b._jtTimer) release(b);
      });
    },
    // 頁面要自己控制時（不是經 fetch / XHR 的長處理）：jtBusy.hold(btn) … jtBusy.done(btn)
    hold(btn) { return hold(btn); },
    done(btn) { if (btn && btn._jtBusy) { btn._jtCount = Math.max(0, btn._jtCount - 1); release(btn); } },
  };
})();
