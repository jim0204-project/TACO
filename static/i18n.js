/* 介面語言（繁體中文／English）
   介面程式只寫中文；選英文時，這裡把畫面上的文字照 en.json 換成英文，沒收錄的維持中文。
   en.json 的 {} 代表會變的內容；英文要換順序時寫 {1} {2}。漏翻用 python tools/i18n_check.py 檢查。 */
(() => {
  const CJK = /[\u4e00-\u9fff]/, SKIP = '.md,.av,.thumb,.tr,textarea,script,style,[data-noi18n]';
  const q = new URLSearchParams(location.search).get('lang');
  let lang = q; try { lang = lang || JSON.parse(localStorage.getItem('tva.lang')); } catch {}
  if (lang !== 'zh' && lang !== 'en') lang = /^zh/i.test(navigator.language || 'zh') ? 'zh' : 'en';
  window.LANG = lang;
  window.LOCALE = lang === 'en' ? 'en-US' : 'zh-TW';
  window.setLang = async l => {
    try { localStorage.setItem('tva.lang', JSON.stringify(l)); } catch {}
    // 在執行 TACO 的電腦上切換時，系統匣選單和 Windows 通知也一起換
    if (['localhost', '127.0.0.1'].includes(location.hostname))
      await fetch('/api/config', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({lang: l})}).catch(() => {});
    location.reload();
  };
  document.documentElement.lang = lang === 'en' ? 'en' : 'zh-Hant';
  window.T = s => s;
  if (lang !== 'en') return;

  let dict = {}, pats = [], heads = [];
  const cache = new Map();
  const norm = s => s.replace(/\s+/g, ' ').trim();
  const rx = s => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  function build(d) {
    dict = d;
    for (const [k, v] of Object.entries(d)) if (/^[・，]/.test(k)) d[k.slice(1)] ??= v.replace(/^[・,]\s*/, '');   // 接在別的字後面的片段，單獨出現也要認得
    for (const [k, v] of Object.entries(d)) {
      if (k.includes('{}')) {
        const lit = k.split('{}');
        pats.push({re: new RegExp('^' + lit.map((x, i) => (i ? (lit[i] === '' && i < lit.length - 1 ? '(\\d[\\d,.]*|[\\s\\S]*?)' : '([\\s\\S]*?)') : '') + rx(x)).join('') + '$'), v, cjk: (k.match(/[\u4e00-\u9fff]/g) || []).length,
          key: lit.reduce((a, b) => b.length > a.length ? b : a, '').trim(), len: lit.join('').length});
      } else if (/[：「]$/.test(k)) heads.push([k, v]);
    }
    pats.sort((a, b) => b.len - a.len);
    heads.sort((a, b) => b[0].length - a[0].length);
  }
  function look(s) {
    if (Object.hasOwn(dict, s)) return dict[s];
    for (const p of pats) {
      if (!s.includes(p.key)) continue;
      const m = p.re.exec(s);
      if (!m) continue;
      const cap = m.slice(1).map(tr);
      if (p.cjk < 4 && cap.some(c => CJK.test(c))) continue;   // 固定文字太短又夾著沒翻的字：多半是影片標題，不動它
      let i = 0;
      return p.v.replace(/\{(\d?)\}/g, (_, n) => cap[n ? n - 1 : i++] ?? '');
    }
    for (const [k, v] of heads) if (s.startsWith(k)) {
      const rest = s.slice(k.length);
      return v + (k.endsWith('「') ? tr(rest.replace(/」$/, '')) + '"' : tr(rest));
    }
    const em = /^([^\w\u4e00-\u9fff「（]+\s?)([\u4e00-\u9fff].*)$/.exec(s);      // 前面帶圖示的字
    if (em && em[1].trim()) { const r = tr(em[2]); if (r !== em[2]) return em[1] + r; }
    for (const sep of ['・', '，']) if (s.includes(sep)) {
      const a = s.split(sep), b = a.map(x => x && CJK.test(x) ? tr(x) : x);
      if (a.some((x, i) => x !== b[i])) return b.join(sep === '，' ? ', ' : sep);
    }
    return null;
  }
  function tr(s) {
    if (!s || !CJK.test(s)) return s;
    if (cache.has(s)) return cache.get(s);
    const n = norm(s);
    let r = s.includes('　') && !Object.hasOwn(dict, n) ? s.split('　').map(tr).join('  ') : look(n);
    if (r == null) r = s.includes('\n') ? s.split('\n').map(tr).join('\n') : s;
    else r = (/^\s/.test(s) ? ' ' : '') + r + (/\s$/.test(s) && !/\s$/.test(r) ? ' ' : '');
    if (cache.size > 20000) cache.clear();
    cache.set(s, r);
    return r;
  }
  const logLine = s => s.split('\n').map(l => { const m = /^(\d\d:\d\d:\d\d )(.*)$/.exec(l); return m ? m[1] + tr(m[2]) : tr(l); }).join('\n');
  const ATTR = ['title', 'placeholder', 'aria-label', 'alt'];
  function text(n) {
    const p = n.parentElement;
    if (!p || !CJK.test(n.data) || p.closest(SKIP)) return;
    const r = p.closest('pre.log') ? logLine(n.data) : tr(n.data);
    if (r !== n.data) n.data = r;
  }
  function attrs(e) {
    for (const a of ATTR) { const v = e.getAttribute(a); if (v && CJK.test(v) && !e.closest('[data-noi18n]')) { const r = tr(v); if (r !== v) e.setAttribute(a, r); } }
  }
  function walk(n) {
    if (n.nodeType === 3) return text(n);
    if (n.nodeType !== 1) return;
    attrs(n); n.querySelectorAll('[title],[placeholder],[aria-label],[alt]').forEach(attrs);
    const w = document.createTreeWalker(n, NodeFilter.SHOW_TEXT);
    for (let t; (t = w.nextNode());) text(t);
  }
  const hide = document.createElement('style');       // 對照表載入前先不顯示，避免閃一下中文
  hide.textContent = 'body{visibility:hidden}';
  document.head.append(hide);
  setTimeout(() => hide.remove(), 3000);
  fetch('/static/en.json').then(r => r.json()).then(d => {
    build(d); window.T = tr;
    for (const f of ['confirm', 'alert', 'prompt']) { const o = window[f].bind(window); window[f] = (m, v) => f === 'prompt' ? o(tr(m), v == null ? v : tr(v)) : o(tr(m)); }
    new MutationObserver(ms => { for (const m of ms) m.type === 'characterData' ? text(m.target) : m.type === 'attributes' ? attrs(m.target) : m.addedNodes.forEach(walk); })
      .observe(document.documentElement, {childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ATTR});
    walk(document.documentElement);
    document.documentElement.dataset.ready = 'en';
  }).catch(() => {}).finally(() => hide.remove());
})();
