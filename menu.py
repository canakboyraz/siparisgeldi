"""QR menü ve masadan sipariş: kurallar ve yardımcılar.

- Her masanın kendine özel QR kodu var (/m/<masa kodu>). Okutan müşteri fotoğraflı menüyü görür,
  sepete ekler, en sona not yazar ve siparişi gönderir; sipariş panelde "Masa 3" olarak düşer.
- Fiyatlar her zaman sunucuda, menüdeki güncel fiyattan hesaplanır (telefondan gelen fiyata güvenilmez).
- Ödeme masada / kasada yapılır; sistem online ödeme almaz.
"""
import io
import logging
import re
import secrets
import threading
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from flask import current_app

from extensions import db
from models import MenuCategory, MenuImage, MenuItem, MenuSetting, MenuTable, TableCall, TableOrder, TableOrderLine

log = logging.getLogger("menu")

STATUS = {
    "new": ("Yeni", "red"),
    "preparing": ("Hazırlanıyor", "amber"),
    "served": ("Teslim edildi", "green"),
    "cancelled": ("İptal", "gray"),
}
CUSTOMER_LABEL = {"new": "Siparişin alındı", "preparing": "Hazırlanıyor", "served": "Masana geldi",
                  "cancelled": "İptal edildi"}
CUSTOMER_STATUS = {
    "new": "Birazdan hazırlanmaya başlayacak.",
    "preparing": "Siparişin hazırlanıyor.",
    "served": "Siparişin masana geldi. Afiyet olsun!",
    "cancelled": "Sipariş iptal edildi. Bir sorun varsa kasaya sorabilirsin.",
}
MAX_LINES, MAX_QTY = 30, 20
DEVICE_COOLDOWN = timedelta(seconds=20)
TABLE_LIMIT = (8, timedelta(minutes=10))     # bir masadan 10 dakikada en fazla 8 sipariş


class OrderError(Exception):
    pass


# ── Biçim ───────────────────────────────────────────────────────────────────

