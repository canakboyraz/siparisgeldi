"""Migros Yemek (Gourmet) entegrasyonu.

İki yön vardır:
  1. TERS AKIŞ (webhook) — Migros bize düz JSON POST eder (sipariş oluştu / iptal /
     kurye durumu). Notifier'ın çekirdeği budur; şifreleme YOKTUR.
  2. İLERİ AKIŞ (API) — biz Migros'a istek atarız (mağaza listesi, sipariş onay).
     GetDefinedActiveRestaurantApiKeys hariç tüm POST gövdeleri AES-256-ECB ile
     şifrelenip {"value": "<base64>"} olarak gönderilir. XApiKey header'ı = restoran
     api key. Bu kısım "sipariş onaylama" gibi ileri özellikler için hazırdır.

Doküman: MIGROS YEMEK API DOKUMANTASYONU.pdf
Test base:  https://test.gourmet.migrosonline.com
Canlı base: https://gourmet.migrosonline.com
"""
import base64
import json
import requests
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives import padding

DEFAULT_BASE = "https://gourmet.migrosonline.com"


# ── Rijndael / AES-256-ECB + PKCS7 (C# RijndaelManaged ECB ile birebir) ──────

def aes_encrypt(plaintext: str, secret_key: str) -> str:
    """UTF-8 metni AES-256-ECB + PKCS7 ile şifreler, base64 döner."""
    key = secret_key.encode("utf-8")
    padder = padding.PKCS7(128).padder()
    data = padder.update(plaintext.encode("utf-8")) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    ct = enc.update(data) + enc.finalize()
    return base64.b64encode(ct).decode("ascii")


def aes_decrypt(b64_ciphertext: str, secret_key: str) -> str:
    """base64 AES-256-ECB şifreli metni çözer, UTF-8 döner."""
    key = secret_key.encode("utf-8")
    ct = base64.b64decode(b64_ciphertext)
    dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    pt = dec.update(ct) + dec.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return (unpadder.update(pt) + unpadder.finalize()).decode("utf-8")


# ── İleri akış API istemcisi (opsiyonel/gelecek özellikler) ──────────────────

def _headers(api_key: str) -> dict:
    return {"XApiKey": api_key, "Content-Type": "application/json"}


def api_get(endpoint: str, api_key: str, base_url: str = DEFAULT_BASE, params: dict = None):
    r = requests.get(f"{base_url}{endpoint}", headers=_headers(api_key),
                     params=params or {}, timeout=15)
    r.raise_for_status()
    return r.json()


def api_post(endpoint: str, body: dict, api_key: str, secret_key: str,
             base_url: str = DEFAULT_BASE) -> dict:
    """Şifreli POST: gövde AES ile şifrelenip {'value':...} olarak gönderilir.
    Yanıt da şifreliyse çözülür."""
    payload = {"value": aes_encrypt(json.dumps(body), secret_key)}
    r = requests.post(f"{base_url}{endpoint}", headers=_headers(api_key),
                      json=payload, timeout=20)
    r.raise_for_status()
    data = r.json()
    # Yanıt {"value": "<şifreli>"} biçimindeyse çöz
    if isinstance(data, dict) and set(data.keys()) == {"value"} and isinstance(data["value"], str):
        try:
            return json.loads(aes_decrypt(data["value"], secret_key))
        except Exception:
            return data
    return data


def test_connection(api_key: str, secret_key: str = "", base_url: str = DEFAULT_BASE):
    """Restoran API key'ini doğrular (GetStoreGroups — şifreleme gerektirmez).
    (ok: bool, mesaj: str, data) döner."""
    try:
        data = api_get("/Store/GetStoreGroups", api_key, base_url)
        groups = data.get("data", data) if isinstance(data, dict) else data
        n = len(groups) if isinstance(groups, list) else "?"
        return True, f"Bağlantı doğrulandı ({n} marka/zincir bulundu).", groups
    except requests.exceptions.HTTPError as e:
        code = e.response.status_code if e.response is not None else "?"
        if code in (401, 403):
            return False, "API Key geçersiz veya yetkisiz (401/403).", None
        return False, f"Migros API hatası: HTTP {code}", None
    except requests.exceptions.RequestException as e:
        return False, f"Bağlantı hatası: {e}", None


