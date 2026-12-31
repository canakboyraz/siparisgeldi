"""Damga kartı oyunu "Tam Kıvamında": bardağı basılı tutarak doldur, tam çizgide bırak.

Şans yoktur: önceden ilan edilen şartı (5 bardağın 5'i, 1 yedek canla) sağlayan herkes kazanır ve damga kartı tamamlanır.
Kazananı sunucu belirler; telefon yalnız her bardağın kaç milisaniye doldurulduğunu gönderir.
"""
import math
import random
import secrets
from datetime import datetime, timedelta

import pytz

from extensions import db
from models import LoyaltyGame, LoyaltyPlay, LoyaltyRequest

TURKEY_TZ = pytz.timezone("Europe/Istanbul")
CUPS = 5
LIVES = 1                                          # kaçırılan bardağı yeniden doldurma hakkı (oyun başına)
PLAY_MINUTES = 5                                   # başlayan oyun bu sürede bitmeli
FULL_MS = (1900, 1600, 1350, 1150, 950)            # bardağın ağzına kadar dolma süresi
# Çizginin iki yanındaki hoşgörü (ms). İyi bir oyuncunun el sapması yaklaşık 20-25 ms, ortalama kişinin 35 ms.
LEVELS = {
    1: {"name": "Zor", "band": (45, 35, 28, 22, 18)},
    2: {"name": "Çok zor", "band": (40, 30, 22, 17, 13)},
    3: {"name": "Efsane", "band": (35, 25, 18, 13, 10)},
}
ROBOT_MS = 1.0                                     # beş bardakta da bundan az sapma insan eli değildir


def _today(now=None) -> str:
    return (now or datetime.utcnow()).replace(tzinfo=pytz.utc).astimezone(TURKEY_TZ).date().isoformat()


def _day_start(days_back=0, now=None):
    """Türkiye gününün başlangıcı (UTC)."""
    day = (now or datetime.utcnow()).replace(tzinfo=pytz.utc).astimezone(TURKEY_TZ).date() - timedelta(days=days_back)
    return TURKEY_TZ.localize(datetime.combine(day, datetime.min.time())).astimezone(pytz.utc).replace(tzinfo=None)


def _week_start(now=None):
    local = (now or datetime.utcnow()).replace(tzinfo=pytz.utc).astimezone(TURKEY_TZ)
    return _day_start(local.weekday(), now)


# ── Ayarlar ───────────────────────────────────────────────────────────────

def settings(program):
    """Kayıtlı ayar; yoksa kapalı varsayılan (kaydedilmez)."""
    return (LoyaltyGame.query.filter_by(program_id=program.id).first()
            or LoyaltyGame(program_id=program.id, enabled=False, difficulty=2, weekly_limit=3))


def save(program, enabled: bool, difficulty: int, weekly_limit: int):
    row = settings(program)
    row.enabled, row.weekly_limit = bool(enabled), weekly_limit
    row.difficulty = difficulty if difficulty in LEVELS else 2
    db.session.add(row)
    db.session.commit()


def _wins(program, now=None) -> int:
    return LoyaltyPlay.query.filter(LoyaltyPlay.program_id == program.id, LoyaltyPlay.result == "won",
                                    LoyaltyPlay.finished_at >= _week_start(now)).count()


def week_stats(program) -> dict:
    plays = LoyaltyPlay.query.filter(LoyaltyPlay.program_id == program.id, LoyaltyPlay.started_at >= _week_start()).count()
    return {"plays": plays, "wins": _wins(program)}


def is_open(program) -> bool:
    """Yeni gelen müşteriye tanıtılabilir mi? (açık ve haftanın ödülü bitmemiş)"""
    game = LoyaltyGame.query.filter_by(program_id=program.id, enabled=True).first()
    return bool(game and _wins(program) < game.weekly_limit)


# ── Oynama hakkı ──────────────────────────────────────────────────────────

def _todays_play(program, customer):
    return LoyaltyPlay.query.filter_by(program_id=program.id, customer_id=customer.id, day=_today()).first()


def state(program, customer) -> str:
    """off (kapalı) | played (bugün oynadı) | full (haftalık ödül bitti) | locked (bugün QR okutmadı) | ready"""
    game = LoyaltyGame.query.filter_by(program_id=program.id, enabled=True).first()
    if not game:
        return "off"
    if _todays_play(program, customer):
        return "played"
    if _wins(program) >= game.weekly_limit:
        return "full"
    if customer.stamps >= program.stamps_required:
        return "off"                    # kartı zaten dolu: önce ödülünü kullansın
    return "ready" if _scanned_today(customer) else "locked"


