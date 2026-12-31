import puppeteer from 'puppeteer-core';
import { spawn } from 'child_process';
const PORT = 8766, O = `http://127.0.0.1:${PORT}`;
const srv = spawn('node', ['serve.cjs', String(PORT)], { stdio: 'inherit' });
await new Promise((r) => setTimeout(r, 400));
const br = await puppeteer.launch({ executablePath: '/tmp/chromium', args: ['--no-sandbox', '--headless=new', '--disable-gpu'] });
const page = await br.newPage();
page.on('console', (m) => { if (/Content Security|unsafe-eval|Refused/.test(m.text())) console.log('[page]', m.text().slice(0, 200)); });
let ok = true;
for (const where of ['/index.html', '/csp.html']) {
  await page.goto(O + where); await page.addScriptTag({ url: '/helpers.js' });
  for (const src of ['/base/src/machworker.js', '/base/machworker.bundle.js']) {
    const r = await page.evaluate(async (src) => {
      const t0 = performance.now(); const M = await T.mk({ src }); const rd = await Promise.race([M.ready, new Promise((r) => setTimeout(() => r({ k: 'timeout' }), 30000))]);
      let c = null; if (rd.k === 'ready') { const a = await M.call({ k: 'cell', code: '6*7' }); c = a.value; }
      M.w.terminate(); return { rd: rd.k + (rd.error ? ': ' + rd.error.slice(0, 160) : ''), cell: c, ms: Math.round(performance.now() - t0) };
    }, src);
    console.log(where.padEnd(12), src.padEnd(28), JSON.stringify(r));
  }
}
await br.close(); srv.kill(); process.exit(0);
