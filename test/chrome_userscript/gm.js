// Tampermonkey stand-in for the test page: GM storage in localStorage, resources by synchronous XHR
window.__TAMPEROS_TEST__ = true;
const RES = { runner: '/runner_tamperos.py', vosworker: '/cdn/vos.js@cd76450/mach/machworker.js', worker: '/worker.js', hxzip: '/none' };
window.GM_getValue = (k, d) => { const v = localStorage.getItem('gm:' + k); return v === null ? d : JSON.parse(v); };
window.GM_setValue = (k, v) => localStorage.setItem('gm:' + k, JSON.stringify(v));
window.GM_deleteValue = (k) => localStorage.removeItem('gm:' + k);
window.GM_listValues = () => Object.keys(localStorage).filter((k) => k.startsWith('gm:')).map((k) => k.slice(3));
window.GM_registerMenuCommand = () => {};
window.GM_setClipboard = () => {};
window.GM_getResourceURL = () => null;
window.GM_info = { script: { version: 'test' }, scriptHandler: 'test', version: '0' };
window.unsafeWindow = window;
window.GM_getResourceText = (n) => { const x = new XMLHttpRequest(); x.open('GET', RES[n], false); x.send(); return x.status === 200 ? x.responseText : null; };
GM_setValue('tos.vos', true);