# Sipariş durum güncelleme değerleri (v2/UpdateOrderStatus)
ORDER_STATUS_APPROVED  = "Approved"
ORDER_STATUS_REJECTED  = "Rejected"
ORDER_STATUS_PREPARED  = "Prepared"
ORDER_STATUS_DELIVERY  = "Delivery"
ORDER_STATUS_COMPLETED = "Completed"


def update_order_status(order_id, new_status: str, store_id, api_key: str, secret_key: str,
                        cancel_reason_id=None, base_url: str = DEFAULT_BASE) -> dict:
    """Siparişin durumunu Migros'ta günceller (onay/ret/hazırlandı vb.).
    Notifier MVP'de kullanılmaz; ileride 'siparişi onayla' butonu için hazırdır."""
    body = {"orderId": order_id, "orderStatus": new_status, "storeId": store_id}
    if new_status == ORDER_STATUS_REJECTED and cancel_reason_id is not None:
        body["cancelReasonId"] = cancel_reason_id
    return api_post("/Order/v2/UpdateOrderStatus", body, api_key, secret_key, base_url)


def get_cancel_reasons(api_key: str, base_url: str = DEFAULT_BASE) -> list:
    """Migros iptal/red sebebi listesini döndürür."""
    data = api_get("/Mapping/v2/GetCancelReasons", api_key, base_url)
    if isinstance(data, dict):
        reasons = data.get("data") or data.get("Data") or []
        return reasons if isinstance(reasons, list) else []
    return data if isinstance(data, list) else []


def cancel_order(order_id, store_id, user_id, cancel_reason_id, api_key: str, secret_key: str,
                 base_url: str = DEFAULT_BASE, notify_user: bool = True) -> dict:
    """Onaylanmış Migros siparişini iptal eder."""
    body = {
        "orderId": order_id,
        "storeId": store_id,
        "notifyUser": bool(notify_user),
        "cancelReasonId": cancel_reason_id,
        "userId": user_id,
    }
    return api_post("/Order/v2/CancelOrder", body, api_key, secret_key, base_url)


def set_store_status(store_id, api_key: str, secret_key: str, base_url: str = DEFAULT_BASE,
                     active: bool = True, warehouse_id=None) -> dict:
    """Restoranı Migros'ta satışa açar veya kapatır."""
    body = {"storeId": store_id}
    if warehouse_id:
        body["warehouseId"] = warehouse_id
    endpoint = "/Store/ActivateStore" if active else "/Store/DeactivateStore"
    return api_post(endpoint, body, api_key, secret_key, base_url)


def _check(data) -> dict:
    """Gourmet cevabındaki success=false durumunu hataya çevirir."""
    if isinstance(data, dict) and data.get("success") is False:
        err = data.get("errorMessage") or {}
        detail = err.get("errorDetail") or err.get("errorTitle") or "bilinmeyen hata"
        raise RuntimeError(f"Migros: {detail}")
    return data


def _menu_price(item: dict, keys):
    """Menü fiyatı: düz sayı (TL) ya da {amountAsPenny|amount|value} nesnesi olabilir."""
    for key in keys:
        value = item.get(key)
        if isinstance(value, bool) or value in (None, ""):
            continue
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value.replace(",", "."))
            except ValueError:
                continue
        if isinstance(value, dict):
            if isinstance(value.get("amountAsPenny"), (int, float)):
                return value["amountAsPenny"] / 100.0
            for sub in ("amount", "value", "price"):
                if isinstance(value.get(sub), (int, float)):
                    return float(value[sub])
    return None


