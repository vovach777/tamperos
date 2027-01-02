// oxalpha-fix.user.js in real Chrome: made-up Google Auto ads are hidden, also when they come later; the chat and the stream are not.
//   node ads.mjs <oxalpha-fix.user.js>      (the markup of the ads is ours, not taken from the live site)
import puppeteer from 'puppeteer-core';
import fs from 'fs';
const src = fs.readFileSync(process.argv[2], 'utf8');
const br = await puppeteer.launch({ executablePath: '/tmp/chromium', args: ['--no-sandbox', '--headless=new', '--disable-gpu'] });
const p = await br.newPage(); await p.setViewport({ width: 390, height: 844 });
await p.evaluateOnNewDocument('var unsafeWindow = window;\n' + src);
const box = (cls, st) => `<ins class="${cls}" style="display:block;${st}"><iframe id="aswift_1" width=300 height=90></iframe></ins>`;
await p.setRequestInterception(true);
p.on('request', (r) => r.respond({ contentType: 'text/html', body: `<!doctype html><body><div id=root><div class=chat-area><textarea id=t></textarea><button id=b>send</button></div>
<div class="google-auto-placed" id=a1 style="height:250px">${box('adsbygoogle', 'height:250px')}</div></div></body>` }));
await p.goto('http://oxalpha.test/chat');
await p.evaluate((h) => document.body.insertAdjacentHTML('beforeend', h), `<div id=late>${box('adsbygoogle adsbygoogle-noablate', 'position:fixed;bottom:0;left:0;width:100vw;height:100px;z-index:99')}</div>`);
const r = await p.evaluate(() => { const h = (s) => { const e = document.querySelector(s); return e ? e.getBoundingClientRect().height : -1; };
  return { inText: h('#a1'), late: h('#late ins'), frame: h('#late iframe'), input: h('#t'), send: h('#b'), fix: !!window.fetch.__oxAgent }; });
const ok = r.inText === 0 && r.late === 0 && r.frame === 0 && r.input > 0 && r.send > 0 && r.fix;
console.log(ok ? 'OK' : 'FAIL', JSON.stringify(r)); await br.close(); process.exit(ok ? 0 : 1);
