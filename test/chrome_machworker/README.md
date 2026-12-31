Примерка machworker.js (воркер SubQ) в Chrome, как его поднял бы tos3: blob-воркер из текста, base — абсолютный адрес.
Папка base (плоская): core/*.js, src/*.js, bin/wasmmat.wasm, packages/{base,tinycc,sqlite3,python3}.vwpk.
Рядом с этими файлами: base -> папка base, pyodide -> node_modules/pyodide 0.27.2, node_modules с puppeteer-core,
runner_tamperos.py. Chrome: @sparticuz/chromium (/tmp/chromium).
  node drive.mjs   — настоящая база Pyodide /home, importHome, store после убитого воркера и после F5, срок слота, out по ходу
  node csp.mjs     — загрузка без 'unsafe-eval': отдельные файлы против сборки в один файл (bundle_mach.py)

Воркер одним файлом (mach/ из vos.js try-mach-flat): base -> mach, SRC=/base/machworker.js, PAGE=/csp.html —
страница с script-src без 'unsafe-eval'. drive.mjs гоняет и документы ТВП (docs -> test/docs, expected -> ожидания CPython).
  PAGE=/csp.html SRC=/base/machworker.js node drive.mjs
  BUN_JSC_maxNumWasmFastMemories=3 bun bun_mem.cjs <worker.js> <base> [загрузок]   — память в Bun, новый воркер на каждую загрузку
  node wasmmat_cmp.cjs   — один ELF через два wasmmat.wasm: какие секции wasm различаются
