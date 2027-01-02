// ==UserScript==
// @name         oxalpha.com — UTF-8/SSE fix, ads hidden
// @namespace    oxalpha-fix
// @version      1.1.0
// @description  Only the site fix, without the harness: the answer stream of /api/chat is regrouped into whole SSE events with whole UTF-8 letters, so no event and no letter is lost on a chunk boundary. Google ad blocks are hidden.
// @downloadURL  https://raw.githubusercontent.com/vovach777/tamperos/refs/heads/tos3/oxalpha-fix.user.js
// @updateURL    https://raw.githubusercontent.com/vovach777/tamperos/refs/heads/tos3/oxalpha-fix.user.js
// @match        *://oxalpha.com/*
// @run-at       document-start
// @grant        unsafeWindow
// ==/UserScript==
//
// The stream fix is section 1 of oxalpha-agent.user.js 3.6.7 (tos2), unchanged. The agent, if it is installed too, sees
// the same mark and does not wrap fetch a second time. Numbers in the console: oxalphaFix (responses, chunks, U+FFFD).
(function () {
  'use strict';
  const W = typeof unsafeWindow !== 'undefined' ? unsafeWindow : window;
  // ---- ads: only hidden by CSS, nothing is blocked and no request of the site is touched ----
  // Google Auto ads: blocks in the text, the strip stuck to an edge of the screen, the full-screen one (vignette).
  const AD = 'ins.adsbygoogle, .google-auto-placed, [id^="google_ads_iframe"], [id^="aswift_"], [id^="div-gpt-ad"], iframe[src*="googlesyndication.com"], iframe[src*="doubleclick.net"]';
  const css = `${AD} { display: none !important; }`;
  const addCss = () => {
    const at = document.head || document.documentElement;
    if (!at) return false;
    const st = document.createElement('style');
    st.id = 'oxalpha-fix-ads'; st.textContent = css; at.appendChild(st);
    return true;
  };
  if (typeof document !== 'undefined' && !addCss()) {
    const mo = new MutationObserver(() => { if (addCss()) mo.disconnect(); });
    mo.observe(document, {childList: true});
  }
  const stats = {responses: 0, chunksIn: 0, chunksOut: 0, replacementChars: 0};
  W.oxalphaFix = stats;
  const origFetch = W.fetch;
  if (typeof origFetch !== 'function' || origFetch.__oxAgent) return;
  const ResponseC = W.Response, StreamC = W.ReadableStream, DecC = W.TextDecoder, EncC = W.TextEncoder;
  // the end of the last whole SSE event in s (after a blank line), or -1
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
      } catch (e) { console.log('[oxalpha-fix] passthrough: ' + e); return res; }
    });
  };
  wrapped.__oxAgent = true;
  W.fetch = wrapped;
})();
