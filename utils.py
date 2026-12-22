"""Şablon yardımcıları — durum etiketleri, renkler, platform adları."""

_STATUS_LABELS = {
    "Created":    "Yeni",
    "NEW_PENDING": "Yeni",
    "Pending":    "Bekliyor",
    "New":        "Yeni",
    "Picking":    "Kabul edildi",
    "Invoiced":   "Hazırlandı",
    "Approved":   "Kabul edildi",
    "Prepared":   "Hazırlandı",
    "Shipped":    "Yolda",
    "Delivery":   "Yolda",
    "OnDelivery": "Yolda",
    "On_Delivery": "Yolda",
    "Delivered":  "Teslim edildi",
    "Completed":  "Tamamlandı",
    "Cancelled":  "İptal",
    "UnSupplied": "Restoran iptal",
    "Rejected":   "Reddedildi",
    "Refunded":   "İade",
    "Returned":   "İade",
    "UnDelivered": "Teslim edilemedi",
    "UnSupplied": "Tedarik edilemedi",
    "AtCollectionPoint": "Teslimat noktasında",
    "UnPacked": "Paket bölündü",
    "Awaiting": "Ödeme bekliyor",
    "Verified": "Doğrulandı",
    "RECEIVED": "Yeni",
    "ACCEPTED": "Kabul edildi",
    "PREPARED": "Hazırlandı",
    "REJECTED": "Reddedildi",
    "READY_FOR_PICKUP": "Teslim almaya hazır",
    "DISPATCHED": "Sevk edildi",
    "CANCELED": "İptal",
    "CANCELLED": "İptal",
}

_STATUS_COLORS = {
    "Created":    "blue",
    "NEW_PENDING": "blue",
    "Pending":    "blue",
    "New":        "blue",
    "Picking":    "amber",
    "Invoiced":   "amber",
    "Approved":   "amber",
    "Prepared":   "amber",
    "Shipped":    "violet",
    "Delivery":   "violet",
    "OnDelivery": "violet",
    "On_Delivery": "violet",
    "Delivered":  "green",
    "Completed":  "green",
    "Cancelled":  "red",
    "UnSupplied": "red",
    "Rejected":   "red",
    "Refunded":   "red",
    "Returned":   "red",
    "UnDelivered": "red",
    "UnSupplied": "red",
    "AtCollectionPoint": "violet",
    "UnPacked": "amber",
    "Awaiting": "gray",
    "Verified": "blue",
    "RECEIVED": "blue",
    "ACCEPTED": "amber",
    "PREPARED": "amber",
    "REJECTED": "red",
    "READY_FOR_PICKUP": "amber",
    "DISPATCHED": "violet",
    "CANCELED": "red",
    "CANCELLED": "red",
}

_PLATFORM_LABELS = {
    "trendyolgo": "Trendyol Go",
    "trendyolgo_market": "Trendyol Go Market",
    "migros":     "Migros Yemek",
    "trendyol_marketplace": "Trendyol Pazaryeri",
}

_STATUS_LABELS.update({
    "Scheduled": "İleri tarihli",
    "ScheduledApproved": "İleri tarihli onaylandı",
    "AdminCancelled": "Admin iptal",
    "AutoCancelled": "Otomatik iptal",
})

_STATUS_COLORS.update({
    "Scheduled": "blue",
    "ScheduledApproved": "amber",
    "AdminCancelled": "red",
    "AutoCancelled": "red",
})

_PLATFORM_LABELS["getir"] = "Getir Yemek"
_PLATFORM_LABELS["hepsiburada"] = "Hepsiburada"
_PLATFORM_LABELS["yemeksepeti"] = "Yemeksepeti"
_PLATFORM_LABELS["adisyo"] = "Adisyo"

_STATUS_LABELS.update({
    "Open": "Yeni",
    "Undelivered": "Teslim edilemedi",
    "Unpacked": "Paket bozuldu",
    "DELIVERED": "Teslim edildi",
})

_STATUS_COLORS.update({
    "Open": "blue",
    "Undelivered": "red",
    "Unpacked": "amber",
    "DELIVERED": "green",
})


def status_label(status: str) -> str:
    return _STATUS_LABELS.get(status, status or "-")


