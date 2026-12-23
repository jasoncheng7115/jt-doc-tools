/* 前端字串翻譯。
 *
 * 樣板的 `{{ tr('…') }}` 是**伺服器端渲染時**求值的，JS 執行期拿不到 ——
 * 按鈕文字、錯誤訊息、動態插進 DOM 的說明都得走這一支。
 *
 * 用法與樣板端一致：key 就是繁體中文原文。
 *
 *     btn.textContent = tr('開始轉換');
 *
 * 查不到就原樣回傳中文 —— 這一點很重要：
 *   * 繁體中文底下字典**是空的**（連載都不用載），所以零風險零成本；
 *   * 英文底下漏翻的字串會顯示中文，而不是顯示 key 或空白。
 *
 * 帶變數的句子**一律參數化**，不可以把內插後的整句當 key（內插值一變就查不到）：
 *
 *     tr('已選：{0}', file.name)
 *
 * （舊寫法 `tr('已選：{0}').replace('{0}', file.name)` 也還能用。）
 */
/* 伺服器送來的**作業訊息**是先內插好的（`完成（3 份）`）——
 * 它在背景執行緒裡產生，那時候沒有 request、不知道使用者的語言，所以
 * 只能送中文，由這裡翻。但內插過的整句永遠查不到字典。
 *
 * 所以查不到時再試一次：把**連續數字換成 `{0}` `{1}`…** 之後查，
 * 查到就把數字填回去。`完成（3 份）` → 查 `完成（{0} 份）` → 
 * `Done ({0} file(s))` → `Done (3 file(s))`。
 *
 * **只在第一次查不到時才做**，而且字典裡沒有那把參數化的鍵就原樣回傳 ——
 * 也就是「最壞的情況跟現在一樣」，不會把不該動的句子改掉。
 *
 * 變數不是數字的句子（檔名、例外名稱）再由 `byTemplate()` 認一次。前端自己組的句子
 * 仍然要寫成 `tr('已上傳 {0}（{1} KB）', name, kb)`，不要靠這兩個退路。
 */
