// ==UserScript==
// @name         oxalpha.com — UTF-8 fix + TVP agent
// @namespace    oxalpha
// @version      1.0
// @description  Thin site adapter: fixes /api/chat UTF-8/SSE decoding, reads exact raw replies from localStorage (same string as the Copy button), runs TVP docs via OxMachine library. No capture, no DOM mutation observer.
// @match        *://oxalpha.com/*
// @run-at       document-start
// @grant        unsafeWindow
// ==/UserScript==
//
// Depends on: ox-machine-lib.user.js (exposes unsafeWindow.OxMachine).
// Layer split: library = Pyodide/ТВП machine; this file = site plumbing only.

(function () {
  'use strict';
  const W = typeof unsafeWindow !== 'undefined' ? unsafeWindow : window;
  const log = (m) => console.log('[oxalpha-agent]', m);
  const stats = {responses: 0, chunksIn: 0, chunksOut: 0, replacementChars: 0, answers: 0, tvpRuns: 0};
  W.__oxalphaAgent = Object.assign(stats, {lastAnswer: '', status: () => W.OxMachine ? W.OxMachine.status() : null});

  // ---- 1. Root-cause fix: re-chunk /api/chat into complete UTF-8 + complete SSE frames ----
  // The site bundle calls new TextDecoder().decode(chunk) statelessly, so byte-split
  // multibyte chars become U+FFFD. Streaming decode + frame-aligned emit fixes it upstream.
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

  // ---- 2. Answer source: localStorage.chattest_chats = exact t.content from Copy button ----
  // Site copies t.content (raw React state) and persists the finished assistant message
  // to localStorage only on stream done. No fetch clone, no clipboard permission, no DOM observer.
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

  function showResult(text) {
    try {
      let host = document.getElementById('oxagent-result');
      if (!host) {
        host = document.createElement('div');
        host.id = 'oxagent-result';
        host.style.cssText = 'position:fixed;right:16px;bottom:16px;z-index:2147483000;width:min(460px,92vw)';
        document.body.appendChild(host);
      }
      const root = host.shadowRoot || host.attachShadow({mode: 'open'});
      root.innerHTML = '<style>' +
        '.b{background:#14171f;color:#e8ecf4;border:1px solid #3b4255;border-radius:10px;box-shadow:0 8px 30px #0008;font:13px/1.5 ui-monospace,Consolas,monospace;padding:12px}' +
        '.h{display:flex;justify-content:space-between;align-items:center;color:#8fa3c8;margin-bottom:8px;font-weight:600}' +
        'pre{white-space:pre-wrap;max-height:45vh;overflow:auto;margin:0 0 10px;font:inherit}' +
        'button{background:#2b3550;color:#e8ecf4;border:1px solid #4a5a80;border-radius:6px;padding:5px 10px;cursor:pointer;margin-right:6px;font:inherit}' +
        '</style><div class="b"><div class="h"><span>OxMachine / график</span><button data-x>✕</button></div><pre></pre>' +
        '<button data-copy>Копировать</button><button data-paste>В поле ввода</button></div>';
      root.querySelector('pre').textContent = text;
      root.querySelector('[data-x]').onclick = () => host.remove();
      root.querySelector('[data-copy]').onclick = () => { navigator.clipboard.writeText(text); log('результат скопирован'); };
      root.querySelector('[data-paste]').onclick = () => {
        const ta = document.querySelector('textarea:not([readonly])');
        if (!ta) { log('поле ввода не найдено'); return; }
        Object.getOwnPropertyDescriptor(W.HTMLTextAreaElement.prototype, 'value').set.call(ta, text);
        ta.dispatchEvent(new W.Event('input', {bubbles: true}));
        ta.focus();
      };
    } catch (e) { log('панель результата: ' + e); }
  }

  async function onAnswer(text) {
    stats.answers++;
    W.__oxalphaAgent.lastAnswer = text;
    const bad = (text.match(/\uFFFD/g) || []).length;
    const doc = extractDoc(text);
    log(`ответ: ${text.length} симв., битых ${bad}${doc ? ', ТВП-документ ' + doc.length + ' симв.' : ', инструкций машине нет'}`);
    if (!doc) return;
    const M = W.OxMachine;
    if (!M) { log('OxMachine не найден: установи ox-machine-lib.user.js'); return; }
    stats.tvpRuns++;
    try {
      const r = await M.runTvp(doc);
      W.__oxalphaAgent.lastResult = r.result || null;
      const out = r.ok ? (r.result && r.result.summary) || 'готово' : 'ошибка машины: ' + r.error;
      showResult(out);
    } catch (e) { showResult('ошибка машины: ' + (e.message || e)); }
  }

  let seen = '';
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
  const mark = () => { try { document.documentElement.setAttribute('data-oxagent', '1'); } catch (_) {} };
  if (document.documentElement) mark(); else document.addEventListener('DOMContentLoaded', mark, {once: true});
  log('installed (UTF-8 fix + Copy/localStorage → OxMachine)');
  tick();
})();