def money(value) -> Decimal:
    text = re.sub(r"\s", "", str(value))
    if isinstance(value, str) and re.fullmatch(r"\d{1,3}(\.\d{3})+(,\d+)?", text):
        text = text.replace(".", "")          # 1.250 -> bin iki yüz elli
    try:
        amount = Decimal(text.replace(",", ".")).quantize(Decimal("0.01"), ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        raise ValueError("geçersiz fiyat") from None
    if not amount.is_finite() or not 0 <= amount < 10_000_000:
        raise ValueError("geçersiz fiyat")
    return amount


def tl(value) -> str:
    """85 -> '85 TL', 85.5 -> '85,50 TL', 1250 -> '1.250 TL'."""
    value = Decimal(value or 0).quantize(Decimal("0.01"))
    whole, frac = divmod(value, 1)
    text = f"{int(whole):,}".replace(",", ".")
    return f"{text},{int(frac * 100):02d} TL" if frac else f"{text} TL"


def clean(text, limit):
    return " ".join((text or "").split())[:limit]


# ── İletişim: menüde "Ara / WhatsApp" ───────────────────────────────────────

def normalize_phone(raw):
    """"0532 123 45 67" / "+90 532…" / "5321234567" / "0262 …" -> "+905321234567"; geçersizse None."""
    digits = "".join(ch for ch in (raw or "") if ch.isdigit())
    if digits.startswith("0090"):
        digits = digits[2:]
    if len(digits) == 11 and digits.startswith("0"):
        digits = "90" + digits[1:]
    elif len(digits) == 10 and digits[0] in "2345789":
        digits = "90" + digits
    if len(digits) == 12 and digits.startswith("90") and digits[2] in "2345789":
        return "+" + digits
    return None


def phone_display(phone):
    """"+905321234567" -> "0532 123 45 67"."""
    d = (phone or "").lstrip("+")
    if len(d) == 12 and d.startswith("90"):
        n = "0" + d[2:]
        return f"{n[:4]} {n[4:7]} {n[7:9]} {n[9:]}"
    return phone or ""


def contact_links(setting):
    """Menüde gösterilecek iletişim düğmeleri; telefon yoksa ya da ikisi de kapalıysa None."""
    phone = getattr(setting, "contact_phone", None)
    if not phone:
        return None
    from urllib.parse import quote
    title = getattr(setting, "title", None) or ""
    call = getattr(setting, "contact_call", True) is not False
    wa = getattr(setting, "contact_wa", True) is not False and phone.startswith("+905")
    if not (call or wa):
        return None
    msg = f"Merhaba{(' ' + title) if title else ''}, menünüzden yazıyorum."
    return {"display": phone_display(phone),
            "tel": f"tel:{phone}" if call else None,
            "wa": f"https://wa.me/{phone.lstrip('+')}?text={quote(msg)}" if wa else None}


# ── Ayar, masa ──────────────────────────────────────────────────────────────

def _token(n=10, model=None, field="token"):
    while True:
        token = secrets.token_urlsafe(12).replace("-", "").replace("_", "")[:n]
        if len(token) == n and not (model and model.query.filter(getattr(model, field) == token).first()):
            return token


def get_setting(user, create=False):
    setting = MenuSetting.query.filter_by(user_id=user.id).first()
    if not setting and create:
        setting = MenuSetting(user_id=user.id, token=_token(10, MenuSetting), title=(user.name or "")[:80])
        db.session.add(setting)
        db.session.commit()
    return setting


def add_tables(user, prefix, start, end):
    """'Masa', 1, 12 -> Masa 1 … Masa 12 (aynı adlı masa varsa atlanır)."""
    existing = {t.name.casefold() for t in MenuTable.query.filter_by(user_id=user.id)}
    sort = (db.session.query(db.func.max(MenuTable.sort)).filter_by(user_id=user.id).scalar() or 0)
    added = 0
    for n in range(start, end + 1):
        name = clean(f"{prefix} {n}", 40)
        if name.casefold() in existing:
            continue
        sort += 10
        db.session.add(MenuTable(user_id=user.id, name=name, code=_token(8, MenuTable, "code"), sort=sort))
        existing.add(name.casefold())
        added += 1
    db.session.commit()
    return added


# ── Menü ────────────────────────────────────────────────────────────────────

def next_sort(model, **filters):
    return (db.session.query(db.func.max(model.sort)).filter_by(**filters).scalar() or 0) + 10


# ── Ürün seçenekleri (süt seçimi, ekstra sos …) ─────────────────────────────

MAX_GROUPS, MAX_CHOICES = 6, 12


def parse_options(text: str) -> list:
    """Panel metnini seçenek gruplarına çevirir. Her satır bir grup:
        Süt seçimi: Laktozsuz süt, Yulaf sütü +30, Badem sütü +30
        Ekstra (çoklu): Çikolata sosu +30
    "(çoklu)" birden fazla seçim, "(zorunlu)" seçim zorunlu demektir."""
    import re
    groups = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if ":" not in line:
            raise ValueError(f"Seçenek satırında ':' yok: \"{clean(line, 40)}\". Örnek: Süt seçimi: Yulaf sütü +30")
        head, body = line.split(":", 1)
        flags = {f.strip().casefold() for f in re.findall(r"\(([^)]*)\)", head)}
        name = clean(re.sub(r"\([^)]*\)", "", head), 40)
        choices = []
        for part in body.split(","):
            part = part.strip()
            if not part:
                continue
            m = re.match(r"^(.*?)(?:\s*\+\s*(\d+(?:[.,]\d{1,2})?)\s*(?:tl|₺)?)?$", part, re.I)
            cname = clean(m.group(1), 40)
            if not cname:
                continue
            price = money(m.group(2)) if m.group(2) else Decimal("0")
            choices.append({"name": cname, "price": float(price)})
        if not name or not choices:
            raise ValueError(f"\"{clean(line, 40)}\" satırında grup adı ya da seçenek eksik.")
        groups.append({"name": name, "multi": any(f.startswith("çoklu") or f.startswith("coklu") for f in flags),
                       "required": any(f.startswith("zorunlu") for f in flags), "choices": choices[:MAX_CHOICES]})
    return groups[:MAX_GROUPS]


def item_options(item) -> list:
    import json
    try:
        data = json.loads(item.options or "[]")
        return data if isinstance(data, list) else []
    except ValueError:
        return []


def options_text(item) -> str:
    def price(p):
        return "" if not p else " +" + (str(int(p)) if float(p).is_integer() else str(p).replace(".", ","))
    lines = []
    for g in item_options(item):
        flags = (" (çoklu)" if g.get("multi") else "") + (" (zorunlu)" if g.get("required") else "")
        lines.append(f"{g['name']}{flags}: " + ", ".join(c["name"] + price(c.get("price")) for c in g["choices"]))
    return "\n".join(lines)


def resolve_options(item, selected) -> tuple:
    """Müşterinin seçimini doğrular. Dönüş: (ek fiyat, seçilen adlar, normalleştirilmiş seçim)."""
    groups = item_options(item)
    picked = {}
    for pair in selected or []:
        try:
            g, c = int(pair[0]), int(pair[1])
        except (TypeError, ValueError, IndexError):
            raise OrderError(f"{item.name} için geçersiz seçim.") from None
        if not (0 <= g < len(groups) and 0 <= c < len(groups[g]["choices"])):
            raise OrderError(f"{item.name} seçenekleri değişmiş. Ürünü sepetten çıkarıp tekrar ekle.")
        picked.setdefault(g, set()).add(c)
    extra, names, norm = Decimal("0"), [], []
    for gi, group in enumerate(groups):
        chosen = sorted(picked.get(gi, set()))
        if len(chosen) > 1 and not group.get("multi"):
            raise OrderError(f"{item.name}: {group['name']} için tek seçim yapılabilir.")
        if not chosen and group.get("required"):
            raise OrderError(f"{item.name}: {group['name']} seçmelisin.")
        for ci in chosen:
            choice = group["choices"][ci]
            extra += money(choice.get("price") or 0)
            names.append(choice["name"])
            norm.append((gi, ci))
    return extra, names, tuple(norm)


SIDE_CATEGORY = re.compile(r"tatl|pasta|yiyecek|sandvi|kurabiye|kek|cookie|bowl|atıştır", re.I)


def suggestion_ids(user_id, groups, limit=4, days=60):
    """Sepette "Yanına ne iyi gider?" için tatlı/yiyecek önerileri: masa siparişlerinde en çok
    satılanlar önce, satış yoksa kategorideki sıraya göre. Yalnız satışta olan ürünler."""
    from sqlalchemy import func
    side = [i for cat, items in groups if SIDE_CATEGORY.search(cat.name or "")
            for i in items if i.is_available]
    if not side:
        return []
    ids = {i.id for i in side}
    since = datetime.utcnow() - timedelta(days=days)
    sold = dict(db.session.query(TableOrderLine.item_id, func.sum(TableOrderLine.quantity))
                .join(TableOrder, TableOrder.id == TableOrderLine.order_id)
                .filter(TableOrder.user_id == user_id, TableOrder.created_at >= since,
                        TableOrder.status != "cancelled", TableOrderLine.item_id.in_(ids))
                .group_by(TableOrderLine.item_id).all())
    order = {i.id: n for n, i in enumerate(side)}
    side.sort(key=lambda i: (-(sold.get(i.id) or 0), order[i.id]))
    return [i.id for i in side[:limit]]


def categories(user, public=False):
    q = MenuCategory.query.filter_by(user_id=user.id)
    if public:
        q = q.filter_by(is_active=True)
    out = []
    for cat in q.order_by(MenuCategory.sort, MenuCategory.id).all():
        items = cat.items.all()
        if public:
            items = [i for i in items if i.is_active]
            # Başka bir ürünün boyu olanlar ayrı kart olarak görünmez; ürünün içinde "Boy" seçeneğidir
            items = [i for i in items if not _variant_parent(i, items)]
            if not items:
                continue
        out.append((cat, items))
    return out


# ── Boylar: "Karamel Latte Küçük / Büyük" tek ürün, içinde boy seçimi ────────

SIZE_SUFFIXES = {"küçük": "Küçük", "kucuk": "Küçük", "büyük": "Büyük", "buyuk": "Büyük", "orta": "Orta",
                 "double": "Double", "duble": "Double", "tek": "Tek", "small": "Small", "medium": "Medium",
                 "large": "Large"}
# Boy eki olmayan ürünün etiketi, eşindeki eke göre
PLAIN_LABEL = {"Büyük": "Normal", "Double": "Tek", "Duble": "Tek", "Large": "Normal"}


def _variant_parent(item, siblings):
    """Ürün, aynı kategorideki aktif bir ürünün boyuysa o ürünü döndürür; değilse None."""
    if not item.variant_of or item.variant_of == item.id:
        return None
    for s in siblings:
        if s.id == item.variant_of and s.is_active and not s.variant_of:
            return s
    return None


def size_map(items):
    """{ana ürün id: [ana ürün + boyları, fiyata göre]} — sadece gerçekten boyu olanlar."""
    by_parent = {}
    for i in items:
        parent = _variant_parent(i, items)
        if parent:
            by_parent.setdefault(parent.id, [parent]).append(i)
    for pid, rows in by_parent.items():
        rows.sort(key=lambda r: (float(r.price or 0), r.id))
    return by_parent


def size_label(item, group):
    if item.size_label:
        return item.size_label
    others = [g.size_label for g in group if g.id != item.id and g.size_label]
    return PLAIN_LABEL.get(others[0], "Normal") if others else "Normal"


def split_size(name: str):
    """"Karamel Latte Büyük" -> ("Karamel Latte", "Büyük"); eki yoksa (ad, None)."""
    words = (name or "").strip().split()
    if len(words) >= 2:
        last = words[-1].strip("()").casefold()
        if last in SIZE_SUFFIXES:
            return " ".join(words[:-1]), SIZE_SUFFIXES[last]
    return (name or "").strip(), None


def merge_sizes(user) -> int:
    """Aynı kategoride "X Küçük / X Büyük", "X / X Double" gibi ürünleri tek üründe birleştirir.

    Ürünler silinmez; boylar ana ürüne bağlanır (Adisyo eşleşmeleri ve fiyatları aynen kalır).
    Zaten bağlı olanlara ve menüde gizli ürünlere dokunmaz. Dönüş: birleştirilen grup sayısı."""
    merged = 0
    for cat in MenuCategory.query.filter_by(user_id=user.id).all():
        items = [i for i in cat.items.all() if i.is_active]
        linked = {i.variant_of for i in items if i.variant_of}
        groups = {}
        for i in items:
            if i.variant_of or i.id in linked:
                continue
            base, label = split_size(i.name)
            groups.setdefault(base.casefold(), {"base": base, "rows": []})["rows"].append((i, label))
        for g in groups.values():
            rows = g["rows"]
            labels = [lb for _, lb in rows]
            if len(rows) < 2 or labels.count(None) > 1 or len(set(labels)) != len(labels):
                continue
            rows.sort(key=lambda r: (float(r[0].price or 0), r[0].id))
            parent = rows[0][0]
            parent.group_name = clean(g["base"], 80)
            for item, label in rows:
                item.size_label = label
                if item.id != parent.id:
                    item.variant_of = parent.id
            merged += 1
    db.session.commit()
    return merged


def public_payload(groups, image_url, hide_sold_out=False):
    """Müşteri menüsü için (gruplar, JS verisi, kart bilgisi).

    Boyu olan ürün kartta tek görünür (ad: group_name, fiyat: en ucuz boy); boylar JS verisinde gizli
    satır olarak durur, sepete seçilen boyun kendi ürünü girer."""
    sizes = {}
    for c, _ in groups:
        sizes.update(size_map([i for i in c.items.all() if i.is_active]))
    card = {}   # kartta görünen: ad, fiyat (en düşük boy), tükendi mi
    for c, items in groups:
        for i in items:
            rows = sizes.get(i.id) or [i]
            avail = [r for r in rows if r.is_available]
            card[i.id] = {"name": (i.group_name or i.name) if len(rows) > 1 else i.name,
                          "price": min((r.price or 0 for r in (avail or rows)), default=i.price),
                          "available": bool(avail), "from": len(rows) > 1}
    if hide_sold_out:
        groups = [(c, [i for i in items if card[i.id]["available"]]) for c, items in groups]
        groups = [(c, items) for c, items in groups if items]

    def row(i, name=None, hidden=False, parent=None):
        return {"id": i.id, "name": name or i.name, "desc": i.description or "", "price": float(i.price or 0),
                "priceText": tl(i.price), "available": bool(i.is_available), "opts": item_options(i),
                "allergens": item_allergens(i), "kcal": i.calories, "info": i.info or "",
                "img": image_url(i.image_id) if i.image_id else "", "hidden": hidden, "parent": parent}

    data = []
    for c, items in groups:
        rows = []
        for i in items:
            group = sizes.get(i.id)
            if not group:
                rows.append(row(i))
                continue
            base = i.group_name or i.name
            head = row(i, name=f"{base} · {size_label(i, group)}", parent=i.id)
            head["base"] = base
            head["sizes"] = [{"id": r.id, "label": size_label(r, group), "price": float(r.price or 0),
                              "available": bool(r.is_available)} for r in group]
            rows.append(head)
            for r in group:
                if r.id != i.id:
                    rows.append(row(r, name=f"{base} · {size_label(r, group)}", hidden=True, parent=i.id))
        data.append({"id": c.id, "name": c.name, "items": rows})
    return groups, data, card


def public_json(owner, setting, image_url) -> dict:
    """Web sitesi için sade menü: kategori > ürün > boylar. QR menüde görünmeyen hiçbir şey çıkmaz."""
    _groups, data, card = public_payload(categories(owner, public=True), image_url,
                                         hide_sold_out=bool(setting.hide_sold_out))
    out = []
    for c in data:
        items = [{"id": i["id"], "name": i.get("base") or i["name"], "description": i["desc"], "image": i["img"],
                  "price": float(card[i["id"]]["price"] or 0), "available": card[i["id"]]["available"],
                  "sizes": [{"label": s["label"], "price": s["price"], "available": s["available"]}
                            for s in i.get("sizes", [])],
                  "options": i["opts"], "allergens": [a["name"] for a in i["allergens"]],
                  "calories": i["kcal"], "info": i["info"]}
                 for i in c["items"] if not i["hidden"]]
        if items:
            out.append({"id": c["id"], "name": c["name"], "items": items})
    return {"name": setting.title or "", "categories": out}


def split_sizes(parent) -> int:
    """Ana ürünün boy bağlantılarını kaldırır; ürünler yeniden ayrı kart olur."""
    kids = MenuItem.query.filter_by(user_id=parent.user_id, variant_of=parent.id).all()
    for k in kids:
        k.variant_of = None
    parent.group_name = None
    db.session.commit()
    return len(kids)


def save_image(user, stream):
    """Yüklenen fotoğrafı döndür, 1000 px'e küçült, WebP olarak kaydet. MenuImage döner."""
    from PIL import Image, ImageOps
    raw = stream.read(12 * 1024 * 1024 + 1)
    if len(raw) > 12 * 1024 * 1024:
        raise ValueError("Fotoğraf 12 MB'tan büyük olamaz.")
    try:
        img = Image.open(io.BytesIO(raw))
        img = ImageOps.exif_transpose(img)
    except Exception:  # noqa: BLE001
        raise ValueError("Fotoğraf okunamadı; JPG, PNG ya da WebP yükle.") from None
    img = img.convert("RGB")
    img.thumbnail((1000, 1000))
    out = io.BytesIO()
    img.save(out, "WEBP", quality=80, method=4)
    image = MenuImage(user_id=user.id, data=out.getvalue(), mime="image/webp")
    db.session.add(image)
    db.session.flush()
    return image


def delete_image(image_id):
    if image_id:
        MenuImage.query.filter_by(id=image_id).delete()


# ── Sipariş ─────────────────────────────────────────────────────────────────

def create_order(table, payload, device):
    """payload: {"items": [{"id": 3, "qty": 2}], "note": "...", "name": "..."}"""
    user_id = table.user_id
    setting = MenuSetting.query.filter_by(user_id=user_id).first()
    if not setting or not setting.ordering_open:
        raise OrderError("Şu an menüden sipariş alınmıyor. Siparişini kasaya söyleyebilirsin.")
    raw = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(raw, list) or not raw:
        raise OrderError("Sepetin boş.")
    if len(raw) > MAX_LINES:
        raise OrderError("Bir siparişte en fazla 30 farklı ürün olabilir.")
    rows = []
    for row in raw:
        try:
            item_id, qty = int(row.get("id")), int(row.get("qty"))
        except (TypeError, ValueError, AttributeError):
            raise OrderError("Sepette geçersiz bir ürün var.") from None
        if qty < 1:
            continue
        opts = row.get("opts") or []
        if not isinstance(opts, list) or len(opts) > MAX_GROUPS * MAX_CHOICES:
            raise OrderError("Sepette geçersiz bir seçim var.")
        rows.append((item_id, min(MAX_QTY, qty), opts))
    if not rows:
        raise OrderError("Sepetin boş.")
    wanted_ids = {r[0] for r in rows}
    items = {i.id: i for i in MenuItem.query.filter(MenuItem.user_id == user_id, MenuItem.id.in_(wanted_ids)).all()}
    gone = [i.name for iid, i in items.items() if not (i.is_active and i.is_available and i.category.is_active)]
    if len(items) != len(wanted_ids) or gone:
        names = ", ".join(gone) if gone else "bazı ürünler"
        raise OrderError(f"{names} şu an yok. Sepetini güncelleyip tekrar dene.")
    now = datetime.utcnow()
    if device:
        last = (TableOrder.query.filter_by(user_id=user_id, device=device)
                .order_by(TableOrder.id.desc()).first())
        if last and now - last.created_at < DEVICE_COOLDOWN:
            raise OrderError("Siparişin az önce gönderildi. Bir şey eklemek istersen birkaç saniye sonra tekrar dene.")
    recent = TableOrder.query.filter(TableOrder.table_id == table.id,
                                     TableOrder.created_at > now - TABLE_LIMIT[1]).count()
    if recent >= TABLE_LIMIT[0]:
        raise OrderError("Bu masadan çok sayıda sipariş geldi. Lütfen kasaya söyle.")
    order = TableOrder(user_id=user_id, table_id=table.id, table_name=table.name, status="new",
                       note=clean(payload.get("note"), 300) or None,
                       customer_name=clean(payload.get("name"), 40) or None, device=(device or "")[:32] or None)
    merged = {}
    for item_id, qty, opts in rows:
        item = items[item_id]
        extra, names, norm = resolve_options(item, opts)
        key = (item_id, norm)
        if key in merged:
            merged[key]["qty"] = min(MAX_QTY, merged[key]["qty"] + qty)
        else:
            name = item.name + (" · " + ", ".join(names) if names else "")
            merged[key] = {"item": item, "qty": qty, "price": Decimal(item.price or 0) + extra, "name": name[:160]}
    total = Decimal("0")
    for line in merged.values():
        total += line["price"] * line["qty"]
        order.lines.append(TableOrderLine(item_id=line["item"].id, name=line["name"], price=line["price"],
                                          quantity=line["qty"]))
    order.total = total
    db.session.add(order)
    db.session.commit()
    notify_owner(order)
    return order


def set_status(order, status):
    if status not in STATUS:
        raise ValueError(status)
    order.status, order.updated_at = status, datetime.utcnow()
    db.session.commit()


def order_text(order) -> str:
    lines = [f"🍽 {order.table_name} · yeni sipariş"]
    lines += [f"{l.quantity}× {l.name}" for l in order.lines]
    if order.note:
        lines.append(f"Not: {order.note}")
    if order.customer_name:
        lines.append(f"Ad: {order.customer_name}")
    lines.append(f"Toplam: {tl(order.total)}")
    return "\n".join(lines)


STAFF_PREFIX = "p_"          # Telegram /start yükü: p_<token> → personel


def staff_link_token(setting) -> str:
    import secrets
    if not setting.staff_tg_token:
        setting.staff_tg_token = STAFF_PREFIX + secrets.token_urlsafe(18)
    return setting.staff_tg_token


def bind_staff_chat(link_token: str, chat_id: str, name: str = ""):
    """Personel /start p_<token> yazınca sohbeti bağlar. Dönüş: (MenuSetting, yeni_mi) ya da (None, False)."""
    from models import StaffChat
    setting = MenuSetting.query.filter_by(staff_tg_token=link_token).first() if link_token else None
    if not setting:
        return None, False
    row = StaffChat.query.filter_by(user_id=setting.user_id, chat_id=str(chat_id)).first()
    if row:
        return setting, False
    if StaffChat.query.filter_by(user_id=setting.user_id).count() >= 10:
        return None, False
    db.session.add(StaffChat(user_id=setting.user_id, chat_id=str(chat_id), name=clean(name, 80) or None))
    db.session.commit()
    return setting, True


def _send_all(user_id: int, text: str, ref: str):
    """Sahibine ve bağlı personele Telegram mesajı (arka planda; hata siparişi bozmasın)."""
    try:
        from models import StaffChat, User
        token = current_app.config.get("TELEGRAM_BOT_TOKEN", "")
        if not token or current_app.config.get("TESTING"):
            return
        user = db.session.get(User, user_id)
        chats = [getattr(user, "telegram_chat_id", None)] + [c.chat_id for c in StaffChat.query.filter_by(user_id=user_id)]
        chats = [c for c in dict.fromkeys(chats) if c]
        if not chats:
            return
        from notifications import telegram

        def worker():
            for chat_id in chats:
                try:
                    telegram.send_message(token, chat_id, text)
                except Exception:  # noqa: BLE001
                    log.exception("[MENU] Telegram gönderilemedi chat=%s %s", chat_id, ref)
        threading.Thread(target=worker, daemon=True).start()
    except Exception:  # noqa: BLE001
        log.exception("[MENU] Telegram bildirimi gönderilemedi %s", ref)


def staff_targets(user_id: int) -> list:
    """Test/arayüz için: bildirimin gideceği sohbetler."""
    from models import StaffChat, User
    user = db.session.get(User, user_id)
    chats = [getattr(user, "telegram_chat_id", None)] + [c.chat_id for c in StaffChat.query.filter_by(user_id=user_id)]
    return [c for c in dict.fromkeys(chats) if c]


def notify_owner(order):
    """Masa siparişi: sahibine ve bağlı personele Telegram."""
    _send_all(order.user_id, order_text(order), f"order={order.id}")


def order_json(order):
    label, tone = STATUS.get(order.status, (order.status, "gray"))
    return {
        "id": order.id, "table": order.table_name, "status": order.status, "label": label, "tone": tone,
        "note": order.note or "", "name": order.customer_name or "", "total": tl(order.total),
        "lines": [{"name": l.name, "qty": l.quantity, "price": tl(l.price)} for l in order.lines],
        "age": int((datetime.utcnow() - order.created_at).total_seconds()) if order.created_at else 0,
    }


# ── Masadan çağrı: garson / hesap ──────────────────────────────────────────

CALL_KINDS = {
    "garson": {"button": "Garson çağır", "panel": "garson çağırıyor", "done": "Garson geliyor"},
}
CALL_DEVICE_COOLDOWN = timedelta(seconds=15)
CALL_TABLE_LIMIT = (6, timedelta(minutes=10))


def create_call(table, device, kind="garson"):
    """Masadan çağrı. Aynı masada aynı türden açık çağrı varsa yenisini açmaz, onu döndürür."""
    if kind not in CALL_KINDS:
        raise OrderError("Geçersiz istek.")
    setting = MenuSetting.query.filter_by(user_id=table.user_id).first()
    if not setting or setting.calls_open is False:
        raise OrderError("Şu an masadan çağrı alınmıyor. Lütfen kasaya seslen.")
    open_call = (TableCall.query.filter_by(user_id=table.user_id, table_id=table.id, kind=kind, status="open")
                 .order_by(TableCall.id.desc()).first())
    if open_call:
        return open_call, False
    now = datetime.utcnow()
    if device:
        last = TableCall.query.filter_by(user_id=table.user_id, device=device).order_by(TableCall.id.desc()).first()
        if last and now - last.created_at < CALL_DEVICE_COOLDOWN:
            raise OrderError("Az önce çağırdın. Birkaç saniye sonra tekrar deneyebilirsin.")
    recent = TableCall.query.filter(TableCall.table_id == table.id,
                                    TableCall.created_at > now - CALL_TABLE_LIMIT[1]).count()
    if recent >= CALL_TABLE_LIMIT[0]:
        raise OrderError("Bu masadan çok sayıda çağrı geldi. Lütfen kasaya seslen.")
    call = TableCall(user_id=table.user_id, table_id=table.id, table_name=table.name, kind=kind,
                     status="open", device=(device or "")[:32] or None)
    db.session.add(call)
    db.session.commit()
    _telegram(call.user_id, f"🔔 {call.table_name} {CALL_KINDS[kind]['panel']}.", f"call={call.id}")
    return call, True


def close_call(call, status="done"):
    if call.status == "open":
        call.status, call.done_at = status, datetime.utcnow()
        db.session.commit()


def call_json(call):
    return {"id": call.id, "kind": call.kind, "table": call.table_name, "status": call.status,
            "text": f"{call.table_name} {CALL_KINDS[call.kind]['panel']}",
            "age": int((datetime.utcnow() - call.created_at).total_seconds()) if call.created_at else 0}


def _telegram(user_id, text, ref):
    _send_all(user_id, text, ref)


# ── Adisyo'dan ürün aktarma ────────────────────────────────────────────────

def _adisyo_price(product):
    """Varsayılan birimin masa fiyatı (orderType 1); yoksa ilk aktif fiyat."""
    units = product.get("productUnits") or []
    unit = next((u for u in units if u.get("isDefault")), units[0] if units else None)
    if not unit:
        return None, None
    prices = unit.get("prices") or []
    active = [p for p in prices if p.get("isActive")]
    chosen = (next((p for p in active if p.get("orderType") == 1), None)
              or (active[0] if active else None))
    if not chosen:
        return None, unit.get("productUnitId")
    return chosen.get("price"), unit.get("productUnitId")


def fetch_adisyo_products(connection):
    import requests
    from integrations.adisyo import BASE_URL, AdisyoError, remote_message
    try:
        response = requests.get(
            current_app.config.get("ADISYO_API_BASE", BASE_URL).rstrip("/") + "/Products",
            headers={"x-api-key": connection.api_key, "x-api-secret": connection.api_secret,
                     "x-api-consumer": connection.consumer},
            timeout=(5, 25), allow_redirects=False)
    except requests.RequestException:
        raise AdisyoError("Adisyo bağlantısı kurulamadı.") from None
    if response.status_code != 200:
        raise AdisyoError(f"Adisyo HTTP {response.status_code}: {remote_message(response, connection)}")
    data = response.json()
    if not isinstance(data, dict) or str(data.get("status")) != "100" or not isinstance(data.get("data"), list):
        raise AdisyoError("Adisyo ürün listesi alınamadı; API yetkisini kontrol edin.")
    return data["data"]


def import_adisyo(user, categories_data):
    """Adisyo kategorileri/ürünleri menüye aktarır. Fotoğraf ve açıklamaya dokunmaz; ad ve fiyatı günceller.

    Dönüş: (eklenen, güncellenen, atlanan)."""
    added = updated = skipped = 0
    for cat_data in categories_data:
        cat_name = clean(str(cat_data.get("categoryName") or ""), 60) or "Diğer"
        cat_id = cat_data.get("categoryId")
        cat = (MenuCategory.query.filter_by(user_id=user.id, adisyo_category_id=cat_id).first() if cat_id else None) \
            or next((c for c in MenuCategory.query.filter_by(user_id=user.id) if c.name.casefold() == cat_name.casefold()), None)
        products = cat_data.get("products") or []
        if not cat:
            cat = MenuCategory(user_id=user.id, name=cat_name, adisyo_category_id=cat_id,
                               sort=next_sort(MenuCategory, user_id=user.id))
            db.session.add(cat)
            db.session.flush()
        elif cat_id and not cat.adisyo_category_id:
            cat.adisyo_category_id = cat_id
        for p in products:
            price, unit_id = _adisyo_price(p)
            name = clean(str(p.get("productName") or ""), 80)
            if price is None or not name:
                skipped += 1
                continue
            item = MenuItem.query.filter_by(user_id=user.id, adisyo_product_id=p.get("productId")).first() \
                if p.get("productId") else None
            if item:
                item.name, item.price, item.adisyo_unit_id = name, money(price), unit_id
                updated += 1
            else:
                db.session.add(MenuItem(user_id=user.id, category_id=cat.id, name=name, price=money(price),
                                        adisyo_product_id=p.get("productId"), adisyo_unit_id=unit_id,
                                        sort=next_sort(MenuItem, category_id=cat.id) + added * 10))
                added += 1
    setting = get_setting(user, create=True)
    setting.adisyo_synced_at = datetime.utcnow()
    db.session.commit()
    return added, updated, skipped


# ── Trendyol Go Yemek menüsünü aktarma ──────────────────────────────────────

TGO_PAGE = "https://tgoyemek.com/restoranlar/{store_id}"
TGO_IMAGE_HOST = "cdn.tgoapps.com"
TGO_SKIP_SECTIONS = ("en sevilenleri",)


class MenuImportError(Exception):
    pass


def _flight_text(html: str) -> str:
    """Next.js sayfasındaki self.__next_f.push([1,"..."]) parçalarını birleştirir."""
    import json
    import re
    out = []
    for m in re.finditer(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)', html):
        try:
            out.append(json.loads(m.group(1)))
        except ValueError:
            continue
    return "".join(out) or html


def _json_array_after(text: str, key: str):
    import json
    start = text.find(key)
    if start < 0:
        return None
    i = start + len(key) - 1          # '[' karakteri
    depth, in_str, j = 0, False, i
    while j < len(text):
        c = text[j]
        if in_str:
            if c == "\\":
                j += 2
                continue
            if c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c in "[{":
            depth += 1
        elif c in "]}":
            depth -= 1
            if depth == 0:
                return json.loads(text[i:j + 1])
        j += 1
    return None


def parse_tgo_menu(html: str) -> list:
    """Trendyol Go restoran sayfasından [{name, items:[{name, description, price, image}]}] çıkarır."""
    sections = _json_array_after(_flight_text(html), '"sections":[')
    if not isinstance(sections, list):
        raise MenuImportError("Trendyol sayfasında menü bulunamadı.")
    out = []
    for sec in sections:
        name = clean(str(sec.get("name") or ""), 60)
        if not name or any(k in name.casefold() for k in TGO_SKIP_SECTIONS):
            continue
        items = []
        for p in sec.get("products") or []:
            price = (p.get("price") or {}).get("salePrice")
            pname = clean(str(p.get("name") or ""), 80)
            if price is None or not pname:
                continue
            items.append({"name": pname, "description": clean(str(p.get("description") or ""), 300),
                          "price": price, "image": str(p.get("imageUrl") or "").split("?")[0],
                          "active": p.get("active") is not False})
        if items:
            out.append({"name": name, "items": items})
    if not out:
        raise MenuImportError("Trendyol menüsünde ürün bulunamadı.")
    return out


def fetch_tgo_menu(store_id: str) -> list:
    import requests
    store_id = "".join(ch for ch in str(store_id or "") if ch.isdigit())
    if not store_id:
        raise MenuImportError("Trendyol Go mağaza ID'si yok.")
    try:
        resp = requests.get(TGO_PAGE.format(store_id=store_id), timeout=20, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/130.0 Safari/537.36",
            "Accept-Language": "tr-TR,tr;q=0.9"})
    except requests.RequestException as exc:
        raise MenuImportError(f"Trendyol sayfasına ulaşılamadı: {exc}") from None
    if resp.status_code != 200:
        raise MenuImportError(f"Trendyol sayfası açılmadı (HTTP {resp.status_code}).")
    return parse_tgo_menu(resp.text)


