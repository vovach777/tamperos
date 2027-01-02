// Пробный воркер «что разрешает сайт» в node: self/postMessage, fetch и importScripts как сеть разрешает
// (workerData.net = 'ok') или как CSP запрещает ('csp': отказ за миллисекунды), WebAssembly и eval настоящие,
// IndexedDB — fake-indexeddb.
const { parentPort, workerData } = require('worker_threads');
require('fake-indexeddb/auto');
globalThis.self = globalThis;
globalThis.postMessage = (m) => parentPort.postMessage(m);
const net = workerData.net || 'ok';
globalThis.fetch = async (u) => { if (net === 'csp') throw new TypeError('Failed to fetch'); return { ok: true, status: 200 }; };
globalThis.importScripts = (u) => { if (net === 'csp') { const e = new Error(`The script at '${u}' failed to load.`); e.name = 'NetworkError'; throw e; } };
parentPort.on('message', (d) => self.onmessage && self.onmessage({ data: d }));
(0, eval)(workerData.src);
