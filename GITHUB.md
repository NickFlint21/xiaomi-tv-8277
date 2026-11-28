# Публикация на GitHub

Рекомендуемое имя репозитория — `xiaomi-tv-8277`. Краткое описание — `Diagnostics and reversible cleanup for Xiaomi MiTV-MOOQ1, Android TV 11 build 8277`.

1. Откройте папку проекта в терминале. Проверьте тесты и подготовьте первый коммит. Команды ниже добавляют только файлы проекта.

   ```sh
   python3 -m unittest discover -s tests -v
   git init -b main
   git add README.md GITHUB.md LICENSE .gitignore tvtool.py tests/test_tvtool.py
   git diff --cached --stat
   git diff --cached
   git commit -m "Release Xiaomi TV 8277 Tools v0.1.0"
   ```

2. Создайте [пустой публичный репозиторий](https://github.com/new). Затем подставьте свой GitHub-логин вместо `YOUR_USERNAME`:

   ```sh
   git remote add origin https://github.com/YOUR_USERNAME/xiaomi-tv-8277.git
   git push -u origin main
   git tag v0.1.0
   git push origin v0.1.0
   ```

3. В разделе **Releases** создайте релиз из тега `v0.1.0`. В описании укажите, что проверены MiTV‑MOOQ1, Android TV 11 и сборка 8277. Перечислите диагностику, замер возврата из настроек и очистку с откатом. Опишите фактические проверки на телевизоре и в тестах отдельно.

При публикации добавляйте исходники, документацию и проверенные обезличенные примеры. Локальные файлы отката, сетевые адреса, серийные номера, снимки экрана и исходные трассировки храните отдельно. Перед публикацией результатов `diagnose` проверьте список процессов и оставьте только сведения, нужные для отчёта.

Для отчёта об ошибке полезны версия инструмента, модель, сборка, шаги воспроизведения и обезличенный вывод. Если другой владелец протестирует свою сборку, попросите перечислить проверенные функции, например Google Play, HDMI и кнопки пульта. Эти данные помогут расширять поддержку и описать реальное использование при подаче заявки в [Codex for Open Source](https://openai.com/form/codex-for-oss/).

[Официальная инструкция GitHub по публикации локального кода](https://docs.github.com/en/migrations/importing-source-code/using-the-command-line-to-import-source-code/adding-locally-hosted-code-to-github).