def import_menu(user, data: list):
    """Kategori adı + ürün adına göre ekler/günceller. Dönüş: (eklenen, güncellenen, [(item_id, görsel_url)])."""
    added = updated = 0
    images = []
    cats = {c.name.casefold(): c for c in MenuCategory.query.filter_by(user_id=user.id)}
    for cat_data in data:
        cat = cats.get(cat_data["name"].casefold())
        if not cat:
            cat = MenuCategory(user_id=user.id, name=cat_data["name"], sort=next_sort(MenuCategory, user_id=user.id))
            db.session.add(cat)
            db.session.flush()
            cats[cat.name.casefold()] = cat
        existing = {i.name.casefold(): i for i in cat.items}
        sort = next_sort(MenuItem, category_id=cat.id)
        for p in cat_data["items"]:
            try:
                price = money(p["price"])
            except (InvalidOperation, ValueError, TypeError):
                continue
            item = existing.get(p["name"].casefold())
            if item:
                item.price = price
                if p.get("description"):
                    item.description = p["description"]
                updated += 1
            else:
                item = MenuItem(user_id=user.id, category_id=cat.id, name=p["name"], price=price,
                                description=p.get("description") or None, is_active=p.get("active", True), sort=sort)
                sort += 10
                db.session.add(item)
                db.session.flush()
                existing[item.name.casefold()] = item
                added += 1
            if p.get("image") and not item.image_id:
                images.append((item.id, p["image"]))
    db.session.commit()
    return added, updated, images


