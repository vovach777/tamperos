// ==UserScript==
// @name         oxalpha.com — UTF-8 fix + TVP agent
// @namespace    oxalpha
// @version      1.2
// @description  Thin site adapter: fixes /api/chat UTF-8/SSE decoding, reads exact raw replies from localStorage (Copy button source), runs TVP docs via OxMachine and returns the report to the chat.
// @match        *://oxalpha.com/*
// @run-at       document-start
// @grant        unsafeWindow
// ==/UserScript==
//
// Depends on: ox-machine-lib.user.js (exposes unsafeWindow.OxMachine).
// Layer split: library = Pyodide/ТВП machine; this file = site plumbing + compact UI.

(function () {
  'use strict';
  const W = typeof unsafeWindow !== 'undefined' ? unsafeWindow : window;
  const log = (m) => console.log('[oxalpha-agent]', m);
  const stats = {responses: 0, chunksIn: 0, chunksOut: 0, replacementChars: 0, answers: 0, tvpRuns: 0};
  W.__oxalphaAgent = Object.assign(stats, {
    lastAnswer: '', lastResult: null,
    status: () => W.OxMachine ? W.OxMachine.status() : null
  });
  const CFGK = 'oxagent.cfg';
  // Автоотправка отключена наглухо: она провоцирует Turnstile, после чего машина гоняет
  // документ поверх капчи/ошибки. Пока не сделаем детекцию капчи и задержку >=3 с.
  const AUTO_SEND = false;
  const CFG = Object.assign({autoSend: false, boxOpen: false, pos: {}}, (() => {
    try { return JSON.parse(W.localStorage.getItem(CFGK) || '{}') || {}; } catch (_) { return {}; }
  })());
  CFG.autoSend = false; // переопределяем сохранённое true от прежних версий
  const saveCfg = () => { try { W.localStorage.setItem(CFGK, JSON.stringify(CFG)); } catch (_) {} };
  saveCfg();

  // ---- 1. Root-cause fix: complete UTF-8 + complete SSE frames for /api/chat ----
  const origFetch = W.fetch;
  if (typeof origFetch === 'function' && !origFetch.__oxAgent) {
    const ResponseC = W.Response, StreamC = W.ReadableStream, DecC = W.TextDecoder, EncC = W.TextEncoder;
    const frameCut = (s) => {
      const a = s.lastIndexOf('\n\n'), b = s.lastIndexOf('\r\n\r\n');
      return Math.max(a >= 0 ? a + 2 : -1, b >= 0 ? b + 4 : -1);
    };
    function reframe(body) {
      const reader = body.getReader(), dec = new DecC('utf-8'), enc = new EncC();
      let pending = '';
      return new StreamC({
        pull(controller) {
          const step = () => reader.read().then(({done, value}) => {
            if (done) {
              pending += dec.decode();
              if (pending) { stats.replacementChars += (pending.match(/\uFFFD/g) || []).length; controller.enqueue(enc.encode(pending)); stats.chunksOut++; pending = ''; }
              controller.close();
              return;
            }
            stats.chunksIn++;
            pending += dec.decode(value, {stream: true});
            const end = frameCut(pending);
            if (end < 0) return step();
            const out = pending.slice(0, end);
            pending = pending.slice(end);
            stats.replacementChars += (out.match(/\uFFFD/g) || []).length;
            controller.enqueue(enc.encode(out));
            stats.chunksOut++;
          });
          return step();
        },
        cancel: (r) => reader.cancel(r)
      });
    }
    const wrapped = function (input) {
      const url = typeof input === 'string' ? input : (input && input.url) || String(input || '');
      return origFetch.apply(this, arguments).then((res) => {
        try {
          if (!res || !res.body || url.indexOf('/api/chat') === -1) return res;
          const ct = res.headers.get('content-type') || '';
          if (ct && !/event-stream|ndjson|text\/plain|json/i.test(ct)) return res;
          stats.responses++;
          return new ResponseC(reframe(res.body), {status: res.status, statusText: res.statusText, headers: res.headers});
        } catch (e) { log('passthrough: ' + e); return res; }
      });
    };
    wrapped.__oxAgent = true;
    W.fetch = wrapped;
  }

  // ---- 2. Composer helpers ----
  const findInput = () => document.querySelector('.chat-area textarea:not([readonly])') ||
    document.querySelector('textarea:not([readonly])');
  function pasteIntoComposer(text, send) {
    const ta = findInput();
    if (!ta) return false;
    const proto = W.HTMLTextAreaElement ? W.HTMLTextAreaElement.prototype : HTMLTextAreaElement.prototype;
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(ta, text);
    ta.dispatchEvent(new W.Event('input', {bubbles: true}));
    ta.style.height = 'auto';
    ta.style.height = Math.min(ta.scrollHeight, 144) + 'px';
    ta.focus();
    if (send) {
      // Enter (without Shift) is the site's send shortcut; .send-btn is the fallback.
      ta.dispatchEvent(new W.KeyboardEvent('keydown', {key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true}));
      const btn = document.querySelector('.send-btn:not([disabled])');
      if (btn && ta.value === text) btn.click();
    }
    return true;
  }

  // ---- 3. Starter prompt: goal = composer text, or default "исследуй окружение и дай отчёт" ----
  const FALLBACK_PROMPT = (goal) =>
    'Ты подключена к реальной машине. Документы ТВП выполняются, результат приходит следующим сообщением.\n' +
    'ФОРМАТ: весь документ одним блоком кода; !init: ключ=значение; !def имя() без двоеточия; !table: имя перед таблицей; ' +
    'слот в ячейке — `!выражение` или `!?проверка`; | внутри слота пиши как \\|; доступны js и await.\n' +
    'ПРАВИЛА: не выдумывай результаты; один документ на ответ; DONE и итог когда цель достигнута.\n\nЦЕЛЬ: ' + goal;
  let promptTpl = null;
  async function buildStartPrompt(goal) {
    if (!promptTpl) {
      try {
        const src = await (await fetch('https://raw.githubusercontent.com/vovach777/tamperos/main/tamperos.user.js')).text();
        const i = src.indexOf('const TL_PROMPT =');
        const a = src.indexOf('`', i), b = src.indexOf('`;', a + 1);
        if (i < 0 || a < 0 || b < 0) throw new Error('TL_PROMPT not found');
        promptTpl = src.slice(a, b + 1);
      } catch (e) { log('TL_PROMPT из git не взят, использую встроенный: ' + e); promptTpl = null; }
    }
    if (!promptTpl) return FALLBACK_PROMPT(goal);
    try { return new Function('goal', 'return ' + promptTpl)(goal); }
    catch (e) { return FALLBACK_PROMPT(goal); }
  }
  async function insertStartPrompt() {
    const ta = findInput();
    if (!ta) { toast('поле ввода не найдено'); return; }
    const goal = ta.value.trim() || 'исследуй окружение и дай отчёт';
    const prompt = await buildStartPrompt(goal);
    pasteIntoComposer(prompt, false);
    log(`стартовый промпт вставлен, цель: «${goal}», ${prompt.length} симв.`);
    toast('промпт вставлен · цель: ' + goal.slice(0, 40));
  }

  // ---- 4. Answer source: localStorage.chattest_chats (= exact t.content of Copy button) ----
  const RAW_SLOT = /^\s*\|.*`!.+`.*\|\s*$/m;
  function fences(md) {
    const out = [], re = /```[^\n]*\n([\s\S]*?)(?:```|$)/g;
    let m; while ((m = re.exec(md))) out.push(m[1].replace(/\n$/, ''));
    return out;
  }
  function extractDoc(text) {
    const fs = fences(text).filter((f) => RAW_SLOT.test(f));
    if (fs.length) return fs[fs.length - 1];
    return RAW_SLOT.test(text) ? text : null;
  }
  // Грубая примета капчи/чека: не гоняем документ поверх проверки.
  const captchaVisible = () => {
    try {
      if (document.querySelector('.cf-turnstile, iframe[src*="challenges.cloudflare.com"], [data-captcha]')) return true;
      if (document.body && /turnstile|проверка, что вы|verify you are human/i.test(document.body.innerText.slice(-2000))) return true;
    } catch (_) {}
    return false;
  };

  // ---- 4b. Diagnostic snapshot: captcha / Continue / errors / state ----
  function collectDiag() {
    const out = [];
    const add = (k, v) => out.push(`### ${k}\n${typeof v === 'string' ? v : JSON.stringify(v, null, 2)}`);
    add('Мета', {url: location.href, title: document.title, at: new Date().toISOString(), captcha: captchaVisible()});
    const overlays = [];
    try {
      document.querySelectorAll('[role="dialog"], [role="alertdialog"], .modal, .ox-verify-modal, .ox-continue-bar, .msg-error, .cf-turnstile, iframe[src*="challenges.cloudflare.com"]').forEach((e) => {
        const r = e.getBoundingClientRect();
        if (r.width === 0 && r.height === 0) return;
        overlays.push({
          tag: e.tagName, cls: String(e.className || '').slice(0, 120), id: e.id || '',
          text: String(e.innerText || e.getAttribute('title') || '').trim().slice(0, 400),
          size: [Math.round(r.width), Math.round(r.height)],
          style: String(e.getAttribute('style') || '').slice(0, 120)
        });
      });
    } catch (e) { overlays.push({error: String(e)}); }
    add('Оверлеи / капча / ошибки', overlays.slice(0, 12));
    const btns = [];
    try {
      document.querySelectorAll('button, a[role="button"], [data-tip]').forEach((e) => {
        const t = String((e.getAttribute('aria-label') || '') + ' ' + (e.getAttribute('title') || '') + ' ' + (e.textContent || '')).trim();
        if (/продолжить|continue|проверить|verify|капча|ошибк|retry|повтор|лимит|conflict/i.test(t)) {
          btns.push({text: t.slice(0, 120), cls: String(e.className || '').slice(0, 100), disabled: !!e.disabled});
        }
      });
    } catch (e) {}
    add('Кнопки-подозреваемые', btns.slice(0, 15));
    let msgs = [];
    try {
      const chats = JSON.parse(W.localStorage.getItem('chattest_chats') || '[]');
      const last = Array.isArray(chats) ? chats.slice().sort((a, b) => new Date(b.updatedAt) - new Date(a.updatedAt))[0] : null;
      msgs = ((last && last.messages) || []).slice(-4).map((m) => ({
        role: m.role, error: !!m.error, len: (m.content || '').length, head: String(m.content || '').slice(0, 500)
      }));
    } catch (e) { msgs = [{error: String(e)}]; }
    add('Последние сообщения (storage)', msgs);
    add('Агент / машина', Object.assign({}, stats, {
      lastAnswerLen: W.__oxalphaAgent.lastAnswer.length,
      lastResult: W.__oxalphaAgent.lastResult ? String(W.__oxalphaAgent.lastResult.summary || '').slice(0, 500) : null,
      machine: W.OxMachine ? W.OxMachine.status() : null
    }));
    return out.join('\n\n');
  }
  W.__oxalphaAgent.collectDiag = collectDiag;

  // ---- 5. Compact icon-only UI: tooltips, drag, dock near composer ----
  const CSS = `
    .h{position:fixed;right:16px;bottom:92px;z-index:2147483000;background:#14171f;color:#e8ecf4;
       border:1px solid #3b4255;border-radius:8px;box-shadow:0 6px 24px #0008;font:13px/1.4 ui-monospace,Consolas,monospace;
       display:flex;align-items:center;gap:4px;padding:4px}
    .h .grip{cursor:move;padding:2px 6px;color:#8fa3c8;user-select:none}
    .h button,.b button{background:transparent;color:#e8ecf4;border:1px solid transparent;border-radius:5px;
       width:26px;height:26px;cursor:pointer;font:14px/1 sans-serif;display:inline-flex;align-items:center;justify-content:center}
    .h button:hover,.b button:hover{background:#2b3550;border-color:#4a5a80}
    .h button.on{color:#7ee787}
    .h .st{color:#8fa3c8;padding:0 6px;max-width:190px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .b{position:fixed;right:16px;bottom:132px;z-index:2147483000;width:min(420px,90vw);background:#14171f;color:#e8ecf4;
       border:1px solid #3b4255;border-radius:10px;box-shadow:0 8px 30px #0008;font:12px/1.5 ui-monospace,Consolas,monospace}
    .b .bh{display:flex;justify-content:space-between;align-items:center;padding:6px 8px;cursor:move;color:#8fa3c8;border-bottom:1px solid #2b3242;user-select:none}
    .b pre{white-space:pre-wrap;max-height:40vh;overflow:auto;margin:0;padding:8px}
    .b .bf{display:flex;gap:4px;justify-content:flex-end;padding:0 8px 8px}
    .b.min pre,.b.min .bf{display:none}
  `;
  function rootOf(id) {
    let host = document.getElementById(id);
    if (!host) {
      host = document.createElement('div');
      host.id = id;
      document.body.appendChild(host);
      const sr = host.attachShadow({mode: 'open'});
      sr.innerHTML = '<style>' + CSS + '</style><div></div>';
    }
    return host.shadowRoot;
  }
  function draggable(el, handle, key) {
    let sx = 0, sy = 0, x = 0, y = 0;
    const p = CFG.pos[key];
    if (p) { el.style.left = p[0] + 'px'; el.style.top = p[1] + 'px'; el.style.right = 'auto'; el.style.bottom = 'auto'; }
    handle.addEventListener('pointerdown', (e) => {
      if (e.target.closest('button')) return;
      const r = el.getBoundingClientRect();
      sx = e.clientX; sy = e.clientY; x = r.left; y = r.top;
      el.style.left = x + 'px'; el.style.top = y + 'px'; el.style.right = 'auto'; el.style.bottom = 'auto';
      handle.setPointerCapture(e.pointerId);
      const move = (ev) => {
        x = Math.max(0, Math.min(innerWidth - 60, x + ev.clientX - sx));
        y = Math.max(0, Math.min(innerHeight - 30, y + ev.clientY - sy));
        sx = ev.clientX; sy = ev.clientY;
        el.style.left = x + 'px'; el.style.top = y + 'px';
      };
      const up = () => {
        handle.removeEventListener('pointermove', move);
        handle.removeEventListener('pointerup', up);
        CFG.pos[key] = [Math.round(x), Math.round(y)]; saveCfg();
      };
      handle.addEventListener('pointermove', move);
      handle.addEventListener('pointerup', up);
    });
  }
  let toastTimer = null;
  function toast(text) {
    const st = rootOf('oxagent-tools').querySelector('.st');
    if (!st) return;
    st.textContent = text;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { st.textContent = ''; }, 4000);
  }
  function toolbar() {
    const sr = rootOf('oxagent-tools');
    if (sr.querySelector('.h')) return sr;
    sr.querySelector('div').innerHTML =
      '<div class="h"><span class="grip" title="Перетащить панель">⋮⋮</span>' +
      '<button data-prompt title="Вставить стартовый промпт: цель из поля ввода (пусто → исследуй окружение и дай отчёт)">▶</button>' +
      '<button data-copy title="Копировать последний ответ">⎘</button>' +
      '<button data-diag title="Собрать сведения о странице (капча / Продолжить / ошибки) в буфер">ⓘ</button>' +
      '<button data-box title="Показать / скрыть панель результата">▤</button>' +
      '<span class="st"></span></div>';
    const root = sr.querySelector('.h');
    draggable(root, root, 'tools');
    sr.querySelector('[data-prompt]').onclick = insertStartPrompt;
    sr.querySelector('[data-copy]').onclick = () => {
      if (!W.__oxalphaAgent.lastAnswer) return toast('нет ответа');
      navigator.clipboard.writeText(W.__oxalphaAgent.lastAnswer);
      toast('ответ скопирован');
    };
    sr.querySelector('[data-diag]').onclick = () => {
      const d = collectDiag();
      W.__oxalphaAgent.lastDiag = d;
      navigator.clipboard.writeText(d).then(
        () => toast('сведения в буфере, ' + d.length + ' симв.'),
        () => toast('буфер недоступен: __oxalphaAgent.lastDiag')
      );
    };
    sr.querySelector('[data-box]').onclick = () => resultBox(true);
    return sr;
  }
  function resultBox(forceOpen) {
    const sr = rootOf('oxagent-result');
    let b = sr.querySelector('.b');
    if (!b) {
      sr.querySelector('div').innerHTML =
        '<div class="b"><div class="bh"><span>OxMachine / график</span><span>' +
        '<button data-min title="Свернуть / развернуть">▤</button>' +
        '<button data-x title="Закрыть панель">✕</button></span></div>' +
        '<pre></pre><div class="bf">' +
        '<button data-copy title="Копировать сводку">⎘</button>' +
        '<button data-paste title="Вставить сводку в поле ввода">⌨</button>' +
        '<button data-send title="Вставить и отправить в чат">↗</button>' +
        '</div></div>';
      b = sr.querySelector('.b');
      draggable(b, b.querySelector('.bh'), 'result');
      const text = () => b.querySelector('pre').textContent;
      b.querySelector('[data-min]').onclick = () => { b.classList.toggle('min'); CFG.boxOpen = !b.classList.contains('min'); saveCfg(); };
      b.querySelector('[data-x]').onclick = () => { b.style.display = 'none'; CFG.boxOpen = false; saveCfg(); };
      b.querySelector('[data-copy]').onclick = () => { navigator.clipboard.writeText(text()); toast('сводка скопирована'); };
      b.querySelector('[data-paste]').onclick = () => { pasteIntoComposer(text(), false); toast('вставлено в поле ввода'); };
      b.querySelector('[data-send]').onclick = () => { pasteIntoComposer(text(), true); toast('отправлено в чат'); };
    }
    if (forceOpen === true) CFG.boxOpen = true;
    b.style.display = CFG.boxOpen ? '' : 'none';
    if (CFG.boxOpen) b.classList.remove('min');
    return b;
  }

  // Протокол: слот сохраняет значение в prep__<таблица>__<N> только внутри этого прогона.
  // Модель значения не видит сама — мост обязан вернуть их отчётом (как fullReport в 0.4.x).
  function reportOf(r) {
    const res = r && r.result;
    if (!res) return 'ошибка машины: ' + ((r && r.error) || 'нет результата');
    const slots = (res.results || []).map((x) => {
      const [t, n, slot, shown, ok, why] = x;
      return `${ok ? '✓' : '✗'} [${t}] ${n}: ${slot}  →  ${shown}${why && why !== shown ? '  (' + why + ')' : ''}`;
    }).join('\n');
    return (res.summary || 'готово') + (slots ? '\n' + slots : '') + (res.journal ? '\njournal = ' + res.journal : '');
  }

  async function onAnswer(text) {
    stats.answers++;
    W.__oxalphaAgent.lastAnswer = text;
    const bad = (text.match(/\uFFFD/g) || []).length;
    const doc = extractDoc(text);
    log(`ответ: ${text.length} симв., битых ${bad}${doc ? ', ТВП-документ ' + doc.length + ' симв.' : ', инструкций машине нет'}`);
    if (!doc) return;
    if (captchaVisible()) { log('капча на экране: прогон пропущен'); toast('капча: прогон пропущен'); return; }
    const M = W.OxMachine;
    if (!M) { log('OxMachine не найден: установи ox-machine-lib.user.js'); return; }
    stats.tvpRuns++;
    try {
      const r = await M.runTvp(doc);
      W.__oxalphaAgent.lastResult = r.result || null;
      const out = reportOf(r);
      if (AUTO_SEND && CFG.autoSend && pasteIntoComposer(out, true)) {
        log('результат вставлен и отправлен в чат');
        toast('результат отправлен в чат');
      } else {
        const b = resultBox(true);
        b.querySelector('pre').textContent = out;
        saveCfg();
        toast('результат в панели (автоотправка выкл)');
      }
    } catch (e) {
      const b = resultBox(true);
      b.querySelector('pre').textContent = 'ошибка машины: ' + (e.message || e);
      toast('ошибка машины');
    }
  }

  // Инициализируем курсор текущим состоянием хранилища: история при F5 не переигрывается,
  // срабатывают только новые ответы, появившиеся после загрузки страницы.
  let seen = W.localStorage.getItem('chattest_chats') || '';
  function tick() {
    try {
      const raw = W.localStorage.getItem('chattest_chats') || '';
      if (raw !== seen) {
        seen = raw;
        const chats = JSON.parse(raw);
        const last = Array.isArray(chats) ? chats.slice().sort((a, b) => new Date(b.updatedAt) - new Date(a.updatedAt))[0] : null;
        const msgs = last && Array.isArray(last.messages) ? last.messages : [];
        for (let i = msgs.length - 1; i >= 0; i--) {
          if (msgs[i] && msgs[i].role === 'assistant' && typeof msgs[i].content === 'string' && msgs[i].content) {
            onAnswer(msgs[i].content);
            break;
          }
        }
      }
    } catch (e) { log('chattest_chats: ' + e); }
    W.setTimeout(tick, 400);
  }
  W.__oxalphaAgent.runNow = () => onAnswer(W.__oxalphaAgent.lastAnswer);
  W.__oxalphaAgent.insertStartPrompt = insertStartPrompt;
  const mark = () => { try { document.documentElement.setAttribute('data-oxagent', '1'); } catch (_) {} };
  if (document.documentElement) mark(); else document.addEventListener('DOMContentLoaded', mark, {once: true});
  const ui = () => { try { toolbar(); if (W.__oxalphaAgent.lastResult) resultBox(); } catch (e) { log('UI: ' + e); } };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', ui, {once: true}); else ui();
  log('installed v1.2 (UTF-8 fix + Copy/localStorage → OxMachine, auto-send OFF, captcha guard)');
  tick();
})();
