# TELEGRAM-CONTENT-GRABBER

Telegram content grabber and bot wrapper that forwards posts from donor channels without the "Forwarded" tag, supports button moderation, and translates/restyles messages via API. Runs in Docker.

## Features
- Forwarding from donor channels without the `Forwarded` header
- Inline-button moderation (`bot.py`) before publishing
- API-based translation and style rewriting
- Core logic inside `engine/`
- Docker / Compose setup

## Quick start
1. Copy env template and fill in your tokens/API keys:
   ```bash
   cp .env.example .env
   ```
2. Run initial setup with docker(enter required data):
   ```bash
   docker compose run --rm --build -it bot
   ```
   Then press Ctrl+C once done
   
4. Start the project in the background
   ```bash
   docker compose up -d
   ```
## Option 2: Local (Python)
1. Create a virtual environment and install dependencies:
   ```bash
   python -m venv .venv
   source .venv/bin/activate  # On Windows: .venv\Scripts\activate
   pip install -r requirements.txt
   ```
2. Fill in `.env` and run:
   ```bash
   python bot.py
   ```

## Russian version
См.(README.ru.md).