_SIZE_WORDS = {"büyük", "buyuk", "küçük", "kucuk", "orta", "small", "medium", "large", "xl", "boy"}
_GENERIC_WORDS = {"sandviç", "sandvic", "ve"}
_TR = str.maketrans("çğıöşüâî", "cgiosuai")


def match_key(name: str) -> str:
    """Boy ekleri, noktalama ve küçük yazım farkları olmadan eşleştirme anahtarı."""
    import re
    text = (name or "").replace("İ", "i").replace("I", "ı").casefold().translate(_TR)
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    words = []
    for w in text.split():
        if w == "iced":
            w = "ice"
        if w in {x.translate(_TR) for x in _SIZE_WORDS | _GENERIC_WORDS}:
            continue
        words.append(w)
    return " ".join(words)


def import_menu_media(user, data: list):
    """Mevcut ürünlere (ad eşleşirse) yalnız görsel ve açıklama ekler; ürün/fiyat değiştirmez.
    Dönüş: (eşleşen ürün sayısı, [(item_id, görsel_url)], eşleşmeyen Trendyol ürün adları)."""
    by_key = {}
    for item in MenuItem.query.filter_by(user_id=user.id).all():
        by_key.setdefault(match_key(item.name), []).append(item)
    matched, images, unmatched, seen = set(), [], [], set()
    for cat_data in data:
        for p in cat_data["items"]:
            key = match_key(p["name"])
            if key in seen:
                continue
            seen.add(key)
            items = by_key.get(key) or []
            if not items:
                unmatched.append(p["name"])
                continue
            for item in items:
                matched.add(item.id)
                if p.get("description") and not item.description:
                    item.description = p["description"]
                if p.get("image") and not item.image_id:
                    images.append((item.id, p["image"]))
    db.session.commit()
    return len(matched), images, unmatched


