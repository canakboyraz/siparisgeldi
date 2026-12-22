"""Tavsiye sistemi: davet eden ve davetle gelen işletmeye 30'ar gün Pro.

Hediye, davetle gelen işletme İLK ödemesini yaptığında verilir; sahte hesap açarak süre kazanılamaz.
"""
import html
import logging
import secrets
import threading
from datetime import datetime, timedelta

from flask import current_app, request
from sqlalchemy.exc import IntegrityError

from extensions import db
from models import Referral, ReferralCode, User

log = logging.getLogger(__name__)

REWARD_DAYS = 30
MAX_REWARDS_PER_YEAR = 12          # davet edenin 365 günde kazanabileceği hediye sayısı
COOKIE = "sg_davet"
COOKIE_AGE = 30 * 24 * 60 * 60
CODE_LENGTH = 7
_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # 0/O, 1/I/L karışmasın


def _clean(code) -> str:
    return str(code or "").strip().upper()[:20]


def code_for(user: User):
    """Kullanıcının kalıcı davet kodu (ilk istendiğinde üretilir). Demo hesabına kod verilmez."""
    if user.is_demo:
        return None
    user_id = user.id
    row = ReferralCode.query.filter_by(user_id=user_id).first()
    for _ in range(5):
        if row:
            return row.code
        db.session.add(ReferralCode(user_id=user_id, code="".join(secrets.choice(_ALPHABET) for _ in range(CODE_LENGTH))))
        try:
            db.session.commit()
        except IntegrityError:     # aynı anda ikinci istek ya da kod çakışması
            db.session.rollback()
        row = ReferralCode.query.filter_by(user_id=user_id).first()
    return row.code if row else None


def referrer_for(code):
    """Koda ait, davet etmeye uygun işletme; yoksa None."""
    code = _clean(code)
    row = ReferralCode.query.filter_by(code=code).first() if code else None
    user = db.session.get(User, row.user_id) if row else None
    return user if user and not user.is_demo and user.is_active is not False else None


def visitor_referrer():
    return referrer_for(request.cookies.get(COOKIE))


def _same_mailbox(a: str, b: str) -> bool:
    def norm(mail):
        name, _, host = (mail or "").lower().partition("@")
        name = name.split("+")[0]
        if host in ("gmail.com", "googlemail.com"):
            name, host = name.replace(".", ""), "gmail.com"
        return name, host
    return norm(a) == norm(b)


def attach(user: User):
    """Yeni kaydı, davet bağlantısının sahibine bağlar. Hata kaydı asla engellemez."""
    try:
        referrer = visitor_referrer()
        if not referrer or referrer.id == user.id or _same_mailbox(referrer.email, user.email):
            return None
        row = Referral(referrer_id=referrer.id, invited_id=user.id)
        db.session.add(row)
        db.session.commit()
        return row
    except Exception as exc:  # noqa: BLE001
        db.session.rollback()
        log.error("[DAVET] kayıt eşleştirilemedi: %s", exc)
        return None


def _unlimited(user: User) -> bool:
    """Bitiş tarihi olmayan eski Pro/özel erişimli hesap: tarih yazmak süresini kısaltırdı."""
    return not user.pro_expires_at and ((user.plan or "free").lower() == "pro"
                                        or bool(user.feature_whatsapp or user.feature_multi_platform))


def _add_days(user: User, days: int) -> int:
    if _unlimited(user):
        return 0
    now = datetime.utcnow()
    start = user.pro_expires_at if user.is_pro_active and user.pro_expires_at else now
    user.pro_started_at = user.pro_started_at or now
    user.pro_expires_at = start + timedelta(days=days)
    user.plan = "pro"
    return days


def reward_first_payment(user_id: int) -> bool:
    """Ödeme onaylandıktan SONRA çağrılır. Bir davet yalnızca bir kez ödüllendirilir."""
    try:
        row = Referral.query.filter_by(invited_id=user_id, rewarded_at=None).first()
        if not row:
            return False
        invited, referrer = db.session.get(User, row.invited_id), db.session.get(User, row.referrer_id)
        now = datetime.utcnow()
        # PayTR aynı bildirimi iki kez yollarsa yalnızca biri bu satırı alabilsin.
        claimed = (Referral.query.filter_by(id=row.id, rewarded_at=None)
                   .update({"rewarded_at": now}, synchronize_session=False))
        if not claimed or not invited:
            db.session.rollback()
            return False
        row_id = row.id
        given = Referral.query.filter(Referral.referrer_id == row.referrer_id, Referral.id != row_id,
                                      Referral.referrer_days > 0,
                                      Referral.rewarded_at > now - timedelta(days=365)).count()
        same_person = bool(referrer and referrer.telegram_chat_id
                           and referrer.telegram_chat_id == invited.telegram_chat_id)
        invited_days = referrer_days = 0
        if not same_person:
            invited_days = _add_days(invited, REWARD_DAYS)
            if referrer and referrer.is_active is not False and given < MAX_REWARDS_PER_YEAR:
                referrer_days = _add_days(referrer, REWARD_DAYS)
        Referral.query.filter_by(id=row_id).update(
            {"invited_days": invited_days, "referrer_days": referrer_days}, synchronize_session=False)
        db.session.commit()
    except Exception as exc:  # noqa: BLE001 — hediye hatası ödeme onayını bozmasın
        db.session.rollback()
        log.error("[DAVET] hediye verilemedi user=%s: %s", user_id, exc)
        return False
    log.info("[DAVET] hediye davet=%s gelen=%s eden=%s", row_id, invited_days, referrer_days)
    if invited_days:
        _notify(invited, f"🎁 <b>Hediyen eklendi</b>\nDavetle geldiğin için Pro sürene {invited_days} gün ekledik.")
    if referrer_days:
        _notify(referrer, f"🎁 <b>{referrer_days} gün Pro kazandın</b>\n"
                          f"Davet ettiğin {html.escape(short_name(invited.name))} Pro'ya geçti. Teşekkürler!")
    return bool(invited_days or referrer_days)


def _notify(user: User, text: str):
    token, chat = current_app.config.get("TELEGRAM_BOT_TOKEN", ""), user.telegram_chat_id
    if token and chat:
        from notifications import telegram
        threading.Thread(target=telegram.send_message, args=(token, chat, text), daemon=True).start()


def short_name(name: str) -> str:
    """Davet listesinde tam ad yerine 'Ayşe Y.' gösterilir."""
    parts = (name or "").split()
    return " ".join([parts[0]] + [p[0].upper() + "." for p in parts[1:3]]) if parts else "Yeni işletme"


def summary(user: User) -> dict:
    rows = Referral.query.filter_by(referrer_id=user.id).order_by(Referral.id.desc()).all()
    names = {u.id: u.name for u in User.query.filter(User.id.in_([r.invited_id for r in rows])).all()} if rows else {}
    return {
        "joined": len(rows),
        "paid": sum(1 for r in rows if r.rewarded_at),
        "days": sum(r.referrer_days or 0 for r in rows),
        "rows": [{"name": short_name(names.get(r.invited_id)), "at": r.created_at, "rewarded": bool(r.rewarded_at),
                  "days": r.referrer_days or 0} for r in rows[:50]],
    }
