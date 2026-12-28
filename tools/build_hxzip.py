"""Собирает hxbrowser.zip (страница машины грузит его в Pyodide): hxbrowser/tos_hx.py + hxbrowser/hx/.
Запуск из корня репо: python3 tools/build_hxzip.py. Zip детерминированный (фиксированные даты), чтобы git не видел лишних изменений."""
import os, sys, zipfile
root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
src = os.path.join(root, "hxbrowser")
out = os.path.join(root, "hxbrowser.zip")
names = []
for d, dirs, files in os.walk(src):
    dirs[:] = sorted(x for x in dirs if x != "__pycache__")
    for f in sorted(files):
        if f.endswith((".pyc",)):
            continue
        p = os.path.join(d, f)
        names.append((os.path.relpath(p, src).replace(os.sep, "/"), p))
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    for arc, p in names:
        zi = zipfile.ZipInfo(arc, date_time=(2026, 1, 1, 0, 0, 0))
        zi.compress_type = zipfile.ZIP_DEFLATED
        z.writestr(zi, open(p, "rb").read())
print(out, len(names), "файлов", os.path.getsize(out), "байт")
