# -*- coding: utf-8 -*-
from __future__ import annotations
import json, logging, os, re, time, uuid
from pathlib import Path
from urllib.parse import urlencode, urlparse
import requests, truststore
truststore.inject_into_ssl()
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
import uvicorn

ROOT = Path(__file__).resolve().parent
DATA = Path(os.getenv("DATA_DIR", str(ROOT / "data")))
INBOX = DATA / "inbox"
STATE = DATA / "pending.json"
DATA.mkdir(parents=True, exist_ok=True)
INBOX.mkdir(parents=True, exist_ok=True)
load_dotenv(ROOT / ".env")

# Собираем общий CA bundle: стандартные сертификаты certifi + CA Минцифры.
# TLS-проверка остаётся включённой.
import certifi

CERT_DIR = ROOT / "certs"
ROOT_CA = CERT_DIR / "russian_trusted_root_ca_pem.crt"
SUB_CA = CERT_DIR / "russian_trusted_sub_ca_pem.crt"
CA_BUNDLE = DATA / "max_ca_bundle.pem"

def build_ca_bundle():
    missing = [str(p) for p in (ROOT_CA, SUB_CA) if not p.is_file()]
    if missing:
        raise RuntimeError("Не найдены сертификаты Минцифры: " + ", ".join(missing))
    parts = [Path(certifi.where()).read_text(encoding="ascii")]
    parts.append(ROOT_CA.read_text(encoding="ascii"))
    parts.append(SUB_CA.read_text(encoding="ascii"))
    CA_BUNDLE.write_text("\\n".join(parts) + "\\n", encoding="ascii")
    os.chmod(CA_BUNDLE, 0o644)
    return str(CA_BUNDLE)

os.environ["SSL_CERT_FILE"] = build_ca_bundle()
os.environ["REQUESTS_CA_BUNDLE"] = str(CA_BUNDLE)
os.environ["CURL_CA_BUNDLE"] = str(CA_BUNDLE)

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
http = requests.Session()
if TOKEN:
    http.headers.update({"Authorization": TOKEN, "Accept": "application/json"})

def state_read():
    if not STATE.exists(): return {"pending": {}}
    data = json.loads(STATE.read_text(encoding="utf-8"))
    data.setdefault("pending", {})
    return data

def state_write(data):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE)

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

def image_url(attachments):
    for a in attachments or []:
        if a.get("type") in {"image", "file"}:
            p = a.get("payload") or {}
            if p.get("url"): return p["url"]
    return None

def download(url):
    u = urlparse(url)
    if u.scheme != "https" or not u.hostname: raise RuntimeError("Некорректная ссылка на файл")
    r = http.get(url, stream=True, timeout=(15, 90)); r.raise_for_status()
    ctype = (r.headers.get("Content-Type") or "").split(";")[0].lower()
    suffix = Path(u.path).suffix.lower()
    if suffix not in {".gif", ".png"}:
        suffix = ".gif" if ctype == "image/gif" else ".png" if ctype == "image/png" else ""
    if suffix not in {".gif", ".png"}: raise RuntimeError("Пришли GIF или PNG изображением/файлом")
    path = INBOX / f"{int(time.time())}_{uuid.uuid4().hex[:8]}{suffix}"
    size = 0
    with path.open("wb") as f:
        for chunk in r.iter_content(262144):
            if not chunk: continue
            size += len(chunk)
            if size > MAX_BYTES:
                path.unlink(missing_ok=True)
                raise RuntimeError(f"Файл больше лимита {MAX_BYTES // 1048576} МБ")
            f.write(chunk)
    if not size: path.unlink(missing_ok=True); raise RuntimeError("Файл пустой")
    return path

def preview(chat_id, user_id, path):
    token = upload(path)
    key = uuid.uuid4().hex
    data = state_read()
    data["pending"][key] = {"path": str(path), "chat_id": int(chat_id),
                            "user_id": int(user_id), "status": "pending", "created": int(time.time())}
    state_write(data)
    keyboard = {"type": "inline_keyboard", "payload": {"buttons": [[
        {"type": "callback", "text": "Опубликовать", "payload": f"publish:{key}"},
        {"type": "callback", "text": "Отмена", "payload": f"cancel:{key}"}
    ]]}}
    dm(chat_id, "Проверь открытку. Опубликовать её в канал?",
       [{"type": "image", "payload": {"token": token}}, keyboard])

def on_message(update):
    msg = update.get("message") or {}
    sender = msg.get("sender") or {}
    uid = sender.get("user_id")
    recipient = msg.get("recipient") or {}
    chat = recipient.get("chat_id") or msg.get("chat_id") or uid
    if not uid or not chat: return
    if not OWNER_ID:
        dm(chat, f"Твой MAX user_id: {uid}\n\nДобавь это число в переменную MAX_OWNER_USER_ID в Bothost и перезапусти бота.")
        log.info("Bootstrap user_id=%s", uid); return
    if str(uid) != OWNER_ID: return
    body = msg.get("body") or {}
    txt = (body.get("text") or "").strip().lower()
    if txt in {"/start", "start", "/help", "помощь"}:
        dm(chat, "Присылай GIF или PNG — покажу предпросмотр и кнопки публикации.")
        return
    url = image_url(body.get("attachments") or [])
    if not url:
        dm(chat, "Пришли GIF или PNG файлом/изображением. Видео пока не поддерживается.")
        return
    try:
        path = download(url); preview(int(chat), int(uid), path)
        log.info("Получен файл %s", path.name)
    except Exception as e:
        log.exception("Ошибка обработки входящего файла")
        dm(chat, f"Не удалось обработать файл: {e}")

def on_callback(update):
    cb = update.get("callback") or {}
    uid = (cb.get("user") or {}).get("user_id")
    if not OWNER_ID or str(uid) != OWNER_ID: return
    m = re.fullmatch(r"(publish|cancel):([0-9a-f]{32})", cb.get("payload", ""))
    if not m: return
    action, key = m.groups()
    data = state_read(); item = data["pending"].get(key)
    if not item or item.get("status") != "pending": return
    chat = int(item["chat_id"]); path = Path(item["path"])
    if action == "cancel":
        item["status"] = "cancelled"; state_write(data)
        path.unlink(missing_ok=True); dm(chat, "Отменено. В канал ничего не отправлено.")
        return
    if not path.is_file():
        item["status"] = "missing"; state_write(data)
        dm(chat, "Файл не найден. Пришли GIF ещё раз."); return
    # Блокируем повторный callback до отправки, чтобы не получить дубль.
    item["status"] = "publishing"; state_write(data)
    try:
        publish(path)
        item["status"] = "published"; item["finished"] = int(time.time()); state_write(data)
        path.unlink(missing_ok=True); dm(chat, f"Опубликовано: {CHANNEL_URL}")
        log.info("Опубликовано %s", key)
    except Exception as e:
        item["status"] = "failed"; item["error"] = str(e); state_write(data)
        dm(chat, f"Ошибка публикации: {e}\nФайл оставлен на сервере.")
        log.exception("Ошибка публикации")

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
            log.info("bot_started user=%s", (update.get("user") or {}).get("user_id"))
        else: log.info("Ignored update type=%s", kind)
    except Exception: log.exception("Webhook handler error")
    return JSONResponse({"success": True})

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=PORT)
