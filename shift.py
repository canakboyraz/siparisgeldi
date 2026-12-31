"""Açılış / kapanış kontrol listesi ve kasa sayımı: kurallar ve yardımcılar.

Barista, sayımda kullandığı bağlantıdan (/s/<token>/vardiya) işlere dokunarak tik atar, kasadaki
banknotları adet olarak girer ve adıyla vardiyayı tamamlar. Her dokunuş anında kaydedilir.
İş günü 05.00'te değişir; gece yarısından sonra yapılan kapanış bir önceki güne yazılır.
"""
import json
from datetime import datetime, timedelta

from sqlalchemy.exc import IntegrityError

from extensions import db
from models import ShiftCheck, ShiftDay, ShiftTask
from stock import clean

SHIFTS = {"open": "Açılış", "close": "Kapanış"}
NOTES = (5, 10, 20, 50, 100, 200)
DAY_STARTS_AT = 5
MAX_TASKS = 80

DEFAULT_LISTS = {
    "open": """# Genel hazırlık
Kapı kilidi açıldı, alarm devre dışı bırakıldı
Işıklar ve klima / ısıtma açıldı
Müzik sistemi açıldı
# Ekipman hazırlığı
Espresso makinesi ısıtmaya alındı
Öğütücü ayarı kontrol edildi
Buz makinesi kontrol edildi
# Malzeme ve stok
Bardak, kapak ve peçeteler dolduruldu
Vitrin ürünleri yerleştirildi
Eksik malzemeler bildirildi
# Temizlik ve düzen
Masalar ve sandalyeler düzenlendi
Zemin süpürüldü / paspas yapıldı
Tuvalet kontrol edildi""",
    "close": """# Ekipman
Espresso makinesi temizlendi (backflush yapıldı)
Öğütücü temizlendi
Süt buhar çubuğu temizlendi ve kurulandı
Ekipmanlar kapatıldı
# Temizlik
Tezgâh ve çalışma alanı temizlendi
Bulaşıklar yıkandı
Çöpler çıkarıldı
Zemin süpürüldü ve paspas yapıldı
Tuvalet temizlendi
# Malzeme ve stok
Açık sütler buzdolabına kaldırıldı
Yarın için eksik malzeme listesi bildirildi
# Kasa ve güvenlik
POS gün sonu raporu alındı
Işıklar, TV ve klima kapatıldı
Kapı kilitlendi, alarm devreye alındı""",
}


def now_local():
    import pytz
    return datetime.now(pytz.timezone("Europe/Istanbul"))


def business_day(now=None):
    return ((now or now_local()) - timedelta(hours=DAY_STARTS_AT)).date()


def default_shift(now=None):
    return "open" if DAY_STARTS_AT <= (now or now_local()).hour < 16 else "close"


def tasks(user_id, shift):
    return ShiftTask.query.filter_by(user_id=user_id, shift=shift).order_by(ShiftTask.sort, ShiftTask.id).all()


def has_tasks(user):
    return db.session.query(ShiftTask.id).filter_by(user_id=user.id).first() is not None


def sections(rows):
    """Sıralı işleri (bölüm, [işler]) olarak gruplar."""
    out = []
    for t in rows:
        if not out or out[-1][0] != t.section:
            out.append((t.section, []))
        out[-1][1].append(t)
    return out


def list_text(user_id, shift):
    lines = []
    for section, rows in sections(tasks(user_id, shift)):
        if section:
            lines.append(f"# {section}")
        lines += [t.name for t in rows]
    return "\n".join(lines)


def save_list(user_id, shift, text):
    """Her satır bir iş, '#' ile başlayan satır bölüm başlığı. Adı aynı kalan işlerin tikleri korunur."""
    parsed, section, seen = [], "", set()
    for raw in (text or "").splitlines():
        line = " ".join(raw.split())
        if line.startswith("#"):
            section = clean(line.lstrip("# "), 60)
        elif line and line.casefold() not in seen:
            name = clean(line, 160)
            seen.add(line.casefold())
            parsed.append((section, name))
    if len(parsed) > MAX_TASKS:
        raise ValueError(f"Bir listede en fazla {MAX_TASKS} iş olabilir.")
    old = {t.name.casefold(): t for t in tasks(user_id, shift)}
    for n, (section, name) in enumerate(parsed):
        task = old.pop(name.casefold(), None)
        if not task:
            task = ShiftTask(user_id=user_id, shift=shift)
            db.session.add(task)
        task.section, task.name, task.sort = section, name, (n + 1) * 10
    for task in old.values():
        db.session.delete(task)
    db.session.commit()
    return len(parsed)


