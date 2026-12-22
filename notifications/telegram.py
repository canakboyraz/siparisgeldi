"""Merkezi Telegram botu — mesaj gönderme ve /start ile hesap bağlama."""
import html
import re
import time

import requests

API = "https://api.telegram.org/bot{token}/{method}"
MAX_TEXT = 4096


def send_message(bot_token: str, chat_id: str, text: str) -> bool:
    """Merkezi bot üzerinden bir kullanıcıya mesaj gönderir."""
    if not bot_token or not chat_id:
        return False
    url = API.format(token=bot_token, method="sendMessage")
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if len(text) > MAX_TEXT:
        payload = _plain(payload)
    error = ""
    for attempt in range(3):
        try:
            r = requests.post(url, json=payload, timeout=10)
        except requests.exceptions.ConnectTimeout as e:
            error = _redact(e, bot_token)
            time.sleep(1)
            continue
        except requests.exceptions.RequestException as e:
            # Mesaj ulaşmış olabilir (yanıt gelmedi): çift bildirim olmasın diye tekrar gönderme.
            error = _redact(e, bot_token)
            break
        if r.ok:
            return True
        error = _redact(f"HTTP {r.status_code} {(r.text or '')[:200]}", bot_token)
        if r.status_code == 400 and "parse_mode" in payload:
            # Müşteri notundaki "<", "&" gibi işaretler HTML'i bozduysa bildirimi düz yazıyla yine de ilet.
            payload = _plain(payload)
            continue
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(_retry_after(r))
            continue
        break
    print(f"[TELEGRAM HATA] chat={chat_id}: {error}")
    return False


def _plain(payload: dict) -> dict:
    """HTML etiketlerini atıp Telegram'ın uzunluk sınırına sığdırır."""
    text = html.unescape(re.sub(r"</?(?:b|i|u|s|code|pre|a)(?:\s[^<>]*)?>", "", payload["text"]))
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT - 1] + "…"
    return {k: v for k, v in dict(payload, text=text).items() if k != "parse_mode"}


def _retry_after(response) -> float:
    try:
        return min(5.0, float((response.json().get("parameters") or {}).get("retry_after") or 1))
    except (ValueError, TypeError, AttributeError):
        return 1.0


def _redact(error, bot_token: str) -> str:
    """Hata metnindeki adres bot anahtarını içerir; kayıtlara yazılmasın."""
    return str(error).replace(bot_token, "***")


def get_updates(bot_token: str, offset: int = 0, timeout: int = 0) -> list:
    """Bota gelen güncellemeleri çeker (/start bağlama olayları için)."""
    if not bot_token:
        return []
    url = API.format(token=bot_token, method="getUpdates")
    try:
        r = requests.get(url, params={"offset": offset, "timeout": timeout}, timeout=timeout + 10)
        r.raise_for_status()
        return r.json().get("result", [])
    except requests.exceptions.RequestException as e:
        print(f"[TELEGRAM getUpdates HATA] {_redact(e, bot_token)}")
        return []


def parse_start_command(update: dict):
    """Bir güncellemeden /start payload'unu ve chat_id'yi çıkarır.

    Döner: (link_token, chat_id) veya (None, None)
    Kullanıcı 'https://t.me/BOT?start=<token>' linkine tıklayınca Telegram
    mesajı '/start <token>' olarak iletir.
    """
    msg = update.get("message") or update.get("edited_message") or {}
    text = (msg.get("text") or "").strip()
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    if text.startswith("/start") and chat_id is not None:
        parts = text.split(maxsplit=1)
        token = parts[1].strip() if len(parts) > 1 else ""
        return (token or None), str(chat_id)
    return None, (str(chat_id) if chat_id is not None else None)