def _allowed_image_url(url: str) -> bool:
    from urllib.parse import urlparse
    u = urlparse(url)
    return u.scheme == "https" and u.hostname == TGO_IMAGE_HOST


def attach_images(user_id: int, images: list) -> int:
    """Ürün görsellerini indirip menüye ekler (yalnız Trendyol CDN). Eklenen görsel sayısını döner."""
    import requests
    from models import User
    user = db.session.get(User, user_id)
    done = 0
    for item_id, url in images:
        if not _allowed_image_url(url):
            continue
        item = MenuItem.query.filter_by(id=item_id, user_id=user_id).first()
        if not item or item.image_id:
            continue
        try:
            resp = requests.get(url, timeout=15)
            if resp.status_code != 200:
                continue
            image = save_image(user, io.BytesIO(resp.content))
            item.image_id = image.id
            db.session.commit()
            done += 1
        except Exception as exc:  # noqa: BLE001 - tek görsel hatası aktarımı durdurmasın
            db.session.rollback()
            log.info("Menü görseli alınamadı %s: %s", url, exc)
    return done


def attach_images_async(app, user_id: int, images: list):
    def worker():
        with app.app_context():
            n = attach_images(user_id, images)
            log.info("Trendyol menü görselleri eklendi: %s/%s", n, len(images))
    if app.config.get("TESTING"):
        attach_images(user_id, images)
    else:
        threading.Thread(target=worker, daemon=True, name="menu-images").start()