def _scanned_today(customer) -> bool:
    """Bugün QR okuttu mu? Damganın onaylanması beklenmez; kasada reddedilen istek sayılmaz."""
    start_of_day = _day_start()
    if customer.last_visit_at and customer.last_visit_at >= start_of_day:
        return True
    return LoyaltyRequest.query.filter(LoyaltyRequest.customer_id == customer.id, LoyaltyRequest.kind.in_(("welcome", "visit")),
                                       LoyaltyRequest.status != "rejected", LoyaltyRequest.created_at >= start_of_day).first() is not None


# ── Oyun ──────────────────────────────────────────────────────────────────

def plan(seed: str, difficulty: int) -> list:
    """Beş bardak: full (ağzına kadar dolma, ms), power (hızlanma), line (çizgi 0-1), low/high (kabul aralığı, ms)."""
    rng = random.Random(seed)
    rounds = []
    for full, band in zip(FULL_MS, LEVELS[difficulty]["band"]):
        full = round(full * rng.uniform(0.92, 1.08))
        power = round(rng.uniform(1.0, 1.5), 3)
        line = round(rng.uniform(0.6, 0.88), 4)
        target = full * line ** (1 / power)
        rounds.append({"full": full, "power": power, "line": line,
                       "low": round(target - band, 2), "high": round(target + band, 2)})
    return rounds


def practice_rounds(difficulty: int) -> list:
    """Hak harcamayan deneme: ilk bardak kolay (oyunu öğretir), kalanı gerçek oyunun zorluğunda."""
    return [practice_plan()] + plan(secrets.token_hex(8), difficulty)[1:]


def practice_plan() -> dict:
    """Öğretici bardak: herkesin tutturabilmesi için geniş aralık."""
    return {"full": 2100, "power": 1.2, "line": 0.75, "low": 2100 * 0.75 ** (1 / 1.2) - 70, "high": 2100 * 0.75 ** (1 / 1.2) + 70}


def judge(seed: str, difficulty: int, holds) -> tuple:
    """(tutturulan bardak, sayılan basma süreleri). İlk kaçırmada can harcanır ve aynı bardak yeniden doldurulur."""
    rounds, cups, lives, used, offsets = plan(seed, difficulty), 0, LIVES, [], []
    for hold in holds if isinstance(holds, list) else []:
        if cups == CUPS or isinstance(hold, bool) or not isinstance(hold, (int, float)) or not math.isfinite(hold) or hold < 0:
            break
        used.append(hold)
        step = rounds[cups]
        if step["low"] <= hold <= step["high"]:
            cups += 1
            offsets.append(abs(hold - (step["low"] + step["high"]) / 2))
        elif lives:
            lives -= 1
        else:
            break
    if cups == CUPS and max(offsets) < ROBOT_MS:
        return 0, used
    return cups, used


def score(seed: str, difficulty: int, holds) -> int:
    return judge(seed, difficulty, holds)[0]


def start(program, customer):
    """Bugünkü hakkı kullanır. Hak yoksa None."""
    if state(program, customer) != "ready":
        return None
    play = LoyaltyPlay(program_id=program.id, customer_id=customer.id, day=_today(), seed=secrets.token_hex(8),
                       difficulty=settings(program).difficulty)
    db.session.add(play)
    try:
        db.session.commit()
    except Exception:       # aynı anda iki sekme: benzersiz gün kuralı ikinciyi durdurur
        db.session.rollback()
        return None
    return play


def finish(program, customer, holds, now=None):
    """Sonucu hesaplar; kazananın kartını tamamlar. Bağlantı koparsa telefon aynı isteği yineleyebilir."""
    now = now or datetime.utcnow()
    play = (LoyaltyPlay.query.filter_by(program_id=program.id, customer_id=customer.id)
            .order_by(LoyaltyPlay.id.desc()).with_for_update().first())
    if not play or play.result != "open":
        return play
    cups, used = judge(play.seed, play.difficulty, holds)
    elapsed = (now - play.started_at).total_seconds()
    held = sum(used) / 1000
    if elapsed > PLAY_MINUTES * 60 or elapsed < held:      # süresi geçmiş ya da oynanamayacak kadar hızlı
        cups = 0
    play.cups, play.finished_at = cups, now
    play.result = "won" if cups == CUPS else "lost"
    if play.result == "won":
        play.stamps = max(0, program.stamps_required - customer.stamps)
        if play.stamps:
            customer.stamps += play.stamps
            customer.lifetime_stamps += play.stamps
            db.session.add(LoyaltyRequest(program_id=program.id, customer_id=customer.id, kind="game", stamps=play.stamps,
                                          status="approved", code="---", decided_at=now))
    db.session.commit()
    if play.stamps:
        from loyalty import _changed
        _changed(customer)
    return play
