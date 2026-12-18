"""Platform yorumları: Trendyol Go Yemek değerlendirmelerini çeker, saklar, düşük puanı bildirir
ve cevap taslağı hazırlar. Cevap yalnızca kullanıcı panelden onaylayıp gönderince iletilir."""
import re
from datetime import datetime, timedelta

from extensions import db
from integrations import trendyolgo as tgo
from models import PlatformReview

LOW_SCORE = 3.0
FETCH_DAYS = 10


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _from_ms(value):
    try:
        return datetime.utcfromtimestamp(int(value) / 1000)
    except (TypeError, ValueError, OSError):
        return None


def _score(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_review(raw: dict) -> dict:
    rating = raw.get("rating") or {}
    comment = raw.get("comment") or {}
    answer = comment.get("restaurantAnswer") or {}
    rejected = answer.get("rejectedReason") or {}
    names = []
    for p in raw.get("products") or []:
        if isinstance(p, dict) and p.get("name"):
            names.append(str(p["name"]).strip())
    return {
        "review_id": str(raw.get("reviewId") or ""),
        "order_number": str(raw.get("orderParentId") or "") or None,
        "rating": _score(rating.get("average")),
        "flavor_score": _score(rating.get("flavorScore")),
        "service_score": _score(rating.get("serviceScore")),
        "delivery_score": _score(rating.get("deliveryScore")),
        "comment": (comment.get("text") or "").strip() or None,
        "products": ", ".join(names)[:500] or None,
        "reviewed_at": _from_ms(raw.get("createdDate")),
        "answer_text": (answer.get("text") or "").strip() or None,
        "answer_status": answer.get("status") or None,
        "answer_reject_reason": rejected.get("reason") or None,
    }


def upsert(user_id: int, platform: str, data: dict):
    """Yorumu kaydeder; yeni eklendiyse (review, True) döner."""
    if not data["review_id"]:
        return None, False
    row = PlatformReview.query.filter_by(user_id=user_id, platform=platform, review_id=data["review_id"]).first()
    created = row is None
    if created:
        row = PlatformReview(user_id=user_id, platform=platform, review_id=data["review_id"])
        db.session.add(row)
    for key, value in data.items():
        if key == "review_id":
            continue
        # Panelden gönderilmiş ama Trendyol'da henüz görünmeyen cevabı silme.
        if key in ("answer_text", "answer_status") and value is None and row.answered_at:
            continue
        setattr(row, key, value)
    return row, created


def sync_trendyol(intg, now: datetime = None) -> list:
    """Son günlerin yorumlarını çeker; yeni eklenenleri döner."""
    now = now or datetime.utcnow()
    start = now - timedelta(days=FETCH_DAYS)
    new = []
    for page in range(10):
        batch = tgo.get_reviews(intg.tgo_supplier_id, intg.tgo_store_id, intg.tgo_api_key, intg.tgo_api_secret,
                                start_ms=_ms(start), end_ms=_ms(now), page=page, size=50)
        for raw in batch:
            if not isinstance(raw, dict):
                continue
            row, created = upsert(intg.user_id, "trendyolgo", parse_review(raw))
            if created and row is not None:
                new.append(row)
        if len(batch) < 50:
            break
    db.session.commit()
    return new


def is_low(review) -> bool:
    return review.rating is not None and review.rating <= LOW_SCORE


def _phone(text: str):
    m = re.search(r"(0?5\d{2}[\s.-]?\d{3}[\s.-]?\d{2}[\s.-]?\d{2})", text or "")
    return m.group(1) if m else None


def draft_answer(review, user) -> str:
    """Puan ve yoruma göre kısa, kişisel bir cevap taslağı (kullanıcı düzenleyip gönderir)."""
    comment = (review.comment or "").casefold()
    product = (review.products or "").split(",")[0].strip()
    phone = _phone(getattr(user, "receipt_footer", "") or "")
    rating = review.rating or 0
    if rating >= 4.5:
        text = "Güzel yorumunuz için çok teşekkür ederiz!"
        if product:
            text += f" {product} siparişinizi beğenmenize çok sevindik."
        text += " Sizi yeniden ağırlamayı dört gözle bekliyoruz ☕"
        return text
    parts = []
    if rating >= 3.5:
        parts.append("Yorumunuz için teşekkür ederiz.")
    else:
        parts.append("Yaşadığınız olumsuz deneyim için gerçekten çok üzgünüz.")
    if any(w in comment for w in ("soğuk", "ılık", "buz gibi")):
        parts.append("İçeceğinizin size ulaştığında istediğiniz sıcaklıkta olmaması bizim için önemli; paketleme ve hazırlık zamanlamamızı gözden geçiriyoruz.")
    if any(w in comment for w in ("geç", "gecikti", "bekledim", "saat sonra")):
        parts.append("Teslimatın gecikmesi için özür dileriz; yoğun saatlerde hazırlık süremizi iyileştiriyoruz.")
    if any(w in comment for w in ("eksik", "yanlış", "gelmedi", "unutul")):
        parts.append("Siparişinizdeki eksiklik/yanlışlık için özür dileriz, kontrol adımlarımızı sıkılaştırdık.")
    if any(w in comment for w in ("döküldü", "dökül", "akmış", "taşmış", "ezik")):
        parts.append("Paketin size bu şekilde ulaşması kabul edilemez; kapak ve paketleme kontrolümüzü artırdık.")
    if review.delivery_score is not None and review.delivery_score <= 2 and (review.flavor_score or 0) >= 4:
        parts.append("Teslimat tarafındaki aksaklığı kurye ekibiyle de paylaşacağız.")
    if rating < 3.5:
        if phone:
            parts.append(f"Telafi etmek isteriz; {phone} numarasından bize ulaşırsanız çok seviniriz.")
        else:
            parts.append("Telafi etmek isteriz; bir sonraki siparişinizde beklentinizi tam karşılamak için çalışacağız.")
    else:
        parts.append("Geri bildiriminizi dikkate alıyoruz; bir sonraki siparişinizde daha iyi bir deneyim yaşatmak istiyoruz.")
    return " ".join(parts)[:480]


def low_score_text(reviews, panel_url: str) -> str:
    lines = [f"⚠️ {len(reviews)} yeni düşük puanlı Trendyol yorumu"]
    for r in reviews[:5]:
        score = f"{r.rating:.1f}" if r.rating is not None else "-"
        lines.append(f"• {score}★ {r.products or ''}".rstrip())
        if r.comment:
            lines.append(f"  “{r.comment[:200]}”")
    lines.append(f"Cevapla: {panel_url}")
    return "\n".join(lines)
