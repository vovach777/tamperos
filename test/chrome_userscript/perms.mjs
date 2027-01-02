// 0.5.11: «что разрешает сайт» в диагностике, в настоящем Chrome на трёх страницах: без CSP; чужие хосты запрещены,
// WebAssembly разрешён ('wasm-unsafe-eval'); запрещено и то и другое.   node perms.mjs <tamperos.user.js>
// Без CSP запросы к cdn.jsdelivr.net отвечает этот тест (в песочнице нет выхода в сеть); под CSP они до сети не доходят.
import puppeteer from 'puppeteer-core';
import { spawn } from 'child_process';
const PORT = 8794, O = `http://127.0.0.1:${PORT}`;
const srv = spawn('node', ['serve.cjs', String(PORT), process.argv[2], 'raw'], { stdio: 'inherit' });
await new Promise((r) => setTimeout(r, 400));
const br = await puppeteer.launch({ executablePath: '/tmp/chromium', args: ['--no-sandbox', '--headless=new', '--disable-gpu'] });
let ok = true; const t = (name, c, extra) => { console.log((c ? 'OK   ' : 'FAIL ') + name + (extra ? ':\n' + extra : '')); ok = ok && c; };
async function perms(path) {
  const p = await br.newPage();
  let jsd = 0;
  await p.setRequestInterception(true);
  p.on('request', async (q) => {
    const u = q.url();
    if (u.endsWith('/gm.js')) { const s = await (await fetch(q.url())).text(); return q.respond({ status: 200, contentType: 'text/javascript', body: s.replace("GM_setValue('tos.vos', true);", "GM_setValue('tos.vos', false);") }); }
    if (/^https:\/\/cdn\.jsdelivr\.net\//.test(u)) { jsd++; return q.respond({ status: 200, contentType: 'text/javascript', headers: { 'access-control-allow-origin': '*' }, body: '/* probe */' }); }
    q.continue();
  });
  await p.goto(O + path);
  await p.waitForFunction(() => window.__tamperos_k, { timeout: 30000 });
  const w0 = await p.evaluate(() => document.querySelectorAll('.tos-box').length);
  const r = await p.evaluate(async () => {
    const T = window.__tamperos; T.showPanel(null);
    const pane = T.getWin().shadowRoot.querySelector('.p.rep');
    pane.querySelector('.rd').click();
    const first = pane.querySelector('.rt').textContent;
    for (let i = 0; i < 80 && !/пробы готовы/.test(pane.querySelector('.rst').textContent); i++) await new Promise((q) => setTimeout(q, 250));
    const all = pane.querySelector('.rt').textContent.split('\n'), s0 = all.findIndex((x) => /^— что разрешает сайт/.test(x));
    return { first: /проверяю…/.test(first), sec: all.slice(s0, s0 + 14).join('\n'), st: pane.querySelector('.rst').textContent };
  });
  await p.close();
  return { ...r, jsd };
}
const sh = (x) => x.sec.split('\n').map((l) => '    ' + l).join('\n');
const a = await perms('/chat-perm');
t('без CSP: всё «да», нарушений нет', /пробы готовы/.test(a.st) && a.first && /воркер из blob: да/.test(a.sec) && /WebAssembly в воркере: да/.test(a.sec) && /eval в воркере: да/.test(a.sec) &&
  /fetch с cdn\.jsdelivr\.net .*: да: HTTP 200/.test(a.sec) && /importScripts с cdn\.jsdelivr\.net .*: да/.test(a.sec) && /IndexedDB в воркере .*: да/.test(a.sec) && /хранилище сайта: занято/.test(a.sec) && /нарушения CSP во время проб: не было/.test(a.sec), sh(a));
const b = await perms('/csp/perm');
t("чужие хосты запрещены, 'wasm-unsafe-eval' есть: WebAssembly да, eval нет, fetch и importScripts нет, правила названы",
  /WebAssembly в воркере: да/.test(b.sec) && /eval в воркере: нет: EvalError/.test(b.sec) && /new Function в воркере: нет: EvalError/.test(b.sec) &&
  /fetch с cdn\.jsdelivr\.net .*: нет: TypeError/.test(b.sec) && /importScripts с cdn\.jsdelivr\.net .*: нет: NetworkError/.test(b.sec) &&
  /нарушения CSP во время проб: .*connect-src запретил https:\/\/cdn\.jsdelivr\.net/.test(b.sec) && /script-src(-elem)? запретил https:\/\/cdn\.jsdelivr\.net\/pyodide/.test(b.sec) && b.jsd === 0, sh(b));
const c = await perms('/cspx/perm');
t('запрещено и то и другое: WebAssembly нет с подсказкой про wasm-unsafe-eval', /WebAssembly в воркере: нет: CompileError.*wasm-unsafe-eval/.test(c.sec) && /fetch с cdn\.jsdelivr\.net .*: нет/.test(c.sec) && /importScripts .*: нет/.test(c.sec) && c.jsd === 0, sh(c));
console.log(ok ? 'PERMS OK' : 'PERMS FAIL');
await br.close(); srv.kill(); process.exit(ok ? 0 : 1);
