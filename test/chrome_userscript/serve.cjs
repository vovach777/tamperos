// the page of a "chat site" for tamperos.user.js in real Chrome: /csp/ pages carry script-src without 'unsafe-eval'
const http = require('http'), fs = require('fs'), path = require('path');
const root = __dirname, us = process.argv[3];
const types = { '.js': 'text/javascript', '.html': 'text/html', '.wasm': 'application/wasm', '.json': 'application/json', '.py': 'text/plain; charset=utf-8', '.md': 'text/plain; charset=utf-8', '.txt': 'text/plain; charset=utf-8' };
const CSP = "script-src 'self' 'wasm-unsafe-eval' blob:; worker-src 'self' blob:; connect-src 'self'";
const page = '<!doctype html><meta charset=utf-8><title>chat</title><body><form><textarea></textarea><button type=button>send</button></form><script src="/gm.js"></script><script src="/us.js"></script></body>';
http.createServer((q, r) => {
  const u = decodeURIComponent(q.url.split('?')[0]);
  const h = { 'Cache-Control': 'no-store' };
  if (u.startsWith('/cspx')) h['Content-Security-Policy'] = CSP.replace(" 'wasm-unsafe-eval'", '');   // и чужие хосты, и WebAssembly под запретом
  else if (u.startsWith('/csp')) h['Content-Security-Policy'] = CSP;
  if (u === '/sse') {   // ответ «модели» потоком: ?t=<текст> кусками по 20 символов, формат OpenAI (tos4.mjs)
    const t = new URL(q.url, 'http://x').searchParams.get('t') || '';
    r.writeHead(200, { ...h, 'Content-Type': 'text/event-stream' });
    let i = 0; const tick = () => { if (i >= t.length) { r.write('data: [DONE]\n\n'); return r.end(); } r.write('data: ' + JSON.stringify({ choices: [{ delta: { content: t.slice(i, i + 20) } }] }) + '\n\n'); i += 20; setTimeout(tick, 5); };
    return tick();
  }
  if (u === '/' || u.startsWith('/csp') || u.startsWith('/chat')) { r.writeHead(200, { ...h, 'Content-Type': 'text/html' }); return r.end(page); }
  if (u === '/us.js') {
    const raw = fs.readFileSync(us, 'utf8');
    const s = process.argv[4] === 'raw' ? raw : raw.split('https://cdn.jsdelivr.net/gh/vovach777/').join('http://' + q.headers.host + '/cdn/');   // raw: настоящие адреса (perms.mjs)
    r.writeHead(200, { ...h, 'Content-Type': 'text/javascript' }); return r.end(s);
  }
  const f = path.join(root, u);
  fs.readFile(f, (e, d) => { if (e) { r.writeHead(404); return r.end('no'); } r.writeHead(200, { ...h, 'Content-Type': types[path.extname(f)] || 'application/octet-stream' }); r.end(d); });
}).listen(+process.argv[2], '127.0.0.1');
