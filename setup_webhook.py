# -*- coding: utf-8 -*-
"""Настройка и проверка Webhook MAX с TLS-проверкой через CA bundle проекта."""
import argparse
import os
from pathlib import Path

import certifi
import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

API = "https://platform-api2.max.ru"
TOKEN = os.getenv("MAX_BOT_TOKEN", "").strip()
URL = os.getenv("MAX_WEBHOOK_URL", "").strip()
SECRET = os.getenv("MAX_WEBHOOK_SECRET", "").strip()
DATA = Path(os.getenv("DATA_DIR", str(ROOT / "data")))
CERT_DIR = ROOT / "certs"
ROOT_CA_PEM = CERT_DIR / "russian_trusted_root_ca_pem.crt"
SUB_CA_PEM = CERT_DIR / "russian_trusted_sub_ca_pem.crt"


def build_ca_bundle() -> str:
    missing = [str(p) for p in (ROOT_CA_PEM, SUB_CA_PEM) if not p.is_file()]
    if missing:
        raise SystemExit("Не найдены PEM-сертификаты Минцифры: " + ", ".join(missing))

    DATA.mkdir(parents=True, exist_ok=True)
    bundle = DATA / "max_ca_bundle.pem"
    cert_parts = [Path(certifi.where()).read_bytes()]
    for cert_path in (ROOT_CA_PEM, SUB_CA_PEM):
        cert_data = cert_path.read_bytes().strip()
        if b"-----BEGIN CERTIFICATE-----" not in cert_data or b"-----END CERTIFICATE-----" not in cert_data:
            raise SystemExit(f"Файл не содержит PEM-сертификат: {cert_path}")
        cert_parts.append(cert_data)

    bundle.write_bytes(b"\n".join(part.rstrip(b"\r\n") for part in cert_parts) + b"\n")
    os.chmod(bundle, 0o644)
    return str(bundle.resolve())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="Проверить текущие webhook-подписки")
    parser.add_argument("--set", action="store_true", help="Установить webhook")
    args = parser.parse_args()

    if not TOKEN:
        raise SystemExit("Не задан MAX_BOT_TOKEN")
    if not (args.check or args.set):
        parser.error("Укажи --check или --set")

    ca_bundle_path = build_ca_bundle()
    os.environ["SSL_CERT_FILE"] = ca_bundle_path
    os.environ["REQUESTS_CA_BUNDLE"] = ca_bundle_path
    os.environ["CURL_CA_BUNDLE"] = ca_bundle_path

    session = requests.Session()
    session.verify = ca_bundle_path
    session.headers.update({"Authorization": TOKEN, "Accept": "application/json"})

    try:
        if args.check:
            response = session.get(f"{API}/subscriptions", timeout=30)
        else:
            if not URL.startswith("https://"):
                raise SystemExit("MAX_WEBHOOK_URL должен начинаться с https://")
            if not SECRET:
                raise SystemExit("Не задан MAX_WEBHOOK_SECRET")
            body = {
                "url": URL,
                "update_types": ["message_created", "message_callback", "bot_started"],
                "secret": SECRET,
            }
            response = session.post(f"{API}/subscriptions", json=body, timeout=30)
        response.raise_for_status()
        print(response.text or "Webhook-запрос выполнен успешно.")
    except requests.exceptions.SSLError as exc:
        raise SystemExit(
            "SSL-проверка не пройдена. TLS-проверка не отключалась. Подробности: " + str(exc)
        )
    except requests.exceptions.RequestException as exc:
        raise SystemExit("Ошибка запроса к MAX API: " + str(exc))


if __name__ == "__main__":
    main()
