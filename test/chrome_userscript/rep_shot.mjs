// Window in a phone-size viewport: the «отчёты» tab shows the page analysis inside the window (0.5.6). node rep_shot.mjs <tamperos.user.js>; needs puppeteer-core resolvable, writes /home/claude/rep_tab.png
import puppeteer from 'puppeteer-core';
import { spawn } from 'child_process';
const PORT = 8791, O = `http://127.0.0.1:${PORT}`;
const srv = spawn('node', ['serve.cjs', String(PORT), process.argv[2]], { stdio: 'ignore', cwd: process.cwd() });
await new Promise((r) => setTimeout(r, 500));
const br = await puppeteer.launch({ executablePath: '/tmp/chromium', args: ['--no-sandbox', '--headless=new', '--disable-gpu'] });
const p = await br.newPage(); await p.setViewport({ width: 390, height: 844, deviceScaleFactor: 2, isMobile: true, hasTouch: true });
await p.goto(O + '/csp/a'); await p.waitForFunction(() => window.__tamperos, { timeout: 30000 });
await p.evaluate(() => { const T = window.__tamperos; T.toggleWin(); T.wstate().tab = 'site'; T.renderWin(); });
await p.evaluate(() => window.__tamperos.getWin().shadowRoot.querySelector('.tabs button[data-t="rep"]').click());
await new Promise((r) => setTimeout(r, 1500));
const info = await p.evaluate(() => { const sh = window.__tamperos.getWin().shadowRoot, r = sh.querySelector('.p.rep'); const b = r.getBoundingClientRect(); return { boxes: document.querySelectorAll('.tos-box').length, tab: window.__tamperos.wstate().tab, vis: b.height > 0, y: Math.round(b.top), head: r.querySelector('.rt').textContent.slice(0, 60) }; });
console.log(JSON.stringify(info));
await p.screenshot({ path: '/home/claude/rep_tab.png' });
await br.close(); srv.kill();