# ── Adisyo'ya masa siparişi yazma (açık hesap) ─────────────────────────────

ADISYO_OK = "100"
ADISYO_DUPLICATE = "713"     # aynı WebOrderId daha önce kaydedilmiş


def adisyo_connection(user):
    from models import Integration
    integration = Integration.query.filter_by(user_id=user.id, platform="adisyo", is_active=True).first()
    return integration.adisyo_connection if integration else None


def _adisyo_call(connection, method, path, payload=None):
    import requests
    from integrations.adisyo import BASE_URL, AdisyoError, remote_message
    url = current_app.config.get("ADISYO_API_BASE", BASE_URL).rstrip("/") + path
    headers = {"x-api-key": connection.api_key, "x-api-secret": connection.api_secret,
               "x-api-consumer": connection.consumer}
    try:
        response = requests.request(method, url, headers=headers, json=payload, timeout=(5, 20),
                                    allow_redirects=False)
    except requests.Timeout:
        raise AdisyoError("Adisyo zamanında yanıt vermedi.") from None
    except requests.RequestException:
        raise AdisyoError("Adisyo bağlantısı kurulamadı.") from None
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise AdisyoError(f"Adisyo HTTP {response.status_code}: {remote_message(response, connection)}")
    return data


def _norm_name(text):
    return " ".join(str(text or "").replace("-", " ").split()).casefold()


