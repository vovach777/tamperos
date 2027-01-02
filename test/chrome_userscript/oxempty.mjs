// 0.5.9: the page analysis on an empty oxalpha-like chat in real Chrome: the textarea scrolls (long text), it must not be
// taken for the chat area; the header names the version, the input and the send button.   node oxempty.mjs <tamperos.user.js>
import puppeteer from 'puppeteer-core';
import { spawn } from 'child_process';
const PORT = 8793, O = `http://127.0.0.1:${PORT}`;
const srv = spawn('node', ['serve.cjs', String(PORT), process.argv[2]], { stdio: 'ignore' });
await new Promise((r) => setTimeout(r, 500));
const br = await puppeteer.launch({ executablePath: '/tmp/chromium', args: ['--no-sandbox', '--headless=new', '--disable-gpu'] });
const p = await br.newPage(); await p.setViewport({ width: 390, height: 844 });
await p.goto(O + '/csp/oxempty'); await p.waitForFunction(() => window.__tamperos, { timeout: 30000 });
const page = await p.evaluate(async () => {
  document.querySelector('form').remove();
  const d = document.createElement('div');
  d.innerHTML = '<div id="root"><div class="app" style="height:100vh;display:flex"><div class="chat-area" style="flex:1;display:flex;flex-direction:column"><div class="empty-state" style="margin:auto"><div class="empty-inner"><div class="empty-input-box"><textarea style="height:40px;overflow-y:auto;width:300px"></textarea><button class="send-btn" disabled><svg width="10" height="10"></svg></button></div></div></div></div></div></div>';
  document.body.prepend(d.firstChild);
  document.querySelector('textarea').value = 'строка\n'.repeat(40);
  return window.__tamperos.pageText();
});
const lines = page.split('\n').filter((x) => /анализ страницы|поле ввода|кнопка «отправить»|область чата/.test(x));
console.log(lines.join('\n'));
const ok = /^ТамперОС \S+ анализ страницы/.test(page) && /send-btn/.test(page) && /область чата: div\[class="(chat-area|app)"\]|область чата: div\[id="root"\]/.test(page) && !/область чата: textarea/.test(page);
console.log(ok ? 'OXEMPTY OK' : 'OXEMPTY FAIL');
await br.close(); srv.kill(); process.exit(ok ? 0 : 1);
