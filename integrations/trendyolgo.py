"""TrendyolGo API istemcisi — çok kullanıcılı.

Kanıtlanmış tek-kullanıcılı bottan uyarlanmıştır (auth başlığı, endpoint'ler,
mesaj formatları). Her çağrı kullanıcının kendi credential'larıyla yapılır.
"""
import base64
import html
from datetime import datetime, timedelta, timezone
import requests

PROD_BASE = "https://api.tgoapis.com"
SERVICE_MEAL = "meal"
SERVICE_GROCERY = "grocery"
MAX_ORDER_PAGES = 10

# Yeni sipariş için tam detay bildirimi verilecek statüler
NEW_ORDER_STATUSES = {"Created", "Picking"}
# Kısa statü-değişim bildirimi verilecek statüler
STATUS_NOTIFY = {"Picking", "Invoiced", "Shipped", "Delivered", "Cancelled", "UnSupplied", "Returned"}
CANCEL_STATUSES = {"Cancelled", "UnSupplied"}
REFUND_STATUSES = {"Returned", "Refunded", "Refund", "Accepted", "WaitingInAction", "Unresolved"}
ORDER_POLL_STATUSES = "Created,Picking,Invoiced,Shipped,Delivered,Cancelled,UnSupplied"
CLAIM_STATUSES = ("Created", "WaitingInAction", "Accepted", "Rejected", "Cancelled", "Unresolved")


def _headers(supplier_id: str, api_key: str, api_secret: str) -> dict:
    cred = base64.b64encode(f"{api_key}:{api_secret}".encode()).decode()
    return {
        "Authorization": f"Basic {cred}",
        "User-Agent": f"{supplier_id} - SelfIntegration",
        "x-agentname": "SiparisGeldi",
        "x-executor-user": "integration@siparisgeldi.net",
        "Content-Type": "application/json",
    }


def _service(service: str = SERVICE_MEAL) -> str:
    return SERVICE_GROCERY if (service or "").lower() == SERVICE_GROCERY else SERVICE_MEAL


def test_connection(supplier_id: str, api_key: str, api_secret: str, service: str = SERVICE_MEAL):
    """API bağlantısını test eder. (ok: bool, mesaj: str, stores: list) döner."""
    service = _service(service)
    url = f"{PROD_BASE}/integrator/store/{service}/suppliers/{supplier_id}/stores"
    try:
        r = requests.get(url, headers=_headers(supplier_id, api_key, api_secret),
                         params={"page": 0, "size": 10}, timeout=15)
        if r.status_code == 401:
            return False, "API bilgileri hatalı. Supplier ID, API Key ve Secret'ı kontrol edin.", []
        r.raise_for_status()
        data = r.json()
        stores = data.get("restaurants") or data.get("stores") or data.get("content") or []
        return True, f"{len(stores)} restoran bulundu.", stores
    except requests.exceptions.RequestException as e:
        return False, f"Bağlantı hatası: {e}", []


def _timestamp_ms(value: datetime = None) -> int:
    """Saat dilimsiz değerler UTC'dir; sunucunun yerel saatine göre kaymasın."""
    if not value:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return int(value.timestamp() * 1000)


def _status_values(statuses) -> list:
    if isinstance(statuses, str):
        return [s.strip() for s in statuses.split(",") if s.strip()]
    return [str(s).strip() for s in (statuses or []) if str(s).strip()]


def _package_params(statuses, since: datetime = None, repeated_status: bool = False):
    now = datetime.utcnow()
    params = [("page", 0), ("size", 50)]
    if since:
        params.extend([
            ("packageModificationStartDate", _timestamp_ms(since)),
            ("packageModificationEndDate", _timestamp_ms(now)),
        ])
    values = _status_values(statuses)
    if repeated_status:
        params.extend(("status", status) for status in values)
    elif values:
        params.append(("packageStatuses", ",".join(values)))
    return params