def fetch_adisyo_tables(connection):
    """Adisyo'daki bölge ve masalar → [{"id", "name", "area"}]."""
    from integrations.adisyo import AdisyoError
    data = _adisyo_call(connection, "GET", "/AreasWithTables")
    if str(data.get("status")) != ADISYO_OK or not isinstance(data.get("data"), list):
        raise AdisyoError(f"Adisyo masa listesi alınamadı ({data.get('status')}: {clean(str(data.get('message') or ''), 80)}).")
    rows = []
    for area in data["data"]:
        for t in (area.get("tables") or []):
            if isinstance(t.get("id"), int) and t.get("name"):
                rows.append({"id": t["id"], "name": clean(str(t["name"]), 40), "area": clean(str(area.get("name") or ""), 40)})
    return rows


def saved_adisyo_tables(setting):
    import json
    try:
        return json.loads(setting.adisyo_tables or "[]")
    except ValueError:
        return []


def sync_adisyo_tables(user, adisyo_rows, create_missing=False):
    """Masa listesini kaydeder, aynı adlı masaları eşleştirir; istenirse eksik masaları oluşturur.

    Dönüş: (eşleşen, eklenen)."""
    import json
    setting = get_setting(user, create=True)
    setting.adisyo_tables = json.dumps(adisyo_rows, ensure_ascii=False)
    tables = MenuTable.query.filter_by(user_id=user.id).order_by(MenuTable.sort, MenuTable.id).all()
    used = {t.adisyo_table_id for t in tables if t.adisyo_table_id}
    by_name = {}
    for row in adisyo_rows:
        by_name.setdefault(_norm_name(row["name"]), row)
    matched = added = 0
    for t in tables:
        row = by_name.get(_norm_name(t.name))
        if not t.adisyo_table_id and row and row["id"] not in used:
            t.adisyo_table_id = row["id"]
            used.add(row["id"])
            matched += 1
    if create_missing:
        names = {_norm_name(t.name) for t in tables}
        sort = next_sort(MenuTable, user_id=user.id)
        for row in adisyo_rows:
            if row["id"] in used or _norm_name(row["name"]) in names:
                continue
            db.session.add(MenuTable(user_id=user.id, name=row["name"], code=_token(8, MenuTable, "code"),
                                     sort=sort + added * 10, adisyo_table_id=row["id"]))
            used.add(row["id"])
            added += 1
    db.session.commit()
    return matched, added


def adisyo_payload(order, table):
    from integrations.adisyo import AdisyoError
    items = {i.id: i for i in MenuItem.query.filter(
        MenuItem.user_id == order.user_id, MenuItem.id.in_([l.item_id for l in order.lines if l.item_id]))}
    details, missing = [], []
    for line in order.lines:
        item = items.get(line.item_id)
        if not item or not item.adisyo_unit_id:
            missing.append(line.name)
            continue
        details.append({"ProductUnitId": item.adisyo_unit_id, "Quantity": line.quantity,
                        "Name": line.name, "IsMenu": False})
    if missing:
        raise AdisyoError("Adisyo'da karşılığı olmayan ürün: " + ", ".join(missing[:4])
                          + ". Ürünü Adisyo'dan aktar ya da Adisyo'ya elle gir.")
    note = f"QR menü · {order.table_name}"
    if order.customer_name:
        note += f" · {order.customer_name}"
    if order.note:
        note += f" · Not: {order.note}"
    return {
        "CustomerName": order.customer_name or order.table_name, "CustomerSurname": "",
        "CustomerId": f"sg-masa-{order.table_id or 0}", "CustomerPhone": "", "CustomerPhone2": "",
        "Address": "", "AddressDescription": "", "Region": "", "City": "",
        "PaymentNote": "QR menü · ödeme kasada", "Discount": 0,
        "OrderNote": note[:300], "WebOrderId": f"sg-qr-{order.id}",
        "OrderTotal": float(order.total), "TableId": table.adisyo_table_id,
        "DeliveryFee": 0, "ServiceCharge": 0, "OrderDetails": details,
    }


# ── Masa hesabı: aynı masanın açık siparişleri tek hesapta ─────────────────

def open_accounts(user_id: int, since):
    """Ödenmemiş (iptal olmayan) bugünkü siparişleri masaya göre gruplar."""
    rows = (TableOrder.query.filter(TableOrder.user_id == user_id, TableOrder.paid_at.is_(None),
                                    TableOrder.status != "cancelled", TableOrder.created_at >= since)
            .order_by(TableOrder.id.asc()).all())
    accounts = {}
    for o in rows:
        key = o.table_id or f"ad:{o.table_name}"
        acc = accounts.setdefault(key, {"table_id": o.table_id, "table_name": o.table_name, "orders": [],
                                        "total": Decimal("0"), "lines": {}, "first_at": o.created_at})
        acc["orders"].append(o)
        acc["total"] += Decimal(str(o.total or 0))
        for l in o.lines:
            line = acc["lines"].setdefault((l.item_id, l.name), {"name": l.name, "quantity": 0})
            line["quantity"] += l.quantity
    out = list(accounts.values())
    for acc in out:
        acc["lines"] = list(acc["lines"].values())
        acc["errors"] = [o.adisyo_error for o in acc["orders"] if o.adisyo_state == "error" and o.adisyo_error]
    return sorted(out, key=lambda a: a["first_at"])


def account_orders(user_id: int, table_id: int, since):
    return (TableOrder.query.filter(TableOrder.user_id == user_id, TableOrder.table_id == table_id,
                                    TableOrder.paid_at.is_(None), TableOrder.status != "cancelled",
                                    TableOrder.created_at >= since)
            .order_by(TableOrder.id.asc()).all())


def account_payload(orders, table):
    """Masanın açık siparişlerini Adisyo'ya tek sipariş olarak hazırlar (aynı ürünler birleştirilir)."""
    from integrations.adisyo import AdisyoError
    first = orders[0]
    ids = [l.item_id for o in orders for l in o.lines if l.item_id]
    items = {i.id: i for i in MenuItem.query.filter(MenuItem.user_id == first.user_id, MenuItem.id.in_(ids))} if ids else {}
    merged, missing, total = {}, [], Decimal("0")
    notes = []
    for o in orders:
        total += Decimal(str(o.total or 0))
        if o.note:
            notes.append(o.note)
        for line in o.lines:
            item = items.get(line.item_id)
            if not item or not item.adisyo_unit_id:
                missing.append(line.name)
                continue
            extra_note = line.name[len(item.name) + 3:] if line.name.startswith(item.name + " · ") else ""
            row = merged.setdefault((item.adisyo_unit_id, extra_note),
                                    {"ProductUnitId": item.adisyo_unit_id, "Quantity": 0, "Name": item.name, "IsMenu": False})
            if extra_note:
                row["OrderDetailNote"] = extra_note[:200]
            row["Quantity"] += line.quantity
    if missing:
        raise AdisyoError("Adisyo'da karşılığı olmayan ürün: " + ", ".join(dict.fromkeys(missing))
                          + ". Ürünü Adisyo'dan aktar ya da Adisyo'ya elle gir.")
    note = f"QR menü · {first.table_name} · {len(orders)} sipariş"
    if notes:
        note += " · Not: " + " / ".join(notes)
    payload = {
        "CustomerName": first.table_name, "CustomerSurname": "",
        "CustomerId": f"sg-masa-{first.table_id or 0}", "CustomerPhone": "", "CustomerPhone2": "",
        "Address": "", "AddressDescription": "", "Region": "", "City": "",
        "PaymentNote": "QR menü · ödeme kasada", "Discount": 0,
        "OrderNote": note[:300], "WebOrderId": f"sg-qr-hesap-{first.id}",
        "OrderTotal": float(total), "DeliveryFee": 0, "ServiceCharge": 0,
        "OrderDetails": list(merged.values()),
    }
    if table is not None and table.adisyo_table_id:
        payload["TableId"] = table.adisyo_table_id      # Adisyo masası eşleşmişse masa siparişi
    else:
        payload["OrderType"] = 3                         # masa yoksa gel-al (paket değil) olarak açılır
    return payload