def get_day(user_id, day, shift, create=False):
    row = ShiftDay.query.filter_by(user_id=user_id, day=day, shift=shift).first()
    if row or not create:
        return row
    row = ShiftDay(user_id=user_id, day=day, shift=shift, task_count=len(tasks(user_id, shift)))
    db.session.add(row)
    try:
        db.session.commit()
    except IntegrityError:          # iki telefon aynı anda ilk tiki attı
        db.session.rollback()
        row = ShiftDay.query.filter_by(user_id=user_id, day=day, shift=shift).first()
    return row


def checks(row):
    return {c.task_id: c for c in ShiftCheck.query.filter_by(day_id=row.id)} if row else {}


def set_check(user_id, day, shift, task_id, done, who):
    task = ShiftTask.query.filter_by(id=task_id, user_id=user_id, shift=shift).first()
    if not task:
        raise ValueError("Bu iş listeden kaldırılmış; sayfayı yenile.")
    row = get_day(user_id, day, shift, create=True)
    row.task_count = len(tasks(user_id, shift))
    check = ShiftCheck.query.filter_by(day_id=row.id, task_id=task.id).first()
    if done and not check:
        db.session.add(ShiftCheck(day_id=row.id, task_id=task.id, section=task.section, name=task.name, done_by=who))
    elif not done and check:
        db.session.delete(check)
    try:
        db.session.commit()
    except IntegrityError:          # aynı işe iki telefondan aynı anda dokunuldu
        db.session.rollback()
    return row


def save_cash(user_id, day, shift, counts, who):
    clean_counts = {}
    for note in NOTES:
        raw = str((counts or {}).get(str(note)) or "").strip()
        if raw == "":
            continue
        if not raw.isascii() or not raw.isdigit() or int(raw) > 9999:
            raise ValueError(f"{note} TL adedini tam sayı olarak yaz.")
        clean_counts[str(note)] = int(raw)
    row = get_day(user_id, day, shift, create=True)
    row.cash = json.dumps(clean_counts) if clean_counts else None
    row.cash_total = sum(int(n) * q for n, q in clean_counts.items()) if clean_counts else None
    row.cash_by = who if clean_counts else None
    db.session.commit()
    return row


def cash_counts(row):
    try:
        return json.loads(row.cash or "{}") if row else {}
    except ValueError:
        return {}


def sign(user_id, day, shift, who, note):
    row = get_day(user_id, day, shift, create=True)
    row.task_count = len(tasks(user_id, shift))
    row.signed_by, row.signed_at, row.note = who, datetime.utcnow(), clean(note, 500) or None
    db.session.commit()
    return row


def previous_close(user_id, day):
    """Bu günden önce sayılmış son kapanış kasası."""
    return (ShiftDay.query.filter(ShiftDay.user_id == user_id, ShiftDay.shift == "close", ShiftDay.day < day,
                                  ShiftDay.cash_total.isnot(None)).order_by(ShiftDay.day.desc()).first())


def summary(row, user_id, shift):
    done = ShiftCheck.query.filter_by(day_id=row.id).count() if row else 0
    total = row.task_count if row else len(tasks(user_id, shift))
    return {"row": row, "done": done, "total": max(total, done)}


def history(user_id, limit=31):
    days = [d for (d,) in db.session.query(ShiftDay.day).filter_by(user_id=user_id).distinct()
            .order_by(ShiftDay.day.desc()).limit(limit)]
    rows = {(r.day, r.shift): r for r in ShiftDay.query.filter(ShiftDay.user_id == user_id, ShiftDay.day.in_(days))}
    out = []
    for d in days:
        opened = rows.get((d, "open"))
        prev = previous_close(user_id, d) if opened and opened.cash_total is not None else None
        out.append({"day": d, "open": summary(opened, user_id, "open"), "close": summary(rows.get((d, "close")), user_id, "close"),
                    "diff": opened.cash_total - prev.cash_total if prev else None, "prev": prev})
    return out


def tl(value):
    return "–" if value is None else f"{value:,}".replace(",", ".") + " TL"