def get_orders(supplier_id: str, api_key: str, api_secret: str,
               statuses=ORDER_POLL_STATUSES, service: str = SERVICE_MEAL,
               since: datetime = None) -> list:
    """Aktif siparişleri çeker. Hata olursa boş liste döner."""
    service = _service(service)
    url = f"{PROD_BASE}/integrator/order/{service}/suppliers/{supplier_id}/packages"
    attempts = (
        _package_params(statuses, since),
        _package_params(statuses, since, repeated_status=True),
        _package_params(statuses, None),
    )
    last_error = None
    for params in attempts:
        try:
            return _get_order_page(url, supplier_id, api_key, api_secret, params)
        except requests.exceptions.HTTPError as exc:
            last_error = exc
            if exc.response is None or exc.response.status_code not in (400, 404):
                raise
    orders = _get_orders_status_by_status(url, supplier_id, api_key, api_secret, statuses, since)
    if orders:
        return orders
    try:
        return _get_order_page(url, supplier_id, api_key, api_secret, _package_params(None, None))
    except requests.exceptions.HTTPError as exc:
        last_error = exc
        if exc.response is None or exc.response.status_code not in (400, 404):
            raise
    if last_error:
        raise last_error
    return []


def _get_order_page(url: str, supplier_id: str, api_key: str, api_secret: str, params) -> list:
    """Tüm sayfaları çeker. Yalnız ilk 50 paketi okumak yoğun günde siparişlerin kaçmasına yol açardı."""
    base = [(k, v) for k, v in params if k != "page"]
    size = int(dict(params).get("size") or 50)
    orders, seen = [], set()
    for page in range(MAX_ORDER_PAGES):
        r = requests.get(url, headers=_headers(supplier_id, api_key, api_secret),
                         params=[("page", page)] + base, timeout=15)
        r.raise_for_status()
        data = r.json()
        content = data.get("content") or []
        fresh = [o for o in content if isinstance(o, dict) and str(o.get("id") or id(o)) not in seen]
        seen.update(str(o.get("id") or id(o)) for o in fresh)
        orders.extend(fresh)
        total_pages = data.get("totalPages")
        if len(content) < size or not fresh or (isinstance(total_pages, int) and page + 1 >= total_pages):
            break
    return orders


def _get_orders_status_by_status(url: str, supplier_id: str, api_key: str, api_secret: str,
                                 statuses, since: datetime = None) -> list:
    orders = []
    seen = set()
    for status in _status_values(statuses):
        page = []
        for params in (_package_params(status, since), _package_params(status, None)):
            try:
                page = _get_order_page(url, supplier_id, api_key, api_secret, params)
                break
            except requests.exceptions.HTTPError as exc:
                if exc.response is None or exc.response.status_code not in (400, 404):
                    raise
        for order in page:
            key = str(order.get("id") or order.get("packageId") or order.get("orderNumber") or "")
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            orders.append(order)
    return orders


def get_claims(supplier_id: str, api_key: str, api_secret: str, since: datetime = None,
               service: str = SERVICE_MEAL) -> list:
    """Trendyol Go Market iade kayıtlarını çeker."""
    service = _service(service)
    url = f"{PROD_BASE}/integrator/claim/{service}/suppliers/{supplier_id}/claims"
    now = datetime.utcnow()
    since = since or (now - timedelta(days=1))
    start_ms = _timestamp_ms(since)
    end_ms = _timestamp_ms(now)
    claims = []
    seen = set()
    for status in CLAIM_STATUSES:
        r = requests.get(
            url,
            headers=_headers(supplier_id, api_key, api_secret),
            params={
                "claimItemStatus": status,
                "startDate": start_ms,
                "endDate": end_ms,
                "page": 0,
                "size": 50,
            },
            timeout=15,
        )
        r.raise_for_status()
        for claim in r.json().get("content", []) or []:
            claim_id = str(claim.get("id") or "")
            key = claim_id or f"{claim.get('orderNumber')}-{status}"
            if key and key not in seen:
                seen.add(key)
                claims.append(claim)
    return claims