def get_store_menu_products(store_id, store_group_id, api_key: str, secret_key: str,
                            base_url: str = DEFAULT_BASE) -> list:
    """Restorandaki menü ürünleri ve restorana göre durumları: [{id, name, status}].
    Servis: Menu/GetMenuDetailsByStoreAndStoreGroupId"""
    body = {"storeId": int(store_id), "storeGroupId": int(store_group_id)}
    data = _check(api_post("/Menu/GetMenuDetailsByStoreAndStoreGroupId", body, api_key, secret_key, base_url))
    menu = (data or {}).get("data") or {}
    rows, seen = [], set()
    for header in menu.get("menuHeaderInfos") or []:
        section = str(next((header.get(k) for k in ("headerName", "name", "menuHeaderName", "title") if header.get(k)), "")).strip()
        for item in header.get("foodMenuItemDetailsDTOs") or []:
            pid = item.get("productId")
            if pid is None or pid in seen:
                continue
            seen.add(pid)
            rows.append({
                "id": pid,
                "name": str(item.get("productName") or "").strip(),
                "status": str(item.get("status") or "").upper(),
                # Migros menüsünde "Fiyat" = defaultPrimaryDiscountedPrice, "Üstü çizili" = defaultPrimaryPrice
                "price": _menu_price(item, ("defaultPrimaryDiscountedPrice", "price", "salePrice", "salesPrice",
                                            "sellingPrice", "productPrice", "unitPrice", "menuPrice",
                                            "defaultPrimaryPrice", "listPrice")),
                "list_price": _menu_price(item, ("defaultPrimaryPrice", "strikeThroughPrice", "strikethroughPrice",
                                                 "crossedPrice", "oldPrice", "originalPrice")),
                "raw_keys": sorted(item.keys()) if not rows else None,
                "section": section,
            })
    _normalize_pennies(rows)
    return rows


