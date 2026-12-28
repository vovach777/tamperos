// ==UserScript==
// @name         ТамперОС
// @namespace    tamperos
// @version      0.1.0
// @description  Харнесс в браузере: находит ТВП-таблицы в ответах любого чата и гоняет их на машине ТамперОС (Pyodide в отдельной вкладке).
// @match        *://*/*
// @noframes
// @run-at       document-idle
// @grant        GM_setValue
// @grant        GM_getValue
// @grant        GM_deleteValue
// @grant        GM_addValueChangeListener
// @grant        GM_removeValueChangeListener
// @grant        GM_openInTab
// @grant        GM_registerMenuCommand
// ==/UserScript==
//
// Один скрипт, две роли:
//   * на странице машины (есть <meta name="tamperos-machine"> И адрес совпадает с настройкой) — ХОСТ;
//   * на всех остальных сайтах — МОСТ.
// Канал между вкладками — хранилище Tampermonkey (общее для всех доменов, CSP сайта его не касается):
//   tos.hb            пульс хоста раз в секунду: {host, t, state}
//   tos.req           запрос моста: {id, try, kind:'tvp', doc, from, t}
//   tos.res.<id>      ответ хоста: {phase:'ack'} → {phase:'done', ok, result|error} или {phase:'done', n} + куски
//   tos.res.<id>.<i>  куски большого ответа (строка JSON, по CHUNK символов)
//   tos.opening       когда мост последний раз открывал машину (чтобы не открыть десять вкладок)
//   tos.auto          {<host сайта>: true} — сайты, где ТВП гоняется сам, без кнопки
//   tos.machineUrl    адрес страницы машины
(function () {
  'use strict';
  const DEFAULT_MACHINE = 'https://vovach777.github.io/tamperos/';
  const HB_FRESH_MS = 4000, OPEN_COOLDOWN_MS = 30000, ACK_MS = 3000, RES_MS = 180000, CHUNK = 200000;

  const machineUrl = GM_getValue('tos.machineUrl', DEFAULT_MACHINE);
  const here = location.origin + location.pathname;
  const isMachine = !!document.querySelector('meta[name="tamperos-machine"]') &&
    here.startsWith(machineUrl.replace(/[?#].*$/, ''));
  const rid = () => Date.now().toString(36) + Math.random().toString(36).slice(2, 8);

  GM_registerMenuCommand('ТамперОС: адрес машины…', () => {
    const v = prompt('Адрес страницы машины ТамперОС', GM_getValue('tos.machineUrl', DEFAULT_MACHINE));
    if (v) { GM_setValue('tos.machineUrl', v.trim()); alert('Сохранено. Обнови страницы, чтобы скрипт взял новый адрес.'); }
  });

  if (isMachine) host(); else bridge();

  // ===================================================================== ХОСТ
  function host() {
    const hostId = rid();
    let pageState = 'loading', leader = false;
    const seen = new Set();
    const toPage = (o) => window.postMessage(JSON.stringify(o), location.origin);

    window.addEventListener('message', (e) => {
      if (e.source !== window || typeof e.data !== 'string' || !e.data.startsWith('{"tos"')) return;
      let m; try { m = JSON.parse(e.data); } catch (_) { return; }
      if (m.tos === 'state') pageState = m.state;
      else if (m.tos === 'res') sendRes(m.id, m.ok ? {ok: true, result: m.result} : {ok: false, error: m.error});
    });
    const hello = setInterval(() => toPage({tos: 'hello'}), 500);
    toPage({tos: 'hello'});

    // Пульс и выбор главной вкладки: если открыто две машины, работает одна, вторая ждёт.
    function beat() {
      const hb = GM_getValue('tos.hb', null);
      if (!hb || hb.host === hostId || Date.now() - hb.t > HB_FRESH_MS) {
        if (!leader) console.log('[tamperos] эта вкладка — машина');
        leader = true;
        GM_setValue('tos.hb', {host: hostId, t: Date.now(), state: pageState});
      } else leader = false;
      if (pageState !== 'loading') clearInterval(hello);
      document.title = (leader ? '' : '(запасная) ') + 'ТамперОС — ' + pageState;
    }
    beat(); setInterval(beat, 1000);
    window.addEventListener('beforeunload', () => {
      const hb = GM_getValue('tos.hb', null);
      if (hb && hb.host === hostId) GM_deleteValue('tos.hb');
    });

    GM_addValueChangeListener('tos.req', (name, oldV, req) => {
      if (!leader || !req || !req.id || seen.has(req.id)) return;
      seen.add(req.id);
      GM_setValue('tos.res.' + req.id, {phase: 'ack', host: hostId, t: Date.now()});
      toPage({tos: 'req', id: req.id, kind: req.kind, doc: req.doc, from: req.from});
    });

    function sendRes(id, obj) {
      const s = JSON.stringify(obj);
      if (s.length <= CHUNK) { GM_setValue('tos.res.' + id, {phase: 'done', ...obj}); return; }
      const n = Math.ceil(s.length / CHUNK);
      for (let i = 0; i < n; i++) GM_setValue(`tos.res.${id}.${i}`, s.slice(i * CHUNK, (i + 1) * CHUNK));
      GM_setValue('tos.res.' + id, {phase: 'done', n});
    }
  }

  // ===================================================================== МОСТ
  function bridge() {
    let hb = GM_getValue('tos.hb', null);
    GM_addValueChangeListener('tos.hb', (n, o, v) => { hb = v; });
    const alive = () => hb && Date.now() - hb.t < HB_FRESH_MS;
    const autoSites = () => GM_getValue('tos.auto', {});
    const isAuto = () => !!autoSites()[location.host];

    GM_registerMenuCommand('ТВП: прогнать выделенное', () => {
      const sel = window.getSelection();
      if (!sel || sel.isCollapsed) return alert('Сначала выдели текст с ТВП-таблицами.');
      const div = document.createElement('div');
      div.appendChild(sel.getRangeAt(0).cloneContents());
      const doc = serialize(div);
      const anchor = sel.getRangeAt(0).endContainer;
      const el = anchor.nodeType === 1 ? anchor : anchor.parentElement;
      const box = makeBox(el.closest('pre,table,p,div') || el);
      q(box, '.go').onclick = () => run(box, doc);
      run(box, doc);
    });
    GM_registerMenuCommand(`ТВП: авто-прогон на ${location.host} (${isAuto() ? 'вкл → выкл' : 'выкл → вкл'})`, () => {
      const a = autoSites();
      if (a[location.host]) delete a[location.host]; else a[location.host] = true;
      GM_setValue('tos.auto', a);
      alert(`Авто-прогон на ${location.host}: ${a[location.host] ? 'включён' : 'выключен'}. Обнови страницу.`);
    });
    GM_registerMenuCommand('ТамперОС: открыть машину', () => GM_openInTab(machineUrl, {active: true}));

    // ---------- канал ----------
    async function ensureMachine(say) {
      if (alive()) return true;
      const last = GM_getValue('tos.opening', 0);
      if (Date.now() - last > OPEN_COOLDOWN_MS) {
        GM_setValue('tos.opening', Date.now());
        say('открываю машину в фоновой вкладке…');
        GM_openInTab(machineUrl, {active: false, insert: true, setParent: true});
      } else say('жду машину…');
      for (let i = 0; i < 90; i++) {           // до 90 с: первая загрузка Pyodide и перезагрузка от coi-serviceworker
        await sleep(1000);
        if (alive()) return true;
      }
      return false;
    }

    function request(kind, doc, say) {
      return new Promise(async (resolve) => {
        if (!(await ensureMachine(say))) return resolve({ok: false, error: 'машина не отозвалась (нет пульса). Открой её через меню Tampermonkey.'});
        const id = rid(), key = 'tos.res.' + id;
        let acked = false, ackHost = null, done = false, tries = 0;
        const finish = (r) => {
          if (done) return; done = true;
          GM_removeValueChangeListener(lid); clearTimeout(tAll); clearInterval(watch);
          GM_deleteValue(key);
          resolve(r);
        };
        const lid = GM_addValueChangeListener(key, (n, o, v) => {
          if (!v) return;
          if (v.phase === 'ack') { acked = true; ackHost = v.host; say('машина считает…'); return; }
          if (v.phase !== 'done') return;
          if (v.n) {                            // большой ответ кусками
            let s = '';
            for (let i = 0; i < v.n; i++) {
              const part = GM_getValue(`${key}.${i}`, null);
              GM_deleteValue(`${key}.${i}`);
              if (part === null) return finish({ok: false, error: `потерян кусок ${i + 1}/${v.n} ответа`});
              s += part;
            }
            try { return finish(JSON.parse(s)); } catch (e) { return finish({ok: false, error: 'битый ответ: ' + e}); }
          }
          finish(v);
        });
        const send = () => {
          tries++;
          GM_setValue('tos.req', {id, try: tries, kind, doc, from: location.host, t: Date.now()});
          setTimeout(() => { if (!acked && !done) { if (tries < 3) send(); else finish({ok: false, error: 'машина не подтвердила запрос'}); } }, ACK_MS);
        };
        // Вкладка-машина сменилась после подтверждения (перезагрузка coi-serviceworker, закрыли вкладку):
        // запрос пропал вместе с ней, шлём заново новой машине.
        const watch = setInterval(() => {
          if (acked && !done && hb && hb.host !== ackHost && alive()) { acked = false; tries = 0; say('машина перезапустилась, повторяю…'); send(); }
        }, 1000);
        const tAll = setTimeout(() => finish({ok: false, error: 'нет ответа за ' + RES_MS / 1000 + ' с'}), RES_MS);
        send();
      });
    }

    // ---------- поиск ТВП на странице ----------
    const RAW_SLOT = /^\s*\|.*`!.+`.*\|\s*$/m;
    const isOurs = (el) => !!(el.closest && el.closest('.tos-box'));
    const codeOf = (pre) => pre.querySelector('code') || pre;

    function markers() {
      const out = [];
      for (const t of document.querySelectorAll('table')) {
        if (isOurs(t)) continue;
        if ([...t.querySelectorAll('code')].some((c) => c.textContent.trim().startsWith('!'))) out.push({el: t, raw: false});
      }
      for (const p of document.querySelectorAll('pre')) {
        if (isOurs(p) || p.closest('table')) continue;
        if (RAW_SLOT.test(codeOf(p).textContent)) out.push({el: p, raw: true});
      }
      out.sort((a, b) => (a.el.compareDocumentPosition(b.el) & Node.DOCUMENT_POSITION_FOLLOWING) ? -1 : 1);
      return out;
    }

    function depth(n) { let d = 0; while (n) { d++; n = n.parentNode; } return d; }
    function lca(a, b) {
      const r = document.createRange(); r.setStartBefore(a); r.setEndAfter(b);
      let c = r.commonAncestorContainer; return c.nodeType === 1 ? c : c.parentElement;
    }
    function textBetween(a, b) { const r = document.createRange(); r.setStartAfter(a); r.setEndBefore(b); return r.toString(); }

    // Кластеры: <pre> с ТВП — документ сам по себе. Отрендеренные таблицы подряд — один документ,
    // пока их общий предок не становится «мельче» (значит, это уже другое сообщение) и пока между
    // ними нет нового !init.
    function clusters() {
      const ms = markers(), out = [];
      let cur = [];
      const flush = () => { if (cur.length) out.push(cur); cur = []; };
      const tables = ms.filter((m) => !m.raw).map((m) => m.el);
      const pairDepth = [];
      for (let i = 0; i + 1 < tables.length; i++) pairDepth.push(depth(lca(tables[i], tables[i + 1])));
      const dmax = Math.max(0, ...pairDepth);
      let ti = 0;
      for (const m of ms) {
        if (m.raw) { flush(); out.push([m.el]); continue; }
        if (cur.length) {
          const prev = cur[cur.length - 1];
          if (pairDepth[ti - 1] < dmax || /(^|\n)\s*!init:/.test(textBetween(prev, m.el))) flush();
        }
        cur.push(m.el); ti++;
      }
      flush();
      return out;
    }

    function rootOf(cluster, all) {
      if (cluster.length === 1 && cluster[0].tagName === 'PRE') return cluster[0];
      let n = cluster.reduce((a, b) => lca(a, b));
      const others = all.filter((c) => c !== cluster).flat();
      for (let up = 0; up < 8; up++) {
        const t = n.textContent;
        if (/!table:|!init:|!def\s/.test(t) && !(n.tagName === 'TABLE')) break;
        const p = n.parentElement;
        if (!p || p === document.body || others.some((o) => p.contains(o))) break;
        n = p;
      }
      return n;
    }

    // ---------- DOM → текст ТВП ----------
    const SKIP = /^(SCRIPT|STYLE|BUTTON|SVG|NOSCRIPT|TEXTAREA|INPUT|SELECT)$/;
    const BLOCK = /^(P|DIV|LI|UL|OL|H[1-6]|BLOCKQUOTE|SECTION|ARTICLE|HEADER|FOOTER|DL|DT|DD|FIGURE)$/;
    function cellText(td) {
      const c = [...td.querySelectorAll('code')].find((x) => x.textContent.trim().startsWith('!'));
      return c ? '`' + c.textContent.trim() + '`' : td.textContent.replace(/\s+/g, ' ').trim();
    }
    function serialize(root) {
      if (root.tagName === 'PRE') return codeOf(root).textContent;   // блок кода: исходный markdown как есть
      const lines = []; let cur = '';
      const flush = () => { if (cur !== '') lines.push(...cur.split('\n')); cur = ''; };
      (function walk(node) {
        for (const ch of node.childNodes) {
          if (ch.nodeType === 3) { cur += ch.textContent; continue; }
          if (ch.nodeType !== 1 || SKIP.test(ch.tagName) || isOurs(ch)) continue;
          const tag = ch.tagName;
          if (tag === 'PRE') { flush(); lines.push(...codeOf(ch).textContent.replace(/\n$/, '').split('\n')); continue; }
          if (tag === 'TABLE') {
            flush();
            [...ch.rows].forEach((tr, i) => {
              lines.push('| ' + [...tr.cells].map(cellText).join(' | ') + ' |');
              if (i === 0) lines.push('|' + [...tr.cells].map(() => '---').join('|') + '|');
            });
            continue;
          }
          if (tag === 'CODE') { cur += '`' + ch.textContent + '`'; continue; }
          if (tag === 'BR') { cur += '\n'; continue; }
          const block = BLOCK.test(tag);
          if (block) flush();
          walk(ch);
          if (block) flush();
        }
      })(root);
      flush();
      return lines.join('\n').replace(/\n{3,}/g, '\n\n');
    }

    // ---------- коробка с результатом ----------
    function makeBox(after) {
      const box = document.createElement('div');
      box.className = 'tos-box';
      box.style.cssText = 'all:initial;display:block;margin:6px 0;';
      const sh = box.attachShadow({mode: 'open'});
      sh.innerHTML = `<style>
        :host{all:initial}
        .w{font:12px/1.4 ui-monospace,Menlo,Consolas,monospace;border:1px solid #6a6;border-radius:6px;padding:6px 8px;background:#f4fbf4;color:#122}
        @media (prefers-color-scheme: dark){.w{background:#102010;color:#cfc;border-color:#3a3}}
        button{font:inherit;cursor:pointer;margin-right:6px}
        pre{white-space:pre-wrap;margin:4px 0}
        .st{opacity:.7}
        details summary{cursor:pointer;opacity:.8}
      </style><div class="w"><b>ТамперОС</b> <button class="go">▶ прогнать ТВП</button><span class="st"></span>
        <pre class="sum"></pre><details hidden><summary>слоты</summary><pre class="det"></pre></details></div>`;
      after.insertAdjacentElement('afterend', box);
      return box;
    }
    const q = (box, s) => box.shadowRoot.querySelector(s);

    async function run(box, doc) {
      const say = (s) => { q(box, '.st').textContent = s; };
      q(box, '.go').disabled = true;
      say('отправляю…');
      const r = await request('tvp', doc, say);
      q(box, '.go').disabled = false;
      if (!r.ok) { say(''); q(box, '.sum').textContent = '💥 ' + r.error; return; }
      say(`готово, ${new Date().toLocaleTimeString()}`);
      q(box, '.sum').textContent = r.result.summary;
      const rows = r.result.results || [];
      const det = q(box, 'details');
      det.hidden = !rows.length;
      q(box, '.det').textContent = rows.map(([t, n, slot, shown, ok, why]) =>
        `${ok ? '✓' : '✗'} [${t}] ${n}: ${slot}  →  ${shown}${why && why !== shown ? '  (' + why + ')' : ''}`).join('\n') +
        (r.result.journal ? `\njournal = ${r.result.journal}` : '');
    }

    // ---------- наблюдение за страницей ----------
    const state = new WeakMap(); // root → {box, text, timer}
    function scan() {
      const cs = clusters();
      for (const c of cs) {
        const root = rootOf(c, cs);
        const text = serialize(root);
        let st = state.get(root);
        if (!st) { st = {box: null, text: null, ran: null}; state.set(root, st); }
        if (!st.box || !st.box.isConnected) {
          const anchor = root.tagName === 'PRE' ? root : c[c.length - 1];
          st.box = makeBox(anchor);
          q(st.box, '.go').onclick = () => { st.ran = st.text; run(st.box, st.text); };
          if (st.ran) q(st.box, '.st').textContent = 'страница перерисовалась, нажми ▶ ещё раз';
        }
        if (text !== st.text) {                 // текст ещё растёт (стрим ответа) — ждём, пока успокоится
          st.text = text;
          clearTimeout(st.timer);
          st.timer = setTimeout(() => {
            if (isAuto() && st.ran !== st.text) { st.ran = st.text; run(st.box, st.text); }
          }, 1500);
        }
      }
    }
    let pending = null;
    new MutationObserver((muts) => {
      if (muts.every((m) => isOurs(m.target.nodeType === 1 ? m.target : m.target.parentElement || document.body))) return;
      clearTimeout(pending); pending = setTimeout(scan, 700);
    }).observe(document.body, {childList: true, subtree: true, characterData: true});
    scan();

    function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }
    // для тестов
    if (window.__TAMPEROS_TEST__) window.__tamperos = {serialize, clusters, rootOf, markers};
  }
})();
