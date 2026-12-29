НАШ БЮДЖЕТ — TELEGRAM MINI APP, ПЕРВЫЙ ЭТАП

Файлы:
- webapp.py — FastAPI, проверка Telegram initData и API для общей базы.
- static/index.html — мобильный интерфейс.
- Procfile — запускает веб-сервер; прежний Telegram-бот стартует в фоновом потоке.
- requirements.txt — зависимости бота и веб-приложения.

ВАЖНО ПЕРЕД ДЕПЛОЕМ:
1. Убедись, что Railway Variables содержат BOT_TOKEN, OWNER_TELEGRAM_ID и DB_PATH.
2. Убедись, что DB_PATH указывает на файл внутри подключённого Railway Volume.
3. Проверь, что Railway Start Command не переопределяет Procfile. Если переопределяет,
   установи: uvicorn webapp:app --host 0.0.0.0 --port $PORT
4. Не создавай второй Railway-сервис с отдельной SQLite-базой.
5. После деплоя проверь /health, затем настрой HTTPS URL Mini App через BotFather.

Первый интерфейс: месячная сводка, категории, последние операции,
добавление доходов и расходов. Разделы «Семья» и «Ещё» пока заглушки.
