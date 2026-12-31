// page-side: worker as tos3 would start it (blob from text) + slot timer of the page
window.T = {};
T.src = null;
T.mk = async function (opts) {
  const su = (opts && opts.src) || window.T_SRC || '/base/src/machworker.js'; T.srcs = T.srcs || {}; if (!T.srcs[su]) T.srcs[su] = await (await fetch(su)).text(); T.src = T.srcs[su];
  if (opts) delete opts.src;
  const runner = await (await fetch('/runner_tamperos.py')).text();
  const w = new Worker(URL.createObjectURL(new Blob([T.src], { type: 'text/javascript' })));
  const M = { w, seq: 0, wait: new Map(), outs: new Map(), slots: [], timers: new Map(), killed: false };
  M.ready = new Promise((res) => {
    w.onmessage = (e) => {
      const m = e.data;
      if (m.k === 'ready' || m.k === 'bootfail') return res(m);
      if (m.k === 'out') { const a = M.outs.get(m.id) || []; a.push({ t: performance.now(), fd: m.fd, text: m.text, afterDone: !M.wait.has(m.id) }); M.outs.set(m.id, a); return; }
      if (m.k === 'slot') {
        M.slots.push(m);
        M.timers.set(m.seq, setTimeout(() => { w.postMessage({ k: 'intr', slot: m.seq });
          M.timers.set(m.seq, setTimeout(() => { const f = M.wait.get(m.id); M.killed = true; w.terminate(); if (f) { M.wait.delete(m.id); f({ k: 'killed', slot: m }); } }, 2000)); }, m.t * 1000));
        return;
      }
      if (m.k === 'slotend') { clearTimeout(M.timers.get(m.seq)); M.timers.delete(m.seq); return; }
      const f = M.wait.get(m.id); if (f) { M.wait.delete(m.id); f(m); }
    };
    w.onerror = (e) => res({ k: 'onerror', error: e.message });
  });
  w.postMessage(Object.assign({ k: 'init', base: location.origin + '/base/', runner }, opts || {}));
  M.call = (msg) => new Promise((r) => { const id = ++M.seq; M.wait.set(id, (m) => { m._t = performance.now(); r(m); }); w.postMessage(Object.assign({}, msg, { id })); M.last = id; });
  return M;
};
// snapshot of Pyodide IDBFS db '/home'
T.idbSnap = () => new Promise((res) => {
  const rq = indexedDB.open('/home');
  rq.onsuccess = () => { const db = rq.result; if (!db.objectStoreNames.contains('FILE_DATA')) { db.close(); return res(null); }
    const tx = db.transaction('FILE_DATA', 'readonly'), st = tx.objectStore('FILE_DATA'), out = {};
    const c = st.openCursor(); c.onsuccess = () => { const cur = c.result; if (!cur) { db.close(); return res({ version: db.version, out }); }
      const v = cur.value; let h = 0; const b = v.contents; if (b) for (let i = 0; i < b.length; i++) h = (h * 31 + b[i]) >>> 0;
      out[cur.key] = [v.mode, +v.timestamp, b ? b.length : -1, h]; cur.continue(); }; };
});
