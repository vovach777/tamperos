// Гоняет настоящий machine/worker.js в node worker_threads с подменами браузерного окружения:
// importScripts/loadPyodide → npm-пакет pyodide, fetch → локальный файл, indexedDB → fake-indexeddb.
// Запуск: NODE_PATH=<каталог с node_modules> node test/node_r8.cjs
const { parentPort, workerData } = require('worker_threads');
const fs = require('fs'), path = require('path');
require('fake-indexeddb/auto');
const pyoDir = path.dirname(require.resolve('pyodide/pyodide.js'));
globalThis.self = globalThis;
globalThis.importScripts = () => {
  const { loadPyodide } = require('pyodide');
  globalThis.loadPyodide = (o) => loadPyodide({ ...o, indexURL: pyoDir + '/' });
};
const realFetch = globalThis.fetch;
globalThis.fetch = async (u, o) => {
  if (/^https?:/.test(u)) return realFetch(u, o);
  const buf = fs.readFileSync(path.join(workerData.machineDir, u));
  return { text: async () => buf.toString('utf8'), arrayBuffer: async () => buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength) };
};
globalThis.postMessage = (m, t) => parentPort.postMessage(m, t);
parentPort.on('message', (d) => self.onmessage({ data: d }));
const src = fs.readFileSync(path.join(workerData.machineDir, 'worker.js'), 'utf8');
(0, eval)(src);
