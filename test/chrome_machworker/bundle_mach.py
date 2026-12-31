# Same wrapping as their js/tools/bundle.py, but machworker.js last instead of worker.js (probe, not their file).
import base64, sys, os
B = sys.argv[1]; out = sys.argv[2]
core = ['core/wasmproc.js','core/wasmcore.js','core/wasmterm.js','src/vosfs.js','src/vosjs.js','src/store_idb.js','src/pyodide_home.js','src/wasmmat_wasm.js','src/machworker.js']
parts = ["self.__VOS_CORE_EMBEDDED = true;\n", "self.__VOS_WASMMAT_B64 = \"%s\";\n" % base64.b64encode(open(os.path.join(B,'bin/wasmmat.wasm'),'rb').read()).decode()]
for p in core:
    t = open(os.path.join(B,p), encoding='utf-8').read()
    if t.startswith('#!'): t = t.split('\n',1)[1]
    parts += ["\n// ---- %s ----\n(function (module) {\n" % p, t, "\n})(void 0);\n"]
open(out,'w',encoding='utf-8').write(''.join(parts)); print(out, os.path.getsize(out))
