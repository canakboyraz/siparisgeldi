"""Günün fiyatları: marketin seçtiği ürünlerin fiyatını tek ekrandan Trendyol Go Market'e gönderme."""
import json
from datetime import datetime, timedelta

from extensions import db
from integrations import trendyolgo as tgo
from models import Integration, MarketPriceItem, MarketPriceLog
from utils import parse_amount

PLATFORM = "trendyolgo_market"
MAX_ITEMS = 150                # listeye seçilebilecek ürün
MAX_REQUESTS = 25              # bir liste açılışında Trendyol'a en çok istek (sunucu uzun süre meşgul kalmasın)
MAX_PRICE = 100_000
RISKY_CHANGE = 0.40            # %40'tan büyük değişiklik onay ister (45 yerine 4,5 yazılması gibi)
OVERLAY = timedelta(minutes=30)   # Trendyol listesi güncellenene kadar gönderdiğimiz değer gösterilir

SAMPLE = [("1001", "Domates (kg)", 45, True, "Sebze"), ("1002", "Salatalık (kg)", 38, True, "Sebze"),
          ("1003", "Biber, çarliston (kg)", 60, True, "Sebze"), ("1004", "Patates (kg)", 24.9, True, "Sebze"),
          ("1005", "Marul (adet)", 35, False, "Sebze"), ("2001", "Muz, yerli (kg)", 79.9, True, "Meyve"),
          ("2002", "Elma, starking (kg)", 42, True, "Meyve"), ("2003", "Mandalina (kg)", 34.9, True, "Meyve"),
          ("2004", "Portakal (kg)", 32, True, "Meyve"), ("3001", "Makarna, burgu 500 g", 28, True, "Temel gıda"),
          ("3002", "Pirinç, baldo 1 kg", 95, True, "Temel gıda"), ("3003", "Yumurta, 15'li", 110, True, "Kahvaltılık"),
          ("3004", "Süt, 1 L", 52, True, "Kahvaltılık")]
SAMPLE_CHOSEN = [row[0] for row in SAMPLE if row[4] in ("Sebze", "Meyve")]


def integration(user_id):
    return Integration.query.filter_by(user_id=user_id, platform=PLATFORM, is_active=True).first()


def ready(intg) -> bool:
    return bool(intg and intg.tgo_supplier_id and str(intg.tgo_store_id or "").isdigit()
                and intg.tgo_api_key and intg.tgo_api_secret)


def _auth(intg):
    return intg.tgo_supplier_id, intg.tgo_store_id, intg.tgo_api_key, intg.tgo_api_secret


# ── Ürün seçimi ───────────────────────────────────────────────────────────

def chosen(user_id) -> list:
    return MarketPriceItem.query.filter_by(user_id=user_id).order_by(MarketPriceItem.id).all()


def parse_choice(raw) -> list:
    """Seçim ekranından gelen JSON: [{barcode, title, category_id}]; tekrarlar atılır, en çok MAX_ITEMS ürün."""
    try:
        data = json.loads(raw or "[]")
    except ValueError:
        return []
    out = {}
    for item in data if isinstance(data, list) else []:
        barcode = str(item.get("barcode") or "").strip() if isinstance(item, dict) else ""
        if not barcode or len(barcode) > 60:
            continue
        cid = str(item.get("category_id") or "")
        out.setdefault(barcode, {"barcode": barcode, "title": str(item.get("title") or barcode).strip()[:200],
                                 "category_id": int(cid) if cid.isdigit() and len(cid) < 10 else None})
    return list(out.values())[:MAX_ITEMS]


def save_choice(user_id, items) -> int:
    """Listeyi seçilen ürünlerle değiştirir."""
    wanted = {i["barcode"]: i for i in items}
    for row in chosen(user_id):
        new = wanted.pop(row.barcode, None)
        if new:
            row.title, row.category_id = new["title"], new["category_id"]
        else:
            db.session.delete(row)
    for item in wanted.values():
        db.session.add(MarketPriceItem(user_id=user_id, **item))
    db.session.commit()
    return len(items)


