// 0.5.11: the site's CSP does not let the Pyodide worker load cdn.jsdelivr.net (Cohere 2027-01-02, "NetworkError").
// Real Chrome, /csp/ page (script-src 'self' … blob:, connect-src 'self'): what the box and the error say.
//   node bootfail.mjs <tamperos.user.js>
import puppeteer from 'puppeteer-core';
import { spawn } from 'child_process';
const PORT = 8793, O = `http://127.0.0.1:${PORT}`;
const srv = spawn('node', ['serve.cjs', String(PORT), process.argv[2], 'raw'], { stdio: 'inherit' });
await new Promise((r) => setTimeout(r, 400));
const br = await puppeteer.launch({ executablePath: '/tmp/chromium', args: ['--no-sandbox', '--headless=new', '--disable-gpu'] });
let ok = true; const t = (name, c, extra) => { console.log((c ? 'OK   ' : 'FAIL ') + name + (extra ? ':\n    ' + extra : '')); ok = ok && c; };
const p = await br.newPage();
await p.setRequestInterception(true);
p.on('request', async (q) => {
  if (q.url().endsWith('/gm.js')) { const s = await (await fetch(q.url())).text(); return q.respond({ status: 200, contentType: 'text/javascript', body: s }); }
  q.continue();
});
p.on('console', (m) => { const s = m.text(); if (/Refused|Content Security/.test(s)) console.log('   [console] ' + s.slice(0, 200)); });
await p.goto(O + '/csp/cohere-like');
await p.waitForFunction(() => window.__tamperos_k, { timeout: 30000 });
await p.evaluate(() => { const pre = document.createElement('pre'); pre.innerHTML = '<code>!table: t\n| 1 | `!?1 == 1` |</code>'; document.body.prepend(pre); });
await p.waitForFunction(() => [...document.querySelectorAll('.tos-box')].some((b) => b.shadowRoot && b.shadowRoot.querySelector('.sum')), { timeout: 10000 });
const r = await p.evaluate(async () => {
  const box = [...document.querySelectorAll('.tos-box')].find((b) => b.shadowRoot && b.shadowRoot.querySelector('.sum')).shadowRoot;
  const hid0 = box.querySelector('.ca').hidden;
  box.querySelector('.go').click();
  for (let i = 0; i < 120 && !/💥/.test(box.querySelector('.sum').textContent); i++) await new Promise((q) => setTimeout(q, 250));
  let clip = null; navigator.clipboard.writeText = (s) => { clip = s; return Promise.resolve(); };
  box.querySelector('.ca').click(); await new Promise((q) => setTimeout(q, 100));
  return { hid0, sum: box.querySelector('.sum').textContent, ca: !box.querySelector('.ca').hidden, cs: !box.querySelector('.cs').hidden, clip };
});
t('CSP сайта не пускает cdn.jsdelivr.net: в коробке что не загрузилось и откуда, а не «не найден base.vwpk»', /💥 .*vos\.js не поднялась: не загрузился base\.vwpk с хоста cdn\.jsdelivr\.net .*запрос не прошёл \(отказ через \d+ мс: так быстро обычно отказывает CSP страницы/.test(r.sum) && /CSP сайта или в сети/.test(r.sum) && !/не найден/.test(r.sum), r.sum);
t('«копировать всё» после сбоя есть, копирует ошибку и документ', r.hid0 && r.ca && !r.cs && /^💥 прогон не удался/.test(r.clip || '') && /!table: t/.test(r.clip || ''), JSON.stringify((r.clip || '').slice(0, 160)));
console.log(ok ? 'BOOTFAIL OK' : 'BOOTFAIL FAIL');
await br.close(); srv.kill(); process.exit(ok ? 0 : 1);