def _request(method: str, endpoint: str, supplier_id: str, api_key: str, api_secret: str,
             json_body: dict = None):
    url = f"{PROD_BASE}{endpoint}"
    kwargs = {"headers": _headers(supplier_id, api_key, api_secret), "timeout": 15}
    if json_body is not None:
        kwargs["json"] = json_body
    response = requests.request(method, url, **kwargs)
    response.raise_for_status()
    if not response.content:
        return {}
    try:
        return response.json()
    except ValueError:
        return {}


def update_package_status(supplier_id: str, api_key: str, api_secret: str, package_id,
                          action: str, total_price=None, service: str = SERVICE_MEAL):
    service = _service(service)
    body = None
    if service == SERVICE_MEAL:
        endpoints = {
            "pick": f"/integrator/order/{service}/suppliers/{supplier_id}/packages/picked",
            "invoice": f"/integrator/order/{service}/suppliers/{supplier_id}/packages/invoiced",
            "ship": f"/integrator/order/{service}/suppliers/{supplier_id}/packages/{package_id}/manual-shipped",
            "deliver": f"/integrator/order/{service}/suppliers/{supplier_id}/packages/{package_id}/manual-delivered",
        }
        endpoint = endpoints.get(action)
        if action == "pick":
            body = {"packageId": str(package_id), "preparationTime": 30}
        elif action == "invoice":
            body = {"packageId": str(package_id), "actualDate": _timestamp_ms(datetime.utcnow())}
        elif action in {"ship", "deliver"}:
            body = {"actualDate": _timestamp_ms(datetime.utcnow())}
    else:
        endpoints = {
            "pick": f"/integrator/order/{service}/suppliers/{supplier_id}/packages/{package_id}/picked",
            "invoice": f"/integrator/order/{service}/suppliers/{supplier_id}/packages/{package_id}/invoiced",
        }
        endpoint = endpoints.get(action)
        if action == "invoice":
            amount = _as_float(total_price)
            body = {
                "invoiceAmount": amount,
                "bagCount": None,
                "receiptLink": None,
                "invoiceTaxAmount": 0.0,
            }
    if not endpoint:
        raise ValueError("Geçersiz Trendyol Go sipariş aksiyonu")
    return _request("PUT", endpoint, supplier_id, api_key, api_secret, body)


def set_store_working_status(supplier_id: str, store_id: str, api_key: str, api_secret: str,
                             working_status: str, service: str = SERVICE_MEAL):
    service = _service(service)
    status = str(working_status or "").strip().upper()
    if status not in {"OPEN", "CLOSED"}:
        raise ValueError("Geçersiz Trendyol Go restoran durumu")
    if service == SERVICE_GROCERY:
        endpoint = f"/integrator/store/{service}/suppliers/{supplier_id}/stores/{store_id}/working-status"
        return _request("PUT", endpoint, supplier_id, api_key, api_secret, {"workingStatus": status})
    endpoint = f"/integrator/store/{service}/suppliers/{supplier_id}/stores/{store_id}/status"
    return _request("PUT", endpoint, supplier_id, api_key, api_secret, {"status": status})


def get_meal_products(supplier_id: str, store_id: str, api_key: str, api_secret: str) -> list:
    """Restoran menüsündeki ürünler: [{id, name, status, price}] (Trendyol Go Yemek)."""
    endpoint = f"/integrator/product/meal/suppliers/{supplier_id}/stores/{store_id}/products"
    data = _request("GET", endpoint, supplier_id, api_key, api_secret) or {}
    products = data.get("products") if isinstance(data, dict) else data
    rows = []
    for p in products or []:
        if not isinstance(p, dict) or p.get("id") is None:
            continue
        rows.append({
            "id": p.get("id"),
            "name": _clean_text(p.get("name")),
            "status": str(p.get("status") or "").upper(),
            "price": _as_float(p.get("sellingPrice")),
            "list_price": next((_as_float(p.get(k)) for k in ("originalPrice", "listPrice", "strikeThroughPrice",
                                                               "crossedPrice", "marketPrice") if p.get(k) not in (None, "")), None),
        })
    return rows


