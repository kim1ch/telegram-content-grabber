# TELEGRAM-CONTENT-GRABBER

Бот и движок для сбора постов из каналов-доноров и публикации без плашки «Переслано», с модерацией кнопками и переводом/сменой стиля через API.

## Что умеет
- Пересылка постов без подписи «Переслано»
- Модерация кнопками через `bot.py`
- Перевод и смена стиля по API
- Логика в пакете `engine/`
- Запуск через Docker

## Запуск
1. Создайте файл .env и заполните его
   ```bash
   cp .env.example .env
   ```
2. Запускаем проект для ввода данных:
   ```bash
   docker compose run --rm --build -it bot
   ```
   Затем когда завершится ввод данных нажмите сочетание клавиш `Ctrl + C` 
   
4. Запускаем проект в фоне
   ```bash
   docker compose up -d
   ```
## Второй вариант: Локально (Python)
1. Создайте виртуальное окружение и установите зависимости:
   ```bash
   python -m venv .venv
   source .venv/bin/activate  # On Windows: .venv\Scripts\activate
   pip install -r requirements.txt
   ```
2. Заполните `.env` и запустите в терминале:
   ```bash
   python bot.py
   ```
