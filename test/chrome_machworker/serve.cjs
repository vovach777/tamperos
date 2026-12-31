const http=require('http'),fs=require('fs'),path=require('path');
const root=__dirname, types={'.js':'text/javascript','.html':'text/html','.wasm':'application/wasm','.json':'application/json'};
http.createServer((q,r)=>{const u=decodeURIComponent(q.url.split('?')[0]);const f=path.join(root,u);
 fs.readFile(f,(e,d)=>{if(e){r.writeHead(404);return r.end('no');}const h={};if(u.startsWith('/csp'))h['Content-Security-Policy']="script-src 'self' 'wasm-unsafe-eval' blob:; worker-src 'self' blob:; connect-src 'self'";r.writeHead(200,{...h,'Content-Type':types[path.extname(f)]||'application/octet-stream','Cache-Control':'no-store'});r.end(d);});
}).listen(+process.argv[2]||8765,'127.0.0.1');