def get_reviews(supplier_id: str, store_id: str, api_key: str, api_secret: str,
                start_ms: int = None, end_ms: int = None, page: int = 0, size: int = 50) -> list:
    """Restoran değerlendirme ve yorumları (Trendyol Go Yemek, son 7 gün yorum yapılabilir)."""
    from urllib.parse import urlencode
    params = {"page": page, "size": size}
    if start_ms:
        params["startDate"] = int(start_ms)
    if end_ms:
        params["endDate"] = int(end_ms)
    endpoint = (f"/integrator/review/meal/suppliers/{supplier_id}/stores/{store_id}/reviews/filter?"
                + urlencode(params))
    data = _request("GET", endpoint, supplier_id, api_key, api_secret) or {}
    if isinstance(data, list):
        return data
    for key in ("content", "reviews", "data", "items"):
        if isinstance(data.get(key), list):
            return data[key]
    return [data] if data.get("reviewId") else []


def answer_review(supplier_id: str, store_id: str, api_key: str, api_secret: str, review_id: str, text: str):
    """Müşteri yorumuna restoran cevabı gönderir (Trendyol onayından sonra yayınlanır)."""
    endpoint = f"/integrator/review/meal/suppliers/{supplier_id}/stores/{store_id}/reviews/{review_id}/answer"
    return _request("POST", endpoint, supplier_id, api_key, api_secret, {"text": text})


def set_meal_product_status(supplier_id: str, store_id: str, api_key: str, api_secret: str,
                            product_id, active: bool):
    """Ürünü Trendyol Go Yemek'te satışa açar (ACTIVE) ya da kapatır (PASSIVE)."""
    endpoint = (f"/integrator/product/meal/suppliers/{supplier_id}/stores/{store_id}"
                f"/products/{product_id}/status")
    return _request("PUT", endpoint, supplier_id, api_key, api_secret,
                    {"status": "ACTIVE" if active else "PASSIVE"})


# ── Trendyol Go Market: ürün, fiyat, satışa açma/kapama ─────────────────────
# Hepsi eşzamansız: istek bir batchRequestId döner, sonuç get_grocery_batch ile öğrenilir (4 saat saklanır).

GROCERY_PAGE_SIZE = 100
GROCERY_BATCH_LIMIT = 1000


def _grocery_products_base(supplier_id: str) -> str:
    return f"/integrator/product/{SERVICE_GROCERY}/suppliers/{supplier_id}"


def get_grocery_page(supplier_id: str, store_id: str, api_key: str, api_secret: str,
                     page: int = 0, category_id=None, barcode: str = None) -> dict:
    """Marketin ürünlerinden bir sayfa: {"rows": [...], "pages": toplam sayfa, "total": ürün sayısı}."""
    from urllib.parse import urlencode
    params = {"listType": "ALL_PRODUCT", "page": int(page), "size": GROCERY_PAGE_SIZE}
    if category_id not in (None, ""):
        params["categoryIds"] = category_id
    if barcode:
        params["barcode"] = barcode
    endpoint = f"{_grocery_products_base(supplier_id)}/stores/{store_id}/products?" + urlencode(params)
    data = _request("GET", endpoint, supplier_id, api_key, api_secret) or {}
    rows = []
    for p in data.get("content") or []:
        if not isinstance(p, dict) or not p.get("barcode"):
            continue
        category = p.get("category") if isinstance(p.get("category"), dict) else {}
        images = [i.get("url") for i in p.get("images") or [] if isinstance(i, dict)]
        rows.append({
            "barcode": str(p["barcode"]),
            "title": _clean_text(p.get("title")) or str(p["barcode"]),
            "price": _as_float(p.get("sellingPrice")) or None,      # 0 iken null gelir
            "quantity": _as_float(p.get("quantity")) or 0,
            "on": bool(p.get("onSale")),
            "image": next((u for u in images if str(u or "").startswith("https://")), None),
            "category_id": category.get("id"),
            "category": _clean_text(category.get("name")) or "Diğer",
        })
    return {"rows": rows, "pages": int(data.get("totalPages") or 0), "total": int(data.get("totalElements") or 0)}


