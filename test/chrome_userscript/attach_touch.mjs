// 0.5.9 «подставка» поверх твоей отправки, настоящий Chrome с касаниями, страница с CSP, поле на React 18 (контролируемый
// textarea, кнопка неактивна при пустом поле), разметка пустого чата oxalpha. Скрипт не нажимает: сообщение уходит
// только по настоящему click (isTrusted), ровно одно, с полным текстом. Нужны react/ и react-dom/ (umd) рядом.
//   node attach_touch.mjs <tamperos.user.js>
import puppeteer from 'puppeteer-core';
import { spawn } from 'child_process';
const PORT = 8794, O = `http://127.0.0.1:${PORT}`;
const srv = spawn('node', ['serve.cjs', String(PORT), process.argv[2]], { stdio: 'ignore' });
await new Promise((r) => setTimeout(r, 500));
const br = await puppeteer.launch({ executablePath: '/tmp/chromium', args: ['--no-sandbox', '--headless=new', '--disable-gpu'] });
let ok = true; const t = (n, c, x) => { console.log((c ? 'OK   ' : 'FAIL ') + n + (x ? ': ' + x : '')); ok = ok && c; };
const p = await br.newPage(); await p.setViewport({ width: 390, height: 844, hasTouch: true, isMobile: true });
p.on('pageerror', (e) => console.log('   [pageerror] ' + e.message));
await p.goto(O + '/csp/react'); await p.waitForFunction(() => window.__tamperos_tl, { timeout: 30000 });
await p.evaluate(async () => {
  document.querySelector('form').remove();
  const load = (src) => new Promise((r, j) => { const s = document.createElement('script'); s.src = src; s.onload = r; s.onerror = j; document.head.appendChild(s); });
  await load('/react/react.production.min.js'); await load('/react-dom/react-dom.production.min.js');
  const h = React.createElement; window.__sent = [];
  function App() {
    const [v, setV] = React.useState('');
    const send = (how, trusted) => { if (!v.trim()) return; window.__sent.push({ text: v, how, trusted }); setV(''); };
    return h('div', { className: 'app' }, h('div', { className: 'chat-area' }, h('div', { className: 'empty-state' }, h('div', { className: 'empty-inner' },
      h('div', { className: 'empty-input-box', style: { display: 'flex', gap: '4px', marginTop: '300px' } },
        h('textarea', { value: v, onChange: (e) => { if (window.__limit && e.target.value.length > window.__limit) return; setV(e.target.value); }, onKeyDown: (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send('enter', e.nativeEvent.isTrusted); } }, style: { width: '300px', fontSize: '16px' } }),
        h('button', { className: 'send-btn', disabled: !v.trim(), onClick: (e) => send('click', e.nativeEvent.isTrusted), style: { width: '48px', height: '48px' } }, '➤'))))));
  }
  const root = document.createElement('div'); root.id = 'root'; document.body.prepend(root);
  ReactDOM.createRoot(root).render(h(App));
  await new Promise((r) => setTimeout(r, 100));
});
const S = () => p.evaluate(() => ({ sent: window.__sent, v: document.querySelector('.empty-input-box textarea').value, tl: (({ preamble, pending, status, on }) => ({ preamble, pending: !!pending, status, on }))(window.__tamperos_tl.tl) }));
const btn = async () => p.evaluate(() => { const r = document.querySelector('.send-btn').getBoundingClientRect(); return { x: r.x + r.width / 2, y: r.y + r.height / 2, top: r.top, left: r.left }; });
const type = async (txt) => { await p.focus('.empty-input-box textarea'); await p.keyboard.type(txt); };
await p.evaluate(() => { const L = window.__tamperos_tl; L.tl.mode = 'attach'; L.tlStart(); });
const L0 = await p.evaluate(() => ({ ib: window.__tamperos_tl.inputBox() === document.querySelector('textarea'), sb: window.__tamperos_tl.sendBtn(window.__tamperos_tl.inputBox(), true) === document.querySelector('.send-btn') }));
t('React-поле и кнопка send-btn найдены', L0.ib && L0.sb, JSON.stringify(L0));
await type('Посчитай 6*7');
// 1. отменённое касание: палец ушёл с кнопки
let b = await btn();
await p.touchscreen.touchStart(b.x, b.y);
await new Promise((r) => setTimeout(r, 150));
const during = await p.evaluate(() => document.querySelector('.empty-input-box textarea').value.slice(0, 20));
const b1 = await btn();
await p.touchscreen.touchMove(b.x, b.y - 250); await p.touchscreen.touchEnd();
await new Promise((r) => setTimeout(r, 1300));
let s = await S();
t('касание: поле дописано сразу, кнопка не сдвинулась', /^Ты подключена/.test(during) && Math.abs(b1.top - b.top) < 1 && Math.abs(b1.left - b.left) < 1, JSON.stringify({ during, before: b.top, after: b1.top }));
t('отменённое касание: ничего не ушло, в поле снова твой текст, стартовый промпт ждёт', s.sent.length === 0 && s.v === 'Посчитай 6*7' && s.tl.preamble, JSON.stringify({ sent: s.sent.length, v: s.v, st: s.tl.status }));
// 2. настоящее касание
b = await btn(); await p.touchscreen.tap(b.x, b.y);
await new Promise((r) => setTimeout(r, 600));
s = await S();
t('касание кнопки: ушло одно сообщение твоим click (isTrusted), стартовый промпт + цель целиком', s.sent.length === 1 && s.sent[0].how === 'click' && s.sent[0].trusted === true && /^Ты подключена/.test(s.sent[0].text) && /ЦЕЛЬ: Посчитай 6\*7$/.test(s.sent[0].text) && !s.tl.preamble && s.v === '',
  JSON.stringify({ n: s.sent.length, how: s.sent[0] && s.sent[0].how, trusted: s.sent[0] && s.sent[0].trusted, tail: s.sent[0] && s.sent[0].text.slice(-30) }));
