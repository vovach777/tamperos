tamperos.user.js в настоящем Chrome (puppeteer-core + @sparticuz/chromium), как на сайте чата: gm.js заменяет Tampermonkey,
serve.cjs отдаёт страницу /csp/… с script-src без 'unsafe-eval' и переписывает адреса jsDelivr на свою папку cdn/:
  cdn/vos.js@cd76450 -> папка с mach/ (vos.js main cd76450), cdn/vos-packages@a76e85c -> папка с python3/3.12.8-3/
  docs -> test/docs, expected -> ожидания CPython, runner_tamperos.py рядом, node_modules с puppeteer-core.
  node us.mjs ../../tamperos.user.js
Проверяет: команды и python3, 13 документов ТВП, файлы после убитого воркера и после F5, две вкладки одного сайта:
настоящий конфликт (c.txt и c.txt.conflict, что пишет окно) и слияние без конфликта.
attach_touch.mjs (0.5.9) ещё просит react/ и react-dom/ рядом: папки umd из npm react@18 и react-dom@18.