def _batch_id(data) -> str:
    return str((data or {}).get("batchRequestId") or "") if isinstance(data, dict) else ""


def update_grocery_prices(supplier_id: str, store_id: str, api_key: str, api_secret: str, prices: dict) -> str:
    """{barkod: fiyat} gönderir. Stok yazılmaz; 0 fiyat ürünü kapattığı için burada kabul edilmez."""
    if not prices or len(prices) > GROCERY_BATCH_LIMIT:
        raise ValueError("Tek seferde 1-1000 ürün gönderilebilir")
    if any(not (isinstance(v, (int, float)) and v > 0) for v in prices.values()):
        raise ValueError("Fiyat sıfırdan büyük olmalı")
    body = {"items": [{"barcode": b, "sellingPrice": round(float(v), 2), "storeId": int(store_id)} for b, v in prices.items()]}
    return _batch_id(_request("POST", f"{_grocery_products_base(supplier_id)}/products/price-and-inventory",
                              supplier_id, api_key, api_secret, body))


def set_grocery_sale(supplier_id: str, store_id: str, api_key: str, api_secret: str, barcode: str, on: bool) -> str:
    """Ürünü bu şubede satışa açar ya da "tedarik edilemiyor" nedeniyle kapatır."""
    item = {"barcode": str(barcode), "storeId": int(store_id)}
    if not on:
        item["saleOffReason"] = "UNSUPPLIED"
    return _batch_id(_request("PUT", f"{_grocery_products_base(supplier_id)}/products/{'sale-on' if on else 'sale-off'}",
                              supplier_id, api_key, api_secret, {"items": [item]}))


def get_grocery_batch(supplier_id: str, api_key: str, api_secret: str, batch_id: str) -> dict:
    """Toplu işlem sonucu: {"done": bool, "failed_count": n, "items": [{barcode, ok, reason}]}."""
    from urllib.parse import quote
    data = _request("GET", f"{_grocery_products_base(supplier_id)}/products/batch-requests/{quote(str(batch_id), safe='')}",
                    supplier_id, api_key, api_secret) or {}
    items = []
    for entry in data.get("items") or []:
        if not isinstance(entry, dict):
            continue
        asked = entry.get("requestItem") if isinstance(entry.get("requestItem"), dict) else {}
        nested = asked.get("product") if isinstance(asked.get("product"), dict) else {}
        items.append({"barcode": str(asked.get("barcode") or nested.get("barcode") or ""),
                      "status": str(entry.get("status") or "").upper(),
                      "reason": "; ".join(str(r) for r in entry.get("failureReasons") or [])[:300]})
    return {"done": str(data.get("status") or "").upper() == "COMPLETED",
            "failed_count": int(data.get("failedItemCount") or 0), "items": items}


# ── Mesaj formatlama ────────────────────────────────────────────────────────

def summarize_items(order: dict, max_items: int = 4) -> str:
    """Sipariş satırlarını WhatsApp şablonuna sığacak şekilde detaylı özetler."""
    lines = order.get("lines") or []
    parts = []
    for ln in lines[:max_items]:
        qty = _line_quantity(ln)
        item = f"{line_name(ln)} x{qty}"
        details = _line_detail_parts(ln)
        if details:
            item += " (" + "; ".join(details) + ")"
        parts.append(item)
    s = ", ".join(parts) if parts else "-"
    more = len(lines) - max_items
    if more > 0:
        s += f" +{more} urun"
    note = order.get("customerNote", "") or ""
    if note:
        s += f" | Siparis notu: {note}"
    return s[:900]


