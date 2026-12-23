// 使用者卡片（v1.17.70，使用者 2026-12-13）：滑鼠移到人名上（或用鍵盤移過去）彈出一張小卡片，顯示顯示名稱、帳號、
// 認證來源 —— 同時接了好幾種認證（本機、LDAP、AD、SSO）、剛好同名的人才分得出來。
//
//   UserCard.attach(元素, {name, account, source})   伺服器給的 `owner_info` 直接丟進來
//   UserCard.make({name, account, source})            產生一個已經掛好卡片的 <span>
//
// 只用 textContent 組卡片（名字是使用者資料），位置用 position:fixed 算，不寫 inline style 以外的東西。
(function () {
  const LABEL = {
    local: () => tr('本機帳號'), ldap: () => 'LDAP', ad: () => 'Active Directory',
    oidc: () => tr('SSO（OIDC）'), saml: () => tr('SSO（SAML）'), off: () => tr('單機模式'),
  };
  let card = null;
  let hideTimer = null;

  function initials(name) { return (String(name || '').replace(/\s+/g, '').slice(0, 2) || '?').toUpperCase(); }

  function build(info) {
    const c = document.createElement('div');
    c.className = 'uc-card';
    c.setAttribute('role', 'tooltip');
    const av = document.createElement('span');
    av.className = 'uc-av uc-' + (LABEL[info.source] ? info.source : 'other');
    av.textContent = initials(info.name || info.account);
    const body = document.createElement('div'); body.className = 'uc-body';
    const nm = document.createElement('div'); nm.className = 'uc-name'; nm.textContent = info.name || info.account || '';
    const ac = document.createElement('div'); ac.className = 'uc-account'; ac.textContent = info.account || '';
    const src = document.createElement('span'); src.className = 'uc-src';
    src.textContent = (LABEL[info.source] ? LABEL[info.source]() : (info.source || ''));
    body.append(nm, ac);
    if (src.textContent) body.append(src);
    c.append(av, body);
    return c;
  }

  function show(el, info) {
    clearTimeout(hideTimer);
    hide(true);
    card = build(info);
    card.id = 'ucCard';
    document.body.appendChild(card);
    const r = el.getBoundingClientRect();
    const w = card.offsetWidth, h = card.offsetHeight;
    let top = r.bottom + 6;
    if (top + h > window.innerHeight - 8) top = Math.max(8, r.top - h - 6);
    const left = Math.max(8, Math.min(r.left, window.innerWidth - w - 8));
    card.style.top = Math.round(top) + 'px';
    card.style.left = Math.round(left) + 'px';
    el.setAttribute('aria-describedby', 'ucCard');
  }

  function hide(now) {
    if (!card) return;
    const kill = () => { if (card) { card.remove(); card = null; } };
    if (now) kill(); else hideTimer = setTimeout(kill, 80);
  }

  function attach(el, info) {
    if (!el || !info || !(info.account || info.name)) return el;
    el.classList.add('uc-name-link');
    el.tabIndex = 0;
    el.addEventListener('mouseenter', () => show(el, info));
    el.addEventListener('focus', () => show(el, info));
    el.addEventListener('mouseleave', () => hide());
    el.addEventListener('blur', () => hide());
    return el;
  }

  function make(info) {
    const s = document.createElement('span');
    s.textContent = (info && (info.name || info.account)) || '';
    return attach(s, info);
  }

  window.addEventListener('scroll', () => hide(true), true);
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') hide(true); });
  window.UserCard = { attach, make };
})();
