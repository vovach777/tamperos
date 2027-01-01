// oxalpha-fix.user.js in node: events cut in the middle of an event and in the middle of a Cyrillic letter must come out whole
const fs = require('fs'), vm = require('vm');
const text = 'data: {"t":"Привет"}\n\ndata: {"t":"мир ✓"}\n\n';
const bytes = new TextEncoder().encode(text);
const cuts = [3, 13, 14, 15, 27, 30, 41];   // inside the event and inside letters
const chunks = []; let p = 0; for (const c of cuts) { chunks.push(bytes.slice(p, c)); p = c; } chunks.push(bytes.slice(p));
const g = { Response, ReadableStream, TextDecoder, TextEncoder, console, String };
g.fetch = async () => new Response(new ReadableStream({ start(c) { for (const x of chunks) c.enqueue(x); c.close(); } }), { headers: { 'content-type': 'text/event-stream' } });
g.window = g; g.unsafeWindow = g; vm.createContext(g);
vm.runInContext(fs.readFileSync(process.argv[2] || require('path').join(__dirname, '..', 'oxalpha-fix.user.js'), 'utf8'), g);
(async () => {
  const r = await g.fetch('/api/chat'); const rd = r.body.getReader(); const parts = [];
  for (;;) { const { done, value } = await rd.read(); if (done) break; parts.push(new TextDecoder().decode(value)); }
  const whole = parts.every((s) => /\n\n$/.test(s)) && !parts.join('').includes('\uFFFD');
  console.log(whole && parts.join('') === text ? 'OK' : 'FAIL', JSON.stringify(parts), JSON.stringify(g.oxalphaFix));
})();
