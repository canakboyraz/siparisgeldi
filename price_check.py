"""Platformlar arası fiyat karşılaştırma.

Trendyol Go ve Migros Yemek fiyatları menü servislerinden canlı okunur. Yemeksepeti'nin
menü servisi olmadığı için son siparişlerdeki birim fiyat kullanılır (ekstra seçenekler
fiyatı şişirmesin diye son satışların en düşüğü alınır).
"""
import hashlib
import re
from datetime import datetime, timedelta

PLATFORMS = ("trendyolgo", "yemeksepeti", "migros")
PLATFORM_LABELS = {"trendyolgo": "Trendyol", "yemeksepeti": "Yemeksepeti", "migros": "Migros"}
# Yemeksepeti fiyatı siparişlerden geldiği için eski satışlar güncel fiyatı yansıtmayabilir;
# bu kadar günden eski satışlar karşılaştırmaya katılmaz, yalnız bilgi olarak gösterilir.
YS_FRESH_DAYS = 3


def norm(name: str) -> str:
    return " ".join((name or "").casefold().split())


_VOLUME = re.compile(r"\s*\(\s*\d+\s*(ml|cl|gr|g|lt|l)\.?\s*\)\s*$", re.I)
_PREFIXES = (("buzlu ", "ice "), ("iced ", "ice "))


def match_key(name: str) -> str:
    """Platformlar arası otomatik eşleşme anahtarı: hacim eki ve Buzlu/Iced/Ice farkı yok sayılır."""
    key = norm(_VOLUME.sub("", name or ""))
    for old, new in _PREFIXES:
        if key.startswith(old):
            key = new + key[len(old):]
    return key