def _clean_text(value) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _as_float(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _line_quantity(line: dict) -> int:
    for key in ("quantity", "amount", "count"):
        value = line.get(key)
        if isinstance(value, (int, float)) and value:
            return int(value)
    return len(line.get("items", []) or []) or 1


def _name_from_dict(data: dict) -> str:
    if not isinstance(data, dict):
        return ""
    for key in ("name", "productName", "itemName", "title"):
        value = _clean_text(data.get(key))
        if value:
            return value
    product = data.get("product") or data.get("productInfo") or data.get("productDetail")
    if isinstance(product, dict):
        for key in ("productSaleName", "name", "productName", "itemName", "title"):
            value = _clean_text(product.get(key))
            if value:
                return value
    return ""


def line_name(line: dict) -> str:
    """Yemek ve Market payload'larında ürün adını ortak şekilde okur."""
    return _name_from_dict(line) or _clean_text(line.get("barcode")) or "Ürün"


def _note_parts(data: dict) -> list:
    parts = []
    for key, label in (
        ("note", "Not"),
        ("productNote", "Urun notu"),
        ("specialNote", "Ozel not"),
    ):
        value = _clean_text(data.get(key))
        if value:
            parts.append(f"{label}: {value}")
    return parts


def _modifier_parts(modifiers) -> list:
    parts = []
    for modifier in modifiers or []:
        if not isinstance(modifier, dict):
            name = _clean_text(modifier)
            if name:
                parts.append(name)
            continue

        name = _name_from_dict(modifier)
        if not name:
            continue

        group = _clean_text(
            modifier.get("groupName")
            or modifier.get("categoryName")
            or modifier.get("headerName")
            or modifier.get("modifierGroupName")
        )
        qty = modifier.get("quantity") or modifier.get("amount") or modifier.get("count")
        suffix = f" x{int(qty)}" if isinstance(qty, (int, float)) and qty and qty != 1 else ""
        removed = any(bool(modifier.get(k)) for k in ("excluded", "removed", "isRemoved", "isExcluded"))

        if removed:
            parts.append(f"Cikarilacak: {name}{suffix}")
        elif group and group != name:
            parts.append(f"{group}: {name}{suffix}")
        else:
            parts.append(f"{name}{suffix}")

        for child_key in ("subOptions", "subItems", "children", "modifierProducts", "options"):
            parts.extend(_modifier_parts(modifier.get(child_key)))
    return parts


def _line_detail_parts(line: dict) -> list:
    parts = []
    parts.extend(_note_parts(line))
    for key in (
        "modifierProducts",
        "options",
        "optionProducts",
        "removedIngredients",
        "excludedProducts",
        "extraIngredients",
        "ingredients",
    ):
        parts.extend(_modifier_parts(line.get(key)))

    for item in line.get("items", []) or []:
        if not isinstance(item, dict):
            continue
        item_name = _name_from_dict(item)
        if item_name and item_name != line_name(line):
            parts.append(item_name)
        parts.extend(_note_parts(item))
        for key in (
            "modifierProducts",
            "options",
            "optionProducts",
            "removedIngredients",
            "excludedProducts",
            "extraIngredients",
            "ingredients",
        ):
            parts.extend(_modifier_parts(item.get(key)))

    unique = []
    seen = set()
    for part in parts:
        if part and part not in seen:
            seen.add(part)
            unique.append(part)
    return unique


def format_new_order_message(order: dict) -> str:
    order_number = order.get("orderNumber", "N/A")
    order_code   = order.get("orderCode", "N/A")
    total_price  = _as_float(order.get("totalPrice", 0))
    eta          = order.get("eta", "-")
    note         = order.get("customerNote", "") or ""
    app_raw      = (order.get("userInformation") or {}).get("appName", "")
    app_map      = {"Trendyol": "Trendyol", "TrendyolGo": "Trendyol Go", "Galaxy": "Getir Yemek"}
    app          = app_map.get(app_raw, app_raw or "-")

    payment   = order.get("payment", {}) or {}
    pay_raw   = payment.get("paymentType", "")
    pay_map   = {"PAY_WITH_CARD": "💳 Online Kart",
                 "PAY_WITH_ON_DELIVERY": "🚪 Kapıda Ödeme",
                 "PAY_WITH_MEAL_CARD": "🍽️ Yemek Kartı"}
    pay_label = pay_map.get(pay_raw, pay_raw or "-")

    delivery_map = {"GO": "🛵 TGo Kuryesi", "STORE": "🏪 Restoran Kuryesi"}
    delivery     = delivery_map.get(order.get("deliveryType", ""), "-")

    items_text = ""
    for ln in order.get("lines", []):
        qty = _line_quantity(ln)
        items_text += f"  • {html.escape(line_name(ln))} x{qty}\n"
        for detail in (html.escape(d, quote=False) for d in _line_detail_parts(ln)):
            if detail.startswith("Cikarilacak:"):
                items_text += f"    ❌ {detail.replace('Cikarilacak:', 'Çıkarılacak:', 1)}\n"
            elif detail.startswith("Urun notu:"):
                items_text += f"    📝 {detail.replace('Urun notu:', 'Ürün notu:', 1)}\n"
            elif detail.startswith("Not:") or detail.startswith("Ozel not:"):
                items_text += f"    📝 {detail.replace('Ozel not:', 'Özel not:', 1)}\n"
            else:
                items_text += f"    ↳ {detail}\n"
    if not items_text:
        items_text = "  (Ürün bilgisi yok)\n"

    msg = (
        f"🆕 <b>YENİ SİPARİŞ — Trendyol Go</b>\n"
        f"{'━'*28}\n"
        f"📋 <b>Sipariş No:</b> #{order_number}\n"
        f"🔑 <b>Kod:</b> {order_code}\n"
        f"📱 <b>Kaynak:</b> {app}\n"
        f"{'━'*28}\n"
        f"🛍️ <b>Ürünler:</b>\n{items_text}"
        f"{'━'*28}\n"
        f"💰 <b>Toplam:</b> {total_price:.2f} ₺\n"
        f"💳 <b>Ödeme:</b> {pay_label}\n"
        f"🚀 <b>Teslimat:</b> {delivery}\n"
        f"⏱️ <b>Süre:</b> {eta}\n"
    )
    if note:
        msg += f"📝 <b>Not:</b> {html.escape(str(note), quote=False)}\n"
    return msg


def format_status_message(order: dict, new_status: str) -> str:
    order_number = order.get("orderNumber", "N/A")
    total_price  = _as_float(order.get("totalPrice", 0))

    status_map = {
        "Picking":    ("✅", "SİPARİŞ KABUL EDİLDİ",  "Restoran hazırlamaya başladı."),
        "Invoiced":   ("👨‍🍳", "SİPARİŞ HAZIRLANDI",   "Kurye bekleniyor."),
        "Shipped":    ("🛵", "SİPARİŞ YOLA ÇIKTI",    "Kurye teslimatta."),
        "Delivered":  ("🎉", "TESLİM EDİLDİ",         "Sipariş müşteriye ulaştı."),
        "Cancelled":  ("❌", "SİPARİŞ İPTAL EDİLDİ",  ""),
        "UnSupplied": ("🚫", "RESTORAN İPTAL ETTİ",   ""),
        "Returned":   ("↩️", "SİPARİŞ İADE EDİLDİ",   ""),
        "Refunded":   ("↩️", "SİPARİŞ İADE EDİLDİ",   ""),
        "Refund":     ("↩️", "SİPARİŞ İADE EDİLDİ",   ""),
    }
    emoji, title, desc = status_map.get(new_status, ("ℹ️", new_status, ""))

    msg = (
        f"{emoji} <b>{title}</b>\n"
        f"{'━'*28}\n"
        f"📋 <b>Sipariş No:</b> #{order_number}\n"
        f"💰 <b>Tutar:</b> {total_price:.2f} ₺\n"
    )
    if desc:
        msg += f"ℹ️ {desc}\n"

    cancel_info = order.get("cancelInfo") or {}
    reason_code = cancel_info.get("reasonCode")
    reason_map  = {621: "Tedarik problemi", 622: "Mağaza kapalı", 623: "Hazırlayamıyor",
                   624: "Yüksek yoğunluk", 625: "Kabul edilmedi", 626: "Alan dışı",
                   627: "Sipariş karışıklığı", 604: "Müşteri iptal etti", 605: "Sipariş gecikti"}
    if reason_code and new_status in ("Cancelled", "UnSupplied"):
        msg += f"📌 <b>Neden:</b> {reason_map.get(reason_code, f'Kod: {reason_code}')}\n"
    return msg


def claim_status(claim: dict) -> str:
    for item in claim.get("claimItems") or []:
        if not isinstance(item, dict):
            continue
        status = item.get("claimItemStatus") or {}
        name = status.get("name") if isinstance(status, dict) else status
        if _clean_text(name):
            return _clean_text(name)
    return _clean_text(claim.get("claimItemStatus") or claim.get("status") or "Refunded")


def claim_order_number(claim: dict) -> str:
    return _clean_text(claim.get("orderNumber") or claim.get("order_number"))


def claim_external_id(claim: dict) -> str:
    return _clean_text(claim.get("id") or claim_order_number(claim))


def claim_customer_note(claim: dict) -> str:
    notes = []
    for item in claim.get("claimItems") or []:
        if not isinstance(item, dict):
            continue
        for key in ("customerNote", "note"):
            value = _clean_text(item.get(key))
            if value and value not in notes:
                notes.append(value)
    return " | ".join(notes)


def claim_total_price(claim: dict, original_order: dict = None, fallback: float = 0.0) -> float:
    for key in ("claimTotalPrice", "refundAmount", "totalPrice", "totalAmount", "amount", "price"):
        try:
            value = float(claim.get(key) or 0)
        except (TypeError, ValueError):
            value = 0.0
        if value:
            return value

    total = 0.0
    for item in claim.get("claimItems") or []:
        if not isinstance(item, dict):
            continue
        for key in ("claimAmount", "refundAmount", "totalPrice", "amount", "price"):
            try:
                total += float(item.get(key) or 0)
            except (TypeError, ValueError):
                pass
    if total:
        return total

    line_item_ids = {
        _clean_text(item.get("orderLineItemId"))
        for item in claim.get("claimItems") or []
        if isinstance(item, dict) and _clean_text(item.get("orderLineItemId"))
    }
    if original_order and line_item_ids:
        for line in original_order.get("lines") or []:
            if not isinstance(line, dict):
                continue
            for order_item in line.get("items") or []:
                if not isinstance(order_item, dict):
                    continue
                if _clean_text(order_item.get("id")) != "" and _clean_text(order_item.get("id")) in line_item_ids:
                    try:
                        total += float(order_item.get("price") or order_item.get("amount") or 0)
                    except (TypeError, ValueError):
                        pass
        if total:
            return total

    try:
        return float(fallback or 0)
    except (TypeError, ValueError):
        return 0.0


def claim_items_summary(claim: dict, max_items: int = 4) -> str:
    parts = []
    for item in (claim.get("claimItems") or [])[:max_items]:
        if not isinstance(item, dict):
            continue
        reason = item.get("customerClaimItemReason") or item.get("trendyolClaimItemReason") or {}
        reason_name = reason.get("name") if isinstance(reason, dict) else ""
        item_id = item.get("orderLineItemId") or item.get("id")
        label = f"Kalem {item_id}" if item_id else "İade kalemi"
        if reason_name:
            label += f" ({reason_name})"
        parts.append(label)
    result = ", ".join(parts) if parts else "-"
    more = len(claim.get("claimItems") or []) - max_items
    if more > 0:
        result += f" +{more} kalem"
    return result[:900]


def format_claim_message(claim: dict) -> str:
    order_number = claim_order_number(claim) or "N/A"
    status = claim_status(claim)
    items = claim_items_summary(claim)
    return (
        "↩️ <b>TRENDYOL GO İADE BİLDİRİMİ</b>\n"
        f"{'━'*28}\n"
        f"📋 <b>Sipariş No:</b> #{order_number}\n"
        f"ℹ️ <b>İade durumu:</b> {status}\n"
        f"🛍️ <b>Kalemler:</b> {html.escape(items, quote=False)}\n"
    )