def status_color(status: str) -> str:
    return _STATUS_COLORS.get(status, "gray")


def platform_label(platform: str) -> str:
    return _PLATFORM_LABELS.get(platform, platform or "-")


def to_local(value):
    """Veritabanındaki UTC (saat dilimsiz) zamanı Türkiye saatine çevirir."""
    if value is None:
        return None
    import pytz
    if value.tzinfo is None:
        value = pytz.utc.localize(value)
    return value.astimezone(pytz.timezone("Europe/Istanbul"))



def parse_amount(raw, low: float = 0.0, high: float = 100_000_000.0) -> float:
    """Kullanıcının yazdığı tutar: '1.250,50', '1250,5', '1250.50', '28.000' -> sayı.

    Noktadan sonra tam üç hane varsa nokta binlik ayırıcı sayılır (28.000 = yirmi sekiz bin).
    Boş, sayı olmayan, NaN/sonsuz ya da aralık dışı değerde ValueError verir."""
    import math
    import re
    text = re.sub(r"\s|tl|₺", "", str(raw or ""), flags=re.I)
    if re.fullmatch(r"\d{1,3}(\.\d{3})+(,\d+)?", text):
        text = text.replace(".", "")
    value = float(text.replace(",", "."))
    if not math.isfinite(value) or not low <= value <= high:
        raise ValueError("aralık dışı")
    return value


def claim_refunds(valid_orders, refunded_orders) -> list:
    """Trendyol Go iadeleri siparişten ayrı bir "claim:" kaydı olarak gelir; asıl sipariş
    "Teslim edildi" kalır. Asıl siparişi geçerli sayılan iadeler için [(sipariş, iade tutarı)] döner;
    ciro hesaplarında bu tutar düşülür (sipariş tutarını aşamaz)."""
    by_number = {(o.platform, str(o.order_number)): o for o in valid_orders if o.order_number}
    left, out = {}, []
    for claim in refunded_orders:
        if not str(claim.external_id or "").startswith("claim:"):
            continue
        order = by_number.get((claim.platform, str(claim.order_number)))
        if not order:
            continue
        remaining = left.get(order.id, float(order.total_price or 0))
        amount = min(remaining, float(claim.total_price or 0))
        if amount > 0:
            left[order.id] = remaining - amount
            out.append((order, amount))
    return out


MONTHS_TR = ["", "Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran",
             "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık"]
DAYS_TR = ["Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar"]
DAYS_TR_SHORT = ["Pzt", "Sal", "Çar", "Per", "Cum", "Cmt", "Paz"]

# Platform amblemi: (kısa ad, CSS sınıfı)
_PLATFORM_MARKS = {
    "trendyolgo": ("TY", "pf-trendyolgo"), "trendyolgo_market": ("TM", "pf-trendyolgo"),
    "trendyol_marketplace": ("TP", "pf-trendyolgo"), "migros": ("M", "pf-migros"),
    "yemeksepeti": ("YS", "pf-yemeksepeti"), "getir": ("G", "pf-getir"),
    "hepsiburada": ("HB", "pf-hepsiburada"), "adisyo": ("A", "pf-adisyo"), "qr": ("QR", "pf-qr"),
}


def platform_mark(platform: str) -> tuple:
    return _PLATFORM_MARKS.get(platform, ((platform or "?")[:1].upper(), "pf-none"))


def money_text(value) -> str:
    """1234.5 → '1.234,50 TL', 5420 → '5.420 TL' (kuruş yalnız varsa yazılır)."""
    amount = round(float(value or 0), 2)
    sign = "−" if amount < 0 else ""
    whole = f"{abs(amount):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{sign}{whole[:-3] if whole.endswith(',00') else whole} TL"


def day_label(day, today) -> str:
    """Bugün / Dün / 20 Aralık Pazar."""
    delta = (today - day).days
    if delta in (0, 1):
        return ("Bugün", "Dün")[delta]
    year = f" {day.year}" if day.year != today.year else ""
    return f"{day.day} {MONTHS_TR[day.month]}{year} {DAYS_TR[day.weekday()]}"


def day_text(day) -> str:
    return f"{day.day} {MONTHS_TR[day.month]} {DAYS_TR[day.weekday()]}"
