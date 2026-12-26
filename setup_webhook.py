# -*- coding: utf-8 -*-
"""Проверка/регистрация Webhook MAX. Сначала --check, потом --set."""
import argparse
import os
import requests
import truststore
from dotenv import load_dotenv

# Используем системное хранилище сертификатов. TLS-проверка не отключается.
truststore.inject_into_ssl()
load_dotenv()

API = "https://platform-api2.max.ru"
TOKEN = os.getenv("MAX_BOT_TOKEN", "").strip()
URL = os.getenv("MAX_WEBHOOK_URL", "").strip()
SECRET = os.getenv("MAX_WEBHOOK_SECRET", "").strip()

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="Показать текущие webhook-подписки")
    parser.add_argument("--set", action="store_true", help="Зарегистрировать webhook")
    args = parser.parse_args()
    if not TOKEN:
        raise SystemExit("Не задан MAX_BOT_TOKEN")
    headers = {"Authorization": TOKEN, "Accept": "application/json"}
    try:
        if args.check:
            r = requests.get(f"{API}/subscriptions", headers=headers, timeout=30)
            r.raise_for_status()
            print(r.text)
        elif args.set:
            if not URL.startswith("https://"):
                raise SystemExit("MAX_WEBHOOK_URL должен начинаться с https://")
            if not SECRET:
                raise SystemExit("Не задан MAX_WEBHOOK_SECRET")
            body = {
                "url": URL,
                "update_types": ["message_created", "message_callback", "bot_started"],
                "secret": SECRET,
            }
            r = requests.post(f"{API}/subscriptions", headers=headers, json=body, timeout=30)
            r.raise_for_status()
            print(r.text or "Webhook зарегистрирован")
        else:
            parser.error("Укажи --check или --set")
    except requests.exceptions.SSLError as exc:
        raise SystemExit("Ошибка SSL: проверь сертификаты контейнера Bothost. TLS-проверка не отключалась. " + str(exc))
    except requests.RequestException as exc:
        raise SystemExit(f"Ошибка запроса к MAX API: {exc}")

if __name__ == "__main__":
    main()
