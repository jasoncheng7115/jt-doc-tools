// 把失敗的回應整理成一句給人看的話：取出 JSON 的 `detail`（`message` / `error`），照介面語言顯示。
// 不可以直接顯示 `await r.text()` —— 使用者會看到 `{"detail":"…"}` 整串 JSON。
//
// 用法：
//   if (!r.ok) return alert(tr('失敗：') + await jtdtError(r));
//
// 不會丟例外；讀不到內容就只給狀態碼。
window.jtdtError = async function(response) {
  try {
    // 413 要說得出是哪一段擋的（本系統的上限，或網站前面的反向代理）
    if (response.status === 413 && window.friendlyServerError) return await window.friendlyServerError(response);
    const raw = await response.text();
    const http = `HTTP ${response.status} ${response.statusText || ''}`.trim();
    if (!raw) return http;
    let j = null;
    try { j = JSON.parse(raw); } catch (_) { /* 不是 JSON */ }
    if (j && typeof j === 'object') {
      let d = j.detail || j.message || j.error;
      if (Array.isArray(d)) d = d[0] && (d[0].msg || d[0].message);      // 參數驗證失敗（422）
      else if (d && typeof d === 'object') d = d.message || d.detail || d.error || d.reason;
      return typeof d === 'string' && d ? tr(d) : http;
    }
    if (/^\s*</.test(raw)) return tr('伺服器錯誤（HTTP {0}）', response.status);   // 整頁 HTML 對使用者沒有用
    return tr(raw);
  } catch (e) {
    return tr('HTTP {0}（無法讀取錯誤訊息：{1}）', response.status, e.message);
  }
};
