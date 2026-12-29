"""Apple Cüzdan kart temaları. "klasik" wallet.py'deki sade tasarımdır; burada mevsimlik temalar çizilir."""
import io
import os
from datetime import datetime
from functools import lru_cache

FOLDER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "wallet")
THEMES = {
    "klasik": {"name": "Klasik"},
    "yilbasi": {"name": "Yılbaşı", "bg": (16, 33, 59), "label": (255, 205, 120), "greeting": ("YENİ YIL", "Mutlu yıllar!")},
    # Aynı tasarımın yeni yıl yazısı olmayan hâli: 10 Ocak'tan sonra yılbaşı buna döner ve kalıcıdır.
    "kis": {"name": "Kış", "bg": (16, 33, 59), "label": (255, 205, 120)},
}
CHOICES = ("klasik", "yilbasi")                    # panelde seçilebilenler

FULL = (1125, 369)


def pick(theme: str, now=None):
    """Paneldeki seçim → (tema, yeni yıl yazısının biteceği an). Mevsim dışında yazısız hâli seçilir."""
    now = now or datetime.utcnow()
    if theme != "yilbasi":
        return "klasik", None
    end = season_end(now)
    return ("yilbasi", end) if (end - now).days <= 45 else ("kis", None)


def season_end(now=None):
    """Yeni yıl yazısı 10 Ocak gecesine kadar görünür (UTC)."""
    now = now or datetime.utcnow()
    end = datetime(now.year, 1, 10, 21)
    return end if now < end else datetime(now.year + 1, 1, 10, 21)


def expire(app, now=None):
    """Günlük iş: 10 Ocak'tan sonra yeni yıl yazısını kaldırır (tasarım kalır) ve kartları günceller."""
    import wallet
    from extensions import db
    from loyalty_notify import wallet_customers
    from models import LoyaltyCardStyle, LoyaltyProgram
    with app.app_context():
        done = LoyaltyCardStyle.query.filter(LoyaltyCardStyle.until <= (now or datetime.utcnow())).all()
        ids = []
        for style in done:
            style.theme, style.until, style.changed_at = "kis", None, datetime.utcnow()
            program = db.session.get(LoyaltyProgram, style.program_id)
            ids += [c.id for c in wallet_customers(program)] if program else []
        db.session.commit()
        wallet.push_customers(app, ids)
        return len(done)


@lru_cache(maxsize=8)
def _asset(name):
    from PIL import Image
    return Image.open(os.path.join(FOLDER, name)).convert("RGBA")


def _wire(size, points):
    """Topların asıldığı ip: kenardan kenara hafif sarkan altın tel."""
    from PIL import Image, ImageDraw
    big = Image.new("RGBA", (size[0] * 2, size[1] * 2), (0, 0, 0, 0))
    ImageDraw.Draw(big).line([(x * 2, y * 2) for x, y in points], fill=(240, 200, 110, 235), width=6, joint="curve")
    return big.resize(size, Image.LANCZOS)


@lru_cache(maxsize=64)
def _full_strip(required: int, shown: int):
    from PIL import Image
    img = _asset("yilbasi_bg.png").copy()
    w, h = FULL
    rows = 1 if required <= 8 else 2
    per_row = -(-required // rows)
    gap = min(w / (per_row + 0.35), 210)
    size = min(gap * 1.12, 205 if rows == 1 else 140)
    for row in range(rows):
        count = min(per_row, required - row * per_row)
        start = (w - gap * (count - 1)) / 2
        top = 34 if rows == 1 else 10 + row * 168

        def wire_y(x, top=top):
            return top + 26 * (1 - ((x - w / 2) / (w / 2)) ** 2)

        img.alpha_composite(_wire(FULL, [(x, wire_y(x)) for x in range(-10, w + 11, 15)]))
        for col in range(count):
            i = row * per_row + col
            name = "empty" if i >= shown else ("red" if i % 2 == 0 else "gold")
            sprite = _asset(f"yilbasi_{name}.png")
            sw, sh = round(size), round(size * sprite.height / sprite.width)
            cx = start + col * gap
            img.alpha_composite(sprite.resize((sw, sh), Image.LANCZOS),
                                (max(0, round(cx - sw / 2)), round(wire_y(cx) - sh * 0.13)))
    return img.convert("RGB")


@lru_cache(maxsize=192)
def strip_png(theme: str, required: int, shown: int, width: int, height: int) -> bytes:
    from PIL import Image
    img = _full_strip(required, shown)
    if (width, height) != FULL:
        img = img.resize((width, height), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


def logo_from_upload(stream) -> bytes:
    """Yüklenen logoyu kenar boşluğunu kırpıp Cüzdan ölçüsüne (en çok 480x150) getirir."""
    from PIL import Image, ImageOps, UnidentifiedImageError
    try:
        img = Image.open(stream)
        if img.width * img.height > 40_000_000:
            raise ValueError("Logo çok büyük. Daha küçük bir dosya yükle.")
        img = ImageOps.exif_transpose(img).convert("RGBA")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise ValueError("Logo okunamadı. PNG, JPG ya da WebP yükle.") from None
    box = img.getchannel("A").getbbox()
    img = img.crop(box) if box else img
    img.thumbnail((480, 150), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


@lru_cache(maxsize=48)
def logo_png(data: bytes, scale: int) -> bytes:
    from PIL import Image
    img = Image.open(io.BytesIO(data))
    img.thumbnail((160 * scale, 50 * scale), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()
