# -*- coding: utf-8 -*-
from __future__ import annotations
import asyncio, json, logging, os, re, time, uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from urllib.parse import urlencode, urlparse
import requests, truststore
truststore.inject_into_ssl()
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
import uvicorn

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

DATA = Path(os.getenv("DATA_DIR", str(ROOT / "data")))
INBOX = DATA / "inbox"
STATE = DATA / "pending.json"
DATA.mkdir(parents=True, exist_ok=True)
INBOX.mkdir(parents=True, exist_ok=True)

# Единый CA bundle: certifi + два исходных PEM-сертификата Минцифры.
# TLS-проверка остаётся включённой.
import certifi

CERT_DIR = ROOT / "certs"
ROOT_CA_PEM = CERT_DIR / "russian_trusted_root_ca_pem.crt"
SUB_CA_PEM = CERT_DIR / "russian_trusted_sub_ca_pem.crt"
CA_BUNDLE = DATA / "max_ca_bundle.pem"


def build_ca_bundle():
    missing = [str(p) for p in (ROOT_CA_PEM, SUB_CA_PEM) if not p.is_file()]
    if missing:
        raise RuntimeError("Не найдены PEM-сертификаты Минцифры: " + ", ".join(missing))

    cert_parts = [Path(certifi.where()).read_bytes()]
    for cert_path in (ROOT_CA_PEM, SUB_CA_PEM):
        cert_data = cert_path.read_bytes().strip()
        if b"-----BEGIN CERTIFICATE-----" not in cert_data or b"-----END CERTIFICATE-----" not in cert_data:
            raise RuntimeError(f"Файл не содержит PEM-сертификат: {cert_path}")
        cert_parts.append(cert_data)

    CA_BUNDLE.write_bytes(b"\n".join(part.rstrip(b"\r\n") for part in cert_parts) + b"\n")
    os.chmod(CA_BUNDLE, 0o644)
    return str(CA_BUNDLE.resolve())

CA_BUNDLE_PATH = build_ca_bundle()
os.environ["SSL_CERT_FILE"] = CA_BUNDLE_PATH
os.environ["REQUESTS_CA_BUNDLE"] = CA_BUNDLE_PATH
os.environ["CURL_CA_BUNDLE"] = CA_BUNDLE_PATH

API = "https://platform-api2.max.ru"
TOKEN = os.getenv("MAX_BOT_TOKEN", "").strip()
CHANNEL_ID = os.getenv("MAX_GIF_CHANNEL_ID", "").strip()
OWNER_ID = os.getenv("MAX_OWNER_USER_ID", "").strip()
HOOK_SECRET = os.getenv("MAX_WEBHOOK_SECRET", "").strip()
PORT = int(os.getenv("PORT", "8000"))
MAX_BYTES = int(os.getenv("MAX_FILE_MB", "50")) * 1024 * 1024
CHANNEL_URL = "https://max.ru/channel_otkritki_gifki"
SIGNATURE = (
    "💛 Понравилась открытка? Поставьте ❤️ или любую реакцию — "
    "нам будет очень приятно!\n\n"
    f"✨ Больше красивых открыток, GIF и добрых пожеланий. "
    f"[Подпишись на наш канал]({CHANNEL_URL})"
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("max_gif_bot")
app = FastAPI(title="ПромтПост MAX GIF bot")
MSK = ZoneInfo("Europe/Moscow")
http = requests.Session()
http.verify = CA_BUNDLE_PATH
if TOKEN:
    http.headers.update({"Authorization": TOKEN, "Accept": "application/json"})

def state_read():
    if not STATE.exists(): return {"pending": {}, "scheduled": {}, "batches": {}}
    data = json.loads(STATE.read_text(encoding="utf-8"))
    data.setdefault("pending", {})
    data.setdefault("scheduled", {})
    data.setdefault("batches", {})
    return data

def state_write(data):
    data.setdefault("pending", {})
    data.setdefault("scheduled", {})
    data.setdefault("batches", {})
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE)

