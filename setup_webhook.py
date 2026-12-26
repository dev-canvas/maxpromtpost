# -*- coding: utf-8 -*-
"""Проверка/регистрация Webhook MAX. Сначала --check, потом --set."""
import argparse, os, requests
from dotenv import load_dotenv
load_dotenv()
API = "https://platform-api2.max.ru"
TOKEN = os.getenv("MAX_BOT_TOKEN", "").strip()
URL = os.getenv("MAX_WEBHOOK_URL", "").strip()
SECRET = os.getenv("MAX_WEBHOOK_SECRET", "").strip()

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--check", action="store_true")
    p.add_argument("--set", action="store_true")
    a = p.parse_args()
    if not TOKEN: raise SystemExit("Не задан MAX_BOT_TOKEN")
    h = {"Authorization": TOKEN, "Accept": "application/json"}
    if a.check:
        r = requests.get(API + "/subscriptions", headers=h, timeout=30)
        r.raise_for_status()
        print(r.text)
    elif a.set:
        if not URL.startswith("https://"): raise SystemExit("MAX_WEBHOOK_URL должен быть HTTPS")
        if not SECRET: raise SystemExit("Не задан MAX_WEBHOOK_SECRET")
        body = {"url": URL, "update_types": ["message_created", "message_callback", "bot_started"], "secret": SECRET}
        r = requests.post(API + "/subscriptions", headers=h, json=body, timeout=30)
        r.raise_for_status()
        print(r.text or "Webhook зарегистрирован")
    else: p.error("Укажи --check или --set")
if __name__ == "__main__": main()
