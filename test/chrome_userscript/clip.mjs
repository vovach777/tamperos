// 0.5.8: «скопировать» in the «отчёты» tab, real Chrome, CSP page. «скопировано» only when it is in the clipboard.
//  1. writeText refuses (as Safari outside a gesture), execCommand('copy') is real: the window's word must match the clipboard.
//  2. writeText refuses and execCommand gives false: no «скопировано», the text is selected in a field for a long press.
//  3. a real click: writeText copies.                                          node clip.mjs <tamperos.user.js>
import puppeteer from 'puppeteer-core';
import { spawn } from 'child_process';
const PORT = 8792, O = `http://127.0.0.1:${PORT}`;
const srv = spawn('node', ['serve.cjs', String(PORT), process.argv[2]], { stdio: 'ignore' });
await new Promise((r) => setTimeout(r, 500));
const br = await puppeteer.launch({ executablePath: '/tmp/chromium', args: ['--no-sandbox', '--headless=new', '--disable-gpu'] });
let ok = true; const t = (n, c, x) => { console.log((c ? 'OK   ' : 'FAIL ') + n + (x ? ': ' + x : '')); ok = ok && c; };
await br.defaultBrowserContext().overridePermissions(O, ['clipboard-read', 'clipboard-sanitized-write']);
const p = await br.newPage(); await p.setViewport({ width: 390, height: 844 });
await p.goto(O + '/csp/clip'); await p.waitForFunction(() => window.__tamperos, { timeout: 30000 });
const W = (f, a) => p.evaluate(f, a);
const rst = () => W(() => window.__tamperos.getWin().shadowRoot.querySelector('.p.rep .rst').textContent);
const clip = () => W(() => navigator.clipboard.readText().catch((e) => 'readText: ' + e.message));
const sel = () => W(() => { const ta = window.__tamperos.getWin().shadowRoot.querySelector('.p.rep textarea.cpt'); return ta ? ta.selectionEnd - ta.selectionStart : -1; });
const reset = () => W(() => navigator.clipboard.writeText('пусто'));
await W(() => { const c = navigator.clipboard; window.__wt = c.writeText.bind(c); window.__ex = document.execCommand.bind(document); });
const refuse = () => W(() => { navigator.clipboard.writeText = () => Promise.reject(new DOMException('no gesture', 'NotAllowedError')); });
// 1
await reset(); await W(() => window.__tamperos.showPanel('diag')); await refuse();
await W(() => window.__tamperos.getWin().shadowRoot.querySelector('.p.rep .rc').click());
await new Promise((r) => setTimeout(r, 2000));
let s = await rst(), c = await clip();
t('writeText отказал, execCommand настоящий: слово окна совпадает с буфером', (s === 'скопировано в буфер') === /ТамперОС диагностика/.test(c), JSON.stringify({ s, clip: c.slice(0, 40) }));
// 2
await W(() => { navigator.clipboard.writeText = window.__wt; }); await reset(); await refuse();
await W(() => { document.execCommand = () => false; });
await W(() => window.__tamperos.showPanel('diag'));
await W(() => window.__tamperos.getWin().shadowRoot.querySelector('.p.rep .rc').click());
await new Promise((r) => setTimeout(r, 2000));
s = await rst(); await W(() => { navigator.clipboard.writeText = window.__wt; document.execCommand = window.__ex; }); c = await clip(); const n = await sel();
t('буфер отказал везде: «не скопировалось», текст выделен в поле, буфер не тронут', /не скопировалось/.test(s) && !/^скопировано/.test(s) && n > 100 && c === 'пусто', JSON.stringify({ s, sel: n, clip: c.slice(0, 20) }));
// 3
await reset(); await W(() => window.__tamperos.showPanel('diag'));
const h = await p.evaluateHandle(() => window.__tamperos.getWin().shadowRoot.querySelector('.p.rep .rc'));
await h.click(); await new Promise((r) => setTimeout(r, 800));
s = await rst(); c = await clip();
t('настоящий клик: «скопировано в буфер», в буфере диагностика', s === 'скопировано в буфер' && /ТамперОС диагностика/.test(c), JSON.stringify({ s, clip: c.slice(0, 40) }));
// 4: the page analysis comes after await — no promise of the clipboard without a press
await W(() => window.__tamperos.showPanel('page')); await new Promise((r) => setTimeout(r, 2500));
s = await rst();
t('анализ страницы без нажатия не обещает буфер', !/^скопировано/.test(s) && /скопировать/.test(s), JSON.stringify(s));
console.log(ok ? 'CLIP OK' : 'CLIP FAIL');
await br.close(); srv.kill(); process.exit(ok ? 0 : 1);