(function () {
  window.__I18N__ = window.__I18N__ || {};
  var DIGITS = /\d[\d,.]*/g;

  function byNumberPattern(s) {
    var vals = [];
    var i = 0;
    var key = s.replace(DIGITS, function (m) { vals.push(m); return '{' + (i++) + '}'; });
    if (!vals.length || key === s) return null;
    var v = window.__I18N__[key];
    if (typeof v !== 'string' || !v) return null;
    return v.replace(/\{(\d+)\}/g, function (m, n) {
      return vals[Number(n)] !== undefined ? vals[Number(n)] : m;
    });
  }

  /* 伺服器用變數組好的句子（`轉換失敗：<例外>`）認回帶 `{0}` 的鍵，規則與伺服器端
   * `i18n._by_template` 相同：固定文字至少 4 個中文字（或 2 個中文字加其他字元共 6 個）、變數最多 5 個、固定文字多的先比。
   * 查不到的字串記下來，同一句不重比。 */
  var HAN = /[\u3400-\u9fff]/g, templates = null, misses = {};
  function buildTemplates() {
    templates = [];
    Object.keys(window.__I18N__).forEach(function (key) {
      var parts = key.split(/\{(\d+)\}/), lits = [], order = [], rx = '';
      if (parts.length < 3 || parts.length > 11) return;
      for (var i = 0; i < parts.length; i++) {
        if (i % 2) { if (order.indexOf(parts[i]) >= 0) return; order.push(parts[i]); rx += '([\\s\\S]+?)'; }
        else { lits.push(parts[i]); rx += parts[i].replace(/[.*+?^${}()|[\]\\\/-]/g, '\\$&'); }
      }
      var flat = lits.join('').replace(/\s+/g, ''), han = (flat.match(HAN) || []).length;
      if (han < 4 && !(han >= 2 && flat.length >= 6)) return;
      lits.sort(function (a, b) { return b.length - a.length; });
      templates.push({ han: han, lit: lits[0], rx: rx, order: order, key: key });
    });
    templates.sort(function (a, b) { return b.han - a.han; });
  }
  function byTemplate(s) {
    if (s.length > 600 || s.search(HAN) < 0 || misses[s]) return null;
    if (!templates) buildTemplates();
    for (var i = 0; i < templates.length; i++) {
      var t = templates[i];
      if (s.indexOf(t.lit) < 0) continue;
      if (typeof t.rx === 'string') t.rx = new RegExp('^' + t.rx + '$');
      var m = t.rx.exec(s);
      if (!m) continue;
      var got = {};
      t.order.forEach(function (n, j) { got[n] = lookup(m[j + 1]) || m[j + 1]; });
      return window.__I18N__[t.key].replace(/\{(\d+)\}/g, function (x, n) { return got[n] !== undefined ? got[n] : x; });
    }
    misses[s] = 1;
    return null;
  }

  function lookup(s) {
    var v = window.__I18N__[s];
    return typeof v === 'string' && v ? v : byNumberPattern(s);
  }

  /* 作業訊息常常是「一句話（補充）」或用頓號 / 逗號串起來的幾段（`產生文件 1/3 頁（pdf2docx）`、
   * `完成（3 頁，處理 2 頁）`、`完成：12 KB、對齊率 98%`）。整句認不得時拆開各自查，
   * **每一段都查得到才換**，有一段查不到就當作拆不開，不會變成中英夾雜。要排在 `byTemplate()` 前面，
   * 不然 `完成（{0} 頁）` 這種樣式會把中間好幾段一起吃進 `{0}`。 */
  var JOIN = { '，': ', ', '、': ', ', '；': '; ' };
  function part(s, depth) {
    return s.search(HAN) < 0 ? s : lookup(s) || byParts(s, depth) || byTemplate(s);
  }
  function byParts(s, depth) {
    if (depth > 3 || s.length > 600 || s.search(HAN) < 0) return null;
    var i, d = 0, cuts = [];
    var ja = typeof document !== 'undefined' && !!document.documentElement && document.documentElement.lang === 'ja';
    i = s.indexOf(' · ');
    if (i > 0) {
      var head = part(s.slice(0, i), depth + 1), tail = head && part(s.slice(i + 3), depth + 1);
      return tail ? head + ' · ' + tail : null;
    }
    if (s.charAt(s.length - 1) === '）') {              // 最外層的那一對括號
      for (i = s.length - 1; i > 0; i--) {
        if (s[i] === '）') d++;
        else if (s[i] === '（' && --d === 0) break;
      }
      var a = i > 0 ? part(s.slice(0, i), depth + 1) : null;
      var b = a && part(s.slice(i + 1, -1), depth + 1);
      if (a && b) return ja ? a + '（' + b + '）' : a + ' (' + b + ')';
    }
    for (i = 0, d = 0; i < s.length; i++) {
      if (s[i] === '（') d++;
      else if (s[i] === '）') d--;
      else if (!d && JOIN[s[i]]) cuts.push(i);
    }
    if (!cuts.length) return null;
    var out = '', from = 0;
    for (i = 0; i <= cuts.length; i++) {
      var to = i < cuts.length ? cuts[i] : s.length;
      var piece = part(s.slice(from, to), depth + 1);
      if (!piece) return null;
      out += piece + (i < cuts.length ? (!ja ? JOIN[s[to]] : s[to] === '，' ? '、' : s[to]) : '');
      from = to + 1;
    }
    return out;
  }

  // `tr('共 {0} 句', n)`：先翻再填值。值裡若剛好有 `{1}` 或 `$&` 也不會被二次代換。
  function fill(v, vals) {
    return v.replace(/\{(\d+)\}/g, function (m, n) {
      return vals[Number(n)] !== undefined ? String(vals[Number(n)]) : m;
    });
  }

  window.tr = function (s) {
    if (typeof s !== 'string') return s;
    var v = window.__I18N__[s];
    if (typeof v !== 'string' || !v) v = byNumberPattern(s) || byParts(s, 0) || byTemplate(s) || s;
    return arguments.length > 1 ? fill(v, Array.prototype.slice.call(arguments, 1)) : v;
  };
})();