def scan_page(intg, page: int) -> dict:
    """Seçim ekranı için tek sayfa ürün (tarayıcı sayfa sayfa ister; sunucu uzun süre meşgul kalmaz)."""
    data = tgo.get_grocery_page(*_auth(intg), page=page)
    return {"rows": [{k: p[k] for k in ("barcode", "title", "price", "on", "image", "category", "category_id")}
                     for p in data["rows"]], "pages": data["pages"], "total": data["total"]}


def scan_sample() -> dict:
    rows = [{"barcode": b, "title": t, "price": p, "on": on, "image": None, "category": c, "category_id": None}
            for b, t, p, on, c in SAMPLE]
    return {"rows": rows, "pages": 1, "total": len(rows)}


# ── Ürün listesi ──────────────────────────────────────────────────────────

def _latest_logs(user_id, barcodes):
    """Her barkodun son fiyat ve son aç/kapat kaydı (reddedilenler hariç)."""
    prices, sales = {}, {}
    if barcodes:
        for log in (MarketPriceLog.query.filter(MarketPriceLog.user_id == user_id, MarketPriceLog.status != "failed",
                                                MarketPriceLog.created_at >= datetime.utcnow() - timedelta(days=45),
                                                MarketPriceLog.barcode.in_(barcodes))
                    .order_by(MarketPriceLog.id.desc())):
            (prices if log.kind == "price" else sales).setdefault(log.barcode, log)
    return prices, sales


def _fetch(intg, items) -> dict:
    """Seçili ürünlerin güncel hâli: {barkod: ürün}.

    Trendyol tek istekte yalnız bir barkod sorgulatıyor; aynı reyondan çok ürün seçilmişse reyon sayfa sayfa
    okunur, az ürün seçilmişse barkodla sorulur."""
    found, budget = {}, MAX_REQUESTS
    groups = {}
    for item in items:
        groups.setdefault(item.category_id, []).append(item.barcode)
    for category_id, barcodes in sorted(groups.items(), key=lambda g: -len(g[1])):
        missing, page, pages = set(barcodes), 0, 1
        while category_id and len(missing) > 3 and page < pages and budget > 0:
            data = tgo.get_grocery_page(*_auth(intg), page=page, category_id=category_id)
            budget, page, pages = budget - 1, page + 1, data["pages"]
            for p in data["rows"]:
                if p["barcode"] in missing:
                    found[p["barcode"]] = p
                    missing.discard(p["barcode"])
        for barcode in sorted(missing):
            if budget <= 0:
                break
            data = tgo.get_grocery_page(*_auth(intg), barcode=barcode)
            budget -= 1
            found.update({p["barcode"]: p for p in data["rows"] if p["barcode"] == barcode})
    return found


def products(user_id, intg) -> tuple:
    """(listedeki ürünler, Trendyol'da bulunamayanların adları)"""
    items = chosen(user_id)
    rows = _fetch(intg, items)
    prices, sales = _latest_logs(user_id, list(rows))
    now = datetime.utcnow()
    for p in rows.values():
        p["pending"], p["last"] = False, prices.get(p["barcode"])
        log = p["last"]
        if log and now - log.created_at < OVERLAY and log.new_price != p["price"]:
            p["price"], p["pending"] = log.new_price, True
        sale = sales.get(p["barcode"])
        if sale and now - sale.created_at < OVERLAY and p["on"] != (sale.kind == "on"):
            p["on"], p["pending"] = sale.kind == "on", True
    return (sorted(rows.values(), key=lambda p: (p["category"].casefold(), p["title"].casefold())),
            [i.title for i in items if i.barcode not in rows])


def sample_products(barcodes=None) -> list:
    keep = SAMPLE_CHOSEN if barcodes is None else barcodes
    return [{**p, "quantity": 10, "pending": False, "last": None} for p in scan_sample()["rows"] if p["barcode"] in keep]


# ── Değişiklikler ─────────────────────────────────────────────────────────