// 3. двойной тап по пустому полю
b = await btn(); await p.touchscreen.tap(b.x, b.y); await p.touchscreen.tap(b.x, b.y);
await new Promise((r) => setTimeout(r, 600));
s = await S();
t('двойной тап по пустому полю: больше ничего не ушло', s.sent.length === 1, String(s.sent.length));
const arm = (r) => p.evaluate((r) => window.__tamperos_tl.tlArm(r, 'шаг'), r);
const dis = () => p.evaluate(() => document.querySelector('.send-btn').disabled);
// 4. пустое поле, результат готов: метка, кнопка включилась сама, один тап — ушёл полный результат
await arm('📊 [a] passed 1/1\n📊 total: 1/1'); await new Promise((r) => setTimeout(r, 100));
s = await S(); const d4 = await dis();
t('результат готов при пустом поле: в поле метка, кнопка сайта включилась сама', s.v === '📎 результат машины' && d4 === false, JSON.stringify({ v: s.v, disabled: d4 }));
b = await btn(); await p.touchscreen.tap(b.x, b.y); await p.touchscreen.tap(b.x, b.y);
await new Promise((r) => setTimeout(r, 800));
s = await S();
t('один тап (и второй следом): ушло одно сообщение — полный результат, метки нет ни в сообщении, ни в поле', s.sent.length === 2 && s.sent[1].text === '📊 [a] passed 1/1\n📊 total: 1/1' && s.sent[1].trusted && !s.tl.pending && s.v === '', JSON.stringify({ n: s.sent.length, last: s.sent[s.sent.length - 1], v: s.v }));
// 5. текст рядом с меткой
await arm('📊 total: 2/2'); await type(' дальше');
b = await btn(); await p.touchscreen.tap(b.x, b.y);
await new Promise((r) => setTimeout(r, 600));
s = await S();
t('твой текст рядом с меткой: результат первым, твой текст после', s.sent.length === 3 && s.sent[2].text === '📊 total: 2/2\n\nдальше', JSON.stringify(s.sent[2]));
// 6. метку стёр: результат к этому сообщению не идёт, метка сама не возвращается; плашка ставит её обратно
await arm('📊 total: 3/3');
await p.focus('.empty-input-box textarea'); await p.keyboard.down('Control'); await p.keyboard.press('a'); await p.keyboard.up('Control'); await p.keyboard.press('Backspace');
await type('просто спросить');
b = await btn(); await p.touchscreen.tap(b.x, b.y);
await new Promise((r) => setTimeout(r, 900));
s = await S();
t('метку стёр: ушёл только твой текст, результат ждёт, метка сама не вернулась', s.sent.length === 4 && s.sent[3].text === 'просто спросить' && s.tl.pending && s.v === '', JSON.stringify({ last: s.sent[3], pending: s.tl.pending, v: s.v }));
await p.evaluate(() => window.__tamperos_tl.tlPutPending()); await new Promise((r) => setTimeout(r, 100));
b = await btn(); await p.touchscreen.tap(b.x, b.y);
await new Promise((r) => setTimeout(r, 600));
s = await S();
t('плашка вернула метку, тап: ушёл результат', s.sent.length === 5 && s.sent[4].text === '📊 total: 3/3' && !s.tl.pending, JSON.stringify(s.sent[4]));
// 7. Enter в контролируемом React-поле, рядом с меткой
await arm('📊 total: 4/4'); await type(' через enter'); await p.keyboard.press('Enter');
await new Promise((r) => setTimeout(r, 800));
s = await S();
t('Enter в React-поле: ушёл новый текст (результат + твой), не старый', s.sent.length === 6 && s.sent[5].how === 'enter' && s.sent[5].text === '📊 total: 4/4\n\nчерез enter' && !s.tl.pending, JSON.stringify(s.sent[5]));
// 8. подмена не удалась (поле сайта не приняло длинный текст): метка голой не уходит
await p.evaluate(() => { window.__limit = 40; });
await arm('📊 total: 5/5\n' + 'x'.repeat(100));
b = await btn(); await p.touchscreen.tap(b.x, b.y);
await new Promise((r) => setTimeout(r, 900));
s = await S();
t('подмена не удалась: нажатие погашено, метка не ушла, окно пишет об этом', s.sent.length === 6 && /не отправлено/.test(s.tl.status) && s.tl.pending, JSON.stringify({ n: s.sent.length, st: s.tl.status, v: s.v }));
await p.evaluate(() => { window.__limit = 0; });
b = await btn(); await p.touchscreen.tap(b.x, b.y);
await new Promise((r) => setTimeout(r, 600));
s = await S();
t('после этого тап: ушёл полный результат', s.sent.length === 7 && /^📊 total: 5\/5\nx{100}$/.test(s.sent[6].text), JSON.stringify((s.sent[6] || {}).text && s.sent[6].text.slice(0, 20)));
// 9. \r в результате (полосы прогресса, файлы CRLF): уходит с первого тапа одним сообщением; отменённое касание возвращает метку
await arm('CR-test a\r\nb 10%\r100%'); await new Promise((r) => setTimeout(r, 100));
b = await btn();
await p.touchscreen.touchStart(b.x, b.y); await new Promise((r) => setTimeout(r, 120));
await p.touchscreen.touchMove(b.x, b.y - 250); await p.touchscreen.touchEnd();
await new Promise((r) => setTimeout(r, 1300));
s = await S();
t('\\r в результате, отменённое касание: в поле снова метка, ничего не ушло', s.sent.length === 7 && s.v === '📎 результат машины' && s.tl.pending, JSON.stringify({ n: s.sent.length, v: s.v }));
b = await btn(); await p.touchscreen.tap(b.x, b.y); await p.touchscreen.tap(b.x, b.y);
await new Promise((r) => setTimeout(r, 700));
s = await S();
t('\\r\\n и одиночный \\r: ушло с первого тапа одним сообщением, полный текст', s.sent.length === 8 && s.sent[7].text === 'CR-test a\nb 10%\n100%' && !s.tl.pending, JSON.stringify({ n: s.sent.length, last: s.sent[7] && s.sent[7].text, st: s.tl.status }));
await arm('только\rCR'); await type(' и мой текст');
b = await btn(); await p.touchscreen.tap(b.x, b.y);
await new Promise((r) => setTimeout(r, 700));
s = await S();
t('одиночный \\r и твой текст рядом с меткой: ушло с первого тапа', s.sent.length === 9 && s.sent[8].text === 'только\nCR\n\nи мой текст', JSON.stringify(s.sent[8]));
// 6. машина ещё считает
await p.evaluate(() => { const T = window.__tamperos_tl.tl; T.on = true; T.busy = true; });
await type('не жду');
b = await btn(); await p.touchscreen.tap(b.x, b.y);
await new Promise((r) => setTimeout(r, 400));
s = await S();
t('машина считает: первый тап погашен, в чат ничего', s.sent.length === 9 && s.v === 'не жду' && /ещё считаю/.test(s.tl.status), JSON.stringify({ n: s.sent.length, st: s.tl.status }));
b = await btn(); await p.touchscreen.tap(b.x, b.y);
await new Promise((r) => setTimeout(r, 400));
s = await S();
t('второй тап: ушло без результата, чат не заперт', s.sent.length === 10 && s.sent[9].text === 'не жду', JSON.stringify(s.sent[9]));
await p.evaluate(() => { window.__tamperos_tl.tl.busy = false; });
console.log(ok ? 'TOUCH OK' : 'TOUCH FAIL');
await br.close(); srv.kill(); process.exit(ok ? 0 : 1);