def _money(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return round(number, 2) if number > 0 else None


def ys_recent_prices(orders, aliases=None, last_n: int = 8) -> dict:
    """Yemeksepeti siparişlerinden {anahtar: {name, price, last_at}}.

    orders: created_at'e göre yeniden eskiye sıralı, raw_json'u ayrıştırılmış (order, payload) çiftleri.
    Her ürün için son `last_n` satışın en düşük birim fiyatı alınır.
    """
    from integrations import yemeksepeti as ys
    aliases = aliases or {}
    seen = {}
    for order, payload in orders:
        if not isinstance(payload, dict):
            continue
        for item in ys.items(payload):
            if not isinstance(item, dict):
                continue
            name = ys.item_name(item)
            if not name or name == "Ürün":
                continue
            qty = ys.item_quantity(item) or 1
            pricing = item.get("pricing") or {}
            unit = _money(pricing.get("unit_price"))
            if unit is None:
                total = ys.item_price(item)
                unit = _money(total / qty if qty else total)
            if unit is None:
                continue
            canonical = aliases.get(norm(name)) or name
            key = norm(canonical)
            entry = seen.setdefault(key, {"name": name, "prices": [], "last_at": order.created_at})
            if len(entry["prices"]) < last_n:
                entry["prices"].append(unit)
    return {k: {"name": v["name"], "price": min(v["prices"]), "last_at": v["last_at"]}
            for k, v in seen.items() if v["prices"]}


def build_rows(tgo_products=None, migros_products=None, ys_prices=None, aliases=None, now=None) -> list:
    """Platform ürünlerini eşleştirilmiş ürün satırlarında birleştirir ve farkları işaretler."""
    aliases = aliases or {}
    rows = {}

    def row_for(name):
        canonical = aliases.get(norm(name)) or name
        key = match_key(canonical)
        return rows.setdefault(key, {"key": key, "name": canonical,
                                     "trendyolgo": None, "yemeksepeti": None, "migros": None})

    for plat, products in (("trendyolgo", tgo_products), ("migros", migros_products)):
        for p in products or []:
            price = _money(p.get("price"))
            if not p.get("name") or price is None:
                continue
            cell = {"name": p["name"], "price": price, "on": p.get("status") == "ACTIVE",
                    "list_price": _money(p.get("list_price"))}
            row = row_for(p["name"])
            # Aynı satıra düşen ikinci ürün (ör. küçük/büyük boy eşleştirilmişse) açık olanı tercih edilir.
            if row[plat] is None or (cell["on"] and not row[plat]["on"]):
                row[plat] = cell
    for key, info in (ys_prices or {}).items():
        key = match_key(key)
        row = rows.setdefault(key, {"key": key, "name": info["name"],
                                    "trendyolgo": None, "yemeksepeti": None, "migros": None})
        last_at = info.get("last_at")
        fresh = last_at is None or last_at >= (now or datetime.utcnow()) - timedelta(days=YS_FRESH_DAYS)
        row["yemeksepeti"] = {"name": info["name"], "price": info["price"], "on": fresh, "stale": not fresh,
                              "list_price": None, "last_at": last_at}

    out = []
    for row in rows.values():
        open_prices = [row[p]["price"] for p in PLATFORMS if row[p] and row[p]["on"]]
        row["open_count"] = len(open_prices)
        row["diff"] = round(max(open_prices) - min(open_prices), 2) if len(open_prices) > 1 else 0.0
        row["min_price"] = min(open_prices) if open_prices else None
        row["strike"] = [p for p in PLATFORMS
                         if row[p] and row[p]["list_price"] and row[p]["list_price"] > row[p]["price"]]
        row["status"] = ("farkli" if row["diff"] > 0 else
                         "tek" if row["open_count"] == 1 else
                         "kapali" if row["open_count"] == 0 else "ayni")
        out.append(row)
    order = {"farkli": 0, "tek": 1, "ayni": 2, "kapali": 3}
    out.sort(key=lambda r: (order[r["status"]], -r["diff"], r["name"].casefold()))
    return out


def summary(rows) -> dict:
    return {
        "farkli": sum(1 for r in rows if r["status"] == "farkli"),
        "ayni": sum(1 for r in rows if r["status"] == "ayni"),
        "tek": sum(1 for r in rows if r["status"] == "tek"),
        "strike": sum(1 for r in rows if r["strike"]),
        "total": len(rows),
    }


def diff_signature(rows) -> str:
    parts = []
    for r in rows:
        if r["status"] != "farkli":
            continue
        prices = ",".join(f"{p}={r[p]['price']}" for p in PLATFORMS if r[p] and r[p]["on"])
        parts.append(f"{r['key']}:{prices}")
    return hashlib.sha1("|".join(sorted(parts)).encode("utf-8")).hexdigest() if parts else ""


def telegram_text(rows, panel_url: str, limit: int = 15) -> str:
    diffs = [r for r in rows if r["status"] == "farkli"]
    lines = [f"💰 Platform fiyat farkı: {len(diffs)} üründe fiyatlar aynı değil"]
    for r in diffs[:limit]:
        prices = " · ".join(f"{PLATFORM_LABELS[p][:2]} {r[p]['price']:.0f}" for p in PLATFORMS if r[p] and r[p]["on"])
        lines.append(f"• {r['name']}: {prices} (fark {r['diff']:.0f} TL)")
    if len(diffs) > limit:
        lines.append(f"… ve {len(diffs) - limit} ürün daha")
    lines.append(f"Detay: {panel_url}")
    return "\n".join(lines)


def ys_orders_since(user_id, days: int = 45):
    """Yemeksepeti siparişleri (yeniden eskiye) ve ayrıştırılmış payload."""
    import json
    from models import Order
    since = datetime.utcnow() - timedelta(days=days)
    orders = (Order.query.filter(Order.user_id == user_id, Order.platform == "yemeksepeti",
                                 Order.created_at >= since)
              .order_by(Order.created_at.desc()).limit(600).all())
    out = []
    for o in orders:
        try:
            out.append((o, json.loads(o.raw_json or "{}")))
        except (TypeError, ValueError):
            continue
    return out