def close_account(user, table_id: int, since, write_adisyo: bool):
    """Masa hesabını kapatır. write_adisyo ise önce hepsini Adisyo'ya tek sipariş yazar.
    Dönüş: (ok, mesaj). Adisyo hatasında hesap açık kalır."""
    from integrations.adisyo import AdisyoError
    orders = account_orders(user.id, table_id, since)
    if not orders:
        return False, "Bu masada açık hesap yok."
    name = orders[0].table_name
    total = sum((Decimal(str(o.total or 0)) for o in orders), Decimal("0"))
    to_send = [o for o in orders if o.adisyo_state != "sent"]
    adisyo_note = ""
    if write_adisyo and to_send:
        connection = adisyo_connection(user)
        if not connection:
            return False, "Adisyo bağlantısı yok."
        ids = [o.id for o in to_send]
        claimed = (TableOrder.query.filter(TableOrder.id.in_(ids), db.or_(TableOrder.adisyo_state.is_(None),
                                                                          TableOrder.adisyo_state == "error"))
                   .update({"adisyo_state": "sending"}, synchronize_session=False))
        db.session.commit()
        if claimed != len(ids):
            return False, f"{name} hesabı şu an Adisyo'ya gönderiliyor."
        for o in to_send:
            db.session.refresh(o)
        table = db.session.get(MenuTable, table_id) if table_id else None
        try:
            data = _adisyo_call(connection, "POST", "/SaveOrder", account_payload(to_send, table))
            code = str(data.get("status"))
            if code not in (ADISYO_OK, ADISYO_DUPLICATE):
                raise AdisyoError(f"Adisyo kaydetmedi ({code}: {clean(str(data.get('message') or ''), 120)})")
        except AdisyoError as exc:
            for o in to_send:
                o.adisyo_state, o.adisyo_error = "error", clean(str(exc), 200)
            db.session.commit()
            log.warning("Adisyo hesap yazma hatası masa=%s: %s", table_id, exc)
            return False, clean(str(exc), 200)
        now, adisyo_id = datetime.utcnow(), str(data.get("orderId") or data.get("OrderId") or "")[:40] or None
        for o in to_send:
            o.adisyo_state, o.adisyo_error, o.adisyo_sent_at, o.adisyo_order_id = "sent", None, now, adisyo_id
        adisyo_note = " Adisyo'ya tek sipariş olarak yazıldı" + (f" (#{adisyo_id})." if adisyo_id else ".")
    now = datetime.utcnow()
    for o in orders:
        o.paid_at = now
        if o.status in ("new", "preparing"):
            o.status = "served"
        o.updated_at = now
    db.session.commit()
    return True, f"{name} hesabı kapandı: {len(orders)} sipariş, {tl(total)}.{adisyo_note} Masa sıfırlandı."


def send_to_adisyo(order):
    """Siparişi Adisyo'da masanın hesabına yazar. Aynı sipariş iki kez gönderilmez.

    Dönüş: (ok, mesaj)."""
    from integrations.adisyo import AdisyoError
    if order.adisyo_state == "sent":
        return True, "Bu sipariş zaten Adisyo'da."
    if order.status == "cancelled":
        return False, "İptal edilen sipariş Adisyo'ya gönderilmez."
    from models import User
    owner = db.session.get(User, order.user_id)
    connection = adisyo_connection(owner)
    table = db.session.get(MenuTable, order.table_id) if order.table_id else None
    if not connection:
        return False, "Adisyo bağlantısı yok."
    if not table or not table.adisyo_table_id:
        return False, f"{order.table_name} Adisyo'daki bir masayla eşleşmemiş (Masalar ve QR → Adisyo eşleştirme)."
    # Çift tıklama / iki sekme: sadece bir istek gönderilsin
    claimed = (TableOrder.query.filter(TableOrder.id == order.id,
                                       db.or_(TableOrder.adisyo_state.is_(None), TableOrder.adisyo_state == "error"))
               .update({"adisyo_state": "sending"}, synchronize_session=False))
    db.session.commit()
    if not claimed:
        db.session.refresh(order)
        return order.adisyo_state == "sent", "Sipariş şu an Adisyo'ya gönderiliyor."
    db.session.refresh(order)
    try:
        data = _adisyo_call(connection, "POST", "/SaveOrder", adisyo_payload(order, table))
        code = str(data.get("status"))
        if code not in (ADISYO_OK, ADISYO_DUPLICATE):
            raise AdisyoError(f"Adisyo kaydetmedi ({code}: {clean(str(data.get('message') or ''), 120)})")
    except AdisyoError as exc:
        order.adisyo_state, order.adisyo_error = "error", clean(str(exc), 200)
        db.session.commit()
        log.warning("Adisyo SaveOrder hatası order=%s: %s", order.id, exc)
        return False, order.adisyo_error
    order.adisyo_state, order.adisyo_error, order.adisyo_sent_at = "sent", None, datetime.utcnow()
    order.adisyo_order_id = str(data.get("orderId") or "")[:40] or None
    db.session.commit()
    return True, f"{order.table_name} siparişi Adisyo'da masanın hesabına eklendi."


# Türk Gıda Kodeksi Ek-1'deki 14 alerjen (anahtar, etiket, simge)
ALLERGENS = [
    ("gluten", "Gluten", "🌾"), ("sut", "Süt / laktoz", "🥛"), ("yumurta", "Yumurta", "🥚"),
    ("findik", "Sert kabuklu yemiş", "🌰"), ("yerfistigi", "Yer fıstığı", "🥜"), ("susam", "Susam", "⚪"),
    ("soya", "Soya", "🫘"), ("balik", "Balık", "🐟"), ("kabuklu", "Kabuklu deniz ürünü", "🦐"),
    ("yumusakca", "Yumuşakça", "🦑"), ("kereviz", "Kereviz", "🥬"), ("hardal", "Hardal", "🟡"),
    ("sulfit", "Sülfit", "🍷"), ("acibakla", "Acı bakla (lupin)", "🌼"),
]
ALLERGEN_KEYS = {k for k, _, _ in ALLERGENS}


def clean_allergens(values):
    keys = [k for k, _, _ in ALLERGENS if k in set(values or [])]
    return ",".join(keys) or None


def item_allergens(item):
    keys = set((getattr(item, "allergens", None) or "").split(","))
    return [{"key": k, "name": n, "icon": ic} for k, n, ic in ALLERGENS if k in keys]