def now_msk():
    return datetime.now(MSK)

def parse_msk_datetime(value):
    return datetime.strptime(value.strip(), "%d.%m.%Y %H:%M").replace(tzinfo=MSK)

def fmt_msk(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None: dt = dt.replace(tzinfo=MSK)
    return dt.astimezone(MSK).strftime("%d.%m.%Y в %H:%M МСК")

def btn(text, payload):
    return {"type": "callback", "text": text, "payload": payload}

def kb(rows):
    return {"type": "inline_keyboard", "payload": {"buttons": rows}}

def menu_keyboard():
    # MAX message buttons send their text as a new user message.
    return kb([
        [{"type": "message", "text": "🏠 Старт"},
         {"type": "message", "text": "📋 Мои запланированные"}],
        [{"type": "message", "text": "📦 Загрузка пакетом"}]
    ])

def show_main_menu(chat, text="Выбери действие:"):
    dm(chat, text, [menu_keyboard()])

def schedule_menu(chat, key):
    rows = []
    for first in (1, 6):
        rows.append([btn(str(h), f"delay{h}:{key}") for h in range(first, first+5)])
    rows += [[btn("Указать дату и время", f"date:{key}")], [btn("Назад", f"back:{key}")]]
    dm(chat, "Когда опубликовать? Время указано по Москве (МСК).", [kb(rows)])

def schedule_confirm(chat, key, value):
    dm(chat, f"Запланировать публикацию на {fmt_msk(value)}?",
       [kb([[btn("Подтвердить", f"confirm:{key}"), btn("Отмена", f"cancelplan:{key}")]])])

def list_scheduled(chat):
    data = state_read()
    items = [(k,v) for k,v in data["scheduled"].items() if v.get("status") == "scheduled"]
    items.sort(key=lambda x: x[1].get("publish_at", ""))
    if not items:
        dm(chat, "Запланированных публикаций пока нет.", [menu_keyboard()]); return
    dm(chat, f"Запланированные публикации: {len(items)}", [menu_keyboard()])
    for key, item in items:
        dm(chat, f"🕒 {fmt_msk(item['publish_at'])}\n📎 {Path(item['path']).name}",
           [kb([[btn("Отменить публикацию", f"unschedule:{key}")]])])


def start_batch(chat, user_id):
    data = state_read()
    for old in data["batches"].values():
        if old.get("status") in {"collecting", "awaiting_start", "awaiting_interval", "confirm"} and str(old.get("user_id")) == str(user_id):
            dm(chat, "У тебя уже есть незавершённая пакетная загрузка. Заверши её или отмени.")
            return
    key = uuid.uuid4().hex
    data["batches"][key] = {"chat_id": int(chat), "user_id": int(user_id),
                            "paths": [], "status": "collecting", "created": int(time.time())}
    state_write(data)
    dm(chat, "📦 Режим пакетной загрузки включён.\n\nОтправляй GIF и PNG по одному. Когда закончишь, нажми «Готово».",
       [kb([[btn("Готово", f"batchdone:{key}"), btn("Отмена", f"batchcancel:{key}")]])])

def batch_add_file(chat, user_id, path):
    data = state_read()
    sessions = [(k, v) for k, v in data["batches"].items()
                if v.get("status") == "collecting" and str(v.get("user_id")) == str(user_id)]
    if not sessions: return False
    key, batch = sessions[-1]
    batch.setdefault("paths", []).append(str(path))
    state_write(data)
    dm(chat, f"Добавлено в пакет: {len(batch['paths'])}. Отправляй следующую или нажми «Готово».")
    return True

def batch_show_interval(chat, key, batch):
    dm(chat, f"Первая публикация: {fmt_msk(batch['start_at'])}\n"
             f"Файлов в пакете: {len(batch.get('paths', []))}\n\nВыбери интервал:",
       [kb([[btn("0,5 ч", f"batchinterval30:{key}"),
             btn("1 ч", f"batchinterval60:{key}"),
             btn("2 ч", f"batchinterval120:{key}")],
            [btn("Отмена", f"batchcancel:{key}")]])])

def batch_confirm(chat, key, batch):
    start = datetime.fromisoformat(batch["start_at"])
    interval_minutes = int(batch["interval_minutes"])
    count = len(batch.get("paths", []))
    last = start + timedelta(minutes=interval_minutes * max(0, count - 1))
    interval_label = {30: "30 минут (0,5 ч)", 60: "1 час", 120: "2 часа"}.get(interval_minutes, f"{interval_minutes} минут")
    dm(chat, f"📦 Пакет: {count} публикаций\nПервая: {fmt_msk(start.isoformat())}\n"
             f"Интервал: {interval_label}\nПоследняя: {fmt_msk(last.isoformat())}\n\nСоздать очередь?",
       [kb([[btn("Подтвердить", f"batchconfirm:{key}"), btn("Отмена", f"batchcancel:{key}")]])])

def batch_cancel(chat, key, batch):
    for filename in batch.get("paths", []):
        Path(filename).unlink(missing_ok=True)
    data = state_read()
    batch["status"] = "cancelled"
    batch["finished"] = int(time.time())
    data["batches"][key] = batch
    state_write(data)
    dm(chat, "Пакетная загрузка отменена. Файлы удалены с сервера.", [menu_keyboard()])

def api(method, path, **kwargs):
    if not TOKEN: raise RuntimeError("Не задан MAX_BOT_TOKEN")
    r = http.request(method, API + path, timeout=90, **kwargs)
    if not r.ok: raise RuntimeError(f"MAX API HTTP {r.status_code}: {r.text[:1000]}")
    return r.json() if r.content else {}

def dm(chat_id, text, attachments=None):
    body = {"text": text}
    if attachments: body["attachments"] = attachments
    return api("POST", f"/messages?{urlencode({'user_id': chat_id})}", json=body)

def find_token(obj):
    if isinstance(obj, dict):
        t = obj.get("token")
        if isinstance(t, str) and t.strip(): return t.strip()
        for v in obj.values():
            found = find_token(v)
            if found: return found
    if isinstance(obj, list):
        for v in obj:
            found = find_token(v)
            if found: return found
    return None

def upload(path):
    init = api("POST", "/uploads?type=image")
    upload_url = init.get("url")
    if not upload_url: raise RuntimeError("MAX не вернул URL загрузки")
    with path.open("rb") as f:
        r = http.post(upload_url, headers={"Authorization": TOKEN},
                          files={"data": (path.name, f, "application/octet-stream")}, timeout=180)
    r.raise_for_status()
    try: data = r.json()
    except ValueError as e: raise RuntimeError("MAX вернул не JSON при загрузке") from e
    token = find_token(data) or find_token(init)
    if not token: raise RuntimeError("В ответе загрузки не найден token")
    return token

def publish(path):
    if not CHANNEL_ID: raise RuntimeError("Не задан MAX_GIF_CHANNEL_ID")
    token = upload(path)
    body = {"text": SIGNATURE, "format": "markdown",
            "attachments": [{"type": "image", "payload": {"token": token}}]}
    url = f"/messages?{urlencode({'chat_id': CHANNEL_ID})}"
    for i, delay in enumerate((5, 15, 30, 60)):
        r = http.post(API + url, json=body, timeout=90)
        if r.ok: return r.json() if r.content else {}
        try: err = r.json()
        except ValueError: err = {}
        if err.get("code") == "attachment.not.ready" and i < 3:
            time.sleep(delay); continue
        raise RuntimeError(f"Публикация не принята: HTTP {r.status_code}: {r.text[:1000]}")
    raise RuntimeError("MAX не обработал вложение")

def image_urls(attachments):
    urls = []
    for a in attachments or []:
        if a.get("type") in {"image", "file"}:
            payload = a.get("payload") or {}
            url = payload.get("url")
            if url and url not in urls:
                urls.append(url)
    return urls

def image_url(attachments):
    urls = image_urls(attachments)
    return urls[0] if urls else None

def download(url):
    u = urlparse(url)
    if u.scheme != "https" or not u.hostname:
        raise RuntimeError("Некорректная ссылка на файл")

    r = http.get(url, stream=True, timeout=(15, 90))
    r.raise_for_status()
    ctype = (r.headers.get("Content-Type") or "").split(";")[0].lower()
    url_suffix = Path(u.path).suffix.lower()

    # MAX иногда отдаёт URL без расширения или общий Content-Type.
    # Поэтому определяем GIF/PNG также по сигнатуре реального файла.
    path = INBOX / f"{int(time.time())}_{uuid.uuid4().hex[:8]}.upload"
    size = 0
    head = b""
    try:
        with path.open("wb") as f:
            for chunk in r.iter_content(262144):
                if not chunk:
                    continue
                if len(head) < 16:
                    head += chunk[:16 - len(head)]
                size += len(chunk)
                if size > MAX_BYTES:
                    raise RuntimeError(f"Файл больше лимита {MAX_BYTES // 1048576} МБ")
                f.write(chunk)

        if not size:
            raise RuntimeError("Файл пустой")

        if head.startswith(b"\x89PNG\r\n\x1a\n"):
            suffix = ".png"
        elif head.startswith((b"GIF87a", b"GIF89a")):
            suffix = ".gif"
        elif head.startswith(b"RIFF") and head[8:12] == b"WEBP":
            # MAX может перекодировать PNG, отправленный как изображение, в WebP.
            suffix = ".webp"
        elif url_suffix in {".gif", ".png"}:
            suffix = url_suffix
        elif ctype == "image/gif":
            suffix = ".gif"
        elif ctype == "image/png":
            suffix = ".png"
        else:
            raise RuntimeError(
                f"Формат файла не распознан (Content-Type: {ctype or 'не указан'}). "
                "Поддерживаются GIF, PNG и WebP."
            )

        final_path = path.with_suffix(suffix)
        path.replace(final_path)
        return final_path
    except Exception:
        path.unlink(missing_ok=True)
        raise

def preview(chat_id, user_id, path):
    token = upload(path)
    key = uuid.uuid4().hex
    data = state_read()
    data["pending"][key] = {"path": str(path), "chat_id": int(chat_id),
                            "user_id": int(user_id), "status": "pending", "created": int(time.time())}
    state_write(data)
    buttons = kb([[btn("Опубликовать", f"publish:{key}"), btn("Отмена", f"cancel:{key}")],
                  [btn("Отложить публикацию", f"schedule:{key}")]])
    dm(chat_id, "Проверь открытку. Опубликовать её сейчас или запланировать?",
       [{"type": "image", "payload": {"token": token}}, buttons])

def on_message(update):
    msg = update.get("message") or {}
    uid = (msg.get("sender") or {}).get("user_id")
    chat = uid
    if not uid or not chat: return
    if not OWNER_ID:
        dm(chat, f"Твой MAX user_id: {uid}\n\nДобавь это число в MAX_OWNER_USER_ID в Bothost и перезапусти бота.")
        return
    if str(uid) != OWNER_ID: return
    body = msg.get("body") or {}
    raw = (body.get("text") or "").strip()
    txt = raw.lower()
    if txt in {"/start", "start", "/help", "помощь", "🏠 старт"}:
        show_main_menu(
            chat,
            "Привет! Я «ПромтПост» 💛\n\n"
            "Присылай GIF или PNG — покажу предпросмотр. "
            "Можно опубликовать сразу или запланировать на нужное время.\n\n"
            "Кнопка «Мои запланированные» покажет очередь публикаций."
        )
        return
    if txt in {"/scheduled", "мои запланированные", "запланированные", "📋 мои запланированные"}:
        list_scheduled(chat); return
    if txt in {"📦 загрузка пакетом", "загрузка пакетом", "/batch"}:
        start_batch(chat, uid); return
    data = state_read()
    waiting = [(k,v) for k,v in data["pending"].items()
               if v.get("status") == "awaiting_datetime" and str(v.get("user_id")) == str(uid)]
    if waiting and raw:
        key, item = waiting[-1]
        try:
            dt = parse_msk_datetime(raw)
            if dt <= now_msk():
                dm(chat, "Это время уже прошло. Введи будущую дату: ДД.ММ.ГГГГ ЧЧ:ММ."); return
            item["status"] = "schedule_confirm"; item["publish_at"] = dt.isoformat()
            state_write(data); schedule_confirm(chat, key, item["publish_at"])
        except ValueError:
            dm(chat, "Не распознала дату. Формат: ДД.ММ.ГГГГ ЧЧ:ММ, например 30.12.2026 09:30.")
        return
    batch_waiting = [(k, v) for k, v in data["batches"].items()
                     if v.get("status") == "awaiting_start" and str(v.get("user_id")) == str(uid)]
    if batch_waiting and raw:
        key, batch = batch_waiting[-1]
        try:
            dt = parse_msk_datetime(raw)
            if dt <= now_msk():
                dm(chat, "Это время уже прошло. Введи будущее время: ДД.ММ.ГГГГ ЧЧ:ММ.")
                return
            batch["start_at"] = dt.isoformat()
            batch["status"] = "awaiting_interval"
            state_write(data)
            batch_show_interval(chat, key, batch)
        except ValueError:
            dm(chat, "Не распознала дату. Формат: ДД.ММ.ГГГГ ЧЧ:ММ.")
        return
    urls = image_urls(body.get("attachments") or [])
    if not urls:
        dm(chat, "Пришли GIF или PNG файлом/изображением. Видео пока не поддерживается."); return
    for url in urls:
        try:
            path = download(url)
            if batch_add_file(int(chat), int(uid), path):
                log.info("Файл добавлен в пакет %s", path.name)
            else:
                preview(int(chat), int(uid), path)
                log.info("Получен файл %s", path.name)
        except Exception as e:
            log.exception("Ошибка обработки входящего файла")
            dm(chat, f"Не удалось обработать один из файлов: {e}")

def on_callback(update):
    cb = update.get("callback") or {}
    uid = (cb.get("user") or {}).get("user_id")
    if not OWNER_ID or str(uid) != OWNER_ID: return
    m = re.fullmatch(r"(publish|cancel|schedule|back|date|confirm|cancelplan|unschedule|delay(?:[1-9]|10)|batchdone|batchcancel|batchinterval(?:30|60|120)|batchconfirm):([0-9a-f]{32})", cb.get("payload", ""))
    if not m: return
    action, key = m.groups()
    data = state_read()
    if action.startswith("batch"):
        batch = data["batches"].get(key)
        if not batch or str(batch.get("user_id")) != str(uid): return
        chat = int(batch["chat_id"])
        if action == "batchcancel":
            batch_cancel(chat, key, batch); return
        if action == "batchdone":
            if batch.get("status") != "collecting": return
            if not batch.get("paths"):
                dm(chat, "Пакет пока пустой. Сначала отправь хотя бы один GIF или PNG."); return
            batch["status"] = "awaiting_start"
            state_write(data)
            dm(chat, f"Получено файлов: {len(batch['paths'])}.\nУкажи дату и время первой публикации по Москве: ДД.ММ.ГГГГ ЧЧ:ММ.")
            return
        if action.startswith("batchinterval"):
            if batch.get("status") != "awaiting_interval": return
            batch["interval_minutes"] = int(action.replace("batchinterval", ""))
            batch["status"] = "confirm"
            state_write(data)
            batch_confirm(chat, key, batch); return
        if action == "batchconfirm":
            if batch.get("status") != "confirm": return
            paths = batch.get("paths", [])
            start = datetime.fromisoformat(batch["start_at"])
            interval_minutes = int(batch["interval_minutes"])
            if not paths or start <= now_msk():
                dm(chat, "Время старта уже прошло или пакет пуст. Пакет не добавлен."); return
            latest = state_read()
            for index, filename in enumerate(paths):
                task_key = uuid.uuid4().hex
                at = start + timedelta(minutes=interval_minutes * index)
                latest["scheduled"][task_key] = {
                    "path": filename, "chat_id": chat, "user_id": int(uid),
                    "status": "scheduled", "publish_at": at.isoformat(),
                    "created": int(time.time()), "batch_id": key, "batch_index": index + 1
                }
            batch["status"] = "scheduled"
            batch["finished"] = int(time.time())
            latest["batches"][key] = batch
            state_write(latest)
            dm(chat, f"✅ Пакет добавлен в очередь: {len(paths)} публикаций.", [menu_keyboard()])
            list_scheduled(chat)
            return
    item = data["pending"].get(key)
    if action == "unschedule":
        task = data["scheduled"].get(key)
        if not task or task.get("status") != "scheduled": return
        task["status"] = "cancelled"; task["finished"] = int(time.time()); state_write(data)
        Path(task["path"]).unlink(missing_ok=True)
        dm(int(task["chat_id"]), "Отложенная публикация отменена."); return
    if not item: return
    chat, path = int(item["chat_id"]), Path(item["path"])
    if action == "cancel":
        if item.get("status") != "pending": return
        item["status"] = "cancelled"; state_write(data); path.unlink(missing_ok=True)
        dm(chat, "Отменено. В канал ничего не отправлено."); return
    if action == "schedule":
        if item.get("status") == "pending": schedule_menu(chat, key)
        return
    if action == "back":
        if item.get("status") not in {"pending", "awaiting_datetime", "schedule_confirm"}: return
        item["status"] = "pending"; item.pop("publish_at", None); state_write(data)
        dm(chat, "Вернулись к выбору действия.",
           [kb([[btn("Опубликовать", f"publish:{key}"), btn("Отмена", f"cancel:{key}")],
                [btn("Отложить публикацию", f"schedule:{key}")]])])
        return
    if action == "date":
        if item.get("status") != "pending": return
        item["status"] = "awaiting_datetime"; state_write(data)
        dm(chat, "Отправь дату и время по Москве: ДД.ММ.ГГГГ ЧЧ:ММ. Например: 30.12.2026 09:30"); return
    if action.startswith("delay"):
        if item.get("status") != "pending": return
        hours = int(action[5:]); item["status"] = "schedule_confirm"
        item["publish_at"] = (now_msk() + timedelta(hours=hours)).isoformat()
        state_write(data); schedule_confirm(chat, key, item["publish_at"]); return
    if action == "cancelplan":
        if item.get("status") != "schedule_confirm": return
        item["status"] = "pending"; item.pop("publish_at", None); state_write(data)
        dm(chat, "Планирование отменено."); schedule_menu(chat, key); return
    if action == "confirm":
        if item.get("status") != "schedule_confirm": return
        if not path.is_file():
            item["status"] = "missing"; state_write(data); dm(chat, "Файл не найден. Пришли GIF ещё раз."); return
        at = item.get("publish_at")
        if not at or datetime.fromisoformat(at) <= now_msk():
            item["status"] = "pending"; item.pop("publish_at", None); state_write(data)
            dm(chat, "Выбранное время уже прошло. Выбери новое."); schedule_menu(chat, key); return
        data["scheduled"][key] = {"path": str(path), "chat_id": chat, "user_id": int(item["user_id"]),
                                  "status": "scheduled", "publish_at": at, "created": int(time.time())}
        item["status"] = "scheduled"; state_write(data)
        dm(chat, f"✅ Запланировано на {fmt_msk(at)}.", [menu_keyboard()]); return
    if action == "publish":
        if item.get("status") != "pending": return
        if not path.is_file():
            item["status"] = "missing"; state_write(data); dm(chat, "Файл не найден. Пришли GIF ещё раз."); return
        item["status"] = "publishing"; state_write(data)
        try:
            publish(path); item["status"] = "published"; item["finished"] = int(time.time())
            state_write(data); path.unlink(missing_ok=True); dm(chat, f"Опубликовано: {CHANNEL_URL}")
        except Exception as e:
            item["status"] = "failed"; item["error"] = str(e); state_write(data)
            dm(chat, f"Ошибка публикации: {e}\nФайл оставлен на сервере."); log.exception("Ошибка публикации")

async def scheduler_loop():
    log.info("Планировщик запущен (Europe/Moscow)")
    while True:
        try:
            data = state_read()
            due = []
            now = now_msk()
            for key, task in data["scheduled"].items():
                if task.get("status") == "scheduled":
                    at = datetime.fromisoformat(task["publish_at"])
                    if at.tzinfo is None: at = at.replace(tzinfo=MSK)
                    if at <= now:
                        task["status"] = "publishing"; task["started"] = int(time.time())
                        due.append((key, dict(task)))
            if due: state_write(data)
            for key, task in due:
                path, chat = Path(task["path"]), int(task["chat_id"])
                try:
                    if not path.is_file(): raise RuntimeError("Файл запланированной публикации не найден")
                    await asyncio.to_thread(publish, path)
                    latest = state_read(); current = latest["scheduled"].get(key)
                    if current and current.get("status") == "publishing":
                        current["status"] = "published"; current["finished"] = int(time.time()); state_write(latest)
                    path.unlink(missing_ok=True); dm(chat, f"✅ Запланированная открытка опубликована: {CHANNEL_URL}")
                except Exception as e:
                    latest = state_read(); current = latest["scheduled"].get(key)
                    if current and current.get("status") == "publishing":
                        current["status"] = "failed"; current["error"] = str(e); current["finished"] = int(time.time()); state_write(latest)
                    dm(chat, f"❌ Ошибка отложенной публикации: {e}\nФайл оставлен на сервере.")
                    log.exception("Ошибка отложенной публикации %s", key)
        except Exception: log.exception("Ошибка цикла планировщика")
        await asyncio.sleep(15)

@app.on_event("startup")
async def start_scheduler():
    app.state.scheduler_task = asyncio.create_task(scheduler_loop())

@app.on_event("shutdown")
async def stop_scheduler():
    task = getattr(app.state, "scheduler_task", None)
    if task:
        task.cancel()
        try: await task
        except asyncio.CancelledError: pass

@app.get("/")
def root(): return {"service": "ПромтПост MAX GIF bot", "status": "running"}

@app.get("/health")
def health():
    return {"status": "ok", "token": bool(TOKEN), "channel": bool(CHANNEL_ID),
            "owner": bool(OWNER_ID), "webhook_secret": bool(HOOK_SECRET)}

@app.post("/webhook")
async def webhook(request: Request, x_max_bot_api_secret: str | None = Header(default=None)):
    if HOOK_SECRET and x_max_bot_api_secret != HOOK_SECRET:
        raise HTTPException(status_code=401, detail="Invalid webhook secret")
    try: update = await request.json()
    except Exception: raise HTTPException(status_code=400, detail="Invalid JSON")
    try:
        kind = update.get("update_type")
        if kind == "message_created": on_message(update)
        elif kind == "message_callback": on_callback(update)
        elif kind == "bot_started":
            user_id = (update.get("user") or {}).get("user_id")
            log.info("bot_started user=%s", user_id)
            if OWNER_ID and str(user_id) == OWNER_ID:
                show_main_menu(int(user_id), "Привет! Вот меню управления ботом:")
        else: log.info("Ignored update type=%s", kind)
    except Exception: log.exception("Webhook handler error")
    return JSONResponse({"success": True})

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=PORT)