def read_changes(rows, barcodes, values):
    """Yazılan fiyatları okur: (değişenler, hatalar, yazılanlar). Boş bırakılan ve aynı kalan ürüne dokunulmaz."""
    by_barcode = {p["barcode"]: p for p in rows}
    changes, errors, typed = [], {}, {}
    for barcode, raw in zip(barcodes, values):
        raw = str(raw or "").strip()
        product = by_barcode.get(barcode)
        if not raw or not product:
            continue
        typed[barcode] = raw[:20]
        try:
            price = round(parse_amount(raw, 0.01, MAX_PRICE), 2)
        except ValueError:
            errors[barcode] = "Fiyatı sayı olarak yaz (ör. 45 ya da 45,90)."
            continue
        old = product["price"]
        if old and abs(price - old) < 0.005:
            continue
        ratio = (price - old) / old if old else None
        changes.append({"barcode": barcode, "title": product["title"], "old": old, "new": price,
                        "percent": ratio * 100 if ratio is not None else None,
                        "risky": ratio is not None and abs(ratio) > RISKY_CHANGE})
    return changes, errors, typed


def send(user_id, intg, changes) -> str:
    """Fiyatları gönderir ve kaydeder; işlem numarasını döner."""
    batch = tgo.update_grocery_prices(*_auth(intg), {c["barcode"]: c["new"] for c in changes})
    for c in changes:
        db.session.add(MarketPriceLog(user_id=user_id, barcode=c["barcode"][:60], title=c["title"][:200], kind="price",
                                      old_price=c["old"], new_price=c["new"], batch_id=batch[:120]))
    db.session.commit()
    return batch


def set_sale(user_id, intg, barcode: str, title: str, on: bool) -> str:
    batch = tgo.set_grocery_sale(*_auth(intg), barcode, on)
    db.session.add(MarketPriceLog(user_id=user_id, barcode=barcode[:60], title=title[:200],
                                  kind="on" if on else "off", batch_id=batch[:120]))
    db.session.commit()
    return batch


def check_batch(user_id, intg, batch_id: str):
    """Gönderimin sonucu; işlem bu kullanıcıya ait değilse None."""
    logs = MarketPriceLog.query.filter_by(user_id=user_id, batch_id=batch_id).all() if batch_id else []
    if not logs:
        return None
    if any(log.status == "sent" for log in logs):
        result = tgo.get_grocery_batch(intg.tgo_supplier_id, intg.tgo_api_key, intg.tgo_api_secret, batch_id)
        if result["done"]:
            bad = {i["barcode"]: i["reason"] for i in result["items"] if i["status"] == "FAILED" or i["reason"]}
            unnamed = result["failed_count"] and not any(b for b in bad)     # hangi ürün olduğu bildirilmediyse
            for log in logs:
                failed = log.barcode in bad or (unnamed and result["failed_count"] >= len(logs))
                log.status = "failed" if failed else "ok"
                log.reason = (bad.get(log.barcode) or bad.get("") or "")[:300] if failed else None
            db.session.commit()
    return {"done": all(log.status != "sent" for log in logs),
            "ok": sum(log.status == "ok" for log in logs), "total": len(logs),
            "failed": [{"title": log.title, "reason": log.reason or "Trendyol nedenini bildirmedi."}
                       for log in logs if log.status == "failed"]}


def error_text(exc) -> str:
    """Trendyol hatasını kullanıcının anlayacağı cümleye çevirir."""
    response = getattr(exc, "response", None)
    code = getattr(response, "status_code", None)
    if code in (401, 403):
        return "Trendyol bilgileri kabul etmedi. Satıcı ID, API Key ve Secret'ı kontrol et."
    if code == 429:
        return "Trendyol çok sık istek aldığını söylüyor. Bir dakika bekleyip tekrar dene."
    if code == 404:
        return "Trendyol bu şubeyi bulamadı. Store ID'yi kontrol et."
    if code in (400, 409):
        return "Trendyol isteği kabul etmedi. Aynı fiyatı az önce gönderdiysen 15 dakika sonra tekrar dene."
    if code:
        return "Trendyol şu an yanıt vermiyor. Birkaç dakika sonra tekrar dene."
    return "Trendyol'a ulaşılamadı. İnterneti kontrol edip tekrar dene."