def _normalize_pennies(rows):
    """Migros tutarları bazı servislerde kuruş olarak gelir: menüdeki tüm fiyatlar tam sayı ve
    ortancası 1000'in üstündeyse (ör. 22000 = 220 TL) kuruştan TL'ye çevrilir."""
    values = sorted(r["price"] for r in rows if r.get("price"))
    if not values:
        return
    if values[len(values) // 2] > 1000 and all(float(v).is_integer() for v in values):
        for r in rows:
            for key in ("price", "list_price"):
                if r.get(key):
                    r[key] = r[key] / 100.0


def set_product_status(store_id, product_id, active: bool, api_key: str, secret_key: str,
                       base_url: str = DEFAULT_BASE) -> dict:
    """Ürünü restoranda satışa açar/kapatır. Servis: Menu/UpdateProductStatusByStoreId"""
    body = {"storeId": int(store_id), "productId": int(product_id),
            "status": "ACTIVE" if active else "PASSIVE"}
    return _check(api_post("/Menu/UpdateProductStatusByStoreId", body, api_key, secret_key, base_url))


# ── TERS AKIŞ: Webhook ayrıştırma ve mesaj formatlama ────────────────────────

WEBHOOK_ORDER_CREATED   = "order_created"
WEBHOOK_ORDER_CANCELED  = "order_canceled"
WEBHOOK_DELIVERY_STATUS = "delivery_status"
WEBHOOK_UNKNOWN         = "unknown"


def detect_webhook_type(p: dict) -> str:
    """Gelen webhook payload'unun tipini alan yapısına göre belirler."""
    if not isinstance(p, dict):
        return WEBHOOK_UNKNOWN
    if "deliveryStatus" in p:
        return WEBHOOK_DELIVERY_STATUS
    # Order Canceled modeli: {OrderId, StoreId, UserId} (baş harf büyük)
    if "OrderId" in p and "items" not in p and "customer" not in p:
        return WEBHOOK_ORDER_CANCELED
    # Order Created modeli: tam sipariş — id + items/customer/store
    if "id" in p and ("items" in p or "customer" in p or "store" in p):
        return WEBHOOK_ORDER_CREATED
    return WEBHOOK_UNKNOWN


def _penny(prices: dict, *keys) -> str:
    """prices içinden ilk bulunan anahtarın 'text' değerini döndürür."""
    for k in keys:
        node = (prices or {}).get(k) or {}
        if node.get("text"):
            return node["text"]
    return ""


# ── Ödeme tipleri ────────────────────────────────────────────────────────────
# Kaynak: PaymentMethod/GetPaymentMethodsByStoreId (data.onlinePayments /
# data.onDeliveryPayments). Webhook'ta payment.type.name olarak gelir.
# Bilinmeyen bir tip gelirse eski davranışa (Migros'un açıklaması/adı) düşülür.
PAYMENT_LABELS = {
    # Online (sipariş anında ödenmiş)
    "MONEY_YEMEK_MAIN": "Money Yemek",
    "MONEY_PAY": "MoneyPay",
    "ONLINE_CARD_PAYMENT": "Kredi/Banka Kartı",
    "GARANTI_PAY": "Garanti Pay",
    # Kapıda (teslimatta tahsil edilecek)
    "CREDIT_CARD_ON_DELIVERY": "Kredi/Banka Kartı",
    "CASH_ON_DELIVERY": "Nakit",
    "MULTINET_ON_DELIVERY": "Multinet",
    "MULTINET_QR_ON_DELIVERY": "Multinet Karekod",
    "SODEXO_ON_DELIVERY": "Sodexo",
    "METROPOL_ON_DELIVERY": "Metropol",
    "PAYE_ON_DELIVERY": "Paye",
    "TICKET_ON_DELIVERY": "Ticket",
    "SETCARD_ON_DELIVERY": "Setcard",
}
ONLINE_PAYMENT_NAMES = {"MONEY_YEMEK_MAIN", "MONEY_PAY", "ONLINE_CARD_PAYMENT", "GARANTI_PAY"}


def payment_is_online(p: dict):
    """Ödeme online mı (True), kapıda mı (False), bilinmiyor mu (None).

    Önce Migros'un gönderdiği payment.type.isOnlinePayment bayrağına bakar;
    yoksa bilinen ödeme tipi adlarından çıkarır.
    """
    ptype = ((p or {}).get("payment") or {}).get("type") or {}
    flag = ptype.get("isOnlinePayment")
    if isinstance(flag, bool):
        return flag
    name = str(ptype.get("name") or "").strip().upper()
    if name in ONLINE_PAYMENT_NAMES:
        return True
    if name.endswith("_ON_DELIVERY"):
        return False
    return None


def payment_label(p: dict, emoji: bool = False) -> str:
    """Kasiyer/kurye için okunur ödeme etiketi.

    Örn. "Online – Money Yemek (ödendi)", "Kapıda – Multinet (tahsil edilecek)".
    Tip tanınmıyorsa ve online/kapıda bilgisi de yoksa Migros'un açıklaması
    ya da adı olduğu gibi döner (önceki davranış).
    """
    ptype = ((p or {}).get("payment") or {}).get("type") or {}
    name = str(ptype.get("name") or "").strip()
    raw = ptype.get("description") or name or "-"
    online = payment_is_online(p)
    if online is None:
        return raw
    method = PAYMENT_LABELS.get(name.upper()) or raw
    if online:
        prefix = "💳 Online" if emoji else "Online"
        return f"{prefix} – {method} (ödendi)"
    prefix = "🚪 Kapıda" if emoji else "Kapıda"
    return f"{prefix} – {method} (tahsil edilecek)"


def extract_order_fields(p: dict) -> dict:
    """Order Created payload'undan DB Order alanlarını çıkarır."""
    prices = p.get("prices") or {}
    total_penny = ((prices.get("total") or {}).get("amountAsPenny")) or 0
    payment = ((p.get("payment") or {}).get("type") or {})
    return {
        "external_id": str(p.get("id")),
        "order_number": str(p.get("id")),
        "status": p.get("status", "NEW_PENDING"),
        "total_price": round(total_penny / 100.0, 2),
        "payment_type": payment.get("name", ""),
        "app_source": "Migros Yemek",
        "customer_note": (p.get("extendedProperties") or {}).get("orderNote", "") or "",
    }


def summarize_items(p: dict, max_items: int = 4) -> str:
    """Migros siparişini WhatsApp şablonuna sığacak şekilde detaylı özetler."""
    items = p.get("items") or []
    parts = []
    for it in items[:max_items]:
        item = f"{it.get('amount', 1)} x {it.get('name', '?')}"
        details = _item_detail_parts(it)
        if details:
            item += " (" + "; ".join(details) + ")"
        if it.get("note"):
            item += f" - Not: {it['note']}"
        parts.append(item)
    s = ", ".join(parts) if parts else "-"
    more = len(items) - max_items
    if more > 0:
        s += f" +{more} urun"

    extras = _order_extra_parts(p)
    if extras:
        s += " | " + " | ".join(extras)
    return s[:900]


def summarize_items_for_display(p: dict, max_items: int = 4) -> str:
    """Migros siparişini Telegram gibi zengin metin kanalları için özetler."""
    text = summarize_items(p, max_items=max_items)
    replacements = {
        "Cikarilacak": "Çıkarılacak",
        "Siparis notu": "Sipariş notu",
        "Zili calmayin": "Zili çalmayın",
        "Zili calin": "Zili çalın",
        "Temassiz teslimat": "Temassız teslimat",
        "Catal bicak gondermeyin": "Çatal bıçak göndermeyin",
        "Adres tarifi": "Adres tarifi",
        "+": "+",
    }
    for old, new in replacements.items():
        text = text.replace(old, new)
    return text


def _item_detail_parts(item: dict) -> list:
    details = []
    for op in (item.get("options") or []):
        name = op.get("itemNames") or op.get("headerName")
        if not name:
            continue
        header = op.get("headerName")
        qty = op.get("quantity")
        suffix = f" x{qty}" if qty and qty != 1 else ""
        if op.get("excluded"):
            details.append(f"Cikarilacak: {name}{suffix}")
        elif header and header != name:
            details.append(f"{header}: {name}{suffix}")
        else:
            details.append(f"{name}{suffix}")
    return details


def _order_extra_parts(p: dict) -> list:
    ext = p.get("extendedProperties") or {}
    extras = []
    if ext.get("orderNote"):
        extras.append(f"Siparis notu: {ext['orderNote']}")
    if ext.get("ringDoorBell") is False:
        extras.append("Zili calmayin")
    elif ext.get("ringDoorBell") is True:
        extras.append("Zili calin")
    if ext.get("contactlessDelivery"):
        extras.append("Temassiz teslimat")
    if ext.get("saveGreen"):
        extras.append("Catal bicak gondermeyin")

    addr = (p.get("customer") or {}).get("deliveryAddress") or {}
    direction = addr.get("direction")
    detail = addr.get("detail")
    if direction:
        extras.append(f"Adres tarifi: {direction}")
    if detail:
        extras.append(f"Adres: {detail}")
    return extras


def _escaped(node):
    """Müşteri/ürün metinlerindeki <, >, & işaretleri Telegram'ın HTML biçimini bozmasın."""
    import html
    if isinstance(node, dict):
        return {k: _escaped(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_escaped(v) for v in node]
    return html.escape(node, quote=False) if isinstance(node, str) else node


def format_order_created(p: dict) -> str:
    p = _escaped(p)
    order_id = p.get("id", "N/A")
    store    = (p.get("store") or {}).get("name", "-")
    customer = (p.get("customer") or {}).get("fullName", "-")
    prices   = p.get("prices") or {}
    total    = _penny(prices, "total")
    discounted = _penny(prices, "discounted", "migrosDiscounted")

    provider = p.get("deliveryProvider", "")
    provider_map = {"RESTAURANT": "🏪 Restoran Kuryesi", "MIGROS": "🛵 Migros Kuryesi"}
    provider_label = provider_map.get(provider, provider or "-")

    pay_label = payment_label(p)

    # Ürünler
    items_text = ""
    for it in (p.get("items") or []):
        amount = it.get("amount", 1)
        name   = it.get("name", "?")
        items_text += f"  • {name} x{amount}\n"
        for op in (it.get("options") or []):
            opt = op.get("itemNames") or op.get("headerName")
            if opt:
                header = op.get("headerName")
                qty = op.get("quantity")
                suffix = f" x{qty}" if qty and qty != 1 else ""
                if op.get("excluded"):
                    items_text += f"    ❌ Çıkarılacak: {opt}{suffix}\n"
                elif header and header != opt:
                    items_text += f"    ↳ {header}: {opt}{suffix}\n"
                else:
                    items_text += f"    ↳ {opt}{suffix}\n"
        note = it.get("note")
        if note:
            items_text += f"    📝 Ürün notu: {note}\n"
    if not items_text:
        items_text = "  (ürün bilgisi yok)\n"

    ext = p.get("extendedProperties") or {}
    address = ((p.get("customer") or {}).get("deliveryAddress") or {})
    addr = address.get("detail", "")
    direction = address.get("direction", "")

    msg = (
        f"🆕 <b>YENİ SİPARİŞ — Migros Yemek</b>\n"
        f"{'━'*28}\n"
        f"📋 <b>Sipariş No:</b> #{order_id}\n"
        f"🏪 <b>Şube:</b> {store}\n"
        f"👤 <b>Müşteri:</b> {customer}\n"
        f"{'━'*28}\n"
        f"🛍️ <b>Ürünler:</b>\n{items_text}"
        f"{'━'*28}\n"
        f"💰 <b>Tutar:</b> {total or '-'}\n"
    )
    if discounted and discounted != total:
        msg += f"🏷️ <b>İndirimli:</b> {discounted}\n"
    msg += (
        f"💳 <b>Ödeme:</b> {pay_label}\n"
        f"🚀 <b>Teslimat:</b> {provider_label}\n"
    )
    if addr:
        msg += f"📍 <b>Adres:</b> {addr}\n"
    if direction:
        msg += f"🧭 <b>Adres Tarifi:</b> {direction}\n"
    if ext.get("orderNote"):
        msg += f"🗒️ <b>Sipariş Notu:</b> {ext['orderNote']}\n"
    flags = []
    if ext.get("ringDoorBell") is False:
        flags.append("🔕 Zili çalmayın")
    elif ext.get("ringDoorBell") is True:
        flags.append("🔔 Zili çalın")
    if ext.get("contactlessDelivery"):
        flags.append("🤝 Temassız teslimat")
    if ext.get("saveGreen"):
        flags.append("🍴 Çatal bıçak göndermeyin")
    if flags:
        msg += "ℹ️ " + " · ".join(flags) + "\n"
    return msg


def format_order_canceled(p: dict, original_order: dict = None) -> str:
    p = _escaped(p)
    original_order = _escaped(original_order)
    order_id = p.get("OrderId") or p.get("orderId", "N/A")
    msg = (
        f"❌ <b>SİPARİŞ İPTAL EDİLDİ — Migros Yemek</b>\n"
        f"{'━'*28}\n"
        f"📋 <b>Sipariş No:</b> #{order_id}\n"
    )
    if original_order:
        prices = original_order.get("prices") or {}
        total = _penny(prices, "total", "discounted", "migrosDiscounted", "restaurantDiscounted")
        items = summarize_items_for_display(original_order)
        note = ((original_order.get("extendedProperties") or {}).get("orderNote") or "")
        msg += (
            f"🛍️ <b>Ürünler:</b> {items}\n"
            f"💰 <b>Tutar:</b> {total or '-'}\n"
        )
        if note:
            msg += f"🗒️ <b>Sipariş Notu:</b> {note}\n"

    reason = (
        p.get("CancelReason")
        or p.get("cancelReason")
        or p.get("Reason")
        or p.get("reason")
        or p.get("CancelReasonText")
        or p.get("cancelReasonText")
    )
    if reason:
        msg += f"📌 <b>Neden:</b> {reason}\n"
    msg += "ℹ️ Sipariş iptal/reddedildi.\n"
    return msg


def format_order_status_update(p: dict, status: str, cancel_reason_id: str = "") -> str:
    """Panelden yapılan Migros statü güncellemesini bildirim metnine çevirir."""
    labels = {
        ORDER_STATUS_APPROVED: ("✅", "SİPARİŞ KABUL EDİLDİ", "Sipariş restoran tarafından kabul edildi."),
        ORDER_STATUS_REJECTED: ("❌", "SİPARİŞ REDDEDİLDİ", "Sipariş restoran tarafından reddedildi."),
        ORDER_STATUS_PREPARED: ("🍽️", "SİPARİŞ HAZIRLANDI", "Sipariş hazırlanmaya hazır."),
        ORDER_STATUS_DELIVERY: ("🛵", "SİPARİŞ YOLA ÇIKTI", "Sipariş teslimata çıktı."),
        ORDER_STATUS_COMPLETED: ("🎉", "SİPARİŞ TAMAMLANDI", "Sipariş tamamlandı."),
        "Cancelled": ("❌", "SİPARİŞ İPTAL EDİLDİ", "Sipariş restoran tarafından iptal edildi."),
    }
    emoji, title, description = labels.get(
        status,
        ("ℹ️", f"SİPARİŞ DURUMU: {status}", f"Sipariş durumu {status} olarak güncellendi."),
    )
    order_id = p.get("id") or p.get("orderId") or "N/A"
    msg = (
        f"{emoji} <b>{title} — Migros Yemek</b>\n"
        f"{'━'*28}\n"
        f"📋 <b>Sipariş No:</b> #{order_id}\n"
        f"ℹ️ {description}\n"
    )
    if cancel_reason_id:
        msg += f"📌 <b>İptal/ret sebep ID:</b> {cancel_reason_id}\n"
    return msg


_DELIVERY_MAP = {
    "ASSIGNED_FOR_DELIVERY": ("🧭", "Kurye atandı", "Siparişe kurye atandı."),
    "COURIER_APPROACHED":    ("📶", "Kurye yaklaşıyor", "Kurye restorana 1 km yaklaştı."),
    "COURIER_ARRIVED":       ("🏪", "Kurye ulaştı", "Kurye restorana ulaştı."),
    "IN_DELIVERY":           ("🛵", "Yolda", "Kurye siparişi teslimata çıkardı."),
    "DELIVERED":             ("🎉", "Teslim edildi", "Sipariş müşteriye teslim edildi."),
}


def format_delivery_status(p: dict) -> str:
    p = _escaped(p)
    order_id = p.get("orderId", "N/A")
    ds = p.get("deliveryStatus", "")
    emoji, title, desc = _DELIVERY_MAP.get(ds, ("🚚", ds or "Kurye durumu", ""))
    courier = p.get("courierName")
    msg = (
        f"{emoji} <b>{title.upper()} — Migros Yemek</b>\n"
        f"{'━'*28}\n"
        f"📋 <b>Sipariş No:</b> #{order_id}\n"
    )
    if desc:
        msg += f"ℹ️ {desc}\n"
    if courier:
        msg += f"🧑‍🦯 <b>Kurye:</b> {courier}\n"
    return msg


# Sürüm işareti (senkron doğrulama için) — v1
__migros_version__ = "1.0"
